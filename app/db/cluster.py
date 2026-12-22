from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
from dataclasses import dataclass

from sqlalchemy import text

from app.core.metrics import DB_READS, DB_REPLICA_HEALTHY, DB_REPLICA_LAG
from app.core.resilience import BreakerState, CircuitBreaker
from app.db.engine import Database, SessionFactory

logger = logging.getLogger(__name__)

REPLICA_STATUS_SQL = text(
    """
    SELECT pg_is_in_recovery() AS in_recovery,
           r.pid IS NOT NULL AS receiver_running,
           r.status AS receiver_status,
           CASE
             -- Everything received is replayed. After a standby restart the receive
             -- position can even be behind the replay position.
             WHEN pg_last_wal_receive_lsn() <= pg_last_wal_replay_lsn() THEN 0
             ELSE EXTRACT(EPOCH FROM now() - pg_last_xact_replay_timestamp())
           END AS lag
      FROM (SELECT 1) AS one
      LEFT JOIN pg_stat_wal_receiver AS r ON true
    """
)


class Replica:
    def __init__(self, db: Database, *, max_lag: float) -> None:
        self.db = db
        self.max_lag = max_lag
        self.breaker = CircuitBreaker(f"replica:{db.name}", failure_threshold=1, reset_timeout=10)
        self.lag: float | None = None
        self.in_recovery = False
        self.streaming = False
        self._warned = False
        self._checked = False

    @property
    def name(self) -> str:
        return self.db.name

    @property
    def available(self) -> bool:
        return (
            self.breaker.state is BreakerState.CLOSED
            and self.in_recovery
            and self.streaming
            and self.lag is not None
            and self.lag <= self.max_lag
        )

    async def refresh(self) -> None:
        try:
            async with asyncio.timeout(1.5), self.db.engine.connect() as conn:
                row = (await conn.execute(REPLICA_STATUS_SQL)).one()
        except Exception:
            self.lag = None
            self.breaker.record_failure()
            logger.warning("replica %s unreachable", self.name)
        else:
            was_in_recovery = self.in_recovery
            self.in_recovery = bool(row.in_recovery)
            self.streaming = row.receiver_status == "streaming"
            self.lag = float(row.lag) if row.lag is not None else None
            self.breaker.record_success()
            if not self.in_recovery and (was_in_recovery or not self._checked):
                logger.error("replica %s is not in recovery (promoted?), not used", self.name)
            elif row.receiver_running and row.receiver_status is None and not self._warned:
                self._warned = True
                logger.error(
                    "replica %s: WAL receiver status is hidden from this role; "
                    "GRANT pg_read_all_stats to it, until then the replica is not used",
                    self.name,
                )
            self._checked = True
        DB_REPLICA_LAG.labels(self.name).set(self.lag if self.lag is not None else -1)
        DB_REPLICA_HEALTHY.labels(self.name).set(1 if self.available else 0)


@dataclass(frozen=True, slots=True)
class ReadRoute:
    factory: SessionFactory
    replica: Replica | None

    @property
    def target(self) -> str:
        return self.replica.name if self.replica else "primary"


class DatabaseCluster:
    def __init__(
        self,
        primary: Database,
        replicas: list[Database] | None = None,
        *,
        max_lag: float = 2.0,
        check_interval: float = 2.0,
    ) -> None:
        self.primary = primary
        self.replicas = [Replica(db, max_lag=max_lag) for db in replicas or []]
        self.check_interval = check_interval
        self._round_robin = itertools.cycle(range(max(len(self.replicas), 1)))

    @property
    def has_replicas(self) -> bool:
        return bool(self.replicas)

    def read_route(self) -> ReadRoute:
        for _ in range(len(self.replicas)):
            replica = self.replicas[next(self._round_robin)]
            if replica.available:
                DB_READS.labels(replica.name).inc()
                return ReadRoute(replica.db.readonly_session_factory, replica)
        DB_READS.labels("primary").inc()
        return ReadRoute(self.primary.readonly_session_factory, None)

    def report_failure(self, route: ReadRoute) -> None:
        if route.replica is not None:
            route.replica.breaker.trip()
            logger.warning("read on replica %s failed, falling back", route.replica.name)

    async def check_replicas(self) -> None:
        await asyncio.gather(*(replica.refresh() for replica in self.replicas))

    async def monitor(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.check_replicas()
            except Exception:  # pragma: no cover - refresh() handles its own errors
                logger.exception("replica check failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self.check_interval)

    def status(self) -> dict[str, dict[str, object]]:
        return {
            r.name: {"available": r.available, "lag_seconds": r.lag, "in_recovery": r.in_recovery}
            for r in self.replicas
        }

    async def dispose(self) -> None:
        await asyncio.gather(
            self.primary.dispose(), *(replica.db.dispose() for replica in self.replicas)
        )

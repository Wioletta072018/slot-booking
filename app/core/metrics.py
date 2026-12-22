from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, ProcessCollector

REGISTRY = CollectorRegistry(auto_describe=True)
ProcessCollector(registry=REGISTRY)  # process_cpu_seconds_total, memory, open fds

HTTP_REQUESTS = Counter(
    "http_requests_total", "HTTP requests", ["method", "route", "status"], registry=REGISTRY
)
HTTP_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
    registry=REGISTRY,
)
HTTP_IN_FLIGHT = Gauge("http_requests_in_flight", "Requests being processed", registry=REGISTRY)
HTTP_SHED = Counter(
    "http_requests_shed_total", "Requests rejected by load shedding", registry=REGISTRY
)

BOOKINGS = Counter("bookings_total", "Booking attempts by outcome", ["outcome"], registry=REGISTRY)
CACHE_REQUESTS = Counter(
    "cache_requests_total",
    "Cache lookups (hit/miss/held/bypass/coalesced)",
    ["result"],
    registry=REGISTRY,
)
RATE_LIMITED = Counter(
    "rate_limited_total", "Rejected by rate limiting", ["scope"], registry=REGISTRY
)
RATE_LIMIT_FALLBACK = Counter(
    "rate_limit_fallback_total",
    "Decisions made by the in-process limiter",
    ["scope"],
    registry=REGISTRY,
)
DB_RETRIES = Counter("db_retries_total", "Retried transactions", ["reason"], registry=REGISTRY)
DB_READS = Counter("db_reads_total", "Read transactions by target", ["target"], registry=REGISTRY)
DB_REPLICA_LAG = Gauge(
    "db_replica_lag_seconds", "Replication lag per replica", ["replica"], registry=REGISTRY
)
DB_REPLICA_HEALTHY = Gauge(
    "db_replica_healthy", "1 if the replica serves reads", ["replica"], registry=REGISTRY
)
DB_POOL_CHECKED_OUT = Gauge(
    "db_pool_connections_in_use", "Primary pool connections in use", registry=REGISTRY
)
DB_POOL_CAPACITY = Gauge(
    "db_pool_connections_max", "Primary pool size plus overflow", registry=REGISTRY
)
APP_INFO = Gauge(
    "app_info", "Version of the running build", ["version", "commit"], registry=REGISTRY
)
REDIS_CIRCUIT_OPEN = Gauge("redis_circuit_open", "1 when Redis circuit is open", registry=REGISTRY)
EVENT_LOOP_LAG = Histogram(
    "event_loop_lag_seconds",
    "How late a 0.25 s timer fires: time the event loop was busy or blocked",
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5),
    registry=REGISTRY,
)
PASSWORD_HASHING = Histogram(
    "password_hashing_seconds",
    "Argon2 hash or verify including the wait for a free slot",
    ["operation", "result"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
    registry=REGISTRY,
)
EMAILS = Counter(
    "emails_total", "Outbox delivery attempts by outcome", ["outcome"], registry=REGISTRY
)
OUTBOX_PENDING = Gauge("outbox_pending", "E-mails waiting to be sent", registry=REGISTRY)
OUTBOX_FAILED = Gauge("outbox_failed", "E-mails given up on, last 7 days", registry=REGISTRY)
OUTBOX_OLDEST_SECONDS = Gauge(
    "outbox_oldest_pending_seconds", "Age of the oldest unsent e-mail", registry=REGISTRY
)

# Series that alerts use with rate()/increase() exist from the start at 0, so that
# the first increment after a restart is not lost.
for _outcome in ("sent", "retry", "failed"):
    EMAILS.labels(_outcome)
for _scope in ("login", "register", "account", "booking"):
    RATE_LIMITED.labels(_scope)

\if :{?retention_days}
\else
\set retention_days 180
\endif
\if :{?batch}
\else
\set batch 50000
\endif

BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE audit_log DISABLE TRIGGER audit_log_append_only;
WITH doomed AS (
    SELECT id FROM audit_log
     WHERE created_at < now() - make_interval(days => :retention_days)
     ORDER BY id
     LIMIT :batch
)
DELETE FROM audit_log a USING doomed WHERE a.id = doomed.id;
ALTER TABLE audit_log ENABLE TRIGGER audit_log_append_only;
COMMIT;

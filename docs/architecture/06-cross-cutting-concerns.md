# 06 — Cross-Cutting Concerns

Concerns that cut across every layer rather than belonging to one: auth/RBAC, masking, audit logging,
rate limiting, and monitoring.

## Authentication & authorization

Two independent layers, easy to conflate (see also `02-api-layer.md`):

1. **Authentication + default role** — JWT-based. `app/auth_utils.py` issues/decodes tokens
   (`create_access_token`/`decode_access_token`), `app/core/security.py`'s `get_current_user` dependency
   decodes the bearer token into `{email, role, scopes}`, and `require_role([...])` gates whole endpoints
   by that token-level role (used by `admin.py`). Passwords are hashed with Passlib/bcrypt.
2. **Per-dataset authorization** — `PermissionService` (`03-service-layer.md`), independent grants of
   Admin/Owner/Viewer scoped to one dataset at a time, stored in `dataset_permissions`. A user can be a
   token-level "viewer" generally but "owner" of a specific dataset they created — `is_dataset_accessible`
   / `check_permission` is the actual gate for dataset/row/schema endpoints, not `require_role`.

## Data masking

`app/core/masking.py` — `DataMasker` + `MaskingRule` enum. Two families of rules coexist:
- **Pattern-based PII rules**: `email`, `phone`, `ssn`, `credit_card`, `name`, `ip`, `custom` — these
  correspond to the README's "Email, SSN, Phone, CC + 7 more rules" claim.
- **Frontend-aligned generic rules**: `redact` (full redaction), `hash` (truncated hash), `partial_email`,
  `partial_text`, `numeric_round` — added to match masking options exposed in the dataset schema UI
  (`PATCH /{id}/schema/{column}/masking`), not the original PII-pattern set.

A column's active rule is stored in `dataset_schema.masking_rule` (per schema version — see
`04-data-layer.md`) via `SchemaService.update_masking_rule`, and applied at **read time** in the
rows/download path — data is stored unmasked in Cassandra and masked only in the response, meaning
anyone with direct Cassandra access (or a code path that bypasses the row-read service) sees unmasked
data. Masking is driven by the caller's resolved role for that dataset (admin generally exempt,
non-admin masked), consistent with the pagination cache keying by role (`03-service-layer.md`).

## CORS

`CORSMiddleware` allows only the origins in `CORS_ALLOWED_ORIGINS` (comma-separated, default the Vite dev
server on `localhost:5173` / `127.0.0.1:5173`). `Settings` rejects `*`, because credentials are allowed.

## Middleware order

A request passes through CORS, then audit logging, then rate limiting. So rate-limited (429) requests are
audited and carry CORS headers, while CORS preflights are answered before either.

## Audit logging

`audit_logging_middleware` (`app/middleware/rate_limit_audit.py`) writes one row per request to the
Cassandra `audit_log` table. The only exception is successful `/metrics` scrapes.

- **Identity** comes from a valid JWT on the request, otherwise `anonymous`. Client-set headers are not
  trusted.
- **Partitioning**: routes with a `{dataset_id}` write to that dataset's partition. Everything else goes
  to one partition per UTC day, `AuditLogger.general_partition(day)`.
- **Failure**: a failed write is logged at ERROR with the full record; the request still succeeds.
- `AuditLogger.log_data_access` and `log_permission_change` write to the same table, but no route calls
  them yet.

Nothing publishes audit events to Kafka, and no API endpoint reads the table.

## Rate limiting

`RateLimiter` allows `RATE_LIMIT_PER_MINUTE` (default 60) requests per client IP per clock minute and
answers 429 with `Retry-After` beyond that. Counters live in Redis, so the limit holds across worker
processes. If Redis is unreachable, each process falls back to counting in memory.

The client IP is the connection's peer address. Behind a reverse proxy, configure uvicorn's
`--forwarded-allow-ips`, or all users share one limit.

## Logging

`app/main.py` calls `configure_logging()` (`app/utils/log_formatter.py`) once, which sends root logger
output to stderr as one JSON object per line, including `extra=` fields and exception tracebacks. Importing
the module configures nothing. Uvicorn's startup and access lines keep uvicorn's own format.

The formatter masks values of `password`, `password_hash`, `hashed_password`, `authorization`, `token` and
`access_token`, both as structured fields and as `key=value` / `key: value` text. It is a safety net, not a
licence to log secrets: a secret logged without one of those names is not detected.

## Monitoring

`app/monitoring/metrics.py` (`DatasetManagerMetrics`) defines the Prometheus metrics. Every one has a call
site, and a unit test enforces that:

| Metrics (prefix `dataset_manager_`) | Updated by |
|---|---|
| `api_requests_total`, `api_request_duration_seconds`, `api_errors_total` | `metrics_middleware`, labelled by route template |
| `dataset_upload_duration_seconds` | upload route |
| `auth_login_total` | login route |
| `permission_checks_total` | `PermissionService.check_permission` |
| `masking_operations_total`, `masking_duration_seconds` | `DataMasker.mask_value` |
| `cache_hits_total`, `cache_misses_total` | `PaginationCacheService` |
| `db_query_duration_seconds` | `CassandraClient.execute` |
| `s3_upload_bytes_total`, `s3_download_bytes_total`, `s3_operation_duration_seconds` | `S3StorageService` |
| `kafka_messages_produced_total`, `kafka_messages_consumed_total`, `kafka_consumer_lag` | Kafka producer / consumer |

No API route uses object storage or Kafka yet, so those panels stay empty. Metrics are per process: a
Kafka consumer run on its own would need its own metrics endpoint. There are no ETL metrics.

The `/metrics` ASGI app is mounted in `app/main.py` behind a bearer token (`METRICS_TOKEN`; the endpoint
refuses everything if it is unset, and `monitoring/prometheus/prometheus.yml` carries the local-dev value).
The `prometheus` docker-compose service scrapes it and `grafana` shows it.

Dashboards and alert rules are defined in `app/monitoring/grafana_config.py`;
`scripts/generate_dashboards.py` writes the provisioned dashboard JSON. The alert rules are not loaded by
Prometheus unless you export them and add them to `rule_files`.

# 05 — Integration Layer

`dataset-manager/app/integrations/` wraps every external system. Services in `app/services/` are
expected to go through these wrappers rather than talking to client libraries directly (the one
exception is `app/cassandra_client.py`, which lives outside this package — see the "Known gaps" note in
`README.md`).

## Object storage — factory + a shared Protocol

`storage_factory.get_storage_service()` reads `STORAGE_BACKEND` (`local` / `minio` / `aws`) and returns
either `LocalStorageService` (`local_storage.py`) or `S3StorageService` (`s3_storage.py`, used for both
MinIO and real AWS S3 — just constructed with different endpoint/credential args). Both implement the
`StorageBackend` `Protocol` in `storage_base.py`; `tests/unit/test_storage.py` fails if their signatures
drift from it.

- `ensure_bucket()` creates the bucket/directory and is called once from `main.py` at startup. A failure
  is logged but doesn't stop the API, since no route depends on storage yet. Constructors don't provision.
- `generate_presigned_url()` returns an expiring HTTP URL on both backends. For `local`, it points at
  `GET /api/v1/files/download` (`app/api/files.py`), which checks an HMAC signature made with
  `SECRET_KEY`; the host part comes from `PUBLIC_API_BASE_URL`. For `minio`, the host is
  `MINIO_ENDPOINT`, so inside docker-compose (`http://minio:9000`) the URL isn't reachable from a browser.
- `archive_old_files` moves objects to Glacier on S3, but on `local` it only counts old files.

Always obtain a backend through the factory (`get_storage_service()`), never by importing
`LocalStorageService`/`S3StorageService` directly in a service — that's what keeps storage swappable
per-environment via a single env var.

## Redis — two parallel services, not one

There are **two independent Redis-backed classes** with overlapping purpose:
- `RedisCacheService` (`redis_cache.py`) — general-purpose cache: dataset metadata, per-user dataset
  listings, arbitrary query-result caching (`get_query_result`/`set_query_result`), plus
  `get_stats`/`clear_all` (used by the admin `POST /cache/clear` endpoint).
- `PaginationCacheService` (`app/services/pagination_cache.py`, logically a service but Redis-backed) —
  purpose-built for paginated row reads, keyed by dataset+page+page_size+**role** (see
  `03-service-layer.md`).

They are not the same instance and not obviously coordinated — invalidating one does not invalidate the
other. Anyone adding new Redis-cached data should decide explicitly which of the two this belongs to
(or whether a third purpose-built cache key scheme, like pagination's, is warranted) rather than assuming
a single cache layer exists.

## Kafka — producer/consumer, two use cases

- `kafka_producer.py` publishes events for two purposes per its own docstring: **ETL pipeline
  triggers** and **audit logging**. Get the shared, thread-safe instance from `get_kafka_producer()`
  (the class itself is private); it's configured by `KAFKA_BOOTSTRAP_SERVERS`. `acks="all"`, `retries=3`,
  `max_in_flight_requests_per_connection=1` — configured for delivery reliability/ordering over
  throughput.
- `kafka_consumer.py` (`KafkaEventConsumer`): register a handler per topic with `subscribe_to_uploads`,
  `subscribe_to_etl_triggers`, `subscribe_to_audit_events`, then call `run()`, which blocks until
  `stop()`. Delivery is at-least-once: offsets are committed only after a handler succeeds, and a failed
  message is redelivered (so one that always fails stalls its partition; there is no dead-letter topic).
  Handler factories `create_upload_event_handler` / `create_etl_trigger_handler` are meant to be wired to
  an Airflow client / workflow executor (see `07-etl-orchestration.md`).
- Both retry the initial broker connection using `app/utils/retry.py`.
- **Neither Kafka nor a consumer process is started anywhere in `app/main.py`** or in
  `docker-compose.yml` — the producer/consumer code exists and is presumably exercised by
  tests/standalone scripts, but there is no wired-up "Kafka is running and consumed" path in the services
  that ship via Docker Compose. Treat Kafka as present-in-code, not present-in-the-default-runtime, until
  it's explicitly started.

## Cassandra client

`app/cassandra_client.py` (top-level, not under `integrations/`) is the shared session wrapper. One
connection per process: services take it as an optional `db` constructor argument and default to
`get_cassandra_client()`. The first connection retries with jittered backoff (`app/utils/retry.py`) for
up to `CASSANDRA_CONNECT_MAX_WAIT_SECONDS` (default 30), then raises `CassandraUnavailableError`, which
stops the process from starting. It is the one piece of integration code not
organized under `app/integrations/` — worth moving there for consistency if touching this area, but not
done as part of this blueprint since it's a structural change, not a documentation one.

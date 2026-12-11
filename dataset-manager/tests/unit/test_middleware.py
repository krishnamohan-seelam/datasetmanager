"""
Unit tests for CORS config, rate limiting, audit logging and the /metrics guard.
No Cassandra or Redis needed.
"""

import json
import uuid
from datetime import datetime
from unittest.mock import MagicMock

import pytest
import redis
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.middleware.base import BaseHTTPMiddleware

from app.auth_utils import create_access_token
from app.core.config import Settings, settings
from app.middleware import rate_limit_audit as mw
from app.middleware.rate_limit_audit import AuditLogger, RateLimiter


class FakeRedis:
    """Just enough of redis.Redis to share counters between limiters"""

    def __init__(self):
        self.counts = {}
        self.ttls = {}
        self.fail = False

    def pipeline(self):
        fake = self
        ops = []

        class Pipe:
            def incr(self, key):
                ops.append(("incr", key))

            def expire(self, key, ttl):
                ops.append(("expire", key, ttl))

            def execute(self):
                if fake.fail:
                    raise redis.ConnectionError("down")
                results = []
                for op in ops:
                    if op[0] == "incr":
                        fake.counts[op[1]] = fake.counts.get(op[1], 0) + 1
                        results.append(fake.counts[op[1]])
                    else:
                        fake.ttls[op[1]] = op[2]
                        results.append(True)
                return results

        return Pipe()

    def get(self, key):
        return self.counts.get(key)


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch):
    """Keep every test inside one rate-limit window"""
    clock = {"now": 1_000_000 * 60 + 1.0}
    monkeypatch.setattr(mw.time, "time", lambda: clock["now"])
    return clock


@pytest.fixture
def db(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(mw, "get_cassandra_client", lambda: client)
    return client


@pytest.fixture(autouse=True)
def jwt_secret(monkeypatch):
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "unit-test-secret-key-of-32-bytes!!")


def written_rows(db):
    columns = (
        "dataset_id", "log_id", "user_email", "action",
        "timestamp", "ip_address", "details",
    )
    return [dict(zip(columns, c.args[1])) for c in db.execute.call_args_list]


def make_app(limit=100):
    app = FastAPI()

    @app.get("/api/v1/datasets/{dataset_id}")
    def get_dataset(dataset_id: str):
        return {"id": dataset_id}

    @app.get("/boom")
    def boom():
        raise RuntimeError("boom")

    limiter = RateLimiter(requests_per_minute=limit)

    async def limit_dispatch(request, call_next):
        return await mw.rate_limit_middleware(request, call_next, limiter)

    app.add_middleware(BaseHTTPMiddleware, dispatch=limit_dispatch)
    app.add_middleware(BaseHTTPMiddleware, dispatch=mw.audit_logging_middleware)
    return app


# ── Rate limiting ───────────────────────────────────────────────

def test_limit_is_shared_between_workers_through_redis():
    store = FakeRedis()
    worker_a = RateLimiter(3, redis_client=store)
    worker_b = RateLimiter(3, redis_client=store)

    assert worker_a.is_allowed("ip")
    assert worker_b.is_allowed("ip")
    assert worker_a.is_allowed("ip")
    assert not worker_b.is_allowed("ip")
    assert worker_a.get_remaining("ip") == 0
    assert set(store.ttls.values()) == {60}


def test_limit_resets_in_the_next_window(frozen_clock):
    limiter = RateLimiter(1)
    assert limiter.is_allowed("ip")
    assert not limiter.is_allowed("ip")
    frozen_clock["now"] += 60
    assert limiter.is_allowed("ip")


def test_redis_outage_falls_back_to_in_memory_limit(frozen_clock):
    store = FakeRedis()
    store.fail = True
    limiter = RateLimiter(2, redis_client=store)

    assert limiter.is_allowed("ip")
    assert limiter.is_allowed("ip")
    assert not limiter.is_allowed("ip")

    # Redis is used again once the back-off has passed
    store.fail = False
    frozen_clock["now"] += RateLimiter.REDIS_RETRY_SECONDS
    assert limiter.is_allowed("ip")
    assert store.counts


def test_excess_requests_get_429_and_are_still_audited(db):
    client = TestClient(make_app(limit=1))

    first = client.get("/api/v1/datasets/abc")
    second = client.get("/api/v1/datasets/abc")

    assert first.status_code == 200
    assert first.headers["X-RateLimit-Remaining"] == "0"
    assert second.status_code == 429
    assert int(second.headers["Retry-After"]) > 0
    statuses = [json.loads(r["details"])["status_code"] for r in written_rows(db)]
    assert statuses == [200, 429]


# ── Audit logging ───────────────────────────────────────────────

def test_request_is_written_to_the_dataset_partition_with_jwt_identity(db):
    dataset_id = uuid.uuid4()
    token = create_access_token({"sub": "real@example.com", "role": "viewer"})

    TestClient(make_app()).get(
        f"/api/v1/datasets/{dataset_id}",
        headers={"Authorization": f"Bearer {token}"},
    )

    (row,) = written_rows(db)
    assert row["dataset_id"] == dataset_id
    assert row["user_email"] == "real@example.com"
    assert row["action"] == f"GET /api/v1/datasets/{dataset_id}"


@pytest.mark.parametrize(
    "headers",
    [
        {"X-User-Email": "forged@example.com"},
        {"Authorization": "Bearer not-a-jwt", "X-User-Email": "forged@example.com"},
    ],
)
def test_unverified_identity_is_recorded_as_anonymous(db, headers):
    TestClient(make_app()).get("/api/v1/datasets/abc", headers=headers)

    (row,) = written_rows(db)
    assert row["user_email"] == "anonymous"


def test_unhandled_error_is_audited_as_500(db):
    response = TestClient(make_app(), raise_server_exceptions=False).get("/boom")

    assert response.status_code == 500
    (row,) = written_rows(db)
    assert json.loads(row["details"])["status_code"] == 500
    assert row["dataset_id"] == AuditLogger.general_partition(datetime.utcnow())


def test_failed_audit_write_does_not_fail_the_request(db, caplog):
    db.execute.side_effect = RuntimeError("cassandra down")

    response = TestClient(make_app()).get("/api/v1/datasets/abc")

    assert response.status_code == 200
    assert "Audit write failed" in caplog.text


def test_permission_change_is_persisted(db):
    dataset_id = uuid.uuid4()
    AuditLogger.log_permission_change(
        "admin@example.com", str(dataset_id), "user@example.com", "viewer", "grant"
    )

    (row,) = written_rows(db)
    assert row["dataset_id"] == dataset_id
    assert row["action"] == "grant"
    assert json.loads(row["details"])["target_user"] == "user@example.com"


# ── /metrics guard ──────────────────────────────────────────────

def metrics_client(token):
    inner = FastAPI()

    @inner.get("/")
    def metrics():
        return "ok"

    return TestClient(mw.require_bearer_token(inner, token))


def test_metrics_needs_the_configured_token():
    client = metrics_client("s3cret")

    assert client.get("/").status_code == 401
    assert client.get("/", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/", headers={"Authorization": "Bearer s3cret"}).status_code == 200


def test_metrics_is_closed_when_no_token_is_configured():
    client = metrics_client("")

    assert client.get("/", headers={"Authorization": "Bearer "}).status_code == 401
    assert client.get("/", headers={"Authorization": "Bearer x"}).status_code == 401


# ── CORS config ─────────────────────────────────────────────────

def test_cors_origins_are_parsed_from_a_comma_separated_list():
    configured = Settings(CORS_ALLOWED_ORIGINS="https://a.example.com/, https://b.example.com")

    assert configured.cors_allowed_origins == [
        "https://a.example.com",
        "https://b.example.com",
    ]


def test_wildcard_cors_origin_is_rejected():
    with pytest.raises(ValidationError):
        Settings(CORS_ALLOWED_ORIGINS="*")

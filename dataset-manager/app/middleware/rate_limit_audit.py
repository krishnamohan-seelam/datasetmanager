"""
Middleware for rate limiting, audit logging, and access control on /metrics
"""

import hmac
import json
import logging
import os
import time
import uuid
from datetime import datetime
from threading import Lock
from typing import Callable, Optional, Tuple

import redis
from cassandra.util import uuid_from_time
from fastapi import Request, status
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.auth_utils import decode_access_token
from app.cassandra_client import get_cassandra_client
from app.core.config import settings

logger = logging.getLogger(__name__)

ANONYMOUS = "anonymous"


def create_rate_limit_redis() -> redis.Redis:
    """Redis client for the shared rate-limit counters. Connects on first use,
    with short timeouts because it sits in front of every request."""
    return redis.Redis(
        host=settings.REDIS_HOST,
        port=settings.REDIS_PORT,
        password=os.getenv("REDIS_PASSWORD"),
        socket_connect_timeout=1,
        socket_timeout=1,
    )


class RateLimiter:
    """Fixed-window rate limiter: N requests per client per clock minute.

    With a Redis client the counters are shared by every worker process.
    Without one, or while Redis is unreachable, each process counts in memory.
    """

    WINDOW_SECONDS = 60
    # After a Redis error, don't make every request wait on it again
    REDIS_RETRY_SECONDS = 10

    def __init__(
        self,
        requests_per_minute: int = 60,
        redis_client: Optional[redis.Redis] = None,
    ):
        self.requests_per_minute = requests_per_minute
        self.redis = redis_client
        self._redis_down_until = 0.0
        self._local_window = None
        self._local_counts: dict = {}
        self._lock = Lock()

    def hit(self, client_ip: str) -> Tuple[bool, int, int]:
        """Count one request.

        Returns (allowed, remaining, epoch second at which the window resets).
        """
        now = time.time()
        window = int(now // self.WINDOW_SECONDS)
        count = self._increment(client_ip, window, now)
        return (
            count <= self.requests_per_minute,
            max(0, self.requests_per_minute - count),
            (window + 1) * self.WINDOW_SECONDS,
        )

    def is_allowed(self, client_ip: str) -> bool:
        """Count one request and report whether it is within the limit"""
        return self.hit(client_ip)[0]

    def get_remaining(self, client_ip: str) -> int:
        """Requests left in the current window, without counting one"""
        now = time.time()
        window = int(now // self.WINDOW_SECONDS)
        count = None
        if self.redis is not None and now >= self._redis_down_until:
            try:
                count = int(self.redis.get(self._key(client_ip, window)) or 0)
            except redis.RedisError as exc:
                self._mark_redis_down(now, exc)
        if count is None:
            with self._lock:
                same_window = self._local_window == window
                count = self._local_counts.get(client_ip, 0) if same_window else 0
        return max(0, self.requests_per_minute - count)

    @staticmethod
    def _key(client_ip: str, window: int) -> str:
        return f"ratelimit:{client_ip}:{window}"

    def _increment(self, client_ip: str, window: int, now: float) -> int:
        if self.redis is not None and now >= self._redis_down_until:
            try:
                key = self._key(client_ip, window)
                pipe = self.redis.pipeline()  # MULTI: the key can't be left without a TTL
                pipe.incr(key)
                pipe.expire(key, self.WINDOW_SECONDS)
                return int(pipe.execute()[0])
            except redis.RedisError as exc:
                self._mark_redis_down(now, exc)

        with self._lock:
            if self._local_window != window:
                self._local_window = window
                self._local_counts = {}
            self._local_counts[client_ip] = self._local_counts.get(client_ip, 0) + 1
            return self._local_counts[client_ip]

    def _mark_redis_down(self, now: float, exc: Exception):
        self._redis_down_until = now + self.REDIS_RETRY_SECONDS
        logger.warning(f"Redis unavailable, rate limiting per process for now: {exc}")


class AuditLogger:
    """Writes the audit trail to the Cassandra `audit_log` table.

    The table is partitioned by dataset_id. Events that don't belong to a
    dataset go to one partition per UTC day (see `general_partition`), so no
    single partition grows forever.

    A failed write is logged with the full record and never fails the request.
    """

    @staticmethod
    def general_partition(day: datetime) -> uuid.UUID:
        """The audit_log partition for events of `day` not tied to a dataset"""
        return uuid.uuid5(uuid.NAMESPACE_URL, f"audit:{day.date().isoformat()}")

    @staticmethod
    def log_request(
        user_email: str,
        method: str,
        path: str,
        status_code: int,
        duration_ms: float,
        ip_address: str,
        dataset_id: Optional[str] = None,
    ):
        """Log API request"""
        AuditLogger._record(
            "API_AUDIT",
            user_email=user_email,
            action=f"{method} {path}",
            dataset_id=dataset_id,
            ip_address=ip_address,
            details={"status_code": status_code, "duration_ms": round(duration_ms, 2)},
        )

    @staticmethod
    def log_data_access(
        user_email: str,
        dataset_id: str,
        action: str,
        row_count: int = 0,
        masked: bool = False,
    ):
        """Log data access"""
        AuditLogger._record(
            "DATA_ACCESS",
            user_email=user_email,
            action=action,
            dataset_id=dataset_id,
            details={"row_count": row_count, "masked": masked},
        )

    @staticmethod
    def log_permission_change(
        admin_email: str,
        dataset_id: str,
        target_user: str,
        permission_level: str,
        action: str,
    ):
        """Log permission changes"""
        AuditLogger._record(
            "PERMISSION_CHANGE",
            user_email=admin_email,
            action=action,
            dataset_id=dataset_id,
            details={"target_user": target_user, "permission_level": permission_level},
        )

    @staticmethod
    def _record(
        event_type: str,
        user_email: str,
        action: str,
        dataset_id: Optional[str],
        details: dict,
        ip_address: Optional[str] = None,
    ):
        timestamp = datetime.utcnow()
        try:
            partition = uuid.UUID(str(dataset_id))
        except ValueError:
            partition = AuditLogger.general_partition(timestamp)
            if dataset_id is not None:
                details = {**details, "dataset_id": dataset_id}
        details_json = json.dumps({"type": event_type, **details})

        logger.info(
            f"{event_type}: user={user_email} action={action} "
            f"dataset={dataset_id} ip={ip_address} details={details_json}"
        )
        try:
            get_cassandra_client().execute(
                f"INSERT INTO {settings.CASSANDRA_KEYSPACE}.audit_log "
                "(dataset_id, log_id, user_email, action, timestamp, ip_address, details) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    partition,
                    uuid_from_time(timestamp),
                    user_email,
                    action,
                    timestamp,
                    ip_address,
                    details_json,
                ),
            )
        except Exception as exc:
            logger.error(
                f"Audit write failed ({exc}); lost record: {event_type} "
                f"user={user_email} action={action} dataset={dataset_id} "
                f"at={timestamp.isoformat()} ip={ip_address} details={details_json}"
            )


async def rate_limit_middleware(
    request: Request, call_next: Callable, limiter: RateLimiter
) -> JSONResponse:
    """Rate limiting middleware"""
    client_ip = request.client.host if request.client else "unknown"
    allowed, remaining, reset_at = await run_in_threadpool(limiter.hit, client_ip)
    headers = {
        "X-RateLimit-Limit": str(limiter.requests_per_minute),
        "X-RateLimit-Remaining": str(remaining),
        "X-RateLimit-Reset": str(reset_at),
    }

    if not allowed:
        logger.warning(f"Rate limit exceeded for {client_ip}")
        retry_after = max(1, reset_at - int(time.time()))
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={**headers, "Retry-After": str(retry_after)},
            content={
                "error": {
                    "code": "RATE_LIMIT_EXCEEDED",
                    "message": (
                        "Too many requests. Maximum "
                        f"{limiter.requests_per_minute} requests per minute."
                    ),
                    "retry_after_seconds": retry_after,
                }
            },
        )

    start_time = time.time()
    response = await call_next(request)
    response.headers.update(headers)
    response.headers["X-Response-Time"] = str((time.time() - start_time) * 1000)
    return response


def _bearer_token(authorization: str) -> Optional[str]:
    scheme, _, token = authorization.partition(" ")
    return token if scheme.lower() == "bearer" and token else None


def authenticated_email(request: Request) -> str:
    """The user named by a valid JWT on the request, else "anonymous".

    Never taken from a header the client can set freely.
    """
    token = _bearer_token(request.headers.get("Authorization", ""))
    payload = decode_access_token(token) if token else None
    return (payload or {}).get("sub") or ANONYMOUS


async def audit_logging_middleware(
    request: Request, call_next: Callable
) -> JSONResponse:
    """Audit logging middleware"""
    start_time = time.time()
    status_code = 500  # what the client gets if the handler raises

    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        path = request.url.path
        # Prometheus scrapes every few seconds; only record the rejected ones
        if not (path.startswith("/metrics") and status_code < 400):
            await run_in_threadpool(
                AuditLogger.log_request,
                user_email=authenticated_email(request),
                method=request.method,
                path=path,
                status_code=status_code,
                duration_ms=(time.time() - start_time) * 1000,
                ip_address=request.client.host if request.client else "unknown",
                # Filled in by the router, when the matched route has one
                dataset_id=request.scope.get("path_params", {}).get("dataset_id"),
            )


def require_bearer_token(app, token: str):
    """Wrap an ASGI app so it needs `Authorization: Bearer <token>`.

    With no token configured, every request is refused.
    """

    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            supplied = _bearer_token(headers.get(b"authorization", b"").decode("latin-1"))
            if not token or not supplied or not hmac.compare_digest(
                supplied.encode("utf-8"), token.encode("utf-8")
            ):
                response = JSONResponse(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    headers={"WWW-Authenticate": "Bearer"},
                    content={"detail": "Not authenticated"},
                )
                await response(scope, receive, send)
                return
        await app(scope, receive, send)

    return guarded

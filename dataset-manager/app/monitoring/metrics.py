"""
Prometheus metrics for Dataset Manager.

Every metric here has a call site that updates it; don't define one without.
The values are per process: a Kafka consumer run separately from the API keeps
its own, which the API's /metrics doesn't include.
"""

import time
from typing import Callable

from prometheus_client import Counter, Histogram, Gauge, CollectorRegistry

# Create registry
registry = CollectorRegistry()


class DatasetManagerMetrics:
    """Centralized metrics collection"""

    # API Metrics
    api_requests_total = Counter(
        "dataset_manager_api_requests_total",
        "Total API requests",
        ["method", "endpoint", "status"],
        registry=registry,
    )

    api_request_duration_seconds = Histogram(
        "dataset_manager_api_request_duration_seconds",
        "API request duration in seconds",
        ["method", "endpoint"],
        registry=registry,
    )

    api_errors_total = Counter(
        "dataset_manager_api_errors_total",
        "Total API requests that failed with a server error",
        ["error_type", "endpoint"],
        registry=registry,
    )

    # Dataset Metrics
    dataset_upload_duration_seconds = Histogram(
        "dataset_manager_dataset_upload_duration_seconds",
        "Time to parse and store an uploaded dataset",
        buckets=(0.1, 0.5, 1, 5, 10, 30, 60, 300, 900),
        registry=registry,
    )

    # Authentication Metrics
    auth_login_total = Counter(
        "dataset_manager_auth_login_total",
        "Total login attempts",
        ["status"],
        registry=registry,
    )

    # Permission Metrics
    permission_checks_total = Counter(
        "dataset_manager_permission_checks_total",
        "Total permission checks",
        ["result"],
        registry=registry,
    )

    # Masking Metrics
    masking_operations_total = Counter(
        "dataset_manager_masking_operations_total",
        "Total values masked",
        ["rule_type"],
        registry=registry,
    )

    masking_duration_seconds = Histogram(
        "dataset_manager_masking_duration_seconds",
        "Time to mask one value",
        ["rule_type"],
        # Masking one value takes microseconds, far below the default buckets
        buckets=(0.000001, 0.000005, 0.00001, 0.00005, 0.0001, 0.001, 0.01),
        registry=registry,
    )

    # Cache Metrics
    cache_hits_total = Counter(
        "dataset_manager_cache_hits_total",
        "Total cache hits",
        ["cache_type"],
        registry=registry,
    )

    cache_misses_total = Counter(
        "dataset_manager_cache_misses_total",
        "Total cache misses",
        ["cache_type"],
        registry=registry,
    )

    # Database Metrics
    db_query_duration_seconds = Histogram(
        "dataset_manager_db_query_duration_seconds",
        "Database query duration in seconds",
        ["query_type"],
        registry=registry,
    )

    # Kafka Metrics
    kafka_messages_produced_total = Counter(
        "dataset_manager_kafka_messages_produced_total",
        "Total Kafka messages produced",
        ["topic"],
        registry=registry,
    )

    kafka_messages_consumed_total = Counter(
        "dataset_manager_kafka_messages_consumed_total",
        "Total Kafka messages handled successfully",
        ["topic"],
        registry=registry,
    )

    kafka_consumer_lag = Gauge(
        "dataset_manager_kafka_consumer_lag",
        "Messages not yet handled, per partition",
        ["consumer_group", "topic", "partition"],
        registry=registry,
    )

    # S3 Metrics
    s3_upload_bytes_total = Counter(
        "dataset_manager_s3_upload_bytes_total",
        "Total bytes uploaded to S3",
        registry=registry,
    )

    s3_download_bytes_total = Counter(
        "dataset_manager_s3_download_bytes_total",
        "Total bytes downloaded from S3",
        registry=registry,
    )

    s3_operation_duration_seconds = Histogram(
        "dataset_manager_s3_operation_duration_seconds",
        "S3 operation duration in seconds",
        ["operation"],
        registry=registry,
    )


async def metrics_middleware(request, call_next: Callable):
    """Count and time every API request"""
    if request.url.path.startswith("/metrics"):
        return await call_next(request)

    start = time.perf_counter()
    status_code = 500  # what the client gets if the handler raises
    error_type = None
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    except Exception as exc:
        error_type = type(exc).__name__
        raise
    finally:
        # The route template (/datasets/{dataset_id}), never the raw path, so
        # ids don't create a new time series each. Requests that never reach a
        # route (404s, rate limited) share one label.
        route = request.scope.get("route")
        endpoint = getattr(route, "path", "unmatched")
        method = request.method
        DatasetManagerMetrics.api_requests_total.labels(
            method=method, endpoint=endpoint, status=str(status_code)
        ).inc()
        DatasetManagerMetrics.api_request_duration_seconds.labels(
            method=method, endpoint=endpoint
        ).observe(time.perf_counter() - start)
        if status_code >= 500:
            DatasetManagerMetrics.api_errors_total.labels(
                error_type=error_type or f"http_{status_code}", endpoint=endpoint
            ).inc()

"""
Grafana dashboard and Prometheus alert definitions.

They may only query metrics defined in `app.monitoring.metrics`. After editing,
regenerate the provisioned JSON with `scripts/generate_dashboards.py`.
"""


def _panel(panel_id, title, targets, panel_type="timeseries"):
    """A panel in a two-column grid. `targets` is [(promql, legend), ...]"""
    return {
        "id": panel_id,
        "title": title,
        "type": panel_type,
        "targets": [{"expr": expr, "legendFormat": legend} for expr, legend in targets],
        "gridPos": {
            "x": 12 * ((panel_id - 1) % 2),
            "y": 8 * ((panel_id - 1) // 2),
            "w": 12,
            "h": 8,
        },
    }


def _dashboard(title, description, panels):
    return {
        "dashboard": {
            "title": title,
            "description": description,
            "timezone": "UTC",
            "refresh": "30s",
            "panels": panels,
        }
    }


def _p95(histogram, label):
    return (
        f"histogram_quantile(0.95, sum by (le, {label}) "
        f"(rate(dataset_manager_{histogram}_bucket[5m])))"
    )


_CACHE_HIT_RATIO = (
    "sum(rate(dataset_manager_cache_hits_total[5m])) / "
    "(sum(rate(dataset_manager_cache_hits_total[5m])) + "
    "sum(rate(dataset_manager_cache_misses_total[5m])))"
)


API_PERFORMANCE_DASHBOARD = _dashboard(
    "Dataset Manager - API Performance",
    "Request rate, latency and errors by endpoint",
    [
        _panel(1, "Request Rate", [(
            "sum by (method, endpoint) (rate(dataset_manager_api_requests_total[5m]))",
            "{{method}} {{endpoint}}",
        )]),
        _panel(2, "Response Time (p95)", [(
            _p95("api_request_duration_seconds", "endpoint"), "{{endpoint}}",
        )]),
        _panel(3, "Server Errors", [(
            "sum by (endpoint, error_type) (rate(dataset_manager_api_errors_total[5m]))",
            "{{endpoint}} {{error_type}}",
        )]),
        _panel(4, "Rate Limited Requests", [(
            'sum(rate(dataset_manager_api_requests_total{status="429"}[5m]))',
            "429",
        )]),
        _panel(5, "Logins", [(
            "sum by (status) (rate(dataset_manager_auth_login_total[5m]))",
            "{{status}}",
        )]),
        _panel(6, "Dataset Upload Time (p95)", [(
            "histogram_quantile(0.95, sum by (le) "
            "(rate(dataset_manager_dataset_upload_duration_seconds_bucket[5m])))",
            "p95",
        )]),
    ],
)

INFRASTRUCTURE_DASHBOARD = _dashboard(
    "Dataset Manager - Infrastructure Health",
    "Database, cache, permissions, masking, storage and Kafka",
    [
        _panel(1, "Cassandra Query Time (p95)", [(
            _p95("db_query_duration_seconds", "query_type"), "{{query_type}}",
        )]),
        _panel(2, "Cache Hit Ratio", [(_CACHE_HIT_RATIO, "Hit ratio")], "stat"),
        _panel(3, "Permission Checks", [(
            "sum by (result) (rate(dataset_manager_permission_checks_total[5m]))",
            "{{result}}",
        )]),
        _panel(4, "Values Masked", [
            (
                "sum by (rule_type) (rate(dataset_manager_masking_operations_total[5m]))",
                "{{rule_type}}",
            ),
        ]),
        _panel(5, "Masking Time per Value (p95)", [(
            _p95("masking_duration_seconds", "rule_type"), "{{rule_type}}",
        )]),
        _panel(6, "S3/MinIO Operation Time (p95)", [(
            _p95("s3_operation_duration_seconds", "operation"), "{{operation}}",
        )]),
        _panel(7, "S3/MinIO Bytes", [
            ("rate(dataset_manager_s3_upload_bytes_total[5m])", "upload"),
            ("rate(dataset_manager_s3_download_bytes_total[5m])", "download"),
        ]),
        _panel(8, "Kafka Messages", [
            (
                "sum by (topic) (rate(dataset_manager_kafka_messages_produced_total[5m]))",
                "produced {{topic}}",
            ),
            (
                "sum by (topic) (rate(dataset_manager_kafka_messages_consumed_total[5m]))",
                "consumed {{topic}}",
            ),
        ]),
        _panel(9, "Kafka Consumer Lag", [(
            "dataset_manager_kafka_consumer_lag", "{{topic}} [{{partition}}]",
        )]),
    ],
)

# File name under monitoring/grafana/provisioning/dashboards/ -> definition
DASHBOARDS = {
    "api-performance.json": API_PERFORMANCE_DASHBOARD,
    "infrastructure-health.json": INFRASTRUCTURE_DASHBOARD,
}


def _alert(name, expr, duration, summary):
    return {
        "alert": name,
        "expr": expr,
        "for": duration,
        "annotations": {"summary": summary},
    }


ALERT_RULES = {
    "groups": [
        {
            "name": "api_alerts",
            "interval": "30s",
            "rules": [
                _alert(
                    "HighAPIErrorRate",
                    'sum(rate(dataset_manager_api_requests_total{status=~"5.."}[5m])) / '
                    "sum(rate(dataset_manager_api_requests_total[5m])) > 0.05",
                    "5m",
                    "More than 5% of API requests are failing",
                ),
                _alert(
                    "HighResponseLatency",
                    "histogram_quantile(0.95, sum by (le) "
                    "(rate(dataset_manager_api_request_duration_seconds_bucket[5m]))) > 0.5",
                    "5m",
                    "p95 API latency exceeds 500ms",
                ),
                _alert(
                    "RateLimiterExceeded",
                    'sum(increase(dataset_manager_api_requests_total{status="429"}[5m])) > 100',
                    "2m",
                    "More than 100 requests rate limited in 5 minutes",
                ),
            ],
        },
        {
            "name": "infrastructure_alerts",
            "interval": "30s",
            "rules": [
                _alert(
                    "CacheLowHitRatio",
                    f"{_CACHE_HIT_RATIO} < 0.7",
                    "10m",
                    "Cache hit ratio below 70%",
                ),
                _alert(
                    "KafkaConsumerLagHigh",
                    "dataset_manager_kafka_consumer_lag > 10000",
                    "5m",
                    "Kafka consumer lag exceeds 10,000 messages",
                ),
            ],
        },
    ]
}

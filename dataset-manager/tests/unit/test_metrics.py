"""
Unit tests for metric wiring and dashboards. No external services needed.
"""

import json
import re
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.middleware.base import BaseHTTPMiddleware

from app.cassandra_client import CassandraClient, _query_type
from app.core.masking import DataMasker
from app.integrations.kafka_consumer import KafkaEventConsumer
from app.integrations.kafka_producer import _KafkaEventProducer
from app.integrations.s3_storage import S3StorageService
from app.monitoring.grafana_config import ALERT_RULES, DASHBOARDS
from app.monitoring.metrics import DatasetManagerMetrics, metrics_middleware, registry
from app.services.pagination_cache import PageRequest, PaginationCacheService
from app.services.permission_service import PermissionService

PROJECT_ROOT = Path(__file__).resolve().parents[2]
METRIC_NAMES = [
    name for name in vars(DatasetManagerMetrics) if not name.startswith("_")
]


def sample(name, **labels):
    return registry.get_sample_value(f"dataset_manager_{name}", labels or None) or 0


@pytest.mark.parametrize("metric", METRIC_NAMES)
def test_every_metric_has_a_call_site(metric):
    sources = [
        path.read_text(encoding="utf-8")
        for path in (PROJECT_ROOT / "app").rglob("*.py")
    ]

    assert any(f"DatasetManagerMetrics.{metric}" in source for source in sources)


def test_dashboards_and_alerts_only_query_metrics_that_exist():
    exported = {
        s.name for family in registry.collect() for s in family.samples
    }
    # Labelled metrics have no samples until first used, so add their names too
    for family in registry.collect():
        suffixes = {
            "counter": ["_total"],
            "histogram": ["_bucket", "_sum", "_count"],
            "gauge": [""],
        }[family.type]
        exported.update(family.name + suffix for suffix in suffixes)

    queries = [
        target["expr"]
        for dashboard in DASHBOARDS.values()
        for panel in dashboard["dashboard"]["panels"]
        for target in panel["targets"]
    ] + [rule["expr"] for group in ALERT_RULES["groups"] for rule in group["rules"]]

    for query in queries:
        names = re.findall(r"dataset_manager_\w+", query)
        assert names, query
        assert set(names) <= exported, query


def test_provisioned_dashboards_match_their_definitions():
    folder = PROJECT_ROOT / "monitoring" / "grafana" / "provisioning" / "dashboards"

    assert sorted(p.name for p in folder.glob("*.json")) == sorted(DASHBOARDS)
    for filename, dashboard in DASHBOARDS.items():
        saved = json.loads((folder / filename).read_text(encoding="utf-8"))
        assert saved == dashboard["dashboard"]


def test_api_requests_are_labelled_by_route_template():
    app = FastAPI()

    @app.get("/items/{item_id}")
    def item(item_id: str):
        return {}

    @app.get("/boom")
    def boom():
        raise RuntimeError("boom")

    @app.get("/unavailable")
    def unavailable():
        raise HTTPException(status_code=503)

    app.add_middleware(BaseHTTPMiddleware, dispatch=metrics_middleware)
    client = TestClient(app, raise_server_exceptions=False)
    ok = dict(method="GET", endpoint="/items/{item_id}", status="200")
    missing = dict(method="GET", endpoint="unmatched", status="404")
    before = (sample("api_requests_total", **ok), sample("api_requests_total", **missing))

    client.get("/items/1")
    client.get("/items/2")
    client.get("/nope")
    client.get("/boom")
    client.get("/unavailable")

    assert sample("api_requests_total", **ok) == before[0] + 2
    assert sample("api_requests_total", **missing) == before[1] + 1
    assert sample("api_errors_total", error_type="RuntimeError", endpoint="/boom") >= 1
    assert sample("api_errors_total", error_type="http_503", endpoint="/unavailable") >= 1


@pytest.mark.parametrize("rule, label", [("email", "email"), ("custom:\\d", "custom")])
def test_masking_is_counted_only_when_a_value_is_masked(rule, label):
    before = sample("masking_operations_total", rule_type=label)

    DataMasker.mask_value("john@example.com", rule, "viewer")
    DataMasker.mask_value("john@example.com", rule, "admin")

    assert sample("masking_operations_total", rule_type=label) == before + 1


def test_permission_checks_are_counted_by_result():
    db = MagicMock()
    db.execute.return_value.one.return_value = None
    service = PermissionService(db=db)
    allowed = sample("permission_checks_total", result="allowed")
    denied = sample("permission_checks_total", result="denied")

    service.is_dataset_accessible(uuid4(), "a@x.com", "a@x.com", False)
    service.is_dataset_accessible(uuid4(), "b@x.com", "a@x.com", False)

    assert sample("permission_checks_total", result="allowed") == allowed + 1
    assert sample("permission_checks_total", result="denied") == denied + 1


def test_cache_hits_and_misses_are_counted():
    cache = PaginationCacheService.__new__(PaginationCacheService)
    cache.client = MagicMock()
    cache.client.get.side_effect = [None, '{"rows": [], "total": 0}']
    cache._enabled = True
    hits = sample("cache_hits_total", cache_type="rows")
    misses = sample("cache_misses_total", cache_type="rows")

    cache.get_rows_page(PageRequest(uuid4()))
    cache.get_rows_page(PageRequest(uuid4()))

    assert sample("cache_hits_total", cache_type="rows") == hits + 1
    assert sample("cache_misses_total", cache_type="rows") == misses + 1


def test_cassandra_queries_are_timed_by_verb():
    client = object.__new__(CassandraClient)
    client.session = MagicMock()
    before = sample("db_query_duration_seconds_count", query_type="select")

    client.execute("\n  SELECT * FROM t")

    assert sample("db_query_duration_seconds_count", query_type="select") == before + 1
    assert _query_type(MagicMock(query_string="INSERT INTO t")) == "insert"
    assert _query_type(object()) == "other"


def test_kafka_publish_is_counted():
    producer = _KafkaEventProducer.__new__(_KafkaEventProducer)
    producer.producer = MagicMock()
    before = sample("kafka_messages_produced_total", topic="t")

    producer._publish("t", {})

    assert sample("kafka_messages_produced_total", topic="t") == before + 1


def test_kafka_consumption_and_lag_are_recorded():
    consumer = KafkaEventConsumer.__new__(KafkaEventConsumer)
    consumer.group_id = "g"
    consumer.consumer = MagicMock()
    consumer.consumer.highwater.return_value = 10
    consumer._handlers = {"t": MagicMock()}
    consumer._stop_requested = MagicMock(is_set=lambda: False)
    partition = MagicMock(topic="t", partition=0)
    message = MagicMock(topic="t", partition=0, offset=6, value=b"{}")
    before = sample("kafka_messages_consumed_total", topic="t")

    consumer._process_partition(partition, [message])

    assert sample("kafka_messages_consumed_total", topic="t") == before + 1
    lag = sample("kafka_consumer_lag", consumer_group="g", topic="t", partition="0")
    assert lag == 3


def test_s3_transfers_are_measured():
    service = S3StorageService.__new__(S3StorageService)
    service.s3_client = MagicMock()
    service.s3_client.get_object.return_value = {"Body": b"", "ContentLength": 7}
    service.bucket_name = "b"
    service.endpoint_url = None
    up = sample("s3_upload_bytes_total")
    down = sample("s3_download_bytes_total")
    uploads = sample("s3_operation_duration_seconds_count", operation="upload")

    service.upload_file(MagicMock(), "d", "f.csv", 5)
    service.download_file("d/raw/f.csv")

    assert sample("s3_upload_bytes_total") == up + 5
    assert sample("s3_download_bytes_total") == down + 7
    assert sample("s3_operation_duration_seconds_count", operation="upload") == uploads + 1

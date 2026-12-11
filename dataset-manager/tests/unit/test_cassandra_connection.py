"""
Unit tests for connection retry and the shared Cassandra client.
No live Cassandra needed — the driver's Cluster is mocked.
"""

from unittest.mock import MagicMock, patch

import pytest

from app.cassandra_client import CassandraClient, get_cassandra_client
from app.core.exceptions import CassandraUnavailableError
from app.services.batch_service import BatchService
from app.services.dataset_service import DatasetService
from app.services.permission_service import PermissionService
from app.services.schema_service import SchemaService
from app.utils.retry import with_retry


class FakeTime:
    """Stands in for the time module so backoff runs instantly."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def fake_time():
    clock = FakeTime()
    with patch("app.utils.retry.time", clock):
        yield clock


@pytest.fixture
def no_shared_client():
    """Isolate the singleton, restoring whatever was there before."""
    previous = CassandraClient._instance
    CassandraClient._instance = None
    yield
    CassandraClient._instance = previous


class TestWithRetry:
    def test_returns_once_call_succeeds(self, fake_time):
        fn = MagicMock(side_effect=[OSError("down"), OSError("down"), "ok"])

        assert with_retry(fn) == "ok"
        assert fn.call_count == 3

    def test_stops_after_max_attempts(self, fake_time):
        fn = MagicMock(side_effect=OSError("down"))

        with pytest.raises(OSError):
            with_retry(fn, attempts=3)
        assert fn.call_count == 3

    def test_stays_within_total_wait(self, fake_time):
        fn = MagicMock(side_effect=OSError("down"))

        with pytest.raises(OSError):
            with_retry(fn, attempts=1000, max_total_wait=30)
        assert fake_time.now <= 30

    def test_unlisted_exception_is_not_retried(self, fake_time):
        fn = MagicMock(side_effect=ValueError("bug"))

        with pytest.raises(ValueError):
            with_retry(fn, retry_on=(OSError,))
        assert fn.call_count == 1


class TestCassandraClient:
    def test_each_attempt_uses_a_new_cluster(self, fake_time, no_shared_client):
        failed, working = MagicMock(), MagicMock()
        failed.connect.side_effect = OSError("down")

        with patch("app.cassandra_client.Cluster", side_effect=[failed, working]):
            client = get_cassandra_client()

        failed.shutdown.assert_called_once()
        assert client.session is working.connect.return_value

    def test_outage_raises_specific_error_in_bounded_time(
        self, fake_time, no_shared_client
    ):
        cluster = MagicMock()
        cluster.connect.side_effect = OSError("down")

        with patch("app.cassandra_client.Cluster", return_value=cluster):
            with pytest.raises(CassandraUnavailableError):
                get_cassandra_client()

        assert fake_time.now <= 30
        assert CassandraClient._instance is None

    def test_all_services_share_one_session(self, no_shared_client):
        with patch("app.cassandra_client.Cluster") as cluster_cls:
            dataset = DatasetService()
            others = [
                dataset.schema_service,
                dataset.batch_service,
                SchemaService(),
                BatchService(),
                PermissionService(),
            ]

        assert cluster_cls.call_count == 1
        assert all(service.db is dataset.db for service in others)

    def test_injected_client_is_used(self):
        db = MagicMock()
        service = DatasetService(db=db)

        assert service.db is db
        assert service.schema_service.db is db
        assert service.batch_service.db is db

    def test_shutdown_allows_reconnect(self, no_shared_client):
        with patch("app.cassandra_client.Cluster") as cluster_cls:
            first = get_cassandra_client()
            CassandraClient.shutdown_shared()
            second = get_cassandra_client()

        assert first is not second
        assert cluster_cls.call_count == 2

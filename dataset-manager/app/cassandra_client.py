"""
CassandraClient singleton for connection pooling
"""

import logging
from threading import Lock

from cassandra.cluster import Cluster, Session
from cassandra.policies import RoundRobinPolicy

from .core.config import settings
from .core.exceptions import CassandraUnavailableError
from .monitoring.metrics import DatasetManagerMetrics
from .utils.retry import with_retry

logger = logging.getLogger(__name__)


class CassandraClient:
    """Process-wide Cassandra session. Every construction returns the same
    connected instance; arguments only matter for the call that connects."""

    _instance = None
    _lock = Lock()

    def __new__(cls, contact_points=None, port=None):
        with cls._lock:
            if cls._instance is None:
                instance = super().__new__(cls)
                instance._init(
                    contact_points or [settings.CASSANDRA_HOST],
                    port or settings.CASSANDRA_PORT,
                )
                # Cached only once connected, so a failed attempt doesn't
                # leave a session-less instance behind for the next caller.
                cls._instance = instance
            return cls._instance

    def _init(self, contact_points, port):
        # Ensure contact_points don't have http:// prefix
        cleaned_points = [
            p.replace("http://", "").replace("https://", "").split(":")[0]
            for p in contact_points
        ]
        address = f"{cleaned_points}:{port}"
        max_wait = settings.CASSANDRA_CONNECT_MAX_WAIT_SECONDS

        def connect():
            # A new Cluster per attempt: the driver shuts a Cluster down when
            # connect() fails, and it can't be reused afterwards.
            cluster = Cluster(
                cleaned_points,
                port=port,
                protocol_version=5,  # Explicitly set protocol version for Cassandra 4.x
                load_balancing_policy=RoundRobinPolicy(),
            )
            try:
                return cluster, cluster.connect()
            except Exception:
                cluster.shutdown()
                raise

        try:
            cluster, session = with_retry(
                connect,
                max_total_wait=max_wait,
                description=f"Connecting to Cassandra at {address}",
            )
        except Exception as exc:
            message = f"Could not connect to Cassandra at {address}: {exc}"
            logger.error(message)
            raise CassandraUnavailableError(message) from exc

        self.cluster: Cluster = cluster
        self.session: Session = session
        logger.info(f"Connected to Cassandra at {address}")

    def execute(self, query, parameters=None):
        with DatasetManagerMetrics.db_query_duration_seconds.labels(
            query_type=_query_type(query)
        ).time():
            return self.session.execute(query, parameters)

    def prepare(self, query):
        return self.session.prepare(query)

    def shutdown(self):
        """Close the connection. The next construction reconnects."""
        cls = type(self)
        with cls._lock:
            self.cluster.shutdown()
            if cls._instance is self:
                cls._instance = None

    @classmethod
    def shutdown_shared(cls):
        """Close the shared connection, if one was ever opened."""
        instance = cls._instance
        if instance is not None:
            instance.shutdown()


_QUERY_TYPES = {"select", "insert", "update", "delete", "create", "alter", "drop"}


def _query_type(query) -> str:
    """The CQL verb of a query string or prepared statement, for metric labels"""
    text = query if isinstance(query, str) else getattr(query, "query_string", None)
    words = text.split(None, 1) if isinstance(text, str) else []
    verb = words[0].lower() if words else ""
    return verb if verb in _QUERY_TYPES else "other"


def get_cassandra_client() -> CassandraClient:
    """Return the shared client, connecting on first use."""
    return CassandraClient()

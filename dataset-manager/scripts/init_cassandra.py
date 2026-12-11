"""
Initialize Cassandra keyspace and tables for Dataset Manager.

Tables:
  - datasets         : Dataset metadata (with batch tracking columns)
  - dataset_schema   : Versioned column metadata per dataset
  - dataset_schema_versions : Schema version registry
  - dataset_batches  : Batch registry per dataset
  - dataset_permissions : ACL
  - audit_log        : Action audit trail
  - users            : User accounts
"""

import logging

from app.cassandra_client import CassandraClient, get_cassandra_client
from app.core.config import settings

logger = logging.getLogger(__name__)

KEYSPACE = settings.CASSANDRA_KEYSPACE

TABLES = [
    # ── Keyspace ─────────────────────────────────────────────────────
    f"""
    CREATE KEYSPACE IF NOT EXISTS {KEYSPACE}
    WITH replication = {{'class': 'SimpleStrategy', 'replication_factor': 1}};
    """,

    # ── Datasets metadata ────────────────────────────────────────────
    f"""
    CREATE TABLE IF NOT EXISTS {KEYSPACE}.datasets (
        dataset_id UUID PRIMARY KEY,
        name TEXT,
        description TEXT,
        owner TEXT,
        tags TEXT,
        is_public BOOLEAN,
        created_at TIMESTAMP,
        updated_at TIMESTAMP,
        row_count BIGINT,
        size_bytes BIGINT,
        file_format TEXT,
        status TEXT,
        masking_config TEXT,
        batch_frequency TEXT,
        latest_batch_id UUID,
        latest_batch_date TIMESTAMP,
        total_batches INT,
        schema_version INT
    );
    """,

    # ── Dataset batches ──────────────────────────────────────────────
    f"""
    CREATE TABLE IF NOT EXISTS {KEYSPACE}.dataset_batches (
        dataset_id     UUID,
        batch_id       UUID,
        batch_date     TIMESTAMP,
        schema_version INT,
        row_count      BIGINT,
        size_bytes     BIGINT,
        file_format    TEXT,
        status         TEXT,
        uploaded_by    TEXT,
        created_at     TIMESTAMP,
        PRIMARY KEY ((dataset_id), batch_date, batch_id)
    ) WITH CLUSTERING ORDER BY (batch_date DESC, batch_id DESC);
    """,

    # ── Versioned schema per dataset ─────────────────────────────────
    f"""
    CREATE TABLE IF NOT EXISTS {KEYSPACE}.dataset_schema (
        dataset_id   UUID,
        version      INT,
        column_name  TEXT,
        column_type  TEXT,
        position     INT,
        masking_rule TEXT,
        is_active    BOOLEAN,
        added_at     TIMESTAMP,
        removed_at   TIMESTAMP,
        PRIMARY KEY ((dataset_id), version, position)
    ) WITH CLUSTERING ORDER BY (version DESC, position ASC);
    """,

    # ── Schema version metadata ──────────────────────────────────────
    f"""
    CREATE TABLE IF NOT EXISTS {KEYSPACE}.dataset_schema_versions (
        dataset_id     UUID,
        version        INT,
        batch_id       UUID,
        created_at     TIMESTAMP,
        column_count   INT,
        change_summary TEXT,
        PRIMARY KEY ((dataset_id), version)
    ) WITH CLUSTERING ORDER BY (version DESC);
    """,

    # ── Dataset permissions ──────────────────────────────────────────
    f"""
    CREATE TABLE IF NOT EXISTS {KEYSPACE}.dataset_permissions (
        dataset_id UUID,
        user_email TEXT,
        role TEXT,
        granted_at TIMESTAMP,
        PRIMARY KEY ((dataset_id), user_email)
    );
    """,

    # ── Audit log ────────────────────────────────────────────────────
    f"""
    CREATE TABLE IF NOT EXISTS {KEYSPACE}.audit_log (
        dataset_id UUID,
        log_id TIMEUUID,
        user_email TEXT,
        action TEXT,
        timestamp TIMESTAMP,
        ip_address TEXT,
        details TEXT,
        PRIMARY KEY ((dataset_id), log_id)
    ) WITH CLUSTERING ORDER BY (log_id DESC);
    """,

    # ── Users ────────────────────────────────────────────────────────
    f"""
    CREATE TABLE IF NOT EXISTS {KEYSPACE}.users (
        user_id UUID,
        email TEXT,
        password_hash TEXT,
        full_name TEXT,
        role TEXT,
        is_active BOOLEAN,
        created_at TIMESTAMP,
        updated_at TIMESTAMP,
        PRIMARY KEY (user_id)
    );
    """,

    # ── Indexes ──────────────────────────────────────────────────────
    f"CREATE INDEX IF NOT EXISTS datasets_name_idx ON {KEYSPACE}.datasets (name);",
    f"CREATE INDEX IF NOT EXISTS users_email_idx ON {KEYSPACE}.users (email);",
]

# Columns added to `datasets` after its first release. CREATE TABLE IF NOT
# EXISTS leaves an existing table alone, so older installs need them added.
ADDED_DATASET_COLUMNS = {
    "size_bytes": "BIGINT",
    "file_format": "TEXT",
    "status": "TEXT",
    "batch_frequency": "TEXT",
    "latest_batch_id": "UUID",
    "latest_batch_date": "TIMESTAMP",
    "total_batches": "INT",
    "schema_version": "INT",
}


def _existing_columns(db, table: str) -> set:
    rows = db.execute(
        "SELECT column_name FROM system_schema.columns "
        "WHERE keyspace_name = %s AND table_name = %s",
        (KEYSPACE.lower(), table),
    )
    return {row.column_name for row in rows}


def _add_missing_columns(db):
    existing = _existing_columns(db, "datasets")
    for column, column_type in ADDED_DATASET_COLUMNS.items():
        if column in existing:
            continue
        try:
            db.execute(f"ALTER TABLE {KEYSPACE}.datasets ADD {column} {column_type};")
        except Exception:
            # Another process starting at the same time may have added it
            if column not in _existing_columns(db, "datasets"):
                raise
        else:
            logger.info(f"Added column datasets.{column}")


def initialize_schema():
    """Create anything missing from the keyspace. Safe to run repeatedly.

    Every statement is a no-op when already applied, so any error is a real
    one and is raised.
    """
    # The app's shared client, so startup doesn't open a second connection
    # and the standalone script gets the same bounded retry.
    db = get_cassandra_client()

    for stmt in TABLES:
        try:
            db.execute(stmt)
        except Exception:
            logger.error(f"Schema statement failed: {' '.join(stmt.split())}")
            raise

    _add_missing_columns(db)
    logger.info(f"Cassandra keyspace '{KEYSPACE}' is ready")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        initialize_schema()
    finally:
        CassandraClient.shutdown_shared()

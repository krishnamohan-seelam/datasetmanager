"""
Shared dependencies for API routers.
Centralizes service singletons and helper functions.
"""

import csv
import io
import json
import logging
from typing import List

import pandas as pd

from app.auth_utils import User, create_access_token, decode_access_token
from app.cassandra_client import CassandraClient, get_cassandra_client
from app.core.exceptions import InvalidFileFormatException
from app.services.dataset_service import DatasetService
from app.services.permission_service import PermissionService
from app.services.schema_service import SchemaService
from app.services.batch_service import BatchService
from app.utils.log_formatter import app_logger

# Logger
logger = app_logger


def get_db() -> CassandraClient:
    """Return the shared Cassandra client, used directly for auth/admin
    queries that don't go through a service. Call sites use this instead of
    importing a module-level `db`."""
    return get_cassandra_client()


# Service singletons, all on the one shared Cassandra session
_db = get_db()
dataset_service = DatasetService(db=_db)
permission_service = PermissionService(db=_db)
schema_service = SchemaService(db=_db)
batch_service = BatchService(db=_db)


def parse_file_content(content: bytes, file_ext: str) -> List[dict]:
    """Parse file content based on format"""
    try:
        if file_ext == ".csv":
            text = content.decode("utf-8")
            reader = csv.DictReader(io.StringIO(text))
            return list(reader)
        elif file_ext == ".json":
            text = content.decode("utf-8")
            data = json.loads(text)
            return data if isinstance(data, list) else [data]
        elif file_ext == ".parquet":
            df = pd.read_parquet(io.BytesIO(content))
            return df.to_dict("records")
        else:
            raise InvalidFileFormatException(f"Unsupported format: {file_ext}")
    except InvalidFileFormatException:
        raise
    except Exception as e:
        raise InvalidFileFormatException(f"Failed to parse file: {str(e)}")

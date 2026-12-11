"""
Batch management service — lifecycle for dataset upload batches.

Each upload to a dataset creates an immutable batch identified by
(dataset_id, batch_date, batch_id).  Batches can be listed, queried,
and individually deleted.
"""

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID, uuid4

from ..cassandra_client import CassandraClient, get_cassandra_client
from ..core.config import settings
from ..core.exceptions import DatabaseException
from .naming import dataset_table_name

logger = logging.getLogger(__name__)


class BatchService:
    """Service for dataset batch lifecycle management"""

    def __init__(self, db: Optional[CassandraClient] = None):
        self.db = db if db is not None else get_cassandra_client()
        self.keyspace = settings.CASSANDRA_KEYSPACE
        self._pagination_cache = None

    def _get_pagination_cache(self):
        """Lazily-constructed handle to the row-page cache, only needed by
        delete_batch/delete_all_batches' invalidation calls. Same
        lazy-construction pattern as SchemaService/RedisCacheService."""
        if self._pagination_cache is None:
            from .pagination_cache import PaginationCacheService

            self._pagination_cache = PaginationCacheService(
                host=settings.REDIS_HOST, port=settings.REDIS_PORT
            )
        return self._pagination_cache

    # ── Public API ───────────────────────────────────────────────────

    def create_batch(
        self,
        dataset_id: UUID,
        batch_date: Optional[datetime] = None,
        file_format: str = "csv",
        size_bytes: int = 0,
        uploaded_by: str = "",
        schema_version: int = 1,
    ) -> UUID:
        """
        Register a new batch for a dataset.
        Returns the generated batch_id.
        """
        try:
            batch_id = uuid4()
            now = datetime.utcnow()
            batch_date = batch_date or now

            query = f"""
                INSERT INTO {self.keyspace}.dataset_batches
                (dataset_id, batch_id, batch_date, schema_version,
                 row_count, size_bytes, file_format, status,
                 uploaded_by, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """
            self.db.execute(query, [
                dataset_id, batch_id, batch_date, schema_version,
                0, size_bytes, file_format, "uploading",
                uploaded_by, now,
            ])

            logger.info(
                f"Created batch {batch_id} for dataset {dataset_id} "
                f"(date={batch_date.isoformat()})"
            )
            return batch_id

        except Exception as e:
            logger.error(f"Failed to create batch: {e}")
            raise DatabaseException(f"Failed to create batch: {str(e)}")

    def update_batch_status(
        self,
        dataset_id: UUID,
        batch_id: UUID,
        batch_date: datetime,
        status: str,
        row_count: int = 0,
        schema_version: Optional[int] = None,
    ) -> None:
        """Update batch status and row count after processing."""
        try:
            sets = ["status = %s", "row_count = %s"]
            values = [status, row_count]

            if schema_version is not None:
                sets.append("schema_version = %s")
                values.append(schema_version)

            values.extend([dataset_id, batch_date, batch_id])

            query = f"""
                UPDATE {self.keyspace}.dataset_batches
                SET {', '.join(sets)}
                WHERE dataset_id = %s AND batch_date = %s AND batch_id = %s
            """
            self.db.execute(query, values)

            logger.info(f"Updated batch {batch_id} status={status} rows={row_count}")

        except Exception as e:
            logger.error(f"Failed to update batch status: {e}")
            raise DatabaseException(f"Failed to update batch status: {str(e)}")

    def get_batch(self, dataset_id: UUID, batch_id: UUID) -> Optional[Dict[str, Any]]:
        """Get metadata for a specific batch."""
        try:
            query = f"""
                SELECT batch_id, batch_date, schema_version, row_count,
                       size_bytes, file_format, status, uploaded_by, created_at
                FROM {self.keyspace}.dataset_batches
                WHERE dataset_id = %s
            """
            result = self.db.execute(query, [dataset_id])

            for row in result:
                if row.batch_id == batch_id:
                    return self._row_to_dict(row)
            return None

        except Exception as e:
            logger.error(f"Failed to get batch {batch_id}: {e}")
            raise DatabaseException(f"Failed to get batch: {str(e)}")

    def get_latest_batch(self, dataset_id: UUID) -> Optional[Dict[str, Any]]:
        """Get the most recent batch for a dataset."""
        try:
            query = f"""
                SELECT batch_id, batch_date, schema_version, row_count,
                       size_bytes, file_format, status, uploaded_by, created_at
                FROM {self.keyspace}.dataset_batches
                WHERE dataset_id = %s
                LIMIT 1
            """
            row = self.db.execute(query, [dataset_id]).one()
            return self._row_to_dict(row) if row else None

        except Exception as e:
            logger.error(f"Failed to get latest batch for {dataset_id}: {e}")
            raise DatabaseException(f"Failed to get latest batch: {str(e)}")

    def list_batches(
        self,
        dataset_id: UUID,
        page: int = 1,
        page_size: int = 20,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """List all batches for a dataset, newest first."""
        try:
            query = f"""
                SELECT batch_id, batch_date, schema_version, row_count,
                       size_bytes, file_format, status, uploaded_by, created_at
                FROM {self.keyspace}.dataset_batches
                WHERE dataset_id = %s
            """
            result = list(self.db.execute(query, [dataset_id]))
            total = len(result)

            offset = (page - 1) * page_size
            page_rows = result[offset: offset + page_size]

            batches = [self._row_to_dict(row) for row in page_rows]
            return batches, total

        except Exception as e:
            logger.error(f"Failed to list batches for {dataset_id}: {e}")
            raise DatabaseException(f"Failed to list batches: {str(e)}")

    def delete_batch(self, dataset_id: UUID, batch_id: UUID) -> bool:
        """
        Delete a specific batch — removes batch registry entry
        and the corresponding rows from the ds_rows_* table.

        Doesn't touch the totals on the dataset; callers deleting a batch of a
        live dataset use DatasetService.delete_batch. Returns False if the
        batch doesn't exist or another request deleted it first.

        Invalidates the pagination cache on success (Mandatory #15's
        batch-delete half — the row/column half was closed in Module 6).
        Without this, a cached row page for the deleted batch kept being
        served from Redis for up to the default TTL after the underlying
        rows were gone.
        """
        try:
            # Find the batch to get batch_date (needed for partition key)
            batch = self.get_batch(dataset_id, batch_id)
            if not batch:
                return False

            # Delete rows for this batch from the row table (composite PK)
            table_name = dataset_table_name(dataset_id)
            try:
                # With composite PK (batch_id, row_chunk_id), delete chunk by chunk
                chunk_id = 0
                while True:
                    # Check if this chunk has any rows (try to delete, CQL is idempotent)
                    self.db.execute(
                        f"DELETE FROM {self.keyspace}.{table_name} WHERE batch_id = %s AND row_chunk_id = %s",
                        [batch_id, chunk_id],
                    )
                    chunk_id += 1
                    if chunk_id > 100:  # Safety limit; datasets rarely have >100 chunks
                        break
            except Exception as e:
                logger.warning(f"Could not delete rows for batch {batch_id}: {e}")

            # Delete batch registry entry
            query = f"""
                DELETE FROM {self.keyspace}.dataset_batches
                WHERE dataset_id = %s AND batch_date = %s AND batch_id = %s
                IF EXISTS
            """
            result = self.db.execute(query, [dataset_id, batch["batch_date"], batch_id])
            # Only one of two concurrent deletes may report success, or the
            # batch would be subtracted from the dataset totals twice
            if not result.was_applied:
                return False

            try:
                self._get_pagination_cache().invalidate_dataset(dataset_id)
            except Exception as e:
                logger.warning(f"Cache invalidation failed after deleting batch {batch_id}: {e}")

            logger.info(f"Deleted batch {batch_id} from dataset {dataset_id}")
            return True

        except Exception as e:
            logger.error(f"Failed to delete batch {batch_id}: {e}")
            raise DatabaseException(f"Failed to delete batch: {str(e)}")

    def delete_all_batches(self, dataset_id: UUID) -> int:
        """Delete all batches for a dataset (used on dataset deletion).

        Also invalidates the pagination cache (Mandatory #15) — harmless
        when called as part of full dataset teardown, and necessary for any
        other caller that bulk-deletes batches without deleting the dataset.
        """
        try:
            query = f"""
                SELECT batch_date, batch_id
                FROM {self.keyspace}.dataset_batches
                WHERE dataset_id = %s
            """
            rows = list(self.db.execute(query, [dataset_id]))

            for row in rows:
                self.db.execute(
                    f"""DELETE FROM {self.keyspace}.dataset_batches
                        WHERE dataset_id = %s AND batch_date = %s AND batch_id = %s""",
                    [dataset_id, row.batch_date, row.batch_id],
                )

            if rows:
                try:
                    self._get_pagination_cache().invalidate_dataset(dataset_id)
                except Exception as e:
                    logger.warning(f"Cache invalidation failed after deleting all batches for {dataset_id}: {e}")

            logger.info(f"Deleted {len(rows)} batches for dataset {dataset_id}")
            return len(rows)

        except Exception as e:
            logger.error(f"Failed to delete all batches for {dataset_id}: {e}")
            raise DatabaseException(f"Failed to delete all batches: {str(e)}")

    def count_batches(self, dataset_id: UUID) -> int:
        """Count total batches for a dataset.

        Same bug, same file family as SchemaService._get_latest_version
        (Mandatory #14): previously swallowed every exception into 0,
        making a transient Cassandra error indistinguishable from "no
        batches yet" and feeding a wrong total_batches into dataset
        metadata. Only an empty result means "no batches" now; a real
        infrastructure error propagates as a DatabaseException.
        """
        query = f"""
            SELECT COUNT(*) as cnt
            FROM {self.keyspace}.dataset_batches
            WHERE dataset_id = %s
        """
        try:
            row = self.db.execute(query, [dataset_id]).one()
        except Exception as e:
            raise DatabaseException(f"Failed to count batches for {dataset_id}: {e}")
        return row.cnt if row else 0

    # ── Internal helpers ─────────────────────────────────────────────

    @staticmethod
    def _row_to_dict(row) -> Dict[str, Any]:
        """Convert a Cassandra row to a dict."""
        return {
            "batch_id": row.batch_id,
            "batch_date": row.batch_date,
            "schema_version": row.schema_version,
            "row_count": row.row_count,
            "size_bytes": row.size_bytes,
            "file_format": row.file_format,
            "status": row.status,
            "uploaded_by": row.uploaded_by,
            "created_at": row.created_at,
        }

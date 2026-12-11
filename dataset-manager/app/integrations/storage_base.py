"""
Interface that every storage backend implements.
"""

from typing import BinaryIO, Optional, Protocol, Union


class StorageBackend(Protocol):
    """Structural type for storage backends (see storage_factory).

    A `file_key` is the identifier returned by `upload_file`, shaped like
    `{dataset_id}/raw/{timestamp}_{filename}`.
    """

    def ensure_bucket(self) -> None:
        """Create the underlying bucket/directory if missing. Idempotent."""
        ...

    def upload_file(
        self,
        file_obj: BinaryIO,
        dataset_id: str,
        filename: str,
        file_size: int,
        metadata: Optional[dict] = None,
    ) -> str:
        """Store a file and return its key."""
        ...

    def download_file(
        self, file_key: str, local_path: Optional[str] = None
    ) -> Union[str, BinaryIO]:
        """Return a readable stream, or `local_path` after saving there."""
        ...

    def delete_file(self, file_key: str) -> bool: ...

    def delete_dataset_files(self, dataset_id: str) -> int:
        """Delete every file of a dataset and return how many were deleted."""
        ...

    def get_file_size(self, file_key: str) -> int: ...

    def generate_presigned_url(self, file_key: str, expiration_hours: int = 24) -> str:
        """Return a time-limited HTTP(S) URL for the file, or "" on failure."""
        ...

    def archive_old_files(self, retention_days: int = 90) -> int: ...

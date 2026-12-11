"""
Download route behind the local storage backend's presigned URLs.

S3/MinIO serve their own presigned URLs; this is the equivalent for files on
the local filesystem. There is no login check: the signature in the URL is the
credential, exactly as with an S3 presigned URL.
"""

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from app.core.config import settings
from app.integrations.local_storage import DOWNLOAD_ROUTE, LocalStorageService
from app.integrations.storage_factory import get_storage_service

router = APIRouter(tags=["Files"])


@router.get(DOWNLOAD_ROUTE)
def download_signed_file(key: str, expires: int, signature: str):
    """Stream a file if the signed URL is valid and unexpired."""
    if settings.STORAGE_BACKEND.lower() != "local":
        raise HTTPException(status_code=404, detail="Not found")

    storage: LocalStorageService = get_storage_service()

    if not storage.verify_signature(key, expires, signature):
        raise HTTPException(status_code=403, detail="Invalid or expired link")

    path = storage.resolve_path(key)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    return FileResponse(
        path, filename=path.name, media_type="application/octet-stream"
    )

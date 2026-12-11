"""
S3 Storage Service for Dataset Manager
Manages file uploads/downloads to AWS S3 or MinIO (S3-compatible)
"""

import logging
import os
from typing import Iterator, Optional, BinaryIO, Union
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.exceptions import ConnectionError as BotoConnectionError
from datetime import datetime, timedelta

from app.monitoring.metrics import DatasetManagerMetrics
from app.utils.retry import with_retry

logger = logging.getLogger(__name__)


def _timed(operation: str):
    return DatasetManagerMetrics.s3_operation_duration_seconds.labels(
        operation=operation
    ).time()


class S3StorageService:
    """AWS S3 or MinIO storage management service"""

    def __init__(
        self,
        aws_access_key_id: Optional[str] = None,
        aws_secret_access_key: Optional[str] = None,
        region_name: Optional[str] = None,
        bucket_name: Optional[str] = None,
        endpoint_url: Optional[str] = None,
        use_ssl: bool = True,
        public_endpoint_url: Optional[str] = None,
    ):
        """`public_endpoint_url` is the address clients reach the storage at,
        when it differs from the one this process uses (e.g. inside Docker)."""
        self.aws_access_key_id = aws_access_key_id or os.getenv("AWS_ACCESS_KEY_ID")
        self.aws_secret_access_key = aws_secret_access_key or os.getenv(
            "AWS_SECRET_ACCESS_KEY"
        )
        self.region_name = region_name or os.getenv("AWS_REGION", "us-east-1")
        self.bucket_name = bucket_name or os.getenv(
            "S3_BUCKET_NAME", "dataset-manager-storage"
        )
        self.endpoint_url = endpoint_url  # For MinIO support
        self.public_endpoint_url = public_endpoint_url
        self.use_ssl = use_ssl

        self.s3_client = None
        self._public_client = None
        self._connect()

    def _connect(self):
        """Connect to S3 or MinIO"""
        try:
            client_kwargs = {
                "aws_access_key_id": self.aws_access_key_id,
                "aws_secret_access_key": self.aws_secret_access_key,
                "region_name": self.region_name,
                # Default is 60s, which stalls startup if the endpoint is down
                "config": Config(connect_timeout=5),
            }

            # Add endpoint URL for MinIO
            if self.endpoint_url:
                client_kwargs["endpoint_url"] = self.endpoint_url
                logger.info(f"Connecting to MinIO at: {self.endpoint_url}")

            self.s3_client = boto3.client("s3", **client_kwargs)

            # A URL's signature covers its host, so links for clients have to
            # be signed for the public address; rewriting them would break them
            if self.public_endpoint_url and self.public_endpoint_url != self.endpoint_url:
                self._public_client = boto3.client(
                    "s3",
                    **{**client_kwargs, "endpoint_url": self.public_endpoint_url},
                )
            logger.info(f"Created S3 client for bucket: {self.bucket_name}")
        except Exception as e:
            logger.error(f"Failed to connect to S3/MinIO: {str(e)}")
            raise

    def ensure_bucket(self) -> None:
        """Create the bucket if it doesn't exist. Safe to call repeatedly.

        Retries while the endpoint is unreachable; any other failure (such as
        access denied) raises at once.
        """
        with_retry(
            self._create_bucket_if_missing,
            attempts=3,
            max_total_wait=15,
            retry_on=(BotoConnectionError,),
            description=f"Reaching storage for bucket {self.bucket_name}",
        )

    def _create_bucket_if_missing(self) -> None:
        try:
            self.s3_client.head_bucket(Bucket=self.bucket_name)
            return
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") not in ("404", "NoSuchBucket"):
                raise

        create_kwargs = {"Bucket": self.bucket_name}
        # AWS requires the region to be spelled out anywhere but us-east-1
        if not self.endpoint_url and self.region_name != "us-east-1":
            create_kwargs["CreateBucketConfiguration"] = {
                "LocationConstraint": self.region_name
            }

        try:
            self.s3_client.create_bucket(**create_kwargs)
            logger.info(f"Created bucket: {self.bucket_name}")
        except ClientError as e:
            # Another process created it between the check and the create
            if e.response.get("Error", {}).get("Code") != "BucketAlreadyOwnedByYou":
                raise

    def _list_all_objects(self, prefix: str = "") -> Iterator[dict]:
        """Yield every object under `prefix`, following list_objects_v2's
        1000-key pages."""
        kwargs = {"Bucket": self.bucket_name, "Prefix": prefix}
        while True:
            response = self.s3_client.list_objects_v2(**kwargs)
            yield from response.get("Contents", [])
            if not response.get("IsTruncated"):
                return
            kwargs["ContinuationToken"] = response["NextContinuationToken"]

    def upload_file(
        self,
        file_obj: BinaryIO,
        dataset_id: str,
        filename: str,
        file_size: int,
        metadata: Optional[dict] = None,
    ) -> str:
        """
        Upload file to S3

        Args:
            file_obj: File object to upload
            dataset_id: Dataset ID
            filename: Original filename
            file_size: File size in bytes
            metadata: Optional metadata dict

        Returns:
            S3 object key/path
        """
        try:
            # Create S3 key
            s3_key = f"{dataset_id}/raw/{datetime.utcnow().isoformat()}_{filename}"

            # Prepare metadata
            extra_args = {
                "Metadata": {
                    "original-filename": filename,
                    "upload-timestamp": datetime.utcnow().isoformat(),
                    "file-size": str(file_size),
                },
            }

            # Only use encryption if not using a custom endpoint (MinIO) or if explicitly enabled
            if not self.endpoint_url:
                extra_args["ServerSideEncryption"] = "AES256"

            if metadata:
                extra_args["Metadata"].update({k: str(v) for k, v in metadata.items()})

            # Upload file
            with _timed("upload"):
                self.s3_client.upload_fileobj(
                    file_obj, self.bucket_name, s3_key, ExtraArgs=extra_args
                )
            DatasetManagerMetrics.s3_upload_bytes_total.inc(file_size)

            logger.info(f"Uploaded file to S3: s3://{self.bucket_name}/{s3_key}")
            return s3_key

        except ClientError as e:
            logger.error(f"S3 upload failed: {str(e)}")
            raise

    def download_file(
        self, file_key: str, local_path: Optional[str] = None
    ) -> Union[str, BinaryIO]:
        """
        Download file from S3

        Args:
            file_key: S3 object key
            local_path: Optional local path to save

        Returns:
            File object or local path
        """
        try:
            if local_path:
                with _timed("download"):
                    self.s3_client.download_file(
                        self.bucket_name, file_key, local_path
                    )
                if os.path.isfile(local_path):
                    DatasetManagerMetrics.s3_download_bytes_total.inc(
                        os.path.getsize(local_path)
                    )
                logger.info(f"Downloaded file from S3 to {local_path}")
                return local_path
            else:
                with _timed("download"):
                    obj = self.s3_client.get_object(
                        Bucket=self.bucket_name, Key=file_key
                    )
                # Counted when handed to the caller, who streams the body
                DatasetManagerMetrics.s3_download_bytes_total.inc(
                    obj.get("ContentLength", 0)
                )
                logger.info(f"Downloaded file from S3: {file_key}")
                return obj["Body"]

        except ClientError as e:
            logger.error(f"S3 download failed: {str(e)}")
            raise

    def delete_file(self, file_key: str) -> bool:
        """Delete file from S3"""
        try:
            with _timed("delete"):
                self.s3_client.delete_object(Bucket=self.bucket_name, Key=file_key)
            logger.info(f"Deleted file from S3: {file_key}")
            return True
        except ClientError as e:
            logger.error(f"S3 deletion failed: {str(e)}")
            return False

    def delete_dataset_files(self, dataset_id: str) -> int:
        """Delete all files for a dataset"""
        try:
            deleted_count = 0
            for obj in self._list_all_objects(f"{dataset_id}/"):
                self.s3_client.delete_object(Bucket=self.bucket_name, Key=obj["Key"])
                deleted_count += 1

            logger.info(f"Deleted {deleted_count} files for dataset {dataset_id}")
            return deleted_count

        except ClientError as e:
            logger.error(f"S3 batch deletion failed: {str(e)}")
            return 0

    def get_file_size(self, file_key: str) -> int:
        """Get file size from S3"""
        try:
            response = self.s3_client.head_object(Bucket=self.bucket_name, Key=file_key)
            return response["ContentLength"]
        except ClientError as e:
            logger.error(f"Failed to get file size: {str(e)}")
            return 0

    def generate_presigned_url(self, file_key: str, expiration_hours: int = 24) -> str:
        """
        Generate presigned URL for file access

        Args:
            file_key: S3 object key
            expiration_hours: URL expiration time in hours

        Returns:
            Presigned URL
        """
        try:
            # Signing happens locally; the public address is never contacted
            signer = self._public_client or self.s3_client
            url = signer.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.bucket_name, "Key": file_key},
                ExpiresIn=expiration_hours * 3600,
            )
            logger.info(f"Generated presigned URL for {file_key}")
            return url
        except ClientError as e:
            logger.error(f"Failed to generate presigned URL: {str(e)}")
            return ""

    def archive_old_files(self, retention_days: int = 90) -> int:
        """
        Archive files older than retention period

        Args:
            retention_days: Days to retain active files

        Returns:
            Number of archived files
        """
        try:
            cutoff_date = datetime.utcnow() - timedelta(days=retention_days)

            archived_count = 0
            for obj in self._list_all_objects():
                # Already-archived objects can't be copied again
                if obj.get("StorageClass") == "GLACIER":
                    continue
                if obj["LastModified"].replace(tzinfo=None) < cutoff_date:
                    # Move to archive storage class (Glacier)
                    self.s3_client.copy_object(
                        Bucket=self.bucket_name,
                        CopySource={"Bucket": self.bucket_name, "Key": obj["Key"]},
                        Key=obj["Key"],
                        StorageClass="GLACIER",
                    )
                    archived_count += 1

            logger.info(f"Archived {archived_count} files")
            return archived_count

        except ClientError as e:
            logger.error(f"Archival failed: {str(e)}")
            return 0

"""
Unit tests for the storage backends. No S3/MinIO needed — boto3 is mocked and
the local backend writes to a temp directory.
"""

import inspect
from io import BytesIO
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.files import router
from app.core.config import settings
from app.integrations.local_storage import LocalStorageService
from app.integrations.s3_storage import S3StorageService
from app.integrations.storage_base import StorageBackend
from app.integrations.storage_factory import get_storage_service


@pytest.fixture
def local(tmp_path):
    return LocalStorageService(base_path=str(tmp_path / "storage"))


@pytest.fixture
def s3():
    with patch("boto3.client"):
        service = S3StorageService(
            aws_access_key_id="key",
            aws_secret_access_key="secret",
            bucket_name="bucket",
        )
    service.s3_client = MagicMock()
    return service


def upload(storage, content=b"a,b\n1,2\n", name="data.csv"):
    return storage.upload_file(BytesIO(content), "ds-1", name, len(content))


def client_error(code):
    return ClientError({"Error": {"Code": code}}, "operation")


@pytest.mark.parametrize("backend", [LocalStorageService, S3StorageService])
def test_backend_matches_protocol(backend):
    """Same methods, parameter names and defaults as StorageBackend."""
    methods = {
        name: member
        for name, member in vars(StorageBackend).items()
        if inspect.isfunction(member) and not name.startswith("_")
    }
    assert len(methods) == 8

    for name, declared in methods.items():
        expected = inspect.signature(declared).parameters.values()
        actual = inspect.signature(getattr(backend, name)).parameters.values()
        assert [(p.name, p.default) for p in actual] == [
            (p.name, p.default) for p in expected
        ], name


class TestLocalStorage:
    def test_factory_returns_local_backend(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
        monkeypatch.setenv("LOCAL_STORAGE_PATH", str(tmp_path))

        assert isinstance(get_storage_service(), LocalStorageService)

    def test_upload_download_delete(self, local):
        key = upload(local)

        with local.download_file(key) as f:
            assert f.read() == b"a,b\n1,2\n"
        assert local.get_file_size(key) == 8
        assert local.delete_dataset_files("ds-1") == 1

    @pytest.mark.parametrize("key", ["../outside.txt", "ds/../../outside.txt", "", "."])
    def test_keys_cannot_escape_storage_directory(self, local, key):
        with pytest.raises(ValueError):
            local.resolve_path(key)

    @pytest.mark.parametrize(
        "name", ["../../../../outside.txt", "..\\..\\..\\outside.txt", "/etc/outside.txt"]
    )
    def test_filename_cannot_leave_dataset_folder(self, local, name):
        key = upload(local, name=name)

        folder = local.base_path.resolve() / "ds-1" / "raw"
        assert local.resolve_path(key).parent == folder
        assert key.endswith("_outside.txt")

    def test_empty_dataset_id_does_not_wipe_storage(self, local):
        key = upload(local)

        assert local.delete_dataset_files("") == 0
        assert local.get_file_size(key) == 8


class TestLocalPresignedUrl:
    @pytest.fixture
    def api(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
        monkeypatch.setenv("LOCAL_STORAGE_PATH", str(tmp_path))
        app = FastAPI()
        app.include_router(router)
        return TestClient(app), get_storage_service()

    @staticmethod
    def parts(url):
        split = urlsplit(url)
        return split.path, {k: v[0] for k, v in parse_qs(split.query).items()}

    def test_url_is_fetchable(self, api):
        client, storage = api
        url = storage.generate_presigned_url(upload(storage))

        assert url.startswith("http")
        response = client.get(url)
        assert response.status_code == 200
        assert response.content == b"a,b\n1,2\n"

    def test_expired_url_is_rejected(self, api):
        client, storage = api
        url = storage.generate_presigned_url(upload(storage), expiration_hours=-1)

        assert client.get(url).status_code == 403

    @pytest.mark.parametrize(
        "change",
        [
            {"key": "ds-1/raw/other.csv"},
            {"expires": "9999999999"},
            {"signature": "0" * 64},
            {"signature": "é"},
        ],
    )
    def test_tampered_url_is_rejected(self, api, change):
        client, storage = api
        path, params = self.parts(storage.generate_presigned_url(upload(storage)))

        assert client.get(path, params={**params, **change}).status_code == 403

    def test_deleted_file_returns_404(self, api):
        client, storage = api
        key = upload(storage)
        url = storage.generate_presigned_url(key)
        storage.delete_file(key)

        assert client.get(url).status_code == 404

    def test_route_is_disabled_for_other_backends(self, api, monkeypatch):
        client, storage = api
        url = storage.generate_presigned_url(upload(storage))
        monkeypatch.setattr(settings, "STORAGE_BACKEND", "minio")

        assert client.get(url).status_code == 404

    def test_missing_file_gets_no_url(self, local):
        assert local.generate_presigned_url("ds-1/raw/nope.csv") == ""


class TestS3Pagination:
    @staticmethod
    def two_pages(**extra):
        first = [{"Key": f"ds-1/{i}", **extra} for i in range(1000)]
        second = [{"Key": f"ds-1/{i}", **extra} for i in range(1000, 1500)]
        return [
            {"Contents": first, "IsTruncated": True, "NextContinuationToken": "t"},
            {"Contents": second, "IsTruncated": False},
        ]

    def test_delete_covers_every_page(self, s3):
        s3.s3_client.list_objects_v2.side_effect = self.two_pages()

        assert s3.delete_dataset_files("ds-1") == 1500
        second_call = s3.s3_client.list_objects_v2.call_args_list[1]
        assert second_call.kwargs["ContinuationToken"] == "t"

    def test_archive_covers_every_page(self, s3):
        from datetime import datetime

        s3.s3_client.list_objects_v2.side_effect = self.two_pages(
            LastModified=datetime(2000, 1, 1)
        )

        assert s3.archive_old_files() == 1500


class TestEnsureBucket:
    def test_constructor_does_not_create_bucket(self):
        with patch("boto3.client") as boto:
            S3StorageService(bucket_name="bucket")

        boto.return_value.create_bucket.assert_not_called()

    def test_existing_bucket_is_left_alone(self, s3):
        s3.ensure_bucket()

        s3.s3_client.create_bucket.assert_not_called()

    def test_missing_bucket_is_created(self, s3):
        s3.s3_client.head_bucket.side_effect = client_error("404")

        s3.ensure_bucket()

        s3.s3_client.create_bucket.assert_called_once_with(Bucket="bucket")

    def test_access_denied_raises_without_creating(self, s3):
        s3.s3_client.head_bucket.side_effect = client_error("403")

        with pytest.raises(ClientError):
            s3.ensure_bucket()
        s3.s3_client.create_bucket.assert_not_called()

    def test_unreachable_endpoint_is_retried(self, s3):
        s3.s3_client.head_bucket.side_effect = [
            EndpointConnectionError(endpoint_url="http://minio:9000"),
            {},
        ]

        with patch("app.utils.retry.time.sleep"):
            s3.ensure_bucket()

        assert s3.s3_client.head_bucket.call_count == 2


@pytest.mark.parametrize(
    "public, expected_host",
    [
        ("http://localhost:9000", "http://localhost:9000/"),
        (None, "http://minio:9000/"),
    ],
)
def test_presigned_url_uses_the_public_address_when_set(public, expected_host):
    from app.integrations.s3_storage import S3StorageService

    service = S3StorageService(
        aws_access_key_id="key",
        aws_secret_access_key="secret",
        bucket_name="bucket",
        endpoint_url="http://minio:9000",
        public_endpoint_url=public,
    )

    # Signing is local, so no server is needed
    assert service.generate_presigned_url("d/raw/a.csv").startswith(expected_host)
    # The API itself still talks to the internal address
    assert service.s3_client.meta.endpoint_url == "http://minio:9000"

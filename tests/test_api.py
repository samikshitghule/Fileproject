"""API and backend unit tests using local storage and mocked AWS clients."""

from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
import pytest

from app.backends import DynamoTaskRepository, S3AttachmentStorage, StorageError
from app.config import Settings
from app.main import create_app


@pytest.fixture()
def client(tmp_path: Path) -> TestClient:
    """Provide an isolated TestClient backed by a temporary local directory."""
    settings = Settings(
        storage_mode="local",
        aws_region="ap-south-1",
        s3_bucket_name="test-bucket",
        dynamodb_table_name="Tasks",
        aws_endpoint_url=None,
        presigned_url_expiry=60,
        max_upload_bytes=1024,
        local_data_dir=str(tmp_path),
        log_level="WARNING",
    )
    return TestClient(create_app(settings))


def test_health_check(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "storage_mode": "local",
        "region": "ap-south-1",
    }


def test_task_crud_lifecycle(client: TestClient) -> None:
    created = client.post(
        "/tasks",
        json={"title": "Setup EC2 VPC", "description": "Create public subnet", "status": "todo"},
    )
    assert created.status_code == 201
    task = created.json()
    task_id = task["task_id"]
    assert task["title"] == "Setup EC2 VPC"
    assert task["status"] == "todo"

    listed = client.get("/tasks")
    assert listed.status_code == 200
    assert len(listed.json()) == 1

    fetched = client.get(f"/tasks/{task_id}")
    assert fetched.status_code == 200
    assert fetched.json()["task_id"] == task_id

    updated = client.patch(f"/tasks/{task_id}", json={"status": "done"})
    assert updated.status_code == 200
    assert updated.json()["status"] == "done"

    deleted = client.delete(f"/tasks/{task_id}")
    assert deleted.status_code == 204
    assert client.get(f"/tasks/{task_id}").status_code == 404


def test_attachment_upload_and_download(client: TestClient) -> None:
    created = client.post("/tasks", json={"title": "Upload architecture PDF"})
    task_id = created.json()["task_id"]

    upload = client.post(
        f"/tasks/{task_id}/attachment",
        files={"file": ("../secret/diagram.pdf", b"%PDF-1.4 sample", "application/pdf")},
    )
    assert upload.status_code == 200
    attachment = upload.json()["attachment"]
    assert attachment["filename"] == "diagram.pdf"
    assert attachment["s3_key"] == f"tasks/{task_id}/diagram.pdf"
    assert attachment["size_bytes"] == 15

    url_resp = client.get(f"/tasks/{task_id}/attachment")
    assert url_resp.status_code == 200
    download_url = url_resp.json()["download_url"]
    assert download_url.endswith(f"tasks/{task_id}/diagram.pdf")

    downloaded = client.get(download_url)
    assert downloaded.status_code == 200
    assert downloaded.content == b"%PDF-1.4 sample"


def test_attachment_validation_errors(client: TestClient) -> None:
    created = client.post("/tasks", json={"title": "Validation check"})
    task_id = created.json()["task_id"]

    bad_type = client.post(
        f"/tasks/{task_id}/attachment",
        files={"file": ("script.exe", b"mz", "application/x-msdownload")},
    )
    assert bad_type.status_code == 415

    empty_file = client.post(
        f"/tasks/{task_id}/attachment",
        files={"file": ("empty.txt", b"", "text/plain")},
    )
    assert empty_file.status_code == 400

    too_large = client.post(
        f"/tasks/{task_id}/attachment",
        files={"file": ("big.txt", b"a" * 2048, "text/plain")},
    )
    assert too_large.status_code == 413


def test_aws_backends_handle_decimal_and_client_errors() -> None:
    settings = Settings(
        storage_mode="aws",
        aws_region="ap-south-1",
        s3_bucket_name="demo-bucket",
        dynamodb_table_name="Tasks",
        aws_endpoint_url=None,
        presigned_url_expiry=60,
        max_upload_bytes=1024,
        local_data_dir=".local_data",
        log_level="WARNING",
    )

    mock_table = MagicMock()
    mock_table.get_item.return_value = {
        "Item": {
            "task_id": "abc",
            "title": "Test",
            "description": "",
            "status": "todo",
            "created_at": "2026-12-02T00:00:00+00:00",
            "updated_at": "2026-12-02T00:00:00+00:00",
            "attachment": {
                "s3_key": "tasks/abc/doc.pdf",
                "filename": "doc.pdf",
                "content_type": "application/pdf",
                "size_bytes": Decimal("42"),
                "uploaded_at": "2026-12-02T00:00:00+00:00",
            },
        }
    }

    with patch("app.backends.boto3.resource") as mock_res:
        mock_res.return_value.Table.return_value = mock_table
        repo = DynamoTaskRepository(settings)
        task = repo.get("abc")
        assert task is not None
        assert task.attachment is not None
        assert task.attachment.size_bytes == 42

    mock_s3 = MagicMock()
    mock_s3.put_object.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "Access Denied"}},
        "PutObject",
    )
    with patch("app.backends.boto3.client", return_value=mock_s3):
        s3_storage = S3AttachmentStorage(settings)
        with pytest.raises(StorageError, match="Failed to upload file to S3"):
            s3_storage.upload("tasks/abc/doc.pdf", b"hello", "text/plain")

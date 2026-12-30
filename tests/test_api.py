"""API, security, UI, and backend unit tests using local storage and mocked AWS clients."""

from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
import pytest

from app.backends import (
    DynamoTaskRepository,
    LocalAttachmentStorage,
    S3AttachmentStorage,
    StorageError,
)
from app.config import Settings
from app.main import create_app


def _make_local_settings(tmp_path: Path, api_key: str | None = None) -> Settings:
    return Settings(
        storage_mode="local",
        aws_region="ap-south-1",
        s3_bucket_name="test-bucket",
        dynamodb_table_name="Tasks",
        aws_endpoint_url=None,
        presigned_url_expiry=60,
        max_upload_bytes=1024,
        local_data_dir=str(tmp_path),
        log_level="WARNING",
        api_key=api_key,
    )


@pytest.fixture()
def client(tmp_path: Path) -> TestClient:
    """Provide an isolated TestClient backed by a temporary local directory."""
    return TestClient(create_app(_make_local_settings(tmp_path)))


def test_ui_health_and_readiness(client: TestClient) -> None:
    ui = client.get("/")
    assert ui.status_code == 200
    assert "Task &amp; File Attachment Tracker" in ui.text

    health = client.get("/health")
    assert health.status_code == 200
    assert health.headers["X-Request-ID"]
    assert health.json() == {
        "status": "ok",
        "storage_mode": "local",
        "region": "ap-south-1",
        "auth_required": False,
    }

    ready = client.get("/ready")
    assert ready.status_code == 200
    assert ready.json() == {"status": "ready"}


def test_api_key_authentication(tmp_path: Path) -> None:
    authed_client = TestClient(create_app(_make_local_settings(tmp_path, api_key="secret-123")))

    assert authed_client.get("/health").json()["auth_required"] is True
    assert authed_client.get("/tasks").status_code == 401
    assert authed_client.get("/tasks", headers={"X-API-Key": "wrong"}).status_code == 401

    ok = authed_client.get("/tasks", headers={"X-API-Key": "secret-123"})
    assert ok.status_code == 200

    bearer_ok = authed_client.get("/tasks", headers={"Authorization": "Bearer secret-123"})
    assert bearer_ok.status_code == 200


def test_task_crud_and_filtering(client: TestClient) -> None:
    t1 = client.post(
        "/tasks",
        json={"title": "Setup EC2 VPC", "description": "Create public subnet", "status": "todo"},
    )
    assert t1.status_code == 201
    task_id = t1.json()["task_id"]

    t2 = client.post("/tasks", json={"title": "Configure Nginx", "status": "done"})
    assert t2.status_code == 201

    all_tasks = client.get("/tasks")
    assert all_tasks.status_code == 200
    assert len(all_tasks.json()) == 2

    done_only = client.get("/tasks?status=done")
    assert done_only.status_code == 200
    assert len(done_only.json()) == 1
    assert done_only.json()[0]["title"] == "Configure Nginx"

    updated = client.patch(f"/tasks/{task_id}", json={"status": "done"})
    assert updated.status_code == 200
    assert updated.json()["status"] == "done"

    deleted = client.delete(f"/tasks/{task_id}")
    assert deleted.status_code == 204
    assert client.get(f"/tasks/{task_id}").status_code == 404


def test_attachment_upload_replace_download_and_detach(client: TestClient, tmp_path: Path) -> None:
    created = client.post("/tasks", json={"title": "Upload architecture PDF"})
    task_id = created.json()["task_id"]

    first = client.post(
        f"/tasks/{task_id}/attachment",
        files={"file": ("../secret/diagram.pdf", b"%PDF-1.4 sample", "application/pdf")},
    )
    assert first.status_code == 200
    first_att = first.json()["attachment"]
    assert first_att["filename"] == "diagram.pdf"
    assert first_att["s3_key"].startswith(f"tasks/{task_id}/")
    assert first_att["s3_key"].endswith("_diagram.pdf")
    assert (tmp_path / "uploads" / first_att["s3_key"]).exists()

    # Replace with a PNG; old PDF file should be deleted from storage.
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    second = client.post(
        f"/tasks/{task_id}/attachment",
        files={"file": ("arch.png", png_bytes, "image/png")},
    )
    assert second.status_code == 200
    second_att = second.json()["attachment"]
    assert not (tmp_path / "uploads" / first_att["s3_key"]).exists()
    assert (tmp_path / "uploads" / second_att["s3_key"]).exists()

    url_resp = client.get(f"/tasks/{task_id}/attachment")
    assert url_resp.status_code == 200
    download_url = url_resp.json()["download_url"]

    downloaded = client.get(download_url)
    assert downloaded.status_code == 200
    assert downloaded.content == png_bytes
    assert downloaded.headers["X-Content-Type-Options"] == "nosniff"
    assert "attachment;" in downloaded.headers["Content-Disposition"]

    detached = client.delete(f"/tasks/{task_id}/attachment")
    assert detached.status_code == 200
    assert detached.json()["attachment"] is None
    assert not (tmp_path / "uploads" / second_att["s3_key"]).exists()


def test_attachment_validation_and_signature_checks(client: TestClient) -> None:
    created = client.post("/tasks", json={"title": "Validation check"})
    task_id = created.json()["task_id"]

    bad_type = client.post(
        f"/tasks/{task_id}/attachment",
        files={"file": ("script.exe", b"mz", "application/x-msdownload")},
    )
    assert bad_type.status_code == 415

    spoofed_pdf = client.post(
        f"/tasks/{task_id}/attachment",
        files={"file": ("fake.pdf", b"MZ-not-a-pdf", "application/pdf")},
    )
    assert spoofed_pdf.status_code == 415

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


def test_local_path_containment_blocks_sibling_prefix(tmp_path: Path) -> None:
    storage = LocalAttachmentStorage(tmp_path)
    sibling = tmp_path / "uploads-evil"
    sibling.mkdir(parents=True, exist_ok=True)
    (sibling / "secret.txt").write_bytes(b"secret")

    with pytest.raises(StorageError, match="Invalid attachment key path"):
        storage.read_bytes("../uploads-evil/secret.txt")


def test_aws_backends_and_error_masking() -> None:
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
        {"Error": {"Code": "AccessDenied", "Message": "Sensitive IAM ARN"}},
        "PutObject",
    )
    with patch("app.backends.boto3.client", return_value=mock_s3):
        s3_storage = S3AttachmentStorage(settings)
        with pytest.raises(StorageError, match="Failed to upload file to S3"):
            s3_storage.upload("tasks/abc/doc.pdf", b"%PDF-1.4", "application/pdf")


def test_502_masks_internal_error_and_compensates_orphan_upload(tmp_path: Path) -> None:
    app = create_app(_make_local_settings(tmp_path))
    test_client = TestClient(app)
    created = test_client.post("/tasks", json={"title": "Compensating test"}).json()
    task_id = created["task_id"]

    with patch.object(app.state.repo, "attach_file", side_effect=StorageError("internal table ARN leak")):
        resp = test_client.post(
            f"/tasks/{task_id}/attachment",
            files={"file": ("doc.pdf", b"%PDF-1.4 valid", "application/pdf")},
        )
        assert resp.status_code == 502
        detail = resp.json()["detail"]
        assert "internal table ARN leak" not in detail
        assert "Reference ID:" in detail
        assert resp.headers["X-Request-ID"] in detail

    # Compensating delete should leave zero orphan files under uploads/tasks/{task_id}
    task_dir = tmp_path / "uploads" / "tasks" / task_id
    assert not task_dir.exists() or list(task_dir.iterdir()) == []

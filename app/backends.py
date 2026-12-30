"""Storage backends for DynamoDB/S3 (AWS) and local disk (offline dev/tests)."""

from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import re
import threading
from typing import Protocol
from uuid import uuid4

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import BotoCoreError, ClientError

from app.config import Settings
from app.models import AttachmentMetadata, TaskCreate, TaskResponse, TaskStatus, TaskUpdate

logger = logging.getLogger(__name__)

SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
MAX_LOCAL_KEY_LEN = 240


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def sanitize_filename(filename: str) -> str:
    """Strip directory paths and unsafe characters from an uploaded filename."""
    base = Path(filename).name.strip() or "attachment.bin"
    cleaned = SAFE_FILENAME_RE.sub("_", base).lstrip(".")
    return (cleaned or "attachment.bin")[:120]


def validate_file_signature(content: bytes, declared_type: str) -> bool:
    """Verify file magic bytes/encoding match the declared MIME type."""
    if declared_type == "application/pdf":
        return content.startswith(b"%PDF-")
    if declared_type == "image/png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if declared_type == "image/jpeg":
        return content.startswith(b"\xff\xd8\xff")
    if declared_type == "text/plain":
        if b"\x00" in content:
            return False
        try:
            content.decode("utf-8")
            return True
        except UnicodeDecodeError:
            return False
    return False


def _normalize_item(item: dict) -> TaskResponse:
    """Convert raw DynamoDB/JSON dictionary values into a validated TaskResponse."""
    attachment = item.get("attachment")
    if isinstance(attachment, dict):
        attachment = {
            **attachment,
            "size_bytes": int(attachment["size_bytes"]),
        }
    return TaskResponse.model_validate({**item, "attachment": attachment})


class StorageError(RuntimeError):
    """Raised when a backend storage operation fails."""


class TaskRepository(Protocol):
    """Persistence contract for task metadata."""

    def create(self, payload: TaskCreate) -> TaskResponse: ...
    def list_all(self, status_filter: TaskStatus | None = None, limit: int = 50) -> list[TaskResponse]: ...
    def get(self, task_id: str) -> TaskResponse | None: ...
    def update(self, task_id: str, payload: TaskUpdate) -> TaskResponse | None: ...
    def attach_file(self, task_id: str, metadata: AttachmentMetadata) -> TaskResponse | None: ...
    def detach_file(self, task_id: str) -> TaskResponse | None: ...
    def delete(self, task_id: str) -> bool: ...
    def check_ready(self) -> None: ...


class AttachmentStorage(Protocol):
    """Blob storage contract for task file attachments."""

    def upload(self, key: str, content: bytes, content_type: str) -> None: ...
    def get_download_url(self, key: str, expires_in: int) -> str: ...
    def delete(self, key: str) -> None: ...
    def check_ready(self) -> None: ...


class DynamoTaskRepository:
    """Stores task items in Amazon DynamoDB."""

    def __init__(self, settings: Settings) -> None:
        resource = boto3.resource(
            "dynamodb",
            region_name=settings.aws_region,
            endpoint_url=settings.aws_endpoint_url,
        )
        self._table = resource.Table(settings.dynamodb_table_name)
        self._client = resource.meta.client
        self._table_name = settings.dynamodb_table_name

    def create(self, payload: TaskCreate) -> TaskResponse:
        now = utc_now_iso()
        item = {
            "task_id": str(uuid4()),
            "title": payload.title,
            "description": payload.description,
            "status": payload.status.value,
            "created_at": now,
            "updated_at": now,
        }
        try:
            self._table.put_item(Item=item)
        except (ClientError, BotoCoreError) as exc:
            logger.exception("DynamoDB put_item failed")
            raise StorageError("DynamoDB put_item failed") from exc
        return _normalize_item(item)

    def list_all(self, status_filter: TaskStatus | None = None, limit: int = 50) -> list[TaskResponse]:
        items: list[dict] = []
        scan_kwargs: dict = {"Limit": max(limit, 1)}
        if status_filter is not None:
            scan_kwargs["FilterExpression"] = Attr("status").eq(status_filter.value)

        try:
            response = self._table.scan(**scan_kwargs)
            items.extend(response.get("Items", []))
            while "LastEvaluatedKey" in response and len(items) < limit:
                scan_kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]
                response = self._table.scan(**scan_kwargs)
                items.extend(response.get("Items", []))
        except (ClientError, BotoCoreError) as exc:
            logger.exception("DynamoDB scan failed")
            raise StorageError("DynamoDB scan failed") from exc

        tasks = [_normalize_item(item) for item in items]
        return sorted(tasks, key=lambda t: t.created_at, reverse=True)[:limit]

    def get(self, task_id: str) -> TaskResponse | None:
        try:
            response = self._table.get_item(Key={"task_id": task_id})
        except (ClientError, BotoCoreError) as exc:
            logger.exception("DynamoDB get_item failed for task_id=%s", task_id)
            raise StorageError("DynamoDB get_item failed") from exc
        item = response.get("Item")
        return _normalize_item(item) if item else None

    def update(self, task_id: str, payload: TaskUpdate) -> TaskResponse | None:
        updates: dict[str, object] = {"updated_at": utc_now_iso()}
        if payload.title is not None:
            updates["title"] = payload.title
        if payload.description is not None:
            updates["description"] = payload.description
        if payload.status is not None:
            updates["status"] = payload.status.value

        expr_parts = [f"#{k} = :{k}" for k in updates]
        names = {f"#{k}": k for k in updates}
        values = {f":{k}": v for k, v in updates.items()}

        try:
            response = self._table.update_item(
                Key={"task_id": task_id},
                UpdateExpression="SET " + ", ".join(expr_parts),
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
                ConditionExpression="attribute_exists(task_id)",
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return None
            logger.exception("DynamoDB update_item failed for task_id=%s", task_id)
            raise StorageError("DynamoDB update_item failed") from exc
        except BotoCoreError as exc:
            logger.exception("DynamoDB update_item failed for task_id=%s", task_id)
            raise StorageError("DynamoDB update_item failed") from exc

        return _normalize_item(response["Attributes"])

    def attach_file(self, task_id: str, metadata: AttachmentMetadata) -> TaskResponse | None:
        attachment_dict = metadata.model_dump()
        attachment_dict["size_bytes"] = Decimal(attachment_dict["size_bytes"])
        try:
            response = self._table.update_item(
                Key={"task_id": task_id},
                UpdateExpression="SET #att = :att, #upd = :upd",
                ExpressionAttributeNames={"#att": "attachment", "#upd": "updated_at"},
                ExpressionAttributeValues={":att": attachment_dict, ":upd": utc_now_iso()},
                ConditionExpression="attribute_exists(task_id)",
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return None
            logger.exception("DynamoDB attach_file failed for task_id=%s", task_id)
            raise StorageError("DynamoDB attach_file failed") from exc
        except BotoCoreError as exc:
            logger.exception("DynamoDB attach_file failed for task_id=%s", task_id)
            raise StorageError("DynamoDB attach_file failed") from exc

        return _normalize_item(response["Attributes"])

    def detach_file(self, task_id: str) -> TaskResponse | None:
        try:
            response = self._table.update_item(
                Key={"task_id": task_id},
                UpdateExpression="REMOVE #att SET #upd = :upd",
                ExpressionAttributeNames={"#att": "attachment", "#upd": "updated_at"},
                ExpressionAttributeValues={":upd": utc_now_iso()},
                ConditionExpression="attribute_exists(task_id)",
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return None
            logger.exception("DynamoDB detach_file failed for task_id=%s", task_id)
            raise StorageError("DynamoDB detach_file failed") from exc
        except BotoCoreError as exc:
            logger.exception("DynamoDB detach_file failed for task_id=%s", task_id)
            raise StorageError("DynamoDB detach_file failed") from exc

        return _normalize_item(response["Attributes"])

    def delete(self, task_id: str) -> bool:
        try:
            response = self._table.delete_item(
                Key={"task_id": task_id},
                ReturnValues="ALL_OLD",
            )
        except (ClientError, BotoCoreError) as exc:
            logger.exception("DynamoDB delete_item failed for task_id=%s", task_id)
            raise StorageError("DynamoDB delete_item failed") from exc
        return "Attributes" in response

    def check_ready(self) -> None:
        try:
            self._client.describe_table(TableName=self._table_name)
        except (ClientError, BotoCoreError) as exc:
            logger.exception("DynamoDB readiness check failed")
            raise StorageError("DynamoDB readiness check failed") from exc


class S3AttachmentStorage:
    """Stores task attachments in a private Amazon S3 bucket."""

    def __init__(self, settings: Settings) -> None:
        self._bucket = settings.s3_bucket_name
        self._client = boto3.client(
            "s3",
            region_name=settings.aws_region,
            endpoint_url=settings.aws_endpoint_url,
        )

    def upload(self, key: str, content: bytes, content_type: str) -> None:
        try:
            self._client.put_object(
                Bucket=self._bucket,
                Key=key,
                Body=content,
                ContentType=content_type,
            )
        except (ClientError, BotoCoreError) as exc:
            logger.exception("S3 put_object failed for key=%s", key)
            raise StorageError("Failed to upload file to S3") from exc

    def get_download_url(self, key: str, expires_in: int) -> str:
        try:
            return self._client.generate_presigned_url(
                ClientMethod="get_object",
                Params={"Bucket": self._bucket, "Key": key},
                ExpiresIn=expires_in,
            )
        except (ClientError, BotoCoreError) as exc:
            logger.exception("S3 generate_presigned_url failed for key=%s", key)
            raise StorageError("Failed to generate S3 presigned URL") from exc

    def delete(self, key: str) -> None:
        try:
            self._client.delete_object(Bucket=self._bucket, Key=key)
        except (ClientError, BotoCoreError) as exc:
            logger.exception("S3 delete_object failed for key=%s", key)
            raise StorageError("Failed to delete file from S3") from exc

    def check_ready(self) -> None:
        try:
            self._client.head_bucket(Bucket=self._bucket)
        except (ClientError, BotoCoreError) as exc:
            logger.exception("S3 readiness check failed for bucket=%s", self._bucket)
            raise StorageError("S3 readiness check failed") from exc


class LocalTaskRepository:
    """Thread-safe JSON-backed task repository for offline local development and tests."""

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = data_dir
        self._db_file = data_dir / "tasks.json"
        self._lock = threading.Lock()
        data_dir.mkdir(parents=True, exist_ok=True)
        if not self._db_file.exists():
            self._write_all({})

    def _read_all(self) -> dict[str, dict]:
        return json.loads(self._db_file.read_text(encoding="utf-8"))

    def _write_all(self, data: dict[str, dict]) -> None:
        tmp_file = self._db_file.with_suffix(".json.tmp")
        tmp_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp_file, self._db_file)

    def create(self, payload: TaskCreate) -> TaskResponse:
        now = utc_now_iso()
        task_id = str(uuid4())
        item = {
            "task_id": task_id,
            "title": payload.title,
            "description": payload.description,
            "status": payload.status.value,
            "created_at": now,
            "updated_at": now,
            "attachment": None,
        }
        with self._lock:
            data = self._read_all()
            data[task_id] = item
            self._write_all(data)
        return _normalize_item(item)

    def list_all(self, status_filter: TaskStatus | None = None, limit: int = 50) -> list[TaskResponse]:
        with self._lock:
            data = self._read_all()
        tasks = [_normalize_item(item) for item in data.values()]
        if status_filter is not None:
            tasks = [t for t in tasks if t.status == status_filter]
        return sorted(tasks, key=lambda t: t.created_at, reverse=True)[:limit]

    def get(self, task_id: str) -> TaskResponse | None:
        with self._lock:
            item = self._read_all().get(task_id)
        return _normalize_item(item) if item else None

    def update(self, task_id: str, payload: TaskUpdate) -> TaskResponse | None:
        with self._lock:
            data = self._read_all()
            item = data.get(task_id)
            if not item:
                return None
            if payload.title is not None:
                item["title"] = payload.title
            if payload.description is not None:
                item["description"] = payload.description
            if payload.status is not None:
                item["status"] = payload.status.value
            item["updated_at"] = utc_now_iso()
            self._write_all(data)
            return _normalize_item(item)

    def attach_file(self, task_id: str, metadata: AttachmentMetadata) -> TaskResponse | None:
        with self._lock:
            data = self._read_all()
            item = data.get(task_id)
            if not item:
                return None
            item["attachment"] = metadata.model_dump()
            item["updated_at"] = utc_now_iso()
            self._write_all(data)
            return _normalize_item(item)

    def detach_file(self, task_id: str) -> TaskResponse | None:
        with self._lock:
            data = self._read_all()
            item = data.get(task_id)
            if not item:
                return None
            item["attachment"] = None
            item["updated_at"] = utc_now_iso()
            self._write_all(data)
            return _normalize_item(item)

    def delete(self, task_id: str) -> bool:
        with self._lock:
            data = self._read_all()
            if task_id not in data:
                return False
            del data[task_id]
            self._write_all(data)
            return True

    def check_ready(self) -> None:
        if not self._data_dir.is_dir() or not self._db_file.exists():
            raise StorageError("Local data directory is not initialized")


class LocalAttachmentStorage:
    """Disk-backed attachment storage mirroring S3 key paths for local dev."""

    def __init__(self, data_dir: Path) -> None:
        self._uploads_dir = (data_dir / "uploads").resolve()
        self._uploads_dir.mkdir(parents=True, exist_ok=True)

    def _resolve_key(self, key: str) -> Path:
        if not key or len(key) > MAX_LOCAL_KEY_LEN:
            raise StorageError("Invalid attachment key")
        target = (self._uploads_dir / key).resolve()
        if target == self._uploads_dir or not target.is_relative_to(self._uploads_dir):
            raise StorageError("Invalid attachment key path")
        return target

    def upload(self, key: str, content: bytes, content_type: str) -> None:
        target = self._resolve_key(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    def get_download_url(self, key: str, expires_in: int) -> str:
        return f"/local-files/{key}"

    def read_bytes(self, key: str) -> bytes | None:
        target = self._resolve_key(key)
        return target.read_bytes() if target.exists() and target.is_file() else None

    def delete(self, key: str) -> None:
        target = self._resolve_key(key)
        if target.exists() and target.is_file():
            target.unlink()

    def check_ready(self) -> None:
        if not self._uploads_dir.is_dir():
            raise StorageError("Local uploads directory is unavailable")


def build_backends(settings: Settings) -> tuple[TaskRepository, AttachmentStorage]:
    """Instantiate the configured repository and attachment storage backends."""
    if settings.storage_mode == "local":
        base_dir = Path(settings.local_data_dir)
        return LocalTaskRepository(base_dir), LocalAttachmentStorage(base_dir)
    return DynamoTaskRepository(settings), S3AttachmentStorage(settings)

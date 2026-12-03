"""FastAPI route definitions for tasks, attachments, and health checks."""

import logging
from fastapi import APIRouter, File, HTTPException, Request, UploadFile, status
from fastapi.responses import Response

from app.backends import LocalAttachmentStorage, StorageError, sanitize_filename, utc_now_iso
from app.models import (
    AttachmentMetadata,
    AttachmentUrlResponse,
    TaskCreate,
    TaskResponse,
    TaskUpdate,
)

logger = logging.getLogger(__name__)
router = APIRouter()

ALLOWED_CONTENT_TYPES = {
    "application/pdf",
    "image/png",
    "image/jpeg",
    "text/plain",
}


def _get_services(request: Request):
    return (
        request.app.state.settings,
        request.app.state.repo,
        request.app.state.storage,
    )


@router.get("/health", tags=["system"])
def health_check(request: Request) -> dict[str, str]:
    """Liveness check showing active storage mode."""
    settings, _, _ = _get_services(request)
    return {
        "status": "ok",
        "storage_mode": settings.storage_mode,
        "region": settings.aws_region,
    }


@router.post("/tasks", response_model=TaskResponse, status_code=status.HTTP_201_CREATED, tags=["tasks"])
def create_task(payload: TaskCreate, request: Request) -> TaskResponse:
    """Create a new task item in DynamoDB (or local store)."""
    _, repo, _ = _get_services(request)
    try:
        return repo.create(payload)
    except StorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/tasks", response_model=list[TaskResponse], tags=["tasks"])
def list_tasks(request: Request) -> list[TaskResponse]:
    """List all tasks ordered from newest to oldest."""
    _, repo, _ = _get_services(request)
    try:
        return repo.list_all()
    except StorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/tasks/{task_id}", response_model=TaskResponse, tags=["tasks"])
def get_task(task_id: str, request: Request) -> TaskResponse:
    """Fetch a single task by its ID."""
    _, repo, _ = _get_services(request)
    try:
        task = repo.get(task_id)
    except StorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@router.patch("/tasks/{task_id}", response_model=TaskResponse, tags=["tasks"])
def update_task(task_id: str, payload: TaskUpdate, request: Request) -> TaskResponse:
    """Update a task's title, description, or status."""
    _, repo, _ = _get_services(request)
    if payload.title is None and payload.description is None and payload.status is None:
        raise HTTPException(status_code=400, detail="Provide at least one field to update")
    try:
        task = repo.update(task_id, payload)
    except StorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@router.delete("/tasks/{task_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["tasks"])
def delete_task(task_id: str, request: Request) -> Response:
    """Delete a task and clean up any linked attachment object."""
    _, repo, storage = _get_services(request)
    try:
        existing = repo.get(task_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Task not found")
        if existing.attachment:
            storage.delete(existing.attachment.s3_key)
        repo.delete(task_id)
    except StorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/tasks/{task_id}/attachment", response_model=TaskResponse, tags=["attachments"])
async def upload_attachment(
    task_id: str,
    request: Request,
    file: UploadFile = File(...),
) -> TaskResponse:
    """Upload a PDF, image, or text attachment to private S3 and link it to the task."""
    settings, repo, storage = _get_services(request)

    try:
        task = repo.get(task_id)
    except StorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    content_type = file.content_type or "application/octet-stream"
    if content_type not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported file type '{content_type}'. Allowed: {sorted(ALLOWED_CONTENT_TYPES)}",
        )

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")
    if len(content) > settings.max_upload_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"File exceeds max allowed size of {settings.max_upload_bytes} bytes",
        )

    safe_name = sanitize_filename(file.filename or "attachment.bin")
    s3_key = f"tasks/{task_id}/{safe_name}"

    try:
        storage.upload(s3_key, content, content_type)
        metadata = AttachmentMetadata(
            s3_key=s3_key,
            filename=safe_name,
            content_type=content_type,
            size_bytes=len(content),
            uploaded_at=utc_now_iso(),
        )
        updated = repo.attach_file(task_id, metadata)
    except StorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    if not updated:
        raise HTTPException(status_code=404, detail="Task not found")
    return updated


@router.get("/tasks/{task_id}/attachment", response_model=AttachmentUrlResponse, tags=["attachments"])
def get_attachment_download_url(task_id: str, request: Request) -> AttachmentUrlResponse:
    """Generate a short-lived S3 presigned URL (or local download path) for the attachment."""
    settings, repo, storage = _get_services(request)
    try:
        task = repo.get(task_id)
    except StorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if not task.attachment:
        raise HTTPException(status_code=404, detail="Task has no attachment")

    try:
        url = storage.get_download_url(
            task.attachment.s3_key,
            expires_in=settings.presigned_url_expiry,
        )
    except StorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return AttachmentUrlResponse(
        task_id=task.task_id,
        filename=task.attachment.filename,
        download_url=url,
        expires_in_seconds=settings.presigned_url_expiry,
    )


@router.get("/local-files/{key:path}", include_in_schema=False)
def download_local_file(key: str, request: Request) -> Response:
    """Serve uploaded bytes only when running in local offline mode."""
    _, _, storage = _get_services(request)
    if not isinstance(storage, LocalAttachmentStorage):
        raise HTTPException(status_code=404, detail="Not available in AWS mode")
    data = storage.read_bytes(key)
    if data is None:
        raise HTTPException(status_code=404, detail="File not found")
    return Response(content=data, media_type="application/octet-stream")

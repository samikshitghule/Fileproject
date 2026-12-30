"""FastAPI route definitions for UI, tasks, attachments, and health/readiness checks."""

import logging
from pathlib import Path
import secrets
from uuid import uuid4

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import HTMLResponse, Response

from app.backends import (
    LocalAttachmentStorage,
    StorageError,
    sanitize_filename,
    utc_now_iso,
    validate_file_signature,
)
from app.models import (
    AttachmentMetadata,
    AttachmentUrlResponse,
    TaskCreate,
    TaskResponse,
    TaskStatus,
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
UPLOAD_CHUNK_SIZE = 64 * 1024
INDEX_HTML_PATH = Path(__file__).parent / "static" / "index.html"


def _get_services(request: Request):
    return (
        request.app.state.settings,
        request.app.state.repo,
        request.app.state.storage,
    )


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "unknown")


def _backend_error(request: Request, exc: Exception) -> HTTPException:
    req_id = _request_id(request)
    logger.error("Storage error [request_id=%s]: %s", req_id, exc)
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail=f"Storage backend unavailable. Reference ID: {req_id}",
    )


def require_api_key(request: Request) -> None:
    """Enforce X-API-Key or Bearer token when API_KEY is configured."""
    expected = request.app.state.settings.api_key
    if not expected:
        return

    provided = request.headers.get("X-API-Key")
    if not provided:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            provided = auth_header.removeprefix("Bearer ").strip()

    if not provided or not secrets.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def _read_upload_bounded(file: UploadFile, max_bytes: int) -> bytes:
    """Read an uploaded stream in chunks and reject payloads exceeding max_bytes early."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(UPLOAD_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"File exceeds max allowed size of {max_bytes} bytes",
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def serve_ui() -> HTMLResponse:
    """Serve the built-in Task & File Attachment Tracker web UI."""
    return HTMLResponse(content=INDEX_HTML_PATH.read_text(encoding="utf-8"))


@router.get("/health", tags=["system"])
def health_check(request: Request) -> dict[str, object]:
    """Liveness probe showing active storage mode and auth requirement."""
    settings, _, _ = _get_services(request)
    return {
        "status": "ok",
        "storage_mode": settings.storage_mode,
        "region": settings.aws_region,
        "auth_required": bool(settings.api_key),
    }


@router.get("/ready", tags=["system"])
def readiness_check(request: Request) -> dict[str, str]:
    """Readiness probe verifying DynamoDB/S3 (or local disk) connectivity."""
    _, repo, storage = _get_services(request)
    try:
        repo.check_ready()
        storage.check_ready()
    except StorageError as exc:
        req_id = _request_id(request)
        logger.error("Readiness check failed [request_id=%s]: %s", req_id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Backend dependencies are not ready. Reference ID: {req_id}",
        ) from exc
    return {"status": "ready"}


@router.post(
    "/tasks",
    response_model=TaskResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_api_key)],
    tags=["tasks"],
)
def create_task(payload: TaskCreate, request: Request) -> TaskResponse:
    """Create a new task item in DynamoDB (or local store)."""
    _, repo, _ = _get_services(request)
    try:
        return repo.create(payload)
    except StorageError as exc:
        raise _backend_error(request, exc) from exc


@router.get(
    "/tasks",
    response_model=list[TaskResponse],
    dependencies=[Depends(require_api_key)],
    tags=["tasks"],
)
def list_tasks(
    request: Request,
    status_filter: TaskStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
) -> list[TaskResponse]:
    """List tasks ordered newest-first, with optional status filter and limit."""
    _, repo, _ = _get_services(request)
    try:
        return repo.list_all(status_filter=status_filter, limit=limit)
    except StorageError as exc:
        raise _backend_error(request, exc) from exc


@router.get(
    "/tasks/{task_id}",
    response_model=TaskResponse,
    dependencies=[Depends(require_api_key)],
    tags=["tasks"],
)
def get_task(task_id: str, request: Request) -> TaskResponse:
    """Fetch a single task by its ID."""
    _, repo, _ = _get_services(request)
    try:
        task = repo.get(task_id)
    except StorageError as exc:
        raise _backend_error(request, exc) from exc
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@router.patch(
    "/tasks/{task_id}",
    response_model=TaskResponse,
    dependencies=[Depends(require_api_key)],
    tags=["tasks"],
)
def update_task(task_id: str, payload: TaskUpdate, request: Request) -> TaskResponse:
    """Update a task's title, description, or status."""
    _, repo, _ = _get_services(request)
    if payload.title is None and payload.description is None and payload.status is None:
        raise HTTPException(status_code=400, detail="Provide at least one field to update")
    try:
        task = repo.update(task_id, payload)
    except StorageError as exc:
        raise _backend_error(request, exc) from exc
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@router.delete(
    "/tasks/{task_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_api_key)],
    tags=["tasks"],
)
def delete_task(task_id: str, request: Request) -> Response:
    """Delete a task and its linked attachment object."""
    _, repo, storage = _get_services(request)
    try:
        existing = repo.get(task_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Task not found")
        if existing.attachment:
            storage.delete(existing.attachment.s3_key)
        repo.delete(task_id)
    except StorageError as exc:
        raise _backend_error(request, exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/tasks/{task_id}/attachment",
    response_model=TaskResponse,
    dependencies=[Depends(require_api_key)],
    tags=["attachments"],
)
async def upload_attachment(
    task_id: str,
    request: Request,
    file: UploadFile = File(...),
) -> TaskResponse:
    """Validate signature and size, upload attachment to S3, and link it to the task."""
    settings, repo, storage = _get_services(request)

    try:
        task = repo.get(task_id)
    except StorageError as exc:
        raise _backend_error(request, exc) from exc
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    content_type = (file.content_type or "application/octet-stream").split(";")[0].strip().lower()
    if content_type not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported file type '{content_type}'. Allowed: {sorted(ALLOWED_CONTENT_TYPES)}",
        )

    content = await _read_upload_bounded(file, settings.max_upload_bytes)
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    if not validate_file_signature(content, content_type):
        raise HTTPException(
            status_code=415,
            detail=f"File content does not match declared media type '{content_type}'",
        )

    safe_name = sanitize_filename(file.filename or "attachment.bin")
    s3_key = f"tasks/{task_id}/{uuid4().hex[:12]}_{safe_name}"
    previous_key = task.attachment.s3_key if task.attachment else None

    try:
        storage.upload(s3_key, content, content_type)
    except StorageError as exc:
        raise _backend_error(request, exc) from exc

    metadata = AttachmentMetadata(
        s3_key=s3_key,
        filename=safe_name,
        content_type=content_type,
        size_bytes=len(content),
        uploaded_at=utc_now_iso(),
    )

    try:
        updated = repo.attach_file(task_id, metadata)
    except StorageError as exc:
        # Compensating cleanup to avoid orphan objects in S3.
        try:
            storage.delete(s3_key)
        except StorageError:
            logger.warning("Failed compensating cleanup for orphan key=%s", s3_key)
        raise _backend_error(request, exc) from exc

    if not updated:
        try:
            storage.delete(s3_key)
        except StorageError:
            logger.warning("Failed cleanup for missing task key=%s", s3_key)
        raise HTTPException(status_code=404, detail="Task not found")

    if previous_key and previous_key != s3_key:
        try:
            storage.delete(previous_key)
        except StorageError:
            logger.warning("Failed to delete superseded attachment key=%s", previous_key)

    return updated


@router.get(
    "/tasks/{task_id}/attachment",
    response_model=AttachmentUrlResponse,
    dependencies=[Depends(require_api_key)],
    tags=["attachments"],
)
def get_attachment_download_url(task_id: str, request: Request) -> AttachmentUrlResponse:
    """Generate a short-lived S3 presigned URL (or local download path) for the attachment."""
    settings, repo, storage = _get_services(request)
    try:
        task = repo.get(task_id)
    except StorageError as exc:
        raise _backend_error(request, exc) from exc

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
        raise _backend_error(request, exc) from exc

    return AttachmentUrlResponse(
        task_id=task.task_id,
        filename=task.attachment.filename,
        download_url=url,
        expires_in_seconds=settings.presigned_url_expiry,
    )


@router.delete(
    "/tasks/{task_id}/attachment",
    response_model=TaskResponse,
    dependencies=[Depends(require_api_key)],
    tags=["attachments"],
)
def delete_attachment(task_id: str, request: Request) -> TaskResponse:
    """Delete a task's attachment from S3 and clear its metadata."""
    _, repo, storage = _get_services(request)
    try:
        task = repo.get(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        if not task.attachment:
            raise HTTPException(status_code=404, detail="Task has no attachment")
        storage.delete(task.attachment.s3_key)
        updated = repo.detach_file(task_id)
    except StorageError as exc:
        raise _backend_error(request, exc) from exc

    if not updated:
        raise HTTPException(status_code=404, detail="Task not found")
    return updated


@router.get(
    "/local-files/{key:path}",
    dependencies=[Depends(require_api_key)],
    include_in_schema=False,
)
def download_local_file(key: str, request: Request) -> Response:
    """Serve uploaded bytes only when running in local offline mode."""
    _, _, storage = _get_services(request)
    if not isinstance(storage, LocalAttachmentStorage):
        raise HTTPException(status_code=404, detail="Not available in AWS mode")
    try:
        data = storage.read_bytes(key)
    except StorageError as exc:
        raise HTTPException(status_code=400, detail="Invalid attachment key") from exc
    if data is None:
        raise HTTPException(status_code=404, detail="File not found")
    filename = sanitize_filename(Path(key).name)
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )

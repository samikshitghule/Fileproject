"""Pydantic schemas for request validation and API responses."""

from enum import Enum
from pydantic import BaseModel, Field


class TaskStatus(str, Enum):
    """Allowed lifecycle states for a tracked task."""

    TODO = "todo"
    IN_PROGRESS = "in_progress"
    DONE = "done"


class TaskCreate(BaseModel):
    """Payload to create a new task."""

    title: str = Field(..., min_length=1, max_length=120)
    description: str = Field(default="", max_length=1000)
    status: TaskStatus = TaskStatus.TODO


class TaskUpdate(BaseModel):
    """Payload to update an existing task."""

    title: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    status: TaskStatus | None = None


class AttachmentMetadata(BaseModel):
    """Metadata stored alongside a task when an attachment is uploaded."""

    s3_key: str
    filename: str
    content_type: str
    size_bytes: int
    uploaded_at: str


class TaskResponse(BaseModel):
    """Task representation returned by the API."""

    task_id: str
    title: str
    description: str
    status: TaskStatus
    created_at: str
    updated_at: str
    attachment: AttachmentMetadata | None = None


class AttachmentUrlResponse(BaseModel):
    """Response containing a temporary download URL for an attachment."""

    task_id: str
    filename: str
    download_url: str
    expires_in_seconds: int

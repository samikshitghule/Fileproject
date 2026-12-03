"""Application configuration loaded from environment variables."""

from dataclasses import dataclass
import os


@dataclass(frozen=True)
class Settings:
    """Runtime settings for the Task & Attachment Tracker API."""

    storage_mode: str
    aws_region: str
    s3_bucket_name: str
    dynamodb_table_name: str
    aws_endpoint_url: str | None
    presigned_url_expiry: int
    max_upload_bytes: int
    local_data_dir: str
    log_level: str


def load_settings() -> Settings:
    """Load and validate configuration from environment variables."""
    storage_mode = os.getenv("STORAGE_MODE", "local").strip().lower()
    if storage_mode not in {"aws", "local"}:
        raise ValueError("STORAGE_MODE must be either 'aws' or 'local'")

    s3_bucket_name = os.getenv("S3_BUCKET_NAME", "").strip()
    dynamodb_table_name = os.getenv("DYNAMODB_TABLE_NAME", "Tasks").strip()

    if storage_mode == "aws" and not s3_bucket_name:
        raise ValueError("S3_BUCKET_NAME must be set when STORAGE_MODE=aws")

    return Settings(
        storage_mode=storage_mode,
        aws_region=os.getenv("AWS_REGION", "ap-south-1").strip(),
        s3_bucket_name=s3_bucket_name or "local-bucket",
        dynamodb_table_name=dynamodb_table_name or "Tasks",
        aws_endpoint_url=os.getenv("AWS_ENDPOINT_URL", "").strip() or None,
        presigned_url_expiry=int(os.getenv("PRESIGNED_URL_EXPIRY", "60")),
        max_upload_bytes=int(os.getenv("MAX_UPLOAD_BYTES", str(5 * 1024 * 1024))),
        local_data_dir=os.getenv("LOCAL_DATA_DIR", ".local_data").strip(),
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
    )

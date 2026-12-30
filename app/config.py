"""Application configuration loaded and validated from environment variables."""

from dataclasses import dataclass
import os

VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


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
    api_key: str | None = None
    cors_origins: tuple[str, ...] = ()


def load_settings() -> Settings:
    """Load and validate configuration from environment variables."""
    storage_mode = os.getenv("STORAGE_MODE", "local").strip().lower()
    if storage_mode not in {"aws", "local"}:
        raise ValueError("STORAGE_MODE must be either 'aws' or 'local'")

    s3_bucket_name = os.getenv("S3_BUCKET_NAME", "").strip()
    dynamodb_table_name = os.getenv("DYNAMODB_TABLE_NAME", "Tasks").strip()
    if storage_mode == "aws" and not s3_bucket_name:
        raise ValueError("S3_BUCKET_NAME must be set when STORAGE_MODE=aws")
    if not dynamodb_table_name:
        raise ValueError("DYNAMODB_TABLE_NAME must not be empty")

    presigned_url_expiry = int(os.getenv("PRESIGNED_URL_EXPIRY", "60"))
    if not 1 <= presigned_url_expiry <= 3600:
        raise ValueError("PRESIGNED_URL_EXPIRY must be between 1 and 3600 seconds")

    max_upload_bytes = int(os.getenv("MAX_UPLOAD_BYTES", str(5 * 1024 * 1024)))
    if max_upload_bytes <= 0:
        raise ValueError("MAX_UPLOAD_BYTES must be positive")

    log_level = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    if log_level not in VALID_LOG_LEVELS:
        raise ValueError(f"LOG_LEVEL must be one of {sorted(VALID_LOG_LEVELS)}")

    raw_origins = os.getenv("CORS_ORIGINS", "").strip()
    cors_origins = tuple(o.strip() for o in raw_origins.split(",") if o.strip())

    api_key = os.getenv("API_KEY", "").strip() or None

    return Settings(
        storage_mode=storage_mode,
        aws_region=os.getenv("AWS_REGION", "ap-south-1").strip(),
        s3_bucket_name=s3_bucket_name or "local-bucket",
        dynamodb_table_name=dynamodb_table_name,
        aws_endpoint_url=os.getenv("AWS_ENDPOINT_URL", "").strip() or None,
        presigned_url_expiry=presigned_url_expiry,
        max_upload_bytes=max_upload_bytes,
        local_data_dir=os.getenv("LOCAL_DATA_DIR", ".local_data").strip(),
        log_level=log_level,
        api_key=api_key,
        cors_origins=cors_origins,
    )

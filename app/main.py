"""FastAPI application factory and default ASGI entrypoint."""

import logging
from fastapi import FastAPI

from app.backends import build_backends
from app.config import Settings, load_settings
from app.routes import router


def configure_logging(level: str) -> None:
    """Configure structured stdout logging suitable for Docker and CloudWatch."""
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and wire the FastAPI application instance."""
    resolved = settings or load_settings()
    configure_logging(resolved.log_level)

    repo, storage = build_backends(resolved)
    application = FastAPI(
        title="Task & File Attachment Tracker API",
        version="1.0.0",
        description="AWS Cloud Internship Project 1 (EC2 + Docker + S3 + DynamoDB)",
    )
    application.state.settings = resolved
    application.state.repo = repo
    application.state.storage = storage
    application.include_router(router)

    logging.getLogger(__name__).info(
        "Initialized app in storage_mode=%s region=%s table=%s bucket=%s",
        resolved.storage_mode,
        resolved.aws_region,
        resolved.dynamodb_table_name,
        resolved.s3_bucket_name,
    )
    return application


app = create_app()

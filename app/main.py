"""FastAPI application factory, middleware, and default ASGI entrypoint."""

import logging
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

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
        version="1.1.0",
        description="AWS Cloud Internship Project 1 (EC2 + Docker + S3 + DynamoDB)",
    )
    application.state.settings = resolved
    application.state.repo = repo
    application.state.storage = storage

    if resolved.cors_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=list(resolved.cors_origins),
            allow_credentials=False,
            allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Content-Type", "X-API-Key", "Authorization"],
        )

    @application.middleware("http")
    async def attach_request_id(request: Request, call_next):
        req_id = request.headers.get("X-Request-ID") or uuid4().hex[:12]
        request.state.request_id = req_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = req_id
        return response

    application.include_router(router)

    logging.getLogger(__name__).info(
        "Initialized app in storage_mode=%s region=%s table=%s bucket=%s auth=%s",
        resolved.storage_mode,
        resolved.aws_region,
        resolved.dynamodb_table_name,
        resolved.s3_bucket_name,
        bool(resolved.api_key),
    )
    return application


app = create_app()

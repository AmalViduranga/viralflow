"""Health liveness and database readiness routes for the ViralFlow backend."""

import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from app import APP_SERVICE_NAME, APP_VERSION
from app.core.logging import APP_LOGGER_NAME
from app.db.session import DatabaseManager, get_db_manager

router = APIRouter(tags=["health"])
logger = logging.getLogger(APP_LOGGER_NAME)


class HealthResponse(BaseModel):
    """Response payload for the basic application liveness check."""

    status: str
    service: str
    version: str


class ReadinessResponse(BaseModel):
    """Response payload for the database readiness check."""

    status: Literal["ready", "not_ready"]
    database: Literal["connected", "not_configured", "unavailable"]


@router.get(
    "/health",
    response_model=HealthResponse,
    status_code=status.HTTP_200_OK,
    summary="Application liveness check",
    description=(
        "Returns basic application liveness metadata. Never queries the "
        "database or depends on external service availability."
    ),
)
def get_health() -> HealthResponse:
    """Return basic application liveness status and version metadata."""
    return HealthResponse(
        status="healthy",
        service=APP_SERVICE_NAME,
        version=APP_VERSION,
    )


@router.get(
    "/ready",
    response_model=ReadinessResponse,
    status_code=status.HTTP_200_OK,
    responses={
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "model": ReadinessResponse,
            "description": "Database is not configured or currently unavailable.",
        },
    },
    summary="Database readiness check",
    description=(
        "Verifies PostgreSQL connectivity using a lightweight SELECT 1 query. "
        "Returns HTTP 503 when DATABASE_URL is unset or the database cannot be reached."
    ),
)
def get_readiness(
    db_manager: Annotated[DatabaseManager, Depends(get_db_manager)],
) -> ReadinessResponse | JSONResponse:
    """Verify database readiness without exposing credentials or raw errors."""
    if not db_manager.is_configured:
        payload = ReadinessResponse(
            status="not_ready",
            database="not_configured",
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=payload.model_dump(),
        )

    try:
        db_manager.check_connection()
    except SQLAlchemyError as exc:
        logger.warning(
            "Database readiness check failed (%s)",
            type(exc).__name__,
        )
        payload = ReadinessResponse(
            status="not_ready",
            database="unavailable",
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=payload.model_dump(),
        )

    return ReadinessResponse(status="ready", database="connected")

"""Health check routes for basic application liveness verification."""

from fastapi import APIRouter, status
from pydantic import BaseModel

from app import APP_SERVICE_NAME, APP_VERSION

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    """Response payload for the basic application liveness check."""

    status: str
    service: str
    version: str


@router.get(
    "/health",
    response_model=HealthResponse,
    status_code=status.HTTP_200_OK,
    summary="Application liveness check",
    description=(
        "Returns basic application liveness metadata. Does not verify "
        "database connectivity or external service availability."
    ),
)
def get_health() -> HealthResponse:
    """Return basic application liveness status and version metadata."""
    return HealthResponse(
        status="healthy",
        service=APP_SERVICE_NAME,
        version=APP_VERSION,
    )

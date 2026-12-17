"""FastAPI application factory and ASGI entry point for ViralFlow."""

from fastapi import FastAPI

from app import APP_DESCRIPTION, APP_TITLE, APP_VERSION
from app.api.routes.health import router as health_router


def create_app() -> FastAPI:
    """Create and configure the ViralFlow FastAPI application instance."""
    application = FastAPI(
        title=APP_TITLE,
        version=APP_VERSION,
        description=APP_DESCRIPTION,
    )
    application.include_router(health_router)
    return application


app = create_app()

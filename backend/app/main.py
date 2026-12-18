"""FastAPI application factory and ASGI entry point for ViralFlow."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import APP_DESCRIPTION, APP_TITLE, APP_VERSION
from app.api.routes.health import router as health_router
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.db.session import DatabaseManager


@asynccontextmanager
async def _lifespan(application: FastAPI) -> AsyncIterator[None]:
    """Manage application lifecycle resources without eager DB connections."""
    try:
        yield
    finally:
        db_manager: DatabaseManager = application.state.db_manager
        db_manager.dispose()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the ViralFlow FastAPI application instance."""
    resolved_settings = settings if settings is not None else get_settings()
    logger = configure_logging(resolved_settings.log_level)

    docs_url = "/docs" if resolved_settings.api_docs_enabled else None
    redoc_url = "/redoc" if resolved_settings.api_docs_enabled else None
    openapi_url = "/openapi.json" if resolved_settings.api_docs_enabled else None

    application = FastAPI(
        title=APP_TITLE,
        version=APP_VERSION,
        description=APP_DESCRIPTION,
        debug=resolved_settings.debug,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
        lifespan=_lifespan,
    )
    application.state.settings = resolved_settings
    application.state.db_manager = DatabaseManager(resolved_settings)
    application.include_router(health_router)

    logger.info(
        "Initialized %s v%s (env=%s, docs_enabled=%s)",
        APP_TITLE,
        APP_VERSION,
        resolved_settings.app_env.value,
        resolved_settings.api_docs_enabled,
    )
    return application


app = create_app()

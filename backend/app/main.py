"""FastAPI application factory and ASGI entry point for ViralFlow."""

from fastapi import FastAPI

from app import APP_DESCRIPTION, APP_TITLE, APP_VERSION
from app.api.routes.health import router as health_router
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging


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
    )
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

"""FastAPI application factory and ASGI entry point for ViralFlow."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import APP_DESCRIPTION, APP_TITLE, APP_VERSION
from app.api.routes.auth import AUTH_ROUTER_PREFIX, NO_STORE_HEADERS, router as auth_router
from app.api.routes.channels import CHANNELS_ROUTER_PREFIX, router as channels_router
from app.api.routes.health import router as health_router
from app.api.routes.jobs import JOBS_ROUTER_PREFIX, router as jobs_router
from app.auth.cookies import AuthCookieConfig
from app.auth.sessions import SessionService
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
    application.state.auth_cookie_config = AuthCookieConfig.from_settings(
        resolved_settings
    )
    application.state.session_service = SessionService.from_settings(resolved_settings)
    application.state.password_hashing_service = None
    application.state.mfa_service = None
    application.state.rate_limit_service = None
    application.state.job_mutation_rate_limiter = None
    application.state.trusted_origins = resolved_settings.trusted_origins_list
    application.state.trusted_proxies = resolved_settings.trusted_proxy_networks

    application.add_middleware(
        CORSMiddleware,
        allow_origins=list(resolved_settings.trusted_origins_list),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Content-Type",
            "Idempotency-Key",
            "X-CSRF-Token",
            "X-ViralFlow-Background-Poll",
        ],
        expose_headers=["Retry-After"],
    )

    @application.exception_handler(RequestValidationError)
    async def _sanitized_validation_error_handler(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        """Return 422 validation errors without ever echoing raw request inputs."""
        sanitized_errors = [
            {
                "loc": err.get("loc"),
                "msg": err.get("msg"),
                "type": err.get("type"),
            }
            for err in exc.errors()
        ]
        headers = (
            dict(NO_STORE_HEADERS)
            if request.url.path.startswith(
                (AUTH_ROUTER_PREFIX, CHANNELS_ROUTER_PREFIX, JOBS_ROUTER_PREFIX)
            )
            else None
        )
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"detail": sanitized_errors},
            headers=headers,
        )

    application.include_router(health_router)
    application.include_router(auth_router)
    application.include_router(channels_router)
    application.include_router(jobs_router)

    logger.info(
        "Initialized %s v%s (env=%s, docs_enabled=%s)",
        APP_TITLE,
        APP_VERSION,
        resolved_settings.app_env.value,
        resolved_settings.api_docs_enabled,
    )
    return application


app = create_app()

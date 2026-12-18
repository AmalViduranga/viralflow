"""Offline tests for GET /ready database readiness and GET /health independence."""

import io
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app import APP_VERSION
from app.core.config import AppEnvironment, LogLevel, Settings
from app.core.logging import configure_logging
from app.db.session import DatabaseManager, get_db_manager
from app.main import create_app


def test_ready_returns_503_when_database_not_configured() -> None:
    """GET /ready returns HTTP 503 not_configured when DATABASE_URL is unset."""
    settings = Settings(_env_file=None)
    with TestClient(create_app(settings=settings)) as client:
        response = client.get("/ready")
        assert response.status_code == 503
        assert response.headers["content-type"].startswith("application/json")
        assert response.json() == {
            "status": "not_ready",
            "database": "not_configured",
        }


def test_ready_returns_200_when_database_connected() -> None:
    """GET /ready executes SELECT 1 via DatabaseManager and returns HTTP 200."""
    fake_manager = MagicMock(spec=DatabaseManager)
    fake_manager.is_configured = True
    fake_manager.check_connection.return_value = None

    application = create_app(settings=Settings(_env_file=None))
    application.dependency_overrides[get_db_manager] = lambda: fake_manager

    with TestClient(application) as client:
        response = client.get("/ready")
        assert response.status_code == 200
        assert response.json() == {
            "status": "ready",
            "database": "connected",
        }

    fake_manager.check_connection.assert_called_once()


def test_ready_returns_503_when_database_unavailable_without_leaking_details() -> None:
    """GET /ready returns sanitized 503 and sanitized logs on SQLAlchemyError."""
    raw_secret = "FAKE_READY_DB_PASSWORD_123"
    raw_host = "secret-db.internal.invalid"
    fake_manager = MagicMock(spec=DatabaseManager)
    fake_manager.is_configured = True
    fake_manager.check_connection.side_effect = OperationalError(
        "SELECT 1",
        {},
        Exception(f"password authentication failed for {raw_secret} at {raw_host}"),
    )

    application = create_app(settings=Settings(_env_file=None))
    application.dependency_overrides[get_db_manager] = lambda: fake_manager

    log_buffer = io.StringIO()
    configure_logging(LogLevel.WARNING, stream=log_buffer)
    try:
        with TestClient(application) as client:
            response = client.get("/ready")
            assert response.status_code == 503
            assert response.json() == {
                "status": "not_ready",
                "database": "unavailable",
            }
            assert raw_secret not in response.text
            assert raw_host not in response.text
            assert "SELECT 1" not in response.text
            assert "OperationalError" not in response.text
    finally:
        configure_logging(LogLevel.INFO)

    logged = log_buffer.getvalue()
    assert "Database readiness check failed (OperationalError)" in logged
    assert raw_secret not in logged
    assert raw_host not in logged


def test_health_remains_200_even_when_database_unavailable() -> None:
    """GET /health never queries the database and remains 200 when DB fails."""
    fake_manager = MagicMock(spec=DatabaseManager)
    fake_manager.is_configured = True
    fake_manager.check_connection.side_effect = OperationalError(
        "SELECT 1",
        {},
        Exception("database down"),
    )

    application = create_app(settings=Settings(_env_file=None))
    application.dependency_overrides[get_db_manager] = lambda: fake_manager

    with TestClient(application) as client:
        health_response = client.get("/health")
        assert health_response.status_code == 200
        assert health_response.json() == {
            "status": "healthy",
            "service": "viralflow-api",
            "version": APP_VERSION,
        }
        fake_manager.check_connection.assert_not_called()

        ready_response = client.get("/ready")
        assert ready_response.status_code == 503
        assert ready_response.json() == {
            "status": "not_ready",
            "database": "unavailable",
        }


def test_ready_post_returns_method_not_allowed() -> None:
    """POST /ready is unsupported and returns HTTP 405."""
    with TestClient(create_app(settings=Settings(_env_file=None))) as client:
        assert client.post("/ready").status_code == 405


def test_openapi_documents_ready_200_and_503_responses() -> None:
    """OpenAPI schema documents GET /ready with both 200 and 503 responses."""
    with TestClient(create_app(settings=Settings(_env_file=None))) as client:
        schema = client.get("/openapi.json").json()
        assert "/ready" in schema["paths"]
        ready_op = schema["paths"]["/ready"]["get"]
        assert "200" in ready_op["responses"]
        assert "503" in ready_op["responses"]


def test_production_disables_docs_while_keeping_health_and_ready() -> None:
    """Production hides docs endpoints while keeping /health and /ready available."""
    settings = Settings(app_env=AppEnvironment.PRODUCTION, _env_file=None)
    with TestClient(create_app(settings=settings)) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 503
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404
        assert client.get("/openapi.json").status_code == 404

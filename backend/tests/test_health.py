"""Tests for the ViralFlow FastAPI application metadata, docs, and health route."""

import json
import os
import subprocess
import sys
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import APP_VERSION
from app.core.config import BACKEND_DIR, Settings
from app.main import create_app

EXPECTED_APP_TITLE = "ViralFlow API"
EXPECTED_APP_DESCRIPTION = (
    "Backend API for the ViralFlow AI-assisted short-form video creation, "
    "scheduling, publishing and analytics platform."
)
EXPECTED_SERVICE_NAME = "viralflow-api"
EXPECTED_HEALTH_STATUS = "healthy"


@pytest.fixture
def client() -> Iterator[TestClient]:
    """Provide an isolated, context-managed FastAPI TestClient per test."""
    test_settings = Settings(_env_file=None)
    with TestClient(create_app(settings=test_settings)) as test_client:
        yield test_client


def test_health_returns_http_200(client: TestClient) -> None:
    """GET /health returns HTTP 200 OK."""
    response = client.get("/health")
    assert response.status_code == 200


def test_health_returns_expected_json_structure(client: TestClient) -> None:
    """GET /health returns the exact expected liveness payload."""
    response = client.get("/health")
    assert response.json() == {
        "status": EXPECTED_HEALTH_STATUS,
        "service": EXPECTED_SERVICE_NAME,
        "version": APP_VERSION,
    }


def test_health_response_content_type_is_json(client: TestClient) -> None:
    """GET /health returns an application/json content type."""
    response = client.get("/health")
    assert response.headers["content-type"].startswith("application/json")


def test_health_version_matches_fastapi_metadata(client: TestClient) -> None:
    """The version returned by GET /health matches the fixture app metadata."""
    assert isinstance(client.app, FastAPI)
    response = client.get("/health")
    assert response.json()["version"] == client.app.version
    assert client.app.title == EXPECTED_APP_TITLE
    assert client.app.version == APP_VERSION
    assert client.app.description == EXPECTED_APP_DESCRIPTION


def test_asgi_entrypoint_exposes_expected_metadata_and_health() -> None:
    """The importable ASGI entry point (app.main:app) works in a clean subprocess."""
    env = os.environ.copy()
    env.update(
        {
            "APP_ENV": "development",
            "DEBUG": "false",
            "LOG_LEVEL": "INFO",
            "API_DOCS_ENABLED": "true",
            "DATABASE_URL": "",
            "DB_POOL_SIZE": "2",
            "DB_MAX_OVERFLOW": "1",
            "DB_POOL_TIMEOUT": "10",
            "DB_CONNECT_TIMEOUT": "10",
            "DB_STATEMENT_TIMEOUT": "5",
            "DB_ECHO": "false",
            "GEMINI_API_KEY": "",
        }
    )
    probe = "\n".join(
        [
            "import json",
            "from fastapi import FastAPI",
            "from fastapi.testclient import TestClient",
            "from app.main import app",
            "assert isinstance(app, FastAPI)",
            "with TestClient(app) as client:",
            "    response = client.get('/health')",
            "    print(json.dumps({",
            "        'title': app.title,",
            "        'version': app.version,",
            "        'description': app.description,",
            "        'status_code': response.status_code,",
            "        'health': response.json(),",
            "    }))",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["title"] == EXPECTED_APP_TITLE
    assert payload["version"] == APP_VERSION
    assert payload["description"] == EXPECTED_APP_DESCRIPTION
    assert payload["status_code"] == 200
    assert payload["health"] == {
        "status": EXPECTED_HEALTH_STATUS,
        "service": EXPECTED_SERVICE_NAME,
        "version": APP_VERSION,
    }


def test_swagger_docs_are_accessible(client: TestClient) -> None:
    """GET /docs returns HTTP 200 and references the OpenAPI schema."""
    response = client.get("/docs")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "/openapi.json" in response.text


def test_redoc_is_accessible(client: TestClient) -> None:
    """GET /redoc returns HTTP 200 and serves the ReDoc HTML interface."""
    response = client.get("/redoc")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "/openapi.json" in response.text


def test_openapi_schema_is_accessible_with_expected_metadata(
    client: TestClient,
) -> None:
    """GET /openapi.json returns HTTP 200 with expected API metadata."""
    response = client.get("/openapi.json")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")

    schema = response.json()
    assert schema["info"]["title"] == EXPECTED_APP_TITLE
    assert schema["info"]["version"] == APP_VERSION
    assert schema["info"]["description"] == EXPECTED_APP_DESCRIPTION


def test_openapi_schema_contains_health_endpoint(client: TestClient) -> None:
    """The OpenAPI schema registers GET /health."""
    response = client.get("/openapi.json")
    schema = response.json()
    assert "/health" in schema["paths"]
    assert "get" in schema["paths"]["/health"]


def test_health_post_returns_method_not_allowed(client: TestClient) -> None:
    """POST /health is not supported and returns HTTP 405."""
    response = client.post("/health")
    assert response.status_code == 405


def test_unknown_route_returns_not_found(client: TestClient) -> None:
    """Requests to unregistered paths return HTTP 404."""
    response = client.get("/nonexistent-route")
    assert response.status_code == 404

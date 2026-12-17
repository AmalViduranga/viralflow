"""Tests for the ViralFlow FastAPI application metadata, docs, and health route."""

import pytest
from fastapi.testclient import TestClient

from app import APP_DESCRIPTION, APP_SERVICE_NAME, APP_TITLE, APP_VERSION
from app.main import app, create_app


@pytest.fixture
def client() -> TestClient:
    """Provide an isolated FastAPI TestClient instance per test."""
    return TestClient(create_app())


def test_health_returns_http_200(client: TestClient) -> None:
    """GET /health returns HTTP 200 OK."""
    response = client.get("/health")
    assert response.status_code == 200


def test_health_returns_expected_json_structure(client: TestClient) -> None:
    """GET /health returns the exact expected liveness payload."""
    response = client.get("/health")
    assert response.json() == {
        "status": "healthy",
        "service": APP_SERVICE_NAME,
        "version": APP_VERSION,
    }


def test_health_response_content_type_is_json(client: TestClient) -> None:
    """GET /health returns an application/json content type."""
    response = client.get("/health")
    assert response.headers["content-type"].startswith("application/json")


def test_health_version_matches_fastapi_metadata(client: TestClient) -> None:
    """The version returned by GET /health matches the ASGI app metadata."""
    response = client.get("/health")
    assert response.json()["version"] == app.version
    assert app.title == APP_TITLE
    assert app.version == APP_VERSION
    assert app.description == APP_DESCRIPTION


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
    assert schema["info"]["title"] == APP_TITLE
    assert schema["info"]["version"] == APP_VERSION
    assert schema["info"]["description"] == APP_DESCRIPTION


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

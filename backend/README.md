# Backend

Core API, domain orchestration, persistence, and publishing control-plane service for ViralFlow.

> **Status:** Initial FastAPI application scaffolded (`v0.1.0`) with a basic `/health` liveness endpoint, OpenAPI/Swagger documentation, and automated `pytest` tests. Database integration (PostgreSQL/SQLAlchemy/Alembic), authentication, AI job coordination, and social publishing are planned for upcoming tasks and are **not yet implemented**.

## Purpose

The `backend/` component serves as the control-plane REST API for ViralFlow. It isolates interactive admin operations, persistence, and server-side publishing orchestration from the frontend dashboard and the asynchronous `ai-worker/` media pipeline.

## Implemented Functionality

- FastAPI application factory (`create_app`) and importable ASGI entry point (`app.main:app`)
- Single-source application metadata and version (`0.1.0`) in `app/__init__.py`
- Basic liveness endpoint (`GET /health`) with Pydantic response validation
- Default OpenAPI schema (`GET /openapi.json`), Swagger UI (`GET /docs`), and ReDoc (`GET /redoc`)
- Automated `pytest` + `TestClient` test suite covering health, docs, OpenAPI schema, and error responses
- Pinned, lightweight runtime (`requirements.txt`) and development (`requirements-dev.txt`) dependency manifests tested locally on Windows and intended for Linux ARM64 deployment (ARM64 integration verification pending)

## Planned Functionality (Not Yet Implemented)

- PostgreSQL persistence, SQLAlchemy models, and Alembic migrations
- Multi-channel domain models and query isolation (starting with **TwistLoop**)
- User authentication, authorization, and administrative sessions
- PostgreSQL-backed asynchronous job submission and status tracking for `ai-worker/`
- Server-side OAuth credential storage and idempotent publishing/analytics integrations for YouTube Shorts and Facebook Reels
- Containerization (`Dockerfile` / Docker Compose) and CI checks

## Directory Structure

```text
backend/
├── app/
│   ├── __init__.py           # Application metadata and single-source version
│   ├── main.py               # FastAPI application factory and ASGI entry point (app.main:app)
│   └── api/
│       ├── __init__.py
│       └── routes/
│           ├── __init__.py
│           └── health.py     # GET /health liveness route
├── tests/
│   ├── __init__.py
│   └── test_health.py        # Automated FastAPI health, docs, and OpenAPI tests
├── requirements.txt          # Pinned runtime dependencies
├── requirements-dev.txt      # Runtime + pinned test dependencies
└── README.md                 # Backend setup, architecture, and usage guide
```

> Note: The local virtual environment (`backend/.venv/`), Python bytecode (`__pycache__/`), and test caches (`.pytest_cache/`) are excluded from Git via the repository `.gitignore`.

## Runtime, Dependencies & Platform Status

- **Tested Local Environment:** Windows (64-bit) with Python `3.13.6`
- **Intended Deployment Target:** AWS EC2 Ubuntu 24.04 LTS Linux ARM64 (Python `3.12+`)
- **ARM64 Verification Status:** Pending — Linux ARM64 dependency resolution and runtime execution have not yet been tested on an ARM64 host or container
- **Direct Runtime Dependencies (`requirements.txt`):** `fastapi==0.168.2`, `pydantic==2.14.4`, `uvicorn==0.58.0`
- **Direct Development/Test Dependencies (`requirements-dev.txt`):** `pytest==9.2.0`, `httpx2==2.18.1` (for FastAPI/Starlette `TestClient`)

## Local Setup (Windows PowerShell)

All commands below assume you start from the repository root using portable relative paths.

### 1. Create the Virtual Environment

Create a project-local virtual environment inside `backend/.venv/`:

```powershell
py -3.13 -m venv backend\.venv
```

*(If `py` is not available, use your Python 3.12+ executable directly, e.g., `python -m venv backend\.venv`.)*

### 2. Install Dependencies

Install development and runtime dependencies into `backend/.venv` without writing a local pip cache:

```powershell
.\backend\.venv\Scripts\python.exe -m pip install --no-cache-dir -r backend\requirements-dev.txt
```

For runtime-only environments (for example, container images):

```powershell
.\backend\.venv\Scripts\python.exe -m pip install --no-cache-dir -r backend\requirements.txt
```

Verify dependency consistency:

```powershell
.\backend\.venv\Scripts\python.exe -m pip check
```

*(Optional activation in PowerShell: `.\backend\.venv\Scripts\Activate.ps1`. Calling `.\.venv\Scripts\python.exe` directly avoids PowerShell execution-policy issues.)*

### 3. Run the Application Locally

From the `backend/` directory, start Uvicorn bound to `127.0.0.1` (localhost only) with auto-reload for development:

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Or run from the repository root without changing directories:

```powershell
.\backend\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000 --reload
```

### 4. Run Automated Tests

From the `backend/` directory:

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m pytest -v
```

## Available Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | Basic application liveness check (does not check database or external services) |
| `GET` | `/docs` | Interactive Swagger UI documentation |
| `GET` | `/redoc` | ReDoc API documentation |
| `GET` | `/openapi.json` | Generated OpenAPI 3.1 JSON schema |

### Local URLs

When running on `127.0.0.1:8000`:

- Health check: `http://127.0.0.1:8000/health`
- Swagger UI: `http://127.0.0.1:8000/docs`
- ReDoc: `http://127.0.0.1:8000/redoc`
- OpenAPI JSON: `http://127.0.0.1:8000/openapi.json`

### Expected `/health` Response

HTTP `200 OK` (`application/json`):

```json
{
  "status": "healthy",
  "service": "viralflow-api",
  "version": "0.1.0"
}
```

## Architectural Boundaries

- **Control Plane Ownership:** The backend is the sole API entry point for the frontend and the authoritative writer for domain state and job submission.
- **PostgreSQL Storage & Queue (Planned):** PostgreSQL will serve both as the persistent application datastore and as the lightweight job queue shared with `ai-worker/`, avoiding separate message broker overhead on a 2 vCPU / 2 GiB RAM deployment target.
- **No Heavy Media Processing in Request Handlers:** CPU- and memory-intensive AI generation and FFmpeg rendering belong in `ai-worker/` rather than HTTP request lifecycles.
- **Channel Isolation:** Channel-specific configuration, editorial assets, analytics, and publishing destinations will be logically isolated in the data model so multiple channels can coexist cleanly alongside **TwistLoop**.
- **Server-Side Credential Management:** Publishing OAuth credentials, refresh tokens, and AI provider secrets will be handled strictly on the server via runtime environment configuration or encrypted storage and never returned to the frontend.
- **Version Control Hygiene:** Source code, tests, dependency manifests, and future database migrations are tracked in Git; `.venv/`, runtime `.env` files, caches, local databases, and generated media remain excluded.

## Resource-Conscious Development Guidelines

- Keep the virtual environment inside `backend/.venv/` on the repository drive rather than duplicating environments or installing packages globally.
- Pass `--no-cache-dir` to `pip install` on storage-constrained machines to avoid accumulating pip wheel caches on the system drive.
- Add only minimal, explicitly pinned direct dependencies without unnecessary platform-specific lock-in for Windows development and the planned Linux ARM64 production target (~2 vCPUs, 2 GiB RAM); verify Linux ARM64 compatibility once container/CI testing is introduced.
- Keep the development server bound to `127.0.0.1` so it is not exposed on external network interfaces.

## Troubleshooting

- **PowerShell blocks `Activate.ps1`:** Do not permanently relax system execution policies; invoke `.\.venv\Scripts\python.exe` directly instead of activating the environment.
- **Port `8000` is already in use:** Pass another local port such as `--port 8001` to Uvicorn instead of terminating unrelated local processes.
- **`ModuleNotFoundError: No module named 'app'`:** Run `uvicorn` and `pytest` from inside `backend/` (or pass `--app-dir backend` to Uvicorn) using `backend/.venv/Scripts/python.exe`.
- **`python` opens Microsoft Store on Windows:** Invoke the Python Launcher (`py -3.13`) or the explicit virtual environment interpreter `.\backend\.venv\Scripts\python.exe`.

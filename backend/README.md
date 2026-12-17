# Backend

Core API, domain orchestration, persistence, and publishing control-plane service for ViralFlow.

> **Status:** Early backend foundation (`v0.1.0`) with FastAPI application factory, centralized Pydantic v2 settings management (`pydantic-settings`), standard-library console logging, `GET /health` liveness endpoint, environment-aware OpenAPI/Swagger docs, and automated `pytest` tests. Database integration (PostgreSQL/SQLAlchemy/Alembic), authentication, AI job coordination, containerization, and social publishing are planned for upcoming tasks and are **not yet implemented**.

## Purpose

The `backend/` component serves as the control-plane REST API for ViralFlow. It isolates interactive admin operations, persistence, and server-side publishing orchestration from the frontend dashboard and the asynchronous `ai-worker/` media pipeline.

## Implemented Functionality

- FastAPI application factory (`create_app(settings=...)`) and importable ASGI entry point (`app.main:app`)
- Single-source application metadata and version (`0.1.0`) in `app/__init__.py`
- Centralized, validated environment configuration (`app/core/config.py`) using Pydantic v2 and `pydantic-settings` with `lru_cache`-backed `get_settings()`
- Safe secret handling (`SecretStr` masking, blank-to-`None` normalization) and tracked `backend/.env.example` template
- Environment-aware production safeguards (disallowing `DEBUG=true` in production and disabling `/docs`, `/redoc`, and `/openapi.json` by default in production)
- Idempotent standard-library console logging (`app/core/logging.py`) outputting UTC timestamps to `stdout` without interfering with Uvicorn or creating local log files
- Basic liveness endpoint (`GET /health`) with Pydantic response validation, available in all environments
- Automated `pytest` + `TestClient` suites covering health contracts, configuration validation/precedence, secret protection, and logging behavior
- Pinned, lightweight runtime (`requirements.txt`) and development (`requirements-dev.txt`) dependency manifests tested locally on Windows and intended for Linux ARM64 deployment (ARM64 integration verification pending)

## Planned Functionality (Not Yet Implemented)

- PostgreSQL persistence, SQLAlchemy models, and Alembic migrations
- Multi-channel domain models and query isolation (starting with **TwistLoop**)
- User authentication, authorization, and administrative sessions
- PostgreSQL-backed asynchronous job submission and status tracking for `ai-worker/`
- Server-side OAuth credential storage and idempotent publishing/analytics integrations for YouTube Shorts and Facebook Reels
- Containerization (`Dockerfile` / Docker Compose), AWS EC2 deployment, and CI checks

## Directory Structure

```text
backend/
├── app/
│   ├── __init__.py           # Application metadata and single-source version
│   ├── main.py               # FastAPI application factory and ASGI entry point (app.main:app)
│   ├── core/
│   │   ├── __init__.py
│   │   ├── config.py         # Pydantic BaseSettings, validation, and cached get_settings()
│   │   └── logging.py        # Idempotent standard-library UTC console logging
│   └── api/
│       ├── __init__.py
│       └── routes/
│           ├── __init__.py
│           └── health.py     # GET /health liveness route
├── tests/
│   ├── __init__.py
│   ├── conftest.py           # Pre-collection and per-test environment isolation
│   ├── test_config.py        # Configuration, precedence, secret masking, and docs tests
│   ├── test_health.py        # Health endpoint, ASGI entry point, and OpenAPI contract tests
│   └── test_logging.py       # Console formatting, level filtering, and handler idempotency tests
├── .env.example              # Safe, tracked environment template (no real secrets)
├── requirements.txt          # Pinned runtime dependencies
├── requirements-dev.txt      # Runtime + pinned test dependencies
└── README.md                 # Backend setup, configuration, architecture, and usage guide
```

> Note: The local virtual environment (`backend/.venv/`), local environment files (`backend/.env`, `backend/.env.*`), Python bytecode (`__pycache__/`), and test caches (`.pytest_cache/`) are excluded from Git via the repository `.gitignore`.

## Runtime, Dependencies & Platform Status

- **Tested Local Environment:** Windows (64-bit) with Python `3.13.6`
- **Intended Deployment Target:** AWS EC2 Ubuntu 24.04 LTS Linux ARM64 (Python `3.12+`)
- **ARM64 Verification Status:** Pending — Linux ARM64 dependency resolution and runtime execution have not yet been tested on an ARM64 host or container
- **Direct Runtime Dependencies (`requirements.txt`):** `fastapi==0.168.2`, `pydantic==2.14.4`, `pydantic-settings==2.16.4`, `uvicorn==0.58.0`
- **Direct Development/Test Dependencies (`requirements-dev.txt`):** `pytest==9.2.0`, `httpx2==2.18.1` (for FastAPI/Starlette `TestClient`)

## Configuration Architecture

Configuration is centralized in `backend/app/core/config.py`:

- **`Settings(BaseSettings)`:** Immutable (`frozen=True`) Pydantic v2 settings model using `SettingsConfigDict`.
- **Consistent `.env` Path Resolution:** `DEFAULT_ENV_FILE` resolves to `backend/.env` relative to `app/core/config.py`, so loading behaves identically whether started from the repository root or from `backend/`.
- **Cached Access:** `get_settings()` uses `functools.lru_cache(maxsize=1)` to avoid re-reading `.env` files on every request. Tests can isolate state via `get_settings.cache_clear()`, `Settings(_env_file=None)`, and explicit `create_app(settings=...)` injection.
- **Zero-Credential Startup:** The backend starts cleanly with no `.env` file and no external service credentials; optional placeholders remain unset (`None`) until those integrations are implemented.

### Environment Variable Reference

| Variable | Type | Default | Required | Description |
| --- | --- | --- | --- | --- |
| `APP_ENV` | `development \| testing \| production` | `development` | Optional | Active runtime environment (case-insensitive; invalid values fail startup). |
| `DEBUG` | `bool` | `false` | Optional | Enables FastAPI debug mode. Forbidden (`ValidationError`) when `APP_ENV=production`. |
| `LOG_LEVEL` | `DEBUG \| INFO \| WARNING \| ERROR \| CRITICAL` | `INFO` | Optional | Console logging threshold for the `viralflow` logger (case-insensitive). |
| `API_DOCS_ENABLED` | `bool` | `true` (`development`/`testing`), `false` (`production`) | Optional | Controls `/docs`, `/redoc`, and `/openapi.json` together. |
| `DATABASE_URL` | `SecretStr \| None` | `None` | Optional | Placeholder for future PostgreSQL connection string (not yet used; blank values become `None`). |
| `GEMINI_API_KEY` | `SecretStr \| None` | `None` | Optional | Placeholder for future Gemini API credential (not yet used; blank values become `None`). |

### Configuration Precedence

From highest to lowest priority:

1. Explicit arguments passed to `Settings(...)` or injected into `create_app(settings=...)`
2. Operating system / process environment variables
3. Optional local `backend/.env` file (disabled in unit tests via `_env_file=None`)
4. Model defaults and production safeguards

### Environment-Specific Behavior & Production Safeguards

- **`development` & `testing`:** `DEBUG` defaults to `false`, `LOG_LEVEL` defaults to `INFO`, and `API_DOCS_ENABLED` defaults to `true` (`/docs`, `/redoc`, and `/openapi.json` enabled).
- **`production`:**
  - `DEBUG=true` is rejected with a validation error so debug tracebacks cannot be enabled in production.
  - `API_DOCS_ENABLED` defaults to `false` when unset, disabling `/docs`, `/redoc`, and `/openapi.json` consistently (returning HTTP `404`).
  - `GET /health` remains available (`200 OK`) in every environment for liveness checks.

### Safe Secret Handling

- Sensitive settings (`DATABASE_URL`, `GEMINI_API_KEY`) use Pydantic `SecretStr` so values are masked (`**********`) in `repr()`, `str()`, and serialized dumps.
- `SettingsConfigDict` sets `hide_input_in_errors=True` so raw configuration inputs (including secrets) are omitted from `str(ValidationError)`, `repr(ValidationError)`, and startup `stderr` when configuration validation fails. If structured validation errors are ever serialized, pass `include_input=False` (`errors(include_input=False)` / `json(include_input=False)`) rather than logging raw `ValidationError.errors()`.
- Blank placeholder values from `.env.example` (`DATABASE_URL=`, `GEMINI_API_KEY=`) are normalized to `None`.
- Secrets are never logged, exposed in HTTP responses or OpenAPI metadata, or committed to Git.

## Logging Configuration

Logging is configured in `backend/app/core/logging.py` using Python's standard `logging` module:

- Configures a dedicated `viralflow` logger (`propagate = False`) with a single named `StreamHandler` (`viralflow-console`) writing to `stdout`.
- Uses ISO-8601 UTC timestamps: `YYYY-MM-DDTHH:MM:SSZ | LEVEL | LOGGER | MESSAGE`.
- Idempotent across repeated `configure_logging()` and `create_app()` calls (no duplicate handlers or duplicate messages).
- Leaves Uvicorn and third-party loggers untouched and writes no local log files, keeping output container-friendly for future Docker and AWS CloudWatch collection.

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

For runtime-only environments (for example, future container images):

```powershell
.\backend\.venv\Scripts\python.exe -m pip install --no-cache-dir -r backend\requirements.txt
```

Verify dependency consistency:

```powershell
.\backend\.venv\Scripts\python.exe -m pip check
```

*(Optional activation in PowerShell: `.\backend\.venv\Scripts\Activate.ps1`. Calling `.\.venv\Scripts\python.exe` directly avoids PowerShell execution-policy issues.)*

### 3. Optional `.env` File Setup

No `.env` file is required to run or test the backend. If you want local overrides, copy `backend/.env.example` to `backend/.env` without overwriting an existing file:

```powershell
if (-not (Test-Path backend\.env)) { Copy-Item backend\.env.example backend\.env }
```

In `backend/.env.example`, `API_DOCS_ENABLED` is intentionally commented out so automatic environment-specific defaults remain active (`true` in `development`/`testing`, `false` in `production`) if you later change `APP_ENV`. Uncomment `API_DOCS_ENABLED` only when you intentionally want to override the default for that environment.

`backend/.env` is ignored by Git and must never be committed.

### 4. Run the Application Locally

From the `backend/` directory, start Uvicorn bound to `127.0.0.1` (localhost only) with auto-reload for development:

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Or run from the repository root without changing directories:

```powershell
.\backend\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000 --reload
```

### 5. Run Automated Tests

From the `backend/` directory:

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m pytest -v
```

Shared test configuration in `backend/tests/conftest.py` isolates the entire test suite from inherited host environment variables and cached settings before test collection and around every test, while individual tests use explicit `Settings(_env_file=None)`, `tmp_path`, and isolated subprocess checks.

## Available Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | Basic application liveness check (available in all environments; does not check database or external services) |
| `GET` | `/docs` | Interactive Swagger UI documentation (enabled when `API_DOCS_ENABLED=true`) |
| `GET` | `/redoc` | ReDoc API documentation (enabled when `API_DOCS_ENABLED=true`) |
| `GET` | `/openapi.json` | Generated OpenAPI 3.1 JSON schema (enabled when `API_DOCS_ENABLED=true`) |

### Local URLs

When running on `127.0.0.1:8000` in development:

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

## Production, Docker & CI Configuration Considerations

- **Runtime Injection (Planned):** Future Docker Compose, AWS EC2, and GitHub Actions workflows will inject configuration through runtime environment variables or secret stores rather than baking `.env` files into container images or committing them to the repository.
- **Process Env Precedence:** Because OS environment variables always override `backend/.env`, container and CI environments can reliably control `APP_ENV`, `LOG_LEVEL`, `API_DOCS_ENABLED`, and future secrets at runtime.
- **Production Checklist:** Always run production with `APP_ENV=production` and `DEBUG=false`, keep `API_DOCS_ENABLED` unset or `false` unless explicitly required behind access controls, and collect logs from container `stdout`.

## Architectural Boundaries

- **Control Plane Ownership:** The backend is the sole API entry point for the frontend and the authoritative writer for domain state and job submission.
- **PostgreSQL Storage & Queue (Planned):** PostgreSQL will serve both as the persistent application datastore and as the lightweight job queue shared with `ai-worker/`, avoiding separate message broker overhead on a 2 vCPU / 2 GiB RAM deployment target.
- **No Heavy Media Processing in Request Handlers:** CPU- and memory-intensive AI generation and FFmpeg rendering belong in `ai-worker/` rather than HTTP request lifecycles.
- **Channel Isolation:** Channel-specific configuration, editorial assets, analytics, and publishing destinations will be logically isolated in the data model so multiple channels can coexist cleanly alongside **TwistLoop**.
- **Server-Side Credential Management:** Publishing OAuth credentials, refresh tokens, and AI provider secrets will be handled strictly on the server via runtime environment configuration or encrypted storage and never returned to the frontend.
- **Version Control Hygiene:** Source code, tests, `.env.example`, dependency manifests, and future database migrations are tracked in Git; `.venv/`, runtime `.env` files, caches, local databases, and generated media remain excluded.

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
- **Startup fails with `ValidationError` on `APP_ENV`, `LOG_LEVEL`, or `DEBUG`:** Verify that `APP_ENV` is `development`, `testing`, or `production`, `LOG_LEVEL` is a valid standard Python log level, and `DEBUG` is `false` when `APP_ENV=production`.

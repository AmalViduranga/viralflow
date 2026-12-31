# AI Worker

Standalone asynchronous background worker service for ViralFlow (`v0.1.0`).

> **Status:** `VF-041` runtime foundation implemented and offline-verified (`worker/` package, standalone `WorkerSettings`, lazy `WorkerDatabaseManager`, structured UTC console logging, allowlisted `JobHandlerRegistry`, `ExecutionContext`, sandboxed `AttemptWorkspaceManager`, and `--check-config` CLI). Continuous polling loop, heartbeat background thread, graceful signal draining, and automatic recovery sweeps are planned for **`VF-042`** (`#47`); controlled non-production mock pipeline handlers are planned for **`VF-045`** (`#50`); full worker CI expansion is planned for **`VF-046`** (`#51`); real AI/TTS/FFmpeg/OAuth publishing handlers belong to Milestones 06–14.

---

## Runtime Architecture

The AI worker executes strictly outside FastAPI HTTP request handlers as an independent Python 3.13 process:

- **Shared Domain Packaging (Zero `sys.path` Hacks):** Reuses authoritative SQLAlchemy 2.x ORM models (`app.models.*`), PostgreSQL URL/TLS validators (`app.db.url`), and FastAPI-independent queue/lifecycle services (`app.jobs.*`) by installing `backend/` locally via `backend/pyproject.toml` (`-e ../backend`). No ORM models or queue logic are duplicated, and `ai-worker` never imports FastAPI, Uvicorn, Argon2, Cryptography, or backend authentication settings.
- **Short-Lived Transactions Only:** Database sessions are created lazily through `WorkerDatabaseManager.session_scope()` strictly for claim, lease renewal, finalization, heartbeats, and bounded recovery sweeps. Handlers never receive raw SQLAlchemy sessions or internal `lease_token` fencing tokens.
- **Resource Envelope:** Defaults to `WORKER_MAX_CONCURRENCY=1`, `WORKER_DB_POOL_SIZE=2`, and `WORKER_DB_MAX_OVERFLOW=0` targeting a 2 vCPU / 2 GiB RAM Ubuntu 24.04 LTS ARM64 host.

---

## Directory Structure

```text
ai-worker/
├── .env.example                 # Placeholder-only worker environment template (zero real secrets)
├── README.md                    # Worker runtime guide and operational reference
├── requirements.txt             # Pinned lightweight runtime deps + local editable backend package
├── requirements-dev.txt         # Runtime deps + pinned pytest
├── worker/
│   ├── __init__.py              # Package metadata & single-source version (0.1.0)
│   ├── __main__.py              # CLI entrypoint: python -m worker [--help | --check-config | ...]
│   ├── config.py                # Standalone WorkerSettings (Pydantic v2, TLS & prod mock guards)
│   ├── context.py               # Safe handler ExecutionContext (cancel_event, progress, temp_dir)
│   ├── database.py              # Lazy WorkerDatabaseManager (pool_size=2, max_overflow=0)
│   ├── exceptions.py            # Typed worker, registry, validation, and workspace exceptions
│   ├── logging.py               # Structured UTC JSON stdout logging with secret redaction
│   ├── registry.py              # Closed allowlist JobHandler protocol & JobHandlerRegistry
│   └── workspace.py             # Sandboxed AttemptWorkspaceManager (traversal/symlink/disk guards)
└── tests/
    ├── test_worker_config.py    # Settings defaults, precedence, TLS, prod mock lockout
    ├── test_worker_database.py  # Lazy init, pool budget, rollback/close, permission matrix
    ├── test_worker_imports.py   # Clean import isolation & CLI behavior tests
    ├── test_worker_logging.py   # Structured JSON output, idempotency, secret redaction
    ├── test_worker_registry.py  # Allowlist, strict schemas, size caps, error classes, prod mock block
    └── test_worker_workspace.py # Path traversal, symlink/junction blocks, disk guard, orphan cleanup
```

---

## Installation & Setup

### Prerequisites
- Python **3.13** (Windows development, Ubuntu 24.04 LTS AMD64, or Linux ARM64)
- Isolated virtual environment inside `ai-worker/.venv` (separate from `backend/.venv`)

### Windows PowerShell Setup

```powershell
cd ai-worker
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --no-cache-dir -r requirements-dev.txt
python -m pip check
```

### Linux (Ubuntu 24.04 LTS AMD64 / ARM64) Setup

```bash
cd ai-worker
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install --no-cache-dir -r requirements-dev.txt
python -m pip check
```

> **Shared Backend Package Note:** `ai-worker/requirements.txt` includes `-e ../backend`, which installs `backend/pyproject.toml` (`viralflow-backend`) in editable mode without pulling FastAPI, Uvicorn, Argon2, or Cryptography into the worker virtual environment.

---

## Environment Variable Reference

Copy `ai-worker/.env.example` to `ai-worker/.env` for local overrides (never commit `.env` or real secrets):

| Variable | Default | Bounds / Validation | Purpose |
| :--- | :--- | :--- | :--- |
| `APP_ENV` | `development` | `development \| testing \| production` | Runtime environment profile |
| `LOG_LEVEL` | `INFO` | `DEBUG \| INFO \| WARNING \| ERROR \| CRITICAL` | Structured JSON console log level |
| `DATABASE_URL` | *(unset)* | `postgresql://` or `postgresql+psycopg://`; remote hosts require `sslmode=require\|verify-ca\|verify-full` | PostgreSQL 17 connection URL (`SecretStr`, redacted) |
| `WORKER_NAME` | `viralflow-worker` | `1..80` printable chars, no control chars | Operator-facing sanitized worker label |
| `WORKER_MAX_CONCURRENCY` | `1` | `1..4` | Concurrent job execution cap per worker process |
| `WORKER_DB_POOL_SIZE` | `2` | `1..4` | Base SQLAlchemy connection pool size |
| `WORKER_DB_MAX_OVERFLOW` | `0` | `0..2` | Overflow DB connections allowed |
| `WORKER_DB_POOL_TIMEOUT` | `10` | `1..120` s | Max wait time for a pooled DB connection |
| `WORKER_DB_CONNECT_TIMEOUT` | `10` | `1..60` s | Libpq TCP connect timeout |
| `WORKER_DB_STATEMENT_TIMEOUT` | `15` | `1..60` s | Transaction-local statement timeout for DB probes |
| `WORKER_POLL_MIN_SECONDS` | `2` | `1..300` s (`<= WORKER_POLL_MAX_SECONDS`) | Minimum adaptive poll backoff (`VF-042`) |
| `WORKER_POLL_MAX_SECONDS` | `30` | `1..600` s | Maximum adaptive poll backoff (`VF-042`) |
| `WORKER_LEASE_SECONDS` | `90` | `15..900` s | Per-claim lease duration |
| `WORKER_HEARTBEAT_INTERVAL_SECONDS` | `25` | `5..300` s (strictly `< WORKER_LEASE_SECONDS / 2`) | Lease renewal cadence (`VF-042`) |
| `WORKER_SHUTDOWN_GRACE_SECONDS` | `30` | `5..300` s | Graceful drain window on `SIGINT`/`SIGTERM` (`VF-042`) |
| `WORKER_IDLE_EXIT_SECONDS` | `120` | `0..86400` s | Neon-safe dev auto-exit after idle queue (`VF-042`) |
| `WORKER_TEMP_DIR` | `<temp>/viralflow-worker` | Valid path, no control chars or symlinks | Root directory for per-attempt workspaces |
| `WORKER_MIN_FREE_DISK_MIB` | `512` | `64..102400` MiB | Preflight free disk space threshold |
| `ENABLE_MOCK_HANDLERS` | `false` | **Hard-rejected (`true`) when `APP_ENV=production`** | Gates non-production mock handlers (`VF-045`) |

---

## Connection Budget & Least-Privilege Permission Matrix

- **Application Connection Budget:** `1` FastAPI process (`pool_size=2, max_overflow=1` → max `3`) + `1` AI Worker process (`pool_size=2, max_overflow=0` → max `2`) = **5 max application DB connections**.
- **Planned Least-Privilege Production PostgreSQL Role (`viralflow_worker` — verified in disposable PG 17 CI, never provisioned on Neon automatically):**
  - `SELECT (id, owner_id, status, version)` on `channels` (no `slug`, `display_name`, `UPDATE`, or `DELETE`)
  - `SELECT` on `channel_settings`
  - `SELECT, INSERT, UPDATE` on `jobs`, `job_attempts`, and `worker_heartbeats` (no `DELETE`)
  - `INSERT` (append-only) on `audit_logs`
  - **Zero access** to `users`, `auth_sessions`, `auth_challenges`, `auth_totp_credentials`, `auth_recovery_codes`, `auth_rate_limits`, and `social_accounts`.

---

## Handler Registration & Workspace Safety Rules

- **Closed Allowlist (`JobHandlerRegistry`):** Every handler must declare a valid lowercase `job_type`, strict Pydantic v2 `input_model` and `output_model` with `extra="forbid"`, and explicit `is_simulated` flag. Duplicate registrations, unregistered job types (`unsupported_job_type`), oversized payloads/results (`> 16 KiB` input / `> 32 KiB` result), and `mock_*` handlers in production are rejected fail-closed. Zero `eval`, `exec`, dynamic imports, or `shell=True`.
- **Sandboxed Workspaces (`AttemptWorkspaceManager`):** Allocates `<WORKER_TEMP_DIR>/<job_id>/<attempt_number>` with strict UUID/integer validation, `Path.resolve()` + `is_relative_to()` + symlink/Windows-junction blocking, `512 MiB` preflight disk check, deterministic `try/finally` cleanup, and marker-gated orphan cleanup that never touches active workspaces, unrelated user files, or `WORKER_TEMP_DIR` itself.

---

## Configuration Validation & Testing Commands

```powershell
# Inspect CLI flags (no DB connection)
python -m worker --help

# Validate configuration without opening a database connection or waking Neon
$env:APP_ENV = "development"
$env:DATABASE_URL = "postgresql+psycopg://worker:example@127.0.0.1:5432/viralflow"
python -m worker --check-config

# Run full offline worker test suite with warnings treated as errors
python -W error -m pytest -v
```

---

## IDE & Static Analysis Setup (Pyrefly)

- **Virtual Environment Selection:** Keep `ai-worker/.venv` separate from `backend/.venv`. `ai-worker/requirements.txt` installs `../backend` in editable mode (`viralflow-backend` via `backend/pyproject.toml`) without pulling FastAPI or authentication dependencies into the worker environment.
- **Pyrefly Import Resolution (`ai-worker/pyrefly.toml`):** Setuptools PEP 660 editable installs use a runtime `sys.meta_path` import hook (`__editable__.viralflow_backend-0.1.0.pth`) rather than a static filesystem path entry. To let static analyzers resolve both `worker.*` and shared `app.*` modules portably across Windows and Linux (whether opening the monorepo root `viralflow/` or `ai-worker/` independently), `ai-worker/pyrefly.toml` configures:
  ```toml
  python-version = "3.13"
  search-path = [".", "../backend"]
  ```
- **Focused Local Static Analysis:**
  ```powershell
  # From repository root (or inside ai-worker/ using `worker`)
  pyrefly dump-config ai-worker/worker/config.py backend/app/jobs/repository.py
  pyrefly check ai-worker/worker
  pyrefly check backend/app/jobs/repository.py
  ```
- **Refreshing IDE Diagnostics:** After pulling `ai-worker/pyrefly.toml` or rebuilding `ai-worker/.venv`, run **Developer: Reload Window** (or restart the Pyrefly language server) in your IDE so the updated configuration and interpreter mapping are picked up cleanly.

---

## Development vs Production Profiles

- **Development (`APP_ENV=development`):** Designed for Neon Free's fixed 5-minute auto-suspend via `--once` and `--idle-exit-seconds 120` (CLI flags prepared in `VF-041`; loop implemented in `VF-042`). `--check-config` never opens a database connection and never wakes Neon.
- **Production (`APP_ENV=production`):** Hard-blocks `ENABLE_MOCK_HANDLERS=true`, refuses `mock_*` registration/claiming/execution (including previously queued `mock_*` rows), enforces TLS (`sslmode=require|verify-ca|verify-full`) on remote PostgreSQL hosts, and supports `--daemon` mode in `VF-042`.

---

## Deferred to Later Tasks & Milestones

- **`VF-042` (`#47`):** `JobExecutor`, `WorkerRunner`, continuous adaptive polling loop, heartbeat background thread, graceful `SIGINT`/`SIGTERM` draining, and periodic stale-lease recovery sweeps.
- **`VF-045` (`#50`):** Controlled non-production mock pipeline handlers (`mock_noop`, `mock_pipeline_simulation`).
- **`VF-046` (`#51`):** Full worker GitHub Actions CI integration and ARM64 profiling.
- **Milestones 06–15:** Real AI/LLM/TTS/image adapters, FFmpeg video rendering, Google/YouTube & Meta/Facebook OAuth publishing, Dockerfiles, and AWS EC2/Caddy deployment.

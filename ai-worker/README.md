# AI Worker

Standalone asynchronous background worker service for ViralFlow (`v0.1.0`).

> **Status:** `VF-041` runtime foundation and `VF-042` execution engine (`JobExecutor`, `WorkerRunner`, adaptive polling, heartbeat & lease-renewal supervision, cooperative cancellation, hard execution timeout with `spawn` subprocess isolation, lease-margin self-abort, periodic bounded recovery/expiry sweeps, `SIGINT`/`SIGTERM` graceful shutdown, and `--once`/`--idle-exit-seconds`/`--daemon` CLI) implemented and verified locally (offline + disposable PostgreSQL 17). Controlled non-production mock pipeline handlers are planned for **`VF-045`** (`#50`); full worker CI expansion is planned for **`VF-046`** (`#51`); real AI/TTS/FFmpeg/OAuth publishing handlers belong to Milestones 06–14.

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
│   ├── database.py              # Lazy WorkerDatabaseManager (pool_size=2, max_overflow=0, permanent close)
│   ├── exceptions.py            # Typed worker, registry, timeout, DB-close, and workspace exceptions
│   ├── executor.py              # Single-job JobExecutor (claim->commit->release, HB thread, hard deadline)
│   ├── logging.py               # Structured UTC JSON stdout logging with secret redaction
│   ├── registry.py              # Closed allowlist JobHandler protocol & JobHandlerRegistry
│   ├── runner.py                # WorkerRunner (adaptive backoff, bounded sweeps, SIGINT/SIGTERM draining)
│   ├── subprocess_entry.py      # Zero-DB spawn subprocess entrypoint for enforceable timeout termination
│   └── workspace.py             # Sandboxed AttemptWorkspaceManager (traversal/symlink/disk guards)
└── tests/
    ├── __init__.py              # Test package marker for spawn subprocess unpickling
    ├── fake_handlers.py         # Picklable test-only handlers & multi-threaded SQLite test harness
    ├── test_worker_config.py    # Settings defaults, precedence, TLS, prod mock lockout
    ├── test_worker_database.py  # Lazy init, pool budget, rollback/close, permission matrix
    ├── test_worker_executor.py  # Lease fencing, heartbeats, cancellation, self-abort, subprocess kill
    ├── test_worker_imports.py   # Clean import isolation & CLI behavior tests
    ├── test_worker_logging.py   # Structured JSON output, idempotency, secret redaction
    ├── test_worker_registry.py  # Allowlist, strict schemas, size caps, error classes, prod mock block
    ├── test_worker_runner.py    # Adaptive backoff, --once, idle-exit, recovery sweeps, graceful shutdown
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
| `WORKER_POLL_MIN_SECONDS` | `2` | `1..300` s (`<= WORKER_POLL_MAX_SECONDS`) | Minimum adaptive poll backoff |
| `WORKER_POLL_MAX_SECONDS` | `30` | `1..600` s | Maximum adaptive poll backoff |
| `WORKER_LEASE_SECONDS` | `90` | `15..900` s | Per-claim lease duration |
| `WORKER_HEARTBEAT_INTERVAL_SECONDS` | `25` | `5..300` s (strictly `< WORKER_LEASE_SECONDS / 2`) | Lease renewal cadence |
| `WORKER_LEASE_SAFETY_MARGIN_SECONDS` | `10` | `2..120` s (strictly `< WORKER_LEASE_SECONDS / 2`) | Local monotonic self-abort threshold on DB disconnect |
| `WORKER_RECOVERY_INTERVAL_SECONDS` | `60` | `5..3600` s | Bounded stale-lease & overdue-job sweep cadence |
| `WORKER_SHUTDOWN_GRACE_SECONDS` | `30` | `5..300` s | Graceful drain window on `SIGINT`/`SIGTERM` |
| `WORKER_RUN_MODE` | *(unset)* | `idle_exit \| once \| daemon` | Optional run-mode override (`idle_exit` in dev, `daemon` in prod) |
| `WORKER_IDLE_EXIT_SECONDS` | `120` | `0..86400` s | Neon-safe dev auto-exit after idle queue |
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

## Execution Engine, Thread/Process Ownership & CLI (`VF-042`)

- **`WorkerRunner` Lifecycle (`worker/runner.py`):** Generates a process-unique `worker_id`, cleans confirmed orphaned temp workspaces on startup, registers `idle` liveness in `worker_heartbeats`, skips claiming safely when no handlers are registered (`worker.empty_registry`), polls with bounded adaptive backoff (`2s -> 5s -> 10s -> 30s`, resetting immediately after claiming work), handles transient DB errors with bounded reconnect backoff, runs non-overlapping maintenance sweeps (`recover_stale_leases(limit=20)` + `expire_overdue_jobs(limit=50)` every ~60s; never runs automatic retention), and writes a final `offline` heartbeat before permanently closing `WorkerDatabaseManager` (`db_manager.close()`).
- **`JobExecutor` Lifecycle (`worker/executor.py`):** Captures a conservative pre-claim monotonic timestamp BEFORE opening the claim transaction (so claim, validation, and workspace preparation latency always count against the lease and execution budget), commits claim + `busy` heartbeat, and releases the SQLAlchemy `Session` immediately. Skips handler startup if the execution deadline or safe lease window is already exhausted. Never shares a `Session` across threads and never holds an open transaction during handler runtime.
- **Heartbeat, Blocked-Renewal Protection & Hard Deadline:** A dedicated daemon heartbeat thread opens independent short-lived sessions (with transaction-local PostgreSQL `statement_timeout`) to renew the 5-point fenced lease and flush coalesced progress updates. Confirmed lease expiry is anchored monotonically via DB timestamp deltas (immune to host clock skew). For leases expiring strictly before `execution_deadline_at`, the main supervisor independently enforces `remaining_confirmed_lease <= WORKER_LEASE_SAFETY_MARGIN_SECONDS` (`10s`) even if the **first** renewal blocks indefinitely (`failures == 0`) or the heartbeat thread crashes unexpectedly, while still permitting healthy short-duration jobs whose lease is capped by `execution_deadline_at` to run cleanly up to their deadline. Late renewal responses after local abort cannot undo abort state or write completion.
- **Process & Environment Isolation + Deadlock-Free IPC (`worker/subprocess_entry.py`):** Default `execution_mode="subprocess"` launches handlers via `subprocess.Popen` with an explicit minimal allowlisted OS environment (never mutating parent `os.environ`) and `cwd=attempt_dir` — excluding `DATABASE_URL`, `AUTH_*`, `TOTP_*`, OAuth/cloud secrets, and preventing accidental `.env` auto-loading. Child-side handler resolution prefers **static allowlisted `handler_factory_id` factories** (`TRUSTED_HANDLER_FACTORIES`; strictly required when `APP_ENV=production`, zero pickled runtime objects crossing IPC, and zero arbitrary import paths from DB job payloads). Outside production, any fallback pickled handler undergoes deep recursive sensitive-state inspection (including nested `WorkerSettings`, `SecretStr`, DB `Engine`/`Session`, `WorkerLeaseProof`, closures, `__slots__`, and credential-bearing dicts/URLs) and fails closed with `handler_not_isolatable` without falling back to in-process execution. Subprocess `stdin` initialization writes run asynchronously in a bounded writer thread so a non-reading child or large init payload never blocks lease, cancellation, shutdown, or deadline supervision; progress and terminal results stream over bounded NDJSON stdio IPC consumed concurrently while the child runs (preventing OS pipe buffer deadlocks and rejecting oversized `> 64 KiB` / `1 MiB` outputs cleanly), and timeouts enforce genuine OS `terminate()` → `kill()` → `wait()` before cleaning up the attempt workspace. *(Note: this provides clean process/environment credential isolation and enforceable termination on Windows and Linux ARM64, not OS-kernel sandboxing such as seccomp/containers, which belong to Milestone 15.)*
- **Disposable PostgreSQL 17 Verifier Safeguards (`scripts/verify_worker_pg17.py`):** Refuses to execute unless `VF_DISPOSABLE_PG17_URL` targets loopback (`127.0.0.1`/`localhost`/`::1`), matches `^viralflow_(ci|tmp)_pg17_[a-z0-9_]+$` with zero connection-redirect query parameters (`host`, `hostaddr`, `service`, `options`, etc.), verifies actual connected PostgreSQL 17 identity (`public` schema) and positive database ownership marker (`COMMENT ON DATABASE ... IS 'viralflow-disposable-pg17-test-db'`) via explicit runtime errors (never `assert`), and isolates temporary least-privilege role verification using unique per-run `vf_tmp_worker_*` roles dropped strictly if created by that run.
- **Heartbeat Finalization Containment:** Before any terminal DB write, `JobExecutor` stops and joins the heartbeat thread with a bounded wait and verifies `not hb_thread.is_alive()`. If the heartbeat thread remains blocked, terminal finalization and `idle` updates are skipped (preventing concurrent DB races), `WorkerDatabaseManager.close()` blocks further DB sessions, and `WorkerRunner` exits deterministically with code `4` (`EXIT_HUNG_HANDLER`) for clean supervisor restart.
- **Graceful Shutdown (`SIGINT` Windows/Linux, `SIGTERM` Linux):** Stops claiming immediately, marks `draining`, waits up to `WORKER_SHUTDOWN_GRACE_SECONDS` (`30s`) while maintaining safe lease supervision, stops active execution on grace expiration while preserving recoverability, attempts one bounded `offline` heartbeat, and permanently disposes the engine.
- **Deterministic CLI Exit Codes:**
  - `0` (`EXIT_OK`): Clean completion (`--check-config`, `--once`, `--idle-exit-seconds`, or graceful signal shutdown)
  - `1` (`EXIT_ERROR`): Unexpected fatal runtime error
  - `2` (`EXIT_CONFIG_ERROR`): Invalid CLI arguments, invalid configuration, or missing `DATABASE_URL`
  - `4` (`EXIT_HUNG_HANDLER`): Uncooperative in-process handler containment exit

---

## Development vs Production Profiles

- **Development (`APP_ENV=development`):** Defaults to `--idle-exit-seconds 120` (or explicit `--once` to process at most one eligible job). Internal idle heartbeats and periodic recovery sweeps **never** reset the idle-exit timer; on exit, the worker marks `offline` and permanently disposes its SQLAlchemy engine so Neon Free compute reaches its fixed 5-minute auto-suspend. `--check-config` never opens a database connection.
- **Production (`APP_ENV=production`):** Defaults to `--daemon` (`WORKER_RUN_MODE=daemon`), hard-blocks `ENABLE_MOCK_HANDLERS=true`, refuses `mock_*` registration/claiming/execution (including previously queued `mock_*` rows via defense-in-depth in both registry and `JobExecutor`), and enforces TLS (`sslmode=require|verify-ca|verify-full`) on remote PostgreSQL hosts.

---

## Deferred to Later Tasks & Milestones

- **`VF-043` / `VF-044` (`#48`, `#49`):** Backend Jobs/Workers REST APIs and frontend Job Queue & Worker monitoring UI.
- **`VF-045` (`#50`):** Controlled non-production mock pipeline handlers (`mock_noop`, `mock_pipeline_simulation`); until then, the default CLI registry is intentionally empty and never claims unsupported jobs.
- **`VF-046` (`#51`):** Full worker GitHub Actions CI integration and ARM64 RSS profiling.
- **Milestones 06–15:** Real AI/LLM/TTS/image adapters, FFmpeg video rendering, Google/YouTube & Meta/Facebook OAuth publishing, Dockerfiles, and AWS EC2/Caddy deployment.

# AI Worker Runtime, Security & Resource Architecture

> **Status:** Milestone 05 architecture and implementation complete on `feature/job-queue-ai-worker` (**VF-037**–**VF-046**, pending PR review & merge into `dev`).
> - **Implemented & Verified (`VF-041`–`VF-046`):** Standalone `ai-worker/` Python 3.13 package (`worker/`), clean local backend packaging (`backend/pyproject.toml`, `-e ../backend`, zero `sys.path` hacks, zero FastAPI/auth imports), `WorkerSettings`, lazy `WorkerDatabaseManager` (`pool_size=2, max_overflow=0`, permanent `close()` lockout), structured UTC JSON logging with secret redaction, `JobHandler` / `JobHandlerRegistry`, `ExecutionContext`, sandboxed `AttemptWorkspaceManager`, hardened `JobExecutor` (pre-claim monotonic anchor, independent blocked-heartbeat lease-margin protection, heartbeat-join containment before finalization, `subprocess.Popen` minimal allowlisted environment isolation with `cwd=attempt_dir`, static allowlisted handler factories, bounded deadlock-free NDJSON stdio IPC, enforceable OS termination, cooperative timeout/cancel deadline recovery), `WorkerRunner` (`SIGINT`/`SIGTERM` draining, Neon-safe `--once`/`--idle-exit-seconds`/`--daemon` CLI), deterministic non-production mock handlers (`mock_noop`, `mock_pipeline_simulation` — hard-blocked in production), real PostgreSQL 17 stability verifier (`ai-worker/scripts/verify_worker_pg17.py`), Linux ARM64 worker runtime verifier (`ai-worker/scripts/verify_ci_arm64_worker.py`), and local process-tree RSS profiling. Updated AMD64 & Linux ARM64 CI workflow runs remotely upon owner push.
> - **Deferred (Milestones 06–15):** Real AI/LLM/TTS/image handlers, FFmpeg rendering subprocesses, Google/Meta OAuth token handling, automated publishing, and Docker/EC2 deployment.
> - **Companion Documents:** [Background Job Queue Design](background-job-queue-design.md) · [Jobs REST API Contract](../api/jobs-api.md) · [ADR-0004](../decisions/0004-background-job-queue-and-worker-architecture.md)

---

## 1. Proposed Package Layout & Process Entrypoint (`VF-041`, `VF-042`)

```text
ai-worker/
├── .env.example                 # Placeholder-only worker environment template (zero real secrets)
├── requirements.txt             # Pinned lightweight runtime deps (Python 3.13, AMD64 & ARM64)
├── requirements-dev.txt         # Runtime + pinned pytest/test deps
├── worker/
│   ├── __init__.py              # Package metadata & version
│   ├── __main__.py              # CLI entrypoint: python -m worker [--check-config | --once | --idle-exit-seconds N | --daemon]
│   ├── config.py                # Standalone WorkerSettings (zero FastAPI/auth/MFA/CSRF settings)
│   ├── logging.py               # Structured UTC console logging to stdout with secret redaction
│   ├── context.py               # ExecutionContext (cancel_event, progress reporter, sandboxed temp_dir, deadline)
│   ├── registry.py              # Strict allowlisted JobHandler protocol & JobHandlerRegistry
│   ├── workspace.py             # AttemptWorkspaceManager (path-traversal guard, disk check, orphan cleanup)
│   ├── executor.py              # Single-job JobExecutor (heartbeat thread, hard deadline, lease-loss abort)
│   ├── runner.py                # WorkerRunner (polling backoff, recovery sweeps, SIGINT/SIGTERM draining)
│   └── handlers/
│       ├── __init__.py          # Conditional handler registration (mock handlers forbidden in production)
│       └── mock.py              # Deterministic non-production mock handlers (VF-045)
└── tests/                       # Offline pytest -W error test suite
```

---

## 2. Shared Packaging & Configuration Isolation (`VF-041`)

### Clean Local Packaging Boundary (No Fragile `sys.path` Hacks)
- `backend/` remains the **single authoritative owner** of SQLAlchemy 2.x ORM models (`app/models/`), Alembic migrations (`alembic/versions/`), base DB utilities (`app/db/`), and the FastAPI-free queue domain package (`app/jobs/`).
- Rather than duplicating ORM models, using brittle `sys.path.insert(...)` calls at runtime, or prematurely extracting a third monorepo package, `VF-041` will add a minimal PEP 621 `backend/pyproject.toml` so `ai-worker` installs the backend package locally in editable/non-FastAPI-dep mode (e.g. `pip install --no-deps -e ../backend` in local dev, CI, and future Docker multi-stage builds).
- **Strict Import Boundary (Enforced in CI Tests):** `ai-worker/worker/` may import **only** from FastAPI-independent modules (`app.db.base`, `app.db.session` engine helpers, `app.models.*`, `app.jobs.*`). Automated tests in `VF-041` will assert that importing `worker` never imports `fastapi`, `starlette`, `uvicorn`, `argon2`, or `app.auth.*`.

### Isolating Worker Configuration from Existing Combined Backend `Settings`
Inspection of `backend/app/core/config.py` shows that `Settings` currently combines database pooling settings (`DATABASE_URL`, `DB_POOL_SIZE`, timeouts) with API/authentication fields (`AUTH_CSRF_SECRET`, `TOTP_ENCRYPTION_KEYS`, `AUTH_HASH_PEPPER`, `TRUSTED_ORIGINS`, `API_DOCS_ENABLED`, Argon2 parameters).

To prevent leaking API/authentication configuration into `ai-worker`:
- `VF-041` defines an independent **`WorkerSettings(BaseSettings)`** in `ai-worker/worker/config.py` reading `ai-worker/.env` (optional) and environment variables, reusing only the pure PostgreSQL URL & remote TLS `sslmode` validation helper (`normalize_database_url`).
- `ai-worker` requires **zero** MFA encryption keys, CSRF secrets, password peppers, CORS origins, or session settings.
- `ai-worker` constructs its own lightweight SQLAlchemy engine directly (`pool_size = WORKER_DB_POOL_SIZE` default `2`, `max_overflow = WORKER_DB_MAX_OVERFLOW` default `0`, `pool_pre_ping = True`, `hide_parameters = True`).

### Worker CLI Modes & Lifecycle Defaults
| Mode / Flag | Intended Environment | Behavior |
| --- | --- | --- |
| `python -m worker --check-config` | Any (CI / Dev / Ops) | Validates `WorkerSettings` (including TLS & production mock lockout) and exits `0` without connecting to PostgreSQL. |
| `python -m worker --once` | **Local Dev (Neon-safe)** | Registers worker, claims and runs at most **1** eligible job (or exits immediately if queue is empty), marks `offline`, disposes engine, exits `0`. |
| `python -m worker --idle-exit-seconds 120` | **Local Dev Default** | Polls while work exists; once queue remains empty for `120s`, writes `worker_heartbeats.status = 'offline'`, stops all timers, disposes engine, and exits cleanly so Neon Free compute reaches its 5-minute auto-suspend. |
| `python -m worker --daemon` | **Production (`WORKER_RUN_MODE=daemon`)** | Runs continuously with adaptive idle polling backoff (`2s → 5s → 10s → 30s`), periodic bounded recovery sweeps (`60s`), and `SIGINT`/`SIGTERM` graceful draining. |

---

## 3. Execution Engine, Timeouts & Hung-Handler Containment (`VF-042`)

### Worker Identity & Heartbeat Lifecycle
- **Identity:** `worker_id` = deterministic process-unique identifier (`<sanitized_worker_name>-<short_uuid>`, `<= 128` chars); `worker_name` = human-readable operator label (default `viralflow-worker`, surfaced in UI without host IPs or local paths).
- **Startup:** Validates config → cleans orphaned directories under `WORKER_TEMP_DIR` → upserts `worker_heartbeats` (`status='idle'`, `supported_job_types`, `concurrency_limit=1`, sanitized `runtime_metadata`).
- **Active Execution:** Updates `worker_heartbeats` (`status='busy'`, `current_job_id`) when claiming; a lightweight daemon heartbeat thread renews the job lease every `WORKER_HEARTBEAT_INTERVAL_SECONDS` (`25s` default, strictly `< WORKER_LEASE_SECONDS` `90s`).
- **Graceful Shutdown (`SIGINT` / `SIGTERM`):** Immediately marks `draining` (stops claiming new jobs), waits up to `WORKER_SHUTDOWN_GRACE_SECONDS` (`30s`) for any active job to finish or honor cooperative cancellation, marks `offline` with `current_job_id = NULL`, stops all timers, cleans up temp workspace, and calls `engine.dispose()`.

### Timeout, Lease-Loss Self-Abort & Python Thread Limitation
Because Python cannot safely force-kill an arbitrary blocked OS thread inside the same interpreter process, Milestone 05 distinguishes **database deadline guarantees** from **OS process termination guarantees**:

1. **Authoritative Database Deadline (`execution_deadline_at`):** Set at claim to `db_now + timeout_seconds`. The heartbeat thread **cannot** extend a lease past `execution_deadline_at` (`renew_job_lease` clamps `lease_expires_at <= execution_deadline_at` and rejects renewal once `clock_timestamp() >= execution_deadline_at`). Therefore, a hanging handler whose heartbeat thread is still alive can **never** hold a job lease indefinitely.
2. **Cooperative Cancellation & Wall-Clock Timer (`ExecutionContext`):** Every Milestone 05 handler (including controlled mock handlers) checks `ctx.cancel_event` and `ctx.remaining_deadline_seconds()`. An independent wall-clock timer sets `cancel_event` when `timeout_seconds` elapses; future external API calls (Milestones 06–08) MUST enforce bounded socket/HTTP timeouts strictly below `remaining_deadline_seconds()`.
3. **Heartbeat Failure / DB Disconnect Self-Abort:** The worker tracks the last confirmed `lease_expires_at` using `time.monotonic()`. If consecutive heartbeat renewals fail (e.g. database outage) and remaining local lease margin drops below a safety threshold (e.g., `10s`), the worker proactively sets `ctx.cancel_event` to **self-abort execution** rather than continuing blindly past lease expiration.
4. **Non-Cooperative / Permanently Hung Handler Containment:** If a pure-Python handler ignores `cancel_event` and remains stuck past `execution_deadline_at + grace_seconds`, the worker **MUST NOT spawn additional concurrent jobs** (preventing unbounded thread/memory accumulation); instead, it marks itself `draining`/`offline` and exits with a non-zero exit code so the process supervisor (Docker `restart: unless-stopped` / systemd) restarts a clean worker process while PostgreSQL stale-lease recovery marks the orphaned attempt `lease_expired` / `timed_out`.
5. **Subprocess Isolation for Future Heavy Media Workloads (Milestone 09):** CPU-intensive FFmpeg/FFprobe rendering commands will run exclusively inside child `subprocess.Popen` processes (using argument arrays, never `shell=True`) that **can** be deterministically terminated (`terminate()` → `kill()`) on timeout or cancellation.

### Temporary Workspace Lifecycle (`AttemptWorkspaceManager`)
- Creates `<WORKER_TEMP_DIR>/<job_id>/<attempt_number>` with `Path.resolve()` + `is_relative_to(base_dir)` validation (blocking path traversal).
- Runs a **free-disk preflight check** (`shutil.disk_usage`, default `WORKER_MIN_FREE_DISK_MIB = 512 MiB`) before claiming work; if disk space is insufficient, the worker refuses to claim new jobs, logs a sanitized warning, and backs off rather than crashing mid-render.
- Cleans up every per-attempt directory in a `try/finally` block on completion, failure, cancellation, or lost lease, and sweeps leftover directories on worker startup following an unclean crash.

---

## 4. Security Architecture & Least-Privilege Database Permissions (`VF-041`, `VF-045`)

### Least-Privilege Worker PostgreSQL Permission Matrix *(Planned Production Role — Not Provisioned Now)*

> **PostgreSQL Row-Locking Privilege Note:** In PostgreSQL, `SELECT ... FOR UPDATE` requires the `UPDATE` privilege on every table locked by the clause. Because `claim_next_job` uses `SELECT ... FROM jobs j JOIN channels c ON c.id = j.channel_id ... FOR UPDATE OF j SKIP LOCKED`, PostgreSQL locks **only `jobs` (`j`)** and **never locks `channels` (`c`)**. This enables a strict least-privilege `viralflow_worker` role with read-only access to `channels` and zero access to authentication or credential tables:

| Table | `SELECT` | `INSERT` | `UPDATE` | `DELETE` | Rationale / Scope |
| --- | :---: | :---: | :---: | :---: | --- |
| `jobs` | Yes | No *(M05)* | Yes | Opt-in CLI only | Claim (`FOR UPDATE OF j`), renew lease, progress, finalize, stale recovery |
| `job_attempts` | Yes | Yes | Yes | Opt-in CLI only | Insert `running` attempt; atomic finalization (`succeeded`/`failed`/`lease_expired`) |
| `worker_heartbeats` | Yes | Yes | Yes | Opt-in CLI only | Upsert own liveness row (`idle`/`busy`/`draining`/`offline`) |
| `channels` | **Yes (columns: `id, owner_id, status, version`)** | No | No | No | Verify `status = 'active'` during claim; never mutates channels |
| `channel_settings` | **Yes** | No | No | No | Future Milestones 06–11 read channel language, niches, duration, and quotas |
| `audit_logs` | No | **Yes (append-only)** | No | No | Record worker/recovery events (`actor_id = NULL`, sanitized `details` only) |
| `users` | **NO** | **NO** | **NO** | **NO** | Worker never reads emails, Argon2id password hashes, or admin profile |
| `auth_sessions`, `auth_challenges`, `auth_totp_credentials`, `auth_recovery_codes`, `auth_rate_limits` | **NO** | **NO** | **NO** | **NO** | Strictly isolated from worker process |
| `social_accounts` (`credential_ref`) | **NO** *(M05)* | **NO** | **NO** | **NO** | Milestone 05 worker never touches platform accounts or OAuth credentials |

### Defense-in-Depth Security Controls
- **Closed Handler Allowlist:** `JobHandlerRegistry` accepts only explicitly registered Python handler classes; unregistered `job_type` values fail closed (`unsupported_job_type`). Zero `eval`, `exec`, dynamic imports from payloads, or shell interpolation.
- **Defense-in-Depth Production Mock Rejection (5 Independent Layers):**
  1. `backend/app/core/config.py`: rejects `ENABLE_MOCK_JOBS=true` when `APP_ENV=production`.
  2. `POST /api/v1/jobs/mock` & `/retry`: return `403 mock_jobs_disabled` when `APP_ENV=production` or `ENABLE_MOCK_JOBS=false`.
  3. `ai-worker/worker/config.py`: rejects `ENABLE_MOCK_HANDLERS=true` when `APP_ENV=production`.
  4. `JobHandlerRegistry` + `claim_next_job`: mock handlers are never registered in production and `claim_next_job` filters `job_type = ANY(:supported_types)`, so **previously queued `mock_*` rows are never claimed in production**.
  5. `JobExecutor` safety net: if a `mock_*` job type is ever passed to execution in `APP_ENV=production`, it immediately fails permanently (`mock_disabled_in_production`) without invoking any handler.
- **Redaction & Logging:** Sensitive keys (`password`, `token`, `secret`, `credential`, `authorization`, `api_key`, `cookie`, `dsn`, `database_url`) are rejected from job payloads and scrubbed from structured UTC console logs and DB error columns (`last_error_message <= 500` chars).

---

## 5. Resource, Connection & Cost Management (`VF-041`, `VF-046`)

### Application Database Connection Budget (Exact)
| Process Topology | Pool Settings | Max App Connections | Notes |
| --- | --- | :---: | --- |
| **1 FastAPI + 1 AI Worker *(Default Initial Target)*** | API: `pool_size=2, max_overflow=1` (`3`) · Worker: `pool_size=2, max_overflow=0` (`2`) | **5** | Idle: `0–2` lazy connections; leaves ample margin under PostgreSQL `max_connections` (`30+`) for Alembic CLI, admin CLI, and monitoring. |
| **2 FastAPI + 1 AI Worker *(If Scaled Later)*** | API: `2 × 3` (`6`) · Worker: `2` | **8** | Must be explicitly verified against DB `max_connections` before ever running Uvicorn with `--workers > 1`. |

*Note:* Application connection caps are distinct from PostgreSQL server-wide `max_connections` (which also reserves slots for superuser maintenance, Alembic `NullPool` runs, and backups).

### Actual Local Process-Tree RSS Measurements (`VF-046`)
Measured locally on **Windows 11 (AMD64), Python `3.13.6`** using Win32 `CreateToolhelp32Snapshot` + `GetProcessMemoryInfo` (`WorkingSetSize`, full process trees including real `python.exe` + isolated handler subprocess) sampled every `250 ms` (`20` samples) against a disposable local PostgreSQL 17 container during `mock_pipeline_simulation` (`scenario=temp_file_check`, `step_delay_ms=700`, `1` FastAPI + `1` Worker + `1` isolated child subprocess):

| Measurement State | Measured RSS (MiB) | Notes |
| --- | :---: | --- |
| **FastAPI idle** (`uvicorn app.main:app`, after `/ready`) | **96.77 MiB** | Single Uvicorn process (`pool_size=2, max_overflow=1`, max 3 DB conns) |
| **AI Worker idle** (before first job claim) | **32.83 MiB** | Single worker process (`pool_size=2, max_overflow=0`, max 2 DB conns) |
| **Combined idle (FastAPI + AI Worker)** | **129.60 MiB** | ~6.3% of a 2 GiB RAM host |
| **Running mock job — FastAPI peak** | **96.77 MiB** | Unchanged while worker executes asynchronously |
| **Running mock job — Worker parent peak** | **79.20 MiB** | After lazy SQLAlchemy/Psycopg claim & heartbeat warmup |
| **Running mock job — Worker isolated child peak** | **65.30 MiB** | Isolated `worker.subprocess_entry` process |
| **Combined peak during mock execution (3 processes)** | **241.25 MiB** | ~11.8% of a 2 GiB RAM host |
| **Post-job settled (FastAPI + Worker)** | **175.92 MiB** | `96.76` API + `79.16` Worker; **`0` orphan children**, **`0` leftover temp files**, **`0` active DB sessions after stop** |

> **Important Measurement Caveat:** These are actual **Windows 11 AMD64 mock-workload measurements**, not Linux ARM64 EC2 measurements and not real AI/TTS/FFmpeg measurements. Linux ARM64 OS/Docker/Caddy overhead and future Milestone 06–12 FFmpeg/AI workloads must be empirically re-measured on the target Ubuntu 24.04 ARM64 host.

### Separate Deployment Profiles (Measured Mock Baseline vs. Unverified Future Estimates)
> **Official Neon Free Plan Reference:** Per official Neon documentation (`neon.tech/docs`), the Neon Free plan enforces a **fixed 5-minute (`300s`) auto-suspend timeout** (non-configurable on Free) and provides **100 CU-hours/project/month** (autoscaling up to `2 CU`, minimum `0.25 CU`; suspended time consumes `0` CU-hours). Continuous `30s` polling keeps Neon awake 24/7 (`~180 CU-hours/month` at `0.25 CU`), **exceeding** the Free allowance.

| Profile | Idle RAM | Peak RAM | DB Connections | Neon / Cloud Cost & Operational Notes |
| --- | --- | --- | :---: | --- |
| **1. Local Dev + Neon PostgreSQL Free** | **Measured (Win11):** `129.6 MiB` (API + idle worker) | **Measured (Win11 mock):** `241.3 MiB` (`--once` or `--idle-exit-seconds=120`) | `0–3` API; `0–2` Worker (**0 after idle exit**) | Worker exits after `120s` idle (stopping heartbeats & disposing engine) and `/jobs` stops polling at `0` active jobs so Neon reaches its 5-min auto-suspend. **Trade-off:** Existing `/overview` `120s` `/ready` polling keeps Neon awake while an `/overview` tab stays visible (pauses automatically when tab is hidden/closed). |
| **2. Production + External Managed PostgreSQL** *(2 vCPU / 2 GiB EC2 app host)* | **Estimated:** ~350–550 MiB *(OS + Docker + Caddy + measured ~130–176 MiB app baseline)* | **Estimated (pre-FFmpeg):** ~450–680 MiB *(incl. child process + Argon2 peak ~38 MiB)* | Max **5** | Daemon worker (`2s..30s` adaptive backoff + `60s` sweep). **Do not assume `$0` cost** for external DB—compute hours depend on external provider tier and measured query frequency. |
| **3. Production + Self-Hosted PostgreSQL 17** *(same 2 vCPU / 2 GiB EC2)* | **Estimated:** ~600–900 MiB *(adds PG 17 `shared_buffers=256MB, max_connections=30`)* | **Estimated (pre-FFmpeg):** ~850 MiB–1.15 GiB | Max **5** | Expected to fit within a 2 GiB EC2 host pre-FFmpeg; must be verified on real Linux ARM64 before production launch. |
| **4. Future Production + FFmpeg / AI Workloads (Milestones 06–12)** | Same as Profile 2 or 3 | **Unmeasured Estimate:** +300–650 MiB RAM burst, `100–200%` CPU, `100–400 MiB` temp disk per render | Max **5** (`0` held during render) | Combined single-node peak with self-hosted PG could reach **1.3–1.9 GiB RAM**. **2 GiB RAM sufficiency for real FFmpeg/AI workloads is NOT claimed or confirmed**—must be empirically measured in Milestones 09–15. |

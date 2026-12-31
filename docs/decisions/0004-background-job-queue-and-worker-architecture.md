# ADR-0004: Background Job Queue, AI Worker Execution & Monitoring Architecture

- **Status:** Accepted Architecture Baseline (**VF-037** committed; **VF-038** & **VF-038B** additive Alembic revision `9f4a2c8e6b1d` verified on PostgreSQL 17 & Linux ARM64 CI Run #30 and applied with zero drift to the Neon development database; **VF-039** PostgreSQL job queue repository & worker heartbeat primitives verified on CI Run #33; **VF-040** 7-state lifecycle, 5-point lease fencing, retry/cancellation/recovery, channel archive hook & opt-in retention helpers implemented and verified locally with offline tests + 3× disposable PostgreSQL 17 runs, pending CI push; worker runtime, job APIs, mock handlers, and UI planned across `VF-041`–`VF-046`)
- **Date:** 2026-12-30
- **Related Documents:** [Background Job Queue Design](../architecture/background-job-queue-design.md), [AI Worker Design](../architecture/ai-worker-design.md), [Jobs REST API Contract](../api/jobs-api.md), [Database Design](../architecture/database-design.md), [Channel Management Architecture](../architecture/channel-management-design.md), [Authentication Architecture](../architecture/authentication-design.md), [ADR-0001: Database Architecture](0001-database-architecture.md), [ADR-0002: Authentication Architecture](0002-authentication-architecture.md), [ADR-0003: Channel Management Architecture](0003-channel-management-architecture.md)
- **Related GitHub Issues:** Milestone `#5` (`Background Job Queue & AI Worker Foundation`) — `#42` (`VF-037`), `#43` (`VF-038`), `#44` (`VF-039`), `#45` (`VF-040`), `#46` (`VF-041`), `#47` (`VF-042`), `#48` (`VF-043`), `#49` (`VF-044`), `#50` (`VF-045`), `#51` (`VF-046`)

---

## 1. Context

Milestones 01–04 (`PR #41`, `main` @ `a72f2dd`) established ViralFlow's control-plane foundation:

- **Backend (`backend/`):** FastAPI (`v0.1.0`), Pydantic v2 configuration, synchronous SQLAlchemy 2.x + Psycopg 3, `11` implemented PostgreSQL 17 tables (`users`, `channels`, `channel_settings`, `channel_schedule_slots`, `social_accounts`, `auth_sessions`, `auth_challenges`, `auth_totp_credentials`, `auth_recovery_codes`, `auth_rate_limits`, `audit_logs`) plus `alembic_version` at single head `7e3c9b4d1a2f`, private single-administrator Argon2id + RFC 6238 TOTP MFA + CSRF authentication, and all `19` `/api/v1/channels` endpoints.
- **Frontend (`frontend/`):** React 19 + TypeScript + Vite 8 + Tailwind CSS v4 admin dashboard (ViralFlow UI Design V1), responsive desktop/mobile navigation, Global Channel Selector, live Overview readiness, static-only production PWA, and GitHub Actions CI.
- **Active Development Channel:** Editorial brand **TwistLoop** is configured in development with safe manual defaults (`automation_mode='manual'`, `auto_generate=false`, `auto_publish=false`, `require_manual_review=true`) and two pre-OAuth destinations (`youtube`, `facebook`, both `pending`). Real YouTube channels and Facebook Pages have **not** been created yet.

## 2. Problem Statement

Upcoming milestones (Milestones 06–14) introduce long-running, failure-prone, and resource-intensive workloads: trend discovery, AI script generation, voice synthesis, visual asset retrieval, FFmpeg vertical video rendering, multi-platform publishing, analytics ingestion, and temporary media cleanup. Running these operations inside FastAPI HTTP handlers would block request workers, lose work on server restarts, fail without bounded retry/recovery, and exhaust CPU/RAM on a resource-constrained host.

ViralFlow needs an asynchronous job queue, a dedicated background worker runtime, and operator visibility into job and worker health **without** introducing paid infrastructure, extra message brokers, schema duplication, or unverified production assumptions.

## 3. Business & Technical Requirements

### Business Requirements
- Operate independently of real YouTube/Facebook accounts, OAuth credentials, and paid AI/TTS APIs during Milestone 05 via a controlled, non-production mock execution pipeline.
- Preserve strict per-channel isolation across multiple independent editorial brands with zero hardcoded brand names or channel count limits.
- Preserve safe manual defaults and prevent accidental content generation or publishing.
- Maintain zero additional out-of-pocket infrastructure spending during development and initial launch (subject to verified free-tier limits and eligible cloud credits).

### Technical Requirements & Constraints
- **Stack Compatibility:** Python 3.13, FastAPI, synchronous SQLAlchemy 2.x + Psycopg 3, Alembic, PostgreSQL 17, React 19 + TypeScript + TanStack Query, Linux AMD64 and ARM64.
- **Target Deployment Envelope:** Initial deployment targets a single AWS EC2 Ubuntu 24.04 LTS ARM64 instance (~2 vCPU, 2 GiB RAM) running 1 FastAPI process and 1 AI worker process by default (2 GiB RAM sufficiency for future FFmpeg workloads remains **unconfirmed until measured**).
- **Development Database:** Neon PostgreSQL 17 Free (fixed **5-minute** auto-suspend timeout, **100 CU-hours/project/month** allowance).
- **Security Continuity:** Reuse Milestone 02 MFA session authentication, Origin + session-bound CSRF, `Cache-Control: no-store`, strict `channels.owner_id == current_user.id` scoping, and server-side-only credentials.

---

## 4. Selected Architecture Decisions

Milestone 05 adopts fifteen cohesive decisions:

1. **PostgreSQL-Backed Queue Using `SELECT ... FOR UPDATE SKIP LOCKED`:** Persist background jobs in PostgreSQL (`jobs`, `job_attempts`, `worker_heartbeats`) chained additively to Alembic head `7e3c9b4d1a2f`, claiming due work atomically with `FOR UPDATE OF j SKIP LOCKED LIMIT 1`.
2. **Dedicated Python 3.13 AI Worker Process (`ai-worker/`):** Run background execution in an independent process (`python -m worker`) outside FastAPI HTTP request handlers, preserving independent lifecycle, crash isolation, and future containerization.
3. **Short-Lived Database Transactions:** Open PostgreSQL transactions solely for enqueue, claim, lease/progress renewal, finalization, cancellation, retry, and bounded recovery sweeps (milliseconds). Never hold a database transaction or connection open during handler execution.
4. **Honest At-Least-Once Delivery Semantics:** Guarantee at-least-once execution with database-level deduplication and fencing; never claim false exactly-once execution across network splits or process crashes. Future external publishing/API side effects must additionally apply domain-level request keys and `uncertain` receipt reconciliation.
5. **5-Point Lease Token Fencing & Hard Execution Deadlines:** Rotate a UUID `lease_token` on every claim and require every worker write to atomically validate `(job_id, lease_token, active attempt_id, authorized status, lease_expires_at > clock_timestamp())` plus `execution_deadline_at > clock_timestamp()` after acquiring the row lock. An expired worker cannot renew or finalize a job even before the recovery sweep runs, and active heartbeats can never extend a hanging job past `timeout_seconds`.
6. **Request-Fingerprint Idempotency:** Scope `idempotency_key` per `(channel_id, idempotency_key)` paired with a deterministic SHA-256 `request_fingerprint`. Identical key + identical fingerprint returns the existing job idempotently; identical key + different fingerprint returns `409 job_idempotency_conflict`. Manual retries lock the original terminal job and deduplicate concurrent/repeated clicks.
7. **Bounded Retries, Crash Recovery & Safe 30-Day Retention:** Separate automatic retries (same logical job, new `job_attempts` row, capped exponential backoff + jitter up to `max_attempts <= 10`) from manual retries (new logical job linked via composite same-channel `retried_from_job_id` FK, preserving terminal history). Bounded stale-lease recovery sweeps reclaim crashed workers; an explicit opt-in leaf-first 30-day cleanup policy preserves active retry chains, `ON DELETE RESTRICT` integrity, and permanent `audit_logs`.
8. **Single Heavy Job Execution by Default (`WORKER_MAX_CONCURRENCY=1`):** Default to 1 active job per worker process (and 1 active job per channel) with 1 FastAPI process (`pool_size=2, max_overflow=1` = max 3 connections) + 1 worker process (`pool_size=2, max_overflow=0` = max 2 connections) = **5 max application DB connections**.
9. **Independent Worker Configuration & Least-Privilege Security Boundary:** Define a standalone `WorkerSettings` model in `ai-worker/` requiring zero FastAPI, Uvicorn, Argon2, CSRF, or TOTP/MFA secrets, and design worker queries upfront for a least-privilege PostgreSQL role with zero access to authentication or credential tables.
10. **Shared FastAPI-Independent Backend Domain Modules via Clean Local Packaging:** Reuse `backend` SQLAlchemy models (`app.models`), DB primitives (`app.db`), and FastAPI-free queue services (`app.jobs`) through a clean local packaging boundary (e.g., minimal `backend/pyproject.toml` editable install), eliminating ORM duplication and fragile runtime `sys.path` hacks without introducing a separate shared package prematurely.
11. **Worker Heartbeat Persistence (`worker_heartbeats`):** Persist lightweight worker liveness rows (`idle`, `busy`, `draining`, `offline`, `current_job_id`, `supported_job_types`, `last_heartbeat_at`) so the dashboard reports truthful worker availability even when the queue is empty, without exposing inbound HTTP ports on the worker.
12. **Visibility-Aware Conservative Dashboard Polling:** Poll `/api/v1/jobs*` via TanStack Query with `X-ViralFlow-Background-Poll: 1` every ~`15s` **only while active jobs exist and the tab is visible and online**, and **stop automatic idle job polling** when `0` active jobs remain.
13. **Development-Specific Neon Free Compute Conservation:** Because Neon Free auto-suspend is fixed at **5 minutes** of zero DB activity (`100 CU-hours/project/month`), development workers default to `--once` or bounded `--idle-exit-seconds=120` (marking `offline`, stopping heartbeats, and disposing connections on exit) rather than continuous infinite polling; production supports explicit daemon mode with adaptive backoff (`2s -> 30s`).
14. **Deferred Complex Workflow Orchestration:** Define an extensible lowercase slug `job_type` governed by a strict application handler allowlist registry (`JobHandlerRegistry`) without prematurely building a DAG workflow engine or adding foreign keys to future tables (`schedules`, `videos`, `publications`) that do not exist yet.
15. **Strict Separation Between Mock & Production Execution:** Provide explicit `POST /api/v1/jobs/mock` (no generic arbitrary `POST /api/v1/jobs`) gated by `ENABLE_MOCK_JOBS=true` and `ENABLE_MOCK_HANDLERS=true`, **hard-rejected in `APP_ENV=production`** at config, API, handler-registry, claim-filter, and executor layers — including previously queued `mock_*` rows.

---

## 5. Alternatives Considered

| Decision Area | Alternative Considered | Why Not Selected | Trade-Off Accepted |
| --- | --- | --- | --- |
| **Queue Broker** | Redis + Celery or RQ | Adds ~100–250 MiB RAM overhead, another container to operate/patch, separate persistence configuration, and split transactional state (DB commit vs broker enqueue race) on a 2 GiB host. | Polling adds 1–30s claim latency vs sub-second Redis dispatch—negligible for 2–10 daily short-form videos. |
| **Queue Broker** | RabbitMQ | Heavy Erlang VM RAM footprint (~150–300+ MiB) and operational complexity disproportionate to single-node single-admin scale. | PostgreSQL handles low-to-moderate throughput cleanly with ACID transactional enqueue. |
| **Queue Broker** | AWS SQS | Introduces cloud vendor lock-in, external network hops, IAM credential management, and potential billable API requests outside local offline development. | Self-contained PostgreSQL queue runs identically on local dev, GitHub Actions CI, Neon, and EC2. |
| **Execution Host** | In-process FastAPI `BackgroundTasks` | Tied to HTTP process lifecycle (lost on deploy/restart), no durable queue, no crash recovery, no concurrency isolation, risks exhausting API memory during FFmpeg renders. | Requires managing one additional lightweight Python process (`ai-worker`). |
| **Worker Wakeup** | PostgreSQL `LISTEN` / `NOTIFY` | Requires holding a dedicated persistent idle DB connection open continuously, preventing Neon Free 5-minute auto-suspend and complicating reconnect/notification-loss handling. | Adaptive polling (`2s..30s` in prod; `--once` / `--idle-exit` in dev) is simpler and Neon-compatible. |
| **UI Live Updates** | WebSockets or Server-Sent Events (SSE) | Holds open HTTP/TCP connections on Uvicorn and Caddy, complicates cookie/CSRF/idle-session semantics, and adds reconnect state complexity for a single administrator. | Active-only `15s` polling + mutation invalidation + explicit Refresh delivers predictable, low-overhead updates. |
| **Code Sharing** | Separate monorepo shared package (`packages/viralflow-core`) | Adds extra build/packaging indirection and refactor churn before a second independent consumer exists; inspecting existing `backend/` shows ORM models and DB helpers already live cleanly under `backend/app/`. | Requires discipline (enforced via CI import tests) to keep `backend/app/jobs/`, `app/models/`, and `app/db/` strictly FastAPI-free. |
| **Code Sharing** | Duplicate ORM models in `ai-worker/` or internal HTTP API | Model duplication guarantees schema drift; worker-to-FastAPI HTTP couples background processing to web process uptime and doubles connection/serialization overhead. | Worker connects directly to PostgreSQL through shared domain modules using its own bounded connection pool. |

---

## 6. Consequences, Risks & Mitigations

### Positive Consequences
- **Zero Added Infrastructure Cost:** Uses existing PostgreSQL 17 with zero Redis/RabbitMQ/SQS containers or paid SaaS services.
- **Transactional Integrity:** Enqueueing a job, updating channel state (e.g., `archive_channel`), and appending `audit_logs` commit or roll back atomically in one PostgreSQL transaction.
- **Crash & Race Safety:** Post-lock `clock_timestamp()` 5-point lease fencing, `execution_deadline_at`, composite same-channel FKs, and `ux_job_attempts_one_running_per_job` eliminate zombie overwrites, cross-channel retry leaks, and duplicate active attempts at the database layer.
- **Clean Runway for Milestones 06–15:** Future AI, TTS, FFmpeg, OAuth publishing, and analytics milestones simply register allowlisted handlers and enqueue typed jobs.

### Negative Consequences & Trade-Offs
- **Polling Latency:** Jobs wait up to the active poll interval (`2s`–`30s` in production daemon mode) before claiming, and idle development UIs require manual Refresh or visibility return once active jobs finish.
- **Manual Dev Worker Lifecycle:** Running `ai-worker --once` or bounded `--idle-exit-seconds=120` in local development trades continuous daemon convenience for staying safely within Neon Free's 100 CU-hour monthly quota.
- **Python Thread Termination Constraint:** Cooperative Python threads cannot be forcibly killed if blocked in non-interruptible native code; Milestone 05 enforces hard DB deadlines (`execution_deadline_at`) and worker self-abort, while CPU/FFmpeg workloads in Milestone 09 require killable `subprocess` isolation.

### Key Risks & Mitigations
| Risk | Impact | Mitigation |
| --- | --- | --- |
| **Lease expires while transaction waits on row lock** | Stale worker could pass a `now()` check (transaction start time) and corrupt a reclaimed job. | Acquire row lock first, then evaluate **`clock_timestamp()`** post-lock for both `lease_expires_at` and `execution_deadline_at` (tested on real PostgreSQL 17 CI). |
| **Hanging handler with live heartbeat thread** | Could hold worker slot and lease indefinitely. | Clamp lease renewal to `execution_deadline_at`, reject renewal once `clock_timestamp() >= execution_deadline_at`, and enforce an independent wall-clock timeout timer in `JobExecutor`. |
| **Neon Free compute exhaustion in development** | Continuous polling resets Neon's fixed 5-min auto-suspend (`~180 CU-hours/mo > 100 CU-hours/mo`). | Default dev worker to `--once` / `--idle-exit-seconds=120`, stop UI polling when `0` active jobs exist, and document `/overview` `120s` tab visibility trade-off. |
| **2 GiB RAM exhaustion under future FFmpeg** | OOM kill on single-node EC2 when PG + API + Worker + FFmpeg overlap. | Bound initial concurrency to `1`, measure real RSS in `VF-046` and Milestone 09/15 before confirming 2 GiB adequacy, and reserve swap/external-PG fallback options. |
| **Accidental mock execution in production** | Simulated jobs running against production channels. | Hard-block `ENABLE_MOCK_JOBS` / `ENABLE_MOCK_HANDLERS` in `APP_ENV=production` at config, API, registry, claim filter, and executor layers (including previously queued mock rows). |

---

## 7. Reconsideration Criteria

Revisit this ADR if any of the following measured conditions arise:
1. **Sustained Queue Throughput > 50 jobs/sec** or sub-second job dispatch SLA becomes a product requirement (evaluate Redis/Valkey or `LISTEN`/`NOTIFY` with dedicated non-serverless PostgreSQL).
2. **Multi-Stage Parallel Fan-Out/Fan-In DAGs** become necessary across dozens of channels (evaluate lightweight parent/stage orchestration tables in Milestones 09–11).
3. **Measured Memory Exceeds 2 GiB RAM** when real FFmpeg rendering runs alongside self-hosted PostgreSQL (upgrade EC2 instance or separate managed PostgreSQL).
4. **Separate Repository or Non-Python Worker** is introduced (promote shared contracts into a versioned package or authenticated internal API).
5. **High-Frequency Streaming Logs / Multi-Operator Live Studio** is requested (evaluate SSE/WebSockets only after measuring connection/memory overhead).

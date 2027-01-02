# Backend

Core API, domain orchestration, persistence, and publishing control-plane service for ViralFlow.

> **Status:** Backend foundation (`v0.1.0`), Milestone 02 authentication backend (`VF-010`–`VF-016`, PR #18), Milestone 04 channel backend (`VF-028`–`VF-036`, PR #40/#41), Milestone 05 background job queue & AI worker (`VF-037`–`VF-046`, PR #52/#53), and Milestone 06 database foundation (`VF-048`/`VF-048A`/`VF-048B`) plus the hardened shared free-tier quota management package (`VF-049`/`VF-049A`) are implemented on `feature/trend-discovery-content-ideation`. Includes **19 registered SQLAlchemy 2.x ORM models** (`5` core/channel: `User`, `Channel`, `ChannelSettings`, `ChannelScheduleSlot`, `SocialAccount`; `6` auth/audit: `AuthSession`, `AuthChallenge`, `AuthTotpCredential`, `AuthRecoveryCode`, `AuthRateLimit`, `AuditLog`; `3` Milestone 05 job queue: `Job`, `JobAttempt`, `WorkerHeartbeat`; and `5` Milestone 06 trend/ideation/quota: `TrendSource`, `Trend`, `TrendObservation`, `ContentIdea`, `ApiUsage`) plus `alembic_version`, Alembic revisions `c6706b1eb6ae` through **`c3d8e1f4a7b2`** (verified on PostgreSQL 17 CI and applied with zero drift to Neon dev in `VF-048B`), all 14 `/api/v1/auth`, 19 `/api/v1/channels`, and 6 `/api/v1/jobs` endpoints, CLI admin commands, `GET /health`, `GET /ready`, and the FastAPI-independent `backend/app/jobs/` and `backend/app/quotas/` domain packages. Trend source adapters (`VF-050`), ranking (`VF-051`), AI providers (`VF-052`), content ideation (`VF-053`), `/api/v1/{trends,ideas,quotas}` REST endpoints (`VF-054`), frontend UI (`VF-055`), real Google/Meta OAuth integrations, remaining Milestone 07+ business tables, and AWS EC2/Caddy deployment remain planned.

## Purpose

The `backend/` component serves as the control-plane REST API for ViralFlow. It isolates interactive admin operations, persistence, and server-side publishing orchestration from the frontend dashboard and the asynchronous `ai-worker/` media pipeline.

## Implemented Functionality

- FastAPI application factory (`create_app(settings=...)`) with lifespan resource cleanup and importable ASGI entry point (`app.main:app`)
- Single-source application metadata and version (`0.1.0`) in `app/__init__.py`
- Centralized, validated environment configuration (`app/core/config.py`) using Pydantic v2 and `pydantic-settings` with `lru_cache`-backed `get_settings()`
- PostgreSQL database foundation (`app/db/`): shared SQLAlchemy 2.x `DeclarativeBase` (`base.py`), central model import hub (`models.py`), lazy thread-safe `DatabaseManager`, conservative connection pooling, request-scoped `get_db()` dependency (`session.py`), Alembic `NullPool` migration engine helper (`migrations.py`), and an explicitly invoked `SELECT 1` CLI check (`check.py`)
- Core and authentication SQLAlchemy 2.x ORM models (`app/models/`): `User` (`users`, including additive `ux_users_single_admin` expression index), `Channel` (`channels`), `ChannelSettings` (`channel_settings`), `SocialAccount` (`social_accounts`), plus `VF-010` models `AuthSession` (`auth_sessions`), `AuthChallenge` (`auth_challenges`), `AuthTotpCredential` (`auth_totp_credentials`), `AuthRecoveryCode` (`auth_recovery_codes`), `AuthRateLimit` (`auth_rate_limits`), and `AuditLog` (`audit_logs`) with PostgreSQL UUIDs (`gen_random_uuid()`), UTC `timestamptz` timestamps, `ON DELETE RESTRICT` foreign keys, named `CHECK` constraints, expression/partial unique indexes, and safe `__repr__` redaction
- Password hashing, validation, and administrator CLI lifecycle (`VF-011`):
  - Resource-bounded Argon2id password hashing service (`app/auth/passwords.py`) using `argon2-cffi==25.1.0` (`m=19456 KiB`, `t=2`, `p=1`, `hash_len=32`, `salt_len=16`), backed by a shared process-wide `Argon2ResourceGuard` enforcing both per-process concurrency (`ARGON2_MAX_CONCURRENCY`, default `2`) and the 256 MiB aggregate memory ceiling across hashing, historical-hash verification, and dummy verification, plus transparent rehash detection, PHC parameter validation, and `asyncio.to_thread` async helpers
  - Offline password policy and email normalization/validation (`app/auth/validation.py`) enforcing ViralFlow's 14–128 character policy with full Unicode and space support without silent trimming, arbitrary composition quotas, or external API calls
  - Atomic single-administrator bootstrap (`python -m app.cli.auth bootstrap-admin`) and CLI password reset (`python -m app.cli.auth reset-password`) in `app/auth/admin_service.py` and `app/cli/auth.py` with TTY-enforced `getpass` entry, rejection of CLI password arguments, single-admin constraint enforcement, multi-device session & open-challenge revocation, active MFA/recovery-code preservation, and sanitized audit logging
- Server-side multi-device session management & `/api/v1/auth` HTTP endpoints (`VF-012A`/`VF-012B`):
  - Cryptographically secure 256-bit opaque URL-safe token utilities and SHA-256 digest helpers (`app/auth/tokens.py`) with strict separation across full sessions, MFA challenges, and per-session synchronizer CSRF tokens
  - RFC 6265bis `__Host-` HTTPS and local-HTTP development cookie helpers (`app/auth/cookies.py`) strictly isolating session and challenge cookies
  - PostgreSQL-backed multi-device `SessionService` (`app/auth/sessions.py`), login/profile/password-change services (`app/auth/login_service.py`), and fail-closed domain exceptions (`app/auth/exceptions.py`) supporting MFA-gated full session creation, `FOR UPDATE` row locking and deterministic 10-session oldest eviction, 30-minute idle / 24-hour absolute lifetimes, atomic 60-second throttled activity extension, server-classified non-extending polling, single/all revocation, session rotation, and bounded 7-day post-expiry cleanup
  - Versioned `/api/v1/auth` FastAPI router (`app/api/routes/auth.py`) implementing `POST /login`, `POST /logout`, `POST /logout-all`, `POST /password/change`, `GET /me`, `GET /session`, `GET /sessions`, and `DELETE /sessions/{session_id}` with `Cache-Control: no-store` / `Pragma: no-cache`, commit-before-cookie ordering, global `422` input redaction (`app/main.py`), and fail-closed (`503 auth_unavailable`) default dependency seams for pending `VF-013B` MFA and `VF-014` CSRF/rate-limiting enforcement
- MFA services, `/api/v1/auth/mfa/*` HTTP endpoints & CLI recovery (`VF-013A`/`VF-013B`):
  - Versioned AES-256-GCM authenticated encryption for TOTP secrets (`app/auth/mfa_crypto.py` using `cryptography==51.0.1`) with random 96-bit nonces, AAD binding to `(user_id, key_version)`, key-rotation re-encryption, and strictly environment-loaded keys (`TOTP_ENCRYPTION_KEYS`, `TOTP_ACTIVE_KEY_VERSION`)
  - Pure stdlib Google Authenticator–compatible RFC 6238 TOTP & single-use recovery code primitives (`app/auth/totp.py`): 160-bit Base32 secrets, `otpauth://` URIs for local QR rendering, ±1 step (±30s) clock skew tolerance, monotonic `last_used_step` replay rejection, and 80-bit single-use recovery codes stored strictly as keyed HMAC-SHA256 digests (`AUTH_HASH_PEPPER`)
  - Transactional `MfaService` (`app/auth/mfa_service.py`) wired into `/api/v1/auth/mfa/enroll`, `/mfa/enroll/confirm`, `/mfa/verify`, `/mfa/recovery`, `/mfa/recovery-codes/regenerate`, active-MFA session guards, and fresh-TOTP password-change reauthentication, preserving failed challenge attempt counters and failure audits without committing partial auth state while keeping `VF-014` CSRF/rate-limit gates fail-closed
  - Confirmed CLI-only operational commands (`python -m app.cli.auth reset-mfa`, `rotate-totp-key`, `revoke-all-sessions`) in `app/cli/auth.py` and `app/auth/admin_service.py` (failing safely if zero or multiple user rows exist)
- CSRF, CORS, Origin & Trusted Reverse-Proxy Protection (`VF-014A`):
  - `GET /api/v1/auth/csrf` issuing HMAC-SHA256 signed pre-auth double-submit cookies (`__Host-vf_csrf` / `vf_csrf`) when unauthenticated or returning the active session's server-side `auth_sessions.csrf_token` without extending idle expiry when authenticated
  - Enforced pre-authentication CSRF on `/login`, `/mfa/enroll`, `/mfa/enroll/confirm`, `/mfa/verify`, and `/mfa/recovery`, and session-bound synchronizer CSRF on `/logout`, `/logout-all`, `DELETE /sessions/{session_id}`, `/password/change`, and `/mfa/recovery-codes/regenerate` (rejecting pre-auth cookies on authenticated routes)
  - Strict configurable CORS allowlist (`TRUSTED_ORIGINS`, HTTPS-only in production, never `*`), Origin/Referer + `Sec-Fetch-Site` enforcement on state-changing requests, and EC2/Caddy-compatible `TRUSTED_PROXIES` right-to-left `X-Forwarded-For` resolution ignoring forwarded headers from untrusted peers (`app/auth/security.py`)
- PostgreSQL Progressive Rate Limiting & Channel Authorization (`VF-014B`):
  - Concurrency-safe `RateLimitService` (`app/auth/rate_limit.py`) backed directly by PostgreSQL `auth_rate_limits` (`INSERT ... ON CONFLICT (scope, bucket_key) DO UPDATE`, zero Redis) with keyed HMAC-SHA256 bucket digests (`AUTH_HASH_PEPPER`), 15-minute resettable windows, 5 free failures, progressive `30s -> 60s -> 300s -> 900s` cooldowns (preventing permanent lockout), `429` + `Retry-After` responses, fail-closed storage/config handling, and bounded expired-record cleanup (`purge_expired_rate_limits`)
  - Reusable channel-ownership authorization helpers and FastAPI dependencies (`app/auth/authorization.py`: `scoped_channels_query`, `get_owned_channel`, `require_owned_channel`, `require_owned_channel_mutation`) enforcing authenticated active MFA sessions + DB-scoped `Channel.owner_id == current_user.id`
- Channel Management CRUD, Lifecycle, Settings, Schedule & Destination APIs (`VF-028`–`VF-032`):
  - Extended channel ORM models (`Channel`, `ChannelSettings`, `SocialAccount`) and normalized `ChannelScheduleSlot` (`channel_schedule_slots`) under Alembic revision `7e3c9b4d1a2f` (non-destructive additive & altering migration with preflight checks, legacy `activated_at` backfill, safe non-publishing defaults, and fail-closed downgrade guards)
  - Transactional channel domain service, extensible platform registry (`app/channels/platforms.py` for `youtube` and `facebook` with provider-adapter protocol), strict Pydantic v2 schemas, and `/api/v1/channels` router (`app/channels/`, `app/api/routes/channels.py`) implementing all 19 endpoints: `GET /api/v1/channels/metadata/niches`, CRUD & non-destructive lifecycle transitions, `GET`/`PATCH /settings` (independent audience localization, predefined + custom niches, centralized 15–60s Shorts/Reels duration policy, schema-versioned `content_preferences`/`media_preferences`, automation safety matrix, channel-local daily quotas, and truthful 5-gate `execution_readiness`), `GET`/`PUT /schedule` (authoritative `channel_schedule_slots`, DST-safe UTC projections, legacy `time_windows` preservation), and `GET`/`POST`/`PATCH`/`disconnect /destinations` (pre-OAuth `pending` creation, strict allowlisted `platform_config`, `422 oauth_connection_required`, `credential_ref` redaction, historical preservation, and local-only disconnect reporting) with atomic `audit_logs`, `Cache-Control: no-store`, and session idle refresh on successful interactive mutations
- Background Job Queue Repository & Atomic Claiming (`VF-039`, `app/jobs/`):
  - Strictly FastAPI-independent queue package (`exceptions.py`, `contracts.py`, `policies.py`, `repository.py`) separating internal worker-only `ClaimedJob` handles (with fencing `lease_token`) from sanitized admin read DTOs (`JobSummary`, `JobDetail`, `JobAttemptSummary`, `QueueCountsSummary`)
  - Validated `enqueue_job` with explicit session ownership (no hidden `commit()`), owner-scoped `channels` row locking, archived-channel blocking, recursive JSON/UTF-8/numeric/secret-key payload validation, trusted `JobTypeRegistry` allowlist (blocking `mock_*` in production), deterministic SHA-256 `request_fingerprint` idempotency with `SAVEPOINT` conflict recovery, atomic per-channel (`25`) and global (`200`) queued capacity guards, extensible `ChannelGenerationQuotaPolicy` hook, and atomic `job.enqueued` audit logging
  - Concurrency-safe `claim_next_job` using non-blocking per-channel advisory lock (`channel_claim_lock_key`, shared with `pause`/`archive` in `app/channels/service.py`), `FOR UPDATE SKIP LOCKED`, post-lock PostgreSQL `clock_timestamp()`, priority aging (`+1` per `5` minutes capped at `100`), per-channel active cap (`1`), short-timeout lease clamping (`lease_expires_at <= execution_deadline_at`), defense-in-depth production mock exclusion, and atomic single `running` `job_attempts` row creation
  - Owner-scoped sanitized read queries (`get_job_detail`, `list_job_attempts`, `list_jobs` with bounded `limit <= 50`, `get_queue_summary`), atomic worker heartbeat persistence & stale worker threshold evaluation (`upsert_worker_heartbeat`, `list_worker_heartbeats`, `evaluate_worker_liveness`), and disposable PostgreSQL 17 CI concurrency verifier (`scripts/verify_ci_job_queue_concurrency.py`, `28` scenarios covering `VF-039`, `VF-040`, `VF-041`, and `VF-046`)
- Job Lifecycle, 5-Point Lease Fencing, Retry, Cancellation, Crash Recovery & Opt-In Retention (`VF-040`, `app/jobs/lifecycle.py`, `app/jobs/service.py`):
  - Explicit 7-state transition matrix (`ALLOWED_JOB_TRANSITIONS`, terminal immutability), bounded exponential backoff with configurable cap (`30s` base, `900s` max) & injectable jitter (`RetryBackoffPolicy`), and credential/URL/traceback error sanitization (`<= 500` chars)
  - Strictly fenced worker writes (`renew_job_lease`, `update_job_progress`, `complete_job`, `fail_job`, `finalize_cancelled_job`) validating all 5 ownership points (`job_id`, `lease_token`, active `attempt_id`/`running`, authorized `status`, unexpired `lease_expires_at > clock_timestamp()`) plus hard `execution_deadline_at` clamping and pre-recovery `JobLeaseLostError` rejection
  - Owner-scoped version-checked `cancel_job` (immediate + cooperative + cancel-vs-complete race semantics) and deadlock-free idempotent `retry_job` (`retried_from_job_id`, active-child `409 active_retry_already_exists` guard, production mock block)
  - Bounded `FOR UPDATE SKIP LOCKED` maintenance sweeps (`recover_stale_leases(limit=20)`, `expire_overdue_jobs(limit=50)`), atomic `archive_channel` job cancellation hook (`channel_archived`), and explicit opt-in leaf-first retention helpers (`purge_expired_terminal_jobs(retention_days=30, batch_size=100)`, `purge_stale_worker_heartbeats(stale_days=7)`) preserving retry chains and permanent `audit_logs`
- Shared Free-Tier API Quota Management (`VF-049`/`VF-049A`, `app/quotas/`):
  - Strictly FastAPI-independent, PostgreSQL-backed `QuotaService` reusable by both `backend/` and `ai-worker/` without Redis, extra brokers, or extra connection pools
  - Validated `QuotaPolicyRegistry` (`ProviderQuotaPolicy`, `ModelQuotaPolicy`, `MetricLimitPolicy`, `CooldownPolicy`) enforcing fail-closed enablement, explicit `free_tier_eligible=True` and `free_tier_only=True` (zero paid fallback), mandatory global/model metrics and per-channel `channel_id` enforcement (preventing zero-budget omission bypasses and forbidding 0-unit reservation requests), safety margins, sanitized `disabled_reason`, and zero hardcoded live provider limits
  - Atomic multi-metric reservation (`reserve_quota`) using a single ascending pass of deterministically sorted signed 64-bit PostgreSQL `pg_advisory_xact_lock` keys with bounded `lock_timeout` (`<= 5000ms`), date-independent `"calendar"` and `"rolling"` scope lock buckets (eliminating midnight-rollover `40P01` deadlocks), and strict 1-to-1 `(provider, quota_scope)` bijection between `physical_attempt_id` and `request_key` (surviving job/attempt `ON DELETE SET NULL` retention cleanup)
  - Exact 6-state `api_usage` lifecycle (`reserved`, `dispatching`, `confirmed`, `released`, `unknown`, `expired`) with strict transaction-ownership enforcement on `mark_dispatching` (requires `auto_commit=True` and rejects ambient, nested/SAVEPOINT, or externally managed Connection transactions so dispatch authorization is never returned before commit), pre-send revalidation across inclusive `>= cutoff` rolling windows and Pacific Time (`America/Los_Angeles`, 23h/25h DST-aware) midnight rollovers, scope-locked idempotent `confirm_quota` supporting actual usage above estimate and zero units independently of job lease loss, pre-dispatch-only `release_quota_before_dispatch`, conservative `mark_quota_unknown`, and atomic attempt-group `reconcile_stale_reservations` (`batch_size` = complete physical attempts, `FOR UPDATE NOWAIT` inside a `SAVEPOINT` skipping locked attempts without splitting sibling rows, and per-provider `stale_dispatch_timeout_seconds` on unfiltered sweeps)
  - Reusable HTTP `429`/`503`/`402`/timeout/network error policy (`evaluate_provider_error_response`, ASCII/overflow-safe `parse_retry_after` preserving all valid representable numeric and HTTP-date provider waits—including >30-day deadlines such as 45 days—separately from 900s bounded local backoff and failing unrepresentable deadlines conservatively to `MAX_REPRESENTABLE_COOLDOWN_UTC`, strict allowlisted `sanitize_failure_code` rejecting URLs/credentials/free text, sanitized quota exceptions never echoing raw `request_key` or untrusted inputs), durable cross-process provider cooldown and provider-wide (`model_id=''`) HTTP `402` (`billing_required_blocked`) persistence via `AuditLogProviderCooldownStore` (`ix_audit_logs_entity_type_entity_id`, enforcing strict required-key and action/status/deadline semantic consistency and failing closed on corrupt persisted payloads), SQL-filtered per-scope stale cutoff selection preventing mixed-provider reconciliation starvation, clean pre-commit DTO materialization releasing default `Session(expire_on_commit=True)` connections immediately, global-cap-constrained read-only `get_quota_snapshot` / `calculate_available_capacity` clearly labeled `local_estimate`, and 32-scenario disposable PostgreSQL 17 CI concurrency verifier (`scripts/verify_ci_quota_concurrency.py`)
- Alembic migration framework (`alembic.ini`, `alembic/env.py`, `alembic/versions/`) reusing centralized settings, remote TLS enforcement, and `Base.metadata`, including:
  - Initial permanent schema revision `c6706b1eb6ae` (`create initial core tables`) — verified on disposable PostgreSQL 17 in GitHub Actions CI and applied/drift-checked on the Neon development PostgreSQL 17 database
  - Additive authentication and audit schema revision `41b22b63caf2` (`add authentication and audit tables`, `down_revision = "c6706b1eb6ae"`) — verified on disposable PostgreSQL 17 in GitHub Actions CI and applied with zero drift (`alembic check`) to the Neon development PostgreSQL 17 database
  - Channel management schema revision `7e3c9b4d1a2f` (`extend channel management schema`, `down_revision = "41b22b63caf2"`) — verified on disposable PostgreSQL 17 in GitHub Actions CI and applied with zero drift to the Neon development PostgreSQL 17 database
  - Additive background job queue schema revision `9f4a2c8e6b1d` (`add background job queue tables`, `down_revision = "7e3c9b4d1a2f"`) — verified on disposable PostgreSQL 17 & Linux ARM64 CI Run #30 (`52788045622`) and applied with zero drift (`14` app tables, `188` columns, `141` constraints) to the Neon development PostgreSQL 17 database in `VF-038B`
  - Additive trend discovery, content ideation, and API usage schema revision `c3d8e1f4a7b2` (`add trend discovery, content ideation, and api usage tables`, `down_revision = "9f4a2c8e6b1d"`) — verified on disposable PostgreSQL 17 & Linux ARM64 CI Run #42 (`53177747428`) and applied with zero drift (`19` app tables, `304` columns, `246` constraints, `39` backing + `53` explicit indexes) to the Neon development PostgreSQL 17 database in `VF-048B`
- Safe secret handling (`SecretStr`, `hide_input_in_errors=True`, blank-to-`None` normalization, SQL `hide_parameters=True`) and tracked `backend/.env.example` template
- Environment-aware production safeguards (disallowing `DEBUG=true` in production and disabling `/docs`, `/redoc`, and `/openapi.json` by default in production)
- Idempotent standard-library console logging (`app/core/logging.py`) outputting UTC timestamps to `stdout` without interfering with Uvicorn or creating local log files
- Liveness (`GET /health`) and database readiness (`GET /ready`) endpoints with Pydantic response contracts and OpenAPI documentation
- Offline automated `pytest` + `TestClient` suites covering health, readiness, configuration, database lifecycle, ORM model metadata/PostgreSQL DDL compilation, migrations, secret protection, and logging behavior
- Pinned, lightweight runtime (`requirements.txt`) and development (`requirements-dev.txt`) dependency manifests verified on Windows (Python 3.13) and GitHub Actions Linux ARM64 (`ubuntu-24.04-arm`, Python 3.13)

## Planned Functionality (Not Yet Implemented / Not Operational Yet)

- Remaining 10 multi-channel ORM domain models (`trends`, `content_ideas`, `scripts`, `videos`, `media_assets`, `schedules`, `publications`, `publication_attempts`, `analytics_snapshots`, `api_usage`) and their dependency-ordered migrations
- PostgreSQL-backed asynchronous job submission, AI content generation, TTS/FFmpeg video rendering, and scheduling worker execution for `ai-worker/`
- Real server-side Google/YouTube and Meta/Facebook OAuth token exchange, credential encryption/refresh, idempotent publishing, and platform analytics integrations
- Containerization (`Dockerfile` / Docker Compose) and AWS EC2/Caddy HTTPS production deployment

## Directory Structure

```text
backend/
├── alembic.ini               # Alembic config (no hardcoded database URL)
├── alembic/
│   ├── README                # Migration directory overview
│   ├── env.py                # Online/offline migration runner reusing Settings & Base.metadata
│   ├── script.py.mako        # Revision template
│   └── versions/
│       ├── .gitkeep          # Keeps versions directory tracked
│       ├── c6706b1eb6ae_create_initial_core_tables.py  # Initial revision (4 core tables — verified on PG 17 CI & applied to dev DB)
│       ├── 41b22b63caf2_add_authentication_and_audit_tables.py  # Additive VF-010 revision (ux_users_single_admin + 6 auth/audit tables — verified on PG 17 CI & applied to dev DB)
│       ├── 7e3c9b4d1a2f_extend_channel_management_schema.py  # Milestone 04 VF-028 revision (channel extensions + channel_schedule_slots — verified on PG 17 CI & applied to dev DB)
│       └── 9f4a2c8e6b1d_add_background_job_queue_tables.py  # Milestone 05 VF-038 additive revision (jobs, job_attempts, worker_heartbeats — verified on PG 17 CI & applied to dev DB)
├── app/
│   ├── __init__.py           # Application metadata and single-source version
│   ├── main.py               # FastAPI application factory, lifespan, and ASGI entry point (app.main:app)
│   ├── auth/
│   │   ├── __init__.py       # Public authentication domain exports
│   │   ├── admin_service.py  # Atomic single-admin bootstrap, password/MFA reset, key rotation, and revoke-all
│   │   ├── authorization.py  # Reusable DB-scoped channel-ownership authorization dependencies
│   │   ├── cookies.py        # RFC 6265bis __Host- & local dev session/challenge/CSRF cookie helpers
│   │   ├── exceptions.py     # Controlled fail-closed authentication and session domain exceptions
│   │   ├── login_service.py  # Password login challenge issuance, admin profile, and atomic password change
│   │   ├── mfa_crypto.py     # Versioned AES-256-GCM keyring encryption/decryption for TOTP secrets
│   │   ├── mfa_service.py    # Transactional TOTP enrollment, verification, recovery codes, and key rotation
│   │   ├── passwords.py      # Concurrency-bounded Argon2id hashing, verification, rehash, and dummy verify
│   │   ├── rate_limit.py     # PostgreSQL progressive rate limiting (auth_rate_limits) and bounded cleanup
│   │   ├── security.py       # Signed pre-auth/session CSRF, Origin/Sec-Fetch-Site, and trusted-proxy IP helpers
│   │   ├── sessions.py       # Multi-device session lifecycle, eviction, throttling, rotation, and cleanup
│   │   ├── tokens.py         # 256-bit opaque token generation, SHA-256 digests, and constant-time checks
│   │   ├── totp.py           # RFC 6238 TOTP, otpauth:// URIs, and 80-bit recovery code digest primitives
│   │   └── validation.py     # Offline email normalization and password policy validation
│   ├── channels/
│   │   ├── __init__.py       # Public channel management domain exports
│   │   ├── exceptions.py     # Controlled fail-closed channel domain exceptions
│   │   ├── platforms.py      # Extensible publishing platform registry (youtube, facebook)
│   │   ├── schemas.py        # Strict Pydantic v2 channel, settings, schedule, destination & readiness schemas
│   │   └── service.py        # Transactional channel CRUD, lifecycle, settings, schedule & destination services
│   ├── cli/
│   │   ├── __init__.py       # Administrative CLI package
│   │   └── auth.py           # Secure interactive CLI (bootstrap-admin, reset-password, reset-mfa, rotate-totp-key, revoke-all-sessions)
│   ├── core/
│   │   ├── __init__.py
│   │   ├── config.py         # Pydantic BaseSettings, URL normalization, and cached get_settings()
│   │   └── logging.py        # Idempotent standard-library UTC console logging
│   ├── db/
│   │   ├── __init__.py
│   │   ├── base.py           # Shared SQLAlchemy 2.x DeclarativeBase and naming conventions
│   │   ├── models.py         # Central ORM model import hub for Alembic autogeneration
│   │   ├── migrations.py     # NullPool migration engine and URL helpers for Alembic
│   │   ├── session.py        # Lazy DatabaseManager, session_scope, get_db_manager, get_db
│   │   └── check.py          # Optional explicit CLI connectivity check (python -m app.db.check)
│   ├── jobs/
│   │   ├── __init__.py       # Public FastAPI-independent job queue & lifecycle domain exports (VF-039/VF-040)
│   │   ├── contracts.py      # Queue/retry policy config, commands, ClaimedJob, WorkerLeaseProof, and DTOs
│   │   ├── exceptions.py     # Controlled fail-closed job queue & lifecycle domain exceptions
│   │   ├── lifecycle.py      # Explicit 7-state transition matrix, RetryBackoffPolicy, and error sanitization
│   │   ├── policies.py       # Payload/key/worker validation, job-type allowlist, fingerprinting, liveness, quota hook
│   │   ├── repository.py     # Atomic enqueue, SKIP LOCKED claim, fairness, capacity, heartbeats, and owner-scoped reads
│   │   └── service.py        # Fenced worker writes, admin cancel/retry, crash recovery, archive hook, and opt-in retention
│   ├── models/
│   │   ├── __init__.py       # Exports core & auth ORM models and status/scope enums
│   │   ├── user.py           # User ORM model (users)
│   │   ├── channel.py        # Channel ORM model and ChannelStatus enum (channels)
│   │   ├── channel_schedule_slot.py  # Normalized weekly ChannelScheduleSlot ORM model (channel_schedule_slots)
│   │   ├── channel_settings.py  # ChannelSettings 1:1 ORM model (channel_settings)
│   │   ├── social_account.py # SocialAccount ORM model and enums (social_accounts)
│   │   ├── auth_session.py   # AuthSession ORM model and revoke reason enum (auth_sessions)
│   │   ├── auth_challenge.py # AuthChallenge ORM model and purpose enum (auth_challenges)
│   │   ├── auth_totp_credential.py  # AuthTotpCredential ORM model and enums (auth_totp_credentials)
│   │   ├── auth_recovery_code.py    # AuthRecoveryCode ORM model (auth_recovery_codes)
│   │   ├── auth_rate_limit.py       # AuthRateLimit ORM model and scope enum (auth_rate_limits)
│   │   ├── audit_log.py      # AuditLog append-only ORM model (audit_logs)
│   │   ├── job.py            # Job ORM model and JobStatus enum (jobs)
│   │   ├── job_attempt.py    # JobAttempt ORM model and JobAttemptStatus enum (job_attempts)
│   │   └── worker_heartbeat.py  # WorkerHeartbeat ORM model and WorkerStatus enum (worker_heartbeats)
│   └── api/
│       ├── __init__.py
│       └── routes/
│           ├── __init__.py
│           ├── auth.py       # Complete /api/v1/auth session, MFA, CSRF, and rate-limited endpoints (VF-012B–VF-014B)
│           ├── channels.py   # Complete 19-endpoint /api/v1/channels CRUD, lifecycle, settings, schedule & destination routes (VF-029–VF-032)
│           ├── health.py     # GET /health liveness and GET /ready database readiness routes
│           └── jobs.py       # Complete 6-endpoint /api/v1/jobs management, worker summary, cancel, retry & gated mock routes (VF-043)
├── scripts/
│   ├── __init__.py
│   ├── verify_ci_arm64_runtime.py  # GitHub Actions ubuntu-24.04-arm Linux ARM64 runtime compatibility verifier (outside pytest)
│   ├── verify_ci_auth_concurrency.py  # Isolated GitHub Actions PostgreSQL 17 auth integration & concurrency verifier (outside pytest)
│   └── verify_ci_migrations.py  # Isolated GitHub Actions PostgreSQL 17 migration verifier (outside pytest)
├── tests/
│   ├── __init__.py
│   ├── conftest.py           # Pre-collection and per-test environment isolation
│   ├── test_auth_api.py      # Offline /api/v1/auth HTTP endpoint, fail-closed gate, and redaction tests
│   ├── test_auth_cli.py      # Offline bootstrap, password reset, rollback, and CLI security tests
│   ├── test_auth_models.py   # Offline auth/audit ORM metadata, constraints, repr, and PG DDL tests
│   ├── test_auth_sessions.py # Offline multi-device session lifecycle, throttling, rotation, and cleanup tests
│   ├── test_auth_tokens_and_cookies.py  # Offline opaque token, session config, and cookie helper tests
│   ├── test_auth_validation.py  # Offline password policy and email normalization/validation tests
│   ├── test_channel_automation_schedule_api.py  # Offline VF-031 automation, quotas & DST-safe schedule tests
│   ├── test_channel_destinations_api.py  # Offline VF-032 pre-OAuth destination & DST regression tests
│   ├── test_channel_settings_api.py  # Offline VF-030 audience, multi-niche & video settings tests
│   ├── test_channels_api.py  # Offline VF-029 channel CRUD, lifecycle & session-refresh tests
│   ├── test_ci_arm64_runtime_verifier.py  # Offline unit & CI workflow contract tests for VF-016A ARM64 verifier
│   ├── test_ci_auth_concurrency_verifier.py  # Offline safeguard & CI contract tests for VF-015/M04 concurrency verifier
│   ├── test_ci_migration_verifier.py  # Offline safeguard and target-guard tests for CI verifier
│   ├── test_config.py        # Configuration, precedence, secret masking, and docs tests
│   ├── test_database.py      # Offline DB URL, pool, engine, session, lifecycle, and CLI tests
│   ├── test_health.py        # Health endpoint, ASGI entry point, and OpenAPI contract tests
│   ├── test_job_models.py    # Offline VF-038 jobs, job_attempts, worker_heartbeats, JSONB & structural tests
│   ├── test_logging.py       # Console formatting, level filtering, and handler idempotency tests
│   ├── test_mfa.py           # Offline TOTP, AEAD keyring, recovery code, and transactional MfaService tests
│   ├── test_mfa_api_and_cli.py  # Offline /api/v1/auth/mfa/* endpoint and CLI recovery/rotation tests
│   ├── test_migrations.py    # Offline Alembic config, SQL generation, TLS, and NullPool tests
│   ├── test_milestone04_integration.py  # Offline VF-036 8-stage wizard, lifecycle & >50 pagination E2E tests
│   ├── test_models.py        # Offline ORM metadata, constraints, relationships, and PG DDL tests
│   ├── test_password_hashing.py  # Offline Argon2id hashing, rehash, dummy verify, and concurrency tests
│   ├── test_rate_limit_and_authorization.py  # Offline PG rate limiting, channel authz, and full E2E auth tests
│   ├── test_readiness.py     # GET /ready (200/503), /health independence, and redaction tests
│   └── test_security_csrf_cors_proxy.py  # Offline CSRF, CORS, Origin, trusted-proxy, and review-fix tests
├── .env.example              # Safe, tracked environment template (no real secrets)
├── requirements.txt          # Pinned runtime dependencies
├── requirements-dev.txt      # Runtime + pinned test dependencies
└── README.md                 # Backend setup, configuration, database, and usage guide
```

> Note: The local virtual environment (`backend/.venv/`), local environment files (`backend/.env`, `backend/.env.*`), Python bytecode (`__pycache__/`), and test caches (`.pytest_cache/`) are excluded from Git via the repository `.gitignore`.

## Runtime, Dependencies & Platform Status

- **Tested Local Environment:** Windows (64-bit) with Python `3.13.6`
- **Intended Deployment Target:** AWS EC2 Ubuntu 24.04 LTS Linux ARM64 (Python `3.12+`)
- **ARM64 Verification Status:** **Verified** continuously on GitHub Actions `ubuntu-24.04-arm` (`Linux aarch64`, Python `3.13`): `pip check` clean, native `psycopg` binary bindings (`pq_impl=binary`), Argon2id default hash, AES-256-GCM, TOTP, SQLAlchemy 14-table PG DDL, FastAPI `/health 200`, and full offline `pytest -W error` suite (`679` backend tests + `130` AI worker tests in `VF-046`; updated worker ARM64 CI workflow pending remote run after push). Live AWS EC2 deployment remains planned.
- **Direct Runtime Dependencies (`requirements.txt`):** `alembic==1.20.1`, `argon2-cffi==25.1.0`, `cryptography==51.0.1`, `fastapi==0.168.2`, `psycopg[binary]==3.3.10`, `pydantic==2.14.4`, `pydantic-settings==2.16.4`, `SQLAlchemy==2.1.10`, `uvicorn==0.58.0`
- **Direct Development/Test Dependencies (`requirements-dev.txt`):** `pytest==9.2.0`, `httpx2==2.18.1` (for FastAPI/Starlette `TestClient`)

## Database Architecture

ViralFlow uses **synchronous SQLAlchemy 2.x** paired with **Psycopg 3 (`psycopg[binary]`)** and synchronous FastAPI route handlers (`def`) for blocking database I/O:

- **SQLAlchemy 2.x (`app/db/`):** Manages URL parsing (`make_url`), connection pooling, engine lifecycle, `DeclarativeBase` metadata (`app/db/base.py`), and explicit request-scoped sessions (`app/db/session.py`).
- **Psycopg 3 (`postgresql+psycopg://`):** Serves as the PostgreSQL DB-API driver. Standard `postgresql://` URLs are normalized safely to `postgresql+psycopg://` using SQLAlchemy's URL utilities while preserving URL-encoded passwords, ports, database names, and TLS query parameters.
- **Lazy Initialization & Clean Shutdown:** No database engine is created or contacted during module import or FastAPI startup. Each FastAPI instance owns an isolated `DatabaseManager` on `app.state.db_manager`, lazily constructs a single thread-safe reusable engine on first database use, and disposes it gracefully inside a `try/finally` block during FastAPI lifespan shutdown (without creating a new engine if none was used).
- **Connection Pooling & Bounded Timeouts:** Conservative defaults (`DB_POOL_SIZE=2`, `DB_MAX_OVERFLOW=1`, `pool_pre_ping=True`, `hide_parameters=True`) protect memory on ~2 vCPU / 2 GiB RAM hosts and prevent stale connections. Three distinct timeout layers protect availability without interfering with future migrations:
  - **Connection timeout (`DB_CONNECT_TIMEOUT`, default `10s`):** Passed to Psycopg `connect_args` to bound TCP/TLS handshake establishment.
  - **Connection pool timeout (`DB_POOL_TIMEOUT`, default `10s`):** Bounds how long a request waits to check out a connection from SQLAlchemy's pool.
  - **Statement timeout (`DB_STATEMENT_TIMEOUT`, default `5s`):** Applied only inside readiness (`GET /ready`) and CLI (`app.db.check`) probes via transaction-local `SELECT set_config('statement_timeout', :timeout_ms, true)` so slow queries fail fast without imposing short timeouts on pooled connections, future Alembic migrations, or unrelated business transactions.
  No background keep-alive queries are run so Neon Free development compute can suspend automatically when idle.
- **Session Lifecycle & Transaction Ownership:** `get_db()` yields a fresh request-scoped `Session` via `DatabaseManager.session_scope()`, rolls back on unhandled exceptions, and always closes the session in `finally`. Requests are **not** auto-committed; future service-layer code owns explicit commits and rollbacks.
- **Alembic Migration Framework & Core ORM Models:** `app/db/base.py` defines `Base(DeclarativeBase)` with deterministic constraint naming conventions; `app/models/` implements the initial four ORM models (`User`, `Channel`, `ChannelSettings`, `SocialAccount`) with explicit names for composite constraints and indexes; `app/db/models.py` registers them on `Base.metadata` for `alembic/env.py`; and `alembic/versions/c6706b1eb6ae_create_initial_core_tables.py` defines the initial self-contained schema revision. Revision `c6706b1eb6ae` has passed full upgrade/constraint/downgrade/re-upgrade/drift verification on disposable PostgreSQL 17 in CI and has been applied and verified (34 columns, 16 constraints, 4 explicit indexes, 7 backing indexes, zero drift) on the development PostgreSQL 17 database. Production deployment remains planned.
- **ORM Timestamp, Atomicity & Mutable Field Conventions:**
  - `updated_at` uses `server_default=func.now()` for insert-time initialization and SQLAlchemy `onupdate=func.now()` for ORM-tracked updates; future bulk SQL updates and direct SQL writers must explicitly set `updated_at = now()` (no database triggers are used).
  - Future service-layer code must create each `Channel` and its 1:1 `ChannelSettings` row atomically within the same transaction.
  - `ChannelSettings.categories` (`TEXT[]`) uses `MutableList.as_mutable(ARRAY(Text))` so in-place list edits and full replacements are tracked; `ChannelSettings.time_windows` (`JSONB`) requires assigning a new copy or calling `sqlalchemy.orm.attributes.flag_modified(settings, "time_windows")` after nested in-place updates. Neither column defines a shared mutable Python default.
- **Provider Portability:** No Neon-specific hostnames, project IDs, or SDKs are hardcoded. The exact same `DATABASE_URL` and pool settings work for Neon PostgreSQL 17 in development and self-managed PostgreSQL on AWS EC2 ARM64 Docker Compose in production.

### Development Database Setup (Neon PostgreSQL Free) & TLS

For local development against a Neon PostgreSQL 17 project (for example, `viralflow-dev` in AWS Singapore using a direct connection):

1. Copy `backend/.env.example` to `backend/.env` without overwriting an existing file.
2. Paste your direct PostgreSQL connection string into `DATABASE_URL` in `backend/.env` (never commit `backend/.env`).
3. **Enforced Remote TLS:** Remote TCP connections **must** specify a secure libpq `sslmode` (`require`, `verify-ca`, or `verify-full`). Insecure remote modes (`disable`, `allow`, `prefer`, or omitted `sslmode`), query-parameter bypasses (duplicate params or remote `host`/`hostaddr` overrides), and invalid libpq combinations (such as `sslrootcert=system` without `sslmode=verify-full`) are rejected during settings validation. Localhost/loopback addresses (`localhost`, `127.0.0.1`, `::1`) are explicitly permitted without remote TLS for local development. Never disable SSL (`sslmode=disable`) to bypass connection errors.

### Optional Real Database Connection Verification

After configuring `DATABASE_URL` in `backend/.env` (or in your shell environment), you can explicitly test live PostgreSQL connectivity using the built-in `SELECT 1` CLI check (from the repository root; skip `Set-Location backend` if you are already in `backend/`):

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m app.db.check
```

The command loads existing settings, runs only `SELECT 1` with bounded timeouts (`DB_CONNECT_TIMEOUT`, `DB_POOL_TIMEOUT`), disposes the engine on exit, prints only sanitized success or failure messages (never credentials or URLs), and returns exit code `0` on success or `1` on failure.

## Database Migrations (Alembic)

ViralFlow uses **Alembic** (`alembic==1.20.1`) for version-controlled, repeatable PostgreSQL schema evolution. Never use `Base.metadata.create_all()` as a substitute for migrations.

### Architecture & Security Integration

- **No Credentials in `alembic.ini`:** `sqlalchemy.url` is intentionally omitted from `backend/alembic.ini`.
- **Centralized Settings & TLS Reuse:** Online migrations resolve `DATABASE_URL` through `app.core.config.get_settings()` and `app.db.migrations.create_migration_engine()`, preserving PostgreSQL + Psycopg 3 normalization, remote TLS enforcement, `%`-encoded passwords (passed directly as a SQLAlchemy `URL` object without `ConfigParser` interpolation), and `hide_parameters=True`.
- **Dedicated `NullPool` Engine:** Online migrations use a short-lived `NullPool` engine with `DB_CONNECT_TIMEOUT`, always disposed in `finally`. The readiness probe's short `DB_STATEMENT_TIMEOUT` is intentionally **not** applied to migrations so long-running DDL is not prematurely canceled.
- **No App Side Effects:** Running Alembic does not import `app.main`, does not initialize FastAPI, and preserves the `viralflow` logger (`disable_existing_loggers=False`). FastAPI never runs migrations automatically during startup or shutdown.
- **Model Metadata Discovery & Initial Revision:** The initial four ORM models (`User`, `Channel`, `ChannelSettings`, `SocialAccount`) are imported in `backend/app/db/models.py` so `Base.metadata` discovers `users`, `channels`, `channel_settings`, and `social_accounts` in FK dependency order. `backend/alembic/versions/c6706b1eb6ae_create_initial_core_tables.py` (`down_revision = None`) implements the self-contained initial schema migration with explicit `op.f()` constraint/index naming and reverse-dependency downgrade. Offline SQL tests, GitHub Actions PostgreSQL 17 CI verification, and development database application (`alembic upgrade c6706b1eb6ae` + `alembic check`) have all passed.

### Safe Offline & Inspection Commands (No Database Changes)

From the repository root, change into `backend/` (skip `Set-Location backend` if you are already inside `backend/`):

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m alembic --version
.\.venv\Scripts\python.exe -m alembic heads
.\.venv\Scripts\python.exe -m alembic history
.\.venv\Scripts\python.exe -m alembic branches
.\.venv\Scripts\python.exe -m alembic upgrade head --sql
.\.venv\Scripts\python.exe -m alembic downgrade head:base --sql
```

Offline SQL generation (`--sql`) uses the PostgreSQL + Psycopg 3 dialect directly and requires no `DATABASE_URL` or live database connection.

### Isolated PostgreSQL 17 Migration Verification (GitHub Actions CI)

Live PostgreSQL 17 migration and constraint verification is automated via `.github/workflows/backend-migrations.yml` and `backend/scripts/verify_ci_migrations.py` against a fresh, disposable `postgres:17` service container on `ubuntu-latest` (Python `3.13`, `permissions: contents: read`, `persist-credentials: false`, zero repository secrets, zero Neon credentials):

- **Triggers:** `push` to `feature/database-foundation` and `pull_request` targeting `dev` or `main` when relevant backend files or the workflow itself change.
- **Job Separation:** The workflow installs `requirements-dev.txt`, runs `pip check`, and runs the offline `pytest` suite **without** any live database URL. A separate mandatory step then invokes `python scripts/verify_ci_migrations.py` from `backend/`.
- **Strict Target Safeguards (Fail-Closed):**
  - Lives under `backend/scripts/` outside default `pytest` discovery so normal local `pytest` stays 100% offline.
  - Requires `GITHUB_ACTIONS=true` and explicit `VIRALFLOW_ALLOW_CI_MIGRATION_TEST=1`; fails closed locally (never silently skips).
  - Refuses execution if `DATABASE_URL` is inherited in the verifier environment, never reads `backend/.env`, and constructs the connection exclusively from fixed loopback `127.0.0.1`, a validated mapped port (`VIRALFLOW_CI_PG_PORT`), fixed disposable role/database `viralflow_ci_test`, and ephemeral CI credentials (`VIRALFLOW_CI_PG_PASSWORD`).
  - Verifies `current_database() == 'viralflow_ci_test'`, `current_user == 'viralflow_ci_test'`, PostgreSQL major version `17`, `public` schema, and an empty initial schema before any DDL—and revalidates the target before `downgrade base`.
- **Verification Coverage:** Upgrades `base → head` via the real Alembic environment, introspects all 4 tables, 34 columns, 16 named constraints, 7 constraint-backing indexes, 4 explicit indexes (`ux_users_email_lower`, `ix_channels_owner_id_status`, `ix_social_accounts_channel_id_status`, `ux_social_accounts_channel_id_platform_active`), and `alembic_version`; exercises positive inserts, savepoint-isolated negative SQLSTATE/constraint rejections, and rollback cleanup; downgrades `head → base` and confirms clean removal; re-upgrades `base → head` and repeats schema introspection; and runs `alembic check` for ORM metadata drift.
- **Inspecting CI Results:** After pushing to `feature/database-foundation` or opening a PR to `dev`/`main`, inspect results under the repository's GitHub **Actions → Backend Migrations (PostgreSQL 17)** tab, or via GitHub CLI:
  ```powershell
  gh run list --workflow backend-migrations.yml --limit 5
  gh run view <run-id> --log
  ```

*Current status & separation of concerns:* GitHub Actions PostgreSQL 17 CI verification (`Backend Migrations (PostgreSQL 17)`) exercises destructive lifecycle checks (`upgrade`, negative constraint savepoints, `downgrade`, re-`upgrade`, and `alembic check`) exclusively on a fresh disposable `postgres:17` container and never touches Neon or production. Separately, after CI verification passed, revision `c6706b1eb6ae` was applied once (`alembic upgrade c6706b1eb6ae`) to the dedicated development PostgreSQL 17 database and verified read-only (4 empty tables, 34 columns, 16 constraints, 4 explicit indexes, 7 backing indexes, and zero drift via `alembic check`). Never run the disposable CI verifier or destructive downgrade/reset commands against the development or production databases.

### Creating, Reviewing & Applying Future Migrations

> **Target Verification Warning:** Before executing any online Alembic command, verify that `DATABASE_URL` points to the intended environment (e.g. `viralflow-dev` in development) and that no conflicting shell environment variable overrides `backend/.env`. Run the commands below from inside `backend/`.

1. **Register New Models:** Import new SQLAlchemy ORM model modules inside `backend/app/db/models.py`.
2. **Generate a Revision *(connects to the configured target database)*:**
   ```powershell
   .\.venv\Scripts\python.exe -m alembic revision --autogenerate -m "short descriptive summary"
   ```
   `--autogenerate` connects to the configured target database and compares its live schema against the registered SQLAlchemy `Base.metadata`. Do not assume autogeneration is strictly read-only: with `compare_server_default=True` enabled, PostgreSQL server-default comparison may evaluate default expressions against the target database. Generating a revision writes only a local migration script under `backend/alembic/versions/` and does **not** automatically apply the schema migration to the database. *(You can also create a blank manual revision offline without a database connection using `.\.venv\Scripts\python.exe -m alembic revision -m "..."`.)*
3. **Review Generated Scripts Manually:** Inspect every generated file in `backend/alembic/versions/` before committing—verify constraint/index names, column types, nullability, defaults, data backfills, and confirm no unintended destructive drops exist.
4. **Preview SQL Offline *(no database changes)*:**
   ```powershell
   .\.venv\Scripts\python.exe -m alembic upgrade head --sql
   ```
5. **Apply Migrations *(MODIFIES TARGET DATABASE!)*:**
   ```powershell
   .\.venv\Scripts\python.exe -m alembic upgrade head
   ```
6. **Roll Back Safely *(MODIFIES TARGET DATABASE! — verify backup first)*:**
   ```powershell
   .\.venv\Scripts\python.exe -m alembic downgrade -1
   ```
   Avoid destructive downgrades in production unless data impact is verified and a fresh backup exists.

### Development Precautions & Production Deployment Strategy

- **Development Precautions:** Never point local development `.env` files at production databases; review autogenerated DDL offline before applying to Neon `viralflow-dev`.
- **Controlled Deployment Step:** In future production deployments (AWS EC2 / Docker Compose / GitHub Actions), run `alembic upgrade head` as an explicit, single-runner deployment step **before** starting updated application containers—never inside multi-worker web startup hooks.
- **Single Migration Runner:** Ensure only one deployment job or container runs migrations at a time to avoid concurrent DDL lock contention or conflicting `alembic_version` updates.
- **Backups & Failed Migrations:** Take a PostgreSQL backup/snapshot before risky or destructive schema changes. PostgreSQL transactional DDL automatically rolls back failed statements within a migration transaction; if a migration fails, inspect logs (without exposing secrets), fix or revert the revision, and re-verify before resuming rollout.

## Configuration Architecture

Configuration is centralized in `backend/app/core/config.py`:

- **`Settings(BaseSettings)`:** Immutable (`frozen=True`) Pydantic v2 settings model using `SettingsConfigDict`.
- **Consistent `.env` Path Resolution:** `DEFAULT_ENV_FILE` resolves to `backend/.env` relative to `app/core/config.py`, so loading behaves identically whether started from the repository root or from `backend/`.
- **Cached Access:** `get_settings()` uses `functools.lru_cache(maxsize=1)` to avoid re-reading `.env` files on every request. Tests isolate state via `conftest.py`, `get_settings.cache_clear()`, `Settings(_env_file=None)`, and explicit `create_app(settings=...)` injection.
- **Zero-Credential Startup:** The backend starts cleanly with no `.env` file and no database or external credentials; `GET /health` returns `200 OK` and `GET /ready` returns `503 Service Unavailable` (`not_configured`).

### Environment Variable Reference

| Variable | Type | Default | Required | Description |
| --- | --- | --- | --- | --- |
| `APP_ENV` | `development \| testing \| production` | `development` | Optional | Active runtime environment (case-insensitive; invalid values fail startup). |
| `DEBUG` | `bool` | `false` | Optional | Enables FastAPI debug mode. Forbidden (`ValidationError`) when `APP_ENV=production`. |
| `LOG_LEVEL` | `DEBUG \| INFO \| WARNING \| ERROR \| CRITICAL` | `INFO` | Optional | Console logging threshold for the `viralflow` logger (case-insensitive). |
| `API_DOCS_ENABLED` | `bool` | `true` (`development`/`testing`), `false` (`production`) | Optional | Controls `/docs`, `/redoc`, and `/openapi.json` together. |
| `DATABASE_URL` | `SecretStr \| None` | `None` | Optional | PostgreSQL URL (`postgresql://` or `postgresql+psycopg://`, normalized to Psycopg 3; blank values become `None`). |
| `DB_POOL_SIZE` | `int` (`1..20`) | `2` | Optional | Persistent SQLAlchemy connection pool size. |
| `DB_MAX_OVERFLOW` | `int` (`0..20`) | `1` | Optional | Maximum temporary overflow connections beyond `DB_POOL_SIZE`. |
| `DB_POOL_TIMEOUT` | `int` (`1..120`) | `10` | Optional | Seconds to wait for a pooled connection before timing out. |
| `DB_CONNECT_TIMEOUT` | `int` (`1..60`) | `10` | Optional | Psycopg TCP/TLS connection establishment timeout in seconds. |
| `DB_STATEMENT_TIMEOUT` | `int` (`1..60`) | `5` | Optional | Transaction-local PostgreSQL `statement_timeout` (seconds) applied only to `GET /ready` and `app.db.check`. |
| `DB_ECHO` | `bool` | `false` | Optional | Enables SQLAlchemy SQL statement logging (`hide_parameters=True` always protects bound parameters). |
| `ARGON2_MEMORY_COST_KIB` | `int` (`19456..131072`) | `19456` | Optional | Argon2id memory cost in KiB (default `19456` KiB / 19 MiB). When `ARGON2_TIME_COST=1`, requires `>= 47104` KiB (46 MiB). |
| `ARGON2_TIME_COST` | `int` (`1..10`) | `2` | Optional | Argon2id iteration count (`t=1` permitted only when `ARGON2_MEMORY_COST_KIB >= 47104`). |
| `ARGON2_PARALLELISM` | `int` (`1..4`) | `1` | Optional | Argon2id lanes/parallelism parameter. |
| `ARGON2_MAX_CONCURRENCY` | `int` (`1..8`) | `2` | Optional | Per-process semaphore limit on simultaneous Argon2id hash/verify calls (`memory * max_concurrency <= 262144` KiB). |
| `AUTH_SESSION_IDLE_TIMEOUT_SECONDS` | `int` (`60..86400`) | `1800` | Optional | Server-enforced idle session timeout (default `30m`); must not exceed absolute lifetime. |
| `AUTH_SESSION_ABSOLUTE_LIFETIME_SECONDS` | `int` (`300..604800`) | `86400` | Optional | Server-enforced absolute session lifetime cap (default `24h`). |
| `AUTH_SESSION_ACTIVITY_UPDATE_INTERVAL_SECONDS` | `int` (`1..3600`) | `60` | Optional | Minimum seconds between atomic `last_activity_at` writes (must be `<= idle_timeout // 2`). |
| `AUTH_SESSION_MAX_ACTIVE` | `int` (`1..50`) | `10` | Optional | Maximum concurrent active device sessions per administrator before oldest-session eviction. |
| `AUTH_CHALLENGE_TTL_SECONDS` | `int` (`60..900`) | `300` | Optional | Short-lived pre-authentication MFA challenge lifetime and cookie `Max-Age` (default `5m`). |
| `AUTH_SESSION_RETENTION_DAYS` | `int` (`1..90`) | `7` | Optional | Days to retain expired/revoked `auth_sessions` rows for incident visibility before bounded cleanup. |
| `AUTH_COOKIE_SECURE` | `bool` | `true` | Optional | Enforces `Secure` `__Host-` HTTPS cookies; `false` is permitted **only** when `APP_ENV=development` for local HTTP. |
| `AUTH_CSRF_SECRET` | `SecretStr \| None` | `None` | Required for pre-auth CSRF | Secret (`>= 32` bytes) for HMAC-SHA256 signing of pre-authentication `__Host-vf_csrf` tokens. |
| `AUTH_PRE_AUTH_CSRF_TTL_SECONDS` | `int` (`300..86400`) | `3600` | Optional | Server-enforced TTL and cookie `Max-Age` for signed pre-authentication CSRF tokens. |
| `TRUSTED_ORIGINS` | `str` (CSV or JSON list) | Dev: localhost `5173`/`3000`; Prod: empty | Required in prod | Exact allowed browser origins for CORS and state-changing `Origin`/`Referer` validation (HTTPS-only in production, no `*`). |
| `TRUSTED_PROXIES` | `str` (CSV or JSON list) | Empty | Optional | Trusted reverse-proxy IP/CIDR allowlist (e.g. `127.0.0.1/32,::1/128` for Caddy on EC2; empty ignores all forwarded IP headers). |
| `TOTP_ENCRYPTION_KEYS` | `SecretStr \| None` | `None` | Required for MFA | Versioned 256-bit AES-GCM keyring (`v1:<b64>,v2:<b64>` or JSON object); never hardcoded or auto-generated. |
| `TOTP_ACTIVE_KEY_VERSION` | `str \| None` | `None` | Required with keys | Active key version in `TOTP_ENCRYPTION_KEYS` used for new TOTP secret encryptions and key rotation. |
| `TOTP_ISSUER` | `str` | `ViralFlow` | Optional | Issuer label embedded in Google Authenticator–compatible `otpauth://totp/...` URIs. |
| `AUTH_HASH_PEPPER` | `SecretStr \| None` | `None` | Required for MFA | Secret pepper (`>= 32` bytes) used for keyed HMAC-SHA256 recovery code digests (and future rate-limit buckets). |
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
  - `GET /health` and `GET /ready` remain available in every environment for liveness and readiness checks.

### Safe Secret Handling

- Sensitive settings (`DATABASE_URL`, `GEMINI_API_KEY`) use Pydantic `SecretStr` so values are masked (`**********`) in `repr()`, `str()`, and serialized dumps.
- `SettingsConfigDict` sets `hide_input_in_errors=True` so raw configuration inputs (including secrets) are omitted from `str(ValidationError)`, `repr(ValidationError)`, and startup `stderr` when configuration validation fails. If structured validation errors are ever serialized, pass `include_input=False` (`errors(include_input=False)` / `json(include_input=False)`) rather than logging raw `ValidationError.errors()`.
- SQLAlchemy engines always set `hide_parameters=True` and never log raw engine URLs or credentials.
- Blank placeholder values from `.env.example` (`DATABASE_URL=`, `GEMINI_API_KEY=`) are normalized to `None`.
- Secrets are never logged, exposed in HTTP responses or OpenAPI metadata, or committed to Git.

## Password Hashing & Administrator CLI (`VF-011`)

ViralFlow implements private single-administrator credential management independently from HTTP routes (`backend/app/auth/` and `backend/app/cli/auth.py`).

### Argon2id Password Hashing Architecture

- **Library & Algorithm:** Uses `argon2-cffi==25.1.0` explicitly configured with `Type.ID` (**Argon2id**, RFC 9106) and library-generated cryptographically random 16-byte salts (`salt_len=16`) and 32-byte derived hashes (`hash_len=32`). Before invoking native verification, PHC parameters are parsed via `extract_parameters()` to reject malformed inputs, legacy `$argon2i$`/`$argon2d$` or non-Argon2 hashes, unsupported versions (`version != 19`), unreasonable low/high parameters, and hashes exceeding per-hash (`128 MiB`) or process memory limits without raising raw library errors or allocating unbounded memory.
- **Process-Wide Concurrency & Aggregate Memory Guard (`Argon2ResourceGuard`):** All production `PasswordHashingService` instances in a Python process share a single `Argon2ResourceGuard` (`get_process_argon2_guard()`; conflicting process-wide limits fail fast with `ValueError` instead of silently creating separate budgets, while isolated tests may inject an explicit `resource_guard`). The guard enforces **both** `ARGON2_MAX_CONCURRENCY` (default `2`) **and** the 256 MiB (`262144` KiB) aggregate per-process memory ceiling across `hash_password`, `verify_password`, `verify_dummy`, lazy dummy-hash initialization, and all async wrappers. Permits and memory reservations are released unconditionally on exceptions, and acquisition timeouts raise `PasswordHashingConcurrencyError`.
- **Memory Budget — Hash Creation vs. Historical Verification:**
  - **Default hash creation & dummy verification:** With default settings (`ARGON2_MEMORY_COST_KIB=19456`, `ARGON2_TIME_COST=2`, `ARGON2_PARALLELISM=1`, `ARGON2_MAX_CONCURRENCY=2`), simultaneous hash creations or dummy verifications consume at most `2 × 19456 KiB ≈ 38 MiB` per process (matching OWASP's recommended minimum Argon2id tier).
  - **Verification of historical Argon2id hashes:** A stored Argon2id hash created under a previously higher configuration (up to the per-hash ceiling of `131072 KiB` / `128 MiB`) reserves its **actual encoded memory cost** from the shared `Argon2ResourceGuard` rather than the current hashing cost. This prevents silent administrator lockout after safe configuration changes while guaranteeing that concurrent verifications across the process never exceed the `256 MiB` aggregate hard ceiling (for example, even if `ARGON2_MAX_CONCURRENCY=4`, at most two `128 MiB` historical verifications can run simultaneously).
- **Rehash & Timing Side-Channel Protection:** `PasswordHashingService.needs_rehash()` validates PHC parameters and detects configuration upgrades or downgrades for future transparent rehashing on login, and `verify_dummy()` executes a genuine Argon2id verification against a lazily created dummy hash matching active parameters (always returning `False`) to reduce unknown-account timing differences.
- **Async Event-Loop Safety:** `hash_password_async()`, `verify_password_async()`, and `verify_dummy_async()` offload CPU/memory-intensive Argon2id work via `asyncio.to_thread()` while sharing the same process-wide `Argon2ResourceGuard`.
- **Multi-Worker Process Limitation:** `Argon2ResourceGuard` enforces concurrency and the `256 MiB` memory ceiling **within a single Python process**. If future deployments run multiple Uvicorn/Gunicorn worker processes, worst-case simultaneous hashing memory scales linearly with worker count (`workers × per-process ceiling`), so single-worker deployment or proportionally reduced settings must be maintained on 2 GiB RAM hosts. Exact Argon2id latency on target AWS EC2 Linux ARM64 hardware has not yet been benchmarked and should be measured before tuning parameters upward.

### Offline Password Policy & Email Normalization

- **Formal NIST SP 800-63B-4 Baseline vs. ViralFlow Project Policy (`app/auth/validation.py`):**
  - *NIST SP 800-63B-4 guidance:* Requires at least 8 characters when MFA is mandatory (and at least 15 characters for password-only accounts), maximum length of at least 64 characters, full printable ASCII/Unicode and space support, no composition rules (no mandatory uppercase/digit/symbol quotas), no silent truncation/trimming, and screening against commonly used/compromised and context-specific values.
  - *ViralFlow project-specific policy (approved architecture):* Enforces a stricter **14 to 128 Unicode character** range for the single private administrator even though TOTP MFA is mandatory, accepts full Unicode and multi-word passphrases with spaces without arbitrary composition rules or silent password transformation, and applies strictly offline checks (zero external API calls) rejecting empty/whitespace-only inputs, common breached passphrases, keyboard sequences, short repeating patterns, project defaults (`viralflow`/`twistloop`), and administrator email reuse.
- **Email Normalization:** Strips surrounding whitespace and lowercases input (`strip().lower()`) while validating structure, matching `ux_users_email_lower` on `lower(email)`.

### Single-Administrator Bootstrap CLI

> **Prerequisite:** Configure `DATABASE_URL` in `backend/.env` (or runtime environment) and ensure Alembic revisions through `41b22b63caf2` are applied before running against a real database. Never pass credentials on the command line or in environment variables.

From the repository root, change into `backend/` and run from an interactive terminal (TTY):

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m app.cli.auth bootstrap-admin
```

- Prompts interactively for the administrator email (for example, `admin@example.invalid`) and twice for a hidden password via `getpass`.
- Fails closed if `stdin` is not a TTY, if hidden input would fall back to echoing (`GetPassWarning`), or if any password CLI flag (`--password`, `-p`, etc.) is supplied.
- Enforces the single-administrator invariant via both an existence check and the PostgreSQL `ux_users_single_admin` unique index (race-safe against concurrent bootstrap attempts; never overwrites an existing administrator).
- Persists only the Argon2id hash and records a sanitized `admin.bootstrapped` event in `audit_logs` within a single atomic transaction, rolling back completely on any failure.

### Administrator Password Reset CLI

From the repository root, change into `backend/` and run from an interactive terminal (TTY):

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m app.cli.auth reset-password
```

- Prompts twice for a new hidden password via `getpass`, validates exact confirmation and password policy (including rejecting reuse of the administrator's email), and hashes with Argon2id.
- Executes inside one atomic PostgreSQL transaction: locks the existing `users` row (`SELECT ... FOR UPDATE`), updates `users.password_hash` and `updated_at = now()`, revokes all active `auth_sessions` across all devices (`revoke_reason = 'password_reset'`), disables any abandoned `pending` `auth_totp_credentials` bound to open challenges, revokes all outstanding unconsumed/unrevoked `auth_challenges` (preserving consumed/previously revoked history), **strictly preserves active `auth_totp_credentials` and `auth_recovery_codes`** (never disables MFA), and writes a sanitized `auth.password_reset_cli` event to `audit_logs`.
- Rolls back completely on any failure and disposes SQLAlchemy sessions/engines cleanly in `finally`.

### MFA Recovery, Key Rotation & Session Revocation CLI (`VF-013B`)

From `backend/` in an interactive terminal (TTY):

```powershell
.\.venv\Scripts\python.exe -m app.cli.auth reset-mfa
.\.venv\Scripts\python.exe -m app.cli.auth rotate-totp-key
.\.venv\Scripts\python.exe -m app.cli.auth revoke-all-sessions
```

- `reset-mfa` requires explicit interactive TTY confirmation (`RESET-MFA`), works even without `TOTP_ENCRYPTION_KEYS`, atomically disables active/pending TOTP credentials, revokes all unused recovery codes, revokes all active sessions (`mfa_recovery`), invalidates open challenges, and logs `auth.mfa_reset_cli`.
- `rotate-totp-key` atomically re-encrypts active/pending TOTP secrets under `TOTP_ACTIVE_KEY_VERSION` using `TOTP_ENCRYPTION_KEYS` and logs `auth.totp_key_rotated`.
- `revoke-all-sessions` requires explicit interactive TTY confirmation (`REVOKE-ALL-SESSIONS`), atomically revokes all active sessions (`admin_revoke_all`) and open challenges while preserving active TOTP MFA and background workers, and logs `auth.sessions_revoked_cli`.

### Server-Side Multi-Device Session Foundation (`VF-012A`)

ViralFlow's session infrastructure (`app/auth/tokens.py`, `app/auth/cookies.py`, `app/auth/sessions.py`, `app/auth/exceptions.py`) is implemented independently of HTTP routes so `VF-012B` endpoints and `VF-013` MFA handlers can compose atomic transactions without duplicating security logic:

- **Opaque Tokens & Digest Storage (`app/auth/tokens.py`):** Generates 256-bit CSPRNG URL-safe tokens (`secrets.token_urlsafe(32)`, 43 chars) and stores only 64-character SHA-256 hex digests in `auth_sessions.token_digest` / `auth_challenges.token_digest`. Full session tokens, MFA challenge tokens, and per-session synchronizer CSRF tokens (`auth_sessions.csrf_token`) are kept structurally distinct; malformed, empty, short, and oversized inputs fail fast via `TokenFormatError` without echoing input, and `IssuedToken` redacts raw tokens and digests in `repr()`/`str()`.
- **RFC 6265bis Cookie Helpers (`app/auth/cookies.py`):** Provides FastAPI/Starlette cookie writers, readers, and matching-attribute clear helpers (`Max-Age=0`) following `docs/api/authentication-api.md`:
  - **HTTPS / Production (`AUTH_COOKIE_SECURE=true`, default in all environments):** `__Host-vf_session` (`HttpOnly=True`, `Secure=True`, `SameSite=lax`, `Path=/`, `Domain` omitted) and `__Host-vf_challenge` (`HttpOnly=True`, `Secure=True`, `SameSite=strict`, `Path=/`, `Domain` omitted, `Max-Age=300`).
  - **Local HTTP Development (`APP_ENV=development` + explicit `AUTH_COOKIE_SECURE=false` only):** Unprefixed `vf_session` and `vf_challenge` (`Secure=False`, `Path=/`, `Domain` omitted). Setting `AUTH_COOKIE_SECURE=false` in `production` or `testing` fails startup validation.
  - **Strict Isolation:** `read_session_cookie()` never reads challenge cookies or unprefixed dev cookies under HTTPS mode; `read_challenge_cookie()` never reads session cookies.
- **Multi-Device Lifecycle & Capacity Cap (`app/auth/sessions.py`):**
  - Full session creation (`create_session_after_mfa`) accepts only approved MFA completion methods (`MFA_TOTP`, `MFA_ENROLLMENT`, `MFA_RECOVERY`) paired with a required `challenge_id` via `MfaVerificationProof` (no password-only issuance or rotation bypass exists; `MfaVerificationProof` is a trusted internal boundary marker only—`VF-013` MFA handlers must validate credentials and atomically consume the matching `auth_challenges` row in the same transaction). Session rotation is isolated strictly to `rotate_session()`, which requires a valid active existing session belonging to the administrator.
  - Desktop and mobile sessions run independently without IP binding (storing only concise sanitized device labels such as `Chrome on Windows` / `Safari on iOS` and optional `/24` IPv4 or `/48` IPv6 prefix hints so mobile Wi-Fi ↔ cellular transitions never drop sessions).
  - Locks the administrator row via an authoritative scalar projection (`SELECT users.id, users.is_active ... FOR UPDATE`, preventing stale SQLAlchemy identity-map reads without discarding pending caller ORM changes) and locks active `auth_sessions` rows (`SELECT ... FOR UPDATE`), resolves wall-clock timestamps after lock acquisition, excludes expired and revoked rows from capacity counts, and deterministically evicts the oldest active session(s) ordered by `(last_activity_at ASC, created_at ASC, id ASC)` with `revoke_reason = 'session_limit_exceeded'` and an `auth.session_revoked` audit record when at the 10-session cap.
  - Supports single-device logout (`revoke_current_session`), remote single-device revocation (`revoke_session`), global logout (`revoke_all_sessions`, supporting incident revocation even for disabled administrators while revoking open `auth_challenges` and disabling abandoned `pending` TOTP rows and preserving active MFA), and session rotation (`rotate_session`).
  - Reusable write methods flush within the caller's transaction and never issue hidden intermediate commits; any `SQLAlchemyError` fails closed as `AuthStorageUnavailableError` without exposing raw database details.
- **Expiration, Throttled Activity & Non-Extending Polling:**
  - Enforces exact expiration boundaries (`now >= idle_expires_at` or `now >= absolute_expires_at` raises `SessionExpiredError`).
  - Throttles interactive `last_activity_at` updates to at most once every `60s` using an atomic guarded `UPDATE` (`revoked_at IS NULL`, unexpired, `last_activity_at < now`, `CASE WHEN` clamping `idle_expires_at <= absolute_expires_at`) so racing requests cannot move timestamps backwards or resurrect revoked/expired sessions, keeping database write load minimal on a 2 vCPU / 2 GiB RAM EC2 host. If the guarded `UPDATE` affects zero rows (or returns an unreliable rowcount), `validate_session()` re-reads authoritative session and administrator state once—rejecting concurrent revocation, deletion, expiration, or admin deactivation, or returning refreshed state after a concurrent valid activity update without duplicate writes.
  - Provides an authoritative server-side `allow_idle_extension=False` flag (used by `get_current_session_info()` / future `GET /api/v1/auth/session` and designated dashboard polling routes) alongside an optional `background_poll_opt_out=True` opt-out for other read-only requests.
- **Bounded Cleanup & Future Scheduling Strategy:** `find_cleanup_candidate_session_ids()` and `purge_expired_and_revoked_sessions()` delete expired/revoked `auth_sessions` older than `AUTH_SESSION_RETENTION_DAYS` (`7` days) in bounded batches (default `100`, max `1000`), never deleting active sessions or `audit_logs`. No background daemon or Neon keep-alive runs; in a later operational phase, cleanup will be triggered explicitly via a periodic host cron/CLI maintenance command or scheduled worker maintenance task.

### Authentication Implementation Status

- **Implemented & Verified (`VF-010`–`VF-016`):** Authentication/audit ORM models (10 application tables + `alembic_version`), additive Alembic revision `41b22b63caf2` (verified on PostgreSQL 17 CI and applied with zero drift to the Neon development database), process-wide resource-bounded Argon2id password hashing service, offline password/email validation, interactive CLI (`bootstrap-admin`, `reset-password`, `reset-mfa`, `rotate-totp-key`, `revoke-all-sessions`), opaque token utilities, RFC 6265bis cookie helpers, multi-device `SessionService`, AES-256-GCM TOTP secret encryption, Google Authenticator RFC 6238 TOTP with replay prevention, single-use recovery codes, all 14 `/api/v1/auth` endpoints (`GET /csrf`, `/login`, `/mfa/*`, `/me`, `/session`, `/sessions`, `DELETE /sessions/{id}`, `/logout`, `/logout-all`, `/password/change`), pre-auth & session-bound CSRF protection, strict CORS allowlist, `Origin`/`Sec-Fetch-Site` enforcement, `TRUSTED_PROXIES` IP handling, PostgreSQL progressive rate limiting (`auth_rate_limits`), reusable DB-scoped channel-ownership authorization dependencies, PostgreSQL 17 CI migration & 12-scenario concurrency verification (`verify_ci_auth_concurrency.py`), Linux ARM64 CI runtime verification (`ubuntu-24.04-arm`, run `50605655943`), in-process FastAPI smoke checks against Neon dev, and the [Authentication Operations Runbook](../docs/deployment/authentication-operations.md).
- **Pending (Post-Milestone 02):** Interactive administrator bootstrap (`bootstrap-admin`), frontend React admin UI, remaining 12 domain tables & business APIs, AI worker, and AWS EC2 production deployment.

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

No `.env` file is required to run or test the backend. If you want local overrides (for example, to configure `DATABASE_URL` for Neon development), copy `backend/.env.example` to `backend/.env` without overwriting an existing file:

```powershell
if (-not (Test-Path backend\.env)) { Copy-Item backend\.env.example backend\.env }
```

In `backend/.env.example`, `API_DOCS_ENABLED` is intentionally commented out so automatic environment-specific defaults remain active (`true` in `development`/`testing`, `false` in `production`) if you later change `APP_ENV`. Uncomment `API_DOCS_ENABLED` only when you intentionally want to override the default for that environment.

`backend/.env` is ignored by Git and must never be committed.

### 4. Run the Application Locally

From the repository root, change into `backend/` (skip `Set-Location backend` if you are already inside `backend/`) and start Uvicorn bound to `127.0.0.1` (localhost only) with auto-reload for development:

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Or run directly from the repository root without changing directories:

```powershell
.\backend\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000 --reload
```

### 5. Run Automated Tests (Offline)

From the repository root, change into `backend/` (skip `Set-Location backend` if you are already inside `backend/`):

```powershell
Set-Location backend
.\.venv\Scripts\python.exe -m pytest -v
```

All default automated tests (`pytest`) run completely offline without contacting a real PostgreSQL server, using mocks, dependency overrides, and test doubles—even when `backend/.env` is configured. Live PostgreSQL connectivity is verified separately via the explicit `python -m app.db.check` CLI or live `GET /ready` requests. Shared test configuration in `backend/tests/conftest.py` isolates the entire test suite from inherited host environment variables and cached settings before test collection and around every test.

## Available Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | Basic application liveness check (never queries the database; available in all environments) |
| `GET` | `/ready` | Database readiness check executing `SELECT 1` (`200` when connected, `503` when not configured or unavailable) |
| `GET` | `/api/v1/auth/csrf` | Issue signed pre-auth CSRF cookie/token when unauthenticated, or return active session `csrf_token` (non-extending) |
| `POST` | `/api/v1/auth/login` | Primary credential check issuing a 5-minute MFA challenge cookie only (enforces pre-auth CSRF + `login_account`/`login_ip` rate limits) |
| `POST` | `/api/v1/auth/mfa/enroll` | Provision encrypted pending TOTP secret and local QR `otpauth://` URI (enforces pre-auth CSRF + `mfa_verify` rate limit) |
| `POST` | `/api/v1/auth/mfa/enroll/confirm` | Confirm TOTP enrollment, return recovery codes once, clear challenge/pre-auth cookies, and issue session (enforces `mfa_verify` rate limit) |
| `POST` | `/api/v1/auth/mfa/verify` | Verify TOTP code with replay prevention, clear challenge/pre-auth cookies, and issue session (enforces `mfa_verify` rate limit) |
| `POST` | `/api/v1/auth/mfa/recovery` | Redeem single-use recovery code, clear challenge/pre-auth cookies, and issue session (enforces `recovery_verify` rate limit) |
| `POST` | `/api/v1/auth/mfa/recovery-codes/regenerate` | Replace unused recovery codes after session revalidation, password, fresh TOTP, session CSRF, and `mfa_verify` rate limit |
| `GET` | `/api/v1/auth/me` | Sanitized administrator profile and MFA/recovery summary (enforces active TOTP) |
| `GET` | `/api/v1/auth/session` | Non-extending current session metadata for expiry polling (enforces active TOTP) |
| `GET` | `/api/v1/auth/sessions` | Active multi-device sessions list (supports `X-ViralFlow-Background-Poll: 1`; enforces active TOTP) |
| `DELETE` | `/api/v1/auth/sessions/{session_id}` | Remote or current device session revocation (enforces Origin + session CSRF) |
| `POST` | `/api/v1/auth/logout` | Revoke current device session only (enforces Origin + session CSRF) |
| `POST` | `/api/v1/auth/logout-all` | Revoke all active sessions and open MFA challenges (enforces Origin + session CSRF) |
| `POST` | `/api/v1/auth/password/change` | Atomic password change with real TOTP reauth, session/CSRF rotation, peer revocation, and `login_account`/`login_ip` rate limits |
| `GET` | `/docs` | Interactive Swagger UI documentation (enabled when `API_DOCS_ENABLED=true`) |
| `GET` | `/redoc` | ReDoc API documentation (enabled when `API_DOCS_ENABLED=true`) |
| `GET` | `/openapi.json` | Generated OpenAPI 3.1 JSON schema (enabled when `API_DOCS_ENABLED=true`) |

### Local URLs

When running on `127.0.0.1:8000` in development:

- Health check: `http://127.0.0.1:8000/health`
- Readiness check: `http://127.0.0.1:8000/ready`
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

### Expected `/ready` Responses

- **Connected (`200 OK`):** `{"status": "ready", "database": "connected"}`
- **Not configured (`503 Service Unavailable`):** `{"status": "not_ready", "database": "not_configured"}`
- **Unavailable (`503 Service Unavailable`):** `{"status": "not_ready", "database": "unavailable"}`

## Production, Docker & CI Configuration Considerations

- **Runtime Injection (Planned):** Future Docker Compose, AWS EC2, and GitHub Actions workflows will inject configuration through runtime environment variables or secret stores rather than baking `.env` files into container images or committing them to the repository.
- **Process Env Precedence:** Because OS environment variables always override `backend/.env`, container and CI environments can reliably control `APP_ENV`, `LOG_LEVEL`, `API_DOCS_ENABLED`, `DATABASE_URL`, and pool settings at runtime.
- **Production Checklist:** Always run production with `APP_ENV=production`, `DEBUG=false`, and `DB_ECHO=false`, keep `API_DOCS_ENABLED` unset or `false` unless explicitly required behind access controls, keep pool sizes small for 2 GiB RAM hosts, and collect logs from container `stdout`.

## Architectural Boundaries

- **Control Plane Ownership:** The backend is the sole API entry point for the frontend and the authoritative writer for domain state and job submission.
- **PostgreSQL Storage & Queue (Planned):** PostgreSQL will serve both as the persistent application datastore and as the lightweight job queue shared with `ai-worker/`, avoiding separate message broker overhead on a 2 vCPU / 2 GiB RAM deployment target.
- **No Heavy Media Processing in Request Handlers:** CPU- and memory-intensive AI generation and FFmpeg rendering belong in `ai-worker/` rather than HTTP request lifecycles.
- **Channel Isolation:** Channel-specific configuration, editorial assets, analytics, and publishing destinations will be logically isolated in the data model so multiple channels can coexist cleanly alongside **TwistLoop**.
- **Server-Side Credential Management:** Publishing OAuth credentials, refresh tokens, database credentials, and AI provider secrets are handled strictly on the server via runtime environment configuration or encrypted storage and never returned to the frontend.
- **Version Control Hygiene:** Source code, tests, `.env.example`, dependency manifests, and future database migrations are tracked in Git; `.venv/`, runtime `.env` files, caches, local databases, and generated media remain excluded.

## Resource-Conscious Development Guidelines

- Keep the virtual environment inside `backend/.venv/` on the repository drive rather than duplicating environments or installing packages globally.
- Pass `--no-cache-dir` to `pip install` on storage-constrained machines to avoid accumulating pip wheel caches on the system drive.
- Add only minimal, explicitly pinned direct dependencies without unnecessary platform-specific lock-in for Windows development and the planned Linux ARM64 production target (~2 vCPUs, 2 GiB RAM); verify Linux ARM64 compatibility once container/CI testing is introduced.
- Keep connection pools small (`DB_POOL_SIZE=2`, `DB_MAX_OVERFLOW=1`) and avoid background keep-alive queries.
- Keep the development server bound to `127.0.0.1` so it is not exposed on external network interfaces.

## Troubleshooting

- **PowerShell blocks `Activate.ps1`:** Do not permanently relax system execution policies; invoke `.\.venv\Scripts\python.exe` directly instead of activating the environment.
- **Port `8000` is already in use:** Pass another local port such as `--port 8001` to Uvicorn instead of terminating unrelated local processes.
- **`ModuleNotFoundError: No module named 'app'`:** Run `uvicorn`, `pytest`, and `app.db.check` from inside `backend/` (or pass `--app-dir backend` to Uvicorn) using `backend/.venv/Scripts/python.exe`.
- **`python` opens Microsoft Store on Windows:** Invoke the Python Launcher (`py -3.13`) or the explicit virtual environment interpreter `.\backend\.venv\Scripts\python.exe`.
- **`GET /ready` returns `503` (`not_configured`):** `DATABASE_URL` is unset; this is expected when running without a database, and `GET /health` still returns `200 OK`.
- **Startup fails with `ValidationError` on `DATABASE_URL`, `DB_*`, `APP_ENV`, `LOG_LEVEL`, or `DEBUG`:** Verify that `DATABASE_URL` uses `postgresql://` or `postgresql+psycopg://`, pool/timeout values are within bounds, `APP_ENV` is `development`/`testing`/`production`, `LOG_LEVEL` is a valid Python log level, and `DEBUG` is `false` in `production`.

# Background Job Queue Architecture & Contracts

> **Status:** Milestone 05 architecture specification (**VF-037**), database schema & ORM foundation (**VF-038** + **VF-038B** verified on PostgreSQL 17 CI & applied to Neon dev), PostgreSQL job queue repository (**VF-039** verified on PostgreSQL 17 & Linux ARM64 CI Run #33), and job lifecycle, lease fencing, recovery & retention services (**VF-040** implemented and verified locally).
> - **Implemented & Verified Baseline (`VF-038`–`VF-039`):** `14` PostgreSQL 17 application tables plus `alembic_version` at single head `9f4a2c8e6b1d` (applied to Neon dev with zero drift in `VF-038B`), plus FastAPI-independent `backend/app/jobs/` queue repository, worker heartbeat persistence/liveness evaluation, and `15` PostgreSQL 17 concurrency scenarios verified on GitHub Actions CI Run #33 (`52902938903`).
> - **Implemented Locally (`VF-040`):** Explicit 7-state lifecycle state machine & backoff/sanitization (`backend/app/jobs/lifecycle.py`), strictly fenced worker writes (`renew_job_lease`, `update_job_progress`, `complete_job`, `fail_job`, `finalize_cancelled_job`), owner-scoped `cancel_job` & deadlock-free idempotent `retry_job`, bounded `SKIP LOCKED` `recover_stale_leases` & `expire_overdue_jobs`, atomic `archive_channel` job cancellation integration (`channel_archived`), explicit opt-in leaf-first retention helpers (`purge_expired_terminal_jobs`, `purge_stale_worker_heartbeats`), offline lifecycle tests (`tests/test_job_lifecycle.py`), and `9` additional PostgreSQL 17 concurrency scenarios (`24` total in `verify_ci_job_queue_concurrency.py`). **Verification Status:** Offline tests and 3× repeated local disposable PostgreSQL 17 stability runs verified; GitHub Actions CI pending push.
> - **Planned (`VF-041`–`VF-046`):** Dedicated `ai-worker` runtime & execution loop, `/api/v1/jobs*` APIs, `/jobs` dashboard, controlled mock pipeline handlers, and end-to-end integration verification.
> - **Deferred (Milestones 06–15):** Real AI/LLM/TTS/image handlers, FFmpeg rendering, Google/YouTube & Meta/Facebook OAuth, automated publishing, analytics ingestion, complex DAG orchestration, and AWS EC2/Caddy production deployment.
> - **Companion Documents:** [AI Worker Design](ai-worker-design.md) · [Jobs REST API Contract](../api/jobs-api.md) · [ADR-0004](../decisions/0004-background-job-queue-and-worker-architecture.md)

---

## 1. System Architecture & Boundaries

ViralFlow separates **interactive control-plane operations** (FastAPI + React Admin UI) from **asynchronous background execution** (`ai-worker`), using **PostgreSQL 17** as both the transactional system of record and the durable job queue.

```mermaid
flowchart LR
    Admin["Admin Dashboard (React 19 / TypeScript / PWA)"] -->|"Same-Origin HTTPS + __Host-vf_session + X-CSRF-Token"| API["FastAPI Backend (/api/v1/jobs*)"]
    API -->|"Short Tx: Enqueue, Read, Cancel, Retry"| PG[("PostgreSQL 17 (jobs, job_attempts, worker_heartbeats, audit_logs)")]
    Worker["Dedicated AI Worker (ai-worker/worker/)"] -->|"Short Tx: SKIP LOCKED Claim, Fenced Heartbeat, Finalize"| PG
    Worker -->|"Allowlisted Dispatch"| Reg["JobHandlerRegistry (Pydantic Input/Output Validation)"]
    Reg -->|"Dev / Test Only (Blocked in Prod)"| Mock["Mock Pipeline Handlers (VF-045)"]
    Reg -.->|"Future Milestones 06-14"| Future["Future AI / TTS / FFmpeg / Publish / Analytics Handlers"]
    Worker -->|"Sandboxed Per-Attempt Cleanup"| Tmp["Local Ephemeral Workspace (WORKER_TEMP_DIR)"]
```

### Component, Trust & Ownership Boundaries
| Boundary | Rule |
| --- | --- |
| **Frontend → Backend** | Frontend communicates exclusively with same-origin FastAPI endpoints (`/api/v1/jobs*`). Never holds DB credentials, provider keys, OAuth tokens, or internal `lease_token` values. |
| **Backend (`backend/`)** | Single owner of SQLAlchemy 2.x ORM models (`app/models/`), Alembic migrations (`alembic/versions/`), HTTP authentication/MFA/CSRF/owner-scoping (`app/api/routes/jobs.py`), and FastAPI-free queue domain logic (`app/jobs/`). Never executes long-running jobs inside HTTP request handlers. |
| **PostgreSQL 17** | Authoritative source of truth for job states, lease ownership, `clock_timestamp()` deadlines, idempotency keys, worker heartbeats, and `audit_logs`. Never stores binary video/audio media. |
| **Dedicated AI Worker (`ai-worker/`)** | Separate Python 3.13 OS process (and future container) reusing FastAPI-independent `backend` domain modules via a clean local packaging boundary (see [AI Worker Design](ai-worker-design.md#2-shared-packaging--configuration-isolation-vf-041)). Holds zero inbound HTTP ports, zero auth/session secrets, and executes handlers strictly outside DB transactions. |
| **Failure Isolation** | A worker crash or handler exception never disrupts FastAPI HTTP availability; a FastAPI restart never loses queued or running jobs. |

---

## 2. Database Architecture & Data Dictionary (`VF-038`)

Milestone 05 introduces **3 additive tables** (`jobs`, `job_attempts`, `worker_heartbeats`), bringing total implemented application tables from `11` to `14` plus `alembic_version`.

> **Intentional Deferral of Future Foreign Keys:** `docs/architecture/database-design.md` originally envisioned `jobs` referencing `schedules`, `videos`, and `publications`. Because those tables arrive in Milestones 09–13, Milestone 05 intentionally **omits foreign keys to non-existent tables**. Instead, `jobs` enforces strict `channels.id` ownership (`ON DELETE RESTRICT`) and exposes composite unique key `uq_jobs_channel_id_id (channel_id, id)` so Milestones 06–14 can add typed nullable composite FKs additively (or reference `jobs(channel_id, id)` directly) without rewriting Milestone 05 migrations.

### 2.1 Table: `jobs` *(Planned — `VF-038`)*

Logical unit of asynchronous work owned by a channel.

| Column | PostgreSQL Type | Nullable | Default | Constraints / Semantics |
| --- | --- | --- | --- | --- |
| `id` | `UUID` | No | `gen_random_uuid()` | `PK` (`pk_jobs`) |
| `channel_id` | `UUID` | No | — | `FK → channels(id) ON DELETE RESTRICT` (`fk_jobs_channel_id_channels`) |
| `created_by_user_id` | `UUID` | Yes | `NULL` | `FK → users(id) ON DELETE RESTRICT` (`NULL` for future autonomous/system jobs) |
| `retried_from_job_id` | `UUID` | Yes | `NULL` | Composite `FK (channel_id, retried_from_job_id) → jobs(channel_id, id) ON DELETE RESTRICT` (`fk_jobs_channel_retried_from`); `CHECK (retried_from_job_id IS NULL OR retried_from_job_id <> id)` |
| `job_type` | `TEXT` | No | — | `CHECK (job_type ~ '^[a-z][a-z0-9_]{1,63}$')`; governed by strict app allowlist |
| `status` | `TEXT` | No | `'queued'` | `CHECK (status IN ('queued','running','retry_scheduled','cancel_requested','completed','failed','cancelled'))` |
| `priority` | `SMALLINT` | No | `50` | `CHECK (priority BETWEEN 1 AND 100)` (higher = higher base priority) |
| `idempotency_key` | `TEXT` | No | — | `CHECK (char_length(idempotency_key) >= 1 AND char_length(idempotency_key) <= 128 AND idempotency_key !~ '[[:cntrl:][:space:]]')` |
| `request_fingerprint` | `TEXT` | No | — | `CHECK (request_fingerprint ~ '^[0-9a-f]{64}$')` (SHA-256 hex of normalized request) |
| `input_payload` | `JSONB` | No | `'{}'::jsonb` | `CHECK (jsonb_typeof(input_payload) = 'object' AND octet_length(input_payload::text) <= 24576)` *(DB JSONB::text ceiling; 1.5× headroom over `16,384` B app compact UTF-8 limit)* |
| `result_payload` | `JSONB` | Yes | `NULL` | `CHECK (result_payload IS NULL OR (jsonb_typeof(result_payload) = 'object' AND octet_length(result_payload::text) <= 49152))` *(DB JSONB::text ceiling; 1.5× headroom over `32,768` B app compact UTF-8 limit)* |
| `progress_percent` | `SMALLINT` | No | `0` | `CHECK (progress_percent BETWEEN 0 AND 100)` |
| `progress_message` | `TEXT` | Yes | `NULL` | `CHECK (progress_message IS NULL OR char_length(progress_message) <= 200)` |
| `scheduled_for` | `TIMESTAMPTZ` | No | `now()` | Earliest UTC instant eligible for claim (immediate, future scheduled, or retry backoff) |
| `expires_at` | `TIMESTAMPTZ` | Yes | `NULL` | Optional UTC deadline after which unclaimed job cancels; `CHECK (expires_at IS NULL OR expires_at > created_at)` |
| `attempt_count` | `INTEGER` | No | `0` | `CHECK (attempt_count >= 0 AND attempt_count <= max_attempts)` |
| `max_attempts` | `INTEGER` | No | `3` | `CHECK (max_attempts BETWEEN 1 AND 10)` |
| `timeout_seconds` | `INTEGER` | No | `300` | `CHECK (timeout_seconds BETWEEN 5 AND 3600)` |
| `locked_by` | `TEXT` | Yes | `NULL` | Active `worker_id` holding current lease (non-null iff `status IN ('running','cancel_requested')`) |
| `lease_token` | `UUID` | Yes | `NULL` | Cryptographic fencing UUID rotated on EVERY claim; never exposed via public API |
| `lease_expires_at` | `TIMESTAMPTZ` | Yes | `NULL` | UTC lease expiry; clamped `<= execution_deadline_at` |
| `execution_deadline_at` | `TIMESTAMPTZ` | Yes | `NULL` | Hard per-attempt UTC deadline (`attempt_started_at + timeout_seconds`); heartbeats cannot extend past this |
| `last_heartbeat_at` | `TIMESTAMPTZ` | Yes | `NULL` | Last confirmed worker heartbeat UTC timestamp |
| `last_error_code` | `TEXT` | Yes | `NULL` | Sanitized allowlisted error code (`<= 64` chars) |
| `last_error_message` | `TEXT` | Yes | `NULL` | Sanitized human-readable summary (`<= 500` chars; never raw tracebacks/secrets) |
| `cancel_requested_at` | `TIMESTAMPTZ` | Yes | `NULL` | UTC timestamp when cancellation was requested or executed |
| `cancel_requested_by` | `UUID` | Yes | `NULL` | `FK → users(id) ON DELETE RESTRICT` (`NULL` for system/expiry/archive cancellations) |
| `cancel_reason` | `TEXT` | Yes | `NULL` | Sanitized cancellation reason (`<= 200` chars) |
| `started_at` | `TIMESTAMPTZ` | Yes | `NULL` | First claim UTC instant; `CHECK (started_at IS NULL OR started_at >= created_at)` |
| `completed_at` | `TIMESTAMPTZ` | Yes | `NULL` | Terminal UTC instant; `CHECK (completed_at IS NULL OR completed_at >= COALESCE(started_at, created_at))` |
| `created_at` | `TIMESTAMPTZ` | No | `now()` | UTC creation instant |
| `updated_at` | `TIMESTAMPTZ` | No | `now()` | UTC last-update instant (set explicitly by all SQL/ORM writers) |
| `version` | `INTEGER` | No | `1` | Optimistic concurrency token (`CHECK (version >= 1)`) |

#### Named Table-Level Constraints & Indexes on `jobs`
- **Unique Constraints:**
  - `uq_jobs_channel_id_id` — `UNIQUE (channel_id, id)` *(composite parent key for same-channel FKs)*
  - `uq_jobs_channel_id_idempotency_key` — `UNIQUE (channel_id, idempotency_key)`
- **Lease & Status Invariant (`ck_jobs_lease_status_consistency`):**
  - `(status IN ('running','cancel_requested') AND locked_by IS NOT NULL AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL AND execution_deadline_at IS NOT NULL AND lease_expires_at <= execution_deadline_at)` **OR**
  - `(status NOT IN ('running','cancel_requested') AND locked_by IS NULL AND lease_token IS NULL AND lease_expires_at IS NULL AND execution_deadline_at IS NULL)`
- **Active Execution & Deadline Invariants:**
  - `ck_jobs_active_requires_started_and_attempt` — `status NOT IN ('running','cancel_requested') OR (started_at IS NOT NULL AND attempt_count >= 1)`
  - `ck_jobs_execution_deadline_gte_started_at` — `execution_deadline_at IS NULL OR (started_at IS NOT NULL AND execution_deadline_at >= started_at)`
  - `ck_jobs_last_heartbeat_at_gte_created_at` — `last_heartbeat_at IS NULL OR last_heartbeat_at >= created_at`
- **Terminal Timestamp Invariant (`ck_jobs_terminal_completed_at`):**
  - `(status IN ('completed','failed','cancelled') AND completed_at IS NOT NULL AND completed_at >= COALESCE(started_at, created_at)) OR (status NOT IN ('completed','failed','cancelled') AND completed_at IS NULL)`
- **Cancellation Metadata Invariant (`ck_jobs_cancel_metadata_consistency`):**
  - `(cancel_requested_at IS NOT NULL OR (cancel_requested_by IS NULL AND cancel_reason IS NULL))` AND `(status <> 'cancel_requested' OR cancel_requested_at IS NOT NULL)` AND `(cancel_requested_at IS NULL OR cancel_requested_at >= created_at)`
- **Indexes:**
  - `ix_jobs_claimable` — partial index `(priority DESC, scheduled_for ASC, created_at ASC, id ASC) WHERE status IN ('queued','retry_scheduled')`
  - `ix_jobs_running_lease_expires` — partial index `(lease_expires_at ASC) WHERE status IN ('running','cancel_requested')`
  - `ix_jobs_channel_active` — partial index `(channel_id) WHERE status IN ('running','cancel_requested')`
  - `ix_jobs_channel_status_created` — `(channel_id, status, created_at DESC)`
  - `ix_jobs_status_type_created` — `(status, job_type, created_at DESC)`
  - `ix_jobs_retried_from_job_id` — partial index `(retried_from_job_id) WHERE retried_from_job_id IS NOT NULL`
  - `ix_jobs_terminal_completed_at` — partial index `(completed_at ASC) WHERE status IN ('completed','failed','cancelled')`

> **Payload Size Measurement Rule (Important — Application vs Database Limits):** `pg_column_size(jsonb)` reflects PostgreSQL's internal binary layout and TOAST compression, so it does **not** reliably enforce uncompressed request size. Furthermore, PostgreSQL's `jsonb::text` textual representation is **not byte-equivalent** to compact canonical JSON: PostgreSQL inserts single ASCII spaces after `:` and `,` (up to `1.5×` expansion on dense compact JSON arrays/objects), encodes UTF-8 multibyte characters as multi-byte octets, and expands scientific-notation numbers into full `numeric` decimal strings (e.g., `1e100` expands from 5 bytes to 101 bytes). ViralFlow therefore explicitly distinguishes two compatible boundaries:
> 1. **Application / Pydantic Submission Limit (`VF-039`, `VF-043`):** Validate exact UTF-8 byte length of compact canonical JSON (`json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")`) is `<= 16,384` bytes (`input_payload`), `<= 32,768` bytes (`result_payload`), `<= 8,192` bytes (`result_summary`), and `<= 4,096` bytes (`runtime_metadata`), paired with HTTP body size guards and bounded numeric magnitudes so extreme scientific-notation expansion cannot slip past API validation.
> 2. **PostgreSQL `CHECK` JSONB Text Ceiling (`VF-038`):** Enforce `octet_length(input_payload::text) <= 24576` (`24 KiB`), `octet_length(result_payload::text) <= 49152` (`48 KiB`), `octet_length(result_summary::text) <= 12288` (`12 KiB`), and `octet_length(runtime_metadata::text) <= 6144` (`6 KiB`) — providing deterministic `1.5×` whitespace headroom above the application compact UTF-8 limits while still hard-bounding uncompressed storage independently of TOAST compression.

---

### 2.2 Table: `job_attempts` *(Planned — `VF-038`)*

Immutable per-execution attempt history for a logical job.

| Column | PostgreSQL Type | Nullable | Default | Constraints / Semantics |
| --- | --- | --- | --- | --- |
| `id` | `UUID` | No | `gen_random_uuid()` | `PK` (`pk_job_attempts`) |
| `job_id` | `UUID` | No | — | Part of composite FK `(channel_id, job_id) → jobs(channel_id, id) ON DELETE RESTRICT` (`fk_job_attempts_channel_job`) |
| `channel_id` | `UUID` | No | — | Denormalized owner channel UUID enforcing DB-level cross-channel isolation |
| `attempt_number` | `INTEGER` | No | — | `CHECK (attempt_number >= 1)` |
| `worker_id` | `TEXT` | No | — | Executing worker process identity |
| `worker_name` | `TEXT` | No | — | Sanitized human-readable worker name surfaced in UI |
| `lease_token` | `UUID` | No | — | Exact fencing UUID bound to this attempt; never returned in API |
| `status` | `TEXT` | No | `'running'` | `CHECK (status IN ('running','succeeded','retryable_failed','permanent_failed','timed_out','cancelled','lease_expired'))` |
| `started_at` | `TIMESTAMPTZ` | No | `now()` | UTC attempt start instant |
| `finished_at` | `TIMESTAMPTZ` | Yes | `NULL` | `CHECK ((status = 'running' AND finished_at IS NULL AND duration_ms IS NULL) OR (status <> 'running' AND finished_at IS NOT NULL AND finished_at >= started_at))` |
| `duration_ms` | `INTEGER` | Yes | `NULL` | `CHECK (duration_ms IS NULL OR duration_ms >= 0)` |
| `error_code` | `TEXT` | Yes | `NULL` | Sanitized error classification (`<= 64` chars) |
| `error_message` | `TEXT` | Yes | `NULL` | Sanitized error detail (`<= 500` chars) |
| `retryable` | `BOOLEAN` | Yes | `NULL` | Whether failure was classified transient |
| `result_summary` | `JSONB` | Yes | `NULL` | Optional bounded summary (`jsonb_typeof(result_summary) = 'object' AND octet_length(result_summary::text) <= 12288`; `8,192` B app compact limit) |
| `created_at` | `TIMESTAMPTZ` | No | `now()` | UTC creation instant |

#### Named Constraints & Indexes on `job_attempts`
- `uq_job_attempts_job_id_attempt_number` — `UNIQUE (job_id, attempt_number)`
- `uq_job_attempts_job_id_lease_token` — `UNIQUE (job_id, lease_token)`
- `ux_job_attempts_one_running_per_job` — **partial unique index** `UNIQUE (job_id) WHERE status = 'running'` *(guarantees at most 1 active attempt per logical job at the database engine layer)*
- `ix_job_attempts_job_id_started_at` — `(job_id, started_at ASC)`

---

### 2.3 Table: `worker_heartbeats` *(Planned — `VF-038`)*

Lightweight worker liveness registry (~1–4 rows total).

| Column | PostgreSQL Type | Nullable | Default | Constraints / Semantics |
| --- | --- | --- | --- | --- |
| `worker_id` | `TEXT` | No | — | `PK` (`pk_worker_heartbeats`), `1..128` chars, no whitespace/control chars |
| `worker_name` | `TEXT` | No | — | Sanitized label (e.g. `viralflow-worker-local`, `1..80` chars) |
| `status` | `TEXT` | No | `'idle'` | `CHECK (status IN ('idle','busy','draining','offline'))`; `ck_worker_heartbeats_status_current_job`: `status NOT IN ('idle','offline') OR current_job_id IS NULL` *(deliberately allows `busy`/`draining` with `NULL` `current_job_id` so `ON DELETE SET NULL` never blocks terminal job retention)* |
| `current_job_id` | `UUID` | Yes | `NULL` | `FK → jobs(id) ON DELETE SET NULL` (`fk_worker_heartbeats_current_job_id_jobs`) |
| `concurrency_limit` | `SMALLINT` | No | `1` | `CHECK (concurrency_limit BETWEEN 1 AND 8)` |
| `supported_job_types` | `TEXT[]` | No | `'{}'::text[]` | Allowlisted job types registered by this worker (`cardinality(supported_job_types) <= 100`) |
| `runtime_metadata` | `JSONB` | No | `'{}'::jsonb` | Sanitized arch/Python version only (never IPs, paths, or secrets; `jsonb_typeof = 'object' AND octet_length(runtime_metadata::text) <= 6144`; `4,096` B app compact limit) |
| `started_at` | `TIMESTAMPTZ` | No | `now()` | Worker process startup UTC timestamp |
| `last_heartbeat_at` | `TIMESTAMPTZ` | No | `now()` | Most recent heartbeat UTC timestamp (`CHECK (last_heartbeat_at >= started_at)`) |
| `updated_at` | `TIMESTAMPTZ` | No | `now()` | UTC update timestamp |

- **Index:** `ix_worker_heartbeats_last_heartbeat` — `(last_heartbeat_at DESC)`.

---

### 2.4 Proposed Entity-Relationship Diagram

*Existing implemented entities (`users`, `channels`, `audit_logs`) vs planned Milestone 05 entities (`jobs`, `job_attempts`, `worker_heartbeats`).*

```mermaid
erDiagram
    users ||--o{ channels : "owns (implemented)"
    users |o--o{ jobs : "creates / cancels (planned)"
    channels ||--o{ jobs : "scopes RESTRICT (planned)"
    channels |o--o{ audit_logs : "audits (implemented)"
    jobs |o--o{ jobs : "retried_from_job_id same-channel FK (planned)"
    jobs ||--o{ job_attempts : "executes composite FK (planned)"
    jobs |o--o{ worker_heartbeats : "current_job_id SET NULL (planned)"

    users {
        uuid id PK "implemented"
        text email UK "implemented"
        boolean is_active "implemented"
    }

    channels {
        uuid id PK "implemented"
        uuid owner_id FK "implemented"
        text slug UK "implemented"
        text status "implemented"
        integer version "implemented"
    }

    audit_logs {
        uuid id PK "implemented"
        uuid actor_id FK "implemented"
        uuid channel_id FK "implemented"
        text action "implemented"
        text entity_type "implemented"
        uuid entity_id "implemented"
    }

    jobs {
        uuid id PK "PLANNED VF-038"
        uuid channel_id FK,UK "UK(channel_id, id)"
        uuid retried_from_job_id FK "composite same-channel FK"
        text job_type "allowlisted slug"
        text status "7-state enum"
        smallint priority "1..100"
        text idempotency_key UK "UK(channel_id, idempotency_key)"
        text request_fingerprint "sha256 hex"
        jsonb input_payload "<= 16 KiB"
        jsonb result_payload "<= 32 KiB"
        uuid lease_token "fencing UUID"
        timestamptz lease_expires_at "DB time"
        timestamptz execution_deadline_at "hard timeout"
        integer version "optimistic lock"
    }

    job_attempts {
        uuid id PK "PLANNED VF-038"
        uuid job_id FK,UK "composite FK"
        uuid channel_id FK "composite FK"
        integer attempt_number UK "UK(job_id, attempt_number)"
        uuid lease_token UK "UK(job_id, lease_token)"
        text status "partial UK: <=1 running per job"
        timestamptz started_at "UTC"
        timestamptz finished_at "UTC"
    }

    worker_heartbeats {
        text worker_id PK "PLANNED VF-038"
        text worker_name "sanitized"
        text status "idle|busy|draining|offline"
        uuid current_job_id FK "SET NULL"
        text_array supported_job_types "allowlist"
        timestamptz last_heartbeat_at "UTC"
    }
```

### 2.5 Additive Migration Strategy (`VF-038` — Implemented Locally as Revision `9f4a2c8e6b1d`)
- Single pure additive Alembic revision **`9f4a2c8e6b1d`** (`add_background_job_queue_tables`) chained to verified head **`7e3c9b4d1a2f`** (`c6706b1eb6ae` → `41b22b63caf2` → `7e3c9b4d1a2f` → `9f4a2c8e6b1d`). Never edits any prior migration.
- Uses explicit constraint names everywhere (consistent with `backend/app/db/base.py` convention).
- Fail-closed `downgrade()` verifies `READ COMMITTED` isolation (`ERRCODE = '25001'`), enforces a bounded `5s` transaction-local `lock_timeout` ceiling without loosening a stricter caller timeout, acquires `ACCESS EXCLUSIVE` locks in deterministic parent-to-child order (`jobs, job_attempts, worker_heartbeats`) inside the same Alembic transaction as the `DROP` statements (closing concurrent-write TOCTOU races), and aborts (`ERRCODE = '22023'`) without losing data if any of the three tables contains rows.
- Offline tests and SQL compilation verified locally; disposable **PostgreSQL 17 CI** (`upgrade`, populated legacy upgrade, runtime constraint/concurrent index checks, downgrade guard, clean `downgrade`, empty re-upgrade, `alembic check` zero drift) executes via GitHub Actions on push. Applying `9f4a2c8e6b1d` to Neon dev remains a **separate, explicitly owner-authorized step** strictly after `VF-038` CI passes.

---

## 3. Seven-State Job Lifecycle & State Machine (`VF-040`)

### 3.1 State Definitions & Invariants
| State | Terminal | Meaning | Lease Fields | `completed_at` | Responsible Actor(s) |
| --- | --- | --- | --- | --- | --- |
| `queued` | No | Waiting for claim (immediate or future `scheduled_for > now`) | All `NULL` | `NULL` | Enqueue API/service |
| `running` | No | Actively leased by a worker with one `running` `job_attempts` row | All non-`NULL` | `NULL` | Worker (`claim_next_job`) |
| `retry_scheduled` | No | Prior attempt failed transiently or lease expired (`attempt_count < max_attempts`); waiting for backoff `scheduled_for` | All `NULL` | `NULL` | Worker or Recovery sweep |
| `cancel_requested` | No | Admin or channel archival requested cancellation while job was `running`; awaiting cooperative worker abort or lease expiry | All non-`NULL` | `NULL` | Admin API / `archive_channel` |
| `completed` | **Yes** | An attempt succeeded with validated `result_payload` | All `NULL` | Non-`NULL` | Worker (`complete_job`) |
| `failed` | **Yes** | Permanent error, disallowed job type in prod, timeout/error exhausting `max_attempts`, or lease expiry exhausting `max_attempts` | All `NULL` | Non-`NULL` | Worker or Recovery sweep |
| `cancelled` | **Yes** | Cancelled from `queued`/`retry_scheduled`, cooperatively aborted from `cancel_requested`, expired (`expires_at <= db_now`), or auto-cancelled on channel archival | All `NULL` | Non-`NULL` | Admin API / Worker / Recovery / Expiry / `archive_channel` |

### 3.2 Complete State Transition Matrix
| From State | To State | Trigger & Guard | Authority |
| --- | --- | --- | --- |
| *(new)* | `queued` | Enqueue on non-archived channel, within capacity & idempotency checks | Backend / Admin |
| `queued` | `running` | Atomic `SKIP LOCKED` claim (`scheduled_for <= db_now`, unexpired, `channel.status='active'`, per-channel active cap ok) | Worker |
| `queued` | `cancelled` | Admin `/cancel`, `archive_channel`, or `expire_overdue_jobs` (`expires_at <= db_now`) | Admin / Maintenance |
| `running` | `completed` | Valid 5-point lease + `execution_deadline_at > db_now` + validated result | Worker |
| `running` | `retry_scheduled` | Retryable error / timeout (worker fenced) OR expired lease (recovery sweep) when `attempt_count < max_attempts` | Worker / Recovery |
| `running` | `failed` | Permanent error OR retryable/timeout/expired lease when `attempt_count == max_attempts` | Worker / Recovery |
| `running` | `cancel_requested` | Admin `/cancel` (version match) or `archive_channel` | Admin / Backend |
| `cancel_requested` | `cancelled` | Worker cooperative abort (fenced) OR stale-lease recovery after `lease_expires_at <= db_now` | Worker / Recovery |
| `cancel_requested` | `completed` | Worker finished and committed before noticing cancel while 5-point lease & deadline still valid | Worker |
| `cancel_requested` | `failed` | Worker hit permanent failure before noticing cancel (fenced) | Worker |
| `retry_scheduled` | `running` | Atomic `SKIP LOCKED` claim once backoff `scheduled_for <= db_now` | Worker |
| `retry_scheduled` | `cancelled` | Admin `/cancel`, `archive_channel`, or `expire_overdue_jobs` | Admin / Maintenance |
| `completed` / `failed` / `cancelled` | *(any)* | **INVALID (`409 invalid_job_state`)** — terminal rows are immutable | All |

### 3.3 Mermaid Lifecycle State Diagram

```mermaid
stateDiagram-v2
    [*] --> queued: Enqueue (immediate or future scheduled_for)
    queued --> running: Atomic SKIP LOCKED claim (lease_token + attempt)
    queued --> cancelled: Admin cancel / archive_channel / expires_at passed
    running --> completed: Fenced completion (valid lease & deadline)
    running --> retry_scheduled: Retryable error / timeout / expired lease (attempts remain)
    running --> failed: Permanent error OR max_attempts exhausted
    running --> cancel_requested: Admin cancel OR archive_channel while running
    cancel_requested --> cancelled: Cooperative worker abort OR stale-lease recovery
    cancel_requested --> completed: Handler finished before noticing cancel (fenced)
    retry_scheduled --> running: Next atomic claim after backoff scheduled_for
    retry_scheduled --> cancelled: Admin cancel / archive_channel / expires_at passed
    completed --> [*]
    failed --> [*]
    cancelled --> [*]
```

### 3.4 Logical Jobs vs Attempts, Channel States & Hard Deadlines
- **Automatic Retry vs Manual Retry:**
  - *Automatic retry:* Reuses the **same logical `jobs` row** (`running → retry_scheduled → running`), incrementing `attempt_count` (`<= max_attempts`) and creating a new `job_attempts` row (`attempt_number = 2, 3, ...`) with capped exponential backoff + jitter (`min(900s, base_30s * 2^(attempt-1)) * uniform(0.8, 1.2)`).
  - *Manual retry (`POST /api/v1/jobs/{job_id}/retry`):* Permitted only on terminal `failed` or `cancelled` jobs; creates a **new logical `jobs` row** (`status='queued'`, `attempt_count=0`, `retried_from_job_id=original.id`) so the original terminal job and its attempts remain immutable.
- **Hard Execution Deadline (`execution_deadline_at`):** Set at claim to `claim_db_now + timeout_seconds`. Once `clock_timestamp() >= execution_deadline_at`, lease renewals are **rejected** even if the worker heartbeat thread is alive, preventing hanging handlers from holding leases indefinitely. The executor finalizes the attempt as `timed_out` (transitioning to `retry_scheduled` or `failed`), or if the process is stuck, the recovery sweep reclaims it once `lease_expires_at <= clock_timestamp()`.
- **Channel Lifecycle Interactions:**
  - `draft` / `paused`: New jobs (if explicitly permitted, e.g. dev mock tests) stay `queued` and are **skipped** by `claim_next_job` (`c.status = 'active'`) without being destroyed; resuming or activating the channel makes them immediately claimable unless expired.
  - `archived`: New enqueue and manual retry return `409 channel_archived`. Calling `archive_channel` atomically cancels all `queued`/`retry_scheduled` jobs (`cancel_reason='channel_archived'`) and transitions `running` jobs to `cancel_requested` in the same transaction.
  - `reactivated`: Returns channel to `paused` (Milestone 04 invariant), so no jobs claim until the administrator explicitly resumes the channel to `active`.

---

## 4. Queue Claiming, Concurrency & Authoritative Time Semantics (`VF-039`, `VF-040`)

### 4.1 Critical PostgreSQL Time Semantics (`clock_timestamp()` vs `now()`)
In PostgreSQL, `now()` returns the **start timestamp of the current transaction** (`transaction_timestamp()`), NOT the current wall-clock time after waiting for a lock. If a worker's transaction starts at `t = 89s`, blocks `5s` waiting for a row lock, and acquires it at `t = 94s` after `lease_expires_at = 90s`, comparing against `now()` would erroneously treat the expired lease as valid!

**Mandatory Rule for All Worker-Authorized Writes:**
1. Acquire the target `jobs` row lock first (`SELECT ... FROM jobs WHERE id = :job_id FOR UPDATE`) and lock the active `job_attempts` row (`SELECT ... FROM job_attempts WHERE id = :attempt_id AND job_id = :job_id FOR UPDATE`).
2. **After acquiring the locks**, read authoritative post-lock PostgreSQL wall-clock time via **`SELECT clock_timestamp()`** (`db_now`).
3. Enforce all **5 Worker Ownership Validation Checks + Hard Execution Deadline** against `db_now`:
   1. `job.id == :job_id`
   2. `job.lease_token == :lease_token`
   3. `attempt.id == :attempt_id` AND `attempt.status == 'running'` AND `attempt.lease_token == :lease_token`
   4. `job.status IN ('running', 'cancel_requested')`
   5. **`job.lease_expires_at > db_now`** *(rejects expired workers even BEFORE stale recovery runs!)*
   6. **Hard deadline check:** For `renew_job_lease` and `complete_job`, verify **`job.execution_deadline_at > db_now`** (on timeout finalization `fail_job(..., timed_out=True)`, allow transitioning to `timed_out` only while `job.lease_expires_at > db_now` and `lease_token` matches, or let recovery sweep reclaim once `lease_expires_at <= db_now`).
4. Apply `jobs` and `job_attempts` updates atomically using `db_now` and commit immediately. If any ownership check fails, roll back and raise `JobLeaseLostError` without mutating any row.

### 4.2 Separation of State-Transition Authorities
| Authority | Allowed Operations | Required Guard |
| --- | --- | --- |
| **Worker Authority** | `renew_job_lease`, progress update, `complete_job`, `fail_job`, `finalize_cancelled_job` | Strict 5-point ownership validation + post-lock `clock_timestamp()` unexpired lease & deadline check |
| **Recovery / Maintenance Authority** | `recover_stale_leases`, `expire_overdue_jobs`, `purge_expired_terminal_jobs` | Independent of expired worker token; uses `FOR UPDATE SKIP LOCKED` + post-lock `clock_timestamp()` (`lease_expires_at <= db_now` or `expires_at <= db_now`) |
| **Administrator Authority** | `enqueue`, `cancel_job`, `retry_job`, `archive_channel` | Active MFA session + CSRF + Origin + `channels.owner_id == current_user.id` + optimistic `version` check under `FOR UPDATE` |

### 4.3 Consistent Lock Acquisition Order & Deadlock Prevention
All transactions acquire locks in a **strict deterministic order** to prevent deadlocks:
1. `pg_advisory_xact_lock(GLOBAL_QUEUE_LOCK_KEY)` *(only during enqueue global capacity check)*
2. `channels` row (`FOR UPDATE`, ordered by `id ASC` if multiple)
3. `jobs` row(s) (`FOR UPDATE` or `FOR UPDATE OF j SKIP LOCKED`, ordered by `id ASC` in batch ops)
4. `job_attempts` row (`FOR UPDATE`)
5. Append to `audit_logs` (insert only)

*Note on `archive_channel` vs `claim_next_job`:* `archive_channel` locks `channels` (`FOR UPDATE`) then locks/cancels the channel's `jobs` (`FOR UPDATE`, order `channels → jobs`). `claim_next_job` uses `FOR UPDATE OF j SKIP LOCKED` (locking **only** `jobs`, never `channels`, preserving least-privilege read-only `channels` access for the worker) and re-checks `channels.status = 'active'` under the `jobs` lock; if `archive_channel` commits concurrently, it either cancels `queued` jobs before claim or transitions a newly claimed `running` job to `cancel_requested`. Any residual PostgreSQL serialization/deadlock error (`SQLSTATE 40P01`) is bounded-retried at most `2` times on short transactions.

### 4.4 Conceptual Transaction Sequences & Operational Defaults
- **Configurable Initial Defaults:** Lease duration `90s`, heartbeat interval `25s`, recovery sweep interval `~60s`, recovery batch size `20`, expiry sweep batch size `50`, default heavy-job concurrency `1`, `READ COMMITTED` transaction isolation.
- **Transactional Boundaries:**
  - *Enqueue:* Lock global advisory key → lock `channels` → check status != `archived` → check idempotency (`request_fingerprint`) → check per-channel (`25`) & global (`200`) queued caps → insert `jobs` + `audit_logs` → commit.
  - *Claim:* Single short Tx (`SELECT ... FOR UPDATE OF j SKIP LOCKED LIMIT 1` joining `channels.status = 'active'` + per-channel active cap check + priority aging order) → capture `db_now = clock_timestamp()` → update `jobs` (`running`, `attempt_count += 1`, new `lease_token`, `lease_expires_at = LEAST(db_now + 90s, db_now + timeout_seconds)`, `execution_deadline_at = db_now + timeout_seconds`) + insert `job_attempts` (`running`) → commit immediately.
  - *Lease Renewal:* Lock `jobs` + `job_attempts` → capture `db_now = clock_timestamp()` → 5-point + deadline check → set `lease_expires_at = LEAST(db_now + 90s, execution_deadline_at)`, `last_heartbeat_at = db_now`, optional `progress_percent`/`progress_message` → return current `jobs.status` (`running` or `cancel_requested`) → commit.

### 4.5 Mermaid Concurrency & Failure Sequence Diagrams

#### Sequence 1 — Successful Job Execution
```mermaid
sequenceDiagram
    participant W as AI Worker
    participant DB as PostgreSQL 17
    W->>DB: BEGIN; SELECT ... FROM jobs j JOIN channels c ... FOR UPDATE OF j SKIP LOCKED LIMIT 1
    DB-->>W: Claimed job + lease_token T1 + attempt A1 (COMMIT)
    Note over W: Handler runs outside DB transaction
    W->>DB: BEGIN; Lock job+A1; verify 5-point + clock_timestamp() < deadline; renew lease; COMMIT
    DB-->>W: status = running
    W->>DB: BEGIN; Lock job+A1; verify 5-point + deadline; UPDATE jobs(completed) + job_attempts(succeeded); COMMIT
    DB-->>W: Committed (atomic)
```

#### Sequence 2 — Retryable Failure & Exponential Backoff
```mermaid
sequenceDiagram
    participant W as AI Worker
    participant DB as PostgreSQL 17
    W->>DB: Claim job (attempt_count=1, max_attempts=3, lease_token=T1) -> COMMIT
    Note over W: Handler raises retryable error
    W->>DB: BEGIN; Lock job+A1; verify 5-point + clock_timestamp(); UPDATE A1(retryable_failed); UPDATE job(retry_scheduled, scheduled_for=db_now+backoff+jitter, clear lease); COMMIT
    Note over DB: Job stays retry_scheduled until backoff elapses
    W->>DB: Claim job again (attempt_count=2, new lease_token=T2, attempt A2) -> COMMIT
    W->>DB: Fenced complete_job(T2, A2) -> job=completed, A2=succeeded -> COMMIT
```

#### Sequence 3 — Worker Crash & Stale Lease Recovery
```mermaid
sequenceDiagram
    participant W1 as Worker 1 (Crashes)
    participant DB as PostgreSQL 17
    participant R as Recovery Sweep (Worker 2)
    W1->>DB: Claim job (T1, A1, lease_expires_at = t+90s) -> COMMIT
    Note over W1: Process crashes / OOM killed
    Note over DB: Time passes -> clock_timestamp() > t+90s
    R->>DB: BEGIN; SELECT ... WHERE status IN (running, cancel_requested) AND lease_expires_at <= clock_timestamp() FOR UPDATE SKIP LOCKED LIMIT 20
    R->>DB: UPDATE A1(lease_expired); UPDATE job(retry_scheduled or failed, clear lease) + INSERT audit_logs(job.lease_recovered); COMMIT
```

#### Sequence 4 — Expired Worker Attempting Late Write (Before OR After Recovery)
```mermaid
sequenceDiagram
    participant W1 as Slow Worker 1 (Old Token T1)
    participant DB as PostgreSQL 17
    participant W2 as Worker 2 (New Token T2)
    Note over DB: lease_expires_at(T1) <= clock_timestamp()
    W1->>DB: BEGIN; Lock job; check lease_expires_at > clock_timestamp() AND lease_token == T1
    DB-->>W1: Guard fails (expired before sweep OR token replaced by T2) -> ROLLBACK
    Note over W1: Raises JobLeaseLostError; discards stale result; cleans temp dir
    W2->>DB: Reclaims job with T2, A2 and completes safely -> COMMIT
```

#### Sequence 5 — Concurrent Manual Retry Requests
```mermaid
sequenceDiagram
    participant C1 as Client Tab 1
    participant C2 as Client Tab 2
    participant DB as PostgreSQL 17
    C1->>DB: BEGIN; SELECT original_job FOR UPDATE (acquires lock)
    C2->>DB: BEGIN; SELECT original_job FOR UPDATE (waits on lock)
    C1->>DB: Check idempotency_key + no active retry child; INSERT child_job(retried_from_job_id=orig); COMMIT
    DB-->>C1: 201 Created (child_job)
    Note over C2: Acquires lock after C1 commits
    alt Same idempotency_key + same request_fingerprint
        DB-->>C2: 200 OK (idempotent_replay=true, returns same child_job)
    else Different idempotency_key while child_job is non-terminal
        DB-->>C2: 409 active_retry_already_exists (references child_job)
    end
```

---

## 5. Idempotency & Duplicate Prevention (`VF-039`, `VF-040`, `VF-043`)

- **Scope & Key Rules:** `idempotency_key` (`1..128` printable non-whitespace ASCII chars) is scoped strictly per `(channel_id, idempotency_key)`. Different channels maintain independent key namespaces.
- **Validation Before Fingerprinting:** Requests are schema-validated and canonicalized **before** computing `request_fingerprint` so malformed payloads always fail fast with `422`.
- **Deterministic Request Fingerprint (`SHA-256` hex):** Computed over compact sorted-key UTF-8 JSON of:
  `{"channel_id", "job_type", "input_payload", "retried_from_job_id", "priority", "max_attempts", "timeout_seconds"}`.
  *(Note: transient display headers or CSRF tokens are excluded; `scheduled_for`/`expires_at` are included as normalized UTC ISO strings if explicitly provided.)*
- **Exact Duplicate Semantics:**
  1. **Same `(channel_id, idempotency_key)` + same `request_fingerprint`:** Idempotent replay — returns existing job (`200 OK`, `idempotent_replay: true`), creates **zero** new jobs, writes **zero** duplicate audits, and does **not** consume queue or daily generation quota twice.
  2. **Same `(channel_id, idempotency_key)` + different `request_fingerprint`:** Rejects with `409 job_idempotency_conflict`.
  3. **Concurrent identical inserts:** Handled via PostgreSQL `uq_jobs_channel_id_idempotency_key` (`INSERT ... ON CONFLICT DO NOTHING` / `SAVEPOINT` catching `SQLSTATE 23505`, then re-selecting the winning row and comparing `request_fingerprint`).
- **Concurrent Manual Retries with Different Keys:** Locking the original terminal job (`SELECT ... FROM jobs WHERE id = :orig_id FOR UPDATE`) serializes concurrent retry calls. If a **non-terminal** child job (`status IN ('queued','running','retry_scheduled','cancel_requested')`) already exists for `retried_from_job_id` under a different key, return `409 active_retry_already_exists` instead of spawning parallel duplicate child jobs. Once that retry child reaches terminal `failed`/`cancelled`, an administrator may intentionally trigger another retry (on the latest failed job or with a new key).
- **Retention & External Side-Effect Boundary:** Keys persist for the 30-day terminal job retention window (or longer while referenced by an active retry chain); once an eligible terminal job is purged via opt-in cleanup, its key expires and may be reused. **Crucial boundary:** Queue idempotency prevents duplicate *internal job rows*, NOT duplicate *external API side effects* under at-least-once execution; Milestones 06–13 must enforce domain-level external request keys and `uncertain` receipt reconciliation (`publications`, `publication_attempts`, `api_usage`) without ever promising exactly-once external publication.

---

## 6. Queue Fairness, Capacity Limits & Daily Quotas (`VF-039`, `VF-040`)

### Approved Initial Capacity Limits (Configurable)
| Limit | Default | Counted Statuses | Enforcement Lock |
| --- | --- | --- | --- |
| **Per-channel queued cap** | `25` | `queued`, `retry_scheduled` | `SELECT ... FROM channels WHERE id = :cid FOR UPDATE` |
| **Global queued cap** | `200` | `queued`, `retry_scheduled` | `pg_advisory_xact_lock(GLOBAL_QUEUE_LOCK_KEY)` |
| **Per-channel active cap** | `1` | `running`, `cancel_requested` | Checked inside `claim_next_job` (`NOT EXISTS` / count `< cap`) |
| **Priority aging** | `+1` per `5 min` waited | Applied to `queued`, `retry_scheduled` (`scheduled_for <= db_now`) | Computed in `claim_next_job` `ORDER BY` |

### Exact Counting & Edge-Case Rules
- **`retry_scheduled` counts toward queued capacity** so retrying jobs cannot grow unboundedly, **HOWEVER** automatic retries (`running → retry_scheduled`) and stale-lease recovery (`running → retry_scheduled`) are **never rejected** by enqueue caps (those rows are already accepted jobs transitioning internally; only *new* enqueue and manual retry submissions check caps!).
- **`cancel_requested` counts toward active capacity** until the worker actually stops or its lease expires, because the worker is still occupying CPU/RAM until abort completes.
- **Future `scheduled_for > db_now` jobs** count toward queued capacity at enqueue time (preventing future-dated queue flooding) and become claimable once `scheduled_for <= db_now`.
- **Idempotent duplicate replays** bypass capacity rejection because no new row is added.
- **Multi-Channel Fairness & Starvation Prevention:** `claim_next_job` orders eligible jobs by:
  1. `LEAST(100, j.priority + FLOOR(GREATEST(0, EXTRACT(EPOCH FROM (clock_timestamp() - j.scheduled_for))) / 300)) DESC` *(effective priority with +1 aging every 5 minutes waited — guarantees even priority `1` reaches `100` in bounded time and cannot be starved forever by priority `100` jobs!)*
  2. `j.scheduled_for ASC, j.created_at ASC, j.id ASC`
  paired with the per-channel active cap (`< 1` active job per channel) so a busy channel cannot monopolize worker slots when concurrency is expanded later.
- **Separation from `channel_settings.daily_generation_limit`:** Queue capacity (`25`/`200`) bounds database and memory backlog across all job types; `channel_settings.daily_generation_limit` (Milestone 04, evaluated per channel local day in `channel_settings.timezone`) bounds **billable/heavy AI content generation output**. `enqueue_job` exposes an extensible pre-enqueue quota hook for future generation job types (Milestones 06–09), while Milestone 05 `mock_*` jobs are explicitly tagged `is_simulated = true` and **never** increment or pollute real generation/publishing quotas.

---

## 7. Retention & Cleanup Policy (`VF-040`, `VF-046`)

- **No Automatic Destructive Cleanup Enabled Now:** All cleanup operations are explicit, bounded, opt-in maintenance functions (never scheduled automatically during Milestone 05).
- **Default Retention Windows:**
  - Terminal jobs (`completed`, `failed`, `cancelled`): **`30` days** after `completed_at`.
  - Stale / offline `worker_heartbeats`: **`7` days** after `last_heartbeat_at` when `current_job_id IS NULL`.
  - **`audit_logs`:** Retained **permanently** (never deleted by job cleanup; `audit_logs.entity_id` is a non-FK UUID so deleting expired jobs preserves audit traceability).
- **Safe Leaf-First Retry-Chain Cleanup Order (Respecting `ON DELETE RESTRICT`):**
  1. Select bounded batch (`LIMIT 100`) of terminal jobs where `completed_at < clock_timestamp() - interval '30 days'` AND **`NOT EXISTS (SELECT 1 FROM jobs child WHERE child.retried_from_job_id = j.id)`** (leaf nodes only!). Because an active or `<30-day` child references its parent via `retried_from_job_id`, **active/recent retry chains are automatically preserved intact**!
  2. Lock selected leaf rows (`FOR UPDATE SKIP LOCKED`) so cleanup **never races destructively with a concurrent `POST /jobs/{id}/retry`** (if a concurrent retry locks the job first, cleanup skips it; if cleanup locks it first, retry waits and then sees `404 job_not_found`).
  3. Delete `job_attempts` rows for those locked leaf IDs first (`DELETE FROM job_attempts WHERE job_id = ANY(:leaf_ids)`).
  4. Delete the locked leaf `jobs` rows (`DELETE FROM jobs WHERE id = ANY(:leaf_ids)`).
  5. Repeating bounded passes naturally cleans fully expired multi-hop retry chains leaf-to-root with zero `ON DELETE RESTRICT` violations.

---

## 8. Frontend Architecture Contract (`VF-044`, `VF-045`)

Planned frontend integration (no React/TypeScript files implemented in `VF-037`):

- **Routes & Lazy Loading:** Add `ROUTES.JOBS = "/jobs"` and `ROUTES.JOB_DETAIL = "/jobs/:jobId"` in `frontend/src/app/routes.ts` under the `workspace` group, code-split via `React.lazy` in `AppRouter.tsx` so initial `/login` and `/overview` bundles remain compact.
- **Navigation Layout:**
  - *DesktopSidebar:* Workspace group shows `Overview`, `Channels`, `Jobs`; Account group shows `Sessions`, `Settings`.
  - *MobileBottomNavigation (Owner-Approved):* Exactly **4** primary bottom tabs (`>= 44px` touch targets) — **Overview**, **Channels**, **Jobs**, and **More** — with **Sessions** and **Settings** accessible inside the **More** sheet (preserving keyboard Escape & focus restoration).
- **Global Channel Selector & Overview Integration:**
  - Selecting a channel in the header `ChannelSelector` scopes `/jobs` and `/jobs/summary` to that `channel_id`; selecting `All Channels` shows workspace-wide queue status.
  - `OverviewPage` adds a compact, truthful **Background Queue & Worker Status** card linking to `/jobs` (zero fabricated metrics).
- **Views & Controls:**
  - `JobsDashboardPage`: Worker availability strip (`online`/`busy`/`idle`/`offline` + explicit browser-local last heartbeat), status summary cards, status/channel/job_type/date filters, accessible `role="progressbar"` on running jobs, confirmed Cancel & Retry dialogs (`ConfirmDialog`, handling `409 version_conflict` by refreshing), explicit Refresh button, and a clearly labeled dev-only `MockJobDialog` rendered **only** when `summary.mock_jobs_enabled === true`.
  - `JobDetailPage`: Full job metadata, sanitized input/result/error viewer, ordered `attempts[]` timeline (browser-local + UTC timestamps), retry lineage link (`retried_from_job_id` / `latest_retry_job_id`), and cancel/retry actions.
  - Full Dark & Light ViralFlow UI Design V1 parity, responsive `312px`–`1440px`, loading skeletons, empty (`0 jobs`), offline, and `503` retry states.
- **Neon-Safe Polling & Cache Rules:**
  - Poll `/api/v1/jobs` and `/api/v1/jobs/summary` every **`15` seconds** with `X-ViralFlow-Background-Poll: 1` **ONLY when `active_jobs_count > 0` AND `!document.hidden` AND `navigator.onLine`**.
  - **Stop automatic polling immediately** when `active_jobs_count === 0` (zero indefinite idle DB queries!).
  - **How newly queued jobs become visible after idle polling stops:**
    1. *Mutation invalidation:* Submitting a mock job, cancelling, or retrying immediately invalidates `JOBS_QUERY_KEYS`, fetching the new active job and automatically restarting `15s` active polling.
    2. *Intentional refresh & route navigation:* Clicking **Refresh** or navigating to `/jobs` / switching channels in `ChannelSelector` triggers a fresh query (`staleTime: 0`).
    3. *Visibility restoration:* Returning to a previously hidden `/jobs` tab performs a single one-shot non-extending `refetch` (restarting `15s` polling only if active jobs are found).
  - **PWA & Storage Security:** Never cache `/api/v1/jobs*` in `public/sw.js`; store zero job/worker data in `localStorage`/`sessionStorage`; clear `JOBS_QUERY_KEYS` automatically on logout or `401` expiry.

---

## 9. Testing & Verification Architecture Matrix (`VF-038`–`VF-046`)

| Requirement / Failure Scenario | Verification Method | Target Issue |
| --- | --- | --- |
| Table schemas, constraints, partial indexes, payload `octet_length`, composite retry FK, self-ref check, `ux_job_attempts_one_running_per_job` | Offline SQLAlchemy DDL tests + real PostgreSQL 17 CI (`verify_ci_migrations.py`) | `VF-038` (`#43`) |
| Migration upgrade from `7e3c9b4d1a2f`, downgrade guard, clean downgrade, empty re-upgrade, `alembic check` zero drift | Disposable PostgreSQL 17 GitHub Actions CI | `VF-038` (`#43`) |
| Two-worker exclusive `FOR UPDATE SKIP LOCKED` claiming | Real multi-connection PostgreSQL 17 CI (`verify_ci_job_queue_concurrency.py`) | `VF-039` (`#44`), `VF-046` (`#51`) |
| Concurrent duplicate submission (same key + same payload = replay; same key + different payload = `409`) | Offline unit tests + real PostgreSQL 17 CI | `VF-039` (`#44`), `VF-043` (`#48`), `VF-046` (`#51`) |
| Concurrent manual retries (same key & different keys) creating at most 1 active child | Real multi-connection PostgreSQL 17 CI | `VF-040` (`#45`), `VF-043` (`#48`), `VF-046` (`#51`) |
| Lease expiration before recovery sweep + lease expiration while waiting on a DB lock (`clock_timestamp()` check) | Real multi-connection PostgreSQL 17 CI (explicit lock-hold barrier) | `VF-040` (`#45`), `VF-046` (`#51`) |
| Stale worker late renewal/progress/completion rejected after Worker B reclaims | Real multi-connection PostgreSQL 17 CI | `VF-040` (`#45`), `VF-042` (`#47`), `VF-046` (`#51`) |
| Active attempt uniqueness (`ux_job_attempts_one_running_per_job`) under concurrent inserts | Real PostgreSQL 17 CI | `VF-038` (`#43`), `VF-046` (`#51`) |
| Hard timeout (`execution_deadline_at`) enforced despite active heartbeat thread | Offline executor tests + real PostgreSQL 17 CI | `VF-040` (`#45`), `VF-042` (`#47`), `VF-045` (`#50`), `VF-046` (`#51`) |
| Channel archive vs `claim_next_job` race | Real multi-connection PostgreSQL 17 CI | `VF-040` (`#45`), `VF-046` (`#51`) |
| Cancellation (`cancel_requested`) vs successful completion race | Real multi-connection PostgreSQL 17 CI | `VF-040` (`#45`), `VF-046` (`#51`) |
| Per-channel (`25`) & global (`200`) queue capacity enforcement under concurrency | Real multi-connection PostgreSQL 17 CI | `VF-039` (`#44`), `VF-046` (`#51`) |
| Priority aging & multi-channel starvation prevention | Offline queue tests + real PostgreSQL 17 CI | `VF-039` (`#44`), `VF-046` (`#51`) |
| Cross-channel isolation (`404` on foreign job/channel; composite FK rejection) | Offline API tests + real PostgreSQL 17 CI | `VF-038` (`#43`), `VF-043` (`#48`), `VF-046` (`#51`) |
| Opt-in 30-day leaf-first retry-chain retention cleanup + concurrent retry safety + `audit_logs` preservation | Offline service tests + real PostgreSQL 17 CI | `VF-040` (`#45`), `VF-046` (`#51`) |
| Worker graceful shutdown (`SIGINT`/`SIGTERM`), crash restart orphan temp cleanup, dev `--idle-exit-seconds` & `--once` | Offline `ai-worker` tests | `VF-041` (`#46`), `VF-042` (`#47`), `VF-045` (`#50`) |
| Production mock rejection at API + worker levels (including previously queued `mock_*` jobs) | Offline API/worker tests + real PostgreSQL 17 CI | `VF-041` (`#46`), `VF-043` (`#48`), `VF-045` (`#50`), `VF-046` (`#51`) |
| Database connection budget (`3` API + `2` worker = `5` max) & zero FastAPI/auth imports in `ai-worker` | Automated config/import tests | `VF-041` (`#46`), `VF-046` (`#51`) |
| Linux AMD64 & ARM64 (`ubuntu-24.04-arm`, Python 3.13) compatibility for both `backend` and `ai-worker` | GitHub Actions CI | `VF-046` (`#51`) |
| Frontend `/jobs` active-only `15s` polling, idle stop, hidden/offline pause, non-extending `X-ViralFlow-Background-Poll: 1`, 4-tab mobile nav, zero SW/storage leakage | Vitest + Testing Library + headless Chromium multi-viewport audit | `VF-044` (`#49`), `VF-045` (`#50`), `VF-046` (`#51`) |

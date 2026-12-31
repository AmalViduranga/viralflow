# ViralFlow Database Design

> **Status:** Approved database specification (**`14` implemented, PostgreSQL 17 CI-verified, and Neon-dev-applied application tables + `alembic_version`**, with **`10` remaining domain tables planned** for Milestones 06–14):
> - `4` core tables in `VF-008`/`VF-008.1` via revision `c6706b1eb6ae` (`users`, `channels`, `channel_settings`, `social_accounts`),
> - `6` authentication & audit tables + `ux_users_single_admin` in `VF-010`–`VF-016` via revision `41b22b63caf2` (`auth_sessions`, `auth_challenges`, `auth_totp_credentials`, `auth_recovery_codes`, `auth_rate_limits`, `audit_logs`),
> - Milestone 04 multi-channel schema extensions (`channels`, `channel_settings`, `social_accounts` columns/constraints/safe non-publishing defaults) plus normalized `channel_schedule_slots` in `VF-028` via revision `7e3c9b4d1a2f` (merged into `dev` via PR #40 and `main` via PR #41; applied with zero drift to Neon dev),
> - Milestone 05 additive background job queue tables (`jobs`, `job_attempts`, `worker_heartbeats`) in `VF-038` via revision `9f4a2c8e6b1d` (PostgreSQL 17 & Linux ARM64 CI-verified and applied with zero drift to Neon dev in `VF-038B`; implemented on `feature/job-queue-ai-worker`, pending PR review).
>
> Real OAuth integrations, the remaining `10` domain tables (`trends`, `content_ideas`, `scripts`, `videos`, `media_assets`, `schedules`, `publications`, `publication_attempts`, `analytics_snapshots`, `api_usage`), real AI/TTS/FFmpeg handlers, autonomous scheduling/publishing, analytics ingestion, and AWS EC2/Caddy production deployment remain planned for Milestones 06–15. See [Authentication Architecture](authentication-design.md), [Channel Management Architecture](channel-management-design.md), [Background Job Queue Architecture](background-job-queue-design.md), [AI Worker Architecture](ai-worker-design.md), [Database ER Diagrams](database-erd.md), and [ADR-0001](../decisions/0001-database-architecture.md)–[ADR-0004](../decisions/0004-background-job-queue-and-worker-architecture.md).

## 1. Current Repository Baseline vs. Planned Schema

| Capability | Current Status |
| --- | --- |
| FastAPI backend, settings validation, UTC logging, `/health`, `/ready` | Implemented (`backend/`) |
| Synchronous SQLAlchemy 2.x + Psycopg 3 engine/session manager (`NullPool` for Alembic) | Implemented (`backend/app/db/`) |
| Shared `Base(DeclarativeBase)` with PostgreSQL constraint naming convention | Implemented (`backend/app/db/base.py`) |
| Alembic migration framework (`alembic==1.20.1`) & initial revision `c6706b1eb6ae` (`users`, `channels`, `channel_settings`, `social_accounts`) | Implemented, CI-verified on PostgreSQL 17, and applied to the development database (`backend/alembic/versions/c6706b1eb6ae_create_initial_core_tables.py`) — VF-008.1 |
| Core SQLAlchemy 2.x ORM models (`users`, `channels`, `channel_settings`, `social_accounts`) & offline DDL tests | Implemented (`backend/app/models/`, `backend/app/db/models.py`) — VF-008 |
| Disposable PostgreSQL 17 CI migration, constraint & concurrency workflow + Linux ARM64 runtime CI | Implemented & verified (`.github/workflows/backend-migrations.yml`, `verify_ci_migrations.py`, `verify_ci_auth_concurrency.py`, `verify_ci_arm64_runtime.py`) — `VF-008.1`, `VF-015`, `VF-016A` |
| Authentication tables (`auth_sessions`, `auth_challenges`, `auth_totp_credentials`, `auth_recovery_codes`, `auth_rate_limits`), `audit_logs`, & `ux_users_single_admin` (`41b22b63caf2`) | Implemented, CI-verified on PostgreSQL 17, and applied with zero drift to the Neon development database (`VF-010`–`VF-016B`; single administrator & MFA bootstrapped and verified in `VF-022`/`VF-024`) |
| Authentication, MFA, CSRF, PostgreSQL rate limiting, channel-ownership authz, & admin CLI | Implemented & verified (`backend/app/auth/`, `backend/app/api/routes/auth.py`, `backend/app/cli/auth.py`) — `VF-011`–`VF-016` |
| Milestone 04 multi-channel schema extensions (`channels`, `channel_settings`, `social_accounts` safe defaults/versioning/constraints) & normalized `channel_schedule_slots` (`7e3c9b4d1a2f`) | Implemented, CI-verified on PostgreSQL 17 & Linux ARM64, and applied with zero drift to the Neon development database (`VF-028`–`VF-036`; 11 application tables + `alembic_version`, 129 columns, 85 constraints) |
| Multi-channel CRUD, lifecycle, settings, schedule & pre-OAuth destination APIs (`/api/v1/channels`) + React Admin Dashboard (`frontend/`) | Implemented, CI-verified, and merged (`VF-017`–`VF-026`, `VF-029`–`VF-036`; PR #40 → `dev`, PR #41 → `main`); real Google/Meta OAuth deferred |
| Milestone 05 additive background job queue tables (`jobs`, `job_attempts`, `worker_heartbeats`, revision `9f4a2c8e6b1d`), `backend/app/jobs/`, `/api/v1/jobs*`, standalone `ai-worker/`, and `/jobs` + `/jobs/:jobId` UI | Implemented on `feature/job-queue-ai-worker` (`VF-037`–`VF-046`, pending PR review; revision `9f4a2c8e6b1d` CI-verified and applied with zero drift to Neon dev in `VF-038B` — `14` application tables + `alembic_version`, `188` columns, `141` constraints) |
| Remaining 10 domain tables (`trends`, `content_ideas`, `scripts`, `videos`, `media_assets`, `schedules`, `publications`, `publication_attempts`, `analytics_snapshots`, `api_usage`), real OAuth token flows, real AI/TTS/FFmpeg/publishing workers, analytics ingestion, & AWS EC2/Caddy deployment | **Planned (Milestones 06–15 — Not Operational Yet)** |

## 2. Product Decisions Governing the Schema

These launch decisions are fixed inputs to the data model:

- **Operator:** One private administrator signs in with email and password. No public signup. The same owner can later create additional independent channels.
- **Initial Brand & Destinations:** One English-language channel (**TwistLoop**) launches on **YouTube Shorts** (`youtube`) and **Facebook Reels** (`facebook`). Each completed video creates one independent `publications` row per required destination.
- **Launch Categories (5):**
  1. Interesting facts and mysteries
  2. Fictional AI stories with unexpected endings
  3. Psychology and human behaviour
  4. What-if scenarios
  5. Technology and AI trends
- **Volume:** Configurable per channel, defaulting to **2 unique videos per local calendar day** (at most 4 planned publication rows across the two launch destinations). Retries reuse the existing `publications` row.
- **Publishing:** Fully automatic after automated quality, rights, and factual-evidence checks pass. Failed checks block the item; there is no routine human approval step. The operator can pause any channel immediately.
- **Media Retention:** Configurable per channel, defaulting to **24 hours** starting from the final required destination's confirmed `published_at`. Pending, uncertain, and failed uploads retain their files.
- **Brand Expansion:** Separate future comedy and viral-meme channels are added only after reviewing TwistLoop performance (proposed first checkpoint: 14 days / ~28 videos). No second channel at launch.
- **Zero Paid Fallback:** Never automatically switch to a paid service or tier when free quota is exhausted or unverifiable.

## 3. Schema Conventions & PostgreSQL Types

- **Primary Keys:** UUID primary key named `id` on every table except `channel_settings`, which uses `channel_id` as both primary key and foreign key (1:1).
- **Timestamps:** Every table includes `created_at timestamptz NOT NULL DEFAULT now()`. Mutable tables also include `updated_at timestamptz NOT NULL DEFAULT now()`. The default sets the insert time only. Each writer, including bulk SQL and background jobs, sets `updated_at = now()` on every update. All instants are stored in UTC; local calendar display defaults to `Asia/Colombo` until a channel configures another IANA timezone.
- **Data Types:** `text` for names, platform identifiers, and `CHECK`-constrained status/enum values; `bigint` for byte sizes and cumulative engagement counters; `integer` for counts, versions, slot numbers, and durations; `numeric` for scores and completion ratios; `jsonb` strictly for the specified structured fields; `text[]` for channel categories.
- **Nullability:** Columns are `NOT NULL` unless explicitly marked nullable (`Yes`).
- **Naming Convention Note (`backend/app/db/base.py`):** Existing `Base.metadata` uses `%(column_0_name)s` for `uq` and `fk` names. Because several tables below define multiple composite unique constraints or composite foreign keys starting with `channel_id` (for example, `videos` and `publications`), VF-008+ must either assign explicit constraint names on multi-column constraints or update `NAMING_CONVENTION` to use `%(column_0_N_name)s` before generating the first migration.

## 4. Complete 22-Table Catalog (17 Core Domain + 5 Proposed Authentication)

### Group A — Ownership and Configuration (VF-008 Initial Slice)

#### 1. `users`

Private administrator accounts (initially only the bootstrap operator; no public registration).

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `email` | `text` | No | — | Case-insensitive uniqueness enforced by the expression index below |
| `password_hash` | `text` | No | — | Argon2id/scrypt hash; never store plaintext |
| `is_active` | `boolean` | No | `true` | Soft disable instead of deleting referenced owner |
| `last_login_at` | `timestamptz` | Yes | `NULL` | Updated on successful sign-in |
| `created_at` | `timestamptz` | No | `now()` | UTC creation instant |
| `updated_at` | `timestamptz` | No | `now()` | UTC last update instant |

- **Unique index** — `CREATE UNIQUE INDEX ux_users_email_lower ON users (lower(email))`. Use the same expression for email lookups. Normalize surrounding whitespace before storing or searching.
- **Proposed Additive Single-Admin Invariant (`VF-010`):** Add `CREATE UNIQUE INDEX ux_users_single_admin ON users ((true))` in a new additive migration (without modifying applied revision `c6706b1eb6ae`) to enforce at most one administrator row atomically inside PostgreSQL.
- **Deletion Rules:** Referenced by `channels.owner_id` (`ON DELETE RESTRICT`), `audit_logs.actor_id` (`ON DELETE RESTRICT`), and (planned for `VF-010`) `auth_sessions.user_id`, `auth_challenges.user_id`, `auth_totp_credentials.user_id`, and `auth_recovery_codes.user_id` (`ON DELETE RESTRICT`). Deactivate via `is_active = false`.

#### 2. `channels`

Independent editorial brands (launches with TwistLoop; supports future independent channels without redesign).

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `owner_id` | `uuid` | No | — | `FK → users(id) ON DELETE RESTRICT` |
| `slug` | `text` | No | — | `UNIQUE(slug)`, URL-safe lowercase identifier (e.g., `twistloop`) |
| `display_name` | `text` | No | — | Human-readable brand name |
| `status` | `text` | No | `'draft'` | `CHECK (status IN ('draft','active','paused','archived'))` |
| `created_at` | `timestamptz` | No | `now()` | UTC |
| `updated_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** `U(slug)`, `I(owner_id, status)`.
- **Deletion Rules:** Archive or pause channels instead of deleting; all child tables enforce `ON DELETE RESTRICT`.

#### 3. `channel_settings`

Per-channel editorial, scheduling, publishing, and retention preferences (1:1 row created atomically with `channels`).

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `channel_id` | `uuid` | No | — | `PK`, `FK → channels(id) ON DELETE RESTRICT` |
| `language` | `text` | No | `'en'` | ISO language code |
| `timezone` | `text` | No | `'Asia/Colombo'` | Validated IANA timezone in application layer |
| `categories` | `text[]` | No | — | `CHECK (cardinality(categories) > 0)`; distinct valid categories checked in app |
| `daily_target` | `integer` | No | `2` | `CHECK (daily_target > 0)` |
| `time_windows` | `jsonb` | No | — | Configurable daily publishing windows (two test windows initially); validated in app |
| `retention_hours` | `integer` | No | `24` | `CHECK (retention_hours >= 0)` |
| `auto_publish` | `boolean` | No | `true` | Automatic dispatch after automated checks pass |
| `created_at` | `timestamptz` | No | `now()` | UTC |
| `updated_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** Primary key on `channel_id`.
- **Deletion Rules:** `ON DELETE RESTRICT` on `channel_id`.

#### 4. `social_accounts`

Authorized platform publishing destinations connected to a channel.

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `channel_id` | `uuid` | No | — | `FK → channels(id) ON DELETE RESTRICT` |
| `platform` | `text` | No | — | `CHECK (platform IN ('youtube','facebook'))` |
| `external_account_id` | `text` | No | — | Platform channel/page identifier |
| `display_name` | `text` | No | — | Destination label |
| `credential_ref` | `text` | No | — | Opaque server-side secret reference; tokens never stored here or in job payloads/logs |
| `token_expires_at` | `timestamptz` | Yes | `NULL` | Access token expiry if applicable |
| `status` | `text` | No | `'active'` | `CHECK (status IN ('active','disconnected','revoked','disabled'))` |
| `created_at` | `timestamptz` | No | `now()` | UTC |
| `updated_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** `U(platform, external_account_id)`, partial `U(channel_id, platform) WHERE status = 'active'` (MVP), parent composite unique `U(channel_id, id)`, `I(channel_id, status)`.
- **Deletion Rules:** `ON DELETE RESTRICT` from `publications`. Disconnect or revoke via `status`.

---

### Group B — Content and Media

#### 5. `trends`

Shared external topic signals that may inspire ideas across one or more channels.

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `source` | `text` | No | — | Signal provider/feed name |
| `source_key` | `text` | No | — | Provider-scoped item key |
| `source_url` | `text` | Yes | `NULL` | Reference URL |
| `headline` | `text` | No | — | Topic summary |
| `observed_at` | `timestamptz` | No | — | UTC observation instant |
| `region` | `text` | Yes | `NULL` | Optional region code |
| `score` | `numeric` | Yes | `NULL` | Optional ranking score |
| `expires_at` | `timestamptz` | Yes | `NULL` | Optional freshness deadline |
| `created_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** `U(source, source_key)`, `I(observed_at)`.
- **Deletion Rules:** Referenced by `content_ideas.trend_id` (`ON DELETE SET NULL`) so expiring old signals never breaks channel history.

#### 6. `content_ideas`

Channel-scoped topic concepts with deduplication fingerprints and factual-claim evidence.

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `channel_id` | `uuid` | No | — | `FK → channels(id) ON DELETE RESTRICT` |
| `trend_id` | `uuid` | Yes | `NULL` | `FK → trends(id) ON DELETE SET NULL` |
| `category` | `text` | No | — | Validated against channel categories in app |
| `hook` | `text` | No | — | Opening hook/question |
| `premise` | `text` | No | — | Core concept |
| `fingerprint` | `text` | No | — | Normalized exact-repeat digest within channel |
| `evidence` | `jsonb` | No | `'{}'::jsonb` | Source references required for factual claims |
| `status` | `text` | No | `'proposed'` | `CHECK (status IN ('proposed','selected','blocked','rejected','archived'))` |
| `created_at` | `timestamptz` | No | `now()` | UTC |
| `updated_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** `U(channel_id, fingerprint)`, parent composite unique `U(channel_id, id)`, `I(channel_id, status, created_at)`, `I(trend_id)`.
- **Deletion Rules:** `ON DELETE RESTRICT` from `scripts`.

#### 7. `scripts`

Versioned narrations and scene plans generated for a content idea. Prior revisions are preserved.

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `channel_id` | `uuid` | No | — | `FK → channels(id) ON DELETE RESTRICT` |
| `idea_id` | `uuid` | No | — | Composite `FK (channel_id, idea_id) → content_ideas(channel_id, id) ON DELETE RESTRICT` |
| `version` | `integer` | No | — | `CHECK (version >= 1)` |
| `narration` | `text` | No | — | Spoken script text |
| `scenes` | `jsonb` | No | — | Structured scene/visual plan |
| `is_fiction` | `boolean` | No | — | Distinguishes fictional/hypothetical stories from factual reporting |
| `status` | `text` | No | `'draft'` | `CHECK (status IN ('draft','passed','blocked','superseded'))` |
| `created_at` | `timestamptz` | No | `now()` | UTC |
| `updated_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** `U(idea_id, version)`, parent composite unique `U(channel_id, id)`, `I(channel_id, status)`.
- **Deletion Rules:** `ON DELETE RESTRICT` from `videos`.

#### 8. `videos`

Rendered vertical short-form video records, automated quality/disclosure check results, and retention metadata. Created before producing `media_assets`; attached to a `schedules` slot when accepted.

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `channel_id` | `uuid` | No | — | `FK → channels(id) ON DELETE RESTRICT` |
| `script_id` | `uuid` | No | — | Composite `FK (channel_id, script_id) → scripts(channel_id, id) ON DELETE RESTRICT` |
| `schedule_id` | `uuid` | Yes | `NULL` | Composite `FK (channel_id, schedule_id) → schedules(channel_id, id) ON DELETE RESTRICT` |
| `render_version` | `integer` | No | — | `CHECK (render_version >= 1)` |
| `status` | `text` | No | `'rendering'` | `CHECK (status IN ('rendering','ready','blocked','failed','cleaned'))` |
| `checks` | `jsonb` | No | `'{}'::jsonb` | Automated QA, copyright/rights, and per-destination disclosure decisions |
| `duration_ms` | `integer` | Yes | `NULL` | `CHECK (duration_ms IS NULL OR duration_ms >= 0)` |
| `checksum` | `text` | Yes | `NULL` | Approved final render digest; retained after file cleanup |
| `retention_hours` | `integer` | No | — | Copy from `channel_settings` at video row creation, then freeze at selection. Enforce `CHECK (retention_hours >= 0)` |
| `cleanup_after` | `timestamptz` | Yes | `NULL` | Set only after all frozen required destinations confirm publication |
| `cleaned_at` | `timestamptz` | Yes | `NULL` | Set when temporary media files are deleted |
| `created_at` | `timestamptz` | No | `now()` | UTC |
| `updated_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** `U(script_id, render_version)`, partial `U(schedule_id) WHERE schedule_id IS NOT NULL`, partial `U(channel_id, checksum) WHERE checksum IS NOT NULL`, parent composite unique `U(channel_id, id)`, partial `I(cleanup_after) WHERE cleanup_after IS NOT NULL AND cleaned_at IS NULL`, `I(channel_id, status)`.
- **Deletion Rules:** `ON DELETE RESTRICT` from `media_assets`, `publications`, and `jobs`. Metadata and `checksum`/`checks` remain permanently after file cleanup.

#### 9. `media_assets`

Managed-storage pointers, checksums, and licensing provenance for audio, visuals, subtitles, and rendered files (binary bytes remain outside PostgreSQL and Git).

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `channel_id` | `uuid` | No | — | `FK → channels(id) ON DELETE RESTRICT` |
| `video_id` | `uuid` | No | — | Composite `FK (channel_id, video_id) → videos(channel_id, id) ON DELETE RESTRICT` |
| `kind` | `text` | No | — | `CHECK (kind IN ('voiceover','music','clip','image','subtitle','render','thumbnail'))` |
| `storage_key` | `text` | No | — | `UNIQUE(storage_key)`; one video owns each key in MVP |
| `byte_size` | `bigint` | No | — | `CHECK (byte_size >= 0)` |
| `checksum` | `text` | No | — | Content hash for integrity re-verification before dispatch |
| `provenance` | `jsonb` | No | — | Source URL/provider, license terms, and attribution evidence |
| `rights_status` | `text` | No | — | `CHECK (rights_status IN ('verified','pending','blocked'))` |
| `deleted_at` | `timestamptz` | Yes | `NULL` | Marked upon post-retention cleanup while retaining provenance |
| `created_at` | `timestamptz` | No | `now()` | UTC |
| `updated_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** `U(storage_key)`, `I(video_id, kind)`, `I(channel_id, video_id)`.
- **Deletion Rules:** Retain row after file deletion (`deleted_at` set) to preserve copyright and attribution evidence.

---

### Group C — Scheduling and Background Processing

#### 10. `schedules`

Concrete per-day publishing slots materialized from `channel_settings` (default: 2 slots per local calendar day).

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `channel_id` | `uuid` | No | — | `FK → channels(id) ON DELETE RESTRICT` |
| `local_date` | `date` | No | — | Channel local calendar date |
| `slot_no` | `integer` | No | — | `CHECK (slot_no >= 1)` |
| `timezone` | `text` | No | — | Snapshot of channel IANA timezone when slot was reserved |
| `planned_at` | `timestamptz` | No | — | UTC target instant computed from `local_date`, `timezone`, and window |
| `status` | `text` | No | `'planned'` | `CHECK (status IN ('planned','producing','ready','dispatched','complete','skipped','blocked'))` |
| `created_at` | `timestamptz` | No | `now()` | UTC |
| `updated_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** `U(channel_id, local_date, slot_no)`, parent composite unique `U(channel_id, id)`, `I(status, planned_at)`.
- **Deletion Rules:** `ON DELETE RESTRICT` from `videos` and `jobs`.

#### 11. `jobs`

PostgreSQL-backed asynchronous job queue with idempotency keys and renewable worker leases.

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `channel_id` | `uuid` | No | — | `FK → channels(id) ON DELETE RESTRICT` |
| `schedule_id` | `uuid` | Yes | `NULL` | Composite `FK (channel_id, schedule_id) → schedules(channel_id, id) ON DELETE RESTRICT` |
| `video_id` | `uuid` | Yes | `NULL` | Composite `FK (channel_id, video_id) → videos(channel_id, id) ON DELETE RESTRICT` |
| `publication_id` | `uuid` | Yes | `NULL` | Composite `FK (channel_id, publication_id) → publications(channel_id, id) ON DELETE RESTRICT`; when both `video_id` and `publication_id` are set, composite `FK (channel_id, video_id, publication_id) → publications(channel_id, video_id, id) ON DELETE RESTRICT` verifies same video |
| `kind` | `text` | No | — | `CHECK (kind IN ('plan_day','discover_trends','generate_content','render_video','publish','reconcile_publication','collect_analytics','cleanup_media'))` |
| `dedupe_key` | `text` | No | — | Idempotency key per channel |
| `status` | `text` | No | `'queued'` | `CHECK (status IN ('queued','running','retry_wait','succeeded','failed','cancelled'))` |
| `run_after` | `timestamptz` | No | `now()` | Earliest eligible claim time |
| `attempt_count` | `integer` | No | `0` | `CHECK (attempt_count >= 0)` |
| `max_attempts` | `integer` | No | `3` | `CHECK (max_attempts >= 1 AND attempt_count <= max_attempts)` |
| `lease_until` | `timestamptz` | Yes | `NULL` | Active worker lease expiry |
| `lease_token` | `text` | Yes | `NULL` | Active lease fencing token; only matching holder may complete job |
| `last_error_code` | `text` | Yes | `NULL` | Sanitized error classification (never secrets or raw stack traces) |
| `created_at` | `timestamptz` | No | `now()` | UTC |
| `updated_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** `U(id, publication_id)` for attempt consistency, `U(channel_id, dedupe_key)`, partial `I(run_after, id) WHERE status IN ('queued','retry_wait')`, partial `I(lease_until) WHERE status = 'running'`, FK lookup indexes `I(channel_id, schedule_id)`, `I(channel_id, video_id)`, `I(channel_id, publication_id)`.
- **Checks:** Required reference columns validated by `kind` (e.g., `render_video` requires `video_id`; `publish` and `reconcile_publication` require `publication_id` and `video_id`); `status <> 'running' OR (lease_until IS NOT NULL AND lease_token IS NOT NULL)`.
- **Deletion Rules:** `ON DELETE RESTRICT` from `job_attempts` and `api_usage`.

#### 12. `job_attempts`

One record per job execution. A running attempt can transition once to a terminal outcome, then its history is immutable.

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `job_id` | `uuid` | No | — | `FK → jobs(id) ON DELETE RESTRICT` |
| `publication_id` | `uuid` | Yes | `NULL` | Copy the job’s publication when present. Composite `FK (job_id, publication_id) → jobs(id, publication_id) ON DELETE RESTRICT` |
| `attempt_no` | `integer` | No | — | `CHECK (attempt_no >= 1)` |
| `started_at` | `timestamptz` | No | — | UTC |
| `finished_at` | `timestamptz` | Yes | `NULL` | `CHECK (finished_at IS NULL OR finished_at >= started_at)` |
| `outcome` | `text` | No | — | `CHECK (outcome IN ('running','succeeded','retryable_error','permanent_error','lease_expired'))` |
| `error_code` | `text` | Yes | `NULL` | Sanitized error code |
| `created_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** `U(job_id, attempt_no)`, `U(id, publication_id)`, `I(job_id, started_at)`.
- **Deletion Rules:** Linked publication attempts retain their execution history through `ON DELETE RESTRICT`.

---

### Group D — Platform Publishing

#### 13. `publications`

Independent per-destination publication state for a video. One video targeting YouTube Shorts and Facebook Reels has two rows. Retries reuse the same row; `video_id` must never change after any upload starts.

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `channel_id` | `uuid` | No | — | `FK → channels(id) ON DELETE RESTRICT` |
| `video_id` | `uuid` | No | — | Composite `FK (channel_id, video_id) → videos(channel_id, id) ON DELETE RESTRICT` |
| `social_account_id` | `uuid` | No | — | Composite `FK (channel_id, social_account_id) → social_accounts(channel_id, id) ON DELETE RESTRICT` |
| `scheduled_at` | `timestamptz` | No | — | UTC planned dispatch instant (allows future per-platform timing) |
| `status` | `text` | No | `'queued'` | `CHECK (status IN ('queued','sending','processing','published','retry_wait','uncertain','blocked','failed'))` |
| `remote_post_id` | `text` | Yes | `NULL` | Platform video/reel ID once confirmed |
| `published_at` | `timestamptz` | Yes | `NULL` | UTC confirmation timestamp |
| `next_retry_at` | `timestamptz` | Yes | `NULL` | Next backoff retry instant when `status = 'retry_wait'` |
| `last_error_code` | `text` | Yes | `NULL` | Sanitized error code |
| `created_at` | `timestamptz` | No | `now()` | UTC |
| `updated_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** `U(video_id, social_account_id)`, partial `U(social_account_id, remote_post_id) WHERE remote_post_id IS NOT NULL`, parent composite uniques `U(channel_id, id)` and `U(channel_id, video_id, id)`, `I(status, scheduled_at)`, partial `I(next_retry_at) WHERE status = 'retry_wait'`, `I(channel_id, video_id)`, `I(channel_id, social_account_id)`.
- **Checks:** `CHECK (status <> 'published' OR (remote_post_id IS NOT NULL AND published_at IS NOT NULL))`.
- **Deletion Rules:** `ON DELETE RESTRICT` from `publication_attempts`, `analytics_snapshots`, and `jobs`.

#### 14. `publication_attempts`

Per-attempt audit trail for platform uploads, carrying sanitized request keys and receipts for reconciliation.

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `publication_id` | `uuid` | No | — | `FK → publications(id) ON DELETE RESTRICT` |
| `job_attempt_id` | `uuid` | Yes | `NULL` | Optional composite `FK (job_attempt_id, publication_id) → job_attempts(id, publication_id) ON DELETE RESTRICT` |
| `attempt_no` | `integer` | No | — | `CHECK (attempt_no >= 1)` |
| `started_at` | `timestamptz` | No | — | UTC |
| `finished_at` | `timestamptz` | Yes | `NULL` | `CHECK (finished_at IS NULL OR finished_at >= started_at)` |
| `outcome` | `text` | No | — | `CHECK (outcome IN ('sending','processing','published','retryable_error','permanent_error','uncertain'))` |
| `request_key` | `text` | No | — | Stable sanitized idempotency key (reused where platform supports it) |
| `error_code` | `text` | Yes | `NULL` | Sanitized error code |
| `remote_receipt` | `text` | Yes | `NULL` | Sanitized non-secret upload/session receipt |
| `created_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** `U(publication_id, attempt_no)`, `I(request_key)`, `I(job_attempt_id)`.
- **History** — Insert once per upload attempt. Record its receipt and final outcome on the same row. Preserve terminal records. Use the separate reconciliation job to resolve an uncertain result on the publication.

---

### Group E — Performance, Quota and History

#### 15. `analytics_snapshots`

Cumulative per-platform performance snapshots captured at comparable post ages (e.g., 24 hours and 7 days). Unknown metrics stay `NULL`.

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `publication_id` | `uuid` | No | — | `FK → publications(id) ON DELETE RESTRICT` |
| `captured_at` | `timestamptz` | No | — | UTC snapshot timestamp |
| `views` | `bigint` | Yes | `NULL` | `CHECK (views IS NULL OR views >= 0)` |
| `likes` | `bigint` | Yes | `NULL` | `CHECK (likes IS NULL OR likes >= 0)` |
| `comments` | `bigint` | Yes | `NULL` | `CHECK (comments IS NULL OR comments >= 0)` |
| `shares` | `bigint` | Yes | `NULL` | `CHECK (shares IS NULL OR shares >= 0)` |
| `average_watch_ms` | `integer` | Yes | `NULL` | `CHECK (average_watch_ms IS NULL OR average_watch_ms >= 0)` |
| `completion_ratio` | `numeric(6,5)` | Yes | `NULL` | `CHECK (completion_ratio IS NULL OR (completion_ratio >= 0 AND completion_ratio <= 1))` |
| `created_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** `U(publication_id, captured_at)`, `I(captured_at)`.
- **Deletion Rules:** Preserved permanently alongside `publications`.

#### 16. `api_usage`

Shared free-tier quota reservation and consumption ledger across providers and channels. No raw API keys are stored.

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `job_id` | `uuid` | No | — | `FK → jobs(id) ON DELETE RESTRICT` |
| `provider` | `text` | No | — | External service identifier (e.g., `gemini`, `youtube`, `facebook`) |
| `quota_scope` | `text` | No | — | Shared quota bucket identity (e.g., account/project scope shared across brands) |
| `bucket_start` | `timestamptz` | No | — | UTC start of the provider quota reset window |
| `metric` | `text` | No | — | Quota unit type (e.g., `requests`, `tokens`, `upload_units`) |
| `units` | `bigint` | No | — | `CHECK (units >= 0)` |
| `request_key` | `text` | No | — | Unique per provider request attempt. Reuse for reconciliation of that attempt only |
| `state` | `text` | No | — | `CHECK (state IN ('reserved','confirmed','released','unknown'))` |
| `created_at` | `timestamptz` | No | `now()` | UTC |
| `updated_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** `U(provider, quota_scope, metric, request_key)`, `I(provider, quota_scope, metric, bucket_start)`, `I(job_id)`.
- **Deletion Rules:** Append/reconcile ledger; never cascade-deleted.

#### 17. `audit_logs`

Sanitized, append-only operational audit trail (`actor_id IS NULL` denotes automated system actions).

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `actor_id` | `uuid` | Yes | `NULL` | `FK → users(id) ON DELETE RESTRICT`; `NULL` for automation |
| `channel_id` | `uuid` | Yes | `NULL` | `FK → channels(id) ON DELETE RESTRICT` |
| `action` | `text` | No | — | Structured event verb (e.g., `channel.paused`, `publication.uncertain`) |
| `entity_type` | `text` | No | — | Target table/domain entity name |
| `entity_id` | `uuid` | Yes | `NULL` | Target record UUID |
| `details` | `jsonb` | No | `'{}'::jsonb` | Sanitized structured metadata; never tokens, passwords, or raw secrets |
| `created_at` | `timestamptz` | No | `now()` | UTC (append-only; no `updated_at`) |

- **Unique / Indexes:** `I(channel_id, created_at)`, `I(actor_id, created_at)`, `I(entity_type, entity_id)`.
- **Deletion Rules:** Append-only; never deleted during normal operations.
- **Authentication Reuse (`VF-009` / `VF-010`):** Reused without a separate auth-audit table for security events (`channel_id = NULL`, `actor_id` set for authenticated actions or `NULL` for failed/unauthenticated login attempts). Pulled forward into `VF-010`.

---

### Group E — Proposed Authentication & Access Control Tables (`VF-009` Design — Planned for `VF-010`, Not Yet Implemented)

These five tables extend the original 17-table domain model to **22 total planned tables** without introducing Redis or modifying applied migration `c6706b1eb6ae`. See [Authentication Architecture](authentication-design.md) for full lifecycle and security rules.

#### 18. `auth_sessions`

Server-side, multi-device browser sessions for the private administrator. Stores only SHA-256 digests of opaque session tokens.

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `user_id` | `uuid` | No | — | `FK → users(id) ON DELETE RESTRICT` |
| `token_digest` | `text` | No | — | `UNIQUE(token_digest)`; SHA-256 hex digest of 256-bit opaque cookie token; never store raw token |
| `csrf_token` | `text` | No | — | Per-session synchronizer CSRF token (256-bit CSPRNG); never logged |
| `device_label` | `text` | No | — | Sanitized short client summary (e.g., `Chrome on Windows`, `Safari on iOS`) |
| `ip_prefix` | `text` | Yes | `NULL` | Privacy-minimized network hint (e.g., `/24` IPv4 or `/48` IPv6); never used for strict IP binding |
| `created_at` | `timestamptz` | No | `now()` | UTC |
| `last_activity_at` | `timestamptz` | No | `now()` | Throttled atomic update (at most once/60s on interactive requests; unchanged by server-classified non-extending polling routes or optional background poll header); `CHECK (last_activity_at >= created_at)` |
| `idle_expires_at` | `timestamptz` | No | — | Default `created_at + 30 minutes`, capped at `absolute_expires_at`; `CHECK (idle_expires_at > created_at AND idle_expires_at <= absolute_expires_at)` |
| `absolute_expires_at` | `timestamptz` | No | — | Default `created_at + 24 hours`; `CHECK (absolute_expires_at > created_at)` |
| `revoked_at` | `timestamptz` | Yes | `NULL` | UTC revocation instant; `CHECK (revoked_at IS NULL OR revoked_at >= created_at)` |
| `revoke_reason` | `text` | Yes | `NULL` | `CHECK (revoke_reason IS NULL OR revoke_reason IN ('logout','logout_all','remote_revoke','password_change','password_reset','mfa_recovery','session_rotated','session_limit_exceeded','admin_revoke_all','admin_disabled'))` and `CHECK (revoked_at IS NULL OR revoke_reason IS NOT NULL)` |

- **Unique / Indexes:** `U(token_digest)`, `I(user_id, revoked_at, absolute_expires_at)`, `I(absolute_expires_at)`, `I(idle_expires_at)`.
- **Deletion & Retention:** `ON DELETE RESTRICT` to `users`. Expired/revoked rows retained for 7 days for recent incident visibility, then purged by periodic cleanup.
- **Transaction Boundaries:** Session creation locks `users` (`FOR UPDATE`) to enforce at most **10 concurrent active sessions** (atomically revoking the oldest active session(s) by `(last_activity_at ASC, created_at ASC, id ASC)` with `revoke_reason = 'session_limit_exceeded'` when at cap). Interactive activity extension updates atomically with `WHERE id = :id AND revoked_at IS NULL AND idle_expires_at > now() AND absolute_expires_at > now() AND last_activity_at <= now() - interval '60 seconds'`, capping `idle_expires_at = LEAST(now() + interval '30 minutes', absolute_expires_at)`. Session creation, rotation, and revocation commit atomically alongside the corresponding `audit_logs` entry.

#### 19. `auth_challenges`

Short-lived (5-minute) pre-authentication challenges issued after primary password verification. Kept strictly separate from `auth_sessions` so a password-only challenge can never pass protected-route session checks.

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `user_id` | `uuid` | No | — | `FK → users(id) ON DELETE RESTRICT` |
| `token_digest` | `text` | No | — | `UNIQUE(token_digest)`; SHA-256 hex digest of opaque `HttpOnly` challenge cookie (`__Host-vf_challenge`, `Path=/`, `SameSite=Strict`, `Domain` omitted) |
| `purpose` | `text` | No | — | `CHECK (purpose IN ('mfa_verify','mfa_enroll'))` |
| `attempt_count` | `integer` | No | `0` | `CHECK (attempt_count >= 0 AND attempt_count <= max_attempts)` |
| `max_attempts` | `integer` | No | `5` | `CHECK (max_attempts > 0)` |
| `device_label` | `text` | No | — | Sanitized client summary carried forward on session promotion |
| `ip_prefix` | `text` | Yes | `NULL` | Privacy-minimized network hint |
| `expires_at` | `timestamptz` | No | — | `CHECK (expires_at > created_at)` (default `created_at + 5 minutes`) |
| `consumed_at` | `timestamptz` | Yes | `NULL` | Set atomically upon successful MFA verification, enrollment confirmation, or recovery-code redemption; `CHECK (consumed_at IS NULL OR consumed_at >= created_at)` |
| `revoked_at` | `timestamptz` | Yes | `NULL` | Set atomically when invalidated by replacement login, password reset/change, MFA reset, `logout-all`, or CLI `revoke-all-sessions`; `CHECK (revoked_at IS NULL OR revoked_at >= created_at)` |
| `created_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** `U(token_digest)`, parent composite unique `U(user_id, id)` (for pending TOTP enrollment binding), `I(user_id, expires_at)`, `I(expires_at)`.
- **Checks:** `NOT (consumed_at IS NOT NULL AND revoked_at IS NOT NULL)`.
- **Deletion & Retention:** `ON DELETE RESTRICT` to `users` and from `auth_totp_credentials(user_id, enrollment_challenge_id)`. Periodic cleanup first disables any abandoned `pending` `auth_totp_credentials` referencing expired/revoked challenges (clearing `enrollment_challenge_id = NULL`), then purges expired/consumed/revoked `auth_challenges` rows older than 24 hours.
- **Transaction Boundaries:** Every MFA completion (`mfa/verify`, `mfa/enroll/confirm`, `mfa/recovery`) executes an atomic guarded consumption (`UPDATE auth_challenges SET consumed_at = now() WHERE id = :cid AND purpose = :expected AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at > now() AND attempt_count < max_attempts RETURNING id`) inside the same transaction as TOTP/recovery verification, new `auth_sessions` insertion, and `users.last_login_at` update; zero updated rows triggers full rollback (`401 invalid_challenge`) so concurrent requests can never promote one challenge into multiple sessions.

#### 20. `auth_totp_credentials`

RFC 6238 TOTP credential state for the administrator. Secrets are stored strictly as AEAD-encrypted ciphertext with external key references (`key_version`).

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `user_id` | `uuid` | No | — | `FK → users(id) ON DELETE RESTRICT` |
| `enrollment_challenge_id` | `uuid` | Yes | `NULL` | Composite `FK (user_id, enrollment_challenge_id) → auth_challenges(user_id, id) ON DELETE RESTRICT`; required while `status = 'pending'`, cleared to `NULL` on transition to `active` or `disabled` |
| `secret_ciphertext` | `text` | No | — | AES-256-GCM ciphertext (with `user_id` AAD); never plaintext; excluded from `__repr__` and logs |
| `key_version` | `text` | No | — | External encryption key version identifier for key rotation (`TOTP_ENCRYPTION_KEYS`) |
| `algorithm` | `text` | No | `'SHA1'` | `CHECK (algorithm IN ('SHA1','SHA256','SHA512'))` |
| `digits` | `integer` | No | `6` | `CHECK (digits IN (6, 8))` |
| `period_seconds` | `integer` | No | `30` | `CHECK (period_seconds = 30)` |
| `status` | `text` | No | `'pending'` | `CHECK (status IN ('pending','active','disabled'))` |
| `last_used_step` | `bigint` | Yes | `NULL` | Monotonic 30-second TOTP counter preventing replay; `CHECK (last_used_step IS NULL OR last_used_step >= 0)` |
| `confirmed_at` | `timestamptz` | Yes | `NULL` | Required when `status = 'active'` (`CHECK (status <> 'active' OR confirmed_at IS NOT NULL)`) |
| `disabled_at` | `timestamptz` | Yes | `NULL` | Required when `status = 'disabled'` (`CHECK (status <> 'disabled' OR disabled_at IS NOT NULL)`) |
| `created_at` | `timestamptz` | No | `now()` | UTC |
| `updated_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** Partial unique `ux_auth_totp_credentials_user_active` on `(user_id) WHERE status = 'active'`, partial unique `ux_auth_totp_credentials_user_pending` on `(user_id) WHERE status = 'pending'`, partial unique `ux_auth_totp_credentials_enrollment_challenge` on `(enrollment_challenge_id) WHERE enrollment_challenge_id IS NOT NULL`, `I(user_id, status)`.
- **Checks:** `CHECK ((status = 'pending' AND enrollment_challenge_id IS NOT NULL) OR (status <> 'pending' AND enrollment_challenge_id IS NULL))`.
- **Deletion & Retention:** `ON DELETE RESTRICT` to `users`. Preserve disabled historical metadata or purge ciphertext on explicit rotation/reset per operator policy.
- **Transaction Boundaries:** Verification locks the active row (`SELECT ... FOR UPDATE`), checks `matched_step > COALESCE(last_used_step, -1)`, and updates `last_used_step` atomically. Enrollment confirmation locks both the `mfa_enroll` challenge and the `pending` TOTP row (`FOR UPDATE`), verifies `pending.enrollment_challenge_id = challenge.id`, transitions `status = 'active'` (`confirmed_at = now()`, `enrollment_challenge_id = NULL`), and consumes the challenge in one transaction. Emergency CLI `reset-mfa` atomically disables both `active` and `pending` rows (`disabled_at = now()`, `enrollment_challenge_id = NULL`).

#### 21. `auth_recovery_codes`

Single-use offline MFA recovery codes (10 per batch). Stores only keyed cryptographic digests; plaintext codes are shown once on generation and never persisted.

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `user_id` | `uuid` | No | — | `FK → users(id) ON DELETE RESTRICT` |
| `batch_id` | `uuid` | No | — | Groups a generated set of 10 codes for atomic batch revocation |
| `code_digest` | `text` | No | — | Keyed HMAC-SHA256 digest of normalized recovery code; excluded from `__repr__` and logs |
| `used_at` | `timestamptz` | Yes | `NULL` | Set once on atomic consumption; `CHECK (used_at IS NULL OR used_at >= created_at)` |
| `revoked_at` | `timestamptz` | Yes | `NULL` | Set when superseded by regeneration or CLI MFA reset; `CHECK (revoked_at IS NULL OR revoked_at >= created_at)` |
| `created_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** `U(user_id, code_digest)`, `I(user_id, batch_id)`, partial `I(user_id) WHERE used_at IS NULL AND revoked_at IS NULL`.
- **Checks:** `NOT (used_at IS NOT NULL AND revoked_at IS NOT NULL)`.
- **Deletion & Retention:** `ON DELETE RESTRICT` to `users`; consumed/revoked rows retained for audit traceability.
- **Transaction Boundaries:** Atomic single-use redemption via `UPDATE auth_recovery_codes SET used_at = now() WHERE user_id = :u AND code_digest = :d AND used_at IS NULL AND revoked_at IS NULL RETURNING id`.

#### 22. `auth_rate_limits`

PostgreSQL-backed progressive throttling buckets for login, MFA, and recovery endpoints (avoids Redis on the 2 GiB RAM target). Intentionally has no foreign key to `users` so unknown-email throttling never leaks account existence.

| Column | Type | Nullable | Default | Constraints / Notes |
| --- | --- | --- | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `scope` | `text` | No | — | `CHECK (scope IN ('login_account','login_ip','mfa_verify','recovery_verify'))` |
| `bucket_key` | `text` | No | — | Keyed HMAC-SHA256 digest of normalized email or trusted client IP (no raw PII stored) |
| `failure_count` | `integer` | No | `0` | `CHECK (failure_count >= 0)` |
| `window_started_at` | `timestamptz` | No | `now()` | Start of active failure-counting window |
| `blocked_until` | `timestamptz` | Yes | `NULL` | Progressive temporary cooldown expiry; `CHECK (blocked_until IS NULL OR blocked_until >= last_attempt_at)` |
| `last_attempt_at` | `timestamptz` | No | `now()` | `CHECK (last_attempt_at >= window_started_at)` |
| `created_at` | `timestamptz` | No | `now()` | UTC |
| `updated_at` | `timestamptz` | No | `now()` | UTC |

- **Unique / Indexes:** `U(scope, bucket_key)`, `I(blocked_until)`, `I(last_attempt_at)`.
- **Deletion & Retention:** Stale buckets with `last_attempt_at < now() - interval '24 hours'` and expired `blocked_until` are purged periodically.
- **Transaction Boundaries:** Updated atomically with `INSERT ... ON CONFLICT (scope, bucket_key) DO UPDATE` under row lock so concurrent brute-force requests cannot bypass failure counters.

---

## 5. Cross-Channel Isolation & Composite Foreign Keys

To prevent cross-brand leakage at the database engine layer (in addition to application-level owner authorization), every channel-scoped parent exposes a composite unique key and every channel-scoped child references it:

| Parent Table | Parent Unique Pair(s) | Child Composite Foreign Key(s) | Guarantees |
| --- | --- | --- | --- |
| `social_accounts` | `U(channel_id, id)` | `publications(channel_id, social_account_id)` | Publication destination belongs to same brand |
| `content_ideas` | `U(channel_id, id)` | `scripts(channel_id, idea_id)` | Script belongs to idea's brand |
| `scripts` | `U(channel_id, id)` | `videos(channel_id, script_id)` | Video belongs to script's brand |
| `schedules` | `U(channel_id, id)` | `videos(channel_id, schedule_id)`, `jobs(channel_id, schedule_id)` | Slot assignments cannot cross brands |
| `videos` | `U(channel_id, id)` | `media_assets(channel_id, video_id)`, `publications(channel_id, video_id)`, `jobs(channel_id, video_id)` | Assets, publications, and jobs stay within video's brand |
| `publications` | `U(channel_id, id)`, `U(channel_id, video_id, id)` | `jobs(channel_id, publication_id)`, `jobs(channel_id, video_id, publication_id)` | Job publication belongs to same brand and—when both `video_id` and `publication_id` are set—to that exact video |
| `jobs` | `U(id, publication_id)` | `job_attempts(job_id, publication_id)` | A populated publication ID must match the job. The separate FK on job_id still applies when publication_id is NULL. |
| `job_attempts` | `U(id, publication_id)` | `publication_attempts(job_attempt_id, publication_id)` | A linked attempt belongs to the exact publication, even when the channel has multiple destinations. |

PostgreSQL `MATCH SIMPLE` semantics automatically allow nullable optional references (`videos.schedule_id`, `jobs.schedule_id`, `jobs.video_id`, `jobs.publication_id`) while enforcing exact composite equality whenever populated.

## 6. Operational Workflows & Failure Handling

### Daily Scheduling & Timezones
- Lock `channel_settings` (`SELECT ... FOR UPDATE`) when planning a channel's local calendar day (`local_date` in `channel_settings.timezone`).
- Reserve up to `daily_target` slots (`slot_no` `1..N`), converting each configured window into UTC `planned_at`. Repeated scheduler runs hit `U(channel_id, local_date, slot_no)` and reuse existing slots.
- Edits to `channel_settings` apply from the next local day. Missed slots are skipped rather than publishing a backlog in a burst.

### Authentication Concurrency & Race-Condition Controls (`VF-009` Design)
- **Concurrent Administrator Bootstrap:** Enforced by PostgreSQL unique index `ux_users_single_admin ON users ((true))`; concurrent bootstrap commands serialize inside PostgreSQL and the loser receives `SQLSTATE 23505`.
- **Concurrent Login Attempts:** Rate-limit counters update atomically via `INSERT ... ON CONFLICT (scope, bucket_key) DO UPDATE`, while each valid login revokes any stale incoming challenge cookie (`revoked_at = now()`) and generates an independent `auth_challenges` row.
- **Atomic Challenge Consumption & Enrollment Binding:** Every MFA completion (`mfa/verify`, `mfa/enroll/confirm`, `mfa/recovery`) atomically consumes its challenge via `UPDATE auth_challenges SET consumed_at = now() WHERE id = :cid AND purpose = :expected AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at > now() AND attempt_count < max_attempts RETURNING id`. Zero affected rows triggers full transaction rollback (`401 invalid_challenge`), preventing concurrent requests from promoting one challenge into multiple sessions. Pending TOTP enrollments are bound via `auth_totp_credentials(user_id, enrollment_challenge_id) → auth_challenges(user_id, id)` so an unrelated or expired challenge can never confirm a pending enrollment.
- **TOTP Replay Prevention:** `POST /api/v1/auth/mfa/verify` acquires `SELECT ... FOR UPDATE` on the active `auth_totp_credentials` row, verifies `matched_step > COALESCE(last_used_step, -1)`, and commits `last_used_step = matched_step` atomically with `auth_challenges.consumed_at = now()`.
- **Recovery Code Reuse Prevention:** Consumed via single atomic `UPDATE auth_recovery_codes SET used_at = now() WHERE user_id = :u AND code_digest = :d AND used_at IS NULL AND revoked_at IS NULL RETURNING id` in the same transaction as atomic challenge consumption; two concurrent submissions cannot both affect a row.
- **Atomic Session Expiry & Max Concurrent Session Cap (`10`):** Interactive activity extension executes a guarded `UPDATE` (`WHERE revoked_at IS NULL AND idle_expires_at > now() AND absolute_expires_at > now()`) capping `idle_expires_at = LEAST(now() + interval '30 minutes', absolute_expires_at)`. New session creation locks `users` (`FOR UPDATE`), counts active sessions, and atomically revokes the oldest active session(s) (`revoke_reason = 'session_limit_exceeded'`) whenever active count `>= 10`.
- **Session Revocation & Stale-Challenge Invalidation:** Single-device revocation uses idempotent `UPDATE auth_sessions SET revoked_at = now(), revoke_reason = :r WHERE ... AND revoked_at IS NULL`. `logout-all`, CLI `revoke-all-sessions`, `password/change`, CLI `reset-password`, and CLI `reset-mfa` all atomically invalidate outstanding `auth_challenges` (`revoked_at = now()`) inside the same transaction so pre-existing challenges cannot promote to new sessions afterward.
- **Password Reset vs. Emergency MFA Reset Atomicity:** CLI `reset-password` and web `password/change` run in one transaction that updates `users.password_hash` + `updated_at = now()`, revokes affected `auth_sessions`, invalidates open `auth_challenges`, **preserves active `auth_totp_credentials`**, and appends `audit_logs`. CLI `reset-mfa` runs in one transaction that disables all `active` and `pending` `auth_totp_credentials`, revokes unused `auth_recovery_codes`, revokes all active `auth_sessions`, invalidates all open `auth_challenges`, forces fresh mandatory enrollment on next login, and appends `auth.mfa_reset_cli` to `audit_logs`. Any failure rolls back the full transaction.

### Production, Single Renderer & Lease Recovery
- Workers claim due jobs (`status IN ('queued','retry_wait') AND run_after <= now()`) atomically with `FOR UPDATE SKIP LOCKED` in a short transaction, setting `status = 'running'`, `lease_until`, and a unique `lease_token`, then releasing the DB transaction before running FFmpeg or external API calls.
- An update must match the running job, current token and unexpired lease. Log an expired attempt as `lease_expired`. Enforce the retry limit on every claim. If a publish lease expires after a possible send, mark the publication `uncertain` and reconcile first, including when a worker crashes without writing an error. Never issue a second upload solely because the lease expired.
- Start with **one renderer** on the ~2 vCPU / 2 GiB RAM EC2 target. Slot lifecycle: `planned → producing → ready → dispatched → complete` (or `skipped` / `blocked`).

### Shared Free-Tier Quota Enforcement
- Before calling any rate-limited provider, serialize reservations inside a transaction keyed by `(provider, quota_scope, metric, bucket_start)` across all channels sharing `quota_scope`.
- Each new potentially billable network request, including a retry, gets a fresh quota reservation. A stable publication idempotency key is separate from this per-attempt quota key. Use a transaction-scoped advisory lock derived from the full bucket key even for an empty bucket.
- Sum `reserved + confirmed + unknown` units against configured zero-spend limits. If capacity is exhausted or unverifiable, defer (`retry_wait`) without calling a paid fallback.

### Automatic Checks, Rights & Disclosure Evidence
- `content_ideas.fingerprint` blocks exact normalized duplicates within a channel; separate similarity/editorial checks guard originality.
- Factual ideas require supporting `content_ideas.evidence`; `scripts.is_fiction` separates fiction/hypotheticals from reported events.
- Every `media_assets` row stores `provenance` and `rights_status`; missing rights or failed QA block the video (`videos.status = 'blocked'`). Per-destination disclosure decisions are recorded in `videos.checks`.

### Publishing, Retries & Ambiguous Platform Responses
- When a video passes checks, insert **all** required active destinations for the channel (YouTube + Facebook at launch) into `publications` in a single transaction, freezing the destination set. Reject an incomplete/empty destination set rather than silently dropping a disconnected account.
- Before every initial dispatch and retry, require an active channel, `channel_settings.auto_publish = true`, an active destination, passed checks and matching media checksums. If any gate fails, hold the original row without uploading. When paused, allow read-only reconciliation of prior sends.
- Known transient errors move only the failing destination to `retry_wait` with capped backoff, reusing the same `publications` row and appending a `publication_attempts` row.
- Timeouts or lost connections after sending an upload request move that destination to `uncertain` (never blind re-upload, because local uniqueness cannot stop duplicate remote posts). A `reconcile_publication` job checks `remote_receipt` / platform state first; if still unverifiable, hold the destination and alert the operator via `audit_logs`.

### Media Retention & Cleanup
- Initialize the required `videos.retention_hours` at insert, before rendering. Refresh it from channel settings at selection and keep it fixed after that.
- Set `videos.cleanup_after = MAX(publications.published_at) + make_interval(hours => videos.retention_hours)` **only when every row in the frozen destination set has `status = 'published'`**.
- Re-check under row lock before deleting files, confirming no active job needs them. Mark `media_assets.deleted_at` and `videos.cleaned_at` while preserving checksums, checks, provenance, and analytics permanently.
- Monitor disk space and pause new renders if failed/uncertain jobs accumulate; never delete unpublished files to reclaim space.

### TwistLoop Lifecycle Example
A technology topic is observed in `trends`, becomes an original English `content_ideas` row with evidence, generates `scripts` v1, and renders one vertical `videos` row with verified `media_assets`. Automated checks pass and both `publications` rows (`youtube`, `facebook`) are inserted atomically. YouTube can confirm `published` while Facebook is still `processing` or retrying; the dashboard displays one video and both independent statuses. Only after both destinations confirm publication is `cleanup_after` set (`latest published_at + 24h`), while `analytics_snapshots` continues tracking per-platform results at comparable ages (24h, 7d).

## 7. Acceptance Scenarios

| Scenario | Expected System & Database Result |
| --- | --- |
| Scheduler runs twice for one launch day | `U(channel_id, local_date, slot_no)` reuses the 2 existing video slots; at most 4 planned `publications` rows exist across YouTube and Facebook. |
| YouTube confirms at `18:00`; Facebook fails then confirms at `21:00` same day | Only Facebook retries (new `publication_attempts` row on the same `publications` row). Earliest `videos.cleanup_after` is `21:00` the next day (`24h` retention). |
| Worker loses connection after upload request | Affected destination moves to `uncertain`. No blind re-upload; no `cleanup_after` scheduled until reconciled. |
| A TwistLoop video targets a future comedy `social_account` | Composite FK `publications(channel_id, social_account_id) → social_accounts(channel_id, id)` rejects the insert in PostgreSQL. |
| A Facebook upload attempt references the job attempt of a different publication, including YouTube for the same video | The composite FK rejects the mismatch. A missing optional job attempt is permitted. |
| Rendering starts before a video is selected | Inserting the video succeeds with the initial retention value. Selection freezes the final duration. |
| Automatic publishing is switched off while a retry is pending | No new send occurs. The publication, media and prior receipts are preserved. |
| Paid fallback offered or media source has unclear usage rights | Zero paid request executed; job is deferred (`retry_wait`) or video is `blocked` (`rights_status != 'verified'`). |
| Admin pauses TwistLoop (`channels.status = 'paused'`) | No new dispatches occur for TwistLoop; other future channels continue under their own settings and schedules. |

## 8. Phased Delivery & Migration Dependency Order

VF-007 delivers architecture documentation only. Permanent Alembic migrations must follow foreign-key dependency order:

| Phase | Tables / Scope | Notes |
| --- | --- | --- |
| **VF-007** *(completed)* | Architecture docs, ERDs, ADR only | Approved 17-table design, ER diagrams, and ADR-0001 |
| **VF-008** *(implemented)* | `users` → `channels` → `channel_settings` → `social_accounts` | First 4 ORM models implemented with explicit composite constraint/index names and offline PostgreSQL DDL tests (`backend/app/models/`, `backend/tests/test_models.py`) |
| **VF-008.1** *(implemented & verified)* | Initial Alembic revision `c6706b1eb6ae` (`create initial core tables`) & CI PG 17 verifier | Self-contained migration verified on disposable PostgreSQL 17 in GitHub Actions CI (upgrade, runtime constraints, downgrade, re-upgrade, drift check) and applied once to the dedicated development PostgreSQL 17 database with read-only schema and zero-drift (`alembic check`) verification |
| **VF-009** *(completed, merged PR #18)* | Authentication architecture, API contract, STRIDE threat model, ADR-0002, & 5-table DB extension | Completed architecture and threat model (`docs/architecture/authentication-design.md`, `docs/api/authentication-api.md`, `docs/architecture/authentication-threat-model.md`, `docs/decisions/0002-authentication-architecture.md`) |
| **VF-010 – VF-016** *(completed, merged PR #18)* | `auth_sessions`, `auth_challenges`, `auth_totp_credentials`, `auth_recovery_codes`, `auth_rate_limits`, `audit_logs`, & `ux_users_single_admin` (`41b22b63caf2`) + full `/api/v1/auth` backend & CLI | Additive Alembic migration `41b22b63caf2` chained to `c6706b1eb6ae`; verified on PostgreSQL 17 & Linux ARM64 CI and applied with zero drift to Neon dev (`VF-016B`) |
| **VF-027 – VF-036** *(completed, merged `dev` PR #40 & `main` PR #41)* | Milestone 04 multi-channel schema extensions (`channels`, `channel_settings`, `social_accounts`) + `channel_schedule_slots` (`7e3c9b4d1a2f`) + `/api/v1/channels` APIs & frontend wizard | Revision `7e3c9b4d1a2f` chained to `41b22b63caf2`; verified on PostgreSQL 17 & Linux ARM64 CI and applied with zero drift to Neon dev (`11` application tables) |
| **VF-037 – VF-046** *(implemented on `feature/job-queue-ai-worker`, pending PR review)* | Milestone 05 additive job queue tables (`jobs`, `job_attempts`, `worker_heartbeats`, revision `9f4a2c8e6b1d`) + `app.jobs`, `ai-worker/`, `/api/v1/jobs*`, `/jobs` UI, & 28-scenario PG17 CI | Additive revision `9f4a2c8e6b1d` chained to `7e3c9b4d1a2f`; applied with zero drift to Neon dev in `VF-038B` (`14` application tables + `alembic_version`, `188` columns, `141` constraints). Future FKs to `schedules`/`videos`/`publications` intentionally deferred to Milestones 09–13 |
| **Later Increment 1 (Milestones 06–12)** | `trends`, `schedules`, `content_ideas`, `scripts`, `videos`, `media_assets` | Strictly ordered by FK dependencies |
| **Later Increment 2 (Milestone 13)** | `publications`, `publication_attempts` | Depends on `channels`, `videos`, `social_accounts`, `job_attempts` |
| **Later Increment 3 (Milestone 14)** | `api_usage`, `analytics_snapshots` | Depends on `jobs`, `publications` (`audit_logs` delivered in `VF-010`, `jobs`/`job_attempts`/`worker_heartbeats` delivered in `VF-038`) |

Unattended automated publishing must remain disabled until quota enforcement, external credential resolution, retry/reconciliation logic, automated checks, and media cleanup are all implemented and verified.

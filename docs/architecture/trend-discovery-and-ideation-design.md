# Trend Discovery, AI Content Ideation & Free-Tier Quota Architecture

> **Status:** **Proposed Architecture Specification — Planned for Milestone 06 (`VF-047`–`VF-056`, Issues `#54`–`#63`).** No Milestone 06 database tables, migrations, backend endpoints, worker handlers, or frontend screens are implemented yet.
> - **Verified Baseline (`dev` `9954d89`, `main` `4c38898`):** Milestones 01–05 complete (`14` application tables + `alembic_version` at head `9f4a2c8e6b1d`; `926` automated tests across backend, AI worker, and frontend; AMD64, PostgreSQL 17, and native Linux ARM64 CI passing).
> - **Companion Documents:** [ADR-0005](../decisions/0005-trend-discovery-ideation-and-quota-architecture.md) · [Trends, Content Ideas & Quotas REST API Contract](../api/trends-and-ideas-api.md) · [Database Design](database-design.md) · [Channel Management Design](channel-management-design.md) · [Background Job Queue Design](background-job-queue-design.md) · [AI Worker Design](ai-worker-design.md)

---

## 1. Scope, Boundaries & Resource Constraints

### In Scope (Planned for Milestone 06)
- Compliant trend discovery across **Google Trends RSS**, **YouTube Data API v3** (isolated compliance-fenced discovery view), **curated opt-in RSS/Atom feeds**, **Wikimedia/Wikipedia APIs**, and **authenticated manual topic input** (Reddit and Hacker News deferred).
- Deterministic trend normalization, freshness expiration, explainable multi-factor ranking, and channel-specific relevance matching.
- Concurrency-safe shared free-tier API quota management and accounting (`api_usage`) with **zero paid fallback**.
- Provider-independent `AIProvider` abstraction with **Gemini free tier** as primary and **Groq free tier** as optional, disabled-by-default fallback.
- Original AI content idea generation (structured concepts only — **no full scripts**), layered duplicate detection (per-channel and owner-scoped cross-channel), factual evidence verification, hard safety gates, and dynamic inventory/quota-aware candidate volume calculation.
- Per-channel automation modes (`manual`, `semi_auto`, `full_auto`), editorial review lifecycle, REST APIs, and responsive `/trends` and `/ideas` dashboard views.

### Out of Scope (Deferred to Milestones 07–15)
- Full AI narration and scene script generation (Milestone 07).
- TTS synthesis, licensed stock media retrieval, and FFmpeg video rendering (Milestones 08–09).
- Recurring production cron/scheduler infrastructure and YouTube/Facebook OAuth publishing (Milestones 10–13).
- Platform analytics ingestion and feedback loops (Milestone 14).
- Container OS-level network sandboxing, Caddy HTTPS deployment, and AWS EC2 provisioning (Milestone 15).

### Non-Negotiable Operational Constraints
- **Zero Out-of-Pocket Operating Cost (`$0/month`):** Fail closed when free-tier eligibility cannot be established; no automatic billing activation, no paid fallback, and no key/account/project rotation to circumvent quotas.
- **No Extra Infrastructure:** No Redis, RabbitMQ, Kafka, Celery, vector database, GPU, or heavyweight local LLM. PostgreSQL 17 remains the sole datastore, job queue, and quota coordinator.
- **Connection Pool Budget (Unchanged from Milestone 05):** FastAPI default process max **3** connections (`pool_size=2, max_overflow=1`); AI Worker default process max **2** connections (`pool_size=2, max_overflow=0`); combined default max **5** connections; isolated handler subprocesses hold **0** database connections.
- **Hardware & Profiling Honesty:** Target deployment is Linux ARM64 (~`2 vCPU`, `2 GiB RAM`). Prior Milestone 05 local Windows 11 AMD64 mock RSS measurements (`129.60 MiB` idle, `241.25 MiB` peak) are **not** Linux ARM64 production capacity evidence; real ARM64 profiling for Milestone 06+ and future FFmpeg/TTS workloads must be measured separately on target Linux ARM64 hardware.

---

## 2. System Architecture & Component Ownership

### Diagram 1 — High-Level Component Architecture

```mermaid
flowchart LR
    UI["React Admin Dashboard (/trends, /ideas, /overview, /jobs)"] -->|HTTPS + MFA + CSRF| API["FastAPI Backend (max 3 DB conns)"]
    API -->|Short TX: Read, Enqueue, Editorial| PG[("PostgreSQL 17 (19 Tables + SKIP LOCKED + Advisory Locks)")]
    Parent["AI Worker Parent Process (max 2 DB conns, Holds Scoped Keys)"] -->|Claim, Lease, Quota, Persist| PG
    Parent <-->|Bounded NDJSON IPC v2| Child["Isolated Handler Subprocess (0 DB conns, 0 API Keys, cwd=attempt_dir)"]
    Parent -->|SafeHttpFetcher: HTTPS Allowlist + SSRF Guard| Sources["External Trend Sources (Google Trends RSS, Curated RSS, Wikimedia, Isolated YouTube)"]
    Parent -->|Quota-Reserved Structured JSON| AI["AI Providers (Gemini Free Primary, Optional Disabled Groq Fallback)"]
```

### Component Responsibility Matrix

| Responsibility | React UI | FastAPI API Process | AI Worker Parent Process | Handler Subprocess | PostgreSQL 17 |
| --- | :---: | :---: | :---: | :---: | :---: |
| **Database transactions & row locks** | Never | Short HTTP TXs (reads, enqueue, manual input, editorial review) | Short TXs (claim, heartbeat, quota reserve/reconcile, lease-fenced domain writes) | **Never (`0` DB conns)** | Enforces ACID, constraints, advisory locks |
| **External provider network requests** | Never | Never (long-running I/O always queued) | **Owns all approved outbound HTTPS calls via Trusted Provider Gateway** | Requests logical operations via IPC only | Never |
| **Provider credential access** | Never | Config presence check only (never returned in API) | **Sole runtime holder** of `GEMINI_API_KEY`, optional `YOUTUBE_API_KEY` / `GROQ_API_KEY` | **Never (`0` secrets)** | **Never stored in DB** |
| **Input & schema validation** | Client UX validation | Strict Pydantic request validation + CSRF/MFA/ownership | Validates IPC frames, source allowlist, channel ownership, lease | Parses untrusted XML/JSON into bounded normalized DTOs | CHECK, UNIQUE, FK invariants |
| **Source normalization & ranking** | Display only | Serves ranked reads & deterministic filters | Persists normalized records & observations under active lease | Executes pure CPU normalization, ranking, fingerprinting, dedup | Stores canonical rows & bounded history |
| **Quota reservation & reconciliation** | Displays local estimates | Read-only `/api/v1/quotas/*` summaries | **Owns atomic reserve, dispatch marker, confirm/release/unknown** | Cannot mutate or bypass quota | Serializes via `pg_advisory_xact_lock` |
| **Lease fencing & final persistence** | N/A | Optimistic `version` checks on edits/reviews | **Revalidates 5-point lease before dispatch and before domain writes** | Returns candidate outputs only | Post-lock `clock_timestamp()` checks |

---

## 3. Execution Flows & Failure Recovery

### Diagram 2 — Trend Discovery Execution Sequence (`discover_trends`)

```mermaid
sequenceDiagram
    participant Admin as Admin UI
    participant API as FastAPI Backend
    participant PG as PostgreSQL 17
    participant Parent as Worker Parent (Gateway)
    participant Child as Isolated Subprocess
    participant Ext as Approved Source

    Admin->>API: POST /api/v1/trends/discover (CSRF + idempotency_key)
    API->>PG: Enqueue discover_trends job (short TX)
    API-->>Admin: 202 Accepted (job_id)
    Parent->>PG: Claim job (FOR UPDATE SKIP LOCKED)
    Parent->>Child: Spawn subprocess + init frame (protocol_version=2)
    Child->>Parent: IPC provider_request (fetch_approved_source, source_id)
    Parent->>PG: Verify active lease + source policy + reserve api_usage (if metered)
    Parent->>PG: Mark api_usage state = dispatching (commit before HTTP)
    Parent->>Ext: SafeHttpFetcher HTTPS GET (allowlist + SSRF + conditional ETag)
    Ext-->>Parent: Bounded response / 304 Not Modified
    Parent->>PG: Reconcile api_usage (confirmed / unknown)
    Parent-->>Child: IPC provider_response (sanitized payload)
    Child->>Child: defusedxml parse + normalize + fingerprint (CPU only)
    Child-->>Parent: IPC result frame (normalized trend candidates)
    Parent->>PG: Revalidate active lease + upsert trends/observations + complete job (single TX)
```

### Diagram 3 — Content Idea Generation Sequence (`generate_content_ideas`)

```mermaid
sequenceDiagram
    participant API as FastAPI Backend
    participant PG as PostgreSQL 17
    participant Parent as Worker Parent (Gateway)
    participant Child as Isolated Subprocess
    participant LLM as Gemini / Optional Groq

    API->>PG: Enqueue generate_content_ideas (channel_id, idempotency_key)
    Parent->>PG: Claim job + load channel_settings, inventory, eligible trends
    Parent->>Child: Spawn subprocess + init frame (zero YouTube trends, zero PII/secrets)
    Child->>Child: Compute dynamic volume (returns 0 if inventory full)
    Child->>Parent: IPC provider_request (generate_structured_ideas, prompt_context)
    Parent->>PG: Verify active lease + reserve RPM/TPM/RPD in api_usage + mark dispatching
    Parent->>LLM: Bounded HTTPS structured JSON request (timeout < deadline)
    LLM-->>Parent: JSON response + token usage (or 429/timeout)
    Parent->>PG: Reconcile api_usage (confirmed or unknown)
    Parent-->>Child: IPC provider_response
    Child->>Child: Validate schema, check citations, safety, originality, exact & near duplicates
    Child-->>Parent: IPC result frame (validated ideas + editorial_status)
    Parent->>PG: Revalidate active lease + insert content_ideas + audit_logs + complete job
```

### Diagram 8 — Failure, Retry & Crash Recovery Paths

```mermaid
flowchart TD
    Start["Worker Parent Dispatches Provider Call"] --> PreFail{"Failed Before Send?"}
    PreFail -->|Yes| Release["api_usage: reserved -> released"]
    Release --> RetryJob["Classify transient/permanent -> job retry_scheduled or failed"]
    PreFail -->|No| MarkDisp["Commit api_usage: state = dispatching"]
    MarkDisp --> NetCall["Execute Bounded HTTPS Call"]
    NetCall --> Resp{"Outcome"}
    Resp -->|200 Valid| Confirm["api_usage: confirmed (actual units)"]
    Resp -->|429 Rate Limit| Confirm429["api_usage: confirmed or unknown + honor Retry-After"]
    Confirm429 --> Fallback{"Verified Fallback Enabled & Eligible?"}
    Fallback -->|Yes| AltCall["New physical attempt_id -> reserve fallback provider"]
    Fallback -->|No| Defer["Defer job with bounded backoff + jitter (zero paid fallback)"]
    Resp -->|402 Billing Required| BlockPaid["Fail closed: billing_required_blocked (zero paid fallback)"]
    Resp -->|Timeout / Crash / Socket Drop| MarkUnknown["api_usage: dispatching -> unknown (never released)"]
    Confirm --> LeaseCheck{"Active Job Lease Valid?"}
    LeaseCheck -->|No| DropWrite["Abort domain persistence (stale worker); keep api_usage confirmed"]
    LeaseCheck -->|Yes| CommitDomain["Persist trends/content_ideas + complete job atomically"]
```

---

## 4. Database Architecture and Schema Contracts

Future Milestone 06 (`VF-048`) adds **5 normalized tables** in an additive Alembic migration chained to verified head `9f4a2c8e6b1d`, expanding the schema from `14` to **`19` application tables plus `alembic_version`**.

### Reuse of Existing `channel_settings` (Zero Column Duplication)
All existing `channel_settings` columns (`language`, `timezone`, `categories`, `custom_niches`, `target_regions`, `automation_mode`, `auto_generate`, `auto_publish`, `require_manual_review`, `daily_target`, `daily_generation_limit`, `version`) are reused directly. Optional Milestone 06 channel targeting and editorial preferences live inside existing `channel_settings.content_preferences` JSONB (strictly validated by Pydantic on write, bounded <= `16 KiB`):

| `content_preferences` Key | Type | Default | Semantics |
| --- | --- | --- | --- |
| `worldwide_targeting` | `boolean` | `false` | When `true`, channel accepts worldwide/global trends in addition to `target_regions`. |
| `secondary_languages` | `string[]` (0..5 ISO-639-1) | `[]` | Secondary languages eligible for trend matching at reduced weight vs. primary `language`. |
| `excluded_topics` | `string[]` (0..50, <=80 chars each) | `[]` | Hard-gate negative keywords/topics; matching trends/ideas are rejected regardless of popularity. |
| `audience_preferences` | `object` | `{}` | Bounded structured hints (tone, pacing, age-appropriateness band, educational vs. entertainment tilt). |
| `regional_relevance_mode` | `'strict' \| 'prefer' \| 'worldwide'` | `'prefer'` | Controls whether non-matching country trends are filtered out (`strict`) or down-weighted (`prefer`). |
| `editorial_guidelines` | `string` (<=500 chars) | `""` | Channel-owned untrusted text wrapped in strict untrusted-data delimiters during AI ideation. |
| `idea_inventory_target` | `integer` (`1..50`) | `daily_target * 3` | Desired buffer of `ready` ideas before dynamic generation stops emitting new AI requests. |

### Diagram 6 — Proposed Entity Relationships (Milestone 06 + Existing Core Anchors)

```mermaid
erDiagram
    users ||--o{ channels : owns
    channels ||--|| channel_settings : configures
    channels ||--o{ jobs : queues
    jobs ||--o{ job_attempts : executes
    trend_sources ||--o{ trends : produces
    trends ||--o{ trend_observations : tracks
    channels ||--o{ trends : "private manual topics"
    channels ||--o{ content_ideas : owns
    trends ||--o{ content_ideas : "primary_trend_id (SET NULL)"
    jobs ||--o{ content_ideas : "source_job_id (lineage)"
    content_ideas ||--o{ content_ideas : "retried_from_idea_id"
    jobs ||--o{ api_usage : "job_id (nullable lineage)"
    channels ||--o{ api_usage : "channel_id (nullable)"
```

### Critical Foreign Key, Ownership & Retention Contracts (PostgreSQL 17 + SQLAlchemy/Alembic)

1. **Why Blanket Composite `ON DELETE SET NULL` Is Invalid:**
   A composite foreign key `FOREIGN KEY (channel_id, source_job_id) REFERENCES jobs(channel_id, id) ON DELETE SET NULL` instructs PostgreSQL to nullify **both** `channel_id` and `source_job_id` when the referenced `jobs` row is deleted. Because `content_ideas.channel_id` is `NOT NULL`, every job retention deletion would fail with a `NOT NULL` constraint violation.
2. **PostgreSQL 17 Column-Specific `ON DELETE SET NULL (source_job_id)` vs. SQLAlchemy/Alembic Compatibility:**
   PostgreSQL 15+ (including PostgreSQL 17) supports column-specific `ON DELETE SET NULL (source_job_id)`. However, SQLAlchemy 2.x `ForeignKeyConstraint(..., ondelete="SET NULL")` does not natively emit column-list syntax in standard ORM metadata DDL, and raw `op.execute()` overrides can introduce autogenerate drift under `alembic check` (`verify_ci_migrations.py`).
3. **Retained Pattern for `VF-048` (Zero Alembic Drift, Compatible with Existing `purge_expired_terminal_jobs`):**
   - `content_ideas(channel_id, source_job_id) -> jobs(channel_id, id)`: declare composite `ForeignKeyConstraint(..., ondelete="RESTRICT")` so cross-channel job references are impossible at the DB layer and `alembic check` stays 100% clean.
   - `content_ideas(channel_id, retried_from_idea_id) -> content_ideas(channel_id, id)`: declare composite `ForeignKeyConstraint(..., ondelete="RESTRICT")` with `CHECK (retried_from_idea_id IS NULL OR retried_from_idea_id <> id)`.
   - `api_usage.job_id` (`jobs.id ON DELETE SET NULL`) and `api_usage.job_attempt_id` (`job_attempts.id ON DELETE SET NULL`): nullable single-column FKs so 30-day job cleanup **never blocks** quota retention and quota history survives job cleanup intact.
   - **Concurrency-Safe Transactional Detachment & Rollback Order (Extending `JobQueueService.purge_expired_terminal_jobs` in `backend/app/jobs/service.py`):**
     1. Lock eligible terminal leaf `jobs` (`status IN ('completed','failed','cancelled')`, `completed_at < cutoff`, `~has_child_retry`) with `FOR UPDATE SKIP LOCKED` (already implemented in Milestone 05).
     2. Re-verify no concurrent `retried_from_job_id` child appeared on any locked leaf.
     3. Atomically detach optional idea lineage inside the **same** transaction: `UPDATE content_ideas SET source_job_id = NULL, updated_at = clock_timestamp() WHERE source_job_id = ANY(:deletable_ids)` (safe against active workers because locked rows are terminal jobs `>= retention_days` old with no active lease).
     4. Delete child `job_attempts` (`DELETE FROM job_attempts WHERE job_id = ANY(:deletable_ids)`) — PostgreSQL automatically sets `api_usage.job_attempt_id = NULL`, preserving all quota rows.
     5. Delete leaf `jobs` (`DELETE FROM jobs WHERE id = ANY(:deletable_ids)`) — PostgreSQL automatically sets `api_usage.job_id = NULL`, preserving all quota rows.
     6. Commit atomically; any failure rolls back **all** steps (including `source_job_id` detachment), leaving zero partial detaches or orphaned history.
   - **Expired Trend Purge Order (Preserving Historical Idea Evidence):**
     1. Select expired `trends` (`expires_at <= clock_timestamp()`) locked with `FOR UPDATE SKIP LOCKED`.
     2. Delete dependent `trend_observations` first (`DELETE FROM trend_observations WHERE trend_id = ANY(:expired_ids)` — satisfies `ON DELETE RESTRICT`).
     3. Delete expired `trends` (`DELETE FROM trends WHERE id = ANY(:expired_ids)` — PostgreSQL automatically sets `content_ideas.primary_trend_id = NULL` via `ON DELETE SET NULL` while preserving immutable `content_ideas.evidence_refs` JSONB snapshots intact).
   - **Required PostgreSQL 17 Retention Integration Tests (`VF-056`):** Verify (a) job cleanup detaches `content_ideas.source_job_id` while preserving `content_ideas` and `api_usage` rows, (b) forced failure during `DELETE FROM jobs` rolls back `content_ideas.source_job_id` detachment atomically, (c) expired YouTube and general `trends` purge cleanly in `trend_observations -> trends` order without destroying `content_ideas.evidence_refs`, and (d) concurrent manual retry or generation cannot race destructively with retention sweeps.
4. **Additive Existing-Table Constraint on `channels` (`uq_channels_owner_id_id`):**
   - Existing `channels` (`backend/app/models/channel.py`) defines `PK (id)` and `ix_channels_owner_id_status`, but does **not** yet expose `UNIQUE (owner_id, id)`.
   - `VF-048` adds `UniqueConstraint("owner_id", "id", name="uq_channels_owner_id_id")` to `channels` so `trends` can enforce composite `FOREIGN KEY (owner_id, channel_id) REFERENCES channels(owner_id, id) ON DELETE RESTRICT`.
   - **Migration & Downgrade Safety:** Adding `UNIQUE (owner_id, id)` on existing `channels` is strictly additive and non-destructive — because `id` is already the primary key, `(owner_id, id)` is guaranteed unique for every existing row (zero data rewrite, minimal metadata lock on small table). Downgrade cleanly drops `trends` first and then drops `uq_channels_owner_id_id` on `channels`, preserving 100% of existing Milestone 01–05 rows.

### Justification for Bounded JSONB Evidence vs. a 6th Join Table
`content_ideas.evidence_refs`, `content_ideas.factual_claims`, and `trends.manual_evidence_refs` are stored as bounded, Pydantic-validated JSONB arrays rather than introducing a 6th join table:
- `content_ideas.evidence_refs` (`<= 16 KiB` app / `<= 24 KiB` DB text CHECK) preserves immutable source/trend citation snapshots after expired `trends` rows are purged, avoiding retention deadlocks and extra join overhead on a `2 GiB` host while keeping `content_ideas.primary_trend_id` as an indexed nullable FK (`ON DELETE SET NULL`).
- `trends.manual_evidence_refs` (`<= 12 KiB` app / `<= 18 KiB` DB text CHECK) keeps manual operator URLs strictly attached to the private manual `trends` row without creating a sparse 6th table.

---

### Table 15 (New 1 of 5): `trend_sources`

Registry of configured trend providers and approved RSS/Atom feeds with independent fail-closed policy flags.

| Column | PostgreSQL Type | Nullable | Default | Constraints / Notes |
| --- | --- | :---: | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `source_type` | `text` | No | — | `CHECK (source_type IN ('google_trends_rss','youtube_most_popular','curated_rss','wikimedia_pageviews','wikimedia_featured','manual_topic'))` |
| `source_key` | `text` | No | — | Stable slug (e.g., `google_trends_us`, `rss_nasa_breaking`, `wikimedia_en_top`); `U(source_type, source_key)` |
| `display_name` | `text` | No | — | `1..120` chars |
| `endpoint_url` | `text` | Yes | `NULL` | HTTPS-only canonical feed/base URL (required for `curated_rss`; `NULL` for `manual_topic`) |
| `provider_config` | `jsonb` | No | `'{}'::jsonb` | Bounded `<= 8 KiB` non-secret config (`geo`, `region_code`, `wiki_project`, `suggested_catalog_id`); **never API keys** |
| `is_enabled` | `boolean` | No | `false` | Fail-closed disabled by default until explicitly activated |
| `approval_status` | `text` | No | `'pending_review'` | `CHECK (approval_status IN ('suggested_disabled','pending_review','approved','revoked'))`; only `'approved'` may be enabled |
| `collection_permitted` | `boolean` | No | `false` | Independent policy capability flag (unknown = `false`) |
| `storage_permitted` | `boolean` | No | `false` | Independent policy capability flag |
| `derived_scoring_permitted` | `boolean` | No | `false` | Independent policy capability flag (hard-locked `false` for `youtube_most_popular`) |
| `ai_processing_permitted` | `boolean` | No | `false` | Independent policy capability flag (hard-locked `false` for `youtube_most_popular`) |
| `commercial_reuse_permitted` | `boolean` | No | `false` | Independent policy capability flag |
| `attribution_requirements` | `jsonb` | No | `'{}'::jsonb` | License tag (`CC0`, `CC-BY-SA-4.0`, `YouTube-ToS`, publisher notice), required link rules |
| `fetch_interval_seconds` | `integer` | No | `7200` | `CHECK (fetch_interval_seconds >= 900 AND fetch_interval_seconds <= 86400)` |
| `retention_max_days` | `integer` | No | `14` | `CHECK (retention_max_days >= 1 AND retention_max_days <= 90)` |
| `etag` | `text` | Yes | `NULL` | Conditional HTTP `If-None-Match` token |
| `last_modified_header` | `text` | Yes | `NULL` | Conditional HTTP `If-Modified-Since` value |
| `last_fetched_at` | `timestamptz` | Yes | `NULL` | Last successful fetch UTC |
| `last_failed_at` | `timestamptz` | Yes | `NULL` | Last failure UTC |
| `last_error_code` | `text` | Yes | `NULL` | Sanitized error code |
| `consecutive_failures` | `integer` | No | `0` | `CHECK (consecutive_failures >= 0)` |
| `version` | `integer` | No | `1` | `CHECK (version >= 1)` optimistic concurrency |
| `created_at` / `updated_at` | `timestamptz` | No | `now()` | UTC timestamps |

- **Composite Identity & Hard Provider Restrictions (DB Constraints — Cannot Be Overridden by Admin Config):**
  - `uq_trend_sources_source_type_source_key`: `UNIQUE (source_type, source_key)` (preserves logical source uniqueness).
  - `uq_trend_sources_id_source_type`: **`UNIQUE (id, source_type)`** (composite parent key enforcing exact `source_type` consistency on `trends`!).
  - `ck_trend_sources_youtube_policy`: `source_type <> 'youtube_most_popular' OR (derived_scoring_permitted = false AND ai_processing_permitted = false AND retention_max_days <= 30)`
  - `ck_trend_sources_enabled_requires_approved`: `is_enabled = false OR (approval_status = 'approved' AND collection_permitted = true AND storage_permitted = true)`
- **Immediate Policy Revocation Semantics (Effective Permission Rule):**
  - Historical `trends` rows store the snapshot eligibility flags copied at ingestion (`trends.ai_processing_permitted`, `trends.derived_scoring_permitted`).
  - However, **all** ranking queries, observation writes, and AI ideation queries MUST `INNER JOIN trend_sources ts ON ts.id = t.source_id AND ts.source_type = t.source_type` and evaluate effective permission as the logical **AND** of row and live source policy:
    - Effective derived scoring: `t.derived_scoring_permitted = true AND ts.derived_scoring_permitted = true AND ts.approval_status = 'approved'`
    - Effective AI processing: `t.ai_processing_permitted = true AND ts.ai_processing_permitted = true AND ts.approval_status = 'approved' AND ts.is_enabled = true`
  - Consequently, setting `approval_status = 'revoked'`, `is_enabled = false`, `ai_processing_permitted = false`, or `derived_scoring_permitted = false` on a `trend_sources` row **immediately blocks** further AI processing and derived scoring of all historical `trends` rows from that source — with zero backfill delay!
- **Indexes:** `uq_trend_sources_source_type_source_key`, `uq_trend_sources_id_source_type`, `I(is_enabled, source_type, last_fetched_at)`.

---

### Table 16 (New 2 of 5): `trends`

Normalized trend entries, strictly separating `public_shared` external trends from `private_channel` manual topics.

| Column | PostgreSQL Type | Nullable | Default | Constraints / Notes |
| --- | --- | :---: | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `source_id` | `uuid` | No | — | Part of composite `FK (source_id, source_type) → trend_sources(id, source_type) ON DELETE RESTRICT` |
| `source_type` | `text` | No | — | DB-enforced match against `trend_sources.source_type` via `fk_trends_source_id_source_type` (cannot drift or be spoofed!) |
| `visibility_scope` | `text` | No | `'public_shared'` | `CHECK (visibility_scope IN ('public_shared','private_channel'))` |
| `owner_id` | `uuid` | Yes | `NULL` | Part of composite `FK (owner_id, channel_id) → channels(owner_id, id) ON DELETE RESTRICT`; required iff `visibility_scope = 'private_channel'` |
| `channel_id` | `uuid` | Yes | `NULL` | Part of composite `FK (owner_id, channel_id) → channels(owner_id, id) ON DELETE RESTRICT`; required iff `visibility_scope = 'private_channel'` |
| `external_id` | `text` | Yes | `NULL` | Provider native ID (e.g., YouTube video ID, RSS GUID, Wikimedia page title); nullable for manual/GUID-less feeds |
| `canonical_url` | `text` | Yes | `NULL` | Validated `https://` canonical source URL |
| `publisher_name` | `text` | Yes | `NULL` | Attribution publisher/channel label (`<= 160` chars) |
| `title` | `text` | No | — | Normalized topic headline (`1..300` chars) |
| `summary_excerpt` | `text` | Yes | `NULL` | Bounded metadata/excerpt (`<= 600` chars; **never** full copyrighted article text) |
| `topic_fingerprint` | `text` | No | — | SHA-256 hex of canonical normalized topic string |
| `country_code` | `text` | Yes | `NULL` | ISO 3166-1 alpha-2 or `NULL` (global) |
| `language` | `text` | Yes | `NULL` | ISO 639-1 (`en`, etc.) |
| `derived_scoring_permitted` | `boolean` | No | `false` | Ingestion-time snapshot from `trend_sources`; hard-locked `false` for `youtube_most_popular` |
| `ai_processing_permitted` | `boolean` | No | `false` | Ingestion-time snapshot from `trend_sources`; hard-locked `false` for `youtube_most_popular` |
| `policy_metadata` | `jsonb` | No | `'{}'::jsonb` | License, attribution notice, permitted fields (`<= 8 KiB` app / `12 KiB` DB text CHECK) |
| `manual_evidence_refs` | `jsonb` | No | `'[]'::jsonb` | **Manual topic evidence URLs contract** (see dedicated section below; `<= 12 KiB` app / `18 KiB` DB text CHECK; forced `'[]'::jsonb` for non-manual rows) |
| `status` | `text` | No | `'active'` | `CHECK (status IN ('active','expired','suppressed','deleted'))` |
| `first_seen_at` | `timestamptz` | No | `now()` | First ingestion UTC |
| `last_seen_at` | `timestamptz` | No | `now()` | Most recent confirmation UTC |
| `provider_refreshed_at` | `timestamptz` | No | `now()` | Last authoritative refresh from upstream provider (never bumped by local reads!) |
| `expires_at` | `timestamptz` | No | — | Hard expiration UTC (`CHECK (expires_at > first_seen_at)`) |
| `version` | `integer` | No | `1` | `CHECK (version >= 1)` |
| `created_at` / `updated_at` | `timestamptz` | No | `now()` | UTC timestamps |

- **Composite Source-Type & Ownership Integrity Constraints (DB-Enforced):**
  - `fk_trends_source_id_source_type`: `FOREIGN KEY (source_id, source_type) REFERENCES trend_sources(id, source_type) ON DELETE RESTRICT` — makes mismatched `(source_id, source_type)` impossible at the database engine layer.
  - `fk_trends_owner_channel`: `FOREIGN KEY (owner_id, channel_id) REFERENCES channels(owner_id, id) ON DELETE RESTRICT` — under PostgreSQL `MATCH SIMPLE`, `public_shared` rows (`owner_id IS NULL AND channel_id IS NULL`) pass cleanly while `private_channel` rows (`owner_id IS NOT NULL AND channel_id IS NOT NULL`) are **provably constrained** to reference a `channel_id` owned by that exact `owner_id`.
  - `ck_trends_visibility_ownership`: `(visibility_scope = 'public_shared' AND owner_id IS NULL AND channel_id IS NULL AND source_type <> 'manual_topic') OR (visibility_scope = 'private_channel' AND owner_id IS NOT NULL AND channel_id IS NOT NULL AND source_type = 'manual_topic')`
  - `ck_trends_manual_evidence_scope`: `jsonb_typeof(manual_evidence_refs) = 'array' AND octet_length(manual_evidence_refs::text) <= 18432 AND (source_type = 'manual_topic' OR manual_evidence_refs = '[]'::jsonb)`
- **Manual Evidence URLs Storage Contract (`trends.manual_evidence_refs`):**
  - **Persistence Location:** Stored directly on the private manual `trends` row in `trends.manual_evidence_refs` (`JSONB` array, avoiding a 6th table).
  - **JSON Schema:** Array of `0..5` objects: `{"url": "https://...", "label": "optional <= 120 chars", "verification_status": "unverified_manual_link", "submitted_at": "<UTC ISO-8601>"}`.
  - **Bounds & Validation:** Maximum **5** URLs per manual topic; maximum **2,048** characters per URL; compact UTF-8 app limit **12 KiB** (`12,288` B) / DB `octet_length(::text)` limit **18 KiB** (`18,432` B); strict `https://` scheme (no embedded credentials/user-info, no private/loopback/link-local/metadata hostnames or IPs).
  - **Strict Non-Fetching & Non-Promotion:** Manual evidence URLs are **never** automatically fetched by FastAPI or the AI worker (zero outbound SSRF surface) and are **never** automatically promoted from `unverified_manual_link` to `verified`.
  - **Ownership, Retention & Propagation into `content_ideas`:** Inherits the parent `trends` row's `private_channel` `(owner_id, channel_id)` isolation and `expires_at` (`1..90` days) TTL. When a manual topic feeds `generate_content_ideas`, its links are copied as immutable snapshot items into `content_ideas.evidence_refs` retaining `verification_status: "unverified_manual_link"` — so `factual` claims relying solely on unverified manual links still route to `review_required` until the administrator explicitly reviews and approves them.
- **Handling Missing `external_id` & PostgreSQL `NULL` Uniqueness:**
  - Because PostgreSQL treats `NULL <> NULL` in standard unique constraints, `trends` defines three partial unique indexes:
    1. `ux_trends_source_external_id ON trends (source_id, external_id) WHERE external_id IS NOT NULL`
    2. `ux_trends_public_fingerprint_no_ext ON trends (source_id, topic_fingerprint) WHERE external_id IS NULL AND visibility_scope = 'public_shared'`
    3. `ux_trends_private_channel_fingerprint ON trends (channel_id, topic_fingerprint) WHERE visibility_scope = 'private_channel' AND status = 'active'`
- **YouTube Hard Compliance CHECK & Composite Key:**
  - `ck_trends_youtube_policy`: `source_type <> 'youtube_most_popular' OR (derived_scoring_permitted = false AND ai_processing_permitted = false AND expires_at <= provider_refreshed_at + interval '30 days')`
  - Parent composite unique `uq_trends_id_derived_eligible (id, derived_scoring_permitted)` enables `trend_observations` to reject YouTube rows at the DB layer.
- **Required Negative Database Test Cases (`VF-048` / `VF-056`):**
  1. Insert `trends` with `source_type = 'google_trends_rss'` referencing a `trend_sources` row of `source_type = 'youtube_most_popular'` → rejected with SQLSTATE `23503` (`fk_trends_source_id_source_type`).
  2. Insert `private_channel` `trends` with `(owner_id = user_A, channel_id = channel_owned_by_user_B)` → rejected with SQLSTATE `23503` (`fk_trends_owner_channel`).
  3. Insert `trends` with `source_type = 'youtube_most_popular'` and `derived_scoring_permitted = true` or `ai_processing_permitted = true` or `expires_at = provider_refreshed_at + interval '31 days'` → rejected with SQLSTATE `23514` (`ck_trends_youtube_policy`).
  4. Insert `trend_observations` referencing a `youtube_most_popular` trend → rejected with SQLSTATE `23503` (`fk_trend_observations_trend_derived_eligible`).
  5. Insert non-manual `trends` row with non-empty `manual_evidence_refs` → rejected with SQLSTATE `23514` (`ck_trends_manual_evidence_scope`).

---

### Table 17 (New 3 of 5): `trend_observations`

Bounded historical snapshots for velocity computation on permitted sources **only**.

| Column | PostgreSQL Type | Nullable | Default | Constraints / Notes |
| --- | --- | :---: | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `trend_id` | `uuid` | No | — | Part of composite FK to `trends` |
| `derived_scoring_permitted` | `boolean` | No | `true` | `CHECK (derived_scoring_permitted = true)` — **enforces YouTube exclusion at DB layer!** |
| `observed_at` | `timestamptz` | No | `now()` | Snapshot timestamp UTC |
| `observation_bucket` | `timestamptz` | No | — | Truncated hour/day bucket for source-specific dedup `U(trend_id, observation_bucket)` |
| `rank_position` | `integer` | Yes | `NULL` | `CHECK (rank_position IS NULL OR rank_position >= 1)` |
| `popularity_value` | `numeric(18,4)` | Yes | `NULL` | Raw source-specific permitted indicator (e.g., Wikimedia daily pageviews, RSS mention count) |
| `popularity_unit` | `text` | Yes | `NULL` | Explicit unit (`wikimedia_daily_views`, `rss_feed_mentions`, `google_trends_approx_traffic`) |
| `created_at` | `timestamptz` | No | `now()` | UTC |

- **Cross-Table YouTube Exclusion Without Cross-Table `CHECK` Subqueries:**
  PostgreSQL forbids subqueries in `CHECK` constraints. Instead, `trend_observations` enforces `CHECK (derived_scoring_permitted = true)` paired with composite `FOREIGN KEY (trend_id, derived_scoring_permitted) REFERENCES trends(id, derived_scoring_permitted) ON DELETE RESTRICT` (`fk_trend_observations_trend_derived_eligible`). Because every `youtube_most_popular` row in `trends` is constrained to `derived_scoring_permitted = false`, PostgreSQL **physically rejects** any attempt to insert a `trend_observations` row referencing a YouTube trend with SQLSTATE `23503`.
- **Retention & Ordered Purge:** Cap retention at 30 days (or parent `trends.expires_at`); purge deletes `trend_observations` first, then eligible expired `trends`.

---

### Table 18 (New 4 of 5): `content_ideas`

Channel-scoped original short-form video concepts with evidence, originality, safety, and editorial workflow state.

| Column | PostgreSQL Type | Nullable | Default | Constraints / Notes |
| --- | --- | :---: | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `channel_id` | `uuid` | No | — | `FK → channels(id) ON DELETE RESTRICT` |
| `primary_trend_id` | `uuid` | Yes | `NULL` | `FK → trends(id) ON DELETE SET NULL` |
| `source_job_id` | `uuid` | Yes | `NULL` | Composite `FK (channel_id, source_job_id) → jobs(channel_id, id) ON DELETE RESTRICT` (explicitly detached inside `purge_expired_terminal_jobs`) |
| `retried_from_idea_id` | `uuid` | Yes | `NULL` | Composite `FK (channel_id, retried_from_idea_id) → content_ideas(channel_id, id) ON DELETE RESTRICT`; `CHECK (retried_from_idea_id IS NULL OR retried_from_idea_id <> id)` |
| `niche_slug` | `text` | No | — | Matches channel predefined/custom niche slug (`2..48` chars) |
| `title` | `text` | No | — | `5..160` chars |
| `hook` | `text` | No | — | Opening 3-second hook (`5..240` chars) |
| `creative_angle` | `text` | No | — | Original differentiation angle (`10..400` chars) |
| `concept_summary` | `text` | No | — | Structured concept outline (`20..1200` chars; bounded to block full scripts) |
| `suggested_format` | `text` | No | — | Short-form structure tag (`explainer`, `story_twist`, `listicle`, `myth_bust`, `satire_skit`, `mystery_breakdown`) |
| `target_language` | `text` | No | — | ISO 639-1 matching channel primary/secondary language |
| `target_audience` | `jsonb` | No | `'{}'::jsonb` | Target regions/worldwide + audience profile snapshot |
| `content_classification` | `text` | No | — | `CHECK (content_classification IN ('factual','satire','fiction','opinion'))` |
| `fingerprint` | `text` | No | — | Canonical SHA-256 hex (`U(channel_id, fingerprint)`) |
| `similarity_tokens` | `text[]` | No | `'{}'::text[]` | Bounded canonical tokens for fast PG/Python near-duplicate checks |
| `evidence_refs` | `jsonb` | No | `'[]'::jsonb` | Bounded validated array of source/trend citation snapshots (`<= 16 KiB` app / `24 KiB` DB) |
| `factual_claims` | `jsonb` | No | `'[]'::jsonb` | Extracted claims + claim-level verification status (`supported`, `unverified`, `not_applicable`) |
| `originality_report` | `jsonb` | No | `'{}'::jsonb` | Max channel similarity, max owner cross-channel similarity, max source-excerpt overlap |
| `quality_assessment` | `jsonb` | No | `'{}'::jsonb` | Trend score, channel relevance score, content quality score, heuristic engagement (`is_heuristic: true`), evidence confidence |
| `risk_flags` | `text[]` | No | `'{}'::text[]` | Structured risk tags (`unverified_claim`, `near_duplicate`, `excluded_topic`, `policy_sensitive`, `prompt_injection_detected`) |
| `safety_status` | `text` | No | `'review_required'` | `CHECK (safety_status IN ('passed','review_required','rejected'))` |
| `editorial_status` | `text` | No | `'proposed'` | `CHECK (editorial_status IN ('proposed','review_required','ready','rejected','archived'))` |
| `provider_name` | `text` | Yes | `NULL` | e.g., `gemini`, `groq`, `manual` |
| `model_id` | `text` | Yes | `NULL` | Exact runtime model identifier used (never hardcoded) |
| `prompt_version` | `text` | Yes | `NULL` | Versioned prompt template tag |
| `reviewed_by` | `uuid` | Yes | `NULL` | `FK → users(id) ON DELETE RESTRICT` |
| `reviewed_at` | `timestamptz` | Yes | `NULL` | UTC timestamp of operator review |
| `review_note` | `text` | Yes | `NULL` | Sanitized operator note (`<= 500` chars) |
| `version` | `integer` | No | `1` | `CHECK (version >= 1)` optimistic concurrency |
| `created_at` / `updated_at` | `timestamptz` | No | `now()` | UTC timestamps |

- **DB-Enforced vs. Transactional Service-Level Invariants for `primary_trend_id` & `evidence_refs`:**
  - **DB-Enforced Invariants:** `content_ideas.channel_id -> channels.id` (`ON DELETE RESTRICT`), `uq_content_ideas_channel_id_id (channel_id, id)` (for Milestone 07 `scripts`), composite `source_job_id` & `retried_from_idea_id` same-channel FKs, `U(channel_id, fingerprint)`, and `ck_content_ideas_ready_requires_safety` (`editorial_status <> 'ready' OR safety_status = 'passed'`).
  - **Transactional Service-Level Validation (Mandatory Before Every `content_ideas` Insert/Update):** Because `primary_trend_id` can reference either a `public_shared` trend (`channel_id IS NULL`) or a `private_channel` manual topic (`channel_id = target_channel.id`), a single static composite FK cannot allow both simultaneously. Therefore, inside the same lease-fenced write transaction, the ideation service MUST re-query every referenced `trend_id` (`primary_trend_id` + all `trend_id` entries inside `evidence_refs`) joined to `trend_sources` and fail closed (`400` / permanent validation error) if **any** referenced trend is:
    1. A `private_channel` topic whose `(owner_id, channel_id)` does not match `(target_channel.owner_id, target_channel.id)` (blocks foreign private topic leakage across owners or channels);
    2. A `youtube_most_popular` record OR any record where `t.ai_processing_permitted = false` or `ts.ai_processing_permitted = false` or `ts.approval_status <> 'approved'`;
    3. Expired (`t.expires_at <= clock_timestamp()`) or non-active (`t.status <> 'active'`).
- **Indexes:** `uq_content_ideas_channel_id_id`, `U(channel_id, fingerprint)`, `I(channel_id, editorial_status, created_at DESC)`, `I(primary_trend_id)`, `I(channel_id, source_job_id)`.

---

### Table 19 (New 5 of 5): `api_usage`

Atomic PostgreSQL quota reservation, dispatch-marker, and consumption ledger.

| Column | PostgreSQL Type | Nullable | Default | Constraints / Notes |
| --- | --- | :---: | --- | --- |
| `id` | `uuid` | No | `gen_random_uuid()` | `PK` |
| `provider` | `text` | No | — | Lowercase slug (`gemini`, `groq`, `youtube`, `wikimedia`) |
| `model_id` | `text` | No | `''` | Exact model ID for model-specific limits, or `''` for provider-global / model-less limits (prevents PostgreSQL `NULL` uniqueness gaps!) |
| `quota_scope` | `text` | No | — | Non-secret logical scope slug (`gemini_default_project`, `groq_default_org`, `youtube_default_project`) — **never raw API keys** |
| `metric` | `text` | No | — | `CHECK (metric IN ('rpm','rpd','tpm','itpm','otpm','tpd','quota_units','search_calls_day','videos_insert_calls_day'))` |
| `logical_operation_id` | `text` | No | — | Stable correlation ID for the logical operation (e.g., job + step) |
| `physical_attempt_id` | `uuid` | No | — | Unique UUID per physical outbound HTTP request (retries get new `physical_attempt_id`!) |
| `request_key` | `text` | No | — | Deterministic `<physical_attempt_id>:<metric>`; `U(provider, model_id, quota_scope, metric, request_key)` |
| `channel_id` | `uuid` | Yes | `NULL` | `FK → channels(id) ON DELETE RESTRICT` |
| `job_id` | `uuid` | Yes | `NULL` | `FK → jobs(id) ON DELETE SET NULL` (does not block job retention!) |
| `job_attempt_id` | `uuid` | Yes | `NULL` | `FK → job_attempts(id) ON DELETE SET NULL` |
| `window_kind` | `text` | No | — | `CHECK (window_kind IN ('rolling_seconds','calendar_day_tz'))` |
| `bucket_start` | `timestamptz` | No | — | Window start UTC (for `calendar_day_tz`, exact midnight in provider timezone converted to UTC; updated atomically if revalidated across rollover before dispatch) |
| `bucket_end` | `timestamptz` | No | — | `CHECK (bucket_end > bucket_start)` |
| `units_reserved` | `bigint` | No | — | `CHECK (units_reserved >= 0)` |
| `units_confirmed` | `bigint` | Yes | `NULL` | `CHECK (units_confirmed IS NULL OR units_confirmed >= 0)` |
| `dispatched_at` | `timestamptz` | Yes | `NULL` | Durable dispatch marker committed **before** external HTTP send (strictly `NULL` while `reserved`, `released`, or `expired`) |
| `state` | `text` | No | `'reserved'` | `CHECK (state IN ('reserved','dispatching','confirmed','released','unknown','expired'))` |
| `expires_at` | `timestamptz` | No | — | Short pre-dispatch reservation TTL (`created_at + 60s`) |
| `reconciled_at` | `timestamptz` | Yes | `NULL` | UTC reconciliation timestamp |
| `provider_status_code` | `integer` | Yes | `NULL` | HTTP status (`200`, `429`, `402`, `503`, etc.) |
| `failure_code` | `text` | Yes | `NULL` | Sanitized classification (`timeout`, `rate_limited`, `billing_required_blocked`, etc.) |
| `created_at` / `updated_at` | `timestamptz` | No | `now()` | UTC timestamps |

- **Strengthened State & Dispatch CHECK Invariants:**
  - `ck_api_usage_dispatched_requires_marker`: `state NOT IN ('dispatching','confirmed','unknown') OR dispatched_at IS NOT NULL`
  - `ck_api_usage_non_dispatched_forbids_marker`: **`state NOT IN ('reserved','released','expired') OR dispatched_at IS NULL`** (explicitly forbids `dispatched_at` on `reserved` as well as `released` and `expired`!)
  - `ck_api_usage_confirmed_requires_units`: `state <> 'confirmed' OR (units_confirmed IS NOT NULL AND reconciled_at IS NOT NULL)`
- **Indexes:** `U(provider, model_id, quota_scope, metric, request_key)`, `I(provider, model_id, quota_scope, metric, bucket_start, state)`, `I(provider, model_id, quota_scope, metric, dispatched_at) WHERE dispatched_at IS NOT NULL` (fast rolling-window dispatched scan), `I(provider, model_id, quota_scope, metric, created_at) WHERE state = 'reserved'` (fast active pre-dispatch reservation scan), `I(channel_id, created_at)`, `I(job_id)`.

---

### Canonical Field Mapping (Authoritative `VF-048` Names vs. Issue `#55` Planning Shorthand)

Issue `#55` (`VF-048`) was created during Phase 0 before detailed schema normalization. `VF-048` MUST implement the **authoritative VF-047A column and constraint names** below (preserving every approved functional requirement without modifying historical GitHub issue text):

| Table | Issue `#55` Planning Shorthand | Authoritative `VF-048` Column / Constraint Name | Rationale |
| --- | --- | --- | --- |
| `trend_sources` | `base_url` | **`endpoint_url`** | Clarifies exact feed/API endpoint URL vs. arbitrary base host. |
| `trend_sources` | `poll_interval_seconds` | **`fetch_interval_seconds`** | Matches `last_fetched_at` and avoids confusion with worker queue poll interval. |
| `trend_sources` | `is_ai_eligible` | **`ai_processing_permitted`** | Aligns with the 5 independent policy capability flags (`collection_`, `storage_`, `derived_scoring_`, `ai_processing_`, `commercial_reuse_permitted`). |
| `trend_sources` | `is_derived_scoring_eligible` | **`derived_scoring_permitted`** | Same 5-flag policy consistency; composite-referenced by `trends` and `trend_observations`. |
| `trend_sources` | `attribution_policy` | **`attribution_requirements`** | Consistent with JSONB object storing structured license/link rules. |
| `trend_sources` | `last_modified` | **`last_modified_header`** | Avoids ambiguity with `updated_at` timestamp. |
| `trends` | `is_ai_eligible` / `is_derived_scoring_eligible` | **`ai_processing_permitted`** / **`derived_scoring_permitted`** | Identical naming across `trend_sources`, `trends`, and `trend_observations`. |
| `trends` | `metadata_jsonb` | **`policy_metadata`** (+ explicit **`manual_evidence_refs`**) | Separates provider attribution/license metadata from manual evidence URLs with distinct size/scope CHECKs. |
| `trend_observations` | `is_velocity_eligible` | **`derived_scoring_permitted`** (`CHECK = true` + composite FK) | Directly matches parent `uq_trends_id_derived_eligible (id, derived_scoring_permitted)`. |
| `content_ideas` | `creative_concept` | **`concept_summary`** | Distinguishes concise structured outline (`<= 1200` chars) from full scripts (Milestone 07). |
| `content_ideas` | `original_angle` | **`creative_angle`** | Consistent with REST API response field `creative_angle`. |
| `content_ideas` | `target_regions` | **`target_audience`** (JSONB containing `target_regions`, `worldwide_targeting`, `audience_preferences`) | Avoids duplicating `channel_settings.target_regions` while capturing full immutable targeting snapshot. |
| `content_ideas` | `normalized_tokens` | **`similarity_tokens`** | Clarifies purpose (token Jaccard near-duplicate matching). |
| `api_usage` | `U(provider, quota_scope, metric, request_key)` | **`U(provider, model_id, quota_scope, metric, request_key)`** (`model_id NOT NULL DEFAULT ''`) | Prevents cross-model key/bucket collisions while allowing `model_id = ''` for provider-global caps. |

---

## 5. Official Provider Feasibility & Policy Matrix (Reverified `2027-01-01`)

### Explicit Corrections to Phase 0 Planning Assumptions
1. **YouTube Data API v3 Quota Model (Corrected):** Phase 0 stated `search.list` consumes 100 units from the shared 10,000-unit daily pool. Official YouTube Data API v3 quota documentation now allocates **separate daily buckets** resetting at midnight Pacific Time:
   - `search.list`: **1 unit/call** in its own separate **100 calls/day** bucket.
   - `videos.insert`: **1 unit/call** in its own separate **100 calls/day** bucket.
   - General pool (`videos.list`, `channels.list`, `playlistItems.list`, `commentThreads.list`, etc.): **10,000 units/day** (`videos.list` = **1 unit/call**; `captions.list` = `50` units; `captions.download` = `200` units).
   - Never hardcode universal quota figures; verify exact active project caps in Google Cloud Console (`IAM & Admin > Quotas`).
2. **Gemini Model Identifiers & Deprecation Policy (Corrected):** Rather than pinning any specific model name or deprecation date in application logic, all Gemini model IDs MUST be operator-configured via environment variables and verified live in Google AI Studio (`https://aistudio.google.com/rate-limit`). Free-tier access covers select Flash/Flash-Lite efficiency models without billing, while flagship/reasoning models may be Paid-only; exact RPM/TPM/RPD caps vary dynamically by project and model.
3. **Groq Free-Tier Limits (Corrected):** `30 RPM` / `1,000 RPD` / `8,000 TPM` / `200,000 TPD` are illustrative model-specific figures (e.g., open-weight chat models), **not** universal constants across all models or organizations. Some accounts separate `ITPM` and `OTPM`; preview models carry lower limits (e.g., `3–10 RPM`). Exact limits must be configured per selected model after checking `https://console.groq.com/settings/limits`.
4. **Gemini EEA/UK/Switzerland Restriction vs. Video Audience:** Under Gemini API Additional Terms, the EEA/UK/Switzerland Paid-Services requirement applies to **API client users/operators in those regions**, which is distinct from the **geographic target audience** of generated short-form videos. Operators located in EEA/UK/Switzerland must verify current Gemini regional eligibility before enabling Gemini free tier.

### Provider Policy & Capability Matrix

| Provider | Official Docs (Verified `2027-01-01`) | Auth & Billing | Quota & Reset | Retention, Attribution & Policy Hard Rules | Privacy & Commercial Notes | Fallback Behavior |
| --- | --- | --- | --- | --- | --- | --- |
| **Google Trends RSS** | `https://trends.google.com/trending/rss?geo={CC}` | None · `$0` | Best-effort public RSS (no published SLA; poll `>= 2h` with `ETag`/`If-Modified-Since`) | Country `geo` ISO 3166-1 alpha-2; preserve source links/attribution; **no undocumented JSON scraping**; short TTL (`24–72h`); RSS availability does **not** grant unrestricted commercial/AI reuse of linked publisher articles | Public search headlines only; store metadata/titles, never full linked articles | Skip gracefully on HTTP failure/format drift; never fail other sources |
| **YouTube Data API v3** | [videos.list](https://developers.google.com/youtube/v3/docs/videos/list) · [Quota](https://developers.google.com/youtube/v3/getting-started#quota) · [Developer Policies](https://developers.google.com/youtube/terms/developer-policies) · [Derived Metrics & Storage](https://developers.google.com/youtube/terms/additional-policies-derived-metrics-data-storage) | Google Cloud API Key · `$0` | Separate daily buckets (`10,000` general units/day where `videos.list` = `1` unit; `search.list` `100` calls/day; `videos.insert` `100` calls/day); resets **midnight PT** | **Hard <=30-day refresh/delete ceiling** (Sec. III.E.4; local cache reads NEVER extend `provider_refreshed_at`); **zero unauthorized derived metrics, cross-owner aggregation, AI ingestion, video downloading, scraping, or `trend_observations`**; mandatory YouTube attribution & watch links | Isolated strictly to `GET /api/v1/trends/youtube` discovery tab (`derived_scoring_permitted=false`, `ai_processing_permitted=false`) | Disable cleanly if unconfigured or quota exhausted; never impacts general pipeline |
| **Curated RSS / Atom** | Standard RSS 2.0 / Atom 1.0 over HTTPS | None · `$0` | Per-feed polite interval (`>= 1h`), `ETag`/`If-Modified-Since` | Suggested catalog entries ship **all disabled by default** (`approval_status='suggested_disabled'`); explicit operator verification of publisher terms, copyright, and attribution required before enabling; store title + canonical URL + bounded excerpt only | Unverified feeds remain disabled; `defusedxml` + strict SSRF IP/redirect guard | Per-feed failure increments `consecutive_failures` with backoff |
| **Wikimedia / Wikipedia** | [Wikimedia REST API](https://api.wikimedia.org/) · [Analytics Pageviews](https://wikimedia.org/api/rest_v1/) · [User-Agent Policy](https://meta.wikimedia.org/wiki/User-Agent_policy) | Mandatory descriptive `User-Agent` · `$0` | Edge-enforced dynamic fair use (`<= 2` concurrent sequential requests; honor `429` + `Retry-After`) | Pageview statistics: **CC0 1.0**; article summaries/text: **CC BY-SA 4.0** (attribution required); **popularity is never independent proof of factual accuracy** | Public encyclopedic data; respect CC BY-SA 4.0 attribution on any summary reuse | Backoff on `429`; skip cleanly on outage |
| **Manual Topics** | Internal authenticated API (`POST /api/v1/trends/manual`) | Admin MFA + CSRF · `$0` | Local channel-scoped | `visibility_scope='private_channel'` (`owner_id` + `channel_id` isolated); manual evidence URLs stored as **unverified external links** and **never** auto-fetched by server/worker | Private to owning channel; zero cross-owner visibility | Synchronous DB validation (`201` / `409` duplicate) |
| **Gemini API (Primary AI)** | [Models](https://ai.google.dev/gemini-api/docs/models) · [Rate Limits](https://ai.google.dev/gemini-api/docs/rate-limits) · [Pricing](https://ai.google.dev/gemini-api/docs/pricing) · [Terms](https://ai.google.dev/gemini-api/terms) | Google AI Studio API Key · `$0` (no billing linked) | Project-shared `RPM`, `TPM`, `RPD` (dynamic per project/model in AI Studio; `RPD` resets **midnight PT**; rolling 60s for RPM/TPM) | Configurable model ID; native JSON Schema `response_schema`; `429` never triggers paid billing when unlinked; `402`/billing errors fail closed | **Free tier prompts/responses may be reviewed & used by Google to improve products** — strictly scrub PII, secrets, and private internal data; check operator regional eligibility (EEA/UK/CH terms) | Optional Groq fallback on transient/quota errors only (**never** on safety/policy denial); else defer job |
| **Groq Free Plan (Optional Fallback)** | [Rate Limits](https://console.groq.com/docs/rate-limits) · [Structured Outputs](https://console.groq.com/docs/structured-outputs) · [Console Limits](https://console.groq.com/settings/limits) | Groq API Key · `$0` (no card; **disabled by default**) | Org-wide per-model `RPM`, `RPD`, `TPM` (or `ITPM`/`OTPM`), `TPD` — verified per org/model, never assumed universal | Explicit owner opt-in required; verify selected model supports `response_format: {type: "json_schema"}` and compact prompt fits org TPM cap; **never** activate paid tier | Free inference not used for model training by default (logged up to 30 days for safety/abuse monitoring); scrub PII/secrets anyway | If disabled, ineligible, or throttled → defer job cleanly with bounded backoff |

---

## 6. Trusted Parent-Side Provider Gateway & IPC Protocol v2

### Diagram 4 — Trust Boundaries & Credential Containment

```mermaid
flowchart TB
    subgraph TrustedParent["Trusted Worker Parent Process"]
        Exec["JobExecutor and Heartbeat Thread"]
        GW["Bounded Provider Gateway Thread - max in-flight 1"]
        Secrets["Runtime Env Secrets - GEMINI_API_KEY, optional YOUTUBE and GROQ"]
        Quota["QuotaService - api_usage ledger"]
        Fetcher["SafeHttpFetcher - HTTPS Allowlist, DNS IP Check, Redirect Guard"]
    end
    subgraph IsolatedChild["Isolated Handler Subprocess - cwd attempt_dir"]
        Handler["Allowlisted Static Factory Handler"]
        Parser["defusedxml, Normalization, Ranking, Schema Check"]
    end
    PG[("PostgreSQL 17")]
    Ext["Approved External HTTPS Endpoints"]

    Exec -->|"Short TX: Lease and Persist"| PG
    GW -->|"Short TX: Reserve, Dispatch, Reconcile"| Quota
    Quota --> PG
    GW --- Secrets
    GW --> Fetcher
    Fetcher --> Ext
    Exec <-->|"NDJSON IPC v2: stdin and stdout bounded frames"| Handler
    Handler --- Parser
```

### IPC Protocol v2 Specification (Backward-Compatible with Milestone 05 v1)
- **Version Negotiation:** Parent `init` frame includes `"protocol_version": 2` alongside existing Milestone 05 fields (`handler_factory_id`, `validated_input_dict`, `job_id`, `channel_id`, `attempt_id`, `attempt_number`, `job_type`, `temp_dir_str`, `execution_deadline_at`). v1 handlers without provider gateway calls continue working identically; child `stdin` listener accepts both v2 JSON `{"protocol_version": 2, "type": "cancel", "reason": "..."}` and legacy v1 plain `"CANCEL"` line.
- **Message Types & Envelopes:**
  - Child → Parent (`stdout`):
    - `progress`: existing Milestone 05 frame (`percent`, `message`).
    - `provider_request`:
      ```json
      {
        "protocol_version": 2,
        "type": "provider_request",
        "correlation_id": "8e1c4a20-0001-4000-8000-000000000001",
        "operation": "fetch_approved_source",
        "payload": {
          "source_id": "3c4b5a60-0001-4000-8000-000000000010",
          "conditional_etag": "W/\"abc123\""
        }
      }
      ```
    - `provider_request` (AI ideation): `operation = "generate_structured_ideas"`, `payload` contains strictly sanitized prompt context + requested candidate count + target schema version (handler **never** passes URLs, headers, API keys, model overrides outside allowlist, or raw DB queries).
    - `result`: existing Milestone 05 terminal frame (`kind: "ok" | "cancelled" | "error"`, `output` or sanitized error).
  - Parent → Child (`stdin`):
    - `provider_response`:
      ```json
      {
        "protocol_version": 2,
        "type": "provider_response",
        "correlation_id": "8e1c4a20-0001-4000-8000-000000000001",
        "status": "ok",
        "provider": "google_trends_rss",
        "http_status": 200,
        "not_modified": false,
        "etag": "W/\"def456\"",
        "body_text": "<rss>...</rss>",
        "usage": { "input_tokens": 0, "output_tokens": 0 }
      }
      ```
      *(On failure: `"status": "error"`, `"error_code": "quota_exhausted" | "rate_limited" | "timeout" | "provider_unavailable" | "policy_blocked" | "billing_required_blocked"`, `"retryable": true|false`, `"retry_after_seconds": 60`, sanitized `"message"` — zero credentials or raw headers.)*
- **Strict Caps & Safety Controls:**
  - `MAX_IPC_INIT_BYTES = 262_144` (256 KiB), `MAX_IPC_LINE_BYTES = 524_288` (512 KiB for bounded RSS/AI responses), `MAX_PROVIDER_REQUEST_BYTES = 65_536` (64 KiB), `MAX_PROVIDER_RESPONSE_BYTES = 393_216` (384 KiB).
  - `MAX_PROVIDER_CALLS_PER_JOB`: `10` for `discover_trends`, `3` for `generate_content_ideas` (preventing runaway loops).
  - **Duplicate Correlation ID Handling:** Parent caches responses by `correlation_id` per attempt; duplicate `correlation_id` returns the cached response (or error if still in-flight) without re-dispatching an external billable call.
  - **Malformed Frame Handling:** Oversized line, invalid JSON, unknown `operation`, or forbidden field immediately terminates the subprocess and fails the attempt permanently (`worker_ipc_protocol_error`).
  - **Non-Blocking Concurrency Model (Critical Execution Requirement):**
    - `JobExecutor` keeps its existing independent threads: (1) **Heartbeat & Lease-Renewal Thread**, (2) **Stdout Protocol Reader Thread**, (3) **Stderr Drainer Thread**, and (4) **Supervisor / Deadline Loop** — and adds (5) a dedicated **Bounded Provider Gateway Thread** (`queue.Queue(maxsize=1)`, strictly `1` in-flight external request per job).
    - When stdout reader receives `provider_request`, it enqueues onto the gateway thread and immediately returns to draining `stdout` (preventing pipe deadlock).
    - The gateway thread enforces `request_timeout = min(provider_timeout, remaining_deadline_seconds() - safety_buffer)` and honors the shared `cancel_event` (closing the HTTP client cleanly on cancellation/shutdown).
    - Heartbeats, cancellation checks, worker `SIGINT`/`SIGTERM` shutdown, deadline enforcement, and IPC draining **never block** on external provider I/O, and **zero PostgreSQL transactions or row locks** are held while an external HTTP request is in flight.
    - Before dispatching AND before persisting final domain rows, the parent revalidates the active 5-point job lease.
- **Residual Risk Acknowledgment:** Subprocess environment stripping isolates credentials and DB access, but does **not** enforce OS-kernel network egress blocking (a malicious/compromised Python library could still open raw sockets). True kernel network isolation (container egress firewall / seccomp / AppArmor) is explicitly deferred to Milestone 15.

---

## 7. Shared Free-Tier Quota Reservation & Accounting Design

### Diagram 5 — Quota Reservation & Reconciliation Lifecycle (`api_usage`)

```mermaid
stateDiagram-v2
    state "Reserved" as reserved
    state "Dispatching" as dispatching
    state "Confirmed" as confirmed
    state "Released" as released
    state "Expired" as expired
    state "Unknown" as unknown

    [*] --> reserved : Atomic multi-metric reserve with advisory lock
    reserved --> released : Pre-dispatch failure or cancel with no dispatch marker
    reserved --> expired : Pre-dispatch TTL elapsed with no dispatch marker
    reserved --> dispatching : Atomic revalidation and durable dispatched_at commit
    dispatching --> confirmed : Provider response reconciled with actual units
    dispatching --> unknown : Timeout or socket drop or worker crash
    unknown --> confirmed : Late idempotent reconciliation when receipt arrives
```

### Accounting Windows, Timestamps & Pre-Dispatch Revalidation
- **Rolling Rate Limits (`window_kind = 'rolling_seconds'`, e.g., `rpm`, `tpm`, `itpm`, `otpm`):**
  - Do **not** rely on `created_at` alone (a delayed reservation created 55 seconds ago and dispatched now would otherwise drop out of the rolling 60-second window right after dispatch, bypassing provider RPM/TPM caps!).
  - Instead, active rolling consumption at `db_now = clock_timestamp()` is the exact sum of two disjoint sets:
    1. **Active pre-dispatch reservations:** `state = 'reserved' AND expires_at > db_now AND created_at >= db_now - window_interval` (sum `units_reserved`).
    2. **Dispatched consumption:** `state IN ('dispatching', 'confirmed', 'unknown') AND dispatched_at >= db_now - window_interval` (sum `COALESCE(units_confirmed, units_reserved)`).
    3. **`released` and `expired` rows:** Excluded (`0` units).
- **Calendar Daily Resets (`window_kind = 'calendar_day_tz'`, e.g., `rpd`, `tpd`, `quota_units`, `search_calls_day`):**
  - Convert authoritative DB `clock_timestamp()` to the provider's reset timezone (`America/Los_Angeles` for Gemini & YouTube, handling PST/PDT 23-hour and 25-hour DST days accurately via `zoneinfo.ZoneInfo`) to compute exact UTC `[bucket_start, bucket_end)`.
  - Count active pre-dispatch reservations (`state = 'reserved' AND expires_at > db_now AND bucket_start = current_bucket_start`) plus dispatched consumption (`state IN ('dispatching', 'confirmed', 'unknown') AND bucket_start = current_bucket_start`).
- **Atomic Pre-Dispatch Revalidation (`mark_dispatching`):**
  - Immediately before opening the outbound HTTP socket, the parent executes a short transaction locking all applicable buckets in deterministic order:
    1. Verify row is still `state = 'reserved'` with `dispatched_at IS NULL`.
    2. If `expires_at <= db_now`: transition `reserved → expired` and abort send (caller must re-reserve cleanly).
    3. If a `calendar_day_tz` reservation crossed a daily reset boundary (`db_now >= bucket_end`), acquire the advisory lock on the **new** current day's bucket, re-check the new day's cap (`global`, `model`, and `channel` limits), and atomically update `(bucket_start, bucket_end)` to the actual dispatch day before committing `state = 'dispatching', dispatched_at = db_now`. If the new day's cap would be exceeded, transition `reserved → released` and abort send.
    4. For `rolling_seconds` windows, re-check the rolling sum at `db_now` (using `dispatched_at` for dispatched rows + `created_at` for other active `reserved` rows) before committing `state = 'dispatching', dispatched_at = db_now` — guaranteeing a delayed reservation can never bypass a provider limit by waiting before dispatch!
- **Three Simultaneous Limit Scopes (Evaluated Atomically Under Deterministic Lock Order):**
  1. **Provider-global scope shared across models:** `model_id = ''`, `quota_scope = '<provider>_project_or_org'`.
  2. **Model-specific scope:** `model_id = '<configured_model_id>'`, `quota_scope = '<provider>_project_or_org'`.
  3. **Per-channel fairness scope:** Evaluated against the channel's configured daily/minute share within the same locked transaction (`channel_id = <uuid>`).

### Worked Quota Accounting Examples (Delayed Dispatch, Midnight Rollover & Concurrent Workers)

1. **Delayed Outbound Dispatch Across Rolling 60s Window (`RPM = 2`):**
   - `T = 00:00`: Worker A reserves slot 1 (`created_at = 00:00`, `expires_at = 01:00`, `dispatched_at = NULL`).
   - `T = 00:10`: Worker B reserves and immediately dispatches slot 2 (`dispatched_at = 00:10`, confirmed at `00:11`).
   - `T = 00:55`: Worker A is finally ready to dispatch (`db_now = 00:55 < expires_at`). In `mark_dispatching`, the rolling window `[00:55 - 60s, 00:55]` sees Worker B's `dispatched_at = 00:10` (1) + Worker A's own reservation (1) = `2 <= 2`. Worker A commits `state = 'dispatching', dispatched_at = 00:55`.
   - `T = 01:05`: Worker C attempts to reserve (`db_now = 01:05`). Rolling window `[00:05, 01:05]` evaluates `dispatched_at >= 00:05` → counts **both** Worker B (`00:10`) AND Worker A (`00:55`) = `2 == RPM limit`, so Worker C is **blocked** until `01:10`! (Had rolling accounting used Worker A's `created_at = 00:00`, Worker A would have falsely dropped out at `01:00`, letting Worker C cause a 3-req/min provider `429`!)
2. **Reservation Crossing Midnight Pacific Time Rollover (`RPD = 10`):**
   - `23:59:50 PT` (Day 1): Worker A reserves 1 RPD in Day 1's bucket (`bucket_start = Day 1 00:00 PT`, `bucket_end = Day 2 00:00 PT`).
   - `00:00:05 PT` (Day 2): Worker A enters `mark_dispatching`. Because `db_now >= bucket_end`, `mark_dispatching` locks Day 2's bucket, confirms Day 2 usage (`0 + 1 <= 10`), updates the row's `(bucket_start, bucket_end)` to Day 2, and commits `state = 'dispatching', dispatched_at = 00:00:05 PT`. The physical provider call is accurately charged to Day 2 (matching the provider's actual clock!) and can never steal an uncounted call on Day 2.
3. **Simultaneous Workers Competing on Global + Model + Channel Limits:**
   - Config: Gemini global `RPD = 100`, model `configured-flash` `RPM = 5`, Channel 1 fairness cap = `3` requests/min.
   - Workers A and B both request 1 call for Channel 1 at the exact same millisecond. Both sort advisory lock keys identically: `(gemini, '', default_project, rpd, day)`, `(gemini, 'configured-flash', default_project, rpm, rolling)`, `(gemini, '', default_project, channel:<id>:rpm, rolling)`. Worker A acquires all 3 locks, reserves atomically, and commits; Worker B acquires all 3 locks immediately after with zero deadlock, observes updated counts across all 3 scopes, and either succeeds or fails closed cleanly if any single scope reached its cap.

### Sixteen Mandatory Quota Invariants
1. **Atomic Multi-Dimension Reservation:** Reserve all applicable metrics for a physical call (e.g., `rpm` + `rpd` + `tpm`) in **one** transaction; if any metric exceeds budget, roll back all reservations cleanly.
2. **Deterministic Lock Ordering:** Sort lock keys lexicographically by `(provider, model_id, quota_scope, metric, lock_bucket)` before calling `pg_advisory_xact_lock` so two concurrent workers can never deadlock.
3. **Strict Cap Enforcement:** Reject any reservation where `(active_reserved_dispatching_confirmed_unknown + requested_units + global_safety_margin) > configured_limit` OR channel usage exceeds per-channel fairness cap.
4. **Idempotent Reservation:** Unique `(provider, model_id, quota_scope, metric, request_key)` makes retrying a reservation transaction idempotent.
5. **Durable Pre-Send Dispatch Marker:** Commit `state = 'dispatching', dispatched_at = clock_timestamp()` **before** opening the outbound HTTP socket.
6. **Strict Pre-Send Release:** Only rows with `dispatched_at IS NULL` may transition `reserved → released` or `reserved → expired` (enforced by DB CHECK `ck_api_usage_non_dispatched_forbids_marker`).
7. **Conservative Ambiguity Handling:** Any post-dispatch timeout, network reset, or worker crash transitions `dispatching → unknown`, which continues counting toward active usage until the window rolls over.
8. **No Unsafe Expiration of Dispatched Rows:** Sweep converts stale `reserved` (`dispatched_at IS NULL`) to `expired`, and stale `dispatching` (`dispatched_at IS NOT NULL`) to `unknown` — **never** freeing uncertain dispatched units.
9. **No Double Counting on Confirmation:** `confirm_quota` updates the exact existing `request_key` row(s) (`units_confirmed = actual_units`), never inserting a second row.
10. **Independent Retry Accounting:** Every physical HTTP retry generates a brand-new `physical_attempt_id` and `request_key` so retries count independently against quotas.
11. **Lease-Loss Separation:** If a worker's job lease expires mid-call, the parent aborts domain persistence (`trends`/`content_ideas`) while **still** reconciling `api_usage` (`confirmed` or `unknown`) so real provider consumption is never hidden.
12. **Actual Usage Exceeding Estimate:** If `actual_tokens > units_reserved`, record exact `units_confirmed = actual_tokens` cleanly (local accounting reflects true consumption; future reservations naturally see reduced headroom).
13. **Crash & DB Interruption Safety:** Pre-committed `dispatching` rows survive worker crash and DB reconnect; reconciliation sweep safely resolves them to `unknown`.
14. **Retry-After Respect:** Parse numeric or HTTP-date `Retry-After` headers on `429`/`503` and record provider cooldown timestamps before rescheduling.
15. **Retry-Storm Prevention:** Bounded exponential backoff with jitter + max retry cap (`max_attempts`) + per-provider cooldown prevent infinite queue spinning.
16. **Bucket Rollover Integrity:** Each row pins its exact `[bucket_start, bucket_end)` at reservation time so a call straddling midnight PT reconciles against its original bucket without corrupting the new day's budget.

### Ten Concrete Failure & Concurrency Scenarios

| Scenario | Deterministic System Behavior |
| --- | --- |
| **1. Two workers race for the last 1 RPD slot** | Both acquire `pg_advisory_xact_lock` in identical order; Worker A commits `reserved`; Worker B sees `sum == limit` and receives `QuotaExhaustedError` (0 oversubscription). |
| **2. Request cancelled before HTTP dispatch** | `dispatched_at` is still `NULL`; parent calls `release_quota_before_dispatch` (`state='released'`), returning slot safely. |
| **3. Provider times out after HTTP send** | `dispatched_at` was committed pre-send; parent sets `state='unknown'` (units remain counted conservatively); job retries with backoff if attempts remain. |
| **4. Worker crashes right after provider returns 200** | Stale sweep finds `dispatching` row past TTL → marks `unknown` (counted); stale job lease recovers job cleanly. |
| **5. Duplicate IPC `provider_request` (`correlation_id`)** | Parent gateway returns cached response without a second `reserve_quota` or HTTP send. |
| **6. Gemini daily quota exhausted (`429` or local cap)** | Local budget hits cap (or `429` records cooldown); if Groq fallback is disabled, job defers cleanly with bounded backoff (zero paid fallback). |
| **7. Successful Groq fallback (owner explicitly enabled)** | Gemini `429`/`503` reconciled; parent generates **new** `physical_attempt_id`, verifies Groq org/model eligibility + compact token cap, reserves Groq `api_usage`, succeeds, and records `provider_name='groq'`. |
| **8. Both Gemini and Groq unavailable** | Job transitions to `retry_scheduled` (up to `max_attempts`, then `failed` with sanitized `all_free_providers_unavailable`); zero infinite loops. |
| **9. Database briefly unavailable during reconciliation** | Parent retries reconciliation in memory with short bounded backoff before worker shutdown; if still unreachable, pre-committed `dispatching` row is later swept to `unknown` (never lost!). |
| **10. Provider returns HTTP `402 Payment Required`** | Parent reconciles row (`failure_code='billing_required_blocked'`), marks provider locally ineligible until config review, and fails closed without retrying paid endpoints. |

> **Honesty Note:** Local `api_usage` tracking is a conservative local estimate and **cannot** guarantee external provider availability (e.g., if the same Google Cloud project key is used outside ViralFlow or Google dynamically lowers a project's free-tier ceiling).
>
> **VF-049 / VF-049A Implementation Note (`backend/app/quotas/`):** Implemented as a FastAPI-independent domain package (`contracts.py`, `errors.py`, `policies.py`, `windows.py`, `locks.py`, `cooldowns.py`, `reconciliation.py`, `service.py`) reusing the committed `api_usage` ledger (`c3d8e1f4a7b2`) with zero schema changes. Key hardened guarantees verified in `VF-049A`:
> - **Mandatory Dimensions & Positive Reservations:** `reserve_quota` and `mark_dispatching` enforce all configured `required=True` global and model metrics plus required `channel_id` whenever channel fairness caps apply, and reject `0`-unit reservation requests (`units >= 1`; `ConfirmQuotaCommand` still allows `0` actual confirmed units).
> - **Durable Dispatch Transaction Ownership:** `mark_dispatching` requires `auto_commit=True` and refuses active ambient, nested (`SAVEPOINT`), or externally managed `Connection` transactions, committing `state = 'dispatching'` and `dispatched_at` before returning `MarkDispatchingResult` and materializing all immutable DTOs prior to commit so default `Session(expire_on_commit=True)` releases its connection immediately.
> - **Date-Independent Advisory Lock Order:** Calendar scopes lock a stable date-independent bucket (`lock_bucket = "calendar"`) alongside `"rolling"`, cooldown, `physical_attempt_id`, and `request_key` locks in one single ascending sorted pass (`lock_timeout <= 5000ms`), eliminating midnight-rollover `SQLSTATE 40P01` deadlocks and serializing `confirm_quota` updates against fresh reservations.
> - **Atomic Attempt-Group Reconciliation:** `reconcile_stale_reservations` treats `batch_size` as complete `(provider, quota_scope, request_key, physical_attempt_id)` physical attempts, filters exact per-`(provider, quota_scope)` stale deadlines in SQL before applying candidate limits (preventing mixed-provider starvation), and locks sibling rows in `id ASC` order with `FOR UPDATE NOWAIT` inside a `SAVEPOINT` (skipping an entire attempt if any sibling row is locked).
> - **Provider-Wide HTTP `402`, Full `Retry-After` Preservation & Fail-Closed Cooldown Store:** HTTP `402` (`billing_required_blocked`) normalizes to `model_id = ''` within `quota_scope` (blocking sibling models until explicit provider-wide clear); ASCII/overflow-safe numeric and HTTP-date `Retry-After` deadlines (including >30-day waits such as 45 days) are preserved verbatim separately from 900s bounded local backoff while unrepresentable extreme deadlines fail conservatively to `MAX_REPRESENTABLE_COOLDOWN_UTC` (`retryable=False, should_defer=True`); `sanitize_failure_code` strictly enforces allowlisted snake_case codes and quota exceptions never echo raw `request_key` or untrusted inputs; and `AuditLogProviderCooldownStore` (`entity_type = 'quota_provider_state'`, indexed via `ix_audit_logs_entity_type_entity_id`) validates required JSON keys, types, action names, HTTP status, and semantic consistency, failing closed (`corrupt_provider_quota_state`) on any malformed or contradictory record.
> - **Inclusive Rolling Cutoff & Global-Constrained Snapshots:** Rolling windows consistently enforce inclusive `>= cutoff` (`next_eligible_at = earliest_active_ts + window + 1µs`), and `calculate_available_capacity` / `get_quota_snapshot` constrain model remaining capacity by active global and channel fairness limits while keeping `tracking_basis = 'local_estimate'`.
> - **Verification:** Offline unit tests (`backend/tests/test_quotas.py`) and the 32-scenario disposable PostgreSQL 17 CI concurrency verifier (`backend/scripts/verify_ci_quota_concurrency.py` in `.github/workflows/backend-migrations.yml`).

---

## 8. Explainable Trend Ranking & Channel Matching

### Strict Eligibility & Five Distinct Scores
Ranking runs **exclusively** on trends where `derived_scoring_permitted = true` and `status = 'active'` and `expires_at > now()`. YouTube API Data is completely excluded. ViralFlow never collapses incompatible concepts into one opaque number — it outputs five distinct metrics:

1. **`trend_rank_score` (`0..100`):** Channel-independent topic strength from permitted signals.
2. **`channel_relevance_score` (`0..100`):** Match quality for a specific channel's niches, language, region, audience, and novelty.
3. **`content_quality_score` (`0..100`):** Post-ideation structural originality, clarity, and evidence completeness score.
4. **`estimated_engagement_heuristic` (`low` | `medium` | `high`, `is_heuristic: true`):** Explicitly labeled deterministic heuristic combining freshness + niche fit + hook structure — **never** presented as a predicted view count or viral probability.
5. **`evidence_confidence` (`low` | `medium` | `high`):** Fraction of expected ranking/evidence signals actually present (non-`unknown`).

### Configurable Weights, Normalization & Missing-Data Rules

| Factor | Scope | Default Weight | Normalization & Missing-Data Behavior |
| --- | --- | :---: | --- |
| Source reliability | Trend | `0.20` | Configured per-source prior (`0.40..1.00`, e.g., Wikimedia `0.85`, curated approved RSS `0.90`, Google Trends RSS `0.75`, manual `0.95`) |
| Permitted popularity | Trend | `0.25` | Source-relative percentile rank or `min(1.0, log10(1 + value) / log10(1 + p95_source))` — never directly mixing Wikimedia views with RSS counts! If absent → `unknown` (weight re-normalized over available factors, lowering `evidence_confidence`) |
| Growth velocity | Trend | `0.20` | Computed **only** when `>= 2` valid `trend_observations` exist spanning `>= 1h`; clamped via `tanh` to `[0, 1]` to resist single-source manipulation spikes. Cold start (`< 2` observations) → **`unknown`** (never fabricated as `0.5` or `1.0`!) |
| Freshness decay | Trend | `0.20` | Exponential decay `exp(-ln(2) * age_hours / half_life_hours)` (`default half_life = 18h`); `0.0` if `expires_at <= now()` |
| Evidence availability | Trend | `0.15` | `1.0` if canonical HTTPS URL + publisher attribution present, `0.5` if partial, `0.0` if none |
| Channel niche & custom niche match | Channel | `0.40` | Token/keyword overlap against channel `categories` + `custom_niches` |
| Language compatibility | Channel | `0.20` | `1.0` primary `language`, `0.65` in `secondary_languages`, `0.0` mismatch |
| Regional relevance | Channel | `0.15` | `1.0` exact country match or `worldwide_targeting=true` with global trend; `0.5` mismatch under `prefer`; **filtered out** under `strict` |
| Audience & editorial preference fit | Channel | `0.10` | Alignment with `content_preferences.audience_preferences` |
| Novelty & diversity penalty | Channel | `0.15` | `1.0` if unseen in last 30 days; penalized linearly (`0.2..0.6`) if similar topic covered recently on this channel or another channel owned by same admin |

- **Hard Safety Override:** Any trend matching `channel_settings.content_preferences.excluded_topics` or failing safety screening is **hard-rejected (`eligible = false`)** regardless of popularity.
- **Deterministic Tie-Breaking:** `combined_score DESC, evidence_confidence DESC, last_seen_at DESC, trend.id ASC`.
- **Max Candidate Batch Size:** Top `20` eligible ranked trends per channel considered for ideation; max `5` trends passed into a single AI ideation prompt.

### Worked Synthetic Numerical Example (Cold Start vs. Multi-Observation)

- **Candidate A (Wikimedia Pageviews, 3 observations over 6h, 4h old, exact niche + US/en match):**
  - Trend components: reliability `0.85`, popularity percentile `0.80`, verified velocity `0.75`, freshness `exp(-0.693 * 4/18) = 0.857`, evidence `1.00`.
  - `trend_rank_score = 100 * (0.20*0.85 + 0.25*0.80 + 0.20*0.75 + 0.20*0.857 + 0.15*1.00) = 84.1` (`evidence_confidence = high`, 5/5 signals).
  - Channel relevance (niche `0.90`, lang `1.00`, region `1.00`, audience `0.80`, novelty `1.00`): `channel_relevance_score = 94.0`.
- **Candidate B (Curated RSS, first ingestion — cold start: `popularity = unknown`, `velocity = unknown`, 2h old):**
  - Available trend weights sum to `0.20 + 0.20 + 0.15 = 0.55` (re-normalized): reliability `0.90`, freshness `0.926`, evidence `1.00`.
  - `trend_rank_score = 100 * ((0.20*0.90 + 0.20*0.926 + 0.15*1.00) / 0.55) = 93.7` — **explicitly flagged** `popularity: "unknown"`, `velocity: "unknown"`, `evidence_confidence: "low"` (3/5 signals, missing both popularity and velocity), preventing blind over-ranking over high-confidence signals via configurable minimum confidence gating.

---

## 9. Content Ideation, Originality & Factual Evidence Gates

### Strict Structured Idea Output Schema (No Full Scripts)
Every AI response must pass strict Pydantic v2 validation (`extra="forbid"`):
- `title` (`5..160` chars), `hook` (`5..240` chars), `creative_angle` (`10..400` chars), `concept_summary` (`20..1200` chars — rejects script-length prose), `suggested_format` (closed enum), `target_language` (must match allowed channel language), `target_audience` (bounded object), `content_classification` (`factual` | `satire` | `fiction` | `opinion`), `source_trend_ids` (subset of input `trend_id`s), `evidence_references` (each must resolve to an input trend/source record), `factual_claims` (list of `{claim_text, supporting_trend_id, support_rationale}`), `risk_flags` (list of strings).
- Max `5` candidates per AI response.

### Layered Originality, Duplicate & Prompt-Injection Controls
1. **Prompt-Injection Isolation:** All external headlines, excerpts, manual notes, and custom niche text are wrapped in explicit `<untrusted_data>` blocks with strict system instructions prohibiting instruction execution from data. Outputs containing system-prompt leakage or forbidden flags trigger `risk_flags += ['prompt_injection_detected']` and fail closed.
2. **Source-Copying Rejection:** Reject candidates with `>= 0.55` 4-gram / token overlap against source `title + summary_excerpt`.
3. **Exact Fingerprint (`U(channel_id, fingerprint)`):** Canonical NFKC + lowercase + punctuation-stripped + stopword-trimmed SHA-256 digest prevents exact repeats atomically in PostgreSQL (and handles concurrent generation races via `ON CONFLICT DO NOTHING` / conflict detection).
4. **Near-Duplicate Check (Per-Channel & Owner Cross-Channel):** Compare normalized token Jaccard (`threshold >= 0.65`) and character 3-gram similarity (`threshold >= 0.72`) against the last 90 days of channel ideas AND owner-scoped ideas across other channels owned by the same admin (bounded query window `<= 500` recent rows per channel).
5. **Honest Originality Disclaimer:** Fingerprint and similarity checks substantially reduce repetition, but **do not guarantee** legal originality or copyright clearance.

### Factual Verification vs. Satire / Fiction / Opinion
- Every `factual` idea must supply claim-level evidence mapping each factual claim to an input verified source record **whose excerpt/metadata actually addresses the claim** (checked via deterministic entity/keyword support overlap, not merely URL syntax!).
- A valid URL, Wikipedia popularity rank, or LLM confidence alone **never** suffices for factual approval.
- Ideas with unsupported factual claims receive `risk_flags += ['unverified_claim']`, `safety_status = 'review_required'` (or `'rejected'` for sensitive health/financial/legal claims), and **cannot** auto-transition to `ready`.
- `satire`, `fiction`, and `opinion` classifications are explicitly labeled in the DB and UI so fictional twists are never presented as news/fact.

---

## 10. Dynamic Candidate Generation Volume

### Deterministic Pseudocode

```python
def compute_generation_target(
    *,
    daily_target: int,
    daily_generation_limit: int,
    idea_inventory_target: int,
    ready_count: int,
    pending_review_count: int,
    in_flight_expected_count: int,
    generated_today_count: int,
    eligible_trend_count: int,
    remaining_free_quota_calls: int,
    recent_consecutive_failures: int,
    max_per_job: int = 5,
) -> int:
    # 1. Hard stop if channel inventory (including pending + in-flight jobs) already satisfies target
    effective_inventory = ready_count + pending_review_count + in_flight_expected_count
    inventory_deficit = max(0, idea_inventory_target - effective_inventory)
    if inventory_deficit == 0:
        return 0

    # 2. Respect per-channel daily generation cap
    daily_remaining = max(0, daily_generation_limit - generated_today_count)
    if daily_remaining == 0:
        return 0

    # 3. Require eligible trends and free provider quota
    if eligible_trend_count == 0 or remaining_free_quota_calls == 0:
        return 0

    # 4. Apply failure-aware safety damping (halve batch after >= 2 consecutive failures)
    damped_cap = 1 if recent_consecutive_failures >= 2 else max_per_job

    # 5. Bound by inventory deficit, daily cap, trend supply, and per-job cap
    return min(inventory_deficit, daily_remaining, eligible_trend_count, damped_cap)
```

- **Concurrent Overfill Protection:** `POST /api/v1/ideas/generate` locks the channel row (or uses channel-scoped advisory lock + active-job check), counting `in_flight_expected_count` from any `queued`/`running` `generate_content_ideas` job for that channel, and enforces `max_active_per_channel = 1` so simultaneous triggers cannot independently overfill inventory.

### Four Worked Synthetic Examples

| Synthetic Channel Profile | Settings (`daily_target` / `daily_limit` / `inv_target`) | Current State (`ready` / `pending` / `in_flight` / `today`) | Supply & Quota (`trends` / `quota_calls` / `failures`) | Computed Volume & Action |
| --- | --- | --- | --- | --- |
| **Channel Alpha** (`en`, `US`, `full_auto`) | `2` / `3` / `6` | `4` / `2` / `0` / `0` | `12` / `50` / `0` | `deficit = 0` → **`0` candidates (zero AI calls!)** |
| **Channel Beta** (`es`, `MX,ES`, `semi_auto`) | `3` / `5` / `9` | `2` / `1` / `2` / `1` | `8` / `40` / `0` | `effective = 5`, `deficit = 4`, `daily_rem = 4`, `damped = 5` → **`4` candidates** |
| **Channel Gamma** (`en`, `worldwide`, `manual`) | `1` / `2` / `3` | `0` / `0` / `0` / `0` | `5` / `20` / `3` (recent failures) | `deficit = 3`, `daily_rem = 2`, `damped = 1` → **`1` cautious probe candidate** |
| **Channel Delta** (`fr`, `CA`, `full_auto`) | `2` / `4` / `6` | `1` / `0` / `0` / `0` | `4` / **`0`** (quota exhausted) / `0` | `remaining_free_quota_calls = 0` → **`0` candidates (defer cleanly, zero paid fallback)** |

---

## 11. Editorial Lifecycle & Channel Automation Modes

### Diagram 7 — Content Idea Editorial State Machine

```mermaid
stateDiagram-v2
    state "Intake and Quality Gate" as intake
    state "Proposed" as proposed
    state "Review Required" as review_required
    state "Ready" as ready
    state "Rejected" as rejected
    state "Archived" as archived

    [*] --> intake
    intake --> proposed : Manual or semi-auto mode with safety passed
    intake --> review_required : Risk flags or unverified factual claim
    intake --> ready : Full auto mode with manual review off and all gates passed
    intake --> rejected : Hard safety gate rejection

    proposed --> ready : Admin approves with safety passed and version match
    proposed --> rejected : Admin rejects
    proposed --> archived : Admin archives

    review_required --> ready : Admin approves only after safety passed
    review_required --> rejected : Admin rejects
    review_required --> archived : Admin archives

    ready --> archived : Admin archives or future Milestone 07 consumes
    ready --> rejected : Admin override rejects

    rejected --> archived : Admin archives
```

*(Regeneration does **not** mutate a terminal/rejected idea in place — it enqueues a new `generate_content_ideas` job that creates a distinct `content_ideas` row linked via `retried_from_idea_id`, preserving full audit history.)*

### Automation Mode & Precedence Matrix

| Channel State & Settings | Precedence Rule | Resulting Idea State on Generation |
| --- | --- | --- |
| `channels.status IN ('draft','paused','archived')` | Automatic generation **blocked** (`archived` blocks manual generation too) | No automatic generation; manual trigger allowed only for `active` or `paused` |
| `safety_status = 'rejected'` | **Highest hard gate** (overrides all modes) | `editorial_status = 'rejected'` (cannot be approved to `ready`) |
| `safety_status = 'review_required'` or unverified factual claim | **Hard review gate** (overrides `full_auto`) | `editorial_status = 'review_required'` |
| `require_manual_review = true` | **Takes precedence over `automation_mode = 'full_auto'`** | `editorial_status = 'proposed'` (operator must explicitly approve) |
| `automation_mode = 'manual'` or `'semi_auto'` | Operator approval required | `editorial_status = 'proposed'` |
| `automation_mode = 'full_auto'` AND `auto_generate = true` AND `require_manual_review = false` AND `safety_status = 'passed'` AND all factual/dedup checks passed | Eligible for automatic readiness | `editorial_status = 'ready'` (**never** triggers publishing in Milestone 06!) |

---

## 12. Frontend Architecture & Responsive User Journeys

- **Navigation Structure (Preserving Uncluttered 4-Slot Mobile Bar):**
  - **Desktop Sidebar (`Workspace` group):** `Overview`, `Channels`, **`Trends`**, **`Ideas`**, `Jobs` (`Sessions` and `Settings` remain in `Account`).
  - **Mobile Bottom Navigation (4 slots):** `Overview`, `Channels`, **`Ideas`**, `More`.
  - **Mobile `More` Sheet:** `Trends`, `Jobs`, `Sessions`, `Settings`.
- **Key Planned User Journeys (Route-Lazy, Dark/Light Themes, 9 Viewports `312×645` → `1440×900`):**
  1. **Trends (`/trends`):** Filter general trends by source, country, language, channel-ranked view, and freshness; inspect explainable score breakdown and publisher attribution links (`https:` only, `rel="noopener noreferrer"`); manage approved sources & opt-in suggested RSS catalog (`Sources` drawer/tab); trigger `Discover Trends` (returns link to `/jobs/:jobId`) or submit `Manual Topic` for an owned channel; view separate **YouTube Popular Discovery** tab (with attribution links, refresh/expiry note, and zero AI ideation buttons).
  2. **Content Ideas (`/ideas`):** Scoped by Global Channel Selector; filter by editorial status, safety status, niche, classification; inspect hook, creative angle, supporting evidence, duplicate/originality report, and heuristic engagement badge; perform confirmed `Approve`, `Reject`, `Archive`, or `Regenerate` with optimistic `version` `409` refresh; trigger `Generate Ideas` (or view clear "Inventory Full — 0 AI calls needed" message).
  3. **Quota Visibility (`/trends`, `/ideas`, `/overview`):** Compact Provider Quota & Availability panel displaying enabled/disabled providers, plain-language disabled reason, locally estimated usage vs. configured limits, reset time (`Midnight PT → local`), and exhaustion banners.
  4. **Jobs & Overview Integration (`/overview`, `/jobs`, `/jobs/:jobId`):** Overview adds a lightweight Trends/Ideas readiness & quota indicator; discovery and ideation jobs surface cleanly in `/jobs` with Neon-safe conditional `15s` active-only polling (`X-ViralFlow-Background-Poll: 1`).
  5. **Accessibility & PWA Boundaries:** Full keyboard navigation, Escape + focus restoration on all dialogs/sheets, `>= 44px` touch targets, `0` horizontal overflow at `312px`, and **0** private API/trend/idea/quota responses in Service Worker Cache Storage, `localStorage`, or `sessionStorage`.

---

## 13. Security & Threat Model

| # | Threat | Affected Component | Trust Boundary | Preventive Controls | Detection | Failure Behavior | Required Future Tests | Residual Risk |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **T01** | Untrusted RSS/Atom feed content | `SafeHttpFetcher`, parser, UI | External internet → Worker | HTTPS-only approved `trend_sources`; plain-text React rendering; bounded excerpt | Schema/size checks | Reject item/feed | Malformed & XSS feed fixtures (`VF-050`, `VF-055`) | Low |
| **T02** | Malicious XML (XXE / Billion Laughs) | Trend parser (subprocess) | External XML → Subprocess | `defusedxml` exclusively; disable external entities/DTD; byte cap | Parser exception | Reject feed (`malformed_xml`) | XXE & entity-expansion fixtures (`VF-050`) | Low |
| **T03** | Oversized HTTP responses / Slowloris | `SafeHttpFetcher` (parent) | External host → Parent | Streaming read with hard byte cap (`384 KiB`) + connect/read timeouts `< deadline` | Byte/timeout cutoff | Abort stream; sanitize error | Oversized & slow-stream mocks (`VF-050`) | Low |
| **T04** | SSRF & unsafe redirects (cloud metadata / LAN) | `SafeHttpFetcher`, source API | Admin URL / Redirect → Parent | HTTPS allowlist; DNS resolve & reject private/loopback/link-local/`169.254.169.254` on initial + every redirect hop (`<= 3`) | IP range validator | Block request (`ssrf_blocked`) | Private IP, DNS rebind, redirect-to-localhost tests (`VF-050`) | DNS TOCTOU mitigated by re-validating resolved IP at connect |
| **T05** | Prompt injection in trends/manual/custom niches | Prompt builder, `AIProvider` | Untrusted data → LLM | Explicit `<untrusted_data>` delimiters; strict Pydantic schema; safety/citation gates | Risk flags & schema errors | Route to `review_required`/`rejected` | Adversarial injection fixtures (`VF-053`) | Medium (LLM compliance is probabilistic; hard post-gates enforce invariants) |
| **T06** | Malicious / malformed LLM JSON | `AIProvider`, ideation validator | External LLM → Worker | Strict Pydantic `extra="forbid"`, length bounds, citation resolver | Validation error | Reject candidate; retry or fail | Truncated JSON, script-dump, invalid enum tests (`VF-052`, `VF-053`) | Low |
| **T07** | Provider API key exposure | Parent gateway, subprocess, logs | Parent env → Subprocess / DB / UI | Keys held solely in parent env; stripped subprocess env; log/repr redaction; never in DB/API | Env inspection tests | Reject non-isolatable handler | Subprocess env leak & log redaction tests (`VF-052`, `VF-056`) | Non-kernel OS isolation (deferred to M15) |
| **T08** | Cross-owner access to ideas/manual topics | FastAPI routes & services | HTTP client → Backend | Mandatory `owner_id == current_user.id` scoping; foreign IDs return `404` | Ownership query filter | `404` (no enumeration) | Cross-owner API tests (`VF-054`) | Low |
| **T09** | Cross-channel leakage (manual topics / retries) | DB schema + services | Channel A ↔ Channel B | `trends.visibility_scope='private_channel'` + composite FKs on `content_ideas` | DB constraints + service tests | SQLSTATE `23503` / `404` | PG17 cross-channel FK & API tests (`VF-048`, `VF-056`) | Low |
| **T10** | Free-tier quota exhaustion / unintended spend | `QuotaService`, `AIProvider` | Concurrent workers → Providers | Advisory-lock reservation; zero paid fallback; `402` fail-closed; safety margins | `api_usage` ledger + `429` | Defer job cleanly | PG17 simultaneous reservation & `402` tests (`VF-049`, `VF-056`) | External out-of-band key use cannot be seen locally |
| **T11** | Concurrent duplicate idea generation | Queue + `content_ideas` | Multiple triggers/workers | `max_active_per_channel=1`, inventory lock, `U(channel_id, fingerprint)`, near-dup check | Unique violation / similarity check | Skip duplicate cleanly | PG17 concurrent duplicate race tests (`VF-056`) | Lexical dedup may miss pure paraphrases |
| **T12** | Expired/stale worker persisting domain writes | `JobExecutor`, lifecycle | Stale worker → PostgreSQL | 5-point post-lock `clock_timestamp()` lease check before domain write; separate `api_usage` reconcile | `JobLeaseLostError` | Abort domain write; keep quota record | PG17 stale-worker write rejection tests (`VF-056`) | Low |
| **T13** | Stale YouTube / expired trend data | `trends` retention & queries | Cached DB → API/Pipeline | `expires_at` filter on reads; YouTube `<= 30d` CHECK; ordered purge job | Expiry timestamp check | Exclude & purge expired rows | YouTube expiry & cleanup tests (`VF-048`, `VF-050`, `VF-056`) | Requires periodic purge execution |
| **T14** | Provider policy / model deprecation changes | `trend_sources`, `AIProvider` | Upstream provider → App | Configurable model IDs; independent source/capability flags; fail-closed unknown policy | `404`/deprecation/policy errors | Disable/defer cleanly | Deprecated-model & unknown-policy tests (`VF-052`) | Requires operator monitoring of provider terms |
| **T15** | Unverified factual claims auto-approved | Evidence validator, editorial | AI output → `ready` state | Claim-to-evidence support check; DB CHECK `ready → safety_status='passed'` | Evidence check | Force `review_required` or `rejected` | Hallucinated URL & unsupported claim tests (`VF-053`) | Automated check is heuristic; sensitive domains require review |
| **T16** | Sensitive data in logs or Gemini free prompts | Prompt scrubber, logger | Internal state → Logs / Gemini | Explicit PII/secret prompt blocklist + structured log redactor | Unit regex assertions | Redact or abort request | Prompt-PII & log-secret tests (`VF-052`, `VF-056`) | Low |
| **T17** | Manual topic URL SSRF abuse | `POST /api/v1/trends/manual` | Admin input → Backend | Syntactic `https://` validation only; **strictly never auto-fetched** by server/worker | Code/test assertion | Store as unverified link | Assert 0 outbound HTTP calls on manual submit (`VF-050`) | Low |
| **T18** | PWA caching private trend/idea/quota responses | Service Worker & frontend | API response → Browser storage | `Cache-Control: no-store`; SW static-only allowlist; `0` private entries in Cache/`localStorage` | `verify-pwa-build.mjs` + Chromium audit | Never cache `/api/*` | Frontend PWA & Chromium storage audit (`VF-055`, `VF-056`) | Low |

---

## 14. Implementation Roadmap, CI Correction & Test Matrix (`#54`–`#63`)

### Critical CI Coverage Correction (Required at Start of `VF-048`)
Currently `.github/workflows/backend-migrations.yml` enumerates historical feature branches under `on.push.branches`, so pushes to `feature/trend-discovery-content-ideation` will **not** automatically trigger push CI until updated.
- **Required Action in `VF-048` (`#55`):** Update `.github/workflows/backend-migrations.yml` `on.push.branches` to `[main, dev, "feature/**"]` at the **start** of `VF-048` (preserving all existing path filters, PR triggers, minimal `contents: read` permissions, and zero-secret rules).
- **Final Verification in `VF-056` (`#63`):** Verify complete AMD64, PostgreSQL 17, Linux ARM64, and Frontend CI coverage across all Milestone 06 paths, plus remove the trailing blank line in `backend/tests/test_jobs_api.py` and synchronize Milestone 05 (`PR #52`/`#53`) and Milestone 06 documentation banners.

### Issue Traceability & Verification Matrix

| Issue | Task | Architecture Scope Delivered | Required Automated Verification (Zero Live AI in CI) |
| --- | --- | --- | --- |
| `#54` | `VF-047` | ADR-0005, system architecture, provider policy matrix, REST API contract, docs index | Markdown links, UTF-8/LF, Mermaid syntax, JSON parse, `git diff --check` |
| `#55` | `VF-048` | 5 ORM models (`trend_sources`, `trends`, `trend_observations`, `content_ideas`, `api_usage`), additive Alembic migration, `backend-migrations.yml` `push.branches` update | Offline DDL/constraint tests, PG17 empty+populated upgrade/downgrade/`alembic check`, ARM64 offline tests |
| `#56` | `VF-049` | Shared `QuotaService`, rolling & TZ-aware calendar windows, advisory locks, 6-state lifecycle | Offline DST/backoff/fail-closed tests + PG17 multi-connection simultaneous reservation & crash-unknown tests |
| `#57` | `VF-050` | 5 trend source adapters, `SafeHttpFetcher` SSRF/redirect/`defusedxml`, manual non-fetch, `discover_trends` | Offline HTTP/XML/XXE/SSRF/YouTube-fence fixtures + worker subprocess tests |
| `#58` | `VF-051` | Normalization, explainable ranking, cold-start `unknown`, channel matching, dynamic volume calculator | Deterministic scoring, cold-start, YouTube exclusion, excluded-topic hard gate, and volume unit tests |
| `#59` | `VF-052` | `AIProvider`, `GeminiFreeProvider`, disabled-by-default `GroqFreeProvider`, parent IPC v2 gateway | Mocked Gemini/Groq transports, `429`/`402`/timeout/invalid-JSON, subprocess zero-key verification |
| `#60` | `VF-053` | `generate_content_ideas` handler, structured output, originality, layered dedup, evidence/safety gates, automation modes | Prompt-injection, hallucinated citation, exact/near/cross-channel dedup, satire vs. factual, lease-loss tests |
| `#61` | `VF-054` | `/api/v1/trends*`, `/api/v1/trends/youtube`, `/api/v1/ideas*`, `/api/v1/quotas*` routes & OpenAPI | Auth/MFA/CSRF/Origin, cross-owner `404`, optimistic `409`, idempotency, `no-store` API tests |
| `#62` | `VF-055` | `/trends`, `/ideas`, 4-slot mobile nav (`Overview`, `Channels`, `Ideas`, `More`), quota panel, dev-advisory audit | Vitest + RTL suites, ESLint/tsc/build/PWA check, 9-viewport dark/light headless Chromium audit |
| `#63` | `VF-056` | Full PG17 concurrency suite, E2E offline pipeline, security audit, ARM64 checks, tech debt & doc sync | Full AMD64 + PG17 + native Linux ARM64 + Frontend CI + optional owner-only live smoke runbook |

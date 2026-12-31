# ViralFlow Database ER Diagrams

> **Status:** Approved ER architecture (**`24` total entities: `14` implemented, PostgreSQL 17 CI-verified, and applied with zero drift to the Neon development database** across `VF-008` (`c6706b1eb6ae`), `VF-010`–`VF-016` (`41b22b63caf2`), `VF-028` (`7e3c9b4d1a2f`, adding `channel_schedule_slots`), and `VF-038` (`9f4a2c8e6b1d`, adding `jobs`, `job_attempts`, `worker_heartbeats`), plus `alembic_version`; **`10` remaining domain entities planned** for Milestones 06–14). Entity names, keys, and relationships match [Database Design](database-design.md) and [Background Job Queue Architecture](background-job-queue-design.md). See [Authentication Architecture](authentication-design.md), [Channel Management Architecture](channel-management-design.md), and [ADR-0001](../decisions/0001-database-architecture.md)–[ADR-0004](../decisions/0004-background-job-queue-and-worker-architecture.md).

## Reading Conventions

- **Entities:** `14` implemented application tables (`4` core tables in `VF-008`, `6` auth/audit tables in `VF-010`, `channel_schedule_slots` in `VF-028`, and `jobs`, `job_attempts`, `worker_heartbeats` in `VF-038`, all applied to Neon dev with zero drift) plus `10` planned future domain tables (`trends`, `content_ideas`, `scripts`, `videos`, `media_assets`, `schedules`, `publications`, `publication_attempts`, `analytics_snapshots`, `api_usage`) share exact snake_case names with [Database Design](database-design.md). A `channel` is an editorial brand (initially **TwistLoop**); a `social_account` is a platform publishing destination (`youtube` or `facebook`).
- **Cardinality:** `||` = exactly one, `|o` on the left or `o|` on the right = zero or one, `o{` = zero or many.
- **Keys:** `PK` = primary key, `FK` = foreign key, `UK` = unique key or part of a composite unique key (including parent `(channel_id, id)` isolation pairs).
- **Mermaid Type Note:** `text_array` represents PostgreSQL `text[]` for clean Mermaid parser compatibility.

---

## 1. Ownership, Scheduling, and Content

Shows private admin ownership, channel configuration (`VF-008` initial 4 tables: `users`, `channels`, `channel_settings`, `social_accounts`), concrete day slots, shared trend signals, and the content-to-media asset pipeline.

```mermaid
erDiagram
    users ||--o{ channels : "owns"
    channels ||--|| channel_settings : "configures"
    channels ||--o{ social_accounts : "connects"
    channels ||--o{ schedules : "reserves"
    channels ||--o{ content_ideas : "develops"
    trends |o--o{ content_ideas : "inspires"
    channels ||--o{ scripts : "scopes"
    channels ||--o{ videos : "scopes"
    channels ||--o{ media_assets : "scopes"
    content_ideas ||--o{ scripts : "versions"
    scripts ||--o{ videos : "renders"
    schedules |o--o| videos : "selects"
    videos ||--o{ media_assets : "uses"

    users {
        uuid id PK
        text email UK "unique lower(email)"
        text password_hash
        boolean is_active
        timestamptz last_login_at
    }

    channels {
        uuid id PK
        uuid owner_id FK
        text slug UK
        text display_name
        text status
    }

    channel_settings {
        uuid channel_id PK,FK
        text language
        text timezone
        text_array categories
        integer daily_target
        jsonb time_windows
        integer retention_hours
        boolean auto_publish
    }

    social_accounts {
        uuid id PK,UK "parent UK(channel_id, id)"
        uuid channel_id FK,UK
        text platform UK
        text external_account_id UK
        text credential_ref
        text status
    }

    schedules {
        uuid id PK,UK "parent UK(channel_id, id)"
        uuid channel_id FK,UK
        date local_date UK
        integer slot_no UK
        text timezone
        timestamptz planned_at
        text status
    }

    trends {
        uuid id PK
        text source UK
        text source_key UK
        text headline
        timestamptz observed_at
        numeric score
    }

    content_ideas {
        uuid id PK,UK "parent UK(channel_id, id)"
        uuid channel_id FK,UK
        uuid trend_id FK "nullable"
        text category
        text fingerprint UK
        jsonb evidence
        text status
    }

    scripts {
        uuid id PK,UK "parent UK(channel_id, id)"
        uuid channel_id FK,UK
        uuid idea_id FK,UK "composite FK"
        integer version UK
        boolean is_fiction
        text status
    }

    videos {
        uuid id PK,UK "parent UK(channel_id, id)"
        uuid channel_id FK,UK
        uuid script_id FK,UK "composite FK"
        uuid schedule_id FK,UK "nullable composite FK"
        integer render_version UK
        text checksum UK "partial UK"
        integer retention_hours
        timestamptz cleanup_after
        text status
    }

    media_assets {
        uuid id PK
        uuid channel_id FK
        uuid video_id FK "composite FK"
        text kind
        text storage_key UK
        bigint byte_size
        text rights_status
        timestamptz deleted_at
    }
```

---

## 2. Publishing and Measurement

Shows how one completed `videos` row fans out into independent `publications` rows per `social_accounts` destination, how retries append `publication_attempts` linked to optional `job_attempts`, and how `analytics_snapshots` tracks per-platform performance over time.

```mermaid
erDiagram
    channels ||--o{ publications : "scopes"
    videos ||--o{ publications : "distributes"
    social_accounts ||--o{ publications : "receives"
    publications ||--o{ publication_attempts : "retries"
    job_attempts |o--o{ publication_attempts : "executes"
    publications ||--o{ analytics_snapshots : "measures"

    channels {
        uuid id PK
        text slug UK
        text status
    }

    videos {
        uuid id PK,UK "parent UK(channel_id, id)"
        uuid channel_id FK,UK
        text status
        timestamptz cleanup_after
    }

    social_accounts {
        uuid id PK,UK "parent UK(channel_id, id)"
        uuid channel_id FK,UK
        text platform
        text status
    }

    publications {
        uuid id PK,UK "parent UK(channel_id, id)"
        uuid channel_id FK,UK
        uuid video_id FK,UK "composite FK"
        uuid social_account_id FK,UK "composite FK"
        timestamptz scheduled_at
        text status
        text remote_post_id UK "partial UK"
        timestamptz published_at
    }

    job_attempts {
        uuid id PK,UK
        uuid job_id FK,UK
        uuid publication_id FK,UK "nullable composite FK to jobs"
        integer attempt_no UK
        text outcome
    }

    publication_attempts {
        uuid id PK
        uuid publication_id FK,UK
        uuid job_attempt_id FK "nullable"
        integer attempt_no UK
        text request_key
        text outcome
        text remote_receipt
    }

    analytics_snapshots {
        uuid id PK
        uuid publication_id FK,UK
        timestamptz captured_at UK
        bigint views
        bigint likes
        integer average_watch_ms
        numeric completion_ratio
    }
```

---

## 3. Background Work, Quota, and Auditability

Shows the PostgreSQL-backed job queue (`jobs`), execution attempt records (`job_attempts`), shared free-tier quota ledger (`api_usage`), and append-only operational history (`audit_logs`).

```mermaid
erDiagram
    channels ||--o{ jobs : "queues"
    schedules |o--o{ jobs : "triggers"
    videos |o--o{ jobs : "processes"
    publications |o--o{ jobs : "dispatches"
    jobs ||--o{ job_attempts : "records"
    jobs ||--o{ api_usage : "consumes"
    users |o--o{ audit_logs : "initiates"
    channels |o--o{ audit_logs : "concerns"

    users {
        uuid id PK
        text email UK
        boolean is_active
    }

    channels {
        uuid id PK
        text slug UK
        text status
    }

    schedules {
        uuid id PK,UK "parent UK(channel_id, id)"
        uuid channel_id FK,UK
        date local_date UK
        integer slot_no UK
        text status
    }

    videos {
        uuid id PK,UK "parent UK(channel_id, id)"
        uuid channel_id FK,UK
        text status
    }

    publications {
        uuid id PK,UK "parent UK(channel_id, video_id, id)"
        uuid channel_id FK,UK
        uuid video_id FK,UK
        text status
    }

    jobs {
        uuid id PK,UK
        uuid channel_id FK,UK
        uuid schedule_id FK "nullable composite FK"
        uuid video_id FK "nullable composite FK"
        uuid publication_id FK,UK "nullable composite FK"
        text kind
        text dedupe_key UK
        text status
        timestamptz run_after
        timestamptz lease_until
    }

    job_attempts {
        uuid id PK,UK
        uuid job_id FK,UK
        uuid publication_id FK,UK "nullable composite FK to jobs"
        integer attempt_no UK
        timestamptz started_at
        timestamptz finished_at
        text outcome
    }

    api_usage {
        uuid id PK
        uuid job_id FK
        text provider UK
        text quota_scope UK
        timestamptz bucket_start
        text metric UK
        bigint units
        text request_key UK
        text state
    }

    audit_logs {
        uuid id PK
        uuid actor_id FK "nullable automation"
        uuid channel_id FK "nullable"
        text action
        text entity_type
        uuid entity_id
        timestamptz created_at
    }
```

---

## 4. Authentication, Sessions, MFA, and Throttling (`VF-009` Proposed — Planned for `VF-010`)

Shows the 5 newly proposed authentication tables (`auth_sessions`, `auth_challenges`, `auth_totp_credentials`, `auth_recovery_codes`, `auth_rate_limits`) alongside `users` and the reused `audit_logs` table. `auth_rate_limits` intentionally has no foreign key to `users` so unknown-email throttling never leaks account existence.

```mermaid
erDiagram
    users ||--o{ auth_sessions : "authenticates"
    users ||--o{ auth_challenges : "verifies"
    users ||--o{ auth_totp_credentials : "enrolls"
    auth_challenges |o--o| auth_totp_credentials : "binds_enrollment"
    users ||--o{ auth_recovery_codes : "backs_up"
    users |o--o{ audit_logs : "records"

    users {
        uuid id PK
        text email UK "unique lower(email) + single-admin index"
        text password_hash
        boolean is_active
        timestamptz last_login_at
    }

    auth_sessions {
        uuid id PK
        uuid user_id FK
        text token_digest UK "SHA-256 digest only"
        text csrf_token
        text device_label
        text ip_prefix
        timestamptz last_activity_at
        timestamptz idle_expires_at
        timestamptz absolute_expires_at
        timestamptz revoked_at
        text revoke_reason
    }

    auth_challenges {
        uuid id PK,UK "parent UK(user_id, id)"
        uuid user_id FK,UK
        text token_digest UK "SHA-256 digest only"
        text purpose
        integer attempt_count
        integer max_attempts
        timestamptz expires_at
        timestamptz consumed_at
        timestamptz revoked_at
    }

    auth_totp_credentials {
        uuid id PK
        uuid user_id FK "partial UK active/pending"
        uuid enrollment_challenge_id FK,UK "nullable composite FK for pending"
        text secret_ciphertext "AEAD encrypted"
        text key_version
        text status
        bigint last_used_step
        timestamptz confirmed_at
        timestamptz disabled_at
    }

    auth_recovery_codes {
        uuid id PK
        uuid user_id FK,UK
        uuid batch_id
        text code_digest UK "keyed digest only"
        timestamptz used_at
        timestamptz revoked_at
    }

    auth_rate_limits {
        uuid id PK
        text scope UK
        text bucket_key UK "HMAC digest, no FK"
        integer failure_count
        timestamptz window_started_at
        timestamptz blocked_until
        timestamptz last_attempt_at
    }

    audit_logs {
        uuid id PK
        uuid actor_id FK "nullable"
        uuid channel_id FK "nullable for auth events"
        text action
        text entity_type
        uuid entity_id
        timestamptz created_at
    }
```

---

## Foreign-Key Traceability Summary

The four diagrams show 32 distinct parent-child pairs (with `users → audit_logs` depicted in both Diagram 3 and Diagram 4). Two pairs each represent two foreign keys, for 34 declared foreign key constraints across all 22 tables. Each pair maps to declared foreign keys in [Database Design](database-design.md):

| Diagram | Relationship | Declared Foreign Key |
| --- | --- | --- |
| 1 | `users` → `channels` | `channels(owner_id) → users(id)` |
| 1 | `channels` → `channel_settings` | `channel_settings(channel_id) → channels(id)` |
| 1 | `channels` → `social_accounts` | `social_accounts(channel_id) → channels(id)` |
| 1 | `channels` → `schedules` | `schedules(channel_id) → channels(id)` |
| 1 | `channels` → `content_ideas` | `content_ideas(channel_id) → channels(id)` |
| 1 | `trends` → `content_ideas` | `content_ideas(trend_id) → trends(id)` |
| 1 | `channels` → `scripts` | `scripts(channel_id) → channels(id)` |
| 1 | `channels` → `videos` | `videos(channel_id) → channels(id)` |
| 1 | `channels` → `media_assets` | `media_assets(channel_id) → channels(id)` |
| 1 | `content_ideas` → `scripts` | `scripts(channel_id, idea_id) → content_ideas(channel_id, id)` |
| 1 | `scripts` → `videos` | `videos(channel_id, script_id) → scripts(channel_id, id)` |
| 1 | `schedules` → `videos` | `videos(channel_id, schedule_id) → schedules(channel_id, id)` |
| 1 | `videos` → `media_assets` | `media_assets(channel_id, video_id) → videos(channel_id, id)` |
| 2 | `channels` → `publications` | `publications(channel_id) → channels(id)` |
| 2 | `videos` → `publications` | `publications(channel_id, video_id) → videos(channel_id, id)` |
| 2 | `social_accounts` → `publications` | `publications(channel_id, social_account_id) → social_accounts(channel_id, id)` |
| 2 | `publications` → `publication_attempts` | `publication_attempts(publication_id) → publications(id)` |
| 2 | `job_attempts` → `publication_attempts` | `publication_attempts(job_attempt_id, publication_id) → job_attempts(id, publication_id)` |
| 2 | `publications` → `analytics_snapshots` | `analytics_snapshots(publication_id) → publications(id)` |
| 3 | `channels` → `jobs` | `jobs(channel_id) → channels(id)` |
| 3 | `schedules` → `jobs` | `jobs(channel_id, schedule_id) → schedules(channel_id, id)` |
| 3 | `videos` → `jobs` | `jobs(channel_id, video_id) → videos(channel_id, id)` |
| 3 | `publications` → `jobs` | `jobs(channel_id, publication_id) → publications(channel_id, id)` and `jobs(channel_id, video_id, publication_id) → publications(channel_id, video_id, id)` |
| 3 | `jobs` → `job_attempts` | `job_attempts(job_id) → jobs(id)` and `job_attempts(job_id, publication_id) → jobs(id, publication_id)` |
| 3 | `jobs` → `api_usage` | `api_usage(job_id) → jobs(id)` |
| 3 | `users` → `audit_logs` | `audit_logs(actor_id) → users(id)` |
| 3 | `channels` → `audit_logs` | `audit_logs(channel_id) → channels(id)` |
| 4 | `users` → `auth_sessions` | `auth_sessions(user_id) → users(id)` |
| 4 | `users` → `auth_challenges` | `auth_challenges(user_id) → users(id)` |
| 4 | `users` → `auth_totp_credentials` | `auth_totp_credentials(user_id) → users(id)` |
| 4 | `auth_challenges` → `auth_totp_credentials` | `auth_totp_credentials(user_id, enrollment_challenge_id) → auth_challenges(user_id, id)` |
| 4 | `users` → `auth_recovery_codes` | `auth_recovery_codes(user_id) → users(id)` |

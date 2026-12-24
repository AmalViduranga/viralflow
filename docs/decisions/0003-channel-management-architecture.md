# ADR-0003: Multi-Channel Domain, Configuration & Publishing Destination Architecture

- **Status:** Accepted & Implemented (**VF-027** design approved by owner; database foundation implemented in **VF-028** via revision `7e3c9b4d1a2f`; backend APIs, frontend workspace, and CI/Neon verification completed across **VF-029**–**VF-036**; real OAuth, AI generation, rendering, autonomous publishing, and analytics remain deferred to future milestones)
- **Date:** 2026-12-21
- **Related Documents:** [Channel Management Architecture](../architecture/channel-management-design.md), [Channels API Contract](../api/channels-api.md), [Database Design](../architecture/database-design.md), [ADR-0001: Database Architecture](0001-database-architecture.md), [ADR-0002: Authentication Architecture](0002-authentication-architecture.md)

## Context

Milestones 01–03 delivered the PostgreSQL foundation (`users`, `channels`, `channel_settings`, `social_accounts`, `audit_logs`, and auth tables), single-administrator Argon2id + TOTP MFA + CSRF authentication, and the responsive React admin dashboard shell.

Milestone 04 (`VF-027`–`VF-036`) introduces full multi-channel management so the administrator can onboard and independently configure unlimited logical editorial brands (starting with examples such as TwistLoop) across **YouTube Shorts** and **Facebook Reels**, with initial niches **Comedy & Memes**, **Mystery & Horror**, and **Trending Topics**, full automation with manual override, independent audience/timezone/scheduling rules, historical data preservation, and safe defaults—all within a **$0/month** initial operating budget on a **2 vCPU / 2 GiB RAM Linux ARM64 EC2** target.

Inspection of the Milestone 01 schema revealed four structural gaps to address cleanly before implementing APIs:
1. `channel_settings.auto_publish` currently has `server_default=true`, which risks accidental live publishing on newly created channels.
2. `channel_settings.time_windows` is an unstructured `JSONB` blob lacking relational uniqueness or per-slot analytics-suggestion metadata.
3. `social_accounts` enforces `platform IN ('youtube', 'facebook')`, `external_account_id NOT NULL`, and `credential_ref NOT NULL`, preventing pre-OAuth destination configuration in Milestone 04 and requiring DDL edits to add future platforms.
4. `channels` and `channel_settings` lack optimistic concurrency tokens (`version`) and case-insensitive slug uniqueness (`lower(slug)`).

## Decision (Proposed)

1. **Extend Existing Core Tables Non-Destructively (`VF-028`):** Reuse `channels`, `channel_settings`, `social_accounts`, and `audit_logs` via one reversible non-destructive additive and altering Alembic migration (`7e3c9b4d1a2f`) rather than creating duplicate domain tables. Add `description`, `branding_config`, `activated_at`, `paused_at`, `archived_at`, `version`, `ck_channels_active_requires_activated_at`, and `ux_channels_slug_lower` to `channels` (backfilling `activated_at` for legacy non-draft channels); alter `channel_settings.auto_publish` default to `false` (preserving legacy row values safely under the 5-gate invariant) and add explicit automation/duration/region/niche/preference columns plus `version`.
2. **Adopt a Hybrid Relational + Versioned-JSONB Storage Model:**
   - Store relationally queried, constrained, or worker-scheduled fields as typed PostgreSQL columns (`status`, `automation_mode`, `auto_generate`, `auto_publish`, `require_manual_review`, `daily_target`, `daily_generation_limit`, `min/target/max_duration_seconds`, `language`, `timezone`, `categories TEXT[]`, `target_regions TEXT[]`, `schedule_optimization_enabled`).
   - Store weekly publishing slots in a dedicated normalized **`channel_schedule_slots`** table (`channel_id`, `day_of_week`, `slot_time_local`, `enabled`, `source`) for deterministic uniqueness, clean DST-aware UTC projection, and future analytics-based slot suggestions.
   - Store sparse, evolving creative/provider-neutral preferences (`branding_config`, `content_preferences`, `media_preferences`, `platform_config`) in schema-versioned (`schema_version: 1`) Pydantic-validated `JSONB` columns.
3. **Enforce Safe Non-Publishing Defaults & 5-Gate Publishing Invariant:** Every new channel starts in `status = 'draft'` with `automation_mode = 'manual'`, `auto_generate = false`, `auto_publish = false`, `require_manual_review = true`, `daily_target = 2`, and `daily_generation_limit = 3`. Archiving forces `auto_generate = false` and `auto_publish = false`; reactivating returns a channel to `paused` (never directly `active`).
4. **Preserve Historical Data via Lifecycle Transitions Only:** Provide no permanent channel-deletion endpoint. Maintain `ON DELETE RESTRICT` across channel relations so archived channels retain full audit, media, and publication history.
5. **Separate Pre-OAuth Destination Foundation from Real OAuth (`VF-032`):** Generalize `social_accounts.platform` to a validated lowercase slug governed by an application-level platform registry (starting with `youtube` and `facebook`), add `pending` and `error` statuses, allow nullable `external_account_id`/`credential_ref` exclusively for non-active rows (`CHECK (status <> 'active' OR (credential_ref IS NOT NULL AND external_account_id IS NOT NULL))`), and keep `credential_ref` strictly server-side.
6. **Use Row Locking + Optimistic `version` Concurrency:** Guard concurrent desktop/mobile edits with `SELECT ... FOR UPDATE` on the owner-scoped `channels` row plus explicit `version` checks (`409 version_conflict`).

## Alternatives Considered

| Decision Area | Alternative Considered | Why Not Selected | Trade-Off Accepted |
| --- | --- | --- | --- |
| **Weekly Schedule Storage** | Store all weekly slots inside `channel_settings.time_windows` JSONB only | Lacks native SQL uniqueness per `(channel_id, day_of_week, slot_time_local)`, complicates future worker slot indexing and per-slot analytics suggestions | Adds 1 small normalized table (`channel_schedule_slots`) |
| **Multi-Niche Modeling** | Separate `niches` + `channel_niches` join tables | Over-normalized for a small curated catalog (3–15 niches) when `channel_settings.categories TEXT[]` already exists with `cardinality > 0` check | Niche catalog metadata lives in versioned backend code (`GET /channels/metadata/niches`) rather than a lookup table |
| **Creative Preferences** | 25+ individual SQL columns for TTS rate, music mood, subtitle theme, excluded topics, etc. | High migration churn whenever AI/render options evolve across upcoming milestones | Pydantic strict validation (`schema_version: 1`, `extra="forbid"`) enforces JSONB integrity in application services |
| **Pre-OAuth Destinations** | Separate `planned_destinations` table distinct from `social_accounts` | Duplicates platform/config modeling and breaks single-table continuity when real OAuth arrives | Requires relaxing `NOT NULL` on `external_account_id` / `credential_ref` with a strict conditional `CHECK` constraint |
| **Channel Deletion** | Soft-delete `deleted_at` or cascading hard `DELETE` | Cascading deletes destroy audit/analytics history; `archived` status already models non-destructive retirement cleanly | Archived slugs remain reserved (preserving historical uniqueness and URL stability) |

## Security, Operational, Performance & Cost Implications

- **Security:** Reuses Milestone 02 MFA sessions, session-bound CSRF/Origin protection, and strict `channels.owner_id` scoping (`404 channel_not_found`). `credential_ref` is never exposed to clients or `audit_logs`. Safe defaults prevent unintended public uploads.
- **Operational:** Non-destructive additive and altering Alembic migration (`7e3c9b4d1a2f`) preserves existing Neon data and auth tables, backfills legacy non-draft `activated_at` timestamps, treats `channel_schedule_slots` as the sole authoritative schedule source (retaining legacy `time_windows` read-only), and guards `downgrade()` against losing any newly configured Milestone 04 data. Separating `daily_generation_limit` from `daily_target` and per-destination `daily_publish_limit` bounds AI/render spend and platform quota usage independently.
- **Performance:** Indexed owner/status queries, bounded pagination (`<= 50`), and normalized schedule slots keep PostgreSQL queries lightweight on 2 vCPU / 2 GiB ARM64 EC2 and avoid waking Neon Free compute unnecessarily.
- **Cost:** **$0/month** additional infrastructure, zero external services, and zero paid APIs introduced in Milestone 04.

## Owner-Approved Decisions (Finalized Before `VF-028A`)

1. **Slug Immutability After First Activation (Approved):** `channels.slug` is editable only during `draft` status (prior to first activation, tracked via `activated_at`) and becomes strictly immutable after first activation, including in `paused` and `archived` states. `display_name` remains editable.
2. **Predefined + Custom Multi-Niche Support (Approved):** Channels support multiple niches combining initial predefined slugs (`comedy_memes`, `mystery_horror`, `trending_topics`) and channel-owned custom niches (`channel_settings.custom_niches` `JSONB` array, normalized/deduplicated/length-bounded without source-code changes). Custom niche text is treated strictly as untrusted data by future AI integrations.
3. **Interactive Mutation Session Refresh (Approved for `VF-029`):** Successful interactive channel mutations will refresh idle session activity while preserving the 24-hour absolute expiry; background polling requests remain non-extending. Existing authentication behavior is not modified in `VF-028A`.

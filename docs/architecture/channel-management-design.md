# Channel Management & Publishing Foundation Architecture

> **Status:** Implemented, verified, and merged (**VF-027**–**VF-036**, Milestone 04 merged into `dev` via PR #40 and promoted to `main` via PR #41; extended in Milestone 05 on `feature/job-queue-ai-worker` with atomic `archive_channel` job cancellation and per-channel claim advisory locks).
>
> - **Implemented (Milestones 01–04, merged to `main`):** 11 core/auth/channel PostgreSQL application tables + `alembic_version` (revisions `c6706b1eb6ae`, `41b22b63caf2`, and `7e3c9b4d1a2f`, PostgreSQL 17 CI-verified and applied with zero drift to Neon dev); reusable channel-ownership helpers (`backend/app/auth/authorization.py`); all 19 `/api/v1/channels` CRUD/lifecycle/settings/schedule/destination APIs (`VF-029`–`VF-032`); responsive `/channels`, `/channels/new`, `/channels/:channelId`, and `/channels/:channelId/edit` workspace with 8-step guided wizard, live Global Channel Selector, and Overview integration (`VF-033`–`VF-035`); and `VF-036` hardening, integration tests, headless multi-viewport checks, and read-only Neon verification.
> - **Extended in Milestone 05 (`feature/job-queue-ai-worker`, pending PR review):** Added `jobs`, `job_attempts`, and `worker_heartbeats` (`9f4a2c8e6b1d`, 14 application tables total), shared per-channel advisory locking between `pause`/`archive` and worker job claiming, and atomic cancellation of queued/running jobs when archiving a channel.
> - **Not Operational Yet (Future Milestones 06–15):** Real Google/YouTube Data API and Meta/Facebook Graph API OAuth flows and token storage, real AI content generation, TTS/FFmpeg video rendering, autonomous scheduling/publishing execution, and analytics ingestion/optimization workers.

## 1. Architectural Principles & Existing Baseline Findings

ViralFlow models **one logical editorial channel** as an independent brand owned by the private administrator, capable of publishing across **multiple social destinations** (starting with **YouTube Shorts** and **Facebook Reels**, extensible to future platforms) with zero hardcoded channel-count limits and zero out-of-pocket infrastructure cost (targeting a single 2 vCPU / 2 GiB RAM Linux ARM64 EC2 host).

### Existing Baseline Assessment (What Exists vs. Gaps)

| Existing Component | Already Implemented (Milestones 01–03) | Gaps Addressed in Milestone 04 (`VF-028`–`VF-036`) |
| --- | --- | --- |
| `channels` (`backend/app/models/channel.py`) | `id`, `owner_id` (FK `users.id` `RESTRICT`), `slug` (`UNIQUE`), `display_name`, `status` (`draft`, `active`, `paused`, `archived`, default `'draft'`), timestamps, `ix_channels_owner_id_status` | Add `description`, `branding_config` (`JSONB`), `paused_at`, `archived_at`, `version` (optimistic concurrency), case-insensitive slug uniqueness (`ux_channels_slug_lower`), and lowercase slug check constraint. |
| `channel_settings` (`backend/app/models/channel_settings.py`) | Strict 1:1 PK/FK `channel_id`, `language` (`'en'`), `timezone` (`'Asia/Colombo'`), `categories` (`TEXT[]`, non-empty), `daily_target` (`2`), `time_windows` (`JSONB`), `retention_hours` (`24`), `auto_publish` (`server_default=true`) | **Safety fix:** Change `auto_publish` default to `false` so new channels cannot publish accidentally. Add `target_regions`, `automation_mode`, `auto_generate`, `require_manual_review`, `daily_generation_limit`, `min_duration_seconds`, `max_duration_seconds`, `target_duration_seconds`, `schedule_optimization_enabled`, `content_preferences` (`JSONB`), `media_preferences` (`JSONB`), and `version`. |
| Schedule slots | Unstructured `channel_settings.time_windows` (`JSONB`) | Add normalized `channel_schedule_slots` table for indexed weekly day/local-time slots and analytics-suggestion metadata, retaining `time_windows` as deprecated/legacy compatibility or clean migration path. |
| `social_accounts` (`backend/app/models/social_account.py`) | `id`, `channel_id` (FK `RESTRICT`), `platform` (`youtube`, `facebook`), `external_account_id` (`NOT NULL`), `display_name`, `credential_ref` (`NOT NULL`), `token_expires_at`, `status` (`active`, `disconnected`, `revoked`, `disabled`), composite `uq_social_accounts_channel_id_id`, partial unique `ux_social_accounts_channel_id_platform_active` | Support pre-OAuth foundation records (`pending`, `error` statuses), make `external_account_id` and `credential_ref` nullable for non-active rows with DB invariant `status != 'active' OR (credential_ref IS NOT NULL AND external_account_id IS NOT NULL)`, replace rigid `platform` check with extensible lowercase slug pattern + app registry, and add `external_handle`, `platform_config` (`JSONB`), `last_verified_at`, `last_error_code`. |
| `require_owned_channel_mutation` (`backend/app/auth/authorization.py`) | Currently depends on `require_authenticated_admin_non_extending` | **Owner-approved for `VF-029`:** Successful interactive channel mutations refresh idle session activity via `require_authenticated_admin` (preserving the 24-hour absolute expiry), while background/status polls remain non-extending. Existing auth behavior is not altered during `VF-028A`. |
| Frontend (`ChannelsPage.tsx`, `ChannelSelector.tsx`) | Placeholder empty states, ViralFlow UI Design V1 tokens, `ConfirmDialog`, `apiClient`, `csrf`, TanStack Query | Replace placeholders with live `/channels`, `/channels/new`, `/channels/:channelId` workspaces, interactive `ChannelSelector`, and real Overview channel summaries. |

---

## 2. Channel Domain Model (`A`)

### Identity, Branding & Multi-Niche Modeling

- **Ownership & Cardinality:** Every channel has an immutable `owner_id` referencing `users.id` (`ON DELETE RESTRICT`). No hardcoded upper bound is placed on the number of channels; **TwistLoop** is purely an example initial brand, never hardcoded in backend or frontend code.
- **Identity Fields:**
  - `display_name` (`3–100` chars, trimmed, non-blank; remains editable across non-archived states).
  - `slug` (`3–64` chars, lowercase ASCII alphanumeric + single internal hyphens `^[a-z0-9]+(?:-[a-z0-9]+)*$`, globally unique case-insensitively via `ux_channels_slug_lower`). **Owner-approved rule:** editable only while `status == 'draft'` and `activated_at IS NULL`; strictly immutable after first activation (including `paused` and `archived` states).
  - `description` (optional, max `500` chars).
  - `branding_config` (`JSONB`, schema-validated): optional `tagline` (max `120` chars), `accent_color` (strict `#RRGGBB`), `watermark_text` (max `40` chars), and `brand_voice_summary` (max `280` chars). No raw image binaries are stored in PostgreSQL.
- **Multi-Niche Support (Predefined + Custom, Owner-Approved):**
  - Every channel supports multiple niches stored as normalized, deduplicated lowercase slugs in `channel_settings.categories` (`TEXT[]`, `1–10` niches per channel).
  - **Initial predefined niches:** `comedy_memes` (**Comedy & Memes**), `mystery_horror` (**Mystery & Horror**), and `trending_topics` (**Trending Topics**).
  - **Channel-owned custom niches:** Stored in `channel_settings.custom_niches` (`JSONB` array, max `5` custom niches per channel, owned strictly by the channel/administrator without source-code changes). Each entry carries `{ "slug": "<normalized_slug>", "label": "<display_label>", "description": "<optional_guidance>" }` with strict validation:
    - `slug`: normalized lowercase ASCII `[a-z0-9_]` (`2–48` chars, collapsing whitespace/hyphens to underscores, deduplicated case-insensitively against both predefined and sibling custom niches).
    - `label`: trimmed, control-character-free (`2–60` chars).
    - `description`: optional, control-character-free (`<= 200` chars).
  - **AI Prompt Safety Boundary:** Future AI generation workers MUST treat all custom niche text (`label`, `description`) as **untrusted user data**—passed strictly as structured data fields with explicit delimiting and schema validation, never interpolated into system-level instructions or executable commands.

### Channel Lifecycle & State Machine

Historical records are **never permanently deleted** (`ON DELETE RESTRICT` across `channels`, `channel_settings`, `social_accounts`, `audit_logs`, and future content/publication tables). Channels transition strictly through audited lifecycle endpoints:

```mermaid
stateDiagram-v2
    [*] --> draft: Create Channel (POST /channels)
    draft --> active: Activate (POST .../activate)
    draft --> archived: Archive (POST .../archive)
    active --> paused: Pause (POST .../pause)
    active --> archived: Archive (POST .../archive)
    paused --> active: Resume (POST .../resume)
    paused --> archived: Archive (POST .../archive)
    archived --> paused: Reactivate (POST .../reactivate)
```

| Transition | Endpoint | Allowed From | Target | Operational Effect |
| --- | --- | --- | --- | --- |
| **Create** | `POST /api/v1/channels` | *(new)* | `draft` | Atomically creates `channels` + safe `channel_settings` (`auto_publish=false`, `auto_generate=false`). |
| **Activate** | `POST /api/v1/channels/{id}/activate` | `draft` | `active` | Validates complete settings (at least 1 niche, valid IANA timezone, `daily_target >= 1`). Clears `paused_at`/`archived_at`. |
| **Pause** | `POST /api/v1/channels/{id}/pause` | `active` | `paused` | Sets `paused_at = now()`. Halts future automated generation/scheduling while preserving drafts, history, and connections. |
| **Resume** | `POST /api/v1/channels/{id}/resume` | `paused` | `active` | Clears `paused_at`. Re-enables eligible automation according to channel settings. |
| **Archive** | `POST /api/v1/channels/{id}/archive` | `draft`, `active`, `paused` | `archived` | Sets `archived_at = now()`, forces `auto_generate = false` and `auto_publish = false` safely, hides from default active selector while preserving 100% of historical data. |
| **Reactivate** | `POST /api/v1/channels/{id}/reactivate` | `archived` | `paused` | Returns to `paused` (never directly `active`) with `auto_publish = false` so the administrator explicitly reviews configuration before resuming automation. |

Invalid transitions (e.g., `pause` on `draft`, `resume` on `archived`, `activate` on `active`) fail deterministically with HTTP `409 Conflict` (`invalid_state_transition`).

### Audit Requirements

Every mutating channel operation writes an append-only row to `audit_logs` within the **same database transaction** as the state change (`actor_id = current_user.id`, `channel_id = channel.id`, `entity_type` in `channel` | `channel_settings` | `channel_schedule` | `social_account`, `details` containing only sanitized field diffs/status transitions — never `credential_ref`, tokens, or private secrets).

---

## 3. Channel-Specific Configuration (`B`)

Every channel maintains fully independent configuration in `channel_settings` + `channel_schedule_slots`:

| Category | Fields & Storage | Validation & Safe Defaults |
| --- | --- | --- |
| **Audience & Locale** | `language` (`TEXT`), `target_regions` (`TEXT[]`), `timezone` (`TEXT`) | BCP-47 language tag (default `"en"`), ISO 3166-1 alpha-2 uppercase country codes (default `["US"]`, 1–10 regions), valid IANA timezone verified via Python `zoneinfo.available_timezones()` (default `"UTC"` or administrator-selected, e.g., `"America/New_York"`, `"Asia/Colombo"`). |
| **Editorial Content** | `categories` (`TEXT[]`), `content_preferences` (`JSONB`) | 1–5 validated niche slugs. `content_preferences` schema (`schema_version: 1`): `style` (e.g., `fast_paced`, `storytelling`, `documentary`, `meme_punchline`), `tone` (e.g., `humorous`, `suspenseful`, `informative`, `conversational`), `excluded_topics` (list of up to 30 lowercase keywords/phrases, max 60 chars each), `hook_style`, `cta_template`, `require_originality_check` (default `true`), `ai_disclosure_required` (default `true`). |
| **Video Duration** | `min_duration_seconds`, `target_duration_seconds`, `max_duration_seconds` (`INTEGER`) | Database bounds extensible for future longer videos (`5 <= min <= target <= max <= 600`; Shorts/Reels defaults `20`, `35`, `55`, with platform-specific `15–60s` API validation for Shorts/Reels destinations). |
| **Media Preferences** | `media_preferences` (`JSONB`) | Schema (`schema_version: 1`): `aspect_ratio` (`"9:16"`), `tts_voice_profile` (provider-neutral preset name, e.g., `"energetic_neutral"`), `tts_speaking_rate` (`0.75–1.35`, default `1.0`), `music_mood` (`"none"` | `"upbeat"` | `"suspense"` | `"ambient"`), `music_volume_db` (`-30` to `-10`, default `-18`), `subtitles_enabled` (default `true`), `subtitle_style` (`"bold_centered"` | `"minimal_lower"` | `"karaoke_highlight"`), `visual_style` (`"kinetic_typography"` | `"illustrated_cards"` | `"hybrid_stock"`). No provider API keys or hardcoded paid model IDs. |
| **Automation & Manual Override** | `automation_mode` (`TEXT`), `auto_generate` (`BOOLEAN`), `auto_publish` (`BOOLEAN`), `require_manual_review` (`BOOLEAN`) | `automation_mode` in `manual` | `semi_auto` | `full_auto` (default `manual`). **Safe defaults:** `auto_generate = false`, `auto_publish = false`, `require_manual_review = true`. In `full_auto` mode (when explicitly opted in), generation and publishing run unattended while the administrator can override at any time via channel `pause`, toggling `require_manual_review = true`, or disabling per-destination `auto_publish`. |
| **Generation Limits & Retention** | `daily_target` (`INTEGER`), `daily_generation_limit` (`INTEGER`), `retention_hours` (`INTEGER`) | `daily_target` default `2` (`1–10`), representing target videos produced per channel day. `daily_generation_limit` default `3` (`>= daily_target`, max `15`), capping total AI/render attempts including retries/regenerations independently from platform publication counts. `retention_hours` default `24` (`0–168`) for local media cleanup on EC2 disk. |
| **Publishing Days, Time Slots & Optimization** | `channel_schedule_slots` table + `schedule_optimization_enabled` (`BOOLEAN`) | Up to `10` active local `HH:MM` slots per day-of-week (`0=Monday..6=Sunday`) evaluated in the channel's IANA `timezone`. `schedule_optimization_enabled` defaults to `false`; when enabled in future analytics milestones, optimizer proposals are recorded with `source = 'analytics_suggested'` without silently breaking daily caps. |

### Safe-Publishing Multi-Gate Invariant

Automated publishing in future workers is permitted **only when ALL five gates are true**:
1. `channels.status == 'active'`
2. `channel_settings.automation_mode == 'full_auto'`
3. `channel_settings.auto_publish == true` AND `channel_settings.require_manual_review == false`
4. Target `social_accounts.status == 'active'` AND `social_accounts.credential_ref IS NOT NULL`
5. Target `social_accounts.platform_config.auto_publish == true` (and `default_privacy` explicitly configured; defaults to `"private"`).

---

## 4. Publishing Destinations Architecture (`C`)

- **One Channel → Many Destinations:** A single channel (e.g., TwistLoop) can hold independent destination records for `youtube` (YouTube Shorts) and `facebook` (Facebook Reels), plus future platforms (`tiktok`, `instagram_reels`) added via the platform registry without table redesign.
- **No Real OAuth in Milestone 04:** `VF-032` manages destination metadata, lifecycle state, per-destination defaults, and provider-adapter interfaces only. Real OAuth authorization callbacks, encrypted refresh-token storage, and token refresh jobs are explicitly deferred to the dedicated Platform Integration milestone.
- **Connection Lifecycle States:** `pending` (registered metadata awaiting future OAuth), `active` (authorized with verified server-side `credential_ref`), `disconnected` (intentionally detached by admin), `revoked` (token invalidated remotely), `disabled` (temporarily muted by admin without disconnecting), `error` (last token/API verification failed).
- **Credential & Redaction Boundaries:**
  - Database CHECK constraint enforces `status != 'active' OR (credential_ref IS NOT NULL AND external_account_id IS NOT NULL)`.
  - `credential_ref` is **never** accepted from browser API clients, never returned in HTTP responses, never logged, and never persisted in `audit_logs.details`.
- **Separation of Generation vs. Publication Counts:**
  - `channel_settings.daily_target` (default `2`) and `daily_generation_limit` govern how many vertical videos are generated/rendered for the channel per day.
  - Each destination stores an independent `platform_config.daily_publish_limit` (default `2`, bounded `1–10`) and `platform_config.default_privacy` (`"private"` | `"unlisted"` | `"public"`, default `"private"`). One generated video may be published once to YouTube Shorts and once to Facebook Reels (2 independent `publications` rows in future milestones, never counting as 2 generations).
- **Duplicate Publishing Prevention:**
  - Preserves `ux_social_accounts_channel_id_platform_active` (at most one active destination per `(channel_id, platform)`), `uq_social_accounts_platform_external_account_id` (prevents two channels binding the same external platform account), and `uq_social_accounts_channel_id_id` (enabling composite `(channel_id, social_account_id)` FKs and `(video_id, social_account_id)` uniqueness on future `publications`).

---

## 5. Database Architecture & Migration Plan (`D`)

### Reuse First, Extend Non-Destructively (`VF-028`)

No existing table is dropped or replaced. Revisions `c6706b1eb6ae` and `41b22b63caf2` remain untouched; `VF-028` adds one reversible **non-destructive additive and altering** Alembic migration (`7e3c9b4d1a2f`, adding new columns/table/indexes/constraints and safely altering defaults, nullability, and constraints on `channel_settings` and `social_accounts` with explicit preflight and downgrade guards):

#### 1. Additive Extensions to `channels`
| Column / Constraint | Type / Definition | Justification |
| --- | --- | --- |
| `description` | `TEXT NULL` | Optional editorial summary; bounded at app/check (`char_length(description) <= 500`). |
| `branding_config` | `JSONB NOT NULL DEFAULT '{}'::jsonb` | Sparse, schema-versioned visual identity metadata that is not queried relationally. |
| `paused_at` | `TIMESTAMPTZ NULL` | Audit-ready lifecycle timestamp when channel entered `paused`. |
| `archived_at` | `TIMESTAMPTZ NULL` | Audit-ready lifecycle timestamp when channel entered `archived`. |
| `version` | `INTEGER NOT NULL DEFAULT 1` (`CHECK version >= 1`) | Optimistic concurrency token preventing lost updates across desktop/mobile tabs. |
| `ux_channels_slug_lower` | `UNIQUE INDEX ON channels (lower(slug))` | Prevents case-variant slug collisions (`TwistLoop` vs `twistloop`). |
| `ck_channels_slug_format` | `CHECK (slug ~ '^[a-z0-9]+(?:-[a-z0-9]+)*$' AND char_length(slug) BETWEEN 3 AND 64)` | Enforces clean URL-safe lowercase slugs at the database boundary. |

#### 2. Additive Extensions to `channel_settings`
| Column / Constraint | Type / Definition | Justification |
| --- | --- | --- |
| `auto_publish` (default update) | `ALTER COLUMN auto_publish SET DEFAULT false` | Prevents accidental public publishing on new channels without breaking existing rows. |
| `target_regions` | `TEXT[] NOT NULL DEFAULT ARRAY['US']::text[]` (`CHECK cardinality >= 1`) | Normalized array matching existing `categories TEXT[]` convention for fast filtering. |
| `automation_mode` | `TEXT NOT NULL DEFAULT 'manual'` (`CHECK IN ('manual', 'semi_auto', 'full_auto')`) | Relational enum column queried by future scheduler/worker leases. |
| `auto_generate` | `BOOLEAN NOT NULL DEFAULT false` | Decouples AI/render automation from live publishing. |
| `require_manual_review` | `BOOLEAN NOT NULL DEFAULT true` | Explicit human-approval gate before publishing. |
| `daily_generation_limit` | `INTEGER NOT NULL DEFAULT 3` (`CHECK daily_generation_limit >= daily_target AND daily_generation_limit <= 15`) | Hard server-side cost/quota guardrail separating generation attempts from publish counts. |
| `min_duration_seconds` / `target_duration_seconds` / `max_duration_seconds` | `INTEGER NOT NULL` (`20`, `35`, `55`; `CHECK 15 <= min AND min <= target AND target <= max AND max <= 60`) | Normalized integer bounds queried by script/render pipelines. |
| `schedule_optimization_enabled` | `BOOLEAN NOT NULL DEFAULT false` | Explicit opt-in for future analytics-driven slot recommendations. |
| `content_preferences` | `JSONB NOT NULL DEFAULT '{}'::jsonb` | Flexible, schema-validated editorial preferences (style, tone, excluded topics, disclosure). |
| `media_preferences` | `JSONB NOT NULL DEFAULT '{}'::jsonb` | Flexible, schema-validated TTS, music, subtitle, and visual preferences. |
| `version` | `INTEGER NOT NULL DEFAULT 1` (`CHECK version >= 1`) | Optimistic concurrency for independent settings updates. |

#### 3. New Normalized Table: `channel_schedule_slots` (Authoritative Scheduling Source)
Why a dedicated table instead of burying slots only in `channel_settings.time_windows` JSONB?
- **`channel_schedule_slots` is the sole authoritative scheduling source** for Milestone 04+ APIs and future scheduling/publishing workers.
- Enables PostgreSQL uniqueness constraints (`(channel_id, day_of_week, slot_time_local)`), clean per-slot `enabled` flags, deterministic ordering (`ORDER BY day_of_week, slot_time_local`), and future indexed worker scheduling queries (`WHERE enabled = true`) without scanning/rewriting nested JSON blobs.
- Existing `channel_settings.time_windows` is retained strictly as a **read-only legacy compatibility column** (`DEFAULT '[]'::jsonb`) so historical `c6706b1eb6ae` rows are never silently discarded; it is never dual-written or consulted by Milestone 04+ schedulers.

| Column | Type | Constraints |
| --- | --- | --- |
| `id` | `UUID` | `PRIMARY KEY DEFAULT gen_random_uuid()` |
| `channel_id` | `UUID` | `NOT NULL REFERENCES channels(id) ON DELETE RESTRICT` |
| `day_of_week` | `SMALLINT` | `NOT NULL CHECK (day_of_week BETWEEN 0 AND 6)` (`0=Mon..6=Sun`) |
| `slot_time_local` | `TIME WITHOUT TIME ZONE` | `NOT NULL` (local wall-clock time in `channel_settings.timezone`) |
| `enabled` | `BOOLEAN` | `NOT NULL DEFAULT true` |
| `source` | `TEXT` | `NOT NULL DEFAULT 'manual' CHECK (source IN ('manual', 'analytics_suggested'))` |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | `NOT NULL DEFAULT now()` |

Indexes & constraints:
- `uq_channel_schedule_slots_channel_day_time` (`UNIQUE (channel_id, day_of_week, slot_time_local)`)
- `ix_channel_schedule_slots_channel_enabled` (`INDEX (channel_id, enabled, day_of_week, slot_time_local)`)

#### 4. Additive Extensions to `social_accounts`
- Drop old rigid `ck_social_accounts_platform` (`IN ('youtube', 'facebook')`) and replace with extensible lowercase slug constraint `platform ~ '^[a-z][a-z0-9_]{1,31}$'` (application layer enforces enabled platforms: `youtube`, `facebook`).
- Extend `status` check to `IN ('pending', 'active', 'disconnected', 'revoked', 'disabled', 'error')` with default `'pending'`.
- Alter `external_account_id` and `credential_ref` to nullable, paired with strict invariant:
  `CHECK (status <> 'active' OR (credential_ref IS NOT NULL AND external_account_id IS NOT NULL))`.
- Add `external_handle` (`TEXT NULL`), `platform_config` (`JSONB NOT NULL DEFAULT '{}'::jsonb`), `last_verified_at` (`TIMESTAMPTZ NULL`), `last_error_code` (`TEXT NULL`), and `version` (`INTEGER NOT NULL DEFAULT 1`).
- Replace `uq_social_accounts_platform_external_account_id` with a partial unique index `WHERE external_account_id IS NOT NULL` so multiple `pending` pre-OAuth destinations do not collide on `NULL`.

### Concurrency, Timezones, Migrations & Resource Efficiency

- **Concurrency & Transactions:** Channel creation writes `channels` + `channel_settings` + `audit_logs` in one atomic transaction. Lifecycle transitions, settings updates, and full schedule replacements lock the target `channels` row (`SELECT ... FROM channels WHERE id = :id AND owner_id = :owner_id FOR UPDATE`), verify optimistic `version` (returning `409 version_conflict` on stale clients), apply mutations, increment `version`, and write `audit_logs` atomically before commit.
- **UTC Storage & DST-Safe Scheduling:** All timestamps (`created_at`, `updated_at`, `paused_at`, `archived_at`, `last_verified_at`) are stored in UTC (`TIMESTAMPTZ`). Weekly schedule slots store wall-clock `slot_time_local` (`TIME`) paired with `channel_settings.timezone` (IANA). When previewing or materializing upcoming UTC timestamps via Python `zoneinfo.ZoneInfo`, non-existent spring-forward local times shift forward to the next valid instant (`fold=0`) and ambiguous fall-back times resolve deterministically to the first occurrence (`fold=0`).
- **Migration & Recovery Safety:** Non-destructive additive and altering migration (`7e3c9b4d1a2f`) in `VF-028` (zero column/table drops on upgrade, preflight validation before DDL, monotonic `daily_generation_limit` and `activated_at`/`paused_at`/`archived_at` legacy backfills, and fail-closed downgrade guards covering all newly introduced Milestone 04 columns), verified on disposable PostgreSQL 17 CI (`upgrade` → populated legacy path → constraint checks → downgrade safeguards → clean `downgrade` → `upgrade` → `alembic check`) before any Neon development migration with a Neon recovery branch.
- **ARM64 / 2 GiB RAM Efficiency:** Bounded page sizes (`default 20`, `max 50`), indexed owner-scoped queries, zero N+1 queries (using explicit `selectinload` or lightweight aggregate counts), and zero background keep-alive polling.

---

## 6. Frontend Architecture (`F`)

Preserves **ViralFlow UI Design V1** (Graphite Black / Soft White / Electric Violet, Dark default + Light theme, self-hosted Inter & Space Grotesk, mobile-first `360px`+ touch targets) and existing cookie/CSRF authentication:

- **Routes (`frontend/src/app/routes.ts`):**
  - `/channels` (`VF-033`) — Responsive multi-channel dashboard with status filter tabs (`All`, `Active`, `Draft`, `Paused`, `Archived`), channel cards/rows showing status badges, niches, timezone, daily target, automation mode, destination readiness badges, and confirmed lifecycle actions (`ConfirmDialog`).
  - `/channels/new` (`VF-034`) — Guided channel creation form (display name, auto-generated editable slug, description, multi-niche chips, country/language/timezone pickers, safe-default notice).
  - `/channels/:channelId` (`VF-034`) — Tabbed channel configuration workspace:
    1. **General & Branding** (name, description, branding metadata, lifecycle controls — no delete button; archive explains historical preservation)
    2. **Content & Audience** (multi-niche selector, language, target regions, IANA timezone, style/tone, excluded topics, duration bounds, voice/music/subtitle/visual preferences)
    3. **Automation & Schedule** (automation mode, manual review toggle, daily target & generation limit, weekly day/time-slot grid with UTC preview, analytics-optimization opt-in)
    4. **Publishing Destinations** (YouTube Shorts & Facebook Reels foundation cards, per-destination privacy/cap/auto-publish metadata, status badges, explicit notice that OAuth linking arrives in a future milestone)
- **Header `ChannelSelector` & Overview Integration (`VF-035`–`VF-036`):**
  - Hydrates channels from TanStack Query (`["channels", "list"]`) with bounded pagination (`<= 50`), debounced abortable server-side search across pages when more than 50 channels exist, route-aware selection state kept strictly in memory (zero channel identifiers persisted in `localStorage` or `sessionStorage`), safe fallback if archived/missing, unsaved-wizard navigation protection, and full private cache clearing on logout or session expiry.
  - Updates `OverviewPage` with real full-workspace lifecycle counts (`counts_by_status`), clearly labeled loaded-page daily target & destination readiness summaries (`connected`, `pending OAuth`, and `inactive` counts), explicit browser-local vs. channel-local vs. UTC timezone labels, and selected-channel readiness—never fabricating video metrics, views, or engagement charts.
- **Resilience & UX States:** Skeleton loaders, clear empty states (`0 channels`), inline field validation matching backend Pydantic errors, optimistic-lock `409 version_conflict` reload prompts, duplicate-submission prevention, and `useSensitivePwaLock` protection only where unsaved destructive/security transitions warrant it (preserving non-intrusive PWA behavior).

---

## 7. Future Integration Boundaries (`G`)

Milestone 04 establishes the **control-plane configuration source of truth** without coupling to downstream workers or external paid APIs:

| Future Subsystem | Contract with Milestone 04 | Guardrails & Compliance |
| --- | --- | --- |
| **AI Content Generation (`ai-worker`)** | Reads `channel_settings` (`categories`, `language`, `target_regions`, `content_preferences`, `min/target/max_duration_seconds`, `daily_generation_limit`) only for eligible channels (`status='active'` and `auto_generate=true`, or explicit manual trigger). | Configurable provider interface (Gemini free tier first), schema-validated outputs, zero automatic paid fallback, source citations for factual niches, original content generation only. |
| **Video Rendering Worker (`ai-worker`)** | Reads `media_preferences` (aspect ratio, TTS profile, subtitles, music mood/volume), `branding_config`, and `retention_hours`. | Bounded single-render concurrency on 2 vCPU / 2 GiB ARM64 EC2, FFmpeg argument arrays without shell interpolation, licensed/original assets only, prompt temporary-file cleanup. |
| **Scheduling & Publishing Workers** | Reads `channel_schedule_slots` + `channel_settings.timezone` to materialize UTC job slots, and checks all 5 Safe-Publishing gates plus `social_accounts.platform_config`. | Idempotent per-platform publication records keyed by `(video_id, social_account_id)` to prevent duplicate uploads on retry; private-by-default preview mode. |
| **Official Platform OAuth APIs** | Populates `social_accounts.external_account_id`, opaque `credential_ref`, `token_expires_at`, and transitions status `pending` → `active` through official YouTube Data API v3 and Meta Graph API flows. | Server-side encrypted credential storage only; respects platform rate limits, daily upload quotas, and AI-content disclosure rules. |
| **Analytics & Optimization** | Ingests per-destination performance metrics and, only when `schedule_optimization_enabled=true`, proposes `channel_schedule_slots` with `source='analytics_suggested'`. | Never exceeds `daily_generation_limit` or destination `daily_publish_limit`; preserves manual administrator override at all times. |

---

## 8. Milestone 04 Verification & Operational Boundary Summary (`VF-036`)

- **Automated Offline Suites:** `568` backend `pytest -W error` tests (isolated SQLite + FastAPI `TestClient`) and `92` frontend Vitest tests across `17` suites (jsdom + Testing Library), plus production Vite build, static-only PWA boundary verification, `0` high/critical npm vulnerabilities, and headless multi-viewport Chromium checks across Dark and Light themes (`1440×900` through `312×645`).
- **Real PostgreSQL 17 & Linux ARM64 CI:** GitHub Actions verifies Alembic migration upgrade/downgrade/constraints (11 tables, 129 columns, 85 constraints, 19 backing + 24 explicit indexes), `16` real multi-connection PostgreSQL 17 integration & concurrency scenarios, and Linux ARM64 (`ubuntu-24.04-arm`, Python 3.13) runtime compatibility.
- **Development Environment Verification (Neon PostgreSQL 17):** Read-only aggregate verification confirmed Alembic revision `7e3c9b4d1a2f`, intact single-administrator + MFA state, and live creation/activation of the initial **TwistLoop** channel through all 8 wizard steps (`active`, `America/New_York`, 14 enabled weekly slots, 2 pending pre-OAuth destinations with zero stored credentials or tokens).
- **Non-Operational Future Scope:** Real Google/YouTube and Meta/Facebook OAuth token exchange, AI content generation, TTS/FFmpeg video rendering, automated scheduling/publishing workers, and analytics ingestion remain intentionally unimplemented until later milestones.

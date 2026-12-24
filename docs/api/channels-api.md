# Channel Management REST API Contract (`/api/v1/channels`)

> **Status:** Milestone 04 API specification (**VF-027**), implemented and verified across **`VF-029`–`VF-036`**.
> - **Implemented & Verified (`VF-029`–`VF-036`):** All 19 backend `/api/v1/channels` endpoints — channel CRUD & lifecycle (`VF-029`), curated niche catalog & content/audience/media settings (`VF-030`), automation controls, quotas & weekly schedule (`VF-031`), pre-OAuth publishing destination management (`VF-032`), and full React frontend integration (`VF-033`–`VF-035`: `/channels`, `/channels/new`, `/channels/:channelId`, `/channels/:channelId/edit`, Global Channel Selector, Overview readiness). Verified via offline backend (`568`) and frontend (`92`) automated tests, PostgreSQL 17 CI migrations & `16` concurrency scenarios, Linux ARM64 CI, and read-only Neon development checks.
> - **Not Operational Yet (Future Milestones):** Real Google/YouTube Data API and Meta/Facebook Graph API OAuth flows, AI generation worker (`ai-worker`), TTS/FFmpeg rendering, autonomous scheduling/publishing execution, and platform analytics ingestion.

## 1. Common Security, Ownership & Error Conventions

All `/api/v1/channels/*` endpoints reuse the Milestone 02 authentication and security controls (`docs/api/authentication-api.md`):

- **Authentication:** Requires an active administrator session cookie (`__Host-vf_session`) with active MFA enrollment (`require_authenticated_admin`). Unauthenticated or expired requests return `401` (`unauthenticated` / `session_expired`).
- **CSRF & Origin Protection:** Every mutating endpoint (`POST`, `PATCH`, `PUT`, `DELETE`) requires valid `Origin` / `Referer` / `Sec-Fetch-Site` headers and a matching session-bound `X-CSRF-Token` (`verify_session_csrf`). Failures return `403` (`csrf_failed` / `origin_not_allowed`).
- **Strict Owner Isolation:** Every query and mutation scopes strictly by `channels.owner_id == current_user.id`. Any missing or non-owned `channel_id` (or mismatched nested `destination_id`) returns `404` (`channel_not_found` / `destination_not_found`) to prevent cross-channel existence enumeration.
- **Session Activity Policy (Implemented in `VF-029`):** Successful interactive channel mutations validate non-extending before CSRF/domain checks and atomically refresh idle session activity only on success while preserving the 24-hour absolute session expiry; background polling endpoints (`X-ViralFlow-Background-Poll: 1`) remain strictly non-extending.
- **Response Headers:** All authenticated channel responses return `Cache-Control: no-store`.
- **Optimistic Concurrency:** `PATCH` / `PUT` / lifecycle endpoints accept an integer `version` field and fail with `409` (`version_conflict`) if another tab modified the resource concurrently.
- **Error Envelope:** Matches the established FastAPI backend convention (`{"detail": {"code": "...", "message": "..."}}` for domain/auth errors and sanitized `{"detail": [...]}` without echoed raw inputs for Pydantic `422` validation errors, always paired with `Cache-Control: no-store`):
  ```json
  {
    "detail": {
      "code": "invalid_state_transition",
      "message": "Cannot pause channel while in 'draft' status."
    }
  }
  ```

---

## 2. Endpoint Summary

| Method | Path | Purpose | Planned Task |
| --- | --- | --- | --- |
| `GET` | `/api/v1/channels/metadata/niches` | List curated content niche catalog | Implemented (`VF-030`) |
| `POST` | `/api/v1/channels` | Create channel (`draft`) + safe default settings atomically | Implemented (`VF-029`) |
| `GET` | `/api/v1/channels` | List owner-scoped channels with filters & pagination | Implemented (`VF-029`) |
| `GET` | `/api/v1/channels/{channel_id}` | Get full channel detail + settings + destination summary | Implemented (`VF-029`) |
| `PATCH` | `/api/v1/channels/{channel_id}` | Update channel identity & branding metadata | Implemented (`VF-029`) |
| `POST` | `/api/v1/channels/{channel_id}/activate` | Transition `draft` → `active` | Implemented (`VF-029`) |
| `POST` | `/api/v1/channels/{channel_id}/pause` | Transition `active` → `paused` | Implemented (`VF-029`) |
| `POST` | `/api/v1/channels/{channel_id}/resume` | Transition `paused` → `active` | Implemented (`VF-029`) |
| `POST` | `/api/v1/channels/{channel_id}/archive` | Transition `draft`/`active`/`paused` → `archived` | Implemented (`VF-029`) |
| `POST` | `/api/v1/channels/{channel_id}/reactivate` | Transition `archived` → `paused` (safe non-publishing state) | Implemented (`VF-029`) |
| `GET` | `/api/v1/channels/{channel_id}/settings` | Retrieve channel content, audience, media, automation settings & execution readiness | Implemented (`VF-030`–`VF-031`) |
| `PATCH` | `/api/v1/channels/{channel_id}/settings` | Update content, audience, duration, media, automation & daily quota settings | Implemented (`VF-030`–`VF-031`) |
| `GET` | `/api/v1/channels/{channel_id}/schedule` | Retrieve weekly publishing slots, automation caps, DST-safe UTC preview & readiness | Implemented (`VF-031`) |
| `PUT` | `/api/v1/channels/{channel_id}/schedule` | Atomically replace weekly manual slots & schedule optimization settings | Implemented (`VF-031`) |
| `GET` | `/api/v1/channels/{channel_id}/destinations` | List channel publishing destinations (redacted metadata only) | Implemented (`VF-032`) |
| `GET` | `/api/v1/channels/{channel_id}/destinations/{destination_id}` | Retrieve redacted metadata for a single channel-scoped destination | Implemented (`VF-032`) |
| `POST` | `/api/v1/channels/{channel_id}/destinations` | Register a pre-OAuth publishing destination (`pending`) | Implemented (`VF-032`) |
| `PATCH` | `/api/v1/channels/{channel_id}/destinations/{destination_id}` | Update non-sensitive destination metadata, status (`disabled`/`pending`), or `platform_config` | Implemented (`VF-032`) |
| `POST` | `/api/v1/channels/{channel_id}/destinations/{destination_id}/disconnect` | Locally mark destination `disconnected` (preserving historical links; no provider call) | Implemented (`VF-032`) |

> **No `DELETE /api/v1/channels/{channel_id}` endpoint exists.** Channels are archived to preserve historical data and referential integrity.

---

## 3. Channel CRUD & Lifecycle Contracts (`VF-029`)

### `POST /api/v1/channels`
Creates a channel in `draft` status with safe non-publishing defaults (`automation_mode: "manual"`, `auto_generate: false`, `auto_publish: false`, `require_manual_review: true`, `daily_target: 2`, `daily_generation_limit: 3`).

- **Request Body:**
  ```json
  {
    "display_name": "TwistLoop",
    "slug": "twistloop",
    "description": "Fast-paced original comedy and trending vertical shorts.",
    "categories": ["comedy_memes", "trending_topics"],
    "language": "en",
    "target_regions": ["US", "GB"],
    "timezone": "America/New_York",
    "branding_config": {
      "tagline": "Quick twists in under a minute.",
      "accent_color": "#7443EE",
      "watermark_text": "@twistloop"
    }
  }
  ```
- **Response (`201 Created`):** Returns `ChannelDetail` (`id`, `slug`, `display_name`, `description`, `status: "draft"`, `branding_config`, `version: 1`, `paused_at: null`, `archived_at: null`, `created_at`, `updated_at`, `settings`, `destinations: []`).
- **Errors:** `409 slug_already_exists`, `422 validation_error` (invalid slug, empty/unknown niches, invalid IANA timezone or ISO region code).

### `GET /api/v1/channels`
- **Query Params:**
  - `status`: optional comma-separated subset of `draft,active,paused,archived` (default excludes `archived` only if `include_archived=false`; explicit `include_archived` defaults to `false`).
  - `niche`: optional niche slug filter (e.g., `comedy_memes`).
  - `search`: optional case-insensitive substring match on `display_name` or `slug` (max 80 chars).
  - `limit`: `1–50` (default `20`), `offset`: `>= 0` (default `0`).
- **Response (`200 OK`):**
  ```json
  {
    "items": [
      {
        "id": "uuid",
        "slug": "twistloop",
        "display_name": "TwistLoop",
        "description": "Fast-paced original comedy and trending vertical shorts.",
        "status": "draft",
        "version": 1,
        "categories": ["comedy_memes", "trending_topics"],
        "language": "en",
        "target_regions": ["US", "GB"],
        "timezone": "America/New_York",
        "daily_target": 2,
        "automation_mode": "manual",
        "auto_publish": false,
        "destination_summary": {
          "total": 2,
          "active": 0,
          "pending": 2,
          "platforms": ["youtube", "facebook"]
        },
        "updated_at": "2026-12-21T10:00:00Z"
      }
    ],
    "pagination": { "total": 1, "limit": 20, "offset": 0 },
    "counts_by_status": { "draft": 1, "active": 0, "paused": 0, "archived": 0 }
  }
  ```

### `PATCH /api/v1/channels/{channel_id}`
Updates `display_name`, `description`, or `branding_config` (all optional; `version` required). `display_name` remains editable across non-archived states. `slug` is editable **only** while `status == "draft"` and `activated_at IS NULL`; once activated (including `paused` and `archived`), `slug` is permanently immutable (`409 slug_immutable_after_activation`). Archived channels must be reactivated before editing (`409 channel_archived`).

### Lifecycle Endpoints (`activate`, `pause`, `resume`, `archive`, `reactivate`)
- **Request Body:** `{ "version": 1, "reason": "Optional concise operator note (max 200 chars)" }`
- **Response (`200 OK`):** Updated `ChannelDetail` with incremented `version` and updated `status`, `paused_at`, `archived_at`.
- **Errors:** `404 channel_not_found`, `409 invalid_state_transition`, `409 version_conflict`, `422 validation_error` (e.g., `activate` when settings fail completeness checks).

---

## 4. Content, Audience & Automation Settings (`VF-030` & `VF-031`)

### `GET /api/v1/channels/{channel_id}/settings` & `PATCH /api/v1/channels/{channel_id}/settings`
Supports partial updates with required `version`.

```json
{
  "version": 1,
  "language": "en",
  "target_regions": ["US", "CA"],
  "timezone": "America/New_York",
  "categories": ["comedy_memes", "mystery_horror", "deep_sea_mysteries"],
  "custom_niches": [
    {
      "slug": "deep_sea_mysteries",
      "label": "Deep Sea Mysteries",
      "description": "Unexplained oceanic phenomena and verified marine science facts."
    }
  ],
  "daily_target": 2,
  "daily_generation_limit": 3,
  "retention_hours": 24,
  "min_duration_seconds": 20,
  "target_duration_seconds": 35,
  "max_duration_seconds": 55,
  "automation_mode": "semi_auto",
  "auto_generate": true,
  "auto_publish": false,
  "require_manual_review": true,
  "schedule_optimization_enabled": false,
  "content_preferences": {
    "schema_version": 1,
    "style": "fast_paced",
    "tone": "humorous",
    "excluded_topics": ["politics", "medical_claims"],
    "hook_style": "curiosity_question",
    "cta_template": "Follow for the next twist.",
    "require_originality_check": true,
    "ai_disclosure_required": true
  },
  "media_preferences": {
    "schema_version": 1,
    "aspect_ratio": "9:16",
    "tts_voice_profile": "energetic_neutral",
    "tts_speaking_rate": 1.05,
    "music_mood": "upbeat",
    "music_volume_db": -18,
    "subtitles_enabled": true,
    "subtitle_style": "bold_centered",
    "visual_style": "kinetic_typography"
  }
}
```

**Key Validation Rules (`VF-030` & `VF-031`):**
- `15 <= min_duration_seconds <= target_duration_seconds <= max_duration_seconds <= 60` (centralized `DEFAULT_SHORTS_DURATION_POLICY` bounded within DB `5–600s` limits).
- `1 <= daily_target <= 10` and `daily_target <= daily_generation_limit <= 15` (evaluated on channel-local days; never multiplied by platform destination count).
- Automation mode safety matrix:
  - `manual`: forbids `auto_generate=true` and `auto_publish=true`.
  - `semi_auto`: forbids `auto_publish=true` and requires `require_manual_review=true`.
  - `full_auto`: forbids `auto_publish=true` if `auto_generate=false` or `require_manual_review=true`.
- Responses include `execution_readiness` separating saved preferences from live execution readiness (`worker_pipeline_operational=false`, `can_auto_generate_now=false`, `can_auto_publish_now=false` until worker & OAuth milestones arrive).
- Unknown top-level and nested keys rejected (`extra="forbid"`). Archived channels return `409 channel_archived`; stale `version` values return `409 version_conflict` across both `/settings` and `/schedule`.

### `GET /api/v1/channels/{channel_id}/schedule` & `PUT /api/v1/channels/{channel_id}/schedule`
- **`PUT` Request Body (atomic slot replacement under `channels -> channel_settings -> channel_schedule_slots` row locks; shares `channel_settings.version`):**
  ```json
  {
    "version": 2,
    "schedule_optimization_enabled": false,
    "slots": [
      { "day_of_week": 0, "slot_time_local": "12:00", "enabled": true },
      { "day_of_week": 0, "slot_time_local": "18:30", "enabled": true },
      { "day_of_week": 2, "slot_time_local": "12:00", "enabled": true }
    ]
  }
  ```
- **Response (`200 OK`):** Returns deterministically ordered `slots` (client-supplied slots always stamped `source: "manual"`; client `source` input rejected `422`), `timezone`, `daily_target`, `daily_generation_limit`, `quota_timezone_boundary: "channel_local_day"`, `schedule_optimization_enabled`, `version`, `next_scheduled_utc` (next up to 7 UTC instants), `next_scheduled_previews` (including `dst_adjustment`: `none` | `spring_forward_shifted` | `fall_back_first_occurrence`), and `execution_readiness`. Legacy `channel_settings.time_windows` is never modified.
- **Validation:** `day_of_week` in `0..6` (`0=Monday..6=Sunday`), `slot_time_local` strict `HH:MM` (`00:00–23:59`), max `10` slots per day and `70` total slots per channel (empty `[]` allowed), duplicate `(day_of_week, slot_time_local)` pairs rejected with `422 duplicate_schedule_slot`.

---

## 5. Publishing Destinations Foundation (`VF-032`)

> **Security Boundary:** `credential_ref` is **never** accepted in requests or returned in responses. Milestone 04 endpoints create destinations strictly in `pending` status (no OAuth token exchange).

### `POST /api/v1/channels/{channel_id}/destinations`
- **Request Body:**
  ```json
  {
    "platform": "youtube",
    "display_name": "TwistLoop YouTube Shorts",
    "external_handle": "@twistloop",
    "platform_config": {
      "schema_version": 1,
      "auto_publish": false,
      "default_privacy": "private",
      "daily_publish_limit": 2
    }
  }
  ```
- **Response (`201 Created`):**
  ```json
  {
    "id": "uuid",
    "channel_id": "uuid",
    "platform": "youtube",
    "display_name": "TwistLoop YouTube Shorts",
    "external_handle": "@twistloop",
    "external_account_id": null,
    "status": "pending",
    "oauth_connected": false,
    "token_expires_at": null,
    "last_verified_at": null,
    "last_error_code": null,
    "platform_config": {
      "schema_version": 1,
      "auto_publish": false,
      "default_privacy": "private",
      "daily_publish_limit": 2
    },
    "version": 1,
    "created_at": "2026-12-21T10:05:00Z",
    "updated_at": "2026-12-21T10:05:00Z"
  }
  ```
- **Validation & Invariants:**
  - `platform` must be in the extensible backend registry (`youtube` — YouTube Shorts, `facebook` — Facebook Reels).
  - Platform-specific allowlisted `platform_config` (`extra="forbid"`):
    - YouTube Shorts: `auto_publish`, `default_privacy` (`private`|`unlisted`|`public`), `daily_publish_limit` (`1–10`), `made_for_kids`, `notify_subscribers`, `allow_comments`, `default_category_id`.
    - Facebook Reels: `auto_publish`, `default_privacy` (`private`|`public`), `daily_publish_limit` (`1–10`), `allow_comments`, `allow_remix`, `crosspost_to_feed`.
  - Attempting to set `status: "active"` via HTTP API is rejected (`422 oauth_connection_required`).
  - Only one non-disconnected/non-revoked destination per `(channel_id, platform)` is permitted at a time (`409 destination_platform_exists`), serialized under the parent `channels` row lock.
  - `POST .../disconnect` marks `status = "disconnected"` locally (`provider_disconnect_performed: false`, `disconnect_scope: "local_configuration_only"`), sets `platform_config.auto_publish = false`, clears `token_expires_at`, preserves `external_account_id`/`last_verified_at`/historical rows, and writes a sanitized `channel.destination_disconnected` audit log without claiming provider-side revocation.

### `PATCH /api/v1/channels/{channel_id}/destinations/{destination_id}` & `POST .../disconnect`
- `PATCH` updates `display_name`, `external_handle`, `platform_config` (`auto_publish`, `default_privacy`, `daily_publish_limit`), or toggles `disabled` state (requires `version`).
- `POST .../disconnect` transitions a destination to `disconnected`, sets `platform_config.auto_publish = false`, clears `token_expires_at`, and writes an `audit_logs` entry without deleting historical publication references.

---

## 6. Sanitized Audit Event Catalog

| Action | Entity Type | Key `details` Fields (Sanitized Only) |
| --- | --- | --- |
| `channel.created` | `channel` | `slug`, `status`, `categories` |
| `channel.updated` | `channel` | `changed_fields` |
| `channel.activated` / `paused` / `resumed` / `archived` / `reactivated` | `channel` | `from_status`, `to_status`, `reason` |
| `channel.settings_updated` | `channel_settings` | `changed_fields`, `automation_mode`, `auto_publish` |
| `channel.schedule_updated` | `channel_schedule` | `slot_count`, `schedule_optimization_enabled` |
| `channel.destination_added` / `updated` / `disconnected` | `social_account` | `platform`, `status`, `changed_fields` |

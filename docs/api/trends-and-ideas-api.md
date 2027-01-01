# Trends, Content Ideas & Provider Quotas REST API Contract (`/api/v1/trends`, `/api/v1/ideas`, `/api/v1/quotas`)

> **Status:** **Proposed REST API Contract — Planned for Milestone 06 (`VF-054` / Issue `#61`, UI integration in `VF-055` / Issue `#62`).** None of these endpoints are implemented yet.
> - **Companion Documents:** [ADR-0005](../decisions/0005-trend-discovery-ideation-and-quota-architecture.md) · [Trend Discovery & Content Ideation Architecture](../architecture/trend-discovery-and-ideation-design.md) · [Authentication API Contract](authentication-api.md) · [Channels API Contract](channels-api.md) · [Jobs API Contract](jobs-api.md)

---

## 1. Common Security, Ownership, Concurrency & Error Conventions

All endpoints below follow ViralFlow's existing `/api/v1/*` security, error, and session contracts:

- **Authentication:** Requires an active MFA-verified administrator session cookie (`__Host-vf_session` in HTTPS/production; `vf_session` only in local HTTP dev). Missing, invalid, or expired sessions return `401` (`unauthenticated` or `session_expired`).
- **CSRF & Origin Protection:** Every mutating endpoint (`POST`, `PATCH`) enforces strict `Origin`/`Referer`/`Sec-Fetch-Site` checks plus a matching session-bound `X-CSRF-Token` header (`403 csrf_failed` or `origin_not_allowed`).
- **Owner & Channel Isolation:** Every channel-scoped read and mutation enforces `channels.owner_id == current_user.id`. Missing or foreign `channel_id`, `idea_id`, or private `trend_id` values always return `404` (`channel_not_found`, `idea_not_found`, `trend_not_found`) to prevent cross-owner enumeration. Private manual topics (`visibility_scope = 'private_channel'`) are strictly invisible outside their owning `(owner_id, channel_id)`.
- **Cache Control & Redaction:** Every response (success and error) returns `Cache-Control: no-store` and `Pragma: no-cache`. API responses **never** expose provider API keys, `jobs.lease_token`, database URLs, raw upstream headers, or Python tracebacks.
- **Session Activity & Background Polling:** Automatic UI polls (e.g., watching an active discovery/ideation job) MUST send `X-ViralFlow-Background-Poll: 1` so they never extend session idle expiry.
- **Long-Running Operations:** Trend discovery (`POST /api/v1/trends/discover`), idea generation (`POST /api/v1/ideas/generate`), and regeneration (`POST /api/v1/ideas/{idea_id}/regenerate`) never run external HTTP or LLM calls inside FastAPI request handlers; they enqueue PostgreSQL background jobs and return `202 Accepted` with a job reference (`job_id`, `status`, `job_type`, `idempotency_key`).
- **Standard Error Envelopes:**
  - Domain / Auth / Policy Errors (`400`, `401`, `403`, `404`, `409`, `429`, `503`):
    ```json
    {
      "detail": {
        "code": "version_conflict",
        "message": "The requested resource was modified by another operation. Refresh and retry."
      }
    }
    ```
  - Sanitized Pydantic Validation Errors (`422 Unprocessable Entity` — never echoes raw input values):
    ```json
    {
      "detail": [
        {
          "loc": ["body", "expected_version"],
          "msg": "Input should be greater than or equal to 1",
          "type": "greater_than_equal"
        }
      ]
    }
    ```
- **HTTP Status Code Matrix:**
  - `400 Bad Request`: malformed UUID/filter/business precondition (e.g., `invalid_filter_range`, `source_policy_prohibited`).
  - `401 Unauthorized`: `unauthenticated`, `session_expired`.
  - `403 Forbidden`: `csrf_failed`, `origin_not_allowed`, `mfa_required`, `policy_blocked`.
  - `404 Not Found`: `channel_not_found`, `trend_not_found`, `source_not_found`, `idea_not_found`.
  - `409 Conflict`: `version_conflict`, `job_idempotency_conflict`, `duplicate_manual_topic`, `invalid_editorial_transition`, `safety_gate_blocked`, `channel_archived`.
  - `422 Unprocessable Entity`: sanitized schema/input validation failure.
  - `429 Too Many Requests`: API rate limit or provider free-tier cooldown (`Retry-After` header included).
  - `503 Service Unavailable`: database or quota storage unavailable (fail closed).

---

## 2. Endpoint Inventory

| # | Method | Path | Purpose | Auth / CSRF | Success |
| --- | --- | --- | --- | --- | :---: |
| 1 | `GET` | `/api/v1/trends` | List & rank eligible general trends (`derived_scoring_permitted=true`) + own private manual topics | MFA Session | `200` |
| 2 | `GET` | `/api/v1/trends/youtube` | Isolated YouTube `mostPopular` discovery view (no AI trigger, no derived velocity) | MFA Session | `200` |
| 3 | `GET` | `/api/v1/trends/{trend_id}` | Inspect single trend, permitted observations, score breakdown, and attribution | MFA Session | `200` |
| 4 | `GET` | `/api/v1/trends/sources` | List configured `trend_sources` with policy flags and health state | MFA Session | `200` |
| 5 | `GET` | `/api/v1/trends/sources/suggestions` | List curated suggested RSS/Atom catalog (all disabled by default until opted in) | MFA Session | `200` |
| 6 | `POST` | `/api/v1/trends/sources` | Register or activate a verified RSS/source entry explicitly (disabled unless approved) | MFA + CSRF + Origin | `201` |
| 7 | `PATCH` | `/api/v1/trends/sources/{source_id}` | Enable, disable, or update permitted config on a trend source (optimistic `version`) | MFA + CSRF + Origin | `200` |
| 8 | `POST` | `/api/v1/trends/discover` | Enqueue idempotent `discover_trends` background job for enabled sources | MFA + CSRF + Origin | `202` |
| 9 | `POST` | `/api/v1/trends/manual` | Submit channel-scoped private manual topic (syntactic URL validation only; never fetched) | MFA + CSRF + Origin | `201` |
| 10 | `GET` | `/api/v1/ideas` | List owner/channel-scoped content ideas with editorial/safety/niche filters | MFA Session | `200` |
| 11 | `GET` | `/api/v1/ideas/{idea_id}` | Inspect full content idea, originality report, quality breakdown, and lineage | MFA Session | `200` |
| 12 | `GET` | `/api/v1/ideas/{idea_id}/evidence` | Inspect resolved supporting evidence snapshots and claim-level verification status | MFA Session | `200` |
| 13 | `POST` | `/api/v1/ideas/generate` | Compute dynamic volume and enqueue idempotent `generate_content_ideas` job (or `200` no-op if inventory full) | MFA + CSRF + Origin | `202` / `200` |
| 14 | `POST` | `/api/v1/ideas/{idea_id}/approve` | Transition eligible `proposed`/`review_required` idea (`safety_status='passed'`) to `ready` | MFA + CSRF + Origin | `200` |
| 15 | `POST` | `/api/v1/ideas/{idea_id}/reject` | Reject an idea with optional sanitized reason (optimistic `version`) | MFA + CSRF + Origin | `200` |
| 16 | `POST` | `/api/v1/ideas/{idea_id}/archive` | Archive an idea non-destructively (optimistic `version`) | MFA + CSRF + Origin | `200` |
| 17 | `POST` | `/api/v1/ideas/{idea_id}/regenerate` | Enqueue linked regeneration job (`retried_from_idea_id`) without mutating historical idea | MFA + CSRF + Origin | `202` |
| 18 | `GET` | `/api/v1/quotas/summary` | Inspect locally estimated free-tier usage vs. configured limits and reset windows | MFA Session | `200` |
| 19 | `GET` | `/api/v1/quotas/providers` | Inspect configured AI & discovery provider eligibility, disabled reasons, and cooldown state | MFA Session | `200` |

---

## 3. Trends & Sources Endpoints

### 3.1 `GET /api/v1/trends`
Lists active, non-expired general trends (`source_type <> 'youtube_most_popular'` AND `derived_scoring_permitted = true`) plus the authenticated owner's `private_channel` manual topics (when `channel_id` is specified or owned).

- **Query Parameters:**
  - `channel_id` (optional `UUID`): applies channel-specific matching (`channel_relevance_score`, niche/language/region filters, `excluded_topics` hard filter) and includes that channel's private manual topics.
  - `source_type` (optional comma-separated subset of `google_trends_rss,curated_rss,wikimedia_pageviews,wikimedia_featured,manual_topic`; passing `youtube_most_popular` returns `400 youtube_requires_isolated_endpoint`).
  - `country` (optional ISO 3166-1 alpha-2), `language` (optional ISO 639-1), `since_hours` (`1..168`, default `48`), `include_expired` (`boolean`, default `false`).
  - `sort`: `score_desc` (default when `channel_id` provided), `freshness_desc` (default without `channel_id`), `last_seen_desc`.
  - `limit` (`1..50`, default `20`), `offset` (`>= 0`, default `0`).
- **Response (`200 OK`):**
  ```json
  {
    "items": [
      {
        "id": "a1b2c3d4-0001-4000-8000-000000000001",
        "source_id": "3c4b5a60-0001-4000-8000-000000000010",
        "source_type": "wikimedia_pageviews",
        "visibility_scope": "public_shared",
        "title": "Deep-sea hydrothermal ecosystems",
        "summary_excerpt": "Notable surge in readership around deep-ocean vent discoveries.",
        "canonical_url": "https://en.wikipedia.org/wiki/Hydrothermal_vent",
        "publisher_name": "Wikipedia (en)",
        "country_code": null,
        "language": "en",
        "status": "active",
        "ai_processing_permitted": true,
        "derived_scoring_permitted": true,
        "attribution_notice": "Statistics: CC0 1.0; Summary: CC BY-SA 4.0 (Wikimedia)",
        "ranking": {
          "trend_rank_score": 84.1,
          "channel_relevance_score": 94.0,
          "popularity_score": 80.0,
          "velocity_score": 75.0,
          "freshness_score": 85.7,
          "evidence_confidence": "high"
        },
        "first_seen_at": "2027-01-01T02:00:00Z",
        "last_seen_at": "2027-01-01T06:00:00Z",
        "expires_at": "2027-01-04T06:00:00Z",
        "version": 2
      }
    ],
    "pagination": {
      "total": 1,
      "limit": 20,
      "offset": 0
    }
  }
  ```
- **Errors:** `400`, `401`, `404` (`channel_not_found`), `422`, `503`. **Audit Event:** None.

---

### 3.2 `GET /api/v1/trends/youtube`
Strictly isolated compliance-fenced discovery view for YouTube Data API v3 `videos.list(chart='mostPopular')`. Returns only active, non-expired (`<= 30 days`) YouTube metadata with mandatory YouTube attribution and canonical `https://www.youtube.com/watch?v=...` links. Never returns derived velocity scores or AI ideation eligibility.

- **Query Parameters:** `region_code` (optional ISO 3166-1 alpha-2), `limit` (`1..50`, default `20`), `offset` (`>= 0`, default `0`).
- **Response (`200 OK`):**
  ```json
  {
    "compliance_notice": "YouTube API metadata is displayed for manual inspiration only (max 30-day retention). Excluded from derived ranking and AI ideation.",
    "items": [
      {
        "id": "b2c3d4e5-0001-4000-8000-000000000002",
        "external_video_id": "dQw4w9WgXcQ",
        "title": "Example Popular Short Video Title",
        "channel_title": "Example Creator",
        "watch_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "region_code": "US",
        "provider_refreshed_at": "2027-01-01T05:00:00Z",
        "expires_at": "2027-01-31T05:00:00Z",
        "ai_processing_permitted": false,
        "derived_scoring_permitted": false
      }
    ],
    "pagination": {
      "total": 1,
      "limit": 20,
      "offset": 0
    }
  }
  ```
- **Errors:** `401`, `422`, `503`. **Audit Event:** None.

---

### 3.3 `GET /api/v1/trends/{trend_id}`
Inspects a single trend (enforcing owner isolation on `private_channel` manual topics), including attribution metadata and up to 30 permitted `observations[]` (always `[]` for YouTube trends).

- **Errors:** `401`, `404` (`trend_not_found`), `422`, `503`. **Audit Event:** None.

---

### 3.4 `GET /api/v1/trends/sources` & `GET /api/v1/trends/sources/suggestions`
- `GET /api/v1/trends/sources`: Lists all configured `trend_sources` with their 5 independent policy flags (`collection_permitted`, `storage_permitted`, `derived_scoring_permitted`, `ai_processing_permitted`, `commercial_reuse_permitted`), `approval_status`, `is_enabled`, `fetch_interval_seconds`, `retention_max_days`, `last_fetched_at`, `consecutive_failures`, and `version`.
- `GET /api/v1/trends/sources/suggestions`: Lists the curated suggested RSS/Atom feed catalog (all entries explicitly tagged `enabled_by_default: false`, publisher terms URL, license/attribution summary, and verification checklist).
- **Errors:** `401`, `503`. **Audit Event:** None.

---

### 3.5 `POST /api/v1/trends/sources` & `PATCH /api/v1/trends/sources/{source_id}`
- `POST /api/v1/trends/sources`: Registers an opt-in suggested feed or custom approved HTTPS RSS/Atom feed. Requires explicit `terms_verified: true` acknowledgment to set `approval_status = 'approved'` and `is_enabled = true`. Validates HTTPS scheme and rejects private/loopback/metadata hosts immediately (`400 ssrf_blocked`). Returns `201 Created`.
- `PATCH /api/v1/trends/sources/{source_id}`: Updates `is_enabled`, `fetch_interval_seconds`, `retention_max_days`, or permitted policy flags with mandatory `expected_version` (`409 version_conflict` on mismatch). Attempts to enable `derived_scoring_permitted` or `ai_processing_permitted` or `retention_max_days > 30` on `youtube_most_popular` fail closed with `400 source_policy_prohibited`. Revoking `approval_status` or disabling `ai_processing_permitted` / `derived_scoring_permitted` **immediately blocks** further AI processing or derived scoring of all historical `trends` rows belonging to that source (because all reads and worker queries join live `trend_sources` policy flags).
- **Audit Events:** `trend_source.created`, `trend_source.updated` (sanitized; zero credentials).

---

### 3.6 `POST /api/v1/trends/discover`
Enqueues an idempotent `discover_trends` background job targeting enabled, approved sources.

- **Request Body:**
  ```json
  {
    "idempotency_key": "discover-20270101-morning",
    "channel_id": "2a9d4e7f-1111-4222-8333-abcdef123456",
    "source_ids": ["3c4b5a60-0001-4000-8000-000000000010"],
    "region_codes": ["US"]
  }
  ```
- **Response (`202 Accepted`):**
  ```json
  {
    "job": {
      "id": "6f3e8c1a-4b2d-4c9e-8a1f-1234567890ab",
      "job_type": "discover_trends",
      "status": "queued",
      "idempotency_key": "discover-20270101-morning",
      "created_at": "2027-01-01T06:15:00Z"
    },
    "idempotent_replay": false
  }
  ```
- **Idempotency & Errors:** Matching `(channel_id, idempotency_key)` + identical `request_fingerprint` returns `202` with `idempotent_replay: true`; conflicting fingerprint returns `409 job_idempotency_conflict`. Also returns `400` (`no_enabled_sources`), `401`, `403`, `404` (`channel_not_found`/`source_not_found`), `409` (`channel_archived`), `422`, `429`, `503`.
- **Audit Event:** `trends.discovery_enqueued`.

---

### 3.7 `POST /api/v1/trends/manual`
Creates a channel-scoped private manual topic (`visibility_scope = 'private_channel'`, DB-constrained by composite `trends(owner_id, channel_id) -> channels(owner_id, id)`). Optional `evidence_urls` (`0..5` entries, each `<= 2,048` chars, `https://` only with private/loopback/metadata hosts rejected) are persisted in **`trends.manual_evidence_refs`** (`<= 12 KiB` compact JSON / `18 KiB` DB text CHECK) with `verification_status: "unverified_manual_link"`, **never** trigger automatic outbound server HTTP fetches, and are **never** automatically promoted to `verified`. When referenced during ideation, they propagate into `content_ideas.evidence_refs` as immutable `unverified_manual_link` snapshots requiring administrator review for `factual` claims.

- **Request Body:**
  ```json
  {
    "channel_id": "2a9d4e7f-1111-4222-8333-abcdef123456",
    "title": "Why bioluminescent algae glow when disturbed",
    "notes": "Focus on the luciferin-luciferase reaction in plain language.",
    "language": "en",
    "country_code": "US",
    "evidence_urls": [
      "https://oceanservice.noaa.gov/facts/biolum.html"
    ],
    "expires_in_days": 14
  }
  ```
- **Response (`201 Created`):**
  ```json
  {
    "id": "d4e5f6a7-0001-4000-8000-000000000004",
    "source_type": "manual_topic",
    "visibility_scope": "private_channel",
    "channel_id": "2a9d4e7f-1111-4222-8333-abcdef123456",
    "title": "Why bioluminescent algae glow when disturbed",
    "language": "en",
    "country_code": "US",
    "manual_evidence_refs": [
      {
        "url": "https://oceanservice.noaa.gov/facts/biolum.html",
        "label": null,
        "verification_status": "unverified_manual_link",
        "submitted_at": "2027-01-01T06:16:00Z"
      }
    ],
    "expires_at": "2027-01-15T06:16:00Z",
    "version": 1
  }
  ```
- **Errors:** `400` (`invalid_url_scheme`, `ssrf_blocked`), `401`, `403`, `404` (`channel_not_found`), `409` (`duplicate_manual_topic`, `channel_archived`), `422`, `503`.
- **Audit Event:** `trends.manual_submitted`.

---

## 4. Content Ideas & Editorial Review Endpoints

### 4.1 `GET /api/v1/ideas`
Lists owner-scoped content ideas with filtering and pagination.

- **Query Parameters:** `channel_id` (optional `UUID`), `editorial_status` (comma-separated subset of `proposed,review_required,ready,rejected,archived`), `safety_status` (`passed,review_required,rejected`), `content_classification` (`factual,satire,fiction,opinion`), `niche_slug`, `search` (`<= 100` chars), `sort` (`created_at_desc` default, `quality_desc`, `updated_at_desc`), `limit` (`1..50`, default `20`), `offset` (`>= 0`, default `0`).
- **Response (`200 OK`):**
  ```json
  {
    "items": [
      {
        "id": "c3d4e5f6-0001-4000-8000-000000000003",
        "channel_id": "2a9d4e7f-1111-4222-8333-abcdef123456",
        "primary_trend_id": "a1b2c3d4-0001-4000-8000-000000000001",
        "retried_from_idea_id": null,
        "niche_slug": "mystery_horror",
        "title": "The Living Chimneys Two Miles Beneath the Ocean",
        "hook": "Pitch black, boiling hot, and somehow packed with life that never sees the sun.",
        "creative_angle": "Contrast familiar sunlight food chains with chemosynthesis in 35 seconds.",
        "suggested_format": "explainer",
        "target_language": "en",
        "content_classification": "factual",
        "safety_status": "passed",
        "editorial_status": "proposed",
        "risk_flags": [],
        "quality_assessment": {
          "trend_rank_score": 84.1,
          "channel_relevance_score": 94.0,
          "content_quality_score": 88.5,
          "estimated_engagement_heuristic": "high",
          "is_heuristic": true,
          "evidence_confidence": "high"
        },
        "provider_name": "gemini",
        "model_id": "configured-free-flash-model",
        "version": 1,
        "created_at": "2027-01-01T06:20:00Z",
        "updated_at": "2027-01-01T06:20:00Z"
      }
    ],
    "pagination": {
      "total": 1,
      "limit": 20,
      "offset": 0
    },
    "counts_by_editorial_status": {
      "proposed": 1,
      "review_required": 0,
      "ready": 2,
      "rejected": 0,
      "archived": 0
    }
  }
  ```
- **Errors:** `401`, `404` (`channel_not_found`), `422`, `503`. **Audit Event:** None.

---

### 4.2 `GET /api/v1/ideas/{idea_id}` & `GET /api/v1/ideas/{idea_id}/evidence`
- `GET /api/v1/ideas/{idea_id}`: Returns full `ContentIdeaDetail` including `concept_summary`, `target_audience`, `originality_report`, `evidence_refs`, `factual_claims`, `source_job_id`, `retried_from_idea_id`, `reviewed_at`, `review_note`, and `version`.
- `GET /api/v1/ideas/{idea_id}/evidence`: Returns structured `evidence_refs[]`, `factual_claims[]` with per-claim support status (`supported`, `unverified`, `not_applicable`), and `originality_report` (max channel similarity, max cross-channel similarity, max source-excerpt overlap).
- **Errors:** `401`, `404` (`idea_not_found`), `422`, `503`. **Audit Event:** None.

---

### 4.3 `POST /api/v1/ideas/generate`
Evaluates dynamic generation volume under a channel lock and enqueues an idempotent `generate_content_ideas` background job if candidate slots are needed.

- **Request Body:**
  ```json
  {
    "channel_id": "2a9d4e7f-1111-4222-8333-abcdef123456",
    "idempotency_key": "gen-ideas-20270101-001",
    "preferred_trend_ids": ["a1b2c3d4-0001-4000-8000-000000000001"],
    "requested_count": 3
  }
  ```
- **Response (`202 Accepted` when enqueued):**
  ```json
  {
    "enqueued": true,
    "computed_target_count": 2,
    "reason": "inventory_deficit",
    "job": {
      "id": "7a8b9c0d-1111-4222-8333-1234567890ab",
      "job_type": "generate_content_ideas",
      "status": "queued",
      "idempotency_key": "gen-ideas-20270101-001",
      "created_at": "2027-01-01T06:18:00Z"
    },
    "idempotent_replay": false
  }
  ```
- **Response (`200 OK` no-op when inventory is already full):** Returns `{"enqueued": false, "computed_target_count": 0, "reason": "inventory_full", "job": null}` — avoiding unnecessary AI requests.
- **Errors:** `400` (`youtube_trend_not_ai_eligible`), `401`, `403`, `404` (`channel_not_found`/`trend_not_found`), `409` (`channel_archived`, `job_idempotency_conflict`, `active_generation_in_progress`), `422`, `429` (`free_quota_exhausted` with `Retry-After`), `503`.
- **Audit Event:** `ideas.generation_enqueued` (when enqueued).

---

### 4.4 Editorial Mutations: `/approve`, `/reject`, `/archive`, `/regenerate`
All four endpoints require MFA session + CSRF + Origin + `expected_version` (`integer >= 1`).

- **`POST /api/v1/ideas/{idea_id}/approve`:**
  - Request: `{"expected_version": 1, "review_note": "Verified NOAA evidence link."}`
  - Preconditions: `editorial_status IN ('proposed','review_required')` AND `safety_status == 'passed'` (attempts to approve `safety_status != 'passed'` fail closed with `409 safety_gate_blocked`). Increments `version`, sets `editorial_status = 'ready'`, `reviewed_by`, `reviewed_at`.
  - **Audit Event:** `ideas.approved`.
- **`POST /api/v1/ideas/{idea_id}/reject`:**
  - Request: `{"expected_version": 1, "review_note": "Too similar to last week's topic."}`
  - Permitted from `proposed`, `review_required`, or `ready`. Sets `editorial_status = 'rejected'`.
  - **Audit Event:** `ideas.rejected`.
- **`POST /api/v1/ideas/{idea_id}/archive`:**
  - Request: `{"expected_version": 1, "review_note": "Seasonal topic passed."}`
  - Permitted from `proposed`, `review_required`, `ready`, or `rejected`. Sets `editorial_status = 'archived'`.
  - **Audit Event:** `ideas.archived`.
- **`POST /api/v1/ideas/{idea_id}/regenerate`:**
  - Request: `{"expected_version": 2, "idempotency_key": "regen-c3d4e5f6-001", "guidance_note": "Try a sharper mystery hook."}`
  - Enqueues a new `generate_content_ideas` job (`202 Accepted`) carrying `retried_from_idea_id = idea.id` without mutating the original idea row.
  - **Audit Event:** `ideas.regeneration_enqueued`.
- **Errors (All 4):** `401`, `403`, `404` (`idea_not_found`), `409` (`version_conflict`, `invalid_editorial_transition`, `safety_gate_blocked`, `channel_archived`, `job_idempotency_conflict`), `422`, `429`, `503`.

---

## 5. Provider Quotas & Availability Endpoints

### 5.1 `GET /api/v1/quotas/summary`
Returns locally tracked free-tier usage against configured ceilings across provider-global (`model_id: ""`), model-specific, and per-channel scopes. Rolling windows (`rpm`, `tpm`, `itpm`, `otpm`) aggregate active pre-dispatch `reserved` rows by `created_at` plus dispatched rows (`dispatching`, `confirmed`, `unknown`) by `dispatched_at`, excluding `released` and `expired` rows. Explicitly labels all remaining counts as **local estimates** (`tracking_basis: "local_estimate"`).

- **Query Parameters:** `provider` (optional slug), `channel_id` (optional `UUID`, owner-scoped).
- **Response (`200 OK`):**
  ```json
  {
    "tracking_basis": "local_estimate",
    "disclaimer": "Usage values reflect locally tracked reservations and confirmations in ViralFlow and cannot detect out-of-band usage of the same external project key.",
    "observed_at": "2027-01-01T06:25:00Z",
    "buckets": [
      {
        "provider": "gemini",
        "model_id": "configured-free-flash-model",
        "quota_scope": "gemini_default_project",
        "metric": "rpd",
        "window_kind": "calendar_day_tz",
        "reset_timezone": "America/Los_Angeles",
        "bucket_start": "2027-01-01T08:00:00Z",
        "bucket_end": "2027-01-02T08:00:00Z",
        "configured_limit": 250,
        "safety_margin": 25,
        "effective_limit": 225,
        "units_confirmed": 14,
        "units_reserved": 0,
        "units_dispatching": 0,
        "units_unknown": 1,
        "estimated_remaining": 210,
        "is_exhausted": false
      }
    ]
  }
  ```
- **Errors:** `401`, `404` (`channel_not_found`), `422`, `503`. **Audit Event:** None.

---

### 5.2 `GET /api/v1/quotas/providers`
Returns configured AI and discovery provider operational status, free-tier eligibility, plain-language disabled explanations, and active cooldowns (zero secrets or key prefixes exposed).

- **Response (`200 OK`):**
  ```json
  {
    "observed_at": "2027-01-01T06:25:00Z",
    "ai_providers": [
      {
        "provider": "gemini",
        "role": "primary",
        "is_enabled": true,
        "free_tier_only": true,
        "configured_model_id": "configured-free-flash-model",
        "status": "available",
        "disabled_reason": null,
        "cooldown_until": null
      },
      {
        "provider": "groq",
        "role": "fallback",
        "is_enabled": false,
        "free_tier_only": true,
        "configured_model_id": null,
        "status": "disabled",
        "disabled_reason": "Optional fallback disabled by default until explicitly configured by the administrator.",
        "cooldown_until": null
      }
    ],
    "discovery_providers": [
      {
        "source_type": "google_trends_rss",
        "enabled_source_count": 1,
        "status": "available",
        "ai_processing_permitted": true
      },
      {
        "source_type": "youtube_most_popular",
        "enabled_source_count": 0,
        "status": "disabled",
        "ai_processing_permitted": false
      }
    ]
  }
  ```
- **Errors:** `401`, `503`. **Audit Event:** None.

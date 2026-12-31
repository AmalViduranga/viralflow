# Background Jobs & Worker Monitoring REST API Contract (`/api/v1/jobs`)

> **Status:** Milestone 05 backend REST API, frontend UI integration, and controlled mock execution pipeline **implemented** on `feature/job-queue-ai-worker` (**VF-043**–**VF-046**, pending PR review & merge into `dev`).
> - **Implemented:** All six `/api/v1/jobs*` backend endpoints (`backend/app/api/routes/jobs.py`), centralized job policy/rate-limit/mock-gate settings (`backend/app/core/config.py`, `backend/.env.example`), `NO_STORE_HEADERS` `422` validation redaction (`backend/app/main.py`), responsive `/jobs` + `/jobs/:jobId` + Overview Queue Card + dev-only `Run Mock Job` UI (`frontend/src/features/jobs/`), fail-closed simulated retry capability gating, deterministic non-production mock handlers (`mock_noop`, `mock_pipeline_simulation`), and offline + real PostgreSQL 17 verification.
> - **Not Operational Yet (Milestones 06–15):** Real AI generation, TTS, FFmpeg rendering, OAuth publishing, and analytics job triggers belong to Milestones 06–14 and are intentionally excluded from Milestone 05.

---

## 1. Common Security, Ownership, Session & Error Conventions

All `/api/v1/jobs/*` endpoints extend the established Milestone 02 and Milestone 04 security model ([Authentication API Contract](authentication-api.md), [Channels API Contract](channels-api.md)):

- **Authentication:** Requires an active administrator session cookie (`__Host-vf_session` in HTTPS/production; `vf_session` only when local dev explicitly disables secure cookies) with active TOTP MFA enrollment. Missing, invalid, or expired sessions return `401` (`unauthenticated` or `session_expired`).
- **CSRF & Origin Protection:** Every mutating endpoint (`POST`) enforces strict `Origin` / `Referer` / `Sec-Fetch-Site` validation and a matching session-bound `X-CSRF-Token` header (`verify_session_csrf`). Failures return `403` (`csrf_failed` or `origin_not_allowed`).
- **Strict Owner Isolation:** Every query and mutation scopes strictly by `channels.owner_id == current_user.id`. Missing or non-owned `job_id` or `channel_id` values always return `404` (`job_not_found` or `channel_not_found`) to prevent cross-channel existence enumeration.
- **Session Activity Policy:**
  - Interactive reads (`GET` without `X-ViralFlow-Background-Poll: 1`) follow standard throttled idle extension.
  - Automatic dashboard polls MUST send `X-ViralFlow-Background-Poll: 1` (non-extending: never updates `auth_sessions.last_activity_at` or `idle_expires_at`).
  - Interactive mutations validate non-extending before CSRF/domain checks and atomically refresh idle session activity (preserving 24-hour absolute expiry) **only when the mutation succeeds**.
- **Cache Control:** Every response (success and error) returns `Cache-Control: no-store` and `Pragma: no-cache`.
- **Sanitized Validation & Redaction:**
  - Pydantic `422` responses return sanitized `{"detail": [{"loc": ..., "msg": ..., "type": ...}]}` without echoing raw request inputs (`backend/app/main.py` updated in `VF-043` to include `/api/v1/jobs` in `NO_STORE_HEADERS`).
  - Domain/auth errors return `{"detail": {"code": "...", "message": "..."}}`.
  - **Strict Non-Disclosure Rule:** API responses NEVER expose `jobs.lease_token`, `job_attempts.lease_token`, provider credentials, database URLs/configuration, internal host IP addresses, local filesystem paths, or raw Python tracebacks.
- **No Generic Arbitrary Submission Endpoint:** No public `POST /api/v1/jobs` endpoint exists. Operational job enqueueing is performed strictly by explicit server-side domain endpoints in Milestones 06–14; Milestone 05 exposes only the explicitly gated, non-production `POST /api/v1/jobs/mock` endpoint.

---

## 2. Endpoint Summary

| Method | Path | Purpose | Auth / CSRF | Polling Safe | Planned Task |
| --- | --- | --- | --- | --- | --- |
| `GET` | `/api/v1/jobs` | Paginated, filtered list of owner-scoped jobs + status counts | MFA Session | Yes (`X-ViralFlow-Background-Poll: 1`) | `VF-043` (`#48`) |
| `GET` | `/api/v1/jobs/summary` | Queue counts + worker availability + `mock_jobs_enabled` flag | MFA Session | Yes (`X-ViralFlow-Background-Poll: 1`) | `VF-043` (`#48`) |
| `GET` | `/api/v1/jobs/{job_id}` | Single job detail + sanitized payload/result/error + `attempts[]` | MFA Session | Yes | `VF-043` (`#48`) |
| `POST` | `/api/v1/jobs/{job_id}/cancel` | Cancel `queued`/`retry_scheduled` immediately or flag `running` as `cancel_requested` | MFA Session + CSRF + Origin | No | `VF-043` (`#48`) |
| `POST` | `/api/v1/jobs/{job_id}/retry` | Idempotently create a new logical job linked to a terminal `failed`/`cancelled` job | MFA Session + CSRF + Origin | No | `VF-043` (`#48`) |
| `POST` | `/api/v1/jobs/mock` | Submit an allowlisted simulated mock job (**non-production only**, `ENABLE_MOCK_JOBS=true`) | MFA Session + CSRF + Origin | No | `VF-043` / `VF-045` |

---

## 3. Shared Data Contracts (Fictional Example Values Only)

### `JobSummary` Object (Returned in Lists & Mutations)
```json
{
  "id": "6f3e8c1a-4b2d-4c9e-8a1f-1234567890ab",
  "channel_id": "2a9d4e7f-1111-4222-8333-abcdef123456",
  "channel_slug": "twistloop",
  "channel_display_name": "TwistLoop",
  "job_type": "mock_pipeline_simulation",
  "is_simulated": true,
  "status": "running",
  "priority": 50,
  "idempotency_key": "mock-demo-20261230-001",
  "retried_from_job_id": null,
  "progress_percent": 50,
  "progress_message": "Simulated step 2 of 4 complete.",
  "attempt_count": 1,
  "max_attempts": 3,
  "timeout_seconds": 60,
  "scheduled_for": "2026-12-30T14:00:00Z",
  "expires_at": "2026-12-31T14:00:00Z",
  "execution_deadline_at": "2026-12-30T14:01:02Z",
  "last_heartbeat_at": "2026-12-30T14:00:27Z",
  "last_error_code": null,
  "last_error_message": null,
  "cancel_requested_at": null,
  "cancel_reason": null,
  "started_at": "2026-12-30T14:00:02Z",
  "completed_at": null,
  "created_at": "2026-12-30T14:00:00Z",
  "updated_at": "2026-12-30T14:00:27Z",
  "version": 3
}
```

### `JobAttemptSummary` Object (Returned Inside `JobDetail`)
```json
{
  "id": "9b1c2d3e-4444-4555-8666-fedcba654321",
  "attempt_number": 1,
  "worker_name": "viralflow-worker-local",
  "status": "retryable_failed",
  "started_at": "2026-12-30T14:00:02Z",
  "finished_at": "2026-12-30T14:00:05Z",
  "duration_ms": 3000,
  "error_code": "simulated_transient_error",
  "error_message": "Simulated temporary failure for retry verification.",
  "retryable": true,
  "result_summary": null,
  "created_at": "2026-12-30T14:00:02Z"
}
```

> Note: `worker_id` (raw host/PID identifier) and `lease_token` are intentionally omitted from public API objects; only the sanitized human-readable `worker_name` is returned.

---

## 4. Endpoint Specifications

### 4.1 `GET /api/v1/jobs`

Lists owner-scoped jobs with filtering, deterministic sorting, bounded pagination, and aggregate status counts.

- **Request Headers:** Optional `X-ViralFlow-Background-Poll: 1` (marks request non-extending).
- **Query Parameters:**
  - `channel_id`: optional `UUID` (if supplied and missing/not owned, returns `404 channel_not_found`).
  - `status`: optional comma-separated subset of `queued,running,retry_scheduled,cancel_requested,completed,failed,cancelled`.
  - `job_type`: optional lowercase slug (`^[a-z][a-z0-9_]{1,63}$`).
  - `created_after`: optional ISO-8601 UTC timestamp.
  - `created_before`: optional ISO-8601 UTC timestamp (must be `>= created_after` when both set).
  - `sort`: optional `created_at_desc` (default), `created_at_asc`, `priority_desc`, `scheduled_for_asc`.
  - `limit`: integer `1..50` (default `20`).
  - `offset`: integer `>= 0` (default `0`).
- **Response (`200 OK`):**
  ```json
  {
    "items": [ /* JobSummary[] */ ],
    "pagination": {
      "total": 1,
      "limit": 20,
      "offset": 0
    },
    "counts_by_status": {
      "queued": 0,
      "running": 1,
      "retry_scheduled": 0,
      "cancel_requested": 0,
      "completed": 0,
      "failed": 0,
      "cancelled": 0
    }
  }
  ```
- **Errors:** `401` (`unauthenticated` / `session_expired`), `404` (`channel_not_found`), `422` (invalid query params), `503` (`service_unavailable`).
- **Audit Event:** None (read-only).

---

### 4.2 `GET /api/v1/jobs/summary`

Returns lightweight queue totals, capacity usage, worker liveness summary, and the `mock_jobs_enabled` capability flag. Designed for `/jobs` header banners and the `/overview` queue summary card without N+1 queries.

- **Request Headers:** Optional `X-ViralFlow-Background-Poll: 1`.
- **Query Parameters:** Optional `channel_id` (`UUID`, owner-scoped).
- **Response (`200 OK`):**
  ```json
  {
    "scope": {
      "channel_id": null
    },
    "counts_by_status": {
      "queued": 1,
      "running": 1,
      "retry_scheduled": 0,
      "cancel_requested": 0,
      "completed": 4,
      "failed": 1,
      "cancelled": 0
    },
    "active_jobs_count": 2,
    "capacity": {
      "queued_global": 1,
      "max_queued_global": 200,
      "queued_channel": null,
      "max_queued_per_channel": 25,
      "max_active_per_channel": 1
    },
    "workers": {
      "online_count": 1,
      "busy_count": 1,
      "idle_count": 0,
      "draining_count": 0,
      "offline_count": 0,
      "stale_count": 0,
      "stale_threshold_seconds": 90,
      "items": [
        {
          "worker_name": "viralflow-worker-local",
          "status": "busy",
          "is_online": true,
          "is_stale": false,
          "concurrency_limit": 1,
          "supported_job_types": ["mock_noop", "mock_pipeline_simulation"],
          "current_job_id": "6f3e8c1a-4b2d-4c9e-8a1f-1234567890ab",
          "started_at": "2026-12-30T13:55:00Z",
          "last_heartbeat_at": "2026-12-30T14:00:27Z"
        }
      ]
    },
    "unclaimable_queued_count": 0,
    "mock_jobs_enabled": true,
    "observed_at": "2026-12-30T14:00:30Z"
  }
  ```
- **Worker Online & Owner Non-Disclosure Semantics:** `is_online` is `true` iff `status IN ('idle','busy','draining')` AND `last_heartbeat_at >= observed_at - stale_threshold_seconds`. Workers with `status='offline'` or stale heartbeats report `is_online: false` (`is_stale: true` for expired active heartbeats). `current_job_id` is included ONLY when the referenced job belongs to the authenticated owner (and optional `channel_id` filter); otherwise it is masked to `null` to prevent cross-owner job disclosure. `capacity.queued_global` is likewise scoped to the authenticated owner's channels, while hard enqueue enforcement continues to guard the global `200`-job ceiling.
- **Errors:** `401`, `404` (`channel_not_found`), `422`, `503`.
- **Audit Event:** None (read-only).

---

### 4.3 `GET /api/v1/jobs/{job_id}`

Returns complete metadata for a single owner-scoped job, including sanitized `input_payload`, `result_payload`, retry lineage (`retried_from_job_id`, `latest_retry_job_id`), and ordered execution `attempts[]`.

- **Path Parameter:** `job_id` (`UUID`).
- **Response (`200 OK`):** Extends `JobSummary` with:
  ```json
  {
    "id": "6f3e8c1a-4b2d-4c9e-8a1f-1234567890ab",
    "...": "all JobSummary fields",
    "input_payload": {
      "scenario": "transient_fail_then_succeed",
      "step_delay_ms": 250
    },
    "result_payload": {
      "simulated": true,
      "summary": "Mock pipeline simulation completed successfully on attempt 2."
    },
    "latest_retry_job_id": null,
    "attempts": [ /* JobAttemptSummary[] ordered by attempt_number ASC */ ]
  }
  ```
- **Errors:** `401`, `404` (`job_not_found` for both missing and foreign-channel jobs), `422`, `503`.
- **Audit Event:** None (read-only).

---

### 4.4 `POST /api/v1/jobs/{job_id}/cancel`

Cancels a non-terminal job with optimistic concurrency validation.

- **Headers:** `X-CSRF-Token` (required), valid `Origin`/`Sec-Fetch-Site`.
- **Path Parameter:** `job_id` (`UUID`).
- **Request Body:**
  ```json
  {
    "version": 3,
    "reason": "Cancelled during operator test."
  }
  ```
  - `version`: integer `>= 1` (required; optimistic concurrency token).
  - `reason`: optional string, trimmed, max `200` chars, no control chars.
- **State Transition Behavior:**
  - `queued` or `retry_scheduled` → immediately transitions to terminal `cancelled` (`completed_at = db_now`, `cancel_requested_at = db_now`, `cancel_requested_by = current_user.id`, `version += 1`).
  - `running` → transitions to `cancel_requested` (`cancel_requested_at = db_now`, `cancel_requested_by = current_user.id`, `version += 1`); worker aborts cooperatively on next heartbeat/check (or stale-lease recovery finalizes as `cancelled`).
  - `cancel_requested` → idempotent `200 OK` if already requested with matching version (or `409 version_conflict` if stale version).
  - Terminal (`completed`, `failed`, `cancelled`) → `409 invalid_job_state`.
- **Response (`200 OK`):** Updated `JobSummary`.
- **Errors:** `401`, `403` (`csrf_failed` / `origin_not_allowed`), `404` (`job_not_found`), `409` (`version_conflict`, `invalid_job_state`), `422`, `429` (`rate_limited`), `503`.
- **Audit Events:** `job.cancelled` (immediate) or `job.cancel_requested` (cooperative), storing `job_id`, `channel_id`, `previous_status`, `new_status`, and sanitized `reason` (never credentials).

---

### 4.5 `POST /api/v1/jobs/{job_id}/retry`

Idempotently creates a **new logical job** linked via `retried_from_job_id` from a terminal `failed` or `cancelled` job on a non-archived channel, leaving the original job and its attempts immutable.

- **Headers:** `X-CSRF-Token` (required), valid `Origin`/`Sec-Fetch-Site`, optional `Idempotency-Key` (`1..128` printable ASCII chars, no whitespace/control chars).
- **Path Parameter:** `job_id` (`UUID`).
- **Request Body:**
  ```json
  {
    "version": 4,
    "idempotency_key": "retry-6f3e8c1a-v4-attempt-1"
  }
  ```
  - `version`: integer `>= 1` (required; must match the terminal original job's `version`).
  - `idempotency_key`: optional (`1..128` chars; if omitted in both body and `Idempotency-Key` header, defaults deterministically to `retry:{job_id}:v{version}`). If both header and body are provided and differ, return `422`.
- **Idempotency & Concurrency Rules (Authoritative Details in [Background Job Queue Design](../architecture/background-job-queue-design.md#5-idempotency--duplicate-prevention-vf-039-vf-040-vf-043)):**
  - Locks the original job row (`SELECT ... FOR UPDATE`) to serialize concurrent retry clicks.
  - **Same key + same `request_fingerprint`:** Returns existing child job with `200 OK` (`idempotent_replay: true`, zero duplicate job created).
  - **Same key + different `request_fingerprint`:** Returns `409 job_idempotency_conflict`.
  - **Concurrent/repeated retry with a DIFFERENT key while an active (non-terminal) retry child already exists for `retried_from_job_id`:** Returns `409 active_retry_already_exists` referencing `existing_retry_job_id` so two concurrent clicks with different client-generated keys never spawn parallel duplicate child jobs! Once a prior retry child reaches terminal `failed`/`cancelled`, a fresh intentional retry with a new key is permitted (either retrying the latest terminal job or explicitly supplying a new key).
- **Validation Guards:**
  - Rejects non-terminal jobs (`409 invalid_job_state`).
  - Rejects archived channels (`409 channel_archived`).
  - Rejects `mock_*` original jobs when `APP_ENV=production` or `ENABLE_MOCK_JOBS=false` (`403 mock_jobs_disabled`).
  - Enforces queue capacity caps (`429 queue_capacity_exceeded` / `channel_queue_limit_reached`).
- **Response:**
  - Newly created retry job: `201 Created` (`{"job": JobSummary, "idempotent_replay": false}`).
  - Idempotent replay: `200 OK` (`{"job": JobSummary, "idempotent_replay": true}`).
- **Errors:** `401`, `403`, `404` (`job_not_found`), `409` (`version_conflict`, `invalid_job_state`, `channel_archived`, `job_idempotency_conflict`, `active_retry_already_exists`), `422`, `429`, `503`.
- **Audit Event:** `job.retried` (written atomically only on new job creation; not duplicated on idempotent replay).

---

### 4.6 `POST /api/v1/jobs/mock`

Controlled, strictly non-production endpoint for end-to-end verification of the queue, worker, and Jobs dashboard without external AI providers or social accounts.

- **Environment & Production Guard:**
  - Hard-blocked in `APP_ENV=production` (startup validation rejects `ENABLE_MOCK_JOBS=true` in production; route returns `403 mock_jobs_disabled` whenever `APP_ENV=production` or `ENABLE_MOCK_JOBS=false`).
- **Headers:** `X-CSRF-Token` (required), valid `Origin`/`Sec-Fetch-Site`, optional `Idempotency-Key`.
- **Request Body:**
  ```json
  {
    "channel_id": "2a9d4e7f-1111-4222-8333-abcdef123456",
    "job_type": "mock_pipeline_simulation",
    "idempotency_key": "mock-twistloop-smoke-001",
    "priority": 50,
    "max_attempts": 3,
    "timeout_seconds": 60,
    "scheduled_for": null,
    "expires_at": null,
    "input_payload": {
      "scenario": "succeed",
      "step_delay_ms": 200
    }
  }
  ```
  - `channel_id`: required owned channel UUID (must not be `archived`; `draft`/`paused` channels may enqueue for queue-skipping verification, returning an explicit informational warning or note while remaining unclaimed until `active`).
  - `job_type`: closed enum `mock_noop` | `mock_pipeline_simulation`.
  - `idempotency_key`: required (body or `Idempotency-Key` header), `1..128` safe ASCII chars.
  - `priority`: integer `1..100` (default `50`).
  - `max_attempts`: integer `1..5` (default `3`).
  - `timeout_seconds`: integer `5..300` (default `60`).
  - `input_payload`: validated strictly (`extra="forbid"`, compact canonical UTF-8 JSON `<= 16384` bytes; numeric magnitudes/exponents must also remain bounded because PostgreSQL `jsonb::text` expands scientific notation such as `1e1000` into full decimal `numeric` strings while inserting `": "` / `", "` spacing covered by the `24,576`-byte DB `CHECK` ceiling — see [Background Job Queue Design](../architecture/background-job-queue-design.md#21-table-jobs-planned--vf-038)):
    - For `mock_noop`: `{}` (empty object) or `{"label": "string <= 80 chars"}`.
    - For `mock_pipeline_simulation`: `scenario` in `succeed | transient_fail_then_succeed | permanent_fail | timeout | slow_cancellable | temp_file_check`, optional `step_delay_ms` (`0..2000`, default `200`).
- **Response:**
  - Newly created: `201 Created` (`{"job": JobSummary, "idempotent_replay": false, "channel_status_warning": null | "..."}` with `is_simulated: true`).
  - Idempotent replay (same channel, key, and `request_fingerprint`): `200 OK` (`{"job": JobSummary, "idempotent_replay": true, "channel_status_warning": null | "..."}`).
- **Errors:** `401`, `403` (`csrf_failed`, `origin_not_allowed`, `mock_jobs_disabled`), `404` (`channel_not_found`), `409` (`channel_archived`, `job_idempotency_conflict`), `422`, `429` (`queue_capacity_exceeded`, `channel_queue_limit_reached`, `rate_limited`), `503`.
- **Audit Event:** `job.enqueued` (with `is_simulated: true`, `job_type`, `channel_id`, `job_id`; never raw sensitive payloads).

---

## 5. Complete Error Code & Rate Limiting Reference

| HTTP Status | Error `code` | Trigger Condition |
| --- | --- | --- |
| `401` | `unauthenticated` / `session_expired` | Missing, invalid, revoked, or expired admin MFA session |
| `403` | `csrf_failed` / `origin_not_allowed` | Missing/mismatched `X-CSRF-Token` or untrusted `Origin`/`Sec-Fetch-Site` |
| `403` | `mock_jobs_disabled` | `POST /api/v1/jobs/mock` or mock retry called when `APP_ENV=production` or `ENABLE_MOCK_JOBS=false` |
| `404` | `job_not_found` / `channel_not_found` | Target job or channel does not exist or belongs to another owner |
| `409` | `version_conflict` | Stale optimistic concurrency `version` on `/cancel` or `/retry` |
| `409` | `invalid_job_state` | Illegal lifecycle action (e.g., cancelling `completed`, retrying `running`) |
| `409` | `channel_archived` | Attempted enqueue or manual retry on an `archived` channel |
| `409` | `job_idempotency_conflict` | Same `(channel_id, idempotency_key)` submitted with a different `request_fingerprint` |
| `409` | `active_retry_already_exists` | Concurrent or repeated manual retry with a different key while a non-terminal retry child already exists |
| `422` | *(FastAPI sanitized list)* | Schema validation failure, invalid enum/UUID, payload `> 16 KiB`, or mismatched header/body idempotency key |
| `429` | `channel_queue_limit_reached` | Channel already has `>= 25` jobs in `queued` / `retry_scheduled` |
| `429` | `queue_capacity_exceeded` | Global queue already has `>= 200` jobs in `queued` / `retry_scheduled` |
| `429` | `rate_limited` | Per-admin mutation submission burst limit exceeded (includes `Retry-After` header) |
| `503` | `service_unavailable` | Database unavailable or storage failure (fail-closed) |

### Rate Limiting Policy (`VF-043`)
- Read endpoints (`GET /api/v1/jobs*`) are protected by authenticated MFA session access and bounded pagination (`limit <= 50`).
- Mutating endpoints (`/cancel`, `/retry`, `/mock`) enforce a bounded, thread-safe per-admin sliding-window rate limiter (`JOBS_MUTATION_RATE_LIMIT_MAX_REQUESTS`, default `30` mutations per `JOBS_MUTATION_RATE_LIMIT_WINDOW_SECONDS`, default `60`s) alongside hard PostgreSQL queue capacity limits (`25` per channel / `200` global), without altering database schema or polluting `auth_rate_limits` login lockout buckets. Exceeding the burst cap returns `429` (`rate_limited`) with `Retry-After` and `Cache-Control: no-store` without extending session activity.

---

## 6. Audit Event Catalog (`audit_logs`)

Every state-changing job action appends a sanitized row to `audit_logs` inside the **same database transaction** as the state change (`actor_id = current_user.id` for admin actions, `actor_id = NULL` for worker/recovery automation):

| `action` | `actor_id` | `entity_type` | Sanitized `details` Keys |
| --- | --- | --- | --- |
| `job.enqueued` | Admin UUID (or `NULL`) | `job` | `job_type`, `priority`, `is_simulated`, `idempotency_key_hash` |
| `job.cancel_requested` | Admin UUID (or `NULL` on archive) | `job` | `previous_status`, `reason` |
| `job.cancelled` | Admin UUID (or `NULL` on expiry/archive/worker) | `job` | `previous_status`, `reason` |
| `job.retried` | Admin UUID | `job` | `retried_from_job_id`, `job_type` |
| `job.failed` | `NULL` (worker or recovery) | `job` | `job_type`, `attempt_count`, `error_code` |
| `job.lease_recovered` | `NULL` (recovery sweep) | `job` | `attempt_number`, `outcome_status`, `previous_worker_name` |

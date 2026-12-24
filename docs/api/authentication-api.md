# ViralFlow Authentication API Contract

> **Status:** Implemented versioned FastAPI contract (`backend/app/api/routes/auth.py` and `backend/app/cli/auth.py`, `VF-011`–`VF-016`) integrated with the React frontend auth client, login/MFA UI, live dashboard health, and multi-device session & security settings UI (`VF-020`–`VF-024`). All 14 `/api/v1/auth/*` endpoints, CSRF/CORS/Origin/proxy defenses, PostgreSQL progressive rate limiting, and CLI administration commands are verified across automated offline `-W error` tests, PostgreSQL 17 CI concurrency checks, Linux ARM64 CI runtime checks, and owner-confirmed live development verification (administrator bootstrap, password login, local QR MFA enrollment, TOTP verification, protected dashboard access, multi-session logout isolation, mobile viewport emulation, recovery-code regeneration, single-use recovery-code login, and remote session revocation). Live password-change and `logout-all` flows remain automated-tested only; physical mobile device testing, PWA (`VF-025`), frontend CI (`VF-026`), and AWS EC2 production deployment remain pending. All examples below use strictly fictional, non-sensitive placeholder values. See [Authentication Architecture](../architecture/authentication-design.md), [Authentication Threat Model](../architecture/authentication-threat-model.md), and [Authentication Operations Runbook](../deployment/authentication-operations.md).

## 1. Global Conventions, Cookies & Headers

- **Base Prefix:** `/api/v1/auth`
- **Transport:** HTTPS required in deployed environments (terminated by Caddy reverse proxy); `127.0.0.1` HTTP permitted strictly in `APP_ENV=development`.
- **Caching:** Every `/api/v1/auth/*` response **must** include `Cache-Control: no-store` and `Pragma: no-cache` so browsers, proxies, and future PWA service workers never cache authentication payloads.
- **Cookies (RFC 6265bis `__Host-` Prefix Compliant):**

  | Cookie Purpose | Production Name (HTTPS) | Local HTTP Dev Name | `HttpOnly` | `Secure` | `SameSite` | `Path` | `Domain` | `Max-Age` |
  | --- | --- | --- | --- | --- | --- | --- | --- | --- |
  | **Full Session** | `__Host-vf_session` | `vf_session` | `true` | `true` (`false` only in local HTTP dev) | `Lax` | `/` | Omitted | Session cookie / server-enforced (`30m` idle, `24h` abs) |
  | **MFA Challenge** | `__Host-vf_challenge` | `vf_challenge` | `true` | `true` (`false` only in local HTTP dev) | `Strict` | `/` | Omitted | `300` seconds |
  | **Pre-Auth CSRF** | `__Host-vf_csrf` | `vf_csrf` | `false` | `true` (`false` only in local HTTP dev) | `Lax` | `/` | Omitted | `3600` seconds (bounded TTL) |

  - **Challenge Cookie Handler Scoping:** Because all `__Host-` cookies must use `Path=/` with `Domain` omitted, FastAPI accepts `__Host-vf_challenge` (`vf_challenge`) **exclusively** inside the four authorized MFA challenge handlers (`POST /api/v1/auth/mfa/enroll`, `POST /api/v1/auth/mfa/enroll/confirm`, `POST /api/v1/auth/mfa/verify`, `POST /api/v1/auth/mfa/recovery`). A challenge cookie **never** authorizes any protected API route.
  - **Cookie Deletion:** Clearing any cookie must emit exact matching `Name`, `Path=/`, `Domain` (omitted), `Secure`, `HttpOnly`, and `SameSite` attributes with `Max-Age=0`.
- **CSRF & Origin Enforcement (Explicit Pre-Authentication vs. Authenticated Boundaries):**
  All state-changing methods (`POST`, `PUT`, `PATCH`, `DELETE`) require `Origin` (or `Referer` fallback) matching configured `TRUSTED_ORIGINS`, `Sec-Fetch-Site` validation, and `X-CSRF-Token` verification:
  1. **Pre-Authentication CSRF (`Pre-auth CSRF`):** HMAC-SHA256–signed double-submit token (signed with runtime `AUTH_CSRF_SECRET`) stored in `__Host-vf_csrf` (`vf_csrf`) and matched in constant time against `X-CSRF-Token`. Applies **exclusively** to:
     - `POST /api/v1/auth/login`
     - `POST /api/v1/auth/mfa/enroll`
     - `POST /api/v1/auth/mfa/enroll/confirm`
     - `POST /api/v1/auth/mfa/verify`
     - `POST /api/v1/auth/mfa/recovery`
  2. **Authenticated CSRF (`Session CSRF`):** Per-session 256-bit CSPRNG synchronizer token stored server-side in `auth_sessions.csrf_token` and matched in constant time against `X-CSRF-Token` (pre-login CSRF cookies are ignored/rejected). Applies to **all** authenticated state-changing endpoints, explicitly including:
     - `POST /api/v1/auth/logout`
     - `POST /api/v1/auth/logout-all`
     - `DELETE /api/v1/auth/sessions/{session_id}`
     - `POST /api/v1/auth/password/change`
     - `POST /api/v1/auth/mfa/recovery-codes/regenerate`
     - All future authenticated control-plane mutations (channels, settings, schedules, videos, publications).
- **Session Policy & Non-Extending Polling:**
  - Server-enforced **30-minute idle timeout**, **24-hour absolute lifetime** (`idle_expires_at <= absolute_expires_at`), **60-second** `last_activity_at` write throttle, and **maximum 10 concurrent active sessions** (oldest active session atomically revoked with `revoke_reason = 'session_limit_exceeded'` on new login at cap).
  - **Server-Classified Non-Extending Routes:** `GET /api/v1/auth/session` and future designated read-only dashboard status/telemetry poll routes (`allow_idle_extension = False` in backend route definitions) **never** extend `last_activity_at` or `idle_expires_at`, regardless of whether the client sends `X-ViralFlow-Background-Poll: 1`. That optional header may also suppress idle extension on other read-only `GET` endpoints.
- **Error Envelope Convention:**
  ```json
  {
    "detail": {
      "code": "invalid_credentials",
      "message": "Invalid email or password."
    }
  }
  ```
- **Common Error Statuses:** `400` (malformed payload), `401` (`unauthenticated`, `session_expired`, `invalid_credentials`, `invalid_challenge`, `invalid_mfa_code`), `403` (`csrf_failed`, `origin_not_allowed`, `forbidden`), `422` (Pydantic schema validation error with `hide_input_in_errors`), `429` (`rate_limited`, includes `Retry-After` seconds header), `503` (`auth_unavailable` — fail-closed when PostgreSQL is unreachable).

---

## 2. Endpoint Summary

| Method | Path | Auth Required | CSRF Requirement | Rate Limit Scope | Purpose |
| --- | --- | --- | --- | --- | --- |
| `GET` | `/api/v1/auth/csrf` | None / Session | No | General | Issue pre-auth CSRF token or return session `csrf_token` |
| `POST` | `/api/v1/auth/login` | None | `Pre-auth CSRF` | `login_account`, `login_ip` | Verify email + password; start MFA challenge |
| `POST` | `/api/v1/auth/mfa/enroll` | `mfa_enroll` challenge | `Pre-auth CSRF` | `mfa_verify` | Provision pending TOTP secret bound to challenge |
| `POST` | `/api/v1/auth/mfa/enroll/confirm` | `mfa_enroll` challenge | `Pre-auth CSRF` | `mfa_verify` | Confirm TOTP code, return recovery codes once, issue session |
| `POST` | `/api/v1/auth/mfa/verify` | `mfa_verify` challenge | `Pre-auth CSRF` | `mfa_verify` | Verify TOTP code and promote to full session |
| `POST` | `/api/v1/auth/mfa/recovery` | `mfa_verify` challenge | `Pre-auth CSRF` | `recovery_verify` | Consume single-use recovery code and promote to full session |
| `GET` | `/api/v1/auth/me` | Full session | No | General | Return current administrator profile & MFA status |
| `GET` | `/api/v1/auth/session` | Full session | No | General (server non-extending) | Return current session expiry metadata without extending idle timeout |
| `GET` | `/api/v1/auth/sessions` | Full session | No | General | List all active device sessions for the administrator |
| `DELETE` | `/api/v1/auth/sessions/{session_id}` | Full session | `Session CSRF` | General | Revoke a specific device session remotely |
| `POST` | `/api/v1/auth/logout` | Full session | `Session CSRF` | General | Revoke current device session only |
| `POST` | `/api/v1/auth/logout-all` | Full session | `Session CSRF` | General | Revoke all active sessions and open challenges across all devices |
| `POST` | `/api/v1/auth/password/change` | Full session + reauth | `Session CSRF` | `login_account` | Change password (requires current password + fresh TOTP) |
| `POST` | `/api/v1/auth/mfa/recovery-codes/regenerate` | Full session + reauth | `Session CSRF` | `mfa_verify` | Replace recovery codes (requires current password + fresh TOTP) |

---

## 3. Detailed Endpoint Specifications

### 3.1 `GET /api/v1/auth/csrf`
- **Auth:** Optional (works unauthenticated before login or authenticated with an active session).
- **CSRF:** Not required (`GET`).
- **Response (`200 OK`):**
  ```json
  {
    "csrf_token": "<opaque-placeholder-csrf-token>"
  }
  ```
- **Security Notes:** When authenticated, returns the active session's server-side `auth_sessions.csrf_token`; when unauthenticated, sets an HMAC-SHA256–signed (`AUTH_CSRF_SECRET`) pre-authentication CSRF cookie (`__Host-vf_csrf`, `Path=/`, `Secure`, `SameSite=Lax`, `Domain` omitted; `vf_csrf` in local HTTP dev) and returns the matching token. `Cache-Control: no-store`.

### 3.2 `POST /api/v1/auth/login`
- **Auth:** None (revokes any stale unconsumed challenge referenced by an incoming challenge cookie).
- **CSRF:** `Pre-auth CSRF` (`Origin`/`Referer` + `Sec-Fetch-Site` + pre-auth `X-CSRF-Token`).
- **Rate Limiting:** `login_account` (HMAC of normalized email) and `login_ip` (HMAC of trusted-proxy IP). Progressive cooldowns returning `429` + `Retry-After`.
- **Request:**
  ```json
  {
    "email": "admin@example.invalid",
    "password": "ExamplePassphrase-NotARealPassword!"
  }
  ```
- **Response (`200 OK`) — Never issues a full session cookie:**
  ```json
  {
    "status": "mfa_required",
    "challenge_expires_at": "2026-12-18T12:05:00Z"
  }
  ```
  *(Returns `"status": "mfa_enrollment_required"` on first login or after CLI MFA reset when no active TOTP credential exists.)*
- **Side Effects:** Sets `__Host-vf_challenge` (`HttpOnly=true`, `Secure=true`, `SameSite=Strict`, `Path=/`, `Max-Age=300`, `Domain` omitted; unprefixed `vf_challenge` with `Secure=false` strictly in local HTTP dev). Accepted exclusively by the four MFA challenge handlers (`/mfa/enroll`, `/mfa/enroll/confirm`, `/mfa/verify`, `/mfa/recovery`).
- **Expected Errors:** `401 invalid_credentials` (identical body and constant-time dummy hash for unknown email, wrong password, or inactive account), `403 csrf_failed` / `origin_not_allowed`, `422`, `429 rate_limited`, `503 auth_unavailable`.

### 3.3 `POST /api/v1/auth/mfa/enroll`
- **Auth:** Valid unconsumed, unrevoked, unexpired `auth_challenges` cookie with `purpose = "mfa_enroll"`.
- **CSRF:** `Pre-auth CSRF` (`Origin`/`Referer` + `Sec-Fetch-Site` + pre-auth `X-CSRF-Token`).
- **Rate Limiting:** `mfa_verify` bucket.
- **Request:** Empty JSON object `{}`.
- **Response (`200 OK`):**
  ```json
  {
    "otpauth_uri": "otpauth://totp/ViralFlow:admin%40example.invalid?secret=EXAMPLEBASE32KEYPLACEHOLDER&issuer=ViralFlow&algorithm=SHA1&digits=6&period=30",
    "manual_entry_key": "EXAMPLEBASE32KEYPLACEHOLDER",
    "issuer": "ViralFlow",
    "digits": 6,
    "period_seconds": 30
  }
  ```
- **Security Notes:** Locks the `mfa_enroll` challenge (`FOR UPDATE`), disables any prior unconfirmed `pending` TOTP row (`status = 'disabled'`, `disabled_at = now()`, `enrollment_challenge_id = NULL`), and inserts the new `pending` row bound strictly to `enrollment_challenge_id = challenge.id` so an unrelated or expired challenge can never confirm it. Stores only AES-256-GCM `secret_ciphertext` (`key_version` from `TOTP_ACTIVE_KEY_VERSION`); never logs the provisioning URI or Base32 key; `manual_entry_key` supports mobile users enrolling on the same phone.
- **Expected Errors:** `401 invalid_challenge`, `403 csrf_failed`, `409 mfa_already_active`, `429 rate_limited`, `503 auth_unavailable`.

### 3.4 `POST /api/v1/auth/mfa/enroll/confirm`
- **Auth:** Valid unconsumed, unrevoked, unexpired `auth_challenges` cookie with `purpose = "mfa_enroll"` matching `pending` `auth_totp_credentials.enrollment_challenge_id`.
- **CSRF:** `Pre-auth CSRF` (`Origin`/`Referer` + `Sec-Fetch-Site` + pre-auth `X-CSRF-Token`).
- **Rate Limiting:** `mfa_verify` bucket + challenge `max_attempts = 5`.
- **Request:**
  ```json
  {
    "code": "123456"
  }
  ```
- **Response (`200 OK`) — Recovery codes returned ONCE only:**
  ```json
  {
    "status": "authenticated",
    "mfa_enabled": true,
    "recovery_codes": [
      "EXMP-0001-AAAA",
      "EXMP-0002-BBBB"
    ],
    "session": {
      "id": "00000000-0000-0000-0000-000000000010",
      "device_label": "Chrome on Windows",
      "idle_expires_at": "2026-12-18T12:30:00Z",
      "absolute_expires_at": "2026-12-19T12:00:00Z"
    }
  }
  ```
  *(Actual response includes 10 newly generated high-entropy single-use codes.)*
- **Side Effects & Transaction Guarantee:** Inside a single atomic PostgreSQL transaction: locks the challenge and `pending` TOTP row (`FOR UPDATE`), confirms `pending.enrollment_challenge_id == challenge.id`, verifies the submitted TOTP code, atomically consumes the challenge (`UPDATE auth_challenges SET consumed_at = now() WHERE id = :cid AND purpose = 'mfa_enroll' AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at > now() AND attempt_count < max_attempts RETURNING id`), marks `auth_totp_credentials.status = 'active'` (`confirmed_at = now()`, `last_used_step = matched_step`, `enrollment_challenge_id = NULL`), stores 10 recovery code digests in `auth_recovery_codes`, enforces the `max 10` concurrent active sessions cap (evicting oldest if at cap), inserts a rotated `auth_sessions` row with a fresh `csrf_token`, updates `users.last_login_at`, and logs `auth.mfa_enrolled` + `auth.login_succeeded`. Rolls back completely on any failure or concurrent challenge collision. Clears `__Host-vf_challenge` with matching `Path=/` & omitted `Domain`, and sets `__Host-vf_session`.
- **Expected Errors:** `401 invalid_challenge` / `invalid_mfa_code`, `403`, `422`, `429 rate_limited`, `503`.

### 3.5 `POST /api/v1/auth/mfa/verify`
- **Auth:** Valid unconsumed, unrevoked, unexpired `auth_challenges` cookie with `purpose = "mfa_verify"`.
- **CSRF:** `Pre-auth CSRF` (`Origin`/`Referer` + `Sec-Fetch-Site` + pre-auth `X-CSRF-Token`).
- **Rate Limiting:** `mfa_verify` bucket + challenge `max_attempts = 5`.
- **Request:**
  ```json
  {
    "code": "654321"
  }
  ```
- **Response (`200 OK`):**
  ```json
  {
    "status": "authenticated",
    "session": {
      "id": "00000000-0000-0000-0000-000000000011",
      "device_label": "Safari on iOS",
      "idle_expires_at": "2026-12-18T12:30:00Z",
      "absolute_expires_at": "2026-12-19T12:00:00Z"
    }
  }
  ```
- **Security Notes & Transaction Guarantee:** Single atomic transaction locks `auth_challenges` and `auth_totp_credentials` (`FOR UPDATE`), rejects any TOTP code with `matched_step <= COALESCE(last_used_step, -1)`, updates `last_used_step`, atomically consumes `auth_challenges` (`WHERE consumed_at IS NULL AND revoked_at IS NULL AND expires_at > now() AND attempt_count < max_attempts RETURNING id`), enforces `max 10` active sessions (evicting oldest if at cap), creates a fresh rotated `auth_sessions` row + `csrf_token`, and updates `users.last_login_at`. Concurrent submissions of the same challenge serialize; only one can promote to a session and the other rolls back with `401 invalid_challenge`. Clears `__Host-vf_challenge` (`Path=/`, no `Domain`) and sets `__Host-vf_session`.
- **Expected Errors:** `401 invalid_challenge` / `invalid_mfa_code`, `403`, `422`, `429 rate_limited`, `503`.

### 3.6 `POST /api/v1/auth/mfa/recovery`
- **Auth:** Valid unconsumed, unrevoked, unexpired `auth_challenges` cookie with `purpose = "mfa_verify"`.
- **CSRF:** `Pre-auth CSRF` (`Origin`/`Referer` + `Sec-Fetch-Site` + pre-auth `X-CSRF-Token`).
- **Rate Limiting:** `recovery_verify` bucket + challenge `max_attempts = 5`.
- **Request:**
  ```json
  {
    "recovery_code": "EXMP-0001-AAAA"
  }
  ```
- **Response (`200 OK`):**
  ```json
  {
    "status": "authenticated",
    "remaining_recovery_codes": 9,
    "session": {
      "id": "00000000-0000-0000-0000-000000000012",
      "device_label": "Chrome on Android",
      "idle_expires_at": "2026-12-18T12:30:00Z",
      "absolute_expires_at": "2026-12-19T12:00:00Z"
    }
  }
  ```
- **Security Notes & Transaction Guarantee:** Inside one atomic transaction: consumes one unused recovery code via `UPDATE auth_recovery_codes SET used_at = now() WHERE user_id = :u AND code_digest = :d AND used_at IS NULL AND revoked_at IS NULL RETURNING id` AND atomically consumes `auth_challenges` (`WHERE ... consumed_at IS NULL AND revoked_at IS NULL AND expires_at > now() RETURNING id`). If either update affects zero rows, rolls back completely (`401`) so neither the recovery code nor the challenge can be double-spent or promote two sessions. Enforces `max 10` active sessions, creates a rotated `auth_sessions` row, clears `__Host-vf_challenge` (`Path=/`, no `Domain`), sets `__Host-vf_session`, and logs `auth.recovery_code_used`.
- **Expected Errors:** `401 invalid_challenge` / `invalid_mfa_code`, `403`, `422`, `429 rate_limited`, `503`.

### 3.7 `GET /api/v1/auth/me`
- **Auth:** Full active authenticated session (`__Host-vf_session`).
- **CSRF:** Not required (`GET`).
- **Response (`200 OK`):**
  ```json
  {
    "id": "00000000-0000-0000-0000-000000000001",
    "email": "admin@example.invalid",
    "is_active": true,
    "mfa_enabled": true,
    "remaining_recovery_codes": 9,
    "last_login_at": "2026-12-18T12:00:00Z"
  }
  ```
- **Expected Errors:** `401 unauthenticated` / `session_expired`, `503 auth_unavailable`.

### 3.8 `GET /api/v1/auth/session`
- **Auth:** Full active authenticated session.
- **CSRF:** Not required (`GET`).
- **Idle Behavior:** **Server-classified non-extending route** (`allow_idle_extension = False`)—never updates `last_activity_at` or `idle_expires_at` regardless of client headers, enabling frontend expiry banners and polling without keeping unattended sessions alive forever.
- **Response (`200 OK`):**
  ```json
  {
    "id": "00000000-0000-0000-0000-000000000011",
    "device_label": "Safari on iOS",
    "ip_prefix": "203.0.113.0/24",
    "created_at": "2026-12-18T12:00:00Z",
    "last_activity_at": "2026-12-18T12:12:00Z",
    "idle_expires_at": "2026-12-18T12:42:00Z",
    "absolute_expires_at": "2026-12-19T12:00:00Z"
  }
  ```
- **Expected Errors:** `401 unauthenticated` / `session_expired`, `503 auth_unavailable`.

### 3.9 `GET /api/v1/auth/sessions`
- **Auth:** Full active authenticated session.
- **CSRF:** Not required (`GET`).
- **Response (`200 OK`):**
  ```json
  {
    "sessions": [
      {
        "id": "00000000-0000-0000-0000-000000000010",
        "device_label": "Chrome on Windows",
        "ip_prefix": "198.51.100.0/24",
        "is_current": true,
        "created_at": "2026-12-18T11:00:00Z",
        "last_activity_at": "2026-12-18T12:10:00Z",
        "idle_expires_at": "2026-12-18T12:40:00Z",
        "absolute_expires_at": "2026-12-19T11:00:00Z"
      },
      {
        "id": "00000000-0000-0000-0000-000000000011",
        "device_label": "Safari on iOS",
        "ip_prefix": "203.0.113.0/24",
        "is_current": false,
        "created_at": "2026-12-18T12:00:00Z",
        "last_activity_at": "2026-12-18T12:12:00Z",
        "idle_expires_at": "2026-12-18T12:42:00Z",
        "absolute_expires_at": "2026-12-19T12:00:00Z"
      }
    ]
  }
  ```
- **Security Notes:** Never returns `token_digest` or `csrf_token`. Filters strictly by `user_id = current_user.id AND revoked_at IS NULL AND idle_expires_at > now() AND absolute_expires_at > now()`.

### 3.10 `DELETE /api/v1/auth/sessions/{session_id}`
- **Auth:** Full active authenticated session.
- **CSRF:** `Session CSRF` (`Origin`/`Referer` + `Sec-Fetch-Site` + `auth_sessions.csrf_token`).
- **Response:** `204 No Content` (if revoking the current session, also clears `__Host-vf_session` with matching `Path=/` & omitted `Domain`).
- **Security Notes:** Scoped strictly by `WHERE id = :session_id AND user_id = :current_user_id`; returns `404` if not found; logs `auth.session_revoked`.

### 3.11 `POST /api/v1/auth/logout`
- **Auth:** Full active authenticated session.
- **CSRF:** `Session CSRF` (`Origin`/`Referer` + `Sec-Fetch-Site` + `auth_sessions.csrf_token`).
- **Response:** `204 No Content` + expires `__Host-vf_session` cookie (matching `Name`, `Path=/`, omitted `Domain`, `Max-Age=0`).
- **Side Effects:** Revokes **only** the current device's `auth_sessions` row (`revoke_reason = 'logout'`); other devices stay signed in; background workers are unaffected.

### 3.12 `POST /api/v1/auth/logout-all`
- **Auth:** Full active authenticated session.
- **CSRF:** `Session CSRF` (`Origin`/`Referer` + `Sec-Fetch-Site` + `auth_sessions.csrf_token`).
- **Response:** `204 No Content` + expires `__Host-vf_session` cookie (matching `Name`, `Path=/`, omitted `Domain`, `Max-Age=0`).
- **Side Effects:** Atomically revokes all active `auth_sessions` rows (`revoke_reason = 'logout_all'`), invalidates all outstanding unconsumed `auth_challenges` (`revoked_at = now()`), and logs `auth.logout_all`. Background workers remain unaffected.

### 3.13 `POST /api/v1/auth/password/change`
- **Auth:** Full active authenticated session + strong reauthentication (current password + fresh TOTP code).
- **CSRF:** `Session CSRF` (`Origin`/`Referer` + `Sec-Fetch-Site` + `auth_sessions.csrf_token`).
- **Rate Limiting:** `login_account` bucket.
- **Request:**
  ```json
  {
    "current_password": "CurrentExamplePassphrase!",
    "new_password": "NewDistinctExamplePassphrase!",
    "totp_code": "123456"
  }
  ```
- **Response (`200 OK`):**
  ```json
  {
    "status": "password_changed",
    "other_sessions_revoked": true
  }
  ```
- **Side Effects & Transaction Guarantee:** Inside a single atomic PostgreSQL transaction: verifies current password + fresh TOTP (advancing `last_used_step`), hashes `new_password` with Argon2id, updates `users.password_hash` + `updated_at = now()`, revokes all other active `auth_sessions` (`revoke_reason = 'password_change'`), invalidates all outstanding unconsumed `auth_challenges` (`revoked_at = now()`), rotates the current session ID (`revoke_reason = 'session_rotated'` + fresh `auth_sessions` row & cookie), preserves active TOTP MFA, and writes `auth.password_changed` to `audit_logs`. Rolls back completely on any failure.
- **Expected Errors:** `401 invalid_credentials` / `invalid_mfa_code`, `403`, `422` (weak password), `429`, `503`.

### 3.14 `POST /api/v1/auth/mfa/recovery-codes/regenerate`
- **Auth:** Full active authenticated session + strong reauthentication (current password + fresh TOTP code). Challenge cookies are **never** accepted.
- **CSRF:** `Session CSRF` (`Origin`/`Referer` + `Sec-Fetch-Site` + `auth_sessions.csrf_token`).
- **Rate Limiting:** `mfa_verify` bucket.
- **Request:**
  ```json
  {
    "current_password": "CurrentExamplePassphrase!",
    "totp_code": "654321"
  }
  ```
- **Response (`200 OK`) — New codes returned ONCE only:**
  ```json
  {
    "recovery_codes": [
      "EXMP-0101-CCCC",
      "EXMP-0102-DDDD"
    ]
  }
  ```
- **Side Effects:** Atomically marks all unused codes in prior batches as `revoked_at = now()`, inserts 10 new digest rows under a new `batch_id`, and logs `auth.recovery_codes_regenerated`.

---

## 4. CLI-Only Administrative Operations (Never Exposed via HTTP)

These operations require direct local or SSH server access and are intentionally excluded from FastAPI routes. All state-changing CLI commands run inside a single PostgreSQL transaction and roll back completely on error:

| CLI Command (Proposed for `VF-011` / `VF-013`) | Purpose & Atomic Guarantees |
| --- | --- |
| `python -m app.cli.auth bootstrap-admin` | Creates the single private administrator interactively (hidden password prompt). Enforces `ux_users_single_admin`, rejects if an admin already exists, writes `admin.bootstrapped` audit log. |
| `python -m app.cli.auth reset-password` | Resets the administrator's Argon2id password interactively. Atomically updates `users.password_hash` + `updated_at`, revokes all active `auth_sessions` (`password_reset`), invalidates all open `auth_challenges` (`revoked_at = now()`) and any abandoned `pending` TOTP rows tied to them, **preserves active TOTP MFA**, and logs `auth.password_reset_cli`. |
| `python -m app.cli.auth reset-mfa` | Emergency recovery when both authenticator device and recovery codes are lost. Atomically: (1) disables all existing `active` and `pending` `auth_totp_credentials` (`disabled_at = now()`, `enrollment_challenge_id = NULL`), (2) revokes all unused `auth_recovery_codes`, (3) revokes all active `auth_sessions` (`mfa_recovery`), (4) invalidates all outstanding `auth_challenges` (`revoked_at = now()`), (5) requires fresh mandatory TOTP enrollment on next login, and (6) logs sanitized `auth.mfa_reset_cli`. |
| `python -m app.cli.auth rotate-totp-key` | Re-encrypts active `auth_totp_credentials.secret_ciphertext` under `TOTP_ACTIVE_KEY_VERSION` from `TOTP_ENCRYPTION_KEYS` (`key_version`) without disrupting authenticator apps. |
| `python -m app.cli.auth revoke-all-sessions` | Immediately revokes all active `auth_sessions` (`admin_revoke_all`), invalidates all outstanding `auth_challenges` (`revoked_at = now()`), and logs `auth.sessions_revoked_cli` from the host shell during an incident (background workers unaffected). |

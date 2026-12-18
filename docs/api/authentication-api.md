# ViralFlow Authentication API Contract

> **Status:** Proposed versioned FastAPI contract (`VF-009` — **designed, not yet implemented**). Endpoints are scheduled for implementation across `VF-012`, `VF-013`, and `VF-014`. All examples below use strictly fictional, non-sensitive placeholder values. See [Authentication Architecture](../architecture/authentication-design.md) and [Authentication Threat Model](../architecture/authentication-threat-model.md).

## 1. Global Conventions, Cookies & Headers

- **Base Prefix:** `/api/v1/auth`
- **Transport:** HTTPS required in deployed environments (terminated by Caddy reverse proxy); `127.0.0.1` HTTP permitted strictly in `APP_ENV=development`.
- **Caching:** Every `/api/v1/auth/*` response **must** include `Cache-Control: no-store` and `Pragma: no-cache` so browsers, proxies, and future PWA service workers never cache authentication payloads.
- **Cookies:**
  - **Session cookie:** `__Host-vf_session` (HTTPS/production) or `vf_session` (local HTTP dev) — `HttpOnly`, `Secure` (HTTPS), `SameSite=Lax`, `Path=/`, opaque 256-bit random token (never exposed in JSON bodies or logs).
  - **MFA Challenge cookie:** `__Host-vf_challenge` (HTTPS/production) or `vf_challenge` (local HTTP dev) — `HttpOnly`, `Secure` (HTTPS), `SameSite=Strict`, `Path=/api/v1/auth`, `Max-Age=300`.
  - **Pre-login CSRF cookie:** `__Host-vf_csrf` (HTTPS/production) or `vf_csrf` (local HTTP dev) — `HttpOnly=False` (or readable via `GET /api/v1/auth/csrf`), `Secure` (HTTPS), `SameSite=Lax`, `Path=/`.
- **CSRF & Origin Enforcement:** All state-changing methods (`POST`, `PUT`, `PATCH`, `DELETE`) require:
  1. `Origin` header (or `Referer` fallback) matching configured `TRUSTED_ORIGINS`.
  2. `X-CSRF-Token` header matching the active session's `csrf_token` (when authenticated) or signed pre-login CSRF cookie (for `/login` and `/mfa/*`).
- **Polling Non-Extension:** `GET /api/v1/auth/session` and any read-only route carrying `X-ViralFlow-Background-Poll: 1` validate the session **without** extending `last_activity_at` or `idle_expires_at`.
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

| Method | Path | Auth Required | CSRF Required | Rate Limit Scope | Purpose |
| --- | --- | --- | --- | --- | --- |
| `GET` | `/api/v1/auth/csrf` | None / Session | No | General | Issue or return CSRF token |
| `POST` | `/api/v1/auth/login` | None | Yes | `login_account`, `login_ip` | Verify email + password; start MFA challenge |
| `POST` | `/api/v1/auth/mfa/enroll` | `mfa_enroll` challenge | Yes | `mfa_verify` | Provision pending TOTP secret & `otpauth://` URI |
| `POST` | `/api/v1/auth/mfa/enroll/confirm` | `mfa_enroll` challenge | Yes | `mfa_verify` | Confirm TOTP code, return recovery codes once, issue session |
| `POST` | `/api/v1/auth/mfa/verify` | `mfa_verify` challenge | Yes | `mfa_verify` | Verify TOTP code and promote to full session |
| `POST` | `/api/v1/auth/mfa/recovery` | `mfa_verify` challenge | Yes | `recovery_verify` | Consume single-use recovery code and promote to full session |
| `GET` | `/api/v1/auth/me` | Full session | No | General | Return current administrator profile & MFA status |
| `GET` | `/api/v1/auth/session` | Full session | No | General (non-extending) | Return current session expiry metadata without extending idle timeout |
| `GET` | `/api/v1/auth/sessions` | Full session | No | General | List all active device sessions for the administrator |
| `DELETE` | `/api/v1/auth/sessions/{session_id}` | Full session | Yes | General | Revoke a specific device session remotely |
| `POST` | `/api/v1/auth/logout` | Full session | Yes | General | Revoke current device session only |
| `POST` | `/api/v1/auth/logout-all` | Full session | Yes | General | Revoke all active sessions across all devices |
| `POST` | `/api/v1/auth/password/change` | Full session + reauth | Yes | `login_account` | Change password (requires current password + fresh TOTP) |
| `POST` | `/api/v1/auth/mfa/recovery-codes/regenerate` | Full session + reauth | Yes | `mfa_verify` | Replace recovery codes (requires current password + fresh TOTP) |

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
- **Security Notes:** When authenticated, returns the session's bound `csrf_token`; when unauthenticated, sets a signed pre-login CSRF cookie and returns the corresponding token. `Cache-Control: no-store`.

### 3.2 `POST /api/v1/auth/login`
- **Auth:** None (clears any stale challenge cookie).
- **CSRF:** Required (`Origin` + pre-login `X-CSRF-Token`).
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
  *(Returns `"status": "mfa_enrollment_required"` on first login when no active TOTP credential exists.)*
- **Side Effects:** Sets `__Host-vf_challenge` (`HttpOnly`, `Secure`, `SameSite=Strict`, `Path=/api/v1/auth`, `Max-Age=300`).
- **Expected Errors:** `401 invalid_credentials` (identical body and constant-time dummy hash for unknown email, wrong password, or inactive account), `403 csrf_failed` / `origin_not_allowed`, `422`, `429 rate_limited`, `503 auth_unavailable`.

### 3.3 `POST /api/v1/auth/mfa/enroll`
- **Auth:** Valid unconsumed `auth_challenges` cookie with `purpose = "mfa_enroll"`.
- **CSRF:** Required (`Origin` + `X-CSRF-Token`).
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
- **Security Notes:** Replaces any prior unconfirmed `pending` TOTP row for the user; stores only AES-256-GCM ciphertext in `auth_totp_credentials`; never logs the provisioning URI or Base32 key; `manual_entry_key` supports mobile users enrolling on the same phone.
- **Expected Errors:** `401 invalid_challenge`, `403 csrf_failed`, `409 mfa_already_active`, `429 rate_limited`, `503 auth_unavailable`.

### 3.4 `POST /api/v1/auth/mfa/enroll/confirm`
- **Auth:** Valid `auth_challenges` cookie with `purpose = "mfa_enroll"` and existing `pending` `auth_totp_credentials`.
- **CSRF:** Required (`Origin` + `X-CSRF-Token`).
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
- **Side Effects:** Atomically marks `auth_totp_credentials.status = 'active'`, records `last_used_step`, stores 10 recovery code digests in `auth_recovery_codes`, consumes `auth_challenges`, clears `__Host-vf_challenge`, creates a rotated `auth_sessions` row, sets `__Host-vf_session`, and logs `auth.mfa_enrolled` + `auth.login_succeeded`.
- **Expected Errors:** `401 invalid_challenge` / `invalid_mfa_code`, `403`, `422`, `429 rate_limited`, `503`.

### 3.5 `POST /api/v1/auth/mfa/verify`
- **Auth:** Valid unconsumed `auth_challenges` cookie with `purpose = "mfa_verify"`.
- **CSRF:** Required (`Origin` + `X-CSRF-Token`).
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
- **Security Notes:** Locks `auth_totp_credentials` (`FOR UPDATE`), rejects any TOTP code whose timestep `<= last_used_step` (replay protection), consumes `auth_challenges`, rotates session ID by creating a fresh `auth_sessions` row, clears challenge cookie, and sets `__Host-vf_session`.
- **Expected Errors:** `401 invalid_challenge` / `invalid_mfa_code`, `403`, `422`, `429 rate_limited`, `503`.

### 3.6 `POST /api/v1/auth/mfa/recovery`
- **Auth:** Valid unconsumed `auth_challenges` cookie with `purpose = "mfa_verify"`.
- **CSRF:** Required (`Origin` + `X-CSRF-Token`).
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
- **Security Notes:** Atomically consumes one unused recovery code via `UPDATE ... WHERE used_at IS NULL AND revoked_at IS NULL RETURNING id`, prevents concurrent reuse, rotates session ID, logs `auth.recovery_code_used`.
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
- **Idle Behavior:** **Explicitly non-extending**—does not update `last_activity_at` or `idle_expires_at`, enabling frontend expiry banners and polling without keeping unattended sessions alive forever.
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
- **CSRF:** Required (`Origin` + `X-CSRF-Token`).
- **Response:** `204 No Content` (if revoking the current session, also clears `__Host-vf_session`).
- **Security Notes:** Scoped strictly by `WHERE id = :session_id AND user_id = :current_user_id`; returns `404` if not found; logs `auth.session_revoked`.

### 3.11 `POST /api/v1/auth/logout`
- **Auth:** Full active authenticated session.
- **CSRF:** Required (`Origin` + `X-CSRF-Token`).
- **Response:** `204 No Content` + expires `__Host-vf_session` cookie.
- **Side Effects:** Revokes **only** the current device's `auth_sessions` row (`revoke_reason = 'logout'`); other devices stay signed in; background workers are unaffected.

### 3.12 `POST /api/v1/auth/logout-all`
- **Auth:** Full active authenticated session.
- **CSRF:** Required (`Origin` + `X-CSRF-Token`).
- **Response:** `204 No Content` + expires `__Host-vf_session` cookie.
- **Side Effects:** Atomically revokes all active `auth_sessions` rows for the administrator (`revoke_reason = 'logout_all'`) and logs `auth.logout_all`.

### 3.13 `POST /api/v1/auth/password/change`
- **Auth:** Full active authenticated session + strong reauthentication (current password + fresh TOTP code).
- **CSRF:** Required (`Origin` + `X-CSRF-Token`).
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
- **Side Effects:** Validates password policy, hashes `new_password` with Argon2id, updates `users.password_hash`, rotates the current session ID, revokes all other active device sessions (`revoke_reason = 'password_change'`), keeps TOTP MFA active, and writes `auth.password_changed` to `audit_logs`.
- **Expected Errors:** `401 invalid_credentials` / `invalid_mfa_code`, `403`, `422` (weak password), `429`, `503`.

### 3.14 `POST /api/v1/auth/mfa/recovery-codes/regenerate`
- **Auth:** Full active authenticated session + strong reauthentication (current password + fresh TOTP code).
- **CSRF:** Required (`Origin` + `X-CSRF-Token`).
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

These operations require direct local or SSH server access and are intentionally excluded from FastAPI routes:

| CLI Command (Proposed for `VF-011` / `VF-013`) | Purpose & Guarantees |
| --- | --- |
| `python -m app.cli.auth bootstrap-admin` | Creates the single private administrator interactively (hidden password prompt). Enforces `ux_users_single_admin`, rejects if an admin already exists, writes `admin.bootstrapped` audit log. |
| `python -m app.cli.auth reset-password` | Resets the administrator's Argon2id password interactively. Atomically revokes all active `auth_sessions` and open `auth_challenges`, **never disables TOTP MFA**, and logs `auth.password_reset_cli`. |
| `python -m app.cli.auth reset-mfa` | Emergency recovery when both authenticator device and recovery codes are lost. Disables `auth_totp_credentials`, revokes unused `auth_recovery_codes` and all active `auth_sessions`, logs `auth.mfa_reset_cli`, and forces fresh TOTP enrollment on next login. |
| `python -m app.cli.auth rotate-totp-key` | Re-encrypts active `auth_totp_credentials.secret_ciphertext` under `TOTP_ACTIVE_KEY_VERSION` without disrupting authenticator apps. |
| `python -m app.cli.auth revoke-all-sessions` | Immediately invalidates all active sessions across all devices from the host shell during an incident. |

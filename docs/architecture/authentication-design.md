# ViralFlow Authentication & Access Control Architecture

> **Status:** Backend implemented & verified (`VF-009` design; `VF-010`–`VF-016` backend implementation). Authentication/audit ORM models (`41b22b63caf2`, applied with zero drift to Neon dev), Argon2id hashing, multi-device sessions, TOTP MFA + AES-256-GCM encryption + recovery codes, all 14 `/api/v1/auth/*` endpoints, CSRF/CORS/Origin/proxy defenses, PostgreSQL progressive rate limiting, channel-ownership authorization, CLI management commands, PostgreSQL 17 concurrency CI, and Linux ARM64 runtime CI are complete. Interactive administrator bootstrap, frontend dashboard UI, and AWS EC2 production deployment remain pending. See [Authentication API Contract](../api/authentication-api.md), [Authentication Threat Model](authentication-threat-model.md), [Authentication Operations Runbook](../deployment/authentication-operations.md), [Database Design](database-design.md), and [ADR-0002: Authentication Architecture](../decisions/0002-authentication-architecture.md).

## 1. Purpose & Scope

This document defines the authentication, multi-device server-side session management, mandatory TOTP two-factor authentication (2FA), recovery, CSRF protection, rate-limiting, and authorization architecture for **ViralFlow**.

ViralFlow is a private, single-administrator, AI-assisted short-form video creation, scheduling, publishing, and analytics platform launching with **TwistLoop** on YouTube Shorts and Facebook Reels and designed to host additional independent channels later. The administrator manages and monitors the platform remotely from both desktop and mobile browsers while background automation runs continuously on a resource-constrained host (~2 vCPUs, 2 GiB RAM).

### In Scope (`VF-009` Architecture)
- Private single-administrator authentication and CLI bootstrap/recovery lifecycle.
- Argon2id password hashing and resource-bounded verification.
- PostgreSQL-backed, multi-device, opaque server-side sessions with secure browser cookies.
- Mandatory RFC 6238 TOTP 2FA, authenticated encryption at rest for TOTP secrets, and single-use recovery codes.
- Defense-in-depth HTTP security controls (CSRF, trusted origins/CORS, progressive rate limiting, trusted proxy header handling, security auditing).
- Strict isolation between administrator browser sessions and autonomous background workers.

### Explicit Non-Goals
- Public user registration, self-service signup, invitations, or multi-administrator accounts.
- Role-based access control (RBAC), organization hierarchies, or multi-tenant workspace management.
- External identity providers or Google OAuth for administrator login (Google/Meta OAuth is strictly for publishing destinations in `social_accounts`).
- Public "forgot password" or email-based reset endpoints, SMS OTP, or paid third-party authentication services.
- Redis or separate external session/cache brokers.
- Native mobile applications or frontend UI implementation during `VF-009`.

---

## 2. Functional & Non-Functional Requirements

### Functional Requirements
1. **Single Private Administrator:** Exactly one active administrator account exists in `users`, provisioned via an explicit local/server CLI command and capable of owning multiple independent editorial channels.
2. **Two-Factor Login:** Every interactive sign-in requires valid email + password followed by a valid TOTP code (or a single-use recovery code). First-time login forces TOTP enrollment and confirmation before issuing a full session.
3. **Concurrent Multi-Device Sessions:** The administrator can stay signed in concurrently on a laptop and a mobile phone, view active sessions, revoke a lost/stolen device remotely, log out of the current device only, or log out of all devices at once.
4. **Controlled Recovery:** Password reset and emergency MFA reset (when both authenticator and recovery codes are lost) occur strictly via authenticated server-side CLI commands.
5. **Autonomous Background Execution:** Scheduled video generation, rendering, publishing, reconciliation, and analytics continue uninterrupted when the administrator logs out, closes the browser, or lets sessions expire.

### Non-Functional Requirements
- **Resource Budget:** Compatible with ~2 vCPUs and 2 GiB RAM on AWS EC2 Linux ARM64 alongside PostgreSQL, FastAPI, and one FFmpeg renderer—no Redis, no external mail server, and bounded Argon2id memory concurrency.
- **Zero Out-of-Pocket Cost:** Uses open-source Python libraries and the existing PostgreSQL 17 datastore.
- **Fail-Closed Availability:** Protected API routes deny access (`401`/`503`) if PostgreSQL session storage or encryption key configuration is unavailable; `/health` remains independent.
- **Mobile Resilience:** Sessions are never bound rigidly to volatile cellular IP addresses; responsive web and future PWA ergonomics are first-class constraints.

---

## 3. Approved Architecture Decisions & Trust Boundaries

| Boundary / Area | Approved Design Decision |
| --- | --- |
| **Administrator Cardinality** | Single private administrator enforced at the PostgreSQL layer via an additive constant-expression unique index (`ux_users_single_admin`) without modifying applied migration `c6706b1eb6ae`. |
| **Password Hashing** | Argon2id with EC2-safe baseline (`19 MiB` memory, `t=2`, `p=1`, configurable) and bounded in-process concurrency semaphore (`max_concurrent_hashes = 2`). |
| **Session Mechanism** | PostgreSQL-backed opaque 256-bit tokens stored strictly as SHA-256 digests (`auth_sessions.token_digest`), delivered via `HttpOnly`, `Secure` (HTTPS), `SameSite=Lax` cookies (`__Host-vf_session`). Never stored in `localStorage` or `sessionStorage`. |
| **Session Lifetimes & Capacity** | Server-enforced **30-minute idle timeout** and **24-hour absolute lifetime** (both configurable; `idle_expires_at <= absolute_expires_at` enforced in SQL and DB `CHECK`). Throttled `last_activity_at` writes (at most once per 60s). **Maximum 10 concurrent active sessions** across desktop and mobile devices (oldest active session evicted atomically at cap). Server-classified non-extending polling routes never extend idle timeout. |
| **MFA Enforcement** | Mandatory RFC 6238 TOTP (6 digits, 30s period, ±1 step skew window) with atomic replay protection (`last_used_step`), AEAD encryption at rest (`key_version` + external `TOTP_ENCRYPTION_KEYS`), pending enrollment bound to its exact `mfa_enroll` challenge (`enrollment_challenge_id`), and 10 single-use hashed recovery codes. Password-only login creates only a 5-minute restricted `auth_challenges` record (`__Host-vf_challenge`, `Path=/`, `SameSite=Strict`, accepted exclusively by MFA challenge handlers)—never an `auth_sessions` record. |
| **CSRF & Origin Defense** | Strict `Origin`/`Referer` + `Sec-Fetch-Site` validation against configured `TRUSTED_ORIGINS` paired with explicit CSRF tokens: **pre-authentication** HMAC-signed double-submit cookie (`__Host-vf_csrf`) strictly for the 5 pre-auth endpoints (`/login`, `/mfa/enroll`, `/mfa/enroll/confirm`, `/mfa/verify`, `/mfa/recovery`), and **authenticated** server-side session-bound synchronizer token (`auth_sessions.csrf_token`) for all authenticated state-changing endpoints (including `/logout`, `/logout-all`, `DELETE /sessions/{session_id}`, `/password/change`, and `/mfa/recovery-codes/regenerate`). |
| **Rate Limiting** | PostgreSQL-backed progressive throttling (`auth_rate_limits`) keyed by HMAC-hashed account identifier and trusted-proxy client IP; automatic window expiry prevents permanent administrator lockout. |
| **Audit Trail** | Reuses the planned `audit_logs` table (pulled forward into `VF-010`) with sanitized structured `details` JSONB and zero secrets in database rows or console logs. |

### Authentication Trust Boundaries
1. **Untrusted Internet / Browser Client:** All HTTP headers (`Origin`, `X-Forwarded-For`, cookies, request bodies) are untrusted until validated. Client storage is never trusted for session validity or authorization.
2. **Trusted Reverse Proxy (Caddy on EC2):** Terminates public TLS, sets forwarding headers, and forwards over private loopback/Docker network to FastAPI. FastAPI accepts `X-Forwarded-For` / `X-Forwarded-Proto` **only** when the peer IP belongs to explicitly configured `TRUSTED_PROXIES`.
3. **FastAPI Control Plane (`backend/`):** Owns password verification, TOTP decryption/verification, session issuance/rotation/revocation, CSRF verification, rate limiting, channel-ownership authorization, and audit writing.
4. **PostgreSQL 17 Datastore:** Authoritative store for `users`, `auth_sessions`, `auth_challenges`, `auth_totp_credentials`, `auth_recovery_codes`, `auth_rate_limits`, and `audit_logs`. Holds only hashes, digests, and AEAD ciphertexts—never raw session tokens, plaintext passwords, or plaintext TOTP secrets.
5. **External Secret Environment (Host / Container Runtime Env):** Supplies `TOTP_ENCRYPTION_KEYS` + `TOTP_ACTIVE_KEY_VERSION` (versioned AEAD keys), `AUTH_CSRF_SECRET` (HMAC signing key for pre-authentication CSRF tokens), `AUTH_HASH_PEPPER` (keyed HMAC secret for rate-limit buckets and recovery code digests), `DATABASE_URL`, and platform OAuth secrets—never stored in PostgreSQL or Git.
6. **Autonomous Background Worker (`ai-worker/`):** Authenticates directly to PostgreSQL via its own database credentials and resolves per-channel `social_accounts.credential_ref` server-side; never uses administrator browser cookies or `auth_sessions`.

---

## 4. Single-Administrator Enforcement & Bootstrap Lifecycle

### Database-Level Invariant (Without Rewriting Historical Migrations)
Initial migration `c6706b1eb6ae` already created `users` on the development database and must never be edited retroactively. In `VF-010`, an additive migration will add a PostgreSQL constant-expression unique index:

```sql
CREATE UNIQUE INDEX ux_users_single_admin ON users ((true));
```

Because every row evaluates `(true)` to the same constant key, PostgreSQL's unique B-tree index guarantees atomically that **at most one row can ever exist in `users`**, even if two CLI bootstrap commands execute concurrently. The second concurrent `INSERT` fails deterministically with `SQLSTATE 23505` (`ux_users_single_admin`).

### Administrator Bootstrap Lifecycle
- Triggered exclusively via an explicit server/local CLI command (`python -m app.cli.auth bootstrap-admin`).
- Never runs automatically during FastAPI startup or Alembic migrations; never uses hardcoded or default passwords.
- Normalizes email (`strip()` + lowercase lookup against `ux_users_email_lower`), validates password strength (minimum 14 characters, maximum 128 characters, non-blank, rejects common weak patterns; allows spaces and full Unicode passphrases per NIST SP 800-63B), hashes via Argon2id, inserts the single `users` row, and writes an `admin.bootstrapped` record to `audit_logs`.
- On the administrator's first web login, the absence of an active `auth_totp_credentials` row forces the `mfa_enroll` challenge flow before any full session is granted.

### Diagram 1 — Administrator Bootstrap
```mermaid
sequenceDiagram
    actor Owner as Administrator (SSH / Local Shell)
    participant CLI as Backend Auth CLI
    participant Hasher as Argon2id Hasher
    participant DB as PostgreSQL (users, audit_logs)

    Owner->>CLI: Run bootstrap-admin (interactive hidden password prompt)
    CLI->>CLI: Normalize email & validate password policy
    CLI->>Hasher: Hash password (Argon2id, bounded memory)
    Hasher-->>CLI: Argon2id encoded hash
    CLI->>DB: BEGIN transaction
    CLI->>DB: INSERT INTO users (email, password_hash, is_active=true)
    alt First administrator
        DB-->>CLI: Row inserted (ux_users_single_admin satisfied)
        CLI->>DB: INSERT INTO audit_logs (action='admin.bootstrapped')
        CLI->>DB: COMMIT
        CLI-->>Owner: Bootstrap succeeded (MFA enrollment required on first login)
    else Administrator already exists (or concurrent race)
        DB-->>CLI: SQLSTATE 23505 (ux_users_single_admin)
        CLI->>DB: ROLLBACK
        CLI-->>Owner: Refused: administrator account already exists
    end
```

---

## 5. Password Hashing Strategy

- **Algorithm:** Argon2id (RFC 9106), recommended by OWASP Password Storage Cheat Sheet over bcrypt/PBKDF2 due to resistance against GPU/ASIC memory-hard cracking and side-channel attacks.
- **Proposed EC2-Safe Baseline Parameters (Configurable via `Settings`):**
  - `ARGON2_MEMORY_COST_KIB = 19456` (19 MiB — matches OWASP's recommended minimum Argon2id tier `m=19 MiB, t=2, p=1`)
  - `ARGON2_TIME_COST = 2`
  - `ARGON2_PARALLELISM = 1`
  - `ARGON2_MAX_CONCURRENCY = 2` (in-process semaphore bounding peak simultaneous hashing RAM to ~38 MiB on a 2 GiB host; excess concurrent requests fail fast with `429` or wait briefly within a tight timeout rather than triggering OOM kills)
- **Parameter Calibration Note:** Exact hash latency on the target AWS EC2 Linux ARM64 instance must be measured during deployment benchmarking before tuning parameters upward (e.g., to 46 MiB `t=1`).
- **Timing Side-Channel Protection:** When a login email does not match the administrator account, the backend executes an Argon2id verification against a precomputed dummy hash before returning the same generic `401 Unauthorized` response, mitigating timing-based account enumeration.
- **Transparent Rehash on Login:** If Argon2id parameters are strengthened in configuration later, successful login transparently rehashes the verified password and updates `users.password_hash` + `updated_at = now()`.

---

## 6. Login, Mandatory TOTP MFA & Session Promotion Workflow

No full authenticated session (`auth_sessions`) is ever issued after password verification alone:

1. **Pre-Authentication CSRF Acquisition:** Browser loads login page and obtains a pre-authentication CSRF token (`GET /api/v1/auth/csrf`, setting the HMAC-signed `__Host-vf_csrf` / `vf_csrf` cookie with `Path=/` and returning the token for `X-CSRF-Token`).
2. **Primary Credential Check (`POST /api/v1/auth/login`):**
   - Validates trusted `Origin`/`Referer`, `Sec-Fetch-Site`, and pre-authentication CSRF token.
   - Checks account-scoped and IP-scoped progressive rate limits (`auth_rate_limits`).
   - Looks up `users` by `lower(email)` (trimmed) and verifies Argon2id hash (or dummy hash if missing/inactive).
   - On failure: increments `auth_rate_limits`, writes sanitized `auth.login_failed` to `audit_logs`, returns generic `401 invalid_credentials`.
   - On success: revokes any stale unconsumed challenge referenced by an incoming challenge cookie (`revoked_at = now()`), creates a **5-minute** `auth_challenges` row storing only `SHA-256(challenge_token)` with `purpose = 'mfa_verify'` (if an active TOTP credential exists) or `purpose = 'mfa_enroll'` (first-time setup or after CLI MFA reset), sets the production `__Host-vf_challenge` cookie (`HttpOnly=true`, `Secure=true`, `SameSite=Strict`, `Path=/`, `Max-Age=300`, `Domain` omitted; unprefixed `vf_challenge` with `Secure=false` strictly in local HTTP dev), and returns `{ "status": "mfa_required" | "mfa_enrollment_required", "challenge_expires_at": "..." }`.
   - **Strict Challenge Handler Scoping:** Because `__Host-vf_challenge` must use `Path=/` to satisfy RFC 6265bis `__Host-` prefix rules, FastAPI accepts the challenge cookie **exclusively** inside the four explicitly authorized MFA challenge handlers (`POST /api/v1/auth/mfa/enroll`, `POST /api/v1/auth/mfa/enroll/confirm`, `POST /api/v1/auth/mfa/verify`, `POST /api/v1/auth/mfa/recovery`). Protected API routes ignore/reject challenge cookies and require a valid `auth_sessions` cookie.
3. **Second Factor & Atomic Session Promotion (`POST /api/v1/auth/mfa/verify`, `/api/v1/auth/mfa/recovery`, or `/api/v1/auth/mfa/enroll/confirm`):**
   - Validates trusted `Origin`/`Referer`, `Sec-Fetch-Site`, pre-authentication CSRF token, rate limits, and the `__Host-vf_challenge` cookie digest.
   - **Single Atomic Promotion Transaction:** All state mutations for MFA completion run inside one PostgreSQL transaction; any validation failure, replay conflict, or database error rolls back the entire transaction so no partial session, TOTP state, or consumed challenge is committed:
     1. Lock the `auth_challenges` row (`SELECT ... FOR UPDATE`) and verify `purpose` matches the handler, `consumed_at IS NULL`, `revoked_at IS NULL`, `expires_at > now()`, and `attempt_count < max_attempts`.
     2. For `mfa/enroll`: bind the newly inserted `pending` `auth_totp_credentials` row to the exact challenge via `enrollment_challenge_id = challenge.id` (disabling any prior unconfirmed `pending` row first). For `mfa/enroll/confirm`: lock the `pending` row (`FOR UPDATE`), verify `pending.enrollment_challenge_id == challenge.id` so an unrelated or expired challenge can **never** confirm a pending enrollment, verify the submitted TOTP code, transition `status = 'active'`, set `confirmed_at = now()`, `last_used_step = matched_step`, clear `enrollment_challenge_id = NULL`, and insert 10 recovery code digests.
     3. For `mfa/verify`: lock the `active` `auth_totp_credentials` row (`FOR UPDATE`), decrypt `secret_ciphertext` using the key matching `key_version`, verify RFC 6238 6-digit code within ±1 30-second step (`current_step - 1 .. current_step + 1`), reject if `matched_step <= COALESCE(last_used_step, -1)`, and update `last_used_step = matched_step`.
     4. For `mfa/recovery`: atomically redeem one unused recovery code (`UPDATE auth_recovery_codes SET used_at = now() WHERE user_id = :u AND code_digest = :d AND used_at IS NULL AND revoked_at IS NULL RETURNING id`).
     5. **Atomic Challenge Consumption:** Execute `UPDATE auth_challenges SET consumed_at = now() WHERE id = :cid AND purpose = :expected AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at > now() AND attempt_count < max_attempts RETURNING id`. If zero rows are updated (for example, a concurrent request already consumed or revoked the challenge), roll back the entire transaction and return `401 invalid_challenge`. Two concurrent requests sharing the same challenge cookie can never promote it into two sessions.
     6. **Atomic Concurrent Session Cap (`max 10`) & Session Rotation:** Lock the `users` row (`SELECT id FROM users WHERE id = :u FOR UPDATE`), count currently active sessions (`revoked_at IS NULL AND idle_expires_at > now() AND absolute_expires_at > now()`), and if count `>= 10`, atomically revoke the oldest active session(s) ordered by `(last_activity_at ASC, created_at ASC, id ASC)` with `revoke_reason = 'session_limit_exceeded'` (writing `auth.session_revoked`). Generate a brand-new 256-bit opaque session token (**session ID rotation**) and a fresh 256-bit CSPRNG `csrf_token`, insert `auth_sessions` with `idle_expires_at = now() + interval '30 minutes'` and `absolute_expires_at = now() + interval '24 hours'`, update `users.last_login_at = now()`, and insert `auth.login_succeeded` into `audit_logs`.
     7. Commit, clear `__Host-vf_challenge` using exact matching attributes (`Name`, `Path=/`, `Domain` omitted, `HttpOnly`, `Secure`, `SameSite=Strict`, `Max-Age=0`), and set `__Host-vf_session`.

### Diagram 2 — Password & TOTP Authentication Flow
```mermaid
sequenceDiagram
    actor Admin as Admin Browser (Desktop / Mobile)
    participant API as FastAPI Auth API
    participant Rate as PostgreSQL (auth_rate_limits)
    participant DB as PostgreSQL (users, auth_challenges, auth_totp_credentials, auth_sessions)

    Admin->>API: POST /api/v1/auth/login (email, password, pre-auth X-CSRF-Token)
    API->>API: Validate Origin & pre-auth CSRF token
    API->>Rate: Check account & IP rate limits
    API->>DB: Lookup users by lower(email)
    API->>API: Verify Argon2id hash (or dummy hash)
    alt Invalid credentials or inactive admin
        API->>Rate: Record failure & compute progressive backoff
        API-->>Admin: 401 Generic invalid_credentials
    else Password verified
        API->>DB: INSERT auth_challenges (digest, purpose=mfa_verify|mfa_enroll, TTL=5m)
        API-->>Admin: 200 mfa_required + Set-Cookie(__Host-vf_challenge, Path=/, HttpOnly, Secure, SameSite=Strict, Max-Age=300)
        Admin->>API: POST /api/v1/auth/mfa/verify (totp_code, challenge cookie, pre-auth X-CSRF-Token)
        API->>DB: BEGIN: Lock auth_challenges & auth_totp_credentials (FOR UPDATE)
        API->>API: Decrypt secret_ciphertext (AEAD) & verify step > last_used_step
        alt Invalid, replayed, or expired challenge/TOTP
            API->>DB: ROLLBACK promotion and increment attempt_count & rate limit
            API-->>Admin: 401 invalid_mfa_code / invalid_challenge
        else TOTP verified
            API->>DB: Atomic UPDATE auth_challenges SET consumed_at=now() WHERE unconsumed & unexpired
            API->>DB: Update last_used_step and enforce max 10 active sessions (evict oldest if needed)
            API->>DB: INSERT auth_sessions (rotated 256-bit token_digest + csrf_token, idle 30m, abs 24h)
            API->>DB: UPDATE users.last_login_at & INSERT audit_logs then COMMIT
            API-->>Admin: 200 Authenticated + Clear __Host-vf_challenge (Path=/) + Set-Cookie(__Host-vf_session, Path=/)
        end
    end
```

---

## 7. Session Validation, Activity Throttling & Non-Extending Polling

Every protected endpoint executes a shared FastAPI dependency (`require_authenticated_admin`):
1. Extract `__Host-vf_session` (or `vf_session` in local HTTP dev) cookie (if missing → `401 unauthenticated`). Challenge cookies (`__Host-vf_challenge`) are never accepted here.
2. Compute `SHA-256(raw_token)` and query `auth_sessions JOIN users` where `token_digest = :digest`. If PostgreSQL is unreachable → **fail closed** (`503 auth_unavailable`, never bypass auth).
3. Verify atomically against PostgreSQL `now()`:
   - Row exists and `revoked_at IS NULL`
   - `now() < idle_expires_at` and `now() < absolute_expires_at` (if expired → `401 session_expired`)
   - `users.is_active IS TRUE`
   - Active TOTP credential exists (`auth_totp_credentials.status = 'active'`)
4. For state-changing methods (`POST`, `PUT`, `PATCH`, `DELETE`): validate trusted `Origin`/`Referer`, `Sec-Fetch-Site`, and constant-time match of `X-CSRF-Token` strictly against the authenticated session's `auth_sessions.csrf_token` (pre-login CSRF cookies are never accepted on authenticated routes).
5. **Server-Classified Non-Extending Polling & Atomic Idle Extension:**
   - **Authoritative Server-Side Route Policy (`allow_idle_extension = False`):** Non-interactive polling routes are explicitly classified in backend route definitions so idle-timeout safety **never relies solely on a client-supplied header**. The following routes never extend `last_activity_at` or `idle_expires_at`, even if a client omits any polling header:
     - `GET /api/v1/auth/session` (session status and remaining lifetime checks)
     - Future designated read-only dashboard telemetry/status polling endpoints added in later milestones (e.g., `GET /api/v1/dashboard/status`, `GET /api/v1/jobs/status`, `GET /api/v1/publications/status`)
   - **Optional Client Opt-Out Header:** For other read-only `GET` routes, a client may also send `X-ViralFlow-Background-Poll: 1` to suppress idle extension during automatic background refreshes. The header can only *suppress* extension; it can never force a server-classified non-extending route to extend idle expiry.
   - **Atomic Throttled Activity Extension:** On interactive routes, execute a single guarded update when `now() - last_activity_at >= interval '60 seconds'`:
     ```sql
     UPDATE auth_sessions
        SET last_activity_at = now(),
            idle_expires_at  = LEAST(now() + interval '30 minutes', absolute_expires_at)
      WHERE id = :session_id
        AND revoked_at IS NULL
        AND idle_expires_at > now()
        AND absolute_expires_at > now()
        AND last_activity_at <= now() - interval '60 seconds';
     ```
     This guarantees `idle_expires_at` can never exceed `absolute_expires_at` (also enforced by PostgreSQL `CHECK (idle_expires_at <= absolute_expires_at)`), prevents a racing request from resurrecting a revoked/expired session, and keeps PostgreSQL write amplification minimal on the 2 vCPU EC2 host.

### Diagram 3 — Authenticated Request Validation
```mermaid
flowchart TD
    Req["Incoming HTTP Request"] --> HasCookie{"Session cookie present?<br/>(Challenge cookie ignored)"}
    HasCookie -->|No| R401["401 Unauthorized"]
    HasCookie -->|Yes| Hash["Compute SHA-256(token)"]
    Hash --> Lookup["Query auth_sessions JOIN users"]
    Lookup -->|DB unavailable| R503["503 Service Unavailable (Fail Closed)"]
    Lookup -->|Not found / revoked / expired / inactive| R401
    Lookup -->|Active session & MFA verified| IsMut{"State-changing HTTP method?"}
    IsMut -->|Yes| CsrfCheck{"Trusted Origin + Valid session auth_sessions.csrf_token?"}
    CsrfCheck -->|No| R403["403 Forbidden (CSRF/Origin rejected)"]
    CsrfCheck -->|Yes| Extend["Interactive request: check 60s throttle"]
    IsMut -->|No| RoutePolicy{"Server non-extending poll route<br/>OR X-ViralFlow-Background-Poll: 1?"}
    RoutePolicy -->|Yes| Allow["Authorize & enforce channel ownership"]
    RoutePolicy -->|No| Extend
    Extend -->|">= 60s since last_activity_at"| Touch["Atomic UPDATE last_activity_at & idle_expires_at<br/>(guarded unexpired/unrevoked, capped at absolute)"]
    Extend -->|"< 60s"| Allow
    Touch --> Allow
```

---

## 8. Multi-Device & Mobile Dashboard Design

- **Independent Device Sessions & Concurrency Cap (`max 10`):** Each login from desktop Chrome, iOS Safari, or Android Chrome creates its own `auth_sessions` row with an independent `token_digest`, `csrf_token`, `device_label`, and expiry timestamps (`30m` idle / `24h` absolute). Up to **10 concurrent active sessions** are permitted per administrator; when a new login occurs at the cap, the promotion transaction locks the `users` row (`FOR UPDATE`) and atomically revokes the oldest active session(s) by `(last_activity_at ASC, created_at ASC, id ASC)` with `revoke_reason = 'session_limit_exceeded'` before inserting the new session.
- **No Strict IP Binding:** Mobile networks frequently roam across Wi-Fi and cellular CGNAT IPs. Binding sessions to IP addresses would break mobile monitoring. Instead, security relies on 256-bit `HttpOnly` `Secure` cookies, mandatory TOTP MFA, CSRF protection, and remote session revocation.
- **Device Metadata Minimization:** Store only a sanitized short `device_label` (e.g., `"Chrome on Windows"`, `"Safari on iOS"` parsed with bounded length, never raw verbose user-agent strings) and an optional privacy-minimized IP prefix hint (e.g., `/24` IPv4 or `/48` IPv6) solely to help the administrator recognize sessions in the session list.
- **Mobile & Future PWA Compatibility:**
  - `SameSite=Lax` allows launching the dashboard from a mobile home-screen shortcut or bookmark without losing the session.
  - TOTP enrollment provides both an `otpauth://` QR payload (for desktop-to-phone scanning) and a copyable Base32 manual setup key (for single-device mobile enrollment where the user cannot scan their own phone screen).
  - Future PWA service workers **must never cache** `/api/v1/auth/*` or any authenticated API responses (`Cache-Control: no-store` on all auth responses).
  - Expired sessions return structured `401` responses (`code: "session_expired"`) so mobile/desktop UIs can redirect cleanly to login without losing awareness of why sign-out occurred.

### Diagram 4 — Multi-Device Session Management
```mermaid
flowchart LR
    Laptop["Laptop Browser<br/>Cookie A"] --> API["FastAPI Backend"]
    Phone["Mobile Browser / PWA<br/>Cookie B"] --> API
    API --> S1["auth_sessions Row A<br/>device: Chrome on Windows<br/>idle 30m / abs 24h"]
    API --> S2["auth_sessions Row B<br/>device: Safari on iOS<br/>idle 30m / abs 24h"]
    S1 --> Admin["users (Single Admin)"]
    S2 --> Admin
    Laptop -. "DELETE /sessions/{B}" .-> S2
```

### Diagram 5 — Logout & Session Revocation
```mermaid
sequenceDiagram
    actor Admin as Admin (Desktop or Mobile)
    participant API as FastAPI Auth API
    participant DB as PostgreSQL (auth_sessions, audit_logs)

    alt Current-Device Logout (POST /api/v1/auth/logout)
        Admin->>API: POST /logout (Cookie A + X-CSRF-Token)
        API->>DB: UPDATE auth_sessions SET revoked_at=now(), revoke_reason='logout' WHERE id=A
        API->>DB: INSERT audit_logs (action='auth.logout')
        API-->>Admin: 204 No Content + Expire Cookie A (Device B remains active)
    else Remote Device Revocation (DELETE /api/v1/auth/sessions/{B})
        Admin->>API: DELETE /sessions/B (Cookie A + X-CSRF-Token)
        API->>DB: UPDATE auth_sessions SET revoked_at=now(), revoke_reason='remote_revoke' WHERE id=B AND user_id=admin
        API->>DB: INSERT audit_logs (action='auth.session_revoked')
        API-->>Admin: 204 No Content (Device B rejected on next request)
    else Logout All Devices (POST /api/v1/auth/logout-all)
        Admin->>API: POST /logout-all (Cookie A + session X-CSRF-Token)
        API->>DB: BEGIN: Revoke all active auth_sessions (logout_all) & invalidate open auth_challenges
        API->>DB: INSERT audit_logs (action='auth.logout_all') then COMMIT
        API-->>Admin: 204 No Content + Expire Cookie A (Path=/, no Domain, all devices & challenges revoked)
    end
```

---

## 9. TOTP Encryption at Rest, Key Rotation & Recovery Procedures

### TOTP Secret Protection & Key Rotation
- TOTP Base32 secrets are encrypted in Python using authenticated encryption (`AES-256-GCM`, 96-bit random nonce per encryption, with user ID bound as Associated Authenticated Data `AAD`) before writing `secret_ciphertext` to `auth_totp_credentials`.
- Encryption keys live strictly outside PostgreSQL in runtime environment configuration (`TOTP_ENCRYPTION_KEYS`, a versioned keyring mapping `key_version -> 32-byte key`, e.g., `v1`, `v2`, plus `TOTP_ACTIVE_KEY_VERSION`).
- **Key Rotation:** Add `v2` alongside `v1`, set `TOTP_ACTIVE_KEY_VERSION=v2`, run the CLI re-encryption command (`python -m app.cli.auth rotate-totp-key`), verify all active rows use `key_version='v2'`, then remove `v1` from runtime secrets.

### Recovery & Credential-Lifecycle Procedures (Atomic Transaction Guarantees)

All credential and recovery mutations execute inside a single PostgreSQL transaction (locking the single `users` row via `SELECT ... FOR UPDATE` where needed to serialize concurrent logins/challenges). Any failure rolls back the entire transaction cleanly with zero partial state committed:

1. **Single-Use Recovery Codes (`POST /api/v1/auth/mfa/recovery`):** 10 high-entropy codes (e.g., `XXXX-XXXX-XXXX` from 64+ bits of CSPRNG entropy) are shown **once** after TOTP enrollment confirmation or explicit regeneration (which requires current password + fresh TOTP code + session CSRF and atomically revokes all unused codes from prior batches). Only keyed HMAC-SHA256 digests (`AUTH_HASH_PEPPER`) are persisted in `auth_recovery_codes`. Redemption atomically consumes both the recovery code (`used_at = now() WHERE used_at IS NULL AND revoked_at IS NULL`) and the `auth_challenges` row (`consumed_at = now() WHERE consumed_at IS NULL AND revoked_at IS NULL AND expires_at > now()`) in one transaction; concurrent submissions of the same recovery code or challenge roll back cleanly with `401`.
2. **CLI Password Reset (`python -m app.cli.auth reset-password`):** In a single atomic transaction:
   - Updates `users.password_hash` and `users.updated_at = now()`.
   - Revokes all active `auth_sessions` (`revoked_at = now()`, `revoke_reason = 'password_reset'`).
   - Invalidates all outstanding unconsumed `auth_challenges` (`revoked_at = now() WHERE consumed_at IS NULL AND revoked_at IS NULL`) and disables any abandoned `pending` `auth_totp_credentials` bound to those invalidated challenges (`status = 'disabled'`, `disabled_at = now()`, `enrollment_challenge_id = NULL`).
   - **Preserves active `auth_totp_credentials`** (never silently disables MFA).
   - Writes sanitized `auth.password_reset_cli` to `audit_logs`.
3. **Web Password Change (`POST /api/v1/auth/password/change`):** After verifying current password + fresh TOTP (advancing `last_used_step` under row lock) + session-bound CSRF, executes in a single atomic transaction:
   - Updates `users.password_hash` and `users.updated_at = now()`.
   - Revokes all other active `auth_sessions` (`revoke_reason = 'password_change'`).
   - Invalidates all outstanding unconsumed `auth_challenges` (`revoked_at = now()`) so any in-flight challenge created using the old password cannot subsequently complete MFA.
   - Rotates the current device's session ID (`revoke_reason = 'session_rotated'` on old row + fresh `auth_sessions` row and cookie).
   - Preserves active `auth_totp_credentials` and writes `auth.password_changed` to `audit_logs`.
4. **CLI Emergency MFA Recovery (`python -m app.cli.auth reset-mfa`):** Used only if the administrator loses both their authenticator device and all recovery codes. Requires authenticated host/SSH access and executes atomically in a single PostgreSQL transaction:
   1. Disables all existing `active` and `pending` `auth_totp_credentials` rows (`status = 'disabled'`, `disabled_at = now()`, `enrollment_challenge_id = NULL`, `updated_at = now()`).
   2. Revokes all unused `auth_recovery_codes` (`revoked_at = now() WHERE used_at IS NULL AND revoked_at IS NULL`).
   3. Revokes all active `auth_sessions` (`revoked_at = now()`, `revoke_reason = 'mfa_recovery' WHERE revoked_at IS NULL`).
   4. Invalidates all outstanding unconsumed `auth_challenges` (`revoked_at = now() WHERE consumed_at IS NULL AND revoked_at IS NULL`).
   5. Forces fresh mandatory TOTP enrollment (`purpose = 'mfa_enroll'`) on the next login before any full session can be issued.
   6. Records a sanitized `auth.mfa_reset_cli` event in `audit_logs`.
5. **CLI Emergency Global Session Revocation (`python -m app.cli.auth revoke-all-sessions`):** In a single atomic transaction, revokes all active `auth_sessions` (`revoke_reason = 'admin_revoke_all'`), invalidates all outstanding `auth_challenges` (`revoked_at = now()`), and records `auth.sessions_revoked_cli` in `audit_logs`. Background `ai-worker` operations remain unaffected.

### Diagram 6 — Administrator Recovery Flows
```mermaid
flowchart TD
    Loss{"What was lost?"}
    Loss -->|"Authenticator device<br/>(has recovery code)"| WebRec["Web Login: Password -> POST /mfa/recovery"]
    WebRec --> Consume["Atomic TX: consume recovery code & auth_challenges"]
    Consume --> FullSess["Rotate & issue auth_sessions + warn remaining count"]
    Loss -->|"Password forgotten<br/>(has server SSH access)"| CliPw["CLI: reset-password"]
    CliPw --> UpdateHash["Atomic TX: update Argon2id hash + revoke all sessions<br/>+ invalidate open challenges (keep active TOTP)"]
    Loss -->|"Both authenticator &<br/>recovery codes lost"| CliMfa["CLI: reset-mfa"]
    CliMfa --> DisableMfa["Atomic TX: disable active/pending TOTP + revoke recovery codes<br/>+ revoke all sessions + invalidate open challenges + audit log"]
    DisableMfa --> ForceEnroll["Next login forces fresh mfa_enroll before full session"]
```

---

## 10. CSRF, CORS, Rate Limiting, Proxy Headers & Audit Events

- **Cookie Configuration (Strict RFC 6265bis `__Host-` Prefix Compliance):**
  - All production HTTPS cookies use the `__Host-` prefix and **must** set `Secure=true`, `Path=/`, and **omit** `Domain` (browser cookie-prefix rules reject `__Host-` cookies with any other `Path` or with a `Domain` attribute):
    - **Session:** `__Host-vf_session` — `HttpOnly=true`, `Secure=true`, `SameSite=Lax`, `Path=/`, `Domain` omitted.
    - **MFA Challenge:** `__Host-vf_challenge` — `HttpOnly=true`, `Secure=true`, `SameSite=Strict`, `Path=/`, `Max-Age=300`, `Domain` omitted. Accepted **exclusively** by `POST /api/v1/auth/mfa/enroll`, `POST /api/v1/auth/mfa/enroll/confirm`, `POST /api/v1/auth/mfa/verify`, and `POST /api/v1/auth/mfa/recovery`; never authorizes protected routes.
    - **Pre-Auth CSRF:** `__Host-vf_csrf` — `HttpOnly=false` (paired with `GET /api/v1/auth/csrf`), `Secure=true`, `SameSite=Lax`, `Path=/`, `Domain` omitted.
  - **Local HTTP Development (`APP_ENV=development` on `127.0.0.1`/`localhost` only):** Unprefixed `vf_session`, `vf_challenge`, and `vf_csrf` with `Secure=false`, `Path=/`, and `Domain` omitted (`Secure=false` is strictly rejected by startup validation when `APP_ENV=production`).
  - **Cookie Deletion:** Clearing any cookie always emits matching `Name`, `Path=/`, `Domain` (omitted), `Secure`, `HttpOnly`, and `SameSite` attributes with `Max-Age=0`.
- **CSRF Defense Boundaries (Pre-Authentication vs. Authenticated):**
  - Every state-changing request (`POST`, `PUT`, `PATCH`, `DELETE`) requires matching `Origin` (or `Referer` fallback) in `TRUSTED_ORIGINS` plus `Sec-Fetch-Site` validation, combined with the appropriate CSRF token mechanism:
    - **Pre-Authentication CSRF (`__Host-vf_csrf` HMAC-signed double-submit cookie signed with `AUTH_CSRF_SECRET` matched in constant time against `X-CSRF-Token`):** Applies **exclusively** to:
      1. `POST /api/v1/auth/login`
      2. `POST /api/v1/auth/mfa/enroll`
      3. `POST /api/v1/auth/mfa/enroll/confirm`
      4. `POST /api/v1/auth/mfa/verify`
      5. `POST /api/v1/auth/mfa/recovery`
    - **Authenticated CSRF (Server-side session-bound 256-bit CSPRNG synchronizer token stored in `auth_sessions.csrf_token` matched in constant time against `X-CSRF-Token`):** Applies to **all** authenticated state-changing endpoints, explicitly including:
      1. `POST /api/v1/auth/logout`
      2. `POST /api/v1/auth/logout-all`
      3. `DELETE /api/v1/auth/sessions/{session_id}`
      4. `POST /api/v1/auth/password/change`
      5. `POST /api/v1/auth/mfa/recovery-codes/regenerate`
      6. All future authenticated domain/control-plane mutations (channels, settings, schedules, videos, publications).
    - Pre-authentication CSRF cookies are never accepted on authenticated endpoints.
- **Restrictive CORS:** Allow credentials **only** for exact origins listed in `TRUSTED_ORIGINS` (never `*`), restricted to explicit methods (`GET`, `POST`, `PUT`, `PATCH`, `DELETE`) and explicit headers (`Content-Type`, `X-CSRF-Token`, `X-ViralFlow-Background-Poll`).
- **PostgreSQL Progressive Rate Limiting (`auth_rate_limits`):**
  - Dual buckets on login: `login_account` (keyed HMAC of normalized email) and `login_ip` (keyed HMAC of trusted client IP).
  - Separate buckets for `mfa_verify` and `recovery_verify`.
  - Progressive cooldowns (e.g., free for first 5 failures in 15m; then 30s, 60s, 5m, capped at 15m max cooldown) returning `429 Too Many Requests` + `Retry-After` header.
  - **Anti-Lockout Guarantee:** Cooldowns always expire automatically (never permanent account lock), and CLI recovery remains unaffected by HTTP rate limits.
- **Trusted Reverse Proxy Headers:** Parse `X-Forwarded-For` / `X-Forwarded-Proto` strictly when `request.client.host` is inside configured `TRUSTED_PROXIES` (e.g., Caddy loopback/private container IP). Untrusted direct clients cannot spoof their source IP.
- **Security Audit Events (Written to `audit_logs` with `channel_id = NULL`):**
  `admin.bootstrapped`, `auth.login_failed`, `auth.login_challenge_created`, `auth.mfa_enrolled`, `auth.mfa_failed`, `auth.recovery_code_used`, `auth.recovery_codes_regenerated`, `auth.login_succeeded`, `auth.logout`, `auth.logout_all`, `auth.session_revoked`, `auth.sessions_revoked_cli`, `auth.password_changed`, `auth.password_reset_cli`, `auth.mfa_reset_cli`, `auth.rate_limited`, `auth.csrf_rejected`.

---

## 11. Background Automation Independence

Administrator browser sessions protect **only** the interactive admin control plane (`/api/v1/*` dashboard routes). Background automation (`ai-worker/` and future schedulers) never relies on administrator cookies or `auth_sessions`:

- **Administrator Auth:** `users` + `auth_sessions` + `auth_totp_credentials` (interactive HTTP control plane).
- **Background Worker Access:** Dedicated PostgreSQL role/connection string (`DATABASE_URL`) polling `jobs` via `FOR UPDATE SKIP LOCKED` and logging automated actions in `audit_logs` with `actor_id = NULL`.
- **Publishing Credentials:** Stored externally and referenced via `social_accounts.credential_ref` (server-side OAuth tokens for YouTube Shorts and Facebook Reels).
- **AI Provider Credentials:** Server-side environment secrets (e.g., `GEMINI_API_KEY`).

### Diagram 7 — Authentication & Background Worker Separation
```mermaid
flowchart TB
    subgraph Interactive["Interactive Control Plane (Session-Gated)"]
        AdminUI["Desktop & Mobile Web Dashboard"] -->|HTTPS + Cookie + CSRF| FastAPI["FastAPI Backend"]
        FastAPI -->|Verify Session & Ownership| AuthDB["PostgreSQL Auth Tables<br/>(users, auth_sessions, auth_totp_credentials)"]
        FastAPI -->|Pause Channel / Enqueue Jobs| DomainDB["PostgreSQL Domain & Queue Tables<br/>(channels, schedules, jobs, publications)"]
    end

    subgraph Autonomous["Autonomous Background Automation (Session-Independent)"]
        Worker["ai-worker Process"] -->|Own DB Connection<br/>No Browser Session| DomainDB
        Worker -->|Resolve credential_ref| ExtSecrets["Server-Side Secret Store<br/>(YouTube/Facebook OAuth, AI API Keys)"]
        Worker -->|Render & Upload| Platforms["YouTube Shorts & Facebook Reels"]
    end
```

---

## 12. Expired Record Cleanup, Failure Handling & Resource Budget

- **Retention & Cleanup:**
  - `auth_sessions`: Periodic lightweight SQL delete (`DELETE FROM auth_sessions WHERE absolute_expires_at < now() - interval '7 days' OR (revoked_at IS NOT NULL AND revoked_at < now() - interval '7 days')`) keeps recent revocation metadata auditable while preventing unbounded growth.
  - `auth_challenges`: First disable any abandoned `pending` `auth_totp_credentials` whose `enrollment_challenge_id` points to an expired/revoked challenge (`status = 'disabled'`, `disabled_at = now()`, `enrollment_challenge_id = NULL`), then delete expired/consumed/revoked `auth_challenges` rows older than 24 hours.
  - `auth_rate_limits`: Delete inactive buckets older than 24 hours.
  - `audit_logs`: Append-only; never auto-deleted.
- **Failure Handling:**
  - PostgreSQL unreachable → Protected endpoints and login fail closed (`503`), `/health` continues returning `200`, `/ready` returns `503`.
  - Missing/invalid `TOTP_ENCRYPTION_KEYS` in production → Fail fast at startup (or fail closed on MFA operations in non-production).
  - Never expose stack traces, SQL queries, raw tokens, ciphertexts, or key versions in client error responses or logs.
- **Resource & Cost Summary:** Zero Redis containers, zero paid IdPs, zero SMS/email fees, bounded Argon2id RAM (~38 MiB ceiling at concurrency 2), throttled session writes (max 1 write/60s/active device).

---

## 13. Testing Strategy & Implementation Roadmap

- **VF-010:** Authentication ORM models (`auth_sessions`, `auth_challenges`, `auth_totp_credentials`, `auth_recovery_codes`, `auth_rate_limits`, `audit_logs`) + single-admin index `ux_users_single_admin` + additive Alembic migration + offline DDL/metadata tests.
- **VF-011:** Argon2id password hashing + concurrency semaphore + CLI `bootstrap-admin` & `reset-password` + unit tests.
- **VF-012:** Opaque session service, cookie handling, multi-device endpoints, idle/absolute timeouts, write throttling, non-extending polling *(not production-ready until VF-013 & VF-014 complete)*.
- **VF-013:** AEAD TOTP encryption + key rotation, RFC 6238 verification with replay protection, enrollment/confirmation, single-use recovery codes, CLI `reset-mfa`.
- **VF-014:** CSRF protection, trusted origins/CORS, trusted proxy IP parsing, PostgreSQL progressive rate limiting, authorization dependencies, security audit logging.
- **VF-015:** End-to-end authentication security regression tests + GitHub Actions CI workflow updates for `feature/authentication-access-control` and extended PostgreSQL 17 migration verification.
- **VF-016:** Owner-authorized development DB migration verification (`alembic upgrade` + `alembic check`), operator runbooks, and final documentation synchronization.

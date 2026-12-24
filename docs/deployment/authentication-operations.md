# Authentication Operations Runbook

Concise operator guide for configuring, bootstrapping, maintaining, and recovering ViralFlow's private single-administrator authentication stack (`VF-010`–`VF-016A`).

> **Important:** Never commit real credentials, database URLs, encryption keys, recovery codes, or `.env` files to Git. All values below are placeholders or offline generation commands only.

## 1. Authentication Environment Configuration

Canonical settings live in `backend/app/core/config.py` and are templated in [backend/.env.example](../../backend/.env.example).

| Variable | Default | Required in Production | Notes |
| --- | --- | --- | --- |
| `APP_ENV` | `development` | Yes (`production`) | Disables `/docs`, `/redoc`, `/openapi.json` and forbids `DEBUG=true`. |
| `DATABASE_URL` | *(empty)* | Yes | PostgreSQL URL (`postgresql+psycopg://...`). Remote hosts require TLS (`?sslmode=require` or `verify-full`). |
| `AUTH_COOKIE_SECURE` | `true` | Yes (`true`) | Enforces `__Host-vf_session`, `__Host-vf_challenge`, `__Host-vf_csrf`. `false` is rejected in `production`/`testing`. |
| `AUTH_CSRF_SECRET` | *(empty)* | Yes (≥32 bytes) | HMAC-SHA256 signing secret for pre-auth double-submit CSRF tokens. |
| `AUTH_HASH_PEPPER` | *(empty)* | Yes (≥32 bytes) | HMAC-SHA256 key for recovery-code digests and `auth_rate_limits` bucket keys. |
| `TOTP_ENCRYPTION_KEYS` | *(empty)* | Yes | Versioned 32-byte AES-256-GCM keyring (`v1:<base64_32b>,v2:<base64_32b>` or JSON object). |
| `TOTP_ACTIVE_KEY_VERSION` | *(empty)* | Yes | Active version key present in `TOTP_ENCRYPTION_KEYS` (e.g. `v1`). |
| `TOTP_ISSUER` | `ViralFlow` | Optional | Issuer label embedded in `otpauth://` QR provisioning URIs. |
| `TRUSTED_ORIGINS` | Dev localhosts | Yes (HTTPS only) | Exact comma-separated frontend origins allowed by CORS and `Origin` checks (never `*`). |
| `TRUSTED_PROXIES` | *(empty)* | Behind Caddy | Comma-separated proxy IPs/CIDRs (e.g. `127.0.0.1/32,::1/128` for local Caddy). Untrusted peers' `X-Forwarded-For` is ignored. |
| `ARGON2_*` | `19456 / 2 / 1 / 2` | Optional | OWASP baseline (`19 MiB`, `t=2`, `p=1`, max `2` concurrent operations per process). |
| `AUTH_SESSION_*` | `1800 / 86400 / 60 / 10` | Optional | 30m idle, 24h absolute, 60s activity write throttle, max 10 active multi-device sessions. |

Missing `AUTH_CSRF_SECRET`, `AUTH_HASH_PEPPER`, or `TOTP_ENCRYPTION_KEYS` causes affected auth endpoints to **fail closed (`503 auth_unavailable`)** rather than bypassing security controls.

## 2. Secure Secret Generation & Storage

Generate fresh cryptographically random values locally or on the target host without saving them to shell history or Git:

```bash
# 256-bit URL-safe secret (use separate generated values for AUTH_CSRF_SECRET and AUTH_HASH_PEPPER)
python -c "import secrets; print(secrets.token_urlsafe(32))"

# 256-bit Base64 AES-256-GCM key for TOTP_ENCRYPTION_KEYS (prefix with version, e.g. v1:<output>)
python -c "import base64, secrets; print(base64.b64encode(secrets.token_bytes(32)).decode('ascii'))"
```

- **Secret separation:** Use distinct random secrets for `AUTH_CSRF_SECRET`, `AUTH_HASH_PEPPER`, and `TOTP_ENCRYPTION_KEYS`.
- **Storage:** Inject via runtime environment files with restricted permissions (`chmod 600`, owned by the service user) or a cloud secret manager—never bake into container images, logs, or repository files.
- **Backup safety:** Store an offline encrypted copy of `TOTP_ENCRYPTION_KEYS` (and `AUTH_HASH_PEPPER`) in a password manager; losing the active TOTP key prevents decrypting enrolled secrets until `reset-mfa` is executed.

## 3. Initial Administrator Setup

ViralFlow enforces a single private administrator (`ux_users_single_admin`) with no public registration endpoint and no password CLI flags or environment variables.

Run from `backend/` in an interactive TTY with `DATABASE_URL` configured:

```bash
python -m app.cli.auth bootstrap-admin
```

1. Enter the administrator email interactively (trimmed and lowercased automatically).
2. Enter and confirm a 14–128 character passphrase via hidden `getpass` input (Spaces and Unicode supported; never pass passwords as CLI arguments).
3. Command atomically inserts the single `users` row (Argon2id hash only) and records `admin.bootstrapped` in `audit_logs`.
4. Repeated runs fail safely without overwriting the existing administrator.

## 4. MFA Enrollment, Password Reset & Emergency Recovery

### First Login & TOTP Enrollment
1. Sign in via `POST /api/v1/auth/login` (returns `mfa_enrollment_required` with a 5-minute `__Host-vf_challenge` cookie; no full session is granted yet).
2. Call `POST /api/v1/auth/mfa/enroll` to receive the `otpauth://` URI (rendered locally as a QR code—no external QR API) and manual Base32 key, and add it to Google Authenticator (or compatible RFC 6238 app).
3. Submit a live 6-digit code to `POST /api/v1/auth/mfa/enroll/confirm`. Store the 10 single-use recovery codes offline immediately—they are returned once and stored strictly as keyed HMAC-SHA256 digests.

### CLI Password Reset (Preserves MFA)
Use when the administrator forgets their password while still possessing their authenticator:

```bash
python -m app.cli.auth reset-password
```

- Atomically updates `users.password_hash`, revokes all active sessions across all devices, invalidates open `auth_challenges`, preserves active TOTP and unused recovery codes, and records `auth.password_reset_cli`.

### CLI Emergency MFA Reset
Use only if both the authenticator device and all single-use recovery codes are lost (works even if `TOTP_ENCRYPTION_KEYS` was lost):

```bash
python -m app.cli.auth reset-mfa
```

- Requires explicit interactive confirmation (`RESET-MFA`).
- Atomically disables active/pending `auth_totp_credentials`, revokes unused `auth_recovery_codes`, revokes all active `auth_sessions` (`mfa_recovery`), invalidates open `auth_challenges`, and records `auth.mfa_reset_cli`.
- On the next valid password login, the administrator is forced through fresh MFA enrollment before gaining dashboard access.

## 5. Encryption Key Rotation & Incident Session Revocation

### Rotating `TOTP_ENCRYPTION_KEYS`
1. Generate a new 32-byte Base64 key (`v2`).
2. Add it alongside the current key in runtime configuration and switch active version:
   - `TOTP_ENCRYPTION_KEYS="v1:<existing_key>,v2:<new_key>"`
   - `TOTP_ACTIVE_KEY_VERSION="v2"`
3. Re-encrypt stored TOTP ciphertexts atomically in PostgreSQL:

```bash
python -m app.cli.auth rotate-totp-key
```

4. Confirm `auth.totp_key_rotated` succeeded, restart the API process with `TOTP_ENCRYPTION_KEYS="v2:<new_key>"` and `TOTP_ACTIVE_KEY_VERSION="v2"`, and securely retire `v1`.

### Global Incident Session Revocation
Use if a device or session token is suspected compromised:

```bash
python -m app.cli.auth revoke-all-sessions
```

- Requires interactive confirmation (`REVOKE-ALL-SESSIONS`).
- Atomically revokes all active sessions (`admin_revoke_all`) and open MFA challenges while preserving active MFA enrollment and independent background worker jobs, and records `auth.sessions_revoked_cli`.

## 6. Neon Migration Preparation & Recovery Procedures

> **Policy:** Never run destructive CI scripts (`verify_ci_migrations.py`, `verify_ci_auth_concurrency.py`) against Neon or production databases. Both scripts fail closed outside GitHub Actions.

### Pre-Migration Checklist (Before Applying `41b22b63caf2`)
1. Confirm GitHub Actions CI passes on the target commit (offline `-W error` tests, PostgreSQL 17 migration/constraint check, PostgreSQL 17 concurrency check, and Linux ARM64 runtime check).
2. Create a Neon branch/point-in-time snapshot of the development database before running DDL.
3. Verify current revision and clean pre-check (read-only):
   - `python -m app.db.check`
   - `python -m alembic current` (expect `c6706b1eb6ae`)
   - `python -m alembic heads` (expect `41b22b63caf2`)
   - Verify `users` contains `0` or `1` rows (`41b22b63caf2` aborts safely if `>1` rows exist).

### Controlled Single-Revision Upgrade & Verification
1. Apply the single additive revision:
   - `python -m alembic upgrade 41b22b63caf2`
2. Verify zero ORM metadata drift (read-only):
   - `python -m alembic current` (`41b22b63caf2 (head)`)
   - `python -m alembic check` (`No new upgrade operations detected.`)
3. Verify application readiness and fail-closed protection:
   - `GET /health` → `200 OK`
   - `GET /ready` → `200 OK`
   - Unauthenticated `GET /api/v1/auth/me` and `GET /api/v1/auth/session` → `401 unauthenticated`
   - `GET /api/v1/auth/csrf` → `200 OK` (`Cache-Control: no-store`, signed `__Host-vf_csrf` cookie)

> **Development DB & Live Verification Status (`VF-022` & `VF-024`):** Revision `41b22b63caf2` is applied with zero drift (`10` application tables + `alembic_version`) on the Neon development database. Owner-confirmed live development testing verified interactive `bootstrap-admin`, password login, local QR TOTP enrollment, TOTP verification, protected dashboard access, independent multi-session browser isolation, mobile viewport emulation login, recovery-code regeneration (`VF-024`), single-use recovery-code redemption (closing the previously deferred `VF-022` item), and remote device session revocation (`VF-024`)—confirmed via read-only Neon aggregate counts (`1` active administrator, `1` active TOTP credential, prior recovery batch `10` revoked, latest batch `9` unused / `1` used, `auth.recovery_codes_regenerated: 1`, `auth.recovery_code_used: 1`, `auth.session_revoked: 1`, `remote_revoke: 1`, `auth.login_succeeded`: `1` `mfa_enrollment` + `8` `mfa_totp` + `1` `mfa_recovery`, `3` `auth.logout`). Live password-change and `logout-all` flows are covered by automated backend/frontend tests (not live-executed); physical mobile device testing over LAN HTTPS remains deferred.

### Local Development Cookie Behavior (Without Weakening Production Security)
- Keep `AUTH_COOKIE_SECURE=true` by default. Modern Chromium browsers (Chrome/Edge) treat loopback (`http://127.0.0.1:5173`) as a secure context and accept RFC 6265bis `__Host-` `Secure` cookies seamlessly through Vite's same-origin proxy to `http://127.0.0.1:8000` without disabling `AUTH_COOKIE_SECURE`.
- If testing from a separate LAN mobile device or browser that rejects `Secure` cookies on plain HTTP, use a free development-only HTTPS proxy (e.g., `mkcert` + local Caddy or Vite TLS) rather than weakening production defaults. Setting `AUTH_COOKIE_SECURE=false` is enforced by config validation as strictly `APP_ENV=development`-only and is always rejected in `production`/`testing`.

### Recovery Procedure
- If an unexpected issue occurs during upgrade on Neon: stop traffic, restore the pre-migration Neon branch/snapshot (preferred over live downgrade when data may exist), or—only on an empty auth schema before administrator bootstrap—step back explicitly with `python -m alembic downgrade c6706b1eb6ae` after owner approval.

## 7. EC2 ARM64 Resource Considerations

Target host: **AWS EC2 Linux ARM64 (Ubuntu 24.04 LTS, ~2 vCPUs, 2 GiB RAM)** behind Caddy reverse proxy.

- **Argon2id memory cap:** Default hashing uses `19456 KiB` (`~19 MiB`) × `ARGON2_MAX_CONCURRENCY=2` (`~38 MiB` peak per process). A process-wide `Argon2ResourceGuard` enforces a hard `256 MiB` aggregate ceiling across hashing, historical-hash verification, and dummy verification. Keep single-worker Uvicorn (or scale workers cautiously so `workers × 38 MiB` stays well within RAM).
- **Database pooling & write load:** Keep `DB_POOL_SIZE=2` and `DB_MAX_OVERFLOW=1` to fit modest RAM and Neon connection limits. Interactive session activity writes are throttled to once per `60s`, and polling routes (`GET /api/v1/auth/session`, `X-ViralFlow-Background-Poll: 1`) perform zero write extensions.
- **Reverse proxy:** Configure Caddy on loopback with `TRUSTED_PROXIES=127.0.0.1/32,::1/128` so rate-limit IP buckets use real client IPs while ignoring spoofed `X-Forwarded-For` headers from untrusted peers.
- **Bounded maintenance:** Cleanup helpers (`purge_expired_and_revoked_sessions`, `purge_expired_rate_limits`) execute in bounded batches (`100` rows default) without spawning background daemons or keeping Neon compute awake.
- **ARM64 CI status:** Automated Linux ARM64 runtime verification (`verify-linux-arm64-runtime` on GitHub-hosted `ubuntu-24.04-arm`, Python `3.13`) is active in `.github/workflows/backend-migrations.yml` and verified green (CI run `50605655943`: `Linux aarch64`, `26.1 ms` per default Argon2id hash, native Psycopg `binary` bindings, AES-256-GCM, TOTP, SQLAlchemy, FastAPI `/health 200`, and `550 passed` offline `-W error` tests). Live AWS EC2 deployment remains pending.

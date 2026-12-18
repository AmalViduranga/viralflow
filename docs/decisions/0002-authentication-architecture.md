# ADR-0002: ViralFlow Private Single-Administrator Authentication Architecture

- **Status:** Proposed (VF-009 — designed, pending owner review; no authentication runtime code, ORM models, or auth migrations implemented yet)
- **Date:** 2026-12-18
- **Related Documents:** [Authentication Design](../architecture/authentication-design.md), [Authentication API Contract](../api/authentication-api.md), [Authentication Threat Model](../architecture/authentication-threat-model.md), [Database Design](../architecture/database-design.md), [Database ER Diagrams](../architecture/database-erd.md), [ADR-0001: Database Architecture](0001-database-architecture.md)

## Context

ViralFlow is a private, single-administrator, AI-assisted short-form video creation, scheduling, publishing, and analytics platform launching with the **TwistLoop** channel on YouTube Shorts and Facebook Reels, with future multi-channel expansion.

Already implemented in the repository (Milestone 01 — Database Foundation):
- FastAPI backend (`backend/`) with Pydantic v2 settings (`hide_input_in_errors=True`), UTC logging, `/health`, and `/ready`
- Synchronous SQLAlchemy 2.x + Psycopg 3 database layer and Alembic migration framework
- Four core ORM models (`users`, `channels`, `channel_settings`, `social_accounts`) and applied initial Alembic revision `c6706b1eb6ae` verified on PostgreSQL 17 CI and the Neon development database

Operational constraints for Milestone 02 (Authentication & Access Control):
- **Single Human Operator:** Exactly one administrator manages the system remotely from both desktop and mobile browsers via a responsive web dashboard.
- **Unattended Background Automation:** Video generation, scheduling, publishing, and analytics run continuously in `ai-worker` and must remain completely independent of administrator login sessions.
- **Resource-Constrained Target:** Production targets a single **AWS EC2 Linux ARM64** instance (~2 vCPUs, 2 GiB RAM) running Docker Compose with self-managed PostgreSQL and Caddy TLS termination. Development runs against Neon PostgreSQL 17 Free (AWS Singapore).
- **Zero Out-of-Pocket Budget:** No paid identity providers, no transactional SMS/email OTP billing, and no extra infrastructure services (such as Redis) unless genuinely required.

## Decision (Proposed)

Adopt a self-hosted, database-backed, single-administrator authentication architecture managed by the FastAPI backend (`backend/`), delivered incrementally across Milestone 02 (`VF-010`–`VF-016`):

1. **Single-Administrator Enforcement in PostgreSQL (Proposed):** Reuse the implemented `users` table without rewriting historical migration `c6706b1eb6ae`, and add an expression unique index `ux_users_single_admin ON users ((true))` in `VF-010` so PostgreSQL atomically guarantees at most one administrator account. No public signup, registration, or user-creation HTTP endpoints will exist.
2. **Argon2id Password Hashing & CLI Bootstrap (Proposed):** Hash the administrator password with Argon2id (RFC 9106) at OWASP-recommended parameters tuned for a 2 GiB RAM host (`m=19456 KiB` / 19 MiB, `t=2`, `p=1`, 16-byte random salt, 32-byte hash) with a bounded in-process verification semaphore (`max 2` concurrent hashes). Provision the initial account exclusively via an authenticated server-side CLI command (`bootstrap-admin`).
3. **Server-Side Opaque Sessions in PostgreSQL (Proposed):** Store high-entropy opaque session tokens (`256-bit` CSPRNG, stored strictly as `SHA-256` digests in `auth_sessions`) delivered to desktop and mobile browsers via `__Host-vf_session` cookies (`HttpOnly; Secure; SameSite=Lax; Path=/`). Support concurrent multi-device sessions with a bounded cap (`max 10` active sessions), immediate per-device or global revocation, idle timeout (`7 days`), and absolute lifetime (`30 days`).
4. **Mandatory RFC 6238 TOTP MFA & Single-Use Recovery Codes (Proposed):** Require two-step authentication (`password -> short-lived auth_challenges token -> TOTP or recovery code -> full session`) for every sign-in once MFA is enrolled. Encrypt TOTP secrets at rest with authenticated encryption (`AES-256-GCM`) using a dedicated `TOTP_ENCRYPTION_KEY` environment secret and `totp_key_version` metadata; enforce replay prevention via `last_used_time_step`; store 10 high-entropy single-use recovery codes as keyed/salted hashes in `auth_recovery_codes`.
5. **Defense-in-Depth CSRF Protection (Proposed):** Enforce strict `Origin` / `Referer` + `Sec-Fetch-Site` validation paired with a session-bound `X-CSRF-Token` header on all state-changing cookie-authenticated endpoints (`POST`, `PUT`, `PATCH`, `DELETE`). Never accept session cookies over plaintext HTTP in production or expose tokens to `localStorage` / `sessionStorage`.
6. **PostgreSQL-Backed Rate Limiting & Security Auditing (Proposed):** Persist sliding/fixed-window throttling counters and progressive lockout state in `auth_rate_limits` (keyed by IP and account scopes with trusted-proxy extraction via Caddy) and record security lifecycle events in `audit_logs` without leaking plaintext secrets, tokens, or OTP codes.
7. **CLI-Only Account Recovery (Proposed):** Keep password reset, MFA reset, key rotation, and emergency global session revocation strictly on server-side CLI commands (`reset-password`, `reset-mfa`, `rotate-totp-key`, `revoke-all-sessions`) executed over authenticated SSH/EC2 host access. Never expose public password-reset or MFA-bypass HTTP endpoints.
8. **Strict Decoupling from Background Workers (Proposed):** Never share administrator cookies, sessions, or passwords with `ai-worker` or publishing credentials (`social_accounts.credential_ref`). Revoking or expiring all administrator sessions must never interrupt automated TwistLoop scheduling or publishing jobs.

## Alternatives Considered

| Decision Area | Alternative Considered | Why Not Selected | Trade-Off Accepted |
| --- | --- | --- | --- |
| **Session Mechanism** | Stateless JWT access + refresh tokens | Cannot immediately revoke compromised access tokens without adding a server-side denylist (recreating stateful storage); refresh-token storage in browser JS (`localStorage`) increases XSS exfiltration blast radius | Every authenticated request executes one indexed `auth_sessions` lookup (~sub-millisecond in PostgreSQL for 1 operator) |
| **Session & Rate-Limit Store** | Redis / Valkey container | Adds ~100–250 MiB RAM overhead, another container to monitor/patch, and persistence complexity on a 2 GiB RAM EC2 instance already running PostgreSQL, FastAPI, Caddy, and FFmpeg | Slightly higher per-request latency than in-memory Redis, negligible for a single-administrator dashboard |
| **Identity Provider** | External managed IdP (Auth0, Clerk, AWS Cognito, Google OAuth) | Introduces third-party vendor lock-in, external network dependency, free-tier quota/pricing drift risk, and unnecessary multi-tenant OAuth complexity for one private owner | Owner maintains self-hosted Argon2id, session, and TOTP modules with thorough automated security tests |
| **Second Factor (MFA)** | Email OTP or SMS OTP | SMS incurs per-message cost and SIM-swap risk; Email OTP requires reliable outbound SMTP/SES infrastructure, SPF/DKIM maintenance, and shares failure modes with inbox compromise | Administrator relies on a standard offline authenticator app (RFC 6238) and safely stored single-use recovery codes |
| **Account Recovery** | Public self-service email password-reset / recovery endpoints | Expands unauthenticated attack surface (email delivery spoofing, reset-token phishing, account enumeration, outbound mail credentials) for a single-owner server that the owner already controls via SSH | Administrator must use SSH/EC2 console access to run CLI recovery if both password and all MFA recovery codes are lost |
| **Access Control Model** | Multi-user RBAC (roles, teams, invitations, permissions tables) | Premature complexity with unused privilege-escalation surfaces when ViralFlow has one private operator | If additional operators are onboarded later, a dedicated migration will drop `ux_users_single_admin` and add role tables cleanly |
| **Mobile Access Experience** | Native iOS / Android mobile application | Doubles client codebase maintenance, requires app-store/signing workflows, and introduces mobile token-storage complexity for an internal admin console | Mobile access uses the same responsive web dashboard over HTTPS with browser-managed `HttpOnly` cookies |

## Rationale

- **Minimal Infrastructure Footprint:** Reusing PostgreSQL for `auth_sessions`, `auth_challenges`, `auth_totp_credentials`, `auth_recovery_codes`, `auth_rate_limits`, and `audit_logs` aligns directly with [ADR-0001](0001-database-architecture.md) and keeps RAM usage bounded on a 2 GiB EC2 host.
- **Immediate Revocation & Multi-Device Visibility:** Server-side sessions let the administrator inspect active desktop and mobile devices (`GET /api/v1/auth/sessions`) and revoke a lost phone immediately (`DELETE /api/v1/auth/sessions/{session_id}`) with zero token-expiry lag.
- **Reduced Attack Surface:** Eliminating public signup, public password reset, and browser-readable bearer tokens removes entire classes of attacks (account takeover via reset links, XSS token harvesting from `localStorage`, and third-party IdP misconfigurations).
- **Standards-Aligned Controls:** Every cryptographic primitive—Argon2id (RFC 9106), TOTP (RFC 6238), `SHA-256` token hashing, `AES-256-GCM` secret encryption, `HMAC-SHA256` CSRF binding, and `HttpOnly; Secure; SameSite=Lax` cookies—follows OWASP and NIST SP 800-63B guidance using mature Python libraries without proprietary dependencies.

## Security Implications

- **Secret Separation:** `AUTH_SECRET_KEY` (HMAC/CSRF signing) and `TOTP_ENCRYPTION_KEY` (encrypting `auth_totp_credentials.secret_encrypted`) remain separate runtime environment secrets (`SecretStr`, `hide_input_in_errors=True`), never committed to Git or persisted in PostgreSQL.
- **Token Leakage Mitigation:** Neither raw session cookies, nor raw challenge tokens, nor raw recovery codes are stored in PostgreSQL; a read-only database compromise yields only `SHA-256` digests, Argon2id password hashes, and `AES-256-GCM` ciphertext.
- **Session Fixation & Downgrade Prevention:** Session identifiers are freshly generated only after full authentication completes (password + MFA when enabled) and rotated on password change or MFA re-enrollment. Pre-MFA `auth_challenges` tokens are strictly scoped to `/api/v1/auth/mfa/*` and rejected by all protected API routes.
- **Consistent Generic Errors:** Authentication failures return identical HTTP status codes (`401`) and error envelopes (`INVALID_CREDENTIALS`) regardless of whether the email exists, the password is wrong, or the account is inactive, accompanied by constant-time dummy Argon2id verification on unknown emails.
- **Trusted Proxy Boundary:** Client IP extraction for rate limiting and audit logs must trust `X-Forwarded-For` only when requests originate from configured reverse-proxy addresses (Caddy), preventing trivial IP-spoofing bypasses.

## Operational Implications

- **Initial Bootstrap:** Production deployment requires one manual server-side `bootstrap-admin` CLI run followed by first login and mandatory TOTP enrollment (`POST /api/v1/auth/mfa/setup` + `POST /api/v1/auth/mfa/confirm`) before routine remote use.
- **Emergency Recovery Runbook:** If the administrator loses a device or forgets credentials, recovery is performed via SSH on the EC2 host (`revoke-all-sessions`, `reset-password`, or `reset-mfa`), automatically invalidating existing sessions and writing an `audit_logs` entry.
- **Key Rotation:** `auth_totp_credentials.totp_key_version` supports offline/zero-downtime rotation of `TOTP_ENCRYPTION_KEY` via the `rotate-totp-key` CLI command.
- **HTTPS Requirement:** Because `__Host-vf_session` requires `Secure` and `Path=/`, production must run behind Caddy HTTPS termination; local development (`APP_ENV=development`) uses documented non-`__Host-` localhost fallback rules (`vf_session` with `Secure=false` strictly prohibited in production via Pydantic startup validation).
- **Neon Development Database Conservation:** No background auth heartbeat or keep-alive queries run on idle servers; expired rows in `auth_sessions`, `auth_challenges`, and `auth_rate_limits` are cleaned opportunistically or by lightweight scheduled maintenance, keeping Neon Free compute idle-suspendable.

## Performance Considerations

- **Memory-Bounded Argon2id:** At `m=19456 KiB` (19 MiB), `t=2`, `p=1` with a concurrency cap of `2` simultaneous verifications, worst-case Argon2id memory overhead is ~38 MiB—safe alongside PostgreSQL, FastAPI, and a single FFmpeg render worker on a 2 GiB RAM ARM64 host. Exact verification latency on target ARM64 hardware must be measured before production launch rather than assumed.
- **Write Amplification Control:** `auth_sessions.last_seen_at` updates are throttled to at most once every `60 seconds` per active session, avoiding a PostgreSQL write on every dashboard polling request.
- **Indexed Hot Path:** Session validation performs a single unique-index lookup on `auth_sessions.token_hash` (expected table size: `<= 10` active rows).
- **Bounded Table Growth:** `auth_rate_limits` uses fixed/sliding bucket keys with periodic cleanup of expired windows; `auth_challenges` expires within 5 minutes and is purged opportunistically.

## Cost Implications

- **Direct Cost:** **$0/month** additional infrastructure or SaaS spend.
- **Free-Tier Compatibility:** All 5 proposed authentication tables and reused `audit_logs` fit comfortably within Neon Free storage/compute limits in development and self-managed PostgreSQL on the single EC2 instance in production.
- **Zero Paid Fallback:** Authentication never calls external paid APIs, SMS gateways, or paid identity services.

## Consequences

### Positive
- Zero added containers or runtime services on the 2 GiB RAM EC2 target.
- Instant per-device and global session revocation across desktop and mobile browsers.
- Complete isolation between administrator login state and unattended `ai-worker` publishing pipelines.
- Clean additive migration path on top of `c6706b1eb6ae` with zero edits to historical Alembic revisions.

### Negative / Trade-Offs
- Administrator recovery requires host/SSH CLI access rather than clicking an emailed reset link.
- Cookie-based browser authentication requires disciplined CORS (`allow_credentials=True` with explicit origin allowlist, never `*`) and CSRF middleware across every mutating endpoint.
- Every protected API request performs a lightweight database session check (mitigated by primary/unique index lookups and 60-second `last_seen_at` write throttling).

## Future Review Conditions

Revisit this ADR only if one or more of the following product conditions change:
1. **Multi-User Collaboration:** ViralFlow onboards editors, reviewers, or agency clients requiring distinct roles, per-channel RBAC, and account invitations (drop `ux_users_single_admin` and add role/membership tables).
2. **Passkeys / WebAuthn Support:** The owner decides to add FIDO2/WebAuthn passkeys alongside or in place of TOTP for phishing-resistant biometric login on desktop and mobile.
3. **Horizontal Scaling / High Concurrency:** Session lookup or rate-limit contention becomes measurable under multi-node backend deployments (evaluate dedicated Redis/Valkey only after profiling).
4. **Native Mobile Client:** A dedicated mobile app is introduced that cannot use browser cookies (evaluate OAuth 2.1 PKCE / DPoP only if a native app is commissioned).

## References

- [OWASP Password Storage Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html)
- [OWASP Session Management Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html)
- [OWASP Authentication Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Authentication_Cheat_Sheet.html)
- [OWASP Multifactor Authentication Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Multifactor_Authentication_Cheat_Sheet.html)
- [OWASP Cross-Site Request Forgery Prevention Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html)
- [NIST SP 800-63B-4: Digital Identity Guidelines — Authentication and Authenticator Management](https://csrc.nist.gov/pubs/sp/800/63/b/4/final)
- [NIST SP 800-63B (Rev. 3): Digital Identity Guidelines](https://csrc.nist.gov/pubs/sp/800/63/b/r3/final)
- [RFC 6238: TOTP — Time-Based One-Time Password Algorithm](https://datatracker.ietf.org/doc/html/rfc6238)
- [RFC 9106: Argon2 Memory-Hard Function for Password Hashing and Proof-of-Work Applications](https://datatracker.ietf.org/doc/html/rfc9106)

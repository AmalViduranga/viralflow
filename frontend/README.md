# Frontend

Admin web application for managing ViralFlow channels, editorial workflows, content approvals, publishing schedules, and analytics.

> **Status:** Frontend foundation, design system, responsive application shell, typed backend API client, CSRF lifecycle manager, TanStack Query server-state layer, cookie-based protected routing, interactive login / MFA enrollment / TOTP verification / recovery interfaces, live Overview system health dashboard, and multi-device session & administrator security settings UI are implemented (`VF-017`–`VF-024`). Under `VF-022`, owner-confirmed live development testing verified `bootstrap-admin`, password login, local QR MFA enrollment, TOTP verification, protected dashboard access, multi-session logout isolation, repeat TOTP login, and mobile viewport emulation against FastAPI + Neon (`AUTH_COOKIE_SECURE=true` via `http://127.0.0.1:5173`), while owner-controlled live single-use recovery-code redemption remains **DEFERRED** (now ready for owner testing using `VF-024` recovery-code regeneration UI) and physical mobile device testing remains deferred. Installable PWA support (`VF-025`) and frontend GitHub Actions CI (`VF-026`) remain planned in Milestone 03.

## Implemented Tooling & Stack (`VF-017`–`VF-024`)

- **Core, Routing & Server State:** React 19, TypeScript (strict mode + `noUncheckedIndexedAccess`), Vite 8, React Router 8 (`react-router`), TanStack Query 5 (`@tanstack/react-query`), `qrcode.react` (local client-side SVG QR rendering, zero external QR services), npm (`package-lock.json`)
- **Design System & Typography:** Tailwind CSS v4 (`@tailwindcss/vite`), semantic CSS variables for Dark (default) and Light themes (WCAG AA verified), self-hosted `@fontsource-variable/inter` and `@fontsource-variable/space-grotesk` (zero runtime external font requests), `lucide-react`, `clsx`, `tailwind-merge`
- **Code Quality:** ESLint 10 flat config (`typescript-eslint`, `eslint-plugin-react-hooks`, `eslint-plugin-react-refresh`, `eslint-config-prettier`) and Prettier 3 aligned with root `.editorconfig`
- **Testing:** Vitest 5, jsdom, React Testing Library, `@testing-library/jest-dom`, `@testing-library/user-event`

Future libraries (React Hook Form, Zod, Recharts, Motion) will be introduced only when required by their respective Milestone 03 tasks.

## API Client, CSRF & Authentication Architecture (`VF-020`–`VF-021`)

- **Typed HTTP Client (`src/services/apiClient.ts` & `src/services/authApi.ts`):**
  - Uses native `fetch` against same-origin `/api/v1` (configurable via `VITE_API_BASE_URL`) with `credentials: "include"` and `cache: "no-store"`.
  - Blocks cross-origin authentication requests before issuing network calls.
  - Enforces bounded timeouts and external `AbortSignal` cancellation through full response body consumption (both success and error responses), handles `204` empty responses and malformed JSON safely, and maps backend error envelopes (`401`, `403`, `404`, `422`, `429` with `Retry-After` seconds/HTTP-date parsing, `500`, `503`) into sanitized `ApiError` instances without exposing credentials, headers, cookies, or raw stack traces.
  - **Never automatically retries or replays state-changing mutations.**
- **CSRF Lifecycle (`src/services/csrf.ts`):**
  - Fetches tokens from `GET /api/v1/auth/csrf` and stores them strictly in memory (never in `localStorage`, `sessionStorage`, or DOM attributes).
  - Deduplicates concurrent CSRF token fetches, rejects stale in-flight token fetches if invalidated before completion, and attaches `X-CSRF-Token` automatically on `POST`, `PUT`, `PATCH`, and `DELETE` requests, distinguishing `pre_auth` (`/auth/login`, `/auth/mfa/*`) and `session` (`/auth/logout`, `/auth/logout-all`, `/auth/sessions/{id}`, `/auth/password/change`, `/auth/mfa/recovery-codes/regenerate`) scopes.
  - Invalidates in-memory tokens on authentication transitions (MFA completion), session rotation (password change), logout, `401`, and `403 csrf_failed` (without replaying the failed mutation).
- **Login, MFA Enrollment, TOTP Verification & Recovery (`src/features/auth/`):**
  - `LoginForm`: Administrator email/password login (`POST /api/v1/auth/login`) with accessible show/hide toggle, inline validation, duplicate-submission guard, generic `401` feedback, and `Retry-After` HTTP `429` countdown. Password authentication alone never grants dashboard access.
  - `MfaEnrollmentFlow`: First-time TOTP setup (`POST /api/v1/auth/mfa/enroll` + `/mfa/enroll/confirm`) rendering local client-side SVG QR codes via `qrcode.react` (zero external network calls), hidden-by-default manual entry key with explicit reveal/copy, and a mandatory one-time recovery-code acknowledgment gate that blocks automatic redirect until confirmed and clears sensitive state on completion.
  - `MfaVerificationFlow`: Returning administrator 6-digit `OtpCodeInput` (`inputMode="numeric"`, `autoComplete="one-time-code"`, full-code paste) for `POST /api/v1/auth/mfa/verify`, single-use recovery code alternative (`POST /api/v1/auth/mfa/recovery`), challenge expiration handling, and rate-limit countdowns.
  - Sensitive credentials and MFA payloads are invoked directly via `authApi` (never stored in TanStack Query mutation caches, URLs, logs, or `localStorage`/`sessionStorage`).
- **Authentication State & Protected Routing (`src/features/auth/AuthProvider.tsx`, `AuthGuardBoundary.tsx`):**
  - Hydrates administrator sessions from backend `HttpOnly` cookies via `GET /api/v1/auth/session` (non-extending) and `GET /api/v1/auth/me`.
  - Supports explicit states: `initializing`, `authenticated`, `unauthenticated`, `mfa_challenge_pending`, `session_expired`, and `backend_unavailable`.
  - Polls exclusively `GET /api/v1/auth/session` (server-classified non-extending route) every 60 seconds while visible, pauses polling in hidden tabs (`visibilitychange`), and immediately revalidates upon returning without extending backend idle timeouts.
  - Clears all private TanStack Query caches and invalidates CSRF tokens on session expiry or logout.
  - Never treats transient network errors or `503` responses as proof of logout: initial failures render a branded unavailable screen with retry, and background poll failures keep active workspaces open with a retry banner.
  - Protects `/overview`, `/channels`, `/sessions`, and `/settings` behind `AuthGuardBoundary` (never rendering protected content while initializing or unavailable), preserves validated internal return paths (`src/lib/redirects.ts`), and redirects authenticated visitors away from `/login`.

## Directory Structure

```text
frontend/
├── public/
│   └── favicon.svg                 # ViralFlow folded V/play brand mark (viewBox 0 0 40 40)
├── src/
│   ├── app/
│   │   ├── App.tsx                 # QueryClientProvider + AuthProvider + BrowserRouter
│   │   ├── AppRouter.tsx           # Protected admin routes & standalone /login route
│   │   ├── queryClient.ts          # Conservative TanStack Query config & auth keys
│   │   ├── routes.ts               # Centralized route & navigation definitions
│   │   └── ThemeProvider.tsx       # Dark-default theme state provider
│   ├── components/
│   │   ├── layout/                 # AppShell, DesktopSidebar, MobileBottomNavigation, TopHeader, AccountMenu, ChannelSelector, PageContainer, NotFoundPage
│   │   └── ui/                     # Alert, Badge, Button, Card, Input, Logo, Skeleton, ThemeToggle
│   ├── features/
│   │   ├── auth/                   # AuthContext, AuthProvider, AuthGuardBoundary, LoginPage
│   │   ├── dashboard/              # OverviewPage, ChannelsPage
│   │   └── settings/               # SessionsPage, SettingsPage
│   ├── hooks/                      # useAuth, useTheme
│   ├── lib/                        # cn, env, redirects, sidebar, theme (+ unit tests)
│   ├── services/                   # apiClient, apiError, authApi, csrf (+ unit tests)
│   ├── styles/index.css            # Tailwind CSS v4 + ViralFlow Dark/Light tokens
│   ├── test/setup.ts               # Vitest + Testing Library setup
│   ├── types/                      # auth.ts, env.ts
│   └── main.tsx                    # Entry point (self-hosted fonts + ThemeProvider)
├── .env.example                    # Public non-secret config template
├── .gitignore                      # Ignores isolated project-local .tools/ Node runtime
├── .nvmrc                          # Target Node LTS version (22.24.0)
├── index.html                      # FOUC-free pre-paint theme init + <title>ViralFlow</title>
├── package.json / package-lock.json
└── vite.config.ts
```

## Local Setup, Node Runtime & Scripts

Requires **Node.js `^22.22.2 || ^24.15.0 || >=26.0.0`** (see `frontend/.nvmrc`: `22.24.0`) so `npm ci` runs with zero `EBADENGINE` warnings. If your system Node is older, use a version manager (`nvm use`) or prepend the Git-ignored project-local runtime (`frontend/.tools/node`) to `PATH` without modifying global Node:

```powershell
$env:PATH = "$((Resolve-Path frontend\.tools\node).Path);$env:PATH"
Set-Location frontend
npm ci
```

### Local Development Workflow & Cookie Behavior

1. Run the FastAPI backend locally at `http://127.0.0.1:8000` (keeping `APP_ENV=development` and `AUTH_COOKIE_SECURE=true`).
2. Run `npm run dev` from `frontend/` (`http://127.0.0.1:5173`). Vite proxies `/api`, `/health`, and `/ready` to `http://127.0.0.1:8000` so browser requests remain same-origin and cookies/Origin checks behave identically to production.
3. **Loopback Secure Cookies:** Chromium browsers (Chrome/Edge) treat `http://127.0.0.1:5173` as a secure context and accept `__Host-vf_csrf`, `__Host-vf_challenge`, and `__Host-vf_session` with `Secure=true` directly. If testing from a separate LAN mobile device or browser that rejects `Secure` cookies over plain HTTP, front the local dev server with a free dev-only HTTPS proxy (`mkcert` + Caddy/Vite TLS) instead of weakening production cookie defaults.

| Script                 | Purpose                                                                                                                        |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `npm run dev`          | Start Vite dev server at `http://127.0.0.1:5173` with same-origin `/api`, `/health`, `/ready` proxy to `http://127.0.0.1:8000` |
| `npm run build`        | Run TypeScript project build check (`tsc -b`) and build production bundle to `dist/`                                           |
| `npm run preview`      | Preview the production bundle locally at `http://127.0.0.1:4173`                                                               |
| `npm run lint`         | Run ESLint across TypeScript/TSX sources                                                                                       |
| `npm run typecheck`    | Run strict TypeScript typechecking (`tsc -b --noEmit`)                                                                         |
| `npm run format`       | Format files with Prettier                                                                                                     |
| `npm run format:check` | Verify Prettier formatting without modifying files                                                                             |
| `npm run test`         | Run Vitest in interactive watch mode                                                                                           |
| `npm run test:run`     | Run Vitest test suite once (CI-friendly)                                                                                       |

## Production HTTPS & Security Boundaries

- Copy `frontend/.env.example` to `frontend/.env.local` only if you need local overrides (`*.env` / `.env.*` are Git-ignored).
- **`VITE_API_BASE_URL`** defaults to `/api/v1` (same-origin) and rejects embedded credentials, backslashes, control characters, query strings, fragments, and cross-origin relative normalizations.
- **Production HTTPS Requirement:** The FastAPI backend enforces `AUTH_COOKIE_SECURE=true` (`__Host-vf_session`, `__Host-vf_challenge`, `__Host-vf_csrf` with `Path=/` and omitted `Domain`). Production deployments behind Caddy must serve both the built frontend and `/api/v1` over HTTPS on the same origin, with `TRUSTED_ORIGINS` set to that exact HTTPS origin.
- **Non-Sensitive UI Preferences Only:** Only non-sensitive UI preferences (`viralflow-theme` and `viralflow-sidebar-collapsed`) are stored in `localStorage`. Authentication credentials, session tokens, CSRF tokens, MFA secrets, and backend keys are never stored in browser storage or frontend `.env*` files.
- **Live Dashboard & System Health Monitoring (`VF-023` — `src/services/healthApi.ts`, `src/features/dashboard/useSystemHealth.ts`, `OverviewPage.tsx`):**
  - Polls root `GET /health` (liveness) and `GET /ready` (PostgreSQL readiness) via same-origin proxy with `X-ViralFlow-Background-Poll: 1` on a conservative 2-minute interval (`120s`), automatically pausing when tabs are hidden or the browser is offline to avoid unnecessary Neon compute wake-ups and never extending idle session expiry.
  - Displays real API status/version, database readiness, authenticated administrator MFA & remaining recovery-code posture, active device & session expiry timings (reusing `AuthProvider` state with zero duplicate auth calls), last healthy check timestamp, manual refresh, and honest empty states for channels and publishing queues.
- **Multi-Device Sessions & Administrator Security Settings (`VF-024` — `SessionsPage.tsx`, `SettingsPage.tsx`, `PasswordChangeForm.tsx`, `RecoveryCodeManager.tsx`, `ConfirmDialog.tsx`):**
  - Lists active sessions (`GET /api/v1/auth/sessions`), highlights the current device, and supports confirmed single-device revocation (`DELETE /api/v1/auth/sessions/{id}`) and global sign-out (`POST /api/v1/auth/logout-all`) with automatic local auth/cache cleanup when revoking the current session.
  - Provides read-only administrator profile & MFA status alongside Appearance controls, strong-reauth password change (`POST /api/v1/auth/password/change` matching the `14–128` char Unicode/space policy with session/CSRF rotation and peer revocation), and confirmed one-time recovery-code regeneration (`POST /api/v1/auth/mfa/recovery-codes/regenerate`) with copy, local `.txt` Blob download, and required acknowledgment before clearing sensitive state.
  - Distinguishes invalid reauthentication (`401 invalid_credentials` / `invalid_mfa_code`, preserving the active session) from expired sessions (`401 session_expired` / `unauthenticated`).
- **Next Milestones (`VF-025`–`VF-026`):** `VF-025` adds installable PWA support; `VF-026` adds frontend GitHub Actions CI and final Milestone 03 synchronization. Owner-controlled live verification of single-use recovery-code redemption (deferred from `VF-022`) can now be executed manually after regenerating codes in Settings.

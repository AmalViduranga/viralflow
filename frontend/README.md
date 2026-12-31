# Frontend

Admin web application for managing ViralFlow channels, editorial workflows, content approvals, publishing schedules, and analytics.

> **Status:** Milestone 03 (`VF-017`–`VF-026`, merged into `dev` via PR #29), Milestone 04 (`VF-033`–`VF-036`, merged into `dev` via PR #40 and promoted to `main` via PR #41), and **Milestone 05 Frontend (`VF-044`–`VF-046`: Responsive Jobs Dashboard, Job Detail & Execution Timeline, Worker Fleet Availability Monitoring, Confirmed Cancel/Retry Actions, Dev-Only `Run Mock Job` Dialog with Fail-Closed Capability Gating, Overview Queue Card, and Mobile Navigation Update on `feature/job-queue-ai-worker`, pending PR review & merge into `dev`)** are implemented and verified. Includes frontend tooling, ViralFlow UI Design V1, responsive application shell (**4 primary mobile navigation tabs: Overview, Channels, Jobs, More, with Sessions & Settings in the accessible More sheet**), typed backend API clients, CSRF lifecycle manager, TanStack Query server-state layer, cookie-based protected routing, interactive login / MFA enrollment / TOTP verification / recovery interfaces, live Overview system health + channel/readiness + **Background Queue & Workers** summaries, owner-scoped Global Channel Selector, multi-device session & administrator security settings UI, live `/channels` workspace & 8-step wizard, **route-lazy `/jobs` and `/jobs/:jobId` monitoring views with Neon-safe conditional 15-second active-job polling**, secure static-only Progressive Web App (PWA) support, and GitHub Actions Frontend CI (**19** suites / **117** tests). Real Google/Meta OAuth connection flows, real AI content generation, video rendering, autonomous publishing workers, platform analytics, and physical mobile device PWA installation on HTTPS EC2/Caddy remain planned for Milestones 06–15.

## Implemented Tooling & Stack (`VF-017`–`VF-026`)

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
│   ├── favicon.svg                 # ViralFlow folded V/play brand mark (viewBox 0 0 40 40)
│   ├── icons/                      # Branded PNG icons (192, 512, maskable 192/512, 180 apple-touch)
│   ├── manifest.webmanifest        # Standalone Web App Manifest (start_url: /overview)
│   ├── offline.html                # Self-contained branded non-sensitive offline fallback
│   └── sw.js                       # Production-only static-allowlist Service Worker
├── scripts/
│   └── verify-pwa-build.mjs        # Production PWA artifact & security-boundary verifier (CI & local)
├── src/
│   ├── app/
│   │   ├── App.tsx                 # QueryClientProvider + PwaProvider + AuthProvider + BrowserRouter
│   │   ├── AppRouter.tsx           # Protected admin routes & standalone /login route
│   │   ├── queryClient.ts          # Conservative TanStack Query config & auth keys
│   │   ├── routes.ts               # Centralized route & navigation definitions
│   │   └── ThemeProvider.tsx       # Dark-default theme state provider
│   ├── components/
│   │   ├── layout/                 # AppShell, DesktopSidebar, MobileBottomNavigation, TopHeader, AccountMenu, ChannelSelector, PageContainer, NotFoundPage
│   │   └── ui/                     # Alert, Badge, Button, Card, ConfirmDialog, Input, Logo, Skeleton, ThemeToggle
│   ├── features/
│   │   ├── auth/                   # AuthContext, AuthProvider, AuthGuardBoundary, LoginPage, LoginForm, MfaEnrollmentFlow, MfaVerificationFlow, OtpCodeInput
│   │   ├── channels/               # ActiveChannelProvider, ChannelsDashboardPage, ChannelCard, PlatformBadges, ChannelDetailPage (lazy), LifecycleActionDialog, wizard/ (ChannelWizardPage lazy, Steps 1–8)
│   │   ├── dashboard/              # OverviewPage (system health, channels, Background Queue & Workers), ChannelsPage, useSystemHealth
│   │   ├── jobs/                   # JobsDashboardPage (lazy), JobDetailPage (lazy), WorkerAvailabilitySection, JobActionDialogs, MockJobDialog, useJobs, useJobsPolling, jobFormatters (+ tests)
│   │   ├── pwa/                    # PwaContext, PwaProvider, InstallAppCard, PwaStatusBar
│   │   └── settings/               # SessionsPage, SettingsPage, PasswordChangeForm, RecoveryCodeManager
│   ├── hooks/                      # useActiveChannel, useAuth, usePwa, useSensitivePwaLock, useTheme
│   ├── lib/                        # cn, env, pwaPolicy, redirects, sidebar, theme (+ unit tests)
│   ├── services/                   # apiClient, apiError, authApi, channelsApi, csrf, healthApi, jobsApi (+ unit tests)
│   ├── styles/index.css            # Tailwind CSS v4 + ViralFlow Dark/Light tokens
│   ├── test/setup.ts               # Vitest + Testing Library setup
│   ├── types/                      # auth.ts, channels.ts, env.ts, health.ts, jobs.ts
│   └── main.tsx                    # Entry point (self-hosted fonts + ThemeProvider)
├── .env.example                    # Public non-secret config template
├── .gitignore                      # Ignores isolated project-local .tools/ Node runtime
├── .nvmrc                          # Target Node LTS version (22.24.0)
├── index.html                      # FOUC-free pre-paint theme/theme-color init & PWA metadata
├── package.json / package-lock.json
└── vite.config.ts                  # Vite 8 config, dev proxy & SW SHA-256 build version plugin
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
- **Secure Installable PWA (`VF-025` — `public/manifest.webmanifest`, `public/sw.js`, `public/offline.html`, `public/icons/*`, `src/features/pwa/`):**
  - **Manifest & Icons:** Standalone Web App Manifest (`start_url: "/overview"`, `scope: "/"`, dynamic dark/light `theme-color`) with branded ViralFlow PNG icons (`192x192`, `512x512`, maskable `192x192`/`512x512`, and `180x180` Apple touch icon). Authentication guards remain strictly enforced on every standalone launch.
  - **Contextual Installation:** Settings provides a non-intrusive `Install ViralFlow` card using native `beforeinstallprompt` where supported, concise platform guidance (iOS Safari, Android Chrome, Desktop Chrome/Edge) otherwise, and automatically hides install controls once running in standalone mode.
  - **Strict Static-Only Service Worker (Production Only):** Registered only when `import.meta.env.PROD` is true (never in `npm run dev`), with a deterministic build-hashed cache version (`viralflow-static-v-<hash>`) and automatic old-cache cleanup on `activate`. Caches **only** allowlisted public static assets (`/offline.html`, `/manifest.webmanifest`, `/favicon.svg`, `/icons/*.png`, and hashed `/assets/*.{js,css,woff2,svg,png}` with HTTP `200`, `basic` type, no `Set-Cookie`, and no `no-store`/`private` headers). Explicitly bypasses all non-`GET` requests, cross-origin URLs, `/api/*`, `/health`, `/ready`, JSON responses, and HTML routes—never caching authenticated dashboard data or queuing auth mutations. Offline navigation serves the static, branded `/offline.html` fallback.
  - **Controlled Updates & Sensitive-Flow Protection:** New service workers wait until the administrator clicks **Update now** in the workspace banner. Update prompts and reloads are suppressed on `/login` and `/settings` and whenever an active security lock (`useSensitivePwaLock`) is held during login, MFA, password changes, or recovery-code regeneration/one-time display. Reconnecting after being offline immediately triggers non-extending session revalidation (`GET /api/v1/auth/session`) so sessions expired offline clear private caches and return to `/login`.
  - **Local Production Preview:** Run `npm run build`, verify built PWA assets with `node scripts/verify-pwa-build.mjs`, and run `npm run preview` (`http://127.0.0.1:4173`) to inspect the production manifest, service worker registration, and offline fallback locally.
- **Frontend CI (`.github/workflows/frontend-ci.yml`, `VF-026`):**
  - Triggers on pushes to `feature/**`, `dev`, and `main`, pull requests targeting `dev` and `main` (path-filtered to `frontend/**` and `.github/workflows/frontend-ci.yml`), and manual `workflow_dispatch`.
  - Runs on `ubuntu-latest` with least-privilege `contents: read`, `persist-credentials: false`, bounded 10-minute timeout, concurrency cancellation, Node pinned via `frontend/.nvmrc`, and npm lockfile caching.
  - Executes `npm ci`, `npm run format:check`, `npm run lint`, `npm run typecheck`, `npm run test:run -- --maxWorkers=2`, `npm run build`, `node scripts/verify-pwa-build.mjs`, and `npm audit --audit-level=high` with zero secrets or external database dependencies.
- **Multi-Channel Workspace, 8-Step Guided Wizard & Global Channel Selector (`VF-033`–`VF-036` — `src/features/channels/`, `src/services/channelsApi.ts`, `ChannelSelector.tsx`, `OverviewPage.tsx`):**
  - Integrates all 19 `/api/v1/channels` endpoints via typed `channelsApi` + TanStack Query with CSRF protection, optimistic `version` conflict recovery (`409`), and zero private channel state stored in `localStorage`/`sessionStorage`.
  - Provides `/channels` dashboard with status tabs (`All Channels`, `Active`, `Draft`, `Paused`, `Archived`), debounced search, niche filter, bounded server-side pagination, and confirmed non-destructive lifecycle transitions (`Activate`, `Pause`, `Resume`, `Archive`, `Reactivate`), plus route-lazy `/channels/:channelId` detail and 8-step `/channels/new` & `/channels/:channelId/edit` wizard (General, Audience, Content, Video Style, Automation, Schedule with DST-safe UTC preview, pre-OAuth YouTube Shorts & Facebook Reels Platforms, and Review/Execution Readiness).
  - Header `ChannelSelector` supports All Channels vs. Selected Channel Overview modes, abortable server-side search and load-more pagination beyond 50 channels, and unsaved-edit navigation protection.
- **Responsive Jobs Dashboard, Job Detail, Controlled Dev Mock UI & Worker Fleet Monitoring (`VF-044`–`VF-046` — `src/features/jobs/`, `src/services/jobsApi.ts`, `src/types/jobs.ts`, `OverviewPage.tsx`, `MobileBottomNavigation.tsx`):**
  - Integrates all 6 VF-043 backend job endpoints (`GET /api/v1/jobs`, `GET /api/v1/jobs/summary`, `GET /api/v1/jobs/{job_id}`, `POST /api/v1/jobs/{job_id}/cancel`, `POST /api/v1/jobs/{job_id}/retry`, and dev-only `POST /api/v1/jobs/mock`) via typed `jobsApi` + TanStack Query with CSRF protection, optimistic `version` conflict recovery (`409 version_conflict`), scoped retry/mock idempotency key reuse, and `409 active_retry_already_exists` deep-linking (`existingRetryJobId`).
  - Provides route-lazy `/jobs` (worker fleet availability, stale/offline/unclaimable-queue warnings, 6 queue summary cards plus explicit `cancel_requested` cooperative-cancellation banner, multi-status/type/local-to-UTC date/sort/page-size filters, server-side pagination, desktop table + mobile card list with accessible progress bars and `Simulated` badges), `/jobs/:jobId` (copyable ID, error/cancellation/retry-lineage banners, browser-local + UTC metadata, ordered execution attempt timeline, collapsible pure-text JSON viewers, and confirmed Cancel/Retry dialogs guarded by `useSensitivePwaLock`), and the dev-only `MockJobDialog` with single prominent simulation notice, concise type labels, inline field-level validation with focus management, and `0` ms delay support.
  - **Fail-Closed Mock Capability Gating (`VF-045` / `VF-045A`):** `Run Mock Job` and simulated job `Retry` actions across desktop table rows, mobile cards, `JobDetailPage`, and `RetryJobDialog` are hidden/disabled fail-closed whenever `VITE_APP_ENV=production`, backend summary reports `mock_jobs_enabled=false`, or capability cannot be verified—while preserving real job retries, active job cancellation, and historical simulated job inspection. Backend enforcement (`403 mock_jobs_disabled`) remains authoritative even if a client holds a stale cached summary.
  - **Neon-Safe Polling Policy (Issue #49):** Automatically polls every `15s` with `X-ViralFlow-Background-Poll: 1` (never extending idle session expiry) **only** while visible, online, and at least one job is in `queued`, `running`, or `cancel_requested`—strictly excluding `retry_scheduled` so idle or backoff-only queues stop polling completely and allow Neon Free Tier compute auto-suspend. `OverviewPage` renders a compact **Background Queue & Workers** card synced with the Global Channel Selector without continuous idle polling.
  - **Navigation & Privacy Boundaries:** Desktop sidebar places `Jobs` under `Workspace`; mobile bottom navigation keeps strictly 4 primary tabs (`Overview`, `Channels`, `Jobs`, `More`) with `Sessions` and `Settings` in the accessible `More` sheet (focus trap, Escape focus restoration, automatic route-change dismissal). Zero private job payloads or worker records are written to `localStorage`, `sessionStorage`, IndexedDB, or Service Worker Cache Storage.
- **Remaining Limitations & Deployment Requirements:**
  - Real Google/YouTube and Meta/Facebook OAuth token linking, real AI content generation, TTS/FFmpeg video rendering, autonomous scheduling/publishing workers, and platform analytics remain planned for Milestones 06–15.
  - Production deployment requires HTTPS same-origin hosting (Caddy reverse proxy on AWS EC2 serving both the built frontend and `/api/v1` with `TRUSTED_ORIGINS` matched to the HTTPS origin) so `__Host-*` `Secure` cookies and standalone PWA installation work across all devices.
  - Physical mobile device PWA installation (Android Chrome / iOS Safari) and live password-change / `logout-all` manual flows remain pending until tested on target HTTPS hardware/environments. Live Neon verification confirmed TwistLoop 8-step wizard creation and activation (`active`, 14 schedule slots, 2 pending destinations); post-activation lifecycle transitions (`update`, `pause`, `resume`, `archive`, `reactivate`) are verified via automated backend/frontend suites and real PostgreSQL 17 CI concurrency tests.

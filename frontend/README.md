# Frontend

Admin web application for managing ViralFlow channels, editorial workflows, content approvals, publishing schedules, and analytics.

> **Status:** Frontend foundation initialized (`VF-017` — React 19, TypeScript strict mode, Vite 8, Tailwind CSS v4, ESLint, Prettier, Vitest, React Testing Library, `@/` alias, typed public `VITE_API_BASE_URL`, same-origin Vite dev proxy, and minimal accessible application shell). Brand design system & themes (`VF-018`), responsive dashboard layout (`VF-019`), backend API client & cookie auth state (`VF-020`), login/MFA interfaces (`VF-021`), live auth verification (`VF-022`), overview & health (`VF-023`), settings & multi-device sessions (`VF-024`), PWA support (`VF-025`), and frontend CI (`VF-026`) are planned in Milestone 03.

## Implemented Tooling & Stack (`VF-017`)

- **Core:** React 19, TypeScript (strict mode + `noUncheckedIndexedAccess`), Vite 8, npm (`package-lock.json`)
- **Styling:** Tailwind CSS v4 via `@tailwindcss/vite`
- **Code Quality:** ESLint 10 flat config (`typescript-eslint`, `eslint-plugin-react-hooks`, `eslint-plugin-react-refresh`, `eslint-config-prettier`) and Prettier 3 aligned with root `.editorconfig`
- **Testing:** Vitest 5, jsdom, React Testing Library, `@testing-library/jest-dom`, `@testing-library/user-event`

Future libraries (shadcn/ui, Lucide React, TanStack Query, React Router, React Hook Form, Zod, Recharts, Motion) will be introduced only when required by their respective Milestone 03 tasks.

## Directory Structure

```text
frontend/
├── public/
│   └── favicon.svg           # Minimal ViralFlow mark
├── src/
│   ├── app/
│   │   ├── App.tsx           # Minimal accessible foundation shell (VF-017)
│   │   └── App.test.tsx      # Accessible application smoke test
│   ├── lib/
│   │   ├── env.ts            # Validated public runtime config (VITE_API_BASE_URL)
│   │   └── env.test.ts       # Environment resolution unit tests
│   ├── styles/
│   │   └── index.css         # Tailwind CSS v4 entry
│   ├── test/
│   │   └── setup.ts          # Vitest + Testing Library setup
│   ├── types/
│   │   └── env.ts            # Public frontend config types
│   ├── main.tsx              # React entry point
│   └── vite-env.d.ts         # Vite ImportMetaEnv typing
├── .env.example              # Public non-secret config template
├── .prettierrc               # Prettier formatting rules
├── .prettierignore
├── eslint.config.js          # ESLint flat config
├── index.html                # Document shell (<title>ViralFlow</title>)
├── package.json
├── package-lock.json
├── tsconfig.json
├── tsconfig.app.json         # Strict TS + @/* path alias
├── tsconfig.node.json
└── vite.config.ts            # Vite + Tailwind + @/ alias + /api proxy + Vitest
```

Planned feature directories (`src/assets/`, `src/components/ui/`, `src/components/layout/`, `src/features/auth/`, `src/features/dashboard/`, `src/features/settings/`, `src/hooks/`, `src/services/`) will be populated incrementally by `VF-018` through `VF-025` to avoid empty placeholder clutter.

## Local Setup & Scripts

Requires **Node.js >= 22.12** and **npm**. Run commands from `frontend/`:

```powershell
Set-Location frontend
npm install
```

| Script                 | Purpose                                                                                                                                    |
| ---------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `npm run dev`          | Start Vite development server at `http://127.0.0.1:5173` with same-origin `/api`, `/health`, and `/ready` proxy to `http://127.0.0.1:8000` |
| `npm run build`        | Run TypeScript project build check (`tsc -b`) and build production bundle to `dist/`                                                       |
| `npm run preview`      | Preview the production bundle locally at `http://127.0.0.1:4173`                                                                           |
| `npm run lint`         | Run ESLint across TypeScript/TSX sources                                                                                                   |
| `npm run typecheck`    | Run strict TypeScript typechecking (`tsc -b --noEmit`)                                                                                     |
| `npm run format`       | Format files with Prettier                                                                                                                 |
| `npm run format:check` | Verify Prettier formatting without modifying files                                                                                         |
| `npm run test`         | Run Vitest in interactive watch mode                                                                                                       |
| `npm run test:run`     | Run Vitest test suite once (CI-friendly)                                                                                                   |

## Environment Configuration & Authentication Security Notes

- Copy `frontend/.env.example` to `frontend/.env.local` only if you need local overrides (`*.env` / `.env.*` are Git-ignored).
- **`VITE_API_BASE_URL`** defaults to `/api/v1` (same-origin). Because Vite proxies `/api`, `/health`, and `/ready` to `http://127.0.0.1:8000` with `changeOrigin: false`, browser requests remain same-origin and preserve backend `Origin` allowlist checks.
- **HTTPS & Secure Cookie Requirements (for `VF-020`–`VF-022`):** The FastAPI backend enforces `AUTH_COOKIE_SECURE=true` by default (`__Host-vf_session`, `__Host-vf_challenge`, `__Host-vf_csrf`). Production deployments behind Caddy must serve both frontend and `/api/v1` over HTTPS on the same origin. Local plain-HTTP auth testing later (`VF-022`) will require either local HTTPS termination or explicit temporary `APP_ENV=development` + `AUTH_COOKIE_SECURE=false` on the backend—never weakening production defaults.
- **Zero Secrets in Browser Builds:** Never place `DATABASE_URL`, `AUTH_CSRF_SECRET`, `AUTH_HASH_PEPPER`, `TOTP_ENCRYPTION_KEYS`, or OAuth tokens in any `frontend/.env*` file. Never store authentication tokens or credentials in `localStorage` or `sessionStorage`.

## Architectural Boundaries

- **API-Only Communication:** The frontend communicates exclusively with the FastAPI backend via versioned HTTP APIs. It never connects directly to PostgreSQL, the AI worker, or third-party AI/publishing services.
- **No Private Credentials:** Only non-sensitive public configuration (such as `VITE_API_BASE_URL`) is exposed to browser builds.
- **Logical Channel Isolation:** UI views and API requests are scoped by channel context so future channels remain cleanly separated alongside **TwistLoop**.
- **No Build Artifacts in Git:** `node_modules/`, `.vite/`, and `dist/` are excluded via the repository `.gitignore`.

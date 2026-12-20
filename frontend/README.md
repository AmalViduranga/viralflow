# Frontend

Admin web application for managing ViralFlow channels, editorial workflows, content approvals, publishing schedules, and analytics.

> **Status:** Frontend foundation, design system, and responsive shell implemented (`VF-017`–`VF-019` — React 19, TypeScript strict mode, Vite 8, Tailwind CSS v4, React Router 8, ESLint, Prettier, Vitest, React Testing Library, project-local Node `22.24.0` LTS, hardened `VITE_API_BASE_URL` validation, ViralFlow UI Design V1 semantic tokens, self-hosted Inter & Space Grotesk fonts, folded V/play `<Logo />` + favicon, FOUC-free dark/light theme management, accessible UI primitives, collapsible desktop sidebar, mobile bottom navigation + `More` drawer, centralized routes `/login`, `/overview`, `/channels`, `/sessions`, `/settings`, and 404 handling). Backend API client & cookie auth state (`VF-020`), login/MFA interfaces (`VF-021`), live auth verification (`VF-022`), overview & health (`VF-023`), settings & multi-device sessions (`VF-024`), PWA support (`VF-025`), and frontend CI (`VF-026`) are planned in Milestone 03.

## Implemented Tooling & Stack (`VF-017`–`VF-019`)

- **Core & Routing:** React 19, TypeScript (strict mode + `noUncheckedIndexedAccess`), Vite 8, React Router 8 (`react-router`), npm (`package-lock.json`)
- **Design System & Typography:** Tailwind CSS v4 (`@tailwindcss/vite`), semantic CSS variables for Dark (default) and Light themes (WCAG AA verified), self-hosted `@fontsource-variable/inter` and `@fontsource-variable/space-grotesk` (zero runtime external font requests), `lucide-react`, `clsx`, `tailwind-merge`
- **Code Quality:** ESLint 10 flat config (`typescript-eslint`, `eslint-plugin-react-hooks`, `eslint-plugin-react-refresh`, `eslint-config-prettier`) and Prettier 3 aligned with root `.editorconfig`
- **Testing:** Vitest 5, jsdom, React Testing Library, `@testing-library/jest-dom`, `@testing-library/user-event`

Future libraries (TanStack Query, React Hook Form, Zod, Recharts, Motion) will be introduced only when required by their respective Milestone 03 tasks.

## Directory Structure

```text
frontend/
├── public/
│   └── favicon.svg                 # ViralFlow folded V/play brand mark (viewBox 0 0 40 40)
├── src/
│   ├── app/
│   │   ├── App.tsx                 # Branded ViralFlow UI Design V1 foundation shell
│   │   ├── App.test.tsx            # Accessible shell & theme toggle smoke test
│   │   └── ThemeProvider.tsx       # Dark-default theme state provider
│   ├── components/
│   │   └── ui/
│   │       ├── Alert.tsx           # Semantic status/alert feedback banners
│   │       ├── Badge.tsx           # Neutral, accent, and status badges
│   │       ├── Button.tsx          # Accessible multi-variant action button
│   │       ├── Card.tsx            # Surface card primitives
│   │       ├── Input.tsx           # Accessible input with label/hint/error ARIA links
│   │       ├── Logo.tsx            # Folded V/play mark & wordmark variants
│   │       ├── Skeleton.tsx        # Reduced-motion-aware loading placeholder
│   │       ├── ThemeToggle.tsx     # Keyboard-accessible dark/light switch
│   │       ├── index.ts            # Barrel exports
│   │       └── ui.test.tsx         # Component variant, keyboard & ARIA tests
│   ├── hooks/
│   │   └── useTheme.ts             # Theme context hook
│   ├── lib/
│   │   ├── cn.ts                   # clsx + tailwind-merge helper
│   │   ├── env.ts                  # Hardened public VITE_API_BASE_URL validator
│   │   ├── env.test.ts             # Environment validation regression tests
│   │   ├── theme.ts                # Safe localStorage theme persistence & DOM helpers
│   │   └── theme.test.ts           # Theme persistence & storage failure tests
│   ├── styles/
│   │   └── index.css               # Tailwind CSS v4 + ViralFlow Dark/Light tokens
│   ├── test/
│   │   └── setup.ts                # Vitest + Testing Library setup
│   ├── types/
│   │   └── env.ts                  # Public frontend config types
│   ├── main.tsx                    # Entry point (self-hosted fonts + ThemeProvider)
│   └── vite-env.d.ts               # Vite ImportMetaEnv typing
├── .env.example                    # Public non-secret config template
├── .gitignore                      # Ignores isolated project-local .tools/ Node runtime
├── .nvmrc                          # Target Node LTS version (22.24.0)
├── .prettierrc / .prettierignore
├── eslint.config.js
├── index.html                      # FOUC-free pre-paint theme init + <title>ViralFlow</title>
├── package.json / package-lock.json
├── tsconfig.json / tsconfig.app.json / tsconfig.node.json
└── vite.config.ts
```

## Local Setup, Node Runtime & Scripts

Requires **Node.js `^22.22.2 || ^24.15.0 || >=26.0.0`** (see `frontend/.nvmrc`: `22.24.0`) so `npm ci` runs with zero `EBADENGINE` warnings. If your system Node is older, use a version manager (`nvm use`) or prepend the Git-ignored project-local runtime (`frontend/.tools/node`) to `PATH` without modifying global Node:

```powershell
$env:PATH = "$((Resolve-Path frontend\.tools\node).Path);$env:PATH"
Set-Location frontend
npm ci
```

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

## Environment Configuration & Security Boundaries

- Copy `frontend/.env.example` to `frontend/.env.local` only if you need local overrides (`*.env` / `.env.*` are Git-ignored).
- **`VITE_API_BASE_URL`** defaults to `/api/v1` (same-origin) and rejects embedded credentials, backslashes, control characters, query strings, fragments, and cross-origin relative normalizations.
- **HTTPS & Secure Cookies (for `VF-020`–`VF-022`):** The FastAPI backend enforces `AUTH_COOKIE_SECURE=true` by default (`__Host-vf_session`, `__Host-vf_challenge`, `__Host-vf_csrf`). Production deployments behind Caddy must serve frontend and `/api/v1` over HTTPS on the same origin.
- **Non-Sensitive UI Preferences Only:** Only non-sensitive UI preferences (`viralflow-theme` and `viralflow-sidebar-collapsed`) are stored in `localStorage`. Authentication credentials, session tokens, MFA secrets, and backend keys are never stored in browser storage or frontend `.env*` files.

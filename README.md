# ViralFlow

AI-powered short-form video generation, trend discovery, automated publishing and analytics platform for YouTube Shorts and Facebook Reels.

> **Project Status:** Milestones 01 (Database Foundation), 02 (Authentication & Access Control, PR #18), 03 (Frontend Foundation & Admin Dashboard, PR #29), and **04 (Channel Management & Publishing Foundation, merged into `dev` via PR #40 and promoted to `main` via PR #41)** are complete. **Milestone 05 (`VF-037`–`VF-046`: Background Job Queue & AI Worker Foundation)** is implemented and locally verified on `feature/job-queue-ai-worker`, pending PR review and merge into `dev` (updated CI workflow runs remotely once pushed).
> - **Backend (`v0.1.0`):** **14** SQLAlchemy 2.x ORM tables (`5` core/channel: `users`, `channels`, `channel_settings`, `channel_schedule_slots`, `social_accounts`; `6` auth/audit: `auth_sessions`, `auth_challenges`, `auth_totp_credentials`, `auth_recovery_codes`, `auth_rate_limits`, `audit_logs`; `3` Milestone 05 job queue: `jobs`, `job_attempts`, `worker_heartbeats`) plus `alembic_version`; Alembic revisions `c6706b1eb6ae`, `41b22b63caf2`, `7e3c9b4d1a2f`, and `9f4a2c8e6b1d` (verified on PostgreSQL 17 CI and applied with zero drift to the Neon development database in `VF-038B`); all 14 `/api/v1/auth`, 19 `/api/v1/channels`, and 6 `/api/v1/jobs` endpoints; CLI admin commands; FastAPI-independent `app.jobs` queue/lifecycle package; and GitHub Actions CI covering offline `-W error` tests on AMD64 and Linux ARM64, PostgreSQL 17 migrations, authentication/channel concurrency (`16` scenarios), and job queue concurrency (`28` scenarios).
> - **AI Worker (`ai-worker/`, `v0.1.0`):** Standalone Python 3.13 background worker reusing `backend` domain/ORM modules via local editable packaging (`-e ../backend`) with zero FastAPI/auth coupling, conservative DB pool (`pool_size=2, max_overflow=0`), isolated `subprocess.Popen` execution with static allowlisted handler factories and minimal environment, 5-point lease fencing, hard execution deadlines, cooperative cancellation, crash recovery sweeps, Neon-safe `--once` and `--idle-exit-seconds` development modes, `--daemon` production mode, and non-production-gated mock verification handlers (`mock_noop`, `mock_pipeline_simulation`) hard-blocked in production.
> - **Frontend (React 19 + TypeScript + Tailwind v4):** ViralFlow UI Design V1 (dark/light themes, self-hosted fonts), responsive desktop/mobile shell (4 primary mobile tabs: Overview, Channels, Jobs, More), typed cookie/CSRF API client, protected routing, login/MFA/recovery UI, live Overview dashboard (system health, channel readiness, and Background Queue & Workers), owner-scoped Global Channel Selector, Sessions & Security Settings, full `/channels` workspace & 8-step guided wizard, route-lazy `/jobs` and `/jobs/:jobId` monitoring dashboard with Neon-safe conditional 15s active-job polling, dev-only `Run Mock Job` workflow with fail-closed capability gating, static-only production PWA, and Frontend CI.
> - **Not Yet Operational (Future Milestones 06–15):** Real Google/YouTube and Meta/Facebook OAuth token exchange, real AI content generation, TTS/FFmpeg video rendering, automated scheduling/publishing workers, platform analytics ingestion, remaining 10 domain tables (`trends`, `content_ideas`, `scripts`, `videos`, `media_assets`, `schedules`, `publications`, `publication_attempts`, `analytics_snapshots`, `api_usage`), AWS EC2/Caddy HTTPS deployment, and physical mobile device PWA installation.

## Project Overview

ViralFlow is a single-developer software engineering platform designed to orchestrate the end-to-end lifecycle of original short-form vertical video content—from topic discovery and script generation to programmatic video rendering, scheduled multi-platform publishing, and performance analytics.

The initial launch focuses on an editorial channel named **TwistLoop**, publishing to **YouTube Shorts** and **Facebook Reels**, while supporting unlimited independent channels. Initial predefined content niches include:

- **Comedy & Memes** (`comedy_memes`)
- **Mystery & Horror** (`mystery_horror`)
- **Trending Topics** (`trending_topics`)

Channels also support channel-owned **custom niches** (up to 5 custom niches and 10 total niches per channel) without source-code changes.

## Project Goals

- **Original Content Creation:** Build a repeatable, quality-controlled workflow for generating original short-form videos using AI providers, licensed media, and programmatic animations.
- **Monetization Readiness:** Support consistent editorial output, content review, and cross-platform analytics aligned with platform monetization policies.
- **Software Engineering & DevOps Practice:** Apply production-oriented architecture, containerization, automated CI/CD, observability, and cost-efficient cloud operations in a transparent public portfolio repository.

## Planned Capabilities (Milestones 06–15)

The core control-plane, authentication, multi-channel configuration, PostgreSQL job queue, and standalone worker runtime are implemented through Milestone 05. The media/AI/publishing capabilities below remain **planned** for Milestones 06–15:

- **Trend Discovery:** Collect and rank timely topic ideas aligned with each channel's editorial guidelines.
- **AI Content Generation:** Generate scripts, metadata, voiceovers, and visual assets through configurable AI and text-to-speech providers (starting with the Gemini API).
- **Automated Video Rendering:** Assemble vertical short-form videos using FFmpeg, FFprobe, Python media processing, licensed media assets, and programmatic graphics/animations.
- **Automated Publishing:** Publish approved videos and metadata to YouTube Shorts and Facebook Reels using server-managed OAuth integrations.
- **Performance Analytics:** Ingest platform metrics to track reach, retention, and publishing performance per channel and niche.

## Technology Stack

| Layer | Technologies |
| --- | --- |
| **Frontend** | React 19, TypeScript, Vite 8, Tailwind CSS v4, React Router 8, TanStack Query 5, Vitest 5 |
| **Backend** | Python 3.13, FastAPI, PostgreSQL 17, SQLAlchemy 2.x, Psycopg 3, Alembic, Argon2id, Cryptography |
| **AI Worker Runtime** | Standalone Python 3.13 process (`ai-worker/`), SQLAlchemy 2.x, Psycopg 3, Pydantic v2, isolated subprocess execution *(AI/TTS/FFmpeg providers planned in Milestones 06–12)* |
| **Infrastructure & DevOps** | GitHub Actions (AMD64 & Linux ARM64), planned AWS EC2 (Ubuntu Server 24.04 LTS ARM64), Docker, Docker Compose, Caddy reverse proxy, Terraform (later phase) |

## High-Level Architecture

ViralFlow separates interactive control-plane operations from compute-intensive media generation. The frontend communicates exclusively with the FastAPI backend over HTTP APIs, PostgreSQL serves as both the primary datastore and a lightweight database-backed job queue (`FOR UPDATE SKIP LOCKED`), and a dedicated AI worker processes background jobs asynchronously outside HTTP request handlers.

```mermaid
flowchart LR
    Admin["Admin Dashboard (React / TypeScript)"] -->|REST API| Backend["FastAPI Backend"]
    Backend -->|Read / Write & Job Queue| DB[("PostgreSQL 17")]
    Worker["AI Worker (Python)"] -->|SKIP LOCKED Claim & Heartbeats| DB
    Worker -.->|Planned M06-M10| AI["External AI Providers (Gemini / TTS)"]
    Worker -.->|Planned M11-M12| Render["Video Rendering (FFmpeg / Python)"]
    Backend -.->|Planned M13-M14| Platforms["YouTube Shorts & Facebook Reels"]
```

## Monorepo Structure

```text
viralflow/
├── .github/                  # PR template and GitHub Actions CI (Backend/Worker PG17 + ARM64, Frontend CI)
│   ├── workflows/
│   └── pull_request_template.md
├── frontend/                 # React 19 + TypeScript + Tailwind v4 admin dashboard, channel wizard, Jobs UI & static-only PWA
├── backend/                  # FastAPI backend (14 ORM tables, Alembic migrations, /api/v1/auth, /channels, /jobs, app/jobs, CLI, CI verifiers)
├── ai-worker/                # Standalone Python 3.13 background worker (isolated subprocess execution, heartbeats, crash recovery, gated mocks)
├── infrastructure/           # Planned deployment, reverse proxy, IaC, and monitoring configs
├── scripts/                  # Development, deployment, and backup automation scripts
├── docs/                     # Architecture, API, deployment, development, and ADR docs
├── HowtoRunProject.md        # Step-by-step local run instructions (Windows PowerShell & Linux)
├── .editorconfig             # Cross-editor formatting defaults
├── .gitattributes            # Cross-platform line-ending and binary rules
├── .gitignore                # Repository hygiene and secret/media exclusions
└── README.md                 # Project overview and architectural reference
```

## Component Responsibilities

- **`frontend/`** — Admin web interface for channel management, background job monitoring, session security, and future editorial review/analytics. Communicates solely with the backend API and never handles private credentials. See [frontend/README.md](frontend/README.md).
- **`backend/`** — Core API service responsible for authentication, multi-channel domain workflows, channel isolation, PostgreSQL persistence, Alembic migrations, job queue services, and future server-side publishing integrations. See [backend/README.md](backend/README.md).
- **`ai-worker/`** — Dedicated asynchronous background worker consuming jobs from the PostgreSQL queue via `FOR UPDATE SKIP LOCKED`, enforcing 5-point lease fencing, hard execution deadlines, subprocess isolation, and crash recovery. See [ai-worker/README.md](ai-worker/README.md).
- **`infrastructure/`** — Planned container definitions, Caddy reverse proxy configuration, monitoring setup, and Terraform IaC. See [infrastructure/README.md](infrastructure/README.md).
- **`scripts/`** — Operational helper scripts for local development, deployment, and database backups. See [scripts/README.md](scripts/README.md).
- **`docs/`** — Technical documentation, architecture diagrams, API specifications, operations runbooks, and ADRs (`ADR-0001`–`ADR-0004`). See [docs/README.md](docs/README.md).

## Multi-Channel Design

Although ViralFlow launches with **TwistLoop**, the data model, job queue, and publishing layer support multiple independent channels without redesign:

- Each channel maintains isolated configuration, predefined and custom niches, branding, automation controls, and DST-safe weekly schedules.
- Publishing destinations (YouTube Shorts, Facebook Reels, and extensible future platforms) and background jobs are strictly scoped by `channel_id` and `owner_id`.
- Per-channel active job caps (`1`), queued job caps (`25`), and priority aging prevent one noisy channel from starving other channels.

## Development Status

### Completed (Merged to `dev` & `main`)
- **Milestone 01 — Database Foundation:** FastAPI backend (`v0.1.0`), SQLAlchemy 2.x + Psycopg 3, Alembic migration framework, initial 4 core ORM tables (`c6706b1eb6ae`), and PostgreSQL 17 CI migration verification.
- **Milestone 02 — Authentication & Access Control (PR #18):** Private single-administrator auth (`/api/v1/auth/*`), Argon2id hashing, multi-device sessions, AES-256-GCM TOTP MFA & recovery codes, pre-auth/session CSRF, CORS/Origin/trusted-proxy controls, PostgreSQL progressive rate limiting, channel-ownership authorization, CLI admin commands, revision `41b22b63caf2`, and Linux ARM64 CI.
- **Milestone 03 — Frontend Foundation & Admin Dashboard (PR #29):** React 19 + TypeScript + Vite 8 + Tailwind v4 UI Design V1, responsive shell, cookie/CSRF API client, protected routing, login/MFA/recovery UI, live Overview system health, Sessions & Security Settings, static-only production PWA, and Frontend CI.
- **Milestone 04 — Channel Management & Publishing Foundation (`dev` PR #40, `main` PR #41):** Multi-channel schema extensions & normalized `channel_schedule_slots` (`7e3c9b4d1a2f`), all 19 `/api/v1/channels/*` endpoints, responsive `/channels` dashboard, 8-step guided channel wizard, Global Channel Selector, Overview channel readiness, and owner-verified live TwistLoop setup.

### Implemented on `feature/job-queue-ai-worker` (Pending PR Review & Merge into `dev`)
- **Milestone 05 — Background Job Queue & AI Worker Foundation (`VF-037`–`VF-046`):**
  - Architecture specs (`docs/architecture/background-job-queue-design.md`, `docs/architecture/ai-worker-design.md`), REST contract (`docs/api/jobs-api.md`), and `ADR-0004`
  - Additive Alembic revision `9f4a2c8e6b1d` adding `jobs`, `job_attempts`, and `worker_heartbeats` (`14` application tables + `alembic_version`, applied with zero drift to Neon dev in `VF-038B`)
  - FastAPI-independent PostgreSQL job queue repository & transactional lifecycle service (`backend/app/jobs/`): `FOR UPDATE SKIP LOCKED`, 5-point lease fencing, `request_fingerprint` idempotency, capacity & fairness controls, crash recovery sweeps, channel archival cancellation hook, and opt-in 30-day leaf-first retention
  - Standalone Python 3.13 `ai-worker/` runtime (`worker/`): isolated `subprocess.Popen` execution with static allowlisted handler factories, heartbeat supervision, hard execution deadlines, cooperative cancellation, sandboxed attempt workspaces, Neon-safe `--once` / `--idle-exit-seconds` dev modes, `--daemon` prod mode, and non-production-gated mock pipeline handlers
  - All 6 `/api/v1/jobs*` REST endpoints (`backend/app/api/routes/jobs.py`) and responsive `/jobs` + `/jobs/:jobId` + Overview Queue Card + dev-only `Run Mock Job` UI (`frontend/src/features/jobs/`) with Neon-safe conditional 15s active-job polling and fail-closed mock capability gating
  - Expanded AMD64 & Linux ARM64 CI workflow (`.github/workflows/backend-migrations.yml`) covering `ai-worker/**`, 28 PostgreSQL 17 job queue concurrency scenarios, and dedicated disposable PostgreSQL 17 worker stability verification *(pending remote CI run upon owner push)*

### Planned (Milestones 06–15 — Not Yet Implemented)
- Trend discovery, content idea generation, and AI script/metadata generation (`Gemini` / configurable providers)
- TTS voice synthesis, licensed media fetching, programmatic animations, and FFmpeg/FFprobe video rendering
- Real Google/YouTube Data API and Meta/Facebook Graph API OAuth flows, token refresh, and automated publishing
- Platform analytics ingestion and analytics-driven schedule optimization
- Remaining 10 domain ORM tables (`trends`, `content_ideas`, `scripts`, `videos`, `media_assets`, `schedules`, `publications`, `publication_attempts`, `analytics_snapshots`, `api_usage`)
- Docker Compose stacks, Caddy HTTPS reverse proxy, AWS EC2 ARM64 production deployment, and Terraform IaC

## Branching Strategy

| Branch | Purpose |
| --- | --- |
| `main` | Stable, production-ready code |
| `dev` | Primary integration and active development branch |
| `feature/*` | New application functionality |
| `fix/*` | Bug fixes for non-production issues |
| `hotfix/*` | Urgent production fixes |
| `chore/*`, `docs/*`, `ci/*`, `infra/*`, `test/*` | Maintenance, documentation, CI/CD, infrastructure, and test updates |

Standard feature branches are created from `dev` and merged back into `dev` via pull requests using merge commits; releases are promoted from `dev` into `main` via pull requests.

## Cost-Conscious Deployment & Security

- **Zero Out-of-Pocket Target:** Compact single-host architecture (~2 vCPU, 2 GiB RAM Ubuntu 24.04 LTS ARM64 target), PostgreSQL-backed job queue (no Redis/Celery broker), bounded connection pools (`1` FastAPI max `3` + `1` Worker max `2` = `5` max DB connections), and Neon-safe idle worker shutdown (`--once` / `--idle-exit-seconds`) plus conditional frontend polling.
- **Public Repository Security Hygiene:** Zero secrets in Git (`.env*` excluded), strict frontend/backend credential boundary, MFA + CSRF + Origin enforcement, production mock lockout across API/worker/frontend layers, static allowlisted subprocess handler factories, and static-only PWA caching (zero private API data in Cache Storage or `localStorage`).

For exact local setup and run commands, see [HowtoRunProject.md](HowtoRunProject.md).

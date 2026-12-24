 # ViralFlow

AI-powered short-form video generation, trend discovery, automated publishing and analytics platform for YouTube Shorts and Facebook Reels.

> **Project Status:** Milestones 01 (Database Foundation), 02 (Authentication & Access Control, PR #18), and 03 (Frontend Foundation & Admin Dashboard, PR #29) are merged into `dev`, and **Milestone 04 (`VF-027`–`VF-036`: Channel Management & Publishing Foundation)** is implemented and CI-verified on `feature/channel-management` pending PR review and merge into `dev`.
> - **Backend (`v0.1.0`):** **11** SQLAlchemy 2.x ORM tables (`5` core/channel: `users`, `channels`, `channel_settings`, `channel_schedule_slots`, `social_accounts`; `6` auth/audit: `auth_sessions`, `auth_challenges`, `auth_totp_credentials`, `auth_recovery_codes`, `auth_rate_limits`, `audit_logs`) plus `alembic_version`; Alembic revisions `c6706b1eb6ae`, `41b22b63caf2`, and `7e3c9b4d1a2f` (verified on PostgreSQL 17 CI and applied with zero drift to the Neon development database); all 14 `/api/v1/auth` endpoints, all 19 `/api/v1/channels` endpoints, CLI admin commands, and GitHub Actions CI (`568` offline `-W error` tests on x86_64 and Linux ARM64, PostgreSQL 17 migration checks, and `16` real PostgreSQL 17 integration & concurrency scenarios).
> - **Frontend (React 19 + TypeScript + Tailwind v4):** ViralFlow UI Design V1 (dark/light themes, self-hosted fonts), responsive desktop/mobile navigation, typed cookie/CSRF API client, protected routing, login/MFA/recovery UI, live `/health` + `/ready` & channel readiness Overview dashboard (workspace-wide and selected-channel modes), owner-scoped Global Channel Selector, multi-device session & security settings management, live `/channels`, `/channels/new`, `/channels/:channelId`, and `/channels/:channelId/edit` multi-channel workspace with confirmed lifecycle controls and complete 8-step guided wizard, static-only production PWA, and GitHub Actions Frontend CI (`92` tests across `17` suites, production build, PWA artifact verification, `0` high/critical audit vulnerabilities).
> - **Live Development Verification:** Read-only Neon development checks and owner-controlled live testing verified administrator bootstrap/login/MFA/recovery/session revocation (`VF-022`, `VF-024`) and initial multi-channel **TwistLoop** configuration (`VF-036`: active channel, 8-step wizard configuration, safe manual non-publishing defaults, 14 enabled weekly schedule slots, 2 pending pre-OAuth destinations with zero stored credentials/tokens). Post-activation lifecycle transitions (`update`, `pause`, `resume`, `archive`, `reactivate`) are fully verified by automated backend/frontend tests and real PostgreSQL 17 CI concurrency tests.
> - **Not Yet Operational (Future Milestones):** Real Google/YouTube and Meta/Facebook OAuth token exchange, AI content generation (`ai-worker`), TTS/FFmpeg video rendering, automated scheduling/publishing workers, analytics ingestion, remaining 12 domain tables (`trends`..`api_usage`), AWS EC2/Caddy HTTPS deployment, and physical mobile device PWA installation.

## Project Overview

ViralFlow is a single-developer software engineering platform designed to orchestrate the end-to-end lifecycle of original short-form vertical video content—from topic discovery and script generation to programmatic video rendering, scheduled multi-platform publishing, and performance analytics.

The initial launch focuses on a single editorial channel named **TwistLoop**, publishing to **YouTube Shorts** and **Facebook Reels**. Initial content categories include:

- Original trending meme-inspired comedy
- Original funny animal and cartoon stories
- Interesting facts
- What-if scenarios
- Science and technology
- Current trending topics

## Project Goals

- **Original Content Creation:** Build a repeatable, quality-controlled workflow for generating original short-form videos using AI providers, licensed media, and programmatic animations.
- **Monetization Readiness:** Support consistent editorial output, content review, and cross-platform analytics aligned with platform monetization policies.
- **Software Engineering & DevOps Practice:** Apply production-oriented architecture, containerization, automated CI/CD, observability, and cost-efficient cloud operations in a transparent public portfolio repository.

## Planned Capabilities

All capabilities listed below are **planned** and will be delivered incrementally across upcoming development phases:

- **Trend Discovery:** Collect and rank timely topic ideas aligned with each channel's editorial guidelines.
- **AI Content Generation:** Generate scripts, metadata, voiceovers, and visual assets through configurable AI and text-to-speech providers (starting with the Gemini API).
- **Automated Video Rendering:** Assemble vertical short-form videos using FFmpeg, FFprobe, Python media processing, licensed media assets, and programmatic graphics/animations.
- **Editorial Review Dashboard:** Provide an authenticated admin interface for managing channels, reviewing generated drafts, approving schedules, and monitoring background jobs.
- **Automated Publishing:** Publish approved videos and metadata to YouTube Shorts and Facebook Reels using server-managed OAuth integrations.
- **Performance Analytics:** Ingest platform metrics to track reach, retention, and publishing performance per channel and category.

## Planned Technology Stack

| Layer | Planned Technologies |
| --- | --- |
| **Frontend** | React, TypeScript, Vite, Tailwind CSS, shadcn/ui |
| **Backend** | Python, FastAPI, PostgreSQL, SQLAlchemy, Alembic |
| **AI & Media Processing** | Gemini API, configurable AI providers, TTS providers, FFmpeg, FFprobe, Python media processing, licensed media providers, programmatic graphics & animations |
| **Infrastructure & DevOps** | AWS EC2 (Ubuntu Server 24.04 LTS, ARM64-compatible), Docker, Docker Compose, Caddy reverse proxy, GitHub Actions, Terraform (later phase), CloudWatch & application monitoring |

## High-Level Architecture

ViralFlow separates interactive control-plane operations from compute-intensive media generation. The frontend communicates exclusively with the FastAPI backend over HTTP APIs, PostgreSQL serves as both the primary datastore and a lightweight database-backed job queue, and a dedicated AI worker processes generation and rendering jobs asynchronously.

```mermaid
flowchart LR
    Admin["Admin Dashboard (React / TypeScript)"] -->|REST API| Backend["FastAPI Backend"]
    Backend -->|Read / Write & Job Queue| DB[("PostgreSQL")]
    Worker["AI Worker (Python)"] -->|Poll / Update Jobs| DB
    Worker -->|Scripts, Prompts & TTS| AI["External AI Providers (Gemini / TTS)"]
    Worker -->|Assemble Media| Render["Video Rendering (FFmpeg / Python)"]
    Backend -->|Scheduled Publish & Analytics| Platforms["YouTube Shorts & Facebook Reels"]
```

## Monorepo Structure

```text
viralflow/
├── .github/                  # PR template and GitHub Actions CI (Backend PostgreSQL 17 + ARM64, Frontend CI)
│   ├── workflows/
│   └── pull_request_template.md
├── frontend/                 # React 19 + TypeScript + Tailwind v4 admin dashboard, 8-step channel workspace & static-only PWA
├── backend/                  # FastAPI backend (11 ORM tables, Alembic migrations, /api/v1/auth + /api/v1/channels, CLI, CI verifiers, offline tests)
├── ai-worker/                # Planned background AI and FFmpeg media worker
├── infrastructure/           # Deployment, reverse proxy, IaC, and monitoring configs
│   ├── docker/
│   ├── terraform/
│   ├── caddy/
│   └── monitoring/
├── scripts/                  # Development, deployment, and backup automation scripts
│   ├── development/
│   ├── deployment/
│   └── backup/
├── docs/                     # Architecture, API, deployment, development, and ADR docs
│   ├── architecture/
│   ├── api/
│   ├── deployment/
│   ├── development/
│   └── decisions/
├── .editorconfig             # Cross-editor formatting defaults
├── .gitattributes            # Cross-platform line-ending and binary rules
├── .gitignore                # Repository hygiene and secret/media exclusions
└── README.md                 # Project overview and architectural reference
```

## Component Responsibilities

- **`frontend/`** — Admin web interface for channel management, content review, job monitoring, and analytics visualization. Communicates solely with the backend API and never handles private provider credentials. See [frontend/README.md](frontend/README.md).
- **`backend/`** — Core API service responsible for authentication, domain workflows, channel isolation, PostgreSQL persistence, Alembic migrations, job submission, and server-side publishing integrations. See [backend/README.md](backend/README.md).
- **`ai-worker/`** — Asynchronous background worker for trend enrichment, AI provider calls, TTS synthesis, programmatic graphics, and FFmpeg/FFprobe video rendering, consuming jobs from the PostgreSQL-backed queue. See [ai-worker/README.md](ai-worker/README.md).
- **`infrastructure/`** — Environment-agnostic container definitions, Caddy reverse proxy configuration, monitoring setup, and future Terraform infrastructure-as-code. See [infrastructure/README.md](infrastructure/README.md).
- **`scripts/`** — Operational helper scripts for local development workflows, server deployment routines, and database/configuration backups. See [scripts/README.md](scripts/README.md).
- **`docs/`** — Technical documentation, architecture diagrams, API specifications, deployment guides, developer guides, and Architecture Decision Records (ADRs). See [docs/README.md](docs/README.md).

## Multi-Channel Design

Although ViralFlow will launch with a single editorial brand (**TwistLoop**), the data model, job pipeline, and publishing layer are designed from the outset to support multiple independent channels without re-architecting:

- Each channel maintains isolated configuration, content categories, prompt templates, media branding, and scheduling policies.
- Publishing destinations (such as YouTube Shorts and Facebook Reels) and their server-managed OAuth credentials are scoped per channel.
- Media outputs, analytics records, and background jobs are partitioned logically by channel identifier.

## Development Status

### Completed
- Repository initialization and monorepo directory scaffolding
- Root, component, architecture, API, threat-model, ADR, and authentication operations documentation
- Cross-platform Git configuration (`.gitignore`, `.gitattributes`, `.editorconfig`) and pull request template
- FastAPI backend (`v0.1.0`) with `GET /health`, `GET /ready`, environment-aware OpenAPI/Swagger docs, centralized Pydantic v2 settings (`backend/.env.example`), production safeguards, and UTC console logging
- PostgreSQL database foundation (`SQLAlchemy 2.x` + `Psycopg 3`), **11** ORM models (`users`, `channels`, `channel_settings`, `channel_schedule_slots`, `social_accounts`, `auth_sessions`, `auth_challenges`, `auth_totp_credentials`, `auth_recovery_codes`, `auth_rate_limits`, `audit_logs`), and Alembic revisions `c6706b1eb6ae`, `41b22b63caf2`, and `7e3c9b4d1a2f` (CI-verified on PostgreSQL 17 and applied with zero drift to the Neon development database)
- Complete private single-administrator authentication backend (`/api/v1/auth/*`): Argon2id hashing, multi-device sessions, TOTP MFA & AES-256-GCM encryption, recovery codes, pre-auth & session CSRF, CORS/Origin/trusted-proxy controls, PostgreSQL progressive rate limiting, channel-ownership authorization helpers, and interactive CLI management commands (`bootstrap-admin`, `reset-password`, `reset-mfa`, `rotate-totp-key`, `revoke-all-sessions`)
- Complete multi-channel management & publishing foundation backend (`/api/v1/channels/*`, `VF-028`–`VF-032`): owner-scoped CRUD & non-destructive lifecycle transitions (`draft`, `active`, `paused`, `archived`), permanent post-activation slug immutability, independent audience/localization/multi-niche (predefined + custom) settings, centralized 15–60s Shorts/Reels duration bounds, automation safety guardrails & channel-local daily quotas, normalized DST-safe weekly schedule slots, pre-OAuth YouTube Shorts & Facebook Reels destination configuration, optimistic concurrency, and sanitized audit logging
- Automated GitHub Actions CI verifying backend offline `-W error` `pytest` suites (`568` tests), disposable PostgreSQL 17 migrations & `16` multi-connection concurrency scenarios, Linux ARM64 (`ubuntu-24.04-arm`, Python 3.13) runtime compatibility, and Frontend CI (`92` tests, production build, PWA artifact & security check, `npm audit`)
- React 19 + TypeScript + Vite 8 + Tailwind CSS v4 admin dashboard (`VF-017`–`VF-026`, `VF-033`–`VF-036`): ViralFlow UI Design V1, responsive navigation shell, typed cookie/CSRF API client, protected routing, login/MFA/recovery UI, live `/health` & `/ready` + channel readiness Overview dashboard, owner-scoped Global Channel Selector, multi-device sessions & security settings, full `/channels` dashboard, channel detail view, and 8-step guided channel creation/editing wizard, plus static-only production PWA

### Planned (Not Yet Implemented / Not Operational Yet)
- Real Google/YouTube Data API and Meta/Facebook Graph API OAuth flows, token encryption/refresh, and automated publishing execution
- Remaining 12 domain ORM models (`trends`, `content_ideas`, `scripts`, `videos`, `media_assets`, `schedules`, `jobs`, `job_attempts`, `publications`, `publication_attempts`, `analytics_snapshots`, `api_usage`)
- AI worker (`ai-worker/`), provider abstractions (Gemini / TTS), programmatic graphics, FFmpeg rendering pipeline, and autonomous scheduling workers
- Platform analytics ingestion and analytics-driven schedule optimization
- Docker Compose stacks, Caddy HTTPS reverse proxy configuration, AWS EC2 production deployment, physical-device PWA installation testing, and Terraform modules

## Branching Strategy

ViralFlow follows a structured Git workflow tailored for clean history and controlled releases:

| Branch | Purpose |
| --- | --- |
| `main` | Stable, production-ready code |
| `dev` | Primary integration and active development branch |
| `feature/*` | New application functionality |
| `fix/*` | Bug fixes for non-production issues |
| `hotfix/*` | Urgent production fixes |
| `chore/*` | Maintenance, tooling, and configuration updates |
| `docs/*` | Documentation additions and updates |
| `ci/*` | CI/CD pipeline changes |
| `infra/*` | Infrastructure and deployment configuration changes |
| `test/*` | Automated testing improvements |

- Standard development branches are created from `dev` and merged back into `dev` via pull requests.
- Production releases are promoted from `dev` into `main` via pull requests.
- Pull requests use **merge commits** to preserve clear branch ancestry and task history.

## Cost-Conscious Deployment Strategy

ViralFlow is engineered to run reliably within a **zero out-of-pocket initial operating budget**, utilizing eligible AWS credits and free-tier or free-quota services:

- **Compact Compute Footprint:** Designed to operate on a single resource-constrained AWS EC2 instance (~2 vCPUs, 2 GiB RAM) running Ubuntu Server 24.04 LTS with ARM64 compatibility.
- **Minimal Service Overhead:** Uses PostgreSQL for both relational persistence and a database-backed job queue, avoiding the memory and operational overhead of separate message brokers until scale warrants them.
- **Controlled Concurrency:** Background video rendering and AI jobs will enforce strict concurrency and disk-cleanup limits to fit within tight CPU, RAM, and storage budgets.
- **Portability:** Containerized services with Caddy TLS termination allow straightforward migration between hosts or scaling out in later phases.

## Security Considerations

Because ViralFlow is developed in a public repository, security hygiene is enforced by design:

- **Zero Secrets in Version Control:** Environment files (`.env*`), SSH keys, PEM certificates, AWS credentials, OAuth tokens, and service account files are strictly excluded via `.gitignore` and never committed.
- **Strict Frontend/Backend Boundary:** Private AI API keys, database credentials, and social publishing tokens remain exclusively on the server; the frontend communicates only with authenticated backend endpoints.
- **Channel Credential Isolation:** OAuth access and refresh tokens for YouTube and Facebook are managed server-side and isolated per channel.
- **Ephemeral Media Storage:** Generated videos, temporary audio files, downloaded stock assets, and model artifacts remain outside Git and are stored in dedicated runtime/storage paths.
- **Transport & Access Hardening:** Production traffic will terminate TLS through Caddy, with least-privilege credentials and explicit security checks included in every pull request review.

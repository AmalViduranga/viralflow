 # ViralFlow

AI-powered short-form video generation, trend discovery, automated publishing and analytics platform for YouTube Shorts and Facebook Reels.

> **Project Status:** Early backend foundation phase. Monorepo scaffolding, FastAPI backend (`v0.1.0` with `GET /health` liveness, `GET /ready` database readiness, and environment-aware OpenAPI/Swagger docs), centralized Pydantic settings management, synchronous SQLAlchemy 2.x + Psycopg 3 database foundation, Alembic migration framework (no permanent schema revisions yet), standard-library console logging, and offline automated tests are implemented; business ORM domain models, authentication, frontend dashboard, AI workflows, publishing integrations, and deployment pipelines are planned and not yet implemented.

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
├── .github/                  # PR template and future GitHub Actions workflows
│   ├── workflows/
│   └── pull_request_template.md
├── frontend/                 # Planned React + TypeScript admin dashboard
├── backend/                  # FastAPI backend (initialized with /health, /ready, config, DB layer, logging, and tests)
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
- Root and component architectural documentation
- Cross-platform Git configuration (`.gitignore`, `.gitattributes`, `.editorconfig`)
- Pull request template for structured change reviews
- Initial FastAPI backend setup (`v0.1.0`) with `GET /health` liveness endpoint, OpenAPI/Swagger docs, pinned dependencies, and `pytest` suite
- Centralized backend environment configuration (`pydantic-settings`), `backend/.env.example`, production safeguards, and standard-library console logging
- PostgreSQL database foundation with synchronous SQLAlchemy 2.x, Psycopg 3 (`psycopg[binary]`), lazy connection pooling, request-scoped sessions, `GET /ready` readiness endpoint, and offline database tests
- Alembic migration framework (`alembic==1.20.1`) integrated with centralized settings, remote TLS validation, `Base.metadata`, and offline SQL generation tests (business models and initial schema revision planned)

### Planned (Not Yet Implemented)
- Backend ORM domain models, initial schema migration revisions, authentication, and business APIs
- Frontend React/TypeScript admin dashboard
- AI worker, provider abstractions, and FFmpeg rendering pipeline
- YouTube Shorts and Facebook Reels publishing & analytics integrations
- Docker Compose stacks, Caddy configuration, GitHub Actions CI/CD, and Terraform modules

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

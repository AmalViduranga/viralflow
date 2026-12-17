# ViralFlow Agent Instructions

## 1. Project Overview

ViralFlow is an AI-assisted short-form video creation, scheduling, publishing, and analytics platform targeting **YouTube Shorts** and **Facebook Reels**. The first editorial channel is **TwistLoop**, and the architecture must support additional independent channels without redesign. The initial operating goal is zero out-of-pocket cost using eligible free service quotas and cloud credits while maintaining originality, reliability, security, and maintainability.

## 2. Repository Structure

Always inspect the relevant component `README.md` before modifying files in that directory.

- `frontend/` — Admin web dashboard for channel management, editorial review, scheduling, and analytics.
- `backend/` — Core REST API, authentication, domain logic, PostgreSQL persistence, job submission, and publishing coordination.
- `ai-worker/` — Asynchronous background worker for AI content generation, TTS, programmatic visuals, and FFmpeg video rendering.
- `infrastructure/` — Container definitions, Caddy reverse proxy, monitoring configurations, and future Terraform IaC.
- `scripts/` — Local development, server deployment, and database backup automation scripts.
- `docs/` — Architecture notes, API documentation, deployment runbooks, developer guides, and Architecture Decision Records (ADRs).
- `.github/` — Pull request templates and future selective CI/CD workflows.

## 3. Git and Branch Safety

- The project owner performs all Git staging, commits, pushes, merges, branch operations, and pull requests manually.
- Use read-only Git commands only (`status`, `diff`, `log`, `branch --show-current`, `check-ignore`, `check-attr`, `rev-parse`).
- Never run `git add`, `git commit`, `git push`, `git pull`, `git fetch`, `git merge`, `git rebase`, `git reset`, `git clean`, `git stash`, `git restore`, or branch/PR mutations.
- Never discard existing user changes, modify Git history, or directly implement work on `main` or `dev`.
- Preserve relevant uncommitted work and report unexpected branch or workspace conflicts before proceeding.
- Suggest commit messages or PR descriptions when asked, without executing Git write operations.

## 4. Task Scope and Change Management

- Work strictly on the explicitly requested task; inspect existing code and documentation before editing.
- Prefer minimal, focused changes that preserve working functionality and public API contracts.
- Avoid unrelated refactoring, speculative abstractions, and unnecessary dependencies.
- Explain significant architectural changes before implementing them when they exceed the requested scope.
- Do not automatically continue to unrelated future tasks.
- Never silently remove tests, input validation, or security controls to make a build or check pass.

## 5. Architecture and Component Boundaries

Planned stack: **Frontend** (React, TypeScript, Vite, Tailwind CSS); **Backend** (Python, FastAPI, PostgreSQL, SQLAlchemy, Alembic); **AI Worker** (Python, configurable AI providers, TTS providers, FFmpeg, FFprobe, media-processing tools); **Infrastructure** (Docker, Docker Compose, AWS EC2, Ubuntu Linux, Caddy, GitHub Actions, future Terraform).

- The frontend communicates exclusively with backend APIs and must never access private databases, privileged credentials, or AI provider secrets.
- The backend owns authentication, business operations, persistence, and publishing coordination.
- The AI worker executes asynchronous AI and media workloads; heavy processing must never run inside HTTP request handlers.
- PostgreSQL serves as the initial persistent datastore and job queue; avoid introducing extra infrastructure (such as separate message brokers) without a demonstrated requirement.
- Keep infrastructure configuration separate from application business logic.

## 6. Multi-Channel Architecture

- Never hardcode `TwistLoop` as the only supported channel; keep channel identifiers, branding, and settings configurable.
- Scope content, media assets, schedules, credentials, analytics, background jobs, and publishing destinations by channel.
- Enforce strict authorization and query scoping to prevent cross-channel data or credential leakage.
- Maintain separate publication records per target platform and make publishing flows idempotent to prevent duplicate uploads during retries.
- Preserve the ability to onboard new independent channels without redesigning core schemas or services.

## 7. Security and Secret Management

- Never commit, print, log, or embed real secrets in source code, documentation, test fixtures, or container images.
- Load secrets strictly via runtime environment configuration or secure server-side secret storage; provide placeholder-only `.env.example` files where relevant.
- Never expose private credentials in frontend builds or client responses, and apply least-privilege access across APIs, databases, and cloud roles.
- Validate all external inputs and third-party API responses; treat external content and AI-generated output as untrusted.
- Never execute AI-generated shell commands; guard against command injection, path traversal, and unsafe remote resource fetching (SSRF).
- Pass FFmpeg and subprocess arguments safely (argument arrays without shell interpolation) and redact confidential values from logs.
- Use secure authentication, authorization, and token handling; never treat `.gitignore` alone as a complete secret-protection boundary.

## 8. Cost and Resource Efficiency

Initial deployment target: a single resource-constrained **AWS EC2 Linux ARM64** instance (~2 vCPUs, 2 GiB RAM).

- Prefer lightweight, resource-efficient implementations, maintain ARM64 compatibility, and avoid heavy or memory-hungry dependencies.
- Bound job concurrency (starting with one video render at a time), use streaming or bounded memory for media processing, and clean up temporary files promptly.
- Avoid unbounded retries, queue growth, and verbose log accumulation.
- Never introduce paid services, enable billing, or auto-upgrade free tiers without explicit owner authorization; handle quota exhaustion gracefully.
- Prefer portable infrastructure with minimal provider lock-in, and never provision or modify live cloud resources unless explicitly requested.

## 9. AI and Media Processing

- Keep AI and TTS providers configurable behind clean interfaces; avoid hardcoding provider-specific model names throughout business logic.
- Validate structured AI responses against schemas, enforce timeouts and bounded retries, and respect provider rate limits and free quotas.
- Preserve source references for factual content, respect copyright and platform policies, and use original or properly licensed media.
- Keep generated media, model weights, and temporary assets outside version control.
- Verify media integrity and quality before publishing, and never automatically fall back to paid providers.

## 10. Publishing and Automation Safety

- Integrate only through official supported platform APIs while respecting OAuth scopes and platform policies.
- Support private previews and dry-run modes, and prevent accidental public publishing during development or testing.
- Require explicit owner authorization before enabling live publishing or paid resources.
- Preserve platform-specific controls, design jobs to be idempotent, track per-platform outcomes independently, and handle partial failures without duplicate uploads.
- Store and process timestamps in UTC internally with configurable display time zones.

## 11. Code Quality

- Follow established project conventions and respect `.editorconfig` and `.gitattributes`.
- Write small, cohesive modules with meaningful names, explicit TypeScript types, and Python type hints.
- Avoid unnecessary complexity and duplicated logic, separate configuration from business logic, and keep dependency lockfiles updated when dependencies change.
- Preserve backward compatibility where applicable, and never ship fabricated implementations, mocked production behavior, or misleading success claims.

## 12. Database and Migration Safety

- Manage all schema changes via version-controlled Alembic migrations and preserve existing data.
- Never silently drop, truncate, or recreate production data, and require explicit authorization for destructive migrations.
- Consider rollback safety, use parameterized queries/ORM operations exclusively, and maintain channel isolation and referential integrity.

## 13. Testing and Verification

- Add or update tests whenever behavior changes, execute relevant checks when supported by the environment, and cover key edge cases and failure paths.
- Mock external services or use controlled fixtures; never consume real API quotas unnecessarily or execute real publishing during tests.
- Never claim tests passed without running them; clearly distinguish passed, failed, skipped, and unexecuted checks, and report blockers accurately.

## 14. DevOps and Deployment

- Keep deployment configurations reproducible, containerized, and portable, with separate component builds and selective monorepo CI workflows where appropriate.
- Preserve health checks, rollback paths, and persistent data volumes across updates.
- Never deploy automatically without an explicitly authorized deployment workflow, and keep secrets out of build artifacts and logs.

## 15. Documentation and Completion Reports

Update relevant documentation whenever behavior, configuration, architecture, or setup requirements change, and never describe planned capabilities as implemented.

At the end of every development task, report:

- Task ID and concise summary
- Files created and files modified
- Important implementation decisions
- Tests and checks executed with exact results
- Security considerations
- Resource and cost impact
- Known limitations and remaining work
- Current Git branch and working tree summary

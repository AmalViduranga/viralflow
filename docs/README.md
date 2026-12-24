# Documentation

Central technical documentation for ViralFlow architecture, APIs, deployment procedures, development workflows, and engineering decisions.

> **Status:** Milestones 01 (Database Foundation), 02 (Authentication & Access Control, PR #18), and 03 (Frontend Foundation & Admin Dashboard, PR #29) are merged into `dev`. **Milestone 04 (Channel Management & Publishing Foundation, `VF-027`–`VF-036` on `feature/channel-management`)** is implemented and CI-verified pending PR review: architecture/API/ADR-0003 (`VF-027`), 11-table database foundation & Alembic revision `7e3c9b4d1a2f` (`VF-028`, applied with zero drift to Neon dev), all 19 `/api/v1/channels` backend APIs (`VF-029`–`VF-032`), responsive `/channels` dashboard, 8-step channel wizard, Global Channel Selector, and live Overview integration (`VF-033`–`VF-035`), plus `VF-036` hardening, integration tests, headless multi-viewport verification, GitHub Actions CI (`568` backend tests on PostgreSQL 17 & Linux ARM64, `16` real PostgreSQL 17 concurrency scenarios, `92` frontend tests, PWA artifact check, `0` audit vulnerabilities), and read-only Neon development verification. Real Google/Meta OAuth flows, AI generation, FFmpeg rendering, autonomous scheduling/publishing workers, analytics ingestion, remaining 12 domain tables, and AWS EC2/Caddy HTTPS deployment are not operational yet.

## Directory Layout

- `architecture/` — System architecture diagrams, data flow specifications, security models, multi-channel isolation models, and media pipeline designs.
  - [Database Design](architecture/database-design.md) — Relational PostgreSQL schema catalog (`11` implemented & Neon-dev-migrated tables across `VF-008`, `VF-010`, and `VF-028` plus `alembic_version`, and `12` future domain tables), composite foreign keys, operational workflows, failure handling, acceptance scenarios, and phased delivery order.
  - [Database ER Diagrams](architecture/database-erd.md) — Four focused GitHub Mermaid ER diagrams covering ownership/content, publishing/measurement, background jobs/quota/auditability, and implemented authentication/sessions/MFA/throttling.
  - [Authentication Design](architecture/authentication-design.md) — Private single-administrator authentication architecture, security boundaries, 7 Mermaid lifecycle diagrams, multi-device desktop/mobile session management, and worker decoupling (implemented in backend `VF-010`–`VF-016`).
  - [Authentication Threat Model](architecture/authentication-threat-model.md) — STRIDE threat register covering 20 prioritized authentication, session, MFA, CSRF, proxy, and recovery scenarios with offline & PostgreSQL 17 CI verification mapping.
  - [Channel Management Architecture](architecture/channel-management-design.md) — Milestone 04 multi-channel domain model, lifecycle state machine, independent audience/content/automation/scheduling settings, pre-OAuth publishing destination foundation, schema extensions, frontend workspace, and future worker boundaries (implemented across `VF-027`–`VF-036`; OAuth, AI, rendering, publishing workers, and analytics deferred to later milestones).
- `api/` — Backend REST API contracts, authentication flows, error conventions, and webhook/integration notes.
  - [Authentication API Contract](api/authentication-api.md) — Versioned `/api/v1/auth/*` REST API specification, cookie/CSRF rules, standardized error envelopes, and server-side CLI-only administration commands (implemented in backend `VF-011`–`VF-014`).
  - [Channels API Contract](api/channels-api.md) — Versioned `/api/v1/channels/*` REST API specification covering CRUD, non-destructive lifecycle transitions, settings, weekly schedule slots, pre-OAuth destinations, concurrency, and audit events (implemented across `VF-029`–`VF-032` and integrated with the frontend in `VF-033`–`VF-036`).
- `deployment/` — EC2 setup guides, Docker/Caddy runbooks, monitoring procedures, and backup/recovery documentation.
  - [Authentication Operations Runbook](deployment/authentication-operations.md) — Environment configuration, secret generation/storage, CLI admin bootstrap, MFA enrollment & emergency recovery, TOTP key rotation, global session revocation, Neon migration prep/recovery, and EC2 ARM64 resource guidance (`VF-016A`).
- `development/` — Local environment setup, coding conventions, testing practices, and contribution workflows.
- `decisions/` — Architecture Decision Records (ADRs) documenting key technology, security, and cost trade-offs.
  - [ADR-0001: Database Architecture](decisions/0001-database-architecture.md) — PostgreSQL relational architecture, job queue, channel isolation, cost controls, and trade-offs.
  - [ADR-0002: Authentication Architecture](decisions/0002-authentication-architecture.md) — Proposed single-administrator Argon2id + PostgreSQL server-side sessions + TOTP MFA + CLI recovery architecture, alternatives, and resource trade-offs (VF-009).
  - [ADR-0003: Channel Management Architecture](decisions/0003-channel-management-architecture.md) — Milestone 04 multi-channel schema extensions (`7e3c9b4d1a2f`), normalized schedule slots, safe non-publishing defaults, pre-OAuth destination boundaries, and concurrency strategy (accepted and implemented in `VF-027`–`VF-036`).

## Documentation Principles

- Keep documentation synchronized with actual repository state and clearly distinguish planned designs from implemented capabilities.
- Document architectural boundaries explicitly—including API separation between frontend and backend, PostgreSQL-backed job queueing, logical channel isolation, server-side credential handling, and keeping generated media outside Git.
- Never store real credentials, private URLs, tokens, or sensitive server details in documentation files.

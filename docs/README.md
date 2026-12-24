# Documentation

Central technical documentation for ViralFlow architecture, APIs, deployment procedures, development workflows, and engineering decisions.

> **Status:** Milestones 01 (Database Foundation), 02 (Authentication & Access Control), and 03 (Frontend Foundation & Admin Dashboard, merged into `dev` via PR #29) are completed and verified across backend offline `-W error` tests, PostgreSQL 17 CI migrations & concurrency, Linux ARM64 CI runtime checks, and GitHub Actions Frontend CI (70/70 tests, build, PWA artifact verification, `0` audit vulnerabilities). Milestone 04 (**Channel Management & Publishing Foundation**, `feature/channel-management`) has completed architecture/API/ADR-0003 (`VF-027`), database models/constraints/Alembic revision `7e3c9b4d1a2f` (`VF-028`, applied cleanly to Neon dev with zero drift and verified on PostgreSQL 17 & ARM64 CI), all 19 backend `/api/v1/channels` APIs (`VF-029`–`VF-032`, verified on PostgreSQL 17 & ARM64 CI with 566 tests and 16 concurrency scenarios), and the responsive `/channels` & `/channels/:channelId` frontend dashboard with lifecycle controls (`VF-033`, Frontend CI verified) plus the complete 8-step `/channels/new` & `/channels/:channelId/edit` channel creation/editing wizard (`VF-034A` + `VF-034B`: General, Audience, Content, Video Style, Automation, Weekly Schedule, Pre-OAuth Platforms, Review & Explicit Activation, route-level lazy loading); header `ChannelSelector` & Overview summaries (`VF-035`), real OAuth flows, remaining business tables, AI worker, and AWS EC2/Caddy production deployment remain pending.

## Directory Layout

- `architecture/` — System architecture diagrams, data flow specifications, security models, multi-channel isolation models, and media pipeline designs.
  - [Database Design](architecture/database-design.md) — 22-table PostgreSQL schema catalog (`10` implemented & Neon-dev-migrated tables across `VF-008` + `VF-010` plus `alembic_version`, and `12` future domain tables), composite foreign keys, operational workflows, failure handling, acceptance scenarios, and phased delivery order.
  - [Database ER Diagrams](architecture/database-erd.md) — Four focused GitHub Mermaid ER diagrams covering ownership/content, publishing/measurement, background jobs/quota/auditability, and implemented authentication/sessions/MFA/throttling.
  - [Authentication Design](architecture/authentication-design.md) — Private single-administrator authentication architecture, security boundaries, 7 Mermaid lifecycle diagrams, multi-device desktop/mobile session management, and worker decoupling (implemented in backend `VF-010`–`VF-016`).
  - [Authentication Threat Model](architecture/authentication-threat-model.md) — STRIDE threat register covering 20 prioritized authentication, session, MFA, CSRF, proxy, and recovery scenarios with offline & PostgreSQL 17 CI verification mapping.
  - [Channel Management Architecture](architecture/channel-management-design.md) — Proposed Milestone 04 multi-channel domain model, lifecycle state machine, independent audience/content/automation/scheduling settings, pre-OAuth publishing destination foundation, additive PostgreSQL extensions, frontend workspace plan, and future worker boundaries (`VF-027`, planned for `VF-028`–`VF-036`).
- `api/` — Backend REST API contracts, authentication flows, error conventions, and webhook/integration notes.
  - [Authentication API Contract](api/authentication-api.md) — Versioned `/api/v1/auth/*` REST API specification, cookie/CSRF rules, standardized error envelopes, and server-side CLI-only administration commands (implemented in backend `VF-011`–`VF-014`).
  - [Channels API Contract](api/channels-api.md) — Proposed versioned `/api/v1/channels/*` REST API specification covering CRUD, non-destructive lifecycle transitions, settings, weekly schedule slots, pre-OAuth destinations, concurrency, and audit events (`VF-027`, planned for `VF-029`–`VF-032`).
- `deployment/` — EC2 setup guides, Docker/Caddy runbooks, monitoring procedures, and backup/recovery documentation.
  - [Authentication Operations Runbook](deployment/authentication-operations.md) — Environment configuration, secret generation/storage, CLI admin bootstrap, MFA enrollment & emergency recovery, TOTP key rotation, global session revocation, Neon migration prep/recovery, and EC2 ARM64 resource guidance (`VF-016A`).
- `development/` — Local environment setup, coding conventions, testing practices, and contribution workflows.
- `decisions/` — Architecture Decision Records (ADRs) documenting key technology, security, and cost trade-offs.
  - [ADR-0001: Database Architecture](decisions/0001-database-architecture.md) — PostgreSQL relational architecture, job queue, channel isolation, cost controls, and trade-offs.
  - [ADR-0002: Authentication Architecture](decisions/0002-authentication-architecture.md) — Proposed single-administrator Argon2id + PostgreSQL server-side sessions + TOTP MFA + CLI recovery architecture, alternatives, and resource trade-offs (VF-009).
  - [ADR-0003: Channel Management Architecture](decisions/0003-channel-management-architecture.md) — Proposed Milestone 04 additive multi-channel schema extensions, normalized schedule slots, safe non-publishing defaults, pre-OAuth destination boundaries, and concurrency strategy (`VF-027`).

## Documentation Principles

- Keep documentation synchronized with actual repository state and clearly distinguish planned designs from implemented capabilities.
- Document architectural boundaries explicitly—including API separation between frontend and backend, PostgreSQL-backed job queueing, logical channel isolation, server-side credential handling, and keeping generated media outside Git.
- Never store real credentials, private URLs, tokens, or sensitive server details in documentation files.

# Documentation

Central technical documentation for ViralFlow architecture, APIs, deployment procedures, development workflows, and engineering decisions.

> **Status:** Milestone 01 (Database Foundation: `VF-007`, `VF-008`, `VF-008.1` revision `c6706b1eb6ae`) and Milestone 02 backend authentication (`VF-009`–`VF-016`: additive revision `41b22b63caf2`, 10 application tables + `alembic_version`, Argon2id, multi-device sessions, TOTP MFA & AES-256-GCM encryption, CSRF/CORS/Origin/proxy protection, PostgreSQL progressive rate limiting, channel-ownership authorization, CLI management commands, operational runbooks) are merged into `dev` and verified across offline `-W error` tests, PostgreSQL 17 CI migration & concurrency checks, Linux ARM64 (`ubuntu-24.04-arm`) CI runtime checks, and Neon development database migration + smoke verification. Milestone 03 (`VF-017`–`VF-026`: React 19 + TypeScript admin dashboard, live authentication/MFA/recovery UI, system health overview, multi-device session & settings management, secure static-only PWA, and `.github/workflows/frontend-ci.yml`) is implemented on `feature/frontend-foundation` pending live GitHub Actions frontend CI verification and PR merge into `dev` (owner-verified live development auth/MFA/recovery/revocation tests completed; live password-change/`logout-all` remain automated-tested only and physical mobile device PWA installation awaits HTTPS deployment). Remaining 12 domain tables, AI worker, publishing integrations, and AWS EC2/Caddy production deployment remain pending.

## Directory Layout

- `architecture/` — System architecture diagrams, data flow specifications, security models, multi-channel isolation models, and media pipeline designs.
  - [Database Design](architecture/database-design.md) — 22-table PostgreSQL schema catalog (`10` implemented & Neon-dev-migrated tables across `VF-008` + `VF-010` plus `alembic_version`, and `12` future domain tables), composite foreign keys, operational workflows, failure handling, acceptance scenarios, and phased delivery order.
  - [Database ER Diagrams](architecture/database-erd.md) — Four focused GitHub Mermaid ER diagrams covering ownership/content, publishing/measurement, background jobs/quota/auditability, and implemented authentication/sessions/MFA/throttling.
  - [Authentication Design](architecture/authentication-design.md) — Private single-administrator authentication architecture, security boundaries, 7 Mermaid lifecycle diagrams, multi-device desktop/mobile session management, and worker decoupling (implemented in backend `VF-010`–`VF-016`).
  - [Authentication Threat Model](architecture/authentication-threat-model.md) — STRIDE threat register covering 20 prioritized authentication, session, MFA, CSRF, proxy, and recovery scenarios with offline & PostgreSQL 17 CI verification mapping.
- `api/` — Backend REST API contracts, authentication flows, error conventions, and webhook/integration notes.
  - [Authentication API Contract](api/authentication-api.md) — Versioned `/api/v1/auth/*` REST API specification, cookie/CSRF rules, standardized error envelopes, and server-side CLI-only administration commands (implemented in backend `VF-011`–`VF-014`).
- `deployment/` — EC2 setup guides, Docker/Caddy runbooks, monitoring procedures, and backup/recovery documentation.
  - [Authentication Operations Runbook](deployment/authentication-operations.md) — Environment configuration, secret generation/storage, CLI admin bootstrap, MFA enrollment & emergency recovery, TOTP key rotation, global session revocation, Neon migration prep/recovery, and EC2 ARM64 resource guidance (`VF-016A`).
- `development/` — Local environment setup, coding conventions, testing practices, and contribution workflows.
- `decisions/` — Architecture Decision Records (ADRs) documenting key technology, security, and cost trade-offs.
  - [ADR-0001: Database Architecture](decisions/0001-database-architecture.md) — PostgreSQL relational architecture, job queue, channel isolation, cost controls, and trade-offs.
  - [ADR-0002: Authentication Architecture](decisions/0002-authentication-architecture.md) — Proposed single-administrator Argon2id + PostgreSQL server-side sessions + TOTP MFA + CLI recovery architecture, alternatives, and resource trade-offs (VF-009).

## Documentation Principles

- Keep documentation synchronized with actual repository state and clearly distinguish planned designs from implemented capabilities.
- Document architectural boundaries explicitly—including API separation between frontend and backend, PostgreSQL-backed job queueing, logical channel isolation, server-side credential handling, and keeping generated media outside Git.
- Never store real credentials, private URLs, tokens, or sensitive server details in documentation files.

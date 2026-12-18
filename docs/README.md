# Documentation

Central technical documentation for ViralFlow architecture, APIs, deployment procedures, development workflows, and engineering decisions.

> **Status:** Milestone 01 (Database Foundation: VF-007 architecture, VF-008 four core ORM models, VF-008.1 initial Alembic revision `c6706b1eb6ae`) is implemented, verified on PostgreSQL 17 CI, and applied to the development database. Milestone 02 authentication architecture, API contract, STRIDE threat model, and ADR-0002 (VF-009 / VF-009.1) are **designed and in review**; VF-010 authentication/audit ORM models and additive Alembic revision `41b22b63caf2` are **implemented locally and verified offline only** (**not yet verified on live PostgreSQL 17 CI and not yet applied to Neon**). Authentication runtime services, endpoints, and CLI commands (`VF-011`–`VF-014`) are not yet implemented.

## Directory Layout

- `architecture/` — System architecture diagrams, data flow specifications, security models, multi-channel isolation models, and media pipeline designs.
  - [Database Design](architecture/database-design.md) — 22-table PostgreSQL schema catalog (4 implemented core tables, 5 proposed authentication tables plus reused `audit_logs` for VF-010, and 12 future domain tables), composite foreign keys, operational workflows, failure handling, acceptance scenarios, and phased delivery order.
  - [Database ER Diagrams](architecture/database-erd.md) — Four focused GitHub Mermaid ER diagrams covering ownership/content, publishing/measurement, background jobs/quota/auditability, and proposed authentication/sessions/MFA/throttling.
  - [Authentication Design](architecture/authentication-design.md) — Proposed private single-administrator authentication architecture, security boundaries, 7 Mermaid lifecycle diagrams, multi-device desktop/mobile session management, and worker decoupling (VF-009).
  - [Authentication Threat Model](architecture/authentication-threat-model.md) — Proposed STRIDE threat register covering 20 prioritized authentication, session, MFA, CSRF, proxy, and recovery scenarios with verification mapping (VF-009).
- `api/` — Backend REST API contracts, authentication flows, error conventions, and webhook/integration notes.
  - [Authentication API Contract](api/authentication-api.md) — Proposed `/api/v1/auth/*` REST API specification, cookie/CSRF rules, standardized error envelopes, and server-side CLI-only administration commands (VF-009).
- `deployment/` — EC2 setup guides, Docker/Caddy runbooks, monitoring procedures, and backup/recovery documentation.
- `development/` — Local environment setup, coding conventions, testing practices, and contribution workflows.
- `decisions/` — Architecture Decision Records (ADRs) documenting key technology, security, and cost trade-offs.
  - [ADR-0001: Database Architecture](decisions/0001-database-architecture.md) — PostgreSQL relational architecture, job queue, channel isolation, cost controls, and trade-offs.
  - [ADR-0002: Authentication Architecture](decisions/0002-authentication-architecture.md) — Proposed single-administrator Argon2id + PostgreSQL server-side sessions + TOTP MFA + CLI recovery architecture, alternatives, and resource trade-offs (VF-009).

## Documentation Principles

- Keep documentation synchronized with actual repository state and clearly distinguish planned designs from implemented capabilities.
- Document architectural boundaries explicitly—including API separation between frontend and backend, PostgreSQL-backed job queueing, logical channel isolation, server-side credential handling, and keeping generated media outside Git.
- Never store real credentials, private URLs, tokens, or sensitive server details in documentation files.

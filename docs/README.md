# Documentation

Central technical documentation for ViralFlow architecture, APIs, deployment procedures, development workflows, and engineering decisions.

> **Status:** Initial database architecture documentation, ER diagrams, and ADR-0001 added (VF-007, proposed for review). API contracts, deployment runbooks, and further ADRs will be added progressively alongside implementation.

## Directory Layout

- `architecture/` — System architecture diagrams, data flow specifications, multi-channel isolation models, and media pipeline designs.
  - [Database Design](architecture/database-design.md) — Proposed 17-table PostgreSQL schema catalog, composite foreign keys, operational workflows, failure handling, acceptance scenarios, and phased delivery order.
  - [Database ER Diagrams](architecture/database-erd.md) — Focused GitHub Mermaid ER diagrams covering ownership/content, publishing/measurement, and background jobs/quota/auditability.
- `api/` — Backend REST API contracts, authentication flows, error conventions, and webhook/integration notes.
- `deployment/` — EC2 setup guides, Docker/Caddy runbooks, monitoring procedures, and backup/recovery documentation.
- `development/` — Local environment setup, coding conventions, testing practices, and contribution workflows.
- `decisions/` — Architecture Decision Records (ADRs) documenting key technology, security, and cost trade-offs.
  - [ADR-0001: Database Architecture](decisions/0001-database-architecture.md) — Proposed PostgreSQL relational architecture, job queue, channel isolation, cost controls, and trade-offs.

## Documentation Principles

- Keep documentation synchronized with actual repository state and clearly distinguish planned designs from implemented capabilities.
- Document architectural boundaries explicitly—including API separation between frontend and backend, PostgreSQL-backed job queueing, logical channel isolation, server-side credential handling, and keeping generated media outside Git.
- Never store real credentials, private URLs, tokens, or sensitive server details in documentation files.

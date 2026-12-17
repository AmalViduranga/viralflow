# Backend

Core API, domain orchestration, persistence, and publishing control-plane service for ViralFlow.

> **Status:** Directory scaffolded. FastAPI implementation, SQLAlchemy models, and Alembic migrations are planned for a future task.

## Planned Stack

- Python
- FastAPI
- PostgreSQL
- SQLAlchemy
- Alembic

## Intended Responsibilities

- Expose authenticated REST APIs consumed by the frontend admin dashboard.
- Manage user authentication, authorization, and administrative sessions.
- Own core domain models and business logic for channels, content categories, scripts, media assets, publishing schedules, and analytics.
- Manage relational persistence and schema evolution in PostgreSQL via SQLAlchemy and Alembic migrations.
- Submit, track, and coordinate asynchronous AI and video rendering jobs through a PostgreSQL-backed job queue.
- Orchestrate server-side publishing and analytics synchronization with YouTube Shorts and Facebook Reels.

## Architectural Boundaries

- **Control Plane Ownership:** The backend is the sole API entry point for the frontend and the authoritative writer for domain state and job submission.
- **PostgreSQL Storage & Queue:** PostgreSQL serves both as the persistent application datastore and as the lightweight job queue shared with `ai-worker/`, avoiding separate message broker overhead on a 2 vCPU / 2 GiB RAM deployment target.
- **No Heavy Media Processing in Request Handlers:** CPU- and memory-intensive AI generation and FFmpeg rendering are offloaded to `ai-worker/` rather than executed inside HTTP request lifecycles.
- **Channel Isolation:** Channel-specific configuration, editorial assets, analytics, and publishing destinations are logically isolated in the data model so multiple channels can coexist cleanly alongside **TwistLoop**.
- **Server-Side Credential Management:** Publishing OAuth credentials, refresh tokens, and AI provider secrets are handled strictly on the server via runtime environment configuration or encrypted storage and are never returned to the frontend.
- **Version Control Hygiene:** Database migration files are tracked in Git; runtime `.env` files, local database files, dumps, and generated media remain excluded.

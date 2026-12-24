# ADR-0001: ViralFlow PostgreSQL Database Architecture

- **Status:** Proposed (VF-007 — pending owner review; no tables or permanent migrations implemented yet)
- **Date:** 2026-12-18
- **Related Documents:** [Database Design](../architecture/database-design.md), [Database ER Diagrams](../architecture/database-erd.md)

## Context

ViralFlow is a single-developer, zero-out-of-pocket short-form video creation, scheduling, publishing, and analytics platform launching with one English editorial brand (**TwistLoop**) on YouTube Shorts and Facebook Reels, with future expansion to independent channels (such as separate comedy and viral-meme brands) after performance review.

Already implemented in the repository:
- FastAPI backend (`backend/`) with centralized Pydantic v2 settings and UTC logging
- Synchronous SQLAlchemy 2.x + Psycopg 3 engine/session manager and Neon PostgreSQL 17 development connectivity
- Alembic migration framework (`alembic==1.20.1`) with an empty `versions/` directory and shared `Base(DeclarativeBase)`

Production targets a single resource-constrained **AWS EC2 Linux ARM64** instance (~2 vCPUs, 2 GiB RAM) running Docker Compose with self-managed PostgreSQL. Development runs against Neon PostgreSQL 17 Free (AWS Singapore).

## Decision (Proposed)

Adopt a single normalized 17-table PostgreSQL relational schema, managed incrementally through Alembic migrations in foreign-key dependency order, with the following architectural choices:

1. **PostgreSQL as Both System of Record and Job Queue (Proposed):** Use `jobs` and `job_attempts` with atomic `FOR UPDATE SKIP LOCKED` claiming and renewable lease tokens rather than introducing Redis, RabbitMQ, or Celery on the 2 GiB RAM host.
2. **Database-Enforced Multi-Channel Isolation (Proposed):** Expose composite unique keys `(channel_id, id)` on channel-scoped parent tables (`social_accounts`, `content_ideas`, `scripts`, `schedules`, `videos`, `publications`) and enforce composite foreign keys from child tables (plus `publications(channel_id, video_id, id)` for `jobs`), preventing cross-brand links on those relationships. Propagate the publication ID through jobs and their linked attempts using composite foreign keys. Reject an attempt linked to a different publication. Application queries must still enforce owner authorization.
3. **One Video, Independent Per-Destination Publications (Proposed):** Separate `videos` from `publications` (one row per `(video_id, social_account_id)`) and `publication_attempts`, enabling independent platform retries, `uncertain` receipt reconciliation without blind re-uploads, and retention timers anchored to the final required confirmed `published_at`.
4. **Media Bytes and Secrets Outside PostgreSQL (Proposed):** Store binary video/audio assets in managed filesystem/object storage referenced by `media_assets.storage_key` (with checksums and licensing provenance in PostgreSQL), and store only opaque `social_accounts.credential_ref` pointers (never raw OAuth tokens or API keys in database tables, job payloads, or logs).
5. **Transactional Zero-Spend Quota Ledger (Proposed):** Serialize provider quota reservations in `api_usage` by `(provider, quota_scope, metric, bucket_start)` across brands sharing free limits, deferring work rather than ever falling back to paid tiers.
6. **Conservative Retention & Non-Destructive History (Proposed):** Use `ON DELETE RESTRICT` for operational history, except that deleting an expired trend sets the optional idea trend reference to NULL. In particular, archive/pause channels rather than cascade-deleting history, retain video checksums/checks/provenance/analytics after temporary media expires (default 24 hours after all frozen destinations confirm), and never delete unpublished media to reclaim disk space.
7. **Phased Migration Delivery (Proposed):** Keep VF-007 documentation-only. Implement **VF-008** with only the first four tables (`users`, `channels`, `channel_settings`, `social_accounts`), followed by auth/channel APIs (VF-009/VF-010), then scheduling/content, publishing, jobs/attempts, and quota/audit/analytics in FK order.

## Constraints & Cost Controls

- **Compute & Memory:** Treat ~2 vCPUs / 2 GiB RAM as a proposed test target. Measure peak memory, CPU, disk, queue delay and render duration with PostgreSQL, FastAPI and one FFmpeg renderer running together. Check the combined connection budget across all processes before confirming instance size or cost.
- **Neon Free Compute Conservation:** Lazy engine initialization and absence of background keep-alive queries allow Neon development compute to suspend when idle.
- **Zero Paid Fallback:** Quota exhaustion or unverifiable remaining budget defers jobs (`retry_wait`) instead of auto-upgrading or invoking paid providers.
- **Portability:** Pure standard PostgreSQL features (UUIDs, `timestamptz`, `jsonb`, `text[]`, partial unique indexes, composite FKs, `CHECK` constraints) are the portability target. Verify the same migration and constraint tests on both Neon development and self-managed PostgreSQL before deployment.

## Alternatives Considered & Trade-Offs

| Alternative | Why Not Selected Now | Trade-Off Accepted |
| --- | --- | --- |
| Separate message broker (Redis + Celery / RQ) | Adds memory footprint, extra container management, and failure modes on a 2 GiB RAM host | PostgreSQL polling has slightly higher latency than in-memory brokers, which is negligible for 2 videos/day |
| Separate database or PostgreSQL schema per channel | Complicates Alembic migrations, connection pooling, and cross-channel quota accounting | Shared tables require disciplined composite FKs and query scoping |
| PostgreSQL `ENUM` types instead of `text` + `CHECK` | `ALTER TYPE ... ADD VALUE` / value removal creates rigid Alembic migration friction | `text` + named `CHECK` constraints are slightly more verbose but evolve cleanly in transactional DDL |
| Storing media bytes in PostgreSQL `BYTEA` | Bloats database backups, memory, and Neon Free storage quota | Requires coordinated file-existence/checksum checks and locked cleanup |
| Routine human approval step before every upload | Violates the launch product decision for fully automated publishing after automated checks | Requires strong automated QA, rights verification, evidence checks, and an immediate channel pause switch |

## Implementation Alignment Notes (For VF-008+)

- **Composite Constraint Naming in `backend/app/db/base.py` (Proposed Prerequisite):** The currently implemented `NAMING_CONVENTION` uses `%(column_0_name)s` for `uq` and `fk`. Because multiple composite unique keys and foreign keys begin with `channel_id`, VF-008 should either supply explicit constraint names on composite constraints or update `NAMING_CONVENTION` to `%(column_0_N_name)s` before creating the initial Alembic revision.
- **Root `README.md` Product Alignment (Follow-up):** Root `README.md` currently lists 6 initial TwistLoop categories (including comedy/memes) and mentions manual draft review in the dashboard; this ADR and [Database Design](../architecture/database-design.md) follow the updated VF-007 launch decisions (5 non-comedy English categories, fully automatic publishing after automated checks, comedy/memes deferred to separate future channels). Updating root `README.md` is deferred outside VF-007's `docs/`-only scope.
- **Bootstrap Admin Seeding (VF-008/VF-009):** Migrations must never embed default passwords or real credentials; the single bootstrap admin will be created through an explicit runtime CLI/bootstrap flow.

# ADR-0005: Trend Discovery, AI Content Ideation & Free-Tier Quota Architecture

- **Status:** Accepted (`2027-01-01`, owner-approved on VF-047A commit `96499903950fec06dce287619e99d2d7b672587c`; Milestone 06 database foundation implemented in `VF-048` on `feature/trend-discovery-content-ideation`; quota service, source adapters, ranking, AI ideation, APIs, and UI planned across `VF-049`–`VF-056`)
- **Date:** 2027-01-01
- **Related Documents:** [Trend Discovery & Content Ideation Design](../architecture/trend-discovery-and-ideation-design.md), [Trends, Content Ideas & Quotas REST API Contract](../api/trends-and-ideas-api.md), [Database Design](../architecture/database-design.md), [Channel Management Architecture](../architecture/channel-management-design.md), [Background Job Queue Architecture](../architecture/background-job-queue-design.md), [AI Worker Architecture](../architecture/ai-worker-design.md), [Jobs REST API Contract](../api/jobs-api.md), [ADR-0001: Database Architecture](0001-database-architecture.md), [ADR-0002: Authentication Architecture](0002-authentication-architecture.md), [ADR-0003: Channel Management Architecture](0003-channel-management-architecture.md), [ADR-0004: Background Job Queue & AI Worker Architecture](0004-background-job-queue-and-worker-architecture.md)
- **Related GitHub Issues:** Milestone `#6` (`Trend Discovery, AI Content Ideation & Free-Tier Quota Management`) — `#54` (`VF-047`), `#55` (`VF-048`), `#56` (`VF-049`), `#57` (`VF-050`), `#58` (`VF-051`), `#59` (`VF-052`), `#60` (`VF-053`), `#61` (`VF-054`), `#62` (`VF-055`), `#63` (`VF-056`)

---

## 1. Context

Milestones 01–05 (merged to `dev` via PR `#52` at `9954d89` and promoted to `main` via PR `#53` at `4c38898`) established ViralFlow's operational control plane and asynchronous execution foundation:

- **Backend (`backend/`, Python 3.13 + FastAPI + SQLAlchemy 2.x + Psycopg 3 + Alembic):** `14` implemented PostgreSQL 17 tables plus `alembic_version` at single head `9f4a2c8e6b1d`, private single-administrator MFA/CSRF authentication (`/api/v1/auth/*`), multi-channel CRUD/lifecycle/settings/schedules (`/api/v1/channels/*`), FastAPI-independent PostgreSQL `SKIP LOCKED` job queue (`backend/app/jobs/`), and job management APIs (`/api/v1/jobs/*`).
- **AI Worker (`ai-worker/`, standalone Python 3.13 runtime):** Reuses FastAPI-independent `backend` modules via editable local packaging (`backend/pyproject.toml`), enforces a conservative `pool_size=2, max_overflow=0` DB connection cap, runs allowlisted handlers in isolated `subprocess.Popen` child processes (`cwd=attempt_dir`, minimal allowlisted env, static `TRUSTED_HANDLER_FACTORIES`, bounded NDJSON IPC), supports `--once` and `--idle-exit-seconds` for Neon Free conservation, and passes AMD64 + native Linux ARM64 (`ubuntu-24.04-arm`) CI (`926` total automated tests across backend, worker, and frontend).
- **Frontend (`frontend/`, React 19 + TypeScript + Vite 8 + Tailwind CSS v4):** ViralFlow UI Design V1, responsive desktop/mobile shell, Global Channel Selector, `/overview`, `/channels`, `/jobs`, `/sessions`, `/settings`, and static-only PWA caching.

Milestone 06 introduces ViralFlow's **first real external-data and AI domain pipeline**: compliant trend discovery, deterministic ranking and channel matching, shared free-tier API quota management, AI-assisted original content ideation, originality/evidence/safety gates, editorial lifecycle controls, and responsive `/trends` + `/ideas` UI views — while keeping full script generation in Milestone 07 and recurring scheduling in its designated later milestone.

---

## 2. Decision Drivers

1. **Zero Out-of-Pocket Budget (`$0/month`):** Free-tier sources and AI APIs only; strictly zero automatic paid fallback, zero billing enrollment, and zero account/key/project rotation to circumvent quotas.
2. **Resource & Infrastructure Discipline:** Single-host Linux ARM64 target (~`2 vCPU`, `2 GiB RAM`), zero Redis/RabbitMQ/Kafka/Celery, zero mandatory vector DB, zero GPU or heavyweight local LLM, and strict DB connection budgets (`FastAPI <= 3`, `AI Worker <= 2`, combined `<= 5`, handler subprocesses `= 0`).
3. **Security & Credential Containment:** External RSS/Atom feeds, manual URLs, and LLM responses are untrusted input; provider API keys and database credentials must never enter isolated handler subprocesses, job payloads, database tables, logs, frontend responses, or Git.
4. **Strict Provider Policy Compliance:** Hard architectural enforcement of YouTube Developer Policies (no unauthorized derived metrics, no AI ingestion, <=30-day storage/refresh limit), Gemini free-tier privacy & midnight PT resets, Wikimedia User-Agent & CC0/CC BY-SA 4.0 licensing, and explicit opt-in curated RSS verification.
5. **Channel Isolation & Multi-Brand Extensibility:** Zero hardcoded channel names, niches, API keys, or model identifiers; reuse existing `channel_settings` without schema duplication; isolate private manual channel topics from public shared trends.
6. **Honest Capacity & Neon Conservation:** Preserve `--once` / `--idle-exit-seconds` dev worker modes and conditional frontend polling; never extrapolate prior Windows 11 AMD64 mock RSS measurements (`129.60 MiB` idle / `241.25 MiB` peak) as production Linux ARM64 capacity proof.

---

## 3. Considered Alternatives

| Decision Area | Alternative Rejected | Why Rejected |
| --- | --- | --- |
| **Queue & Quota Coordination** | Redis / RabbitMQ / Kafka / Celery | Adds ~100–300+ MiB RAM, extra container patching, and split transactional state (DB commit vs. broker/Redis counter drift) on a `2 GiB` host while violating zero-extra-broker constraints. |
| **External Provider Execution** | Direct HTTP / LLM calls inside FastAPI request handlers | Blocks Uvicorn workers, breaks timeouts/retries, loses work on restarts, violates `AGENTS.md` component boundaries, and risks exhausting API memory and DB pools. |
| **Subprocess Credential Boundary** | Injecting `GEMINI_API_KEY` / `YOUTUBE_API_KEY` directly into handler subprocess `env` | Any XML/JSON/parser vulnerability or compromised transitive dependency in the subprocess could exfiltrate raw API keys or bypass `api_usage` quota reservations and SSRF allowlists. |
| **AI Model Runtime** | Mandatory local LLM (e.g., Ollama / llama.cpp) | Exceeds `2 GiB` RAM and `2 vCPU` ARM64 limits dramatically, degrades structured JSON quality, and introduces multi-GB weight management. |
| **Provider Coupling** | Hardcoding Gemini SDK / specific model IDs across business logic | Gemini already deprecated `gemini-2.5-flash` (Dec 1, 2026); hardcoded model IDs cause outages on model rotation and prevent clean free-tier fallback or offline mocking. |
| **RSS Ingestion** | Unrestricted arbitrary URL / RSS crawling | Severe SSRF, copyright, XML bomb, and policy-violation exposure; violates verified-feed opt-in governance. |
| **Duplicate Detection** | Mandatory vector database (pgvector / Qdrant / Pinecone) + dense embedding model | Adds RAM, CPU, model-weight or hosted-cost overhead disproportionate to single-admin short-form idea volume (~2–50 ideas/channel/day). |
| **Candidate Generation** | Unbounded scheduled/manual AI generation regardless of inventory | Wastes scarce free-tier daily quota, produces stale backlog clutter, and increases duplicate rate. |

---

## 4. Architectural Decisions

Milestone 06 proposes fifteen coordinated decisions:

1. **Reuse PostgreSQL 17 for Trends, Ideation, Quota Ledger & Concurrency:** Persist all Milestone 06 state in PostgreSQL using additive migrations chained to `9f4a2c8e6b1d`, serializing shared free-tier quota reservations (provider-global, model-specific, and per-channel fairness scopes) via deterministically ordered `pg_advisory_xact_lock` calls without Redis or external counters, evaluating rolling windows via `dispatched_at` for dispatched rows and `created_at` for active pre-dispatch reservations with atomic pre-dispatch revalidation across rollover boundaries.
2. **Reuse Existing `ai-worker` Runtime & Job Queue:** Dispatch long-running trend discovery (`discover_trends`) and idea generation (`generate_content_ideas`) through Milestone 05's `jobs` queue (`FOR UPDATE SKIP LOCKED`, 5-point lease fencing, `execution_deadline_at`, cooperative cancellation, crash recovery). Keep normalization and channel ranking inside these bounded jobs rather than introducing multi-job DAG chatter.
3. **Trusted Parent-Side Provider Gateway over IPC (`protocol_version: 2`):** Keep all provider credentials (`GEMINI_API_KEY`, optional `YOUTUBE_API_KEY`, optional `GROQ_API_KEY`), outbound approved HTTPS fetches, `api_usage` quota reservations/reconciliation, lease checks, and domain persistence exclusively inside the **trusted worker parent process**. Expose only logical, allowlisted operations (`fetch_approved_source`, `generate_structured_ideas`) to isolated handler subprocesses over bounded NDJSON IPC executed on a dedicated bounded gateway thread so external network I/O never blocks heartbeats, cancellation, deadlines, or shutdown.
4. **Credential-Free & DB-Free Isolated Handler Subprocesses:** Handler subprocesses retain **zero** database connections, **zero** provider API keys, minimal allowlisted OS environments, `cwd=attempt_dir`, static `TRUSTED_HANDLER_FACTORIES`, and bounded IPC frames. *(Residual risk acknowledged: OS environment isolation does not provide kernel-level network sandboxing; container network egress policies/seccomp belong to Milestone 15.)*
5. **Pluggable Source & `AIProvider` Abstractions:** Define strict `TrendSourceAdapter` and `AIProvider` Python protocols with runtime-configurable provider enablement, model identifiers, and free-tier budgets. Every source and AI adapter is independently replaceable, disableable, and mockable for 100% offline CI.
6. **Compliance-Fenced YouTube Discovery Boundary:** Enforce a hard architectural and database-level separation for YouTube Data API v3 (`videos.list?chart=mostPopular`). YouTube records are stored with `derived_scoring_permitted = false`, `ai_processing_permitted = false`, `retention_max_days <= 30`, zero `trend_observations` snapshots, dedicated `GET /api/v1/trends/youtube` endpoint and UI tab, mandatory YouTube attribution/watch links, and strict refresh/deletion deadlines (never extending retention solely on local cache reads).
7. **Gemini Free Tier Primary + Optional Disabled-by-Default Groq Free Fallback:** Use Gemini Developer API free tier as primary (configurable model ID, zero hardcoded model names, project-level shared `RPM`/`TPM`/`RPD` resetting midnight Pacific Time, strict no-PII/no-secrets prompt scrubber). Support Groq free tier strictly as an **optional, disabled-by-default** fallback requiring explicit owner activation and per-model/per-org eligibility validation. Never fall back on safety/content-policy denials; never fall back to paid tiers; defer cleanly when no free provider is eligible.
8. **Lightweight Layered Duplicate Detection (No Vector DB):** Combine canonical normalized exact fingerprints (`U(channel_id, fingerprint)`), bounded token Jaccard similarity, character 3-gram (trigram) similarity, source-excerpt overlap checks, and owner-scoped cross-channel comparisons over bounded historical windows. Explicitly recognize that similarity/fingerprint checks reduce repeats without guaranteeing legal copyright clearance.
9. **Explainable Deterministic Ranking:** Score strictly eligible (`derived_scoring_permitted = true`) trends using configurable weighted factors (source reliability, normalized popularity, verified historical observation velocity, freshness decay, regional/worldwide match, language match, channel niche & custom niche match, audience alignment, novelty/diversity, evidence availability) with explicit `unknown` markers during cold start, deterministic tie-breaking, hard safety/excluded-topic gates that popularity can never override, and explicit `is_heuristic: true` labeling on estimated engagement potential.
10. **Dynamic Quota- & Inventory-Aware Candidate Generation:** Compute target candidate count deterministically from `daily_target`, `daily_generation_limit`, existing `ready` + `proposed`/`review_required` inventory, in-flight generation jobs, qualifying trend count, remaining free quota, recent failures, and safety margins — emitting `0` AI calls when inventory is full and preventing concurrent triggers from overfilling inventory.
11. **Evidence-Backed Factual Claims & Originality Gates:** Require strict Pydantic JSON Schema validation on AI outputs (no full scripts), explicit `content_classification` (`factual` | `satire` | `fiction` | `opinion`), prompt-injection delimiter isolation, source-copy rejection, and verifiable evidence support for `factual` claims (a bare URL or LLM self-confidence alone never passes verification; unsupported factual claims route to `review_required` or `rejected`).
12. **Reuse Existing `channel_settings` Without Schema Duplication:** Reuse existing `language`, `timezone`, `categories`, `custom_niches`, `target_regions`, `automation_mode`, `auto_generate`, `auto_publish`, `require_manual_review`, `daily_target`, `daily_generation_limit`, and `version` columns, placing optional Milestone 06 targeting/editorial settings (`worldwide_targeting`, `secondary_languages`, `excluded_topics`, `audience_preferences`, `regional_relevance_mode`, `editorial_guidelines`, `idea_inventory_target`) inside validated `channel_settings.content_preferences` JSONB.
13. **Five-Table Additive Database Design with Composite Integrity & Retention-Safe Lineage:** Add `trend_sources`, `trends`, `trend_observations`, `content_ideas`, and `api_usage` (`14 → 19` application tables + `alembic_version`) plus additive `UNIQUE (owner_id, id)` on existing `channels`. Enforce composite `trends(source_id, source_type) → trend_sources(id, source_type)` (preventing source-type drift, paired with live `trend_sources` policy joins for immediate revocation), composite `trends(owner_id, channel_id) → channels(owner_id, id)` (provably isolating `private_channel` manual topics), bounded JSONB `trends.manual_evidence_refs` (`0..5` unverified HTTPS links, avoiding a 6th table) and `content_ideas.evidence_refs`, and `ON DELETE RESTRICT` + explicit atomic detachment inside `JobQueueService.purge_expired_terminal_jobs` instead of invalid blanket composite `ON DELETE SET NULL` FKs on `NOT NULL` ownership columns (see [Trend Discovery & Content Ideation Design §4](../architecture/trend-discovery-and-ideation-design.md#4-database-architecture-and-schema-contracts)).
14. **Verified Suggested RSS Catalog with Manual Opt-In:** Maintain a curated catalog of suggested RSS/Atom feeds that are **all disabled by default**; operator activation must be explicit after verifying source terms, HTTPS allowlisting, and bounded metadata-only collection. Unverified feeds remain disabled.
15. **Per-Channel Editorial Automation Modes & 4-Slot Mobile UI:** Map existing `channel_settings.automation_mode` (`manual`, `semi_auto`, `full_auto`) cleanly to editorial transitions (`proposed`, `review_required`, `ready`, `rejected`, `archived`), ensuring `require_manual_review = true`, `paused`/`archived` channel states, and hard safety gates always take precedence over automatic readiness, and `ready` never triggers publishing in Milestone 06. Extend desktop navigation with `Trends` and `Ideas`, while keeping the mobile bottom bar at 4 uncluttered slots (`Overview`, `Channels`, `Ideas`, `More` containing `Trends`, `Jobs`, `Sessions`, `Settings`).

---

## 5. Consequences & Trade-Offs

### Positive Consequences
- **Strict Zero-Cost & Small-Footprint Operation:** Zero added containers, brokers, GPUs, or billable cloud APIs; preserves `max 5` combined app DB connections and Neon Free auto-suspend discipline.
- **Defense-in-Depth Security:** Keeping raw API keys in the parent process while parsing untrusted XML/JSON inside isolated child processes eliminates a whole class of credential-exfiltration failures.
- **Policy Resilience:** Separating YouTube API data at both schema and route levels protects ViralFlow against YouTube compliance audit violations; configurable model IDs insulate against Gemini/Groq model deprecations.
- **Clean Milestone 07+ Runway:** `content_ideas` exposes composite `U(channel_id, id)` so Milestone 07 `scripts(channel_id, idea_id)` attaches additively without schema rework.

### Accepted Trade-Offs & Limitations
- **Local Quota Estimates vs. Live Provider Truth:** Neither Gemini nor Groq provides a real-time remaining-quota query API for free tiers; ViralFlow tracks conservative local estimates and honors HTTP `429` / `Retry-After` as authoritative backoff signals.
- **Parent-Side IPC Overhead:** Mediating external calls through the parent process adds one NDJSON round-trip (~1–3 ms) per provider call — negligible compared to 0.5–15 s external HTTP/LLM latency, and bounded by strict per-job provider call caps.
- **Lexical/Trigram vs. Semantic Similarity:** Lightweight fingerprint + token Jaccard + character trigram duplicate detection catches lexical and structural repeats at near-zero RAM cost, but may miss pure paraphrases using completely different vocabulary (acceptable for Milestone 06; operator review provides final editorial backstop).
- **Non-Kernel Subprocess Sandboxing:** Python `subprocess.Popen` + stripped env isolates credentials and memory/lifetime, not Linux network namespaces or syscalls; OS-level egress controls are deferred to Milestone 15 containers.

---

## 6. Security, Operational & Future Compatibility Implications

- **Security:** All external feed/manual/AI text treated as untrusted; SSRF validation checks resolved IPs on initial fetch and every redirect hop; `defusedxml` blocks XXE/billion-laughs; manual evidence URLs never trigger unrestricted server-side fetches; Gemini free-tier prompts never contain PII/secrets; private manual topics strictly isolated by `(owner_id, channel_id)`; all `/api/v1/{trends,ideas,quotas}*` endpoints enforce MFA, CSRF, Origin, owner isolation, and `Cache-Control: no-store`; PWA remains static-only.
- **Operations:** `VF-048` must update `.github/workflows/backend-migrations.yml` `on.push.branches` to cover `main`, `dev`, and `feature/**` (preserving all existing path filters and PR triggers) **before** relying on push CI on `feature/trend-discovery-content-ideation`. `VF-056` verifies final CI coverage across AMD64, PostgreSQL 17, Linux ARM64, and Frontend CI.
- **Future Compatibility:** Ready `content_ideas` (`U(channel_id, id)`) feed Milestone 07 (`scripts`) directly; `api_usage` scales cleanly to Milestone 08 TTS/image providers and Milestone 13 YouTube/Facebook publishing quotas; `discover_trends` and `generate_content_ideas` expose callable job contracts ready for Milestone 10+ recurring schedulers.

---

## 7. Reconsideration Criteria

Revisit this ADR if any of the following measured conditions arise:
1. **Owner Upgrades to Paid AI Tiers:** Re-evaluate privacy terms, higher rate limits, and optional context caching/Batch API (explicit owner authorization required before any billing).
2. **High Semantic Duplicate Rate Observed in Production:** If lexical/trigram matching allows excessive paraphrased duplicates across hundreds of videos, evaluate lightweight ARM64-benchmarked embeddings or `pgvector`.
3. **Subprocess Kernel Sandboxing Needed Earlier:** If third-party parser risk grows before Milestone 15, add container network-policy egress allowlists or seccomp profiles around worker containers.
4. **Measured Linux ARM64 Memory Approaches `2 GiB`:** Benchmark actual Milestone 06–09 RSS on Ubuntu 24.04 ARM64 before enabling concurrent media workloads.

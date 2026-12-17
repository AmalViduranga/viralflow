# Infrastructure

Deployment definitions, reverse proxy configuration, infrastructure-as-code, and observability setup for ViralFlow.

> **Status:** Directory scaffolded. Dockerfiles, Docker Compose stacks, Caddyfiles, monitoring configurations, and Terraform modules are planned for future phases.

## Directory Layout

- `docker/` — Container build files and Docker Compose configurations for local and server deployments.
- `caddy/` — Caddy reverse proxy configuration for routing and automated HTTPS/TLS termination.
- `monitoring/` — CloudWatch integration, log shipping, health checks, and application monitoring configurations.
- `terraform/` — Infrastructure-as-code definitions planned for a later phase to manage AWS resources declaratively.

## Target Deployment Profile

- **Host:** Single AWS EC2 instance (~2 vCPUs, 2 GiB RAM) running Ubuntu Server 24.04 LTS.
- **Architecture:** ARM64-compatible container images and tooling for cost efficiency and portability.
- **Budget:** Zero out-of-pocket initial operating budget using eligible AWS credits and free service tiers.

## Architectural Boundaries

- **Separation of Concerns:** Infrastructure and operational configuration are maintained separately from application business logic in `frontend/`, `backend/`, and `ai-worker/`.
- **Declarative & Reproducible:** Version-controlled infrastructure files define topology and templates only—never live secrets, SSH private keys, TLS certificates, or host-specific credentials.
- **State & Runtime Isolation:** Terraform state files (`*.tfstate*`), `.terraform/` working directories, sensitive `*.tfvars` files, local Docker volumes, and PostgreSQL data directories are excluded from version control. Terraform dependency lockfiles (`.terraform.lock.hcl`) remain eligible for tracking.

## Summary

<!-- Briefly describe what this pull request changes and why. -->

## Related Issue or Task ID

<!-- Example: Task ID: VF-001 | Closes #12 -->
- Task ID / Issue:

## Type of Change

- [ ] `feature` — New functionality
- [ ] `fix` — Bug fix
- [ ] `hotfix` — Urgent production fix
- [ ] `chore` — Maintenance, configuration, or dependencies
- [ ] `docs` — Documentation only
- [ ] `ci` — CI/CD workflow changes
- [ ] `infra` — Infrastructure, Docker, Caddy, monitoring, or Terraform
- [ ] `test` — Test additions or improvements

## Affected Components

- [ ] `frontend/`
- [ ] `backend/`
- [ ] `ai-worker/`
- [ ] `infrastructure/`
- [ ] `scripts/`
- [ ] `docs/`
- [ ] Repository root / `.github/`

## Implementation Details

<!-- Summarize key design decisions, file changes, and architectural boundary considerations. -->

-

## Testing Performed

<!-- List commands executed, manual checks performed, and observed outcomes. -->

- [ ] Automated tests run and passing (or N/A for non-code changes)
- [ ] Manual verification completed

Details:
-

## Security Considerations

- [ ] No secrets, credentials, tokens, keys, or `.env` files committed
- [ ] Frontend does not receive private provider or publishing credentials
- [ ] Channel data and publishing credentials remain logically isolated
- [ ] Input validation / authentication / authorization impact reviewed (or N/A)

Notes:
-

## Database Migration Impact

- [ ] None
- [ ] Additive / backward-compatible migration included
- [ ] Breaking schema change (explain migration and downtime plan below)

Notes:
-

## Infrastructure Impact

- [ ] None
- [ ] Docker / Docker Compose / Caddy / monitoring / Terraform changes included
- [ ] Environment variable updates required (documented in `.env.example`)
- [ ] Verified compatibility with 2 vCPU / 2 GiB RAM Ubuntu 24.04 LTS (ARM64) target

Notes:
-

## Cost Impact

- [ ] None (stays within zero out-of-pocket budget / free quotas / eligible AWS credits)
- [ ] Potential quota or cost impact (explain below before merging)

Notes:
-

## Screenshots (Where Applicable)

<!-- Attach UI screenshots or diagrams for visual/frontend changes, or write N/A. -->

N/A

## Rollback Considerations

<!-- Describe how to safely revert this change (e.g., revert merge commit, downgrade Alembic migration, restore config). -->

-

## Reviewer Checklist

- [ ] Branch targets `dev` (or `main` for release/hotfix PRs) and uses merge commit strategy
- [ ] Changes stay strictly scoped to the stated task/issue
- [ ] Documentation and `.env.example` files updated if behavior or configuration changed
- [ ] No generated media, local caches, or untracked temporary artifacts included
- [ ] `git diff --check` passes with clean formatting and line endings

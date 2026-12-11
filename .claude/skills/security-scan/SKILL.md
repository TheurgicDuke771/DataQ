---
name: security-scan
description: Run the end-of-week security scan (CONTRIBUTING rule 36) — Dependabot + secret-scanning alerts, local mirror of the CI dependency audits, betterleaks sweep, OWASP spot check on endpoints added this week, secret-store access audit, and credential rotation. Use weekly, before a deploy, or when the user asks "run the security scan" / "any open vulns?".
disable-model-invocation: true
---

# security-scan

## Purpose

Operationalize CONTRIBUTING rule 36 (end-of-week quick scan) into one repeatable checklist. Read-only against the repo and GitHub; never fixes anything itself — findings get routed per the Rules at the bottom.

Optional arg: `--since <YYYY-MM-DD>` — start of the review window (default: 7 days ago).

## Steps

Run every step even if an early one fails; the value is the complete weekly picture. Mark steps you couldn't run as ⚠️ SKIPPED with the reason.

### 1. Dependabot vulnerability alerts (async layer)

```bash
gh api 'repos/TheurgicDuke771/DataQ/dependabot/alerts?state=open&per_page=100' \
  --jq '.[] | {pkg: .dependency.package.name, eco: .dependency.package.ecosystem, sev: .security_advisory.severity, cve: .security_advisory.cve_id, summary: .security_advisory.summary}'
```

Empty output = clean. For each open alert, note whether a Dependabot PR already exists (`gh pr list --author app/dependabot`).

### 2. GitHub secret-scanning alerts

```bash
gh api 'repos/TheurgicDuke771/DataQ/secret-scanning/alerts?state=open' --jq '.[] | {type: .secret_type_display_name, url: .html_url}'
```

A 404 means the feature isn't enabled for the repo — report that as a ⚠️ finding itself, don't silently skip.

### 3. Local dependency audit (mirror of the synchronous CI gate)

Mirror CI **exactly**: read the current invocations from `.github/workflows/ci.yml` (`backend-audit` and `frontend-audit` jobs) and run them verbatim — including the pinned `pip-audit` version and any `--ignore-vuln` flags present (each `--ignore-vuln` carries a workflow comment naming the issue that removes it; an ignore without such an issue is a finding). Backend: `pip-audit --disable-pip` over `uv export --locked --all-groups --no-emit-project` (every version `uv.lock` pins) and over `packages/dataq-client/requirements-dev.txt`. Frontend: **not** `pnpm audit` — npm retired the legacy audit endpoints in 2026 (410), so CI runs `node scripts/audit_bulk.cjs --audit-level=high` from `frontend/` (the job keeps its "pnpm audit" name because it is the required-check context).

Also sweep the OTHER synchronous CI security gates, not just the audits: **Bandit** (`bandit -c pyproject.toml -r backend/app/` — judge by exit code, not warnings), **betterleaks** (step 4 below), and read the latest **CodeQL** run's findings (`gh api repos/TheurgicDuke771/DataQ/code-scanning/alerts --jq '.[] | select(.state=="open")'`). A weekly scan that never looks at SAST output isn't a scan.

Running these here catches vulns published since the last PR merged. An advisory on CI's ignore list is accepted risk — mention it under "known/accepted", never as a new finding.

### 4. Secret scan sweep (full tree, not incremental)

```bash
pre-commit run betterleaks --all-files
```

CI scans incrementally (only new commits); this weekly full sweep is the backstop. Also eyeball `git log --since <window> --stat` for any new tracked file that looks credential-shaped (templates must ship secret keys blank — CLAUDE.md §11).

### 5. OWASP spot check on new/changed endpoints

List API surface changed in the window:

```bash
git log --since <window> --name-only --pretty=format: -- backend/app/api/ backend/app/mcp/ | sort -u
```

For each changed router, check (read the code, don't guess):
- **Authz:** route depends on `get_current_user` and suite-scoped access where applicable (owned-or-shared, or `require_workspace_admin`); no generic-identity bypass.
- **Input validation:** Pydantic-validated request bodies; no raw dict passthrough into services; custom-SQL paths keep the read-only single-statement guardrails (ADR 0019).
- **Error shape:** failures return the standard error envelope, never a stack trace or connection string (the #536 traceback-locals leak is the cautionary tale).
- **PII:** anything returning sample rows goes through the column-aware redaction path (#417); nothing logs sample data outside the logger-level redactor.
- **Webhook surfaces** (`/orchestration/events/*`): auth still enforced (ADF shared secret, Airflow HMAC), and payloads treated as hostile input.

### 6. Secret-store access audit

> Not applicable while no live deployment exists; say so in the report.

List who can read the deployment's secret store and flag any principal that is not the app's
own identity, the deploy CI identity or the owner:

- Azure Key Vault: `az role assignment list --scope <vault resource id> --query '[].{who:principalName, role:roleDefinitionName}' -o table`
- AWS Secrets Manager: the IAM policies that grant `secretsmanager:GetSecretValue` on the
  deployment's prefix (`aws iam list-entities-for-policy`, plus resource policies on the secrets)
- OpenBao / Vault: the policies attached to the app's token or AppRole (`bao token lookup`,
  `bao policy read`)

### 7. Credential rotation

> Not applicable while no live deployment exists; say so in the report.

Read the rotation entries in `docs/ops-log.md`, then check the nearest expiries against the
secret store itself; never re-assert a date from memory. DataQ shows an expiry badge only for
credentials that carry one (an Azure SAS, DataQ's own PATs); everything else (S3 keys,
Snowflake key pairs, Databricks PATs) must be tracked where it was issued. The ADF webhook
secret and the Airflow and dbt HMAC keys rotate on any suspicion of exposure (hard cutover,
ADR 0006). Flag anything expiring within 30 days.

## How to report

One summary table — step → ✅ clean / 🔴 finding(s) / ⚠️ skipped(reason) — followed by details per finding (source, severity, affected package/endpoint/credential, suggested next action). End with an explicit verdict: `Clean`, `N findings — action needed`, or `Incomplete — N steps skipped`.

## Rules

- **Security vulnerabilities are never public GitHub issues** (rule 38). Route exploitable findings to GitHub Security Advisories: https://github.com/TheurgicDuke771/DataQ/security/advisories/new (the `/gh-issue-from-finding` skill's `--security` flag does this).
- **Non-sensitive hardening items** (e.g. "add rate limiting", "enable secret scanning") → `/gh-issue-from-finding` as normal issues.
- **This skill never modifies anything** — no dep bumps, no config changes, no rotations. It reports; remediation is separate, tracked work.
- Don't paste secret values, tokens, or full connection strings into the report — name the credential, not its value.

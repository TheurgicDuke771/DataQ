# Deployment

DataQ runs the same container images everywhere. What differs between installations is
configuration, never code (ADR 0010, 0028).

| Target | Use it for | Start here |
|---|---|---|
| Prebuilt-image stack (`docker-compose.ghcr.yml`) | Evaluation and single-host use: HTTPS from a generated CA, TLS on every hop, persistent data directory | [Install](../get-started/install.md) |
| Azure Container Apps | Production on Azure | this page, then the repository's `deploy/README.md` and [`deploy/terraform/azure/`](https://github.com/TheurgicDuke771/DataQ/tree/main/deploy/terraform/azure) |
| AWS ECS Fargate | Production on AWS | this page, then [`deploy/terraform/aws/`](https://github.com/TheurgicDuke771/DataQ/tree/main/deploy/terraform/aws) |
| Any Kubernetes cluster | Production on your own cluster | [Install on Kubernetes](kubernetes.md) |

Azure and AWS are supported at the same level, each with a reference OpenTofu stack.

## Topology

Four services — **api**, **worker**, **beat** (the scheduler, its own process; it never runs
a task) and **frontend** — plus a one-shot **migrate** job, PostgreSQL, Redis and a secret
store. The frontend is the only public surface: it serves the SPA and proxies `/api`, `/mcp`
and `/healthz` to the internal api.

```
Browser / AI clients ──HTTPS──► frontend (nginx + SPA)
                                   │ proxies /api /mcp /healthz
                                   ▼
                     api (internal) ──► PostgreSQL
                         │   ├──► secret store
                         │   └──► OTLP / Application Insights
                         ├──► Redis ──► worker ──► your datasources
                         └──► beat
```

On AWS, CloudFront and an ALB sit in front of the frontend; nginx rejects any request without
the origin-secret header CloudFront adds, so another distribution cannot point at the ALB.

## What you need

- A container platform that can pull from GHCR.
- **PostgreSQL**: a dedicated database and a least-privilege application role.
- **Redis** for the task queue. It holds no state you need to keep.
- A **secret store**: Azure Key Vault, AWS Secrets Manager, or OpenBao / Vault (KV v2).
- **Sign-in**: an OIDC identity provider (an app registration for the API audience and one for
  the SPA), or email OTP with an SMTP relay.
- Optionally, an **OTLP** endpoint or Application Insights for telemetry.

Every setting the backend reads, with its type, default and what it does, is in the
[configuration reference](../reference/configuration.md); the annotated template is
[`.env.app.example`](https://github.com/TheurgicDuke771/DataQ/blob/main/.env.app.example).
Never ship the evaluation defaults.

## Provision and deploy

Provision with the OpenTofu stack for your cloud (ADR 0024). It creates the services, the
migrate job, Redis, the secret store and its identity, telemetry and the SSO app
registrations; you supply the Postgres database and role. The full provisioning runbook,
including the GitHub variables and secrets the workflows read, is the repository's
`deploy/README.md`.

Deploys are manual GitHub Actions workflows: **Deploy** (`deploy.yml`, Azure) and
**Deploy (AWS)** (`deploy-aws.yml`). Both run the same sequence:

1. Build and push the images with an immutable tag (the commit SHA by default).
2. Run the migration and **wait for it to succeed** before rolling anything. Migrations are
   additive, so the running release keeps working on the new schema.
3. Roll api, worker and beat, then the frontend. If the backend fails, the frontend is not
   rolled.

| | Azure | AWS |
|---|---|---|
| Cloud login | OIDC federated credential | OIDC role trusting `repo:…:environment:production` |
| Image tag | `<sha>` | `aws-<sha>` |
| Migration | Container Apps job, polled until `Succeeded` | `run-task` with the api's network configuration, gated on exit 0 |
| Roll | `az containerapp update` per app, then a revision check | `scripts/ci/ecs_roll.sh`: `update-service`, `wait services-stable`, then a check that the primary deployment runs the new image, so a circuit-breaker rollback fails the run |
| Smoke in the workflow | none | the public surface, against `AWS_FRONTEND_URL` |
| Changing env or sidecars | edit `containerapps.tf` and `tofu apply`; the workflow only moves the image | task definitions ignore container-definition changes: use a targeted `tofu apply -replace`, then `update-service` |

## Verify

Run the **pre-deploy** and **post-deploy smoke** checklists in `deploy/README.md` around every
deploy. After a deploy, at minimum:

- `/healthz` returns `200`; the api, worker, beat and frontend run the new tag; the migration
  succeeded.
- `/api/v1/me` and `/mcp/` return `401` without a token (`421` on `/mcp/` means the proxied
  host is not allow-listed).
- A user can sign in, the main pages render, and one suite run completes. That exercises the
  worker, the secret store and a datasource together.
- A forced failure sends an alert, and a repeat is deduplicated.
- A pipeline with a trigger binding succeeds, its suite runs, and the run correlates on
  **Results → Pipelines**.
- An MCP client on `https://<frontend-host>/mcp/` answers the four canonical questions: what
  failed today, run suite X, why did pipeline Y fail, add a null check.

Two opt-in smoke suites exercise a live deployment (never run in CI):
`DATAQ_API=https://<frontend-host> DATAQ_BEARER=<token> python -m backend.scripts.e2e_smoke`
for the API, and `E2E_LIVE_BASE_URL=https://<frontend-host> pnpm e2e` in `frontend/` for the
browser (read-only specs after a one-time sign-in; see the repository's `frontend/e2e/README.md`).
Scale limits per datasource are in [Performance baseline](../architecture/perf-baseline.md).

## Azure and AWS compared

| Concern | Azure | AWS | Local (compose) |
|---|---|---|---|
| Compute | Container Apps + migrate job | ECS Fargate + migrate `run-task` | compose services |
| Public surface | frontend Container App | CloudFront → ALB → frontend | `localhost` |
| Database | PostgreSQL Flexible Server | RDS PostgreSQL | Postgres container |
| Redis | Redis with password auth | ElastiCache (TLS, `rediss://`) | Redis container |
| Secret store | Key Vault via a managed identity | Secrets Manager via the task role | OpenBao (or `env` for host-only dev) |
| Human sign-in | Entra ID through the generic OIDC contract | Cognito through the same contract | email OTP (bundled Mailpit) |
| Machine sign-in | personal access tokens (`dq_live_`) | same | same |
| Telemetry | Application Insights via OTel | ADOT sidecar → X-Ray + CloudWatch | off; the contributor stack starts Jaeger with `--profile telemetry` |
| Email | any SMTP relay | SES (a sandboxed account mails only verified addresses) | Mailpit |
| Edge rate limit | none: the in-app limiter is the only layer | CloudFront WAF per-IP ceiling (`waf_enabled`) | n/a |

The in-app rate limiter fails open when Redis is unwell, so on Azure a flood that also
stresses Redis meets no limiter. Front Door with WAF is the Azure equivalent; the reference
stack does not include it. Neither stack autoscales by default.

### Backend settings that differ

| Concern | Azure | AWS |
|---|---|---|
| Secret store | `SECRET_STORE=azure_key_vault`, `AZURE_KEY_VAULT_URL`, `AZURE_CLIENT_ID` (without the identity's client id every Key Vault read fails) | `SECRET_STORE=aws_secrets_manager`, `AWS_SECRETS_MANAGER_PREFIX`; no credential env, the task role carries access |
| Token validation | Azure validator: `AZURE_TENANT_ID`, `AZURE_API_CLIENT_ID`, `AZURE_SPA_CLIENT_ID`, `AZURE_API_SCOPE`, `AZURE_ALLOW_GUEST_USERS` | generic OIDC: `OIDC_ISSUER`, `OIDC_AUDIENCE`; the profile comes from the userinfo endpoint, because Cognito access tokens carry neither `email` nor `aud` |
| Secret injection | Container Apps secret references | ECS `valueFrom` ARNs |
| Telemetry | `APPLICATIONINSIGHTS_CONNECTION_STRING` | `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318` (the ADOT sidecar) |
| Email | SMTP relay settings | SES SMTP host and an IAM-derived SMTP password |

Both clouds inject secrets at start, so a rotated infrastructure secret (the database
password, for example) needs the dependent services restarted. Datasource credentials are
read from the store at run time and rotate without a restart.

Usage telemetry (ADR 0050) is off on both (`TELEMETRY_SINK=off`). With `otlp` or `file` it
sends the `dataq.usage.*` counter and events only after an admin also opts in;
`GET /admin/deployment` reports it as `usage_telemetry` either way.

### Frontend settings that differ

The frontend is one nginx image configured at start from `DATAQ_*` variables. Both clouds set
`DATAQ_API_UPSTREAM`, `DATAQ_AUTH_MODE=oidc`, `DATAQ_AUTH_AUTHORITY` and
`DATAQ_AUTH_CLIENT_ID`.

| | Azure | AWS |
|---|---|---|
| Scope | `DATAQ_AUTH_API_SCOPE` | `DATAQ_AUTH_SCOPE="openid email profile"` |
| Sign-out | standard RP-initiated logout | `DATAQ_AUTH_LOGOUT_STYLE=cognito` |
| Origin guard | unset | `DATAQ_ORIGIN_SECRET`: nginx returns 403 without CloudFront's header (`/_alb-health` exempt) |

## Hardening options

- **Who can sign up.** DataQ provisions an account for anyone the identity provider vouches
  for, so the provider's registration setting is your access policy. A Cognito pool allows
  self-registration by default; the AWS stack sets `allow_admin_create_user_only = true`.
  Pair it with `OIDC_ALLOWED_EMAILS` or `OIDC_ALLOWED_DOMAINS`, which are checked on every
  request on REST and MCP, so removing an address revokes access. An empty allowlist is
  allowed and logs `auth_oidc_no_signup_allowlist` at every start.
- **Browser security headers** ship with the frontend image. Narrow the CSP's `connect-src`
  to your identity provider with `DATAQ_CSP_CONNECT_SRC` (for Cognito, two hosts: the issuer
  and the hosted-UI domain); the default `https:` keeps sign-in working. `DATAQ_HSTS` sets
  `Strict-Transport-Security` (default one year with subdomains; empty omits it).
- **TLS at the frontend container.** The cloud stacks end TLS at the edge, so the image serves
  plain HTTP by default. Set `DATAQ_TLS_CERT` and `DATAQ_TLS_KEY` to mounted PEM files and it
  serves HTTPS on the same port and redirects HTTP. Setting only one, or an unreadable file,
  stops the container at start with the reason.
- **Verified upstream.** With an `https://` `DATAQ_API_UPSTREAM`, the proxy verifies the api's
  certificate only when `DATAQ_API_UPSTREAM_CA` names a PEM file.
- **A vault behind a private CA.** `OPENBAO_CA_BUNDLE` is the PEM file an `https://`
  `OPENBAO_ADDR` is verified against. A path that names no file stops the api at start.
- **A `rediss://` broker** needs `ssl_cert_reqs`; DataQ defaults it to `required` when the
  URL omits it.

## Running without a cloud

Every seam has a non-cloud implementation, so a fresh clone runs the whole product with no
cloud configuration:

| Seam | Cloud | Local |
|---|---|---|
| Secrets | Key Vault · Secrets Manager | `SECRET_STORE=openbao`: OpenBao in compose (the default; any KV v2 server such as Vault or HCP works the same), or `env` for host-only dev (ADR 0039) |
| Sign-in | any OIDC issuer | email OTP with an allowlist (ADR 0032); PATs for REST and MCP. Under OTP, `/mcp` accepts PATs only |
| Telemetry | Application Insights · OTLP | `OTEL_EXPORTER_OTLP_ENDPOINT` to any OTLP consumer; in the contributor stack (`docker-compose.yml`), `--profile telemetry` starts Jaeger (`:16686`). Unset means off, a supported posture |
| Queue, database | managed services | Redis and Postgres containers |
| Lineage catalog | your catalog | `--profile lineage` starts Marquez (ADR 0034) |

`.env.app.example` already selects the local values. Nothing loads a cloud SDK unless its seam
points at that cloud.

What needs the real service is a **datasource**: Snowflake, Athena and Redshift connections
need the live service. ADLS Gen2, Google Cloud Storage and BigQuery also run against emulators
(Azurite, `fake-gcs-server`, `goccy/bigquery-emulator`). Flat files (local, S3, MinIO), Unity
Catalog (Databricks Free Edition), Iceberg and the PostgreSQL, MySQL/MariaDB, Trino and SQL
Server containers all run locally; `--profile demo` adds a seeded sample warehouse.

## Operating notes

- **Migrations are additive only**: no drop, rename or `NOT NULL` without a default in the
  release whose code needs it. An `ALTER` on a hot table can wait on a worker's lock; the
  recovery is in `deploy/README.md`.
- **Remove demo fixtures** before customer-facing use. The contributor bootstrap
  (`scripts/setup.sh`) seeds them, and a restored database or seeded environment can carry
  them into a deployment. The prebuilt-image stack seeds none; its `--profile demo` sample
  re-creates itself on every start with that profile, so delete it and start without the
  profile.
- Upgrades, backups and rollback: [Upgrade, back up & roll back](backup-restore-upgrade.md).

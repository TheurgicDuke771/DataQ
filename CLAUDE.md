# CLAUDE.md — DataQ guide for AI assistants

Read this before touching code. The working agreements are in [CONTRIBUTING.md](CONTRIBUTING.md)
and the decisions in [docs/site/adr/](docs/site/adr/README.md); this file is the map between
them. Section numbers are cited elsewhere (`CLAUDE.md §4`), so they never change.

---

## 1. Project summary

**DataQ** is a single-tenant, self-hosted data-quality control plane built on Great
Expectations (GX Core). It runs checks against 13 datasource types and reacts to three
orchestration providers. MIT-licensed, bring-your-own-licence (ADR 0031).

| Layer | What |
|---|---|
| **Datasources** (§4) | Snowflake · ADLS Gen2 · S3 and S3-compatible stores · Google Cloud Storage · Unity Catalog (Databricks) · Apache Iceberg · PostgreSQL · MySQL/MariaDB · Trino · SQL Server family (`mssql`) · Athena · Redshift · BigQuery |
| **Orchestration** (§4, monitor and trigger only) | Azure Data Factory · Apache Airflow · dbt |
| **Backend** | FastAPI · Celery + Redis · PostgreSQL + Alembic · Python 3.13 |
| **Frontend** | React · Vite · Ant Design · Monaco · `oidc-client-ts` |
| **Sign-in** (ADR 0032) | dev-bypass (contributors only) · email OTP (local default) · any OIDC issuer (Azure AD and Cognito validated, ADR 0026) · PATs (`dq_live_`) for API and MCP clients |
| **Authorization** (ADR 0033) | workspace role (`admin \| member \| viewer`) × per-suite grant (`view \| edit`, ADR 0027), resolved per request on REST and MCP. Connection changes are admin-only; viewers are read-only |
| **Secrets** (ADR 0039) | `SecretStore`: Azure Key Vault · AWS Secrets Manager · OpenBao (KV v2) · `env` (local dev) |
| **Deploy** | Azure Container Apps · AWS ECS Fargate (OpenTofu stacks) · Kubernetes (Helm). Services: api, worker, beat, frontend. The frontend is the only public ingress and proxies `/api`, `/mcp`, `/healthz` (ADR 0028 §5) |
| **Observability** | structlog + OpenTelemetry (`core/otel.py`) → Application Insights, X-Ray/CloudWatch or any OTLP collector |
| **MCP** (ADR 0008) | FastMCP at `/mcp`: 61 tools — 36 read-only, 19 that change state, 6 live probes gated like writes |
| **LLM** (ADR 0042) | `LLMProvider` seam: Anthropic and OpenAI-compatible endpoints |

Releases: `v1.0.0` 2026-07-04 · `v1.1.0` 2026-08-21 · `v1.2.0` 2026-10-04 · `v1.3.0` 2026-11-28 · `v1.4.0` 2026-12-09.

---

## 2. Architecture

Full diagrams: [docs/site/architecture/overview.md](docs/site/architecture/overview.md).

```
Browser / AI clients ──HTTPS──► frontend (nginx SPA, only public ingress; proxies /api /mcp /healthz)
                                   │
                                   ▼
                     api (FastAPI, internal) ──► PostgreSQL
                         │        ├──► secret store
                         │        └──► OTel exporter
                         ├──► Redis ──► worker (Celery: GX and native engines ──► datasources)
                         └──► beat (own process: schedules and sweeps only, never executes)

ADF ──Azure Monitor webhook──► /api/v1/orchestration/events/adf
Airflow ──DAG callback (HMAC)──► /api/v1/orchestration/events/airflow
dbt ──post-build callback (HMAC)──► /api/v1/orchestration/events/dbt
api ──► Teams / Slack / email / webhook (ResultPublisher)
```

---

## 3. Repo layout

```
backend/
  app/{api,services,datasources,orchestration,alerting,contracts,lineage,llm,mcp,worker,db,core}/
  alembic/          migrations
  scripts/          operator scripts (perf_baseline, upgrade_path, backfills)
  tests/            + tests/support/ (adversarial battery, harnesses), tests/integration/
frontend/           src/, tests/, e2e/, e2e-otp/, e2e-demo/ (static demo)
packages/dataq-client/   Python client + `dataq` CLI, generated from docs/site/reference/openapi.json
docs/
  site/             everything published (mkdocs docs_dir): guides, reference, operate, security, architecture, adr
  progress.md       live cycle tracker (internal)
  ops-log.md        live-deployment change log (internal)
  hooks/, overrides/  mkdocs build hooks and theme overrides
marketing/          the GitHub Pages landing page (docs build into site/docs/)
integrations/       snippets users deploy: adf/, airflow/, dbt/
changelog.d/        one changelog fragment per PR (rule 43)
deploy/             runbook (README.md), terraform/{azure,aws}, helm/dataq
scripts/            setup.sh, local-ca.sh, local-smoke.sh, check-*.py guards, changelog.py
context/            planning input (roadmap), not code
docker-compose.yml        contributor stack
docker-compose.ghcr.yml   prebuilt-image, production-like stack (HTTPS from a generated CA)
```

Module responsibilities: CONTRIBUTING.md, *Module boundaries*.

---

## 4. Datasources vs orchestration — the critical distinction

**Datasources** are what checks run against. Each has a `ConnectionAdapter` and a
`CheckRunner` in `backend/app/datasources/`.

- **Flat files** (ADLS, S3, GCS) share one runner (`flatfile.py`). S3-compatible stores and
  GCS emulators use the optional `endpoint_url`. OneLake is an ADLS connection with
  `auth_type: service_principal` on `onelake.blob.fabric.microsoft.com`, not a separate type.
- **SQL engines** (PostgreSQL, MySQL/MariaDB, Trino, `mssql`, Athena, Redshift, BigQuery) sit
  on the **engine-generic SQL base** (ADR 0045: `generic_sql.py`, one `SqlEngineSpec` each,
  registry `sql_engines.py`, capabilities from `GENERIC_SQL_TYPES`). Pushdown only. **Add an
  engine as a spec; never copy the Snowflake adapter.** Identifiers go through the allowlist
  in `sql.py`.
- **Snowflake** and **Unity Catalog** have their own adapters and native engines (§5).
  **Iceberg** reads natively through `pyiceberg` (ADR 0030); engine-registered Iceberg tables
  also work under the Snowflake and UC connections.

What each SQL engine guarantees, and its traps:

| Engine | Read-only guarantee | Notes |
|---|---|---|
| PostgreSQL | read-only session | |
| MySQL/MariaDB | read-only session | PyMySQL only, never a GPL driver |
| Redshift | read-only session | names lower case; TLS verifies against Amazon's CAs; GX gets the schema with the session (`gx_schema_with_session`) |
| Trino | the Trino user's access control | names lower case; TLS `verify-full` or explicit `disable`; passwords/JWT only over verified TLS |
| Athena | the IAM policy | endpoint from the region; secret key in connect args, never the URL; every check is a billed query |
| BigQuery | `roles/bigquery.dataViewer` + `jobUser` | key file becomes a client in connect args; `maximum_bytes_billed` on every query (default 10 GiB); names case-sensitive; catalog reads use the metadata API |
| `mssql` | the custom-SQL gate + a `db_datareader` login (TDS has no read-only session) | `python-tds` with DataQ's TLS validator (`mssql_tds.py`), always verified; Fabric SQL only through the optional user-installed ODBC lane (`driver: odbc`); DataQ never ships msodbcsql18 or pyodbc |

Every SQL engine applies DataQ's per-query time limit and keeps a lower one the database
user already has, except Redshift, where the limit still replaces it (#2613).

**Orchestration providers are not datasources.** ADF, Airflow and dbt implement one
`OrchestrationProvider` interface (`backend/app/orchestration/`; ADF is the reference, dbt per
ADR 0029). They do exactly five things:

1. **Monitor** pipeline runs into `pipeline_runs` (not `runs`).
2. **Detect failure** from their event channel, with a polling fallback every 10 minutes.
3. **Trigger** bound suites on success via `trigger_bindings` (`provider`,
   `pipeline_or_dag_id`, `env` → `suite_id`). A failure alerts; it never triggers a run.
4. **Answer a gate request** (ADR 0046): `POST /api/v1/orchestration/gate` starts or reads a
   pipeline stage's bound suites and returns the verdict. DataQ never pauses or fails a
   pipeline; the customer's DAG acts on the answer.
5. **Import test results** the provider already evaluated, where it has them (ADR 0057; dbt
   only, through the optional `read_test_results`, found with `getattr` like `read_manifest`).
   They land in system-owned `origin = 'imported'` suites that DataQ never runs and only the
   importer edits (`services/import_guard.py`).

| Provider | Event channel | Auth | Polling fallback |
|---|---|---|---|
| ADF | Azure Monitor alert → webhook | shared-secret `token` in the webhook URL (an action group cannot set headers, ADR 0006) | ADF REST API |
| Airflow | DAG `on_*_callback` → webhook | HMAC (key in the secret store) | Airflow REST `dagRuns` |
| dbt | post-build callback → webhook | HMAC (app-level key) | `run_results.json` artifact (ADLS, S3, file) |

Airflow and dbt callbacks need a snippet in the user's project (`integrations/`).

---

## 5. Check model

A check has three independent axes:

- **`kind`** — how the monitor works (ADR 0012): `expectation` (GX), `freshness`, `volume`,
  `aggregate` (a column statistic in two-sided bands), `comparison` (ADR 0015),
  `schema_drift`, `anomaly` (rolling z-score, optional weekly and yearly seasonality,
  ADR 0048), `pii_drift` (ADR 0049). Results carry a numeric
  `metric_value` and `duration_ms`.
- **`engine`** — what evaluates it (ADR 0036), chosen per check and validated against the
  connection: `gx` everywhere, plus **DMF** on Snowflake and **DQX** on Unity Catalog. DQX is
  never a DataQ dependency (its licence permits use only with Databricks): each run submits
  one serverless job to the user's workspace that installs pinned DQX and returns failing-row
  counts; rules come only from a closed vocabulary with typed arguments.
- **`dimension`** — accuracy, completeness, consistency, integrity, timeliness, uniqueness,
  validity (ADR 0038). Derived from the check type where possible, stored, overridable.
  **NULL means unclassified and renders as a coverage gap**, never a default bucket.

**Unity Catalog runs SQL pushdown by default** (user direction 2026-08-28). A new check type
joins `SQL_PUSHDOWN_EXPECTATION_TYPES` after live Databricks SQL vetting; the pandas frame
batch is the exception (no GX SQL provider, dtype semantics, sampling) and needs a recorded
reason. Custom SQL (`UnexpectedRowsExpectation`) is SQL-only on every engine: GX has no
pandas provider for its metrics.

**GX, pandas and numpy are pinned** in `pyproject.toml` (and so in `uv.lock`). GX's v1 API drifts between
point releases; never track latest.

---

## 6. Working agreements

The 45 rules are in [CONTRIBUTING.md](CONTRIBUTING.md). The ones that shape every change:

- One functionality per commit and PR, with tests (rules 1, 1a); docs in the same PR (1b).
- `/code-review` on every PR, findings posted inline, then fixed or filed (1c, 3). A finding
  is never waved off as pre-existing (3a).
- Branch off fresh `main`; stack dependent PRs (9a); merge `origin/main` in before merging;
  squash-merge; conventional commits.
- CI blocks on lint, format, types, tests with an 80 % coverage gate, secret and identifier
  scans, SAST, dependency CVEs and licences (13–17, 40).
- Python dependencies have one source: `pyproject.toml`, locked in `uv.lock` (rule 21, ADR 0054).
  uv for every env: `uv sync` locally, `uv sync --locked` in CI and the image (rule 18).
- Migrations are backward-compatible and two-step (30–31).
- Changelog entries are `changelog.d/` fragments (43). Published docs never cite tickets or
  link internal files (41).
- New code meets the standards in force, accessibility included (44); interfaces use their
  open standard (45).

---

## 7. Required reading before coding

1. [CONTRIBUTING.md](CONTRIBUTING.md)
2. The ADRs that bear on the change ([index](docs/site/adr/README.md))
3. [docs/progress.md](docs/progress.md) — the current cycle

---

## 8. Local dev quickstart

```bash
./scripts/setup.sh      # asks for your sign-in email (OTP via the bundled Mailpit, http://localhost:8025);
                        # writes the gitignored .env/.env.app, installs hooks, migrates, seeds
source .venv/bin/activate   # the worktree's env from uv.lock (or prefix commands with `uv run`)
docker compose up       # contributor stack: UI http://localhost:3000, Swagger http://localhost:8000/docs
```

Sign in, open a seeded suite and **Run now**; read the run back through
`GET /api/v1/runs/<run_id>`.

The production-like stack is `docker-compose.ghcr.yml` (prebuilt images, HTTPS, TLS on every
hop, persistent `DATAQ_DATA_DIR`); `scripts/local-ca.sh` trusts its CA and
`scripts/local-smoke.sh` smokes it (TLS, the public surface, auth gates, a real sign-in).

---

## 9. Decisions

[docs/site/adr/README.md](docs/site/adr/README.md) is the only ADR index (one line per ADR,
with status). Open the ADR whenever a decision bears on your change.

---

## 10. Easy to get wrong

- **`pipeline_runs` ≠ `runs`.** They link through
  `triggered_by = '<provider>:<pipeline_or_dag_id>:<provider_run_id>'`, which also keeps
  triggers and gate requests idempotent.
- **`trigger_bindings` is provider-agnostic.** Never add a provider-specific bindings table.
- **Metrics go in `results.metric_value`** (NUMERIC), not only in JSONB `observed_value`:
  trends and anomaly baselines aggregate it in SQL. The column exists; never re-add it.
- **Log redaction is at the logger** (`core/logging.py`), not at call sites.
- **A guard at one door is usually missing at its sibling**: the second route, the MCP twin,
  the import path. Check them all.
- **MCP tool descriptions are for an LLM choosing a tool.** State blind spots in fields, not
  only prose; a new tool can falsify a neighbour's docstring. Test against the four canonical
  queries: what failed today · run suite X · why did pipeline Y fail · add a null check.
- **ADF alerting needs the deployment's public URL**: the action group posts to
  `<frontend>/api/v1/orchestration/events/adf`.
- **Partial indexes need care under psycopg3 server-side binding**
  ([architecture/partial-indexes-and-the-driver.md](docs/site/architecture/partial-indexes-and-the-driver.md)).
- **A new frontend `<Route>` is added to `frontend/e2e-demo/routes.ts`** for the static demo,
  and to the a11y scan (rule 4b); tests fail otherwise.

---

## 11. What not to do

- ❌ Treat ADF, Airflow or dbt as a datasource in the connection editor, check editor or suite
  model, or branch on a provider in service code instead of going through
  `OrchestrationProvider`.
- ❌ Deepen cloud lock-in: no OIDC-provider claims in routes or services (use
  `get_current_user`), no hardcoded cloud resource names or endpoints in business logic, no
  cloud-only assumptions in images (ADR 0010, 0013).
- ❌ `git commit --no-verify` or otherwise skip hooks. Fix what the hook found.
- ❌ Put a credential, even a local or mock one, in a tracked file. Templates ship secret keys
  blank; `setup.sh` generates local values into the gitignored `.env`/`.env.app`.
- ❌ Drop a column in the PR that stops using it.
- ❌ Fix a bug silently, or dismiss a finding as pre-existing.
- ❌ Batch unrelated changes into one commit.
- ❌ Unpin GX, pandas or numpy.
- ❌ Add a GPL, AGPL, SSPL, BUSL/Elastic or Commons-Clause dependency (rule 40).
- ❌ Use conda, poetry, pip-tools or a hand-made venv for the backend env, or edit `uv.lock` by
  hand: change `pyproject.toml` and run `uv lock` (ADR 0054).

---

## 12. Where things live

| What | Where |
|---|---|
| Working agreements | [CONTRIBUTING.md](CONTRIBUTING.md) |
| Decisions | [docs/site/adr/](docs/site/adr/README.md) |
| Architecture diagrams | [docs/site/architecture/overview.md](docs/site/architecture/overview.md) |
| Current cycle tracker | [docs/progress.md](docs/progress.md) |
| Roadmap | [context/roadmap-v1.4.md](context/roadmap-v1.4.md) · [context/roadmap-v1.5.md](context/roadmap-v1.5.md) |
| Deploy runbook, release and smoke checklists | [deploy/README.md](deploy/README.md) — run the pre- and post-deploy checklists around every deploy |
| Changelog | [docs/site/reference/changelog.md](docs/site/reference/changelog.md), fed by `changelog.d/` |
| Static read-only demo (Pages `/demo/`) | [frontend/e2e-demo/README.md](frontend/e2e-demo/README.md) |
| Ops log | [docs/ops-log.md](docs/ops-log.md) — a live deployment's rotations and service changes; never a secret value |
| AI-assistant memory | `~/.claude/projects/-Users-arijit-Coding-Python-DataQ/memory/` |

---

## 13. Status

Task-level status is in [docs/progress.md](docs/progress.md); this section holds the headline.

**v1.4 closed 2026-12-09: `v1.4.0` released** (clearance, planned to 12-16, closed a week
early). Every issue open at the plan was fixed, closed with a reason, rolled to v1.5 by name,
or parked in `Parked — blocked on cloud infrastructure` (label `blocked/infra`).
**Current cycle: v1.5, planned 2027-01-04 → 02-27, started early on 2026-12-11 by the owner**
([context/roadmap-v1.5.md](context/roadmap-v1.5.md)). Week 5's no-cloud items all merged by
2026-12-11. Weeks 1–2 decisions are made ([context/research-v1.5.md](context/research-v1.5.md)):
features incident ownership (#2978) and dbt test-results import (#2979), each ADR-first; no
OpenLineage receiver (#2980, enrich emission); a **full move to uv** (ADR 0054, #2523:
CI, the image, the local env and Dependabot use uv). **Weeks 3–4 (resilience epic #2636)
closed 2026-12-12**: DR guide, broker-aware `/readyz`, backup scripts, platform metrics over
OTLP (ADR 0055), per-destination delivery outcomes with one in-run retry; #2641 and #3022 stay
parked. Weeks 5–7: ADRs 0056 (incident ownership) and 0057 (dbt test-results import) were
accepted by the owner on 2026-12-12 and both were built by 2026-12-13 (#2978, #2979 closed).
The locally buildable v1.5 issues were all done by 2026-12-15 (progress.md), with the three
found along the way (#3083–#3085). A real-world test campaign ran 2026-12-17 → 12-18; the
WCAG 2.1 conformance report (#2520) was published 2026-12-22, and the same day every open
Dependabot PR and CodeQL alert was cleared. What stays open is unscheduled or parked on cloud
infrastructure.
- **Active blockers:** none. The Databricks Free Edition warehouse starts again (owner signed in
  2026-12-11); it stays stopped by default.
- **Accepted advisories:** none. `orjson`, which had four advisories with no fixed release,
  is excluded from the lock (`exclude-dependencies`); the Trino client uses the stdlib `json`.

**Environment.** The project's own cloud test estate was retired 2026-10-03. Users are still
supported on Azure and AWS at the same level, and cloud hosting is the recommended production
path. Live lanes that exist: Unity Catalog on a Databricks Free Edition workspace (warehouse
stopped by default) and BigQuery on a sandbox project (no billing; tables expire after 60
days). Live verification against Snowflake, Azure or AWS waits on a cloud test instance
(#2224): say so rather than assume one. GCS is verified on an emulator only. The local stacks
are the working environment.

**Standing lessons:**
- Merged is not deployed, and deployed is not working: verify in the running artifact and in
  observed behaviour.
- For a value that crosses a driver boundary, only a live run is evidence.
- Prove a regression test can fail against the unfixed code.
- The test suite is blind to privileges and commits; use the real-DB harnesses.
- Check what the code does, not what the ticket or doc says.

Update this section when a week closes.

---

## Appendix — client-side MCP servers (`.mcp.json`)

Distinct from DataQ's own `/mcp` server: these are servers that assistants working in this
repo use.

| Server | Package (pinned major) | Publisher | Purpose |
|---|---|---|---|
| `context7` | `@upstash/context7-mcp@1` (npx) | Upstash | Current library docs while coding |

Claude Code asks once per machine before starting a project `.mcp.json` server; approve only
if the file matches this table. Pin majors and audit quarterly (rule 39).

**Rejected:** a Postgres MCP. The reference server is deprecated, the npm `postgres-mcp` has a
single unaffiliated maintainer and the PyPI one declares no licence (rule 40). `psql` covers
the need.

---

<!-- entire-agent:begin -->
Read .entire/agent-guide.md for this repository's workflow, source inspection, and verification guidance.
@.entire/agent-guide.md
<!-- entire-agent:end -->

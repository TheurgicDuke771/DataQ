# DataQ v1.5 — Weeks 1–2 research memos (2026-12-10)

> Internal planning input (in `context/`, never published). Written for the W1–W2 decisions in
> [roadmap-v1.5.md](roadmap-v1.5.md), which the owner pulled forward on 2026-12-11. These were
> recommendations; the owner's decisions are in the next section and on their issues. Market claims come
> from search results and third-party roundups; verify one before quoting it. The cloud-access
> section is **parked by the owner (2026-12-11)**: kept for when a cloud window is reopened.

## Decisions (owner, 2026-12-11)

| Question | Decision | Where it is tracked |
|---|---|---|
| Features for v1.5 (at most three) | **Incident ownership** and **dbt test results import**, each with an ADR first; no OpenLineage receiver | [#2978](https://github.com/TheurgicDuke771/DataQ/issues/2978), [#2979](https://github.com/TheurgicDuke771/DataQ/issues/2979) (milestone "v1.5 Weeks 5–7 — chosen features") |
| #2523 conda → uv | **Full uv move** (option 3), with an ADR, overriding the memo's stepping-stone recommendation | [#2523](https://github.com/TheurgicDuke771/DataQ/issues/2523) |
| OpenLineage receiver | **No receiver**: emit only, and enrich the emitted facets | [#2980](https://github.com/TheurgicDuke771/DataQ/issues/2980) |
| Cloud access | **Parked** by the owner | — |

## v1.5 W1-W2 feature research (2026-12-10)

Baseline: docs/llm-competitive-research-2026-08.md (commit 8c13abd11, internal, 2026-08-29; LLM/agentic focus only). That survey said: DataQ's BYO/local LLM, validator-gated SQL, deterministic evidence card and MCP honesty are differentiators; ADOPT list = circuit-breaker-style action (since shipped as ADR 0046 gate), task-level duration baselines, documented evidence contract, catalog-constrained check suggestion (shipped, ai-features.md).

### Market since 2026-08 (cited)
- Soda 4.0: contracts-first; Core relicensed Apache->Elastic 2.0 (Jan 2026); Contract Autopilot/Copilot, MCP server, private-preview RCA and "Cleanse" remediation agents, Diagnostics Warehouse (failed records stored in YOUR warehouse). https://soda.io/blog/soda-core-license-update-moving-to-elastic-license ; https://docs.soda.io/release-notes/soda-cloud-release-notes
- GX Cloud sold to FICO, withdrawn 2026-06-01; Fivetran stewards GX Core. Opening for a self-hosted GX-based plane. https://datakitchen.io/blog/the-2026-open-source-data-quality-and-data-observability-landscape/ ; https://getbruin.com/blog/great-expectations-alternatives-2026/
- Elementary acquired by Boomi (2026-10-19); OSS stays Apache but incident mgmt, column lineage, MCP, PR-writing agents are Cloud-only. https://www.beri.net/article/boomi-elementary-data-acquisition-dbt-data-observability-open-source-elementary-cloud-customer-continuity
- Monte Carlo: 2026 energy went to Agent Observability (GA 2026-03-12; Agent Bricks 06-15) - a different category. https://montecarlo.ai/blog-agent-observability-announcement-features
- Databricks: anomaly detection (freshness/completeness per schema) GA 2026-10-29, results in system table; DQX 0.17.x. https://docs.databricks.com/aws/en/release-notes/product/2026/october
- Snowflake: schema-level DMFs GA (Apr), group-by DMFs GA (May), DQ monitoring dashboard preview (Jul 29), ON_VIOLATION_ACTION (skip downstream dynamic-table refresh / run remediation task) preview 2026-12-01. https://docs.snowflake.com/en/release-notes/2026/other/2026-12-01-data-quality-violation-actions
- OpenMetadata 1.10: lineage-based alert propagation to downstream OWNERS, contract SLAs; 1.11: DQ-as-code (Python in pipelines), dimensionality (per-segment) tests. https://open-metadata.org/blog/announcing-openmetadata-1-10 ; https://open-metadata.org/blog/announcing-openmetadata-1-11
- DataHub: column-metric anomaly assertions (Cloud beta), incident assignee filter, failure actions create/resolve incidents, MCP returns assertion results; OSS turned Data Contracts OFF by default (2026-11-18 PR) - low demand signal for contracts-as-governance. https://releasebot.io/updates/datahub
- Anomalo: NL rule writing since Apr; Agentic Suite mostly "coming soon". Bigeye: pivot to AI trust/guardrails. Sifflet: monitors-as-code, Sentinel agent. Metaplane (Datadog) unchanged. Source: https://datakitchen.io/blog/the-2026-data-quality-and-data-observability-commercial-software-landscape/
- Platform-native DQ (Snowflake, Databricks, Fabric) now free/default: the "monitor everything freshness+volume" baseline is commoditised; DataQ's coverage feature should stay cross-engine.
- Not found: Lightup, Telmai, dbt Cloud 2026 DQ news (no reliable source in searches; treated as no signal).

### DataQ today (code-checked)
13 datasources, 7 check kinds + comparison, anomaly w/ weekly+yearly seasonality, PII drift, 3 engines (GX/DMF/DQX), auto coverage, LLM sqlgen/suggest/RCA (BYO incl. Cortex), ODCS contracts, incident lifecycle open->acknowledged->resolved with evidence card, lineage (OL emit, dbt manifest, Marquez pull), downstream impact in alert emails, gate endpoint, MCP 59 tools, ADR 0053 catalog seam (Proposed).

### Gap review (grep of backend/app)
REAL gaps:
1. No incident assignee/owner and no routing by owner: grep "assignee" = 0 hits; owner_user_id exists only on suites. Alerts go per-suite channel, not to the owner of the affected asset or downstream asset. Competitors: OM 1.10 owner propagation, DataHub assignee. Matters to self-hosted teams (small teams still need "who has this").
2. No OpenLineage RECEIVER: backend/app/lineage only emits/pulls (ADR 0034). Roadmap already has yes/no pending. Airflow/Spark/dbt-ol users could feed edges + run events without Marquez. Demand signal: only roadmap, no ticket.
3. dbt test results are not ingested as DQ results: orchestration/dbt.py reads run_results.json only to mark pipeline_runs failed; individual test outcomes never become checks/results/incidents. Elementary OSS/dbt users are the largest self-hosted DQ population; Elementary going to Boomi frees that audience.
4. No remediation-side hook besides webhook (no PagerDuty/Opsgenie native; ITSM tier 2 is a non-goal, so webhook stays the answer). Not a gap worth building.
5. Per-segment (dimensionality / group-by) checks: none in DataQ (OM 1.11, Snowflake GROUP BY DMF GA). Real but touches every engine.
6. Failed-record store in the customer's warehouse (Soda Diagnostics Warehouse): DataQ stores redacted samples in its own DB; a warehouse sink is a possible privacy story but SaaS-ish.
7. Monitors/suites as code in git: suite document YAML + client exist, but no `dataq apply`/drift-check CI recipe verified (grep "gitops" 0). Small gap; doc/CLI work.
SaaS-only / not relevant: SSO tiers, credit pricing, agent observability for AI agents, hosted gateways, autonomous remediation.

### SHORTLIST (max 3) for W5-W7
#### 1. Incident ownership and owner-aware routing  (~2 PR-weeks)
- Problem: an alert lands in a channel; nobody is recorded as responsible; downstream owners are never told when upstream data breaks.
- Evidence: OpenMetadata 1.10 downstream-owner propagation; DataHub assignee filters; Soda/Elementary Cloud incident mgmt. Internal: incident table has status only.
- Seams: incidents + incident_service, asset/suite owner_user_id, lineage edges (downstream impact already computed for email), notification feed + channels, MCP incident tools, tags.
- Risks: authz (assignee must have view on suite; offboarding_service must reassign/clear), alert-storm on wide lineage (cap + dedup), two-step migration (rule 30-31), MCP honesty fields for new tools.
- ADR: "Incident ownership: assignee, asset owners and lineage-based notification".

#### 2. dbt test results as first-class DQ signals  (~2.5 PR-weeks)
- Problem: teams already run dbt tests; today DataQ sees only "build failed" at pipeline level, so dbt-test failures never get incidents, dimensions, trends or alerts alongside DataQ checks.
- Evidence: Elementary (OSS+Cloud) is the incumbent and was just bought by Boomi; DataHub emits dbt/GX results as custom assertions (v1.8); OpenMetadata ingests dbt tests; lineage already parses manifest.json.
- Seams: orchestration/dbt.py run_results + manifest poll, ADR 0029, results table (metric_value, dimension), incident evidence card, asset identity (OL names from manifest). No new datasource (stays orchestration-side; map test->asset by manifest). Possible fallback: ADLS/S3/file artifact already supported.
- Risks: result model for "externally evaluated" checks (read-only, no rerun/dry-run); volume (thousands of tests); redaction of stored failures (never ingest failing rows); must not make dbt a datasource (CLAUDE.md §11) - model as imported results keyed to asset, via OrchestrationProvider hook.
- ADR: "Imported external test results (dbt tests) as read-only results on assets".

#### 3. OpenLineage receiver (HTTP /api/v1/lineage/events), contingent on W2 yes  (~2 PR-weeks)
- Problem: lineage is pulled from Marquez/dbt/warehouse only; Airflow, Spark, dbt-ol and Flink users cannot push events, and run-level OL events (start/fail) could also feed pipeline_runs.
- Evidence: roadmap decision item; ADR 0034 already adopts OL names byte-compatible; OM and DataHub both accept OL; Airflow's OL provider is default-on in recent Airflow.
- Seams: lineage_edges cache, asset identity, PAT/HMAC auth as for Airflow callback, rate limit (ADR 0035), LineageProvider seam.
- Risks: untrusted payload size/volume (adversarial battery), identity collisions, edge trust levels vs warehouse-derived edges, facets bloat.
- ADR: "OpenLineage event receiver" (extends 0034).
Order if only two fit: 2 then 1 (3 is cheapest to defer; roadmap says decide in W1-W2).

### REJECTED
- Per-segment/dimensionality checks: touches all 13 engines + GX; revisit after v1.5 with a Postgres/Snowflake-only spike.
- Native PagerDuty/Opsgenie: ITSM tier 2 non-goal; signed webhook covers it.
- Warehouse-side failed-record sink (Soda Diagnostics Warehouse): needs write grant, contradicts read-only guarantees.
- Autonomous remediation / "Cleanse" agents, ON_VIOLATION_ACTION clones: DataQ never acts on pipelines (ADR 0046); validator-gated human loop is the stated edge.
- Monitoring other AI agents (MC, Bigeye, Acceldata): different product.
- Contracts expansion (producer/consumer requests, SLA clauses): DataHub just turned contracts off by default; weak demand signal.
Note: catalog push (#1690 / ADR 0053) stays demand-gated; GCP Secret Manager SecretStore is already in the roadmap trial list.
Caveat: no live prospect/demand data in repo beyond roadmap; competitor claims are from search snippets and third-party roundups (Soda relicensing details and Elementary acquisition date come from secondary sources; verify before quoting).

## Decision memos (2026-12-10, read-only research)

### Memo 1 — #2523 conda -> uv

#### Facts verified in the repo
- Rule 18: conda for the env; "CI and the images use plain pip on the same requirement files". Rule 21: one source of truth = backend/requirements.txt (56 pins) + -dev (4) / -typecheck (14) / -tooling (5) / -mutation (1). Only DIRECT deps are pinned.
- environment.yml = python=3.13 + pip + `-r backend/requirements-dev.txt`. setup.sh does `conda env create/update`. CI (ci.yml) uses actions/setup-python + `pip install -r requirements-*.txt`; pip-audit runs `-r requirements-dev.txt`. Dockerfile: python:3.13-slim venv, `pip install -r backend/requirements.txt`, then scripts/check-licenses.py over that venv.
- Therefore CI, images and conda already share the same installer inputs; none of them locks transitives. Drift claim is structurally sound: 56+ direct pins, ~216 resolved, so ~140 transitives float per install time. I did not re-run the 75/216 number (no install allowed); it is consistent with the structure, and the issue's own `uv lock` -> 228 pkgs / `uv export` -> 216 pins agree with each other. Treat 75/216 as plausible, not independently verified.
- Issue history: 2026-11-28 maintainer said "stay on conda; revisit v1.4". 2026-12-09 write-up recommends option 2. Roadmap-v1.5 W? lists this as a decision item.

#### uv capabilities (Context7, /astral-sh/uv)
- `uv pip compile --generate-hashes` emits `--hash=` lines for every package; `uv pip compile` works with no venv. `--universal` gives one cross-platform file (markers).
- `uv export --format requirements-txt` renders the universal lock with hashes and `# via` annotations; pip-audit consumes it (issue confirms "no known vulnerabilities").
- Interop: `uv pip install/sync` discovers VIRTUAL_ENV, then an activated CONDA_PREFIX, then .venv - so `uv pip sync` into the conda env works. In project mode uv prefers .venv and ignores the active env unless `--active` / UV_PROJECT_ENVIRONMENT.
- pip installs hashed files only with --require-hashes (all-or-nothing, every transitive must be hashed and pinned; fine for a compile/export output).

#### Options
1. Stay on conda. Zero cost; drift stays invisible (no Dependabot/pip-audit signal for transitives; contributors, CI and images can differ; reproducing a prod bug means guessing versions).
2. Conda + hashed lock. `uv pip compile backend/requirements-dev.txt --universal --generate-hashes -o backend/requirements.lock` (plus a runtime-only lock for the Dockerfile: compile requirements.txt alone). CI/Docker/conda install `pip install --require-hashes -r ...lock` (or `uv pip sync`). requirements*.txt stay the human-edited inputs, so rule 21 survives ("bump in requirement files, then relock"). Needs: a relock script + CI guard (`relock && git diff --exit-code`), Dependabot cannot update a compiled lock directly (it would bump inputs; lock must be regenerated by a bot step or Dependabot `uv` ecosystem not applicable) -> real cost is making the relock automatic. uv becomes a dev/CI tool only (see licence note).
3. Full uv move: pyproject [project].dependencies + groups (maps cleanly per write-up) + uv.lock, `uv sync --frozen`, Dockerfile via uv, Dependabot `uv` ecosystem (documented as supported; group/ignore behaviour for GX/redis/sqlalchemy/Snowflake/pyathena ignores UNTESTED). 31 touchpoints (8 executable: environment.yml, setup.sh, test-backend.sh, reset_dev_db.sh, capture-stack.sh, run-pinned-tool.py, .pre-commit-config.yaml, qa-verifier agent), amends rules 18/21 and CLAUDE.md §6/§11 ("Use venv or poetry" ban, conda bullet), ADRs 0009/0014/0017/0025/0031 mentions. Wins: .venv per worktree (ends the `conda run -n clone` leak), fast bumps, single universal lock with hashes.

#### Recommendation
Option 2 now (v1.5 W2 decision item -> ship in W2-W3), explicitly designed as a stepping stone: its lock output is the same artefact `uv export` produces, so Option 3 later is additive. Do not start Option 3 until the Dependabot `uv` trial passes. Reasons: closes the real risk (transitive drift, supply chain: hashes defeat a swapped artefact on an index) at small cost; keeps rule 18/21 and the `language: system` pre-commit pinning intact; no ADR needed beyond a short amendment note to rule 21 (arguably an ADR-lite since the install path changes).
Caveat to put in the PR: a hash lock must cover every platform CI/dev/Docker use (use --universal; check macOS arm64 + linux x86_64/aarch64 wheels exist, sdist-only transitives like those needing build-essential will still compile from the hashed sdist).

#### What would change the call
- Dependabot `uv` ecosystem trial on a branch handles groups + our ignore list -> go Option 3 (the relock bot problem in Opt 2 disappears).
- Relock automation in Opt 2 proves clumsy (Dependabot PRs red because lock stale) -> jump to Opt 3.
- Contributors hit conda pain (solver slowness, worktree env leaks) repeatedly -> Opt 3 earlier.
- A uv licence/governance change (uv is MIT/Apache-2.0 dual, Astral) or Astral acquisition/relicensing risk -> stay at Opt 2 where uv is replaceable by pip-tools.

#### Licence / supply chain
- Rule 40: uv is Apache-2.0/MIT dual and is a dev/CI tool, not a shipped dependency; scripts/check-licenses.py needs no change in Opt 2. In Opt 3 the Docker builder may use uv (copy the binary from the ghcr.io/astral-sh/uv image, pin by digest) - build-stage only, never in the runtime image.
- Rule 39 is scoped to client-side MCP servers (.mcp.json) - not applicable, but the same spirit says: pin uv's version in CI (`pip install uv==X` or setup-uv by SHA) and in the lock header; treat a publisher change as compromise.
- Net supply-chain gain: `--require-hashes` on all installs; pip-audit can drop `--no-deps` and its warning (confirmed in issue).

#### If Option 3 is chosen later: ADR + PR breakdown
ADR 00NN "uv as the Python project and lock manager" (supersedes the conda half of rule 18; context: drift 75/216, Week-8 and v1.4 feasibility; decision; consequences; alternatives: conda-lock, pip-tools, stay).
PRs (rule 9a stack): (1) pyproject [project]+groups + uv.lock + CI guard `uv lock --check`, ADR; (2) CI jobs to `uv sync --frozen` + pip-audit over `uv export`; (3) Dockerfile builder via uv (+licence gate unchanged); (4) setup.sh/test-backend.sh/reset_dev_db.sh/capture-stack.sh/run-pinned-tool.py/pre-commit/qa-verifier off conda; (5) Dependabot `uv` ecosystem (after trial); (6) docs: CONTRIBUTING 18/21, CLAUDE.md §6/§8/§11, remove environment.yml, changelog fragment. For Option 2 only: PR A relock script + lock files + CI drift guard; PR B switch CI/Docker/audit to the lock; changelog fragment + rule 21 wording.

### Memo 2 — OpenLineage receiver

#### Key finding: emit already exists
ADR 0034 (accepted) already ships OpenLineage EMISSION: backend/app/lineage/emitter.py + dispatch.py (emit_run_lineage_start/terminal), openlineage-python==1.55.0 pinned, dark by default (openlineage_url / OPENLINEAGE_DISABLED), START/COMPLETE/FAIL/ABORT RunEvents, input dataset = asset with DataQualityAssertionsDatasetFacet (assertion, success, column, severity) and a metrics facet (volume row_count only). ADR 0053 notes the facets may already feed DataHub. Asset identity = OL dataset naming spec (namespace+name, engine case kept; ADR 0034 amendment: names do NOT join byte-for-byte across producers, a canonical fold lives in lineage/identity.py). The `LineageProvider` seam (provider.py; Marquez reference) PULLS graphs; `lineage_edges` caches them (connection_id nullable for catalog edges). dbt manifest.json is parsed for edges. So "emit-only" is the status quo; the open question is purely a RECEIVER.

#### Spec check
- OpenLineage docs site currently shows release 1.55.0 (same as our pinned client). DQ assertions facet schema 1-2-0: `status` (pass/fail/skip/error) optional, `success` required, plus name, description, expected, actual, content/contentType, params, severity. DataQualityMetrics: dataset facet documented; an older DataQualityMetricsInputDatasetFacet 1-0-2 is marked deprecated in Context7's copy of the docs (the docs site page did not confirm) - our emitter uses the input-dataset variant (`columnMetrics={}`, rowCount only).
- Cheap emit improvements, independent of the receiver: populate `status` (we drop skip/error results entirely, which the facet can express), `name`, `expected/actual`, move to the non-deprecated metrics facet if confirmed, add more metrics (null counts etc. from metric_value). Worth a small issue; verify facet deprecation against the spec repo first.

#### Does a receiver fit?
- Auth/transport: OL clients POST RunEvent JSON to /api/v1/lineage; transports support an api_key => `Authorization: Bearer`, custom headers; no HMAC signing. DataQ's orchestration channels use HMAC (airflow/dbt) or URL token (ADF). A receiver would be bearer/PAT-style (dq_live_ PATs exist) - consistent with the API-client lane, not the webhook lane; the public-ingress rule (frontend proxies only /api, /mcp, /healthz) means /api/v1/lineage would be internet-exposed: needs rate-limit (ADR 0035), body-size cap, and rule 37's security review scope update.
- OrchestrationProvider fit: poor. The Protocol is parse_event(payload, headers)->RunUpdate|AlertPing, fetch_run_detail, list_recent_runs, with a connection-keyed `resource_config_key` and a webhook_auth descriptor (url_token|hmac). OL events carry job {namespace,name} + run {runId} + eventType START/RUNNING/COMPLETE/FAIL/ABORT, which maps to RunUpdate (provider_run_id=runId, pipeline_or_dag_id=job.name, status from eventType, times from eventTime). But: (a) there is no fetch_run_detail/list_recent_runs (no REST poll; push-only, so no 10-minute fallback if an event is lost), (b) OL job.namespace is a scheduler namespace, not a DataQ connection config key, so attribution to an orchestrator connection needs a new convention, (c) a Spark job and an Airflow DAG and a dbt build all arrive under one "provider", which breaks the `trigger_bindings(provider, pipeline_or_dag_id, env)` and `triggered_by='<provider>:<id>:<run>'` shape unless `openlineage` is a provider whose pipeline id is job.namespace+name, (d) duplicates: Airflow and dbt users would get the same run twice (callback + OL) -> double triggers, mitigated only by the idempotent triggered_by key if ids match, which they would not (OL runId != Airflow run_id).
- Lineage module fit: better for the topology half. COMPLETE events carry inputs/outputs datasets, i.e. edges. That fits `lineage_edges` (connection_id NULL, source='openlineage') via the same canonical-identity step (lineage/identity.py), and is the "push" counterpart of the Marquez pull. Value: warehouse-internal / Spark / ADF-copy lineage that dbt manifest cannot see (ADR 0034 names this blind spot). Costs: unbounded event volume (Spark emits per stage), dataset name reconciliation (the amendment's casing lesson applies; facets differ by producer), a retention/prune model for push edges (pull prunes by scope; push has no 'full snapshot' to prune against -> need last_seen sweep), asset accretion, a new authenticated public write surface.
- CLAUDE.md §11: "never branch on a provider in service code; go through OrchestrationProvider." A receiver as an OrchestrationProvider obeys it; a receiver written as its own lineage ingest endpoint does not touch orchestration at all, so it is not a violation but must not also create pipeline_runs by special-casing in services. Either route must keep `pipeline_runs`/`runs` separation.
- Overlap with ADF/Airflow/dbt: yes for run status of Airflow and dbt (both have OL integrations, and DataQ already has first-class callbacks with polling fallbacks and gate support, ADR 0046); no overlap for Spark, Flink, Great Expectations-run elsewhere, and arbitrary OL producers.

#### Options
A. No receiver, emit improvements only (status quo + facet enrichment).
B. Lineage-only receiver: POST /api/v1/lineage (bearer PAT, workspace-admin-created ingest token), parse datasets from COMPLETE events into lineage_edges, ignore run state, never creates pipeline_runs/triggers. ADR needed.
C. Full OrchestrationProvider "openlineage" (runs + triggers + edges).

#### Recommendation
**Emit-only for now (A), with B parked behind a demand signal; reject C.** Emission is already shipped, so the realistic v1.5 work is enriching the facets (status, expected/actual, non-deprecated metrics facet) and documenting how to point it at Marquez/DataHub. C duplicates existing providers, loses polling fallback and gating semantics, and bends the trigger_bindings key. B is the only defensible receiver, but its value is conditional on users who have OL producers that DataQ cannot already read, and nobody has asked (no issue found; roadmap only asks "yes or no"). The existing LineageProvider pull from Marquez already covers anyone running OL producers into a Marquez/DataHub, since those catalogs receive the events and DataQ pulls the graph - the receiver would only remove the need for that catalog. Suggest closing the roadmap item as "no, emit-only; revisit B if an OL-only user without a catalog appears".

#### What would change the call
- A concrete user with Spark/Flink OL producers and no catalog (B becomes the lightweight answer; "zero-infra blast radius" aligns with ADR 0034's goal).
- Marquez pull proving flaky or too heavy for the harness/compose profile.
- OL adding a signed-event standard (HMAC) or a DQ-result input spec that makes ingestion of external DQ assertions (e.g. GX/dbt tests as OL facets) useful: then ingesting `dataQualityAssertions` from other producers as external check results becomes a feature (a DataQ-as-DQ-hub story), a different and larger ADR.
- Rule 45 pressure (open standards first) could favour B as an inbound standard interface.

#### If yes (Option B): ADR outline and PRs
ADR 00NN "OpenLineage inbound lineage receiver": context (ADR 0034 emit/pull, no push; blind spots); decision (POST /api/v1/lineage, OL RunEvent 2.x schema, accept COMPLETE only, bearer token via PAT scope `lineage:write`, size cap, rate limit, idempotency on runId+eventTime; datasets canonicalised via lineage/identity.py; edges source='openlineage', connection_id NULL, last_seen sweep for pruning; no pipeline_runs, no triggers; DQ facets from third parties ignored in v1); consequences (public write surface -> rule 37 review, asset accretion, name reconciliation); alternatives (C provider, Marquez-only, Kafka transport).
PRs: (1) ADR + PAT scope + ingest token model; (2) schema validation + parser + identity reconciliation + edge upsert with tests from captured REAL openlineage-dbt/airflow payloads (the ADR 0034 lesson: no hand-written fixtures); (3) endpoint, authz, rate limit, body cap, audit, OpenAPI -> client regen (rule 42 additive); (4) sweep/prune job on beat; (5) docs + integration snippet under integrations/openlineage/ + admin UI hint + MCP lineage tool honesty-field review; (6) security review addendum.

## Cloud-access research for the parked blocked/infra issues (2026-12-10)

All terms read on 2026-12-10. Prices/hours are my estimates, not vendor figures.

### 1. Vendor terms (verified unless flagged)

#### Azure free account
- $200 credit, usable within 30 days; after 30 days or when credit is spent you must move to pay-as-you-go, else the account and services are disabled. Upgrading within 30 days keeps the 12-month free amounts. Spending protection means no card charge before upgrade. (https://azure.microsoft.com/en-us/pricing/purchase-options/azure-account)
- 12 months free (page's own list): Container Registry, VMs, Azure Database for PostgreSQL, MySQL, SQL Managed Instance, Cloud Shell. PostgreSQL = 750 h Burstable B1ms + 32 GB (third-party sources; the official free-services page did not show the numbers).
- Always free (examples on the page): Container Apps, App Service, Functions, AKS control plane, Azure Monitor, Data Factory, Cosmos DB, SQL Database. Container Apps grant 180k vCPU-s, 360k GiB-s, 2M requests/month (third-party; verify).
- NOT free: Key Vault (one third-party source says 10k ops free for 12 months; the official page does not list it, so treat as paid, pennies). Azure Cache for Redis / Azure Managed Redis not free. DataQ's Azure stack runs Redis as a Container App (redis.tf, 0.5 vCPU/1 GiB), so no managed Redis is needed.
- Source: https://azure.microsoft.com/en-us/pricing/free-services/ (does not state credit amount itself; the purchase-options page does).

#### AWS free plan (since July 2025)
- $100 credit on sign-up + up to $100 more for activities (max $200). Free plan ends at 6 months or when credits are used, whichever is first; the account then CLOSES (content kept 90 days; upgrade to Paid plan within 90 days to recover, leftover credits carry over). Credits expire 12 months after opening. (https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html, https://aws.amazon.com/free/, https://aws.amazon.com/free/terms)
- Free plan excludes services "that could deplete credits" (full eligible list is only in the console / Free Tier page; I could not retrieve it). Paid plan = all services, pay-as-you-go past credits, same $100+$100 credits, plus short-term trials. Upgrade is one click and keeps credits. Joining Organizations / Control Tower auto-upgrades.
- Eligibility, unverified/mixed: RDS (db.t3/t4g.micro) eligible; ElastiCache and ECS appear eligible; Fargate eligibility not found; Athena contested (AWS account guide lists it, a July 2025 hands-on test hit a "switch to paid plan" wall); Redshift reported ineligible (single older community source). CloudFront/WAF/ALB/Cognito/SES eligibility not checked.
- Redshift Serverless has its own trial: $300 credit, 90 days, for accounts that never used it; not part of Free Tier (https://aws.amazon.com/redshift/free-trial). Whether it needs the Paid plan is unverified; assume yes.
- Practical call: open on the Paid plan (or upgrade on day 1). The $100-200 credit still applies, restrictions vanish, and nothing is charged until credit is gone. Set a budget alarm and a hard teardown date.

#### GCP
- $300 Welcome credit, 90 days, card required (temporary hold). Cannot extend/pause. If not upgraded at the end, billing is disabled, resources stopped, 30-day grace then deleted. Trial blocks GPUs, Windows VMs, quota increases. Credit cannot pay for Vertex AI for sign-ups on/after 2026-11-16 (irrelevant here). (https://docs.cloud.google.com/free/docs/free-cloud-features)
- Always free: 1 e2-micro (us-west1/central1/east1) + 30 GB standard disk; BigQuery 1 TiB query + 10 GiB storage; Cloud Storage 5 GB (US regions); Cloud Run 2M req, 180k vCPU-s, 360k GiB-s; Secret Manager 6 versions, 10k accesses. Matches roadmap ($300/90 d).

#### Snowflake trial
- 30 days from sign-up or until the free balance is used, whichever first; typically $400 credit (third-party/trial page; the docs page gives no amount, so the $400 figure is semi-verified). No card needed per a Nov 2026 guide. Storage also consumes credit. Unavailable: external network access, hybrid tables, outbound private connectivity, Openflow, Duo MFA; AI features off until a card is added. Suspended at expiry, no extension, cancel only via Support. (https://docs.snowflake.com/en/user-guide/admin-trial-account, https://www.snowflake.com/en/snowflake-trial/)
- Note: external network access being off does not affect DataQ's connector use. Needs an XS warehouse with 60 s auto-suspend; a one-day verification costs well under $10 of credit.

### 2. What the stacks use (deploy/terraform)
- Azure: Container Apps env + 5 apps + 1 job, Redis as a Container App, Postgres Flexible Server (var sku; the app DB sits on a looked-up shared server), Key Vault, Log Analytics + App Insights, UAI, azuread apps/SSO, GitHub OIDC, resource-provider registration (rp.tf).
- AWS: VPC, ECS Fargate (4 services + migrate task), ALB, CloudFront, WAF, RDS db.t4g.micro, ElastiCache cache.t4g.micro, Secrets Manager, Cognito, SES, ADOT/CloudWatch logs, GitHub OIDC.

### 3. Per-issue plan
| Issue | Needs | Window | Est. cost | Est. hours |
|---|---|---|---|---|
| #2834 Azure rp.tf registers Microsoft.Web, not Microsoft.App | `tofu plan` on a fresh subscription | Azure | ~$0 (plan only; a fresh free sub is exactly the test) | 1-2 |
| #2827 Azure Redis + frontend->API plaintext | design decision, then apply+verify TLS hops | Azure | ~$5-10 (a few days of ACA) | 4-8 (decision + change + verify) |
| #2641 prod-posture switches (AWS + Azure) | apply with backups/final snapshot/deletion protection/Multi-AZ/replica, then restore/failover drill | AWS (Multi-AZ RDS + Redis replica roughly double the data tier) and Azure | AWS ~$15-30 extra for 3-4 days; Azure ~$5 | 10-14 |
| #2309 keyless auth (MI / IAM role / WI) | run DataQ inside the cloud with managed identity / task role / GKE WI | Azure + AWS (+GCP slice in W5-W7) | folded into the deploys below | 12-20 per cloud |
| #505 AWS + GCP deploy IaC | AWS stack apply + guide; GCP Cloud Run/Cloud SQL/Memorystore/Secret Manager IaC | AWS apply (IaC already exists) + GCP | AWS ~$40-70 for a 7-10 day window; GCP ~$30-60 of the $300 (Memorystore + Cloud SQL dominate) | AWS verify 6-10; GCP build 20-30 |
| #2224 epic: re-run live lanes | every lane on Azure and AWS (deploy, smoke, authenticated write probe) | Azure + AWS | ~$20 Azure, ~$60 AWS | 10-16 per cloud |
| #2901 pyathena 5.x | live Athena: bump, re-diff overridden cursor methods, integration test, query-limit cancel | AWS (needs Athena access) | <$2 (a few billed queries) | 3-4 |
| #2613 Redshift statement_timeout | live Redshift: check pg_settings / current_setting, apply hook | AWS, Redshift Serverless trial ($300, 90 d) or smallest workgroup 8 RPU | <$10 if workgroup is paused/deleted after | 3-5 |
| #2919 Snowflake reserved words | live Snowflake to verify the keyword list and rendering (also unblocks #2224 Snowflake lanes) | Snowflake 30-day trial | <$10 of $400 | 4-6 |

Cost basis for AWS: ALB ~$16-22/mo, Fargate (4 small services) ~$50-90/mo, RDS t4g.micro ~$12-15, ElastiCache t4g.micro ~$12, WAF ~$6+, CloudFront/Cognito/SES near zero. Roughly $110-150/month if left up, so a 7-10 day window is ~$30-60. NAT gateway not seen in the file list (public subnets assumed; verify with `tofu plan` cost output). These are my estimates and were not checked against the AWS calculator.

### 4. Recommendation
Open all four, staggered; each has a clock that starts at sign-up, so the order is set by what can be verified fastest and which clock is shortest.

1. **Azure free account: open at the start of W1-W2 or just before W3 (about 2027-01-18), only after the readiness work below.** The 30-day clock and the $200 cap are the binding limit, and a $200/30-day window is ample (the stack costs ~$1-3/day on ACA). Prep in W1-W2: run `tofu validate/plan` against a mock, resolve #2827 decision, draft the #2834 rp.tf change so the first apply on the fresh sub tests it. Run: #2834 -> #2224 Azure lanes (deploy, smoke, authenticated write) -> #2827 -> #2641 Azure half -> #2309 managed identity slice. Tear down by day 14-20, or upgrade to PAYG ONLY if you want the 12-month PostgreSQL free amount and accept spend risk (not needed).
2. **AWS (Paid plan with the $100-200 credit): open at the start of W3-W4 (resilience epic, 2027-01-18 -> 01-30), since #2641 is in that epic and is where AWS is needed first.** Run back to back in a 7-10 day window: #2224 AWS lanes -> #2641 AWS half (Multi-AZ, final snapshot, restore drill, replica failover) -> #2309 IAM-role slice -> #2901 Athena -> #2613 Redshift (Serverless trial, 8 RPU, delete after) -> #505 AWS deployment-guide section. Destroy everything with `tofu destroy`, keep the account (Paid plan does not close at credit end; leftover cost is $0 when empty). Budget alarm at $50.
3. **Snowflake 30-day trial: open the day you can do #2919 and the Snowflake half of #2224 (suggest W2, any 2-3 days)** and verify the whole Snowflake lane in one sitting (DMF engine too). Cheap, no card, but it is a hard 30-day clock, so do not open it early.
4. **GCP $300/90 d: open at W5 start (2027-02-01) as the roadmap says.** Run: GCS live -> #2309 workload identity -> #505 GCP reference deploy -> Secret Manager SecretStore if accepted. Memorystore/Cloud SQL are the cost drivers; delete after the window. Fits W5-W7 (90 days is far more than needed).

Rationale for staggering: AWS free plan has a 6-month clock, Azure 30 days, Snowflake 30 days, GCP 90 days; opening all together wastes the short clocks while the stacks are not ready. One exception: if Azure and AWS windows are meant to share a prep effort, open Azure first because its rp.tf fix is a one-file change that needs a fresh subscription.

### 5. Could not verify / caveats
- Exact AWS free-plan eligible-service list (console/Free Tier page only). Specifically unverified: Fargate, CloudFront, WAF, Cognito, SES, Athena, Redshift on the Free plan. Mitigation: use the Paid plan.
- Whether Redshift Serverless trial requires the Paid plan.
- Azure: official pages did not show PostgreSQL B1ms quantities or Key Vault free amounts; Container Apps grant sizes came from third-party summaries. Azure Cache for Redis / Managed Redis: no free tier found (not needed, Redis is a container).
- Snowflake $400 amount: from Snowflake's trial page via search snippet and third-party guides; the docs page lists no amount.
- Card is required by Azure, AWS and GCP; a virtual card with a limit is advisable. One free account per person/card on each vendor; the AWS free plan expiry closes the account.
- All cost figures are my estimates. Pricing pages (ALB, Fargate, ElastiCache, Cloud SQL, Memorystore) were not fetched.
- Sign-up eligibility for the user (prior accounts at any vendor) is unknown; the retired 2026-10-03 estate was probably on accounts that no longer qualify for new-customer credits. Check this first: if the old Azure/AWS/GCP accounts are the same identities, the credits may be unavailable and a new email/card/phone is needed (against vendor terms to circumvent; ask the user).

### Sources
- https://azure.microsoft.com/en-us/pricing/purchase-options/azure-account
- https://azure.microsoft.com/en-us/pricing/free-services/
- https://aws.amazon.com/free/ , https://aws.amazon.com/free/terms
- https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html
- https://aws.amazon.com/redshift/free-trial
- https://docs.cloud.google.com/free/docs/free-cloud-features
- https://docs.snowflake.com/en/user-guide/admin-trial-account , https://www.snowflake.com/en/snowflake-trial/
(all accessed 2026-12-10)

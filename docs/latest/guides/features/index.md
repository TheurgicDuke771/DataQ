# Features

A tour of what DataQ does, by area. Each section links to the guide that covers it in full.
For what runs on which datasource, see the [feature matrix](../reference/feature-matrix.md);
for how to set each feature up well, see [Best practices](best-practices.md).

DataQ is a single-tenant data-quality control plane. It runs checks against your data stores,
records every result, shows health per asset, alerts the right people, and reacts to the
pipelines that load the data. The workflow is detect → explain → impact → gate → remediate.

## Datasources

You write checks against thirteen kinds of store
([Datasources & checks](datasources-checks.md)):

- **Warehouses and SQL engines:** Snowflake, Unity Catalog (Databricks), PostgreSQL,
  MySQL / MariaDB, Trino, SQL Server (with Azure SQL, Synapse and Fabric SQL), Amazon Athena,
  Amazon Redshift and Google BigQuery. Checks run in the database.
- **Object stores (flat files):** ADLS Gen2 (and Fabric OneLake through it), AWS S3 and any
  S3-compatible store, and Google Cloud Storage. CSV, Parquet or JSON, one file or the latest
  file matching a pattern.
- **Apache Iceberg**, read natively with `pyiceberg` from a REST, SQL, Glue or Hive catalog.

## Checks

A check is one rule, authored in the UI, over REST or MCP, or imported. There are eight kinds:

- **GX expectations**: column and table rules (not null, unique, in set, in range, regex,
  row count and more) from a vetted subset of Great Expectations, plus **custom SQL** on the
  SQL datasources (rows returned are failures).
- **Freshness**: hours since the newest timestamp, or on a flat file since the file landed.
- **Volume**: row count within a range.
- **Aggregate**: mean, median, sum, standard deviation, min or max of a column, within
  two-sided bands.
- **Schema drift**: a column added, dropped or retyped against a stored baseline.
- **Anomaly**: a value that is abnormal for this table, against a learned baseline, with
  weekday and yearly seasonality and a calendar of known peaks.
- **PII drift**: a new column that looks like personal data and that nobody has classified.
- **Comparison**: reconcile the target against a dataset on any other connection.

Engines other than GX are chosen per check: **Snowflake DMF** on a Snowflake connection and
**Databricks DQX** on a Unity Catalog connection.

Every check also has:

- a **DQ dimension** (accuracy, completeness, consistency, integrity, timeliness, uniqueness,
  validity), filled in from the check type and editable;
- optional **severity thresholds** (warn / fail / critical); blank means plain pass/fail;
- a **dry-run** preview against live data that stores nothing;
- a **version history** you can restore from, with redaction for a version that held something
  it should not have.

The **column profiler** (nulls, distinct count, min/max, top values) helps you pick thresholds,
and **automatic coverage** watches every table of a warehouse connection without hand-written
checks. See [Datasources & checks](datasources-checks.md#author-a-check).

## Suites

A **suite** is a set of checks on one connection and one target: a table, a file or a batch
pattern, or an Iceberg table.

- **Sharing:** per-suite `view` / `edit` grants, capped by workspace role
  ([Access & auth](#access-auth)).
- **Export / import:** move a suite between environments as a document
  ([Suite document](../reference/suite-document.md)).
- **Bulk actions:** select checks to snooze, disable, delete or give the same thresholds.

## Data contracts

Import an [ODCS v3](https://bitol-io.github.io/open-data-contract-standard/) data contract under
**Contracts**. Its enforceable rules become checks; the rest are listed as not enforced. Each
clause reports compliance from the latest run, and the contract exports back as ODCS. See
[Data contracts](data-contracts.md).

## Tags

A **tag** is a workspace-wide label (`finance`, `tier-1`) on a suite, asset, connection or
check. Names are stored lower-case, so `Finance` and `finance` are one tag.

- The Suites and Assets lists filter by tags, keeping rows that carry every chosen tag.
- Tagging needs edit rights on the thing: suite edit for a suite or check, Admin for a
  connection or asset.
- A tagged asset is never removed by the orphan-asset sweep.
- Tags are labels, not a PII classification; that comes from the column policy and warehouse
  tags ([Data protection](#data-protection)).

## Running checks

A suite runs on demand (with live progress and cancel), on a cron
[schedule](scheduling.md), when a bound pipeline succeeds or another suite passes
([Orchestration](orchestration.md)), when a pipeline stage asks DataQ for a gate verdict, or
through `POST /suites/{id}/run` and the `trigger_suite_run` MCP tool. All paths use the same
authorization ([feature matrix](../reference/feature-matrix.md#ways-a-suite-runs)).

## Finding things

Press **⌘K** (macOS) or **Ctrl K**, or use **Search** in the header, to find suites, checks,
connections and runs by name. Results follow your access, exactly like the lists. The same
search is `GET /api/v1/search?q=…`.

## Results, assets and the dashboard

- **Assets** are the main view: every table or file DataQ checks, with health, lineage and
  incidents. Browse them by source (datasource → database → schema → table) or as a searchable
  list. A datasource reads as a short label (`Snowflake · ACCT`), with its OpenLineage
  namespace one hover away.
- **Inventory sync** lists every table a warehouse connection can see, daily, so an
  unmonitored table shows as unmonitored.
- **Two health axes** per asset: connection health (could DataQ reach and run against it?) and
  data-quality health (what the checks found). A run that evaluated nothing reads **No data**.
- **Asset scorecard:** coverage and score per DQ dimension, with dimensions that have no checks
  called out ([details](datasources-checks.md#seeing-coverage-the-asset-scorecard)).
- **Lineage graph:** upstream and downstream assets, and column lineage where the warehouse
  records it.
- **Dashboard:** asset health first, then a severity-weighted health score, pass rate, trends
  and per-suite performance.
- **Run detail:** per-check outcomes, observed against expected, and redacted failing-row
  samples. Each result shows the check as it was at that run.
- **Run comparison:** diff two runs of a suite check by check (regressed, improved, added,
  removed, metric delta). On a run's page, **Compare with…** lists the suite's 20 most recent
  other runs; **More runs…** opens a picker over every run of the suite, paged and filterable
  by status, trigger and date. Either way the earlier of the two runs is the base, so the
  deltas read as what changed since.
- **Trend view:** a check's metric over time with its threshold bands and, for anomaly checks,
  the learned baseline.
- **Exports:** CSV and JSON of a run, and a printable report (Print / Save as PDF).

The app works on a phone: the sidebar becomes a drawer and wide tables scroll in place.

## Orchestration

DataQ observes Azure Data Factory, Apache Airflow and dbt runs; it never runs them, and they
are not datasources. A **trigger binding** maps `(provider, pipeline or DAG or job, env)` to a
suite, which runs when that pipeline succeeds. Failures alert without running suites. A
pipeline stage can also **gate** on DataQ with `POST /api/v1/orchestration/gate`: DataQ answers
and your pipeline decides. See [Orchestration](orchestration.md).

## Alerting

- **Channels:** Microsoft Teams, Slack, email and HMAC-signed webhooks, defined once by an
  Admin and linked to suites, plus an **in-app feed** for every user who can see the suite.
- **Threshold** per suite: fail only, warn and worse (the default), or always.
- **Routing and dedup:** urgency follows severity; you hear about a breakage once and again on
  escalation, and a clean run resets it.
- **Snooze** a check's alerts for N hours, or **disable** the check so it stops running.
- **Poll-health alerts** when an orchestration connection's polling fails three times in a row,
  and again on recovery.

See [Notifications & alerting](notifications.md).

## Data protection

- **Column-aware redaction:** failing-row samples mask the columns the suite's column policy,
  the classifier or warehouse tags mark sensitive. A check's configuration values on such a
  column (accepted values, patterns, bounds) are withheld on every read.
- **Retention:** samples are purged after the retention window; metric history stays.

See [Security & data handling](../security/overview.md).

## Access & auth

- **Sign-in:** email one-time codes (no identity provider needed) or OIDC single sign-on with
  any standards-compliant provider; one mode per deployment.
- **Workspace roles:** Admin, Member, Viewer ([ADR 0033](../adr/0033-workspace-roles-rbac.md)).
  Only Admins manage connections; Viewers are read-only. Roles are managed under
  [Admin → Members](admin.md).
- **Suite sharing:** `view` / `edit` grants per suite, capped by role.
- **Personal access tokens** (`dq_live_…`) for scripts and AI clients, with the user's own
  access ([API keys](api-keys.md)).
- **Profile:** your role, your suites and your API keys.

## AI features

An optional integration with an LLM provider you bring (Anthropic, an OpenAI-compatible
endpoint, or Snowflake Cortex inside your own account) writes custom SQL from a description,
suggests checks from a column profile, and drafts a root-cause narrative for a failed check.
It is off until an Admin configures a provider. Prompts carry the schema and profile
statistics, including the most frequent values of columns not classified as sensitive, and a
narrative also carries the failed check's observed value; raw sample rows never leave the
deployment. See [AI features](ai-features.md).

## AI assistants (MCP)

A **61-tool MCP server** at `/mcp` lets Claude, Copilot, Cursor and other MCP clients read
suites, checks, runs, results, assets, incidents, lineage, schedules, bindings and contracts,
run and cancel suites, author and dry-run checks, and manage schedules and bindings, with the
same per-suite access as the UI. The 61 split three ways: **36 read-only, 19 that change
state**, and **6 that store nothing but open a live datasource connection** and so are gated
like writes. See [AI assistants](mcp-setup.md) and the [tool reference](../reference/mcp-tools.md).

## Observability

Structured JSON logs with a `request_id` carried from the API through Celery to the check run,
PII redaction at the logger, and OpenTelemetry traces, metrics and logs exported to Azure
Application Insights or any OTLP endpoint. See [Observability](../operate/observability.md).

## Deployment

The same images (API, worker, scheduler, frontend) deploy to Azure Container Apps or AWS ECS
Fargate with the reference OpenTofu stacks, or to any Kubernetes cluster with the Helm chart.
The frontend is the only public endpoint. Auth, secrets, observability and orchestration each
sit behind a provider-neutral seam. See [Deployment](../operate/deployment.md).

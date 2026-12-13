# Feature matrix

What runs where, on one page. For the tour of everything DataQ offers see
[Features](../guides/features.md); for how to connect each datasource and author each check see
[Datasources & checks](../guides/datasources-checks.md).

## Check kinds × datasources

| Check kind | Snowflake | Unity Catalog | PostgreSQL | MySQL / MariaDB | Trino | SQL Serverᵉ | Athenaᵒ | Redshift | BigQueryᵛ | ADLS Gen2 (files) | S3 (files)ˢ | GCS (files)ᵏ | Iceberg |
|---|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|
| GX expectations (column / table shape)ˣ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ (no regex) | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Snowflake DMF (native metric functions)ᵈ | ✅ | — | — | — | — | — | — | — | — | — | — | — | — |
| Databricks DQX (runs in your workspace)ʲ | — | ✅ | — | — | — | — | — | — | — | — | — | — | — |
| Custom SQL (rows returned = failures)ᶜ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | — | — | — | — |
| Freshness monitor (hours since latest timestamp) | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Freshness from **file arrival time** (no column) | — | — | — | — | — | — | — | — | — | ✅ | ✅ | ✅ | — |
| Volume monitor (row count in range) | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Aggregate monitor (mean / median / sum / stdev / min / max)ᵍ | ✅ | ✅ | ✅ | ✅ (no median) | ✅ (no median) | ✅ | ✅ (no median) | ✅ | ✅ (no median) | ✅ | ✅ | ✅ | ✅ |
| Anomaly monitor (z-score against a learned baseline)ᵃ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | — | — | — | — |
| Schema-drift monitor (column add / drop / type change) | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| PII-drift monitor (a new column looks like personal data)ⁱ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Comparison / reconciliation (diff against another connection) | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Column profiler (nulls, distinct, min/max, top values) | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Browse for the run target | schema → table | catalog → schema → table | schema → table | schema → table | schema → table | schema → table | database → table | schema → table | dataset → table | folders → file | folders → file | folders → file | namespace → table |
| Sampling block on the run target | — | ✅ | — | — | — | — | — | — | — | ✅ | ✅ | ✅ | — |
| Inventory sync + automatic coverage | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | — | — | — | — |
| DQ dimension + asset scorecard | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Dry-run preview (expectations, aggregate, schema drift, anomaly, PII drift — not freshness, volume or comparison)ʲ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |

**How the ticks were earned.** A tick means an executed run, not only a unit test. PostgreSQL
16, MySQL 8.4 and MariaDB 11.8 run the datasource battery in CI on every change. Trino, Athena,
Redshift, SQL Server, BigQuery and GCS each have an opt-in integration lane. Snowflake, Athena,
Redshift Serverless, Azure SQL and Fabric SQL were verified against live accounts on a 2026 test
estate that has since been retired, so those lanes need a cloud account to run again. Unity
Catalog was verified on that estate too, and re-verified in November and December 2026 on a
Databricks Free Edition workspace: browsing, profiling, dry runs, pushed-down and frame-lane
checks (complex types included), custom SQL, the freshness, volume, aggregate and schema-drift
monitors, DQX in snapshot and stream mode, tag masking, warehouse lineage and a 1M-row run on
both lanes. Its Iceberg REST endpoint was not part of that run. BigQuery's lane runs against
`goccy/bigquery-emulator`; it was also verified once against a real Google Cloud project in
December 2026 (a sandbox, with no billing account). GCS has been verified against
`fake-gcs-server` only, never against Google Cloud.

ˣ **GX expectations.** The full list of types, with the datasources each runs on, is the
[Check types reference](check-types.md). Two types (*match a date format*, *valid JSON*) run
only where the target is read into a DataFrame: flat files, Iceberg and Unity Catalog.
SQL Server refuses the four regex types (T-SQL has no regex operator GX can use), and a
Fabric SQL endpoint also refuses seven multi-column and uniqueness types.

ᵈ **Snowflake DMF** ([ADR 0036](../adr/0036-connection-anchored-check-engines.md)): seven system
metric types, custom DMFs your team created, and the freshness monitor, evaluated by Snowflake's
own Data Metric Functions instead of GX. Chosen per check. Needs Enterprise Edition and the DMF
grants; testing the connection records whether they are available. See
[Snowflake DMF](../guides/datasources-checks.md#snowflake-dmf-adr-0036).

ʲ **Databricks DQX** ([ADR 0036](../adr/0036-connection-anchored-check-engines.md)): eight row
rules evaluated by Databricks Labs DQX in one serverless job per run, in the connection's own
workspace. DataQ never ships DQX. A stream mode evaluates only newly appended rows. DQX checks
have no dry-run preview. See
[Databricks DQX](../guides/datasources-checks.md#databricks-dqx-adr-0036).

ᶜ **Custom SQL** needs a query engine, so it is not offered on flat files or Iceberg (Iceberg is
read with `pyiceberg` scans, not SQL). It is pass/fail with no severity bands, because a count of
returned rows is not comparable across tables.

ᵍ **Aggregate monitor.** One statistic over one numeric column, with two-sided bands. Median is
exact wherever it is offered. MySQL/MariaDB, Trino and Athena have only an approximate
percentile, and BigQuery's exact one does not scale, so median is refused there when you save.

ᵃ **Anomaly monitor.** Learns a rolling baseline of row count, freshness age, per-column
profile or a per-day/per-week value, and reports `skip` until it has enough history. It needs a
live SQL connection to take its own measurement, so it is not available on flat files or
Iceberg.

ⁱ **PII drift.** Runs wherever the column profiler runs and detects two shapes: email addresses
and encoded blobs. A column it does not flag is not thereby clean. It has not yet been run
against a live datasource.

ᵉ **SQL Server** covers SQL Server, Azure SQL Database, Synapse and Microsoft Fabric SQL
endpoints. Fabric needs the user-installed ODBC driver lane. Sessions are not read-only at the
server, so give DataQ a `db_datareader` login. See
[SQL Server](../guides/datasources-checks.md#sql-server-azure-sql-fabric-t-sql).

ᵒ **Athena:** every check is a billed query. There is no read-only session; the IAM policy is
the guarantee. Trino and BigQuery likewise have no read-only session.

ᵛ **BigQuery:** every query carries the connection's `maximum_bytes_billed` cap (default
10 GiB). See [Google BigQuery](../guides/datasources-checks.md#google-bigquery).

ᵏ **GCS:** the same flat-file runner as ADLS Gen2 and S3. Arrival time is the object's creation
time. See [Google Cloud Storage](../guides/datasources-checks.md#google-cloud-storage).

ˢ **S3** means AWS S3 and any S3-compatible store (MinIO, Ceph, Cloudflare R2, Wasabi, Backblaze
B2 and others) through the connection's optional endpoint URL. Every row applies either way. See
[S3-compatible object stores](../guides/datasources-checks.md#s3-compatible-object-stores).

## Assets & lineage × datasources

Every target becomes an **asset**, named by the OpenLineage dataset naming convention
([ADR 0034](../adr/0034-asset-entity-openlineage-identity-lineage-pull.md)). Lineage edges are observed, never
inferred, and arrive through five mechanisms:

1. **Run-stamping.** Each suite run or save resolves its target to an asset. A daily sweep
   retires assets nothing references any more, unless a tag pins them.
2. **dbt `manifest.json`**, read on each successful dbt build
   ([details](../guides/orchestration.md#lineage-from-manifestjson-adr-0034)).
3. **OpenLineage emission.** DataQ sends RunEvents with data-quality facets to `OPENLINEAGE_URL`
   (off by default,
   [details](../guides/orchestration.md#sending-dataqs-results-to-a-catalog-openlineage-emission)).
4. **Catalog pull** from a governance catalog through the `LineageProvider` seam; Marquez is the
   implemented provider (off by default,
   [details](../guides/orchestration.md#lineage-from-a-catalog-the-lineageprovider-seam-adr-0034)).
5. **Warehouse-native pull** from Snowflake (`OBJECT_DEPENDENCIES`, and `ACCESS_HISTORY` /
   `GET_LINEAGE` on Enterprise) and Unity Catalog (`system.access.table_lineage` and
   `column_lineage`). On by default (`WAREHOUSE_LINEAGE_ENABLED=false` turns it off); a principal
   without the grants degrades per connection, and the asset page says so. Column-level pairs
   come from the same pull where the warehouse records them
   ([details](../guides/orchestration.md#lineage-from-the-warehouse-the-warehouselineageprovider-seam)).

| Datasource | Asset namespace / name | ① Run-stamping | ② dbt manifest | ③ OL emission | ④ Catalog pull | ⑤ Warehouse-native |
|---|---|:-:|:-:|:-:|:-:|:-:|
| Snowflake | `snowflake://{org}-{account}` / `DB.SCHEMA.TABLE` | ✅ | ✅ | ✅ | ✅ | ✅ table + column |
| Unity Catalog | `unitycatalog://{host}` / `catalog.schema.table` | ✅ | ✅ | ✅ | ✅ | ✅ table + column |
| PostgreSQL | `postgres://{host}:{port}` / `database.schema.table` | ✅ | ✅ | ✅ | ✅ | — |
| MySQL / MariaDB | `mysql://{host}:{port}` / `database.table` | ✅ | ✅ | ✅ | ✅ | — |
| Trino | `trino://{host}:{port}` / `catalog.schema.table` | ✅ | ✅ | ✅ | ✅ | — |
| SQL Server | `mssql://{host}:{port}` / `database.schema.table` | ✅ | ✅¹ | ✅ | ✅ | — |
| Amazon Athena | `awsathena://athena.{region}.amazonaws.com` / `catalog.database.table` | ✅ | ✅¹ | ✅ | ✅ | — |
| Amazon Redshift | `redshift://{cluster or workgroup}.{region}` / `database.schema.table` | ✅ | ✅ | ✅ | ✅ | — |
| Google BigQuery | `bigquery` (an emulator: `bigquery://{host:port}`) / `project.dataset.table` | ✅ | ✅ | ✅ | ✅ | — |
| ADLS Gen2 (files) | `abfss://{container}@{account}.dfs.core.windows.net` (sovereign clouds use their own suffix; OneLake `abfss://{workspace}@onelake.dfs.fabric.microsoft.com`; Azurite `abfss://{container}@{host}:{port}/{account}`) / base prefix | ✅ | — | ✅ | ✅ | — |
| S3 (files) | `s3://{bucket}` (with an endpoint: `s3://{host[:port]}/{bucket}`) / base prefix | ✅ | — | ✅ | ✅ | — |
| GCS (files) | `gs://{bucket}` (with an endpoint: `gs://{host[:port]}/{bucket}`) / base prefix | ✅ | — | ✅ | ✅ | — |
| Iceberg | `{catalog_uri}` / `namespace.table` | ✅ | —² | ✅ | ✅ | —² |

¹ Where the dbt adapter emits fully qualified names (`database.schema.table` for
dbt-sqlserver and dbt-fabric, `catalog.database.table` for dbt-athena).
² A native `pyiceberg` connection has no query engine and no dbt adapter. An Iceberg table
registered in Snowflake or Unity Catalog gets that row's lineage instead.

The generic SQL engines keep no lineage log DataQ reads, so their lineage comes from dbt,
OpenLineage or a catalog; an empty graph there means "not observed". Orchestration providers
contribute no lineage of their own except dbt (mechanism ②).

## Ways a suite runs

| Mode | Where | Notes |
|---|---|---|
| Run now | Suite detail → Run | Live per-check progress and cancel |
| Cron schedule | Suite detail → Schedules | 5-field cron, IANA time zone, DST-aware, [no backfill](../guides/scheduling.md) |
| Pipeline trigger | Suite detail → Triggers | Runs when an ADF pipeline, Airflow DAG or dbt job **succeeds**; see [Orchestration](../guides/orchestration.md) |
| Upstream suite | Suite detail → Triggers | Runs when another suite's run has no check at fail or critical; loops refused, chains stop at depth 5 ([details](../guides/orchestration.md#run-a-suite-after-another-suite)) |
| Pipeline gate | `POST /orchestration/gate` | A pipeline stage starts its bound suites (or only reads the verdict) and waits ([details](../guides/orchestration.md#gate-a-pipeline-on-dataq)) |
| API / MCP | `POST /suites/{id}/run` · `trigger_suite_run` | Same authorization as the UI |

## Severity & results

| Capability | Notes |
|---|---|
| Severity tiers | warn / fail / critical, banded from the check's metric ([ADR 0016](../adr/0016-severity-derivation-semantics.md)) |
| Operational statuses | `error` (evaluation failed) and `skip` (precondition unmet), kept apart from failures |
| Health score | Severity-weighted, on the Dashboard and each asset |
| Failing-row samples | Redacted per column before display (suite column policy, classifier, warehouse tags) |
| Run comparison | Two runs of a suite diffed check by check, in the UI and at `GET /runs/{id}/compare/{other}` |
| Retention | Samples purged after the retention window; metric history kept |

## Alerting

| Capability | Notes |
|---|---|
| Channels | Teams, Slack, email, HMAC-signed webhook; defined once by an Admin and linked to suites ([details](../guides/notifications.md)) |
| Threshold | Per suite: fail-only / warn and worse (default) / always |
| Routing | Urgency follows severity; critical escalates |
| Dedup | First failure and escalations only; a clean run resets |
| Snooze | Per check, N hours |
| Disable a check | Per check or in bulk; kept with its history, left out of runs |
| In-app feed | Every alert, for each user who can see the suite |

## Orchestration providers (not datasources)

| Provider | Failure detection | Polling fallback | Trigger on success |
|---|---|---|---|
| Azure Data Factory | Azure Monitor alert → webhook | ADF REST API, 10 min | ✅ |
| Apache Airflow | DAG callback → HMAC webhook | Airflow REST API, 10 min | ✅ |
| dbt | Post-build callback → HMAC webhook | `run_results.json` artifact, 10 min | ✅ |

### Managed Airflow distributions

The Airflow provider uses the stock Airflow REST API, so a managed distribution works through
the same connection type: set `base_url` to the deployment's Airflow endpoint and use the
platform's API token as the credential (`auth_type: token`, sent as a Bearer token).

| Distribution | Status |
|---|---|
| Self-hosted Airflow | Verified |
| Astronomer (Astro) | Untested. Use a Deployment API token, with `base_url` set to `https://<org>.astronomer.run/<deployment-id>` |
| MWAA / Cloud Composer | Untested; same Bearer-token shape |

The DAG-callback snippet in
[`integrations/airflow/`](https://github.com/TheurgicDuke771/DataQ/tree/main/integrations/airflow)
needs only outbound network access from the worker, so it applies unchanged on a managed
deployment.

## Access: workspace roles × capabilities

Two axes ([ADR 0033](../adr/0033-workspace-roles-rbac.md)). The **workspace role** says what
kind of user you are; **per-suite grants** (`view` / `edit`) say which suites you may touch. A
Member with no share on a suite still cannot see it. Both are enforced on REST and MCP and
resolved on every request, so a role change applies at once, including to API tokens the user
already holds.

| Capability | Admin | Member | Viewer |
|---|---|---|---|
| See and use suites shared with them | ✅ | ✅ | ✅ (view only) |
| Create or import suites (become owner) | ✅ | ✅ | ❌ |
| Receive `edit` shares | ✅ | ✅ | ❌ (capped at `view`) |
| Connections: create / edit / delete / re-auth | ✅ | ❌ | ❌ |
| Connections: list and reference in suites | ✅ | ✅ | list only |
| Connections: test a saved connection, browse for a target | ✅ | ✅ | ❌ |
| Connections: test an unsaved draft | ✅ | ❌ | ❌ |
| Data contracts: import / delete | ✅ | ✅ | ❌ |
| Mint API tokens (inherit the user's access) | ✅ | ✅ | ✅ |
| `/admin`, workspace-wide visibility of every suite | ✅ | ❌ | ❌ |
| Manage roles | ✅ | ❌ | ❌ |

Roles are managed in **Admin → Members**. `WORKSPACE_ADMIN_EMAILS` is a bootstrap and
break-glass list: it grants Admin but never removes it, and a role change must always leave at
least one stored-role Admin. See [Security](../security/overview.md).

## Interfaces

| Surface | What |
|---|---|
| Web UI | Dashboard · Assets · Connections · Suites · Contracts · Results · Profile · Admin |
| REST API | Versioned `/api/v1` ([REST API](rest-api.md)) |
| Python client + `dataq` CLI | Generated from the OpenAPI spec, attached to each GitHub Release ([Python client](../guides/python-client.md)) |
| MCP | 61 curated tools at `/mcp` for AI assistants ([ADR 0008](../adr/0008-mcp-server.md)). Under email OTP sign-in the credential is a PAT ([MCP setup](../guides/mcp-setup.md)) |

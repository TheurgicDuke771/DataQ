# Orchestration integration (ADF, Airflow & dbt)

DataQ **observes** your pipelines and can **run check suites when they finish** — it does
not run the pipelines. Azure Data Factory, Apache Airflow, and dbt all sit behind one
`OrchestrationProvider` interface, so the behaviour is identical.

## What DataQ does with a pipeline

1. **Monitor** — every pipeline/DAG run is recorded in `pipeline_runs`.
2. **Detect failures** near-real-time via a webhook, with a 10-minute polling fallback. A
   failed run keeps the reason the provider sent: ADF's error message, or the `error` an Airflow
   or dbt callback posts (the Airflow snippet sends Airflow's own reason; the dbt snippet sends
   none). An Airflow or dbt run seen only by polling has no reason. **Results → Pipeline runs** and the MCP
   `get_pipeline_status` tool both show it.
3. **Trigger on success** — if a successful run matches an enabled **trigger binding**
   (`provider` + `pipeline/DAG id` + `env` → `suite_id`), DataQ queues that suite.
   *Failures alert but never trigger a run:* a failed run of a bound pipeline sends one workspace
   alert ([Pipeline failure, duration and overdue alerts](notifications.md#pipeline-failure-duration-and-overdue-alerts)).
4. **Answer a gate** — a pipeline stage can ask DataQ whether to continue, and stop its own
   downstream stages when the data fails ([Gate a pipeline on DataQ](#gate-a-pipeline-on-dataq)).
   DataQ still never pauses or fails a pipeline itself.
5. **Watch its baseline** — a bound pipeline that runs far longer or shorter than usual, or is
   overdue, sends a workspace alert
   ([Pipeline failure, duration and overdue alerts](notifications.md#pipeline-failure-duration-and-overdue-alerts)).

## ADF

Azure Monitor raises an alert on pipeline events → an **Action Group webhook** (with the
**common alert schema enabled**) POSTs to `/api/v1/orchestration/events/adf`
(shared-secret authenticated). The alert names the factory/pipeline but no run id, so a
fired alert triggers an immediate targeted poll — the failed run lands in the pipeline
feed within seconds. Succeeded runs are picked up by the same poll on its 10-min cadence.
A fired alert older than `ORCHESTRATION_ALERT_MAX_AGE_MINUTES` (default 60), dated in the
future, or without a fired time is acknowledged and starts no poll, so a captured alert
cannot be replayed to start work; the 10-min poll still records the run.

**Getting the webhook URL:** a workspace admin opens **Admin → Integrations** in the app —
it shows the ready-to-paste inbound URL per provider (the ADF one embeds the shared
secret behind a reveal toggle; treat it as a credential). No hand-assembly from Key
Vault needed. Provisioning details: **One-time provisioning → step 5** in the
repository's deployment guide (`deploy/README.md`).

## Airflow

Add the provided callback snippet
([`integrations/airflow/`](https://github.com/TheurgicDuke771/DataQ/tree/main/integrations/airflow))
to your DAGs — its `on_success_callback` / `on_failure_callback` HMAC-signs and POSTs to
`/api/v1/orchestration/events/airflow`. Polling the Airflow REST API is the fallback.

## dbt

dbt binds to dbt's **universal surface** — the `run_results.json` build artifact plus a
post-build callback — so it works with any dbt runner (Core, Cloud, an orchestrator step)
with no host API dependency (ADR 0029). dbt Core has no callback hook like Airflow's, so
you run a tiny **post-build wrapper**:

Registering any connection — orchestration providers included — is **Admin-only** (ADR
[0033](../adr/0033-workspace-roles-rbac.md)), and is tested before it is saved like any other
connection: if the orchestrator is down when you register it, an Admin can save without testing
and test later (see [A connection is tested before it is saved](datasources-checks.md#a-connection-is-tested-before-it-is-saved)).

- Register a **dbt connection** (Connections → dbt) with its `project_name`, the `jobs` it
  publishes, and the `artifacts_uri` where builds land (`adls://…`, `s3://…`, or `file://…`)
  plus the store's read credential.
  > **`artifacts_uri` is the base prefix, not the full published path** — DataQ appends
  > `/<job>/latest/…` itself. If your publisher writes
  > `adls://<account>/<container>/<prefix>/dbt/latest/run_results.json`, register
  > `artifacts_uri: adls://<account>/<container>/<prefix>` with `jobs: ["dbt"]`. Pasting the
  > publisher's own output variable verbatim usually double-counts the job segment (the poll
  > then looks in `<prefix>/dbt/dbt/latest/` and finds nothing).
  >
  > **Test connection** reads the first job's `run_results.json` and fails, naming the exact
  > path it looked up, when nothing is there. Creating the connection runs the same test and
  > refuses to save on failure, so a **new project** that has never built cannot be saved as
  > is: either run the job once first, or — as an Admin — choose **Create without testing**
  > (`skip_test: true` over the API), then run the job and test again. The poller picks the
  > first run up once it is published.
- **ADLS artifacts** are read with a SAS by default. Choose **Service principal** to read them
  as an Entra app instead (tenant ID, client ID, client secret). The app needs a data-plane
  role on the container, such as *Storage Blob Data Reader*. For an ADLS-compatible endpoint
  such as Fabric **OneLake**, whose SAS lasts at most an hour, set **Account URL** to
  `https://onelake.blob.fabric.microsoft.com`; the workspace is then the container:
  `adls://onelake/<workspace>/<lakehouse>.Lakehouse/Files/<prefix>`. DataQ cannot read a client
  secret's expiry, so track it in Entra ID.
- Copy the callback snippet
  ([`integrations/dbt/`](https://github.com/TheurgicDuke771/DataQ/tree/main/integrations/dbt))
  and run it right after `dbt build`, pointed at that run's `run_results.json`. It HMAC-signs
  (same scheme as Airflow) and POSTs to `/api/v1/orchestration/events/dbt`.
- **Fallback:** DataQ polls `<artifacts_uri>/<job>/latest/run_results.json` on the 10-minute
  cadence, so a build is still recorded even if the callback never fires. Grain is
  **job-level** (one `pipeline_run` per dbt job build).

### Several dbt projects in one environment

Register one dbt connection per project. An environment can hold any number of them, one per
`project_name`; a second connection with the same `project_name` in the same environment is
refused. (ADF and Airflow stay at one connection per environment.) The callback and the poll
attribute each run by the project name, and all dbt connections share the one HMAC signing key.

A trigger binding names a job and an environment, not a project, so job names must stay
unique across the projects of one environment:

- **A job can be listed on only one dbt connection per environment.** Saving a connection
  whose `jobs` repeat another project's job in that environment is refused with
  `409 connection_conflict`, naming the job and the other connection. Rename the job (its
  `DATAQ_DBT_JOB` and its artifacts folder) in one of the projects.
- **List every job a project reports.** While a project is the only dbt connection in its
  environment, DataQ records any job its callback names. Once the environment has a second
  dbt connection, a run counts only for the connection whose `jobs` list it; a callback for an
  unlisted job is acknowledged and ignored. Binding a suite to a job that no connection in the
  environment lists returns a `pipeline_not_listed` warning.
- **A connection change never silences a binding that fires.** Adding a dbt connection,
  editing a connection's `jobs` or deleting a connection is refused with
  `409 connection_conflict` (`reason: bindings_stranded`) when, afterwards, no dbt connection
  in the environment would take the runs of a job an enabled binding names. The error names
  the jobs: list each on one of the environment's dbt connections (on the new one, when adding
  a project), or disable those bindings, and save again. Deleting the last dbt connection in an
  environment is not refused.
- **A callback whose `project_name` matches no dbt connection is ignored.** DataQ answers
  `200 {"status": "ignored"}`, records nothing and triggers nothing, so a typo in
  `DATAQ_DBT_PROJECT` never fails the build; the API log names the project
  (`orchestration_event_unattributed`).

The same `project_name` may be registered in several environments (a project built for `dev`
and for `prod`), but its callback carries no environment. A run goes to the one connection
that can claim its job; when more than one can, DataQ picks one, logs
`orchestration_resource_ambiguous`, and the trigger binding screen warns when you bind
(`ambiguous_orchestration_url`). The poll has no such doubt: each connection reads its own
artifacts.

Rotate any provider's webhook secret or signing key from **Admin → Integrations**: the new
value is shown once, and the old one keeps working for a short grace window so the provider
side can be updated first. Store the HMAC signing key as the `dbt-webhook-secret` in DataQ's secret store; the webhook
URL is shown in **Admin → Integrations** like the others.

### Lineage from `manifest.json` (ADR 0034)

Alongside `run_results.json`, DataQ reads each job's **`manifest.json`** — the sibling artifact
at `<artifacts_uri>/<job>/latest/manifest.json` — for **table-level lineage**. On a **succeeded**
dbt run, the ingest path (webhook immediately, or the 10-min poll as fallback) enqueues an
**async `refresh_dbt_lineage` worker task** — the artifact download + parse + upserts run off the
webhook/poll thread, so ingestion never blocks. The task parses the model dependency graph and
refreshes the `lineage_edges` cache, which powers the blast-radius view (a failing asset's
downstream dependents). Stale edges from a previous refresh of **that connection** are pruned;
another dbt project's edges are never touched (edges are provenance-scoped to the refreshing
connection).

dbt's manifest has no OpenLineage **namespace** (no warehouse account/host), so DataQ **infers**
it from assets you've already resolved via suite targets for the same table names — env-strict
(it never anchors a QA project into the PROD namespace) and majority-wins with a deterministic
tie-break. **Skip conditions** (the refresh no-ops, fail-soft): no manifest published yet, no
matching asset to anchor from, or an empty/too-old manifest. For a **greenfield project** with no
suites yet — or a multi-database project — set **`lineage_namespace`** on the dbt connection
config (the OpenLineage namespace verbatim, e.g. `snowflake://<account>`) to pin the anchor and
bypass the inference entirely.

#### When lineage is empty — check the poll before you check the graph

An empty lineage graph and a broken lineage pipeline once **looked identical in the UI** — the
asset said "No lineage recorded" whether that was the truth or whether DataQ had been unable to
read your artifacts for a week. That is fixed now, but the underlying failure mode is
worth understanding, because it is quiet by nature.

**1. The artifacts-store credential is a single point of failure — now a *visible* one.** The dbt
connection's secret is the read credential for the artifacts store (an ADLS SAS, an S3 secret
key). When it expires, every poll fails with an auth error and DataQ stops reading
`manifest.json` — while the dbt builds keep succeeding and keep publishing artifacts nobody
consumes. DataQ now says so in three places: the **connections list badges** the failing poll with
its consecutive-failure count, the **lineage panel warns** instead of showing a confident empty
graph, and after 3 consecutive failures (~30 min) an **alert is pushed** to your workspace channel
(see [notifications](notifications.md#connection-poll-health-alerts)). Poll failures are also
logged as `orchestration_poll_failed` with `provider=dbt`. If lineage still looks wrong, **test
the dbt connection** (`Connections → the dbt connection → Test`): a red test is your answer.

**2. Fixing the credential is not enough — the backlog is already stranded.** The poll only
records builds whose `generated_at` falls inside its **15-minute lookback** (the half-hourly gap
recovery widens that to one hour, which still misses a longer outage). Once the credential
is restored the poll starts succeeding and still records *nothing*, because every build produced
during the outage is now older than the window. The artifacts are sitting right there in the
store, and DataQ will not read them.

> **Recovery:** re-run the dbt build (or wait for the next scheduled one) so a **fresh** artifact
> lands inside the poll window. The next poll ingests it, dispatches `refresh_dbt_lineage`, and
> the graph repopulates. Re-running the producer is currently the only way to recover a lineage
> gap.

### Import dbt's own test results (ADR 0057)

dbt already evaluates its data tests (`not_null`, `unique`, `relationships`, singular tests and
package tests) on every build. Switch on **Import dbt test results** on a dbt connection
(`import_test_results: true` over the API) to record those outcomes in DataQ instead of
re-running them. It is off by default, and only an
Admin can change it, like any connection setting.

- **When.** After each finished dbt run, **succeeded or failed** (a failing test is what fails
  a build), a worker task reads that job's `run_results.json` and `manifest.json` from
  `<artifacts_uri>/<job>/latest/`. Both artefacts must carry the run's own `invocation_id`, so
  results are never attributed to another build.
- **Where they land.** Each test is placed on its model's asset, found the way
  [lineage from `manifest.json`](#lineage-from-manifestjson-adr-0034) finds it, in one
  **imported suite per asset** on that asset's datasource connection. DataQ never runs these
  suites, and only the import adds or changes their checks. A test with no asset it can be placed on (an ephemeral
  model, a model whose namespace cannot be resolved, or one on no datasource connection) is
  counted by reason and not imported, never placed on a guessed asset.
- **Results.** dbt's own `pass`, `warn` and `fail` are kept, with the failing-row count as the
  result's metric; a test that errored or was skipped is recorded as an error or a skip. The
  test's message is never stored.
- **Retries.** If the artefacts are not there yet or belong to a different build, if they could
  not be read, or if some tests could not be recorded, the run is retried on the 10-minute poll
  cycle for up to **24 hours** after its first attempt, then recorded as unavailable (or as
  partial, with the counts). Artefacts that cannot be parsed, and a connection config that no
  longer validates, are recorded as unavailable at once. Artefacts a newer build wrote after the
  run finished are retried for an hour, in case an overlapping run's upload is still to land,
  then recorded as unavailable (`superseded`). A run's outcome, once recorded, is never
  replaced by a later attempt.
- **Where to see it.** **Results → Pipeline runs** has an **Imported tests** column: the
  outcome, what was recorded or missed, and links to the import runs. Over the API, each dbt
  pipeline run reports `test_results_import`: its outcome, the reason
  it is pending or gave up, and the counts (imported, not recorded, placed on no asset by reason).
  `imported_run_ids` lists the runs the import wrote, one per asset suite, and only those you can
  see. They are kept apart from `triggered_run_ids`, which are the suites the pipeline run
  triggered. The MCP `get_pipeline_status` tool reports the same, so an assistant asked why a build
  failed finds the dbt tests that failed it.
- **Turning it off** stops future imports and retries. What was imported stays, with its
  history. A test removed from the project is disabled on the next import, not deleted.

### Sending DataQ's results to a catalog: OpenLineage emission

DataQ can send each suite run to any OpenLineage receiver. It is off until you set a receiver, and
a receiver that is down never fails a run.

```bash
# Marquez
OPENLINEAGE_URL=http://marquez:5000

# DataHub, without authentication
OPENLINEAGE_URL=http://datahub-gms:8080/openapi/openlineage/

# DataHub with a token: leave OPENLINEAGE_URL unset and use the client's own variables
OPENLINEAGE__TRANSPORT__TYPE=http
OPENLINEAGE__TRANSPORT__URL=http://datahub-gms:8080
OPENLINEAGE__TRANSPORT__ENDPOINT=openapi/openlineage/api/v1/lineage
OPENLINEAGE__TRANSPORT__AUTH={"type":"api_key","apiKey":"<token>"}
```

Set it on the **worker**, which sends the events. The client adds `api/v1/lineage` to
`OPENLINEAGE_URL`.

Each run sends a start event and an end event. The suite is the job, and the table or path it
checks is the job's input dataset. The end event carries two facets:

| Facet | What DataQ puts in it |
|---|---|
| `dataQualityAssertions` | One entry per check: its name, type, column and `status` (`pass`, `fail`, `error` or `skip`). A failing check has a `severity`: `warn` for the warn tier, `error` for fail and critical. `actual` is the measured number, `expected` the check's thresholds or row-count limits, and `params.measures` says what the number means. |
| `dataQualityMetrics` | The row count, and null counts per column, when a check measured them over the whole table. |

- **Read `status`, not `success`.** A check that errored or was skipped has `success: false`, as the
  OpenLineage standard requires, although nothing is known to be wrong with the data.
- **No data values are sent.** `actual` is only ever a count, a percentage, an age or a score. A
  minimum, maximum, sum, mean or custom metric is left out, and so are sample rows and custom SQL.
- **DataHub keeps only part of it.** It stores the metrics facet as a dataset profile, and does not
  store the assertions facet. Marquez stores both.

### Lineage from a catalog — the `LineageProvider` seam (ADR 0034)

The dbt slice above sees only what the dbt manifest models. A **governance catalog** sees
more — including consumers that emit no OpenLineage themselves (a Power BI report now sitting
downstream of a monitored mart). DataQ pulls that graph through a provider-agnostic
**`LineageProvider`** seam (mirroring the `OrchestrationProvider` discipline — no
provider-specific branching in service code), caching the pulled edges into the same
`lineage_edges` table with `source='marquez'`. The seam's graph carries a **node kind** per node
(`dataset` today; `job` collapsed through; `bi_report`/`dashboard` reserved) — so **downstream
nodes are not assumed to be tables**, and a BI/dashboard node round-trips the moment a
capable catalog (Purview/DataHub) lands behind the seam, with no schema or query change.

- **Cross-producer identity — names do NOT join byte-for-byte** (ADR 0034 amendment).
  OpenLineage has no case-folding rule, so two producers naming the same physical table need not
  agree: real `openlineage-dbt` emits `DATAQ_DB.ANALYTICS.mart_order_revenue` where DataQ's asset
  identity is `DATAQ_DB.ANALYTICS.MART_ORDER_REVENUE` (its `database`/`schema` come from the dbt
  profile, the table from the model filename). Namespaces *do* agree. So the pull **enumerates the
  catalog's own dataset names and seeds with those**, reconciling them to DataQ's assets through an
  engine-correct fold (`snowflake://` → upper, `unitycatalog://` → lower, and **no fold** for
  `abfss://`/`s3://`/Iceberg, which are case-**sensitive**). An exact name always wins over the
  fold, and an ambiguous fold (two catalog datasets folding to one key — Snowflake's quoted
  `"orders"` vs unquoted `ORDERS`) is **refused, never guessed**. Pulled identities are
  canonicalized on ingest, so a catalog can never fork a second asset for a table you already
  monitor.
- **Reference implementation: Marquez** (Apache-2.0). Pull = `GET {MARQUEZ_URL}/api/v1/lineage?
  nodeId=dataset:{namespace}:{name}&depth=N`, seeded from `GET .../namespaces/{ns}/datasets`.
  Fail-soft (5 s timeout, node cap, depth clamp) — and a
  dead catalog is treated as **unavailable**, not as empty lineage: the refresh skips pruning for
  that pass (an outage can never wipe the cached graph), never surfaces an error, and stale edges
  wait for the next clean pull.
- **Deferred behind the same seam** (do not build): **DataHub** (8 GB-RAM footprint — bring your
  own; our emitter already feeds its OL receiver), **OpenMetadata** (SDK is source-available,
  blocked by ADR 0031; REST-only would need its own ADR), **Purview** (Azure-only, parked).
- **Config (dark by default).** Set `LINEAGE_PROVIDER=marquez` + `MARQUEZ_URL=http://marquez:5000`
  in `.env.app`. The daily **`refresh_lineage_pull`** beat task then seeds a pull from each known
  asset, collapses jobs to dataset→dataset edges, and upserts them. Pulled edges carry a **NULL
  `connection_id`** (a catalog pull has no orchestration connection) and dedupe on the
  `(upstream, downstream, source) WHERE connection_id IS NULL` partial unique index; their prune is
  scoped to `(source='marquez', connection_id IS NULL)`, so **dbt-sourced edges are never touched**
  — the two sources coexist as distinct rows for the same table pair, and the blast-radius walk
  spans both.

**Local round-trip (producer → Marquez → pull → graph).** The reference compose stack ships a
Marquez (+ its own Postgres) behind an opt-in profile so a plain `docker compose up` is unaffected.

> **DataQ's own emission is not enough to produce lineage — and that is by design.** A DataQ run
> *reads* the asset it validates, so the emitter sends it as a job **input** and emits no
> outputs. That makes the DQ job a consumer in the catalog; it creates **no dataset→dataset edge**.
> Edges come from whatever actually *transforms* data — dbt's OpenLineage integration, a Spark or
> Airflow OL emitter, or any producer posting a RunEvent with both `inputs` and `outputs`. Point
> Marquez at one of those (or post the events yourself, as below) and the pull has a graph to find.

```bash
# 1. start Marquez (2 extra containers) alongside the app; it serves on host :5002
docker compose --profile lineage up -d marquez-db marquez
curl -sf http://localhost:5002/api/v1/namespaces   # ready check

# 2. get a producer chain INTO Marquez. Any OL producer will do; to verify the seam
#    without one, post RunEvents whose inputs/outputs use the SAME OpenLineage
#    namespace + name as your DataQ assets (that identity match is the whole point —
#    see ADR 0034). One event per transformation, e.g.
#       {namespace}: snowflake://<account>
#       ORDERS_HEADER -> STG_ORDERS -> MART_ORDER_REVENUE -> BI dashboard
curl -X POST http://localhost:5002/api/v1/lineage -H 'Content-Type: application/json' -d '{
  "eventType": "COMPLETE", "eventTime": "2026-07-12T19:05:00.000Z",
  "run": {"runId": "<uuid>"}, "job": {"namespace": "dbt-local", "name": "build_stg_orders"},
  "inputs":  [{"namespace": "snowflake://ACCT", "name": "DB.RETAIL.ORDERS_HEADER"}],
  "outputs": [{"namespace": "snowflake://ACCT", "name": "DB.ANALYTICS_STG.STG_ORDERS"}],
  "producer": "https://example/local-verify"}'

# 3. point the pull at Marquez (dark until you do) and refresh. In .env.app:
#      LINEAGE_PROVIDER=marquez
#      MARQUEZ_URL=http://marquez:5000        # in-network; :5002 is host-side only
#    (add OPENLINEAGE_URL=http://marquez:5000 too if you also want
#     DataQ's own DQ-job events in the catalog — they add no edges, see the note above)
docker compose exec worker python -c \
  "from backend.app.worker.tasks import refresh_lineage_pull; print(refresh_lineage_pull())"

# 4. the pulled edges land in lineage_edges with source='marquez' (dbt edges untouched),
#    and render in the asset's lineage graph.
docker compose exec postgres psql -U dataq -d dataq \
  -c "select source, count(*) from lineage_edges group by source;"
```

**Verified locally 2026-07-12.** Off-by-default confirmed (`get_lineage_provider()` → `None`
with no env); env-configured, the pull walked each known asset as a seed, **cached 3
`source='marquez'` edges** alongside the existing 8 `source='dbt'` ones (neither pruned the other),
and the asset's lineage graph rendered the full chain — including a **BI dashboard node that only
Marquez knew about**, which dbt's manifest never produced. Seeds that Marquez has never heard of
log a fail-soft `marquez_lineage_pull_failed` warning per node and are skipped, exactly as intended.

**Verified locally, not yet against a deployed catalog.** Standing this up in a deployment means
running a Marquez the app can reach and enabling OpenLineage emission on your orchestrated flows;
the app side needs no code change — it is one environment variable.

Marquez's newest release is 0.50.0 (2024-10); its slow cadence is an **accepted low risk** for a
dev-time reference consumer (ADR 0034) — the `/api/v1/lineage` contract has been stable across
releases, and production lineage is a bring-your-own catalog behind the same seam.

### Lineage from the warehouse — the `WarehouseLineageProvider` seam

The catalog pull above reconciles a byte-mismatched identity we **can't construct** (a producer
spells a name in some other case, so we enumerate the catalog and fold). Reading the
**warehouse's own** lineage views sidesteps that entirely: the engine returns identifiers in its
own case — Snowflake `ACCOUNT_USAGE` upper, Unity Catalog `system.access` lower — which is
**byte-identical to DataQ's asset identity**, so no fold, no enumerate step. That is why warehouse
lineage is a **distinct seam** (`lineage.warehouse.WarehouseLineageProvider`, SQL → edge pairs),
not a second `LineageProvider`.

**On by default** (`WAREHOUSE_LINEAGE_ENABLED=false` opts a deployment out): the views need a grant
(Snowflake `IMPORTED PRIVILEGES` on `SNOWFLAKE` — or the finer `SNOWFLAKE.GOVERNANCE_VIEWER`
database role, which covers the ACCESS_HISTORY/OBJECT_DEPENDENCIES tiers without blanket
ACCOUNT_USAGE; UC `SELECT` on `system.access`) the connection's principal may not have. A tier
the role can't read **skips with a "not authorized" reason and the ladder descends** —
tested live: a denied tier never aborts the tiers the role *can* read, and a fully-denied
account reports classified-unavailable, never a confident empty. A **daily beat** (`refresh_warehouse_lineage`) refreshes every
Snowflake / Unity Catalog connection independently — one unreachable warehouse records a classified
error and never aborts the sweep — writing edges tagged `source='snowflake'` / `'unity_catalog'`
with the connection's id (the full-constraint regime, so a warehouse refresh never touches a dbt or
Marquez row).

**Column grain (live-verified on UC):** where the warehouse offers it —
`system.access.column_lineage`, read from the same watermark window — each table edge is refined
with `[upstream_column, downstream_column]` pairs, stored on the edge row (`lineage_edges.columns`)
and **merged union-wise** on incremental refreshes (a log window only re-observes pairs whose
queries ran inside it; forgetting the rest would be a prune the never-prune regime forbids). A
separately-gated `column_lineage` degrades honestly: table edges still land, with a note.
Snowflake's column grain comes from `ACCESS_HISTORY`'s `objects_modified[].columns[].directSources`
on **every** tier — including when `GET_LINEAGE` answers, whose table-domain rows carry no column
names — as a refinement of the table edges, never a source of new ones; it only sees DML writes, so
a view dependency gets no pairs from it. Live-verified on an Enterprise account as a least-privileged
reader role: the refinement runs on the `GET_LINEAGE` tier and records `captured`; an account whose
writes are all COPY / `INSERT … VALUES` (empty `directSources`) and whose downstream layer is views
honestly reads `none_recorded` on every `ACCESS_HISTORY`-only edge. Column lineage *through views*
comes from `GET_LINEAGE` at `COLUMN` domain — see *Column lineage for views and dynamic tables* below.

**Why an edge has no pairs is always stated** (ADR 0034 amendment 2026-09-27). Every
lineage edge on the asset page, `GET /assets/{id}` and MCP `get_asset` carries a
`column_coverage`:

| `column_coverage` | Meaning |
|---|---|
| `recorded` | Column pairs were observed on this edge — the only state that supports a column-level claim. |
| `none_recorded` | The source reads column lineage and its last pull succeeded, but recorded none for this edge (a view, or a write outside the window). Not proof the columns are unrelated. |
| `unavailable` | The source's column-lineage read failed on its last refresh (grant, outage). |
| `unknown` | The source has not refreshed since column coverage was tracked. |
| `not_captured` | This source (dbt manifest, catalog pull) never carries column detail. |

**Tracing one column.** The asset page's *Column lineage* card traces a single column across every
hop — upstream to where it **originates**, downstream to every column **derived from it** — backed by
`GET /api/v1/assets/{asset_id}/column-lineage?column=…&direction=upstream|downstream|both`
and the MCP tool `trace_column_lineage`. The column is matched with its engine's case fold
(Snowflake UPPER, Unity Catalog lower). Any edge on the way without `recorded` pairs is listed as a
**gap** the column may cross; the trace is then marked partial and an origin behind a gap is
*unconfirmed*. Column names are workspace-visible topology (ADR 0037), so every member can trace.
A pair records derivation, not equality — `amount → daily_revenue` is an aggregate.

**Snowflake — a tier ladder, richest first** (from the 2026-07-17 live spike):

| Tier | Grain | Edition | Notes |
|---|---|---|---|
| `GET_LINEAGE` | object-level traversal (table grain; column pairs from `ACCESS_HISTORY`, and for views and dynamic tables from a `COLUMN`-domain pass) | Enterprise+ | Tried first: its absence is a clean, catchable `0A000`, the best preflight signal. It is a real **per-seed traversal** — seeds come from the ADR 0040 enumeration seam (`WAREHOUSE_LINEAGE_MAX_SEEDS`, default 500, loud truncation), each walked upstream **and** downstream at distance 2. Every returned row is a DIRECT source→target edge (`distance` is hops-from-seed, not a claim about the seed); MASKED (`***`) endpoints and non-table domains (STAGE) are dropped. A tier that enumerates no seeds, or observes no rows, **descends** rather than returning a confident empty — this tier prunes. |
| `ACCESS_HISTORY` | column/statement | Enterprise+ | **Present-but-empty on Standard** — so emptiness is corroborated against `QUERY_HISTORY` (edition-gated vs genuinely idle), never read as "no lineage". ~2–3h lag. |
| `OBJECT_DEPENDENCIES` | view-level | all editions | The floor — live-verified on the demo account (RETAIL→STG→ANALYTICS chain). Views/matviews/dynamic-tables; no column detail. |

**Column lineage for views and dynamic tables.** `ACCESS_HISTORY` records DML writes only, so it
never has column pairs for a view or a dynamic table, which is the whole dbt staging and mart
layer. On the `GET_LINEAGE` tier DataQ therefore also asks `GET_LINEAGE` at **`COLUMN` domain**,
once per column of each table edge still without column pairs. That recovers renames and
derivations too (`ORDER_TOTAL` feeding `LIFETIME_VALUE`, for example). It is refinement only: it
never adds a table edge. Cost is one call per column, about a second each, bounded by
`WAREHOUSE_LINEAGE_MAX_COLUMN_SEEDS` (default 300 per refresh; `0` turns the pass off). Overflow
is noted on the graph and logged as `get_lineage_column_seeds_truncated`.

A degraded descent (e.g. down to view-level because the account isn't Enterprise) is **surfaced on
the asset's lineage graph**, not hidden — the graph says "view-level only" rather than presenting a
coarse graph as complete. `OBJECT_DEPENDENCIES` is a current-state view, so its refresh is a
**snapshot diff** (re-read whole, prune stale edges).

**A partial snapshot pull does not prune — and the suspension is bounded and reported.** When a
snapshot refresh only partly observed current state (a tier skipped or half-traversed for a
transient-looking reason), the edges it found are added but no stale edge is removed, so a blip
can never wipe real lineage. Because a *persistent* condition can read as transient, that
suspension is not open-ended:

- **It is reported.** The asset's lineage graph says pruning is suspended, and since when. The
  wording is deliberately about *extra* edges, not missing ones: a graph that stopped pruning can
  only grow, so what you see may include a dependency that was removed from the warehouse. That is
  the opposite of the staleness case beside it, and confusing the two sends you looking for the
  wrong problem.
- **It expires.** Once pruning has been suspended for longer than `LINEAGE_STALE_AFTER_HOURS`
  (default 48), the next successful refresh prunes anyway and logs
  `warehouse_lineage_prune_forced` at WARNING. A stale-but-honest graph beats one that accretes
  forever. The refresh then re-arms the suspension for another window rather than pruning on every
  partial pull afterwards.
- **A source that has never pruned is reported, never forced.** If no prune has ever been recorded
  for a connection, the graph says so ("has never removed stale edges") instead of an age — and the
  expiry deliberately does not apply, because a first-ever partial pull would delete edges gathered
  by earlier partial pulls against an observation never shown to be complete.

Setting `LINEAGE_STALE_AFTER_HOURS` to `0` turns off the staleness signal **and** this expiry, so
pruning then stays suspended until a genuinely clean pull arrives.

**Unity Catalog — `system.access.table_lineage`**, an append-only **log** with an `event_time`. So
its refresh is **incremental**: read forward from a persisted watermark (`connections.lineage_watermark`),
advance it to the new max, and **never prune** — an edge absent from the latest window is a historical
fact, not a removed dependency. A 6h safety window before the watermark absorbs the system table's
ingestion lag so a late-arriving row is never lost to a strict `>`. Only rows with **both** a source
and a target table are edges (most rows are pure read-access with a null target).

**Snowpark scratch is stitched, not dropped.** A pipeline that materializes through
`SNOWPARK_TEMP_*` session scratch (`A → TEMP → B`) used to lose the dependency entirely — both rows
were dropped edge-wise, so `B` rendered with zero upstreams, indistinguishable from genuinely
unlineaged. Both Snowflake tiers that can observe scratch now collapse such chains transitively into
the real `A → B` (bounded depth, column pairs composed over the bridging column only when *both*
hops evidence them), and never emit a scratch identity. Over-depth and dead-end chains are dropped
**and counted** (`ephemeral_rows_seen` / `stitched_edges` / `ephemeral_chains_dropped` in the refresh
log) — the previous drop was silent, which is why establishing whether it was biting took manual
archaeology against prod.

**Verified against real captured payloads, not against a deployed app.** The providers' parse +
identity are pinned byte-for-byte against `asset_identity` using the actual `OBJECT_DEPENDENCIES` /
`table_lineage` payloads captured from the live demo account/workspace (2026-07-17 spike), and — for
the Enterprise-only `GET_LINEAGE` traversal and the Snowpark stitch — against captures taken from
live **prod Enterprise** on 2026-07-28. Where a capture cannot express a case (the surviving Snowpark
rows are TEMP→TEMP only; their physical endpoints aged out of ACCESS_HISTORY's retention), the real
rows are augmented with minimal same-shaped synthetic rows and the test says so. The `0A000` /
silent-empty descents stay fake-driven — a live Enterprise account cannot produce them.

## Wiring a trigger

In the UI, open a suite's **Triggers** and bind it to a `(provider, pipeline/DAG, env)`.
When that pipeline next succeeds, the suite runs automatically and you'll see the run
correlated to the pipeline run on the **Results → Pipelines** view.

## Run a suite after another suite

A suite can be triggered by **another suite's success** instead of a pipeline: on the
downstream suite's **Triggers** panel choose *Another suite (on success)*, pick the upstream
suite, and add. The binding is the same `trigger_bindings` row every orchestrator uses, with
`provider = suite` and the upstream suite's id as the key; its environment is the upstream
suite's connection environment, filled in for you.

It fires when the upstream run finishes `succeeded` with **no check at fail or critical** — a
`warn` passes, and a check that errored or was skipped does not block (the run verified what it
could). A run that failed to execute, was cancelled, or breached fires nothing: the downstream
suite is not run against data the upstream just called bad. The downstream run shows
*Suite — <upstream suite>* as its trigger.

What it is not: an orchestrator. You cannot bind a suite to itself, a binding that would make
two suites trigger each other in a loop is refused when you create it (disabled bindings count,
so re-enabling one cannot close a loop), a chain stops after five hops, and the pipeline gate
cannot wait on a suite chain. Where an orchestrator stage exists, bind both suites to it, or
[gate the stage](#gate-a-pipeline-on-dataq); this is for the suites that have no stage — a
landing-zone file suite, a reconciliation suite that should follow the two suites it compares.
You need `edit` on the downstream suite and `view` on the upstream one.

Over the API, `POST /api/v1/trigger-bindings` with `provider: "suite"` and
`pipeline_or_dag_id: "<upstream suite id>"` (`env` may be omitted); the MCP tool
`create_trigger_binding` takes the same shape.

## Gate a pipeline on DataQ

A trigger binding runs suites *after* a pipeline finishes. A **gate** lets a pipeline wait for
DataQ's verdict *between* its own stages, so bad data never reaches the stages after it.

The pipeline calls `POST /api/v1/orchestration/gate` with its `provider`, pipeline/DAG id,
`env` and this run's id, then repeats the same call until the answer is final:

| `state` | Meaning |
|---|---|
| `running` | the bound suites' runs are queued or running; ask again after `retry_after_seconds` |
| `awaiting_trigger` | status-only mode, and no run exists yet for this pipeline run |
| `passed` | every bound suite finished below `fail_on` (default `fail`) |
| `failed` | some check finished at or above `fail_on` |
| `error` | a run failed or was cancelled, a check couldn't be evaluated, or the run evaluated no check (none was enabled and runnable, or every one skipped) |

- **Trigger-and-wait** (the default): the first call starts one run of every enabled bound
  suite for this pipeline run, and later calls never start another. The pipeline's own
  success event reuses the same runs too. This needs **edit** on every bound suite.
- **Status only** (`"trigger": false`): DataQ starts nothing and reports on the runs that
  already exist for that pipeline run, e.g. a downstream pipeline gating on an upstream run
  its success event triggered. This needs **view**.
- A bound suite the caller can't see refuses the gate rather than being skipped, since
  skipping it could pass a pipeline that suite says to stop.
- **Imported dbt tests are not part of a gate.** An imported suite never runs, so it has no
  verdict to wait for, and it cannot be bound to a trigger. A pipeline with no other bound
  suite gets `404` (no enabled trigger binding). To stop a dbt build on its own failing
  tests, give them `severity: error`, which fails `dbt build` (`warn` does not). Gate on DataQ suites for the
  checks dbt does not run.

Ready-made clients, all fail-closed (`failed` and `error` both stop the pipeline):

- **Any shell step, and dbt between invocations:** `dataq gate` from the
  [Python client](python-client.md), which exits `0` passed, `2` failed,
  `3` error, `4` timeout or unreachable.
- **Airflow:** the `PythonSensor` callable in
  [`integrations/airflow/dataq_gate.py`](https://github.com/TheurgicDuke771/DataQ/tree/main/integrations/airflow).
- **Azure Data Factory:** the Until-loop pipeline in
  [`integrations/adf/`](https://github.com/TheurgicDuke771/DataQ/tree/main/integrations/adf).

Use a personal access token (`dq_live_…`) for the calls.

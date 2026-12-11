# ADR 0057 — Imported external test results (dbt tests) as read-only results on assets

- **Status:** Proposed
- **Date:** 2026-12-12
- **Deciders:** @TheurgicDuke771
- **Related:** ADR [0012](0012-monitor-kind-seam.md) (check kinds),
  [0029](0029-dbt-orchestration-provider.md) (dbt as an orchestration provider),
  [0034](0034-asset-entity-openlineage-identity-lineage-pull.md) (assets and OpenLineage names
  from the dbt manifest), [0036](0036-connection-anchored-check-engines.md) (engines),
  [0038](0038-dq-dimension-classification.md) (dimensions), [0047](0047-automated-coverage-loop.md)
  (system-owned suites of ordinary checks). CONTRIBUTING rules 30–31 (migrations).

## Context

Teams that use dbt already test their models with it: `not_null`, `unique`, `accepted_values`,
`relationships` and package tests. DataQ watches dbt as an orchestration provider (ADR 0029). It
reads `run_results.json` only to mark a pipeline run failed, and the manifest only for lineage.
A failing dbt test never becomes a result, an incident, a dimension score, a trend point or an
alert beside DataQ's own checks. Users see two disconnected quality pictures.

Constraints already in force:

- **dbt is an orchestration provider, never a datasource.** It never appears in the connection
  editor, the check editor or the suite model, and service code never branches on a provider.
- **Results, incidents and alerts are suite-scoped.** A suite is the unit of authorisation (ADR
  0033) and of execution. ADR 0047 showed that a system-owned suite of ordinary checks gets runs,
  results, incidents, alerts, the UI and MCP with nothing new.
- **No failing rows.** DataQ never stores sample rows from a warehouse, and redaction (ADR 0049)
  applies to what it does store.
- **Volume.** A dbt build can run thousands of tests.

## Decision

1. **The import goes through the provider seam.**
   - **The seam.** `OrchestrationProvider` gains one optional capability:
     `read_test_results(config, secret, run)`. It returns a provider-neutral batch of
     externally evaluated test outcomes, or `None` when the provider has none. ADF and Airflow
     return `None`.
   - **The dbt implementation.** It reads the job's `run_results.json` and `manifest.json`, from
     the same artifact location as the poll. It accepts them only when the run results'
     `invocation_id` matches the pipeline run being imported; a stale `latest/` artifact is
     skipped and logged, never attributed to the wrong run.
   - **Service code.** It handles the batch with no provider name in it.
   - **When it runs.** In the worker, after a pipeline run is recorded as finished, by either
     path (the signed callback or the poll). Never on the API request.

2. **Off by default, per orchestration connection.** A dbt connection gains `import_test_results`
   (default `false`), which only a workspace admin can set. Turning it off stops future imports;
   what was imported stays, with its history.

3. **Each test maps to an asset through the manifest.**
   - **The asset.** A test's anchor is the model, seed, snapshot or source it is attached to
     (`attached_node`, or the single `depends_on` node). That node's OpenLineage name is
     resolved exactly as the lineage pull does, so it is the same asset DataQ already knows.
   - **Unmapped tests.** A test whose node does not resolve to a known asset with a datasource
     connection is **not imported**. Examples are a multi-model test with no attachment, or an
     asset DataQ has never inventoried. Each run reports how many tests were unmapped, and why,
     on the import's status; such a test is never placed on a guessed asset.

4. **Imported tests live in system-owned suites (the ADR 0047 shape).**
   - **One imported suite per asset.** `suites.origin = 'imported'`, on the asset's datasource
     connection, with `asset_id` set. It is created on first import and named after the asset.
   - **One check per dbt test.** `checks.origin = 'imported'`, `kind = 'imported'` and
     `engine = 'external'`. `checks.external_ref` (`{provider, unique_id, test_type, column}`)
     identifies it: a partial unique index on the suite and `unique_id` makes the upsert
     idempotent.
   - **Removed tests.** A test missing from a later manifest is disabled, not deleted, so its
     history stays (as for any disabled check).
   - **Ownership, visibility and alerting.** Like ADR 0047's system-owned suites, an imported
     suite is created with no owner (`created_by` empty). Workspace admins see it, and anyone
     they grant it to. An admin can transfer it, grant it or change its alerting like any
     suite's.

5. **Imported checks are read-only and never executed.**
   - **No run path.** The run path refuses kind `imported`. Run now, schedules, dry-run, the
     check editor and suggestions are not offered for imported suites, and the API and MCP
     refuse those mutations with a named error.
   - **What the user may change.** Only DataQ-side fields: dimension override, tags, alert
     snooze, enabled.

6. **One import run per suite per dbt invocation.**
   - **Idempotent.** The run's `triggered_by` is `<provider>:<job>:<invocation_id>`. The
     existing unique index on `(suite_id, triggered_by)` makes a repeated callback or poll a
     no-op.
   - **Timing.** The run's times are the tests' own (from `timing`).
   - **No triggers.** An import run fires no trigger bindings and no suite-on-suite triggers:
     the dbt run itself already triggered whatever is bound to it.

7. **What a result holds.**
   - **Status.** From dbt's own: `pass`, `warn` and `fail` as they are, so dbt's `severity` is
     respected. `error` is an operational failure of the check (the test could not run). `skipped`
     records no result.
   - **`metric_value`.** dbt's `failures`: the count of failing rows, never the rows.
   - **What is never stored.** dbt's free-text `message` (it can quote compiled SQL and values),
     the compiled SQL and any `store_failures` table content. An errored test records a fixed
     reason code that points at the dbt logs.
   - **Timing.** `duration_ms` comes from the test's own execution time.

8. **Dimensions.**
   - **A closed mapping.**

     | Test | Dimension |
     |---|---|
     | `not_null` | completeness |
     | `unique` | uniqueness |
     | `accepted_values` | validity |
     | `relationships` | integrity |

   - **Package tests.** Mappings for the common `dbt_utils` and `dbt_expectations` tests live in
     a table in code, not in prose.
   - **Unmapped tests.** Anything else stays `NULL` (unclassified, a coverage gap, ADR 0038)
     until a user overrides it.

9. **Incidents, alerts and trends need nothing new.** A failing imported check opens and dedups
   incidents on `(asset, check)` like any check, alerts through the suite's alerting, and feeds
   trends and dimension scores from `metric_value`. The incident evidence states that the result
   was evaluated by dbt and shows no rows.

10. **Bounds and hostile input.**
    - **Size limits.** The artifact parsers keep the existing size limits (`load_json_artifact`).
    - **Per-invocation cap.** At most 20,000 tests per invocation. Any excess is reported, never
      silently dropped.
    - **Batched writes.** Checks and results are written in batches inside one transaction per
      suite.
    - **Tests.** The adversarial battery covers the new parser, with fixtures from real dbt
      artifacts.

11. **Migrations are additive and two-step:**
    - `imported` joins `SUITE_ORIGINS`, `CHECK_ORIGINS` and `CHECK_KINDS`, and `external` joins
      `CHECK_ENGINES`;
    - `checks.external_ref` (JSONB, nullable) and its partial unique index are added;
    - the setting lives on the orchestration connection's config.

## Consequences

- **One quality picture.** dbt tests and DataQ checks share results, incidents, dimensions,
  trends, alerts, the UI and MCP, through the ADR 0047 machinery.
- **dbt stays an orchestration provider.** The only new provider-facing surface is one optional
  seam method; the datasource model and the editors are untouched.
- **The import is only as current as dbt's artifacts.** A job whose artifacts are not published
  where the connection points imports nothing. The connection's status names that.
- **Unmapped tests are a visible gap.** A workspace whose dbt models are not yet inventoried as
  assets imports little until they are. The count says so.
- **Cost.** About one result row per test per build, and roughly one suite per tested asset. A
  large project adds many rows; retention applies to them as to any result.

## Alternatives considered

- **Model dbt as a datasource, or dbt tests as a check engine DataQ runs.** Rejected. It breaks
  the orchestration/datasource split that CLAUDE.md §4 and §11 require. DataQ would also be
  re-running tests dbt already ran.
- **One suite per dbt job instead of per asset.** Rejected. Incidents, ownership and the asset
  page are per asset. A job spans many assets, so a job suite would mix their authorisation and
  alerting.
- **Attach imported checks to the user's own suite on the asset.** Rejected. It would put
  read-only, never-run checks into suites users edit and run, and every editor and run path
  would have to special-case them.
- **Store dbt's message and compiled SQL for context.** Rejected. Both can quote data, and the
  dbt logs already hold them for anyone with access to dbt.
- **Import on the API request that receives the callback.** Rejected. Reading two artifacts and
  writing thousands of rows belongs in the worker, and the callback must stay fast.

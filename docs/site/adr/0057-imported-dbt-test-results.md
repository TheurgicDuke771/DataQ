# ADR 0057 — Imported external test results (dbt tests) as read-only results on assets

- **Status:** Accepted
- **Date:** 2026-12-12
- **Deciders:** @TheurgicDuke771
- **Amends:** ADR [0029](0029-dbt-orchestration-provider.md) (the dbt provider gains a test-results
  read) and [0034](0034-asset-entity-openlineage-identity-lineage-pull.md) (the manifest parser
  reads test nodes, for this import only). A provider's list of responsibilities gains "import
  externally evaluated test results, where the provider has them".
- **Related:** ADR [0012](0012-monitor-kind-seam.md) (check kinds),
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

1. **The import goes through the provider seam, as an optional capability.**
   - **The capability.** A provider may implement `read_test_results(config, secret, run)`,
     returning a provider-neutral batch of externally evaluated test outcomes. It is found with
     `getattr`, as `read_manifest` is today, and is **not** added to the `OrchestrationProvider`
     protocol, so ADF and Airflow are untouched. Service code handles the batch with no provider
     name in it.
   - **The dbt implementation.** It reads the job's `run_results.json` and `manifest.json` from
     the location the poll uses. It accepts them only when **both** `invocation_id`s (the run
     results' and the manifest's `metadata`) equal the pipeline run's. dbt rewrites the manifest
     on any invocation, so a mismatch is skipped and logged, never attributed to the wrong run.
   - **When it runs.** In the worker, after a pipeline run is recorded as finished, by either
     path (the signed callback or the poll). Never on the API request.
   - **Late artifacts.** If the artifacts are missing or stale at that moment, the pipeline run
     is marked `test_results_pending`. The next poll cycle retries it until the artifacts match,
     or until 24 hours have passed, after which the miss is final and shown on the connection.

2. **Off by default, per orchestration connection.** A dbt connection gains `import_test_results`
   (default `false`), which only a workspace admin can set. Turning it off stops future imports;
   what was imported stays, with its history.

3. **Each test maps to an asset through the manifest.**
   - **Parser extension.** The manifest parser reads test nodes for this import only (ADR 0034's
     minimal field subset is amended for them): the test's `attached_node`, or else its single
     `depends_on.nodes` entry. That node's OpenLineage name is built with the lineage pull's own
     canonical naming and namespace resolution (the connection's pinned namespace, else the
     anchor inferred from existing assets).
   - **What qualifies.** The resolved asset must have a `connection_id` that is a datasource
     connection (not an orchestration one), and the coverage loop's target derivation must give
     a suite target for it.
   - **Unmapped tests.** Anything else is **not imported**, with a reason code: no attachment,
     an ephemeral model (it has no physical asset), no namespace anchor, an asset on no
     datasource connection, or no derivable target. Each run reports the counts per reason on the
     import's status. A test is never placed on a guessed asset.

4. **Imported tests live in system-owned suites (the ADR 0047 shape).**
   - **One imported suite per asset.** `suites.origin = 'imported'`, on the asset's datasource
     connection, with `asset_id` set and the derived target. A partial unique index on `asset_id`
     where `origin = 'imported'` keeps it to one, as `origin = 'auto'` is kept today.
   - **One check per dbt test.** `checks.origin = 'imported'`, `kind = 'imported'`,
     `engine = 'external'`, and `expectation_type` set to the dbt test type (for example
     `not_null`). `checks.external_ref` (`{provider, unique_id, test_type, column}`) identifies
     it, and a partial unique index on `(suite_id, external_ref->>'unique_id')` makes the upsert
     idempotent.
   - **Why both a kind and an engine.** ADR 0036 keeps them independent: `engine` says who
     evaluates and `kind` says how DataQ runs the monitor. An imported check is evaluated outside
     DataQ (`external`), and DataQ never runs it (`imported`). The pair always goes together and
     is validated as a pair.
   - **Removed tests.** A test missing from a later manifest is disabled, not deleted, so its
     history stays.
   - **Ownership, visibility and alerting.** Like ADR 0047's system-owned suites, an imported
     suite is created with no owner (`created_by` empty). Workspace admins see it, and so does
     anyone they grant it to. An admin can transfer it, grant it or change its alerting like any
     suite's.

5. **Imported suites are never executed.**
   - **The run guard.** Today an unknown engine or kind would reach the run path and write
     `error` results, so the guard is explicit. Every run-creating path (run now, the schedule
     dispatcher, suite-on-suite triggers, trigger bindings, gate requests and the MCP run tool)
     goes through one check that refuses a suite with `origin = 'imported'`. The run path also
     skips `kind = 'imported'` checks defensively.
   - **Authoring.** The check and suite services refuse a user-made `imported` origin, kind or
     engine, and schedules, dry-run, the check editor and suggestions are not offered for these
     suites. `external` is not a connection capability (ADR 0036 §5), so it can never be chosen
     as an engine.
   - **What the user may change.** Only the dimension override, tags, alert snooze and enabled.
   - **Other kind consumers.** Imported checks are left out of contract export, out of the
     suggestion and monitor sets, and out of the usage-telemetry kind vocabulary, and they are
     listed as imported in the editor and MCP.

6. **One import run per suite per dbt invocation, marked as an import.**
   - **Idempotent, and kept apart from triggered runs.** The run's `triggered_by` is
     `import:<provider>:<job>:<invocation_id>`. The partial unique index on
     `(suite_id, triggered_by)` is widened to admit `import:%`, so a repeated callback or poll is
     a no-op. Its own prefix keeps the import out of every "runs triggered by this pipeline run"
     reader (the marker queries and trigger labels), which match `<provider>:` only.
   - **No triggers.** An import run fires no trigger bindings and no suite-on-suite triggers:
     the dbt run itself already triggered whatever is bound to it.
   - **Run fields.** The run records `succeeded` (the import itself worked; the tests' outcomes
     are in the results) and its times come from the tests' `timing`. The worst severity and the
     hourly result rollup are recorded as for any run.

7. **What a result holds.**
   - **Status.** From dbt's own: `pass`, `warn` and `fail` as they are, so dbt's `severity` is
     respected. The check's own thresholds do not apply, and an imported result never reaches
     `critical`, which dbt has no notion of.
   - **`error` and `skipped`.** They map to DataQ's operational statuses `error` and `skip`.
     Both are unverified, carry no health weight and are left out of severity denominators.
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

9. **Incidents, alerts and trends reuse the existing post-run hooks.**
   - **Its own writer.** The importer does not go through the run path. Its writer stores the
     already-final results and then calls the same post-run hooks a finished run does: incident
     sync, alert publishing and the rollup. A failing imported check therefore opens and dedups
     incidents on `(asset, check)`, alerts through the suite's alerting, and feeds trends and
     dimension scores like any check.
   - **Machine writes.** The writes are machine writes and stay out of the audit log, as ADR
     0047's do.
   - **Evidence.** The incident evidence states that the result was evaluated by dbt and shows
     no rows.

10. **Bounds and hostile input.**
    - **Artifact size.** The artifacts are read whole, and the existing size limit is checked on
      the bytes read, before parsing. The manifest is the largest artifact. The limit, not the
      test count, is the memory bound.
    - **Test count.** At most 20,000 tests per invocation, across all its suites. Any excess is
      reported, never silently dropped.
    - **Batched writes.** Checks and results are written in batches inside one transaction per
      suite.
    - **Tests.** The adversarial battery covers the extended parser, with fixtures from real dbt
      artifacts.

11. **Migrations are additive and two-step:**
    - **Vocabularies.** `imported` joins `SUITE_ORIGINS`, `CHECK_ORIGINS` and `CHECK_KINDS`, and
      `external` joins `CHECK_ENGINES`.
    - **Constraints.** The CHECK constraints that pin those vocabularies are widened. That covers
      the suite origin and the check origin, kind and engine, including the kind constraint on
      `monitor_baselines`.
    - **New column and indexes.** `checks.external_ref` (JSONB, nullable) is added, with its
      partial unique index and the one-imported-suite-per-asset index.
    - **Runs.** The `runs` `triggered_by` index predicate is widened to admit `import:%`.
    - **Connection settings.** `import_test_results` and the pending marker live on the
      orchestration connection and the pipeline run.
    - **Docs.** The same PR updates the list of provider responsibilities in the project guide,
      as this ADR amends it.
    - *As shipped (schema):*
      - The imported values stay out of `SUITE_ORIGINS`, `CHECK_ORIGINS`, `CHECK_KINDS` and
        `CHECK_ENGINES`. Authoring, the run path and telemetry accept those, so the values are
        separate constants (`IMPORTED_ORIGIN`, `IMPORTED_KIND`, `EXTERNAL_ENGINE`). Only the
        database constraints admit them, and only the importer writes them.
      - The pending marker is `pipeline_runs.test_results_pending_since` (a timestamp, with a
        partial index for the retry sweep), so the 24-hour give-up needs no other column.
        `pipeline_runs.test_results_import` (JSONB) records what the import did.
      - `import_test_results` is a key in the dbt connection's validated config, not a column,
        so it changes only through an admin's connection edit. It lands with the worker wiring.
      - The project guide's list of provider responsibilities is updated in the PR that adds
        `read_test_results`, since that is the first code to carry the responsibility.
    - *As shipped (importer):*
      - `external_ref` also records the orchestration `connection_id` and the `job` that
        imported the test.
        - A test is disabled as removed only by a later run of the same job on the same
          connection, whose manifest lists every test that project defines.
        - A test that lands in another suite because its model moved is disabled in the old one.
        - A run that selected only some tests disables nothing, and neither does a batch that
          names no tests.
        - Only checks still enabled are disabled and marked `removed`, and only those are enabled
          again when the test returns. A check a person disabled stays disabled.
      - Unplaced tests are reported under more reasons:
        - `unknown_node` and `unnamed_node`, apart from `no_attachment`, when the node is not
          among the batch's datasets or has no name;
        - `no_asset`, apart from `no_datasource_connection`.
      - Each suite commits on its own and runs its post-run hooks straight away, with a rollback
        between hooks. A suite that fails is counted in the report's `failed` and does not stop
        the others.
      - A test sent twice is imported once and counted under `duplicates`.
      - A replayed invocation changes nothing, not even the checks.
      - A person's dimension override and switch survive every later import. A disabled check's
        result is not recorded, since the run path skips a disabled check, and is counted under
        `not_recorded_disabled`. A suite whose checks are all disabled gets no run.
      - The provider supplies each test's dimension, so the dbt table lives with the dbt provider
        and the importer names no provider.
      - dbt's free-text `message` never leaves the provider: the batch has no field for it.
    - *As shipped (worker wiring):*
      - A finished run is marked `queued` (pending) before its task is sent, so the retry sweep
        recovers a task that the broker, a dead worker or a failed first attempt lost.
      - Missing or stale artefacts, a failed read, an import error and a partial import are all
        retried within the 24-hour window, because a replay skips the suites that already
        committed. After the window they end as `unavailable` (`timed_out`), `failed` or
        `partial`.
      - Malformed artefacts, and a connection config that no longer validates, are final at once.
        Stale artefacts written after the run finished come from a newer build: they are
        re-read for an hour, since an overlapping older build may still upload its own, then
        recorded as `unavailable` (`superseded`).
      - Once recorded, a final outcome is never re-attempted or overwritten. Turning the import off
        turns a pending run into `unavailable` (`turned_off`). A run that keeps raising is given up
        once its window has passed.
      - `import_test_results` is a strict boolean, because the stored config is read by key.
    - *As shipped (reporting):* the outcome is shown on the pipeline run, not on the connection.
      REST and MCP carry `test_results_import` and the runs the import wrote, scoped to the
      suites the caller can see and kept apart from the suites the pipeline run triggered.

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

# Partial and expression indexes, and the database driver

DataQ's backend talks to PostgreSQL through **psycopg2**, which puts each bind parameter into the
statement text on the client before it is sent. The planner therefore sees constants. Several
indexes depend on that: a partial index is used only when the planner can *prove* the query's
`WHERE` implies the index's predicate, and an expression index only when the expression matches
the query's text.

A driver that binds on the server (psycopg3) sends `$1` instead, and the planner may then choose
a generic plan in which every parameter is unknown. Against such a plan some partial indexes
become unprovable. The query still returns the right rows by another route, which is why nothing
turns red. This page records, index by index, which queries that would affect, so swapping the
driver is a decision and not an accident.

**Nothing is affected under either driver.** Where an index compares a column with a constant
(a status, a kind, a JSON key, a separator), the app writes that constant into the SQL as a
literal (`sql_constant` in `backend/app/db/literals.py`), not as a bind parameter. The driver is
still pinned (`psycopg2-binary` in `pyproject.toml`), and one shared test guard
(`tests/support/driver_guard.py`) fails every test that depends on client-side binding the
moment the driver changes, with a message that points here.

## What defeats a partial index, and what does not

Checked with `EXPLAIN (GENERIC_PLAN)` (PostgreSQL 16 and later), which plans a statement as a
server-binding driver would send it:

| Query shape | Generic plan |
|---|---|
| `status = $1` against a predicate `status IN ('pending', 'running')` or `status = 'succeeded'` | **Misses the index:** a parameter cannot be proved equal to a constant |
| `status IN ('pending', 'running')`, `status = 'succeeded'` written as literals in the SQL | Reaches it |
| `col IS NULL` / `col IS NOT NULL` against a predicate on the same | Reaches it |
| `triggered_by = ANY($1)` against `triggered_by IS NOT NULL` | Reaches it (`=` is strict, so a match implies not null) |
| `jsonb_typeof(x -> 'k') = 'array'` and similar, with the JSON path written in the SQL | Reaches it |
| `lower(email) = lower($1)`, or `= ANY($1)` against an expression whose constants are written as literals | Reaches it (the expression matches; only the compared value is a parameter) |

The first row is the one that matters. A test per row of this table runs the generic plan and
holds the verdict (`tests/db/test_index_binding_audit.py`), so the table cannot drift from what
the planner does. A second test in the same file plans **the statements the app builds**, each
compiled by the server-binding driver's own SQLAlchemy dialect, and requires every one to reach
its index. A hand-written copy of a query proves only that the copy matches.

## The indexes

A unique partial index is a **constraint**, not an access path: `INSERT … ON CONFLICT` names its
predicate in the statement text, which is a constant under any driver, so these are unaffected.

| Index | Table | What it is for | Under server-side binding | If the driver changes |
|---|---|---|---|---|
| `ix_llm_invocations_status_open` | `llm_invocations` | The reaper's scan of invocations still `pending` or `running` | Reached: the reaper writes each status as a literal | None |
| `ix_llm_invocations_rca_incident` | `llm_invocations` | The latest RCA narrative for an incident (`kind`, `status` and `request ->> 'incident_id'`) | Reached: the kind, the status and the JSON key are literals | None |
| `ix_runs_results_unrolled` | `runs` | Succeeded runs not yet counted in the result summary: the summary's sweep and its reads of runs not yet counted | Reached: every reader writes `'succeeded'` as a literal | None |
| `ix_runs_triggered_by` | `runs` | The lookup of runs by orchestration marker | Reached | None |
| `ix_notifications_user_unread` | `notifications` | A user's unread notifications, newest first | Reached | None |
| `ix_incidents_assignee` | `incidents` | Incidents assigned to a user, most recent first | Reached: `assignee_user_id = $1` implies `IS NOT NULL` | None |
| `ix_results_unpurged_created` | `results` | The retention sweep of failing-row samples | Reached: the type name is a literal | None |
| `ix_results_unpurged_observed` | `results` | The retention sweep of list-shaped observed values | Reached: the JSON key and the type name are literals | None |
| `ix_results_unpurged_unparsed` | `results` | The retention sweep of unparsed monitor values | Reached: the key is a literal | None |
| `ix_pipeline_runs_test_results_pending` | `pipeline_runs` | The retry sweep over finished runs whose test results have not arrived | Reached: a comparison with `test_results_pending_since` implies `IS NOT NULL` | None |
| `ix_pipeline_runs_marker` | `pipeline_runs` | The marker a pipeline run triggers suite runs by | Reached: the separators are literals | None |
| `uq_users_email_lower` | `users` | One account per address, and the sign-in lookup by `lower(email)` | Reached | None |
| `uq_workspace_members_email_lower` | `workspace_members` | One membership per address | Constraint | None |
| `uq_asset_column_classifications_cell` | `asset_column_classifications` | One classification per asset, column and source | Constraint | None |
| `uq_seasonal_periods_name_lower` | `seasonal_periods` | One calendar entry per name | Constraint | None |
| `uq_connections_orchestrator_single_type_env` | `connections` | One ADF or Airflow connection per type and environment | Constraint | None |
| `uq_connections_dbt_env_project` | `connections` | One dbt connection per environment and `project_name` | Constraint | None |
| `uq_incidents_active_asset_check` | `incidents` | One live incident per asset and check | Constraint | None |
| `uq_lineage_edges_up_down_source_nullconn` | `lineage_edges` | One edge per endpoints and source when the connection is null | Constraint | None |
| `uq_notifications_user_run` | `notifications` | One notification per user and run | Constraint | None |
| `uq_checks_imported_external_ref` | `checks` | One imported check per suite and external test | Constraint | None |
| `uq_runs_suite_triggered_by` | `runs` | One suite run per orchestration event or test-results import | Constraint | None |
| `uq_suites_auto_per_asset` | `suites` | One automatic suite per asset | Constraint | None |
| `uq_suites_imported_per_asset` | `suites` | One imported suite per asset | Constraint | None |

## Adding an index like these

A new partial or expression index needs a row above. The completeness test fails until it has
one. For an index an app query should reach, add the statement's builder to the list of app
statements in `tests/db/test_index_binding_audit.py`. Where a predicate compares a column with
a constant, write the constant with `sql_constant`, and the index works under either driver.

Write a JSON access in the query the way the index writes it. On PostgreSQL 14 and later
SQLAlchemy renders `column["key"]` as a subscript (`column['key']`), which is a different
expression from `column -> 'key'`: an index on one is never used by a query written with the
other. Use `column.op("->", return_type=JSONB)(sql_constant("key"))` to match a `->` index, and
`.astext` for `->>`.

## Swapping the driver

Run the audit tests: the shared guard fails first and names this page. Change the driver in
`pyproject.toml` and the shared guard together. The app-statement test then says
whether any query misses its index under the new driver.

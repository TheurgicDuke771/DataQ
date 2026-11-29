---
name: live-verify
description: Verify a change against a REAL datasource or deployment rather than fixtures — the opt-in live lanes under backend/tests/integration/, the e2e_smoke / e2e-live / MCP smokes against a running stack, and how to judge and record the reading. Use when a change touches a driver boundary (a value read from a DB connector, pyiceberg, pandas/pyarrow or a cloud SDK), before ticking a docs/site/reference/feature-matrix.md cell, or when the user says "verify this live". Snowflake, Unity Catalog, Athena, Redshift and the cloud deployments need a cloud test instance (#2224); without one, say the change is unverified live.
disable-model-invocation: true
---

# live-verify

## Why

Some claims cannot be settled by a unit test, because what decides them is on the other side
of a driver. CLAUDE.md §13: **for a value that crosses a driver boundary, only a live run is
evidence.** Unity Catalog freshness never worked once while three suites were green, because
the Databricks connector returns a TIMESTAMP's `MAX` as a `str` (#953). Parquet freshness was
broken on every Parquet file because Arrow-backed dtypes fail `is_datetime64_any_dtype`
(#520). Both passed CI and failed in the first minute of a live run.

## What can run where

| Lane | Runs against | Enable with |
|---|---|---|
| PostgreSQL | a local container | `TEST_DATABASE_URL` |
| MySQL / MariaDB | local containers (CI runs this battery) | `MYSQL_TEST_URLS` |
| Trino | a local Trino, plus a TLS variant | `TRINO_TEST_URL`, `TRINO_TEST_PG_ADMIN_URL`, `TRINO_TLS_TEST_*` |
| Google Cloud Storage | `fake-gcs-server` | `GCS_EMULATOR_URL` |
| BigQuery | `goccy/bigquery-emulator` | `BIGQUERY_EMULATOR_URL` |
| Object-lock tamper anchor | MinIO with object lock | `OBJECT_LOCK_TEST_*` |
| SQL Server | a real server (no licence-free stand-in yet, #2312) | `DATAQ_MSSQL_LIVE_*` |
| Athena, Redshift | the AWS services | `ATHENA_TEST_*`, `REDSHIFT_TEST_*` |
| Snowflake, Unity Catalog, ADLS, S3, the cloud deployments | a cloud test instance (#2224) | — |

Each lane lives in `backend/tests/integration/` and skips unless its variables are set. An
emulator proves our code against the emulator's model of the service, which is weaker than
the service: say which one a reading came from.

## Procedure

### 1. Decide the evidence first

Write down the reading you expect and what would falsify it. *"UC freshness on
`retail.orders` returns a float age in hours, and the lower- and upper-case column names
return identical values"* — not *"check UC works"*.

### 2. Run the lane, or exercise a running stack

- **A lane:** set its variables and run only its module, e.g.
  `MYSQL_TEST_URLS=… pytest backend/tests/integration/test_mysql_datasource.py`. Read the
  summary's **skip count**: a lane that skipped proved nothing.
- **A running deployment or the prebuilt-image stack:**
  - API: `DATAQ_API=https://<frontend-host> DATAQ_BEARER=<token> python -m backend.scripts.e2e_smoke`
  - browser: `E2E_LIVE_BASE_URL=https://<frontend-host> pnpm e2e` in `frontend/` (the
    `e2e-live/` lane, never in CI)
  - MCP: the four canonical queries against `https://<frontend-host>/mcp/` (trailing slash)
  - local stack: `scripts/local-smoke.sh`

  These prove the app layer, not the datasource. The evidence is the **result row** of the
  check you are verifying: `metric_value`, `observed_value`, the run status.

### 3. Judge the reading

- **Is there a value at all?** A check with no reading that stays green is the #953 failure.
- **Is it plausible?** A number you cannot explain is not a pass.
- **Do the case variants agree?** Run the identifier lower- and upper-case; identical values
  prove the dialect quoting (#937).
- **Did it pass for the right reason?** A dead credential also fails quietly, and a datasource
  connection with a dead credential shows nothing until a run fails (#954). Read the worker
  log before concluding.

### 4. Record it

- **The PR body**: the lane or stack, the date, the actual numbers (`"UC freshness 239.06h,
  lower/UPPER identical"`, not `"UC verified"`), and whether it was the real service or an
  emulator.
- **`docs/site/reference/feature-matrix.md`**: tick a cell only for what you observed.
- **A GitHub issue** for anything the run found (working-agreement #3).
- **`docs/ops-log.md`** for any change you made to a live deployment's state or credentials.
- If the run found a defect no test could, say so and name the boundary.

## Rules

- **Never print or write a secret.** A secret goes from command substitution straight into the
  consuming command: no echo, masked or not, and no scratch file.
- **Ask before using a billable or shared environment** the user has not clearly asked you to
  use; a cloud run is outward-facing.
- **Never tick a cell you did not observe.**

## See also

- `/agents driver-boundary-guard` — finds the boundaries before the live run does
- `deploy/README.md` — pre- and post-deploy smoke checklists
- `docs/site/operate/deployment.md#verify` — the post-deploy verification list

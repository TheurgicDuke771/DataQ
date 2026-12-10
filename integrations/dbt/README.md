# DataQ ↔ dbt callback

Report dbt build runs to DataQ so it can record them in `pipeline_runs` and trigger
a DQ suite when a build succeeds (DataQ ADR 0004 / 0029). dbt is an **orchestration
provider** in DataQ — a workflow whose runs DataQ observes and reacts to — not a
datasource.

dbt Core has no callback context (unlike Airflow's `on_*_callback`), so this is a
tiny **post-build wrapper** you run right after `dbt build`, pointed at the run's
`run_results.json`.

## Setup

1. **Register a dbt connection in DataQ** (Connections → dbt) with:
   - `project_name` — a logical name for this dbt project (the callback's
     `DATAQ_DBT_PROJECT` must match it exactly). Several dbt projects can share an
     environment, one connection each, so the name must be unique within its environment.
   - `artifacts_uri` — where the build publishes artifacts, for the poll fallback:
     `adls://<account>/<container>/<prefix>`, `s3://<bucket>/<prefix>`, or
     `file:///<path>`.
   - `jobs` — the job names this project publishes (each polled at
     `<artifacts_uri>/<job>/latest/run_results.json`). When another dbt project shares the
     environment, list every job this project reports: a job may be listed on one project
     per environment, and DataQ ignores a callback for a job its project does not list.
   - for `s3://`, `region` and `access_key_id` (plus `endpoint_url` for an
     S3-compatible store such as MinIO); for `adls://`, optionally
     `auth_type: service_principal` with `tenant_id`/`client_id`, and `account_url`
     for Fabric OneLake.
   - the artifacts-store read credential as the connection secret (ADLS SAS or
     service-principal secret / S3 secret key; none for `file://`).
2. **Store the HMAC signing key** in DataQ's secret store as `dbt-webhook-secret`
   (the same value you set as `DATAQ_WEBHOOK_SECRET` below).
3. **Copy `dataq_dbt_callback.py`** next to your dbt build wrapper and invoke it
   after `dbt build`:

   ```bash
   dbt build
   python dataq_dbt_callback.py target/run_results.json   # never fails the build
   ```

4. **(Optional) bind a suite** to the job (Suites → Triggers): provider `dbt`,
   pipeline/job = your `DATAQ_DBT_JOB`, env, → suite. A successful build then
   queues that suite's run.

## Environment variables

| Var | Required | Meaning |
|---|---|---|
| `DATAQ_WEBHOOK_URL` | yes | `https://<dataq>/api/v1/orchestration/events/dbt` |
| `DATAQ_WEBHOOK_SECRET` | yes | HMAC signing key = DataQ's `dbt-webhook-secret` |
| `DATAQ_DBT_JOB` | yes | Job name — the trigger unit (`pipeline_or_dag_id`) |
| `DATAQ_DBT_PROJECT` | no | Project name; must match the connection's `project_name`. Falls back to the project parsed from `run_results.json` node ids. |

## Push vs poll

The callback is the **near-real-time** channel (a run shows up in DataQ within
seconds). If a build can't run the callback, DataQ's **10-min poll** reads the same
`run_results.json` from `artifacts_uri` as a fallback — so publishing artifacts to a
stable `<job>/latest/run_results.json` (plus timestamped copies) is enough on its
own. Both channels are idempotent on the dbt `invocation_id`, so a run is never
double-counted or double-triggered.

## Design notes

- **Stdlib-only** — no extra pip installs in your dbt image.
- **Fail-safe** — every error is swallowed and logged; a callback failure can never
  break your build.
- The HMAC is computed over the exact POSTed bytes, matching DataQ's constant-time
  check on the raw request body (identical scheme to `integrations/airflow/`).

## Gate the next step on DataQ's verdict

dbt has no hook that can block downstream work mid-run, so gate between invocations with the
`dataq` CLI (installed from the DataQ GitHub Release, see the Python client docs):

```bash
dbt build --select staging
RUN_ID=$(jq -r .metadata.invocation_id target/run_results.json)
dataq gate --provider dbt --pipeline <job> --env prod --run-id "$RUN_ID" || exit 1
dbt build --select marts
```

`dataq gate` starts the suites bound to the job for this run id, waits, and exits `0` on
`passed`, `2` on `failed`, `3` on `error` and `4` if it timed out or couldn't reach DataQ
(DataQ ADR 0046). It reads `DATAQ_URL` and `DATAQ_PAT` from the environment.

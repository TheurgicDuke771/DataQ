# Observability

## Logs and traces

- **Logs** are structured JSON (structlog), with a `request_id` carried from the API through
  Celery to Great Expectations. Personal data and secrets are redacted at the logger, so
  failed-row samples never reach a log.
- **Traces** (OpenTelemetry): every API request and Celery task is a span, linked request →
  task, with a `dataq.request_id` attribute that joins spans to log lines. Health probes and the
  secret-bearing webhook URLs are excluded.
- **Export** is vendor-neutral OTLP from one place (`core/otel.py`):
  - Azure: Application Insights (`APPLICATIONINSIGHTS_CONNECTION_STRING`);
  - AWS: the ADOT sidecar → X-Ray traces and CloudWatch logs with matching trace ids;
  - anywhere else: `OTEL_EXPORTER_OTLP_ENDPOINT`. In the contributor stack,
    `docker compose --profile telemetry up` starts Jaeger on `:16686`. With neither set, telemetry is off, which is supported.

## In the product

- **Dashboard** — workspace health, pass rate, run counts and trends.
- **Results** — every run, per-check outcome with observed and expected values and redacted
  failing rows; the **Pipelines** tab correlates orchestration runs.
- **Run progress** — check-by-check status of a run in flight.
- **Admin → Overview**, *Workspace health* — the scheduler's heartbeat, broker queue depths,
  per-connection poll staleness and the audit chain.

## Signals worth alerting on

| Log event or condition | Meaning |
|---|---|
| `stuck_runs_reaped` (warning) | the stuck-run reaper failed runs: a worker died, or a run was still queued past the threshold. `lost_queued_run_ids` are runs the broker lost (no worker picked them up and the broker was empty), usually after a Redis restart; see [Troubleshooting](troubleshooting.md#runs-and-checks) |
| `run_suite_not_queued` (warning) | a worker received the task of a run that was already failed or finished, and left it alone |
| `result_rollup_drift_repaired` (warning) | the dashboard's pre-counted result histogram had drifted from the results and was repaired |
| `auth_oidc_no_signup_allowlist` (warning, at start) | OIDC is on with no email or domain allowlist |
| `query_limit_not_applied` | a Snowflake or Unity Catalog warehouse refused the per-query time limit |

**`result_rollup_drift_repaired`.** Every write keeps the dashboard's histogram table equal to
the results it summarises. Daily at 02:23 UTC the worker recounts the last 48 hours and repairs
any hour that differs, logging `buckets` (how many suite, hour and status counts were wrong),
`results_off` (by how many results) and up to 20 examples. The figures are correct afterwards,
but a repair means something changed results without updating the table; a manual edit or a
restore of the database is the usual cause.

The daily recount covers 48 hours. After a restore or a manual edit, recount older hours with
`python -m backend.scripts.recount_result_rollup`: it reports the drift and changes nothing;
add `--hours N` to limit the span and `--apply` to repair. The repair takes the same locks as
the writers, so it is safe beside a running worker.

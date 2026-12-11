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

## Health probes

- `GET /healthz` is liveness: the process answers. It touches nothing else, so a database or
  broker problem never gets a container restarted.
- `GET /readyz` is readiness: it reads the database under a 2 s timeout and returns 503
  `database unavailable` when it cannot. A load balancer or a Kubernetes `readinessProbe` takes
  the instance out of rotation on that.
- `/readyz` also reports `broker`: `reachable`, `unreachable`, or `unknown` until the first
  check after start-up. It never changes the status code. Most of DataQ works without the
  broker; only starting a run needs it, and a run that cannot be dispatched fails with that
  reason. A shared broker's blip would otherwise take every instance out of rotation at once.
  Each API instance sends the broker a `PING` with 2 s timeouts every 10 seconds on its own,
  whether or not anything calls `/readyz`, and the probe only reads the last answer. An answer
  older than 30 seconds (a check stuck resolving the broker's name) reads `unknown`.

## Platform metrics

DataQ can export a small, fixed set of metrics about its own health, for a monitoring system
to alert on. They are off by default.

**Turn them on** with `PLATFORM_METRICS_ENABLED=true` on the API and the worker (Helm:
`config.platformMetrics.enabled`). They leave through the same exporters as traces and logs:
Application Insights (`APPLICATIONINSIGHTS_CONNECTION_STRING`) and/or OTLP
(`OTEL_EXPORTER_OTLP_ENDPOINT`). With neither set, the API refuses to start.
`PLATFORM_METRICS_INTERVAL_S` (default 60) sets how often they are exported.

DataQ serves no `/metrics` endpoint. To use Prometheus:

- **Through an OpenTelemetry Collector (recommended).** Point `OTEL_EXPORTER_OTLP_ENDPOINT` at
  the Collector. Its pipelines send metrics to Prometheus (a `prometheus` exporter to scrape,
  or remote write) and traces and logs wherever they already go.
- **Straight to Prometheus.** Start Prometheus with `--web.enable-otlp-receiver` and set
  `OTEL_EXPORTER_OTLP_ENDPOINT=http://<prometheus>:9090/api/v1/otlp`. DataQ derives the
  traces and logs paths from the same base, and Prometheus does not accept those. Use this only
  when nothing else needs DataQ's traces and logs.

On the AWS reference stack, the collector sidecar has pipelines for traces and logs only, so it
drops metrics.

### What is exported

| Metric (Prometheus name) | Type | Labels | Meaning |
|---|---|---|---|
| `dataq_runs_active` | gauge | `status`: `queued`, `running` | Runs in each state. Queued includes runs held back by admission limits |
| `dataq_runs_queued_oldest_age_seconds` | gauge | none | Age of the oldest queued run nothing holds back (no worker has it, no limit is holding it). `0` when there is none |
| `dataq_broker_queue_depth` | gauge | `queue`: `celery`, `llm` | Messages waiting in each task queue |
| `dataq_broker_reachable` | gauge | none | `1` when the API's broker probe gets an answer, `0` when it does not |
| `dataq_beat_heartbeat_age_seconds` | gauge | none | Time since beat's once-a-minute heartbeat task last ran. Beat publishes it and a worker runs it, so it also grows when the workers or the broker are down |
| `dataq_runs_platform_failures_total` | counter | `reason`: `dispatch_failed`, `stuck`, `lost_queued`, `never_picked_up`, `worker_lost` | Runs the platform failed, not a check: the broker refused the task; the stuck-run reaper failed it (`stuck` for a running run or one held back, `lost_queued` when the broker had lost its task, `never_picked_up` when no worker took it in time); or the worker process running it was killed |
| `dataq_alerts_delivery_failures_total` | counter | `channel_type`: `teams`, `slack`, `email`, `webhook` | Run-alert destinations whose delivery failed. Connection-health and workspace alerts are not counted |

The names are a stable contract. Labels come only from the fixed sets above: no metric carries
a suite, connection, run or user, a name, an address or error text. In OpenTelemetry the same
metrics are named with dots (`dataq.runs.active`, `dataq.runs.queued.oldest_age`,
`dataq.runs.platform_failures`, and so on), under the meter `dataq.platform`.

How to read them:

- **Unknown is a gap, not a zero.** When the API cannot read a gauge's source (the database
  or the broker is down, beat has never run, the broker probe has not answered yet), that
  gauge has no value until it can. A healthy idle deployment reports `0` runs in both states,
  so the series never disappears while things work.
- **The gauges come from the API.** Each API instance refreshes them on the export interval
  from a few indexed reads, never on a request, and every instance reports the same values:
  aggregate with `max`.
- **The counters come from whichever process failed the run or recorded the delivery**: the
  API and the worker, each worker process separately. Each process is its own series
  (`service.instance.id`, Prometheus's `instance`), and its counters restart from zero when it
  does: use `increase()` or `rate()`, summed. A worker process killed outright loses what it
  counted since its last export; the runs it was running are still counted, as `worker_lost`
  or `stuck`, by the process that fails them.

### Sample alert rules

```yaml
groups:
  - name: dataq
    rules:
      - alert: DataQRunsWaiting
        expr: max(dataq_runs_queued_oldest_age_seconds) > 900
        for: 5m
        annotations:
          summary: A run has waited over 15 minutes with no worker taking it
      - alert: DataQBeatStale
        expr: max(dataq_beat_heartbeat_age_seconds) > 600
        for: 5m
        annotations:
          summary: Nothing has been scheduled for 10 minutes (beat, the workers or the broker)
      - alert: DataQPlatformFailedRuns
        expr: sum by (reason) (increase(dataq_runs_platform_failures_total[15m])) > 0
        annotations:
          summary: The platform failed runs ({{ $labels.reason }})
      - alert: DataQAlertDeliveryFailing
        expr: sum by (channel_type) (increase(dataq_alerts_delivery_failures_total[15m])) > 0
        annotations:
          summary: Run alerts are not reaching {{ $labels.channel_type }}
      - alert: DataQBrokerUnreachable
        expr: min(dataq_broker_reachable) == 0
        for: 5m
        annotations:
          summary: An API instance cannot reach the task broker; runs started now fail
      - alert: DataQMetricsMissing
        expr: absent(dataq_runs_active)
        for: 10m
        annotations:
          summary: DataQ's platform metrics stopped arriving
```

## Signals worth alerting on

| Log event or condition | Meaning |
|---|---|
| `stuck_runs_reaped` (warning) | the stuck-run reaper failed runs: a worker died, or a run was still queued past the threshold. `lost_queued_run_ids` are runs the broker lost (no worker picked them up and the broker was empty), usually after a Redis restart; see [Troubleshooting](troubleshooting.md#runs-and-checks) |
| `run_suite_not_queued` (warning) | a worker received the task of a run that was already failed or finished, and left it alone |
| `result_rollup_drift_repaired` (warning) | the dashboard's pre-counted result histogram had drifted from the results and was repaired |
| `auth_oidc_no_signup_allowlist` (warning, at start) | OIDC is on with no email or domain allowlist |
| `broker_unreachable` (warning) | this API instance cannot reach the broker (Redis): runs started now fail to dispatch. `category` (`connectivity`, `permission`, `config` or `unknown`) and `error_type` say why; `broker_reachable_again` follows on recovery |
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

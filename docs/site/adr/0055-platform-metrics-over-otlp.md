# ADR 0055 — Platform metrics over OTLP, with no scrape endpoint

- **Status:** Proposed
- **Date:** 2026-12-12
- **Deciders:** @TheurgicDuke771
- **Related:** ADR [0010](0010-provider-agnostic-infrastructure-seams.md) (vendor-neutral seams),
  [0028](0028-cloud-neutral-image-runtime-config-generic-oidc.md) §5 (the frontend is the only
  public ingress), [0050](0050-usage-telemetry.md) (the existing metrics signal, product usage).
  CONTRIBUTING rule 40 (licences), rule 45 (open standards).

## Context

Operators alert on metrics, and DataQ exposes no platform metric. Its telemetry is structured
logs and OpenTelemetry traces through `core/otel.py`, plus ADR 0050's opt-in usage counter,
which counts product events, not platform health. The failures an operator needs to see early
are all platform state:

- runs piling up in `queued` (workers stopped or busy, or a lost broker queue);
- the stuck-run reaper and the worker-lost handler failing runs;
- runs failing at dispatch because the broker is unreachable;
- beat stalled, so nothing is scheduled or swept;
- alert deliveries failing.

Today each is visible only in logs or in the admin health page, which needs an admin session
and is not shaped for a monitoring system.

Two ways to export metrics fit:

1. **OTLP push** through the exporter seam DataQ already has: the same
   `OTEL_EXPORTER_OTLP_ENDPOINT` and `APPLICATIONINSIGHTS_CONNECTION_STRING` destinations that
   traces, logs and ADR 0050 use.
2. **A Prometheus scrape endpoint** (`/metrics`) on the API.

The API is internal and the frontend proxies `/api`, `/mcp` and `/healthz` to it (ADR 0028
§5). A `/metrics` route on the API would either be reachable through that proxy, publishing
platform state, or need its own listener, port, Helm Service and network rules in each
reference stack. Prometheus itself ingests OTLP: its OTLP receiver
(`--web.enable-otlp-receiver`, path `/api/v1/otlp/v1/metrics`, since 2.47) accepts pushed
metrics, and an OpenTelemetry Collector can expose any OTLP stream for scraping.

## Decision

1. **OTLP only; no scrape endpoint.** Platform metrics leave DataQ through
   `otel.build_metric_exporters`, to the OTLP endpoint and/or Application Insights. DataQ adds
   no route, port or listener. An operator on Prometheus points `OTEL_EXPORTER_OTLP_ENDPOINT`
   at Prometheus's OTLP receiver or at a Collector. The volume is small (about a dozen series
   per process), which is the use the Prometheus receiver documents.

2. **Off by default, one operator setting.** `PLATFORM_METRICS_ENABLED` (default `false`) and
   `PLATFORM_METRICS_INTERVAL_S` (default 60, the export interval). Enabled without an OTLP
   endpoint or an Application Insights connection string, settings refuse to boot. There is no
   admin opt-in: unlike ADR 0050, these metrics describe the deployment, not how anyone uses
   the product, so the operator alone decides.

3. **A `MeterProvider` of their own**, separate from ADR 0050's, so turning usage telemetry
   on or off never touches them. **Cumulative temporality** (OTel's default, and what
   Prometheus's receiver expects). The resource carries `service.name` (`dataq-api` or
   `dataq-worker`) **and `service.instance.id`**, a random id per process: replicas and
   worker child processes would otherwise write the same series.

4. **The metric set is a stable contract**, documented on the observability page. Names follow
   OTel conventions; the Prometheus names below are what the receiver's default translation
   produces.

    | OTel name | Type | Unit | Attributes | Emitted by |
    |---|---|---|---|---|
    | `dataq.runs.active` | gauge | `{run}` | `status`: `queued` · `running` | API |
    | `dataq.runs.queued.oldest_age` | gauge | `s` | none; `0` when nothing is queued | API |
    | `dataq.broker.queue.depth` | gauge | `{message}` | `queue`: the Celery queue names | API |
    | `dataq.broker.reachable` | gauge | none | none; `1` or `0` | API |
    | `dataq.beat.heartbeat.age` | gauge | `s` | none | API |
    | `dataq.runs.platform_failures` | counter | `{run}` | `reason`: `dispatch_failed` · `stuck` · `lost_queued` · `never_picked_up` · `worker_lost` | API, worker |
    | `dataq.alerts.delivery_failures` | counter | `{delivery}` | `channel_type`: `teams` · `slack` · `email` · `webhook` | worker |

    In Prometheus these become `dataq_runs_active`, `dataq_runs_queued_oldest_age_seconds`,
    `dataq_broker_queue_depth`, `dataq_broker_reachable`, `dataq_beat_heartbeat_age_seconds`,
    `dataq_runs_platform_failures_total` and `dataq_alerts_delivery_failures_total`.

5. **Attributes come from closed sets only.** No suite, connection, run or user id, name,
   email, URL or exception text is ever an attribute. A value outside its set is dropped, not
   recorded as `other`, so cardinality is fixed by the code.

6. **Unknown is absent, never zero.** A gauge whose source cannot be read in a cycle
   (database or broker unreachable, beat never seen, broker state unknown) records **no
   point** for that cycle. A monitoring rule then sees a gap ("absent") rather than a healthy
   `0`. `dataq.runs.queued.oldest_age` is `0` only when the database answered and no run is
   queued.

7. **No query on the request path.** The gauges come from a snapshot the API refreshes on a
   timer (the export interval), off the event loop, with bounded indexed queries:
   non-terminal runs by status and the oldest queued run (`ix_runs_status`), the beat
   heartbeat row, and `LLEN` per queue with the existing two-second broker timeout. Each
   observable callback reads only that snapshot. The snapshot holds a timestamp; one older than
   three intervals counts as unknown (point 6). Every API replica reports the same gauges; a
   rule aggregates them with `max`.

8. **Counters count where the event commits.** The platform-failure counter increments after
   the commit that fails the run, in whichever process does it (the API's run-now path; the
   worker's reaper, worker-lost handler and scheduled dispatch). The delivery-failure counter
   increments where a failed delivery outcome is recorded. A rolled-back write counts nothing.

9. **Collection never breaks work.** Building the provider, refreshing the snapshot,
   observing and incrementing each catch every exception, log a warning (rate-limited per
   process), and carry on. A broken metrics pipeline leaves requests, runs and tasks as they
   would be with metrics off.

10. **Sample alert rules ship as documentation**, in Prometheus rule syntax, for: the oldest
    queued run older than 15 minutes, a beat heartbeat older than 10 minutes, any platform
    failure in 15 minutes, any delivery failure in 15 minutes, the broker unreachable for
    5 minutes, and the absence of `dataq_runs_active` (metrics stopped arriving).

## Consequences

- No new public or internal surface, no new port, and no change to any reference stack's
  network rules. Helm and the OpenTofu stacks gain only the two settings.
- No new dependency: `opentelemetry-sdk` and both metric exporters are already pinned for ADR
  0050. The licence check is unchanged.
- An operator on plain Prometheus enables its OTLP receiver or runs a Collector; one with
  Application Insights, X-Ray/CloudWatch or another OTLP backend changes nothing.
- Counters reset when a process restarts, as Prometheus counters do; `rate()` and
  `increase()` handle resets.
- Gauges are duplicated per API replica. Rules aggregate with `max` (stated with the samples).
- A worker child process runs its own provider and exporter thread, as it already does for
  traces. Children are long-lived; series from a recycled child go stale and Prometheus drops
  them.

## Alternatives considered

- **A `/metrics` scrape endpoint on the API.** Rejected: it is either public through the
  frontend proxy or needs a second listener, port and network rule in every stack, for
  something OTLP already carries. Rule 45 favours OTLP, which Prometheus ingests natively.
- **`prometheus-client` as a dependency.** Rejected with the endpoint; the OTel SDK already
  pinned covers both destinations.
- **Gauges and counters derived from the database by one process.** Counting failed runs by
  `failure_reason` and `finished_at` needs a new index on `runs` (a partial one, which the
  driver makes delicate) and turns a counter into a windowed gauge, which rules handle less
  naturally than `increase()`.
- **Emitting gauges from beat**, the one singleton. Rejected: beat schedules and sweeps and
  never executes work; a database and broker poller there would make its outage also blind
  the metrics. The API already holds the broker probe (`/readyz`) state.
- **Reusing ADR 0050's provider and gates.** Rejected: usage telemetry needs an admin opt-in
  and is about product use; platform health is the operator's and must not depend on a
  workspace setting.

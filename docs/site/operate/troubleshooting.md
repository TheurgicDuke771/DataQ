# Troubleshooting

Symptom first. For where logs and traces land, see [Observability](observability.md); for
what each component's failure costs and how to recover, see
[Disaster recovery](disaster-recovery.md).

## Connections

**Test fails on a connection.** Check the credential and that account, host and warehouse
names are exact. The datasource must be reachable from where DataQ runs (network, firewall),
not just from your laptop. If the secret expired, use **Re-authenticate**. A missing
warehouse or role usually shows as a configuration or permission error.

**Saving a connection returns `422 credential_redirect`, or the form asks for the credential
again.** You changed a field that decides where the credential is sent: a host, port, URL,
URI, region, auth type, tenant or client id, CA bundle or driver. Re-enter the credential in
the same save; `detail.required` on the error names exactly what to send. See
[Moving a connection to a new host](../guides/datasources-checks.md#moving-a-connection-to-a-new-host).

**Creating or editing a connection returns `403`.** Connection management is admin-only. Ask
an admin, or have them promote you under **Admin → Members**. A role change applies on your
next request, API keys included.

**A connection shows "credential expires in N days" or "credential expired".** Some
credentials carry their own expiry (an Azure SAS, for example), which DataQ reads daily.
Re-authenticate and the badge clears. Most types carry no readable lifetime — S3 access keys,
Snowflake key pairs, Databricks PATs — so no badge is not a clean bill of health: track those
expiries where you issue them. DataQ's own PATs show their expiry on **Profile → Personal
access tokens**.

## Runs and checks

**A run is `failed`, not just failing checks.** It could not execute. The run shows a
redaction-safe reason: *config* (the connection or target is misconfigured, for example a
table that does not exist), *connectivity* (network, DNS, TLS, timeout) or *permission*
(credential rejected or a grant missing).

**A run stays `queued`.** The broker (Redis) was unreachable or no worker picked the task up.
Its `queued_reason` says which kind of waiting it is: `awaiting_worker_memory` (the worker is
making room for its dataset), `starting` (a worker has it and is connecting or reading the
data) or none (waiting for a worker). A run no worker picked up is failed after
`STUCK_QUEUED_RUN_THRESHOLD_MINUTES` (default 30) once the broker holds no message at all,
with a reason saying the queue no longer holds it: Redis lost it, usually in a restart. Every
other run left non-terminal is failed after `STUCK_RUN_THRESHOLD_MINUTES` (default 60). Re-run
once the worker and broker are healthy.

**A check is `error` or `skip`.** Operational statuses, kept apart from data failures: `error`
means the check could not be evaluated (a missing column, a cast failure, a SQL error), so fix
the check or the schema; `skip` means a precondition was not met (a batch file has not landed
yet), and the run still succeeds.

**"A query ran longer than the datasource query limit".** Every SQL query carries
`DATASOURCE_QUERY_TIMEOUT_S` (default 1800 s) through the engine's own setting, and this one
was cancelled. Narrow the check or target, or raise the setting, keeping it under
`STUCK_RUN_THRESHOLD_MINUTES`. A lower limit the database already gives DataQ's user is kept
and may be the one that fired (Redshift is the exception: DataQ's limit replaces it). On
Snowflake and Unity Catalog, a warehouse that refuses the setting logs
`query_limit_not_applied` and runs without it.

**A run reads *Nothing evaluated*.** Every check was disabled or skipped. It does not count as
a pass: the pipeline gate answers `error`, and the run does not count toward *Assets watched*.

**A run says some results were removed.** Checks were deleted after the run, which deletes
their results. The recorded outcome still counts them; the API returns `results_removed`.

**`checks_total` is 0.** The run failed before any check executed, so its outcome is empty —
distinct from the suite's check count on the progress view.

**Dry-run returns `502`.** The datasource could not be reached or the query failed. The error
carries a safe reason; the raw adapter error is never echoed (it can contain credential
fragments), so check the server logs.

**A check type is missing from the editor.** Freshness and volume run on every datasource; on a
flat file without a timestamp column, freshness measures the file's arrival time. Custom SQL
and anomaly monitors need a SQL datasource: Snowflake, Unity Catalog or one of the generic SQL
engines, not flat files or Iceberg. The [feature matrix](../reference/feature-matrix.md) has
the full grid. The DMF engine is
Snowflake-only and DQX is Unity Catalog-only.

**The worker crash-loops with `A rediss:// URL must have parameter ssl_cert_reqs`.** An older
build on a TLS Redis. Upgrade, or append `?ssl_cert_reqs=required` to `REDIS_URL`.

## Schedules

**A scheduled run did not fire.** Check the schedule is enabled, the cron expression and its
**timezone**, and whether the platform was down over the tick: a missed tick is not
backfilled; the next one runs. See [Scheduling](../guides/scheduling.md).

## Orchestration

**A pipeline succeeded but no suite ran.** Check for an **enabled** trigger binding matching
`(provider, pipeline/DAG/job, env)` exactly (ids are case-sensitive), and that the webhook is
configured or the 10-minute poll can reach the provider. Failure events alert but never
trigger a run.

**Events do not arrive.** A webhook secret or HMAC mismatch. Copy the URL and secret from
**Admin → Integrations** rather than assembling them; the poll is the fallback meanwhile.

**An ADF alert arrived but started no poll.** An alert older than
`ORCHESTRATION_ALERT_MAX_AGE_MINUTES` (default 60), dated in the future or without a fired time
is acknowledged and ignored, so a replayed alert cannot start work. The regular poll still
records the run.

**An asset shows no lineage.** It may truly have no upstreams, or DataQ cannot read your dbt
artifacts. Check the connection badge and the lineage panel warning, and test the dbt
connection: its secret is the artifact store's read credential, which can expire while your
builds keep succeeding. Fixing it does not backfill — the poll looks back 15 minutes — so
re-run the dbt build. See [When lineage is empty](../guides/orchestration.md#when-lineage-is-empty-check-the-poll-before-you-check-the-graph).

## Alerts

**No alert for a failing run.** Check, in order: the suite's alert threshold (the default is
warn and worse; `fail-only` suppresses warnings); dedup (you are alerted on the first breach
and on escalation, not every run — the **Results** page is the ground truth); a snooze on the
check; and the channel's webhook or secret. More in
[Notifications](../guides/notifications.md#troubleshooting).

**No alert arrived.** The run alerted but nobody got the message. Look at the channel's
**Last delivery** under **Settings → Notification channels**, or the **Alert delivery
failed** rows in **Admin → Overview**: a failed delivery names its reason (the receiver
rejected the message, timed out or could not be reached; the secret is missing or the secret
store is down; the host is not allowed; SMTP refused or is not configured). Fix the cause and
the next run of the same failure is sent again to that destination only. **Never attempted**
means no alert has been due there yet. More in
[Notifications](../guides/notifications.md#delivery-status-did-the-alert-get-through).

## Sign-in, API and MCP

- **`401` on the API or `/mcp/`** — no valid token. For scripts, mint a new
  [PAT](../guides/api-keys.md).
- **SSO does not complete** — the app registration's redirect URIs must match the deployed
  frontend URL.
- **`307` on `/mcp`** — add the trailing slash: `/mcp/`.
- **`421 Misdirected Request` on `/mcp/`** — the deployment does not allow-list the proxied
  host. A deployment setting; a client cannot fix it.

## Known limitations

- **Engines:** Great Expectations by default; a Snowflake connection also offers DMF (system
  metrics, your custom DMFs, freshness) and a Unity Catalog connection offers DQX (row rules,
  run as a serverless job in your workspace, optionally on newly appended rows only). Runs
  are scheduled or triggered, not continuous.
- **Tenancy:** single tenant, with per-suite sharing and a workspace role (admin, member,
  viewer). `WORKSPACE_ADMIN_EMAILS` is a bootstrap seed and lockout break-glass.
- **Browsing a datasource** lists one level at a time, up to 200 names; past that, type the
  target. JSON flat files (JSON Lines or an array of flat objects) are read; nested JSON is
  refused.
- **Sign-in** is OIDC SSO or email OTP, plus PATs for headless clients. There is no
  username/password login and no separate service-account principal.
- **Failed-row samples** are stored with the result, redacted, purged after the retention
  window, and never logged.

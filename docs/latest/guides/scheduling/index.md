# Scheduling suite runs

Three ways to run a suite: **manually** (Run now), on a **cron schedule** (this page),
or **triggered by a pipeline** (see [Orchestration](orchestration.md)). Prefer a
trigger binding when an orchestrator loads the data — the checks run right after the
load, not at a guessed time; schedule when there's no orchestrator (e.g. flat-file
drops on ADLS/S3).

## Add a schedule

Open a suite → **Schedules** panel → enter a cron expression + timezone → **Add**.
A suite can hold several schedules (e.g. hourly on weekdays + a daily deep pass).

- **Cron** is standard 5-field (`minute hour day-of-month month day-of-week`):
  - `0 9 * * 1-5` — 09:00 on weekdays
  - `*/30 * * * *` — every 30 minutes
  - `0 6 1 * *` — 06:00 on the 1st of each month
  Invalid expressions are rejected on save. For "every", write `*` or `*/N`: a step that
  starts at a field's maximum means that one value, so `59/15 * * * *` fires at minute 59
  only and `0 9 * * 6/1` on Saturdays only.
- **Timezone** is a full IANA zone (`Europe/London`, `Asia/Kolkata`, …), so `0 9 * * *`
  means 9 AM *local to that zone* — **DST-aware** (the schedule shifts with the zone's
  clock changes, not with UTC).

## Semantics worth knowing

- **Minute granularity.** A dispatcher ticks every 60 s and fires schedules whose
  precomputed next-run time has passed — sub-minute cadences aren't supported.
- **No backfill.** If the platform was down across N ticks, those runs are **not**
  replayed on startup: a schedule that missed any number of occurrences fires once,
  then resumes at its next occurrence. (Missed *orchestration events* are
  different — those have gap recovery.)
- **One scheduled run of a suite at a time.** If the suite still has a run queued or
  running when a schedule comes due, from any trigger, that tick is skipped: no second run
  is queued and the schedule moves on to its next occurrence. Two schedules of one suite due in the
  same minute fire one run. A run you start by hand, and runs triggered by a pipeline or
  another suite, are never held back. A run lost with the broker stays `queued`, and holds
  the suite's schedules, until the stuck-run reaper fails it.
- **A skipped tick says why.** A note under the panel's **Last run**, the API
  (`last_skipped_at`, `last_skip_reason`) and the MCP schedule tools show the latest tick that
  came due and started nothing:

  | Reason | Meaning |
  |---|---|
  | `run_in_flight` | The suite already had a run queued or running. |
  | `invalid_target` | The suite's run target does not resolve. Every tick is skipped until you fix it. |
  | `imported_suite` | The suite holds imported test results, which DataQ never runs. |

  A skip leaves **Last run** unchanged. Only the latest skip is kept, and a later run does not
  clear it, so compare the two times. The dispatcher's log has every skip
  (`schedule_skipped_overlap`, with the run in flight, `schedule_skipped_invalid_target` and
  `schedule_skipped_imported_suite`). Occurrences missed while a schedule was paused or the
  platform was down are not skips and are not recorded.
- **Very large due sets spill over.** Schedules are fired in batches of up to 500;
  once a tick has run 45 s it claims no further batch and logs
  `schedules_dispatch_budget_exhausted` with the number of schedules still due; the
  next tick fires them. Nothing is dropped or fired twice — the late ones are a minute
  late. See the [performance baseline](../architecture/perf-baseline.md) for how many
  schedules fit in a tick at a given database latency.
- **A down broker ends the tick.** After three publishes in a row fail, the rest of
  that batch's runs are marked failed without another attempt, the tick stops, and
  `schedules_dispatch_stopped_broker_down` is logged; schedules not yet claimed stay
  due for the next tick.
- **Pause / resume** with the status switch — the schedule and its cadence are kept,
  delivery stops.
- **A schedule that can no longer fire is turned off, and you are told.** If a stored
  cron expression stops giving a next run time (an expression a newer cron library reads
  differently, or one written straight to the database), the dispatcher turns the schedule
  off instead of retrying it every tick, and posts an in-app notification to everyone who
  can see the suite, naming the expression. Fix it on the suite's schedules and turn the
  schedule back on.
- **Stuck-run safety net.** A run orphaned in `queued`/`running` (dead worker, broker
  hiccup) is failed by a reaper after a threshold, so a schedule can't wedge the suite.

## Where results land

Scheduled runs appear on **Results** and the **Dashboard** like any other run, with
**Schedule** in the **Triggered by** column. Alerting applies per the suite's
[notification config](notifications.md).

## Cancel a run

**Cancel** on a queued or running run (or `POST /api/v1/runs/{id}/cancel`, or the MCP
`cancel_run` tool) marks it `cancelled` and keeps none of its results. A queued run never
starts. A running run is told to stop within about two seconds. The worker cancels the query
it has in flight on PostgreSQL, Redshift, MySQL/MariaDB, Trino, Athena and Databricks, sends
SQL Server the cancel signal (an engine that ignores it, such as Babelfish, runs the query on),
and sends no further query. On Snowflake and BigQuery the query already running continues
until it finishes or reaches the datasource query limit. A Databricks DQX job is cancelled at
its next status check, within about ten seconds. A file or Iceberg run finishes its batch of
expectation checks, which are validated together, before it stops. The run shows `cancelled`
at once, so the database can still be working for a while after it does.
A run that finishes before the cancel reaches it stays finished.

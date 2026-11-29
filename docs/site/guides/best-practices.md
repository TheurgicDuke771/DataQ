# Best practices

How to set up a workspace so its alerts mean something, in the order you set it up. Each
step says what to do and the way that pays off later. None of it is enforced; DataQ works
without it.

## 1. Connect a datasource

**Do:** Connections → **Add connection** → pick the type → fill in the form → **Test**.

- Use a **least-privilege, read-only** credential scoped to what the checks read. On
  Snowflake prefer key-pair auth and a dedicated role and warehouse.
- Make **one connection per environment** (`snowflake-dev`, `snowflake-prod`), so a suite's
  environment is unambiguous and promoting a suite is a re-point, not a rewrite.
- ADF, Airflow and dbt connect here too, but they are orchestration providers: you trigger
  from them, you never write checks against them (step 5).

## 2. Organise suites around one target

**Do:** Suites → **New suite** → choose a connection and a **target** (a table, or a file or
batch pattern) → add checks.

- **One suite = one target = one environment.** Name it for what it watches:
  `orders — snowflake prod`, not `all my checks`.
- Promote between environments with suite **export / import** (author on dev, import
  against the prod connection). The file is YAML you can keep in a repository; see
  [Suite document](../reference/suite-document.md).
- **Tag by domain and criticality, not by state.** Decide the two or three questions tags
  answer before anyone types one: the owning domain or team (`finance`, `team:core-data`), the
  criticality (`tier-1`), perhaps the consumer (`exec-dashboard`). Use `key:value` for
  anything with more than a handful of values. Never tag what the app already tracks
  (environment, health, whether it is scheduled): the tag goes stale and the lists already
  filter on the real thing. Names are normalised to lower case; `GET /tags` lists the
  vocabulary with usage counts when it is time to prune.

## 3. Start with freshness and volume

Most incidents are "the load did not run" or "half the rows are missing", not a bad value in
row 40,312. On every table that matters, add a **freshness** monitor on the load or update
timestamp and a **volume** monitor (an expected row-count range) before any value-level
check. They are cheap, they catch what pages people, and their history becomes the trend and
anomaly baseline.

Then add value checks, and set them against reality: run the **column profiler** and a
**dry-run** to see today's numbers first.

**Custom SQL is the escape hatch, not the default.** Use it when a rule spans columns or
needs a join (`SELECT * FROM {batch} WHERE returns > orders`). It is single-statement and
read-only (enforced). Prefer a catalog expectation when one exists: it gets per-column
samples, profiler support and cheaper evaluation.

## 4. Aim for dimension coverage, not check count

"47 checks" says nothing; **"no Timeliness checks on this table"** says what to do next. Each
check carries a DQ dimension, filled in from its type (a not-null check is Completeness, a
freshness monitor Timeliness). Override it when the check means something else: the same
range check is *Validity* when it bounds a percentage and *Accuracy* when it asserts a
reconciled total. Custom SQL has no derivable dimension; set one or leave it unclassified.

The asset page scores each dimension and lists those with **no checks at all**. Treat that
list as the backlog; the gaps cluster in Timeliness and Uniqueness. Read the scorecard the way
it is built:

- an asset with no checks shows **not covered**, never a green 100;
- a dimension whose checks all skipped or errored shows **no signal**, not 0 %;
- unclassified checks are counted separately, not filed under a dimension they may not
  belong to.

## 5. Make severity tiers mean something

Thresholds band the observed **unexpected %** (higher is worse):

- **warn** — early signal, tolerable drift; nobody is paged;
- **fail** — an actionable breach; the standard alert;
- **critical** — page-worthy; the alert escalates.

Set **warn** just above today's baseline from the profiler or a dry-run, so the check is green
on day one and loud only when reality changes. Setting `fail` at the first non-zero
unexpected % is the classic mistake. Leave thresholds blank for a plain pass/fail check.

## 6. Protect the samples

Failing-row samples are the one place results can carry personal data. On every suite over a
table that may hold it, open the **column policy** and accept **Auto-detect** (or set the
identifier and PII columns yourself). Non-sensitive breaches stay debuggable; PII columns are
masked. Samples are purged by the retention sweep; metric trends survive.

If you **point a suite at a new target**, re-run Auto-detect: DataQ does not overwrite a policy
you set, and logs `suite_policy_possibly_stale` instead.

## 7. Trigger where an orchestrator exists; schedule the rest

**Trigger:** add the orchestrator's webhook (the URL is on **Admin → Integrations**) or the
callback snippet from [`integrations/`](https://github.com/TheurgicDuke771/DataQ/tree/main/integrations),
then on the suite, **Triggers** → bind `(provider, pipeline/DAG/job, env)`.
**Schedule:** suite → **Schedules** → a five-field cron and a timezone.

A schedule guesses when data is ready; a trigger knows. Checks run right after the pipeline
succeeds, and results correlate to the pipeline run. Schedule only what has no orchestrator
(file drops), at a cadence matched to arrival, not "every 5 minutes to be safe": dedup spares
you repeat alerts, but the warehouse still pays for every run.

## 8. Keep alerts quiet until they matter

**Do:** an admin defines channels once (Teams, Slack, email, webhook) under
**Admin → Settings → Notification channels**; then on the suite, **Alerting** → link channels
and choose the threshold. Linked channels add to any workspace default; they do not replace it.

- Keep the default **warn and worse**; for a noisy exploratory suite, drop to **fail-only**
  rather than turning alerts off.
- **Snooze** a known-broken check during an incident instead of deleting it: its history and
  the re-fire on expiry are the point.
- **Disable** a check you want to stop running for now (a table being rebuilt, a rule under
  review). Deleting erases its results, versions and baseline; disabling keeps all three.
- Trust **dedup**: you hear about a breakage once, and again on escalation. A red suite that
  is quiet is dedup working; the **Results** page is the ground truth.

## 9. Give an AI assistant a scoped key

Mint a **personal access token** (Profile → API keys) and add DataQ's `/mcp` server to your
client with it ([MCP setup](mcp-setup.md)). The assistant acts **as that user** and sees
exactly what they can, so give it a member's key, not an admin's, unless it needs
workspace-wide reach; set an expiry and rotate it like any credential.

## 10. Keep access narrow

People sign in with SSO in production (email OTP is the local default). The first admin
comes from the `WORKSPACE_ADMIN_EMAILS` bootstrap list; after that, roles are managed under
**Admin → Members**, and suites are shared from the suite.

| | What it gates |
|---|---|
| **Workspace role** — `admin`, `member`, `viewer` | Whole resource classes. Connection changes are admin-only; viewers are read-only everywhere. |
| **Suite grant** — `view`, `edit` | One suite. A viewer is capped at `view` whatever the grant. |

- **Share with `view` by default**; give `edit` to the owning team.
- **Keep admins few.** An admin reads every suite's results, failing-row samples included,
  can manage or delete any suite, and manages the connections they run on. In a regulated
  deployment, have the access audit trail in place before granting it widely.
- **Give day-to-day authors `member`.** They build suites and checks on existing connections
  without holding the credentials.
- **`WORKSPACE_ADMIN_EMAILS` only grants.** It is a bootstrap seed and lockout break-glass;
  removing an address does not demote anyone — change the role in **Admin → Members**.
- A role change applies **on the next request**, to tokens the user already holds too.

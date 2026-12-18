# Notifications & alerting

DataQ alerts on run outcomes over **Microsoft Teams**, **Slack**, **email** and generic
HMAC-signed **webhooks**, and in the app itself through the **notification feed** behind
the header bell — all behind one `ResultPublisher` seam, so every channel gets the same
severity-aware behaviour. Alerts fire from the worker as soon as a run reaches a terminal
state.

## Channels

Alert destinations are **channels**: a Teams webhook, a Slack webhook, an email recipient
list or a generic HMAC-signed webhook, each defined **once by a workspace Admin** under
**Admin → Settings → Notification channels** and then linked to any number of suites. A
suite's own panel offers only the channels that exist — nobody types a webhook URL into a
suite. Webhook URLs are validated against a **per-channel** host allow-list (Teams:
`webhook.office.com` / `logic.azure.com`; Slack: `hooks.slack.com`) so a typo cannot
exfiltrate alerts to an arbitrary endpoint, and they are stored in the secret store, never
echoed back.

Workspace-level defaults still exist, enabled by environment configuration
(`TEAMS_WEBHOOK_SECRET_NAME`, `SLACK_WEBHOOK_SECRET_NAME`, `EMAIL_*` — see the
[env-var reference](https://github.com/TheurgicDuke771/DataQ/blob/main/.env.app.example)).
A suite with no channel linked alerts through those; a suite with channels linked alerts
through **both** — delivery is additive, not either/or.

**Legacy inline destinations.** Before channels existed a suite could carry its own Teams
or Slack webhook or recipient list. Those keep delivering, and the suite's panel shows them
as a separate *Legacy inline destinations* card. A workspace admin gets **Promote to
channel** per entry: it creates a channel from the existing value under the name you give,
links it to the suite and removes the inline value, in one step. The webhook URL is moved,
never shown, so this works even when nobody still has the URL. An editor who is not an
admin gets **Clear**, which removes the destination. Setting a new inline destination is
not possible any more — not from the app and not from the API, for anyone: the request is
refused with the field named.

Three things to know before promoting:

- **A webhook whose secret is gone cannot be promoted.** DataQ checks that the secret store
  still holds the webhook, without reading it. If it does not, the suite was already not
  delivering to that webhook, and a channel made from it would never deliver either, so the
  promote is refused with that reason. Remove the inline destination with **Clear**, then
  link a channel with a working webhook. If the secret store cannot be reached, try again.

- **The workspace default may start applying.** An inline value replaced the workspace-wide
  default for that suite; a linked channel is delivered in addition to it. If the deployment
  sets a workspace default for that destination, the suite alerts both after the promote,
  and the app says so when it happens.
- **Promote once per destination, then link.** Promoting the same webhook from a second
  suite creates a second channel. Link the first channel to the other suites and clear
  their inline value instead, so a later rotation touches one place.

### What an alert email says

Alert emails are written for someone who doesn't know the check engine. Each failing
check gets one plain sentence ("34,480 rows (99.42%) have a duplicate order_number", "The
newest record is 61.95 days old"), a few already-redacted example values, and the open
incident's context as short labelled facts: how long it has been failing, what triggered
the run, what else failed with it, and which downstream tables may be affected. When a
lineage source behind that last fact is failing, the email says the list may be
incomplete rather than presenting it as the full picture. The raw expected/observed detail
engineers want stays underneath in small print. Numbers are rounded to two decimals
everywhere, in Slack and Teams too.

## In-app notification feed

The bell in the app header is a destination like any other, with two differences: it needs no
configuration, and it is scoped per person. When a run's outcome passes a suite's alert
threshold, the same entry is written to the feed of **everyone who can see that suite** — its
owner, each user it is shared with (at any level, including view-only), and the workspace
admins. Someone with no access to a suite never sees its alerts; someone granted access later
sees alerts from that point on, not the history.

- **Badge and feed.** The bell's count is your unread entries, refreshed about once a minute
  while the tab is visible. Open it for the feed, newest first: each entry names the suite,
  how many checks breached and the worst tier (or that the run failed to execute), lists the
  breaching checks by name, and links to the run — and, when an incident is open for it, to
  the incident on its asset page.
- **Read state is yours.** Mark an entry read from the feed, or follow its link (which marks
  it read on the way); **Mark all read** clears the badge. Nobody else's badge changes, and an
  admin cannot read or clear another person's feed.
- **Same rules as the outbound channels.** The per-suite threshold, severity routing, dedup and
  snooze below apply to run outcomes in the feed exactly as to Teams, Slack, email and
  webhooks. A suite with alerting disabled writes no run outcome to anyone's feed.
- **A schedule that stopped is always posted.** When a schedule's cron expression no longer
  gives a next run time, DataQ turns the schedule off and writes one feed entry per suite to the
  same audience, naming each expression and linking to the suite. It is not a run outcome, so
  the alert settings above do not silence it, and it goes only to the feed, never to the
  outbound channels.
- **Only check names, never values.** Feed entries are built from the same redacted report the
  other channels send and carry counts and check names only; no observed value or sample row
  ever reaches the feed, whatever the suite's masking policy.
- **An entry can outlive its run — but not the retention clock.** If the run it points at is
  later deleted with its suite, the entry stays and says *Run no longer available* instead of
  offering a dead link. Entries older than `NOTIFICATIONS_RETENTION_DAYS` (default 90) are
  deleted by the daily sweep whether or not they were read; the runs and incidents remain.
- **Checks that did not run are not "passed".** A run in which nothing breached but a check
  errored or was skipped is filed as *N of M checks could not be verified*, never as all
  passed — the same wording the Teams, Slack and email renderers now use.
- **One incident link, or none.** The entry links to the incident only when the run opened or
  touched exactly one; with several, the run page lists them all and the entry says nothing
  that would read as "the incident".
- **Keyboard and screen reader.** The bell's name carries the unread count; the feed is a
  dialog whose entries are ordinary links and buttons; a rise in the count while the feed is
  closed is announced.

### Incidents routed to asset owners

When an incident opens, DataQ also tells the people who own the data ([Incidents & ownership](incidents.md)
covers who owns what). The entries go only to
the in-app feed. Teams, Slack, email and webhook channels keep alerting per suite, as
configured.

- **Who hears.** The owners of the failing asset, and the owners of the assets up to three
  lineage hops downstream of it. An asset's owner is the one an admin set on the asset, or,
  failing that, the owners of the suites that check it. A person hears once per incident,
  however many of their assets it reaches. Someone assigned an incident by somebody else is
  told too.
- **Only what the alert policy would alert on.** A suite with alerting disabled, a tier below
  the suite's threshold, and a snoozed check route nothing. Only the incident's opening is
  routed, not each later breach.
- **What you are told depends on what you can see.** If you can view the failing suite, the
  entry names the suite and the check and links to the incident. If you cannot (common for a
  downstream owner), it names only the upstream asset, the check's dimension, the tier and the
  time, and links to the asset page. The feed then returns no suite or incident id for it. If
  you lose access to the suite later, entries about it read the same way, including ones
  written while you could see it and an incident you were assigned.
- **Storms are capped and folded.** One incident reaches at most 25 downstream assets and 20
  people. The incident's `owner_notifications_sent` says how many owners were told, and
  `owner_notifications_capped` how many the caps left out.
  A downstream owner gets one entry per upstream asset per six hours. Further incidents in that
  window update the entry, count it in `occurrences` and mark it unread again.
- **Lineage caveats travel with the entry.** When a lineage source is failing, stale or coarse,
  the entry says the affected set may be incomplete.

The feed is also readable over the API — `GET /notifications` (paged, `unread_only=`, with
`X-Total-Count`), `GET /notifications/unread_count`, `POST /notifications/{id}/read` and
`POST /notifications/read_all` — always for the caller's own entries only. Connection
poll-health and pipeline-overdue signals go to the outbound channels only; they have no suite
to scope a feed by.

## Per-suite configuration

Open a suite → **Alerting** panel:

- **Send alerts for this suite** — on/off.
- **Alert threshold** — `On fail / critical` · `On warn and worse` (default) · `Always
  (every run)`.
- **Channels** — the admin-configured channels this suite alerts through; pick from the
  list. Viewers see the linked names only.

## Severity-aware routing

The run's **worst severity** decides how loudly the alert lands: `warn` renders quiet,
`fail` standard, and `critical` escalates (channel mention on Teams). A run that
**failed to execute** (the datasource was unreachable, the adapter raised) always
alerts regardless of the suite's threshold — an operational failure is never filtered
as "no warn-level breach".

## Dedup — first failure, not every run

A broken check on a 15-minute schedule would otherwise page you 96 times a day. DataQ
compares each run's failing checks to the suite's **previous terminal run** and alerts
only when something got **worse**: a check newly failing, or escalating severity
(warn → fail → critical). A clean run resets the baseline, so the *next* regression
re-fires. No configuration needed.

**A delivery that failed does not count as alerted.** DataQ records the outcome of every
alert at each destination of the suite: the suite's own Teams, Slack or email destination
(its override, or the workspace default) and each linked channel. A run that repeats the
previous run's failures goes again to every destination whose last delivery for the suite
failed, and to no other; the others record it as `skipped` (a repeat they already have).
When no destination's last delivery failed, the repeat is suppressed as before. So an alert
lost to a Slack outage or a revoked webhook is retried on the next run of the same failure,
until one delivery gets through. A failed destination the suite no longer has (its override
and the workspace default removed, or the channel unlinked) is closed as `skipped` instead of
retried. The in-app feed is written once per alert and is not retried.

**A failure that delivered nothing is retried once, in the same run.** DataQ sends a run
alert to a destination a second time only when the receiver provably did not take the first:

- Teams, Slack and webhooks: the connection could not be made, or the receiver answered 408,
  429 or 503.
- Webhooks: the host did not resolve when DataQ checked it before sending. Nothing is sent to
  a host that does not resolve; the outcome reads *unreachable*, not *blocked*.
- Email: the connection, TLS negotiation or sign-in failed before the message was handed
  over, or the server answered with a temporary (4xx) refusal.

A gateway error (500, 502, 504) or a timeout after the request went out is not retried: the
receiver may already have posted the alert, and a retry would post it twice. Neither is a
refusal (other 4xx, a rejected SMTP login or message), a certificate the receiver's host
fails, a blocked host or a missing secret: trying again would get the same answer.

Within a channel, every destination's first attempt goes out before any retry, and the
retries share one two-second wait. A retry checks the destination's host again before it
sends. No retry starts more than 20 seconds after the alert began sending, across all its
channels; a destination left without its retry keeps its first attempt's outcome. Otherwise
the recorded outcome is the second attempt's. Connection-health and workspace alerts are sent
once.

A delivery fails when the receiver answers with an error (4xx or 5xx), times out or cannot be
reached, the SMTP server refuses the login or the message, or DataQ cannot use the
destination at all: its secret is missing from the secret store, the secret store is down,
its host is not on the allowed list, or email has recipients but no SMTP settings. The
recorded reason is one of those codes, never the error text, which can carry the webhook URL.

## Delivery status — did the alert get through?

Each channel shows the outcome of its last delivery, so a revoked webhook or an expired SMTP
password shows up before someone asks why nobody was told:

- **Settings → Notification channels** has a **Last delivery** column. **Last delivery
  failed** carries when, the reason in words (the HTTP status where there was one) and how
  many suites it failed for. **Delivered** carries when the last alert got through. **Never
  attempted** means no alert has been due to that channel yet: it has not been shown to
  work, which is not the same as working. **No delivery yet** means DataQ has a record but nothing
  has got through: a failed alert was closed because the destination was removed first.
- **A suite's Notifications panel** names each linked channel whose last delivery for *that
  suite* failed, and each of the suite's own Teams, Slack or email destinations whose last
  delivery failed, marked *this suite* (its own older value) or *workspace default*. Anyone
  who can view the suite sees it; Admin → Overview is not needed.
- **Admin → Overview** raises an **Alert delivery failed** row in *Needs attention* for each
  failing channel, and one for suites' own Teams, Slack or email destinations (overrides and
  the workspace default together).

The state is that of the last *attempt*, read from DataQ's own record: DataQ does not probe
the receiver to show it. A failure clears on the next delivery that gets through, which is
the next run of the same failure, or the next new failure. The same fields are in the REST
API (`delivery` on each notification channel, `deliveries` on a suite's notification config
for its own destinations, `never_attempted` included, and `failed_deliveries` on the admin
workspace health) and in the MCP tools `list_notification_channels`, `list_suite_channels` and
`get_notification_config` (which also covers the suite's own destinations).

## Snooze / suppression

Snooze a specific check's alerts for N hours from the suite's check list (e.g. during a
known upstream incident). A run alerts only if at least one **un-snoozed** check is
failing; when every failing check is snoozed, the alert is suppressed. Snoozes expire
automatically.

A snoozed check still runs, still records its result and can still open an incident. To
stop a check running altogether while keeping its history, **disable** it from its row or
its editor instead. A disabled check produces no result, so it cannot alert. Two things to
know: disabling does not close an incident that is already open on the check (no later
run can pass and resolve it, so resolve it yourself), and the check's results in past runs
stay as they were.

## Connection poll-health alerts

Run alerts tell you a **check** broke. This one tells you the **pipe** broke.

An orchestration connection (ADF / Airflow / dbt) is polled every 10 minutes. When that
poll starts failing — an expired credential, a revoked token, an orchestrator that moved
— DataQ stops ingesting pipeline runs, stops firing the suites bound to them, and stops
refreshing any lineage the connection feeds. Nothing is *failing*; things are simply not
*happening*, which is far easier to miss. Prod lineage was dark for six days on exactly
this before the alert existed.

So after **3 consecutive failed polls** (~30 minutes — enough to ride out a restarting
orchestrator or a transient 502), DataQ pushes an alert through the same channels as run
alerts, carrying the connection, the classified reason, and how long it has been down.

- **It fires on the crossing, and only the crossing.** A connection dead for a week
  alerts once, not a thousand times — an alert you have to mute is an alert that stops
  working.
- **Recovery is signalled too**, so the loop closes without you going to look.
- **The reason is classified, never the raw error** (`auth_failed`, `not_found`, …). The
  real prod incident above carried the SAS token inside its exception message, and an
  alert is the one place that string would leave DataQ.
- No per-suite config applies — a connection has no suite, so these go to the
  **workspace** channel (`TEAMS_WEBHOOK_SECRET_NAME` / `SLACK_WEBHOOK_SECRET_NAME` /
  `EMAIL_TO`).

Tune with `ORCHESTRATION_POLL_FAILURE_ALERT_THRESHOLD` (default `3`; `0` disables the
push). Disabling the push does **not** blind the UI: the connections list still badges a
failing poll with its failure count, and the lineage panel still warns rather than
showing a confident empty graph.

## Pipeline failure, duration and overdue alerts

A poll-health alert says DataQ can't see the pipeline. This one says it can, and the pipeline
itself looks wrong, usually before any check on its data has failed.

Every 10 minutes DataQ looks at each pipeline or DAG that a trigger binding points a suite at,
and compares it with that pipeline's own history in the same environment:

- **Failed run.** Of the pipeline's runs that ended in success or failure, the latest failed.
  Its bound suites run only on success, so nothing has checked its data since its last successful run. A failure
  is evaluated as soon as the webhook or a poll records it, not at the next tick. A cancelled run
  neither raises nor clears the alert, and nor does a run still in progress. The alert names the
  failed run and when it failed. The orchestrator's own error message is not sent to the
  channel, since it is the provider's free text; read it under **Results → Pipeline runs**. One
  alert covers the outage: more failures say nothing new until a successful run sends the
  recovery. A failure while a duration or overdue alert is outstanding, a slow or fast success
  after a failure included, is sent once. A failure more than 24 hours old is history, not news:
  it never alerts on its own, and with nothing succeeding since, it never reads as recovered.
- **Unusual duration.** The latest successful run is scored against the previous 20 successful
  runs. At 3 or more standard deviations from their mean, in either direction, DataQ alerts.
  A run that finished far faster than usual often loaded less data than usual. It needs at
  least 5 earlier runs before it scores anything, and a pipeline that always takes exactly the
  same time is not flagged for a second's wobble: the spread is never taken as less than 10% of
  the mean.
- **Overdue.** No successful run within the pipeline's usual cadence, which is its largest gap
  between successful runs plus 25%, the same threshold DataQ suggests for a freshness check on a
  bound suite. The suites it triggers have not run, so their data is going stale before any
  freshness check says so. While DataQ can't poll the pipeline's connection, a missing run
  proves nothing, so no overdue alert is raised; the poll-health alerts above cover that case.

For example, `load_orders` usually takes 12 to 14 minutes. Today's run took 41 minutes, so DataQ
sends *pipeline ran much slower than usual: airflow load_orders (prod)* with the run's duration,
the usual duration and how far out it was. When the next run is back to normal, a recovery
message follows.

Like poll-health alerts, these go to the **workspace** channel, fire once on the crossing, send
recovery, and are retried until a channel actually delivers them. Disabling the binding, or
the check, closes an outstanding alert without claiming the pipeline recovered. Tune with
`PIPELINE_BASELINE_Z_THRESHOLD` (default `3.0`; `0` turns the duration and overdue checks off
and closes an outstanding duration or overdue alert without a recovery message, but a failed run
still alerts). The incident evidence card shows the same comparison for the pipeline run that triggered a failing suite.

## Troubleshooting

| Symptom | Check |
|---|---|
| No alert on a failing run | Suite panel: enabled? threshold covers the severity? Dedup: did the *same* checks already fail in the previous run? All failing checks snoozed? |
| No alert arrived, though the run should have alerted | The channel's **Last delivery** state. **Last delivery failed** names the reason: a rejected or revoked webhook, a missing secret, an unreachable host or an SMTP refusal. Fix it and the next run of the same failure is sent again. **Never attempted** means no alert has been due there yet. |
| Teams/Slack alert rejected | Webhook host must be on the allowed-hosts list; the URL secret must exist in the secret store. |
| Alert on every run wanted | Set the suite's threshold to **Always (every run)**: every run alerts, clean runs and repeated failures included; dedup does not apply. |

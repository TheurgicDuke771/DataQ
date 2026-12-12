# ADR 0056 — Incident ownership: an assignee, asset owners and lineage-based notification

- **Status:** Accepted
- **Date:** 2026-12-12
- **Deciders:** @TheurgicDuke771
- **Related:** ADR [0033](0033-workspace-roles-rbac.md) (workspace roles and per-suite grants),
  [0034](0034-asset-entity-openlineage-identity-lineage-pull.md) (assets, lineage, incidents; its
  "routed to the asset owner later" is delivered here),
  [0037](0037-workspace-visible-asset-identity.md) (asset identity and lineage are visible to
  every member; results are not). CONTRIBUTING rules 30–31 (migrations), 44 (standards in force).

## Context

An incident is the deduplicated, stateful record of a failing check on an asset (ADR 0034). It has
a status, an acknowledgement and a resolution, but nobody is recorded as responsible for it, so
an alert in a shared channel is everyone's and no one's. When an upstream table breaks, the people
who own the tables built from it learn about it from their own users, not from DataQ, though
DataQ already knows the downstream assets: the alert email and the incident evidence carry the
lineage blast radius.

What exists:

- `assets.owner_user_id`, set only by a workspace admin, and `suites.created_by`, the suite's
  owner, which an admin transfer or offboarding rewrites.
- The in-app feed (`notifications`), one row per user per run, fanned out to everyone who can see
  the suite (`notification_feed_service.recipients_for_suite`). It has an `incident_id` column.
- `lineage.edges.downstream_assets`, a bounded breadth-first walk, and the lineage caveats
  (`qualified_by`) the evidence and the alert email already state.
- ADR 0037: an asset's identity and topology are visible to every member; check results,
  evidence and the suite behind them are visible only with `view` on the suite.

The design questions are who may be assigned, where an owner comes from, whom to notify and
through which channel, how to stop a wide lineage graph turning one failure into a storm, and
what a recipient who cannot see the failing suite may be told.

## Decision

1. **An incident has at most one assignee.**
   - **Storage.** `incidents.assignee_user_id` (nullable, FK to `users`, `ON DELETE SET NULL`),
     plus `assigned_at` and `assigned_by`.
   - **Who may assign.** Setting, changing or clearing it needs `edit` on the incident's suite,
     the same gate as acknowledge and resolve.
   - **Who may be assigned.** The assignee must hold `edit` on that suite at the time, so they
     can acknowledge and resolve what they are given (a Viewer cannot be assigned). Any other
     user is refused with a named error.
   - **Self-assignment.** Allowed, for "I'm on it". Every change is audited.
   - **Lifecycle.** The assignee stays through acknowledge and resolve, so a resolved incident
     still says who handled it. A failure after a resolve opens a new incident (ADR 0034,
     linked to the resolved one), which starts unassigned.

2. **Losing access does not silently keep an assignment.**
   - **Offboarding.** Inside the existing offboarding transaction, the user's active incidents
     on suites that transfer to the heir are reassigned to the heir; every other active
     assignment of theirs (on suites they only held a grant on) is cleared. The receipt reports
     both counts.
   - **Lost grant.** When the assignee's `edit` is withdrawn some other way, the assignment
     stays, and every read reports `assignee_has_access: false`. The UI then shows the incident
     as effectively unassigned; it is never shown as owned by someone who cannot act on it.

3. **Asset owners: an explicit owner, else derived, never written.**
   - An asset's **effective owners** are its `owner_user_id` when one is set. Otherwise they
     are the owners (`created_by`) of the suites anchored to that asset.
   - **Derived at read time.** The derived set is not copied into the column, so a suite's
     ownership transfer moves it at once.
   - **Reads say where owners come from.** Every read carries `owner_source`: `asset`, `suite`
     or `none`. `none` means nobody is recorded; it is never a default person.
   - **Who sets the explicit owner.** It stays admin-only, as today.
   - **Derived owners respect suite grants (ADR 0037).** The explicit owner is asset metadata
     and workspace-visible. A derived owner comes from a suite, so an asset read names the
     owners only of suites the caller can `view` and counts the rest
     (`restricted_owner_suite_count`), as ADR 0037 does for composing suites.

4. **Whom DataQ notifies when an incident opens.** Only the open, not each occurrence, and only
   for an incident the suite's alerting policy would have alerted on: `suite_notifications`'
   `enabled` and `alert_on`, or the default (alert on warn and worse) when the suite has no row.
   Recipients:
   - **The asset's effective owners.** They are told the incident is on their asset.
   - **The effective owners of downstream assets.** The walk is `downstream_assets` with a
     depth of **3**. They are told that an asset upstream of theirs has an open incident.
   - **The assignee, when one is set later.** Assigning someone else notifies them; a
     self-assignment notifies nobody.
   - **Deduplication.** A user is notified once per incident, however many of their assets it
     reaches.

5. **Storms are capped and folded, and the cap is reported.**
   - **Per incident.** At most **25 downstream assets** and **20 recipients**. The incident
     records how many were not notified (`owner_notifications_capped`), and its evidence says so.
   - **Per upstream asset.** A downstream owner gets at most one notification per upstream asset
     per **6 hours**. Further incidents on that asset in the window fold into the existing entry:
     under a row lock on the user's latest `incident_downstream` row for that asset, its
     `occurrences` and `last_occurred_at` are updated and `read_at` is cleared, so it is unread
     again; with no such row inside the window, a new one is inserted.
   - **Lineage caveats.** The notification carries the lineage caveats the evidence already
     states. An incomplete graph is never presented as the full set of affected assets.

6. **The in-app feed is the channel. No new personal channel.**
   - **Storage.** Owner notifications are feed rows with a new `kind`: `run` (today's rows),
     `incident_owner`, `incident_downstream` or `incident_assigned`.
   - **Shared channels unchanged.** Teams, Slack, email and webhook channels are not used for
     owner routing; they keep alerting per suite, as configured.
   - **Out of scope.** A personal email to the owner (a per-user opt-in on the workspace SMTP) is
     left for a later decision (see Alternatives).

7. **A recipient is told only what they may see.**
   - **With `view` on the failing suite**, the entry names the suite, the check, the severity
     and links to the incident.
   - **Without it** (common for a downstream owner), the entry names only the upstream asset
     (workspace-visible under ADR 0037), the dimension, the severity tier and the time, and links
     to the asset page.
   - **No leak through the feed.** The feed read never returns the suite's id or name, nor the
     `incident_id`, for such a row (incidents are grant-scoped under ADR 0037). The row still
     stores both for cascade and dedup.

8. **Surfaces.**
   - **REST.** `PATCH /incidents/{id}/assignee` takes `{"user_id": …}` or `null`. Incident
     reads carry `assignee` (`null` means unassigned) and `assignee_has_access`, and the list
     takes `assignee=me|none|<user id>`. Asset reads carry `owners` and `owner_source`.
   - **UI.** The incident page and list show and filter the assignee, in text. The picker lists
     only users with `edit` on the suite.
   - **MCP.** `list_incidents` and `get_incident` gain the same fields and filter. Their
     docstrings state that `null` means nobody is assigned, never "unknown". A new
     state-changing tool, `assign_incident`, is gated like `ack_incident`.

9. **Execution.**
   - Notifications are written by the worker after the incident engine's write commits. They go
     in a savepoint, like the in-app run alert, so a failure here never fails the run or blocks
     the channel alerts. The failure is logged.
   - The downstream walk reuses the lineage cache. It is never a live call to a lineage
     provider.

10. **Migrations are additive and two-step** (rules 30–31). Nothing is dropped.
    - `incidents` gains `assignee_user_id`, `assigned_at` and `assigned_by` (nullable), with a
      partial index on assigned incidents (`assignee_user_id IS NOT NULL`) for the filter. *As
      shipped:* not limited to active incidents, because the filter matches any status and a
      status predicate sent as a parameter would keep a generic plan off the index.
    - `notifications` gains `kind` (server default `run`), `asset_id` (the upstream asset of a
      downstream entry; nullable FK to `assets`, `ON DELETE CASCADE`), `occurrences` (default 1)
      and `last_occurred_at`, with an index on `(user_id, kind, asset_id, last_occurred_at)` for
      the fold.
    - *As shipped:* `incidents.owner_notifications_capped` and `owner_notifications_sent`
      (nullable integers) came in a second additive migration with the routing. Both are NULL
      when the incident was not routed and are set together otherwise. `capped` counts the
      people the caps left out, the owners of the downstream assets past the 25-asset cap
      included, so the number is of people rather than assets. `sent` makes 0 unambiguous: an
      incident with no owners anywhere routes with `sent` 0 and `capped` 0.

11. **As shipped (routing).**
    - A check that is snoozed routes nothing, even when other checks in the run still alert.
    - The fold takes a transaction-scoped advisory lock on (user, upstream asset) before the row
      lock. Two workers folding for the same pair queue up instead of both inserting.
    - Each incident routes in its own transaction after the incident sync commits. A failure
      rolls back that incident's entries only and is logged.
    - Routing records `owner_notifications_capped` and skips an incident that already has one,
      so a redelivered task writes nothing twice.

## Consequences

- **Accountability.** An incident can be owned, filtered by "mine" and handed over, and
  offboarding no longer leaves orphaned assignments.
- **Downstream owners learn of an upstream break from DataQ**, inside the visibility they already
  have, without being granted the upstream suite.
- **Only an editor can be assigned.** Picking a Viewer is refused rather than creating an
  assignment the assignee cannot act on; an admin grants `edit` first.
- **Owners must sign in to see it.** Owner routing is in-app only, so an owner who never signs in
  is not reached, and the shared channels remain the paging path. This is stated in the guide.
- **Counts can understate the blast radius.** The depth (3) and the caps (25 assets, 20
  recipients) are fixed in code at first. A capped incident says so in its evidence and on the
  feed entry, so the shortfall is never silent.
- **Derived ownership needs suite owners.** A workspace where most suites have no owner gets
  little derived ownership. `owner_source: none` shows the gap, and admins can set explicit asset
  owners.
- **Cost.** One more write path in the worker's finalisation and one bounded lineage walk per
  opened incident; the walk is already done for the evidence and is shared.

## Alternatives considered

- **Several assignees, or a team as assignee.** Rejected for now. DataQ has no team entity, and
  one accountable person is the point. Teams can come with a group model, without changing this
  column's meaning.
- **Writing the suite owner into `assets.owner_user_id` as the default.** Rejected. A copied
  default goes stale on every ownership transfer, and it cannot be told apart from an owner an
  admin chose.
- **Routing owner notifications through Teams, Slack or email channels.** Rejected. Those are
  shared destinations configured per suite and have no notion of a person. Posting downstream
  impact into the upstream suite's channel would tell the wrong audience, and a per-user channel
  is a new concept.
- **A personal email per owner.** Deferred, not rejected. It needs a per-user opt-in, an
  unsubscribe path and a digest to stay under the storm caps. It fits a later ADR once the in-app
  flow shows the volume.
- **Unbounded downstream propagation (OpenMetadata-style full graph).** Rejected. One failure in a
  wide graph would notify most of the workspace, and lineage completeness varies by source.
- **Notifying downstream owners on every occurrence.** Rejected. Occurrences repeat on every run
  of a failing check; the open is the event.

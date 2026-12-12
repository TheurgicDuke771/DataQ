# Incidents & ownership

An incident is DataQ's record of one check failing on one asset. It opens on the first failing
result, gathers every later failure of the same check on the same asset, and stays open until
someone resolves it or the check passes again. This page covers the incident lifecycle, who owns
an incident, who owns an asset, and who DataQ tells when an incident opens.

## The lifecycle

An incident is **open**, **acknowledged** or **resolved**.

- **Open.** A check's result breached a tier (warn, fail or critical). A later failure of the same
  check on the same asset adds an occurrence and refreshes the evidence. It does not open a
  second incident.
- **Acknowledged.** Someone with edit on the suite has said they are looking at it, optionally
  with a note. Acknowledging changes nothing about the data and does not stop alerts.
- **Resolved.** Someone resolved it by hand, optionally saying what it was: *fixed*, *expected
  change* or *false positive*. Otherwise the check passed again and the suite resolves incidents
  automatically, which is the default. A skipped or errored result neither opens nor resolves an
  incident. If the check fails again after that, a new incident opens and links to the one before.

The **Incidents** panel on an asset's page lists the active incidents of the suites you can see.
**View** opens the evidence: the check, the failing result, the metric's recent trend, the other
checks in the run, the upstream pipeline run and the assets downstream. Reading the evidence needs
view on the suite. Acknowledging, resolving and assigning need edit.

## Who owns an incident

An incident can be **assigned** to one person, who is then the one handling it. Acknowledging is
not the same thing: it says someone looked, while the assignee says who owns it.

- **Who can be assigned.** Anyone with edit on the incident's suite: the suite's owner, people
  the suite is shared with at edit, and workspace admins. A workspace Viewer is never assignable,
  whatever the share says, because they could neither acknowledge nor resolve it. To assign
  someone else, grant them edit first.
- **Assigning.** In the Incidents panel, pick a person from **Assign…** on the incident's row.
  The list offers exactly the people who can be assigned. **Unassign** clears it. You can assign
  yourself. Being assigned by someone else puts an entry in your notification feed.
- **Finding your incidents.** The panel's **Assigned to me** and **Unowned** filters narrow the
  list. *Unowned* includes incidents nobody is assigned to, and incidents whose assignee can no
  longer act on them.
- **A resolved incident keeps its assignee.** The person who handled it stays recorded, and it
  can no longer be reassigned.

### When the assignee loses access

An assignee who loses edit on the suite cannot act on the incident any more, so DataQ never shows
it as owned by them.

- **Their grant is withdrawn.** The assignment is kept, and the incident reads *Unowned: Ada no
  longer has edit*. It appears under *Unowned* until someone assigns it again.
- **They are offboarded.** An admin's offboarding hands their active incidents on suites that move
  to the new owner to that person, and clears every other active assignment of theirs. The
  offboarding summary counts both. See [Admin control centre](admin.md).

## Who owns an asset

The asset page shows who owns the asset, on the **Owned by** line, for every reader.

- **Set on the asset.** A workspace admin can set one owner on the asset. That person is its
  owner, and every member sees them.
- **Derived from its suites.** With no owner set, the asset's owners are the owners of the suites
  that check it. You see a suite owner only through a suite you can view. Owned suites you cannot
  see are counted instead: *and the owners of 2 suites you cannot see*. A list like that is
  incomplete, not the whole set.
- **Nobody recorded.** No owner is set, and no suite on the asset has an owner.

## Who is told when an incident opens

When an incident opens, DataQ puts an entry in the notification feed of:

- the owners of the failing asset;
- the owners of the assets up to three lineage hops downstream of it.

A person hears once per incident, however many of their assets it reaches. Each entry says why
you got it: *Your asset*, *Upstream of your asset* or *Assigned to you*. What an entry names
depends on what you can see: without view on the failing suite, it names only the upstream asset,
the check's dimension, the tier and the time. Routing follows the suite's alert policy and the
check's snooze. One incident tells at most 20 people, and a downstream owner's entries about the
same upstream asset fold into one for six hours.
[Notifications & alerting](notifications.md#incidents-routed-to-asset-owners) has the detail.

The evidence drawer's **Ownership** section says how many owners routing told, and how many the
limits left out. When routing did not run for an incident, the section says that instead of
reporting zero.

## From an assistant or the API

The MCP server's incident tools follow the same rules:

- `list_incidents` filters by assignee (`me`, `none` or a user id).
- `get_incident` reports the assignee, whether they can still act, and the routing counts.
- `list_assignable_users` lists who can be assigned.
- `assign_incident` assigns, or unassigns with null.
- `get_asset` reports the asset's owners and where they came from.

See [AI assistants (MCP)](mcp-setup.md). Over REST:

- `PATCH /api/v1/incidents/{id}/assignee` assigns an incident.
- `GET /api/v1/incidents/{id}/assignable` lists who can be assigned.
- `GET /api/v1/incidents?assignee=me` lists your incidents.

The [REST API reference](../reference/rest-api.md) has every incident endpoint.

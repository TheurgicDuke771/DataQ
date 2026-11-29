# DataQ — progress tracker (v1.4)

The live task tracker for the current cycle, updated by every PR that implements a tracked
item (the PR template has a checkbox for it). GitHub milestones are the source of truth for
status; this file is the readable plan. CLAUDE.md §13 carries only the headline.

Earlier cycles: the release tags `v1.0.0` (2026-07-04), `v1.1.0` (2026-08-21), `v1.2.0`
(2026-10-04) and `v1.3.0` (2026-11-28), and the
[changelog](site/reference/changelog.md). Their ledgers and retrospectives are in git
history before 2026-11-29.

| Symbol | Meaning |
|---|---|
| ✅ | Done — PR merged to `main` |
| 🟡 | In progress — open PR or partly shipped |
| ⬜ | Not started |
| ➡️ | Rolled to another milestone, with the reason |

## Snapshot

| | |
|---|---|
| **Cycle** | v1.4 — not yet planned. Inputs: the open backlog and [context/roadmap-v1.2-v1.3.md](../context/roadmap-v1.2-v1.3.md). |
| **Environment** | No live cloud environment (the test estate was retired 2026-10-03). Work is verified on the local stacks; live verification against Snowflake, Unity Catalog, Azure or AWS waits on [#2224](https://github.com/TheurgicDuke771/DataQ/issues/2224). |
| **Open issues** | 32, all in `v1.3 Backlog` (2026-11-28). |

## Carried over from v1.3

- **Waiting on a cloud instance ([#2224](https://github.com/TheurgicDuke771/DataQ/issues/2224)):** [#2275](https://github.com/TheurgicDuke771/DataQ/issues/2275) SQLAlchemy 2.1 · [#2575](https://github.com/TheurgicDuke771/DataQ/issues/2575) UC on connector 4.8 + thrift 0.25 · [#2613](https://github.com/TheurgicDuke771/DataQ/issues/2613) Redshift statement timeout · [#505](https://github.com/TheurgicDuke771/DataQ/issues/505) AWS + GCP deploy IaC · [#2309](https://github.com/TheurgicDuke771/DataQ/issues/2309) keyless auth.
- **Waiting on a person or a third party:** [#2520](https://github.com/TheurgicDuke771/DataQ/issues/2520) manual screen-reader pass · [#1708](https://github.com/TheurgicDuke771/DataQ/issues/1708) external pen test · [#732](https://github.com/TheurgicDuke771/DataQ/issues/732) listing decisions.
- **Decided for v1.4:** [#2523](https://github.com/TheurgicDuke771/DataQ/issues/2523) conda → uv (revisit) · [#2804](https://github.com/TheurgicDuke771/DataQ/issues/2804) croniter 7 (audit stored schedules first) · [#2312](https://github.com/TheurgicDuke771/DataQ/issues/2312) Babelfish stand-in.
- Everything else open is in `v1.3 Backlog`, to be re-homed by the v1.4 plan.

## Updating this file

When a PR merges: flip the row it implements (`⬜` → `✅`, or `🟡` if partial) and append
`— [PR #N](https://github.com/TheurgicDuke771/DataQ/pull/N)`; refresh the Snapshot counts;
strike through a carried-over item it closes. Work outside the plan gets its own row with a
note.

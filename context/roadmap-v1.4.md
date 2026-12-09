# DataQ roadmap — v1.4: clearance (CLOSED 2026-12-09, `v1.4.0`)

> Internal planning document (in `context/`, never published). Planned 2026-12-01, closed
> 2026-12-09; the outcome per item and the retro are in the tracker. Together with [roadmap-v1.5.md](roadmap-v1.5.md) it
> replaces `roadmap-v1.2-v1.3.md` (kept in git history). Status lives on the GitHub milestones
> and in [docs/progress.md](../docs/progress.md).

## The thesis

v1.3 closed with 41 open issues, all carried in `v1.3 Backlog`. Three more were filed on 12-01:
two from the first live BigQuery run (#2878, #2879) and the anyio / pytest 10 issue (#2880). So
there are 44. **v1.4 adds no features.** It gives every one of the 44 a decision: fixed, closed with a recorded reason, moved to v1.5 by name, or parked as
blocked. The project's own cloud test estate is gone, so several issues cannot be verified.
v1.4 names them and parks them instead of letting them sit in the backlog.

**Dates:** 2026-12-02 → 2026-12-16 (two weeks), released as `v1.4.0`.

**Rules for the cycle:**
- No new features. Work comes only from issues already filed, plus defects found while doing
  that work. Those are fixed or filed, as always.
- A "measure, then decide" issue counts as done when its numbers and the decision are written
  in the issue. Not every one of them has to become code.
- An epic's children go to the release that covers the epic. The resilience epic #2636 is
  therefore all in v1.5: it holds a net-new surface (#2640) and a cloud-blocked item (#2641),
  so it cannot finish here.
- The exit gate is unchanged: every item is shipped, or rolled by name with a reason. Rules 44
  and 45 apply.

## W1 (12-02 → 12-08): live-found bugs, dependencies, CI

| Issue | What | Note |
|---|---|---|
| #2878 | The byte-cap explanation is bypassed on the GX check path (BigQuery) | Found live 12-01. Check the `mssql` sibling too. Verify against the sandbox |
| #2879 | `results.duration_ms` is never written | Decide: record it, or stop promising it (docs and API now; drop the column in a later two-step migration) |
| #2830 | A reserved word as a table or schema name passes save and fails at run time | |
| #2804 | croniter 7: notify a schedule's owner when it stops firing, then the bump | Run `audit_cron_croniter7.py` on real data first. The owner notification makes the bump safe, so the two ship together |
| #2833 | A fork must edit the hard-coded `ghcr.io` image paths | |
| #2807 | The release tag's Pages deployment got stuck | Must be understood before the `v1.4.0` tag |
| #2772, #2759 | Frontend test hygiene; an axe scan crashes Firefox's renderer | |
| #2880 | anyio below 4.16 breaks under pytest 10 (`CallSpec2` removed) | Require `anyio>=4.16`; make the pytest 10 removal warnings errors |
| — | Docs: BigQuery is live-verified (sandbox); keep "emulator only" for GCS | `datasources-checks.md`, CLAUDE.md §13 |

## W2 (12-09 → 12-16): measure and decide, docs, release

| Issue | What | Note |
|---|---|---|
| #2816, #2818, #2819, #2820, #2821, #2822 | Perf findings | Measure each; fix, or close as acceptable with the numbers |
| #2817 | Iceberg sampling | A decision: build it in v1.5, or record that the limit is permanent |
| #2520 | WCAG 2.1 AA conformance report (ACR/VPAT) | The a11y audits are closed, so it is unblocked |
| #732 | Marketplace-listing readiness checklist | |
| #2523 | conda → uv | **Evaluation write-up only.** Then it rolls to v1.5 by name for the decision |
| #2312 | Babelfish stand-in for the SQL Server lane | **Stretch**: roll it to v1.5 by name if W2 is full |
| — | Close: `v1.4.0` tag, changelog, CLAUDE.md §13, progress.md, retro | Pre- and post-release checklists |

## Moved to v1.5 by name

| Issue | Why |
|---|---|
| #2636 and its children: #2637, #2638, #2639, #2640, #2642, #2643, #2644 (#2641 is parked) | The epic rule above |
| #2860, #2528, #2498, #2490 | Feature-sized: a schema change or new UI |
| #1689, #1690, #717 | Research or demand-gated |
| #2275, #1708 | Blocked on something else (below). Re-checked at the v1.5 kickoff |

## Parked: blocked on cloud infrastructure (new milestone, label `blocked/infra`)

These stay open under epic #2224 and count against no cycle. Each one names what would unblock it.

| Issue | Needs |
|---|---|
| #2224 | The cloud live-verification epic |
| #2834, #2827 | An Azure subscription (provider registration; TLS on Redis and the internal hop) |
| #2641 | Azure and AWS (production-posture switches in the reference stacks). It also keeps #2636 open |
| #2613 | Live Redshift (the code fix is local; the evidence is not) |
| #505 | AWS and GCP deploy IaC. The GCP half is planned in v1.5's GCP window |
| #2309 | Keyless auth. The GCP slice is planned in v1.5; managed identity and IAM roles stay parked |

## Blocked on something else

- #2275 SQLAlchemy 2.1: waiting on snowflake-sqlalchemy upstream. Re-check at each cycle close.
- #1708 external pen test: needs a paid third party. The trigger is in the issue.

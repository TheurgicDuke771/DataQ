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
| **Environment** | No cloud deployment of our own (the test estate was retired 2026-10-03). Since 2026-11-29 a Databricks **Free Edition** workspace gives a live Unity Catalog lane. Its warehouse stays stopped and is started only for a live-verification window, because the free quota is small. Snowflake, Azure and AWS still wait on [#2224](https://github.com/TheurgicDuke771/DataQ/issues/2224). |
| **Open issues** | 41 (2026-12-01), all in `v1.3 Backlog`. Week 0 closed 8. The live UC run and the Week 0 follow-ups filed 6 (#2856, #2858–#2860, #2871, #2875) and closed 6 (#2575, #2856, #2858, #2859, #2871, #2875). |

## Week 0 — repo tidy-up (2026-11-29)

Milestone `v1.4 Week 0 — repo tidy-up`, done before v1.4 planning.

| | Item | PR |
|---|---|---|
| ✅ | Internal history docs removed (ledgers, retros, status history, stories, estate ops log, old roadmaps) | [#2811](https://github.com/TheurgicDuke771/DataQ/pull/2811) |
| ✅ | CLAUDE.md and CONTRIBUTING.md rewritten, section and rule numbers unchanged | [#2812](https://github.com/TheurgicDuke771/DataQ/pull/2812) |
| ✅ | Operate docs 8 → 5 pages; release checklist into deploy/README.md; root CHANGELOG.md a pointer | [#2813](https://github.com/TheurgicDuke771/DataQ/pull/2813) |
| ✅ | Recommended usage merged into Best practices | [#2814](https://github.com/TheurgicDuke771/DataQ/pull/2814) |
| ✅ | Agents, skills and configs aligned with the rewritten docs | [#2815](https://github.com/TheurgicDuke771/DataQ/pull/2815) |
| ✅ | Performance baseline reorganised by topic | [#2823](https://github.com/TheurgicDuke771/DataQ/pull/2823) |
| ✅ | Security and architecture overviews rewritten against the code | [#2828](https://github.com/TheurgicDuke771/DataQ/pull/2828) |
| ✅ | Datasources guide, features tour and feature matrix rewritten | [#2831](https://github.com/TheurgicDuke771/DataQ/pull/2831) |
| ✅ | AGENTS.md points at CLAUDE.md; ADF webhook auth corrected | [#2832](https://github.com/TheurgicDuke771/DataQ/pull/2832) |
| ✅ | Deploy runbook and settings template rewritten | [#2835](https://github.com/TheurgicDuke771/DataQ/pull/2835) |
| ✅ | Low-hanging fruit: client test types (#2809), stale error text (#2829), LLM disclosure (#2826), legacy ODCS rule export (#2672), one login per coverage profile refresh (#2674), result rollup recount (#2756), session retention (#2825), croniter 7 groundwork (#2804, partial) | [#2837](https://github.com/TheurgicDuke771/DataQ/pull/2837)–[#2844](https://github.com/TheurgicDuke771/DataQ/pull/2844) |
| ✅ | LLM output retention: content cleared after 90 days, record kept for the audit window (#2824) | [#2855](https://github.com/TheurgicDuke771/DataQ/pull/2855) |
| ✅ | Dependabot batch: filelock, boto3, type stubs, globals, recharts, monaco, vite 8.4 (second dev server needs `--bypass-lock`), typescript-eslint 8.74 (`rolldownOptions.codeSplitting`). Held: databricks-sql-connector 4.10 ([#2846](https://github.com/TheurgicDuke771/DataQ/pull/2846)) until the #2575 live run | #2845, #2847–#2854 |
| ✅ | Live Unity Catalog run on the post-teardown driver changes ([#2575](https://github.com/TheurgicDuke771/DataQ/issues/2575)): pinned versions, tag masking, warehouse lineage, `PERF_UC_*` on 1M rows on both lanes, and connector 4.10, whose output was identical to 4.8 | — |
| ✅ | UC query-limit cancel text recognised (#2856) | [#2857](https://github.com/TheurgicDuke771/DataQ/pull/2857) |
| ✅ | Profiling a UC ARRAY column no longer returns a 500 (#2858) | [#2872](https://github.com/TheurgicDuke771/DataQ/pull/2872) |
| ✅ | A MAP or VARIANT column no longer fails a whole UC profile: UC declares per-column aggregate capabilities (#2859) | [#2873](https://github.com/TheurgicDuke771/DataQ/pull/2873) |
| ✅ | `dataq-client` installs next to httpx 0.29; CI tests the built wheel in a clean environment (#2871) | [#2874](https://github.com/TheurgicDuke771/DataQ/pull/2874) |
| ✅ | Generic-unit NumPy NaT dropped from the jsonsafe tests (#2875) | [#2876](https://github.com/TheurgicDuke771/DataQ/pull/2876) |
| ✅ | Dependabot batch 2: mypy 2.4.1, pytest-asyncio 1.5, httpx 0.29, pydantic 2.14.4 (`openapi.json` regenerated: the Decimal string pattern is no longer emitted), databricks-sql-connector 4.10, eslint-config-prettier, eslint-plugin-react-refresh, react-router-dom, @playwright/test, @axe-core/playwright | #2846, #2862–#2870 |

Findings filed rather than fixed in these PRs: #2816–#2822 (performance limitations),
#2824–#2827 (retention, LLM disclosure, Azure plaintext hops), #2829–#2830 (stale error text,
reserved-word targets), #2833–#2834 (image owner, Azure provider registrations). Since fixed:
#2824, #2826, #2829. Filed later: #2856 (UC timeout text), #2858–#2859 (UC profile on ARRAY and MAP),
#2860 (one dbt connection per environment), #2871 (client httpx cap), #2875 (generic NumPy NaT
in tests). Since fixed: #2856, #2858, #2859, #2871, #2875. Still open: #2860, a v1.4 planning decision.

## Carried over from v1.3

- **Waiting on a cloud instance ([#2224](https://github.com/TheurgicDuke771/DataQ/issues/2224)):** [#2275](https://github.com/TheurgicDuke771/DataQ/issues/2275) SQLAlchemy 2.1 · [#2613](https://github.com/TheurgicDuke771/DataQ/issues/2613) Redshift statement timeout · [#505](https://github.com/TheurgicDuke771/DataQ/issues/505) AWS + GCP deploy IaC · [#2309](https://github.com/TheurgicDuke771/DataQ/issues/2309) keyless auth.
- **Waiting on a person or a third party:** [#2520](https://github.com/TheurgicDuke771/DataQ/issues/2520) manual screen-reader pass · [#1708](https://github.com/TheurgicDuke771/DataQ/issues/1708) external pen test · [#732](https://github.com/TheurgicDuke771/DataQ/issues/732) listing decisions.
- **Decided for v1.4:** [#2523](https://github.com/TheurgicDuke771/DataQ/issues/2523) conda → uv (revisit) · [#2804](https://github.com/TheurgicDuke771/DataQ/issues/2804) croniter 7 (groundwork merged in #2844; owner notification and the bump remain) · [#2312](https://github.com/TheurgicDuke771/DataQ/issues/2312) Babelfish stand-in.
- Everything else open is in `v1.3 Backlog`, to be re-homed by the v1.4 plan.

## Updating this file

When a PR merges: flip the row it implements (`⬜` → `✅`, or `🟡` if partial) and append
`— [PR #N](https://github.com/TheurgicDuke771/DataQ/pull/N)`; refresh the Snapshot counts;
strike through a carried-over item it closes. Work outside the plan gets its own row with a
note.

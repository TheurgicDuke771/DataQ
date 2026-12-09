# DataQ roadmap — v1.5: research, then build (DRAFT, 2026-12-01)

> Internal planning document (in `context/`, never published). Draft for review. The shape is
> coarse on purpose: W1–W2 decide what W3–W8 build. Follows [roadmap-v1.4.md](roadmap-v1.4.md).
> Status lives on the GitHub milestones and in [docs/progress.md](../docs/progress.md).

## The thesis

v1.4 clears the backlog and parks what the missing cloud estate blocks. v1.5 starts from a
clean slate with two goals: **choose the next features on evidence, not habit**, and **get
live cloud evidence back** on a budget of about $0. GCP is the vehicle: the BigQuery sandbox
now, and a planned trial window later.

**Dates:** 2027-01-04 → 2027-02-27 (eight weeks, Monday to Saturday), released as `v1.5.0`.

## W1–W2 (01-04 → 01-16): research and decisions, no code

- **Feature research.**
  - Refresh the competitive calibration from 2026-08-29.
  - Review which automation gaps remain after v1.3.
  - Shortlist at most three features, each with an ADR before it is built.
- **Cloud-access research.**
  - Check the current new-account terms for the Azure free account and the AWS free plan. A
    short, planned credit window on either is the only route to the parked `blocked/infra`
    issues and to #2641, which keeps #2636 open.
  - Decide whether one is worth opening, and when.
- **Decisions on filed items:**
  - #2523: conda → uv, from the v1.4 write-up. The options are stay, conda plus a hashed lock of
    the transitive dependencies (the write-up's recommendation: 75 of 216 drifted), or the full
    uv move with an ADR.
  - An OpenLineage receiver: yes or no, with an ADR if yes.

## W3–W4 (01-18 → 01-30): resilience epic #2636

All of the epic moves here as one (owner direction 2026-12-01: an epic's children follow the
epic). Priority order, from the epic:

| Issue | What |
|---|---|
| #2643 | No guard against stacking runs of one suite (P2; reproduce first) |
| #2638 | Fail `queued` runs sooner after a broker loss (P2) |
| #2639 | Record and surface alert-delivery outcomes per channel (P2) |
| #2637 | DR and production-readiness guide, RPO/RTO per tier (P2, docs) |
| #2644 | `/readyz` and broker state (decision first) |
| #2642 | Scheduled-backup example for the prebuilt-image stack |
| #2640 | Scrapeable platform metrics (net-new surface) |
| #2641 | Production-posture switches for the Terraform stacks. **Parked** until an Azure or AWS window. The epic closes only when it is verified, or when it is rolled out of the epic by name |

## W5–W7 (02-01 → 02-20): GCP live window, plus the chosen features

- **Already live, at no cost:** the BigQuery sandbox, used for every BigQuery change.
- **The trial (90 days, $300; the clock starts at sign-up).** Open it at the start of W5, with
  this list ready to run back to back:
  - GCS live (the flat-file runner on real GCS);
  - #2309, GCP slice: keyless auth through workload identity / the metadata server;
  - #505, GCP half: a reference deploy of the stack on GCP;
  - a GCP Secret Manager `SecretStore`, if W1–W2 accepts it as a feature.
- **After the window:** keep only $0 resources (e2-micro on a standard disk with no external
  IPv4, the always-free BigQuery and GCS tiers), or let the account lapse.
- **Build candidates** (filed; W1–W2 pick the order, with the shortlisted features):

| Issue | What |
|---|---|
| #2860 | More than one dbt connection per environment (a schema change) |
| #2528 | A full run picker for "Compare with…" |
| #2498, #2490 | Yearly-comparison explanation and detected seasonal periods for whole-table anomaly checks |
| #1689, #1690 | Test-management publishing; governance-catalog integration (demand-gated) |
| #717 | Iceberg v3, behind a capability gate (pyiceberg support decides it) |
| #2817 | Iceberg sampling, head and random, through the Arrow batch reader (decided in v1.4) |
| #2949, #2820 | A width-aware Iceberg frame cap, with the estimate's dictionary-text blind spot |
| #2818 | Widely-failing checks on a Parquet object at the cap (1,888 MiB on the 2 GiB rig) |
| #2819 | Push `contain_set` down on the SQL lanes, bounded by the set, not the column |
| #2821 | Audit-chain verify without a link map held in memory (an index on `row_hash`) |
| #2946 | Pin range reads to one object version (ETag / generation preconditions) |
| #2941 | The openapi-python-client httpx conflict |
| #2520 | Conformance report: the VPAT skeleton with automated evidence, then a human screen-reader pass |
| #2312 | A Babelfish stand-in for the SQL Server lane (needs a vetted image first) |
| #2907, #2759 | cryptography 51; unskip the Firefox axe scan on the Playwright 1.66 bump |

## W8 (02-22 → 02-27): close

The `v1.5.0` tag, changelog, CLAUDE.md §13, progress.md and a retro. Shut down the GCP trial
resources unless a $0 configuration is kept deliberately.

## Named non-goals (carried over, so they are not re-argued)

SCIM / IdP-group provisioning · SOC 2 and an independent pen test (ADR 0031 amendment: until a
hosted offer or a buyer's requirement) · ITSM tier 2 · the adapter tail without a prospect ·
commercial licensing (ADR 0031). Hosting DataQ on a free cloud tier is also a non-goal: the
static demo covers showing it, and no free tier fits the stack. The GCP e2-micro has 1 GB of
memory, and Oracle's ARM allowance was cut in 2026 and reclaims idle instances.

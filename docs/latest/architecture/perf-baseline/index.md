# Performance baseline — all datasources

This page records, per datasource, how far DataQ's run path scales, what limits it on a
standard worker, and what happens past that limit. It also records the measurements every
memory and throughput default rests on, so a deployment can size its workers and tune the caps
from evidence.

**What was measured, and where.**

- **The 2 GiB rig** is a container pinned to the production worker's shape: 1 CPU, 2 GiB,
  swap off (so the kernel kills rather than pages), driven through the real REST API or the
  real runner. The worker's prefork pool was 4 when the early campaigns ran and is 2 now (see
  [Worker concurrency and run admission](#worker-concurrency-and-run-admission)).
- **The development machine** is a 14-core / 48 GiB laptop. Its absolute wall clock and
  memory say nothing about production. Its value is the shape of a curve and the deterministic
  counters (statements, store calls, rows read), which do not depend on the machine.
- **Live warehouse numbers** for Snowflake, an Iceberg catalog on ADLS and the Azure
  deployment's logs were taken in 2026 on a test estate that no longer exists. Nothing in them
  depends on that estate, but a re-run needs a new cloud test instance. The Unity Catalog numbers
  come from a Databricks Free Edition workspace (a serverless Starter warehouse), which is still
  available, so they can be re-run.

**The standard shape.** Unless a section says otherwise, the data is a 6-column order-lines
table (`line_id`, `order_id`, `sku_id`, `qty`, `unit_price`, `line_ts`), and the suite is five
expectations: not-null ×2, between ×2, unique ×1. The regression harness generates the same
shape.

## Current ceilings and defaults

### Per datasource

"Largest tested" is where a campaign stopped or a run died. "What bounds it" is the guardrail in
force today.

| Datasource | How checks run | Largest tested | What bounds it on a 2 GiB worker | Past the bound |
|---|---|---|---|---|
| **Snowflake** | SQL pushdown | **200M rows**, worker memory flat | the warehouse, not the worker | none found |
| **Unity Catalog**, pushdown types and custom SQL | SQL on the SQL warehouse | **200M rows**, worker memory flat | the warehouse, not the worker | none found |
| **Unity Catalog**, frame lane (other types, sampled suites, `UC_SQL_PUSHDOWN=false`) | Arrow read into pandas | 1M rows; a 16-column 1M-row view peaks at 1,185 MiB | `RUN_MAX_SCAN_ROWS` (1.5M rows) and `RUN_MAX_FRAME_BYTES` (1.25 GiB, estimated from column types) | refused before the read |
| **PostgreSQL, MySQL/MariaDB, Trino, SQL Server, Athena, Redshift, BigQuery** | SQL pushdown | not measured on this page | the engine | — |
| **Flat file, CSV** (ADLS, S3, GCS) | full read into pandas | on the 2 GiB rig, 2M rows (121 MB) passed and 5M rows (304 MB) was killed | `RUN_MAX_SCAN_BYTES` (128 MiB of object, about 2.2–2.8M rows of the standard shape) | refused before the download |
| **Flat file, Parquet** | full read into pandas | on the 2 GiB rig, 5M rows (131 MB) passed and 10M rows (263 MB) killed the container | `RUN_MAX_SCAN_BYTES` (about 5–6M rows of the standard shape) | refused before the download |
| **Flat file, JSON** (JSON Lines, top-level arrays) | full read into pandas | no ramp; the memory expansion is measured | `RUN_MAX_SCAN_BYTES` | refused before the download |
| **Flat file, sampled** (any format) | the sample only | 5M-row objects at 405–611 MiB | the sample size, which must be under `RUN_MAX_SCAN_ROWS` | refused before the read |
| **Apache Iceberg** (native) | whole current snapshot via `pyiceberg`, then Arrow | 5M rows survived the 2 GiB rig at 1,065 MiB; on the deployed worker a wider table passed 2M and was killed at 5M | `RUN_MAX_SCAN_ROWS_ICEBERG` (3M rows, from manifest counts) and `RUN_MAX_FRAME_BYTES` (1.25 GiB, the admission estimate) | refused before the read |

Notes:

- **Pushdown is a different regime, not a faster version of the same one.** At 200M rows the
  worker holds a verdict, not the table, and its memory does not move. Every lane that loads
  rows into the worker has a ceiling between 1M and 10M rows, depending on format and width.
- **A cap counts what it can count cheaply.** The flat-file cap is on object bytes and the
  Unity Catalog row cap is on rows, so a wide table reaches memory limits sooner than the cap
  suggests. The Unity Catalog and Iceberg frame caps, and both lanes' admission estimates, price
  width by column type for that reason.
- **If a run still runs out of memory**, the worker loss marks the run `failed` at once, with a
  reason that says the dataset probably did not fit in worker memory. It does not wait for the
  stuck-run reaper.
- **S3 and GCS** run the same flat-file code as ADLS. The memory numbers above come from ADLS and
  from local files; no scale campaign was run against S3 or GCS.

### Resource defaults

Every default below can be changed per deployment. Change a memory default only with the
worker's memory limit in hand.

| Setting | Default | What it bounds | The measurement behind it |
|---|---|---|---|
| `WORKER_CONCURRENCY` | 2 | prefork children per worker container | four overlapping 1M-row CSV runs want ~3.1 GiB against a 2 GiB worker ([concurrency](#worker-concurrency-and-run-admission)) |
| `WORKER_MAX_MEMORY_PER_CHILD_KB` | 1,500,000 (~1.43 GiB) | a child is recycled past this resident size, between tasks | worker memory crept 956 → 1,188 → 1,666 MiB over three flat-file runs ([full-load flat files](#how-a-full-read-fails)) |
| `RUN_MAX_SCAN_BYTES` | 128 MiB | one flat file's object size for a full read; also the CSV head-read window | 128 MiB admits every rung measured to pass and refuses every rung measured to die; a 256 MiB first draft admitted a 249 MB CSV that peaks at 2.2 GiB ([caps](#the-caps-and-why-they-are-where-they-are)) |
| `RUN_MAX_SCAN_ROWS` | 1,500,000 | rows of a Unity Catalog frame read, and the size of any sample | on the original Unity Catalog read, 1M rows passed at 1,681 MiB and 2M was killed ([caps](#the-caps-and-why-they-are-where-they-are)) |
| `RUN_MAX_SCAN_ROWS_ICEBERG` | unset: 2 × `RUN_MAX_SCAN_ROWS` = 3,000,000 | rows of an Iceberg snapshot read | the Iceberg memory curve; 3M projects to ~1,600 MiB on a deployed worker ([Iceberg](#the-row-cap)) |
| `RUN_MAX_FRAME_BYTES` | 1.25 GiB | estimated resident bytes of a Unity Catalog frame, and of an Iceberg snapshot read | per-type costs on the 2 GiB rig; leaves ~400 MiB over the ~360 MiB process baseline ([Unity Catalog](#width-and-the-frame-cap), [Iceberg](#the-frame-cap)) |
| `RUN_ADMISSION_BUDGET_BYTES` | 1 GiB | the sum of estimates across one container's children | `RUN_MAX_SCAN_BYTES` × the CSV expansion: one at-the-cap CSV read at a time ([admission](#run-admission)) |
| `RUN_ADMISSION_EXPANSION_CSV` | 8.0 | object bytes → worker bytes, CSV | 5M-row CSV: +1,881 MiB over the floor for a 249 MB object ([expansion](#store-bytes-to-worker-memory)) |
| `RUN_ADMISSION_EXPANSION_PARQUET` | 9.0 | the same, Parquet | 5M-row Parquet: +961 MiB over the floor for a 114 MB object |
| `RUN_ADMISSION_EXPANSION_JSON` | 6.5 | the same, JSON | JSON Lines expands 0.76 × as much per byte as CSV on the 2 GiB rig; 0.76 × 8, rounded up |
| `RUN_ADMISSION_EXPANSION_DEFAULT` | 9.0 | any other file, and a batch target bounded by the cap | the largest measured factor |
| `RUN_ADMISSION_ROW_BYTES` | 4,096 | a sampled flat-file read, per row | sampled reads of tables up to 20 columns measured 0.4–3.3 KB a row on the 2 GiB rig; 50 columns with text measured up to 6.8 KB ([row-shaped estimates](#row-shaped-estimates)) |
| `RUN_ADMISSION_COMPARISON_ROW_BYTES` | 2,048 | each side row of a comparison check | comparison sides of tables up to 20 columns measured 0.6–1.5 KB a side row; 50 columns measured 3.2 KB ([row-shaped estimates](#row-shaped-estimates)) |
| `RUN_ADMISSION_LEASE_SECONDS` | 1,800 | how long a reservation outlives a child that never released it | an OOM kill never runs the release |
| `RUN_ADMISSION_MAX_WAIT_SECONDS` / `_RETRY_SECONDS` | 600 / 15 | how long a run waits for memory, and how often it retries | kept well under the 60-minute stuck-run threshold |
| `UC_SQL_PUSHDOWN` | true | Unity Catalog's audited expectation types run on the warehouse | 1M rows: +15 MiB pushed down against +824 MiB on the frame ([Unity Catalog](#pushdown-against-the-frame)) |
| Schedule dispatch batch / tick budget | 500 schedules / 45 s | per transaction / per beat tick | ([scheduler](#scheduler-dispatch-and-concurrent-publish)) |
| Concurrent publish | 8 threads, when the median broker wait is ≥ 0.5 ms and ≥ the median CPU time | per tick | 3.5–6.4× faster at 2.8–7 ms round-trips; slower on loopback ([concurrent publish](#concurrent-publish)) |
| Batch-target listing | 500,000 objects | objects listed to resolve the latest batch | resolution is linear at ~3M keys/s with no knee below it ([flat files](#batch-resolution-and-the-profiler)) |

## Pushdown datasources

On a pushdown lane the warehouse evaluates every metric and the worker receives scalars and a
bounded sample of failing rows. Cost scales with the warehouse, not the worker. These lanes hold
no dataset in the worker, so run admission does not meter their own batch (a comparison check
still is, because its two sides are read into the worker on every datasource).

### Snowflake

Live on an XSMALL warehouse, the 2 GiB rig, the standard suite plus volume and freshness
monitors:

| Rows | Wall (trigger → terminal) | Checks | Worker memory |
|---|---|---|---|
| 1.2M | 12.2 s | 6 + volume, pass | < 50 MB delta |
| 50M | 12.1 s (repeat 12.1 s) | 7/7 pass | 923 → 926 MiB |
| 100M | 16.2 s | 7/7 pass | flat (≤ +2 MiB) |
| 200M | 16.2 s | 7/7 pass | flat (≤ +2 MiB) |

About 167× more rows bought about 4 s of wall clock, which is GX orchestration and connection
setup, not the scan. Generating the 350M+ rows and running the whole campaign cost about 0.46
Snowflake credits.

The same through the regression harness, read-only against Snowflake's TPC-H sample share
(`LINEITEM` at scale factors 1 and 10), development machine, medians of 3:

| Rows | Checks | Run wall | Worker peak RSS | Statements | Rows returned to the worker |
|---|---|---|---|---|---|
| 6,001,215 | 5/5 pass | 5.2 s | 378 MiB | 13 | 28 |
| 59,986,052 | 5/5 pass | 5.6 s | 383 MiB | 13 | 28 |

Ten times the rows costs 0.4 s and 5 MiB, and the same 28 rows come back. Peak RSS is the empty
process baseline with GX and the connector loaded.

**Column profiler** (count, nulls, distinct, min, max, top-10). Four columns on the 2 GiB rig:

| Rows | Cold | Warm repeat |
|---|---|---|
| 1.2M | 2.6 s | — |
| 50M | 15.7 s | 2.9 s |
| 200M | 24.6 s | 2.5 s |

The warm numbers are Snowflake's result cache; the app adds about 2.5 s of fixed overhead. Sixteen
columns of the 6M-row TPC-H table take 2.8 s in 2 statements, at 383 MiB.

### Unity Catalog, pushed down

The audited expectation types run on the Databricks SQL warehouse by default
(`UC_SQL_PUSHDOWN=true`). There are 21 of them, including not-null, unique, between, in-set,
length, regex, row count, the column-pair and multicolumn types, and the distinct-value set
types. Custom SQL (`unexpected_rows_expectation`) always runs on the SQL warehouse, because GX
has no pandas implementation of it. A new type defaults to pushdown once it has been verified
against a live warehouse.

Live, Databricks Free Edition serverless SQL warehouse, the 2 GiB rig:

| Rows | Checks | Outcome | Wall | Worker peak | Over idle baseline |
|---|---|---|---|---|---|
| 1M | 5 pushdown | 5/5 pass | 17.7 s | 935 MiB | +15 MiB |
| 2M | 5 pushdown | 5/5 pass | 16.6 s | 942 MiB | +22 MiB |
| 50M | 5 pushdown | 5/5 pass | 20.2 s | 968 MiB | +48 MiB |
| 100M | 5 pushdown + 1 custom SQL | 6/6 pass | 26.9 s | 962 MiB | +2 MiB |
| 200M | 5 pushdown + 1 custom SQL | 6/6 pass | 37.1 s | 968 MiB | +8 MiB |

A 200× increase in rows moved worker memory by about 35 MiB. 200M is where the campaign stopped,
not a ceiling; nothing in the mechanism suggests a worker-side limit higher up, but it was not
tested. Wall clock is dominated by fixed orchestration and connection overhead once the warehouse
is warm. The frame-lane comparison on the same tables is in
[Pushdown against the frame](#pushdown-against-the-frame).

### Engine-generic SQL datasources

PostgreSQL, MySQL/MariaDB, Trino, SQL Server, Athena, Redshift and BigQuery use the same
pushdown model and bypass admission the same way. No scale campaign for them is recorded here.

### Failing rows on the SQL lanes

Every SQL lane runs GX's `SUMMARY` result format with `partial_unexpected_count` set to the sample
cap, which puts a `LIMIT` on both the failing-values and the failing-locator queries. The row
sample GX also sends carries `LIMIT 200` in SQL. Measured on both warehouses with a widely-failing
check: 400,000 failing rows produced → 200 returned on Unity Catalog, and 34,680 → 200 on
Snowflake, with the failing-row count unchanged. SQL Server keeps GX's client-side bound only,
because T-SQL rejects an `ORDER BY` inside a derived table. A custom-SQL check's `COUNT` is the
user's own statement, so its warehouse cost is theirs.

`expect_column_distinct_values_to_contain_set` asks only for the distinct values that are in the
expected set (`SELECT DISTINCT col … WHERE col IN (:set)`), so its fetch is bounded by the set, not
the column's cardinality. GX's own SQL provider fetched the column's whole distinct set and found
the missing values in the worker: on PostgreSQL, a column of 2M distinct 32-character values added
608 MiB to the worker, on a lane that run admission prices at nothing. DataQ overrides it on every
SQL lane, the Snowflake and Unity Catalog pushdown lanes included.
`expect_column_distinct_values_to_be_in_set` already pushed its `NOT IN` down.

### Column listing and profiling share one login

Redaction-policy suggestion (the REST route, the MCP tool and the worker's auto-classify) and the
LLM prompt builders list a table's columns and then profile them. Both run inside one shared
connection per datasource. After a failed statement the connection is rolled back and probed
with `SELECT 1`; if it does not answer it is dropped and the next call logs in again. The probe
is needed because the Snowflake and Databricks dialects never mark a dropped session invalid.

Live on a warm Unity Catalog SQL warehouse, a 7-column table:

| Path | Sessions opened | Wall (run 1 / run 2) |
|---|---|---|
| Two connections (list, then profile) | 2 | 9.85 s / 4.20–4.48 s |
| `suggest_policy_for_target` | 1 | 2.82–3.20 s |
| The LLM prompt shape (`top_n=0` profile) | 1 | 2.27–2.58 s |

The gap is the second session's open, about 1.5 s. Snowflake's `QUERY_HISTORY` showed the same: 2
sessions with two connections, 1 shared.

## Full-load flat files

ADLS Gen2, S3 (and S3-compatible stores) and GCS share one flat-file runner. A full read
downloads the object and parses it into a pandas frame in the worker, so memory scales with the
object. Sampling and the caps are what keep that bounded.

### How a full read fails

The ramp on the 2 GiB rig (pool of 4 at the time). "Fresh" is a freshly started worker, idling at
750–870 MiB; "warm" is one that had already run suites:

| Object | Status | Wall | Worker peak |
|---|---|---|---|
| CSV 1M rows (60 MB) | pass | 4.0 s | 1,186 MiB |
| CSV 2M (121 MB), warm | child killed | — | 1,671 MiB |
| CSV 2M, fresh | pass | 6.1 s | 1,211 MiB |
| CSV 5M (304 MB), fresh | child killed | — | 1,838 MiB |
| Parquet 1M (26 MB) | pass | 4.0 s | 1,295 MiB |
| Parquet 2M (53 MB) | pass | 6.0 s | 1,666 MiB |
| Parquet 5M (131 MB), warm | child killed | — | 1,915 MiB |
| Parquet 5M, fresh | pass | 8.1 s | 1,508 MiB |
| Parquet 10M (263 MB), fresh | container killed | — | worker restarted mid-run |

Two things this showed, and what answers each today:

- **The ceiling fell with worker uptime.** A prefork child does not hand pandas allocations back,
  so its baseline crept run over run (956 → 1,188 → 1,666 MiB at the start of three runs), and a
  file that passed on a fresh worker could be killed on a long-lived one. A child is now recycled,
  between tasks, once it passes `WORKER_MAX_MEMORY_PER_CHILD_KB`.
- **A killed run used to sit in `running`** for up to 60 minutes until the stuck-run reaper failed
  it, with no reason. Today the size probe refuses an over-cap object before the download, and a
  child that dies anyway marks its run `failed` at once with a memory-attributed reason. Tasks are
  acknowledged early, so a run that kills its child is not redelivered to a fresh one.

### Store bytes to worker memory

Run admission turns a flat file's size probe into a memory estimate with a per-format factor.
The CSV and Parquet factors come from a 5M-row object run through the real `FlatFileCheckRunner`
with the store pointed at a local file. Peak memory is the child's own `ru_maxrss`; the floor
(interpreter, GX and pyarrow, measured on a refused run that loads nothing) is 329 MiB.

| Object | Mode | Outcome | Wall | Peak RSS | Over the floor |
|---|---|---|---|---|---|
| CSV 249 MB | full, cap off | 5/5 pass | 4.26 s | 2,210 MiB | +1,881 MiB |
| CSV 249 MB | full, cap on | refused | 0.00 s | 329 MiB | +0 |
| CSV 249 MB | `head`, 100k rows | 5/5 pass, sampled | 0.15 s | 411 MiB | +82 MiB |
| CSV 249 MB | `random`, 100k rows | 5/5 pass, sampled | 1.98 s | 550 MiB | +221 MiB |
| Parquet 114 MB | full, cap off | 5/5 pass | 2.11 s | 1,290 MiB | +961 MiB |
| Parquet 114 MB | full, cap on | 5/5 pass (under the cap) | 2.07 s | 1,278 MiB | +949 MiB |
| Parquet 114 MB | `head`, 100k rows | 5/5 pass, sampled | 0.10 s | 405 MiB | +76 MiB |
| Parquet 114 MB | `random`, 100k rows | 5/5 pass, sampled | 0.18 s | 468 MiB | +139 MiB |

1,881 MiB over a 249 MB CSV is about 7.9× the object; 961 MiB over a 114 MB Parquet file is
about 8.8×. Those set `RUN_ADMISSION_EXPANSION_CSV=8` and `RUN_ADMISSION_EXPANSION_PARQUET=9`.

**JSON** was measured with the regression harness's slope method on the 2 GiB rig: JSON Lines
expands 3.73× per byte against CSV's 4.91× on the same rig, a ratio of 0.76. JSON text is about
2.4× the size of a CSV with the same rows, so it costs more per row and less per byte.
0.76 × the shipped CSV factor of 8 is 6.08, rounded up to `RUN_ADMISSION_EXPANSION_JSON=6.5`. A
file's factor follows the reader's own format decision, so a `.jsonl` or `.pq` path is priced as
what it becomes in memory.

### The caps, and why they are where they are

`RUN_MAX_SCAN_BYTES = 128 MiB` is checked by a one-call size probe before the download. An
over-cap object ends the run `failed` with a message naming the file, both numbers and the knob.

- **The first draft was 256 MiB and was wrong.** The 249 MB CSV above passes a 256 MiB cap and
  still peaks at 2,210 MiB, over the whole worker before its own baseline.
- **128 MiB sits on the measured pass/fail boundary.** At ~8–9× expansion a full read lands near
  1.2–1.3 GiB. It admits every rung measured to pass (121 MB CSV, 131 MB Parquet) and refuses
  every rung measured to die (263 MB Parquet, 304 MB CSV). A 114 MB Parquet file is under the cap
  and peaks at 1,278 MiB: that is the boundary, not a miss.
- A deployment on a smaller worker should lower it; one on a larger worker can raise it. `0`
  disables the cap and the probe. A sampled run bypasses it, because the sample bounds the read.
- The same setting bounds the CSV head read's growing window (the column profiler and a sampled
  run's head read). No window is requested larger than the cap, so a cap that is a power-of-two
  multiple of 1 MiB keeps every byte usable.

`RUN_MAX_SCAN_ROWS = 1,500,000` is a row cap because a warehouse `COUNT(*)` is exact and cheap,
where counting a CSV's rows would cost the scan being avoided. It came from the original Unity
Catalog frame read: 1M rows passed at 1,681 MiB (about 925 MiB over the worker's idle baseline)
and 2M killed the child within seconds. For flat files it bounds the size of a sample.

### Sampling

A run target can declare `sampling` (`head` or `random`, with a row count and seed) on flat-file
and Unity Catalog targets. The verdict then covers a sample, and the result records that it does:
`head` reports `total_rows: null` because it stopped reading, and `random` reports the population
it walked.

From the regression baseline (development machine, medians of 5, floor ~370 MiB with a 100k-row
frame). The 25-check suite has 8 checks that fail widely. Its `full` rows were measured before
[failing rows were bounded](#failing-checks-on-the-frame-lanes) and are now lower:

| Object | Rows | Mode | Wall, 5 checks | Peak RSS | Wall, 25 checks (8 failing) | Peak RSS |
|---|---|---|---|---|---|---|
| CSV | 100k (4.6 MB) | full | 0.09 s | 392 MiB | 0.29 s | 410 MiB |
| CSV | 1M (48 MB) | full | 0.64 s | 754 MiB | 1.54 s | 990 MiB |
| CSV | 5M (245 MB) | full | 4.26 s | 2,109 MiB | 8.74 s | 2,563 MiB |
| CSV | 1M | `head` 100k | 0.15 s | 444 MiB | 0.35 s | 472 MiB |
| CSV | 5M | `head` 100k | 0.15 s | 463 MiB | 0.36 s | 483 MiB |
| CSV | 5M | `random` 100k | 1.73 s | 563 MiB | 2.00 s | 611 MiB |
| Parquet | 100k (2.4 MB) | full | 0.12 s | 369 MiB | 0.41 s | 391 MiB |
| Parquet | 1M (21 MB) | full | 0.48 s | 557 MiB | 2.23 s | 808 MiB |
| Parquet | 5M (105 MB) | full | 2.06 s | 1,274 MiB | 10.14 s | 1,858 MiB |
| Parquet | 1M | `head` 100k | 0.10 s | 401 MiB | 0.38 s | 409 MiB |
| Parquet | 5M | `head` 100k | 0.10 s | 406 MiB | 0.38 s | 432 MiB |
| Parquet | 5M | `random` 100k | 0.18 s | 501 MiB | 0.46 s | 512 MiB |

- **Throughput is flat in row count.** All-passing, the runner sustains 1.2–2.5M rows/s at every
  tier.
- **Sampling removes the volume axis.** `head` costs the same at 1M and 5M rows, because it stops
  reading.
- **CSV `random` is the one sampled path that still scales with the object.** It streams the whole
  file once to draw uniformly (a reservoir draw that samples and counts in the same pass). Parquet
  reads its row count from the footer, so its `random` costs little more than `head`.

Pushdown remains strictly better where it exists, so Snowflake and the engine-generic SQL
datasources do not accept a `sampling` block at all: a sampled verdict there would be a worse
answer for no saving. Comparison sources cannot be sampled, by decision: two independent
draws from two large sides share almost no keys and would report everything as a mismatch (see
[ADR 0015's amendment](../adr/0015-two-connection-comparison-check-model.md#amendment-2026-09-16-comparison-sources-do-not-support-sampling)).
`COMPARISON_MAX_ROWS` and a query filter on the source are the alternatives.

### What each mode asks the store for

Deterministic, and therefore gated by the regression budget:

| Object | Mode | Bytes read | Store calls |
|---|---|---|---|
| CSV 5M (245 MB) | full | 245,055,978 | 1 |
| CSV 5M | `head` 100k | 8,388,608 | 6 |
| CSV 5M | `random` 100k | 245,055,978 | 32 |
| Parquet 5M (105 MB) | full | 104,861,528 | 1 |
| Parquet 5M | `head` 100k | 31,920,512 | 4 |
| Parquet 5M | `random` 100k | 104,985,982 | 9 |

The sampled readers fetch as little as their result needs:

- The CSV `random` draw reads the object once. Counting first and then taking the drawn rows used
  to read it twice (500 MB fetched for a 250 MB file, now 250 MB).
- The growing `head` window fetches only the new bytes on each step, not the whole prefix again.
- The delimiter sniff reads the stream's own first chunk, so it costs no request.
- One store client serves a whole logical read, seeded with the file metadata the runner already
  fetched, so a run with checks and monitors asks for the object's metadata once.

### Failing checks on the frame lanes

The frame lanes (flat file, Iceberg, the Unity Catalog frame) run GX's `SUMMARY` result format
with a partial-unexpected count of 5,000, the deepest any reader of that list needs (the
value-signal summary scans the first 5,000 failing rows). Before that, `COMPLETE` made GX build a
locator entry for every failing row: a check failing on 1M of 1M rows cost 12.40 s and 1,525 MiB
against 0.55 s and 751 MiB for the same suite passing, and the 5M-row case peaked at 5.4 GiB. The
table above is the bounded capture.

DataQ also bounds what GX builds on the way to that list. For each failing check GX would copy every
failing row of the whole frame, list every failing index before slicing it, and render a string that
names every failing row, which nothing in DataQ reads. The string is turned off, and GX's failing-row
metrics receive only the first 5,000 failing rows (`gx_frame_metrics.py`). The results are the same
as GX's own. A frame whose row labels repeat keeps GX's path, because a label cannot select one row
there.

A widely-failing suite now peaks where a passing one does. On the 2 GiB rig, peak RSS of the run's
process on an object just under the scan cap:

| Object | 5 checks, all passing | 25 checks, 8 failing widely | Before the bound |
|---|---|---|---|
| CSV, 2.6M rows (126 MB) | 752 MiB | 755 MiB | 1,208 MiB |
| CSV, identifier column set | | 764 MiB | not measured |
| Parquet, 6M rows (126 MB) | 1,121 MiB | 1,151 MiB | 1,960 MiB |
| Parquet, identifier column set | | 1,148 MiB | killed at 2 GiB |

A second worker child that has run anything still holds its own ~370 MiB, which now fits beside an
at-the-cap read on a 2 GiB worker with `WORKER_CONCURRENCY=2`.

GX compares a value range vectorized only on numpy columns, so on an Arrow-typed frame it compared
one cell at a time: about 1 s and 320 MiB per check at 6M rows. DataQ hands Arrow integer and float
columns with numeric bounds to GX's own vectorized comparison, with the same verdicts. The 25-check
Parquet suite above now takes 1.1 s, not 9.3 s, and peaks at 1,053 MiB; the 5 passing checks peak at
1,019 MiB, most of it the frame itself.

An `observed_value` that is itself a list is capped when DataQ stores it, but GX builds the whole
list first.

GX also fingerprints every pandas batch under 1 GB by hashing the whole frame. DataQ never reads
that fingerprint and turns it off on every frame lane (see
[Width and the frame cap](#width-and-the-frame-cap) for what it cost).

### Monitors on flat files

Volume counts rows with a streamed walk (range reads, no download) unless another monitor in the
suite needs the frame anyway. Arrival-time freshness reads the object's metadata only.
Column-freshness and aggregate monitors read every row. On Parquet they read only the columns the
suite's monitors name: the footer and those columns' chunks, fetched with range reads, with no
download. On a 1,000,000-row, 8-column Parquet file (56 MiB), one aggregate monitor peaks at 31 MiB
over the process's baseline, against 486 MiB when it read every column. The scan-size cap still
weighs the whole object, not the columns read. CSV and JSON are still downloaded and parsed whole:
projecting a CSV parse would stop pandas rejecting a row with too many fields, which the checks on
the same file refuse.

### Batch resolution and the profiler

**Latest-batch resolution** (listing, regex and rank) against a list-backed store:

| Object keys | Wall |
|---|---|
| 1,000 | 0.4 ms |
| 10,000 | 3.3 ms |
| 100,000 | 33.7 ms |

Linear at about 3M keys/s, with no knee below the 500,000-object hard refusal. This is DataQ's
own work on the keys; the store's paging latency, the real cost of a 100k-object listing on S3 or
ADLS, is not measured.

**The column profiler** samples the first 100k rows. On a 200,000-row wide table, profiling every
column:

| Object | Columns | Wall | Peak RSS | Bytes read | Store calls |
|---|---|---|---|---|---|
| CSV (39 MB) | 50 | 0.14 s | 510 MiB | 23,424,942 | 3 |
| CSV (156 MB) | 200 | 0.52 s | 903 MiB | 90,637,164 | 3 |
| Parquet (13 MB) | 50 | 0.10 s | 427 MiB | 12,828,601 | 3 |
| Parquet (51 MB) | 200 | 0.38 s | 625 MiB | 51,211,169 | 5 |

The CSV path shares the sampled run's bounded head read. Its window grows by a projection from
the bytes per row the first window reveals rather than by blind doubling, so the 200-column case
reaches its sample in 3 calls (doubling took 9). Against downloading the whole object it reads
42% fewer bytes at about the same peak; against blind doubling it is half the peak (903 against
1,847 MiB) and 2.4× faster. The Parquet path projects columns and streams range requests.

## Unity Catalog

### Which lane a check takes

| Lane | What runs on it | Worker memory |
|---|---|---|
| SQL pushdown | the 21 audited expectation types, when `UC_SQL_PUSHDOWN=true` (the default) | flat |
| SQL batch | custom SQL, always | flat |
| Frame | every other expectation type (for example `expect_column_values_to_be_of_type`, which compares pandas dtypes), every non-custom-SQL check of a sampled suite, and every non-custom-SQL check when `UC_SQL_PUSHDOWN=false` | the frame |

The frame lane fetches through the connector's Arrow interface and converts to the same dtypes
`pd.read_sql_table` produced. BINARY and nested columns keep their native values.

### Pushdown against the frame

Live, read-only against `samples.tpch.part` (exactly 1,000,000 rows, 9 columns, six of them
strings), the same table and suite on both lanes, serverless Starter warehouse, warm. Medians of
3 on the development machine plus one run of each on the 2 GiB rig:

| Lane | Checks | Run wall | Worker peak RSS (dev / 2 GiB rig) | Statements at capture | Rows in the worker |
|---|---|---|---|---|---|
| SQL pushdown | 5/5 pass | 12.0 s | 368 / 359 MiB | 17 | 0 |
| Frame (`UC_SQL_PUSHDOWN=false`) | 5/5 pass | 26–36 s | 2,021 / 1,689 MiB | 9 | 1,000,000 |

This frame number was taken on the original `pd.read_sql_table` read; the Arrow read below costs
much less. On the 6-column standard table, the isolated comparison on fresh workers (2 GiB rig)
was +15 MiB over the idle baseline pushed down against +824 MiB on the frame, and with pushdown
off a 2M-row table was refused by the row cap in 1.7 s. Pushdown issues more statements because
the warehouse evaluates each metric, and still finishes in under half the frame's wall time. The
frame's wall clock was bimodal (26.1–27.2 s and 32.3–36.4 s) while its peak stayed within 16 MiB,
so the spread was the warehouse's fetch path. The Databricks driver reports no `rowcount`, so the
harness records result rows as unknown rather than zero.

The 1M-row run was repeated in December 2026 on the development machine, with the Arrow read,
against a 1M-row table of the workspace's own rather than `samples.tpch.part`. Five checks
passed on both lanes. Pushed down: 13–14 s, worker peak RSS about 390 MiB. Frame: 24–25 s, about
800 MiB. The frame's peak is less than half the 2,021 MiB above, taken on the original
`pd.read_sql_table` read, but the table is not the same one, so the two do not compare exactly.

### Width and the frame cap

The row cap is width-blind: the 6-column table cost about 860 B/row on the original read and the
9-column one about 1,390. So before reading, the runner estimates the frame's resident bytes from
the column types and refuses it if the estimate exceeds `RUN_MAX_FRAME_BYTES` (1.25 GiB). Run
admission reserves the same estimate.

Measured on the 2 GiB rig over `samples.tpch` views: peak RSS over the process baseline, whole GX
run included, one process per view. The pure-type views are 8 columns × 400k rows:

| View | Original read, B/row | Arrow read, B/row | Arrow read, fingerprint off (current), B/row |
|---|---|---|---|
| 8 × BIGINT | 1,111 | 311 | 292 |
| 8 × DECIMAL(18,2) | 2,119 | 355 | 443 |
| 8 × STRING, ~19 chars | 1,583 | 980 | 699 |
| 4 × STRING, ~160 chars | 2,058 | 1,999 | 1,347 |
| `o_comment` (49 chars, unique) + 2 × BIGINT | — | 804 | 250 |
| `o_clerk` + 2 × BIGINT | — | 226 | 131 |
| lineitem (16 cols) | 2,196 | 928 | 752 |
| orders (9 cols) | 1,372 | 1,039 | 508 |
| part (9 cols) | 1,619 | 926 | 455 |

The original read built a Python object per cell, so even 8 BIGINT columns (64 B/row once read)
peaked at 1,111 B/row. With the Arrow read, most of the remaining text cost turned out to be GX's
whole-frame fingerprint: checks on two integer columns peaked at 626 B/row when the table also
held a unique 49-character column and at 74 B/row without it. DECIMAL is the one shape that rose
once the fingerprint was off; its float cast now sets the peak. A 1M-row lineitem view that was
killed on the original read completes at a 1,185 MiB peak. Costs are linear in rows.

The model fitted to the current column (per cell):

| Column type | Priced at |
|---|---|
| fixed-width (integer, float, date, timestamp) | 44 B |
| DECIMAL | 62 B |
| BOOLEAN | 14 B |
| text and any other type | 42 B + 3 × the sampled mean length |
| LIST, MAP, STRUCT | 170 B + 6.5 × the sampled mean printed length |

Across the 15 measured views the estimate reads 1.11–1.58× the measurement and never under.
Nested cells stay native Python objects in the frame: two nested views measured about
142 + 5.3 × the printed length per cell, priced with 1.2× headroom.

**Mean lengths come from two places.** A `LIMIT 1000` head reads the first files, so a table whose
later loads hold longer text would be priced from the short ones. When the head fills its limit
and the table has variable-width columns, the probe also runs one aggregate over a Bernoulli
`TABLESAMPLE` draw of about 10,000 rows, and each column takes the longer of the two means. The
draw has no `LIMIT`, because with one the warehouse kept the files it read first. Live, result
cache off, against the same model evaluated at each table's exact mean lengths:

| Table | Rows | Head only | Head + draw | Probe time, head only | Head + draw |
|---|---|---|---|---|---|
| Skewed: 20k 5-char rows, then 20k 2,000-char | 40,000 | 0.04× | 0.99× | 1.35 s | 2.38 s |
| The same as a view with ARRAY / MAP / STRUCT | 40,000 | 0.04× | 0.99× | 1.37 s | 2.57 s |
| `samples.tpch.lineitem` | 29,999,795 | 1.00× | 1.00× | 2.49 s | 3.81 s |
| `samples.tpch.orders` | 7,500,000 | 1.01× | 1.01× | 1.50 s | 2.46 s |
| `samples.tpch.part` | 1,000,000 | 1.00× | 1.00× | 1.52 s | 2.50 s |
| `samples.tpch.customer` | 750,000 | 1.00× | 1.00× | 3.75 s | 3.68 s |

The draw adds about a second per probe; Bernoulli sampling still scans the variable-width columns
in full. A sampled suite's probe also counts the table, about half a second more.

**Admission for a frame suite** uses the runner's own probes: rows (or the sample's rows) × the
estimated bytes per row. A frame the runner would refuse reserves nothing, and a 10k-row frame
reserves a few MiB rather than the whole cap. A probe that fails (a waking warehouse) reserves the
whole frame cap, since the runner's own probes may succeed moments later. A deferred run carries
its estimate, so a re-queue does not probe again.

## Apache Iceberg

The native Iceberg runner reads the table's whole current snapshot with `pyiceberg` into Arrow.
Freshness and volume monitors answer from snapshot metadata and stay cheap at every size tested.

### The row cap

`RUN_MAX_SCAN_ROWS_ICEBERG` defaults to twice `RUN_MAX_SCAN_ROWS`: 3,000,000 rows, lowered or
disabled with the shared cap unless set on its own. The probe plans the scan's files and sums
their manifest record counts, so it never reads data, and it refuses an over-cap read before
`to_arrow()` on the expectation path and on both monitor fallbacks. It is deliberately not the
scan's own `count()`, which materialises a merge-on-read task in full to count it.

The curve on the 2 GiB rig (real `IcebergCheckRunner`, five expectations, one fresh process per
rung, a local SQL-catalog table of the standard shape):

| Rows | Peak RSS | Wall |
|---|---|---|
| 1M | 541 MiB | 1.9 s |
| 2M | 697 MiB | 2.4 s |
| 3M | 845 MiB | 2.9 s |
| 4M | 940 MiB | 3.4 s |
| 5M | 1,065 MiB | 3.8 s |

No rung died. The read is linear, about 130 MiB per million rows on a ~410 MiB process baseline
for this narrow schema. A deployed worker is in a different position: it idled near 1 GiB before
reading anything, and the wider table of the deployed campaign cost about 190 MiB per million
(1,218 MiB at 1M, 1,408 MiB at 2M, the replica killed at 5M). Both agree on the ceiling:
(2,048 − ~1,030) / 190 ≈ 5.3M rows. 3M projects to about 1,600 MiB on a deployed worker, about
450 MiB of margin for a wider table or a concurrent sibling, and still admits the 2M rung measured
to work. Sharing Unity Catalog's 1.5M cap would have refused it.

Live against a SQL catalog on Postgres with an ADLS Gen2 warehouse (the production shape of the
connection), a 1M-row table of the standard shape, development machine, medians of 3:

| Rows | Checks | Run wall | Worker peak RSS | Statements | Rows in the worker |
|---|---|---|---|---|---|
| 1,000,000 | 5/5 pass | 13.5 s (12.6–15.2) | 569 MiB | 3 | 1,000,000 |

Memory matches the local curve (541 MiB at 1M): reading the data files from ADLS adds wall clock,
not memory. The three statements are the catalog's metadata lookups.

### The frame cap

The row cap was set from the narrow curve and does not weigh width. A table of 2 `int64` keys and
8 × 100-character labels peaks at 862 MiB over the process baseline at 500k rows and 1,428 MiB at
1M, about 1.1 KB a row, so it outgrows a 2 GiB worker near 1.5M rows, half the row cap.

So before the read, the runner also prices the snapshot with the
[admission estimate](#admission-estimate) and refuses it when the estimate exceeds
`RUN_MAX_FRAME_BYTES` (1.25 GiB), the cap the Unity Catalog frame lane uses. Both lanes bound
the same quantity, a read's peak over the process baseline, so one setting serves both. The
probe reads the same width sample admission reads, and none at all for a table whose columns are
all fixed-width. The row cap answers first, so a table over both reads no sample. `0` disables
the frame cap; with both caps at `0` there is no probe. Admission reserves nothing for a suite
whose expectations the frame cap refuses: they run first, and the refusal fails the run.

Only the full read is capped by width. A freshness or aggregate fallback reads one column and a
volume fallback counts rows, so pricing them at the whole table's width would refuse scans that
fit; the row cap still guards them.

The estimate reads 1.07–2.14× the measured peak, highest on dictionary-encoded text, so the cap
refuses some tables measured to pass on the rig. Of the measured tables below, it refuses the
8 × 100-character labels at 500k rows (estimated 1,431 MiB, measured 862) and at 1M (2,723 and
1,428), and the 20 × 10-character labels at 1M (1,372 and 733). The 1M-row label table peaked
about 200 MiB under the rig's limit and would not fit a deployed worker that idles near 1 GiB.
The standard shape is estimated at 586 MiB at the 3M-row cap, so for narrow tables the row cap
still binds first.

### Sampled reads

A sampled Iceberg suite reads its sample one data file at a time, in plan order: `head` stops
once it has its rows, and `random` keeps a uniform reservoir over one pass of every file. The
table's own batch reader (`to_arrow_batch_reader()`) is not used, because it hands every file to
pyiceberg's thread pool at once: a consumer slower than the reads holds the snapshot, and a
`random` draw through it peaked at the full read's memory. Each file still decodes whole before
its first batch is yielded, so the read holds the sample plus one file. The sample cap
(`RUN_MAX_SCAN_ROWS`) bounds the sample, and the frame cap prices it as the sample's rows plus
the largest data file's rows, at the snapshot's bytes per row. The row cap does not apply:
sampling is what its refusal advises. Monitors are never sampled.

Development machine, local `file://` warehouse, 2M rows of an integer and four 80-character
strings; peak RSS over a baseline with Great Expectations already imported, 100k-row sample:

| Data files | Full `to_arrow()` | `random` via the batch reader | `head` | `random` | Frame-cap estimate |
|---|---|---|---|---|---|
| 20 × 100k rows | 1,104 MiB | 1,101 MiB | 161 MiB | 235 MiB | 352 MiB |
| 2 × 1M rows | 1,865 MiB | n/a | 884–936 MiB | 1,159–1,172 MiB | 1,308 MiB |

A `random` sample over files of a million rows each costs most of a full read, since the largest
file dominates; table maintenance that writes smaller files makes sampling cheap. An early build
held the previous file's last batch while the next file decoded, which kept two files resident
(1,503–1,645 MiB on the 2 × 1M table, over the estimate); the reader and the reservoir now drop
it first.

### Admission estimate

An Iceberg run reserves:

> 140 MiB + planned rows × the per-row cost of the table's Arrow schema

The row count comes from the same manifest plan the row cap reads. Fixed-width columns are priced
from the schema alone: 8 B per boolean cell, 14 B per integer, float or temporal cell of 32 bits
or fewer, 26 B at 64 bits, 34 B per decimal. Strings, binary and nested columns cost
8 B + 3 × their mean Arrow size per cell.

A sampled suite reserves the same per-row cost for the sample's rows plus the largest data
file's rows ([sampled reads](#sampled-reads)), or the whole read when an aggregate monitor, or a monitor
whose metadata answer needs a scan, will read the snapshot after it. A sample the sample cap or
the frame cap refuses reserves nothing.

That size has to be sampled, because no metadata records it. The manifests carry on-disk sizes and
bounds truncated to 16 characters, and the Parquet footer's "uncompressed" size is still the
dictionary-encoded size: a dictionary-encoded column of 20 distinct 100-character labels is about
160 KB per 250k rows on disk and 26 MiB decoded. So the estimate reads the first 1,000 rows of a
few data files straight from Parquet, one column at a time: the first planned file, the largest,
the one with the most on-disk bytes per row, and up to three more that the manifests' column
bounds point at (below). Each column is priced at the widest file's mean. Columns match by field
id, or by name in a file written without ids.

- A `pyiceberg` scan with a row limit was rejected: it applies the limit after reading whole
  files, and sampling a long-text table that way peaked at 0.9 GiB before the run had reserved
  anything. Read directly, the sample never peaked above 22 MiB or took more than 123 ms, locally
  or over S3.
- A column no sampled file holds, or a file that cannot be sampled, is priced at 128 Arrow bytes
  per cell (a 100-character string). A failed read logs `iceberg_width_sample_failed` and still
  reserves. A table whose columns are all fixed-width reads no data.
- A table over the row cap reserves nothing, because the cap refuses it before any read; so does a
  table with no snapshot, and an expectation suite over the [frame cap](#the-frame-cap).
- A suite of freshness and volume monitors reserves nothing (`run_admission_iceberg_metadata_only`),
  unless the snapshot cannot prove there are no row-level deletes. Then the volume monitor falls
  back to a materialising count, which is reserved like a full read and logged as
  `run_admission_iceberg_monitor_fallback`.

On a 20-file, 400k-row table where 3 files hold 1,200-character text and the head file holds 8,
reading only the head file priced the table at 0.61× its decoded size; the three-file sample
prices it at 17.1×, in 19.7 ms. Equal files resolve to one file and cost nothing extra. The skewed
case over-reserves, which defers a run but never refuses one.

**Files the size picks cannot see.** A file of long dictionary-encoded text is small on disk, so
it is neither the largest nor the widest. At its worst, the three files picked by size and order
hold short text in a column that every other file fills with long labels. For 8 such columns
(4 random characters in the picked files, 100-character labels from 20 values elsewhere) and 2
integer keys, a 1M-row table was estimated at 525 MiB, against the 1,428 MiB measured for the
same table with long labels in every file (0.37×).

The manifests do carry a signal: each file's lower and upper bound per column, truncated to 16
bytes, and its on-disk bytes per column. For each text column the sample also considers the files
whose bound is that column's longest, and among them the most compressed per value, which is
where dictionary-encoded long text sits. It reads that file unless an already-picked file has a
bound as long and is no more than twice as large per value. Equal files add nothing, and the
extra files are capped at three, however many columns point elsewhere. On the worst case above
(20 files, 50k rows each):

| Picked files hold | Files read, before → after | Estimate at 1M rows, before → after | Sample time, before → after |
|---|---|---|---|
| 4 random characters (bounds shorter than the labels') | 2 → 3 | 525 → 2,723 MiB (0.37× → 1.91×) | 17 → 19 ms |
| 20 random characters (bounds as long; told apart by compression) | 2 → 3 | 891 → 2,723 MiB (0.62× → 1.91×) | 27 → 28 ms |

Development machine, local `file://` warehouse, medians of three fresh processes; the sample's
peak stayed under 10 MiB. Each extra file costs one more set of 1,000-row column reads, so the
worst case is twice the three-file sample.

What remains blind: a table written with column metrics off (`write.metadata.metrics.default`
`none` or `counts`) records no bounds, so only the size picks apply; text whose length differs
only beyond 16 characters, at similar compression, looks the same in the bounds; nested columns
keep their bounds on the leaves, not the column; and past three columns pointing at three
different files, the rest rely on the size picks. The [frame cap](#the-frame-cap) reads the same
sample, so it shares these limits.

**How the per-cell costs were measured.** On the 2 GiB rig, against a local SQLite catalog over a
`file://` warehouse, the real runner with five expectations (unique on one `int64` key, not-null
and between on another, not-null on two columns of the type under test). Each shape is 2 key
columns plus 8 columns of one type (4 for the 160-character text), at two row counts; the per-cell
cost is the slope between them with the key columns taken out:

| Type | Arrow B/cell | Measured B/cell | Priced at |
|---|---|---|---|
| boolean | — | 9.6 | 8 |
| int32 | — | 15.9 | 14 |
| date | — | 11.7 | 14 |
| int64 | — | 20.5 | 26 |
| double | — | 25.9 | 26 |
| timestamp | — | 28.6 | 26 |
| timestamptz | — | 23.7 | 26 |
| decimal(18,2) | — | 35.1 | 34 |
| string, 4 random chars | 12 | 23.8 | 44 |
| string, 20 random chars | 28 | 60.0 | 92 |
| string, 160 random chars | 168 | 502 | 512 |
| string, 8 chars, 20 distinct values | 16 | 19.5 | 56 |
| string, 32 chars, 20 distinct values | 40 | 62.5 | 128 |
| string, 100 chars, 20 distinct values | 108 | 143 | 332 |
| binary, 16 random bytes | 24 | 63.6 | 80 |
| list of 3 int64 | 32 | 48.4 | 104 |
| struct of int64 + double | 16 | 33.3 | 56 |

Incompressible text and binary cost 2–3× their Arrow size, because the compressed pages are held
while they decode; dictionary-encoded text costs 1.2–1.6×. The priced rate covers the
incompressible case, so dictionary-encoded columns are over-reserved. The prices and the 140 MiB
intercept were fitted together by a grid search that minimises the worst over-reservation while
keeping every measured run, and every shape extrapolated along its own slope to the 3M-row cap,
at least 3% over its measured peak. A few fixed-width prices sit just under their slope; the
intercept covers that up to the cap (1.10–1.27× over at 3M rows).

The estimate against every measured table (MiB, ratio to the measured peak):

| Table | Cols | Rows | Data files | Measured | Estimate |
|---|---|---|---|---|---|
| order lines (the curve) | 6 | 1M | 16.5 MiB | 181 | 289 (1.60×) |
| order lines | 6 | 2M | 33.0 MiB | 319 | 438 (1.37×) |
| order lines | 6 | 3M | 49.5 MiB | 481 | 586 (1.22×) |
| order lines | 6 | 4M | 66.0 MiB | 628 | 735 (1.17×) |
| order lines | 6 | 5M | 82.5 MiB | 740 | 884 (1.19×) |
| 10 × int64 | 10 | 1M | 64.6 MiB | 276 | 388 (1.41×) |
| 2 × int64 + 8 × int32 | 10 | 1M | 49.7 MiB | 206 | 296 (1.44×) |
| 2 × int64 + 8 × boolean | 10 | 1M | 4.5 MiB | 147 | 251 (1.70×) |
| 2 × int64 + 8 × decimal | 10 | 1M | 50.6 MiB | 345 | 449 (1.30×) |
| 8 × string, 4 random chars | 10 | 1M | 41.5 MiB | 421 | 525 (1.25×) |
| 8 × string, 20 random chars | 10 | 1M | 118.8 MiB | 717 | 891 (1.24×) |
| 8 × string, 8 chars, 20 values | 10 | 1M | 8.2 MiB | 330 | 617 (1.87×) |
| 8 × string, 32 chars, 20 values | 10 | 1M | 8.2 MiB | 616 | 1,166 (1.89×) |
| 8 × string, 100 chars, 20 values | 10 | 500k | 4.1 MiB | 862 | 1,431 (1.66×) |
| 8 × string, 100 chars, 20 values | 10 | 1M | 8.3 MiB | 1,428 | 2,723 (1.91×) |
| 4 × string, 160 random chars | 6 | 500k | 208.9 MiB | 994 | 1,141 (1.15×) |
| 8 × binary, 16 bytes | 10 | 1M | 138.6 MiB | 659 | 800 (1.21×) |
| 8 × list of 3 int64 | 10 | 500k | 16.1 MiB | 494 | 562 (1.14×) |
| 8 × struct | 10 | 1M | 86.0 MiB | 371 | 617 (1.66×) |
| 20 × string, 8 random chars | 22 | 1M | 140.8 MiB | 733 | 1,258 (1.72×) |
| 20 × string, 10 chars, 20 values | 22 | 1M | 15.2 MiB | 733 | 1,372 (1.87×) |
| 40 × string, 8 random chars | 42 | 500k | 139.0 MiB | 743 | 1,233 (1.66×) |

Across all 49 runs over 21 table shapes (every shape at both row counts, the whole curve, and four
repeats against a local MinIO warehouse), the estimate reads 1.07–2.14× the measured peak and
never under. A flat estimate from row count alone read 0.57–6.63× on the same tables. On MinIO,
peaks came within 5% of the `file://` warehouse, so object storage adds no memory of its own.

## Worker concurrency and run admission

### What overlapping runs want

The scan caps bound one run. A worker container runs several at once, one per prefork child.
Overlapping 1M-row CSV runs on the development machine:

| Overlapping 1M-row CSV runs | Sum of child peak RSS | Largest child | Wall |
|---|---|---|---|
| 2 | 1,485 MiB | 774 MiB | 3.03 s |
| 4 | 3,096 MiB | 802 MiB | 3.31 s |

Four overlapping runs want about 3.1 GiB of child resident memory; the worker container has
2 GiB in total. On the 2 GiB rig the same run measured 1,186 MiB per child, more than this
machine's figure. A schedule collision, or a manual run beside a scheduled one, could exhaust the
worker. Running beat as its own service protects the scheduler from that, not the runs.

### The decision: a pool of 2 and a memory budget

Neither change is enough alone, so both ship.

**The pool is 2, not 4.** At the measured per-child peak, four children do not fit a 2 GiB
container and two do not reliably either, so pool size alone was never the whole answer. A pool
of 1 would give up all parallelism for a bound the budget provides more cheaply. Celery's default
is the host's core count, not the container's, so the pool is pinned in the worker's own Celery
config from `WORKER_CONCURRENCY` and ships with the image.

On the 2 GiB rig's 1,186 MiB per 1M-row CSV child and a ~930 MiB idle worker:

| | Per-child peak × pool | Plus idle baseline | Against 2,048 MiB |
|---|---|---|---|
| Pool 4, no budget | 4,744 MiB | 5,674 MiB | 2.8× over |
| Pool 2, no budget | 2,372 MiB | 3,302 MiB | 1.6× over |
| Pool 2, budget 1 GiB | ≤ 1,024 MiB reserved | 1,954 MiB | fits |

### Run admission

Before a run reads anything, it claims its estimated resident cost from a budget held in Redis
and shared by one container's children, and releases it when it finishes. The estimate comes from
the size probe the read path already does:

| Datasource | Estimate |
|---|---|
| Flat file, full read | object size (clamped to `RUN_MAX_SCAN_BYTES`) × the format's expansion factor |
| Flat file, sampled | sample rows × `RUN_ADMISSION_ROW_BYTES`, with no probe |
| Flat file, batch target | `RUN_MAX_SCAN_BYTES` × the default factor, so the store is not listed twice |
| Unity Catalog frame | rows × estimated bytes per row, from the width probe |
| Iceberg | 140 MiB + planned rows × per-row Arrow cost |
| Pushdown lanes | nothing for the suite's own batch |
| Any comparison check | 2 × the largest comparison check's row cap (its `max_rows`, else `COMPARISON_MAX_ROWS`) × `RUN_ADMISSION_COMPARISON_ROW_BYTES`, added to the above |

The 1 GiB default is `RUN_MAX_SCAN_BYTES` × 8: it admits one at-the-cap CSV read and leaves the
second child for pushdown and smaller work. A 100k-row sample reserves about 390 MiB and a
comparison at the default row cap about 390 MiB, so either runs beside a full read of a CSV of up
to about 79 MiB. An at-the-cap Parquet read, a
batch target and a Unity Catalog frame near its cap all estimate above the whole budget, so they
run only when nothing else holds any. That is intended: their measured peaks (1,278 MiB for 5M
rows of Parquet, 1,681 MiB for the original 1M-row Unity Catalog frame) do not fit beside anything
on a 2 GiB worker either. Large reads are serialised, not refused.

- **Pressure never fails a run.** An over-budget run is re-queued, retrying every 15 s. Past
  `RUN_ADMISSION_MAX_WAIT_SECONDS` it proceeds anyway and logs `run_admission_timeout`. A run whose
  estimate exceeds the whole budget is admitted when nothing else holds any.
- **Waiting is visible as waiting.** The run stays `queued` with
  `queued_reason: awaiting_worker_memory`, so `/runs` does not show "running" for a run that has
  read nothing.
- **The budget fails open, and a dead child does not leak it.** An unreachable Redis admits and
  logs `run_admission_store_unavailable`. Every reservation is a lease, because an OOM kill never
  runs the release.
- **A size the store will not report** (or an uncapped batch target) is treated as unknown, not
  zero: the run may start only when nothing else holds budget.

### Row-shaped estimates

A sampled flat-file read and the two sides of a comparison are priced per row, because neither
probes the object, each at its own rate. On the 2 GiB rig, peak RSS over a warmed floor in the same process, 100k-row
samples from a 500k-row object, and two 100k-row Parquet sides joined on their key:

| Shape | CSV `head` | CSV `random` | Parquet `head` | Parquet `random` | JSONL `head` | JSONL `random` | Comparison, per side row |
|---|---|---|---|---|---|---|---|
| 6 columns (the standard shape) | 364 B | 1,026 B | 688 B | 932 B | 2,042 B | 2,749 B | 639 B |
| 20 columns: 10 int, 5 float, 5 × 20-char text | 658 B | 2,072 B | 2,433 B | 3,239 B | 1,856 B | 3,259 B | 1,512 B |
| 50 columns: 25 int, 25 × 30-char text | 2,497 B | 3,719 B | 4,929 B | 6,780 B | 2,788 B | 4,933 B | 3,215 B |

`random` costs more than `head` because it streams the whole object to draw the sample. The
sample default of 4,096 B and the comparison default of 2,048 B a side row cover every measured
shape up to 20 columns; the 50-column shape is under-priced by up to 1.7× and 1.6×, so a
deployment sampling or comparing wide tables should raise them. The single 1,024 B both used
before covered only the standard shape's CSV and Parquet samples.

## Database reads

All measured on PostgreSQL 16 against a scratch database seeded with `generate_series`, either by
`EXPLAIN (ANALYZE, BUFFERS)` over the statements the service layer compiles or through the
regression harness's `db_read` cases.

### List pages

`/runs` and `/pipeline_runs` page by `created_at DESC, id DESC`; `/incidents` pages by
`last_seen_at DESC, id DESC`, its most recent breach. Each has an index in exactly that order, so
page 1 is an ordered index scan that stops at the page. Without them, an unfiltered page 1 was a
parallel sequential scan plus a top-N sort (30.5 ms on `/runs` at 150,000 rows, against 0.08 ms
with the index).

Filter-leading composite indexes were built, measured and dropped. The ordering index alone turns
every filtered page 1 into an ordered index scan (0.02–0.13 ms), because the filters are not
selective enough to beat walking the order and skipping. A composite pays off only at a deep
offset on a filtered list (`?state=open` at offset 10k: 4.3 ms against 11.6 ms), a request no
product surface makes, and each would add write amplification on a high-write table.

Page 1 by table size (p50 / p95 in ms, regression harness, development machine):

| Service-layer read | 10k runs | 100k runs | 1M runs | Statements |
|---|---|---|---|---|
| `/runs` list (50) | 1.10 / 1.27 | 1.23 / 1.34 | 1.14 / 1.29 | 1 |
| `/runs` `X-Total-Count` | 1.04 / 1.35 | 6.10 / 7.90 | 22.20 / 23.66 | 1 |
| run detail (`list_results`) | 0.57 / 0.61 | 0.56 / 0.60 | 0.96 / 1.10 | 1 |
| `/incidents` list (100) | 2.08 / 2.29 | 2.19 / 2.54 | 2.24 / 2.46 | 1 |
| `/incidents` `X-Total-Count` | 1.35 / 1.43 | 5.88 / 6.10 | 7.02 / 7.16 | 1 |
| `/pipeline_runs` list (50) | 0.95 / 1.05 | 1.07 / 1.23 | 1.71 / 1.80 | 1 |
| `/pipeline_runs` `X-Total-Count` | 0.57 / 0.70 | 2.51 / 2.58 | 3.29 / 3.37 | 1 |

Every list read is flat in table size. The incident and pipeline-run counts stop growing only
because those tables are capped at 120k rows in the seed.

**Deep pages use a cursor.** `OFFSET` makes the database walk and discard every skipped index
entry. A cursor names the last row a client saw by the list's total order (timestamp, then id),
and the next page is `(timestamp, id) < cursor` on the same index: one descent at any depth. At
1,000,000 runs and 120,000 pipeline runs and incidents, page of 50, p50:

| Page | By `offset` | By cursor |
|---|---|---|
| `/runs`, first page | 0.7 ms | 0.8 ms |
| `/runs`, 10,000 deep | 3.1 ms | 1.1 ms |
| `/runs`, 90,000 deep | 15.7 ms | 0.9 ms |
| `/runs`, 500,000 deep | 79.0 ms | 1.1 ms |
| `/pipeline_runs`, 90,000 deep | 8.9 ms | 1.1 ms |
| `/incidents`, 90,000 deep | 10.9 ms | 1.4 ms |

Both return identical rows at every depth measured. A cursor page does not repeat the
`X-Total-Count` (the count is its own cost), so the saving holds end to end. Offset paging stays,
because the app's numbered pages need it and its first pages are as cheap. Two things a cursor can
miss: a row takes its timestamp when its transaction starts, so one that commits after a cursor
has passed its timestamp is not returned to that reader; and an incident's `last_seen_at` moves,
so a reader can miss an incident that jumps ahead of the cursor (it never sees one twice).

### The total count and suite visibility

`X-Total-Count` is an exact count, so it is linear in the matching rows: 22 ms on `/runs` at 1M
runs, against about 1 ms for the page. It is already an index-only scan with no heap fetches,
which is the floor for an exact count.

Every `/runs` and `/incidents` read, page and count, is scoped to the caller's accessible suites.
The predicate is `suite_id = ANY (ARRAY(SELECT id FROM suites WHERE …))`, which PostgreSQL
evaluates once as an InitPlan and uses as an index condition. The `IN (SELECT …)` form it replaced
was planned as a hash join against every candidate row and cost about twice as much (at 150,000
runs, the `/runs` count went 20.4 → 8.9 ms and page 90k 22.0 → 9.2 ms). For a workspace admin the
predicate is skipped: `suite_id` is a `NOT NULL` foreign key, so "every suite" excludes nothing.

At 150,000 runs and 120,000 incidents:

| Count (`X-Total-Count`) | ms |
|---|---|
| `/runs` unfiltered | 8.9 |
| `/runs` workspace admin | 8.7 |
| `/runs` `?status=failed` | 3.8 |
| `/runs` `?suite_id=` | 0.9 |
| `/incidents` unfiltered | 7.8 |
| `/incidents` workspace admin | 7.0 |
| `/incidents` `?state=open` | 3.6 |
| `/pipeline_runs` unfiltered (no suite scoping) | 6.8 |

Every combined-filter shape the filter helpers build improved as well (for example `/runs` with a
7-day window, 13.36 → 10.15 ms). The array form stays ahead as the accessible set grows:

| Accessible suites | `= ANY (ARRAY(…))` | `IN (SELECT …)` |
|---|---|---|
| 10 | 8.3 ms | 11.3 ms |
| 100 | 8.7 ms | 11.3 ms |
| 1,000 | 9.4 ms | 12.9 ms |
| 5,000 | 12.6 ms | 15.2 ms |
| 20,000 | 26.0 ms | 27.6 ms |

Rejected alternatives, each measured or reasoned:

- **One statement with `count(*) OVER ()`**: the window function consumes every matching row
  before `LIMIT`, which discards the ordering index (48.9 ms against 8.9 + 0.05 ms).
- **Counting only on the first page** of an offset list: the app reads the total on every fetch
  (the pagination control and the "loaded N of M" banner), so dropping it is a visible change.
- **An estimated count above a threshold**: a header named `X-Total-Count` that sometimes holds an
  estimate is a confident wrong answer.

### The dashboard summary

The summary is the first thing a user loads, and the one read that grows with history. It is 7
statements. The result-status histogram, its largest piece, reads `result_status_hourly`: result
counts per suite, UTC hour and status, over succeeded runs.

- **Always exact.** A run's results are added in the transaction that marks it `succeeded`. A run
  that is not in the table (history from before the table, a failed add) is counted from `results`
  by the reader, and a beat task adds such runs every five minutes in batches of 2,000. While more
  than 200 succeeded runs are missing, the reader counts from `results` alone.
- **Hourly buckets.** A window starts at a moment, not at midnight, so the two part-hours at its
  edges are counted from `results` through a btree on `created_at` (21 MB at 1M rows). Daily
  buckets left two edge days costing about 80 ms.
- **Writers keep it equal.** Deleting a check subtracts its results first, locking runs and buckets
  in the order every writer takes them. Cancelling a run, the reaper and the worker-loss path
  re-read the run under a row lock, so a run that just succeeded is not overwritten from a stale
  copy. A failed batch add falls back to adding runs one by one.
- **A daily reconcile repairs drift.** It recounts the last 48 hours from `results` and repairs any
  count that differs, logging `result_rollup_drift_repaired`. Detection is one read-only statement
  that locks nothing; a repair locks only the drifted counts and moves each by the difference, so a
  run that finishes during the repair keeps its results.

At 1,000,000 runs and 1,000,000 results, p50 of 15:

| | Counting from `results` | From the hourly table |
|---|---|---|
| The histogram statement, 7-day window | 128 ms | 8.5 ms |
| The histogram statement, 30-day window | 128 ms | 10 ms |
| `dashboard_summary`, 7-day window | 361 ms | 261 ms |
| `dashboard_summary`, 30-day window | 484 ms | 385 ms |

| Reconcile, 1,000,000 results in the 48-hour span | p50 |
|---|---|
| Nothing drifted (the daily run) | 65 ms |
| Every hour recounted, nothing drifted | 64 ms |
| 50 drifted counts found and repaired | 336 ms |

Backfilling 1,000,000 results (200,000 runs) took 14–20 s. The repair costs about five times the
detection because a writing statement runs without parallel workers. Both grow with the results
inside the span, not with the size of `results`.

What remains linear is the run count and mean-duration pass and the run trend, each in the
window's runs. The two windows the period-over-period deltas compare are read in one scan with a
`FILTER` per window (this took the statement count from 10 to 6 before the hourly table added
one). The histogram cannot be bounded from the `runs` side: a result is written during its run, so
a result inside the window can belong to a run that started before it. Covering indexes on
`results (created_at, run_id, status)` and `runs (suite_id, status, id)` were measured on the
counting form and gave about 2% (345 → 328 ms), not worth the write amplification on the two
tables every run writes.

### The latest run of each suite

The dashboard's per-suite performance, the asset view, connection scores, contract status and
three MCP tools start from "the newest run of each suite". It is one index descent per suite: for
each suite in scope, a correlated `ORDER BY created_at DESC, id DESC LIMIT 1` on the existing
`(suite_id, created_at DESC, id DESC)` index, then a primary-key read. The cost follows the number
of suites, not the workspace's history. At 1,000,000 runs across 10 suites, p50 of 15:

| | `DISTINCT ON (suite_id)` (walks every run) | One descent per suite |
|---|---|---|
| Latest run of each suite (full rows) | 293 ms | 1.7 ms |
| Dashboard per-suite performance | 103 ms | 3.5 ms |

The plan reads 73 buffers in all. A plan test fails if the statement goes back to reading every
run.

### Verifying the audit chain

`GET /admin/audit-events/verify`, the daily `verify_audit_chain` and `anchor_audit_chain_head`
tasks and an audit-event scrub all walk the hash chain back from its head. The walk reads rows
newest first, 500 at a time for each action class, by keyset on the existing
`(action_class, occurred_at)` index, and merges the two streams. It hashes each row as it reads
it and keeps only the row's id, hashes and any scrub claim.

Chain order is `occurred_at` order except where transactions overlapped: `occurred_at` is when a
transaction began, and the chain is in commit order. A row read before the walk wants it is held
until the walk reaches it, up to 5,000 rows. Past that, the walk looks the row it wants up by
hash, which is a full scan, since there is no index on `row_hash`. That costs time, never
memory. It happens only when one transaction writes more than 5,000 events, or when a
transaction stays open while more than 5,000 events commit around it. The anchor check reads
the published heads before the walk, so the walk records chain positions for those heads only.

The `audit_verify` cases seed a real chain with ~1 KB payloads, one config event in five, and
measure the walk. Peak Python memory (`tracemalloc`) and peak RSS of the verifying process:

| Rows | Python, a map of every link | Python, paged walk | RSS, map | RSS, paged walk | Wall time, paged walk |
|---|---|---|---|---|---|
| 10,000 | 10.5 MiB | 8.2 MiB | 202 MiB | 196 MiB | 1.5 s |
| 100,000 | 63 MiB | 8.3 MiB | 323 MiB | 206 MiB | 15 s |
| 1,000,000 | 571 MiB | 8.5 MiB | 1,371 MiB | 208 MiB | 153 s |

Memory no longer grows with the history; the ~196 MiB RSS floor is the interpreter and its
imports. The wall time is the hashing, about 6,500 rows a second, and is about 10% below the map's.
Statements grow with the rows, one page read per 500 (2,005 at a million), each an index range
scan of about 140 buffers. `audit_verify.10k` is in the CI budget (rows verified and
statements); the larger tiers run with `--tag full`.

## Scheduler dispatch and concurrent publish

### How a tick dispatches

Beat triggers `dispatch_due_schedules` every 60 s; the task runs on a worker. It works in batches
of up to 500:

1. one `SELECT … ORDER BY next_run_at LIMIT 500 FOR UPDATE SKIP LOCKED`;
2. one transaction-scoped advisory lock per claimed suite, taken in key order in one statement,
   then the suites' queued or running runs in one query: a suite with a run in flight is
   skipped (`skipped_overlap`), and so is a second schedule of a suite already fired in the
   batch;
3. the suites and connections for the batch in one query;
4. every advance in one `UPDATE … FROM unnest(…)` and every queued run in one multi-row `INSERT`,
   then commit;
5. the broker publishes, one per run, after the commit;
6. every task id written back in one `UPDATE … FROM unnest(…)`.

The claim, advance and insert commit together, so a second dispatcher skips rows the first holds
and each schedule fires exactly once. Schedule row locks do not cover two schedules of one suite,
so the suite lock does: a second dispatcher that claimed the suite's other schedule waits for the
first one's commit, then sees its run and skips. A batch that rolls back never reaches the broker and its
schedules are still due on the next tick. The next fire is the next occurrence strictly after the
tick's `now` in the schedule's own timezone (DST-aware, no backfill), computed once per distinct
`(cron, timezone)` pair.

- **A tick has a 45 s budget**, checked between batches. Past it the tick claims no further batch,
  counts what is still due, and logs `schedules_dispatch_budget_exhausted`; the next tick picks the
  residual up. A larger due set is delayed by a tick per budget-full, never dropped or run twice.
- **A down broker ends the tick.** Three publish failures in a row fail the rest of the batch's
  runs without another attempt and stop the tick, so a dead broker cannot hold a batch for minutes
  of Celery's publish retries.

### The database side

The regression harness, broker publish stubbed, development machine, each schedule on its own
suite so every one fires:

| Due schedules | Statements | Wall | Per schedule |
|---|---|---|---|
| 10 | 7 | 0.026 s | 2.62 ms |
| 1,000 | 15 | 0.13 s | 0.13 ms |
| 10,000 | 141 | 1.16 s | 0.12 ms |

The suite lock and the in-flight lookup add two statements per batch. Before them, the same
harness measured 5, 11 and 101 statements and 0.74 s for 10,000 schedules.

With a real network round-trip in front of PostgreSQL (a `socat` relay with `tc netem` delay,
calibrated by the median of 300 `SELECT 1`s; the compose port without it measures 0.19 ms), median
of three runs:

| Round-trip | 1,000 due | 10,000 due |
|---|---|---|
| 0.19 ms | 0.09 s | 0.85 s |
| 0.5 ms | 0.09 s | 0.88 s |
| 2 ms | 0.13 s | 1.16 s |
| 5 ms | 0.21 s | 1.78 s |

The database side is a few statements per 500 schedules. One schedule per transaction, as the
dispatcher used to work, cost about 13 round-trips per schedule: 31–72 ms per schedule at 2–5 ms,
or 780–1,700 schedules per minute. What is left per schedule is one broker round-trip for the
publish.

### Concurrent publish

Each tick starts publishing serially and times every publish, splitting it into the dispatcher
thread's CPU time and the rest, which is the wait on the broker. The first success pays for the
connection and is not counted. After eight more, the tick switches to **8 threads** if the median
wait is at least **0.5 ms** and at least the median CPU time; otherwise it stays serial. The
decision and the thread pool last the whole tick.

The rule looks at the wait, not the total, because threads overlap only the wait. Building a
Celery message is CPU work under Python's global interpreter lock, and threads make it dearer
through contention: on loopback, forced threads cost 0.87 ms per publish against 0.54 ms serial.

Threads are safe because the Celery app has no result backend: a publish touches nothing shared
except kombu's producer pool, which gives each thread its own producer and connection, and eight
threads fit its limit of ten. (With a result backend, every publish subscribed on one shared
`PubSub`, and a garbage collection inside that call could re-enter its lock and deadlock.) "Three
failures in a row" is counted in the order publishes finish. Each threaded publish runs in a copy
of the dispatcher's context, so the request id and trace context still reach the message headers.

Measured with `schedule_dispatch._publish` over 4,000 or 10,000 queued runs to a real local Redis,
checking the queue length against the count after each run. Round-trips came from an `asyncio`
relay calibrated by the median of 300 `PING`s; its own overhead puts its lowest setting at about
2.8 ms.

| Round-trip (measured `PING`) | Runs | Serial, per publish | Dispatcher, per publish | Median wait / CPU it measured | Speed-up |
|---|---|---|---|---|---|
| 0.06 ms (loopback) | 10,000 | 0.41 ms | 0.37 ms (stayed serial) | 0.06 / 0.29 ms | — |
| 2.8 ms | 4,000 | 3.45 ms | 0.98 ms (threaded) | 3.04 / 0.68 ms | 3.5× |
| 7.0 ms | 4,000 | 7.60 ms | 1.18 ms (threaded) | 6.85 / 0.75 ms | 6.4× |

Threaded, a publish settles at about 0.9–1.15 ms whatever the round-trip: the CPU cost of building
messages is now the limit, not the network.

### The ceiling

Publishes per 45 s tick budget, from the measured per-publish costs. The database side is small
beside these.

| Round-trip to the broker | Serial | With concurrent publish |
|---|---|---|
| ~0.1 ms (same host) | ~110,000 | ~110,000 (stays serial) |
| ~2.8 ms | ~13,000 | ~46,000 |
| ~7 ms | ~5,900 | ~38,000 |

These are development-machine numbers; a cloud broker has not been measured. On the retired Azure
test deployment, before batching, an idle tick took about 0.15 s and a tick with one due schedule
about 0.76 s (p50 over 30 days); it never had more than one schedule due at once, so the logs
could not show a per-schedule cost at scale.

`backend/tests/worker/test_schedule_dispatch_publish.py` holds the safety evidence: 10 bursts of
200 concurrent publishes to a real Redis with the garbage collector's threshold at 10 (so a
collection lands inside nearly every publish) and the OpenTelemetry Celery instrumentation on;
every burst must finish within 60 s and every message must arrive. It also covers ordering, the
request id, a broker lost mid-batch, the decision lasting the tick, and staying serial on a fast
broker or a CPU-bound publish.

## Regression baseline and budget

The measurements above were mostly taken once, when something was fixed. The regression harness
is the durable part: a parameterised benchmark, a committed baseline, and a budget that fails a
build when a gated number moves.

### What it measures

`backend/scripts/perf_baseline.py`. The axes are datasource tier × volume tier × checks per suite.
Each case drives the real code path (`FlatFileCheckRunner.run_checks`, the service-layer reads
behind `/runs`, `/results`, `/dashboard/summary`, `/incidents` and `/pipeline_runs`,
`profile_service.profile_file`, the schedule dispatcher, and the warehouse runners) in a **fresh
subprocess**, so its peak RSS (`ru_maxrss`) belongs to that case alone. Output is one row per
`(metric, value, unit, gate, tier, datasource, git_sha, timestamp)`, as JSON or CSV.

Only the network is stood in for: the object-store seams (`file_stat`, `object_size`,
`download_bytes`, `read_range`) read a local file. The database cases run against a scratch
database, never the application one.

### What is gated

| Gate | Metrics | Tolerance | Enforced |
|---|---|---|---|
| `exact` | the **work** a case reports: rows read, frames loaded, checks evaluated, objects listed, columns profiled, schedules claimed, whether the read was sampled | none, in either direction | CI, on every push |
| `strict` | the **cost** it incurred: statements per read, calls to the store | none; only growth fails | CI, on every push |
| `band` | platform-dependent sizes: peak RSS, bytes read from the store | 20% | manual runs only |
| `observe` | wall clock, rows/s, p50/p95 latency, calibration | never fails | recorded in every run |

- **Work is two-sided, cost one-sided.** Fewer statements is a win; a runner that evaluates 0 of 5
  checks, or a dispatcher that claims 0 of 10 due schedules, is a defect that a one-sided gate
  would pass.
- **Wall clock is not gated.** Run to run on one machine its variation is several times larger
  than the regression a budget would want to catch, so a wall-clock gate on a shared runner fails
  falsely more often than truly. Deterministic counters replace it: an N+1 shows as a statement
  count, a new full read as bytes asked of the store, a lost projection as rows read. Each run also
  records `wall_calibrated` (wall divided by a fixed CPU micro-benchmark in the same process), so
  machines can be roughly compared.
- **Sizes are gated only in manual runs.** `ru_maxrss` depends on the allocator and shared
  libraries, and a generated fixture's byte count depends on the pandas/pyarrow version that wrote
  it, so a band from one machine says nothing about another.
- **A metric that cannot be compared fails.** A gated metric with no baseline row, or a baseline
  row the run did not produce, fails the check (unless `--allow-new` is passed for a new case), so
  a renamed case cannot print "budget OK" after comparing nothing.

The fast subset (`--tag ci`: 100k-row CSV and Parquet runs, the 10k-row database reads, 10 due
schedules, a 1,000-key batch resolution, a 50-column Parquet profile) runs on every push inside
the backend test job, as `check --gate exact --gate strict`. The full matrix is a manual run.

The committed baseline, `backend/scripts/perf/baseline.json`, is the authoritative copy; the
tables on this page are snapshots of it or of the campaigns. Each row's `git_sha` says which commit
measured it. Refreshing it is deliberate, and a PR that does should say why the number moved.

### Warehouse tiers

The warehouse tiers drive DataQ's own runners against a live warehouse named by the environment.
Without it they emit an explicit `not_measured` row naming the missing variable, because a tier
that is simply absent reads as "nothing to report". Their measured rows are in the committed
baseline, so `check --tag warehouse` against a configured warehouse gates their `statements` and
`checks_evaluated`.

| Tier | How it runs | Environment it needs |
|---|---|---|
| Snowflake 1M / 50M, pushdown | `SnowflakeCheckRunner.run_checks`, the standard suite (or `PERF_SF_SUITE_JSON` for a table the harness did not build, with `PERF_SF_SCHEMA_<tier>` and `PERF_SF_ROWS_<tier>`) | `PERF_SF_ACCOUNT` `PERF_SF_USER` `PERF_SF_ROLE` `PERF_SF_DATABASE` `PERF_SF_SCHEMA` `PERF_SF_WAREHOUSE` `PERF_SF_TABLE_1M` / `PERF_SF_TABLE_50M`, secret in `PERF_SF_SECRET` |
| Unity Catalog 1M, pushdown and frame | `UnityCatalogCheckRunner.run_checks` twice over one table, differing only in `UC_SQL_PUSHDOWN` (or `PERF_UC_SUITE_JSON` + `PERF_UC_ROWS_1M`) | `PERF_UC_WORKSPACE_URL` `PERF_UC_WAREHOUSE_ID` `PERF_UC_CATALOG` `PERF_UC_SCHEMA` `PERF_UC_TABLE_1M`, secret in `PERF_UC_SECRET` |
| Iceberg 1M, `pyiceberg` snapshot | `IcebergCheckRunner.run_checks` against a real catalog | `PERF_ICEBERG_CATALOG_JSON` (the connection config) `PERF_ICEBERG_TABLE`, optional `PERF_ICEBERG_SECRET` (storage) and `PERF_ICEBERG_CATALOG_SECRET` (a SQL catalog's password) |
| Warehouse profiler (batched rank-join) | `profile_service.profile_table`; the column listing is outside the clock | the Snowflake set plus `PERF_SF_WIDE_TABLE` |

Each emits `statements`, wall clock, rows/s and peak RSS. `frame_rows`, the rows actually
materialised in the worker, is emitted only where a reader seam exists: a pushdown lane has none,
and reporting zero there would restate the claim under test as its own evidence. Secrets are read
from the environment at run time only; a skip reason names the missing variable, never a value,
and a test asserts no configured secret reaches an emitted row.

### The Iceberg curve under the real limit

Finding where a runner dies needs the deployed memory limit: the development machine has tens of
gigabytes, so it measures how much memory a rung wants, never whether the worker survives it.
`perf_baseline gen-iceberg` builds a local SQLite catalog over a `file://` warehouse under
`PERF_DATA_DIR`, in its own process (`ru_maxrss` is a high-water mark, so building a 5M-row fixture
beside the measurement would be recorded as the measurement). The `iceberg_curve` tag registers
rungs at 1M–5M rows and is not in the `ci` tag. `scripts/perf/run_in_rig.sh` runs a tag inside the
backend image at the worker's shape (1 CPU / 2 GiB, swap off), with `PERF_DATA_DIR` mounted at the
same absolute path, because a SQL catalog stores absolute file locations.

A rung that is OOM-killed, or runs past the timeout, comes back as a `killed` row carrying the
signal and exit status (`-SIGKILL` from a bare fork, `137` from a container runtime), and the run
continues up the curve. An ordinary non-zero exit is not converted into a row: a traceback is a bad
table name or an expired credential, not a ceiling. `check` fails on any `killed` row, since those
rows carry the `observe` gate and would otherwise pass silently.

Not measured by the harness at all: network and egress cost, warehouse-side compute cost per run,
and anything that appears only under the production memory limit unless the case runs in the rig.

### Running it

```bash
export PERF_DATABASE_URL=postgresql+psycopg2://<user>:<pw>@localhost:5432/dataq_perf   # a SCRATCH database
python -m backend.scripts.perf_baseline create-db
(cd backend && DATABASE_URL="$PERF_DATABASE_URL" alembic upgrade head)

python -m backend.scripts.perf_baseline list                              # the case matrix
python -m backend.scripts.perf_baseline run --tag full --repeat 5 --out /tmp/perf.json
python -m backend.scripts.perf_baseline check                             # the ci tag, every gate
python -m backend.scripts.perf_baseline check --gate exact --gate strict  # what CI runs

# the Iceberg curve, under the worker's limit
python -m backend.scripts.perf_baseline gen-iceberg
scripts/perf/run_in_rig.sh --build -- --tag iceberg_curve --out "$HOME/.cache/dataq-perf/curve.json"

# refresh the committed baseline after an intentional change
python -m backend.scripts.perf_baseline run --tag ci --repeat 7 --out backend/scripts/perf/baseline.json
```

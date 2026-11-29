# AI features (LLM)

DataQ can call a language model **you choose** for three jobs: turn a sentence into a
custom-SQL check, propose a starter set of checks for a table, and explain why a check
failed. All three are **off until an Admin configures a provider**, every call is recorded,
and no failing-sample row ever leaves your deployment. This page shows each one with what goes in, what
comes back, and what the model is never shown.

<video class="clip" autoplay loop muted playsinline poster="../../assets/videos/configure-llm.jpg">
  <source src="../../assets/videos/configure-llm.mp4" type="video/mp4">
</video>

*Admin → Settings → LLM provider: point DataQ at a model, press **Test**, save. Here it is a local
Ollama server; the same form takes Anthropic, Azure OpenAI, Bedrock or any
OpenAI-compatible endpoint.*

## Turn it on

**Admin → Settings → LLM provider.** Pick a provider, enter the model name and (for OpenAI-compatible
endpoints) the base URL, paste the API key, and press **Test** — it makes one tiny call
with the values in the form and reports the model and latency. Nothing is saved by Test,
but the probe itself is recorded like any other call, and it runs whether or not the
enable switch is on. Then **Save** and switch on *Enable outbound LLM calls*. Saving with
calls enabled runs the same test first and saves nothing if it fails; saving with them disabled
skips the test, so a provider that stopped working can always be switched off.

![The LLM provider panel on Admin → Settings: provider, model, base URL, API key, structured-output mode and the enable switch](../assets/screenshots/admin-llm-settings.png){ .screenshot }

*The key is write-only: it is stored in your secret store, never shown again, and never
forwarded if you later change the provider or endpoint — you re-enter it on purpose.*

| Provider | Base URL | Notes |
|---|---|---|
| **Anthropic** | leave blank | Native structured output. |
| **OpenAI-compatible** | required | Any server that speaks the OpenAI chat-completions API: vLLM, TGI, **Ollama** (`http://host:11434/v1`), and the hosted rows below. |
| **Azure OpenAI** (as OpenAI-compatible) | `https://<resource>.openai.azure.com/openai/v1` | The model name is your **deployment name**, and the API key is the resource's key. Works with either structured-output mode (tested with `gpt-4.1-mini`). |
| **Amazon Bedrock** (as OpenAI-compatible) | `https://bedrock-runtime.<region>.amazonaws.com/openai/v1` | The model name is the Bedrock model ID (for example `openai.gpt-oss-120b-1:0`), and the API key is a **Bedrock API key**. A short-term key lasts at most 12 hours, so use a long-term one for a saved provider. The gpt-oss models reason before they answer; use *Prompt-JSON fallback* with them, which returned valid JSON every time in testing where *Native* sometimes did not. |
| **Databricks model serving** (as OpenAI-compatible) | `https://<workspace-host>/serving-endpoints` | The model name is the **serving endpoint name** (for example `databricks-meta-llama-3-3-70b-instruct`), and the API key is a Databricks token. The model then runs inside your Databricks workspace. Llama 3.3 70B and Qwen3 80B work with either structured-output mode. Reasoning models (gpt-oss) spend part of the token budget thinking, so use *Prompt-JSON fallback* with them. |
| **Snowflake Cortex** | none — pick a Snowflake connection | Runs `SNOWFLAKE.CORTEX.COMPLETE` inside that Snowflake account, under the connection's own role and credential, so there is no API key to enter. The model is a Cortex model name (for example `llama3.1-70b`). The role needs the `SNOWFLAKE.CORTEX_USER` database role, and the model must be available in the account's region unless cross-region inference is enabled (which may process the prompt in another region). Deleting the connection leaves the provider reporting a missing credential until you pick another. |

**Structured output** decides how DataQ gets JSON back. *Native* uses the provider's own
schema or tool-calling support; *Prompt-JSON fallback* embeds the schema in the prompt and
repairs one parse failure — use it for small local models. Either way DataQ **re-validates
every response** against the same rules a human's input would face, so the mode changes
reliability, never safety.

!!! info "What the model can and cannot see"
    Nothing sends failing-sample rows. Beyond that, each feature sends something different:

    - **SQL generation** — the target's column names, plus null and distinct counts per
      column if you ask for the profile. No values.
    - **Check suggestions** — column names with null/distinct counts, min/max, and the
      **five most frequent values** of each column. Columns your column policy or warehouse
      tags mark sensitive are blanked to a mask; an unclassified free-text column is not,
      so classify before you enable this on a table with one.
    - **Root-cause narrative** — the stored evidence card (check, asset, pipeline and
      downstream *identifiers*, statuses, metric values, the observed and expected values
      after the same column-policy / warehouse-tag redaction every results surface applies)
      plus up to 180 points of that check's result history from DataQ's own database. No
      column profile at all.

    The full transfer-vector accounting is in
    [Security & data handling](../security/overview.md#what-can-move-data-out), and the live
    list for *your* deployment is on **Admin → Compliance**, and the provider itself is
    configured on **Admin → Settings**.

## Explain a failed check

When a check fails, DataQ opens an **incident** and captures an **evidence card** at that
moment: the failing result, the metric's recent trend, the other checks in the same run,
the upstream pipeline run if one triggered it, and the downstream tables that depend on the
asset. Open it from the asset page:

![The incident evidence drawer on an asset: the failing result, expected vs observed values, the metric trend and the sibling checks from the same run](../assets/screenshots/incident-evidence.png){ .screenshot }

Click **Explain this failure** (or **Regenerate**, once one exists) at the top of the
Root-cause narrative section:

<video class="clip" autoplay loop muted playsinline poster="../../assets/videos/explain-failure.jpg">
  <source src="../../assets/videos/explain-failure.mp4" type="video/mp4">
</video>

*The narrative renders in its own bordered card. The ⓘ next to the title is what the model
was sent; the ⓘ next to the timestamp is what the evidence card could not see, both on
hover rather than always on the page.*

The narrative itself:

- **Every hypothesis cites evidence layers** from a closed list (`failing_result`,
  `metric_trend`, `sibling_checks`, `upstream_pipeline_run`, …), shown as tags under each
  one. A hypothesis that cites none is dropped before you see it; if the model produces
  nothing citeable, the generation **fails** instead of returning an empty story. The model
  is told to keep those citations in the tags, not repeat the layer names inside its own
  sentences.
- **Blind spots are computed by DataQ, not the model** — hover the ⓘ next to the timestamp.
  It lists what the evidence card structurally could not see (no linked pipeline run, no
  lineage, no before/after profile), and the prompt forbids the model from asserting
  confidence over those gaps.
- **The narrative reaches the next alert.** Once one exists for an incident, the
  Teams / Slack / email / webhook line for that incident carries its one-line takeaway —
  unless other suites also check the same asset, in which case the alert withholds it, since
  the narrative may name a check the alert's audience is not granted to see. The generic
  **webhook** channel is the exception: its JSON payload carries the whole narrative object.

Generating the narrative needs `view` on the incident's suite. Reading it back is narrower:
only the person who requested it, or a workspace Admin, can poll it — a colleague with the
same suite grant gets a 404 for your invocation id and has to request their own. It never
re-runs the check and never changes the suite.

??? note "Scripted / MCP access"
    ```bash
    curl -X POST https://<your-dataq-host>/api/v1/llm/rca_narrative \
      -H "Authorization: Bearer dq_live_…" -H "Content-Type: application/json" \
      -d '{"incident_id": "<incident id>"}'
    # → 202 {"invocation_id": "5e7c…", "status": "pending"}
    ```
    Poll `GET /api/v1/llm/invocations/{invocation_id}` until `status` is `succeeded` or
    `failed`; the response is the same `{summary, ranked_hypotheses, blind_spots,
    suggested_next_checks}` shape shown above.

## Write SQL from a sentence

Custom-SQL checks are the most flexible check type and the slowest to author. On a suite
whose target is a table on a SQL datasource (Snowflake, Unity Catalog or one of the generic
SQL engines — PostgreSQL, MySQL, Trino, SQL Server, Athena, Redshift, BigQuery), start a check,
pick **Custom SQL**, and describe the rule instead of writing it. **Generate from a
description** sits beside the hand-written Custom SQL card — same check type underneath,
just a different starting point. The description box appears only when you start from that
card; the Custom SQL card opens the plain SQL editor:

![The Custom SQL category with two cards: "Custom SQL" for hand-written queries and "Generate from a description" for the model to translate](../assets/screenshots/check-editor-custom-sql-picker.png){ .screenshot }

<video class="clip" autoplay loop muted playsinline poster="../../assets/videos/generate-sql.jpg">
  <source src="../../assets/videos/generate-sql.mp4" type="video/mp4">
</video>

DataQ lists the target's columns from the warehouse, adds masked profile statistics if you
tick **Include column profile**, and asks for **one read-only `SELECT`**. The model's SQL
then passes the same validator a human's custom SQL does — a single `SELECT` / `WITH`
statement, nothing chained after a `;`, no write or DDL keywords — before it lands in the
editor:

![The Custom SQL check editor after Generate SQL: the description, the generated SQL in the editor, and the AI-generated caveat](../assets/screenshots/check-editor-sql-generate.png){ .screenshot }

Nothing is saved yet — review the SQL, **dry-run it**, then create the check like any
hand-written one. For a rule that spans several tables on the *same* connection, add
`additional_tables` (up to four) via the API; cross-connection joins are refused
structurally, because reconciling two datasources is what the
[comparison check](datasources-checks.md) is for.

On a very wide table the model is not shown everything. At most 500 column names per table
are listed, in table order, and a column your description names is always among them; the
profile, if you asked for it, covers 100 of the listed columns, the ones you named first. The prompt tells
the model how many columns were left out, so name the columns the rule is about when the
table has more than 500.

??? note "Scripted / MCP access"
    ```bash
    curl -X POST https://<your-dataq-host>/api/v1/llm/sql_generation \
      -H "Authorization: Bearer dq_live_…" -H "Content-Type: application/json" \
      -d '{
        "suite_id": "<suite id>",
        "description": "Every order must have a positive total amount, and no order may be dated in the future",
        "include_profile": true
      }'
    ```
    This is what a live Snowflake connection and a 14-billion-parameter local model
    returned for the description above, against an orders table:

    ```json
    {
      "sql": "SELECT order_number, order_total, order_ts FROM RETAIL.ORDERS_HEADER WHERE order_total <= 0 OR order_ts > CURRENT_TIMESTAMP()",
      "explanation": "Identifies orders with a non-positive total amount or with an order timestamp in the future."
    }
    ```

## Suggest checks for a table

For a suite with a table target and no checks yet, click **Suggest checks** on the checks
card:

<video class="clip" autoplay loop muted playsinline poster="../../assets/videos/suggest-checks.jpg">
  <source src="../../assets/videos/suggest-checks.mp4" type="video/mp4">
</video>

DataQ profiles the table's columns live (masked statistics only), sends the profile with a
**closed vocabulary of check types** — a subset of the check editor's catalog: column-level
value, null, set, range, regex and uniqueness checks, but no row-count or cross-column
types — and gets back candidate checks, each with a name, a rationale and a full config:

![The Suggested checks drawer: validated suggestions with name, expectation type, dimension, rationale and config, an Add button per row and Add all remaining; the values of a column classified as sensitive show as redacted](../assets/screenshots/suggest-checks.png){ .screenshot }

A **freshness** suggestion is offered only when the suite has an enabled pipeline trigger
binding, because its threshold is grounded in that pipeline's observed cadence, not in the
column profile. Every candidate goes through the same validator `create_check` uses — a
suggestion naming a column the table doesn't have is refused the same way a human's typo
would be — and one that fails is dropped and shown under a rejection warning, with the
reason; if *all* fail, the whole generation fails rather than returning nothing.
Suggestions are proposals: nothing is created until you click **Add** (or **Add all
remaining**), so one you disagree with costs a glance. A separate warning surfaces any
pipeline trigger binding that *nearly* matched this suite (right pipeline, wrong
environment) — a coverage gap no column profile could reveal either way.

On a table with more than 100 columns, only the first 100 are profiled and sent. The drawer
says how many were looked at; the others get no suggestions, which is not a finding that
they need no checks.

**Placement and dedup from column lineage.** Where recorded column lineage reaches the suggested
column, each suggestion also says where that column comes from. There are two recommendations,
each made only when the column keeps the **same name on every hop** upstream. That is a
heuristic for a copy rather than proof of one, because `SUM(amount) AS amount` keeps the name
too:

- **An equivalent check already runs upstream** — the same check type *with the same parameters*
  on the same-named column upstream. `between 0 and 1,000,000` upstream does not cover a
  suggested `between 0 and 100`. A copy may not need its own check, though joins and filters can still
  break uniqueness or nullability, so decide per table. Upstream checks in suites you can't view are
  counted, never named.
- **Place it at the origin** — nothing equivalent runs upstream yet, and checking the column where
  it originates fires once per bad load instead of once per downstream copy.

A derived column (`amount → daily_revenue`) gets its provenance shown and no recommendation,
since an upstream check does not cover an aggregate. Monitor suggestions (freshness) never get a
recommendation, because a fresh upstream table says nothing about a stalled downstream job. When
the lineage walk could not follow the column, the note says so rather than staying silent. This is
advice, not a filter: no suggestion
is ever hidden because of it, and when the lineage walk hit a gap the note says the picture may be
incomplete.

??? note "Scripted / MCP access"
    ```bash
    curl -X POST https://<your-dataq-host>/api/v1/llm/check_suggestions \
      -H "Authorization: Bearer dq_live_…" -H "Content-Type: application/json" \
      -d '{"suite_id": "<suite id>"}'
    ```
    The response is `{suggestions, rejected, coverage_warnings}` — each suggestion carries
    `expectation_type`, `name`, `rationale`, `config` and `dimension` (plus
    `fail_threshold_hours` instead of a threshold inside `config` for a freshness
    suggestion), and a column-scoped one a `lineage` object — `origins` (each with
    `pass_through` / `confirmed`), `equivalent_upstream_checks`, `restricted_equivalent_checks`,
    `different_parameters_upstream`,
    `recommendation` (`already_covered_upstream` · `place_at_origin` · `null`) and `complete`.

## What is recorded, what it costs, who may call

- **Every call is a row in `llm_invocations`** — kind, requester, suite, token counts,
  duration, the validated response or the reason it failed. The Admin **Test** probe is
  recorded too. Your own invocations are readable by you; all of them by an Admin.
- **The content is kept for less time than the record.** What the model returned, and the
  free text of a SQL-generation request, is cleared after 90 days
  (`LLM_CONTENT_RETENTION_DAYS`). A narrative is kept while its incident is open or
  acknowledged. The row itself is deleted with the audit log (`AUDIT_RETENTION_DAYS`).
  A cleared narrative shows as cleared on the incident; **Explain this failure** writes a
  new one.
- **Permissions follow the suite.** SQL generation and check suggestions need `edit` on the
  suite; the narrative needs `view` on the incident's suite. There is no LLM tool over MCP
  and no Admin-only feature — an assistant holding your token can do exactly what you can.
- **Rate-limited under its own class**, separate from the REST ceiling, so a burst of
  generations cannot crowd out normal API traffic — and vice-versa.
- **Off is really off.** With the switch disabled, all three endpoints return an
  *LLM not configured* error and nothing is sent anywhere — the worker re-checks the switch
  before every call, so disabling it mid-flight fails the queued generation too.

Design record: ADR [0042](../adr/0042-llm-provider-seam.md).

# MCP tools

Every tool DataQ's MCP server exposes at `/mcp`, generated from the server itself — the
gate column is the authorization each tool declares (the same table the RBAC test sweeps
run against), and the description is the opening of what an AI assistant is shown.

| | Count |
|---|---|
| Tools | 61 |
| Read-only | 36 |
| Changes state | 19 |
| Live probe | 6 |

No tool creates, edits or re-credentials a connection: every Admin-only capability is a
connection mutation, and a credential must never transit an LLM.

## Read-only

| Tool | Who can call it | What it does |
|---|---|---|
| `export_contract` | `view` on one of the contract's suites (or a workspace admin) | Export a data contract as an Open Data Contract Standard (ODCS v3) document. |
| `export_suite` | `view` on the suite | Export a suite as a portable document you can review or re-create elsewhere. |
| `get_adf_pipeline_status` | any signed-in user | Deprecated alias for ``get_pipeline_status`` — use that tool instead. |
| `get_asset` | any signed-in user | Get one asset's health, the suites that check it, and its lineage neighbours. |
| `get_check` | `view` on the suite | Get one check's full definition by id. |
| `get_check_history` | `view` on the suite | Get one check's recent result history — how it has behaved run over run. |
| `get_column_policy` | `view` on the suite | Get the suite's failing-sample redaction policy — which columns are masked. |
| `get_contract` | `view` on one of the contract's suites (or a workspace admin) | Get one data contract with its compliance rollup — is each clause holding? |
| `get_coverage` | any signed-in user | Get how much of the asset inventory is watched, and how often automatic checks cry wolf. |
| `get_detected_seasonal_periods` | `view` on the suite | Detect the sale seasons and one-off peaks in an anomaly check's own stored history (read-only; changes no verdict): runs of days or weeks at or above ``thresholds.ratio`` (1.5) times the level of the periods the check is scored against (their median with ``yearly`` on, their mean without: ``thresholds.level``; on a whole-table check, the median of the days its yearly index takes its level from). |
| `get_doc` | any signed-in user | Read a published DataQ user-facing doc page, verbatim. |
| `get_health_score` | any signed-in user | Get the workspace data-quality health score and its trend. |
| `get_incident` | `view` on the incident's suite | Get one incident with its evidence card — why it opened and what else broke. |
| `get_near_misses` | any signed-in user; suite-scoped when a suite is named | Find orchestration triggers that are silently never firing. |
| `get_notification_config` | `view` on the suite | Get a suite's alert notification settings. |
| `get_pipeline_status` | any signed-in user | Get recent orchestration pipeline/DAG runs with their correlated DQ result and, for dbt, the outcome of importing the build's own dbt tests. |
| `get_run_results` | `view` on the suite | Get the per-check results of one specific run, by run id. |
| `get_run_status` | `view` on the suite | Poll the live, check-by-check progress of a suite run. |
| `get_suite_performance` | any signed-in user | Rank the suites by data-quality health, worst first. |
| `get_suite_results` | `view` on the suite | Get the latest data-quality run results for one suite. |
| `list_assets` | any signed-in user | List the data assets (tables, views, files) DataQ knows about, with health. |
| `list_assignable_users` | `view` on the incident's suite | List who an incident can be assigned to: everyone with edit on its suite. |
| `list_check_versions` | `view` on the suite | Get one check's edit history — how its definition has changed over time. |
| `list_checks` | `view` on the suite | List the checks (rules and monitors) configured on one suite. |
| `list_connections` | any signed-in user | List the configured datasource and orchestration connections, with health. |
| `list_contracts` | any signed-in user | List the data contracts (ODCS) DataQ enforces that you can see. |
| `list_incidents` | any signed-in user; suite-scoped when a suite is named | List data-quality incidents — what is unresolved *right now*, and since when. |
| `list_notification_channels` | any signed-in user | List every reusable notification channel defined in the workspace. |
| `list_runs` | any signed-in user; suite-scoped when a suite is named | List recent suite runs, newest first, with each run's data-quality outcome. |
| `list_schedules` | any signed-in user; suite-scoped when a suite is named | List the cron schedules that run suites automatically. |
| `list_seasonal_periods` | any signed-in user | List the workspace's declared (admin-maintained) seasonal calendar: the named sale periods and fixed dates an anomaly check can attach. |
| `list_suggested_rules` | `view` on the suite | List the rules waiting for review on a suite — proposals, not checks. |
| `list_suite_channels` | `view` on the suite | List the reusable notification channels linked to one suite. |
| `list_suites` | any signed-in user | List the data-quality suites the current user can access. |
| `list_trigger_bindings` | any signed-in user; suite-scoped when a suite is named | List the orchestration triggers that run a suite when a pipeline succeeds. |
| `trace_column_lineage` | any signed-in user | Follow one column of an asset through column-level lineage, upstream and/or downstream. |

## Changes state

| Tool | Who can call it | What it does |
|---|---|---|
| `ack_incident` | `edit` on the incident's suite | Acknowledge an incident — record that someone is looking at it. |
| `assign_incident` | `edit` on the incident's suite | Assign an incident to a person, or clear its assignee — record who owns it. |
| `cancel_run` | `edit` on the suite | Cancel a queued or still-running suite run. |
| `create_check` | `edit` on the suite | Add a new check (a Great Expectations expectation, by default) to a suite. Requires edit access to the suite. Returns the created check's id. |
| `create_schedule` | `edit` on the suite | Schedule a suite to run automatically on a cron expression. |
| `create_trigger_binding` | `edit` on the suite | Run a suite automatically whenever an orchestrator pipeline — or another suite — succeeds. |
| `delete_check` | `edit` on the suite | Permanently delete a check from a suite — **and every result it ever recorded**. |
| `delete_schedule` | `edit` on the suite | Delete a suite's cron schedule so it stops running automatically. |
| `delete_trigger_binding` | `edit` on the suite | Delete an orchestration trigger so a pipeline stops running its suite. |
| `import_suite` | workspace Member or Admin | Create a whole suite in one call, from an exported suite document. |
| `resolve_incident` | `edit` on the incident's suite | Resolve an incident — declare the problem over. |
| `restore_check_version` | `edit` on the suite | Put a check back to one of its earlier versions. |
| `set_column_policy` | `edit` on the suite | Set which columns are masked in this suite's failing-sample rows. |
| `snooze_check` | `edit` on the suite | Mute a check's alerts for a while — or un-mute it now. |
| `trigger_suite_run` | `edit` on the suite | Trigger an asynchronous run of a suite's checks; returns a run id to poll. |
| `update_check` | `edit` on the suite | Change an existing check's definition, or switch it off or on — a partial update. |
| `update_schedule` | `edit` on the suite | Change a suite's cron schedule — its cadence, its timezone, or pause/resume it. |
| `update_suite` | `edit` on the suite | Change a suite's name, description, tags, or **what it runs against**. |
| `update_trigger_binding` | `edit` on the suite | Enable or disable an orchestration trigger without deleting it. |

## Live probe (opens a datasource with a stored credential — gated like a write)

| Tool | Who can call it | What it does |
|---|---|---|
| `browse_connection` | workspace Member or Admin | List what a connection can see, one level at a time, to pick a suite's run target. |
| `dryrun_check` | `edit` on the suite | Preview a check against live data WITHOUT saving it. |
| `list_columns` | `edit` on the suite | List the column names of a suite's table or file. |
| `profile_column` | `edit` on the suite | Profile one or more columns of a table or file on a suite's connection. |
| `suggest_column_policy` | `edit` on the suite | Suggest which of a table's columns hold PII, by profiling it live. |
| `test_connection` | workspace Member or Admin | Check whether a stored connection can actually reach its datasource. |

---

*Generated by `backend/scripts/export_docs_reference.py` — edit the tool docstrings, not this page.*

# API compatibility

What DataQ promises to keep working when you upgrade, and how it tells you when something has
to change. It covers every surface other software builds against: the REST API, the MCP tools,
the suite export document and the Python client.

## Stable surfaces

These are covered by this policy. A change to them follows the rules below.

| Surface | What is stable |
|---|---|
| **REST API** (`/api/v1/...`) | Paths, HTTP methods, request fields and their meaning, response fields and their meaning, status codes, and the error envelope (`error.code`, `error.message`). The published [OpenAPI spec](rest-api.md) is the contract. |
| **MCP tools** (`/mcp`) | Tool names, parameter names and meaning, and the documented fields of each tool's result. |
| **Suite export document** | The shape `export` produces and `import` accepts, as JSON or YAML, versioned by its top-level `version` field. See [Suite document](suite-document.md). |
| **Python client** (`dataq-client`) | The convenience layer (`DataQClient` and its methods, the typed run outcome) and the `dataq` command line: commands, flags and exit codes. |
| **Personal access tokens** | The `Authorization: Bearer dq_live_...` scheme. |

## Not covered

These can change in any release without notice:

- The smoke-test probe under `/api/v1/_probe/`. It appears in the OpenAPI spec but is a
  development hook, not part of the contract.
- Fields or endpoints the OpenAPI spec does not document.
- The web UI, its routes and its internal calls.
- The database schema, task queues, log lines and metric names.
- The Python modules inside the server image.
- Error **messages**. Branch on `error.code` (REST) or the error type, never on the wording.
- The Python client's generated layer beyond what the REST contract already promises: it is
  regenerated from the spec, so it changes exactly when the spec does.

## What counts as breaking

A change is **additive** (no notice needed) when an existing client keeps working unchanged:

- a new endpoint, MCP tool, CLI command or flag;
- a new **optional** request field or tool parameter;
- a new response field, or a new value in an enum.

Build clients to tolerate these: ignore response fields you do not know, and treat an unknown
enum value as "other" rather than failing.

A change is **breaking** when an existing, correct client could stop working:

- removing or renaming a path, field, tool, parameter, command, flag or exit code;
- making an optional request field required, or narrowing what a field accepts;
- changing a field's type or meaning, or the meaning of a status code;
- changing the export document's shape without changing its `version`.

Request validation is strict: an unknown request field is **rejected** (422), never silently
ignored, so a misspelled field fails loudly rather than being dropped.

## How a breaking change is made

1. **It is announced** in the [changelog](changelog.md) under a **Breaking** heading in the
   release that deprecates it, with the replacement and the planned removal release.
2. **It is deprecated before it is removed.** The old form keeps working for **at least one
   minor release** after the one that announces it. REST endpoints scheduled for removal say
   so in the OpenAPI spec (`deprecated: true`).
3. **It is removed only in a minor or major release**, never a patch release, and the
   changelog says so again.

The one exception is a **security fix**. When keeping the old behaviour would leave a
vulnerability open, the change can take effect immediately. It is still announced under
**Breaking**, with the reason.

## Recorded exceptions

Changes that took effect without the deprecation window above, and why:

| Release | Change | Why no deprecation window |
|---|---|---|
| v1.2.0 | `POST /connections`, a config- or credential-changing `PATCH /connections/{id}`, and `POST /connections/{id}/reauth` return `422 connection_test_failed_on_save` and write nothing when the connection's test fails; `PUT /admin/llm` does the same for an enabled provider (`422 llm_test_failed_on_save`). | A request this now refuses used to save a connection that could not work, and a failing re-auth used to overwrite a working credential. A client that wants the old behaviour sends the new optional `skip_test: true`, so no client is left without a path. |
| v1.2.0 | On `PATCH /suites/{id}/checks/{id}`, an explicit `null` for `warn_threshold`, `fail_threshold` or `critical_threshold` now clears that threshold; before, it was ignored. Omitting the key keeps the stored value, as it always did. | It is a bug fix: a threshold, once set, could not be removed through the API or the check editor at all, and `null` had no documented meaning there. The Python client is unaffected (it omits fields you do not set). |
| v1.3.0 | A run that evaluated no check (every check disabled or skipped) answers `error` from the pipeline gate rather than a pass. | A gate that passes on a run that verified nothing lets bad data through. |
| v1.3.0 | A value set over a column classified as sensitive reads `<redacted>` on every check read; saving a config that still holds `<redacted>` returns `422 value_set_redacted`, and an export holding withheld values cannot be imported. Accepting such a suggested rule returns `409 suggestion_values_sensitive`. | Security: the raw values would otherwise stay readable after the column was classified. |
| v1.3.0 | A min/max `aggregate` result on a sensitive column returns `metric_value: null`, with `metric_value_redaction` naming the rule. | Security: that metric is one cell of the column. |
| v1.3.0 | On a sensitive column, a result's `expected_value` reads `<redacted>` for every key that does not describe the check (a value set, a pattern, a bound, a DQX limit, a monitor's thresholds), in run results, MCP results, incident evidence and alert payloads, with `expected_value_redaction` naming the rule. | Security: those values are the column's own. |
| v1.3.0 | A flat-file batch target's asset name includes its prefix (`orders/…`), so existing assets are renamed or split on upgrade. | The old name merged different folders into one asset, mixing their health, lineage and incidents. |
| v1.4.0 | A schedule's `cron` field reads a step that starts at a field's maximum as that one value: `59/15 * * * *` fires at minute 59 only, where it fired every 15 minutes. Some expressions no longer give a next run time, and their schedules are turned off with a notification. | The change comes from the cron library's new major version, which DataQ cannot take in part. `python -m backend.scripts.audit_cron_croniter7` lists, read-only, every stored schedule whose meaning changes, so it can be rewritten before the upgrade. |

## The export document's `version`

The `version` field is the compatibility lever for the suite document:

- **Any** change to the document's shape bumps `version`, an added field included: `import`
  rejects fields it does not know, so an older server would refuse a document carrying one.
- `import` refuses a version it does not know, rather than guessing at an older or newer layout.
- After a bump, the server keeps importing the **previous** version for at least one minor
  release, so documents exported before an upgrade can still be imported after it.

## The Python client's version

`dataq-client` is versioned with DataQ itself: client `1.x.y` is built from server `1.x.y`'s
spec. **Use the client version that matches your server.** The generated layer validates
responses strictly, so an older client can refuse a value a newer server added (a new enum
value, for instance). The convenience layer and the `dataq` command line read a run's status as
plain text and are not affected. Upgrade the client when you upgrade the server.

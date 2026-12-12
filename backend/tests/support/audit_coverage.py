"""Every mutating `/api/v1` route's audit disposition — one table, driven off the
REAL route table (ADR 0041 §2.8, #1318).
"""

from __future__ import annotations

from typing import Final

#: Routes that MUST record an audit event, mapped to the `action` they write.
AUDITED: Final[dict[tuple[str, str], str]] = {
    # ── Data contracts (ADR 0052): one event per import (counts, never the document).
    ("POST", "/api/v1/contracts/import"): "contract.import",
    ("DELETE", "/api/v1/contracts/{contract_id}"): "contract.delete",
    # ── Connections.
    ("POST", "/api/v1/connections"): "connection.create",
    ("PATCH", "/api/v1/connections/{connection_id}"): "connection.update",
    ("DELETE", "/api/v1/connections/{connection_id}"): "connection.delete",
    ("POST", "/api/v1/connections/{connection_id}/reauth"): "connection.reauth",
    # Version redaction (#685): the event names WHICH snapshots, never what they held.
    (
        "DELETE",
        "/api/v1/connections/{connection_id}/versions/{version_no}",
    ): "connection.version_redact",
    ("DELETE", "/api/v1/connections/{connection_id}/versions"): "connection.version_redact",
    # ── Suites.
    ("POST", "/api/v1/suites"): "suite.create",
    ("PATCH", "/api/v1/suites/{suite_id}"): "suite.update",
    ("DELETE", "/api/v1/suites/{suite_id}"): "suite.delete",
    ("POST", "/api/v1/suites/import"): "suite.import",
    # Each change an apply makes is audited as the edit it is (check.create / check.update
    # / check.delete, suite.update); `check.update` stands for the route here.
    ("POST", "/api/v1/suites/{suite_id}/apply"): "check.update",
    # ── The redaction policy. A change here changes what personal data the
    # product will surface, so it is among the highest-value events in the table.
    ("PUT", "/api/v1/suites/{suite_id}/column-policy"): "suite.column_policy_update",
    # ── Checks.
    ("POST", "/api/v1/suites/{suite_id}/checks"): "check.create",
    ("PATCH", "/api/v1/suites/{suite_id}/checks/{check_id}"): "check.update",
    ("DELETE", "/api/v1/suites/{suite_id}/checks/{check_id}"): "check.delete",
    ("POST", "/api/v1/suites/{suite_id}/checks/{check_id}/snooze"): "check.snooze",
    ("DELETE", "/api/v1/suites/{suite_id}/checks/{check_id}/snooze"): "check.unsnooze",
    ("POST", "/api/v1/suites/{suite_id}/checks-bulk/snooze"): "check.snooze",
    ("POST", "/api/v1/suites/{suite_id}/checks-bulk/unsnooze"): "check.unsnooze",
    ("POST", "/api/v1/suites/{suite_id}/checks-bulk/enabled"): "check.update",
    ("POST", "/api/v1/suites/{suite_id}/checks-bulk/delete"): "check.delete",
    ("POST", "/api/v1/suites/{suite_id}/checks-bulk/thresholds"): "check.update",
    (
        "POST",
        "/api/v1/suites/{suite_id}/checks/{check_id}/versions/{version_no}/restore",
    ): "check.restore",
    (
        "DELETE",
        "/api/v1/suites/{suite_id}/checks/{check_id}/versions/{version_no}",
    ): "check.version_redact",
    ("POST", "/api/v1/suites/{suite_id}/checks/{check_id}/rebaseline"): "check.rebaseline",
    # ── Shares (ADR 0027 grants).
    ("POST", "/api/v1/suites/{suite_id}/shares"): "share.grant",
    ("PATCH", "/api/v1/suites/{suite_id}/shares/{user_id}"): "share.update",
    ("DELETE", "/api/v1/suites/{suite_id}/shares/{user_id}"): "share.revoke",
    # ── Notifications, schedules, trigger bindings.
    ("PUT", "/api/v1/suites/{suite_id}/notifications"): "suite_notification.update",
    ("DELETE", "/api/v1/suites/{suite_id}/notifications"): "suite_notification.delete",
    # ── Reusable notification channels (#1514).
    ("POST", "/api/v1/notification-channels"): "notification_channel.create",
    ("PATCH", "/api/v1/notification-channels/{channel_id}"): "notification_channel.update",
    ("DELETE", "/api/v1/notification-channels/{channel_id}"): "notification_channel.delete",
    (
        "PUT",
        "/api/v1/suites/{suite_id}/notification-channels/{channel_id}",
    ): "suite_notification_channel.link",
    (
        "DELETE",
        "/api/v1/suites/{suite_id}/notification-channels/{channel_id}",
    ): "suite_notification_channel.unlink",
    # Also writes the link and the suite_notification.update that clears the legacy value.
    ("POST", "/api/v1/suites/{suite_id}/notifications/promote"): "notification_channel.create",
    ("POST", "/api/v1/schedules"): "schedule.create",
    ("PATCH", "/api/v1/schedules/{schedule_id}"): "schedule.update",
    ("DELETE", "/api/v1/schedules/{schedule_id}"): "schedule.delete",
    ("POST", "/api/v1/trigger-bindings"): "trigger_binding.create",
    ("PATCH", "/api/v1/trigger-bindings/{binding_id}"): "trigger_binding.update",
    ("DELETE", "/api/v1/trigger-bindings/{binding_id}"): "trigger_binding.delete",
    # ── Credentials and identity. An api_key event records the mint/revoke and
    # NEVER the token or its hash (ADR 0041 §2.5).
    ("POST", "/api/v1/me/api-keys"): "api_key.mint",
    ("DELETE", "/api/v1/me/api-keys/{key_id}"): "api_key.revoke",
    ("PATCH", "/api/v1/me"): "user.profile_update",
    # ── Workspace-admin suite writes (#1698). The revoke is a DIFFERENT action
    # from `share.revoke`: it is the admin override, not the owner's own panel.
    (
        "DELETE",
        "/api/v1/admin/suites/{suite_id}/access/{grant_id}",
    ): "suite_access.revoke",
    ("POST", "/api/v1/admin/suites/{suite_id}/transfer"): "suite.transfer",
    ("DELETE", "/api/v1/admin/suites/{suite_id}"): "suite.delete",
    # ── The privilege change.
    ("PATCH", "/api/v1/admin/users/{user_id}/role"): "user.role_change",
    # ── The admission change (ADR 0043). Who is in the workspace at all, which
    # is the axis beside the role one above.
    ("POST", "/api/v1/admin/members"): "workspace_member.add",
    ("DELETE", "/api/v1/admin/members/{member_id}"): "workspace_member.remove",
    ("POST", "/api/v1/admin/members/{member_id}/confirm"): "workspace_member.confirm",
    # ── The composed offboarding pass (#1699). Its steps each write their own
    # event; THIS one is the receipt — what ran, what was skipped and why.
    ("POST", "/api/v1/admin/offboarding/{user_id}"): "user.offboard",
    # ── Asset metadata (owner/description only — the inventory-sync columns are
    # machine writes and are not audited).
    ("PATCH", "/api/v1/assets/{asset_id}"): "asset.update",
    # ── Tags (#888). Assignment rides on the entity's own update event (`tag_names` is in each
    # allow-list); deleting a vocabulary entry detaches it everywhere, so it is its own event.
    ("DELETE", "/api/v1/tags/{tag_id}"): "tag.delete",
    # ── Dismissing / restoring a profiler-detected classification (ADR 0049): the one act that
    # clears a detection, so it loosens masking and is recorded with the column and both states.
    ("PATCH", "/api/v1/assets/{asset_id}/classifications"): "asset.classification_update",
    # ── Incident lifecycle. Both verbs are deliberate acts by a principal about
    # the incident; neither changes the data or re-runs anything.
    ("POST", "/api/v1/incidents/{incident_id}/ack"): "incident.acknowledge",
    ("POST", "/api/v1/incidents/{incident_id}/resolve"): "incident.resolve",
    ("PATCH", "/api/v1/incidents/{incident_id}/assignee"): "incident.assign",
    # ── Automatic-coverage review queue (ADR 0047).
    ("POST", "/api/v1/suggestions/{suggestion_id}/accept"): "suggestion.accept",
    ("POST", "/api/v1/suggestions/{suggestion_id}/reject"): "suggestion.reject",
    # ── The third door.
    ("POST", "/api/v1/_probe/snowflake-suite"): "probe.provision",
    # ── Data-subject-rights erasure (G2 / #432) — a real mutation over regulated
    # data, so it belongs in AUDITED like any other admin write.
    ("POST", "/api/v1/admin/data-subject-requests/erase"): "data_subject_request.erase",
    # ── The audited payload scrub (ADR 0041 §9 amendment) — its own record is the evidence.
    ("POST", "/api/v1/admin/audit-events/{event_id}/scrub"): "audit_event.scrub",
    # ── The outbound-LLM provider config (ADR 0042) — what model the workspace's
    # data-adjacent context is sent to is among the highest-value config events.
    ("PUT", "/api/v1/admin/llm"): "llm_setting.update",
    ("PUT", "/api/v1/admin/privacy"): "privacy_setting.update",
    ("PUT", "/api/v1/admin/coverage"): "coverage_setting.update",
    ("DELETE", "/api/v1/admin/coverage"): "coverage_setting.update",
    ("PUT", "/api/v1/admin/scoring"): "scoring_setting.update",
    # ── The usage-telemetry opt-in (ADR 0050): whether anything about how the workspace is
    # used leaves the deployment is a config event of the same weight as the LLM one.
    ("PUT", "/api/v1/admin/telemetry"): "telemetry_setting.update",
    ("DELETE", "/api/v1/admin/scoring"): "scoring_setting.update",
    # ── The declared seasonal calendar (ADR 0048 decision 5). An entry changes
    # which runs a check lines up with earlier years, so each change is audited.
    ("POST", "/api/v1/admin/seasonal-periods"): "seasonal_period.create",
    ("PATCH", "/api/v1/admin/seasonal-periods/{period_id}"): "seasonal_period.update",
    ("DELETE", "/api/v1/admin/seasonal-periods/{period_id}"): "seasonal_period.delete",
    # Promoting a detected period creates an entry (and, attached, edits the check).
    ("POST", "/api/v1/admin/seasonal-periods/promote"): "seasonal_period.create",
    # ── The orphan-secret sweep "run now" (#1886) — an admin-triggered ops action
    # over the secret store, worth a trail even though it enqueues rather than
    # configures anything.
    ("POST", "/api/v1/admin/secret-sweep/run"): "secret_sweep.run",
    # ── Integrations (#1701). The regeneration replaces a live inbound credential;
    # poll-now and the inventory run are admin-triggered ops actions over stored
    # connections, and the toggle rides the ordinary connection-update audit.
    (
        "POST",
        "/api/v1/admin/orchestration/webhooks/{provider}/regenerate",
    ): "orchestration_webhook.regenerate",
    ("POST", "/api/v1/admin/orchestration/poll-now"): "orchestration_poll.request",
    ("PATCH", "/api/v1/admin/inventory-sync/{connection_id}"): "connection.update",
    ("POST", "/api/v1/admin/inventory-sync/{connection_id}/run"): "inventory_sync.run",
}

#: Routes that must NOT record a config event, each with the reason.
EXEMPT: Final[dict[tuple[str, str], str]] = {
    # 0. Per-user read state on the caller's OWN notification feed (#1687) — not configuration
    #    and not a suite mutation: marking an entry read changes nothing anyone else can see,
    #    and `notifications.read_at` is itself the durable record of who read what, when.
    ("POST", "/api/v1/notifications/{notification_id}/read"): (
        "per-user read-ack on the caller's own feed entry; `read_at` is the record (#1687)"
    ),
    ("POST", "/api/v1/notifications/read_all"): (
        "per-user read-ack over the caller's own feed; `read_at` is the record (#1687)"
    ),
    # 1. Nothing is persisted. These open a connection or evaluate an expression
    #    and return; there is no configuration afterwards that differs from before.
    ("POST", "/api/v1/connections/test"): (
        "tests an unsaved draft — structurally cannot persist (#1116)"
    ),
    ("POST", "/api/v1/suites/validate"): (
        "validates a suite document and returns the problems — writes nothing (#1688)"
    ),
    ("POST", "/api/v1/admin/llm/test"): (
        "live-probes an unsaved LLM config draft — structurally cannot persist (ADR 0042)"
    ),
    ("POST", "/api/v1/llm/sql_generation"): (
        "an operational LLM invocation, not configuration — the llm_invocations row "
        "IS the durable record (requester, timing, tokens; ADR 0042)"
    ),
    ("POST", "/api/v1/llm/check_suggestions"): (
        "an operational LLM invocation, not configuration — the llm_invocations row "
        "IS the durable record (requester, timing, tokens; ADR 0042, #1513)"
    ),
    ("POST", "/api/v1/llm/rca_narrative"): (
        "an operational LLM invocation, not configuration — the llm_invocations row "
        "IS the durable record (requester, timing, tokens; ADR 0042, #1633); it also "
        "saves nothing to the suite it narrates, unlike the two above"
    ),
    ("POST", "/api/v1/connections/{connection_id}/test"): (
        "an outbound reachability probe. On Snowflake it also (re-)writes "
        "engine_capabilities (#1867) -- but that's a re-derivable diagnostic the "
        "probe recomputes identically on every call, not user-authored config, so "
        "it stays exempt rather than generating an audit event per Test click"
    ),
    ("POST", "/api/v1/suites/{suite_id}/checks/dryrun"): (
        "evaluates a check without saving it — the point of a dry run"
    ),
    ("POST", "/api/v1/suites/{suite_id}/profile"): (
        "reads column statistics from the warehouse; writes no configuration"
    ),
    ("POST", "/api/v1/suites/{suite_id}/column-policy/suggest"): (
        "proposes a policy; applying it is the audited PUT above"
    ),
    ("POST", "/api/v1/admin/auth-email/test"): (
        "an SMTP pre-flight send; changes no configuration"
    ),
    ("POST", "/api/v1/telemetry/events"): (
        "a browser reporting a usage event (ADR 0050) — persisted nowhere in the database, "
        "and emitted only when the audited admin opt-in and the operator's sink are both on"
    ),
    # 2.
    ("POST", "/api/v1/suites/{suite_id}/run"): (
        "starts a run — run lifecycle, not configuration (ADR 0041 §2.1)"
    ),
    ("POST", "/api/v1/runs/{run_id}/cancel"): (
        "stops a run — run lifecycle, not configuration (ADR 0041 §2.1)"
    ),
    ("POST", "/api/v1/orchestration/gate"): (
        "starts a pipeline gate's runs and reports them — run lifecycle, not configuration"
    ),
    # 3.
    ("POST", "/api/v1/auth/otp/request"): (
        "session lifecycle — deferred out of phase 1 by ADR 0041 §2.5, not exempt forever"
    ),
    ("POST", "/api/v1/auth/otp/verify"): (
        "session lifecycle — deferred out of phase 1 by ADR 0041 §2.5, not exempt forever"
    ),
    ("POST", "/api/v1/auth/logout"): (
        "session lifecycle — deferred out of phase 1 by ADR 0041 §2.5, not exempt forever"
    ),
    # 4.
    ("POST", "/api/v1/orchestration/events/adf"): (
        "an orchestrator reporting a pipeline outcome — a machine write (ADR 0041 §2.1)"
    ),
    ("POST", "/api/v1/orchestration/events/airflow"): (
        "an orchestrator reporting a pipeline outcome — a machine write (ADR 0041 §2.1)"
    ),
    ("POST", "/api/v1/orchestration/events/dbt"): (
        "an orchestrator reporting a pipeline outcome — a machine write (ADR 0041 §2.1)"
    ),
    # 5. A read, not a config mutation — POST only because it takes a body. Records
    #    an `action_class='access'` event (audit_service.record_access) instead,
    #    same as run_results.read.
    ("POST", "/api/v1/admin/data-subject-requests/export"): (
        "reads regulated data across suites; records an access event, not a config one"
    ),
}

"""Slack ``ResultPublisher`` — posts a run's report to a Slack incoming webhook."""

from __future__ import annotations

from urllib.parse import urlparse

import httpx
from sqlalchemy.orm import Session

from backend.app.alerting import delivery, render
from backend.app.alerting.base import (
    CheckReport,
    ConnectionHealthReport,
    RunReport,
    WorkspaceSignalReport,
    unverified_checks,
)
from backend.app.alerting.delivery import DeliveryOutcome, DeliveryReason
from backend.app.alerting.routing import CRITICAL, Route, route_for
from backend.app.core import usage_telemetry
from backend.app.core.logging import get_logger
from backend.app.core.secrets import SecretStore, SecretStoreUnavailableError
from backend.app.services import channel_service, notification_service

log = get_logger(__name__)

_POST_TIMEOUT_SECONDS = 10.0
_MAX_CHECK_LINES = 10
# Slack emoji shortcodes per worst severity (clean runs use the check mark).
_SEVERITY_EMOJI = {CRITICAL: ":rotating_light:", "fail": ":x:", "warn": ":warning:"}


def render_slack_message(report: RunReport, route: Route) -> dict[str, object]:
    """The Slack incoming-webhook payload (``text`` + Block Kit ``blocks``)."""
    unverified = len(unverified_checks(report)) if report.success else 0
    if report.success and unverified:
        headline = (
            f":grey_question: DataQ — {report.suite_name}: "
            f"{unverified}/{report.total_checks} checks could not be verified"
        )
    elif report.success:
        headline = (
            f":white_check_mark: DataQ — {report.suite_name}: "
            f"all {report.total_checks} checks passed"
        )
    else:
        emoji = _SEVERITY_EMOJI.get(report.worst_severity or "fail", ":x:")
        headline = (
            f"{emoji} DataQ — {report.suite_name}: "
            f"{report.failed_checks}/{report.total_checks} checks failed"
        )

    # Base facts + run metadata (env / trigger / when / duration) as section fields;
    # Slack renders up to 10 fields, and this stays at 4 + at most 4 metadata.
    fields = [
        {"type": "mrkdwn", "text": f"*Datasource:*\n{report.datasource_type}"},
        {"type": "mrkdwn", "text": f"*Target:*\n{report.target_label}"},
        {"type": "mrkdwn", "text": f"*Severity:*\n{report.worst_severity or '—'}"},
        {"type": "mrkdwn", "text": f"*Run:*\n{report.run_status}"},
    ]
    fields += [
        {"type": "mrkdwn", "text": f"*{label}:*\n{value}"}
        for label, value in render.run_metadata(report)
    ]
    blocks: list[dict[str, object]] = [
        {"type": "header", "text": {"type": "plain_text", "text": headline[:150]}},
        {"type": "section", "fields": fields},
    ]

    failing = [c for c in report.checks if c.status != "pass"]
    if failing:
        lines = "\n".join(_check_line(c) for c in failing[:_MAX_CHECK_LINES])
        if len(failing) > _MAX_CHECK_LINES:
            lines += f"\n…and {len(failing) - _MAX_CHECK_LINES} more"
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": lines}})

    # Minimal incident references (ADR 0034 #761): one shared-format line per
    # failing check with an active incident. Rich formatting defers to #773.
    if report.incidents:
        incident_lines = "\n".join(
            f"_{render.incident_line(card)}_" for card in report.incidents[:_MAX_CHECK_LINES]
        )
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": incident_lines}})

    # A "View run" button deep-links to the run-detail page (when a public base URL
    # is configured; otherwise there's no link to offer).
    if report.run_url:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "View run"},
                        "url": report.run_url,
                    }
                ],
            }
        )

    # `<!channel>` escalates a critical breach to everyone in the channel.
    if route.mention_channel:
        blocks.insert(
            0, {"type": "section", "text": {"type": "mrkdwn", "text": "<!channel> *CRITICAL*"}}
        )

    return {"text": headline, "blocks": blocks}


def render_slack_health_message(report: ConnectionHealthReport) -> dict[str, object]:
    """The Slack payload for a connection poll-health edge (#837)."""
    headline = render.health_headline(report)
    emoji = ":rotating_light:" if report.is_failing else ":white_check_mark:"
    blocks: list[dict[str, object]] = [
        {"type": "header", "text": {"type": "plain_text", "text": f"{emoji} {headline}"[:150]}},
        {
            "type": "section",
            "fields": [
                {"type": "mrkdwn", "text": f"*{label}:*\n{value}"}
                for label, value in render.health_facts(report)
            ],
        },
        {"type": "section", "text": {"type": "mrkdwn", "text": render.health_impact(report)}},
    ]
    if report.connection_url:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "View connection"},
                        "url": report.connection_url,
                    }
                ],
            }
        )
    return {"text": headline, "blocks": blocks}


def render_slack_signal_message(report: WorkspaceSignalReport) -> dict[str, object]:
    """The Slack payload for the workspace poll-staleness edge (#1052). No action
    button — there is no single connection to link; the signal is that none of them
    are being polled.
    """
    headline = render.signal_headline(report)
    emoji = ":rotating_light:" if report.is_failing else ":white_check_mark:"
    blocks: list[dict[str, object]] = [
        {"type": "header", "text": {"type": "plain_text", "text": f"{emoji} {headline}"[:150]}},
        {
            "type": "section",
            "fields": [
                {"type": "mrkdwn", "text": f"*{label}:*\n{value}"}
                for label, value in render.signal_facts(report)
            ],
        },
        {"type": "section", "text": {"type": "mrkdwn", "text": render.signal_impact(report)}},
    ]
    return {"text": headline, "blocks": blocks}


def _check_line(check: CheckReport) -> str:
    """One failing check as a Slack mrkdwn bullet: name · status · expected-vs-
    observed · redacted sample (via the shared :mod:`render` formatter).
    """
    line = f"• *{check.check_name}* — `{check.status}`"
    detail = render.check_detail(check)
    return f"{line} — {detail}" if detail else line


class SlackPublisher:
    """Posts a run's report to a workspace Slack incoming webhook."""

    def __init__(
        self,
        *,
        secret_store: SecretStore,
        webhook_secret_name: str | None,
        allowed_hosts: tuple[str, ...],
        timeout: float = _POST_TIMEOUT_SECONDS,
    ) -> None:
        self._secret_store = secret_store
        self._webhook_secret_name = webhook_secret_name
        self._allowed_hosts = allowed_hosts
        self._timeout = timeout

    def publish(self, session: Session, report: RunReport) -> list[DeliveryOutcome]:
        """Deliver to Slack per the run's suite notification policy; one outcome per
        destination it was due to reach (#2639).
        """
        config = notification_service.get_config(session, report.suite_id)
        if config is not None and not config.enabled:
            return []
        policy = config.alert_on if config is not None else notification_service.DEFAULT_ALERT_ON
        route = route_for(report, policy)
        if not route.should_send:
            return []
        primary: str | DeliveryReason | None
        try:
            primary = notification_service.resolve_slack_webhook(
                config,
                secret_store=self._secret_store,
                workspace_secret_name=self._webhook_secret_name,
            )
        except SecretStoreUnavailableError:
            primary = DeliveryReason.SECRET_STORE_UNAVAILABLE
        targets, outcomes = delivery.split_targets(
            "slack",
            primary,
            channel_service.resolve_channel_webhook_targets(
                session, report.suite_id, channel_type="slack", secret_store=self._secret_store
            ),
            redeliver_only=report.redeliver_only,
        )
        payload = render_slack_message(report, route)

        def allowed(webhook: str) -> bool:
            if self._webhook_allowed(webhook):
                return True
            log.warning("slack_webhook_not_allowed", run_id=str(report.run_id))
            return False

        def send(webhook: str) -> None:
            response = httpx.post(webhook, json=payload, timeout=self._timeout)
            response.raise_for_status()
            usage_telemetry.emit(
                usage_telemetry.UsageEvent.ALERT_DELIVERED, session=session, channel="slack"
            )
            log.info(
                "slack_alert_sent",
                run_id=str(report.run_id),
                suite=report.suite_name,
                worst_severity=report.worst_severity,
                urgency=route.urgency,
                failed_checks=report.failed_checks,
            )

        def on_error(exc: BaseException) -> None:
            log.error("slack_destination_send_failed", run_id=str(report.run_id), exc_info=exc)

        outcomes += delivery.send_to_each(
            targets,
            send,
            url_of=str,
            allowed=allowed,
            on_error=on_error,
            log_context={"run_id": str(report.run_id), "channel_type": "slack"},
        )
        if outcomes and not any(o.status == delivery.DELIVERED for o in outcomes):
            # Every destination failed/was blocked — restores the aggregate
            # signal CompositePublisher's own try/except used to see when this
            # method simply raised (pre-#1514).
            log.warning(
                "channel_publish_failed", channel="SlackPublisher", run_id=str(report.run_id)
            )
        return outcomes

    def publish_health(self, session: Session, report: ConnectionHealthReport) -> bool:
        """Post a connection poll-health edge to the **workspace** Slack webhook (#837)."""
        webhook = notification_service.resolve_slack_webhook(
            None,
            secret_store=self._secret_store,
            workspace_secret_name=self._webhook_secret_name,
        )
        if not webhook:
            return False
        if not self._webhook_allowed(webhook):
            log.warning("slack_webhook_not_allowed", connection_id=str(report.connection_id))
            return False
        response = httpx.post(
            webhook, json=render_slack_health_message(report), timeout=self._timeout
        )
        response.raise_for_status()
        log.info(
            "slack_health_alert_sent",
            connection_id=str(report.connection_id),
            state=report.state,
            consecutive_failures=report.consecutive_failures,
        )
        return True

    def publish_workspace_signal(self, session: Session, report: WorkspaceSignalReport) -> bool:
        """Post the workspace poll-staleness edge (#1052) to the workspace Slack
        webhook — same resolution as :meth:`publish_health`, but returning whether a
        message was actually posted (``False`` when unconfigured/ineligible — a quiet
        skip must not read as delivered).
        """
        webhook = notification_service.resolve_slack_webhook(
            None,
            secret_store=self._secret_store,
            workspace_secret_name=self._webhook_secret_name,
        )
        if not webhook:
            return False
        if not self._webhook_allowed(webhook):
            log.warning("slack_webhook_not_allowed", signal="poll_staleness")
            return False
        response = httpx.post(
            webhook, json=render_slack_signal_message(report), timeout=self._timeout
        )
        response.raise_for_status()
        log.info(
            "slack_staleness_alert_sent",
            state=report.state,
            signal=type(report).__name__,
        )
        return True

    def _webhook_allowed(self, webhook: str) -> bool:
        """SSRF guard at the request sink: only POST to an https URL on an allowlisted Slack host.
        The scheme check matters for the WORKSPACE webhook too — it's never write-validated
        (only per-suite webhooks are), so an http:// workspace URL would otherwise be POSTed in
        cleartext (#639 review).
        """
        parsed = urlparse(webhook)
        host = (parsed.hostname or "").lower()
        return parsed.scheme == "https" and any(
            host == a or host.endswith(f".{a}") for a in self._allowed_hosts
        )

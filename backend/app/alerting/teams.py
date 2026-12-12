"""The v1 ``ResultPublisher`` — posts a run's report as a Teams Adaptive Card."""

from __future__ import annotations

from urllib.parse import urlparse

import httpx
from sqlalchemy.orm import Session

from backend.app.alerting import delivery
from backend.app.alerting.base import ConnectionHealthReport, RunReport, WorkspaceSignalReport
from backend.app.alerting.card import (
    render_teams_health_message,
    render_teams_message,
    render_teams_signal_message,
)
from backend.app.alerting.delivery import DeliveryOutcome, DeliveryReason
from backend.app.alerting.routing import route_for
from backend.app.core import usage_telemetry
from backend.app.core.logging import get_logger
from backend.app.core.secrets import SecretStore, SecretStoreUnavailableError
from backend.app.services import channel_service, notification_service

log = get_logger(__name__)

_POST_TIMEOUT_SECONDS = 10.0


class TeamsPublisher:
    """Posts an Adaptive Card to the webhook resolved for the run's suite."""

    def __init__(
        self,
        *,
        secret_store: SecretStore,
        workspace_secret_name: str | None,
        timeout: float = _POST_TIMEOUT_SECONDS,
    ) -> None:
        self._secret_store = secret_store
        self._workspace_secret_name = workspace_secret_name
        self._timeout = timeout

    def publish(self, session: Session, report: RunReport) -> list[DeliveryOutcome]:
        """Deliver the run's card per its suite's notification config; one outcome per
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
            primary = notification_service.resolve_webhook(
                config,
                secret_store=self._secret_store,
                workspace_secret_name=self._workspace_secret_name,
            )
        except SecretStoreUnavailableError:
            primary = DeliveryReason.SECRET_STORE_UNAVAILABLE
        targets, outcomes = delivery.split_targets(
            "teams",
            primary,
            channel_service.resolve_channel_webhook_targets(
                session, report.suite_id, channel_type="teams", secret_store=self._secret_store
            ),
            redeliver_only=report.redeliver_only,
        )
        payload = render_teams_message(report, route)

        def allowed(webhook: str) -> bool:
            if _webhook_allowed(webhook):
                return True
            log.warning("teams_webhook_host_not_allowed", run_id=str(report.run_id))
            return False

        def send(webhook: str) -> None:
            response = httpx.post(webhook, json=payload, timeout=self._timeout)
            response.raise_for_status()
            usage_telemetry.emit(
                usage_telemetry.UsageEvent.ALERT_DELIVERED, session=session, channel="teams"
            )
            log.info(
                "teams_alert_sent",
                run_id=str(report.run_id),
                suite=report.suite_name,
                worst_severity=report.worst_severity,
                urgency=route.urgency,
                failed_checks=report.failed_checks,
            )

        def on_error(exc: BaseException) -> None:
            # One bad destination must not block delivery to the others.
            log.error("teams_destination_send_failed", run_id=str(report.run_id), exc_info=exc)

        # The same URL twice (a channel points at what the suite's own field resolves to)
        # sends once.
        outcomes += delivery.send_to_each(
            targets,
            send,
            url_of=str,
            allowed=allowed,
            on_error=on_error,
            log_context={"run_id": str(report.run_id), "channel_type": "teams"},
        )
        if outcomes and not any(o.status == delivery.DELIVERED for o in outcomes):
            # Every destination failed/was blocked — the aggregate signal
            # CompositePublisher's own try/except used to see when this method
            # simply raised (pre-#1514); restored here since fan-out means a
            # per-destination failure alone must never propagate and abort the
            # other channel types' delivery.
            log.warning(
                "channel_publish_failed", channel="TeamsPublisher", run_id=str(report.run_id)
            )
        return outcomes

    def publish_health(self, session: Session, report: ConnectionHealthReport) -> bool:
        """Post a connection poll-health edge to the **workspace** webhook (#837)."""
        webhook = notification_service.resolve_webhook(
            None,
            secret_store=self._secret_store,
            workspace_secret_name=self._workspace_secret_name,
        )
        if not webhook:
            return False
        if not _webhook_allowed(webhook):
            log.warning("teams_webhook_host_not_allowed", connection_id=str(report.connection_id))
            return False
        response = httpx.post(
            webhook, json=render_teams_health_message(report), timeout=self._timeout
        )
        response.raise_for_status()
        log.info(
            "teams_health_alert_sent",
            connection_id=str(report.connection_id),
            state=report.state,
            consecutive_failures=report.consecutive_failures,
        )
        return True

    def publish_workspace_signal(self, session: Session, report: WorkspaceSignalReport) -> bool:
        """Post the workspace poll-staleness edge (#1052) to the workspace webhook — same
        resolution as :meth:`publish_health`, but returning **whether a message was actually
        posted**: an unconfigured/ineligible webhook is ``False``, never a quiet success (review
        finding — the delivered-first flag must not be stamped by a channel that sent nothing).
        """
        webhook = notification_service.resolve_webhook(
            None,
            secret_store=self._secret_store,
            workspace_secret_name=self._workspace_secret_name,
        )
        if not webhook:
            return False
        if not _webhook_allowed(webhook):
            log.warning("teams_webhook_host_not_allowed", signal="poll_staleness")
            return False
        response = httpx.post(
            webhook, json=render_teams_signal_message(report), timeout=self._timeout
        )
        response.raise_for_status()
        log.info(
            "teams_staleness_alert_sent",
            state=report.state,
            signal=type(report).__name__,
        )
        return True


def _webhook_allowed(webhook: str) -> bool:
    """SSRF guard at the request sink: the webhook is user-supplied, so only post to an
    **https** URL on an allowlisted host. upsert validates on write; this re-checks at
    send time (rotated / workspace secrets — defence in depth), and is shared by the run +
    health paths so the two can't drift apart on which hosts are reachable.
    """
    parsed = urlparse(webhook)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and any(
        host == allowed or host.endswith(f".{allowed}")
        for allowed in notification_service.allowed_webhook_hosts()
    )

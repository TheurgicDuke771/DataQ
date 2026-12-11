"""Per-destination delivery outcomes of a run alert (#2639).

A publisher reports one :class:`DeliveryOutcome` per destination it was due to send to; the
dispatcher persists them (``services.delivery_service``) and dedup reads them back, so an alert
lost to an outage is not counted as alerted. A reason is a code from :class:`DeliveryReason`,
never exception text: webhook URLs and SMTP replies can carry secrets and addresses.
"""

from __future__ import annotations

import smtplib
import ssl
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Literal

import httpx

from backend.app.core.secrets import SecretNotFoundError, SecretStoreUnavailableError

DeliveryStatus = Literal["delivered", "failed", "skipped"]
DELIVERED: Final[DeliveryStatus] = "delivered"
FAILED: Final[DeliveryStatus] = "failed"
SKIPPED: Final[DeliveryStatus] = "skipped"

#: `destination_key` of the suite's own destination of a type: its per-suite override, else the
#: workspace default. A linked channel's key is its id.
SUITE_DESTINATION_KEY: Final = "suite"


class DeliveryReason(StrEnum):
    """Why a destination did not receive an alert. The closed vocabulary is the redaction."""

    #: The receiver answered 4xx: the URL was revoked, auth failed, or the payload was refused.
    REJECTED = "rejected"
    #: The receiver answered 5xx.
    RECEIVER_ERROR = "receiver_error"
    TIMEOUT = "timeout"
    #: Connection, DNS or TLS failure.
    UNREACHABLE = "unreachable"
    #: The destination failed DataQ's send-time host check (allowlist / private address).
    NOT_ALLOWED = "destination_not_allowed"
    #: The destination's secret is gone from the secret store.
    SECRET_MISSING = "secret_missing"  # noqa: S105 — a reason code, not a secret
    SECRET_STORE_UNAVAILABLE = "secret_store_unavailable"  # noqa: S105 — a reason code
    #: The channel type's transport is not configured (email without SMTP settings).
    NOT_CONFIGURED = "not_configured"
    SMTP_AUTH = "smtp_auth"
    #: The SMTP server refused the message, its sender or every recipient.
    SMTP_REFUSED = "smtp_refused"
    UNKNOWN = "unknown"
    #: Skipped: a repeat of an alert this destination already received.
    REPEAT = "repeat_alert"
    #: Skipped: a redelivery was owed, but the suite no longer has this destination.
    NO_LONGER_CONFIGURED = "no_longer_configured"


#: The fixed sentence each reason reads as on the API, MCP and UI.
REASON_TEXT: Final[dict[DeliveryReason, str]] = {
    DeliveryReason.REJECTED: (
        "The receiver refused the message (HTTP 4xx): the webhook may have been revoked or "
        "its URL changed."
    ),
    DeliveryReason.RECEIVER_ERROR: "The receiver failed to handle the message (HTTP 5xx).",
    DeliveryReason.TIMEOUT: "The receiver did not answer in time.",
    DeliveryReason.UNREACHABLE: "The receiver could not be reached (network, DNS or TLS).",
    DeliveryReason.NOT_ALLOWED: (
        "The destination's host is not on DataQ's allowed list for this channel type, so "
        "nothing was sent."
    ),
    DeliveryReason.SECRET_MISSING: (
        "The destination's secret is missing from the secret store, so nothing was sent."
    ),
    DeliveryReason.SECRET_STORE_UNAVAILABLE: (
        "The secret store could not be reached, so nothing was sent."
    ),
    DeliveryReason.NOT_CONFIGURED: (
        "Email has recipients but the workspace SMTP settings are incomplete, so nothing was "
        "sent."
    ),
    DeliveryReason.SMTP_AUTH: "The SMTP server rejected DataQ's login.",
    DeliveryReason.SMTP_REFUSED: "The SMTP server refused the message, sender or recipients.",
    DeliveryReason.UNKNOWN: "The send failed for a reason DataQ did not classify.",
    DeliveryReason.REPEAT: "A repeat of an alert this destination already received.",
    DeliveryReason.NO_LONGER_CONFIGURED: (
        "A retry was due, but the suite no longer has this destination."
    ),
}


def reason_text(reason: str | None) -> str | None:
    """The fixed sentence for a stored reason code; ``None`` for no reason or an unknown code."""
    if reason is None:
        return None
    try:
        return REASON_TEXT[DeliveryReason(reason)]
    except ValueError:
        return None


@dataclass(frozen=True)
class Destination:
    """One place a run alert goes: a linked channel, or the suite's own destination."""

    channel_type: str
    channel_id: uuid.UUID | None = None

    @property
    def key(self) -> str:
        return str(self.channel_id) if self.channel_id is not None else SUITE_DESTINATION_KEY


@dataclass(frozen=True)
class DeliveryOutcome:
    destination: Destination
    status: DeliveryStatus
    reason: DeliveryReason | None = None
    http_status: int | None = None


def delivered(destination: Destination) -> DeliveryOutcome:
    return DeliveryOutcome(destination, DELIVERED)


def failed(destination: Destination, reason: DeliveryReason) -> DeliveryOutcome:
    return DeliveryOutcome(destination, FAILED, reason)


def failed_from(destination: Destination, exc: BaseException) -> DeliveryOutcome:
    reason, http_status = classify_delivery_error(exc)
    return DeliveryOutcome(destination, FAILED, reason, http_status)


def classify_delivery_error(exc: BaseException) -> tuple[DeliveryReason, int | None]:
    """The reason code (and HTTP status, when there is one) for a failed send. Reads only the
    exception's TYPE and status code, never its message. Never raises.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        reason = DeliveryReason.RECEIVER_ERROR if status >= 500 else DeliveryReason.REJECTED
        return reason, status
    if isinstance(exc, httpx.TimeoutException | TimeoutError):
        return DeliveryReason.TIMEOUT, None
    if isinstance(exc, SecretNotFoundError):
        return DeliveryReason.SECRET_MISSING, None
    if isinstance(exc, SecretStoreUnavailableError):
        return DeliveryReason.SECRET_STORE_UNAVAILABLE, None
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return DeliveryReason.SMTP_AUTH, None
    # Every smtplib error is an OSError: the transport-level ones first, then the replies.
    if isinstance(exc, smtplib.SMTPConnectError | smtplib.SMTPServerDisconnected):
        return DeliveryReason.UNREACHABLE, None
    if isinstance(exc, smtplib.SMTPException):
        return DeliveryReason.SMTP_REFUSED, None
    if isinstance(exc, httpx.TransportError | ssl.SSLError | OSError):
        return DeliveryReason.UNREACHABLE, None
    return DeliveryReason.UNKNOWN, None


def wanted(redeliver_only: frozenset[Destination] | None, destination: Destination) -> bool:
    """Whether this run's alert goes to ``destination``: every destination for a new alert,
    only the listed ones for a repeat (see ``dispatch.publish_run_outcome``).
    """
    return redeliver_only is None or destination in redeliver_only


def split_targets[T](
    channel_type: str,
    suite_target: T | DeliveryReason | None,
    channel_targets: Iterable[tuple[uuid.UUID, T | DeliveryReason]],
    *,
    redeliver_only: frozenset[Destination] | None,
) -> tuple[list[tuple[Destination, T]], list[DeliveryOutcome]]:
    """The destinations this run's alert goes to, as ``(destination, target)`` pairs to send,
    and a failed outcome for each that could not be resolved. ``suite_target`` is the suite's
    own destination (``None`` when it has none); the others are its linked channels.
    """
    pairs: list[tuple[Destination, T | DeliveryReason]] = []
    if suite_target is not None:
        pairs.append((Destination(channel_type), suite_target))
    pairs += [(Destination(channel_type, cid), target) for cid, target in channel_targets]
    sendable: list[tuple[Destination, T]] = []
    unresolved: list[DeliveryOutcome] = []
    for destination, target in pairs:
        if not wanted(redeliver_only, destination):
            continue
        if isinstance(target, DeliveryReason):
            unresolved.append(failed(destination, target))
        else:
            sendable.append((destination, target))
    if redeliver_only is not None:
        # A destination owed a redelivery that this suite no longer has (its override and the
        # workspace default removed, or the channel's destination cleared): close its failure,
        # or every later repeat would be sent for it and reach nothing.
        present = {destination for destination, _ in pairs}
        unresolved += [
            DeliveryOutcome(destination, SKIPPED, DeliveryReason.NO_LONGER_CONFIGURED)
            for destination in redeliver_only
            if destination.channel_type == channel_type and destination not in present
        ]
    return sendable, unresolved


def send_to_each[T](
    targets: Iterable[tuple[Destination, T]],
    send: Callable[[T], None],
    *,
    url_of: Callable[[T], str],
    allowed: Callable[[T], bool],
    on_error: Callable[[BaseException], None],
) -> list[DeliveryOutcome]:
    """Send once per distinct URL (to the first target with it) and give every destination
    behind that URL the outcome: two destinations that resolve to the same URL receive one
    message, and both record it. One failing URL never stops the others.
    """
    by_url: dict[str, tuple[T, list[Destination]]] = {}
    for destination, target in targets:
        by_url.setdefault(url_of(target), (target, []))[1].append(destination)
    outcomes: list[DeliveryOutcome] = []
    for target, destinations in by_url.values():
        if not allowed(target):
            outcomes += [failed(d, DeliveryReason.NOT_ALLOWED) for d in destinations]
            continue
        try:
            send(target)
        except Exception as exc:
            on_error(exc)
            outcomes += [failed_from(d, exc) for d in destinations]
            continue
        outcomes += [delivered(d) for d in destinations]
    return outcomes

"""One bounded retry within a publish, only for a failure that provably delivered nothing."""

from __future__ import annotations

import smtplib
import ssl
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from structlog.testing import capture_logs

from backend.app.alerting import delivery
from backend.app.alerting.delivery import Destination


def _status(code: int, url: str = "https://hooks.example/a") -> httpx.HTTPStatusError:
    request = httpx.Request("POST", url)
    return httpx.HTTPStatusError(
        "boom", request=request, response=httpx.Response(code, request=request)
    )


def _cert_rejected() -> httpx.ConnectError:
    try:
        try:
            raise ssl.SSLCertVerificationError("certificate verify failed")
        except ssl.SSLError as inner:
            raise httpx.ConnectError("tls") from inner
    except httpx.ConnectError as exc:
        return exc


class _Receiver:
    """Fails each URL with its queued errors, then accepts. Each attempt takes `cost_s`."""

    def __init__(
        self,
        errors: dict[str, list[BaseException]],
        clock: list[float] | None = None,
        cost_s: float = 0.0,
    ) -> None:
        self.errors = errors
        self.calls: list[str] = []
        self._clock = clock
        self._cost = cost_s

    def __call__(self, url: str) -> None:
        self.calls.append(url)
        if self._clock is not None:
            self._clock[0] += self._cost
        queue = self.errors.get(url, [])
        if queue:
            raise queue.pop(0)


def _send(
    receiver: _Receiver,
    urls: list[str],
    *,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
    allowed: Callable[[str], bool] = lambda _u: True,
    on_error: Callable[[BaseException], None] | None = None,
) -> list[Any]:
    kwargs: dict[str, Any] = {"sleep": sleep or (lambda _s: None)}
    if clock is not None:
        kwargs["clock"] = clock
    return delivery.send_to_each(
        [
            (Destination("webhook", None if i == 0 else uuid.UUID(int=i)), url)
            for i, url in enumerate(urls)
        ],
        receiver,
        url_of=str,
        allowed=allowed,
        on_error=on_error or (lambda _e: None),
        log_context={"run_id": "r1", "channel_type": "webhook"},
        **kwargs,
    )


@pytest.mark.parametrize(
    "first",
    [
        _status(503),
        _status(429),
        _status(408),
        httpx.ConnectError("refused"),
        httpx.ConnectTimeout("slow"),
        httpx.PoolTimeout("pool"),
    ],
    ids=["503", "429", "408", "connect_error", "connect_timeout", "pool_timeout"],
)
def test_a_failure_that_delivered_nothing_is_retried_once(first: BaseException) -> None:
    waits: list[float] = []
    receiver = _Receiver({"a": [first]})
    (outcome,) = _send(receiver, ["a"], sleep=waits.append)
    assert receiver.calls == ["a", "a"]
    assert waits == [delivery.RETRY_BACKOFF_S]
    assert (outcome.status, outcome.reason) == ("delivered", None)


@pytest.mark.parametrize(
    ("first", "reason"),
    [
        (_status(404), "rejected"),
        (_status(500), "receiver_error"),
        (_status(502), "receiver_error"),
        (_status(504), "receiver_error"),
        (httpx.ReadTimeout("slow"), "timeout"),
        (httpx.WriteTimeout("slow"), "timeout"),
        (_cert_rejected(), "unreachable"),
        (ValueError("bad payload"), "unknown"),
    ],
    ids=["404", "500", "502", "504", "read_timeout", "write_timeout", "bad_cert", "unknown"],
)
def test_a_failure_that_may_have_delivered_or_will_recur_is_not_retried(
    first: BaseException, reason: str
) -> None:
    """A gateway error or a read timeout can follow a delivery: retrying would post twice."""
    waits: list[float] = []
    receiver = _Receiver({"a": [first]})
    (outcome,) = _send(receiver, ["a"], sleep=waits.append)
    assert receiver.calls == ["a"] and waits == []
    assert (outcome.status, outcome.reason) == ("failed", reason)


def test_a_second_failure_is_recorded_with_its_own_reason() -> None:
    receiver = _Receiver({"a": [_status(503), _status(401)]})
    (outcome,) = _send(receiver, ["a"])
    assert receiver.calls == ["a", "a"]
    assert (outcome.status, outcome.reason, outcome.http_status) == ("failed", "rejected", 401)


def test_several_failures_share_one_backoff_after_every_first_attempt() -> None:
    waits: list[float] = []
    receiver = _Receiver({"a": [_status(503)], "b": [httpx.ConnectError("x")]})
    outcomes = _send(receiver, ["a", "ok", "b"], sleep=waits.append)
    assert receiver.calls == ["a", "ok", "b", "a", "b"], "first attempts all go out first"
    assert waits == [delivery.RETRY_BACKOFF_S]
    assert {o.status for o in outcomes} == {"delivered"}


def test_no_retry_starts_after_the_deadline_and_a_skipped_one_keeps_the_first_reason() -> None:
    """Each attempt takes 5 s against a 20 s deadline: the first pass ends at 15 s, the
    backoff at 17 s, `a`'s retry at 22 s; `b` and `c` are past the deadline."""
    now = [0.0]
    receiver = _Receiver(
        {"a": [_status(503)], "b": [_status(503), _status(401)], "c": [_status(503)]},
        now,
        cost_s=5.0,
    )
    errors: list[BaseException] = []
    with capture_logs() as logs:
        outcomes = _send(
            receiver,
            ["a", "b", "c"],
            sleep=lambda s: now.__setitem__(0, now[0] + s),
            clock=lambda: now[0],
            on_error=errors.append,
        )

    assert receiver.calls == ["a", "b", "c", "a"]
    assert [(o.status, o.reason) for o in outcomes] == [
        ("delivered", None),
        ("failed", "receiver_error"),
        ("failed", "receiver_error"),
    ]
    assert len(errors) == 2, "on_error once per failed URL, never for the recovered one"
    skipped = [e for e in logs if e["event"] == "alert_delivery_retry_skipped"]
    assert [(e["run_id"], e["channel_type"], e["reason"]) for e in skipped] == [
        ("r1", "webhook", "receiver_error")
    ] * 2


def test_no_retry_goes_out_without_its_backoff() -> None:
    """With less than the backoff left, a retry would hit a receiver that just said 429 or
    503 at once: it is skipped instead."""
    now = [0.0]
    waits: list[float] = []
    receiver = _Receiver({"a": [_status(429)]}, now, cost_s=delivery.RETRY_BUDGET_S - 1)
    (outcome,) = _send(receiver, ["a"], sleep=waits.append, clock=lambda: now[0])
    assert receiver.calls == ["a"] and waits == []
    assert (outcome.status, outcome.http_status) == ("failed", 429)


def test_one_deadline_covers_every_channel_of_a_publish() -> None:
    """A deadline already spent by earlier channels leaves no retry to a later one."""
    now = [0.0]
    receiver = _Receiver({"a": [_status(503)]})
    with delivery.retry_window(clock=lambda: now[0]):
        now[0] = delivery.RETRY_BUDGET_S + 1
        (outcome,) = _send(receiver, ["a"], clock=lambda: now[0])
        with pytest.raises(httpx.HTTPStatusError):
            delivery.send_with_retry(_raise(_status(503)), clock=lambda: now[0])
    assert receiver.calls == ["a"]
    assert outcome.reason == "receiver_error"


def test_the_composite_publisher_opens_one_retry_window() -> None:
    from backend.app.alerting.composite import CompositePublisher

    seen: list[float | None] = []

    class _Probe:
        def publish(self, _session: Any, _report: Any) -> list[Any]:
            seen.append(delivery._deadline.get())
            return []

    CompositePublisher([_Probe(), _Probe()]).publish(None, None)  # type: ignore[arg-type,list-item]
    assert seen[0] is not None and seen[0] == seen[1]
    assert delivery._deadline.get() is None


def test_the_host_is_checked_again_before_a_retry() -> None:
    checks: list[str] = []

    def _allowed(url: str) -> bool:
        checks.append(url)
        return len(checks) == 1  # resolves somewhere else by the retry

    receiver = _Receiver({"a": [_status(503)]})
    (outcome,) = _send(receiver, ["a"], allowed=_allowed)
    assert receiver.calls == ["a"]
    assert (outcome.status, outcome.reason) == ("failed", "destination_not_allowed")


def test_a_failing_error_report_keeps_every_outcome() -> None:
    def _broken(_exc: BaseException) -> None:
        raise RuntimeError("log handler down")

    receiver = _Receiver({"a": [_status(404)]})
    outcomes = _send(receiver, ["a", "ok"], on_error=_broken)
    assert [o.status for o in outcomes] == ["failed", "delivered"]


def _raise(exc: BaseException) -> Callable[[], None]:
    def _send() -> None:
        raise exc

    return _send


def _flaky(*errors: BaseException) -> tuple[Callable[[], None], list[int]]:
    queue = list(errors)
    calls: list[int] = []

    def _send() -> None:
        calls.append(1)
        if queue:
            raise queue.pop(0)

    return _send, calls


@pytest.mark.parametrize(
    "first",
    [
        delivery.mark_not_delivered(smtplib.SMTPServerDisconnected("dropped at greeting")),
        delivery.mark_not_delivered(ConnectionRefusedError("refused")),
        delivery.mark_not_delivered(TimeoutError("connect timed out")),
        smtplib.SMTPDataError(451, b"try again later"),
        smtplib.SMTPConnectError(421, b"busy"),
    ],
    ids=["dropped_before_send", "refused", "connect_timeout", "smtp_451", "smtp_421"],
)
def test_send_with_retry_retries_an_smtp_failure_that_delivered_nothing(
    first: BaseException,
) -> None:
    send, calls = _flaky(first)
    waits: list[float] = []
    delivery.send_with_retry(send, sleep=waits.append)
    assert calls == [1, 1] and waits == [delivery.RETRY_BACKOFF_S]


@pytest.mark.parametrize(
    "error",
    [
        smtplib.SMTPServerDisconnected("dropped after DATA"),
        smtplib.SMTPAuthenticationError(535, b"no"),
        smtplib.SMTPRecipientsRefused({}),
        smtplib.SMTPDataError(554, b"rejected"),
        delivery.mark_not_delivered(ssl.SSLCertVerificationError("bad cert")),
    ],
    ids=["dropped_after_send", "smtp_auth", "smtp_refused", "smtp_554", "bad_cert"],
)
def test_send_with_retry_never_retries_what_may_have_arrived_or_will_recur(
    error: BaseException,
) -> None:
    send, calls = _flaky(error)
    with pytest.raises(type(error)):
        delivery.send_with_retry(send, sleep=lambda _s: None)
    assert calls == [1]


def test_send_with_retry_raises_the_second_failure_chained_to_the_first() -> None:
    first = delivery.mark_not_delivered(smtplib.SMTPServerDisconnected("1"))
    send, _ = _flaky(first, TimeoutError("2"))
    with pytest.raises(TimeoutError) as caught:
        delivery.send_with_retry(send, sleep=lambda _s: None)
    assert caught.value.__cause__ is first


def test_an_smtp_read_timeout_is_classified_as_a_timeout() -> None:
    plain = smtplib.SMTPServerDisconnected("please run connect() first")
    try:
        try:
            raise TimeoutError("timed out")
        except OSError:
            raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")  # noqa: B904
    except smtplib.SMTPServerDisconnected as exc:
        timed_out = exc
    assert delivery.classify_delivery_error(timed_out)[0] == "timeout"
    assert delivery.classify_delivery_error(plain)[0] == "unreachable"


def _unresolved() -> BaseException:
    from backend.app.services.notification_service import WebhookHostUnresolvedError

    return delivery.mark_not_delivered(
        WebhookHostUnresolvedError("the webhook host did not resolve")
    )


def test_a_host_that_did_not_resolve_is_retried_and_never_sent_to_unchecked() -> None:
    checks: list[str] = []

    def _allowed(url: str) -> bool:
        checks.append(url)
        if len(checks) == 1:
            raise _unresolved()  # DNS down for a moment
        return True

    receiver = _Receiver({})
    waits: list[float] = []
    (outcome,) = _send(receiver, ["a"], allowed=_allowed, sleep=waits.append)
    assert (checks, receiver.calls, waits) == (["a", "a"], ["a"], [delivery.RETRY_BACKOFF_S])
    assert outcome.status == "delivered"


def test_a_host_that_never_resolves_fails_as_unreachable_not_blocked() -> None:
    def _allowed(_url: str) -> bool:
        raise _unresolved()

    receiver = _Receiver({})
    outcomes = _send(receiver, ["a", "b"], allowed=_allowed)
    assert receiver.calls == []
    assert {(o.status, o.reason) for o in outcomes} == {("failed", "unreachable")}

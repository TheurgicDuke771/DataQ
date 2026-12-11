"""One bounded retry within a publish for a transient delivery failure."""

from __future__ import annotations

import smtplib
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from backend.app.alerting import delivery
from backend.app.alerting.delivery import Destination


def _status(code: int, url: str = "https://hooks.example/a") -> httpx.HTTPStatusError:
    request = httpx.Request("POST", url)
    return httpx.HTTPStatusError(
        "boom", request=request, response=httpx.Response(code, request=request)
    )


class _Receiver:
    """Fails each URL with its queued errors, then accepts."""

    def __init__(self, errors: dict[str, list[BaseException]], clock: list[float] | None = None):
        self.errors = errors
        self.calls: list[str] = []
        self._clock = clock

    def __call__(self, url: str) -> None:
        self.calls.append(url)
        if self._clock is not None:
            self._clock[0] += 10.0  # every attempt waits out a 10 s timeout
        queue = self.errors.get(url, [])
        if queue:
            raise queue.pop(0)


def _send(
    receiver: _Receiver,
    urls: list[str],
    *,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
) -> list[Any]:
    errors: list[BaseException] = []
    kwargs: dict[str, Any] = {"sleep": sleep or (lambda _s: None)}
    if clock is not None:
        kwargs["clock"] = clock
    outcomes = delivery.send_to_each(
        [(Destination("webhook", None if i == 0 else _id(i)), url) for i, url in enumerate(urls)],
        receiver,
        url_of=str,
        allowed=lambda _u: True,
        on_error=errors.append,
        **kwargs,
    )
    return outcomes


def _id(i: int) -> Any:
    import uuid

    return uuid.UUID(int=i)


@pytest.mark.parametrize(
    "first",
    [_status(503), httpx.ConnectError("refused"), httpx.ReadTimeout("slow")],
    ids=["receiver_error", "unreachable", "timeout"],
)
def test_a_transient_failure_is_retried_once_and_the_retry_s_outcome_is_recorded(
    first: BaseException,
) -> None:
    waits: list[float] = []
    receiver = _Receiver({"a": [first]})
    (outcome,) = _send(receiver, ["a"], sleep=waits.append)
    assert receiver.calls == ["a", "a"]
    assert waits == [delivery.RETRY_BACKOFF_S]
    assert (outcome.status, outcome.reason) == ("delivered", None)


@pytest.mark.parametrize(
    ("first", "reason"),
    [(_status(404), "rejected"), (ValueError("bad payload"), "unknown")],
)
def test_a_refusal_is_not_retried(first: BaseException, reason: str) -> None:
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


def test_several_failures_share_one_backoff_and_others_are_not_delayed() -> None:
    waits: list[float] = []
    receiver = _Receiver({"a": [_status(502)], "b": [httpx.ConnectError("x")]})
    outcomes = _send(receiver, ["a", "ok", "b"], sleep=waits.append)
    assert receiver.calls == ["a", "ok", "b", "a", "b"], "first attempts all go out first"
    assert waits == [delivery.RETRY_BACKOFF_S]
    assert {o.status for o in outcomes} == {"delivered"}


def test_hanging_receivers_add_at_most_the_budget_and_one_timeout() -> None:
    """Every attempt times out after 10 s: retries stop starting once the budget is spent."""
    now = [0.0]
    urls = [f"u{i}" for i in range(6)]
    receiver = _Receiver({u: [httpx.ReadTimeout("t"), httpx.ReadTimeout("t")] for u in urls}, now)

    outcomes = _send(
        receiver, urls, sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0]
    )

    first_pass = 6 * 10.0
    added = now[0] - first_pass
    assert added <= delivery.RETRY_BACKOFF_S + delivery.RETRY_BUDGET_S + 10.0
    retried = len(receiver.calls) - len(urls)
    assert 0 < retried < len(urls), "the budget cut the retries short"
    assert all((o.status, o.reason) == ("failed", "timeout") for o in outcomes)


def test_send_with_retry_retries_a_dropped_smtp_connection_once() -> None:
    calls: list[int] = []
    waits: list[float] = []

    def _send() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise smtplib.SMTPServerDisconnected("dropped")

    delivery.send_with_retry(_send, sleep=waits.append)
    assert calls == [1, 1] and waits == [delivery.RETRY_BACKOFF_S]


@pytest.mark.parametrize(
    "error",
    [
        smtplib.SMTPAuthenticationError(535, b"no"),
        smtplib.SMTPRecipientsRefused({}),
    ],
    ids=["smtp_auth", "smtp_refused"],
)
def test_send_with_retry_never_retries_an_smtp_refusal(error: BaseException) -> None:
    calls: list[int] = []

    def _send() -> None:
        calls.append(1)
        raise error

    with pytest.raises(type(error)):
        delivery.send_with_retry(_send, sleep=lambda _s: None)
    assert calls == [1]


def test_send_with_retry_raises_the_second_failure() -> None:
    errors = [smtplib.SMTPServerDisconnected("1"), TimeoutError("2")]

    def _send() -> None:
        raise errors.pop(0)

    with pytest.raises(TimeoutError):
        delivery.send_with_retry(_send, sleep=lambda _s: None)

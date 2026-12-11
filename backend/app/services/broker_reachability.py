"""Whether the broker (Redis) answers, as a signal that never gates or slows a request.

`/readyz` reports it without letting it change the status (#2644): most of the API works
without the broker, and a shared broker's blip would fail every replica at once. The API's
lifespan probes on its own schedule, so the state and its log events do not depend on
anything polling `/readyz`.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from typing import Literal

import structlog

from backend.app.services.failure_classifier import classify_failure_category

log = structlog.get_logger(__name__)

BrokerState = Literal["reachable", "unreachable", "unknown"]

_TIMEOUT_S = 2.0
INTERVAL_S = 10.0
#: A result older than this reads `unknown`: a probe hung past its timeouts (DNS is not
#: covered by them) must not keep serving the last answer.
_MAX_AGE_S = 3 * INTERVAL_S


def ping_broker(redis_url: str) -> None:
    """One bounded `PING`; raises on any failure."""
    import redis

    with redis.from_url(
        redis_url, socket_connect_timeout=_TIMEOUT_S, socket_timeout=_TIMEOUT_S
    ) as client:
        client.ping()


class BrokerReachability:
    """The last probe result, `unknown` before the first and once it is too old."""

    def __init__(
        self,
        probe: Callable[[], None],
        *,
        max_age_s: float = _MAX_AGE_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._probe = probe
        self._max_age_s = max_age_s
        self._clock = clock
        self._lock = threading.Lock()
        self._state: BrokerState = "unknown"
        self._checked_at: float | None = None

    def state(self) -> BrokerState:
        with self._lock:
            if self._checked_at is None or self._clock() - self._checked_at > self._max_age_s:
                return "unknown"
            return self._state

    def refresh(self) -> None:
        category: str | None = None
        error_type: str | None = None
        try:
            self._probe()
        except Exception as exc:  # broad: any broker or library failure reads as unreachable
            error_type = type(exc).__name__
            try:
                category = classify_failure_category(exc).value
            except Exception:
                category = "unknown"
        new: BrokerState = "unreachable" if error_type else "reachable"
        with self._lock:
            old = self._state
            self._state = new
            self._checked_at = self._clock()
        if new == old:
            return
        # Category and type only: the exception text carries the broker's host.
        if new == "unreachable":
            log.warning("broker_unreachable", category=category, error_type=error_type)
        elif old == "unreachable":
            log.info("broker_reachable_again")


async def probe_loop(
    reachability: BrokerReachability, stop: asyncio.Event, interval_s: float = INTERVAL_S
) -> None:
    """Probe every `interval_s` until `stop` is set; one probe in flight at a time."""
    while not stop.is_set():
        try:
            await asyncio.to_thread(reachability.refresh)
        except Exception:
            log.exception("broker_probe_failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_s)
        except TimeoutError:
            continue

"""Whether the broker (Redis) answers, as a cached signal that never gates or slows a request.

`/readyz` reports it without letting it change the status (#2644): most of the API works
without the broker, and a shared broker's blip would fail every replica at once.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Literal

import structlog

from backend.app.services.failure_classifier import classify_broker_reason

log = structlog.get_logger(__name__)

BrokerState = Literal["reachable", "unreachable", "unknown"]

_TIMEOUT_S = 2.0
_TTL_S = 10.0


def ping_broker(redis_url: str) -> None:
    """One bounded `PING`; raises on any failure."""
    import redis

    with redis.from_url(
        redis_url, socket_connect_timeout=_TIMEOUT_S, socket_timeout=_TIMEOUT_S
    ) as client:
        client.ping()


class BrokerReachability:
    """Serves the last probe result and refreshes it on a background thread once it is stale."""

    def __init__(
        self,
        probe: Callable[[], None],
        *,
        ttl_s: float = _TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._probe = probe
        self._ttl_s = ttl_s
        self._clock = clock
        self._lock = threading.Lock()
        self._state: BrokerState = "unknown"
        self._checked_at: float | None = None
        self._refreshing = False

    def state(self) -> BrokerState:
        with self._lock:
            stale = self._checked_at is None or self._clock() - self._checked_at >= self._ttl_s
            start = stale and not self._refreshing
            if start:
                self._refreshing = True
            state = self._state
        if start:
            threading.Thread(target=self.refresh, name="broker-reachability", daemon=True).start()
        return state

    def refresh(self) -> None:
        reason: str | None = None
        try:
            self._probe()
        except Exception as exc:  # broad: any broker or library failure reads as unreachable
            reason = classify_broker_reason(exc)
        new: BrokerState = "unreachable" if reason else "reachable"
        with self._lock:
            old = self._state
            self._state = new
            self._checked_at = self._clock()
            self._refreshing = False
        if new != old:
            if reason:
                log.warning("broker_unreachable", reason=reason)
            elif old == "unreachable":
                log.info("broker_reachable_again")

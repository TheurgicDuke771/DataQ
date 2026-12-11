import threading

import pytest
import redis
from structlog.testing import capture_logs

from backend.app.services import broker_reachability as mod
from backend.app.services.broker_reachability import BrokerReachability

_SECRET_URL_ERROR = "Error 111 connecting to redis-prod.internal:6379 (redis://:hunter2@redis-prod)"


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Probe:
    def __init__(self) -> None:
        self.calls = 0
        self.error: Exception | None = None

    def __call__(self) -> None:
        self.calls += 1
        if self.error is not None:
            raise self.error


def test_unknown_until_the_first_probe_lands() -> None:
    probe = _Probe()
    br = BrokerReachability(probe, clock=_Clock())
    assert br._state == "unknown"
    br.refresh()
    assert br.state() == "reachable"


def test_a_failed_probe_reads_unreachable() -> None:
    probe = _Probe()
    probe.error = redis.ConnectionError(_SECRET_URL_ERROR)
    br = BrokerReachability(probe, clock=_Clock())
    br.refresh()
    assert br._state == "unreachable"


def test_refreshes_only_once_the_result_is_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[object] = []

    class _NoThread:
        def __init__(self, target: object, **_k: object) -> None:
            started.append(target)

        def start(self) -> None:
            pass

    monkeypatch.setattr(threading, "Thread", _NoThread)
    clock = _Clock()
    br = BrokerReachability(_Probe(), ttl_s=10.0, clock=clock)
    br.refresh()

    clock.now += 9.9
    br.state()
    assert started == []

    clock.now += 0.1
    br.state()
    br.state()
    assert len(started) == 1, "one refresh in flight at a time"


def test_a_hanging_broker_never_blocks_the_caller() -> None:
    release = threading.Event()
    entered = threading.Event()

    def _hanging() -> None:
        entered.set()
        release.wait(5)

    br = BrokerReachability(_hanging, clock=_Clock())
    try:
        assert br.state() == "unknown"
        assert entered.wait(2), "the refresh runs on its own thread"
        assert br.state() == "unknown"
    finally:
        release.set()


def test_logs_a_change_once_without_the_url_or_host() -> None:
    probe = _Probe()
    probe.error = redis.ConnectionError(_SECRET_URL_ERROR)
    clock = _Clock()
    br = BrokerReachability(probe, clock=clock)
    with capture_logs() as logs:
        br.refresh()
        br.refresh()
        probe.error = None
        br.refresh()
        br.refresh()

    assert [e["event"] for e in logs] == ["broker_unreachable", "broker_reachable_again"]
    flat = repr(logs)
    for leak in ("hunter2", "redis-prod", "6379", "redis://"):
        assert leak not in flat


def test_ping_broker_bounds_both_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    class _Client:
        def __enter__(self) -> "_Client":
            return self

        def __exit__(self, *_a: object) -> None:
            pass

        def ping(self) -> bool:
            return True

    def _from_url(url: str, **kwargs: object) -> _Client:
        seen.update(kwargs)
        return _Client()

    monkeypatch.setattr(redis, "from_url", _from_url)
    mod.ping_broker("redis://localhost:6379/0")
    assert seen == {"socket_connect_timeout": 2.0, "socket_timeout": 2.0}

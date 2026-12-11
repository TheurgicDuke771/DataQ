import asyncio

import pytest
import redis
from structlog.testing import capture_logs

from backend.app.services import broker_reachability as mod
from backend.app.services.broker_reachability import BrokerReachability, probe_loop

_SECRET_URL_ERROR = (
    "Error 111 connecting to redis://:hunter2@redis-prod.internal:6379. Connection refused."
)
_LEAKS = ("hunter2", "redis-prod", "6379", "redis://")


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Probe:
    def __init__(self) -> None:
        self.calls = 0
        self.error: BaseException | None = None

    def __call__(self) -> None:
        self.calls += 1
        if self.error is not None:
            raise self.error


def test_unknown_until_the_first_probe_lands() -> None:
    br = BrokerReachability(_Probe(), clock=_Clock())
    assert br.state() == "unknown"
    br.refresh()
    assert br.state() == "reachable"


def test_a_failed_probe_reads_unreachable() -> None:
    probe = _Probe()
    probe.error = redis.ConnectionError(_SECRET_URL_ERROR)
    br = BrokerReachability(probe, clock=_Clock())
    br.refresh()
    assert br.state() == "unreachable"


def test_a_result_too_old_reads_unknown() -> None:
    """A probe hung past its timeouts (DNS is not covered) must not keep serving its last answer."""
    clock = _Clock()
    br = BrokerReachability(_Probe(), max_age_s=30.0, clock=clock)
    br.refresh()
    clock.now += 30.0
    assert br.state() == "reachable"
    clock.now += 0.1
    assert br.state() == "unknown"


def test_logs_a_change_once_without_the_url_or_host() -> None:
    probe = _Probe()
    probe.error = redis.ConnectionError(_SECRET_URL_ERROR)
    br = BrokerReachability(probe, clock=_Clock())
    with capture_logs() as logs:
        br.refresh()
        br.refresh()
        probe.error = None
        br.refresh()
        br.refresh()

    assert [e["event"] for e in logs] == ["broker_unreachable", "broker_reachable_again"]
    assert logs[0]["category"] == "connectivity"
    assert logs[0]["error_type"] == "ConnectionError"
    flat = repr(logs)
    for leak in _LEAKS:
        assert leak not in flat


def test_an_unclassifiable_error_still_reads_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(_exc: BaseException) -> object:
        raise RuntimeError("classifier broke")

    monkeypatch.setattr(mod, "classify_failure_category", _boom)
    probe = _Probe()
    probe.error = redis.ResponseError("MISCONF " + _SECRET_URL_ERROR)
    br = BrokerReachability(probe, clock=_Clock())
    with capture_logs() as logs:
        br.refresh()

    assert br.state() == "unreachable"
    assert logs[0]["category"] == "unknown"
    assert logs[0]["error_type"] == "ResponseError"


def test_the_loop_probes_on_its_own_and_stops() -> None:
    """The state must not depend on anything polling /readyz: some stacks never do."""
    probe = _Probe()
    br = BrokerReachability(probe)

    async def _run() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(probe_loop(br, stop, interval_s=0.01))
        while probe.calls < 3:
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(task, timeout=1)

    asyncio.run(_run())
    assert br.state() == "reachable"


def test_the_loop_keeps_probing_after_a_refresh_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    br = BrokerReachability(_Probe())
    calls: list[int] = []
    real_refresh = br.refresh

    def _flaky() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("one bad tick")
        real_refresh()

    monkeypatch.setattr(br, "refresh", _flaky)

    async def _run() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(probe_loop(br, stop, interval_s=0.01))
        while len(calls) < 3:
            await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(task, timeout=1)

    with capture_logs() as logs:
        asyncio.run(_run())
    assert br.state() == "reachable"
    assert "broker_probe_failed" in [e["event"] for e in logs]


def test_ping_broker_bounds_both_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    class _Client:
        def __enter__(self) -> "_Client":
            return self

        def __exit__(self, *_a: object) -> None:
            pass

        def ping(self) -> bool:
            return True

    def _from_url(_url: str, **kwargs: object) -> _Client:
        seen.update(kwargs)
        return _Client()

    monkeypatch.setattr(redis, "from_url", _from_url)
    mod.ping_broker("redis://localhost:6379/0")
    assert seen == {"socket_connect_timeout": 2.0, "socket_timeout": 2.0}

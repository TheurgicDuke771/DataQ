"""Scratch database and role names are per xdist worker (#3096)."""

from __future__ import annotations

import pytest

from backend.tests.support.scratch_db import per_worker_name


def test_two_workers_get_different_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    first = per_worker_name("dataq_probe")
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw1")
    second = per_worker_name("dataq_probe")
    assert (first, second) == ("dataq_probe_gw0", "dataq_probe_gw1")


def test_outside_xdist_the_name_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    assert per_worker_name("dataq_probe") == "dataq_probe"


def test_a_name_postgres_would_truncate_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw12")
    assert per_worker_name("x" * 58) == "x" * 58 + "_gw12"
    with pytest.raises(ValueError, match="longer than 63"):
        per_worker_name("x" * 59)

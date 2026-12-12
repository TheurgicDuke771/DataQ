"""Alerting tests never wait out a delivery retry's backoff."""

from __future__ import annotations

import pytest

from backend.app.alerting import delivery


@pytest.fixture(autouse=True)
def _no_retry_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(delivery, "_sleep", lambda _s: None)

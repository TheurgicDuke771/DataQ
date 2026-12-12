"""Tests for the shared OTel exporter seam (otel.py) — the resolution of which
backend(s) each signal pipeline exports to (#524 logs + #589 generic OTLP).
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any

import pytest

from backend.app.core import otel

_CONN = "InstrumentationKey=00000000-0000-0000-0000-000000000000"


def _settings(*, conn: str | None = None, otlp: str | None = None) -> Any:
    return SimpleNamespace(
        applicationinsights_connection_string=conn, otel_exporter_otlp_endpoint=otlp
    )


@pytest.fixture
def sentinel_exporters(monkeypatch: pytest.MonkeyPatch) -> None:
    """Swap all four lazy exporter classes for record-only sentinels."""

    class _Azure:
        def __init__(self, *, connection_string: str) -> None:
            self.connection_string = connection_string

    class _Otlp:
        def __init__(self, *, endpoint: str) -> None:
            self.endpoint = endpoint

    monkeypatch.setattr("azure.monitor.opentelemetry.exporter.AzureMonitorTraceExporter", _Azure)
    monkeypatch.setattr("azure.monitor.opentelemetry.exporter.AzureMonitorLogExporter", _Azure)
    monkeypatch.setattr(
        "opentelemetry.exporter.otlp.proto.http.trace_exporter.OTLPSpanExporter", _Otlp
    )
    monkeypatch.setattr(
        "opentelemetry.exporter.otlp.proto.http._log_exporter.OTLPLogExporter", _Otlp
    )
    return None


def test_no_exporters_when_telemetry_off(sentinel_exporters: None) -> None:
    assert otel.build_span_exporters(_settings()) == []
    assert otel.build_log_exporters(_settings()) == []


def test_azure_only(sentinel_exporters: None) -> None:
    spans = otel.build_span_exporters(_settings(conn=_CONN))
    logs = otel.build_log_exporters(_settings(conn=_CONN))
    assert [e.connection_string for e in spans] == [_CONN]
    assert [e.connection_string for e in logs] == [_CONN]


def test_otlp_only_appends_signal_paths(sentinel_exporters: None) -> None:
    spans = otel.build_span_exporters(_settings(otlp="http://collector:4318"))
    logs = otel.build_log_exporters(_settings(otlp="http://collector:4318"))
    assert [e.endpoint for e in spans] == ["http://collector:4318/v1/traces"]
    assert [e.endpoint for e in logs] == ["http://collector:4318/v1/logs"]


def test_otlp_base_trailing_slash_is_normalised(sentinel_exporters: None) -> None:
    spans = otel.build_span_exporters(_settings(otlp="http://collector:4318/"))
    assert [e.endpoint for e in spans] == ["http://collector:4318/v1/traces"]


def test_both_backends_active_for_parity(sentinel_exporters: None) -> None:
    # The W2 parity check: the same signal exports to App Insights AND a local
    # OTLP consumer at once — Azure first, then OTLP.
    spans = otel.build_span_exporters(_settings(conn=_CONN, otlp="http://collector:4318"))
    logs = otel.build_log_exporters(_settings(conn=_CONN, otlp="http://collector:4318"))
    assert [type(e).__name__ for e in spans] == ["_Azure", "_Otlp"]
    assert [type(e).__name__ for e in logs] == ["_Azure", "_Otlp"]


def test_build_resource_carries_service_name() -> None:
    resource = otel.build_resource("dataq-api")
    assert resource.attributes["service.name"] == "dataq-api"


@pytest.mark.parametrize("kind", ["metric", "log"])
def test_an_owned_exporter_exports_only_in_its_owner(kind: str) -> None:
    from unittest.mock import MagicMock

    from opentelemetry.sdk._logs.export import LogRecordExportResult
    from opentelemetry.sdk.metrics.export import MetricExportResult

    inner = MagicMock()
    inner._preferred_temporality = {}
    inner._preferred_aggregation = {}
    inner.force_flush.return_value = True
    wrap = otel.owned_metric_exporter if kind == "metric" else otel.owned_log_exporter
    ok = MetricExportResult.SUCCESS if kind == "metric" else LogRecordExportResult.SUCCESS

    stranger = wrap(os.getpid() + 1, inner)
    assert stranger.wrapped is inner
    assert stranger.export([]) == ok
    assert stranger.force_flush() is True
    stranger.shutdown()
    assert inner.method_calls == []

    owner = wrap(os.getpid(), inner)
    inner.export.return_value = ok
    assert owner.export([]) == ok
    assert owner.force_flush() is True
    owner.shutdown()
    assert [c[0] for c in inner.method_calls] == ["export", "force_flush", "shutdown"]

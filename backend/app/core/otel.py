"""Shared OpenTelemetry exporter resolution — the vendor-neutral observability seam (ADR 0010)."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from backend.app.core.config import Settings, get_settings

if TYPE_CHECKING:
    from opentelemetry.sdk._logs.export import LogRecordExporter
    from opentelemetry.sdk.metrics.export import MetricExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace.export import SpanExporter


def _otlp_base(settings: Settings) -> str | None:
    """The OTLP base endpoint (no trailing slash), or None when OTLP is off."""
    endpoint = settings.otel_exporter_otlp_endpoint
    return endpoint.rstrip("/") if endpoint else None


def build_resource(service_name: str, *, instance_id: str | None = None) -> Resource:
    """The OTel Resource carrying ``service.name`` (App Insights cloud role name), and
    ``service.instance.id`` when given."""
    from opentelemetry.sdk.resources import Resource

    attributes = {"service.name": service_name}
    if instance_id:
        attributes["service.instance.id"] = instance_id
    return Resource.create(attributes)


def build_span_exporters(settings: Settings | None = None) -> list[SpanExporter]:
    """The configured span exporters — Azure Monitor and/or generic OTLP/HTTP."""
    settings = settings or get_settings()
    exporters: list[SpanExporter] = []

    conn = settings.applicationinsights_connection_string
    if conn:
        from azure.monitor.opentelemetry.exporter import AzureMonitorTraceExporter

        exporters.append(AzureMonitorTraceExporter(connection_string=conn))

    base = _otlp_base(settings)
    if base:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        exporters.append(OTLPSpanExporter(endpoint=f"{base}/v1/traces"))

    return exporters


def build_metric_exporters(
    settings: Settings | None = None, *, cumulative: bool = False
) -> list[MetricExporter]:
    """The configured metric exporters — Azure Monitor and/or OTLP. ``cumulative`` pins the
    OTLP exporter to cumulative temporality whatever the environment prefers (ADR 0055)."""
    settings = settings or get_settings()
    exporters: list[MetricExporter] = []

    conn = settings.applicationinsights_connection_string
    if conn:
        from azure.monitor.opentelemetry.exporter import AzureMonitorMetricExporter

        exporters.append(AzureMonitorMetricExporter(connection_string=conn))

    base = _otlp_base(settings)
    if base:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

        if cumulative:
            from opentelemetry.sdk.metrics import (
                Counter,
                Histogram,
                ObservableCounter,
                ObservableGauge,
                ObservableUpDownCounter,
                UpDownCounter,
            )
            from opentelemetry.sdk.metrics.export import AggregationTemporality

            temporality = dict.fromkeys(
                (
                    Counter,
                    UpDownCounter,
                    Histogram,
                    ObservableCounter,
                    ObservableUpDownCounter,
                    ObservableGauge,
                ),
                AggregationTemporality.CUMULATIVE,
            )
            exporters.append(
                OTLPMetricExporter(endpoint=f"{base}/v1/metrics", preferred_temporality=temporality)
            )
        else:
            exporters.append(OTLPMetricExporter(endpoint=f"{base}/v1/metrics"))

    return exporters


def build_log_exporters(settings: Settings | None = None) -> list[LogRecordExporter]:
    """The configured log exporters — Azure Monitor and/or generic OTLP/HTTP."""
    settings = settings or get_settings()
    exporters: list[LogRecordExporter] = []

    conn = settings.applicationinsights_connection_string
    if conn:
        from azure.monitor.opentelemetry.exporter import AzureMonitorLogExporter

        exporters.append(AzureMonitorLogExporter(connection_string=conn))

    base = _otlp_base(settings)
    if base:
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter

        exporters.append(OTLPLogExporter(endpoint=f"{base}/v1/logs"))

    return exporters


def owned_metric_exporter(pid: int, exporter: Any) -> Any:
    """Wrap `exporter` so only process `pid` exports through it. The SDK restarts an
    inherited reader's thread in a forked child, which would send the parent's counts again.
    """
    from opentelemetry.sdk.metrics.export import MetricExporter, MetricExportResult

    class _Owned(MetricExporter):  # type: ignore[misc]  # untyped SDK base
        def __init__(self) -> None:
            super().__init__(
                preferred_temporality=exporter._preferred_temporality,
                preferred_aggregation=exporter._preferred_aggregation,
            )
            self.wrapped = exporter

        def export(self, metrics_data: Any, timeout_millis: float = 10_000, **kwargs: Any) -> Any:
            if os.getpid() != pid:
                return MetricExportResult.SUCCESS
            return exporter.export(metrics_data, timeout_millis=timeout_millis, **kwargs)

        def force_flush(self, timeout_millis: float = 10_000) -> bool:
            if os.getpid() != pid:
                return True
            return bool(exporter.force_flush(timeout_millis=timeout_millis))

        def shutdown(self, timeout_millis: float = 30_000, **kwargs: Any) -> None:
            if os.getpid() != pid:
                return
            exporter.shutdown(timeout_millis=timeout_millis, **kwargs)

    return _Owned()


def owned_log_exporter(pid: int, exporter: Any) -> Any:
    """`owned_metric_exporter` for log records: a forked child never exports through a
    processor it inherited, under its parent's resource."""
    from opentelemetry.sdk._logs.export import LogRecordExporter, LogRecordExportResult

    class _Owned(LogRecordExporter):  # type: ignore[misc]  # untyped SDK base
        def __init__(self) -> None:
            self.wrapped = exporter

        def export(self, batch: Any) -> Any:
            if os.getpid() != pid:
                return LogRecordExportResult.SUCCESS
            return exporter.export(batch)

        def force_flush(self, timeout_millis: int = 30_000) -> bool:
            if os.getpid() != pid:
                return True
            return bool(exporter.force_flush(timeout_millis=timeout_millis))

        def shutdown(self) -> None:
            if os.getpid() != pid:
                return
            exporter.shutdown()

    return _Owned()

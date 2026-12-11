"""Shared OpenTelemetry exporter resolution — the vendor-neutral observability seam (ADR 0010)."""

from __future__ import annotations

from typing import TYPE_CHECKING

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

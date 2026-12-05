"""Unified OpenTelemetry setup with PII and secret redaction across logs, traces, and metrics."""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from opentelemetry import metrics, trace
from opentelemetry.attributes import BoundedAttributes

try:
    from opentelemetry.logs import set_logger_provider
except ImportError:  # pragma: no cover
    from opentelemetry._logs import set_logger_provider  # type: ignore[no-redef]

try:
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
except ImportError:  # pragma: no cover
    from opentelemetry.sdk._logs import LoggerProvider  # type: ignore[no-redef]
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor  # type: ignore[no-redef]

try:
    from opentelemetry.sdk.logs import LoggingHandler
except ImportError:  # pragma: no cover
    try:
        from opentelemetry.sdk._logs import LoggingHandler  # type: ignore[no-redef]
    except ImportError:  # pragma: no cover
        LoggingHandler = None

try:
    from opentelemetry.sdk.logs.export import ConsoleLogRecordExporter as ConsoleLogExporter
except ImportError:  # pragma: no cover
    try:
        from opentelemetry.sdk._logs.export import ConsoleLogRecordExporter as ConsoleLogExporter  # type: ignore[no-redef]
    except ImportError:  # pragma: no cover
        from opentelemetry.sdk._logs.export import ConsoleLogExporter  # type: ignore[no-redef]

from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import ConsoleMetricExporter, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

from auth import SecretRedactingFilter, redact_sensitive_text
from config import Settings

try:
    from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
except ImportError:  # pragma: no cover
    OTLPLogExporter = OTLPSpanExporter = OTLPMetricExporter = None

try:
    from azure.monitor.opentelemetry.exporter import (
        AzureMonitorLogExporter,
        AzureMonitorMetricExporter,
        AzureMonitorTraceExporter,
    )
except ImportError:  # pragma: no cover
    AzureMonitorLogExporter = AzureMonitorTraceExporter = AzureMonitorMetricExporter = None

logger = logging.getLogger(__name__)

_PII_PATTERNS = (
    (re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"), "[REDACTED_EMAIL]"),
    (re.compile(r"\b\d{3}[-.\s]?\d{2}[-.\s]?\d{4}\b"), "[REDACTED_ID]"),
    (re.compile(r"\b(?:\d[ -]*?){13,16}\b"), "[REDACTED_CARD]"),
)

_SENSITIVE_ATTR_KEYS = {
    "authorization",
    "sec-websocket-protocol",
    "api-key",
    "password",
    "token",
    "ticket",
    "customer_name",
    "email",
    "phone",
}

_TELEMETRY_CONFIGURED = False


def scrub_pii(text: str) -> str:
    cleaned = redact_sensitive_text(text)
    for pattern, replacement in _PII_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


class PiiRedactingSpanProcessor(SpanProcessor):
    """Scrubs sensitive attribute values before spans are exported (supports immutable BoundedAttributes)."""

    def on_start(self, span: Any, parent_context: Any = None) -> None:
        return None

    def on_end(self, span: Any) -> None:
        attrs = getattr(span, "_attributes", None)
        if not attrs:
            return
        scrubbed: dict[str, Any] = {}
        changed = False
        for key, val in dict(attrs).items():
            lower_key = str(key).lower()
            if any(marker in lower_key for marker in _SENSITIVE_ATTR_KEYS):
                scrubbed[key] = "[REDACTED]"
                changed = True
            elif isinstance(val, str):
                clean_val = scrub_pii(val)
                scrubbed[key] = clean_val
                if clean_val != val:
                    changed = True
            else:
                scrubbed[key] = val

        if not changed:
            return

        if isinstance(attrs, BoundedAttributes):
            span._attributes = BoundedAttributes(
                maxlen=attrs.maxlen,
                attributes=scrubbed,
                immutable=True,
                max_value_len=attrs.max_value_len,
            )
        elif isinstance(attrs, dict):
            attrs.update(scrubbed)
        else:
            span._attributes = scrubbed

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


def configure_telemetry(settings: Settings) -> None:
    """Configure OTel logging, tracing, and metrics once with PII redaction."""
    global _TELEMETRY_CONFIGURED
    root_logger = logging.getLogger()
    if not any(isinstance(f, SecretRedactingFilter) for f in root_logger.filters):
        root_logger.addFilter(SecretRedactingFilter())

    if _TELEMETRY_CONFIGURED:
        return

    scenarios = [s.strip().lower() for s in settings.telemetry_scenario.split(",") if s.strip()]
    if not scenarios or scenarios == ["none"]:
        _TELEMETRY_CONFIGURED = True
        return

    resource = Resource.create({"service.name": settings.service_name or "voice-agent-backend"})
    span_exporters: list[Any] = []
    log_exporters: list[Any] = []
    metric_readers: list[Any] = []

    for scenario in scenarios:
        if scenario == "console":
            span_exporters.append(ConsoleSpanExporter())
            log_exporters.append(ConsoleLogExporter())
            metric_readers.append(PeriodicExportingMetricReader(ConsoleMetricExporter(), export_interval_millis=60000))
        elif scenario == "application_insights":
            if (
                AzureMonitorTraceExporter
                and AzureMonitorLogExporter
                and AzureMonitorMetricExporter
                and settings.applicationinsights_connection_string
            ):
                cs = settings.applicationinsights_connection_string
                span_exporters.append(AzureMonitorTraceExporter(connection_string=cs))
                log_exporters.append(AzureMonitorLogExporter(connection_string=cs))
                metric_readers.append(
                    PeriodicExportingMetricReader(
                        AzureMonitorMetricExporter(connection_string=cs), export_interval_millis=30000
                    )
                )
            else:
                logger.warning("Skipping application_insights telemetry: exporter or connection string unavailable.")
        elif scenario == "aspire_dashboard":
            if (
                OTLPSpanExporter
                and OTLPLogExporter
                and OTLPMetricExporter
                and settings.aspire_dashboard_endpoint
            ):
                ep = settings.aspire_dashboard_endpoint
                span_exporters.append(OTLPSpanExporter(endpoint=ep))
                log_exporters.append(OTLPLogExporter(endpoint=ep))
                metric_readers.append(
                    PeriodicExportingMetricReader(
                        OTLPMetricExporter(endpoint=ep), export_interval_millis=15000
                    )
                )
            else:
                logger.warning("Skipping aspire_dashboard telemetry: OTLP exporter or endpoint unavailable.")
        else:
            logger.warning("Ignoring unknown telemetry scenario: %s", scenario)

    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(PiiRedactingSpanProcessor())
    for exporter in span_exporters:
        tracer_provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(tracer_provider)

    logger_provider = LoggerProvider(resource=resource)
    for exporter in log_exporters:
        logger_provider.add_log_record_processor(BatchLogRecordProcessor(exporter))
    set_logger_provider(logger_provider)
    if LoggingHandler is not None:
        otel_handler = LoggingHandler(level=logging.INFO, logger_provider=logger_provider)
        otel_handler.addFilter(SecretRedactingFilter())
        root_logger.addHandler(otel_handler)

    if metric_readers:
        meter_provider = MeterProvider(resource=resource, metric_readers=metric_readers)
        metrics.set_meter_provider(meter_provider)

    _TELEMETRY_CONFIGURED = True

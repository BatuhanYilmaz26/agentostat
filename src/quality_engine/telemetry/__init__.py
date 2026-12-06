"""Vendor-neutral OpenTelemetry `gen_ai.*` instrumentation and adapter interfaces."""

from quality_engine.telemetry.otel import (
    NormalizedSpan,
    SessionTrajectory,
    build_tracer_provider,
    current_traceparent,
    normalize_readable_spans,
    record_retrieval_span,
    record_tool_span,
)
from quality_engine.telemetry.store import (
    LangfuseTelemetryAdapter,
    PhoenixTelemetryAdapter,
    TelemetryStoreAdapter,
    TelemetryStoreError,
    build_telemetry_store,
)

__all__ = [
    "LangfuseTelemetryAdapter",
    "NormalizedSpan",
    "PhoenixTelemetryAdapter",
    "SessionTrajectory",
    "TelemetryStoreAdapter",
    "TelemetryStoreError",
    "build_telemetry_store",
    "build_tracer_provider",
    "current_traceparent",
    "normalize_readable_spans",
    "record_retrieval_span",
    "record_tool_span",
]
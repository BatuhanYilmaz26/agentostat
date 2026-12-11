"""Vendor-neutral OpenTelemetry `gen_ai.*` instrumentation and adapter interfaces."""

from quality_engine.telemetry.otel import (
    NormalizedSpan,
    SessionTrajectory,
    build_tracer_provider,
    current_traceparent,
    normalize_readable_spans,
    operation_span,
    populate_retrieval_span,
    record_retrieval_span,
    record_tool_span,
)
from quality_engine.telemetry.prompts import (
    GitSnapshotPromptAdapter,
    LangfusePromptAdapter,
    PromptRegistryAdapter,
    PromptRegistryError,
    PromptVersion,
    build_prompt_registry,
)
from quality_engine.telemetry.store import (
    LangfuseTelemetryAdapter,
    PhoenixTelemetryAdapter,
    TelemetryStoreAdapter,
    TelemetryStoreError,
    build_telemetry_store,
)

__all__ = [
    "GitSnapshotPromptAdapter",
    "LangfusePromptAdapter",
    "LangfuseTelemetryAdapter",
    "NormalizedSpan",
    "PhoenixTelemetryAdapter",
    "PromptRegistryAdapter",
    "PromptRegistryError",
    "PromptVersion",
    "SessionTrajectory",
    "TelemetryStoreAdapter",
    "TelemetryStoreError",
    "build_prompt_registry",
    "build_telemetry_store",
    "build_tracer_provider",
    "current_traceparent",
    "normalize_readable_spans",
    "operation_span",
    "populate_retrieval_span",
    "record_retrieval_span",
    "record_tool_span",
]

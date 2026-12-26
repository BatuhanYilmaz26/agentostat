"""Pull spans from an existing trace store into the ambient agent's own state."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import httpx
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

from quality_engine.ambient.config import AmbientConfig
from quality_engine.ambient.model import distill
from quality_engine.ambient.otlp import decode
from quality_engine.ambient.store import Store
from quality_engine.config import Settings, get_settings
from quality_engine.telemetry.store import (
    PhoenixTelemetryAdapter,
    TelemetryStoreAdapter,
    TelemetryStoreError,
    build_telemetry_store,
)

SPAN_LIMIT = 1000
_NARROWEST = timedelta(seconds=1)


def open_source(config: AmbientConfig, settings: Settings | None = None) -> TelemetryStoreAdapter:
    """Endpoints and credentials come from the environment, never from agentostat.toml."""
    cfg = settings or get_settings()
    if config.source.kind == "phoenix":
        return PhoenixTelemetryAdapter(cfg.phoenix_base_url, config.source.project)
    return build_telemetry_store(cfg.model_copy(update={"telemetry_backend": "langfuse"}))


class Poller:
    """Re-reads an overlapping window, so late spans are picked up and repeats are harmless."""

    def __init__(self, config: AmbientConfig, store: Store, adapter: TelemetryStoreAdapter) -> None:
        self.config = config
        self.store = store
        self.adapter = adapter

    async def _read(self, start: datetime, end: datetime) -> int:
        sessions = await self.adapter.fetch_trajectories(
            start_time=start, end_time=end, limit=SPAN_LIMIT
        )
        spans = [span for session in sessions for span in session.spans]
        if len(spans) >= SPAN_LIMIT:
            # A full page may have dropped spans. Split the window instead of trusting it.
            if end - start <= _NARROWEST:
                raise TelemetryStoreError("More spans per second than one page can hold")
            middle = start + (end - start) / 2
            return await self._read(start, middle) + await self._read(middle, end)
        return self.store.add_steps(
            distill(
                span,
                secret=self.store.secret,
                capture_content=self.config.source.capture_content,
            )
            for span in spans
        )

    async def poll(self) -> int:
        """Advance the cursor only after the whole window was stored."""
        now = datetime.fromtimestamp(self.store.clock(), UTC)
        overlap = timedelta(minutes=self.config.source.lookback_minutes)
        saved = self.store.get("cursor")
        if saved is None:
            # Remember where watching began, so an outage at startup loses nothing.
            saved = now.isoformat()
            self.store.put("cursor", saved)
        try:
            added = await self._read(datetime.fromisoformat(saved) - overlap, now)
        except TelemetryStoreError as exc:
            cause = exc.__cause__
            if isinstance(cause, httpx.HTTPStatusError):
                code = cause.response.status_code
                hint = (
                    f"project {self.config.source.project!r} does not exist yet"
                    if code == 404
                    else f"the trace store answered {code}"
                )
                raise TelemetryStoreError(hint) from exc
            raise
        self.store.put("cursor", now.isoformat())
        return added


class LocalExporter(SpanExporter):
    """Write finished runs straight into the state file, for single-process programs."""

    def __init__(self, store: Store, *, capture_content: bool = False) -> None:
        self.store = store
        self.capture_content = capture_content
        self._held: list[ReadableSpan] = []

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        self._held.extend(spans)
        if any(span.parent is None for span in spans) or len(self._held) >= 512:
            self.force_flush()
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        self.force_flush()

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        spans, self._held = self._held, []
        # Encoding first means this path exercises the same decoder as the network receiver.
        raw = encode_spans(spans).SerializeToString()
        self.store.add_steps(
            distill(span, secret=self.store.secret, capture_content=self.capture_content)
            for span in decode(raw, protobuf=True)
        )
        return True

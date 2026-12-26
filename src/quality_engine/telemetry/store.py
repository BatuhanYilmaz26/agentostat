"""Pluggable TelemetryStoreAdapter: Arize Phoenix (local) & Langfuse v4 (prod)."""

from datetime import UTC, datetime
from typing import Any, Literal, Protocol
from urllib.parse import quote

import httpx

from quality_engine.config import Settings, get_settings
from quality_engine.telemetry.otel import NormalizedSpan, SessionTrajectory, group_spans

_OPENINFERENCE_KIND_TO_OP: dict[str, str] = {
    "AGENT": "invoke_agent",
    "RETRIEVER": "retrieval",
    "TOOL": "execute_tool",
    "LLM": "chat",
    "CHAIN": "invoke_workflow",
}

_LANGFUSE_TYPE_TO_OP: dict[str, str] = {
    "AGENT": "invoke_agent",
    "RETRIEVER": "retrieval",
    "TOOL": "execute_tool",
    "GENERATION": "chat",
    "CHAIN": "invoke_workflow",
}


class TelemetryStoreError(RuntimeError):
    """Raised when querying the backing trace store fails."""


class TelemetryStoreAdapter(Protocol):
    """Backend-agnostic interface queried by AQuA Stage 1-6 sweeps."""

    async def fetch_trajectories(
        self,
        *,
        start_time: datetime,
        end_time: datetime,
        limit: int = 100,
    ) -> list[SessionTrajectory]:
        """Return up to ``limit`` spans. A full page may have cut a trace short.

        Callers that need whole traces must narrow the window when the span count reaches
        the limit, as ``quality_engine.ambient.sources.Poller`` does.
        """
        ...

    async def aclose(self) -> None: ...


def _iso_to_ns(value: str | None) -> int:
    """Convert an ISO-8601 timestamp string into Unix epoch nanoseconds."""
    if not value:
        return 0
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() * 1_000_000_000)


MAX_TELEMETRY_PAGE_BYTES = 8 * 1024 * 1024


async def _fetch_rows(
    client: httpx.AsyncClient,
    path: str,
    params: dict[str, str | int],
    limit: int,
) -> list[dict[str, Any]]:
    """Read bounded pages and reject incomplete, oversized, or looping cursors."""
    if limit <= 0:
        raise ValueError("Span limit must be positive.")
    query = dict(params)
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    while len(rows) < limit:
        query["limit"] = min(limit - len(rows), 100)
        response = await client.get(path, params=query)
        response.raise_for_status()
        if len(response.content) > MAX_TELEMETRY_PAGE_BYTES:
            raise TelemetryStoreError("Telemetry page exceeds size limit.")
        data = response.json()
        page = data["data"]
        if not isinstance(page, list) or not all(isinstance(row, dict) for row in page):
            raise TelemetryStoreError("Invalid trace page.")
        rows.extend(page)
        cursor = data.get("next_cursor") or (data.get("meta") or {}).get("cursor")
        if not cursor:
            break
        if not page or not isinstance(cursor, str) or cursor in seen:
            raise TelemetryStoreError("Invalid telemetry cursor.")
        seen.add(cursor)
        query["cursor"] = cursor
    return rows[:limit]


class PhoenixTelemetryAdapter:
    """Local/offline trace adapter reading Arize Phoenix REST `/v1/projects/{id}/spans`."""

    def __init__(
        self,
        base_url: str,
        project_name: str = "agentostat",
        timeout_seconds: float = 10.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._project_name = project_name
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout_seconds),
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def fetch_trajectories(
        self,
        *,
        start_time: datetime,
        end_time: datetime,
        limit: int = 100,
    ) -> list[SessionTrajectory]:
        params: dict[str, str | int] = {
            "start_time": start_time.astimezone(UTC).isoformat(),
            "end_time": end_time.astimezone(UTC).isoformat(),
            "limit": limit,
            "sort": "start_time",
        }
        try:
            encoded_project = quote(self._project_name, safe="")
            rows = await _fetch_rows(
                self._client, f"/v1/projects/{encoded_project}/spans", params, limit
            )
            records: list[tuple[str, NormalizedSpan]] = []
            for row in rows:
                ctx = row.get("context", {})
                attrs: dict[str, Any] = dict(row.get("attributes") or {})
                trace_id = str(ctx["trace_id"])
                conv_id = str(
                    attrs.get("gen_ai.conversation.id")
                    or attrs.get("session.id")
                    or f"trace-{trace_id}"
                )
                raw_kind = str(row.get("span_kind") or attrs.get("openinference.span.kind") or "")
                op_name = attrs.get("gen_ai.operation.name") or _OPENINFERENCE_KIND_TO_OP.get(
                    raw_kind.upper()
                )
                raw_status = str(row.get("status_code", "OK")).upper()
                status: Literal["ok", "error", "unset"] = (
                    "error" if raw_status == "ERROR" else ("ok" if raw_status == "OK" else "unset")
                )
                span = NormalizedSpan(
                    trace_id=trace_id,
                    span_id=str(ctx["span_id"]),
                    parent_span_id=str(row["parent_id"]) if row.get("parent_id") else None,
                    name=str(row["name"]),
                    operation_name=str(op_name) if op_name else None,
                    start_time_ns=_iso_to_ns(row.get("start_time")),
                    end_time_ns=_iso_to_ns(row.get("end_time")),
                    status=status,
                    attributes=attrs,
                )
                records.append((conv_id, span))
            return group_spans(records)
        except (
            httpx.HTTPError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            OverflowError,
        ) as exc:
            raise TelemetryStoreError("Failed to load telemetry page or span.") from exc


class LangfuseTelemetryAdapter:
    """Production trace adapter reading Langfuse v4 `GET /api/public/v2/observations`."""

    def __init__(
        self,
        base_url: str,
        public_key: str,
        secret_key: str,
        timeout_seconds: float = 15.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            auth=(public_key, secret_key),
            timeout=httpx.Timeout(timeout_seconds),
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def fetch_trajectories(
        self,
        *,
        start_time: datetime,
        end_time: datetime,
        limit: int = 100,
    ) -> list[SessionTrajectory]:
        params: dict[str, str | int] = {
            "fromStartTime": start_time.astimezone(UTC).isoformat(),
            "toStartTime": end_time.astimezone(UTC).isoformat(),
            "limit": limit,
            "fields": "core,basic,metadata,model,usage,prompt",
        }
        try:
            rows = await _fetch_rows(self._client, "/api/public/v2/observations", params, limit)
            records: list[tuple[str, NormalizedSpan]] = []
            for row in rows:
                meta: dict[str, Any] = dict(row.get("metadata") or {})
                trace_id = str(row["traceId"])
                conv_id = str(
                    row.get("sessionId")
                    or meta.get("gen_ai.conversation.id")
                    or f"trace-{trace_id}"
                )
                obs_type = str(row.get("type", "")).upper()
                op_name = meta.get("gen_ai.operation.name") or _LANGFUSE_TYPE_TO_OP.get(obs_type)
                level = str(row.get("level", "DEFAULT")).upper()
                status: Literal["ok", "error", "unset"] = "error" if level == "ERROR" else "ok"

                attrs: dict[str, Any] = dict(meta)
                if row.get("version"):
                    attrs.setdefault("agent.revision", row["version"])
                for src_key, dst_key in [
                    ("promptName", "prompt.name"),
                    ("promptVersion", "prompt.version"),
                ]:
                    if row.get(src_key) is not None:
                        attrs[dst_key] = row[src_key]
                # Explicit span attributes win over the backend's derived columns.
                for src_key, dst_key in [
                    ("model", "gen_ai.request.model"),
                    ("inputUsage", "gen_ai.usage.input_tokens"),
                    ("outputUsage", "gen_ai.usage.output_tokens"),
                    ("environment", "deployment.environment.name"),
                ]:
                    if row.get(src_key):
                        attrs.setdefault(dst_key, row[src_key])

                span = NormalizedSpan(
                    trace_id=trace_id,
                    span_id=str(row["id"]),
                    parent_span_id=(
                        str(row["parentObservationId"]) if row.get("parentObservationId") else None
                    ),
                    name=str(row.get("name") or obs_type or "observation"),
                    operation_name=str(op_name) if op_name else None,
                    start_time_ns=_iso_to_ns(row.get("startTime")),
                    end_time_ns=_iso_to_ns(row.get("endTime")),
                    status=status,
                    attributes=attrs,
                )
                records.append((conv_id, span))
            return group_spans(records)
        except (
            httpx.HTTPError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            OverflowError,
        ) as exc:
            raise TelemetryStoreError("Failed to load telemetry page or span.") from exc


def build_telemetry_store(settings: Settings | None = None) -> TelemetryStoreAdapter:
    """Instantiate the configured TelemetryStoreAdapter (Phoenix locally, Langfuse in prod)."""
    cfg = settings or get_settings()
    if cfg.telemetry_backend == "langfuse":
        if not (cfg.langfuse_base_url and cfg.langfuse_public_key and cfg.langfuse_secret_key):
            raise ValueError("Langfuse telemetry backend requires URL, public key, and secret key.")
        return LangfuseTelemetryAdapter(
            base_url=cfg.langfuse_base_url,
            public_key=cfg.langfuse_public_key,
            secret_key=cfg.langfuse_secret_key.get_secret_value(),
        )
    return PhoenixTelemetryAdapter(base_url=cfg.phoenix_base_url)

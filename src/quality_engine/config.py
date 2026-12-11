"""Typed runtime configuration enforcing fail-fast architectural invariants."""

from functools import lru_cache
from typing import Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Central settings loaded from environment variables or a local `.env` file."""

    # `extra="ignore"` lets LiteLLM provider API keys coexist in the same `.env` file.
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Deployment identity stamped on OTel spans for revision-anchored RCA
    environment: Literal["local", "staging", "production"] = "local"
    agent_revision: str = "dev-local"
    kb_version: str = "kb-v1"

    # Unified model gateway (LiteLLM Proxy serving /v1/decisions & /v1/chat/completions)
    decision_timeout_seconds: float = Field(default=0.4, gt=0, allow_inf_nan=False)
    sidecar_base_url: str = "http://127.0.0.1:8001"
    mcp_url: str = "http://127.0.0.1:8002/mcp"
    rag_backend: Literal["memory", "postgres"] = "memory"
    litellm_base_url: str = "http://localhost:4000"
    litellm_api_key: SecretStr = SecretStr("sk-local-dev")

    # Logical LiteLLM router aliases — concrete pinned checkpoints live in litellm_config.yaml
    decision_gate_primary: str = "decision-primary"
    decision_gate_calibrated: str = "decision-calibrated"
    decision_gate_judge: str = "decision-judge"

    # System 2 cost/capability tiers selected dynamically by the System 1 complexity router
    system2_tier_fast: str = "system2-fast"
    system2_tier_balanced: str = "system2-balanced"
    system2_tier_frontier: str = "system2-frontier"

    # OTel GenAI telemetry (content capture defaults to `no_content` for PII safety)
    otel_exporter_otlp_endpoint: str = "http://localhost:4318"
    otel_capture_message_content: Literal["no_content", "span_only"] = "no_content"

    # Pluggable Telemetry & Prompt Registry backends (local Phoenix/Git vs. prod Langfuse)
    telemetry_backend: Literal["phoenix", "langfuse"] = "phoenix"
    phoenix_base_url: str = "http://localhost:6006"
    prompt_registry_backend: Literal["git", "langfuse"] = "git"

    langfuse_base_url: str | None = None
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None

    # Temporal durable execution (Subsystems 2-4 only; kept OFF the hot Decision Sidecar)
    temporal_host: str = "localhost:7233"
    temporal_namespace: str = "default"
    temporal_task_queue: str = "quality-engine"

    # Domain & vector storage
    database_url: str = "postgresql://agentostat:agentostat@localhost:5432/agentostat"

    @field_validator(
        "decision_gate_primary",
        "decision_gate_calibrated",
        "decision_gate_judge",
        "system2_tier_fast",
        "system2_tier_balanced",
        "system2_tier_frontier",
    )
    @classmethod
    def reject_mutable_aliases(cls, value: str) -> str:
        """Block unpinned aliases like `jev-latest` that silently shift gate probabilities."""
        normalized = value.strip().lower()
        if not normalized or normalized == "latest" or normalized.endswith(("-latest", ":latest")):
            raise ValueError(
                f"Mutable model alias '{value}' is forbidden for System 1 gates; pin a version."
            )
        return value.strip()

    @model_validator(mode="after")
    def validate_adapter_credentials(self) -> Self:
        """Fail fast at startup if Langfuse is enabled without non-empty credentials."""
        if self.environment != "local" and (
            self.litellm_api_key.get_secret_value().strip().startswith("sk-local-dev")
            or not self.litellm_api_key.get_secret_value().strip()
            or self.agent_revision.strip() in {"", "dev-local"}
        ):
            raise ValueError("Set a deployment revision and gateway key outside local mode.")
        uses_langfuse = (
            self.telemetry_backend == "langfuse" or self.prompt_registry_backend == "langfuse"
        )
        has_secret = bool(
            self.langfuse_secret_key and self.langfuse_secret_key.get_secret_value().strip()
        )
        if uses_langfuse and not (
            (self.langfuse_base_url or "").strip()
            and (self.langfuse_public_key or "").strip()
            and has_secret
        ):
            raise ValueError(
                "Langfuse backend selected, but LANGFUSE_BASE_URL, LANGFUSE_PUBLIC_KEY, "
                "and LANGFUSE_SECRET_KEY must all be non-empty."
            )
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings singleton (call `get_settings.cache_clear()` in tests)."""
    return Settings()

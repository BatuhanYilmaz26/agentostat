"""Canonical framework-agnostic interaction context and RAG retrieval schemas."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class UserContext(BaseModel):
    """Caller identity and resource ownership used by System 1 authorization gates."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=True, allow_inf_nan=False
    )

    user_id: str = Field(min_length=1)
    account_tier: str = "standard"
    authenticated: bool = Field(default=False, strict=True)
    owned_resource_ids: list[str] = Field(default_factory=list)


class InteractionContext(BaseModel):
    """Portable session metadata shared across HTTP gates, OTel spans, and RCA."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=True, allow_inf_nan=False
    )

    tenant_id: str = Field(min_length=1)
    conversation_id: str = Field(min_length=1)
    project_id: str | None = Field(default=None, min_length=1)
    environment: str | None = Field(default=None, min_length=1)
    run_id: str | None = Field(default=None, min_length=1)
    channel: Literal["chat", "email", "voice", "api"] = "api"
    user_context: UserContext
    # Immutable deploy & corpus identifiers prevent diagnosing old traces against HEAD.
    agent_revision: str = Field(min_length=1)
    kb_version: str = Field(min_length=1)

    def to_otel_attributes(self) -> dict[str, str]:
        """Export standard OpenTelemetry GenAI and deployment correlation attributes."""
        return {
            "gen_ai.conversation.id": self.conversation_id,
            "service.version": self.agent_revision,
            "agent.revision": self.agent_revision,
            "kb.version": self.kb_version,
            "tenant.id": self.tenant_id,
            **{
                name: value
                for name, value in (
                    ("agentostat.project.id", self.project_id),
                    ("deployment.environment.name", self.environment),
                    ("agentostat.run.id", self.run_id),
                )
                if value is not None
            },
        }


class RetrievedDocument(BaseModel):
    """Single retrieved knowledge chunk conforming to OTel `gen_ai.retrieval.documents`."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=True, allow_inf_nan=False
    )

    doc_id: str = Field(pattern=r"^[^@\s]+$")
    chunk_id: str = Field(min_length=1)
    version: str = Field(pattern=r"^[^@\s]+$")
    score: float
    # Pass URI reference rather than raw chunk text to respect Temporal's 2 MB payload cap.
    content_ref: str | None = None

    @property
    def citation_id(self) -> str:
        """Canonical version-pinned citation key (`doc_id@version`)."""
        return f"{self.doc_id}@{self.version}"


class RetrievalEvent(BaseModel):
    """Framework-agnostic RAG retrieval record mapped onto `gen_ai.retrieval` spans."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=True, allow_inf_nan=False
    )

    query_text: str = Field(min_length=1)
    top_k: int = Field(ge=1)
    data_source_id: str = Field(min_length=1)
    documents: list[RetrievedDocument] = Field(default_factory=list)

    def to_otel_documents(self) -> list[dict[str, str | float]]:
        """Serialize retrieved chunks to OTel's `gen_ai.retrieval.documents` schema."""
        return [{"id": doc.citation_id, "score": doc.score} for doc in self.documents]

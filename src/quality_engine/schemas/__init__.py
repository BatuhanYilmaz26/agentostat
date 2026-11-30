"""Canonical framework-agnostic Pydantic v2 data contracts."""

from quality_engine.schemas.context import (
    InteractionContext,
    RetrievalEvent,
    RetrievedDocument,
    UserContext,
)

__all__ = [
    "InteractionContext",
    "RetrievalEvent",
    "RetrievedDocument",
    "UserContext",
]
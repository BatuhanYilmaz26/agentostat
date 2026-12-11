"""Pluggable PromptRegistryAdapter (Git Snapshots local/CI & Langfuse v2 prod)."""

import asyncio
import hashlib
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field

from quality_engine.config import Settings, get_settings

_CODE_ANCHOR_RE = re.compile(r"^([^:\s]+):(\d+)-(\d+)$")


class PromptRegistryError(RuntimeError):
    """Raised when fetching, validating, or staging a prompt fails."""


class PromptVersion(BaseModel):
    """Immutable versioned prompt artifact stamped onto OTel spans."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    version: str = Field(min_length=1)
    content: str = Field(min_length=1)
    label: str = "production"
    source_path: str | None = None

    def to_otel_attributes(self) -> dict[str, str]:
        """Export prompt identity attributes for OTel span correlation."""
        return {
            "prompt.name": self.name,
            "prompt.version": self.version,
            "prompt.label": self.label,
        }


class PromptRegistryAdapter(Protocol):
    """Vendor-neutral prompt versioning and staging interface."""

    async def get_prompt(
        self,
        name: str,
        *,
        label: str = "production",
        version: int | None = None,
    ) -> PromptVersion: ...

    async def publish_staging(self, name: str, content: str) -> PromptVersion: ...

    async def aclose(self) -> None: ...


class GitSnapshotPromptAdapter:
    """Offline/CI prompt registry backed by immutable Git-versioned files."""

    def __init__(self, root_dir: Path, revision: str = "dev-local") -> None:
        self._root = root_dir.resolve()
        self._revision = revision

    def _resolve_safe(self, relative_path: str) -> Path:
        """Resolve a relative path and reject traversal outside the snapshot root."""
        if any(
            part.startswith(".") or ":" in part or not part
            for part in relative_path.replace("\\", "/").split("/")
        ):
            raise PromptRegistryError("Path escapes snapshot root or references private files.")
        target = (self._root / relative_path).resolve()
        if not target.is_relative_to(self._root):
            raise PromptRegistryError(f"Path '{relative_path}' escapes snapshot root.")
        return target

    def _read(self, name: str) -> str:
        target = self._resolve_safe(name)
        try:
            if re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", self._revision):
                relative = target.relative_to(self._root).as_posix()
                return subprocess.run(
                    ["git", "cat-file", "blob", f"{self._revision}:./{relative}"],
                    cwd=self._root,
                    capture_output=True,
                    check=True,
                    timeout=5,
                ).stdout.decode("utf-8")
            return target.read_text(encoding="utf-8")
        except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
            raise PromptRegistryError(f"Cannot read snapshot file {name!r}") from exc

    async def aclose(self) -> None:
        return None

    async def get_prompt(
        self,
        name: str,
        *,
        label: str = "production",
        version: int | None = None,
    ) -> PromptVersion:
        if version is not None or label != "production":
            raise PromptRegistryError("Select the Git revision when opening the snapshot.")
        content = await asyncio.to_thread(self._read, name)
        return PromptVersion(
            name=name,
            version=self._revision,
            content=content,
            label=label,
            source_path=name,
        )

    async def publish_staging(self, name: str, content: str) -> PromptVersion:
        """Stage a GEPA candidate under `.staging/` without mutating live files."""
        self._resolve_safe(name)
        if not content.strip():
            raise PromptRegistryError("Empty staging content.")
        digest = hashlib.sha256(content.encode()).hexdigest()
        staged_rel = f".staging/{digest}/{name}"
        target = (self._root / staged_rel).resolve()
        if not target.is_relative_to(self._root / ".staging" / digest):
            raise PromptRegistryError("Staging path escapes its snapshot.")

        def _write() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with target.open("x", encoding="utf-8", newline="") as out:
                    out.write(content)
            except FileExistsError:
                if target.read_bytes() != content.encode():
                    raise PromptRegistryError("Staging digest conflict.") from None

        await asyncio.to_thread(_write)
        return PromptVersion(
            name=name,
            version=digest,
            content=content,
            label="staging",
            source_path=staged_rel,
        )

    def read_anchor(self, anchor: str) -> str:
        """Validate `<path>:<start>-<end>` against the snapshot and return cited lines."""
        match = _CODE_ANCHOR_RE.match(anchor.strip())
        if not match:
            raise PromptRegistryError(f"Invalid code anchor format: '{anchor}'.")
        rel_path, start_str, end_str = match.group(1), match.group(2), match.group(3)
        start_line, end_line = int(start_str), int(end_str)
        lines = self._read(rel_path).splitlines()
        if start_line < 1 or end_line < start_line or end_line > len(lines):
            raise PromptRegistryError(
                f"Anchor '{anchor}' out of bounds for '{rel_path}' ({len(lines)} lines)."
            )
        return "\n".join(lines[start_line - 1 : end_line])


class LangfusePromptAdapter:
    """Production prompt registry using Langfuse Prompts API v2 with TTL caching."""

    def __init__(
        self,
        base_url: str,
        public_key: str,
        secret_key: str,
        *,
        cache_ttl_seconds: float = 60.0,
        fallback: GitSnapshotPromptAdapter | None = None,
        timeout_seconds: float = 10.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._cache_ttl = max(0.0, cache_ttl_seconds)
        self._fallback = fallback
        self._cache: dict[tuple[str, str], tuple[float, PromptVersion]] = {}
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            auth=(public_key, secret_key),
            timeout=httpx.Timeout(timeout_seconds),
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def get_prompt(
        self,
        name: str,
        *,
        label: str = "production",
        version: int | None = None,
    ) -> PromptVersion:
        # Prefix cache key so numeric labels never collide with integer version numbers.
        selector = f"version:{version}" if version is not None else f"label:{label}"
        cache_key = (name, selector)
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached is not None and (now - cached[0]) < self._cache_ttl:
            return cached[1]

        params: dict[str, str | int] = (
            {"version": version} if version is not None else {"label": label}
        )
        encoded_name = quote(name, safe="")
        try:
            resp = await self._client.get(f"/api/public/v2/prompts/{encoded_name}", params=params)
            resp.raise_for_status()
            data: dict[str, Any] = resp.json()
            if (
                not isinstance(data, dict)
                or data.get("name") != name
                or type(data.get("version")) is not int
                or (version is not None and version != data["version"])
            ):
                raise PromptRegistryError("Unexpected prompt identity.")
            prompt_text = data["prompt"]
            if not isinstance(prompt_text, str):
                raise PromptRegistryError(f"Expected text prompt for '{name}', got structured.")
            result = PromptVersion(
                name=str(data.get("name", name)),
                version=str(data["version"]),
                content=prompt_text,
                label=label,
            )
            self._cache[cache_key] = (now, result)
            return result
        except (httpx.HTTPError, KeyError, TypeError, ValueError, PromptRegistryError) as exc:
            if cached is not None:
                return cached[1]
            if self._fallback is not None and label == "production" and version is None:
                return await self._fallback.get_prompt(name, label=label, version=version)
            raise PromptRegistryError(f"Langfuse prompt fetch failed for '{name}': {exc}") from exc

    async def publish_staging(self, name: str, content: str) -> PromptVersion:
        """Create a new Langfuse prompt version labeled strictly `staging` for human review."""
        payload = {
            "name": name,
            "type": "text",
            "prompt": content,
            "labels": ["staging"],
        }
        try:
            resp = await self._client.post("/api/public/v2/prompts", json=payload)
            resp.raise_for_status()
            data: dict[str, Any] = resp.json()
            if (
                not isinstance(data, dict)
                or data.get("name") != name
                or type(data.get("version")) is not int
            ):
                raise PromptRegistryError("Invalid staging response")
            self._cache.pop((name, "label:staging"), None)
            return PromptVersion(
                name=name,
                version=str(data["version"]),
                content=content,
                label="staging",
            )
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise PromptRegistryError(f"Langfuse staging publish failed for '{name}': {exc}") from (
                exc
            )


def build_prompt_registry(
    settings: Settings | None = None,
    root_dir: Path | None = None,
) -> PromptRegistryAdapter:
    """Instantiate the configured PromptRegistryAdapter (Git locally, Langfuse in prod)."""
    cfg = settings or get_settings()
    git_adapter = GitSnapshotPromptAdapter(
        root_dir=root_dir or Path("."),
        revision=cfg.agent_revision,
    )
    if cfg.prompt_registry_backend == "langfuse":
        if not (cfg.langfuse_base_url and cfg.langfuse_public_key and cfg.langfuse_secret_key):
            raise ValueError("Langfuse prompt backend requires URL, public key, and secret key.")
        return LangfusePromptAdapter(
            base_url=cfg.langfuse_base_url,
            public_key=cfg.langfuse_public_key,
            secret_key=cfg.langfuse_secret_key.get_secret_value(),
            fallback=git_adapter,
        )
    return git_adapter

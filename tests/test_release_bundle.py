import json
from pathlib import Path
from typing import Any

import pytest
import release_bundle as bundle

VERSION = "0.1.0"
HEAD = "a" * 40


def stage(tmp_path: Path) -> tuple[Path, str]:
    source = tmp_path / "source"
    source.mkdir()
    for name in bundle.names(VERSION):
        (source / name).write_bytes(name.encode())
    (source / ".gitignore").write_bytes(b"ignore")
    (source / bundle.SBOM).write_text(
        json.dumps(
            {
                "bomFormat": "CycloneDX",
                "components": [{"name": name} for name in ("asyncpg", "pyjwt", "cryptography")],
            }
        )
    )
    root = tmp_path / "release"
    return root, bundle.prepare(source, root, VERSION, HEAD)


def test_distribution_only_and_integrity(tmp_path: Path) -> None:
    root, digest = stage(tmp_path)
    assert set(bundle.verify(root, VERSION, HEAD, digest)) == bundle.names(VERSION)
    with pytest.raises(ValueError):
        bundle.verify(root, VERSION, "b" * 40, digest)
    wheel = next((root / "packages").glob("*.whl"))
    wheel.write_bytes(b"tamper")
    with pytest.raises(ValueError):
        bundle.verify(root, VERSION, HEAD, digest)
    (root / "manifest.json").write_text(json.dumps(bundle.manifest(root, VERSION, HEAD)))
    with pytest.raises(ValueError):
        bundle.verify(root, VERSION, HEAD, digest)
    (root / "packages" / "leak.json").write_bytes(b"{}")
    with pytest.raises(ValueError):
        bundle.manifest(root, VERSION, HEAD)


def test_confirm_exact_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, digest = stage(tmp_path)
    files = bundle.verify(root, VERSION, HEAD, digest)
    items: list[dict[str, Any]] = [
        dict(
            filename=name,
            digests={"sha256": sha},
            yanked=False,
            url="https://test-files.pythonhosted.org/packages/" + name,
        )
        for name, sha in files.items()
    ]
    data = {"info": {"name": "agentostat", "version": VERSION}, "urls": items}

    def serve(url: str, limit: int) -> bytes:
        if url.endswith("/json"):
            return json.dumps(data).encode()
        return (root / "packages" / url.rsplit("/", 1)[1]).read_bytes()

    monkeypatch.setattr(bundle, "fetch", serve)
    bundle.confirm(root, VERSION, files, "testpypi")
    with pytest.raises(ValueError):
        bundle.confirm(root, VERSION, files, "pypi")
    items.append(items[0])
    with pytest.raises(ValueError):
        bundle.confirm(root, VERSION, files, "testpypi")
    items.pop()
    items[0]["yanked"] = True
    with pytest.raises(ValueError):
        bundle.confirm(root, VERSION, files, "testpypi")
    items[0]["yanked"] = False
    (root / "packages" / items[0]["filename"]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="Downloaded"):
        bundle.confirm(root, VERSION, files, "testpypi")

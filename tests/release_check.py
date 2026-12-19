"""Build with the preinstalled backend. No installation, index or publication."""

import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from email.parser import BytesParser
from pathlib import Path


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify(target: Path) -> None:
    from hatchling.build import build_sdist, build_wheel  # type: ignore[import-not-found]

    root = Path.cwd()
    tracked = set(subprocess.check_output(["git", "ls-files", "src"], text=True).splitlines())
    code = {n.removeprefix("src/") for n in tracked if n.endswith((".py", "py.typed"))}
    if not code or not (root / "uv.lock").exists():
        raise ValueError("Run from project root")
    target.mkdir(parents=True, exist_ok=False)
    wheel = target / build_wheel(str(target))
    source = target / build_sdist(str(target))
    license_files = {p.name for p in root.glob("LICENSE*") if p.is_file()}
    with tempfile.TemporaryDirectory() as work:
        tmp = Path(work)
        with tarfile.open(source) as tar:
            paths = tar.getnames()
            allowed = {"pyproject.toml", "README.md", ".gitignore", "PKG-INFO"} | license_files
            allowed.update("src/" + n for n in code)
            if (
                len(paths) != len(allowed)
                or {n.partition("/")[2] for n in paths} != allowed
                or any(not member.isfile() for member in tar)
            ):
                raise ValueError("Unexpected source archive contents")
            tar.extractall(work, filter="data")
        try:
            os.chdir(next(tmp.iterdir()))
            rebuilt = tmp / build_wheel(work)
        finally:
            os.chdir(root)
        if digest(rebuilt) != digest(wheel):
            raise ValueError("Rebuilt wheel differs")
        with zipfile.ZipFile(wheel) as z:
            prefix = wheel.name.split("-py3-")[0] + ".dist-info/"
            expected = code | {
                prefix + n for n in ["METADATA", "WHEEL", "RECORD", "entry_points.txt"]
            }
            expected.update(prefix + "licenses/" + f for f in license_files)
            if set(z.namelist()) != expected or len(z.namelist()) != len(expected):
                raise ValueError("Unexpected wheel contents")
            attrs = BytesParser().parsebytes(z.read(prefix + "METADATA"))
            if attrs.get_all("Provides-Extra") != ["server"]:
                raise ValueError("Unexpected distribution extras")
            if b"quality_engine.replay.cli:entrypoint" not in z.read(prefix + "entry_points.txt"):
                raise ValueError("Missing console script")
        for path in [wheel, rebuilt]:
            subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    "import sys, runpy; sys.path.insert(0,sys.argv.pop(1));import quality_engine;"
                    "assert '.whl' in quality_engine.__file__;"
                    "runpy.run_module('quality_engine.replay.cli',run_name='__main__')",
                    str(path),
                    "replay",
                    str(root / "docs/contracts/candidate.jsonl"),
                ],
                cwd=work,
                check=True,
            )
    sbom = target / "sbom.cdx.json"
    subprocess.run(
        [
            "uv",
            "export",
            "--offline",
            "--frozen",
            "--extra",
            "server",
            "--no-default-groups",
            "--format",
            "cyclonedx1.5",
            "--output-file",
            str(sbom),
            "--quiet",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    packages = {c["name"] for c in json.loads(sbom.read_bytes())["components"]}
    if packages & {"orjson", "fastmcp", "langgraph"} or not {"asyncpg", "pyjwt"} <= packages:
        raise ValueError("Unexpected server dependency graph")
    manifest = {
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "dirty": bool(subprocess.check_output(["git", "status", "--porcelain"])),
        "lock_sha256": digest(root / "uv.lock"),
        "files": {f.name: digest(f) for f in (wheel, source, sbom)},
    }
    (target / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps(manifest))


if __name__ == "__main__":
    verify(Path(sys.argv[1]).resolve())

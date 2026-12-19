"""Build with the preinstalled backend. No installation, index or publication."""

import hashlib
import json
import os
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import zipfile
from email.parser import BytesParser
from pathlib import Path


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_metadata(raw: bytes) -> None:
    attrs = BytesParser().parsebytes(raw)
    if attrs.get_all("Provides-Extra") != ["server"]:
        raise ValueError("Unexpected distribution extras")
    if attrs.get_all("License-Expression") != ["MIT"] or attrs.get_all("License-File") != [
        "LICENSE"
    ]:
        raise ValueError("Invalid license metadata")


def verify(target: Path) -> None:
    from hatchling.build import build_sdist, build_wheel  # type: ignore[import-not-found]

    root = Path.cwd()
    if not target.resolve().is_relative_to((root / "dist").resolve()):
        raise ValueError("Choose a new target under dist")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if subprocess.check_output(["git", "status", "--porcelain"]):
        raise ValueError("A clean revision is required")
    subprocess.run([sys.executable, "-I", "tests/check_distribution.py"], check=True)
    subprocess.run(["uv", "lock", "--check", "--offline"], check=True)

    tracked = set(subprocess.check_output(["git", "ls-files", "src"], text=True).splitlines())
    code = {n.removeprefix("src/") for n in tracked if n.endswith((".py", "py.typed"))}
    if not code or not (root / "uv.lock").exists():
        raise ValueError("Run from project root")
    target.mkdir(parents=True, exist_ok=False)
    wheel = target / build_wheel(str(target))
    source = target / build_sdist(str(target))
    license_files = {"LICENSE"}
    notice = (root / "LICENSE").read_text(encoding="utf-8")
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
            extracted = next(tmp.iterdir())
            if (extracted / "LICENSE").read_text(encoding="utf-8") != notice:
                raise ValueError("Source license mismatch")
            verify_metadata((extracted / "PKG-INFO").read_bytes())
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
            verify_metadata(z.read(prefix + "METADATA"))
            if z.read(prefix + "licenses/LICENSE").decode().replace("\r\n", "\n") != notice:
                raise ValueError("Wheel license mismatch")
            if b"quality_engine.replay.cli:entrypoint" not in z.read(prefix + "entry_points.txt"):
                raise ValueError("Missing console script")
        for path in [wheel, rebuilt]:
            subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-S",
                    "-c",
                    "import sys, importlib.metadata as meta; "
                    "wheel=sys.argv.pop(1);sys.path[:0]=[wheel,sys.argv.pop(1)];"
                    "import quality_engine,quality_engine.review_server,quality_engine.identity;"
                    "assert quality_engine.review_server.__file__.startswith(wheel);"
                    "assert quality_engine.identity.__file__.startswith(wheel);"
                    "assert '.whl' in quality_engine.__file__;"
                    "dist=next(meta.distributions(path=[wheel]));"
                    "entry,=dist.entry_points.select(group='console_scripts',name='agentostat');"
                    "entry.load()()",
                    str(path),
                    sysconfig.get_path("purelib"),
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
    if (
        packages & {"orjson", "fastmcp", "langgraph", "pydantic-evals", "gepa", "temporalio"}
        or not {"asyncpg", "pyjwt"} <= packages
    ):
        raise ValueError("Unexpected server dependency graph")
    manifest = {
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "dirty": bool(subprocess.check_output(["git", "status", "--porcelain"])),
        "lock_sha256": digest(root / "uv.lock"),
        "files": {f.name: digest(f) for f in (wheel, source, sbom)},
    }
    if manifest["dirty"] or manifest["commit"] != head:
        raise ValueError("Checkout changed during verification")
    (target / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps(manifest))


if __name__ == "__main__":
    verify(Path(sys.argv[1]).resolve())

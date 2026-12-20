"""Build with the preinstalled backend. Optional local wheel installation without index access."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_metadata(raw: bytes) -> None:
    attrs = BytesParser().parsebytes(raw)
    version = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    if attrs.get_all("Name") != ["agentostat"] or attrs.get_all("Version") != [version]:
        raise ValueError("Unexpected package identity")
    if attrs.get_all("Provides-Extra") != ["server"]:
        raise ValueError("Unexpected distribution extras")
    if attrs.get_all("License-Expression") != ["MIT"] or attrs.get_all("License-File") != [
        "LICENSE"
    ]:
        raise ValueError("Invalid license metadata")


def _runtime_purelib(root: Path) -> str:
    """Resolve the reviewed runtime purelib even when launched via an ephemeral `uv --with` venv."""
    current = Path(sysconfig.get_path("purelib"))
    if (current / "asyncpg").exists():
        return str(current)
    venv = root / ".venv" / ("Lib/site-packages" if os.name == "nt" else "lib")
    if os.name == "nt" and (venv / "asyncpg").exists():
        return str(venv)
    if venv.exists():
        for candidate in sorted(venv.glob("python*/site-packages")):
            if (candidate / "asyncpg").exists():
                return str(candidate)
    return str(current)


def installed_smoke(wheel: Path, expected: str) -> None:
    """Install only the inspected local artifact. Borrow already reviewed dependencies."""
    if digest(wheel) != expected or not wheel.name.endswith("-py3-none-any.whl"):
        raise ValueError("Unexpected local artifact")
    wheel = wheel.resolve()
    root = Path.cwd()
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("UV_", "PYTHON", "PIP_")) and k != "VIRTUAL_ENV"
    }
    env["PYTHONNOUSERSITE"] = "1"
    with tempfile.TemporaryDirectory() as work:
        tmp = Path(work).resolve()
        if tmp.is_relative_to(root):
            raise ValueError("Set the system temporary directory outside the checkout")
        venv = tmp / "trial"
        uv = ["uv", "--no-config", "--offline", "--no-python-downloads", "--no-cache"]
        subprocess.run(
            [*uv, "venv", "--python", sys.executable, str(venv)], cwd=tmp, env=env, check=True
        )
        scripts = venv / ("Scripts" if os.name == "nt" else "bin")
        python = str(scripts / ("python.exe" if os.name == "nt" else "python"))
        subprocess.run(
            [
                *uv,
                "pip",
                "install",
                "--python",
                python,
                "--no-index",
                "--no-deps",
                "--no-build",
                "--require-hashes",
                "-r",
                "-",
            ],
            input=f"{wheel.as_uri()} --hash=sha256:{expected}\n",
            text=True,
            cwd=tmp,
            env=env,
            check=True,
        )
        pure = Path(
            subprocess.check_output(
                [python, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                text=True,
                cwd=tmp,
                env=env,
            ).strip()
        ).resolve()
        if not pure.is_relative_to(venv):
            raise ValueError("Unexpected install environment")
        # A plain path appends dependencies after our installation, without running
        # editable hooks or other .pth files from the original environment.
        (pure / "reviewed_runtime.pth").write_text(_runtime_purelib(root) + "\n", encoding="utf-8")
        subprocess.run(
            [
                python,
                "-I",
                "-c",
                "from pathlib import Path; import sys,importlib.metadata as m;"
                "import quality_engine as q,quality_engine.review_server as s,"
                "quality_engine.identity;"
                "base=Path(sys.argv[1]); dist=m.distribution('agentostat');"
                "assert Path(dist.locate_file('')).resolve()==base;"
                "assert dist.metadata['License-Expression']=='MIT';"
                "assert all(Path(mod.__file__).resolve().is_relative_to(base) "
                "for mod in (q,s,quality_engine.identity))",
                str(pure),
            ],
            check=True,
            cwd=tmp,
            env=env,
        )
        launcher = scripts / ("agentostat.exe" if os.name == "nt" else "agentostat")
        for fixture, status in [("cases", 1), ("candidate", 0), ("absent", 2)]:
            base = tmp if status == 2 else root / "docs/contracts"
            path = base / (fixture + ".jsonl")
            report = tmp / (fixture + ".json")
            result = subprocess.run(
                [str(launcher), "replay", str(path), "--output", str(report)],
                cwd=tmp,
                env=env,
                capture_output=True,
                timeout=30,
            )
            if result.returncode != status or report.exists() != (status != 2):
                raise ValueError(f"Unexpected installed CLI result on {fixture}")
            if status != 2 and json.loads(report.read_bytes())["exit_code"] != status:
                raise ValueError("Incorrect report")
        print("Installed wheel imports and CLI exits 1, 0, 2 verified")


def verify(target: Path, *, install_check: bool = False) -> None:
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
    wheel_hash = digest(wheel)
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
        if digest(rebuilt) != wheel_hash:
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
                    _runtime_purelib(root),
                    "replay",
                    str(root / "docs/contracts/candidate.jsonl"),
                ],
                cwd=work,
                check=True,
            )
    if install_check:
        installed_smoke(wheel, wheel_hash)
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
        "installed_smoke": install_check,
        "python": sys.version.split()[0],
        "lock_sha256": digest(root / "uv.lock"),
        "files": {f.name: digest(f) for f in (wheel, source, sbom)},
    }
    if digest(wheel) != wheel_hash:
        raise ValueError("Wheel changed during verification")
    if manifest["dirty"] or manifest["commit"] != head:
        raise ValueError("Checkout changed during verification")
    (target / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps(manifest))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    parser.add_argument(
        "--install-check",
        action="store_true",
        help="Install only the inspected first-party wheel in a temporary offline environment",
    )
    args = parser.parse_args()
    verify(args.target.resolve(), install_check=args.install_check)

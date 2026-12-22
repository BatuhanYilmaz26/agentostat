"""Build the registry allowlist and verify immutable release bytes without package imports."""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

INDEXES = {"testpypi": "test.pypi.org", "pypi": "pypi.org"}
SBOM = "sbom.cdx.json"


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def names(version: str) -> set[str]:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Expected stable release version")
    return {f"agentostat-{version}-py3-none-any.whl", f"agentostat-{version}.tar.gz"}


def manifest(root: Path, version: str, commit: str) -> dict[str, Any]:
    if not re.fullmatch("[a-f0-9]{40}", commit):
        raise ValueError("Invalid source revision")
    packages = root / "packages"
    if (
        root.is_symlink()
        or packages.is_symlink()
        or {p.name for p in packages.iterdir()} != names(version)
    ):
        raise ValueError("Unexpected registry payload")
    files = [root / SBOM, *sorted(packages.iterdir())]
    if any(p.is_symlink() or not p.is_file() or not p.stat().st_size for p in files):
        raise ValueError("Missing or invalid artifact")
    bom = json.loads(files[0].read_bytes())
    components = {c["name"] for c in bom["components"]}
    if (
        bom.get("bomFormat") != "CycloneDX"
        or not {"asyncpg", "pyjwt", "cryptography"} <= components
        or components & {"fastmcp", "langgraph", "orjson", "temporalio", "gepa", "pydantic-evals"}
    ):
        raise ValueError("Unexpected server SBOM")
    return {"commit": commit, "version": version, "files": {p.name: digest(p) for p in files}}


def prepare(source: Path, root: Path, version: str, commit: str) -> str:
    packages = root / "packages"
    packages.mkdir(parents=True, exist_ok=False)
    for name in sorted(names(version) | {SBOM}):
        path = source / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("Missing or unexpected release file")
        shutil.copyfile(path, (root if name == SBOM else packages) / name)
    path = root / "manifest.json"
    path.write_text(
        json.dumps(manifest(root, version, commit), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return digest(path)


def verify(root: Path, version: str, commit: str, expected: str) -> dict[str, str]:
    path = root / "manifest.json"
    if (
        path.is_symlink()
        or {p.name for p in root.iterdir()} != {"manifest.json", "packages", SBOM}
        or digest(path) != expected
        or json.loads(path.read_bytes()) != manifest(root, version, commit)
    ):
        raise ValueError("Release manifest mismatch")
    return {p.name: digest(p) for p in (root / "packages").iterdir()}


def registry_urls(
    data: dict[str, Any], version: str, files: dict[str, str], index: str
) -> dict[str, str]:
    if (
        data["info"]["name"] != "agentostat"
        or data["info"]["version"] != version
        or set(files) != names(version)
    ):
        raise ValueError("Unexpected registry identity")
    host = "test-files.pythonhosted.org" if index == "testpypi" else "files.pythonhosted.org"
    result: dict[str, str] = {}
    for item in data["urls"]:
        name = item["filename"]
        url = urlsplit(item["url"])
        if (
            name not in files
            or name in result
            or item["yanked"] is not False
            or item["digests"]["sha256"] != files[name]
            or url.scheme != "https"
            or url.netloc != host
            or not url.path.endswith("/" + name)
            or url.query
            or url.fragment
        ):
            raise ValueError("Unexpected registry file")
        result[name] = item["url"]
    return result


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def fetch(url: str, limit: int) -> bytes:
    with urllib.request.build_opener(_NoRedirect).open(url, timeout=10) as response:
        if response.geturl() != url:
            raise ValueError("Unexpected registry redirect")
        raw: bytes = response.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("Oversize registry response")
        return raw


def confirm(root: Path, version: str, files: dict[str, str], index: str) -> None:
    url = f"https://{INDEXES[index]}/pypi/agentostat/{version}/json"
    for attempt in range(6):
        try:
            urls = registry_urls(json.loads(fetch(url, 1048576)), version, files, index)
            if set(urls) == set(files):
                for name, link in urls.items():
                    raw = fetch(link, (root / "packages" / name).stat().st_size)
                    if hashlib.sha256(raw).hexdigest() != files[name]:
                        raise ValueError("Downloaded bytes differ from tested artifact")
                return
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
        if attempt < 5:
            time.sleep(2**attempt)
    raise ValueError("Registry has not served both files")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("release-dist"))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prepare", type=Path)
    mode.add_argument("--verify")
    parser.add_argument("--index", choices=INDEXES)
    args = parser.parse_args()
    version = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if args.prepare:
        print(prepare(args.prepare, args.root, version, commit))
    else:
        files = verify(args.root, version, commit, args.verify)
        if args.index:
            confirm(args.root, version, files, args.index)


if __name__ == "__main__":
    main()

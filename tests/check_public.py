"""Check relative inline Markdown links in the tracked tree using only Git and Python."""

import posixpath
import re
import subprocess
from urllib.parse import unquote


def main() -> None:
    paths = set(subprocess.check_output(["git", "ls-files", "-z"]).decode().split("\0")) - {""}
    count = 0
    for name in sorted(paths):
        if not name.endswith(".md"):
            continue
        content = subprocess.check_output(["git", "show", ":" + name]).decode()
        for link in re.findall(r"\]\(([^)]+)\)", content):
            path = unquote(link.split("#")[0])
            if not path or ":" in path:
                continue
            target = posixpath.normpath(posixpath.join(posixpath.dirname(name), path))
            if target not in paths and not any(p.startswith(target + "/") for p in paths):
                raise ValueError(f"Unpublished relative link in {name}")
            count += 1
    if not count:
        raise ValueError("No relative links checked")
    print(f"Checked {count} relative inline links in the Git index")


if __name__ == "__main__":
    main()

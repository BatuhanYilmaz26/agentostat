"""Load tunable files so that a proposed change can be tested before it goes live."""

import os
from pathlib import Path


def config_path(relative: str, root: str | Path = ".") -> Path:
    """Resolve a tunable file, honouring the copy the agent stages while checking a fix.

    Loading prompts and settings through this function is what lets a proposed change be
    tested before it reaches the live file.
    """
    staged = os.environ.get("AGENTOSTAT_CONFIG_ROOT")
    if staged is None:
        return Path(root) / relative
    path = Path(staged) / relative
    receipt = os.environ.get("AGENTOSTAT_CONFIG_RECEIPT")
    if receipt and path.exists():
        with open(receipt, "a", encoding="utf-8") as out:
            out.write(relative.replace("\\", "/") + "\n")
    return path if path.exists() else Path(root) / relative

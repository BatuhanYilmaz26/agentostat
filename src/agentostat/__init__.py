"""Public import name for applications.

``from agentostat import Observer, config_path`` instruments an app and makes its settings
testable. ``Finding``, ``Run`` and ``Limits`` are what a custom detector needs. Names load on
first use, so importing one of them does not pay for the rest.
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

from quality_engine import __version__

if TYPE_CHECKING:
    from quality_engine.ambient.config import Limits
    from quality_engine.ambient.detectors import Finding
    from quality_engine.ambient.model import Kind, Run, Severity, Step
    from quality_engine.sdk import Observer
    from quality_engine.tuning import config_path

__all__ = [
    "Finding",
    "Kind",
    "Limits",
    "Observer",
    "Run",
    "Severity",
    "Step",
    "__version__",
    "config_path",
]
_HOMES = {
    "Finding": "ambient.detectors",
    "Kind": "ambient.model",
    "Limits": "ambient.config",
    "Observer": "sdk",
    "Run": "ambient.model",
    "Severity": "ambient.model",
    "Step": "ambient.model",
    "config_path": "tuning",
}


def __getattr__(name: str) -> Any:
    if name not in _HOMES:
        raise AttributeError(f"module 'agentostat' has no attribute {name!r}")
    return getattr(import_module(f"quality_engine.{_HOMES[name]}"), name)

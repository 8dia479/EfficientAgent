"""Compatibility package for imports from the former NexusCode namespace.

EfficientAgent is the canonical package. This alias intentionally remains for
existing installations and downstream code during the package rename.
"""

from __future__ import annotations

import importlib
import sys

from efficientagent import __version__ as __version__

_SUBMODULES = (
    "agent",
    "browser",
    "changes",
    "cli",
    "config",
    "context",
    "errors",
    "interactions",
    "mcp",
    "models",
    "permissions",
    "providers",
    "providers.base",
    "providers.openai_compatible",
    "scheduler",
    "skills",
    "storage",
    "terminal",
    "tools",
    "web",
)

for _name in _SUBMODULES:
    _module = importlib.import_module(f"efficientagent.{_name}")
    sys.modules[f"{__name__}.{_name}"] = _module
    if "." not in _name:
        globals()[_name] = _module

del _name, _module

"""Per-directory daemons of the workspace runtime (plan 03): reader, writer and bash pools per active
directory group and the reactive autoscaler (the flush ledger and barrier are ``scigent.workspace.ledger``).

Modules: ``autoscale`` (pure policy), ``pool`` (fair queue and workers), ``bash_shell`` /
``shell_discovery`` (persistent shells), ``bash_pool`` (the shell job), ``group`` (the pools of one
root), ``registry`` (routing, absorb, retirement, the devd loop) and ``settings``.

Importing this package is cheap and side-effect free: the names below load their module on first
access, and nothing starts a thread until the registry's first ``attach``/``submit``.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from scigent.workspace.daemons.group import DaemonGroup
    from scigent.workspace.daemons.registry import DaemonRegistry, default_registry, reset_default_registry
    from scigent.workspace.daemons.settings import DaemonSettings

__all__ = ["DaemonGroup", "DaemonRegistry", "DaemonSettings", "default_registry", "reset_default_registry"]

_LAZY = {
    "DaemonGroup": "scigent.workspace.daemons.group",
    "DaemonRegistry": "scigent.workspace.daemons.registry",
    "default_registry": "scigent.workspace.daemons.registry",
    "reset_default_registry": "scigent.workspace.daemons.registry",
    "DaemonSettings": "scigent.workspace.daemons.settings",
}


def __getattr__(name: str) -> Any:
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(module), name)

"""Per-directory daemons of the code-dev runtime (plan 03): reader, writer and bash pools per active
directory group, the reactive autoscaler, the global flush ledger and the epoch barrier.

Modules: ``autoscale`` (pure policy), ``pool`` (fair queue and workers), ``ledger`` (flush sequence
numbers and the barrier), ``bash_shell`` / ``shell_discovery`` (persistent shells), ``group`` (the
pools of one root), ``registry`` (routing, absorb, retirement, the devd loop) and ``settings``.

Importing this package is cheap and side-effect free: the names below load their module on first
access, and nothing starts a thread until the registry's first ``attach``/``submit``.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from scigent.code_dev.devd.group import DaemonGroup
    from scigent.code_dev.devd.registry import DaemonRegistry, default_registry, reset_default_registry
    from scigent.code_dev.devd.settings import DevdSettings

__all__ = ["DaemonGroup", "DaemonRegistry", "DevdSettings", "default_registry", "reset_default_registry"]

_LAZY = {
    "DaemonGroup": "scigent.code_dev.devd.group",
    "DaemonRegistry": "scigent.code_dev.devd.registry",
    "default_registry": "scigent.code_dev.devd.registry",
    "reset_default_registry": "scigent.code_dev.devd.registry",
    "DevdSettings": "scigent.code_dev.devd.settings",
}


def __getattr__(name: str) -> Any:
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(module), name)

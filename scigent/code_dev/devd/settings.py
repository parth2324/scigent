"""Daemon settings (plan 03 3.1/3.5/3.8, build item DV5).

:class:`DevdSettings` is the one place the devd runtime reads its knobs. Until the config fields land
(integration item I5 adds ``devd_*`` to ``ScigentConfig``), :meth:`DevdSettings.from_config` reads them
with ``getattr`` and falls back to the local defaults below, so any object (or ``None``) works as a
config. A present but invalid value raises ``ValueError`` naming the field: a wrong knob is a
configuration error, never silently replaced.

Config fields read (all optional):

=============================  ===========================================================
``devd_tick_s``                autoscaler tick period (0.25 s)
``devd_group_idle_ttl_s``      idle group retirement (300 s)
``devd_io_max_workers``        the global ``devd-io`` executor cap (32)
``devd_shutdown_drain_s``      shutdown bound for busy workers (10 s)
``devd_barrier_timeout_s``     tool-side barrier budget (30 s; the hook budget is pinned in
                               ``interfaces.BARRIER_TIMEOUT_HOOK_S``)
``devd_bash_output_chars``     bash result cap (30 000)
``devd_bash_recycle_calls``    shell recycle after N calls (500)
``devd_flush_fsync``           fsync before replace (False)
``devd_ram_policy``            ``HIGH_FANOUT`` / ``CUSTOM_FANOUT`` / ``NO_FANOUT``
``devd_cores``                 core count used for the per-group caps (``os.cpu_count()``)
``devd_<kind>_max``            extra per-group ceiling for ``reader`` / ``writer`` / ``bash``
=============================  ===========================================================
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from scigent.code_dev.devd.autoscale import RAM_POLICIES, AutoscaleParams, default_params
from scigent.code_dev.interfaces import BARRIER_TIMEOUT_TOOL_S, DAEMON_KINDS, DaemonKind

__all__ = ["DevdSettings"]

_MISSING = object()


def _num(config: object, name: str, default: float, *, positive: bool = True) -> float:
    value = getattr(config, name, _MISSING) if config is not None else _MISSING
    if value is _MISSING or value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    if value < 0 or (positive and value == 0):
        raise ValueError(f"{name} must be {'> 0' if positive else '>= 0'}, got {value!r}")
    return float(value)


def _int(config: object, name: str, default: int | None, *, minimum: int = 1) -> int | None:
    value = getattr(config, name, _MISSING) if config is not None else _MISSING
    if value is _MISSING or value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int, got {value!r}")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value!r}")
    return value


@dataclass(frozen=True, slots=True)
class DevdSettings:
    """Knobs of the devd runtime. Immutable; build with :meth:`from_config` or directly in tests."""

    tick_s: float = 0.25
    group_idle_ttl_s: float = 300.0
    io_max_workers: int = 32
    shutdown_drain_s: float = 10.0
    barrier_timeout_s: float = BARRIER_TIMEOUT_TOOL_S
    bash_output_chars: int = 30_000
    bash_recycle_calls: int = 500
    flush_fsync: bool = False
    ram_policy: str = "HIGH_FANOUT"
    cores: int | None = None  # None: os.cpu_count()
    max_overrides: Mapping[DaemonKind, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("tick_s", "group_idle_ttl_s", "barrier_timeout_s"):
            v = getattr(self, name)
            if not (v > 0 and math.isfinite(v)):
                raise ValueError(f"{name} must be finite and > 0")
        if not (self.shutdown_drain_s >= 0 and math.isfinite(self.shutdown_drain_s)):
            raise ValueError("shutdown_drain_s must be finite and >= 0")
        for name in ("io_max_workers", "bash_output_chars", "bash_recycle_calls"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be >= 1")
        if self.ram_policy not in RAM_POLICIES:
            raise ValueError(f"ram_policy must be one of {RAM_POLICIES}, got {self.ram_policy!r}")
        if self.cores is not None and self.cores < 1:
            raise ValueError("cores must be >= 1")
        for kind, cap in self.max_overrides.items():
            if kind not in DAEMON_KINDS:
                raise ValueError(f"unknown daemon kind in max_overrides: {kind!r}")
            if isinstance(cap, bool) or not isinstance(cap, int) or cap < 0:
                raise ValueError(f"max_overrides[{kind!r}] must be an int >= 0")

    @property
    def effective_cores(self) -> int:
        return self.cores or os.cpu_count() or 1

    def params(self, kind: DaemonKind) -> AutoscaleParams:
        """Autoscale params of ``kind``: the starting constants, ``max`` from the RAM policy and
        core count, lowered by ``devd_<kind>_max`` when set (never raised)."""
        base = default_params(kind, ram_policy=self.ram_policy, cores=self.effective_cores)
        return base.with_max(self.max_overrides.get(kind))

    @classmethod
    def from_config(cls, config: Any = None) -> DevdSettings:
        """Read the ``devd_*`` fields of ``config`` (any object; ``None`` = all defaults)."""
        d = cls()
        policy = getattr(config, "devd_ram_policy", None) if config is not None else None
        if policy is not None and not isinstance(policy, str):
            raise ValueError(f"devd_ram_policy must be a string, got {policy!r}")
        fsync = getattr(config, "devd_flush_fsync", None) if config is not None else None
        if fsync is not None and not isinstance(fsync, bool):
            raise ValueError(f"devd_flush_fsync must be a bool, got {fsync!r}")
        overrides: dict[DaemonKind, int] = {}
        for kind in DAEMON_KINDS:
            cap = _int(config, f"devd_{kind}_max", None, minimum=0)
            if cap is not None:
                overrides[kind] = cap
        return cls(
            tick_s=_num(config, "devd_tick_s", d.tick_s),
            group_idle_ttl_s=_num(config, "devd_group_idle_ttl_s", d.group_idle_ttl_s),
            io_max_workers=_int(config, "devd_io_max_workers", d.io_max_workers) or d.io_max_workers,
            shutdown_drain_s=_num(config, "devd_shutdown_drain_s", d.shutdown_drain_s, positive=False),
            barrier_timeout_s=_num(config, "devd_barrier_timeout_s", d.barrier_timeout_s),
            bash_output_chars=_int(config, "devd_bash_output_chars", d.bash_output_chars) or d.bash_output_chars,
            bash_recycle_calls=_int(config, "devd_bash_recycle_calls", d.bash_recycle_calls) or d.bash_recycle_calls,
            flush_fsync=d.flush_fsync if fsync is None else fsync,
            ram_policy=d.ram_policy if policy is None else policy.upper(),
            cores=_int(config, "devd_cores", None),
            max_overrides=overrides,
        )

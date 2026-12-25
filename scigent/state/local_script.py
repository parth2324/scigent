"""Pure durable-state vocabulary for driver-local authored scripts."""

from __future__ import annotations

from typing import Literal

LocalScriptStatus = Literal[
    "launching",
    "running",
    "stop_requested",
    "succeeded",
    "failed",
    "timed_out",
    "memory_limited",
    "stopped",
    "orphan_reaped",
    "outcome_unknown_after_restart",
    "launch_failed",
]

NONTERMINAL_STATUSES: tuple[LocalScriptStatus, ...] = ("launching", "running", "stop_requested")
TERMINAL_STATUSES: tuple[LocalScriptStatus, ...] = (
    "succeeded",
    "failed",
    "timed_out",
    "memory_limited",
    "stopped",
    "orphan_reaped",
    "outcome_unknown_after_restart",
    "launch_failed",
)
ALL_STATUSES = NONTERMINAL_STATUSES + TERMINAL_STATUSES
STATUS_CHECK_SQL = "status IN (" + ", ".join(f"'{status}'" for status in ALL_STATUSES) + ")"

MemoryBackend = Literal["cgroup_v2", "proc_rlimit"]
MEMORY_BACKENDS: tuple[MemoryBackend, ...] = ("cgroup_v2", "proc_rlimit")
MEMORY_BACKEND_CHECK_SQL = "memory_backend IN (" + ", ".join(f"'{value}'" for value in MEMORY_BACKENDS) + ")"

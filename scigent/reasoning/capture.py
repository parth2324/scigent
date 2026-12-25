"""CapturePoint dataclasses + buffered append.

Traces are buffered per-turn in memory and flushed to ``reasoning_traces``
atomically with the message persist. This matches the L1 spec: kill -9 between
turns must not produce partial trace rows out of sync with messages.
"""

from __future__ import annotations

import threading
from typing import Any, Literal

from pydantic import BaseModel, Field

CaptureType = Literal[
    "thinking",
    "tool_rationale",
    "plan",
    "gate_dialog",
    "host_query",
    "tool_exec",
    "skill_load",
    "delegation",
    "stored_read",
    "provider_quality",
]


class CapturePoint(BaseModel):
    """A single reasoning trace ready to flush."""

    turn_id: int
    capture_type: CaptureType
    content: str
    meta: dict[str, Any] = Field(default_factory=dict)

    def to_row(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "capture_type": self.capture_type,
            "content": self.content,
            "meta": self.meta,
        }


class TurnBuffer:
    """Thread-safe append buffer for a single turn's traces."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._buffer: list[CapturePoint] = []

    def append(self, point: CapturePoint) -> None:
        with self._lock:
            self._buffer.append(point)

    def drain(self) -> list[CapturePoint]:
        with self._lock:
            out = list(self._buffer)
            self._buffer.clear()
            return out

    def __len__(self) -> int:
        with self._lock:
            return len(self._buffer)


def capture_thinking(buffer: TurnBuffer, turn_id: int, content: str, **meta: Any) -> None:
    buffer.append(CapturePoint(turn_id=turn_id, capture_type="thinking", content=content, meta=dict(meta)))


def capture_provider_quality(buffer: TurnBuffer, turn_id: int, quality: dict[str, Any]) -> None:
    """Record one returned worker call's router-allowlisted provider quality decision."""
    provider = str(quality.get("provider", "provider"))
    selection = str(quality.get("selection", "unknown"))
    buffer.append(
        CapturePoint(
            turn_id=turn_id,
            capture_type="provider_quality",
            content=f"{provider} quality selection: {selection}",
            meta=dict(quality),
        )
    )


def capture_rationale(buffer: TurnBuffer, turn_id: int, content: str, **meta: Any) -> None:
    buffer.append(CapturePoint(turn_id=turn_id, capture_type="tool_rationale", content=content, meta=dict(meta)))


def capture_plan(buffer: TurnBuffer, turn_id: int, content: str, **meta: Any) -> None:
    buffer.append(CapturePoint(turn_id=turn_id, capture_type="plan", content=content, meta=dict(meta)))


def capture_gate_dialog(buffer: TurnBuffer, turn_id: int, content: str, **meta: Any) -> None:
    buffer.append(CapturePoint(turn_id=turn_id, capture_type="gate_dialog", content=content, meta=dict(meta)))


def capture_tool_exec(buffer: TurnBuffer, turn_id: int, content: str, **meta: Any) -> None:
    """Record a worker tool EXECUTION at the boundary (SOFT-1916 / LT2-1).

    ``meta`` carries the per-call record: ``call_id``, ``ordinal`` (the tool's index within its
    dispatch batch / SDK tool_use stream), ``tool_name``, ``ok``, ``latency_ms``, ``started_at``,
    ``ended_at``, plus ``error`` on failure and an optional bounded ``result_preview`` on success.
    Additive telemetry, distinct from ``capture_rationale`` — see ``ScigentAgent._capture_tool_exec``.
    """
    buffer.append(CapturePoint(turn_id=turn_id, capture_type="tool_exec", content=content, meta=dict(meta)))


def capture_delegation(buffer: TurnBuffer, turn_id: int, content: str, **meta: Any) -> None:
    """Record a delegate_task / delegate_parallel OUTCOME, structurally, before the guard (SOFT-2060).

    ``meta`` carries ``tool_name`` (``delegate_task`` / ``delegate_parallel``), ``children`` (a list of
    ``{child_session_id: str | None, ok: bool}`` — one per child that ran, empty for background/failed),
    the payload-level ``ok`` (distinct from the EFFECTIVE ``ok`` on the tool_exec row — SOFT-2123), and
    ``background_task_id`` (set only for a backgrounded delegation). One row per delegate tool call
    (a fan-out → one row carrying all children). Unlike the tool_exec ``result_preview``, the child ids
    here survive the claude_code MCP guard envelope and long fan-out ``text`` — the read seam
    (``child_delegations``) consumes this instead of regexing the truncated preview.
    """
    buffer.append(CapturePoint(turn_id=turn_id, capture_type="delegation", content=content, meta=dict(meta)))


def capture_stored_read(buffer: TurnBuffer, turn_id: int, **meta: Any) -> None:
    """Record one validated closed stored-read result without selector or result values."""
    buffer.append(
        CapturePoint(
            turn_id=turn_id,
            capture_type="stored_read",
            content="stored read committed",
            meta=dict(meta),
        )
    )


def capture_skill_load(buffer: TurnBuffer, turn_id: int, content: str, **meta: Any) -> None:
    """Record a SUCCESSFUL per-turn skill load (SOFT-1917 / LT2-2).

    ``meta`` carries at least ``name`` (the skill) and ``root`` (``bundled`` / ``user`` / ``project``),
    plus ``source`` (``tool`` for a worker ``load_skill`` execution, ``command`` / ``label`` for a
    host-driven body load). Distinct from the aggregate ``skill_usage`` counters — this is the per-turn
    behaviour signal joinable by ``(session_id, turn_id)``. Emitted only for loads that actually
    succeeded (see ``ScigentAgent._capture_skill_load``).
    """
    buffer.append(CapturePoint(turn_id=turn_id, capture_type="skill_load", content=content, meta=dict(meta)))

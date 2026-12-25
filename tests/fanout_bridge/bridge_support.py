"""Test support for the fan-out bridge: an in-memory StateDB stand-in and a fixture replayer.

``FakeStore`` implements exactly the ``StateDB`` methods the bridge calls, with the SAME guard
semantics as ``scigent/state/db.py`` (``finalize_deferred_delegate_outcome`` is a CAS on
``status = expected_status AND spawn_kind = 'delegate'``, validating the terminal pair first), so
exactly-once and lost-CAS behaviour is tested against the real contract without Postgres.

``load_events`` replays a recorded fixture (see ``recorder.py``): each raw CLI message is parsed by
the SDK's own ``parse_message`` into the genuine SDK dataclass, and ``${CLAUDE_CONFIG_DIR}`` is
pointed at the fixture's copied transcripts.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

FIXTURES = Path(__file__).resolve().parent / "fixtures"
FANOUT4 = FIXTURES / "fanout4"

_TERMINAL = {"completed", "error", "timeout", "stopped"}


@dataclass
class FakeStore:
    accept_interrupted: bool = True
    rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    runtime_history: dict[str, list[str]] = field(default_factory=dict)
    costs: list[dict[str, Any]] = field(default_factory=list)
    messages: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    cas_calls: list[tuple[str, str, str, bool]] = field(default_factory=list)
    #: ``child_finished_events`` rows written inside a winning CAS (``terminal_key`` = child id, unique).
    outbox: dict[str, dict[str, Any]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _next_id: int = 1

    # -- seeding (what the delegate_parallel handler does before the bridge) --
    def mint(self, child_id: str, parent_id: str = "host", persona: str = "data_specialist", runtime: dict | None = None) -> None:
        self.rows[child_id] = {
            "id": child_id,
            "parent_session_id": parent_id,
            "spawn_kind": "delegate",
            "active_agent_id": persona,
            "status": "active",
            "exit_reason": None,
            "iterations_used": None,
            "ended_at": None,
            "delegate_runtime": json.dumps(runtime or {"brief": "x", "tool_grant": ["Read"]}),
        }

    # -- StateDB surface --
    def get_session(self, session_id: str) -> dict[str, Any] | None:
        row = self.rows.get(session_id)
        return dict(row) if row is not None else None

    def set_delegate_runtime(self, session_id: str, runtime: dict[str, Any]) -> None:
        self.rows[session_id]["delegate_runtime"] = json.dumps(runtime)
        self.runtime_history.setdefault(session_id, []).append(runtime.get("fanout_state"))

    def finalize_deferred_delegate_outcome(
        self,
        session_id: str,
        *,
        expected_status: str,
        status: str,
        exit_reason: str,
        iterations_used: int | None,
        outbox: dict[str, Any] | None = None,
    ) -> bool:
        allowed = _TERMINAL | ({"interrupted"} if self.accept_interrupted else set())
        if expected_status not in {"active", "awaiting_late_return"}:
            raise ValueError(expected_status)
        if status not in allowed:
            raise ValueError(f"deferred delegate outcome must be terminal, got {status!r}")
        if not exit_reason:
            raise ValueError("exit_reason")
        with self._lock:
            row = self.rows.get(session_id)
            won = bool(row) and row["status"] == expected_status and row["spawn_kind"] == "delegate"
            if won:
                if outbox is not None:
                    missing = {"parent_session_id", "event_json", "background_task_id"} - set(outbox)
                    if missing:
                        raise ValueError(f"outbox missing {sorted(missing)}")
                    if session_id in self.outbox:
                        raise RuntimeError("unique terminal_key violated")  # the real index would
                    self.outbox[session_id] = {**outbox, "terminal_key": session_id}
                row.update(status=status, exit_reason=exit_reason, iterations_used=iterations_used, ended_at="now")
            self.cas_calls.append((session_id, status, exit_reason, won))
            return won

    def log_cost(self, **kwargs: Any) -> None:
        self.costs.append(kwargs)

    def append_messages(self, session_id: str, messages: Any, **_: Any) -> list[int]:
        out = []
        for m in messages:
            self.messages.setdefault(session_id, []).append(dict(m))
            out.append(self._next_id)
            self._next_id += 1
        return out

    def log_tool_call(self, **kwargs: Any) -> None:
        self.tool_calls.append(kwargs)

    # -- read helpers mirroring StateDB queries --
    def session_cost_usd_direct(self, session_id: str) -> float:
        return sum(c["usd"] for c in self.costs if c["session_id"] == session_id and c["provider"] != "delegation")

    def costs_for(self, session_id: str, role: str | None = None) -> list[dict[str, Any]]:
        return [c for c in self.costs if c["session_id"] == session_id and (role is None or c["role"] == role)]


def _subst(value: Any, mapping: dict[str, str]) -> Any:
    if isinstance(value, str):
        for k, v in mapping.items():
            value = value.replace(k, v)
        return value
    if isinstance(value, list):
        return [_subst(v, mapping) for v in value]
    if isinstance(value, dict):
        return {k: _subst(v, mapping) for k, v in value.items()}
    return value


@dataclass(frozen=True)
class Event:
    seq: int
    src: str  # message | hook | can_use_tool | action
    payload: Any  # parsed SDK message | hook input dict | raw record
    tool_use_id: str | None = None

    @property
    def name(self) -> str:
        if self.src == "message":
            return type(self.payload).__name__
        if self.src == "hook":
            return str(self.payload.get("hook_event_name"))
        return self.src


def load_meta(fixture: Path = FANOUT4) -> dict[str, Any]:
    return json.loads((fixture / "meta.json").read_text(encoding="utf-8"))


def load_events(fixture: Path = FANOUT4) -> list[Event]:
    from claude_agent_sdk._internal.message_parser import parse_message

    mapping = {"${CLAUDE_CONFIG_DIR}": str(fixture / "cfg"), "${WORK_DIR}": str(fixture / "work")}
    out: list[Event] = []
    for line in (fixture / "events.jsonl").read_text(encoding="utf-8").splitlines():
        record = _subst(json.loads(line), mapping)
        if record["src"] == "message":
            msg = parse_message(record["raw"])
            if msg is not None:
                out.append(Event(record["seq"], "message", msg))
        elif record["src"] == "hook":
            out.append(Event(record["seq"], "hook", record["input"], record.get("tool_use_id")))
        else:
            out.append(Event(record["seq"], record["src"], record))
    return out


def brief_of_call(events: list[Event]) -> dict[str, str]:
    """P → brief id, from the coordinator's recorded Agent calls."""
    out: dict[str, str] = {}
    for e in events:
        if e.src == "message" and e.name == "AssistantMessage" and e.payload.parent_tool_use_id is None:
            for b in e.payload.content:
                if type(b).__name__ == "ToolUseBlock" and b.name == "Agent":
                    out[b.id] = b.input["prompt"].split()[0].removeprefix("BRIEF:")
    return out


def feed(bridge: Any, events: list[Event]) -> list[tuple[Event, Any]]:
    """Replay events into the bridge in recorded order; returns (event, result) for hooks/permissions."""
    results = []
    for e in events:
        if e.src == "message":
            bridge.handle_message(e.payload)
        elif e.src == "hook":
            results.append((e, bridge.handle_hook(e.payload, e.tool_use_id)))
        elif e.src == "can_use_tool":
            results.append((e, bridge.check_tool_call(e.payload["agent_id"], e.payload["tool_use_id"])))
    return results


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

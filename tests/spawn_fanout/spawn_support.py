"""Harness for driving ``delegate_parallel`` / ``delegate_task`` through the TOOL ENTRY without Postgres.

``FakeDB`` implements the ``StateDB`` methods the spawn path, the fan-out bridge and the sink call, with
the SAME guard semantics as ``scigent/state/db.py`` where it matters (``finalize_deferred_delegate_outcome``
is a CAS on ``status = expected_status AND spawn_kind = 'delegate'``; ``merge_delegate_runtime`` merges
top-level keys). ``Harness`` patches the seams that need a real database: ``ChildSpec.mint`` returns a
``FakeChild`` whose ``sessions`` row is inserted into ``FakeDB``, and the host has no live process.

Everything else — routing, mint, runtime JSON, brief row, the supervisor call, the envelope — is the
real code.
"""

from __future__ import annotations

import itertools
import json
import threading
import types
from dataclasses import dataclass, field
from typing import Any

_TERMINAL = {"completed", "error", "timeout", "stopped", "interrupted"}
_ids = itertools.count(1)


@dataclass
class FakeDB:
    rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    runtime_history: dict[str, list[Any]] = field(default_factory=dict)
    messages: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    costs: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    cas_calls: list[tuple[str, str, str, bool]] = field(default_factory=list)
    outcomes: list[tuple[str, str, str | None]] = field(default_factory=list)
    stop_marks: list[str] = field(default_factory=list)
    owner: str = "local"
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _msg_id: int = 100

    def insert_child(self, child_id: str, parent_id: str, persona: str) -> None:
        self.rows[child_id] = {
            "id": child_id,
            "parent_session_id": parent_id,
            "spawn_kind": "delegate",
            "active_agent_id": persona,
            "status": "active",
            "exit_reason": None,
            "iterations_used": None,
            "delegate_runtime": None,
        }

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        row = self.rows.get(session_id)
        return dict(row) if row is not None else None

    def get_session_owner(self, session_id: str, default: str | None = None) -> str | None:
        return self.owner

    def runtime(self, session_id: str) -> dict[str, Any]:
        raw = self.rows[session_id]["delegate_runtime"]
        return json.loads(raw) if raw else {}

    def set_delegate_runtime(self, session_id: str, runtime: dict[str, Any]) -> None:
        with self._lock:
            self.rows[session_id]["delegate_runtime"] = json.dumps(runtime)
            self.runtime_history.setdefault(session_id, []).append(runtime.get("fanout_state"))

    def merge_delegate_runtime(self, session_id: str, patch: dict[str, Any]) -> None:
        with self._lock:
            row = self.rows.get(session_id)
            if row is None:
                return
            current = json.loads(row["delegate_runtime"]) if row["delegate_runtime"] else {}
            current.update(patch)
            row["delegate_runtime"] = json.dumps(current)
            self.runtime_history.setdefault(session_id, []).append(current.get("fanout_state"))

    def finalize_deferred_delegate_outcome(
        self,
        session_id: str,
        *,
        expected_status: str,
        status: str,
        exit_reason: str,
        iterations_used: int | None,
        outbox: Any = None,
    ) -> bool:
        if status not in _TERMINAL or not exit_reason:
            raise ValueError(status)
        with self._lock:
            row = self.rows.get(session_id)
            won = bool(row) and row["status"] == expected_status and row["spawn_kind"] == "delegate"
            if won:
                row.update(status=status, exit_reason=exit_reason, iterations_used=iterations_used)
            self.cas_calls.append((session_id, status, exit_reason, won))
            return won

    def set_session_outcome(self, session_id: str, *, status: str, exit_reason: str | None, iterations_used: Any) -> bool:
        # ``outcomes`` records every ATTEMPT; the row honours the real CAS (first terminal write wins).
        from scigent.state.db import SESSION_TERMINAL_STATUSES

        self.outcomes.append((session_id, status, exit_reason))
        row = self.rows.get(session_id)
        if row is None or row.get("status") in SESSION_TERMINAL_STATUSES:
            return False
        row.update(status=status, exit_reason=exit_reason)
        return True

    def append_messages(self, session_id: str, messages: Any, **_: Any) -> list[int]:
        out = []
        with self._lock:
            for m in messages:
                self.messages.setdefault(session_id, []).append(dict(m))
                self._msg_id += 1
                out.append(self._msg_id)
        return out

    def log_cost(self, **kwargs: Any) -> None:
        self.costs.append(kwargs)

    def log_tool_call(self, **kwargs: Any) -> None:
        self.tool_calls.append(kwargs)

    def mark_session_stop_requested(self, session_id: str) -> None:
        self.stop_marks.append(session_id)

    def load_transcript(self, session_id: str) -> list[dict[str, Any]]:
        return list(self.messages.get(session_id, []))

    def session_cost_usd(self, session_id: str) -> float:
        return 0.0


class FakeChild:
    """Stands in for a minted ``ChildSpec``."""

    def __init__(self, db: FakeDB, parent_session_id: str, persona: str, brief_prefix: str) -> None:
        self.session_id = f"child-{next(_ids)}"
        self.brief_prefix = brief_prefix
        self.user_id_int = 7
        self.worker_model_override = None
        db.insert_child(self.session_id, parent_session_id, persona)


def tool(name: str) -> Any:
    return types.SimpleNamespace(name=name)


class Harness:
    """Patch spawn's DB and child-mint seams onto a ``FakeDB``."""

    def __init__(self, monkeypatch: Any, *, host: str = "host") -> None:
        from scigent.delegation import spawn
        from scigent.delegation.child_spec import ChildSpec
        from scigent.tools import delegation as delegation_tools

        self.spawn = spawn
        self.tools = delegation_tools
        self.db = FakeDB()
        self.host = host
        self.constructed: list[FakeChild] = []
        self.scopes: dict[str, dict[str, Any]] = {}
        db = self.db

        monkeypatch.setattr("scigent.state.db.get_state_db", lambda *a, **k: db)
        monkeypatch.setattr(spawn, "_state_db", lambda: db)
        monkeypatch.setattr(
            spawn,
            "resolve_parent_context",
            lambda: {"parent_session_id": host, "parent_tools": [], "parent_declared_tool_scope": None},
        )

        def mint(**kw: Any) -> FakeChild:
            child = FakeChild(db, kw["parent_session_id"], kw["agent_id"], kw["brief_prefix"])
            self.constructed.append(child)
            return child

        monkeypatch.setattr(ChildSpec, "mint", staticmethod(mint))
        monkeypatch.setattr(spawn, "_specialist_runtime_snapshot", lambda **kw: None)
        monkeypatch.setattr(spawn, "_live_host_session", lambda sid: None)

        def resolve_scope(*, persona: str, tool_allowlist: str, **_: Any) -> dict[str, Any]:
            if persona == "bogus":
                return {"error": {"ok": False, "error": "unknown_persona", "persona": persona}}
            scope = self.scopes.get(persona) or {}
            return {
                "child_tools": scope.get("tools", [tool("read_file")]),
                "child_agent_id": persona or "delegated_worker",
                "child_manifest": scope.get("manifest", types.SimpleNamespace(review_gates=[], model=None)),
                "unavailable_tools": [],
                "child_advisory": None,
            }

        monkeypatch.setattr(spawn, "_resolve_child_scope", resolve_scope)

    def delegate_parallel(self, briefs: list[Any], **kw: Any) -> dict[str, Any]:
        result = self.tools.delegate_parallel(briefs=briefs, **kw)
        assert isinstance(result, dict), result
        return result

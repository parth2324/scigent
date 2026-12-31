"""Workstream D flags-off seam (WAVE2 I1): with every wave-2 flag off the spawn path is wave 1.

* ``delegate_parallel``'s advertised schema is wave 1 plus ``active_dir`` / ``contract`` (``legacy``
  AND ``fresh``), and only ``auto``/``fork`` add the ``context`` property;
* the tool never consults the router, the supervisor or the fan-out modules, and returns the wave-1
  golden envelope;
* ``_run_one_brief``'s runtime envelope is a straight call (no capacity manager, no ContextVar);
* stop/resume/get-result read nothing new for a wave-1 row.
"""

from __future__ import annotations

import json
import sys
from typing import Any

import pytest
from spawn_fanout.spawn_support import Harness

from scigent.delegation.child_contract import child_contract_schema

#: The wave-1 ``briefs`` schema plus the child's ``active_dir`` and ``contract``.
WAVE1_BRIEFS_SCHEMA = {
    "type": "array",
    "description": "List of sub-task briefs to run concurrently.",
    "items": {
        "type": "object",
        "properties": {
            "task": {"type": "string", "description": "The sub-task instruction (required)."},
            "persona": {"type": "string", "description": "Optional registered specialist persona name."},
            "tool_allowlist": {"type": "string", "description": "Optional comma-separated tool names (ad-hoc child)."},
            "active_dir": {"type": "string", "description": "Optional child active directory (as in delegate_task)."},
            "contract": child_contract_schema(),
        },
        "required": ["task"],
    },
}


@pytest.fixture(autouse=True)
def _flags_off(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "SCIGENT_FANOUT_MODE",
        "SCIGENT_FANOUT_SINGLE",
        "SCIGENT_PERSISTENT_SESSIONS",
        "SCIGENT_CAPACITY_MANAGER",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("mode", ["legacy", "fresh"])
def test_briefs_schema_is_wave1_bytes(mode: str) -> None:
    from scigent.tools import delegation as delegation_tools

    assert json.dumps(delegation_tools.delegate_parallel_briefs_schema(mode)) == json.dumps(WAVE1_BRIEFS_SCHEMA)


@pytest.mark.parametrize("mode", ["auto", "fork"])
def test_briefs_schema_adds_context_only_for_inherit_capable_modes(mode: str) -> None:
    from scigent.tools import delegation as delegation_tools

    schema = delegation_tools.delegate_parallel_briefs_schema(mode)
    props = schema["items"]["properties"]
    assert list(props) == ["task", "persona", "tool_allowlist", "active_dir", "contract", "context"]
    assert props["context"]["enum"] == ["fresh", "inherit"]
    assert schema["items"]["required"] == ["task"]


def test_advertised_schema_at_default_env_is_wave1() -> None:
    from scigent.tools import delegation as delegation_tools

    assert delegation_tools.delegate_parallel.input_schema["properties"]["briefs"] == WAVE1_BRIEFS_SCHEMA


def test_delegate_parallel_flags_off_never_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(monkeypatch)

    def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("a wave-2 seam ran with every flag off")

    for name in ("route_brief", "_submit_fanout", "_mint_fanout_child", "_fanout_child_parts"):
        monkeypatch.setattr(h.spawn, name, boom)
    fanout_mod = sys.modules.get("scigent.delegation.fanout")
    if fanout_mod is not None:
        monkeypatch.setattr(fanout_mod, "get_fanout_supervisor", boom)

    out = h.delegate_parallel([{"task": "a"}, "bad", {"task": "b", "persona": "bogus"}, {"task": "c", "context": "inherit"}])
    ids = [t["background_task_id"] for t in out["tasks"]]
    # The wave-1 golden envelope: exactly these keys, legacy statuses, no child ids, no warnings.
    assert out == {
        "ok": True,
        "background": True,
        "n_launched": 2,
        "tasks": [
            {"brief_index": 0, "background_task_id": ids[0], "status": "running"},
            {"brief_index": 3, "background_task_id": ids[1], "status": "running"},
        ],
        "n_refused": 2,
        "refusals": [
            {
                "brief_index": 1,
                "ok": False,
                "error": "malformed_brief",
                "hint": "each brief must be an object with a `task` string.",
            },
            {"brief_index": 2, "ok": False, "error": "unknown_persona", "persona": "bogus"},
        ],
    }
    assert len(h.legacy_launches) == 2 and h.db.rows == {}


def test_run_one_brief_envelope_is_a_straight_call_flags_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.config import ScigentConfig
    from scigent.delegation import spawn
    from scigent.runtime import capacity

    monkeypatch.setattr(capacity, "get_capacity_manager", lambda *a, **k: pytest.fail("capacity touched"))
    seen: list[Any] = []

    @spawn._scoped_legacy_child
    def inner(**kw: Any) -> dict[str, Any]:
        seen.append(kw)
        return {"ok": True}

    cfg = ScigentConfig()
    assert not cfg.persistent_sessions and not cfg.capacity_manager
    assert inner(config=cfg, x=1) == {"ok": True} and seen == [{"config": cfg, "x": 1}]


def test_is_fanout_row_is_false_for_wave1_rows() -> None:
    from scigent.delegation import spawn

    assert not spawn._is_fanout_row(None)
    assert not spawn._is_fanout_row({"delegate_runtime": None})
    assert not spawn._is_fanout_row({"delegate_runtime": json.dumps({"tool_grant": [], "brief": "x"})})
    assert spawn._is_fanout_row({"delegate_runtime": json.dumps({"backend": "cc_subagent"})})


def test_stop_descendants_fanout_half_is_noop_without_supervisor() -> None:
    from scigent.delegation import fanout, spawn

    assert fanout.current_fanout_supervisor() is None
    assert spawn._stop_fanout_descendants("host") == []

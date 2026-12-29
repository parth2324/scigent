"""The host-only ``set_active_dir`` tool: sets a root session's directory, refuses in a child, stays hidden."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from scigent.agents.capability_policy import HOST_ONLY_TOOL_NAMES
from scigent.kernel.session_context import active_session_scope
from scigent.platforms.internal_tools import is_internal_mechanism_tool
from scigent.tools.active_dir import set_active_dir
from scigent.tools.registry import get_tools_registry


class _Rows:
    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self.rows = rows

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        row = self.rows.get(session_id)
        return dict(row) if row is not None else None

    def set_session_active_dir(self, session_id: str, logical: str) -> None:
        self.rows[session_id]["active_dir"] = logical


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> _Rows:
    db = _Rows({"root": {"id": "root"}, "child": {"id": "child", "parent_session_id": "root"}})
    monkeypatch.setattr("scigent.state.db.get_state_db", lambda: db)
    return db


EVIDENCE = "look at the runs in that folder"


def test_sets_the_root_session_directory_with_a_notice(rows: _Rows, tmp_path: Path) -> None:
    with active_session_scope("root"):
        out = set_active_dir({"path": str(tmp_path), "evidence": EVIDENCE})
    logical = os.path.normpath(str(tmp_path))
    assert out == {"ok": True, "active_dir": logical, "notice": f"Active directory set to {logical}"}
    assert rows.rows["root"]["active_dir"] == logical


def test_refuses_in_a_child_and_for_a_missing_folder(rows: _Rows, tmp_path: Path) -> None:
    with active_session_scope("child"):
        assert set_active_dir({"path": str(tmp_path), "evidence": EVIDENCE})["error"] == "child_session"
    with active_session_scope("root"):
        out = set_active_dir({"path": str(tmp_path / "missing"), "evidence": EVIDENCE})
    assert out["ok"] is False and "notice" not in out
    assert "active_dir" not in rows.rows["root"] and "active_dir" not in rows.rows["child"]


def test_evidence_is_required(rows: _Rows, tmp_path: Path) -> None:
    assert "evidence" in set_active_dir.input_schema["required"]
    with active_session_scope("root"):
        missing = set_active_dir({"path": str(tmp_path)})
        blank = set_active_dir({"path": str(tmp_path), "evidence": "  "})
    assert missing["ok"] is False and blank["error"] == "no_evidence"
    assert "active_dir" not in rows.rows["root"]


def test_refuses_when_the_user_message_does_not_support_the_folder(
    rows: _Rows, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scigent.tools import active_dir

    seen: list[tuple[str, str, str]] = []

    def _no(evidence: str, path: str, *, session_id: str) -> bool:
        seen.append((evidence, path, session_id))
        return False

    assert active_dir.user_intent_supports(EVIDENCE, str(tmp_path), session_id="root") is True
    monkeypatch.setattr(active_dir, "user_intent_supports", _no)
    with active_session_scope("root"):
        out = set_active_dir({"path": str(tmp_path), "evidence": EVIDENCE})
    assert out["error"] == "intent_mismatch" and "notice" not in out
    assert seen == [(EVIDENCE, str(tmp_path), "root")]
    assert "active_dir" not in rows.rows["root"]


def test_is_a_hidden_host_only_tool_granted_to_the_host() -> None:
    import yaml

    import scigent.agents
    from scigent.delegation.spawn import _strip_non_advertisable

    host = Path(scigent.agents.__file__).parent / "_bundled" / "scigent_host.yaml"
    assert "set_active_dir" in HOST_ONLY_TOOL_NAMES and is_internal_mechanism_tool("set_active_dir")
    assert get_tools_registry().get("set_active_dir") is not None
    assert "set_active_dir" in yaml.safe_load(host.read_text(encoding="utf-8"))["tool_scope"]
    tools = [type("T", (), {"name": n})() for n in ("set_active_dir", "memory")]
    assert [t.name for t in _strip_non_advertisable(tools)] == ["memory"]

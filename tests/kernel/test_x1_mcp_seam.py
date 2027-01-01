"""X1: the MCP worker seam serves what used to be kernel-seam-only (images, session binding, advisories).

No model calls: tool callables are local functions.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.tools import mcp_server as ms
from scigent.tools.wrap import prepare_tool_args
from scigent.kernel import gates

_PNG = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}}


def _spec(fn: Any, **flags: Any) -> SimpleNamespace:
    return SimpleNamespace(
        name="probe",
        description="probe tool",
        input_schema={"type": "object", "properties": {}},
        func=fn,
        max_result_size_chars=None,
        volatile=True,
        **flags,
    )


def _run(tool: Any, args: dict[str, Any] | None = None) -> dict[str, Any]:
    return asyncio.run(tool.handler(args or {}))


@pytest.fixture(autouse=True)
def _identity_bounding(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.kernel import compression

    monkeypatch.setattr(compression, "bound_image_blocks_adaptive", lambda blocks: list(blocks))
    gates._reset_worker_advisories_for_tests()


# -- prepare_tool_args (one implementation for both seams) ---------------------------------------------


def test_prepare_only_folds_the_content_key(tmp_path: Any) -> None:
    src = tmp_path / "a.txt"
    src.write_text("x", encoding="utf-8")
    assert prepare_tool_args({"a": 1}, cache_content_key=False) == {"a": 1}
    out = prepare_tool_args({"path": str(src), "sections": ["*"]}, cache_content_key=True)
    assert set(out) == {"path", "sections", "content_key"}


# -- session binding ------------------------------------------------------------------------------------


def test_the_tool_runs_in_its_bound_session() -> None:
    from scigent.kernel.session_context import get_active_session_id

    seen: list[str] = []

    def probe(**kw: Any) -> dict[str, Any]:
        seen.append(get_active_session_id())
        return {"ok": True}

    out = _run(ms._make_sdk_tool(_spec(probe), authoritative_session_id="s1"), {"path": "p"})
    assert "is_error" not in out and seen == ["s1"]


# -- image results ----------------------------------------------------------------------------------------


def test_image_result_is_served_as_mcp_image_content() -> None:
    events: list[dict[str, Any]] = []
    caption = {"type": "text", "text": "page 1"}
    tool = ms._make_sdk_tool(
        _spec(lambda **kw: {"ok": True, "images": [caption, _PNG]}, image_result=True), tool_events=events
    )
    out = _run(tool)
    assert out == {
        "content": [
            {"type": "text", "text": "page 1"},
            {"type": "image", "data": "iVBORw0KGgo=", "mimeType": "image/png"},
        ]
    }
    assert len(events) == 1 and "iVBORw0KGgo=" not in events[0]["result"]


def test_image_tool_failure_envelope_takes_the_text_tail_once() -> None:
    calls: list[int] = []

    def fail(**kw: Any) -> dict[str, Any]:
        calls.append(1)
        return {"ok": False, "error": "no such page"}

    out = _run(ms._make_sdk_tool(_spec(fail, image_result=True)))
    assert out["is_error"] is True and "no such page" in out["content"][0]["text"]
    assert calls == [1]  # never re-executed for the text tail


# -- reviewer advisory carrier --------------------------------------------------------------------------


def test_parked_advisory_rides_the_result_of_its_call(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.tools import dispatch_binding

    monkeypatch.setattr(dispatch_binding, "current_tool_use_id", lambda: "toolu_1")
    gates.park_worker_advisory("toolu_1", "check the units")
    gates.park_worker_advisory("toolu_other", "not mine")
    out = _run(ms._make_sdk_tool(_spec(lambda **kw: {"ok": True, "v": 1})))
    text = out["content"][-1]["text"]
    assert text.endswith("check the units") and "reviewer advisory" in text
    assert gates.take_worker_advisory("toolu_1") is None  # consumed once
    assert gates.take_worker_advisory("toolu_other") == "not mine"


def test_advisory_is_not_attached_to_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.tools import dispatch_binding

    monkeypatch.setattr(dispatch_binding, "current_tool_use_id", lambda: "toolu_2")
    gates.park_worker_advisory("toolu_2", "advice")
    out = _run(ms._make_sdk_tool(_spec(lambda **kw: {"ok": False, "error": "boom"})))
    assert out["is_error"] is True and "advice" not in out["content"][0]["text"]


def test_advisory_parking_is_bounded() -> None:
    for i in range(gates._WORKER_ADVISORY_CAP + 5):
        gates.park_worker_advisory(f"t{i}", "a")
    assert gates.take_worker_advisory("t0") is None
    assert gates.take_worker_advisory(f"t{gates._WORKER_ADVISORY_CAP + 4}") == "a"


def test_reviewer_advisory_text_has_one_home() -> None:
    from pathlib import Path

    root = Path(ms.__file__).resolve().parents[1]
    marker = "policy allowed this call despite a non-blocking concern"
    homes = [p.name for p in root.rglob("*.py") if marker in p.read_text(encoding="utf-8")]
    assert homes == ["gates.py"]

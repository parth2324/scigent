"""Core-side elicitation surfaces: the Qt bus (frames -> ``permissionRequested`` / ``permissionResolved``),
``GatewaySnapshot.pending_elicitations``, the host-only tool, and the workspace authority's broker asks."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest

from scigent.permissions.broker import BrokerPorts, PermissionBroker, install_broker
from scigent.permissions.state import PermissionState
from scigent.platforms.qt import contracts as c
from scigent.platforms.qt.core import wire
from scigent.workspace import access, authority

PARENTS = {"child": "root"}


def _ancestors(sid: str):
    yield sid
    while sid in PARENTS:
        sid = PARENTS[sid]
        yield sid


class PostLog:
    def __init__(self) -> None:
        self.posts: list[tuple[str, tuple[Any, ...]]] = []

    def post(self, name: str, *args: Any) -> None:
        self.posts.append((name, args))

    def post_delta(self, *args: Any) -> None:
        self.posts.append(("transcriptDelta", args))


@pytest.fixture
def rig():
    frames: list[tuple[str, str, dict[str, Any]]] = []
    b = PermissionBroker(
        PermissionState.memory(),
        BrokerPorts(ancestors=_ancestors, mode_of=lambda _s: 0, publish=lambda s, e, d: frames.append((s, e, d))),
    )
    install_broker(b)
    yield b, frames
    install_broker(None)


async def _wait(pred) -> None:
    for _ in range(400):
        if pred():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not reached")


async def test_frames_translate_to_qt_contracts(rig) -> None:
    b, frames = rig
    task = asyncio.create_task(b.resolve("child", "Write", {"file_path": "a.py", "content": "x" * 5000}))
    await _wait(lambda: frames)
    log = PostLog()
    tr = wire.WireTranslator(log)
    for sid, evt, data in frames:
        tr.publish(sid, evt, data)
    prompts = [a[0] for n, a in log.posts if n == "permissionRequested"]
    assert {p.conversation_id for p in prompts} == {"root", "child"}
    p = prompts[0]
    assert isinstance(p, c.PermissionPrompt) and p.asks_user
    assert p.session_id == "child" and p.chain == ("root", "child") and p.tool_name == "Write"
    assert p.scopes == ("once", "node", "subtree") and p.deadline_at - p.raised_at == pytest.approx(3600.0)
    assert len(p.tool_input["content"]) < 5000  # size-bounded copy on the bus
    b.answer_user(p.request_id, allow=False)
    await task
    log.posts.clear()
    for sid, evt, data in frames:
        if evt == wire.EVT_PERMISSION_RESOLVED:
            tr.publish(sid, evt, data)
    (res, *_rest) = [a[0] for n, a in log.posts if n == "permissionResolved"]
    assert isinstance(res, c.PermissionResolution) and res.status == "denied" and res.answered_by == "user"


def test_hub_declares_the_signals() -> None:
    pytest.importorskip("PySide6")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from scigent.platforms.qt.events import POSTABLE_SIGNALS, SIGNAL_SPECS, EventHub

    for name in ("permissionRequested", "permissionResolved"):
        assert name in SIGNAL_SPECS and name in POSTABLE_SIGNALS and hasattr(EventHub, name)


async def test_snapshot_pending_elicitations_and_the_host_tool(rig) -> None:
    from scigent.gateway.runner import _pending_elicitations
    from scigent.kernel.session_context import active_session_id
    from scigent.tools.permissions import answer_child_permission

    b, frames = rig
    task = asyncio.create_task(b.resolve("child", "Write", {}))
    await _wait(lambda: frames)
    pending = _pending_elicitations("root")
    assert [p["session_id"] for p in pending] == ["child"]
    rid = pending[0]["request_id"]
    # the request went to the user, so the host's tool cannot answer it
    token = active_session_id.set("root")
    try:
        assert answer_child_permission(rid, "allow")["error"] == "not_yours"
    finally:
        active_session_id.reset(token)
    assert answer_child_permission(rid, "allow")["error"] == "no_session"
    b.answer_user(rid, allow=True)
    assert (await task).allow
    assert _pending_elicitations("root") == []


async def test_access_outside_asks_the_user_and_records_a_contract(rig, tmp_path: Path, monkeypatch) -> None:
    b, frames = rig
    root_ws, ext = tmp_path / "ws", tmp_path / "ext"
    (root_ws / "sub").mkdir(parents=True)
    ext.mkdir()
    _bind(monkeypatch, {"root": str(root_ws), "child": str(root_ws / "sub")})
    ask = authority.ask_broker("root", "access_outside", tool_name="code_open", path=str(ext / "f.py"), write=True)
    task = asyncio.create_task(ask)
    await _wait(lambda: frames)
    assert frames[0][2]["user_only"] and frames[0][2]["scopes"] == ["once"]
    b.answer_user(frames[0][2]["request_id"], allow=True)
    assert (await task)[0]
    # the contract covers the folder; the child inherits it (narrowing only), beside its own active dir
    reach = [c_.logical for c_ in access.session_reach("child")]
    assert reach == [os.path.normpath(str(root_ws / "sub")), os.path.normpath(str(ext))]
    covered = authority.ask_broker("child", "access_outside", tool_name="contract_edit", path=str(ext / "g.py"), write=True)
    assert (await covered)[0]  # covered: no new prompt
    assert len({d["request_id"] for _s, _e, d in frames}) == 1
    # outside the parent's reach: denied outright, never asked
    other = await authority.ask_broker("child", "access_outside", tool_name="code_open", path=str(tmp_path / "zzz"))
    assert other[0] is False and "outside" in other[1]


async def test_other_categories_use_the_chain(rig) -> None:
    b, frames = rig
    task = asyncio.create_task(authority.ask_broker("child", "shell", tool_name="contract_bash", detail={"command": "make"}))
    await _wait(lambda: frames)
    b.answer_user(frames[0][2]["request_id"], allow=False)
    assert (await task)[0] is False


def _bind(monkeypatch: pytest.MonkeyPatch, active: dict[str, str]) -> None:
    monkeypatch.setattr(access, "_ports", access._Ports(active_dir_of=active.get))  # noqa: SLF001


async def test_a_write_outside_the_root_is_judged_as_a_write(rig, tmp_path: Path, monkeypatch) -> None:
    """Review finding 1: a root's write under a folder it may only READ must ask the user, and the grant
    the answer records must carry the write bit."""
    b, frames = rig
    ws, ext = tmp_path / "ws", tmp_path / "ext"
    ws.mkdir()
    ext.mkdir()
    _bind(monkeypatch, {"root": str(ws)})
    access.resolver().grant("session", "root", str(ext), write=False, granted_by="user")
    view = authority.view("root")
    assert view is not None
    task = asyncio.create_task(authority.authorize("write", str(ext / "x.py"), view, tool_name="contract_write_file", mode=1))
    await _wait(lambda: frames)  # a read-only contract did NOT answer the write
    assert not task.done()
    b.answer_user(frames[0][2]["request_id"], allow=True)
    assert (await task).allow
    (contract,) = access.resolver().effective_contracts("root")
    assert contract.logical == os.path.normpath(str(ext)) and contract.write

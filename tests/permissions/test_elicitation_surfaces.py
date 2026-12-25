"""Core-side elicitation surfaces: the Qt bus (frames -> ``permissionRequested`` / ``permissionResolved``),
``GatewaySnapshot.pending_elicitations``, the host-only tool, and the code-dev adapter binding."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest

from scigent.code_dev import x4_adapters
from scigent.code_dev.interfaces import BROKER_DENIED, OUTSIDE_PARENT_SCOPE
from scigent.code_dev.x4_adapters import BrokerRequest
from scigent.permissions import code_dev as cd_binding
from scigent.permissions.broker import BrokerPorts, PermissionBroker, install_broker
from scigent.permissions.state import PermissionState
from scigent.platforms.qt import contracts as c
from scigent.platforms.qt.core import wire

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
    x4_adapters.reset()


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
    from scigent.permissions.tools import answer_child_permission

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


async def test_code_dev_access_outside_goes_to_the_user_and_records_a_contract(rig, tmp_path: Path) -> None:
    b, frames = rig
    root_ws, ext = tmp_path / "ws", tmp_path / "ext"
    (root_ws / "sub").mkdir(parents=True)
    ext.mkdir()
    active = {"root": str(root_ws), "child": str(root_ws / "sub")}
    cd_binding.install(active_dir_of=active.get)
    assert not x4_adapters.is_stubbed()["broker"]
    req = BrokerRequest("root", "access_outside", "code_open", path=str(ext / "f.py"), detail={"write": True})
    task = asyncio.create_task(x4_adapters.broker_ask(req))
    await _wait(lambda: frames)
    assert frames[0][2]["user_only"] and frames[0][2]["scopes"] == ["once"]
    b.answer_user(frames[0][2]["request_id"], allow=True)
    assert (await task).allowed
    # the contract covers the folder; the child inherits it (narrowing only)
    assert [c_.logical for c_ in x4_adapters.get_access_contracts("child")] == [os.path.normpath(str(ext))]
    write = BrokerRequest("child", "write_outside", "code_edit", path=str(ext / "g.py"))
    assert (await x4_adapters.broker_ask(write)).allowed  # covered: no new prompt
    assert len({d["request_id"] for _s, _e, d in frames}) == 1
    # outside the parent's reach: denied outright, never asked
    other = BrokerRequest("child", "access_outside", "code_open", path=str(tmp_path / "zzz"))
    ans = await x4_adapters.broker_ask(other)
    assert not ans.allowed and ans.code == OUTSIDE_PARENT_SCOPE


async def test_code_dev_other_categories_use_the_chain(rig) -> None:
    b, frames = rig
    cd_binding.install()
    task = asyncio.create_task(
        x4_adapters.broker_ask(BrokerRequest("child", "shell", "bash", detail={"command": "make"}))
    )
    await _wait(lambda: frames)
    b.answer_user(frames[0][2]["request_id"], allow=False)
    ans = await task
    assert not ans.allowed and ans.code == BROKER_DENIED
    assert (await x4_adapters.broker_ask(BrokerRequest("child", "code_read", "code_open"))).allowed
    assert x4_adapters.get_mode("child") == 0


def _bind(monkeypatch: pytest.MonkeyPatch, active: dict[str, str], roots: dict[str, str]) -> None:
    monkeypatch.setattr(cd_binding, "_active_dir_of", active.get)
    monkeypatch.setattr(cd_binding, "_write_root_of", roots.get)
    cd_binding.install()


async def test_code_dev_write_outside_root_is_judged_as_a_write(rig, tmp_path: Path, monkeypatch) -> None:
    """Review finding 1: a root's write under a folder it may only READ must ask the user, and the grant
    the answer records must carry the write bit."""
    from scigent.code_dev.authority import AccessView, Scope, authorize

    b, frames = rig
    ws, ext = tmp_path / "ws", tmp_path / "ext"
    ws.mkdir()
    ext.mkdir()
    _bind(monkeypatch, {"root": str(ws)}, {"root": str(ws)})
    cd_binding.resolver().grant("root", str(ext), write=False, granted_by="user")
    view = AccessView("root", str(ws), Scope(root=str(ws), contracts=cd_binding.effective_contracts("root")))
    task = asyncio.create_task(authorize("write", str(ext / "x.py"), view, tool_name="code_write_file", mode=1))
    await _wait(lambda: frames)  # a read-only contract did NOT answer the write
    assert not task.done()
    b.answer_user(frames[0][2]["request_id"], allow=True)
    assert (await task).allow
    (contract,) = cd_binding.effective_contracts("root")
    assert contract.logical == os.path.normpath(str(ext)) and contract.write


async def test_code_dev_cd_does_not_widen_write_authority(rig, tmp_path: Path, monkeypatch) -> None:
    """Review finding 2: after ``cd`` into a read-only folder, a write there still asks the user."""
    b, frames = rig
    ws, ext = tmp_path / "ws", tmp_path / "ext"
    ws.mkdir()
    ext.mkdir()
    active = {"root": str(ws)}
    _bind(monkeypatch, active, {"root": str(ws)})
    cd_binding.resolver().grant("root", str(ext), write=False, granted_by="user")
    active["root"] = str(ext)  # cd
    read = BrokerRequest("root", "access_outside", "code_open", path=str(ext / "y.py"), detail={"op": "read"})
    assert (await x4_adapters.broker_ask(read)).allowed and not frames
    write = BrokerRequest("root", "access_outside", "code_write_file", path=str(ext / "y.py"), detail={"op": "write"})
    task = asyncio.create_task(x4_adapters.broker_ask(write))
    await _wait(lambda: frames)
    b.answer_user(frames[0][2]["request_id"], allow=False)
    assert not (await task).allowed
    # inside the unmoved write root a write is still pre-approved
    own = BrokerRequest("root", "access_outside", "code_write_file", path=str(ws / "a.py"), detail={"write": True})
    assert (await x4_adapters.broker_ask(own)).allowed

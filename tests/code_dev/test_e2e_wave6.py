"""Wave 6 E2E: one code-dev session driven end to end on the REAL runtime, no model.

The process runtime (``runtime.get_runtime``) is the real composition (``code_dev.assembly``): the
buffer registry, the devd daemon registry (writer pools run the flushes, bash pools run a real
shell), the barrier and one graph per owning root. Session rows live in the sqlite ``StateDB``
harness; the gateway's startup wiring (``integration.install``) binds the session directory, the
throttling permission broker and the autonomy mode, and installs the tool backends. Tools are
resolved from their manifests and called through the worker seam (``mcp_server.execute_and_stub``),
as the in-process ``scigent_tools`` server calls them. A fake user answers the broker.

Covered: a root with an active dir; ``code_open`` / ``code_find`` / ``code_edit`` / ``code_refactor``
(dry run, then apply by ``plan_id``); ``bash`` behind the flush barrier; a child spawned into a
narrowed dir; mode 0 refusing a child; a write outside the active dir refused until the user grants
a contract; park draining pending flushes before it interrupts.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from state.ledger_support import add_session, make_sqlite_state_db

from scigent.code_dev import assembly, session_dir, x4_adapters
from scigent.code_dev import integration as cdi
from scigent.code_dev.buffer.registry import Registry
from scigent.code_dev.interfaces import dir_key
from scigent.code_dev.runtime import get_runtime, set_runtime
from scigent.code_dev.workspace.active_dir import make_active_dir

ROOT = "root-session"

CORE = """import os


def old_name():
    return 1


def f():
    return old_name() + 1


class Engine:
    def run(self):
        return old_name()
"""


# --------------------------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------------------------


@dataclass
class World:
    repo: Path
    outside: Path
    db: Any
    modes: dict[str, int | None]
    config: Any
    broker: Any
    answers: list[dict[str, Any]] = field(default_factory=list)
    auto_answer: bool | None = None  # None: no UI attached (asks are denied at once)

    @property
    def reg(self) -> Registry:
        reg = get_runtime().buffer_registry
        assert isinstance(reg, Registry)
        return reg

    def text(self, rel: str) -> str:
        return (self.repo / rel).read_text(encoding="utf-8")


def call(sid: str, tool: str, /, **args: Any) -> Any:
    """One tool call through the worker seam, as the scigent_tools MCP server makes it."""
    from scigent.bio_tools import mcp_server as ms
    from scigent.tools.registry import get_tools_registry

    spec = get_tools_registry().resolve(tool)
    assert spec is not None, tool
    raw, _served, _key, _f, _t, _ok = ms.execute_and_stub(
        spec.func, args, tool, None, True, session_id=sid, fs_effect=spec.fs_effect
    )
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _ancestors(db: Any) -> Callable[[str], list[str]]:
    def chain(sid: str) -> list[str]:
        out = [sid]
        row = db.get_session(sid)
        while row is not None and row.get("parent_session_id") and len(out) < 16:
            out.append(row["parent_session_id"])
            row = db.get_session(out[-1])
        return out

    return chain


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    from scigent.permissions import code_dev as perm
    from scigent.permissions.broker import EVT_PERMISSION_REQUESTED, BrokerPorts, PermissionBroker, install_broker
    from scigent.permissions.state import PermissionState
    from scigent.runtime import autonomy

    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "core.py").write_text(CORE, encoding="utf-8", newline="\n")
    (repo / "pkg" / "util.py").write_text(
        "from pkg.core import old_name\n\n\ndef helper():\n    return old_name()\n", encoding="utf-8", newline="\n"
    )
    (repo / "README.md").write_text("# Demo\n\nold_name lives in pkg/core.py\n", encoding="utf-8", newline="\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.py").write_text("X = 1\n", encoding="utf-8", newline="\n")

    db = make_sqlite_state_db()
    db._gateway_owner_mutex = threading.Lock()  # type: ignore[attr-defined]  # create_session's mint lock
    db._gateway_owner_generation = None  # type: ignore[attr-defined]
    add_session(db, ROOT)
    with db._engine.begin() as conn:  # type: ignore[attr-defined]
        conn.execute(
            sa.text("UPDATE sessions SET status = 'active', active_agent_id = 'code_dev' WHERE id = :id"), {"id": ROOT}
        )

    modes: dict[str, int | None] = {ROOT: 2}
    monkeypatch.setattr(autonomy, "effective_mode", lambda sid, **_k: modes.get(sid, modes[ROOT]))
    monkeypatch.setattr(perm, "_active_dir_of", perm._active_dir_of)  # noqa: SLF001 - restored after

    w: World
    ports = BrokerPorts(ancestors=_ancestors(db), mode_of=lambda sid: modes.get(sid, modes[ROOT]))
    broker = PermissionBroker(PermissionState.memory(), ports)

    def publish(sid: str, event_type: str, data: dict[str, Any]) -> None:
        if event_type != EVT_PERMISSION_REQUESTED or sid != data.get("session_id"):
            return
        w.answers.append(data)
        allow = bool(w.auto_answer)
        threading.Thread(target=lambda: broker.answer_user(data["request_id"], allow=allow), daemon=True).start()

    install_broker(broker)
    config = SimpleNamespace(scigent_home=str(tmp_path / "home"), max_delegation_depth=3)
    prev = set_runtime(None)
    get_runtime(config)  # the real composition, built once with this config
    cdi.install(db, config=config)
    w = World(repo, outside, db, modes, config, broker)
    w.publish = publish  # type: ignore[attr-defined]

    cdi.persist_root_dir(db, ROOT, cdi.validate_root_dir(str(repo)))
    assert cdi.attach(ROOT, make_active_dir(str(repo)), config=config) == dir_key(str(repo))
    try:
        yield w
    finally:
        cdi.shutdown(flush_timeout_s=5.0)
        assembly.reset_tool_backends()
        x4_adapters.reset()
        session_dir.reset()
        install_broker(None)
        set_runtime(prev)
        db._engine.dispose()  # type: ignore[attr-defined]


def _ui(w: World, *, allow: bool | None) -> None:
    """Attach (``allow`` True/False: the user answers) or detach (``None``) the fake UI."""
    w.auto_answer = allow
    w.broker.ports.publish = None if allow is None else w.publish  # type: ignore[attr-defined]


def _slow_flushes(monkeypatch: pytest.MonkeyPatch, reg: Registry, delay_s: float) -> list[float]:
    """Every flush sleeps ``delay_s`` first (a slow disk); returns the flush completion times."""
    done: list[float] = []
    real = reg.flush_side.flush_file

    def slow(path: str) -> Any:
        time.sleep(delay_s)
        try:
            return real(path)
        finally:
            done.append(time.monotonic())

    monkeypatch.setattr(reg.flush_side, "flush_file", slow)
    return done


def _commit_in_background(fn: Callable[[], Any], reg: Registry) -> tuple[threading.Thread, dict[str, Any]]:
    """Run a write tool on a thread; return once its commit is in the ledger (flush still pending)."""
    out: dict[str, Any] = {}
    before = reg.ledger.last_seq()
    t = threading.Thread(target=lambda: out.setdefault("result", fn()), daemon=True)
    t.start()
    deadline = time.monotonic() + 20
    while reg.ledger.last_seq() == before:
        assert time.monotonic() < deadline, "the write never committed"
        time.sleep(0.005)
    return t, out


def _shell_available() -> bool:
    from scigent.code_dev.devd import shell_discovery

    try:
        return bool(shell_discovery.discover_shell())
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------------------------
# The session
# --------------------------------------------------------------------------------------------


def test_real_runtime_is_composed_and_wired(world: World) -> None:
    from scigent.code_dev import file_tools
    from scigent.code_dev.devd import bash_tool
    from scigent.code_dev.devd import ledger as devd_ledger
    from scigent.code_dev.devd.registry import DaemonRegistry
    from scigent.code_dev.graph import tools_edit, tools_read
    from scigent.code_dev.workspace import cd_tool

    rt = get_runtime()
    assert isinstance(rt.daemon_registry, DaemonRegistry)
    assert devd_ledger.get_barrier() is not None and devd_ledger.get_barrier().ledger is world.reg.ledger
    for mod in (file_tools, tools_edit, tools_read, bash_tool, cd_tool):
        assert not mod.is_stubbed(), mod.__name__
    assert x4_adapters.is_stubbed() == {"broker": False, "mode": False, "contracts": False}
    assert world.db.get_session(ROOT)["write_root"] == os.path.normpath(str(world.repo))
    groups = rt.daemon_registry.gauges()["groups"]  # attach is a refcount: one group, no worker
    assert list(groups) == [dir_key(str(world.repo))], groups
    assert "'workers': 0" in repr(groups) or "workers" not in repr(groups), groups


def test_read_edit_and_refactor_through_the_buffer(world: World) -> None:
    opened = call(ROOT, "code_open", id="pkg/core.py::f")
    assert isinstance(opened, str) and "return old_name() + 1" in opened

    found = call(ROOT, "code_find", name="old_name")
    assert isinstance(found, str) and "pkg/core.py::old_name" in found

    edited = call(ROOT, "code_edit", id="pkg/core.py::f", old="old_name() + 1", new="old_name() + 2")
    assert edited["ok"] is True and edited["flushed"] is True, edited
    assert "return old_name() + 2" in world.text("pkg/core.py")  # acked after flush (Q7)

    preview = call(ROOT, "code_refactor", pattern=r"\bold_name\b", replacement="new_name")
    assert preview["ok"] is True and preview.get("plan_id"), preview
    assert "old_name" in world.text("pkg/core.py")  # a dry run writes nothing
    applied = call(
        ROOT,
        "code_refactor",
        pattern=r"\bold_name\b",
        replacement="new_name",
        dry_run=False,
        plan_id=preview["plan_id"],
    )
    assert applied["ok"] is True, applied
    for rel in ("pkg/core.py", "pkg/util.py", "README.md"):
        assert "old_name" not in world.text(rel) and "new_name" in world.text(rel), rel

    # The graph follows the buffer: the renamed def is found under its new name.
    assert "pkg/core.py::new_name" in call(ROOT, "code_find", name="new_name")
    status = get_runtime().status(ROOT)
    assert status is not None and status.pending_regions == 0 and status.failed_regions == 0


def test_stale_plan_id_is_refused(world: World) -> None:
    preview = call(ROOT, "code_refactor", pattern="old_name", replacement="other")
    assert call(ROOT, "code_edit", id="pkg/util.py::helper", old="old_name()", new="old_name() * 2")["ok"] is True
    stale = call(
        ROOT, "code_refactor", pattern="old_name", replacement="other", dry_run=False, plan_id=preview["plan_id"]
    )
    assert stale["ok"] is False and stale["error"] == "STALE", stale
    assert "other" not in world.text("pkg/core.py")


@pytest.mark.skipif(not _shell_available(), reason="no bash shell on this machine")
def test_bash_waits_for_pending_flushes(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    flushed = _slow_flushes(monkeypatch, world.reg, 0.6)
    t, out = _commit_in_background(
        lambda: call(ROOT, "code_edit", id="pkg/core.py::f", old="old_name() + 1", new="old_name() + 41"), world.reg
    )
    started = time.monotonic()
    shown = call(ROOT, "bash", command="cat pkg/core.py", timeout_ms=60_000, description="show core")
    t.join(30)
    assert isinstance(shown, str) and "old_name() + 41" in shown, shown  # read-your-writes through bash
    assert flushed and flushed[0] <= time.monotonic() and flushed[0] - started < 30
    assert out["result"]["ok"] is True


def test_child_in_a_narrowed_dir_and_mode_zero(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.delegation import spawn

    monkeypatch.setattr(spawn, "_delegation_depth", lambda ctx: 0)
    parent_ctx = {"parent_session_id": ROOT}

    child_dir, _parent_dir, refusal = spawn._child_active_dir(parent_ctx, "pkg")  # noqa: SLF001
    assert refusal is None and child_dir.key == dir_key(str(world.repo / "pkg"))
    _, _, refused = spawn._child_active_dir(parent_ctx, "../outside")  # noqa: SLF001
    assert refused is not None and refused["error"] == "OUTSIDE_PARENT_SCOPE"

    assert spawn._spawn_gate(parent_ctx, world.config)[1] is None  # noqa: SLF001 - mode 2 may delegate
    kid = world.db.create_session(
        parent_session_id=ROOT, spawn_kind="delegate", active_agent_id="code_dev",
        active_dir=child_dir.logical, write_root=child_dir.logical,
    )  # fmt: skip
    row = world.db.get_session(kid)
    assert row["active_dir"] == child_dir.logical and row["write_root"] == child_dir.logical

    # The child addresses relative to its own dir and shares the parent's daemon group.
    assert "def f():" in call(kid, "code_open", id="core.py::f")
    assert call(kid, "code_edit", id="core.py::f", old="+ 1", new="+ 7")["ok"] is True
    assert "old_name() + 7" in world.text("pkg/core.py")
    assert get_runtime().owning_root(get_runtime().attached(kid)) == dir_key(str(world.repo))

    # Above its dir but inside the parent's: an ask (write_outside); nobody answers, so refused.
    up = call(kid, "code_write_file", path="../README.md", text="# clobbered\n")
    assert up["ok"] is False and up["error"] == "OUTSIDE_PARENT_SCOPE", up
    assert world.text("README.md").startswith("# Demo")
    # Beyond the parent's reach: denied outright, no ask (children only narrow, Q2).
    _ui(world, allow=True)
    beyond = call(kid, "code_write_file", path=str(world.outside / "x.py"), text="X = 3\n")
    assert beyond["ok"] is False and beyond["error"] == "OUTSIDE_PARENT_SCOPE" and not world.answers, beyond
    _ui(world, allow=None)

    # Mode 0 (step-by-step): no children at all, from the same parent.
    world.modes[ROOT] = 0
    _depth, refusal = spawn._spawn_gate(parent_ctx, world.config)  # noqa: SLF001
    assert refusal is not None and refusal["ok"] is False, refusal


def test_write_outside_needs_a_user_contract(world: World) -> None:
    from scigent.permissions import code_dev as perm

    target = world.outside / "x.py"
    _ui(world, allow=None)  # no UI: an ask cannot reach the user
    refused = call(ROOT, "code_write_file", path=str(target), text="X = 2\n")
    assert refused["ok"] is False and refused["error"] in {"BROKER_DENIED", "ACCESS_CONTRACT_REQUIRED"}, refused
    _ui(world, allow=False)  # the user says no
    denied = call(ROOT, "code_write_file", path=str(target), text="X = 2\n")
    assert denied["ok"] is False and world.answers and world.answers[-1]["user_only"] is True
    assert target.read_text(encoding="utf-8") == "X = 1\n"

    perm.resolver().grant(ROOT, str(world.outside), write=True, granted_by="user")  # the Settings grant
    _ui(world, allow=None)
    asked = len(world.answers)
    ok = call(ROOT, "code_write_file", path=str(target), text="X = 2\n")
    assert ok["ok"] is True, ok
    assert target.read_text(encoding="utf-8") == "X = 2\n" and len(world.answers) == asked  # no new ask


def test_park_drains_pending_flushes_before_interrupting(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.runtime import park

    _slow_flushes(monkeypatch, world.reg, 0.5)
    seen_at_interrupt: list[str] = []

    class Ports:
        busy = True  # a turn is running until interrupted

        def is_busy(self, sid: str) -> bool:
            return self.busy

        def interrupt(self, sid: str, status: str) -> bool:
            seen_at_interrupt.append(world.text("pkg/core.py"))
            self.busy = False
            return True

    t, out = _commit_in_background(
        lambda: call(ROOT, "code_edit", id="pkg/core.py::f", old="+ 1", new="+ 99"), world.reg
    )
    assert "+ 99" not in world.text("pkg/core.py")  # committed in the buffer, not yet on disk
    result = park.park_session(world.db, ROOT, reason="quota", ports=Ports(), unwind_s=0.1, poll_s=0.01)
    t.join(30)
    assert result.outcome == "parked", result
    assert seen_at_interrupt and "+ 99" in seen_at_interrupt[0]  # devd drained first
    assert world.db.get_session(ROOT)["status"] == park.PAUSED_QUOTA
    assert out["result"]["ok"] is True


def test_new_root_dir_binding_on_the_real_store(world: World) -> None:
    """A root's row is minted without a directory; ``persist_root_dir`` binds it once (a move
    setter refuses such a row). Re-binding the same dir is a no-op; another dir and a child row
    are refused."""
    from scigent.state.db import SessionDirectoryError

    cdi.persist_root_dir(world.db, ROOT, cdi.validate_root_dir(str(world.repo)))  # idempotent
    with pytest.raises(SessionDirectoryError):
        world.db.bind_root_session_dir(ROOT, str(world.outside))
    kid = world.db.create_session(parent_session_id=ROOT, spawn_kind="delegate")
    with pytest.raises(SessionDirectoryError):
        world.db.bind_root_session_dir(kid, str(world.repo / "pkg"))
    assert world.db.get_session(kid)["active_dir"] == os.path.normpath(str(world.repo))  # inherited

"""I6: code-dev wiring into the gateway, the session host, park and the child rows.

Acceptance (plan section 6, I6): a code session without a directory is refused, with one it works;
runtime controls are visible on a code root; ``set_active_dir`` is refused mid-turn; integration
scenarios 1 (host and two children in ``./a`` / ``./b`` share one group, nothing spawned) and 5
(``close_all`` flushes then kills; boot reconcile reaps a leftover ``dev_bash`` row). Plus the
startup install (broker binding, ``active_dir_of``, autonomy mode) and park's drain-first order.
Fakes only: no model calls, no real devd workers.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.code_dev import integration as cdi
from scigent.code_dev import session_dir, x4_adapters
from scigent.code_dev.interfaces import (
    ACTIVE_DIR_MISSING,
    INVALID_PATH,
    ActiveDir,
    BarrierOutcome,
    Owner,
    ShutdownReport,
    dir_key,
)
from scigent.code_dev.runtime import Runtime, set_runtime
from scigent.permissions import access


def ad(path: os.PathLike[str] | str) -> ActiveDir:
    logical = os.path.normpath(os.path.abspath(os.fspath(path)))
    return ActiveDir(logical=logical, real=os.path.realpath(logical), key=dir_key(logical))


# --------------------------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------------------------


class FakeDaemons:
    """Nearest-attached-ancestor routing with absorb; no workers, never submits."""

    def __init__(self, log: list[str]) -> None:
        self.log = log
        self.holders: dict[str, list[tuple[str, str]]] = {}

    def _covering(self, key: str) -> str | None:
        best = None
        for root in self.holders:
            if key == root or key.startswith(root.rstrip(os.sep) + os.sep):
                if best is None or len(root) > len(best):
                    best = root
        return best

    def attach(self, active_dir: ActiveDir, holder: Owner) -> str:
        self.log.append(f"attach:{holder.session_id}")
        root = self._covering(active_dir.key)
        if root is None:
            root = active_dir.key
            below = [r for r in self.holders if r.startswith(root.rstrip(os.sep) + os.sep)]
            self.holders[root] = [h for r in below for h in self.holders.pop(r)]
        self.holders[root].append((holder.session_id, active_dir.key))
        return root

    def detach(self, active_dir: ActiveDir, holder: Owner) -> None:
        self.log.append(f"detach:{holder.session_id}")
        for hs in self.holders.values():
            if (holder.session_id, active_dir.key) in hs:
                hs.remove((holder.session_id, active_dir.key))

    def group_for(self, active_dir: ActiveDir) -> Any:
        root = self._covering(active_dir.key)
        return None if root is None else SimpleNamespace(root=root)

    async def submit(self, *a: Any, **k: Any) -> Any:  # pragma: no cover - must never be called
        raise AssertionError("attach must never spawn or submit work")

    def close(self, *, timeout_s: float | None = None) -> None:
        self.log.append("daemons.close")


class FakeLedger:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    def drain(self, timeout_s: float) -> ShutdownReport:
        self.log.append(f"ledger.drain:{timeout_s}")
        return ShutdownReport(flushed=2, failed=0, abandoned=0)


class FakeFence:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def fence(self, tool_name: str, *, timeout_s: float, session_id: str = "") -> BarrierOutcome:
        self.log.append(f"fence:{session_id}")
        return BarrierOutcome(waited_ms=1, flushed=1)


class FakeBuffer:
    def subscribe(self, cb: Any) -> Any:
        return lambda: None

    def release_owner(self, owner: Owner) -> None:
        pass


class FakeStateDB:
    """Session rows in a dict, plus the I3 setters (``with_setters=False`` = pre-I3 schema)."""

    def __init__(self, rows: dict[str, dict[str, Any]] | None = None, *, with_setters: bool = True) -> None:
        self.rows = rows or {}
        self.writes: list[tuple[str, str, str]] = []
        if with_setters:
            self.set_session_active_dir = self._set_active_dir

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        row = self.rows.get(session_id)
        return dict(row) if row is not None else None

    def _set_active_dir(self, session_id: str, logical: str) -> None:
        self.writes.append(("active_dir", session_id, logical))
        self.rows.setdefault(session_id, {"id": session_id})["active_dir"] = logical


@pytest.fixture
def log() -> list[str]:
    return []


@pytest.fixture
def runtime(log: list[str]) -> Iterator[Runtime]:
    rt = Runtime(daemons=FakeDaemons(log), ledger=FakeLedger(log), fence=FakeFence(log), buffer=FakeBuffer())
    prev = set_runtime(rt)
    yield rt
    set_runtime(prev)
    cdi._attached.clear()  # noqa: SLF001 - test isolation


@pytest.fixture(autouse=True)
def _isolate() -> Iterator[None]:
    yield
    x4_adapters.reset()
    session_dir.reset()
    access.reset_ports()
    cdi._attached.clear()  # noqa: SLF001


# --------------------------------------------------------------------------------------------
# Directory validation
# --------------------------------------------------------------------------------------------


def test_validate_root_dir(tmp_path: Any) -> None:
    for raw in (None, "", "   "):
        with pytest.raises(cdi.ActiveDirError) as exc:
            cdi.validate_root_dir(raw)
        assert exc.value.code == cdi.ACTIVE_DIR_REQUIRED
    with pytest.raises(cdi.ActiveDirError) as exc:
        cdi.validate_root_dir("relative/dir")
    assert exc.value.code == INVALID_PATH
    with pytest.raises(cdi.ActiveDirError) as exc:
        cdi.validate_root_dir(str(tmp_path / "missing"))
    assert exc.value.code == ACTIVE_DIR_MISSING
    assert cdi.validate_root_dir(str(tmp_path)).key == dir_key(str(tmp_path))


# --------------------------------------------------------------------------------------------
# Startup install
# --------------------------------------------------------------------------------------------


def test_install_wires_broker_contracts_mode_and_active_dir_of(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.permissions import code_dev as perm
    from scigent.runtime import autonomy

    db = FakeStateDB({"s1": {"id": "s1", "active_dir": str(tmp_path)}, "s2": {"id": "s2"}})
    monkeypatch.setattr(autonomy, "effective_mode", lambda sid, **_k: 2 if sid == "s1" else 1)
    assert x4_adapters.is_stubbed() == {"broker": True, "mode": True, "contracts": True}

    cdi.install(db)

    assert x4_adapters.is_stubbed() == {"broker": False, "mode": False, "contracts": False}
    assert x4_adapters.get_mode("s1") == 2 and x4_adapters.get_mode("s2") == 1
    res = perm.resolver()
    assert res.active_dir("s1") == os.path.normpath(str(tmp_path))
    assert res.active_dir("s2") is None  # no active directory
    assert res.project_of("s1") is None  # the fake row carries no project
    view = session_dir.resolve("s1")
    assert view is not None and view.active_dir.key == dir_key(str(tmp_path))


def test_boot_reconcile_reaps_only_leftover_dev_bash_rows() -> None:
    psutil = pytest.importorskip("psutil")
    procs = [subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) for _ in range(2)]
    try:
        rows = [
            {
                "id": 1,
                "kind": "dev_bash",
                "pid": procs[0].pid,
                "create_time": psutil.Process(procs[0].pid).create_time(),
            },
            {"id": 2, "kind": "host", "pid": procs[1].pid, "create_time": psutil.Process(procs[1].pid).create_time()},
        ]
        updates: list[tuple[int, str]] = []
        db = SimpleNamespace(
            get_session=lambda sid: None,
            live_worker_processes=lambda *, exclude_generation: rows if exclude_generation == "g2" else [],
            update_worker_process=lambda row_id, *, state, sdk_session_id=None: updates.append((row_id, state)),
        )
        cdi.install(db, owner_generation="g2")
        procs[0].wait(10)
        assert procs[0].returncode is not None and procs[1].poll() is None
        assert updates == [(1, "reaped")]
        assert cdi.reconcile_dev_bash(SimpleNamespace(), owner_generation="g2") == 0  # no worker-process API
    finally:
        for p in procs:
            p.kill()
            p.wait(10)


# --------------------------------------------------------------------------------------------
# Runtime hooks: scenario 1 (shared group, attach never spawns) and scenario 5 (flush then kill)
# --------------------------------------------------------------------------------------------


def test_scenario_1_host_and_two_children_share_one_group(tmp_path: Any, runtime: Runtime, log: list[str]) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    root = cdi.attach_row("host", {"active_dir": str(tmp_path)})
    ra = cdi.attach("child-a", ad(tmp_path / "a"))
    rb = cdi.attach("child-b", ad(tmp_path / "b"))
    assert root == ra == rb == dir_key(str(tmp_path))
    assert cdi.attach_row("science", {"active_dir": None}) is None  # a row without a directory never attaches
    assert log == ["attach:host", "attach:child-a", "attach:child-b"]  # no submit: nothing spawned
    cdi.detach("child-a")
    cdi.detach("child-a")  # idempotent
    cdi.detach("never-attached")
    assert log[-1] == "detach:child-a" and log.count("detach:child-a") == 1


def test_scenario_5_shutdown_flushes_then_kills_and_forgets_the_runtime(
    tmp_path: Any, runtime: Runtime, log: list[str]
) -> None:
    from scigent.code_dev import runtime as runtime_mod

    cdi.attach("host", ad(tmp_path))
    report = cdi.shutdown(flush_timeout_s=7.0)
    assert report == ShutdownReport(flushed=2, failed=0, abandoned=0)
    assert log[-2:] == ["ledger.drain:7.0", "daemons.close"]
    assert runtime_mod._singleton is None  # noqa: SLF001 - a later gateway starts a fresh runtime
    assert cdi.shutdown() is None  # nothing left
    assert not cdi.is_attached("host")


def test_flush_session_runs_from_sync_and_from_a_running_loop(tmp_path: Any, runtime: Runtime, log: list[str]) -> None:
    assert cdi.flush_session("nobody") is None  # not attached: no runtime work at all
    cdi.attach("host", ad(tmp_path))
    assert cdi.flush_session("host", timeout_s=1.0) == BarrierOutcome(waited_ms=1, flushed=1)

    async def inside_loop() -> BarrierOutcome | None:
        return cdi.flush_session("host", timeout_s=1.0)

    assert asyncio.run(inside_loop()) == BarrierOutcome(waited_ms=1, flushed=1)
    assert log.count("fence:host") == 2


# --------------------------------------------------------------------------------------------
# Park: devd drains first
# --------------------------------------------------------------------------------------------


class _ParkDB:
    def __init__(self, order: list[str]) -> None:
        self.order = order
        self.status = "active"

    def get_session(self, sid: str) -> dict[str, Any]:
        return {"id": sid, "status": self.status}

    def list_child_sessions(self, sid: str, *, spawn_kind: str | None = None) -> list[dict[str, Any]]:
        return []

    def set_session_status(self, sid: str, status: str) -> bool:
        self.order.append(f"status:{status}")
        self.status = status
        return True

    def add_ledger_node(self, sid: str, req: Any) -> Any:
        self.order.append("checkpoint")
        return SimpleNamespace(node_id="n1")

    def get_ledger_view(self, sid: str, *, limit: int = 1000) -> Any:
        raise LookupError("no ledger")


def test_park_drains_code_dev_writes_before_stopping(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.runtime import park

    order: list[str] = []
    monkeypatch.setattr(cdi, "flush_session", lambda sid, *, timeout_s: order.append(f"drain:{sid}"))
    busy = {"s"}

    class Ports:
        def is_busy(self, sid: str) -> bool:
            return sid in busy

        def interrupt(self, sid: str, status: str) -> bool:
            order.append("interrupt")
            busy.discard(sid)
            return True

    out = park.park_session(_ParkDB(order), "s", reason="quota", ports=Ports(), poll_s=0.0, sleep=lambda _s: None)
    assert out.outcome == "parked"
    assert order == ["drain:s", "checkpoint", "status:paused_quota", "interrupt", "drain:s"]


# --------------------------------------------------------------------------------------------
# Gateway: create refusal, bind, set_active_dir, detach hooks, activity enrichment
# --------------------------------------------------------------------------------------------

CODE = SimpleNamespace(capability_profile="code_dev")
HOST = SimpleNamespace(capability_profile="orchestrator")


def _gw(db: Any, **extra: Any) -> Any:
    from scigent.gateway.runner import ScigentGateway

    gw = SimpleNamespace(_state_db=db, config=None, **extra)
    for name in ("_code_dev_root_dir", "_code_dev_bind", "set_active_dir", "_session_active_dir", "session_activity"):
        setattr(gw, name, getattr(ScigentGateway, name).__get__(gw))
    gw._code_dev_detach = ScigentGateway._code_dev_detach
    return gw


def test_gateway_refuses_a_code_root_without_a_dir_and_accepts_one(tmp_path: Any, runtime: Runtime) -> None:
    from scigent.gateway.runner import GatewayContext

    gw = _gw(FakeStateDB())
    with pytest.raises(cdi.ActiveDirError) as exc:
        gw._code_dev_root_dir(GatewayContext(active_agent_id="code_dev"), session_id=None, manifest=CODE)
    assert exc.value.code == cdi.ACTIVE_DIR_REQUIRED
    assert gw._code_dev_root_dir(GatewayContext(active_dir=str(tmp_path)), session_id=None, manifest=HOST) == ad(
        tmp_path
    )
    with pytest.raises(cdi.ActiveDirError) as exc:
        gw._code_dev_root_dir(GatewayContext(active_dir=str(tmp_path)), session_id="s1", manifest=CODE)
    assert exc.value.code == cdi.ACTIVE_DIR_UNEXPECTED
    assert gw._code_dev_root_dir(GatewayContext(), session_id=None, manifest=HOST) is None
    with pytest.raises(cdi.ActiveDirError) as exc:  # pre-I3 store: refused before any row exists
        _gw(FakeStateDB(with_setters=False))._code_dev_root_dir(
            GatewayContext(active_dir=str(tmp_path)), session_id=None, manifest=CODE
        )
    assert exc.value.code == cdi.ACTIVE_DIR_NOT_SAVED

    picked = gw._code_dev_root_dir(GatewayContext(active_dir=str(tmp_path)), session_id=None, manifest=CODE)
    gw._code_dev_bind("new", manifest=CODE, row=None, new_root_dir=picked)
    logical = os.path.normpath(str(tmp_path))
    assert gw._state_db.writes == [("active_dir", "new", logical)]
    assert cdi.is_attached("new") and runtime.attached("new") == picked
    gw._code_dev_detach("new")
    assert not cdi.is_attached("new")


def test_rehydrate_attaches_from_the_row(tmp_path: Any, runtime: Runtime) -> None:
    gw = _gw(FakeStateDB())
    gw._code_dev_bind("old", manifest=CODE, row={"id": "old", "active_dir": str(tmp_path)}, new_root_dir=None)
    assert runtime.attached("old") == ad(tmp_path)
    gw._code_dev_bind("sci", manifest=CODE, row={"id": "sci"}, new_root_dir=None)
    assert runtime.attached("sci") is None


def test_only_a_code_dev_persona_attaches(tmp_path: Any, runtime: Runtime) -> None:
    db = FakeStateDB()
    gw = _gw(db)
    gw._code_dev_bind("host", manifest=HOST, row=None, new_root_dir=ad(tmp_path))
    assert db.rows["host"]["active_dir"] == os.path.normpath(str(tmp_path))
    assert runtime.attached("host") is None and not cdi.is_attached("host")
    gw._code_dev_bind("old", manifest=HOST, row={"id": "old", "active_dir": str(tmp_path)}, new_root_dir=None)
    assert runtime.attached("old") is None


def test_set_active_dir_is_refused_mid_turn_and_moves_otherwise(tmp_path: Any, runtime: Runtime) -> None:
    from scigent.gateway.runner import SessionBusyError

    (tmp_path / "sub").mkdir()
    db = FakeStateDB({"s": {"id": "s", "active_dir": str(tmp_path)}, "sci": {"id": "sci"}})
    lock = threading.RLock()
    ingress = {"busy": False}
    gw = _gw(db, lock_for=lambda _sid: lock, has_active_ingress=lambda _sid: ingress["busy"])
    cdi.attach("s", ad(tmp_path))

    held = threading.Event()
    release = threading.Event()

    def turn() -> None:
        with lock:
            held.set()
            release.wait(5)

    t = threading.Thread(target=turn)
    t.start()
    held.wait(5)
    try:
        with pytest.raises(SessionBusyError):
            gw.set_active_dir("s", str(tmp_path / "sub"))
    finally:
        release.set()
        t.join(5)
    ingress["busy"] = True
    with pytest.raises(SessionBusyError):
        gw.set_active_dir("s", str(tmp_path / "sub"))
    ingress["busy"] = False
    with pytest.raises(cdi.ActiveDirError):
        gw.set_active_dir("s", str(tmp_path / "missing"))
    assert gw.set_active_dir("sci", str(tmp_path)) == os.path.normpath(str(tmp_path))  # any session may have one
    assert runtime.attached("sci") is None  # but only a code session is attached

    assert gw.set_active_dir("s", str(tmp_path / "sub")) == os.path.normpath(str(tmp_path / "sub"))
    assert db.rows["s"]["active_dir"] == os.path.normpath(str(tmp_path / "sub"))
    assert runtime.attached("s") == ad(tmp_path / "sub")


def test_lifecycle_hooks_detach_on_close_evict_and_stop() -> None:
    """Each teardown door next to the CLI release also drops the code-dev hold (source pin)."""
    import inspect

    from scigent.gateway.runner import ScigentGateway

    for name in ("close_session", "_on_evict", "stop_session"):
        assert "self._code_dev_detach(" in inspect.getsource(getattr(ScigentGateway, name)), name
    close_all = inspect.getsource(ScigentGateway.close_all)
    assert close_all.index("code_dev_integration.shutdown(") < close_all.index("self._release_live_session(")


def test_session_activity_carries_directories_for_a_code_session(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scigent.delegation.child_sessions import delegate_child_patch, to_child_session_summary

    root, sub = os.path.normpath(str(tmp_path)), os.path.normpath(str(tmp_path / "sub"))
    db = FakeStateDB({"p": {"id": "p", "active_dir": root}, "c": {"id": "c", "active_dir": sub}})
    db.background_activity = lambda sid, *, limit: [  # type: ignore[attr-defined]
        {"kind": "delegate", "id": "c", "status": "active", "exit_reason": None, "active_agent_id": "code_dev"}
    ]
    gw = _gw(
        db,
        _self_activity_row=lambda sid: {"kind": "self", "id": sid, "active_agent_id": "code_dev", "status": "idle"},
        _delegate_live_span=lambda cid: None,
        _last_message_content=lambda cid: None,
    )
    rows = gw.session_activity("p")
    assert rows[0]["active_dir"] == root
    assert rows[1]["active_dir"] == sub and rows[1]["parent_active_dir"] == root
    assert to_child_session_summary(rows[1]).active_dir == "./sub"
    assert to_child_session_summary(rows[0]).active_dir is not None
    assert delegate_child_patch(rows[1])["active_dir"] == "./sub"
    bare = {k: v for k, v in rows[1].items() if k != "parent_active_dir"}
    assert "active_dir" not in delegate_child_patch(bare)  # unchanged, never a wrong absolute form

    sci = _gw(
        FakeStateDB({"p": {"id": "p"}}),
        _self_activity_row=lambda sid: {"kind": "self", "id": sid, "active_agent_id": "scigent_host", "status": "idle"},
    )
    sci._state_db.background_activity = lambda sid, *, limit: []
    assert "active_dir" not in sci.session_activity("p")[0]


# --------------------------------------------------------------------------------------------
# Session host: create with persona + dir, runtime controls on a code root, set_active_dir
# --------------------------------------------------------------------------------------------


class _HostGateway:
    def __init__(self, *, running: bool = False, error: Exception | None = None) -> None:
        self.ctxs: list[Any] = []
        self.running = running
        self.error = error
        self.moved: list[tuple[str, str]] = []

    def new_session(self, *, ctx: Any = None, leaving: str | None = None) -> str:
        if self.error is not None:
            raise self.error
        self.ctxs.append(ctx)
        return "sid-1"

    def is_running(self, sid: str) -> bool:
        return self.running

    def has_active_ingress(self, sid: str) -> bool:
        return False

    def set_active_dir(self, sid: str, path: str) -> str:
        self.moved.append((sid, path))
        return path


def _host(gateway: Any, monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None = None) -> Any:
    from scigent.config import ScigentConfig
    from scigent.session_host import NullFramePublisher, SessionHost

    host = SessionHost(gateway, ScigentConfig(), NullFramePublisher(), caller="local")  # type: ignore[arg-type]
    monkeypatch.setattr(host, "_owned_row", lambda sid: dict(row or {"id": sid, "spawn_kind": None}))
    return host


def test_host_create_session_passes_persona_and_dir_and_maps_refusals(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scigent.session_host import HostRefused
    from scigent.session_host.contract import SessionCreateRequest

    gw = _HostGateway()
    host = _host(gw, monkeypatch)
    out = host.create_session(SessionCreateRequest(persona="scigent_host", active_dir=str(tmp_path)))
    assert out == {"id": "sid-1"}
    assert gw.ctxs[-1].active_agent_id == "scigent_host" and gw.ctxs[-1].active_dir == str(tmp_path)
    host.create_session(None)
    assert gw.ctxs[-1].active_agent_id is None and gw.ctxs[-1].active_dir is None

    for persona in ("analyst", "code_dev"):
        with pytest.raises(HostRefused) as exc:
            host.create_session(SessionCreateRequest(persona=persona))
        assert exc.value.code == "invalid" and exc.value.detail == "persona_not_root_selectable"

    refusing = _host(_HostGateway(error=cdi.ActiveDirError(cdi.ACTIVE_DIR_REQUIRED, "needs a dir")), monkeypatch)
    with pytest.raises(HostRefused) as exc:
        refusing.create_session(SessionCreateRequest(persona="scigent_host"))
    assert exc.value.code == "invalid" and exc.value.detail == cdi.ACTIVE_DIR_REQUIRED


def test_runtime_controls_visible_only_on_a_host_root(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.config import ScigentConfig
    from scigent.session_host import host as host_mod

    monkeypatch.setattr(host_mod, "worker_models", lambda _cfg: ("m1", "m2"))
    cfg = ScigentConfig()
    assert host_mod._runtime_controls_visible({"active_agent_id": "scigent_host", "spawn_kind": None}, cfg)
    assert not host_mod._runtime_controls_visible({"active_agent_id": "code_dev", "spawn_kind": None}, cfg)
    assert not host_mod._runtime_controls_visible({"active_agent_id": "analyst", "spawn_kind": None}, cfg)
    assert not host_mod._runtime_controls_visible({"active_agent_id": "code_dev", "spawn_kind": "delegate"}, cfg)


def test_host_set_active_dir_refused_mid_turn(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.gateway.runner import SessionBusyError
    from scigent.session_host import HostRefused
    from scigent.session_host.contract import SetActiveDirRequest

    body = SetActiveDirRequest(active_dir=str(tmp_path))
    with pytest.raises(HostRefused) as exc:
        _host(_HostGateway(running=True), monkeypatch).set_active_dir("s", body)
    assert exc.value.code == "busy"

    racing = _HostGateway()
    racing.set_active_dir = lambda sid, path: (_ for _ in ()).throw(SessionBusyError(sid))  # type: ignore[method-assign]
    with pytest.raises(HostRefused) as exc:
        _host(racing, monkeypatch).set_active_dir("s", body)
    assert exc.value.code == "busy"

    with pytest.raises(HostRefused) as exc:
        _host(_HostGateway(), monkeypatch, row={"id": "c", "spawn_kind": "delegate"}).set_active_dir("c", body)
    assert exc.value.code == "conflict"

    gw = _HostGateway()
    assert _host(gw, monkeypatch).set_active_dir("s", body) == {"id": "s", "active_dir": str(tmp_path)}
    assert gw.moved == [("s", str(tmp_path))]


def test_a_child_that_ends_detaches_from_the_runtime(tmp_path: Any, runtime: Runtime, log: list[str]) -> None:
    """The child-end seam (``spawn._release_child_runtime``, reached by the terminal stamp and the
    interrupted path) drops the child's code-dev hold; the host keeps its own."""
    from scigent.delegation import spawn

    (tmp_path / "a").mkdir()
    cdi.attach_row("host", {"active_dir": str(tmp_path)})
    cdi.attach("child-a", ad(tmp_path / "a"))
    spawn._stamp_child_outcome("child-a", status="completed", exit_reason="done")  # noqa: SLF001
    assert not cdi.is_attached("child-a")
    assert cdi.is_attached("host")
    assert log.count("detach:child-a") == 1
    spawn._release_child_runtime("child-a")  # noqa: SLF001 - a second end is a no-op
    assert log.count("detach:child-a") == 1

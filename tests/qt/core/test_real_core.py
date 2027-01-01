"""RealCore end-to-end against a FAKE gateway + FAKE StateDB, but the REAL ``SessionHost``.

What is real here: ``scigent.session_host.SessionHost`` and its ``start``/``close`` (every rail armed:
idle notify, wake drain, wake stream hook, child streams), the ``post_event`` admission + busy routing +
turn runner + ``streaming_callbacks`` + activity observers, ``list_items`` paging +
``messages_to_items``, the sidebar list, ``state.workspace_fs`` and ``delegation.child_sessions``
mappers, and the Qt sink/translator/EventHub. What is faked: Postgres (StateDB) and the kernel turn
(``gateway.run_turn`` drives the real callbacks the way the kernel does). No model calls. A scripted
host (``session_host_factory``) pins RealCore's own error mapping and the share export seam.
"""

from __future__ import annotations

import inspect
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.platforms.qt import contracts as c

WAIT_MS = 15000


# ================================================================================================ fakes


@dataclass
class FakeStateDB:
    sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    renamed: list[tuple[str, str]] = field(default_factory=list)

    def get_session(self, sid: str) -> dict[str, Any] | None:
        return self.sessions.get(sid)

    def get_session_owner(self, sid: str, default: Any = None) -> Any:
        return "local" if sid in self.sessions else default

    def session_ancestors(self, sid: str, *, max_depth: int = 10, spawn_kind: str | None = None) -> list[str]:
        chain, cur = [sid], self.sessions.get(sid, {}).get("parent_session_id")
        while cur:
            chain.append(cur)
            cur = self.sessions.get(cur, {}).get("parent_session_id")
        return chain  # self first, root last (StateDB order)

    def get_user_id(self, caller: str) -> int | None:
        return 1 if caller == "local" else None

    def rename_session(self, sid: str, title: str, uid: int) -> dict | None:
        self.renamed.append((sid, title))
        self.sessions[sid]["title"] = title
        return self.sessions[sid]

    # --- projects (the two-key contract: ``name`` = identity, ``display_name`` = label; 1 = default)
    projects: dict[int, dict[str, Any]] = field(
        default_factory=lambda: {1: {"id": 1, "name": "default", "display_name": "Default"}}
    )

    def get_project(self, pid: Any, uid: int) -> dict | None:
        p = self.projects.get(int(pid or 1))
        return dict(p) if p else None

    def default_project(self, uid: int) -> dict:
        return dict(self.projects[1])

    def list_projects(self, uid: int) -> list[dict]:
        return [dict(p) for _, p in sorted(self.projects.items())]

    def create_project(self, uid: int, name: str) -> dict:
        from scigent.state.db import ProjectNameConflictError

        if any(p["display_name"] == name for p in self.projects.values()):
            raise ProjectNameConflictError(name)
        pid = max(self.projects) + 1
        self.projects[pid] = {"id": pid, "name": f"id{pid:04x}", "display_name": name}
        return dict(self.projects[pid])

    def rename_project(self, pid: int, uid: int, name: str) -> dict | None:
        if pid not in self.projects:
            return None
        self.projects[pid]["display_name"] = name
        return dict(self.projects[pid])

    def session_ids_in_project(self, pid: int, uid: int) -> list[str]:
        return sorted(sid for sid, r in self.sessions.items() if r.get("project_id") == pid)

    def delete_project(self, pid: int, uid: int) -> bool:
        for row in self.sessions.values():
            if row.get("project_id") == pid:
                row["project_id"] = 1
                row["sort_key"] = None  # StateDB unplaces them in the same transaction
        return self.projects.pop(pid, None) is not None

    def delegate_tree_ids(self, sid: str, uid: int) -> list[str]:
        return [sid]

    def move_session_to_project(self, sid: str, pid: int, uid: int) -> dict | None:
        if pid not in self.projects:
            return None
        previous = {sid: self.sessions[sid].get("project_id")}
        if previous[sid] != pid:
            self.sessions[sid]["sort_key"] = None  # StateDB unplaces a bucket change in the same write
        self.sessions[sid]["project_id"] = pid
        return {"moved": [sid], "project_name": self.projects[pid]["name"], "previous": previous}

    # --- manual rail order (``sort_key``; durable in StateDB, so it survives a restart)
    def session_sort_keys(self, ids: list[str], uid: int) -> dict[str, float | None]:
        return {sid: self.sessions[sid].get("sort_key") for sid in ids if sid in self.sessions}

    def project_session_sort_keys(self, pid: int, uid: int) -> list[tuple[str, float | None]]:
        rows = [(sid, r.get("sort_key")) for sid, r in self.sessions.items() if (r.get("project_id") or 1) == pid]
        return sorted(rows, key=lambda p: (p[1] is not None, p[1] or 0.0, p[0]))

    def set_session_sort_keys(self, keys: dict[str, float | None], uid: int) -> int:
        hits = [sid for sid in keys if sid in self.sessions]
        for sid in hits:
            self.sessions[sid]["sort_key"] = keys[sid]
        return len(hits)

    def set_project_sort_keys(self, keys: dict[int, float | None], uid: int) -> int:
        hits = [pid for pid in keys if pid in self.projects]
        for pid in hits:
            self.projects[pid]["sort_key"] = keys[pid]
        return len(hits)

    def get_message_content_blocks(self, ids: list[int]) -> dict:
        return {}

    def session_visible_cost_usd_if_recorded(self, sid: str) -> float | None:
        return 0.25

    # --- the session ledger (the StateDB surface of SESSION_LEDGER.md section 2, in memory)
    ledger: dict[str, list[Any]] = field(default_factory=dict)
    ledger_rev: dict[str, int] = field(default_factory=dict)

    def get_ledger_view(self, sid: str, *, limit: int = 1000) -> Any:
        from scigent.state.session_ledger import SessionLedgerView

        if sid not in self.sessions:
            raise KeyError(sid)
        nodes = tuple(self.ledger.get(sid, []))
        return SessionLedgerView(
            session_id=sid,
            revision=self.ledger_rev.get(sid, 0),
            nodes=nodes[:limit],
            total=len(nodes),
            active_total=sum(1 for n in nodes if n.status == "active"),
            truncated=len(nodes) > limit,
        )

    def get_ledger_revision(self, sid: str) -> int:
        if sid not in self.sessions:
            raise KeyError(sid)
        return self.ledger_rev.get(sid, 0)

    def ledger_unit_progress(self, sid: str) -> tuple[int, int]:
        from scigent.state.session_ledger import open_unit_progress

        return open_unit_progress(self.ledger.get(sid, []))

    def get_ledger_node(self, sid: str, node_id: str) -> Any:
        return next((n for n in self.ledger.get(sid, []) if n.node_id == node_id), None)

    def add_ledger_node(self, sid: str, req: Any) -> Any:
        from scigent.state.session_ledger import LedgerAnchor, LedgerError, LedgerNode

        if sid not in self.sessions:
            raise KeyError(sid)
        nodes = self.ledger.setdefault(sid, [])
        if req.parent_id is not None and self.get_ledger_node(sid, req.parent_id) is None:
            raise LedgerError("unknown_parent", f"no node {req.parent_id}")
        seq = len(nodes) + 1
        node = LedgerNode(
            node_id=f"{seq:010x}",
            parent_id=req.parent_id,
            kind=req.kind,
            status=req.status,
            title=req.title,
            detail=req.detail,
            source_kind=req.source_kind,
            source_ref=req.source_ref,
            anchor=LedgerAnchor(
                session_id=sid,
                turn_id=req.anchor_turn_id,
                message_id=req.anchor_message_id,
                message_uuid=req.anchor_message_uuid,
            ),
            created_at="2026-12-01T10:00:00+00:00",
            updated_at="2026-12-01T10:00:00+00:00",
            seq=seq,
        )
        nodes.append(node)
        self.ledger_rev[sid] = self.ledger_rev.get(sid, 0) + 1
        return node

    def update_ledger_node(
        self, sid: str, node_id: str, *, title: Any = None, detail: Any = None, status: Any = None
    ) -> Any:
        from scigent.state.session_ledger import LedgerError

        nodes = self.ledger.get(sid, [])
        i = next((k for k, n in enumerate(nodes) if n.node_id == node_id), -1)
        if i < 0:
            raise LedgerError("unknown_node", f"no node {node_id}")
        nodes[i] = nodes[i].model_copy(update={"status": status or nodes[i].status})
        self.ledger_rev[sid] += 1
        return nodes[i]


@dataclass
class _Page:
    rows: list[dict[str, Any]]
    has_more: bool = False


class FakeGateway:
    """Implements exactly what the session host, its turn runner and its rails touch."""

    def __init__(self, state_db: FakeStateDB) -> None:
        self.db = state_db
        self.rows: dict[str, list[dict[str, Any]]] = {}
        self._locks: dict[str, threading.RLock] = {}
        self._running: set[str] = set()
        self.release_turn = threading.Event()
        self.release_turn.set()
        self.interrupted: list[str] = []
        self.wake_hook: Any = "unset"
        self.shutdown_calls = 0
        self.exited = False
        self.activity: dict[str, list[dict[str, Any]]] = {}
        self.branched: list[tuple[str, str, str]] = []
        self.busy = set()
        self.repointed = []
        self._next = 100
        self.add_session("sess_a", "First")

    # --- lifecycle
    def __enter__(self) -> FakeGateway:
        return self

    def __exit__(self, *_a: Any) -> None:
        self.exited = True

    def shutdown(self, _active: Any, *, on_progress: Any = None) -> None:
        self.shutdown_calls += 1
        if on_progress:
            on_progress("sess_a", "First", "saved")

    def set_wake_stream_hook(self, hook: Any) -> None:
        self.wake_hook = hook

    # --- sessions
    def add_session(self, sid: str, title: str | None, **extra: Any) -> None:
        self.db.sessions[sid] = {
            "id": sid,
            "title": title,
            "started_at": "2026-12-01 10:00:00",
            "archived": False,
            "spawn_kind": None,
            "active_agent_id": "scigent_host",
            "project_id": 1,
            **extra,
        }
        self.rows.setdefault(sid, [])

    def recent_sessions(self, *, caller_user_id: str | None, limit: int, include_archived: bool) -> list[dict]:
        rows = []
        for r in self.db.sessions.values():
            if r.get("spawn_kind") is not None:
                continue
            project = self.db.projects.get(r.get("project_id") or 1, {})
            rows.append({**r, "project_name": project.get("name"), "project_display_name": project.get("display_name")})
        return rows[:limit]

    # --- project locks / live repoint (SOFT-2993 / SOFT-3147)
    busy: set[str] = set()
    repointed: list[tuple[str, Any, str, int]] = []

    @contextmanager
    def lock_project_lifecycle(self, pid: int) -> Any:
        yield

    @contextmanager
    def lock_sessions(self, ids: Any) -> Any:
        from scigent.gateway.runner import SessionBusyError

        hit = next((s for s in ids if s in self.busy), None)
        if hit is not None:
            raise SessionBusyError(hit)
        yield

    def repoint_project(self, ids: Any, *, project_id: str, project_id_int: int) -> int:
        self.repointed.append(("project", list(ids), project_id, project_id_int))
        return 0

    def repoint_partition(self, stale: int, *, project_id: str, project_id_int: int) -> int:
        self.repointed.append(("partition", stale, project_id, project_id_int))
        return 0

    def session_owner(self, sid: str) -> str | None:
        return "local" if sid in self.db.sessions else None

    def new_session(self, *, ctx: Any = None, leaving: Any = None) -> str:
        sid = f"sess_new{self._next}"
        self._next += 1
        self.add_session(sid, None)
        return sid

    def seed_session_title(self, sid: str, title: str) -> bool:
        if self.db.sessions[sid].get("title") is None:
            self.db.sessions[sid]["title"] = title
        return True

    # --- status
    def is_running(self, sid: str) -> bool:
        return sid in self._running

    def has_active_ingress(self, sid: str) -> bool:
        return False

    def lock_for(self, sid: str) -> threading.RLock:
        return self._locks.setdefault(sid, threading.RLock())

    # --- ingress
    def admit_message(self, sid: str, text: str, *, consumer_exists: bool) -> Any:
        from scigent.gateway.ingress import MessageAdmission

        return MessageAdmission("queued" if consumer_exists else "fresh")

    def settle_ingress(self, sid: str, *, success: bool, publish_terminal: Any) -> None:
        publish_terminal()

    def has_pending(self, sid: str) -> bool:
        return False

    def pop_pending_seed(self, sid: str) -> str | None:
        return None

    def submit(self, sid: str, text: str, **_k: Any) -> None:
        return None

    def interrupt(self, sid: str, *, force: bool = False) -> bool:
        self.interrupted.append(sid)
        self.release_turn.set()
        return True

    # --- transcript
    def transcript(self, sid: str, *, limit: int = 50, order: str = "asc", after: int | None = None) -> _Page:
        rows = sorted(self.rows.get(sid, []), key=lambda r: r["id"], reverse=order == "desc")
        if after is not None:
            rows = [r for r in rows if (r["id"] < after if order == "desc" else r["id"] > after)]
        return _Page(rows[:limit], has_more=len(rows) > limit)

    def run_turn(self, ctx: Any, *, callbacks: Any = None) -> Any:
        """The kernel's side of a turn: persist the user row, ack it, stream, persist the reply."""
        from scigent.kernel.callbacks import InputConsumed

        sid = ctx.session_id
        self._running.add(sid)
        try:
            user_id = self._next
            self._next += 1
            self.rows[sid].append({"id": user_id, "role": "user", "content": ctx.text})
            callbacks.on_input_consumed(InputConsumed(item_id=user_id, turn_id=1))
            callbacks.on_thinking("Let me think. ")
            callbacks.on_stream_delta("Hello ")
            self.release_turn.wait(10)
            callbacks.on_stream_delta("there.")
            if "explode" in ctx.text:
                raise RuntimeError("provider exploded")
            reply_id = self._next
            self._next += 1
            self.rows[sid].append({"id": reply_id, "role": "assistant", "content": "Hello there."})
            return SimpleNamespace(text="Hello there.", exit_reason="completed", suppress_output=False)
        finally:
            self._running.discard(sid)

    # --- "Fork from here" (gateway.runner.ScigentGateway.branch_at_ledger_node)
    def branch_at_ledger_node(self, sid: str, node_id: str) -> str:
        from scigent.gateway.runner import SessionNotFoundError
        from scigent.sessions.fork import ForkError

        row = self.db.sessions.get(sid)
        if row is None:
            raise SessionNotFoundError(sid)
        if row.get("spawn_kind") == "delegate":
            raise ForkError(f"session {sid} is a delegated worker; it cannot be branched")
        node = self.db.get_ledger_node(sid, node_id)
        if node is None:
            raise ValueError(f"ledger node {node_id} not found in session {sid}")
        if node.anchor.turn_id is None and node.anchor.message_id is None:
            raise ValueError(f"ledger node {node_id} is unanchored; there is no message to fork at")
        new_sid = f"sess_fork{self._next}"
        self._next += 1
        self.add_session(new_sid, f"{row.get('title') or 'Untitled'} (fork)")
        self.branched.append((sid, node_id, new_sid))
        return new_sid

    # --- delegation
    def session_activity(self, sid: str, *, limit: int = 50) -> list[dict[str, Any]]:
        return [
            {"kind": "self", "id": sid, "active_agent_id": "scigent_host", "current_span": None, "status": "idle"},
            *self.activity.get(sid, []),
        ]


# ================================================================================================ fixtures


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setenv("SCIGENT_HOME", str(tmp_path / "home"))
    import scigent.state.db as dbmod
    from scigent.config import ScigentConfig

    db = FakeStateDB()
    monkeypatch.setattr(dbmod, "_DB_SINGLETON", db)
    gw = FakeGateway(db)
    cfg = ScigentConfig.from_env()
    return SimpleNamespace(db=db, gw=gw, cfg=cfg, tmp=tmp_path)


@pytest.fixture
def core(env: SimpleNamespace, hub: Any, qtbot: Any) -> Any:
    from scigent.platforms.qt.core.real_core import RealCore

    rc = RealCore(
        config=env.cfg, gateway_factory=lambda _cfg: env.gw, install_job=False, prime_docling=False, poll_interval_s=0.3
    )
    with qtbot.waitSignal(hub.coreStatusChanged, timeout=WAIT_MS, check_params_cb=lambda s: s.state == "ready"):
        threading.Thread(target=rc.start, args=(hub,), daemon=True).start()
    yield rc
    rc.shutdown()


def _wait_until(qtbot: Any, pred: Any, timeout: int = WAIT_MS) -> None:
    qtbot.waitUntil(lambda: bool(pred()), timeout=timeout)


# ================================================================================================ tests


def test_real_core_satisfies_the_facade_protocol() -> None:
    from scigent.platforms.qt.core.real_core import RealCore

    for name in c.FACADE_METHODS:
        proto = inspect.signature(getattr(c.CoreFacade, name))
        impl = inspect.signature(getattr(RealCore, name))
        assert list(impl.parameters) == list(proto.parameters), name
        for pname, param in proto.parameters.items():
            assert impl.parameters[pname].kind == param.kind, (name, pname)
            assert impl.parameters[pname].default == param.default, (name, pname)
    assert isinstance(RealCore(), c.CoreFacade)


def test_boot_arms_the_host_rails_and_shutdown_reverses(
    env: SimpleNamespace, hub: Any, recorder: Any, qtbot: Any
) -> None:
    from scigent.delegation.child_events import CHILD_FINISHED
    from scigent.platforms.qt.core.real_core import RealCore
    from scigent.platforms.qt.core.sink import QtFrameSink
    from scigent.session_host import SessionHost

    rc = RealCore(config=env.cfg, gateway_factory=lambda _cfg: env.gw, install_job=False, prime_docling=False)
    with qtbot.waitSignal(hub.coreStatusChanged, timeout=WAIT_MS, check_params_cb=lambda s: s.state == "ready"):
        threading.Thread(target=rc.start, args=(hub,), daemon=True).start()
    assert isinstance(rc.host, SessionHost) and isinstance(rc.host.publisher, QtFrameSink)
    assert rc.host.loop is rc._loop.loop  # noqa: SLF001 - start() ran on RealCore's private loop
    assert env.gw.wake_hook is not None and env.gw.wake_hook != "unset"  # WakeStream installed by start()
    assert rc.host.is_child_streaming("sess_a") is False
    n_subs = len(getattr(CHILD_FINISHED, "_subscribers", []) or [])
    rc.shutdown()
    assert env.gw.wake_hook is None  # detached by host.close()
    assert env.gw.shutdown_calls == 1 and env.gw.exited
    if n_subs:
        assert len(CHILD_FINISHED._subscribers) == n_subs - 1  # type: ignore[attr-defined]
    _wait_until(qtbot, lambda: [a[0].state for a in recorder.named("coreStatusChanged")][-1:] == ["stopped"])
    states = [a[0].state for a in recorder.named("coreStatusChanged")]
    assert "ready" in states and "stopping" in states
    assert not rc._loop.running  # noqa: SLF001
    rc.shutdown()  # idempotent


def test_sessions_list_create_rename(core: Any, env: SimpleNamespace, recorder: Any, qtbot: Any) -> None:
    rows = core.list_sessions()
    assert [r.id for r in rows] == ["sess_a"] and rows[0].title == "First" and rows[0].created_at > 0
    created = core.create_session()
    assert created.id.startswith("sess_new")
    renamed = core.rename_session("sess_a", "  Renamed  ")
    assert renamed.title == "Renamed" and env.db.renamed == [("sess_a", "Renamed")]
    with pytest.raises(c.SessionNotFound):
        core.rename_session("nope", "x")
    with pytest.raises(c.CoreError):
        core.rename_session("sess_a", "   ")
    _wait_until(qtbot, lambda: any(a[0].id == created.id for a in recorder.named("sessionUpserted")))


def test_projects_crud_move_and_default_bucket(core: Any, env: SimpleNamespace, recorder: Any, qtbot: Any) -> None:
    row = core.list_sessions()[0]
    assert row.project_id is None and row.project_name is None  # the default project reads as no project
    assert core.list_projects() == []
    p = core.create_project("  Hypoxia ")
    assert p.name == "Hypoxia" and [x.name for x in core.list_projects()] == ["Hypoxia"]
    with pytest.raises(c.CoreError):
        core.create_project("Hypoxia")  # host conflict -> CoreError
    with pytest.raises(c.CoreError):
        core.create_project("   ")  # normalize_project_name
    _wait_until(qtbot, lambda: bool(recorder.named("projectsChanged")))

    moved = core.move_session_to_project("sess_a", p.id)
    assert moved.project_id == p.id and moved.project_name == "Hypoxia"
    assert env.db.sessions["sess_a"]["project_id"] == int(p.id)
    listed = core.list_sessions()[0]
    assert listed.project_id == p.id and listed.project_name == "Hypoxia"

    # labels are unique regardless of case, as in the contract and FakeCore (the host index is not)
    with pytest.raises(c.CoreError, match="already exists"):
        core.create_project("hypoxia")
    other = core.create_project("Glycolysis")
    with pytest.raises(c.CoreError, match="already exists"):
        core.rename_project(other.id, "HYPOXIA")
    assert core.rename_project(p.id, "hypoxia").name == "hypoxia"  # its own label in another case is fine
    core.delete_project(other.id)

    assert core.rename_project(p.id, "Hypoxia 2").name == "Hypoxia 2"
    assert core.list_sessions()[0].project_name == "Hypoxia 2"

    env.gw.busy.add("sess_a")
    with pytest.raises(c.CoreError):
        core.delete_project(p.id)  # refused while a member is busy; nothing written
    assert int(p.id) in env.db.projects
    env.gw.busy.clear()
    assert core.delete_project(p.id) == ["sess_a"]
    assert env.db.sessions["sess_a"]["project_id"] == 1 and core.list_projects() == []
    assert ("project", ["sess_a"], "default", 1) in env.gw.repointed
    assert core.list_sessions()[0].project_id is None

    core.move_session_to_project("sess_a", core.create_project("Other").id)
    assert core.move_session_to_project("sess_a", None).project_id is None
    assert env.db.sessions["sess_a"]["project_id"] == 1


def _bucket(core: Any, project_id: str | None) -> list[str]:
    return [s.id for s in core.list_sessions() if s.project_id == project_id]


def test_manual_order_persists_core_side_and_survives_a_restart(
    core: Any, env: SimpleNamespace, hub: Any, recorder: Any, qtbot: Any
) -> None:
    from scigent.platforms.qt.core.real_core import RealCore

    env.gw.add_session("sess_b", "Second")
    env.gw.add_session("sess_c", "Third")
    assert _bucket(core, None) == ["sess_a", "sess_b", "sess_c"]  # the host's natural order
    core.reorder_sessions(None, ["sess_c", "sess_a"])
    assert _bucket(core, None) == ["sess_b", "sess_c", "sess_a"]  # sess_b unplaced: on top
    assert [env.db.sessions[s].get("sort_key") for s in ("sess_c", "sess_a", "sess_b")] == [0.0, 1.0, None]
    _wait_until(qtbot, lambda: bool(recorder.named("sessionsChanged")))

    hyp, gly = core.create_project("Hypoxia"), core.create_project("Glycolysis")
    assert [p.id for p in core.list_projects()] == [hyp.id, gly.id]  # creation order
    core.reorder_projects([gly.id, hyp.id, "999"])
    assert [(p.id, p.sort_key) for p in core.list_projects()] == [(gly.id, 0.0), (hyp.id, 1.0)]
    assert env.db.projects[int(gly.id)]["sort_key"] == 0.0
    with pytest.raises(c.CoreError):
        core.reorder_sessions("999", ["sess_a"])

    # move WITH an index places the session in the target bucket; WITHOUT one it is unplaced
    core.move_session_to_project("sess_b", hyp.id)
    placed = core.move_session_to_project("sess_a", hyp.id, 0)
    assert placed.project_id == hyp.id and placed.sort_key == 0.0
    assert _bucket(core, hyp.id) == ["sess_a", "sess_b"]
    core.move_session_to_project("sess_c", hyp.id, 1)
    assert _bucket(core, hyp.id) == ["sess_a", "sess_c", "sess_b"]
    out = core.move_session_to_project("sess_c", None)
    assert out.project_id is None and out.sort_key is None and env.db.sessions["sess_c"].get("sort_key") is None

    # a fresh core over the same store reads the same order back (nothing lives in the UI or a cache)
    core.shutdown()
    rc = RealCore(
        config=env.cfg, gateway_factory=lambda _cfg: env.gw, install_job=False, prime_docling=False, poll_interval_s=0.3
    )
    with qtbot.waitSignal(hub.coreStatusChanged, timeout=WAIT_MS, check_params_cb=lambda s: s.state == "ready"):
        threading.Thread(target=rc.start, args=(hub,), daemon=True).start()
    try:
        assert [p.id for p in rc.list_projects()] == [gly.id, hyp.id]
        assert _bucket(rc, hyp.id) == ["sess_a", "sess_b"]
        # deleting a project unplaces its members in "no project"
        assert sorted(rc.delete_project(hyp.id)) == ["sess_a", "sess_b"]
        assert env.db.sessions["sess_a"].get("sort_key") is None
    finally:
        rc.shutdown()


def test_new_session_lists_on_top_of_a_reordered_bucket(core: Any, env: SimpleNamespace) -> None:
    env.gw.add_session("sess_b", "Second")
    core.reorder_sessions(None, ["sess_b", "sess_a"])
    assert _bucket(core, None) == ["sess_b", "sess_a"]
    env.gw.add_session("sess_new", "Fresh")  # a new (or forked) row is never placed
    assert _bucket(core, None) == ["sess_new", "sess_b", "sess_a"]


def test_reorder_renumbers_the_whole_bucket_not_just_the_listed_window(core: Any, env: SimpleNamespace) -> None:
    # A placed member the recency-capped listing does not return (here: hidden from the fake listing)
    # must still be renumbered, or its stale key collides with the new 0..n-1.
    env.gw.add_session("sess_old", "Old", spawn_kind="detach", sort_key=0.0)
    assert "sess_old" not in _bucket(core, None)
    core.reorder_sessions(None, ["sess_a"])
    assert env.db.sessions["sess_a"]["sort_key"] == 0.0 and env.db.sessions["sess_old"]["sort_key"] == 1.0


def test_move_unplaces_in_the_store_and_the_upsert_carries_no_stale_key(
    core: Any, env: SimpleNamespace, recorder: Any, qtbot: Any
) -> None:
    env.gw.add_session("sess_b", "Second")
    core.reorder_sessions(None, ["sess_b", "sess_a"])
    hyp = core.create_project("Hypoxia")
    core.move_session_to_project("sess_a", hyp.id, 0)
    _wait_until(qtbot, lambda: any(a[0].id == "sess_a" for a in recorder.named("sessionUpserted")))
    upserted = [a[0] for a in recorder.named("sessionUpserted") if a[0].id == "sess_a"]
    assert upserted[-1].project_id == hyp.id and upserted[-1].sort_key is None  # not sess_a's old 1.0
    assert env.db.sessions["sess_a"]["sort_key"] == 0.0
    # a same-bucket move without an index keeps the position; a bucket change drops it
    assert core.move_session_to_project("sess_a", hyp.id).sort_key == 0.0
    assert env.db.sessions["sess_a"]["sort_key"] == 0.0
    assert core.move_session_to_project("sess_a", None).sort_key is None
    assert env.db.sessions["sess_a"]["sort_key"] is None


def test_unreadable_sort_keys_leave_the_natural_order(core: Any, env: SimpleNamespace) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("db down")

    env.gw.add_session("sess_b", "Second")
    env.db.session_sort_keys = boom  # type: ignore[method-assign]
    assert _bucket(core, None) == ["sess_a", "sess_b"]


def test_plan_usage_reads_the_process_store(core: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    store = SimpleNamespace(
        latest=lambda: {
            "windows": {
                "seven_day": {"utilization": 0.3, "resets_at": 2.0, "status": "allowed"},
                "five_hour": {"utilization": 0.86, "resets_at": 1.0, "status": "allowed_warning"},
            },
            "observed_at": 5.0,
        }
    )
    monkeypatch.setitem(sys.modules, "scigent.runtime.plan_usage", store)
    import scigent.runtime as runtime_pkg

    monkeypatch.setattr(runtime_pkg, "plan_usage", store, raising=False)
    usage = core.plan_usage()
    assert [(w.key, w.label, w.utilization, w.resets_at) for w in usage.windows] == [
        ("five_hour", "5-hour", 0.86, 1.0),
        ("seven_day", "Weekly", 0.3, 2.0),
    ]
    store.latest = lambda: None
    assert core.plan_usage() is None


def test_send_message_streams_a_real_host_turn_into_the_hub(
    core: Any, env: SimpleNamespace, recorder: Any, qtbot: Any
) -> None:
    env.gw.release_turn.clear()
    result = core.send_message("sess_a", "Hello scigent", attachments=("data/results.csv",))
    assert result.accepted and not result.queued
    _wait_until(qtbot, lambda: "running" in recorder.turn_states("sess_a"))
    assert core.turn_status("sess_a").state == "running"

    # A message typed mid-turn is routed by the host's admission logic (busy -> queued).
    queued = core.send_message("sess_a", "and another")
    assert queued.accepted and queued.queued

    env.gw.release_turn.set()
    _wait_until(qtbot, lambda: recorder.turn_states("sess_a")[-1:] == ["idle"])
    _wait_until(qtbot, lambda: recorder.named("transcriptReset"))

    users = [a[1] for a in recorder.named("transcriptItemAppended") if isinstance(a[1], c.UserText)]
    assert (
        users and users[0].id.startswith("msg_") and users[0].text.startswith("[Attached: data/results.csv]\n\nHello")
    )
    texts = [a[1] for a in recorder.named("transcriptItemUpdated") if isinstance(a[1], c.AssistantText)]
    assert texts and texts[-1].text == "Hello there." and not texts[-1].streaming
    thinking = [a[1] for a in recorder.named("transcriptItemUpdated") if isinstance(a[1], c.Thinking)]
    assert thinking and thinking[-1].text == "Let me think. "
    assert "transcriptDelta" in recorder.names()
    # Title seeded by the host's first-message rule, visible on the next rail read.
    assert env.db.sessions["sess_a"]["title"] == "First"

    page = core.load_transcript("sess_a")
    assert [type(i).__name__ for i in page.items] == ["UserText", "AssistantText"]
    assert page.items[0].id == users[0].id  # reload ids == live ids for the committed bubble
    assert core.turn_status("sess_a").state == "idle"
    _wait_until(qtbot, lambda: any(a[1] == "files" for a in recorder.named("workspaceChanged")))


def test_failed_turn_reaches_the_ui(core: Any, env: SimpleNamespace, recorder: Any, qtbot: Any) -> None:
    assert core.send_message("sess_a", "please explode").accepted
    _wait_until(qtbot, lambda: recorder.turn_states("sess_a")[-1:] == ["failed"])
    final = recorder.named("turnStateChanged")[-1][0]
    assert final.error
    assert core.turn_status("sess_a").state == "failed"


def test_machine_driven_session_is_refused_by_the_host(core: Any, env: SimpleNamespace) -> None:
    env.gw.add_session("child_x", None, spawn_kind="delegate", parent_session_id="sess_a")
    result = core.send_message("child_x", "hi")
    assert not result.accepted and "agent" in (result.reason or "")
    assert core.send_message("sess_a", "   ").reason == "empty message"
    with pytest.raises(c.SessionNotFound):
        core.send_message("ghost", "hi")


def test_interrupt_uses_the_host_verb(core: Any, env: SimpleNamespace) -> None:
    assert core.interrupt("sess_a") is True
    assert env.gw.interrupted == ["sess_a"]


def test_runtime_controls_follow_the_provider_contract(core: Any, env: SimpleNamespace) -> None:
    """X1: a human-driven ``scigent_host`` session is editable on any provider that offers a model
    choice, and the picker vocabulary is the worker provider's, served through the host view."""
    from scigent.model.runtime_controls import ui_efforts, worker_models

    rc = core.get_runtime_controls("sess_a")
    assert rc.models == worker_models(env.cfg) and rc.efforts == ui_efforts(env.cfg)
    assert rc.host_model in rc.models and rc.host_effort in rc.efforts
    assert rc.editable is True
    with pytest.raises(c.CoreError):
        core.set_runtime_controls("sess_a", {"bogus": 1})
    with pytest.raises(c.CoreError, match="Invalid runtime controls"):
        core.set_runtime_controls("sess_a", {"host_model": "grok-4.6"})  # a removed vendor's model


def test_controls_from_view_falls_back_to_the_contract_vocabulary() -> None:
    from scigent.platforms.qt.core.real_core import RealCore

    eff = {"host_model": "m1", "specialist_model": "m1", "host_effort": "low", "specialist_effort": "low"}
    served = RealCore._controls_from_view(
        None, {"effective": eff, "models": ["m1", "m2"], "efforts": ["low"]}, editable=True
    )  # type: ignore[arg-type]
    assert served.models == ("m1", "m2") and served.efforts == ("low",)
    bare = RealCore._controls_from_view(None, {"effective": eff}, editable=False)  # type: ignore[arg-type]
    assert bare.models == c.MODELS and bare.efforts == c.EFFORTS and bare.editable is False


def test_slash_commands_and_no_ask_user_surface(core: Any, env: SimpleNamespace) -> None:
    names = {s.name for s in core.list_slash_commands()}
    assert "workflow" not in names  # the workflow overlay is gone (LEDGER_ONLY.md D1)
    # ask_user is gone with the brief (D2): the model asks in plain chat; no picker seam remains.
    assert not hasattr(core, "pending_question") and not hasattr(core, "answer_ask_user")
    assert core.turn_status("sess_a").state == "idle"


def test_children_tree_and_live_refresh(core: Any, env: SimpleNamespace, recorder: Any, qtbot: Any) -> None:
    env.gw.add_session("child_1", None, spawn_kind="delegate", parent_session_id="sess_a")
    env.gw.add_session("grand_1", None, spawn_kind="delegate", parent_session_id="child_1")
    delegate = {
        "kind": "delegate",
        "id": "child_1",
        "parent_session_id": "sess_a",
        "status": "active",
        "exit_reason": None,
        "active_agent_id": "analyst",
        "started_at": "2026-12-01 10:01:00",
        "delegate_runtime": {"fanout_id": "fan_1"},
        "current_span": "fit_model",
        "live_status": "running",
        "last_message_content": "Fitting…",
    }
    grand = {
        **delegate,
        "id": "grand_1",
        "parent_session_id": "child_1",
        "delegate_runtime": None,
        "current_span": None,
        "live_status": None,
    }
    env.gw.activity = {"sess_a": [delegate], "child_1": [grand]}
    real_progress = env.db.ledger_unit_progress
    env.db.ledger_unit_progress = lambda sid: (1, 3) if sid == "child_1" else real_progress(sid)
    tree = core.list_children("sess_a")
    assert [(ch.id, ch.parent_id, ch.depth) for ch in tree] == [("child_1", "sess_a", 1), ("grand_1", "child_1", 2)]
    assert tree[0].status == "running" and tree[0].fanout_id == "fan_1" and tree[0].cost_usd == 0.25
    # the child session's open contract unit: n/m from StateDB.ledger_unit_progress
    assert (tree[0].contract_met, tree[0].contract_total) == (1, 3)
    assert (tree[1].contract_met, tree[1].contract_total) == (0, 0)
    assert tree[0].last_message_preview == "Fitting…"

    # The child finishes: the poller (watching a non-terminal tree) posts childFinished.
    env.gw.activity["sess_a"] = [
        {
            **delegate,
            "status": "completed",
            "exit_reason": "completed",
            "live_status": None,
            "current_span": None,
            "ended_at": "2026-12-01 10:05:00",
        }
    ]
    _wait_until(qtbot, lambda: any(a[1].id == "child_1" for a in recorder.named("childFinished")))
    finished = next(a[1] for a in recorder.named("childFinished") if a[1].id == "child_1")
    assert finished.status == "completed" and finished.finished_at

    # A finished child is not re-stopped, and there is no resume.
    assert core.stop_child("child_1") is False and not hasattr(core, "resume_child")
    assert "child_1" not in env.gw.interrupted
    page = core.load_child_transcript("child_1")
    assert page.items == ()


def _ledger_artifact(env: SimpleNamespace, sid: str, title: str, detail: str, source_kind: str = "file") -> Any:
    from scigent.state.session_ledger import LedgerNodeCreate

    req = LedgerNodeCreate(kind="artifact", title=title, detail=detail, source_kind=source_kind, source_ref=None)
    return env.db.add_ledger_node(sid, req)


def test_workspace_files_ledger_and_artifacts(core: Any, env: SimpleNamespace) -> None:
    from scigent.artifacts import artifacts_dir
    from scigent.state.sessions import ensure_session_home

    root = artifacts_dir(ensure_session_home("sess_a", config=env.cfg))
    (root / "data").mkdir()
    (root / "data" / "results.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (root / "fit.py").write_bytes(b"print(1)\n")
    (root / "fig.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    (root / "notes").mkdir()
    (root / "notes" / "summary.html").write_text("<p>x</p>", encoding="utf-8")

    entries = core.list_files("sess_a")
    assert [e.name for e in entries][:2] == ["data", "notes"] and entries[0].is_dir
    assert {e.kind for e in entries if not e.is_dir} >= {"code", "image"}
    assert [e.path for e in core.list_files("sess_a", "data")] == ["data/results.csv"]
    assert [e.path for e in core.search_files("sess_a", "fit")] == ["fit.py"]

    code = core.read_file("sess_a", "fit.py")
    assert code.kind == "code" and code.language == "python" and code.text == "print(1)\n"
    img = core.read_file("sess_a", "fig.png")
    assert img.kind == "image" and img.data and img.data.startswith(b"\x89PNG")
    with pytest.raises(c.CoreError):
        core.read_file("sess_a", "../../etc/passwd")
    assert core.file_path("sess_a", "fit.py") == (root / "fit.py").resolve()
    assert core.file_path("sess_a", "../outside") is None

    for gone in ("get_brief", "get_memo", "save_memo", "list_reports", "render_report"):
        assert not hasattr(core, gone), gone
    ledger = core.get_ledger("sess_a")
    assert ledger.nodes == () and ledger.revision == 0 and ledger.forkable  # every session has a ledger
    assert core.list_artifacts("sess_a") == []

    # Artifacts = non-superseded ledger ``artifact`` nodes whose detail line 1 is inside the workspace,
    # whatever wrote them (the turn-end scan's relative path, an agent's absolute path), in seq order.
    fig = _ledger_artifact(env, "sess_a", "fig.png", "fig.png")
    table = _ledger_artifact(env, "sess_a", "Results", f"{root / 'data' / 'results.csv'}\nthe raw table", "turn")
    _ledger_artifact(env, "sess_a", "Elsewhere", str(env.tmp / "outside.png"), "turn")  # outside: not a file to show
    _ledger_artifact(env, "sess_a", "Escape", "../../etc/passwd")
    _ledger_artifact(env, "sess_a", "No path", "")
    old = _ledger_artifact(env, "sess_a", "Old figure", "fit.py")
    env.db.update_ledger_node("sess_a", old.node_id, status="superseded")
    arts = core.list_artifacts("sess_a")
    assert [(a.ref, a.label, a.path, a.kind) for a in arts] == [
        (fig.node_id, "fig.png", "fig.png", "image"),
        (table.node_id, "Results", "data/results.csv", "text"),
    ]
    with pytest.raises(c.SessionNotFound):
        core.list_files("ghost")


def test_start_failure_is_a_core_error_and_cleans_up(env: SimpleNamespace, hub: Any) -> None:
    from scigent.platforms.qt.core.real_core import RealCore

    def boom(_cfg: Any) -> Any:
        raise RuntimeError("database unreachable")

    rc = RealCore(config=env.cfg, gateway_factory=boom, install_job=False, prime_docling=False)
    with pytest.raises(c.CoreError, match="database unreachable"):
        rc.start(hub)
    rc.shutdown()  # no-op after a failed start


@contextmanager
def _noop() -> Any:
    yield


def test_stop_child_uses_the_subagent_stop(core: Any, env: SimpleNamespace, monkeypatch: Any) -> None:
    from scigent.delegation import fanout

    stopped: list[str] = []
    monkeypatch.setattr(fanout, "stop_child", lambda sid: stopped.append(sid) or True)
    env.gw.add_session("child_1", None, spawn_kind="delegate", parent_session_id="sess_a")
    env.gw.activity = {
        "sess_a": [
            {
                "kind": "delegate",
                "id": "child_1",
                "parent_session_id": "sess_a",
                "status": "active",
                "exit_reason": None,
                "active_agent_id": "analyst",
                "started_at": "2026-12-01 10:01:00",
                "delegate_runtime": None,
                "current_span": "fit_model",
                "live_status": "running",
            }
        ]
    }
    (child,) = core.list_children("sess_a")
    assert child.can_stop and not child.terminal
    assert core.stop_child("child_1") is True
    assert stopped == ["child_1"] and env.gw.interrupted == []

    # Not a delegated child (a host, or unknown): refused like a foreign session, nothing stopped.
    with pytest.raises(c.SessionNotFound):
        core.stop_child("sess_a")
    with pytest.raises(c.SessionNotFound):
        core.stop_child("nope")
    # A delegate whose root host is not the caller's is refused too.
    env.gw.add_session("foreign_child", None, spawn_kind="delegate", parent_session_id="foreign_host")
    with pytest.raises(c.SessionNotFound):
        core.stop_child("foreign_child")
    assert stopped == ["child_1"]


def test_relay_to_child_goes_through_the_parent(core: Any, env: SimpleNamespace, monkeypatch: Any) -> None:
    from scigent.delegation import fanout

    asks: list[tuple[str, str, bool]] = []

    def relay(sid: str, text: str, send_to_host: Any) -> bool:
        asks.append((sid, text, send_to_host("sess_a", f"relay to {sid}: {text}")))
        return True

    monkeypatch.setattr(fanout, "relay_to_child", relay)
    env.gw.add_session("child_1", None, spawn_kind="delegate", parent_session_id="sess_a")
    assert core.relay_to_child("child_1", "  ") is False and asks == []
    assert core.relay_to_child("child_1", " Also look up golgi. ") is True
    assert asks == [("child_1", "Also look up golgi.", True)]
    with pytest.raises(c.SessionNotFound):
        core.relay_to_child("sess_a", "hi")
    monkeypatch.setattr(fanout, "relay_to_child", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(c.CoreError):
        core.relay_to_child("child_1", "hi")


def test_fanout_frames_on_the_updates_hub_reach_the_tree(
    env: SimpleNamespace, hub: Any, recorder: Any, qtbot: Any
) -> None:
    """The fan-out sink publishes live child PATCHes ONLY on ``delegation.updates_hub`` (plan §3.3)."""
    from scigent.delegation import updates_hub as updates
    from scigent.platforms.qt.core.real_core import RealCore

    before = updates.subscriber_count()
    rc = RealCore(
        config=env.cfg, gateway_factory=lambda _cfg: env.gw, install_job=False, prime_docling=False, poll_interval_s=30
    )
    with qtbot.waitSignal(hub.coreStatusChanged, timeout=WAIT_MS, check_params_cb=lambda s: s.state == "ready"):
        threading.Thread(target=rc.start, args=(hub,), daemon=True).start()
    try:
        assert updates.subscriber_count() == before + 1  # a subscriber exists, so the sink publishes
        env.gw.add_session("fan_child", None, spawn_kind="delegate", parent_session_id="sess_a")
        assert rc.list_children("sess_a") == []  # the panel is watching an empty tree
        env.gw.activity = {
            "sess_a": [
                {
                    "kind": "delegate",
                    "id": "fan_child",
                    "parent_session_id": "sess_a",
                    "status": "active",
                    "exit_reason": None,
                    "active_agent_id": "analyst",
                    "started_at": "2026-12-01 10:01:00",
                    "delegate_runtime": {"fanout_id": "fan_9", "fanout_state": "dispatched"},
                    "current_span": None,
                    "live_status": "running",
                }
            ]
        }
        event = {
            "type": "session.child_session.updated",
            "conversation_id": "sess_a",
            "child_session_id": "fan_child",
            "child": {"busy": True, "last_message_preview": "Reading papers"},
        }
        frame = updates.child_event_frame(host_session_id="sess_a", child_session_id="fan_child", event=event)
        assert updates.publish(frame, owner="local") >= 1
        _wait_until(qtbot, lambda: any(a[1].child_id == "fan_child" for a in recorder.named("childProgress")))
        prog = next(a for a in recorder.named("childProgress") if a[1].child_id == "fan_child")
        assert prog[0] == "sess_a" and prog[1].message == "Reading papers"
        # The frame marks the host dirty: the tree row arrives long before the 30 s poll.
        _wait_until(qtbot, lambda: any(a[1].id == "fan_child" for a in recorder.named("childUpserted")), timeout=5000)
        row = next(a[1] for a in recorder.named("childUpserted") if a[1].id == "fan_child")
        assert row.fanout_id == "fan_9" and row.status == "launching"  # shared rule: dispatched is still launching
    finally:
        rc.shutdown()
    assert updates.subscriber_count() == before


# ================================================================================================ fixer regressions


def test_switching_into_a_streaming_session_shows_live_text_then_reconciles(
    core: Any, env: SimpleNamespace, hub: Any, recorder: Any, qtbot: Any
) -> None:
    """Opening a session mid-turn: the page carries the open live segment, later deltas reach the view,
    and the turn-end reset swaps the live rows for the persisted ones in place."""
    from PySide6.QtWidgets import QApplication

    from scigent.platforms.qt.chat.transcript import TranscriptView

    env.gw.release_turn.clear()
    assert core.send_message("sess_a", "Hello scigent").accepted
    _wait_until(qtbot, lambda: any(a[-1] == "Hello " for a in recorder.named("transcriptDelta")))
    page = core.load_transcript("sess_a")
    live = [i for i in page.items if c.is_live_item_id(i.id)]
    assert live and isinstance(live[-1], c.AssistantText) and live[-1].text == "Hello " and live[-1].streaming

    view = TranscriptView(core, hub)
    view.lightbox_enabled = False
    view.resize(600, 400)
    view.show()
    qtbot.addWidget(view)
    view.set_session("sess_a")
    _wait_until(qtbot, lambda: not view.loading)
    live_id = live[-1].id
    _wait_until(qtbot, lambda: view.model_.row_for_id(live_id) is not None)
    assert view.model_.row_for_id(live_id).item.text == "Hello "
    env.gw.release_turn.set()  # the kernel streams "there." and finishes
    _wait_until(qtbot, lambda: recorder.named("transcriptReset"))
    _wait_until(
        qtbot,
        lambda: (
            not any(c.is_live_item_id(r.key) for r in view.model_.rows())
            and any(isinstance(r.item, c.AssistantText) and r.item.text == "Hello there." for r in view.model_.rows())
        ),
    )
    QApplication.processEvents()
    texts = [r.item.text for r in view.model_.rows() if isinstance(r.item, c.AssistantText)]
    assert texts == ["Hello there."]  # exact: no duplicated delta, no lingering live copy


def test_shutdown_during_a_slow_boot_cancels_it_and_still_releases_the_gateway(
    env: SimpleNamespace, hub: Any, recorder: Any, qtbot: Any
) -> None:
    from scigent.platforms.qt.core.real_core import RealCore

    entered = threading.Event()
    proceed = threading.Event()

    def slow_factory(_cfg: Any) -> Any:
        entered.set()
        proceed.wait(10)  # alembic / gateway construction still running when the user quits
        return env.gw

    rc = RealCore(config=env.cfg, gateway_factory=slow_factory, install_job=False, prime_docling=False)
    errors: list[BaseException] = []

    def start() -> None:
        try:
            rc.start(hub)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=start, daemon=True)
    t.start()
    assert entered.wait(10)
    stopper = threading.Thread(target=rc.shutdown, daemon=True)
    stopper.start()
    time.sleep(0.2)
    proceed.set()  # the factory returns; the boot must notice the cancel at its next stage
    stopper.join(30)
    t.join(30)
    assert not stopper.is_alive() and not t.is_alive()
    assert errors and isinstance(errors[0], c.CoreError) and "cancelled" in str(errors[0])
    assert env.gw.exited  # the entered gateway was left again (no orphaned supervisor / DB pool)
    assert not rc._loop.running  # noqa: SLF001
    states = [a[0].state for a in recorder.named("coreStatusChanged")]
    assert "ready" not in states
    rc.shutdown()  # idempotent


def test_shutdown_after_database_loss_skips_the_sweep(core: Any, env: SimpleNamespace) -> None:
    core.mark_database_lost()
    core.shutdown()
    assert env.gw.shutdown_calls == 0 and env.gw.exited


def test_rail_failures_report_degraded_then_recover(core: Any, env: SimpleNamespace, recorder: Any, qtbot: Any) -> None:
    real = env.gw.recent_sessions

    def broken(**_kw: Any) -> list[dict]:
        raise RuntimeError("connection refused")

    env.gw.recent_sessions = broken  # type: ignore[method-assign]
    _wait_until(qtbot, lambda: any(a[0].state == "degraded" for a in recorder.named("coreStatusChanged")))
    degraded = next(a[0] for a in recorder.named("coreStatusChanged") if a[0].state == "degraded")
    assert "Database unreachable" in degraded.message
    env.gw.recent_sessions = real  # type: ignore[method-assign]
    _wait_until(qtbot, lambda: [a[0].state for a in recorder.named("coreStatusChanged")][-1] == "ready")


def test_usage_snapshot_reports_sessions_and_capacity(core: Any) -> None:
    snap = core.usage_snapshot(["sess_a"])
    assert snap is not None and [u.session_id for u in snap.sessions] == ["sess_a"]
    assert snap.capacity is not None and snap.capacity.capacity_mb >= 0


# ------------------------------------------------------------------------------ session ledger
def test_ledger_read_add_status_and_fork(core: Any, env: SimpleNamespace, recorder: Any, qtbot: Any) -> None:
    """get_ledger / add_ledger_node / set_ledger_node_status / fork_from_ledger_node over the StateDB +
    gateway seams (SESSION_LEDGER.md sections 2 and 6)."""
    env.gw.rows["sess_a"] = [
        {"id": 7, "role": "user", "turn_id": 1, "content": "Fit the curve", "ingress_text": "Fit the curve"},
        {"id": 8, "role": "assistant", "turn_id": 1, "content": "Done."},
        {"id": 9, "role": "user", "turn_id": 2, "content": "Now plot it", "ingress_text": "Now plot it"},
        {"id": 10, "role": "user", "turn_id": 2, "content": [{"type": "tool_result"}]},
    ]
    # A root user note anchors at the newest HUMAN message (tool-result user rows are skipped).
    goal = core.add_ledger_node("sess_a", title="  Plot   the fit ", detail="as PNG", kind="goal")
    assert (goal.title, goal.kind, goal.source_kind, goal.source_ref) == ("Plot the fit", "goal", "user", None)
    assert (goal.session_id, goal.turn_id, goal.message_id) == ("sess_a", 2, 9)
    qtbot.waitUntil(lambda: ("sess_a", "ledger") in recorder.named("workspaceChanged"), timeout=WAIT_MS)
    # A child inherits its parent's anchor.
    note = core.add_ledger_node("sess_a", title="Use log axis", parent_id=goal.node_id)
    assert note.parent_id == goal.node_id and (note.turn_id, note.message_id) == (2, 9)
    with pytest.raises(c.CoreError):
        core.add_ledger_node("sess_a", title="orphan", parent_id="ffffffffff")
    with pytest.raises(c.CoreError):
        core.add_ledger_node("sess_a", title="x", kind="bogus")
    with pytest.raises(c.CoreError):
        core.add_ledger_node("sess_a", title="x", kind="group")  # only the fold pass mints groups

    ledger = core.get_ledger("sess_a")
    assert [n.node_id for n in ledger.nodes] == [goal.node_id, note.node_id]
    assert ledger.revision == 2 and ledger.total == 2 and ledger.active_total == 2 and ledger.forkable
    assert core.get_ledger_node("sess_a", note.node_id) == ledger.nodes[1]
    assert core.get_ledger_node("sess_a", "0123456789") is None

    done = core.set_ledger_node_status("sess_a", note.node_id, "resolved")
    assert done.status == "resolved" and core.get_ledger("sess_a").active_total == 1
    with pytest.raises(c.CoreError):
        core.set_ledger_node_status("sess_a", note.node_id, "superseded")  # the agent's, not the user's

    new_sid = core.fork_from_ledger_node("sess_a", goal.node_id)
    assert env.gw.branched == [("sess_a", goal.node_id, new_sid)]
    qtbot.waitUntil(lambda: any(a[0].id == new_sid for a in recorder.named("sessionUpserted")), timeout=WAIT_MS)
    with pytest.raises(c.CoreError, match="Could not fork"):
        core.fork_from_ledger_node("sess_a", "0123456789")

    # A delegated worker's ledger is readable but not forkable.
    env.gw.add_session("child_9", None, spawn_kind="delegate", parent_session_id="sess_a")
    child = core.get_ledger("child_9")
    assert child.nodes == () and not child.forkable and child.fork_block_reason
    with pytest.raises(c.SessionNotFound):
        core.get_ledger("ghost")


def test_ledger_refreshes_mid_turn_on_tool_output_and_revision_poll(
    core: Any, env: SimpleNamespace, hub: Any, recorder: Any, qtbot: Any
) -> None:
    """A ledger write DURING a turn (agent tool / recorder / fold pass) reaches the graph before
    the turn ends: a completed tool call posts a ledger refresh, and the poller watches
    ``sessions.ledger_revision`` of the active session while its turn runs."""
    tr = core._translator  # noqa: SLF001
    tr.publish("sess_a", "session.status", {"status": "running"})
    tr.publish("sess_a", "response.created", {"response": {"id": "resp_1"}})
    recorder.clear()
    tr.publish(
        "sess_a",
        "response.output_item.done",
        {"item": {"type": "function_call", "call_id": "c1", "name": "ledger", "arguments": "{}"}},
    )
    tr.publish(
        "sess_a",
        "response.output_item.done",
        {"item": {"type": "function_call_output", "call_id": "c1", "output": "{}"}},
    )
    _wait_until(qtbot, lambda: ("sess_a", "ledger") in recorder.named("workspaceChanged"))
    assert tr.turn_status("sess_a").state == "running"  # before any turn end

    hub.set_active_session("sess_a")
    _wait_until(qtbot, lambda: "sess_a" in core._ledger_revisions)  # noqa: SLF001 - poll baseline
    recorder.clear()
    env.gw.db.ledger_rev["sess_a"] = env.gw.db.ledger_rev.get("sess_a", 0) + 3  # a write no event announced
    core._wake.set()  # noqa: SLF001 - skip the poll interval
    _wait_until(qtbot, lambda: ("sess_a", "ledger") in recorder.named("workspaceChanged"))


def test_ledger_revision_poll_also_runs_while_the_active_session_is_idle(
    core: Any, env: SimpleNamespace, hub: Any, recorder: Any, qtbot: Any
) -> None:
    """Ledger v2: the async contract check writes verdicts AFTER the turn ended, with no wire event;
    the revision poll still refreshes the active session's drawer while it is idle."""
    tr = core._translator  # noqa: SLF001
    tr.publish("sess_a", "session.status", {"status": "idle"})
    assert getattr(tr.turn_status("sess_a"), "state", "idle") != "running"
    hub.set_active_session("sess_a")
    _wait_until(qtbot, lambda: "sess_a" in core._ledger_revisions)  # noqa: SLF001 - poll baseline
    recorder.clear()
    env.gw.db.ledger_rev["sess_a"] = env.gw.db.ledger_rev.get("sess_a", 0) + 1  # a verdict append
    core._wake.set()  # noqa: SLF001 - skip the poll interval
    _wait_until(qtbot, lambda: ("sess_a", "ledger") in recorder.named("workspaceChanged"))
    # an unchanged revision posts nothing
    recorder.clear()
    core._wake.set()  # noqa: SLF001
    _wait_until(qtbot, lambda: core._ledger_revisions.get("sess_a") == env.gw.db.ledger_rev["sess_a"])  # noqa: SLF001
    qtbot.wait(400)
    assert ("sess_a", "ledger") not in recorder.named("workspaceChanged")


def test_ledger_projects_fold_groups_and_their_ordered_members(core: Any, env: SimpleNamespace) -> None:
    """A stored fold group (``StateDB.apply_ledger_folds`` shape) reaches the Qt ``Ledger`` with its
    members: the top level shows the group, ``members`` lists the folded steps in seq order."""
    from scigent.state.session_ledger import LedgerAnchor, LedgerNode

    def node(seq: int, **kw: Any) -> LedgerNode:
        return LedgerNode(
            node_id=f"{seq:010x}",
            kind=kw.pop("kind", "result"),
            title=kw.pop("title", f"step {seq}"),
            source_kind=kw.pop("source_kind", "tool"),
            anchor=LedgerAnchor(session_id="sess_a", turn_id=1, message_id=seq),
            created_at="2026-12-01T10:00:00+00:00",
            updated_at="2026-12-01T10:00:00+00:00",
            seq=seq,
            **kw,
        )

    goal = node(1, kind="goal", source_kind="user", title="Fit it")
    group_id = f"{9:010x}"
    # turn results under an era fold stay graph-visible (a tool-step leaf fold is hidden in v2)
    members = [node(i, parent_id=goal.node_id, folded_into=group_id, source_kind="turn") for i in (2, 3, 4)]
    recent = node(5, parent_id=goal.node_id, source_kind="turn")
    tool = node(6, parent_id=goal.node_id)  # a legacy tool node: data only
    group = node(
        9,
        parent_id=goal.node_id,
        kind="group",
        source_kind="fold",
        source_ref=f"fold:era:{members[0].node_id}",
        title="3 results",
    )
    env.db.ledger["sess_a"] = [goal, *members, recent, tool, group]
    env.db.ledger_rev["sess_a"] = 6
    ledger = core.get_ledger("sess_a")
    assert [n.node_id for n in ledger.top_level()] == [goal.node_id, group_id, recent.node_id]
    assert [n.node_id for n in ledger.members(group_id)] == [m.node_id for m in members]
    assert ledger.folded_count(group_id) == 3 and ledger.node(group_id).source_kind == "fold"
    assert ledger.node(tool.node_id) is not None and not ledger.graph_visible(ledger.node(tool.node_id))


def test_ledger_projects_units_with_their_verdicts(core: Any, env: SimpleNamespace) -> None:
    """Ledger v2 through RealCore: a closed unit's criteria carry their newest verdict (reason = the
    verdict's detail), the unit and its contract the aggregate; the unit collapses at the top level."""
    from scigent.state.session_ledger import LedgerAnchor, LedgerNode

    def node(seq: int, kind: str, **kw: Any) -> LedgerNode:
        return LedgerNode(
            node_id=f"{seq:010x}",
            kind=kind,
            title=kw.pop("title", f"{kind} {seq}"),
            source_kind=kw.pop("source_kind", "envelope"),
            anchor=LedgerAnchor(session_id="sess_a", turn_id=1, message_id=seq),
            created_at="2026-12-01T10:00:00+00:00",
            updated_at="2026-12-01T10:00:00+00:00",
            seq=seq,
            **kw,
        )

    unit_id, contract_id = f"{20:010x}", f"{1:010x}"
    rows = [
        node(1, "contract", status="resolved", folded_into=unit_id),
        node(2, "criteria", parent_id=contract_id),
        node(3, "criterion", parent_id=f"{2:010x}"),
        node(4, "criterion", parent_id=f"{2:010x}"),
        node(5, "verdict", parent_id=f"{3:010x}", title="met", source_kind="check", detail="tests pass"),
        node(20, "unit", source_kind="fold", source_ref=f"unit:{contract_id}"),
    ]
    env.db.ledger["sess_a"] = rows
    env.db.ledger_rev["sess_a"] = 7
    ledger = core.get_ledger("sess_a")
    met, pending = ledger.node(f"{3:010x}"), ledger.node(f"{4:010x}")
    assert (met.verdict, met.verdict_reason) == ("met", "tests pass")
    assert (pending.verdict, pending.verdict_reason) == ("pending", "")
    assert ledger.node(unit_id).verdict == ledger.node(contract_id).verdict == "pending"
    assert ledger.node(f"{5:010x}").verdict is None
    assert [n.node_id for n in ledger.top_level()] == [unit_id]
    assert ledger.unit_tally(unit_id) == (1, 0, 0, 1)


# ------------------------------------------------------------------------------ scripted host seam
class ScriptedHost:
    """A ``SessionHost`` stand-in: records calls, refuses on demand (pins RealCore's own mapping)."""

    def __init__(self, gateway: Any, config: Any, publisher: Any) -> None:
        self.gateway, self.config, self.publisher = gateway, config, publisher
        self.loop: Any = None
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.refuse: dict[str, BaseException] = {}
        self.closed = False

    def _hit(self, name: str, *args: Any) -> None:
        self.calls.append((name, args))
        exc = self.refuse.get(name)
        if exc is not None:
            raise exc

    async def start(self) -> None:
        import asyncio

        self.loop = asyncio.get_running_loop()
        self.calls.append(("start", ()))

    async def close(self) -> None:
        self.closed = True
        self.calls.append(("close", ()))

    def is_child_streaming(self, sid: str) -> bool:
        return sid == "streaming_child"

    def list_sessions(self, *, limit: int = 50, include_archived: bool = False) -> dict:
        self._hit("list_sessions", limit, include_archived)
        return {"object": "list", "data": [], "has_more": False, "first_id": None, "last_id": None}

    def update_session(self, sid: str, body: Any) -> dict:
        self._hit("update_session", sid, body)
        return {"id": sid, "title": body.title}

    def list_items(self, sid: str, **kw: Any) -> dict:
        self._hit("list_items", sid, kw)
        return {"object": "list", "data": [], "has_more": False}

    def runtime_controls_view(self, sid: str) -> dict:
        self._hit("runtime_controls_view", sid)
        eff = {"host_model": c.MODELS[0], "specialist_model": c.MODELS[0], "host_effort": "high"}
        return {"effective": {**eff, "specialist_effort": "medium"}}

    def runtime_controls_editable(self, sid: str) -> bool:
        self._hit("runtime_controls_editable", sid)
        return True

    def visible_skills(self) -> list[dict]:
        self._hit("visible_skills")
        return [{"name": "plot", "description": "Plot things"}]

    async def post_event(self, sid: str, ev: Any) -> dict:
        self._hit("post_event", sid, ev.type)
        return {"queued": True, "signalled": True}


@pytest.fixture
def scripted(env: SimpleNamespace, hub: Any, qtbot: Any) -> Any:
    from scigent.platforms.qt.core.real_core import RealCore

    made: list[ScriptedHost] = []

    def factory(gw: Any, cfg: Any, publisher: Any) -> ScriptedHost:
        made.append(ScriptedHost(gw, cfg, publisher))
        return made[-1]

    rc = RealCore(
        config=env.cfg,
        gateway_factory=lambda _cfg: env.gw,
        session_host_factory=factory,
        install_job=False,
        prime_docling=False,
        poll_interval_s=30,
    )
    with qtbot.waitSignal(hub.coreStatusChanged, timeout=WAIT_MS, check_params_cb=lambda s: s.state == "ready"):
        threading.Thread(target=rc.start, args=(hub,), daemon=True).start()
    yield SimpleNamespace(core=rc, host=made[0])
    rc.shutdown()


def test_session_host_factory_gets_the_qt_sink_and_is_started_and_closed(scripted: Any, env: SimpleNamespace) -> None:
    from scigent.platforms.qt.core.sink import QtFrameSink

    host, core = scripted.host, scripted.core
    assert host.gateway is env.gw and host.config is env.cfg and isinstance(host.publisher, QtFrameSink)
    assert host.calls[0] == ("start", ()) and host.loop is core._loop.loop  # noqa: SLF001
    core.shutdown()
    assert host.closed and ("close", ()) in host.calls


def test_host_refusals_map_onto_the_facade_errors(scripted: Any, env: SimpleNamespace) -> None:
    from scigent.session_host import HostRefused, SessionNotOwned

    host, core = scripted.host, scripted.core
    assert [s.name for s in core.list_slash_commands()] == ["plot"]
    assert core.get_runtime_controls("sess_a").editable is True
    assert core.interrupt("sess_a") is True and ("post_event", ("sess_a", "interrupt")) in host.calls

    host.refuse["post_event"] = HostRefused("conflict", "This session is driven by an agent.")
    result = core.send_message("sess_a", "hi")
    assert not result.accepted and result.reason == "This session is driven by an agent."
    with pytest.raises(c.CoreError, match="driven by an agent"):
        core.interrupt("sess_a")
    host.refuse["post_event"] = SessionNotOwned("Session not found")
    with pytest.raises(c.SessionNotFound):
        core.send_message("sess_a", "hi")

    host.refuse["update_session"] = HostRefused("invalid", "Title is too long.")
    with pytest.raises(c.CoreError, match="Title is too long") as info:
        core.rename_session("sess_a", "x")
    assert not isinstance(info.value, c.SessionNotFound)
    host.refuse["list_items"] = SessionNotOwned("Session not found")
    with pytest.raises(c.SessionNotFound):
        core.load_transcript("sess_a")
    host.refuse["runtime_controls_view"] = HostRefused("conflict", "invalid_stored_runtime_controls")
    with pytest.raises(c.CoreError, match="stored model settings are invalid"):
        core.get_runtime_controls("sess_a")


def test_throttle_mode_is_persisted_and_needs_no_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """T1: the mode lives in the per-user autonomy store (outside SCIGENT_HOME), never a host call.
    Full coverage (inheritance, injection, delegation) is in tests/runtime/test_autonomy*.py."""
    from scigent.platforms.qt.core.real_core import RealCore
    from scigent.runtime import autonomy

    monkeypatch.setenv("SCIGENT_HOME", str(tmp_path / "home"))
    autonomy.install_store(autonomy.ModeStore(tmp_path / "settings" / autonomy.STORE_FILE))
    try:
        core = RealCore()  # never started: the mode store makes no host call
        assert core.get_throttle_mode("sess_a") is c.DEFAULT_THROTTLE_MODE
        assert core.set_throttle_mode("sess_a", 0) is c.ThrottleMode.STEP_BY_STEP
        assert core.get_throttle_mode("unknown") is c.DEFAULT_THROTTLE_MODE  # unknown ids read the default
        assert core.set_throttle_mode("sess_a", c.ThrottleMode.PLAN_FIRST) is c.ThrottleMode.PLAN_FIRST
        for bad in (4, -1, "2", None):
            with pytest.raises(c.CoreError):
                core.set_throttle_mode("sess_a", bad)  # type: ignore[arg-type]
        assert RealCore().get_throttle_mode("sess_a") is c.ThrottleMode.PLAN_FIRST  # persisted
    finally:
        autonomy.install_store(None)


def test_runtime_profiles_follow_the_session_controls(scripted: Any) -> None:
    host, core = scripted.host, scripted.core
    profiles = core.list_runtime_profiles("sess_a")
    assert [p.name for p in profiles] == [p.name for p in c.RUNTIME_PROFILES]
    assert ("runtime_controls_view", ("sess_a",)) in host.calls
    # the scripted host's controls (opus/opus/high/medium) match no profile: the label reads "Custom"
    assert c.match_profile(core.get_runtime_controls("sess_a"), profiles) is None


def test_turn_status_asks_the_host_about_child_streams(scripted: Any, env: SimpleNamespace) -> None:
    env.gw.add_session("streaming_child", None)
    assert scripted.core.turn_status("streaming_child").state == "running"
    assert scripted.core.turn_status("sess_a").state == "idle"


def test_export_share_calls_the_share_export_and_maps_its_errors(
    scripted: Any, env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scigent.share.export as share_export

    seen: list[tuple[Any, ...]] = []

    class Report:
        def summary(self) -> str:
            return "2 paths redacted"

    def fake_export(config: Any, state_db: Any, sid: str, **kw: Any) -> Any:
        seen.append((config, state_db, sid, kw))
        if sid == "ghost":
            raise share_export.ShareExportNotFound("Session not found.")
        if sid == "busy":
            raise share_export.ShareExportBusy("A turn is writing to this session; try again in a moment.")
        return share_export.SessionShareExport(
            filename="scigent-session-abc-2026-12-22.html", html="<!DOCTYPE html><p>hi</p>", report=Report()
        )

    monkeypatch.setattr(share_export, "export_session_share_html", fake_export)
    out = scripted.core.export_share("sess_a")
    assert out == c.ShareExport("scigent-session-abc-2026-12-22.html", "<!DOCTYPE html><p>hi</p>", "2 paths redacted")
    config, state_db, sid, kw = seen[0]
    assert config is env.cfg and state_db is env.db and sid == "sess_a"
    assert kw == {"caller": "local", "include_tool_results": False}
    with pytest.raises(c.SessionNotFound):
        scripted.core.export_share("ghost")
    with pytest.raises(c.CoreError, match="try again in a moment") as info:
        scripted.core.export_share("busy")
    assert not isinstance(info.value, c.SessionNotFound)


def test_real_core_has_no_web_surface() -> None:
    from scigent.platforms.qt.core import real_core

    assert not hasattr(real_core.RealCore, "start_web_server")
    assert not hasattr(real_core, "USER_EMAIL_ENV")
    params = inspect.signature(real_core.RealCore).parameters
    assert "session_host_factory" in params and "web_app_factory" not in params and "authed_email" not in params


def test_provider_usage_rows_worker_provider_first_then_used(monkeypatch: pytest.MonkeyPatch) -> None:
    """X1: the worker provider is always the first row (it carries the plan windows); the others come from
    the ledger only. API-key env vars play no part."""
    from scigent.platforms.qt.core import real_core

    monkeypatch.setenv("OPENAI_API_KEY", "x")
    plan = c.PlanUsage((c.PlanUsageWindow("five_hour", "5-hour", 0.4),))
    tokens = {"anthropic": (10, 100), "claude_code": (5, 50), "deepseek": (7, 70), "openai": (0, 4)}
    rows = real_core._provider_usage_rows("claude_code", plan, tokens)
    assert [(p.key, p.tokens_today, p.tokens_total, p.limit_known) for p in rows] == [
        ("claude", 15, 150, True),
        ("deepseek", 7, 70, False),  # historic ledger rows of any provider stay visible
        ("openai", 0, 4, False),  # nothing today, but used before: still a provider row
    ]
    rows = real_core._provider_usage_rows("mystery_cli", None, {"mystery_cli": (3, 3), "gone": (0, 0)})
    assert [(p.key, p.name, p.short, p.tokens_today, p.ever_used) for p in rows] == [
        ("mystery_cli", "Mystery Cli", "M", 3, True),  # an unknown worker provider is still the first row
    ]
    assert rows[0].windows == ()
    assert real_core._provider_usage_rows(None, plan, {}) == ()


def test_provider_token_totals_today_and_lifetime() -> None:
    """One aggregate pass: per provider ``(since local midnight, lifetime)``; cache reads and delegation
    rows are excluded."""
    import contextlib

    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session

    from scigent.platforms.qt.core import real_core

    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE cost_ledger (id INTEGER PRIMARY KEY, provider TEXT, input_tokens INT, "
                "output_tokens INT, cache_read_tokens INT, cache_create_tokens INT, "
                "created_at TEXT DEFAULT CURRENT_TIMESTAMP)"
            )
        )
        rows = [
            ("claude_code", 10, 5, 1000, 1, None),  # today
            ("claude_code", 100, 0, 0, 0, "2001-01-01 00:00:00"),  # long ago
            ("openai", 7, 0, 0, 0, "2001-01-01 00:00:00"),  # used once, never today
            ("delegation", 999, 0, 0, 0, None),
        ]
        for prov, i, o, cr, cc, at in rows:
            conn.execute(
                text(
                    "INSERT INTO cost_ledger (provider, input_tokens, output_tokens, cache_read_tokens, "
                    "cache_create_tokens, created_at) VALUES (:p, :i, :o, :cr, :cc, COALESCE(:at, CURRENT_TIMESTAMP))"
                ),
                {"p": prov, "i": i, "o": o, "cr": cr, "cc": cc, "at": at},
            )

    class DB:
        @contextlib.contextmanager
        def _session(self):  # noqa: ANN202
            with Session(engine) as session:
                yield session

    assert real_core._provider_token_totals(DB()) == {"claude_code": (16, 116), "openai": (0, 7)}


def test_provider_usage_never_raises(core: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(core), "_state_db", lambda self: (_ for _ in ()).throw(RuntimeError("db down")))
    rows = core.provider_usage()
    assert rows and rows[0].key == "claude"

"""Code-dev plan I8, core side: the Qt contract for code sessions, the wire mapping and RealCore's facade.

No host, no database, no model calls: RealCore runs against monkeypatched seams (host calls, a stub
State DB, the code-dev runtime's buffer read).
"""

from __future__ import annotations

import os
from typing import Any

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="Qt UI tests need PySide6 (the `qt` extra)")

from scigent.code_dev.interfaces import BufferStatus  # noqa: E402
from scigent.platforms.qt import contracts as c  # noqa: E402
from scigent.platforms.qt.core import real_core as rc  # noqa: E402
from scigent.platforms.qt.core import wire  # noqa: E402
from scigent.platforms.qt.core.real_core import RealCore  # noqa: E402
from scigent.platforms.qt.events import POSTABLE_SIGNALS, SIGNAL_SPECS, EventHub  # noqa: E402
from scigent.platforms.qt.fake_core import FakeCore  # noqa: E402

# ------------------------------------------------------------------------------------------- contract


def test_code_persona_matches_the_kernel() -> None:
    from scigent.kernel.host_session import CODE_DEV_AGENT_ID, ROOT_PERSONAS

    assert c.CODE_PERSONA == CODE_DEV_AGENT_ID and c.CODE_PERSONA in ROOT_PERSONAS


def test_facade_names_the_code_dev_methods() -> None:
    for name in ("get_code_dev_status", "set_active_dir", "set_write_root", "create_session"):
        assert name in c.FACADE_METHODS
        assert callable(getattr(FakeCore, name)) and callable(getattr(RealCore, name))


def test_code_dev_signal_is_postable() -> None:
    assert "codeDevStatusChanged" in SIGNAL_SPECS and "codeDevStatusChanged" in POSTABLE_SIGNALS
    assert hasattr(EventHub, "codeDevStatusChanged")


@pytest.mark.parametrize(
    ("kw", "state"),
    [
        ({}, "flushed"),
        ({"pending_regions": 2}, "pending"),
        ({"pending_regions": 2, "failed_regions": 1}, "failed"),
        ({"failed_regions": 1, "dir_missing": True}, "missing"),
    ],
)
def test_status_state(kw: dict[str, Any], state: str) -> None:
    assert c.CodeDevStatus("s", "/w/proj", **kw).state == state


def test_status_label_is_the_last_component() -> None:
    assert c.CodeDevStatus("s", "/w/proj").label == "proj"
    assert c.CodeDevStatus("s", "C:\\w\\proj\\").label == "proj"
    assert c.CodeDevStatus("s", "/").label == "/"


# ------------------------------------------------------------------------------------------- wire


def test_session_list_item_carries_the_directory() -> None:
    row = {"id": "s1", "title": "t", "active_dir": "/w/proj"}
    assert wire.session_list_item_to_summary(row).active_dir == "/w/proj"
    assert wire.session_list_item_to_summary({"id": "s2", "active_dir": None}).active_dir is None


def test_child_label_is_relative_to_the_parent(tmp_path) -> None:
    parent = str(tmp_path)
    sub = os.path.join(parent, "pkg", "sub")
    assert wire.dir_label(sub, parent) == "./pkg/sub"
    assert wire.dir_label(parent, parent) == "."
    assert wire.dir_label(None, parent) is None
    outside = os.path.abspath(os.path.join(parent, os.pardir, "elsewhere"))
    assert wire.dir_label(outside, parent) in (outside, wire.dir_label(outside, None))


def test_child_summary_from_row_maps_the_directory(tmp_path) -> None:
    parent = str(tmp_path)
    row = {
        "id": "child1",
        "kind": "delegate",
        "parent_session_id": "host",
        "active_dir": os.path.join(parent, "sub"),
        "parent_active_dir": parent,
    }
    view = wire.ChildRowView(row=row, summary={"id": "child1", "title": "t"}, durable_status=None)
    child = wire.child_summary_from_row(view, root_id="host", host_id="host", depth=1)
    assert child.active_dir == os.path.join(parent, "sub") and child.active_dir_label == "./sub"


def test_code_dev_status_maps_the_buffer() -> None:
    buf = BufferStatus(root="/w", pending_regions=3, pending_bytes=120, failed_regions=0, last_flush_ts=5.0)
    st = wire.code_dev_status("s", active_dir="/w/proj", write_root="/w/proj", buffer=buf)
    assert (st.root, st.pending_regions, st.pending_bytes, st.last_flush_ts, st.state) == ("/w", 3, 120, 5.0, "pending")
    empty = wire.code_dev_status("s", active_dir="/w/proj", buffer=None, dir_missing=True)
    assert (empty.pending_regions, empty.root, empty.state) == (0, None, "missing")


# ------------------------------------------------------------------------------------------- RealCore


class _Hub:
    def __init__(self) -> None:
        self.posts: list[tuple[str, tuple[Any, ...]]] = []

    def post(self, name: str, *args: Any) -> None:
        self.posts.append((name, args))

    def named(self, name: str) -> list[tuple[Any, ...]]:
        return [a for n, a in self.posts if n == name]


class _StateDB:
    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self.rows = rows
        self.write_roots: list[tuple[str, str]] = []

    def get_session(self, sid: str) -> dict[str, Any] | None:
        return self.rows.get(sid)

    def set_session_write_root(self, sid: str, path: str) -> None:
        from scigent.state.db import SessionDirectoryError

        if path.endswith("widen"):
            raise SessionDirectoryError("outside_parent_scope", {"reason": "write_root_widens", "path": path})
        self.write_roots.append((sid, path))
        self.rows[sid]["write_root"] = path


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch, tmp_path) -> tuple[RealCore, _StateDB, _Hub]:
    proj = str(tmp_path)
    db = _StateDB({"code": {"active_dir": proj, "write_root": proj}, "plain": {"active_dir": None}})
    real = RealCore()
    hub = _Hub()
    real._hub = hub  # type: ignore[assignment]
    monkeypatch.setattr(real, "_require_owned", lambda sid: None)
    monkeypatch.setattr(real, "_state_db", lambda: db)
    monkeypatch.setattr(rc, "_runtime_buffer_status", lambda sid: None)
    return real, db, hub


def test_status_is_none_for_a_plain_session(core) -> None:
    real, _db, _hub = core
    assert real.get_code_dev_status("plain") is None


def test_status_reads_the_row_and_the_runtime(core, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    real, _db, _hub = core
    buf = BufferStatus(root=str(tmp_path), pending_regions=1, pending_bytes=9, failed_regions=0, last_flush_ts=None)
    monkeypatch.setattr(rc, "_runtime_buffer_status", lambda sid: buf)
    st = real.get_code_dev_status("code")
    assert st is not None and st.active_dir == str(tmp_path) and st.state == "pending" and not st.dir_missing


def test_missing_directory_is_reported(core) -> None:
    real, db, _hub = core
    db.rows["code"]["active_dir"] = os.path.join(db.rows["code"]["write_root"], "gone")
    st = real.get_code_dev_status("code")
    assert st is not None and st.state == "missing"


def test_runtime_callback_posts_the_status(core, tmp_path) -> None:
    real, _db, hub = core
    buf = BufferStatus(root=str(tmp_path), pending_regions=0, pending_bytes=0, failed_regions=2, last_flush_ts=1.0)
    real._on_code_dev_status("code", buf)
    real._on_code_dev_status("plain", buf)  # not a code session: nothing to show
    (posted,) = hub.named("codeDevStatusChanged")
    assert posted[0].session_id == "code" and posted[0].state == "failed"


def test_set_write_root_goes_through_the_state_db(core, tmp_path) -> None:
    real, db, hub = core
    sub = tmp_path / "sub"
    sub.mkdir()
    summary = real.set_write_root("code", str(sub))
    assert db.write_roots == [("code", str(sub))] and summary.write_root == str(sub)
    assert hub.named("sessionUpserted") and hub.named("codeDevStatusChanged")[0][0].write_root == str(sub)
    with pytest.raises(c.CoreError, match="inside its parent"):
        real.set_write_root("code", str(tmp_path / "widen"))


def test_set_active_dir_calls_the_host_and_maps_refusals(core, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    real, db, hub = core
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    new_dir = tmp_path / "other"
    new_dir.mkdir()

    def call_host(name: str, *args: Any, **kwargs: Any) -> Any:
        calls.append((name, args, kwargs))
        if args[0].active_dir.endswith("busy"):
            raise c.CoreError("The directory can be changed once the current turn ends.")
        db.rows["code"]["active_dir"] = args[0].active_dir
        return {"id": kwargs["session_id"], "active_dir": args[0].active_dir}

    monkeypatch.setattr(real, "_call_host", call_host)
    summary = real.set_active_dir("code", str(new_dir))
    assert calls[0][0] == "set_active_dir" and calls[0][2] == {"session_id": "code"}
    assert summary.active_dir == str(new_dir)
    assert hub.named("codeDevStatusChanged")[-1][0].active_dir == str(new_dir)
    with pytest.raises(c.CoreError, match="turn ends"):
        real.set_active_dir("code", str(tmp_path / "busy"))
    with pytest.raises(c.CoreError):
        real.set_active_dir("code", "  ")


def test_create_session_passes_persona_and_directory(core, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    real, _db, hub = core
    bodies: list[Any] = []

    def call_host(name: str, body: Any = None, **_kw: Any) -> Any:
        bodies.append((name, body))
        return {"id": "new"}

    monkeypatch.setattr(real, "_call_host", call_host)
    monkeypatch.setattr(real, "_fetch_sessions", lambda **_kw: [])
    real.create_session(persona=c.CODE_PERSONA, active_dir=str(tmp_path))
    name, body = bodies[-1]
    assert name == "create_session" and body.persona == c.CODE_PERSONA and body.active_dir == str(tmp_path)
    real.create_session()
    assert bodies[-1][1] is None  # the plain host session sends no body, as before
    assert len(hub.named("sessionUpserted")) == 2

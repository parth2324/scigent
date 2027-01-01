"""Workstream D UI transport (plan §3.3, WAVE2 I4): fan-out child progress rides the ONE multiplexed
in-process updates channel, ``scigent.delegation.updates_hub`` (the desktop UI subscribes to it);
text goes only to the child page stream. Also the bridge → sink wiring (``state_changed`` / ``beat`` / terminal) and the
``worker_processes`` StateDB API."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from spawn_fanout.spawn_support import FakeDB

from scigent.delegation import updates_hub as hub
from scigent.delegation.fanout_bridge import FanoutBridge
from scigent.delegation.fanout_sink import SessionUpdatesFanoutSink


@pytest.fixture(autouse=True)
def _clean_hub() -> Iterator[None]:
    hub.reset_for_tests()
    yield
    hub.reset_for_tests()


async def test_hub_scopes_by_owner_and_is_thread_safe() -> None:
    mine = hub.subscribe("alice")
    other = hub.subscribe("bob")
    frame = hub.child_event_frame(host_session_id="h", child_session_id="c", event={"x": 1})

    await asyncio.to_thread(hub.publish, frame, owner="alice")  # from a worker thread
    assert await asyncio.wait_for(mine.get(), 2) == frame
    assert other.empty()
    assert hub.publish(frame, owner=None) == 0  # unknown owner: fail closed
    hub.unsubscribe(mine)
    hub.unsubscribe(other)
    assert hub.subscriber_count() == 0 and hub.publish(frame, owner="alice") == 0


async def test_hub_drops_oldest_when_a_client_falls_behind() -> None:
    q = hub.subscribe("local", maxsize=2)
    for k in range(4):
        hub.publish({"k": k}, owner="local")
    await asyncio.sleep(0.05)
    assert [q.get_nowait()["k"] for _ in range(q.qsize())] == [2, 3]


class _Callbacks:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def input_consumed(self, ev: Any) -> None:
        self.calls.append(("consumed", (ev.item_id, ev.turn_id)))

    def stream_delta(self, text: str) -> None:
        self.calls.append(("delta", text))

    def thinking(self, text: str) -> None:
        self.calls.append(("thinking", text))


def _bridge(db: FakeDB, sink: SessionUpdatesFanoutSink, published: list[Any]) -> FanoutBridge:
    return FanoutBridge(
        fanout_id="fo-1", parent_session_id="host", store=db, sink=sink, publish=lambda e: published.append(e) or True
    )


def test_bridge_drives_the_sink_through_the_child_lifecycle() -> None:
    db = FakeDB()
    db.insert_child("c1", "host", "lit")
    frames: list[tuple[dict, str | None]] = []
    cbs = _Callbacks()
    released: list[str] = []
    sink = SessionUpdatesFanoutSink(
        "host",
        store=db,
        publish=lambda frame, owner: frames.append((frame, owner)) or 1,
        open_stream=lambda sid: cbs,
        release_stream=released.append,
    )
    published: list[Any] = []
    bridge = _bridge(db, sink, published)

    child = bridge.register_child(child_session_id="c1", brief_id="b1", persona="lit", brief_row_id=41)
    bridge.mark_queued("b1")
    statuses = [f[0]["event"]["child"]["current_task_status"] for f in frames]
    assert statuses == ["launching", "launching"]
    assert all(owner == "local" for _, owner in frames)
    first = frames[0][0]
    assert first["type"] == "child_event" and first["host_session_id"] == "host" and first["child_session_id"] == "c1"
    assert first["event"]["type"] == "session.child_session.updated" and first["event"]["conversation_id"] == "host"

    # started: the child page stream opens on the pre-minted brief row; the panel leaves "launching".
    bridge._advance(child, "dispatched")
    sink.child_started(child)
    assert cbs.calls == [("consumed", (41, 1))]
    db.merge_delegate_runtime("c1", {"fanout_state": "started"})
    bridge._beat(child, "Read", "starting", call_id="t1")
    bridge._beat(child, "Read", "done", call_id="t1")
    assert frames[-1][0]["event"]["child"] == {"busy": True, "tool": "lit"}
    sink.stream_text(child, "hello")
    sink.stream_thinking(child, "hmm")
    assert cbs.calls[1:] == [("delta", "hello"), ("thinking", "hmm")]

    # terminal: exactly one winner publishes; the stream is released; the panel shows completed.
    assert bridge.finalize_child("c1", "completed", "completion") is True
    assert bridge.finalize_child("c1", "error", "x") is False
    assert released == ["c1"] and len(published) == 1
    last = frames[-1][0]["event"]["child"]
    assert last["current_task_status"] == "completed" and last["busy"] is False


def test_a_relayed_message_lands_in_the_child_transcript_and_tells_the_viewer() -> None:
    db = FakeDB()
    db.insert_child("c1", "host", "lit")
    frames: list[tuple[dict, str | None]] = []
    sink = SessionUpdatesFanoutSink(
        "host", store=db, publish=lambda frame, owner: frames.append((frame, owner)) or 1, open_stream=lambda sid: None
    )
    bridge = _bridge(db, sink, [])
    child = bridge.register_child(child_session_id="c1", brief_id="b1", persona="lit")
    frames.clear()
    bridge.record_relay(child, "Also look up golgi.")
    assert db.messages["c1"][-1] == {"role": "user", "turn_id": 1, "content": "Also look up golgi."}
    assert [f[0]["event"]["child"] for f in frames] == [{"relayed": True}]
    assert frames[0][0]["child_session_id"] == "c1"


def test_muted_fanout_sends_no_beats() -> None:
    db = FakeDB()
    db.insert_child("c1", "host", "lit")
    beats: list[Any] = []

    class Sink(SessionUpdatesFanoutSink):
        def beat(self, *a: Any) -> None:
            beats.append(a)

    bridge = FanoutBridge(
        fanout_id="f", parent_session_id="host", store=db, sink=Sink("host", store=db, publish=lambda *a, **k: 0),
        mute_children=True,
    )
    child = bridge.register_child(child_session_id="c1", brief_id="b1", persona="lit")
    bridge._beat(child, "Read", "starting", call_id="t")
    assert beats == []


# -- worker_processes (WAVE2 §3.3) -------------------------------------------------------------------------


class _Result:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self._rows = rows or []

    def first(self) -> Any:
        return self._rows[0] if self._rows else None

    def mappings(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _Session:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.rows = rows

    def execute(self, stmt: Any, params: dict | None = None) -> _Result:
        self.calls.append((str(stmt), dict(params or {})))
        return _Result(self.rows if self.rows is not None else [(17,)])


def _db(session: _Session, monkeypatch: pytest.MonkeyPatch) -> Any:
    from scigent.state.db import StateDB

    db = StateDB.__new__(StateDB)

    @contextmanager
    def _s() -> Iterator[_Session]:
        yield session

    monkeypatch.setattr(db, "_session", _s)
    return db


def test_worker_process_api(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _Session()
    db = _db(s, monkeypatch)
    rid = db.record_worker_process(
        kind="fanout", session_id="host", sdk_session_id=None, pid=123, create_time=1.5, owner_generation="g1"
    )
    assert rid == 17 and s.calls[0][0].startswith("INSERT INTO worker_processes") and "RETURNING id" in s.calls[0][0]
    assert s.calls[0][1] == {
        "kind": "fanout", "session_id": "host", "sdk_session_id": None, "pid": 123, "create_time": 1.5,
        "owner_generation": "g1",
    }
    with pytest.raises(ValueError):
        db.record_worker_process(kind="x", session_id="h", sdk_session_id=None, pid=1, create_time=0, owner_generation="g")  # type: ignore[arg-type]

    db.update_worker_process(17, state="closed")
    assert "COALESCE(:sdk_session_id, sdk_session_id)" in s.calls[-1][0] and s.calls[-1][1]["state"] == "closed"

    live = _Session(rows=[{"id": 1, "pid": 9, "state": "live"}])
    assert _db(live, monkeypatch).live_worker_processes(exclude_generation="g2") == [{"id": 1, "pid": 9, "state": "live"}]
    assert "owner_generation <> :generation" in live.calls[0][0] and live.calls[0][1] == {"generation": "g2"}


def test_worker_processes_model_matches_migration() -> None:
    import importlib.util
    from pathlib import Path

    import sqlalchemy as sa

    from scigent.state.models import WorkerProcessRow

    table = WorkerProcessRow.__table__
    path = next(Path(__file__).resolve().parents[2].glob("alembic/versions/*_worker_processes.py"))
    spec = importlib.util.spec_from_file_location("wp_rev", path)
    assert spec is not None and spec.loader is not None
    text = path.read_text(encoding="utf-8")
    for col in table.columns:
        assert f'sa.Column("{col.name}"' in text, col.name
    assert {c.name for c in table.columns if not c.nullable} == {
        "id", "kind", "session_id", "pid", "create_time", "owner_generation", "state", "started_at", "updated_at"
    }
    assert isinstance(table.c.create_time.type, sa.Float)
    assert json.dumps([i.name for i in table.indexes]) == '["idx_worker_processes_state_generation"]'


def test_sink_event_name_matches_the_frame_vocabulary_and_is_inert_without_subscribers() -> None:
    from scigent.delegation import fanout_sink
    from scigent.session_host.frames import EVT_CHILD_SESSION_UPDATED

    assert fanout_sink._EVT_CHILD_SESSION_UPDATED == EVT_CHILD_SESSION_UPDATED
    db = FakeDB()
    db.insert_child("c1", "host", "lit")
    reads: list[str] = []
    orig = db.get_session
    db.get_session = lambda sid: reads.append(sid) or orig(sid)  # type: ignore[method-assign]
    sink = SessionUpdatesFanoutSink("host", store=db)
    bridge = FanoutBridge(fanout_id="f", parent_session_id="host", store=db, sink=sink)
    bridge.register_child(child_session_id="c1", brief_id="b1", persona="lit")
    assert hub.subscriber_count() == 0 and reads == []  # no viewer: no frame, no row read

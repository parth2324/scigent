"""Park (throttling plan B.3): bottom-up, model-free checkpoint, paused_* status, no auto-resume.

Runs on the sqlite StateDB harness (``tests/state/ledger_support.py``); the running system is faked
through :class:`scigent.runtime.park.ParkPorts`.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from state.ledger_support import add_session, make_sqlite_state_db

from scigent.runtime import park
from scigent.state.db import SESSION_TERMINAL_STATUSES, StateDB
from scigent.state.session_ledger import LedgerNodeCreate


@pytest.fixture
def db() -> Iterator[StateDB]:
    state_db = make_sqlite_state_db()
    yield state_db
    state_db._engine.dispose()  # type: ignore[attr-defined]


def _add(
    db: StateDB,
    sid: str,
    *,
    parent: str | None = None,
    kind: str | None = "delegate",
    status: str = "active",
    fork_mode: str | None = None,
) -> None:
    add_session(db, sid)
    with db._engine.begin() as conn:  # type: ignore[attr-defined]
        conn.execute(
            sa.text(
                "UPDATE sessions SET parent_session_id = :p, spawn_kind = :k, status = :s, fork_mode = :f "
                "WHERE id = :id"
            ),
            {"p": parent, "k": kind if parent else None, "s": status, "f": fork_mode, "id": sid},
        )


class Ports:
    """Fake running system. ``busy`` sessions become idle when interrupted; ``on_interrupt`` lets a
    test simulate what the substrate's unwind writes."""

    def __init__(self, db: StateDB, busy: set[str] | None = None, on_interrupt: dict[str, str] | None = None) -> None:
        self.db = db
        self.busy = set(busy or ())
        self.on_interrupt = on_interrupt or {}
        self.interrupted: list[str] = []

    def is_busy(self, sid: str) -> bool:
        return sid in self.busy

    def interrupt(self, sid: str, status: str) -> bool:
        self.interrupted.append(sid)
        self.busy.discard(sid)
        stamp = self.on_interrupt.get(sid)
        if stamp in SESSION_TERMINAL_STATUSES:
            self.db.set_session_outcome(sid, status=stamp, exit_reason="stopped_by_unwind")
        elif stamp:
            self.db.set_session_status(sid, stamp)
        return True


def _tree(db: StateDB) -> None:
    #   root ── a ── a1 ── a1x
    #        └─ b
    _add(db, "root", kind=None)
    _add(db, "a", parent="root")
    _add(db, "b", parent="root")
    _add(db, "a1", parent="a")
    _add(db, "a1x", parent="a1")


def test_park_order_is_children_before_parents_at_any_depth(db: StateDB) -> None:
    _tree(db)
    order = park.park_order(db, ["root"])
    assert sorted(order) == ["a", "a1", "a1x", "b", "root"]
    for child, parent in (("a1x", "a1"), ("a1", "a"), ("a", "root"), ("b", "root")):
        assert order.index(child) < order.index(parent)
    # a root that is also a descendant of another root is placed by the tree, once
    order2 = park.park_order(db, ["a1", "root", "a1"])
    assert order2 == order


def test_park_order_skips_independent_forks_and_detaches(db: StateDB) -> None:
    _add(db, "root", kind=None)
    _add(db, "branch", parent="root", kind="fork", fork_mode="branch")
    _add(db, "dfork", parent="root", kind="fork", fork_mode="delegation")
    _add(db, "detached", parent="root", kind="detach")
    assert park.park_order(db, ["root"]) == ["dfork", "root"]


def test_park_tree_parks_bottom_up_with_checkpoints(db: StateDB) -> None:
    _tree(db)
    db.add_ledger_node("a1x", LedgerNodeCreate(kind="goal", title="Fit the model", source_kind="turn"))
    db.add_ledger_node("a1x", LedgerNodeCreate(kind="question", title="Which prior?", source_kind="turn"))
    db.add_ledger_node("a1x", LedgerNodeCreate(kind="result", title="Loaded 3 files", source_kind="tool"))
    ports = Ports(db, busy={"a1x", "root"})
    report = park.park_tree(db, ["root"], reason="quota", ports=ports, resume_after=1_800_000_000.0, grace_s=0)

    assert report.status == park.PAUSED_QUOTA
    assert [r.session_id for r in report.results] == park.park_order(db, ["root"])
    assert set(report.parked) == {"root", "a", "b", "a1", "a1x"}
    assert ports.interrupted == ["a1x", "root"]  # only busy sessions are interrupted, leaf first
    for sid in report.parked:
        assert db.get_session(sid)["status"] == "paused_quota"  # type: ignore[index]

    cp = park.latest_checkpoint(db, "a1x")
    assert cp is not None and cp["resume_after"] == "2027-01-15T08:00:00Z"
    assert "Next step: Fit the model" in cp["detail"]
    assert "- Which prior?" in cp["detail"] and "result: Loaded 3 files" in cp["detail"]
    parent_cp = park.latest_checkpoint(db, "a1")
    assert parent_cp is not None and "a1x" in parent_cp["detail"] and "paused_quota" in parent_cp["detail"]
    node = db.get_ledger_node("a1x", cp["node_id"])
    assert node is not None and node.kind == "note" and node.source_ref == f"park:{report.park_id}"


def test_park_is_idempotent_and_leaves_non_parkable_rows(db: StateDB) -> None:
    _add(db, "root", kind=None)
    _add(db, "done", parent="root", status="completed")
    _add(db, "intr", parent="root", status="interrupted")
    _add(db, "bg", parent="root", status="awaiting_background")
    ports = Ports(db)
    first = park.park_tree(db, ["root"], reason="memory", ports=ports, grace_s=0)
    outcomes = {r.session_id: r.outcome for r in first.results}
    assert outcomes == {"done": "skipped", "intr": "skipped", "bg": "parked", "root": "parked"}
    assert db.get_session("bg")["status"] == "paused_memory"  # type: ignore[index]
    assert db.get_session("done")["status"] == "completed"  # type: ignore[index]
    second = park.park_tree(db, ["root"], reason="memory", ports=ports, grace_s=0)
    assert {r.session_id: r.outcome for r in second.results}["root"] == "already_parked"
    assert len([n for n in db.get_ledger_view("root").nodes if n.title.startswith("Checkpoint")]) == 1


def test_skip_idle_leaves_an_idle_chat_but_parks_its_busy_child(db: StateDB) -> None:
    _add(db, "root", kind=None)
    _add(db, "kid", parent="root")
    _add(db, "bg", parent="root", status="awaiting_background")
    ports = Ports(db, busy={"kid"})
    report = park.park_tree(db, ["root"], reason="quota", ports=ports, grace_s=0, skip_idle=True)
    assert {r.session_id: r.outcome for r in report.results} == {"kid": "parked", "bg": "parked", "root": "idle"}
    assert db.get_session("root")["status"] == "active"  # type: ignore[index]


def test_status_is_written_before_the_interrupt_and_reasserted_over_an_unwind_stamp(db: StateDB) -> None:
    _add(db, "root", kind=None)
    _add(db, "kid", parent="root")
    seen: list[str] = []

    class Spy(Ports):
        def interrupt(self, sid: str, status: str) -> bool:
            seen.append(self.db.get_session(sid)["status"])  # type: ignore[index]
            return super().interrupt(sid, status)

    ports = Spy(db, busy={"kid"}, on_interrupt={"kid": "interrupted"})
    report = park.park_tree(db, ["root"], reason="quota", ports=ports, grace_s=0)
    assert seen == ["paused_quota"]
    assert report.results[0].outcome == "parked"
    assert db.get_session("kid")["status"] == "paused_quota"  # type: ignore[index]


def test_a_terminal_unwind_is_reported_not_hidden(db: StateDB) -> None:
    _add(db, "root", kind=None)
    _add(db, "kid", parent="root")
    ports = Ports(db, busy={"kid"}, on_interrupt={"kid": "stopped"})
    result = park.park_tree(db, ["root"], reason="quota", ports=ports, grace_s=0).results[0]
    assert result.outcome == "ended_during_park" and result.status == "stopped"
    assert result.checkpoint_node_id is not None  # the checkpoint survives for a manual resume


def test_grace_window_is_shared_and_still_busy_is_reported(db: StateDB) -> None:
    _add(db, "root", kind=None)
    _add(db, "k1", parent="root")
    _add(db, "k2", parent="root")
    clock = {"t": 0.0}

    def sleep(s: float) -> None:
        clock["t"] += s

    class Stubborn(Ports):
        def interrupt(self, sid: str, status: str) -> bool:
            self.interrupted.append(sid)
            return True  # signalled, but never unwinds

    ports = Stubborn(db, busy={"k1", "k2"})
    report = park.park_tree(
        db, ["root"], reason="quota", ports=ports, grace_s=5, unwind_s=1, clock=lambda: clock["t"], sleep=sleep
    )
    by = {r.session_id: r for r in report.results}
    assert by["k1"].outcome == "parked" and by["k1"].unwound is False and by["k1"].interrupted
    # one shared 5 s grace + 1 s unwind per busy node, not 5 s per node
    assert clock["t"] == pytest.approx(7.0)


def test_parking_registry_is_set_only_during_the_park(db: StateDB) -> None:
    _add(db, "root", kind=None)
    during: list[str | None] = []

    class Watch(Ports):
        def interrupt(self, sid: str, status: str) -> bool:
            during.append(park.parking(sid))
            return super().interrupt(sid, status)

    park.park_tree(db, ["root"], reason="memory", ports=Watch(db, busy={"root"}), grace_s=0)
    assert during == ["paused_memory"] and park.parking("root") is None


def test_unpark_is_the_only_way_back_and_keeps_the_checkpoint(db: StateDB) -> None:
    _add(db, "root", kind=None)
    park.park_tree(db, ["root"], reason="quota", ports=Ports(db), grace_s=0)
    assert db.get_session("root")["status"] == "paused_quota"  # type: ignore[index]
    assert park.parked_sessions(db, ["root", "nope"]) == {"root": "paused_quota"}
    assert park.unpark(db, "root") is True
    assert db.get_session("root")["status"] == "active"  # type: ignore[index]
    assert park.unpark(db, "root") is False  # not parked any more
    assert park.latest_checkpoint(db, "root") is not None


def test_missing_sessions_and_bad_reasons(db: StateDB) -> None:
    assert park.park_session(db, "ghost", reason="quota", ports=Ports(db)).outcome == "missing"
    with pytest.raises(ValueError):
        park.status_for("disk")  # type: ignore[arg-type]
    assert park.reason_for_status("paused_memory") == "memory"
    assert park.latest_checkpoint(db, "ghost") is None


def test_park_statuses_are_non_terminal() -> None:
    assert not park.PARK_STATUSES & set(SESSION_TERMINAL_STATUSES)


def test_park_request_listener_parks_the_given_order(db: StateDB) -> None:
    _tree(db)
    order = park.park_order(db, ["a"])
    request: Any = type("ParkRequest", (), {"node_ids": tuple(order), "reason": "paused_memory"})()
    ran: list[Any] = []
    listener = park.park_request_listener(db, Ports(db), run=lambda job: ran.append(job()))
    listener(request)
    assert [r.session_id for r in ran[0].results] == order
    assert db.get_session("a")["status"] == "paused_memory"  # type: ignore[index]
    assert db.get_session("root")["status"] == "active"  # type: ignore[index]


def test_gateway_park_ports_route_fanout_children_to_the_supervisor(monkeypatch: pytest.MonkeyPatch) -> None:
    class Sup:
        def __init__(self) -> None:
            self.stopped: list[tuple[str, str]] = []

        def owns_child(self, sid: str) -> bool:
            return sid == "fan-kid"

        def stop_child(self, sid: str, reason: str) -> bool:
            self.stopped.append((sid, reason))
            return True

    class Gw:
        def __init__(self) -> None:
            self.interrupted: list[str] = []

        def is_running(self, sid: str) -> bool:
            return sid == "host"

        def interrupt(self, sid: str) -> bool:
            self.interrupted.append(sid)
            return True

    sup, gw = Sup(), Gw()
    monkeypatch.setattr(park.GatewayParkPorts, "_fanout", staticmethod(lambda: sup))
    ports = park.GatewayParkPorts(gw)
    assert ports.is_busy("host") and ports.is_busy("fan-kid") and not ports.is_busy("other")
    assert ports.interrupt("fan-kid", "paused_quota") and sup.stopped == [("fan-kid", "paused_quota")]
    assert ports.interrupt("host", "paused_quota") and gw.interrupted == ["host"]


def test_governor_default_actions_park_served_trees(db: StateDB, monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.runtime import usage_governor

    _tree(db)

    class Gw:
        running = {"a1x"}

        def served_session_ids(self) -> list[str]:
            return ["root"]

        def is_running(self, sid: str) -> bool:
            return sid in self.running

        def interrupt(self, sid: str) -> bool:
            self.running.discard(sid)
            return True

    monkeypatch.setattr(park.GatewayParkPorts, "_fanout", staticmethod(lambda: None))
    actions = usage_governor.GatewayUsageActions(Gw(), db, grace_s=0.0)
    report = actions.park_all(resume_after=None)
    outcomes = {r.session_id: r.outcome for r in report.results}
    assert outcomes["a1x"] == "parked"
    assert outcomes["root"] == "idle"  # an idle chat is not parked

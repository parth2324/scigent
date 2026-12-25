"""Exactly-once wake (plan §3.3.1, A6): the outbox row is written INSIDE the terminal CAS transaction,
the published event carries that row's id, and the gateway subscriber never writes a second row.

Also pins the wave-2 fixer's other bridge rules: the S5 ``maxTurns`` cap is an iteration-cap exit
(never a clean completion), a fork-mode crash rebuild prices only what B appended after the fork cut,
an in-host (Q-11) child's wake carries no result payload (the CLI already delivered it natively) and
offsets the host's cumulative cost, and a sweep racing a raising CAS still finalizes the child.
"""

from __future__ import annotations

import json
import threading
import types
from pathlib import Path
from typing import Any

import pytest
from fanout_bridge.bridge_support import FakeStore, feed, load_events

from scigent.delegation.child_events import ChildFinishedEvent
from scigent.delegation.fanout_bridge import TURN_LIMIT_EXIT_REASON, FanoutBridge, price_transcript

BRIEFS = ("b0", "b1", "b2", "b3")


def _bridge(store: FakeStore, published: list, *, mode: str = "fresh", publish: Any = None, **kw: Any) -> FanoutBridge:
    def default_publish(event: ChildFinishedEvent) -> bool:
        published.append(event)
        return True

    bridge = FanoutBridge(
        fanout_id="fo-1", parent_session_id="host", store=store, publish=publish or default_publish, mode=mode, **kw
    )
    for b in BRIEFS:
        store.mint(f"child-{b}")
        bridge.register_child(child_session_id=f"child-{b}", brief_id=b, persona="data_specialist")
    return bridge


@pytest.fixture
def events():
    return load_events()


def _upto_first(events, name: str):
    k = next(i for i, e in enumerate(events) if e.name == name)
    return events[:k], events[k:]


def test_outbox_row_is_written_in_the_cas_and_the_event_carries_its_id(events) -> None:
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    feed(bridge, events)
    assert sorted(store.outbox) == [f"child-{b}" for b in BRIEFS]
    by_child = {e.child_session_id: e for e in published}
    for child_id, row in store.outbox.items():
        assert row["terminal_key"] == child_id and row["parent_session_id"] == "host"
        assert by_child[child_id].event_id == row["id"]  # the drain stamps the SAME row
        stored = ChildFinishedEvent.model_validate_json(row["event_json"])
        assert stored.background_task_id == by_child[child_id].background_task_id
        assert stored.exit_reason == by_child[child_id].exit_reason


def test_crash_between_cas_and_publish_still_leaves_the_wake(events) -> None:
    """The process dies after the CAS committed and before the in-RAM publish: the outbox row (the
    durable wake the next drain reads) exists anyway."""
    store = FakeStore()

    def publisher_gone(event: ChildFinishedEvent) -> bool:
        raise RuntimeError("killed between CAS and publish")

    bridge = _bridge(store, [], publish=publisher_gone)
    feed(bridge, events)
    assert sorted(store.outbox) == [f"child-{b}" for b in BRIEFS]
    assert all(store.rows[f"child-{b}"]["status"] != "active" for b in BRIEFS)


def test_process_lost_racing_notification_writes_one_outbox_row_each(events) -> None:
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    started, rest = _upto_first(events, "SubagentStop")
    feed(bridge, started)
    barrier = threading.Barrier(2)

    def sweep() -> None:
        barrier.wait()
        bridge.sweep("fanout_process_lost")

    def stream() -> None:
        barrier.wait()
        feed(bridge, rest)

    threads = [threading.Thread(target=sweep), threading.Thread(target=stream)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(store.outbox) == [f"child-{b}" for b in BRIEFS]
    assert sorted(e.child_session_id for e in published) == [f"child-{b}" for b in BRIEFS]


def test_task_updated_only_gives_terminal_row_and_wake(events) -> None:
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    feed(bridge, [e for e in events if e.name not in ("TaskNotificationMessage", "SubagentStop")])
    assert sorted(store.outbox) == [f"child-{b}" for b in BRIEFS]
    assert len(published) == 4


def test_duplicate_subagent_stop_writes_one_row(events) -> None:
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    stops = [e for e in events if e.name == "SubagentStop"]
    feed(bridge, events + stops + stops)
    assert len(store.outbox) == 4 and len(published) == 4


def test_gateway_subscriber_does_not_write_a_second_row_for_a_bridged_event() -> None:
    """``_on_child_finished``: an event that already carries its outbox id is only enqueued live."""
    from scigent.gateway.runner import ScigentGateway

    gw = ScigentGateway.__new__(ScigentGateway)
    writes: list[Any] = []
    enqueued: list[tuple[Any, bool]] = []
    gw._state_db = types.SimpleNamespace(record_child_finished_event=lambda **kw: writes.append(kw) or "new")
    gw._enqueue_child = lambda event, durable=False: enqueued.append((event, durable))
    event = ChildFinishedEvent(
        background_task_id="t", parent_session_id="host", child_session_id="c", persona="p", ok=True,
        summary="s", exit_reason="completion", cost_usd=0.0, error=None, event_id="row-1",
    )  # fmt: skip
    gw._on_child_finished(event)
    assert writes == [] and enqueued == [(event, True)]


def test_publish_false_stamps_the_row_without_outbox_or_event() -> None:
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    assert bridge.finalize_child("child-b0", None, "fanout_capacity_timeout", publish=False) is True
    assert store.rows["child-b0"]["exit_reason"] == "fanout_capacity_timeout"
    assert store.outbox == {} and published == []


# -- S5: maxTurns cap -------------------------------------------------------------------------------


def test_turn_limit_completion_is_an_iteration_cap_exit(events) -> None:
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    started, _ = _upto_first(events, "SubagentStop")
    feed(bridge, started)
    child = bridge.child_by_brief("b0")
    note = "NOTE: this agent stopped at its 3-turn limit before finishing. It was still calling tools."
    task_notification = type("TaskNotificationMessage", (types.SimpleNamespace,), {})
    bridge.handle_message(
        task_notification(task_id=child.agent_id, tool_use_id=child.call_id, status="completed", summary=note)
    )
    assert store.rows["child-b0"]["exit_reason"] == TURN_LIMIT_EXIT_REASON
    event = next(e for e in published if e.child_session_id == "child-b0")
    assert event.exit_reason == TURN_LIMIT_EXIT_REASON and note in event.result_text


# -- cost -------------------------------------------------------------------------------------------


def _assistant(mid: str, *, sidechain: bool = False, out_tokens: int = 1000) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "isSidechain": sidechain,
            "message": {"id": mid, "model": "claude-haiku-4-5", "usage": {"input_tokens": 10, "output_tokens": out_tokens}},
        }
    )


def test_fork_crash_rebuild_prices_only_bs_own_spend(tmp_path: Path) -> None:
    """§3.3.2: B's fork file starts with A's already-billed history; a crash rebuild books only what
    B appended after the cut."""
    fork = tmp_path / "forksid.jsonl"
    a_history = [_assistant(f"a{k}", out_tokens=100_000) for k in range(5)]
    b_own = [_assistant("b0", out_tokens=1000)]
    fork.write_text("\n".join(a_history) + "\n", encoding="utf-8")
    store = FakeStore()
    bridge = FanoutBridge(fanout_id="fo", parent_session_id="host", store=store, publish=lambda e: True, mode="fork")
    bridge.set_coordinator_prefix(fork, len(a_history))
    with fork.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(b_own) + "\n")
    missing = bridge.rebuild_coordinator_cost(str(fork))
    assert missing == pytest.approx(price_transcript(fork, sidechain=False, skip_lines=len(a_history)).usd)
    assert missing < price_transcript(fork, sidechain=False).usd / 50
    (row,) = store.costs_for("host", role="fanout_coordinator")
    assert row["usd"] == pytest.approx(missing)


def test_in_host_wake_carries_no_result_payload_and_offsets_host_cost(events) -> None:
    """Q-11: the CLI's own task notification already gave the host model the child's result, so the
    scigent wake is a status line only; the child's spend offsets the host's cumulative delta."""
    store, published, offsets = FakeStore(), [], []
    bridge = _bridge(store, published, mode="in_host", on_child_cost=offsets.append)
    feed(bridge, events)
    ok = [e for e in published if e.ok]
    assert ok and all(e.result_text == "" and "—" not in e.summary for e in ok)
    assert sum(offsets) == pytest.approx(sum(c["usd"] for c in store.costs if c["role"] == "delegate"))


# -- sweep vs a raising concurrent CAS ----------------------------------------------------------------


def test_sweep_retries_a_child_whose_concurrent_cas_raised() -> None:
    store, published = FakeStore(), []
    bridge = _bridge(store, published)
    real = store.finalize_deferred_delegate_outcome
    entered, release = threading.Event(), threading.Event()

    def slow_then_raise(session_id: str, **kw: Any) -> bool:
        if session_id == "child-b0" and not entered.is_set():
            entered.set()
            release.wait(5)
            raise RuntimeError("db hiccup")
        return real(session_id, **kw)

    store.finalize_deferred_delegate_outcome = slow_then_raise  # type: ignore[method-assign]
    racer = threading.Thread(target=bridge.finalize_child, args=("child-b0", "completed", "completion"))
    racer.start()
    assert entered.wait(5)
    sweeper = threading.Thread(target=bridge.sweep, args=("fanout_process_lost",))
    sweeper.start()
    release.set()
    racer.join(10)
    sweeper.join(10)
    assert store.rows["child-b0"]["status"] != "active"
    assert [e.child_session_id for e in published].count("child-b0") == 1

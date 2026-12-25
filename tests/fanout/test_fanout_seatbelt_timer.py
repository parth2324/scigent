"""Deadline preemption on the fan-out timers (DL-2 for B and Q-11 in-host children).

The child seatbelt (``ChildGateEntry.seatbelt``) used to be consulted only at PreToolUse, so a child
mid-generation ran past its tree deadline until its next tool call. The timers now poll it too, and
the seatbelt's ``tree_deadline`` wording lands as the kernel's ``tree_timeout`` exit reason.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from fanout.fanout_support import CoordinatorTestGate, make_child
from fanout_bridge.bridge_support import FakeStore

from scigent.delegation.fanout import FanoutTimers, InHostDelegates
from scigent.delegation.fanout_bridge import FanoutBridge


class _Live:
    def __init__(self) -> None:
        self.client = None
        self.lt = None

    def attach_agent_router(self, router: Any) -> None:
        pass

    def detach_agent_router(self, router: Any) -> None:
        pass


def _in_host(store: FakeStore, published: list[Any]) -> InHostDelegates:
    return InHostDelegates(
        "host",
        _Live(),  # type: ignore[arg-type]
        timers=FanoutTimers(dispatch_s=600.0),
        bridge_factory=lambda me: FanoutBridge(
            fanout_id=me.fanout_id,
            parent_session_id="host",
            store=store,
            publish=lambda e: published.append(e) or True,
            mode="in_host",
        ),
        gate_factory=lambda me: CoordinatorTestGate(me),
    )


def _with_seatbelt(brief: str, seatbelt: Any) -> Any:
    spec = make_child(brief)
    spec.gate_entry = dataclasses.replace(spec.gate_entry, seatbelt=seatbelt)
    return spec


def test_in_host_tick_stops_a_child_past_its_tree_deadline() -> None:
    store, published = FakeStore(), []
    ih = _in_host(store, published)
    spec = _with_seatbelt("b0", lambda: "tree_deadline")
    store.mint(spec.child_session_id)
    ih.mint(spec)

    ih.tick()

    row = store.rows[spec.child_session_id]
    assert row["exit_reason"] == "tree_timeout"
    assert row["status"] != "active"
    assert len(published) == 1


def test_in_host_tick_leaves_a_child_inside_its_bounds_alone() -> None:
    store, published = FakeStore(), []
    ih = _in_host(store, published)
    spec = _with_seatbelt("b0", lambda: None)
    store.mint(spec.child_session_id)
    ih.mint(spec)

    ih.tick()

    assert store.rows[spec.child_session_id]["status"] == "active"
    assert published == []


def test_a_raising_seatbelt_does_not_stop_the_timers() -> None:
    store, published = FakeStore(), []
    ih = _in_host(store, published)

    def broken() -> str | None:
        raise RuntimeError("clock broke")

    spec = _with_seatbelt("b0", broken)
    store.mint(spec.child_session_id)
    ih.mint(spec)

    ih.tick()  # must not raise
    assert store.rows[spec.child_session_id]["status"] == "active"

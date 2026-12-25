"""Record a FRESH fan-out stream from the real CLI (mock API) and replay it through the bridge.

Guards the checked-in fixture against CLI drift: if 2.1.337's signal order or id shapes change, this
fails while the fixture-based suites still pass. ~5 s; skips when the CLI is absent.
"""

from __future__ import annotations

from fanout_bridge.bridge_support import FakeStore, feed, load_events, load_meta
from fanout_bridge.recorder import BRIEFS, record

from scigent.delegation.fanout_bridge import FanoutBridge


async def test_fresh_recording_joins_and_finalizes_every_child(claude_cli: str, tmp_path) -> None:
    out = tmp_path / "rec"
    meta = await record(out, cli_path=claude_cli, timeout_s=150)
    assert len(meta["terminal_task_ids"]) == len(BRIEFS), meta
    assert load_meta(out)["started"] == meta["started"]

    store, published = FakeStore(), []
    bridge = FanoutBridge(fanout_id="fo-live", parent_session_id="host", store=store, publish=lambda e: published.append(e) or True)
    for b in BRIEFS:
        store.mint(f"child-{b}")
        bridge.register_child(child_session_id=f"child-{b}", brief_id=b, persona="data_specialist")
    feed(bridge, load_events(out))

    assert bridge.join_errors == []
    assert {c.agent_id for c in bridge.children()} == set(meta["started"])
    assert sorted(e.child_session_id for e in published) == [f"child-{b}" for b in BRIEFS]
    assert {b: store.rows[f"child-{b}"]["status"] for b in BRIEFS} == {
        "b0": "completed",
        "b1": "completed",
        "b2": "stopped",
        "b3": "error",
    }
    assert store.costs_for("child-b0", "delegate") and store.costs_for("host", "fanout_coordinator")

"""Backend-derived "launching" (plan §3.3 / task 4.9) and fan-out exit reasons in ``classify_exit``."""

from __future__ import annotations

import json

import pytest
from fanout_bridge.bridge_support import FakeStore, load_events

from scigent.delegation.child_sessions import to_child_session_summary
from scigent.delegation.fanout_bridge import FanoutBridge
from scigent.delegation.query import (
    FANOUT_FAILED_EXIT_REASONS,
    classify_exit,
    is_fanout_launching,
    presented_status,
)


def _row(status="active", exit_reason=None, runtime=None, **extra):
    row = {"kind": "delegate", "id": "child-1", "active_agent_id": "data_specialist", "status": status, "exit_reason": exit_reason}
    if runtime is not None:
        row["delegate_runtime"] = runtime if isinstance(runtime, str) else json.dumps(runtime)
    row.update(extra)
    return row


@pytest.mark.parametrize("state", ["minted", "queued", "dispatched"])
def test_pre_start_fanout_child_reads_launching_and_busy(state) -> None:
    s = to_child_session_summary(_row(runtime={"fanout_state": state, "tool_grant": []}))
    assert s.current_task_status == "launching" and s.busy is True and s.last_task_error is None


def test_started_fanout_child_reads_working() -> None:
    s = to_child_session_summary(_row(runtime={"fanout_state": "started"}))
    assert s.current_task_status is None and s.busy is True


def test_launching_never_overrides_a_terminal_or_interrupted_row() -> None:
    done = to_child_session_summary(_row("completed", "completion", {"fanout_state": "dispatched"}))
    assert done.current_task_status == "completed" and not done.busy
    lost = to_child_session_summary(_row("interrupted", "fanout_process_lost", {"fanout_state": "minted"}))
    assert lost.current_task_status == "failed" and lost.last_task_error == {
        "code": "fanout_process_lost",
        "message": "fanout_process_lost",
    }
    # A live span with a still-minted state is still launching (the start has not been joined yet).
    racing = to_child_session_summary(_row(runtime={"fanout_state": "dispatched"}, live_status="running"))
    assert racing.current_task_status == "launching"


def test_launch_wait_label_only_for_known_values() -> None:
    waiting = to_child_session_summary(_row(runtime={"fanout_state": "queued", "launch_wait": "host_turn"}))
    assert waiting.labels["launch_wait"] == "host_turn"
    junk = to_child_session_summary(_row(runtime={"fanout_state": "queued", "launch_wait": "<script>"}))
    assert "launch_wait" not in junk.labels
    started = to_child_session_summary(_row(runtime={"fanout_state": "started", "launch_wait": "host_turn"}))
    assert "launch_wait" not in started.labels


@pytest.mark.parametrize("runtime", [None, "", "not json", "[1, 2]", {"tool_grant": ["Read"]}, {"fanout_state": "bogus"}])
def test_legacy_or_unreadable_runtime_is_unchanged(runtime) -> None:
    legacy = to_child_session_summary(_row(runtime=runtime))
    baseline = to_child_session_summary(_row())
    assert legacy == baseline and legacy.current_task_status is None


def test_is_fanout_launching_contract() -> None:
    assert is_fanout_launching("active", None, "minted")
    assert is_fanout_launching("active", "", "dispatched")
    assert not is_fanout_launching("active", None, "started")
    assert not is_fanout_launching("active", None, None)
    assert not is_fanout_launching("active", "completion", "minted")
    assert not is_fanout_launching("awaiting_late_return", None, "minted")


def test_fanout_exit_reasons_classify_as_failed_or_stopped() -> None:
    for reason in FANOUT_FAILED_EXIT_REASONS:
        assert classify_exit(reason).status == "error" and not classify_exit(reason).delivered_ok
        assert to_child_session_summary(_row("error", reason)).current_task_status == "failed"
    assert classify_exit("fanout_stopped").status == "stopped" and not classify_exit("fanout_stopped").delivered_ok
    assert to_child_session_summary(_row("stopped", "fanout_stopped")).current_task_status == "stopped"
    assert presented_status("interrupted", "fanout_process_lost") == "interrupted"
    # Legacy reasons are untouched.
    assert classify_exit("completion").status == "completed" and classify_exit("completion").delivered_ok
    assert classify_exit("error_subagent_failed").status == "error"


def test_panel_walks_launching_working_done_through_the_recorded_stream() -> None:
    """A1: the panel reads Launching → Working → Done for each child, derived from the bridge's rows."""
    events = load_events()
    store = FakeStore()
    bridge = FanoutBridge(fanout_id="fo-1", parent_session_id="host", store=store, publish=lambda e: True)
    briefs = ("b0", "b1", "b2", "b3")
    for b in briefs:
        store.mint(f"child-{b}")
        bridge.register_child(child_session_id=f"child-{b}", brief_id=b, persona="data_specialist")
    seen: dict[str, list[str]] = {b: [] for b in briefs}

    def snapshot() -> None:
        for b in briefs:
            row = {**store.rows[f"child-{b}"], "kind": "delegate"}
            s = to_child_session_summary(row)
            label = s.current_task_status or ("working" if s.busy else "idle")
            if not seen[b] or seen[b][-1] != label:
                seen[b].append(label)

    snapshot()
    for e in events:
        if e.src == "message":
            bridge.handle_message(e.payload)
        elif e.src == "hook":
            bridge.handle_hook(e.payload, e.tool_use_id)
        snapshot()
    assert seen == {
        "b0": ["launching", "working", "completed"],
        "b1": ["launching", "working", "completed"],
        "b2": ["launching", "working", "stopped"],
        "b3": ["launching", "working", "failed"],
    }

"""Session-ledger survival across every compaction / load path, and source-anchor capture.

SESSION_LEDGER.md section 3: after any compaction or load ``_messages`` holds EXACTLY ONE tagged,
never-persisted ``<session-ledger>`` pair inside the protected loaded layer (or none for an empty
ledger); it never reaches the summarizer; the anchor ContextVar names (session, turn, message id).

No Postgres and no model calls: the agent is a lightweight ``object.__new__`` shell over a fake
StateDB that serves a fixed ``SessionLedgerView``, and the LLM extractor / collapser are monkeypatched.
"""

from __future__ import annotations

import contextvars
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.kernel import bg_review, compression
from scigent.kernel.agent import ScigentAgent
from scigent.kernel.session_context import (
    active_session_scope,
    get_active_ledger_anchor,
    ledger_anchor_scope,
    set_active_ledger_anchor,
)
from scigent.state.session_ledger import LedgerAnchor, LedgerNode, SessionLedgerView

SID = "sess-ledger-1"
TS = "2026-12-22T00:00:00Z"


def _node(node_id: str, title: str, *, parent: str | None = None, kind: str = "goal", seq: int = 1) -> LedgerNode:
    return LedgerNode(
        node_id=node_id,
        parent_id=parent,
        kind=kind,
        title=title,
        source_kind="user",
        anchor=LedgerAnchor(session_id=SID, turn_id=1, message_id=10),
        created_at=TS,
        updated_at=TS,
        seq=seq,
    )


def _view(*nodes: LedgerNode) -> SessionLedgerView:
    return SessionLedgerView(
        session_id=SID,
        revision=len(nodes),
        nodes=tuple(nodes),
        total=len(nodes),
        active_total=len(nodes),
    )


LEDGER = _view(
    _node("0a1b2c3d4e", "Find the driver mutation", seq=1),
    _node("9f8e7d6c5b", "Use DESeq2 on raw counts", parent="0a1b2c3d4e", kind="decision", seq=2),
)


class FakeDB:
    def __init__(self, view: SessionLedgerView | None) -> None:
        self.view = view
        self.reads = 0
        self.checkpoints: list[dict[str, Any]] = []

    def get_ledger_view(self, session_id: str, *, limit: int = 1000) -> SessionLedgerView:
        self.reads += 1
        if self.view is None:
            return SessionLedgerView(session_id=session_id)
        return self.view

    def register_bg(self, t: threading.Thread) -> None:
        pass

    def write_checkpoint(self, **kw: Any) -> dict[str, Any]:
        self.checkpoints.append(kw)
        return {}


def _pairs(n: int, start_turn: int = 1, size: int = 1000) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i in range(n):
        t = start_turn + i
        out.append({"role": "user", "turn_id": t, "content": f"ask {t} " + "x" * size})
        out.append({"role": "assistant", "turn_id": t, "content": f"answer {t} " + "y" * size})
    return out


def _shell(view: SessionLedgerView | None = LEDGER, *, threshold: int = 3000, bg_review: bool = True) -> ScigentAgent:
    agent = object.__new__(ScigentAgent)
    agent.session_id = SID
    agent.state_db = FakeDB(view)
    agent.router = object()
    agent.bg_review_enabled = bg_review
    agent.config = SimpleNamespace(impossible_limit_ratio=0.30, context_window_tokens=10**9)
    agent.callbacks = SimpleNamespace(on_status=None)
    agent.profile = SimpleNamespace(user_id_int=1, project_id_int=1)
    agent._compression_threshold_tokens = threshold
    agent._impossible_limit_tokens = 10**9
    agent._turn_context_window_tokens = 10**9
    agent._checkpoint_lock = threading.Lock()
    agent._messages = []
    agent._wire_messages = []
    agent._messages_tokens = 0
    agent._context_boundary_idx = 0
    agent._last_extract_idx = 0
    agent._last_flushed_db_idx = 0
    agent._last_protocol_safe_idx = 0
    agent._first_raw_idx = None
    agent._force_worker_reseed = False
    agent._turn_id = 0
    agent._evict_old_skill_bodies = lambda: 0
    agent._evict_tool_result_stubs = lambda: 0
    agent._invalidate_system_prompt = lambda: None
    return agent


def _seed(agent: ScigentAgent, messages: list[dict[str, Any]], *, boundary: int = 0, unflushed: int = 1) -> None:
    flushed = len(messages) - unflushed
    agent._commit_context(
        messages,
        boundary=boundary,
        last_extract=boundary,
        last_flushed=flushed,
        last_protocol_safe=flushed,
        first_raw=None,
    )


def _ledger_idx(agent: ScigentAgent) -> list[int]:
    return [i for i, m in enumerate(agent._messages) if compression.is_ledger_message(m)]


def _assert_one_protected_pair(agent: ScigentAgent) -> int:
    idx = _ledger_idx(agent)
    assert len(idx) == 2 and idx[1] == idx[0] + 1, idx
    user, ack = agent._messages[idx[0]], agent._messages[idx[1]]
    assert user["role"] == "user" and ack["role"] == "assistant"
    assert user["content"].startswith(f'<session-ledger session="{SID}"')
    assert "[goal 0a1b2c3d4e] Find the driver mutation" in user["content"]
    assert "[decision 9f8e7d6c5b] Use DESeq2 on raw counts" in user["content"]
    assert ack["content"] == "Ledger noted."
    for m in (user, ack):
        assert m["turn_id"] == -1 and m["loaded_context"] is True
    # Inside the protected loaded layer and before the flush cursor -> never persisted / mined / RAW'd.
    assert idx[1] < agent._context_boundary_idx <= agent._last_flushed_db_idx
    assert idx[1] < agent._last_extract_idx
    # The wire mirror carries it (it reaches the worker); the reseed flag carries it to claude_code.
    assert agent._wire_messages[idx[0]]["content"] == user["content"]
    assert agent._force_worker_reseed is True
    return idx[0]


@pytest.fixture
def extractor(monkeypatch: pytest.MonkeyPatch) -> list[list[dict[str, Any]]]:
    seen: list[list[dict[str, Any]]] = []

    def fake_extract(*, router: Any, messages: list[dict[str, Any]], **kw: Any) -> dict[str, Any]:
        seen.append(list(messages))
        summary = f"SUMMARY of {len(messages)} messages" if kw.get("summarize", True) else None
        return {"findings": [], "facts": [], "compact_context": summary, "tags": None, "sentences": []}

    monkeypatch.setattr(bg_review, "extract_checkpoint_payload", fake_extract)
    return seen


# ---------- path A: preflight maybe_compress ----------


def test_llm_summary_path_reinjects_ledger_and_keeps_it_from_the_summarizer(extractor: list) -> None:
    agent = _shell()
    _seed(agent, _pairs(8))
    tail = agent._messages[-1]
    compression.maybe_compress(agent)
    assert any("<compressed-history>" in str(m["content"]) for m in agent._messages)
    i = _assert_one_protected_pair(agent)
    assert "<compressed-history>" in agent._messages[i - 1]["content"]  # right after the compact pair
    assert agent._messages[-1] is tail  # the unflushed in-flight tail is untouched
    assert agent._last_flushed_db_idx == len(agent._messages) - 1

    # A second compaction: still exactly one pair, and the old pair never reached the summarizer.
    agent._commit_context(
        agent._messages + _pairs(6, start_turn=9)[1:],
        boundary=agent._context_boundary_idx,
        last_extract=agent._last_extract_idx,
        last_flushed=len(agent._messages) + 10,
        last_protocol_safe=len(agent._messages) + 10,
        first_raw=None,
    )
    compression.maybe_compress(agent)
    _assert_one_protected_pair(agent)
    assert len(extractor) == 2
    for region in extractor:
        assert not any(compression.is_ledger_message(m) for m in region)
        assert not any("<session-ledger" in str(m.get("content")) for m in region)


def test_compress_middle_fallback_reinjects_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_extract(**kw: Any) -> dict[str, Any]:
        raise RuntimeError("mock: summarizer unavailable")

    monkeypatch.setattr(bg_review, "extract_checkpoint_payload", failing_extract)
    agent = _shell()
    _seed(agent, _pairs(8))
    compression.maybe_compress(agent)
    fallback = [i for i, m in enumerate(agent._messages) if "<compressed-history>" in str(m["content"])]
    assert fallback, "compress_middle fallback ran"
    i = _assert_one_protected_pair(agent)
    # The fallback pair stays in the live region; the ledger pair sits in the protected layer before it.
    assert i < fallback[0]
    # The close RAW window [boundary:] and the extraction tail never include the pair.
    assert not any(compression.is_ledger_message(m) for m in agent._messages[agent._context_boundary_idx :])


def test_child_without_bg_review_takes_fallback_and_still_gets_ledger(extractor: list) -> None:
    agent = _shell(bg_review=False)
    _seed(agent, _pairs(8))
    compression.maybe_compress(agent)
    assert extractor == []
    _assert_one_protected_pair(agent)


def test_loaded_layer_fold_reinjects_ledger_and_excludes_it_from_bodies(monkeypatch: pytest.MonkeyPatch) -> None:
    folded: list[list[dict[str, Any]]] = []

    def fake_collapse(*, router: Any, blocks: list[dict[str, Any]], **kw: Any) -> str:
        folded.append(list(blocks))
        return "FOLDED NARRATIVE"

    monkeypatch.setattr(compression, "collapse_to_narrative", fake_collapse)
    agent = _shell()
    loaded = [
        {"role": "user", "turn_id": -1, "content": "Load", "loaded_context": True},
        {"role": "assistant", "turn_id": -1, "content": "<loaded-context>\n" + "z" * 4000, "loaded_context": True},
    ]
    _seed(agent, loaded + _pairs(1), boundary=2, unflushed=0)
    assert compression.refresh_ledger_pair(agent)  # a prior ledger pair already in the loaded layer
    _assert_one_protected_pair(agent)
    compression._maybe_fold_loaded_layer(agent)
    assert folded and not any(compression.is_ledger_message(m) for m in folded[0])
    assert "FOLDED NARRATIVE" in agent._messages[1]["content"]
    assert _assert_one_protected_pair(agent) == 2


def test_empty_ledger_inserts_nothing_and_removes_a_stale_pair(extractor: list) -> None:
    agent = _shell(view=None)
    _seed(agent, _pairs(8))
    compression.maybe_compress(agent)
    assert _ledger_idx(agent) == []
    # A stale pair (ledger emptied meanwhile) is removed by the next refresh.
    agent.state_db.view = LEDGER
    compression.refresh_ledger_pair(agent)
    assert len(_ledger_idx(agent)) == 2
    agent.state_db.view = None
    before = agent._context_boundary_idx
    assert compression.refresh_ledger_pair(agent)
    assert _ledger_idx(agent) == [] and agent._context_boundary_idx == before - 2


def test_unreadable_ledger_never_fails_compaction(extractor: list) -> None:
    agent = _shell()

    def boom(session_id: str, **kw: Any) -> SessionLedgerView:
        raise RuntimeError("db down")

    agent.state_db.get_ledger_view = boom  # type: ignore[method-assign]
    _seed(agent, _pairs(8))
    compression.maybe_compress(agent)
    assert any("<compressed-history>" in str(m["content"]) for m in agent._messages)
    assert _ledger_idx(agent) == []


def test_splice_ledger_pair_is_pure_and_singular() -> None:
    agent = _shell()
    msgs = [
        {"role": "user", "turn_id": -1, "content": "x"},
        {"role": "assistant", "turn_id": -1, "content": "<compressed-history>\nS\n</compressed-history>"},
        *_pairs(1),
    ]
    agent._context_boundary_idx = 2
    once = compression.splice_ledger_pair(agent, msgs)
    twice = compression.splice_ledger_pair(agent, once)
    assert [compression.is_ledger_message(m) for m in twice].count(True) == 2
    assert compression.is_ledger_message(twice[2]) and compression.is_ledger_message(twice[3])
    assert len(msgs) == 4  # input untouched


def test_ledger_budget_and_sufficiency_seam() -> None:
    assert compression.ledger_char_budget(51_000) == min(8000, compression.summary_budget_chars(51_000) // 2)
    assert compression.ledger_char_budget(1000) == compression.summary_budget_chars(1000) // 2
    assert compression.ledger_sufficient(LEDGER) is False  # summarizer stays the fallback for now


def test_reinjected_block_is_the_folded_top_level() -> None:
    """Dynamic granularity (LEDGER_ONLY.md 4.6): compaction re-injects groups, never their members."""
    goal = _node("0a1b2c3d4e", "Find the driver mutation", seq=1)
    members = [
        _node(f"{i:010x}", f"hidden step {i}", parent=goal.node_id, kind="result", seq=10 + i).model_copy(
            # Turn-sourced members: ledger v2 hides legacy tool-sourced nodes from the rendered graph
            # (``ledger_graph_visible``), so they would not count toward the folded tally.
            update={"source_kind": "turn", "folded_into": "00000000ff"}
        )
        for i in range(1, 9)
    ]
    group = _node("00000000ff", "8 tool steps: run_python ×8", parent=goal.node_id, kind="group", seq=50).model_copy(
        update={"source_kind": "fold"}
    )
    block = compression.render_ledger_block(_shell(_view(goal, *members, group)))
    assert "[group 00000000ff] 8 tool steps: run_python ×8 (+8 folded)" in block
    assert "hidden step" not in block


# ---------- path B: load / rehydrate / crash-net rebuild ----------


def test_cold_rehydrate_load_reinjects_ledger_after_loaded_context() -> None:
    agent = _shell()
    agent.load_session_context(SID, chain=[{"content": "older summary"}, {"content": "newer summary"}])
    i = _assert_one_protected_pair(agent)
    assert agent._messages[i - 1]["content"].startswith("<loaded-context>")
    assert agent._context_boundary_idx == len(agent._messages)


def test_over_budget_load_reinjects_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(compression, "collapse_to_narrative", lambda **kw: "COLLAPSED")
    agent = _shell()
    agent._impossible_limit_tokens = 1
    agent.load_session_context(SID, chain=[{"content": "a" * 400}, {"content": "b" * 400}])
    i = _assert_one_protected_pair(agent)
    assert "COLLAPSED" in agent._messages[i - 1]["content"]


def test_raw_tip_self_load_keeps_reach_back_marker_after_the_ledger() -> None:
    from scigent.kernel.agent import _serialize_messages_jsonl

    agent = _shell()
    raw = _pairs(2)
    agent.load_session_context(
        SID, chain=[{"content": "summary"}, {"content": _serialize_messages_jsonl(raw), "is_raw": True}]
    )
    i = _assert_one_protected_pair(agent)
    assert i == 2  # after the deltas pair, before the reconstituted RAW
    assert agent._first_raw_idx == 4
    assert agent._messages[agent._first_raw_idx]["content"].startswith("ask 1")


def test_untracked_load_does_not_splice() -> None:
    agent = _shell()
    _seed(agent, _pairs(2), unflushed=0)
    agent.load_session_context("other-session", chain=[{"content": "foreign summary"}])
    assert _ledger_idx(agent) == []


def test_crash_net_rebuild_reinjects_ledger(extractor: list) -> None:
    agent = _shell()
    agent._persist_rehydrate_async = lambda *a: None  # type: ignore[method-assign]
    agent._rebuild_chain_from_transcript(_pairs(12))
    _assert_one_protected_pair(agent)
    assert all(not any(compression.is_ledger_message(m) for m in region) for region in extractor)


def test_live_context_chain_and_memory_flush_exclude_the_pair(extractor: list) -> None:
    agent = _shell()
    agent.load_session_context(SID, chain=[{"content": "summary"}])
    i = _assert_one_protected_pair(agent)
    chain = agent.live_context_chain()
    assert "<session-ledger" not in chain[0]["content"]
    assert "Ledger noted." not in chain[0]["content"]
    # The close/checkpoint memory miner never sees the pair (an only-ledger window mines nothing).
    assert agent._flush_memory(agent._messages[i : i + 2]) == (None, [])
    assert extractor == []


# ---------- anchor capture ----------


def test_anchor_bound_per_turn_and_scoped() -> None:
    agent = _shell()
    agent._turn_id = 7
    with active_session_scope(SID), ledger_anchor_scope(None):
        assert get_active_ledger_anchor() is None
        agent._bind_ledger_anchor(4242)
        anchor = get_active_ledger_anchor()
        assert anchor == LedgerAnchor(session_id=SID, turn_id=7, message_id=4242, message_uuid=None)
        # Reaches a copy_context dispatch thread (the api backend's tool hop).
        ctx = contextvars.copy_context()
        assert ctx.run(get_active_ledger_anchor) == anchor
        # A folded mid-turn row re-anchors on the newer source point.
        agent._turn_id = 8
        agent._bind_ledger_anchor(4250)
        assert get_active_ledger_anchor().message_id == 4250
        # A nested (synchronous delegate) scope never leaks into the parent.
        with active_session_scope("child"), ledger_anchor_scope(None):
            set_active_ledger_anchor(LedgerAnchor(session_id="child", turn_id=1, message_id=1))
            assert get_active_ledger_anchor().session_id == "child"
        assert get_active_ledger_anchor().message_id == 4250
    assert get_active_ledger_anchor() is None


def test_anchor_fails_closed_on_session_mismatch() -> None:
    with ledger_anchor_scope(LedgerAnchor(session_id=SID, turn_id=1, message_id=1)):
        with active_session_scope("someone-else"):
            assert get_active_ledger_anchor() is None
        with active_session_scope(SID):
            assert get_active_ledger_anchor() is not None


def test_ledger_ref_prefix_is_hidden_block_or_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    import scigent.kernel.ledger_refs as refs

    agent = _shell()
    assert agent._ledger_ref_prefix("no refs here") == ""
    monkeypatch.setattr(refs, "render_ledger_refs", lambda db, sid, text, **kw: "<ledger-ref>X</ledger-ref>")
    assert agent._ledger_ref_prefix("see @ledger:0a1b2c3d4e") == "<ledger-ref>X</ledger-ref>\n\n"

    def boom(*a: Any, **kw: Any) -> str:
        raise RuntimeError("db down")

    monkeypatch.setattr(refs, "render_ledger_refs", boom)
    assert agent._ledger_ref_prefix("see @ledger:0a1b2c3d4e") == ""

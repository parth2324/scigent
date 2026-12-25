"""KR-1: the deterministic ``compress_middle`` fallback must never split a tool_use/tool_result pair.

``maybe_compress`` splices ``first + compact_frame(first, blob) + last``; that list goes to the wire
verbatim, so it must pass the pairing invariant (``tool_pairing_errors``) and alternate roles. Cuts may
fall inside a tool-heavy turn, so the middle actually shrinks. No Postgres, no model calls (the
end-to-end ``maybe_compress`` test runs on an ``object.__new__`` agent shell with a failing mocked
extractor).
"""

from __future__ import annotations

import itertools
import logging
import random
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.kernel import bg_review, compression
from scigent.kernel.agent import ScigentAgent
from scigent.kernel.compression import (
    collapse_to_narrative,
    compact_frame,
    compress_middle,
    estimate_tokens,
    tool_pairing_errors,
)

_IMAGE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}}


def _turn(
    t: int,
    tool_loops: int,
    *,
    parallel: int = 1,
    out_size: int = 0,
    thinking: bool = False,
    image: bool = False,
    mixed: bool = False,
) -> list[dict[str, Any]]:
    """One turn: user ask, ``tool_loops`` x (assistant tool_use[s], user tool_result[s]), assistant text.

    ``thinking`` puts a thinking block before each tool_use; ``image`` adds an image block to the ask and
    to each tool_result's content; ``mixed`` appends a text block after the tool_results (a user message
    mixing tool_result + text). ``out_size`` pads each tool output."""
    ask: Any = f"ask {t}"
    if image:
        ask = [{"type": "text", "text": f"ask {t}"}, _IMAGE]
    out: list[dict[str, Any]] = [{"role": "user", "content": ask}]
    for loop in range(tool_loops):
        ids = [f"tu_{t}_{loop}_{p}" for p in range(parallel)]
        pre: list[dict[str, Any]] = []
        if thinking:
            pre.append({"type": "thinking", "thinking": f"plan {t}.{loop}", "signature": "sig"})
        out.append(
            {
                "role": "assistant",
                "content": pre
                + [{"type": "text", "text": f"calling {t}.{loop}"}]
                + [{"type": "tool_use", "id": i, "name": "Bash", "input": {"command": "ls"}} for i in ids],
            }
        )
        results: list[dict[str, Any]] = []
        for i in ids:
            body: Any = f"out {i} " + "o" * out_size
            if image:
                body = [{"type": "text", "text": body}, _IMAGE]
            results.append({"type": "tool_result", "tool_use_id": i, "content": body})
        if mixed:
            results.append({"type": "text", "text": "(user note alongside the results)"})
        out.append({"role": "user", "content": results})
    out.append({"role": "assistant", "content": f"answer {t}"})
    return out


def _history(loops: list[int], *, parallel: int = 1, **kw: Any) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = []
    for t, n in enumerate(loops, start=1):
        msgs += _turn(t, n, parallel=parallel, **kw)
    return msgs


def _alternates(msgs: list[dict[str, Any]]) -> bool:
    return all(a["role"] != b["role"] for a, b in itertools.pairwise(msgs))


def _old_compress_middle(messages: list[dict[str, Any]], keep_last_pairs: int, keep_first_pairs: int) -> tuple:
    """The pre-KR-1 message-count slicing, as a reference for plain-text histories."""
    keep_first, keep_last = keep_first_pairs * 2, keep_last_pairs * 2
    if len(messages) <= keep_first + keep_last:
        return list(messages), "", []
    first = messages[:keep_first]
    last = messages[-keep_last:] if keep_last else []
    middle = messages[keep_first:-keep_last] if keep_last else messages[keep_first:]
    lines = []
    for m in middle:
        text = m["content"] if isinstance(m["content"], str) else compression.flatten_content(m["content"])
        if len(text) > 400:
            text = text[:200] + " […] " + text[-200:]
        lines.append(f"[{m['role']}] {text}")
    return first, "\n".join(lines), last


def _check_splice(msgs: list[dict[str, Any]]) -> bool:
    first, blob, last = compress_middle(msgs, keep_last_pairs=3, keep_first_pairs=1)
    if not blob:
        assert first == msgs and last == []
        return False
    frame = compact_frame(first, blob)
    spliced = first + frame + last
    assert tool_pairing_errors(spliced) == [], spliced
    assert _alternates(spliced)
    assert first and last
    assert not (first[-1]["role"] == "assistant" and compression._has_block(first[-1], "tool_use"))
    assert not compression._has_block(last[0], "tool_result")
    assert "<compressed-history>" in next(m["content"] for m in frame if m["role"] == "assistant")
    # Nothing is lost or reordered: the kept ends are verbatim prefix/suffix of the input.
    assert msgs[: len(first)] == first and msgs[len(msgs) - len(last) :] == last
    assert len(first) + len(last) < len(msgs)
    return True


def test_validator_flags_dangling_and_orphan() -> None:
    good = _history([2, 1])
    assert tool_pairing_errors(good) == []
    assert tool_pairing_errors(good[:2]) == ["dangling tool_use tu_1_0_0"]
    assert tool_pairing_errors(good[2:]) == ["orphan tool_result tu_1_0_0"]
    # Result present but not in the IMMEDIATELY following message.
    broken = good[:2] + [{"role": "user", "content": "hi"}] + good[2:]
    assert "dangling tool_use tu_1_0_0" in tool_pairing_errors(broken)
    assert "orphan tool_result tu_1_0_0" in tool_pairing_errors(broken)


@pytest.mark.parametrize("parallel", [1, 2])
def test_every_cut_offset_keeps_pairs(parallel: int) -> None:
    """Shift the tool-heavy turns across both cut points: every first/last offset lands inside a pair."""
    compressed = 0
    for lead, tail in itertools.product(range(0, 4), range(0, 5)):
        for prefix in range(0, 3):
            loops = [lead] + [0] * prefix + [3, 1] + [tail] + [2, 0]
            compressed += _check_splice(_history(loops, parallel=parallel))
    assert compressed > 0


def test_random_histories_keep_pairs() -> None:
    rng = random.Random(1234)
    compressed = 0
    for _ in range(400):
        loops = [rng.randint(0, 4) for _ in range(rng.randint(1, 9))]
        kw = {"thinking": rng.random() < 0.4, "image": rng.random() < 0.3, "mixed": rng.random() < 0.3}
        compressed += _check_splice(_history(loops, parallel=rng.randint(1, 3), **kw))
    assert compressed > 100


@pytest.mark.parametrize(
    "kw", [{"thinking": True}, {"image": True}, {"mixed": True}, dict.fromkeys(("thinking", "image", "mixed"), True)]
)
def test_block_variants_keep_pairs(kw: dict[str, bool]) -> None:
    """Thinking blocks, image blocks (in asks and tool_result content) and tool_result+text user messages."""
    compressed = 0
    for loops in ([3, 1, 2, 0, 4], [6], [0, 0, 5], [4, 4, 4, 4]):
        compressed += _check_splice(_history(loops, parallel=2, **kw))
    assert compressed == 4


def _kept_ratio(msgs: list[dict[str, Any]]) -> float:
    first, blob, last = compress_middle(msgs, keep_last_pairs=3, keep_first_pairs=1)
    assert blob
    assert _check_splice(msgs)
    return estimate_tokens(first + last) / estimate_tokens(msgs)


@pytest.mark.parametrize("loops", [[40, 0, 0, 0, 0], [40, 1, 1, 1], [40, 30], [5, 5, 5, 5, 40], [60]])
def test_tool_heavy_end_turns_still_shrink(loops: list[int]) -> None:
    """Review finding (KR-1 follow-up): with whole-turn snapping a dominant tool-heavy first/last turn
    kept ~99% of the tokens (or no-op'd). Cutting at pair boundaries inside the turn must drop most of it."""
    assert _kept_ratio(_history(loops, out_size=400)) < 0.6


def test_zero_keep_ends_only_use_request_recall_frame() -> None:
    """keep_first_pairs=0 / keep_last_pairs=0: the caller's neighbours are unknown (and the in-flight tail
    opens on a user ask), so only the [user request, assistant recall] orientation is allowed."""
    msgs = _history([2, 3, 1, 2])
    first, blob, last = compress_middle(msgs, keep_last_pairs=3, keep_first_pairs=0)
    assert blob and first == [] and last[0]["role"] == "user"
    assert [m["role"] for m in compact_frame(first, blob)] == ["user", "assistant"]
    first, blob, last = compress_middle(msgs, keep_last_pairs=0, keep_first_pairs=1)
    assert blob and last == [] and first[-1]["role"] == "assistant"
    assert compact_frame(first, blob)[-1]["role"] == "assistant"  # the appended user ask follows cleanly


def test_old_slicing_was_broken_on_these_histories() -> None:
    """Regression guard: the reproducer from the audit really splits a pair under the old slicing."""
    msgs = _history([1, 2, 2, 1, 0])
    first, _, last = _old_compress_middle(msgs, 3, 1)
    assert tool_pairing_errors(first + compact_frame(first, "x") + last)
    assert _check_splice(msgs)


def test_single_long_turn_now_compresses() -> None:
    """One long in-progress turn used to be an uncompressible no-op; pair-boundary cuts inside it compress."""
    msgs = _history([12])
    first, blob, last = compress_middle(msgs, keep_last_pairs=3, keep_first_pairs=1)
    assert blob and first == msgs[:3] and first[-1]["role"] == "user"
    assert last[0]["role"] == "assistant"
    assert [m["role"] for m in compact_frame(first, blob)] == ["assistant", "user"]
    assert _check_splice(msgs)


def test_no_valid_cut_is_noop() -> None:
    """A parallel-heavy history short enough that no agreeing cut leaves a middle stays verbatim."""
    msgs = _history([2, 1])
    assert compress_middle(msgs, keep_last_pairs=3, keep_first_pairs=1) == (msgs, "", [])


@pytest.mark.parametrize("pairs", range(0, 12))
def test_plain_text_even_histories_unchanged(pairs: int) -> None:
    msgs = _history([0] * pairs)
    assert compress_middle(msgs, keep_last_pairs=3, keep_first_pairs=1) == _old_compress_middle(msgs, 3, 1)


def test_collapse_to_narrative_fallback_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(compression, "compress_context_chain", lambda **kw: None)
    # All-assistant bodies (the j8 fold) and an odd-length mixed chain: plain count slicing, as before.
    for blocks in (
        [{"role": "assistant", "content": f"body {i}"} for i in range(11)],
        [{"role": "user", "content": f"delta {i}"} for i in range(4)]
        + [{"role": "user" if i % 2 == 0 else "assistant", "content": f"raw {i}"} for i in range(7)],
    ):
        first, blob, last = _old_compress_middle(blocks, 4, 0)
        expected = "\n\n".join([b["content"] for b in first] + [blob] + [b["content"] for b in last])
        assert collapse_to_narrative(router=SimpleNamespace(), blocks=blocks) == expected
    short = [{"role": "assistant", "content": "only"}]
    assert collapse_to_narrative(router=SimpleNamespace(), blocks=short) == "only"


# ---------- end to end: maybe_compress's deterministic fallback on a tool-pair history ----------


class _FakeDB:
    def get_ledger_view(self, session_id: str, *, limit: int = 1000) -> Any:
        return None  # no ledger rows: refresh_ledger_pair is a no-op

    def register_bg(self, t: threading.Thread) -> None:
        pass


def _agent_shell(*, threshold: int) -> ScigentAgent:
    agent = object.__new__(ScigentAgent)
    agent.session_id = "sess-kr1"
    agent.state_db = _FakeDB()
    agent.router = object()
    agent.bg_review_enabled = False  # a delegate child: no LLM summary, straight to compress_middle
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


@pytest.mark.parametrize("loops", [[30, 0, 0, 0], [2, 3, 1, 2, 4], [3, 3, 25]])
def test_maybe_compress_fallback_on_tool_pairs(
    loops: list[int], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def no_llm(**kw: Any) -> dict[str, Any]:
        raise AssertionError("a bg_review-disabled child must not call the extractor")

    monkeypatch.setattr(bg_review, "extract_checkpoint_payload", no_llm)
    live = _history(loops, out_size=3000)  # realistic tool outputs: the blob truncates each to ~200 chars
    # A stray ledger pair in the live region (at the first turn boundary, so the input is valid) must be
    # filtered out before compress_middle sees it; the empty fake ledger re-injects nothing afterwards.
    cut = 2 * loops[0] + 2
    live = live[:cut] + compression._ledger_pair("<session-ledger>stray</session-ledger>") + live[cut:]
    assert tool_pairing_errors(live) == [] and _alternates(live)
    ask = {"role": "user", "turn_id": 99, "content": "in-flight ask"}
    history = live + [ask]
    agent = _agent_shell(threshold=estimate_tokens(history) // 3)
    agent._commit_context(
        history,
        boundary=0,
        last_extract=0,
        last_flushed=len(history) - 1,
        last_protocol_safe=len(history) - 1,
        first_raw=None,
    )
    tokens_before = agent._messages_tokens
    with caplog.at_level(logging.INFO, logger="scigent.kernel.compression"):
        compression.maybe_compress(agent)
    assert agent._messages_tokens < tokens_before * 0.6
    assert agent._messages[-1] is ask  # the unflushed in-flight ask stays last
    assert agent._last_flushed_db_idx == len(agent._messages) - 1
    assert agent._force_worker_reseed is True
    for view in (agent._messages, agent._wire_messages):
        assert tool_pairing_errors(view) == []
        assert _alternates(view)
    assert not any(compression.is_ledger_message(m) for m in agent._messages)
    assert "no compressible cut" not in caplog.text


def test_maybe_compress_logs_when_no_cut(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Over threshold but nothing pairing-safe to summarise: a no-op, but no longer a silent one."""
    history = _history([2, 1], out_size=300) + [{"role": "user", "turn_id": 99, "content": "in-flight ask"}]
    agent = _agent_shell(threshold=10)
    agent._commit_context(
        history,
        boundary=0,
        last_extract=0,
        last_flushed=len(history) - 1,
        last_protocol_safe=len(history) - 1,
        first_raw=None,
    )
    with caplog.at_level(logging.INFO, logger="scigent.kernel.compression"):
        compression.maybe_compress(agent)
    assert agent._messages == history and agent._force_worker_reseed is False
    assert "no compressible cut in the live region for sess-kr1" in caplog.text

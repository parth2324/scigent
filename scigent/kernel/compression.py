"""Context compression — summarise middle turns to stay under the model window.

L1 spec ([level1_taraagent.md COMPRESSION]) calls for token estimation, summarise
middle turns, preserve last 3 turn-pairs, rotate session_id with parent linkage,
rebuild memory snapshot. MVP implements the first three steps; session rotation
+ snapshot rebuild flow through ``ScigentAgent._compress_context``.

Two distinct compaction paths live here: ``maybe_compress`` (the preflight middle-turn
summariser) and ``compress_context_chain`` — the load-time collapse of an over-long
``session_contexts`` chain into ONE narrative (``ScigentAgent.load_session_context``).
"""

from __future__ import annotations

import base64
import io
import logging
import math
import threading
from contextlib import nullcontext as _nullcontext
from typing import TYPE_CHECKING, Any

from scigent.kernel.embedding import embed_and_store

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from scigent.kernel.agent import ScigentAgent
    from scigent.model.router import ModelRouter
    from scigent.state.db import StateDB

# Conservative estimator: ~4 chars/token English, ~3.5 for code/JSON. Use 4 as
# a single constant — close enough for compression gating without a tokenizer dep.
#
# Drift vs Anthropic's real tokenizer (measured 2026-06-19 via the count_tokens endpoint; corroborated
# 2026-06-09 by the saturation live test). estimate_tokens UNDER-counts in TWO independent ways:
#   1. Content density — chars/4 under-counts real tokens by ~1.5x (code) to ~2.3x (JSON/data tables),
#      ~1.7x for a typical research mix. Anthropic's tokenizer is denser than 4 chars/token.
#   2. Prefix — a real worker call also carries the assembled system prompt (L1-L10) + the JSON tools
#      schema, neither of which appears in ``messages``. This is COMPUTED per-agent (the caller sizes it
#      with estimate_tokens over the prompt + tools and passes ``prefix_est_tokens``) since it varies by
#      persona's tool set; for a host it's ~32K est (~64K real at slope 1.9, matching the cost_ledger
#      cache_read measurement — ~32% of the 200K window before any conversation).
# So real_tokens ≈ slope*estimate + prefix. ``compression_threshold_tokens`` models this directly (NOT a
# single multiplier — that would fire at ~100-130% of the real window at the 200K size; see the table in
# the 2026-06-19 experiment). The threshold/_messages_tokens stay in *this function's* (estimate) units.
_CHARS_PER_TOKEN = 4.0

_ESTIMATOR_CONTENT_SLOPE = 1.9  # real content tokens ÷ estimate(chars/4); conservative for data-heavy transcripts
_COMPRESS_AT_WINDOW_FRAC = 0.80
_SUMMARY_FRAC = 0.10


def compression_threshold_tokens(context_window_tokens: int, prefix_est_tokens: int) -> int:
    """Compression trigger in estimate_tokens units — overhead-aware (see the drift note above).

    Models the real request as ``real ≈ slope*estimate + prefix``. Convert the window budget to estimate
    units (÷slope) and subtract the system+tools prefix (``prefix_est_tokens``, already in estimate units —
    the caller sizes it from the assembled system prompt + tools schema), leaving the MESSAGE budget:
        threshold = FRAC*window/slope − prefix_est_tokens
    ``context_window_tokens`` is the turn's working context budget (``config.context_budget_tokens``
    capped by the model's real window, ``ScigentConfig.context_budget_for_window``), not necessarily the
    window itself; ``prefix_est_tokens`` ≈ 32K for a
    host agent but varies by persona's tool set (hence computed, not constant). 200K + ~32K prefix -> ~51K.
    """
    window_budget_est = context_window_tokens * _COMPRESS_AT_WINDOW_FRAC / _ESTIMATOR_CONTENT_SLOPE
    return max(1, int(window_budget_est - prefix_est_tokens))


def real_tokens_to_chars(real_tokens: int) -> int:
    """Chars that hold ~``real_tokens`` Anthropic tokens of CONTENT — NO system/tools prefix term.

    real ≈ slope × chars/CHARS_PER_TOKEN, so chars = real × CHARS_PER_TOKEN / slope. Used to cap an
    extractor's transcript input at a model window (the prefix is irrelevant there — the call is just a
    fixed extract prompt + the transcript, not the worker's full system+tools prompt). 200K → ~421K chars.
    """
    return int(real_tokens * _CHARS_PER_TOKEN / _ESTIMATOR_CONTENT_SLOPE)


def summary_budget_chars(threshold_tokens: int) -> int:
    """Char budget for the compaction summary = 10% of the trigger threshold (in tokens), converted to chars."""
    return int(threshold_tokens * _SUMMARY_FRAC * _CHARS_PER_TOKEN)


# Anthropic vision tokenization (docs: build-with-claude/vision). Claude 4.7+ — the "high-resolution
# tier", which includes Opus 4.8 — views an image as 28×28-px visual patches and downscales it (aspect
# preserved) to fit BOTH a long-edge cap and a visual-token cap before counting. Standard-tier models
# cap at 1568px / 1568 tokens. These are the model CEILING: an image larger than the cap is downscaled
# server-side regardless, so bounding a stored/sent image to the same ceiling is LOSSLESS (D10 / SOFT-2164).
# NOTE: before this estimator, image blocks scored 0 tokens — the old estimate_tokens read only
# `.get("text")` / `.get("content")`, which is empty for image blocks, so every image was free.
# The adaptive downscale tier ladder (per-image granularity classes) lives in ``image_granularity.py``.
_VISUAL_PATCH_PX = 28
DEFAULT_IMAGE_MAX_LONG_EDGE = 2576  # high-res-tier long-edge ceiling; also the default bound for image results

# Byte ceilings (Anthropic direct API limits; conservative values used as backstop).
# Per image: API hard cap is 10 MB; we use 5 MB conservatively.
# Per request: 32 MB total across all image blocks.
# Count cap: 100 images (≤200k-ctx) — the only limit resize can't fix.
_PER_IMAGE_CEILING_BYTES = 5 * 1024 * 1024  # 5 MB per image (conservative)
_PER_REQUEST_CEILING_BYTES = 32 * 1024 * 1024  # 32 MB total
_IMAGE_COUNT_CAP = 100
_IMAGE_MAX_VISUAL_TOKENS = 4784  # high-res-tier visual-token ceiling


def _visual_tokens(w: int, h: int) -> int:
    """Anthropic visual-token cost for a (post-downscale) w×h image: one token per 28×28-px patch."""
    return math.ceil(w / _VISUAL_PATCH_PX) * math.ceil(h / _VISUAL_PATCH_PX)


def _fit_to_caps(w: int, h: int, long_edge: int = DEFAULT_IMAGE_MAX_LONG_EDGE) -> tuple[int, int]:
    """Downscale (w, h) — aspect preserved — to satisfy BOTH the long-edge cap and the 4784-token cap.

    Mirrors Anthropic's own server-side resize, so the returned dims are what the model actually sees
    (and what :func:`_visual_tokens` should be counted over). No upscaling — an already-small image is
    returned unchanged.
    """
    scale = min(1.0, long_edge / max(w, h))
    w2, h2 = max(1, round(w * scale)), max(1, round(h * scale))
    while _visual_tokens(w2, h2) > _IMAGE_MAX_VISUAL_TOKENS:
        scale *= 0.98
        w2, h2 = max(1, round(w * scale)), max(1, round(h * scale))
    return w2, h2


def _image_block_tokens(block: dict) -> int | None:
    """Return the real Anthropic visual-token cost for an image content-block, or None if not an image.

    Claude 4.7+ (Opus 4.8) counts 28×28-px visual patches after downscaling the image — aspect
    preserved — to fit the high-res-tier caps (long edge ≤ 2576px, ≤ 4784 tokens); see the docs at
    build-with-claude/vision and the note on ``_VISUAL_PATCH_PX`` above. PIL reads only the image header
    (lazy open) — no pixel decode — so this is ~0.01ms per call. Falls back to None on any error (missing
    data, unknown format) so the caller can degrade to the char-based estimate.
    """
    if not (isinstance(block, dict) and block.get("type") == "image"):
        return None
    source = block.get("source", {})
    if not isinstance(source, dict) or source.get("type") != "base64":
        return None
    data_b64 = source.get("data")
    if not isinstance(data_b64, str):
        return None
    try:
        from PIL import Image  # PIL is a project dep (pypdfium2 etc); lazy to keep compression.py importable standalone

        img = Image.open(io.BytesIO(base64.b64decode(data_b64)))
        w, h = _fit_to_caps(*img.size)
        return _visual_tokens(w, h)
    except Exception:  # noqa: BLE001
        return None


def bound_image_block(
    block: dict,
    max_long_edge: int = DEFAULT_IMAGE_MAX_LONG_EDGE,
    per_image_ceiling_bytes: int = _PER_IMAGE_CEILING_BYTES,
) -> dict:
    """Downscale one base64 image content-block — pixel AND byte bounded.

    Two gates applied in order:

    1. **Pixel gate** — aspect-preserving resize via ``_fit_to_caps`` to satisfy both
       the long-edge cap (default 2576px, lossless — API downscales larger images to this
       anyway) and the 4784 visual-token cap. If pixels are already in-bounds AND the raw
       byte size is under the ceiling, the original block is returned untouched (no re-encode).

    2. **Byte gate** — ``per_image_ceiling_bytes`` is the BASE64 ceiling (5 MB default;
       conservative vs. the 10 MB direct-API hard cap). Internally compared as raw bytes
       (``raw_ceiling = ceiling * 3 // 4``). If over: compute the exact target long-edge in
       one shot — ``new_long = current_long * sqrt(raw_ceiling / current_bytes) * 0.99`` —
       resize and re-encode once. The 0.99 factor absorbs PNG header overhead so the result
       lands under the ceiling without a loop.

    Never raises — returns the original block on any error.
    """
    if not (isinstance(block, dict) and block.get("type") == "image"):
        return block
    source = block.get("source", {})
    if not isinstance(source, dict) or source.get("type") != "base64":
        return block
    data_b64 = source.get("data")
    if not isinstance(data_b64, str):
        return block
    media_type = source.get("media_type", "image/png")
    try:
        from PIL import Image

        raw = base64.b64decode(data_b64)
        img = Image.open(io.BytesIO(raw))
        w, h = img.size
        tw, th = _fit_to_caps(w, h, long_edge=max_long_edge)

        if img.mode not in ("RGB", "RGBA", "L"):
            img = img.convert("RGB")

        pixels_changed = (tw, th) != (w, h)
        if pixels_changed:
            img = img.resize((tw, th), Image.LANCZOS)

        # --- Byte gate -----------------------------------------------------------
        # per_image_ceiling_bytes is the BASE64 ceiling (what Anthropic enforces).
        # img_bytes / raw are raw (decoded) bytes — 3/4 the size of their base64 repr.
        # All raw-byte comparisons use raw_ceiling = ceiling * 3 // 4.
        is_jpeg = media_type in ("image/jpeg", "image/jpg")
        fmt, out_media = ("JPEG", "image/jpeg") if is_jpeg else ("PNG", "image/png")
        raw_ceiling = per_image_ceiling_bytes * 3 // 4

        if not pixels_changed:
            if len(raw) <= raw_ceiling:
                return block  # original already in-budget — no re-encode needed
            img_bytes = raw
        else:
            buf = io.BytesIO()
            img.save(buf, format=fmt, **({"quality": 85} if is_jpeg else {}))
            img_bytes = buf.getvalue()

        if len(img_bytes) > raw_ceiling:
            # Bounded re-check loop (was a non-convergent single shot): on grainy / posterized
            # content bytes-per-pixel can RISE under downscale so one pass can overshoot. Each
            # iteration scales the long edge toward the target and re-encodes; cap at 8 passes.
            for _ in range(8):
                sw, sh = img.size
                scale = (raw_ceiling / len(img_bytes)) ** 0.5 * 0.9
                scale = min(scale, 0.9)  # force a real drop even when the estimate says ~1.0
                new_long = max(1, int(max(sw, sh) * scale))
                nw = max(1, int(sw * new_long / max(sw, sh)))
                nh = max(1, int(sh * new_long / max(sw, sh)))
                if (nw, nh) == (sw, sh):
                    nw, nh = max(1, sw - 1), max(1, sh - 1)
                img = img.resize((nw, nh), Image.LANCZOS)
                buf = io.BytesIO()
                img.save(buf, format=fmt, **({"quality": 85} if is_jpeg else {}))
                img_bytes = buf.getvalue()
                if len(img_bytes) <= raw_ceiling:
                    break
                if nw <= 1 and nh <= 1:
                    break
            if len(img_bytes) > raw_ceiling:
                # Fail closed: a block that stays over-ceiling is persisted in _messages and
                # would 400 EVERY subsequent turn. Drop it, substitute an explanatory text block.
                logger.warning(
                    "bound_image_block: could not fit image under %d-byte ceiling after 8 passes; dropping block",
                    raw_ceiling,
                )
                return {
                    "type": "text",
                    "text": f"[image dropped: could not fit under the {per_image_ceiling_bytes // (1024 * 1024)}MB size ceiling]",
                }

        out = dict(block)
        out["source"] = {
            **source,
            "data": base64.standard_b64encode(img_bytes).decode(),
            "media_type": out_media,
        }
        return out
    except Exception:  # noqa: BLE001 — an image must never break a tool call
        logger.debug("image bound/resize failed; passing block through unchanged", exc_info=True)
        return block


def bound_image_blocks_adaptive(blocks: list) -> list:
    """Project each image content-block to its granularity CLASS and bound to it (pixel + byte).

    Replaces the static per-tool ``low_image_effort`` cap: the downscale tier is chosen
    PER IMAGE by :func:`image_granularity.classify_block_edge` — a fine-text page routes to
    the high-res ceiling (lossless), a sparse / large-feature image routes to a lower tier
    that saves visual tokens. Non-image blocks and any classification failure fall back to
    the lossless high-res ceiling (``classify_block_edge`` returns FULL on error). Best-effort
    and fail-safe: it never downscales below what the content needs by more than the tier step,
    and errs toward the higher tier on ambiguity.

    Cumulative byte budget: per_image_ceiling = min(5 MB, 32 MB / N) where N = image count,
    so the total never exceeds 32 MB regardless of N. If N > 100 (count cap resize can't fix),
    truncates to the first 100 and appends a warning text block.
    """
    from scigent.kernel.image_granularity import classify_block_edge

    image_blocks = [b for b in blocks if isinstance(b, dict) and b.get("type") == "image"]
    n = len(image_blocks)

    result = list(blocks)
    if n > _IMAGE_COUNT_CAP:
        # Truncate image blocks beyond cap; non-image blocks are kept as-is
        kept = 0
        truncated = []
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "image":
                if kept < _IMAGE_COUNT_CAP:
                    truncated.append(b)
                    kept += 1
                # else: drop the block
            else:
                truncated.append(b)
        truncated.append(
            {
                "type": "text",
                "text": (
                    f"⚠️ {n} images exceeded the {_IMAGE_COUNT_CAP}-image limit; "
                    f"only the first {_IMAGE_COUNT_CAP} are shown."
                ),
            }
        )
        result = truncated
        n = _IMAGE_COUNT_CAP

    ceiling = min(_PER_IMAGE_CEILING_BYTES, _PER_REQUEST_CEILING_BYTES // max(n, 1))
    return [bound_image_block(b, max_long_edge=classify_block_edge(b), per_image_ceiling_bytes=ceiling) for b in result]


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    """Rough token estimate for an assistant/user message list.

    Walks ``content`` only — does NOT account for the system prompt or tool
    schemas. See the module-level note on the ~1.7× drift vs. Anthropic's
    server-side count; the value here is fine for *gating* compression but
    must NOT be quoted as a Claude-window utilisation number.

    Image blocks are costed exactly via Anthropic's tile formula (not char-based) —
    the old code scored 0 for every image block (it only read text/content keys).
    """
    chars = 0
    tokens = 0  # direct token additions for non-text content (images)
    for m in messages:
        c = m.get("content", "")
        if isinstance(c, str):
            chars += len(c)
        elif isinstance(c, list):
            for block in c:
                if isinstance(block, dict):
                    btype = block.get("type")
                    if btype == "image":
                        img_tokens = _image_block_tokens(block)
                        if img_tokens is not None:
                            tokens += img_tokens
                            continue
                    # tool_result content may itself be a list of image or text blocks
                    inner = block.get("content")
                    if isinstance(inner, list):
                        for ib in inner:
                            if isinstance(ib, dict) and ib.get("type") == "image":
                                img_tokens = _image_block_tokens(ib)
                                if img_tokens is not None:
                                    tokens += img_tokens
                                    continue
                            # non-image inner block (text, document, etc.) or malformed image
                            if isinstance(ib, dict):
                                chars += len(str(ib.get("text", ""))) + len(str(ib.get("content", "")))
                            else:
                                chars += len(str(ib))
                        continue
                    chars += len(str(block.get("text", ""))) + len(str(block.get("content", "")))
                else:
                    chars += len(str(block))
        else:
            chars += len(str(c))
    return int(chars / _CHARS_PER_TOKEN) + tokens


# Synthetic user turn that fronts a compaction PAIR. The call sites build the pair; this is shared so
# they stay in sync, and so the load-time over-branch can strip it when it only wants the summary text.
_COMPACT_REQUEST = "Compact the conversation so far so we can continue from a summary."
# Synthetic user turn that CLOSES a compaction pair when the kept head ends on a user message (the
# recall/resume orientation of ``compact_frame``): the next kept message is the assistant continuing.
_COMPACT_RESUME = "Continue from that summary."


# ---------- Session ledger re-injection (SESSION_LEDGER.md section 3) ----------
#
# DESIGN NOTE — "ledger first, summarizer fallback". The session ledger is the PROPER storage of what
# must survive compaction: every compaction / load path below ends by splicing ONE tagged, never-persisted
# ``<session-ledger>`` user->assistant pair into the protected loaded layer, so the ledger is never lost
# however lossy the transcript fold was. The LLM summarizer (``extract_checkpoint_payload``) is kept only
# as the cheap FALLBACK for whatever the (possibly sparse — growth semantics are deferred) ledger does not
# yet hold, and as today's findings/facts miner. ``ledger_sufficient`` is the single seam where the
# summarizer gets reduced later: once it returns True, ``maybe_compress`` skips the LLM summary and uses the
# deterministic ``compress_middle`` floor + the ledger pair; findings/facts mining must then move to the
# close/checkpoint path first (the split is an open question, as are the sufficiency criteria).
# This is deliberately NOT a per-send wire overlay: re-injecting only at compaction/load costs tokens once
# per fold instead of every turn, and never grows a resuming provider's session (the pair reaches that
# worker via ``_force_worker_reseed``).

_LEDGER_ACK = "Ledger noted."
_LEDGER_FLAG = "ledger_context"
_LEDGER_ANCHOR_TAGS = ("<compressed-history>", "<loaded-context>")


def ledger_char_budget(threshold_tokens: int | None) -> int:
    """Char budget of the re-injected ledger = half the compaction summary budget, hard-capped."""
    from scigent.state.session_ledger import MAX_LEDGER_RENDER_CHARS

    if not threshold_tokens:
        return MAX_LEDGER_RENDER_CHARS
    return max(0, min(MAX_LEDGER_RENDER_CHARS, summary_budget_chars(threshold_tokens) // 2))


def ledger_sufficient(view: Any) -> bool:
    """Whether the ledger alone carries what compaction must keep (so the LLM summary can be skipped).

    Always ``False`` for now — growth semantics are deferred, so the ledger may be sparse and the
    summarizer stays the fallback. See the design note above; the criteria are an open question.
    """
    del view
    return False


def _load_ledger_view(agent: ScigentAgent) -> Any | None:
    """The agent's session ledger view, or ``None`` when it cannot be read (never raises)."""
    state_db = getattr(agent, "state_db", None)
    getter = getattr(state_db, "get_ledger_view", None)
    if getter is None:
        return None
    try:
        return getter(agent.session_id)
    except Exception:  # noqa: BLE001 — the ledger read is best-effort; compaction must never fail on it
        logger.warning("session ledger read failed for %s; no ledger pair this time", agent.session_id, exc_info=True)
        return None


def _fork_notice(agent: ScigentAgent) -> str:
    """A ``branch`` fork's child-stub notice (``sessions.fork.fork_children_notice``), or ``""``.

    Rides in the same synthetic pair as the ledger so a fork reseeded from its cloned scigent
    transcript learns, on every load and compaction, that delegations started before the cut live in
    the parent. Never raises.
    """
    state_db = getattr(agent, "state_db", None)
    getter = getattr(state_db, "get_fork_info", None)
    if getter is None:
        return ""
    try:
        info = getter(agent.session_id)
        if not info:
            return ""
        from scigent.sessions.fork import fork_children_notice

        return fork_children_notice(info.get("fork_state")).strip()
    except Exception:  # noqa: BLE001 — best-effort, like the ledger read
        logger.warning("fork notice read failed for %s", agent.session_id, exc_info=True)
        return ""


def render_ledger_block(agent: ScigentAgent) -> str:
    """The compact ``<session-ledger>`` block for ``agent``'s session (plus a fork's child-stub notice),
    or ``""`` when there is nothing to inject (empty/unreadable ledger and no notice)."""
    notice = _fork_notice(agent)
    view = _load_ledger_view(agent)
    rendered = ""
    if view is not None and getattr(view, "nodes", None):
        from scigent.state.session_ledger import render_ledger

        try:
            rendered = render_ledger(
                view, char_budget=ledger_char_budget(getattr(agent, "_compression_threshold_tokens", None))
            ).strip()
        except Exception:  # noqa: BLE001 — a renderer failure must not fail the compaction that called it
            logger.warning("session ledger render failed for %s", agent.session_id, exc_info=True)
            rendered = ""
    return "\n\n".join(part for part in (rendered, notice) if part)


def is_ledger_message(message: Any) -> bool:
    """True for either half of the synthetic ledger pair."""
    return isinstance(message, dict) and bool(message.get(_LEDGER_FLAG))


def _ledger_pair(block: str) -> list[dict[str, Any]]:
    common = {"turn_id": -1, "loaded_context": True, _LEDGER_FLAG: True}
    return [
        {"role": "user", "content": block, **common},
        {"role": "assistant", "content": _LEDGER_ACK, **common},
    ]


def _ledger_insert_index(messages: list[dict[str, Any]], boundary: int) -> int:
    """Where the ledger pair goes: right after the newest ``<compressed-history>``/``<loaded-context>``
    pair that lies INSIDE the protected loaded layer ``[0:boundary]``, else the front (index 0).

    Never past ``boundary``: a pair there would be re-serialized into the close RAW window / mined by
    the next compaction, and an untracked load's pair at the tail is not yet flushed (it would persist).
    """
    for i in range(min(boundary, len(messages)) - 1, -1, -1):
        m = messages[i]
        content = m.get("content")
        if (
            m.get("role") == "assistant"
            and not is_ledger_message(m)
            and isinstance(content, str)
            and content.lstrip().startswith(_LEDGER_ANCHOR_TAGS)
        ):
            return i + 1
    return 0


def _plan_ledger_splice(
    messages: list[dict[str, Any]], block: str, boundary: int
) -> tuple[list[dict[str, Any]], list[int], int | None]:
    """Pure splice plan: ``(new_messages, removed_old_indices, insert_index_in_new_or_None)``."""
    removed = [i for i, m in enumerate(messages) if is_ledger_message(m)]
    kept = [m for m in messages if not is_ledger_message(m)]
    if not block:
        return kept, removed, None
    kept_boundary = boundary - sum(1 for i in removed if i < boundary)
    idx = _ledger_insert_index(kept, kept_boundary)
    return kept[:idx] + _ledger_pair(block) + kept[idx:], removed, idx


def splice_ledger_pair(agent: ScigentAgent, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return ``messages`` with any prior ledger pair removed and ONE fresh pair inserted.

    Pure with respect to ``agent`` (reads its ledger + boundary, mutates nothing); the pair lands right
    after the newest compressed-history/loaded-context pair inside the loaded layer (see
    :func:`_ledger_insert_index`). An empty ledger inserts nothing. Callers that own a live transcript use
    :func:`refresh_ledger_pair`, which also shifts the geometry cursors.
    """
    new_messages, _, _ = _plan_ledger_splice(
        messages, render_ledger_block(agent), getattr(agent, "_context_boundary_idx", 0)
    )
    return new_messages


def refresh_ledger_pair(agent: ScigentAgent) -> bool:
    """Re-splice the ledger pair into ``agent._messages`` as one geometry commit. Returns True on change.

    Called after every compaction / load path (never under the caller's ``_checkpoint_lock`` — it takes
    that lock itself). The pair joins the protected loaded layer (boundary +2) and lies before the flush
    cursor, so it is never persisted as message rows; ``_force_worker_reseed`` carries it to a resuming provider.
    Best-effort: any failure leaves the transcript untouched.
    """
    block = render_ledger_block(agent)  # DB read OUTSIDE the lock
    if not block and not any(is_ledger_message(m) for m in agent._messages):
        return False
    lock = getattr(agent, "_checkpoint_lock", None) or _nullcontext()
    try:
        with lock, agent._transcript_lock():
            old = agent._messages
            boundary = agent._context_boundary_idx
            new_messages, removed, idx = _plan_ledger_splice(old, block, boundary)
            flushed_kept = agent._last_flushed_db_idx - sum(1 for r in removed if r < agent._last_flushed_db_idx)
            if idx is not None and idx > flushed_kept:
                # Would land in the unflushed tail (it would be persisted) — refuse; keep the removal only.
                new_messages, idx = [m for m in old if not is_ledger_message(m)], None
            if not removed and idx is None:
                return False

            def shift(cursor: int | None) -> int | None:
                if cursor is None:
                    return None
                c = cursor - sum(1 for r in removed if r < cursor)
                if idx is not None and c >= idx:
                    c += 2
                return c

            flushed = shift(agent._last_flushed_db_idx)
            safe = shift(getattr(agent, "_last_protocol_safe_idx", agent._last_flushed_db_idx))
            agent._commit_context(
                new_messages,
                boundary=shift(boundary),
                last_extract=shift(agent._last_extract_idx),
                last_flushed=flushed,
                last_protocol_safe=safe,
                first_raw=shift(getattr(agent, "_first_raw_idx", None)),
            )
            agent._force_worker_reseed = True
        return True
    except Exception:  # noqa: BLE001 — re-injection is best-effort; never fail the compaction/load
        logger.warning("session ledger re-injection failed for %s", agent.session_id, exc_info=True)
        return False


def _block_ids(message: dict[str, Any], block_type: str) -> list[str]:
    """The ``id`` (tool_use) / ``tool_use_id`` (tool_result) of every ``block_type`` block in a message's
    LIST content; ``[]`` for string content."""
    content = message.get("content")
    if not isinstance(content, list):
        return []
    key = "id" if block_type == "tool_use" else "tool_use_id"
    return [str(b.get(key)) for b in content if isinstance(b, dict) and b.get("type") == block_type]


def _has_block(message: dict[str, Any], block_type: str) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == block_type for b in content)


def tool_pairing_errors(messages: list[dict[str, Any]]) -> list[str]:
    """Wire-protocol pairing check (pure): every assistant ``tool_use`` id must be answered by a
    ``tool_result`` in the IMMEDIATELY following user message, and every ``tool_result`` must answer a
    ``tool_use`` of the immediately preceding assistant message. Returns position-free problem strings
    (``dangling tool_use <id>`` / ``orphan tool_result <id>``) — empty when the history is valid."""
    errors: list[str] = []
    for i, m in enumerate(messages):
        if m.get("role") == "assistant":
            uses = _block_ids(m, "tool_use")
            if not uses:
                continue
            nxt = messages[i + 1] if i + 1 < len(messages) else None
            answered = set(_block_ids(nxt, "tool_result")) if nxt and nxt.get("role") == "user" else set()
            errors += [f"dangling tool_use {u}" for u in uses if u not in answered]
        elif m.get("role") == "user":
            results = _block_ids(m, "tool_result")
            if not results:
                continue
            prev = messages[i - 1] if i > 0 else None
            asked = set(_block_ids(prev, "tool_use")) if prev and prev.get("role") == "assistant" else set()
            errors += [f"orphan tool_result {r}" for r in results if r not in asked]
    return errors


def _is_turn_start(messages: list[dict[str, Any]], i: int) -> bool:
    """``messages[i]`` opens a new turn: a user message that carries no ``tool_result`` (so it answers
    nothing behind it)."""
    m = messages[i]
    return m.get("role") == "user" and not _has_block(m, "tool_result")


# The two compaction-frame shapes (see ``compact_frame``). ``_FRAME_RECALL_AFTER_REQUEST`` is
# ``[user request, assistant recall]``; ``_FRAME_RESUME_AFTER_RECALL`` is ``[assistant recall, user resume]``.
_FRAME_RECALL_AFTER_REQUEST = "request_recall"
_FRAME_RESUME_AFTER_RECALL = "recall_resume"


def _head_cut_shape(messages: list[dict[str, Any]], k: int) -> str | None:
    """Which frame may follow the kept head ``messages[:k]`` (``None``: no cut here). Only the END of the
    head matters — ``messages[k:]`` up to the tail cut is summarised away, so a ``tool_result`` landing
    there orphans nothing on the wire. A head ending in a tool-free assistant message takes the
    request/recall frame; one ending in ANY user message (the opening ask, or a ``tool_result`` whose
    ``tool_use`` sits just before it inside the head) takes the recall/resume frame. A head ending in an
    assistant ``tool_use`` is never cut: its answer would be summarised away (dangling ``tool_use``)."""
    prev = messages[k - 1]
    if prev.get("role") == "user":
        return _FRAME_RESUME_AFTER_RECALL
    if prev.get("role") == "assistant" and not _has_block(prev, "tool_use"):
        return _FRAME_RECALL_AFTER_REQUEST
    return None


def _tail_cut_shape(messages: list[dict[str, Any]], j: int) -> str | None:
    """Which frame may precede the kept tail ``messages[j:]`` (``None``: no cut here). A tail opening on a
    turn-starting user message follows the request/recall frame; one opening on an assistant message
    (its ``tool_use``, if any, is answered by ``messages[j + 1]`` inside the tail) follows the
    recall/resume frame. A tail opening on a ``tool_result`` is never cut: its ``tool_use`` would be
    summarised away (orphan ``tool_result``)."""
    if _is_turn_start(messages, j):
        return _FRAME_RECALL_AFTER_REQUEST
    if messages[j].get("role") == "assistant":
        return _FRAME_RESUME_AFTER_RECALL
    return None


def compact_frame(first: list[dict[str, Any]], blob: str) -> list[dict[str, Any]]:
    """The synthetic ``turn_id=-1`` pair that carries a ``compress_middle`` blob between the kept ``first``
    and ``last`` ends. Its orientation follows ``first`` (``compress_middle`` picked the tail cut to match):
    after a head ending in a user message it is ``[assistant recall, user resume]``; otherwise (a
    tool-free assistant end, or an empty head) ``[user compact request, assistant recall]``. Either way
    the spliced history alternates roles and splits no tool_use/tool_result pair."""
    recall = {"role": "assistant", "turn_id": -1, "content": f"<compressed-history>\n{blob}\n</compressed-history>\n\n"}
    if first and first[-1].get("role") == "user":
        return [recall, {"role": "user", "turn_id": -1, "content": _COMPACT_RESUME}]
    return [{"role": "user", "turn_id": -1, "content": _COMPACT_REQUEST}, recall]


def compress_middle(
    messages: list[dict[str, Any]],
    *,
    keep_last_pairs: int = 3,
    keep_first_pairs: int = 1,
    respect_turns: bool = True,
) -> tuple[list[dict[str, Any]], str, list[dict[str, Any]]]:
    """Slice a transcript into ``(first_kept, middle_summary_blob, last_kept)``.

    Preserves about the first ``keep_first_pairs`` and last ``keep_last_pairs`` user/assistant message
    pairs VERBATIM, and condenses everything between them into one ``[role]``-prefixed blob (each
    over-long message head/tail-truncated). It does NO message construction: the wire-history caller
    frames the blob with ``compact_frame(first, blob)`` and splices ``first + <frame> + last``.

    ``respect_turns`` (default; the wire-history caller ``maybe_compress``) snaps the message-count cut
    points to tool-PAIR boundaries so that splice is a valid Anthropic history (KR-1). Cuts may fall
    INSIDE a turn (a tool-heavy first or last turn still shrinks): ``first`` grows forward to the nearest
    end that strands no ``tool_use`` (see ``_head_cut_shape``), ``last`` moves back to the nearest start
    that orphans no ``tool_result`` (see ``_tail_cut_shape``), and both must agree on the frame
    orientation so roles alternate across both seams. Of the (at most two) agreeing cut pairs, the one
    summarising more tokens wins. With ``keep_first_pairs=0`` or ``keep_last_pairs=0`` only the
    request/recall frame is allowed (the caller's neighbouring messages are unknown here, and the
    in-flight tail it appends opens with a user ask). If no agreeing cut leaves anything between the
    ends — or the splice would still add a pairing error the input did not have — the result is the
    no-op below. ``collapse_to_narrative`` passes ``False``: it only joins text bodies (no wire
    protocol), so it keeps the plain message-count cut.

    When there is nothing between the kept ends to summarise, the blob is ``""`` and ``first`` holds the
    whole list — callers treat an empty blob as a no-op, or join ``first`` verbatim. Intentionally naive
    in MVP — a future upgrade swaps the blob for a role=synth LLM summary, same boundary.
    """
    keep_first = keep_first_pairs * 2
    keep_last = keep_last_pairs * 2
    n = len(messages)
    if n <= keep_first + keep_last:
        return list(messages), "", []

    # Plain message-count cuts: first = [:k], middle = [k:j], last = [j:].
    k = keep_first
    j = n - keep_last
    if respect_turns:
        shapes = (_FRAME_RECALL_AFTER_REQUEST, _FRAME_RESUME_AFTER_RECALL)
        if not keep_first or not keep_last:
            shapes = (_FRAME_RECALL_AFTER_REQUEST,)
        best: tuple[int, int, int] | None = None  # (middle tokens, k, j)
        for shape in shapes:
            sk = k if not keep_first else next((i for i in range(k, n) if _head_cut_shape(messages, i) == shape), n)
            sj = (
                j if not keep_last else next((i for i in range(j, -1, -1) if _tail_cut_shape(messages, i) == shape), -1)
            )
            if sj > sk:
                cand = (estimate_tokens(messages[sk:sj]), sk, sj)
                if best is None or cand[0] > best[0]:
                    best = cand
        if best is None:
            return list(messages), "", []
        _, k, j = best
        spliced = messages[:k] + compact_frame(messages[:k], "") + messages[j:]
        if set(tool_pairing_errors(spliced)) - set(tool_pairing_errors(messages)):
            # Defensive: never hand back a cut that makes the wire history invalid — keep it verbatim.
            logger.warning("compress_middle: no pairing-safe cut; leaving %d messages uncompressed", n)
            return list(messages), "", []

    first = messages[:k]
    last = messages[j:]
    middle = messages[k:j]

    summary_lines: list[str] = []
    for m in middle:
        role = m.get("role", "?")
        c = m.get("content", "")
        text = c if isinstance(c, str) else flatten_content(c)
        if len(text) > 400:
            text = text[:200] + " […] " + text[-200:]
        summary_lines.append(f"[{role}] {text}")

    return first, "\n".join(summary_lines), last


def flatten_content(content: Any) -> str:
    """Coerce a message ``content`` to a flat string: a plain str passes through; an Anthropic block
    LIST (text / tool_use / tool_result) is rendered to readable text. Used for text joins / token
    estimates over messages that may carry list content (e.g. a reconstituted RAW with tool turns)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(block.get("text", ""))
                elif block.get("type") == "tool_use":
                    parts.append(f"[tool_use {block.get('name', '?')} {block.get('input', {})}]")
                elif block.get("type") == "tool_result":
                    rc = block.get("content", "")
                    parts.append(f"[tool_result {str(rc)[:200]}]")
        return " ".join(parts)
    return str(content)


def _maybe_fold_loaded_layer(agent: ScigentAgent) -> None:
    """j8 path 3 — fold the in-memory loaded-context layer when it dominates the window.

    Impossible-limit trigger (spec): the loaded layer ``_messages[:_context_boundary_idx]`` exceeds
    ``config.impossible_limit_ratio`` (default 0.30) of the *current* total. When it does, collapse the
    ENTIRE loaded layer into ONE narrative blob via ``compress_context_chain`` and replace the slice, so
    the in-memory loaded layer shrinks while the live region ``[boundary:]`` is left untouched.

    The summary-of-summaries is **never persisted** — ``session_contexts`` keeps its granular chain on
    disk; this only compacts the in-memory mirror. Best-effort + host-only (the collapse is an LLM call,
    like path 2's extract); a child or a failed/empty collapse leaves the loaded layer intact.

    Deviation from the spec's "reset _context_boundary_idx to 1": the loaded layer is replaced by a
    role-alternating user->assistant PAIR (boundary -> 2), not a lone message, to keep ``_messages``
    role-alternating — the same invariant ``inject_prior_context`` / ``compress_middle`` rely on.
    """
    if not agent.bg_review_enabled:
        return
    boundary = agent._context_boundary_idx
    if boundary <= 0:
        return
    # Defer to the live-region reach-back when a self-loaded RAW is still pending: that pending raw is
    # folded forward into a PERSISTED summary by maybe_compress's reach-back, not collapsed in-memory here.
    if getattr(agent, "_first_raw_idx", None) is not None:
        return
    loaded = agent._messages[:boundary]
    # total = the maintained running estimate of _messages (the same total maybe_compress gates on);
    # avoids recomputing _api_messages + the ephemeral <memory-context> overlay it may add.
    total_tokens = agent._messages_tokens
    if not total_tokens or estimate_tokens(loaded) / total_tokens <= agent.config.impossible_limit_ratio:
        return
    # The loaded layer is role-alternating [user request, assistant body] pairs; the assistant turns
    # carry the actual context bodies (<loaded-context>/<compressed-history>), the user turns are just
    # synthetic request prompts — collapse the bodies only, via the shared collapser (same LLM-primary +
    # compress_middle fallback used by load_session_context's over-budget branch).
    # The synthetic ledger pair is never folded into the narrative — it is re-spliced fresh below.
    bodies = [m for m in loaded if m.get("role") == "assistant" and not is_ledger_message(m)]
    blob = (
        collapse_to_narrative(router=agent.router, blocks=bodies, threshold_tokens=agent._compression_threshold_tokens)
        if bodies
        else None
    )
    if not blob:
        return  # best-effort: a failed/empty collapse leaves the loaded layer intact
    pair = [
        {"role": "user", "turn_id": -1, "content": _COMPACT_REQUEST, "loaded_context": True},
        {
            "role": "assistant",
            "turn_id": -1,
            "content": f"<loaded-context>\n{blob}\n</loaded-context>",
            "loaded_context": True,
        },
    ]
    removed = boundary - len(pair)  # net shrink of the (already-flushed/skipped) loaded prefix
    # SOFT-1833: the collapse_to_narrative LLM call above ran OUTSIDE the lock (never hold _checkpoint_lock
    # across a long LLM call — that would block every /switch leave-flush and risk a slow-path pile-up).
    # Take the lock ONLY for the splice + cursor commit so a concurrent checkpoint() daemon can't read a
    # torn agent._messages / half-updated cursors. No recompute of boundary/removed is needed here:
    # maybe_compress runs on the single-writer run_conversation thread (ScigentGateway.lock_for keeps it
    # single-in-flight per agent), and checkpoint() only READS _messages — so agent._messages and the
    # boundary are stable across this function's own body; the lock guards the read↔write atomicity, not a
    # concurrent second writer.
    with agent._checkpoint_lock, agent._transcript_lock():
        # ONE atomic geometry commit (SOFT-1833 funnel): new _messages + derived wire/tokens + all cursors.
        # last_flushed: the loaded prefix sits before the persistence cursor (inject bumps it), so shrinking
        # the prefix shifts the cursor back by the same amount — never below the new boundary. The fold does
        # not touch the reach-back marker (first_raw carried through unchanged).
        old_messages = agent._messages
        new_messages = pair + old_messages[boundary:]
        old_safe = getattr(agent, "_last_protocol_safe_idx", agent._last_flushed_db_idx)
        agent._commit_context(
            new_messages,
            boundary=len(pair),
            last_extract=len(pair),  # cursor tracks the boundary
            last_flushed=max(len(pair), agent._last_flushed_db_idx - removed),
            last_protocol_safe=len(new_messages) - (len(old_messages) - old_safe),
            first_raw=agent._first_raw_idx,
        )
        agent._force_worker_reseed = True
    # The fold replaced the whole loaded layer (the old ledger pair with it): re-inject the ledger.
    refresh_ledger_pair(agent)


def _persist_checkpoint(
    state_db: StateDB,
    session_id: str,
    user_id_int: int,
    project_id_int: int,
    payload: dict[str, Any],
    *,
    router: ModelRouter,
    turn_id: int | None,
    delete_raw: bool = False,
) -> None:
    """Persist an extracted checkpoint payload (findings + facts + the context-delta row) OFF the
    critical path — fired on a daemon thread by ``maybe_compress`` so the DB writes never block the
    worker LLM call (the turn only needed the spliced compact_context, done synchronously; the rows
    are best-effort and may land after the turn). When the reach-back folded a self-loaded RAW into
    this summary, ``delete_raw`` supersedes the now-stale raw row ATOMICALLY inside write_checkpoint
    (``supersede_raw``) — so the raw is dropped only if the summary replacement commits (a failure
    rolls both back, no torn state). A write failure is best-effort — it can't fail the turn — but it
    means durable context/findings were NOT written, so it's logged at WARNING rather than swallowed
    silently (a persistent failure is a systemic DB problem with no fallback, and must be visible)."""
    ctx_id: int | None = None
    try:
        result = state_db.write_checkpoint(
            session_id=session_id,
            user_id_int=user_id_int,
            project_id_int=project_id_int,
            findings=payload["findings"],
            facts=payload["facts"],
            compact_context=payload["compact_context"],
            tags=payload["tags"],
            supersede_raw=delete_raw,
        )
        ctx_id = result.get("context_id")
    except Exception:  # noqa: BLE001 — never fail the turn; the raw + summary roll back together atomically
        logger.warning(
            "checkpoint persist failed for session %s — durable context/findings not written", session_id, exc_info=True
        )
    # Embed the summary row's descriptive sentences (from the extractor payload), OUTSIDE the write
    # try — embed_and_store is best-effort and owns its own try/except, so a slow or failed embed
    # can't be mislabeled as a persist failure. ctx_id is None when no compact_context was written
    # (no summary row → nothing to embed).
    if ctx_id is not None:
        embed_and_store(
            router=router,
            state_db=state_db,
            context_id=ctx_id,
            session_id=session_id,
            turn_id=turn_id,
            sentences=payload.get("sentences", []),
        )


def maybe_compress(agent: ScigentAgent) -> None:
    """Preflight compaction orchestrator — called as ``compression.maybe_compress(self)`` from
    ``ScigentAgent.run_conversation`` (preflight, before the worker LLM call).

    Mines the already-persisted region via the LLM (``extract_checkpoint_payload``), splices the
    compact_context summary in SYNC (the turn needs the compressed transcript), and persists the
    findings/facts + context-delta row ASYNC off the critical path; falls back to the deterministic
    compress_middle when extraction yields no summary. j8 path 3 runs first: if the loaded-context
    layer dominates the window, it is folded into one blob before the live-region compression below
    operates on the now-smaller layout.
    """
    from scigent.kernel.bg_review import extract_checkpoint_payload  # lazy: bg_review imports ScigentAgent

    # Part A: gate on the maintained running token total (NOT a recompute of _api_messages).
    if agent._messages_tokens < agent._compression_threshold_tokens:
        return
    # Stage 1: deterministic, non-LLM in-place eviction before the lossy summary path (cheap). Two kinds:
    # aged skill bodies (the largest single injections) and aged tool-result stubs (k6 / SOFT-1723 —
    # stripped to a key-bearing breadcrumb, re-expandable via expand_tool_result; promoted expand content
    # is exempt). Gated behind Part A so the active skill body + the live-tail stubs still COEXIST under
    # budget; only memory pressure trims the older. Recheck — eviction alone may free enough.
    if (agent._evict_old_skill_bodies() + agent._evict_tool_result_stubs()) and (
        agent._messages_tokens < agent._compression_threshold_tokens
    ):
        return
    # j8 path 3 (impossible-limit): fold the loaded-context layer FIRST (in-memory only) so it can't be
    # skipped by the live-region early-returns below, and so the live compression sees the reduced layout.
    _maybe_fold_loaded_layer(agent)
    F = agent._last_flushed_db_idx  # persistence cursor: _messages[0:F] is already in the messages table
    len_pre = len(agent._messages)
    boundary = agent._context_boundary_idx  # the protected loaded-context layer ends here
    first_raw = getattr(agent, "_first_raw_idx", None)
    # Reach back over a self-loaded reconstituted RAW so the LLM summary folds its un-summarised content
    # forward (one-shot). ONLY the LLM-summary path consumes this — it writes a durable summary that
    # supersedes the raw row + advances the boundary past the folded pair. The deterministic fallback
    # below never folds the raw (no durable summary to supersede it): it compresses only [boundary:F].
    start = min(boundary, first_raw) if first_raw is not None else boundary
    # Compress ONLY the already-persisted region. Keep the loaded layer [0:start] and the UNPERSISTED
    # in-flight tail [F:] (the user ask just appended this turn — needed for the imminent LLM call, and not
    # yet durable, so it must never be folded into the summary).
    # The ledger pair lives inside the protected layer, so it is never in [start:F]; filter defensively anyway
    # — it must never reach extract_checkpoint_payload or the compact_context summary.
    region = [m for m in agent._messages[start:F] if not is_ledger_message(m)]
    if len(region) < 2:
        return
    # Findings/facts/summary extraction is host-only (children set bg_review_enabled=False — they must
    # not write findings/facts). A child over the threshold skips the LLM and takes the deterministic
    # compress_middle fallback below.
    summary = None
    payload = None
    # Ledger first, summarizer fallback (see the design note at ``ledger_sufficient``): the LLM summary
    # below runs only while the ledger is not yet sufficient on its own — today always.
    if agent.bg_review_enabled and not ledger_sufficient(_load_ledger_view(agent)):
        budget = summary_budget_chars(agent._compression_threshold_tokens)
        mine_memory = True
        try:
            # SYNC: the LLM call + parse only — the turn needs compact_context for the splice below.
            # mine_from = boundary - start: when we reached back over a reconstituted RAW (start < boundary),
            # summarise the whole region but mine findings/facts ONLY from the live part [boundary:F] — the
            # raw below the boundary was already mined at its source close. 0 when there was no reach-back.
            payload = extract_checkpoint_payload(
                router=agent.router,
                messages=region,
                summary_char_budget=budget,
                mine_from=boundary - start,
                mine_memory=mine_memory,
            )
            summary = payload.get("compact_context")
        except Exception:  # noqa: BLE001 — extraction is best-effort; fall back below
            payload = None
            summary = None
    # SOFT-1833: the extract_checkpoint_payload LLM call above ran WITHOUT _checkpoint_lock (we never hold
    # the lock across a long call). _first_raw_idx is a hand-off: a prior idle-leave checkpoint (or a
    # self-load) SET the marker; this compression CONSUMES it (delete_raw below supersedes that RAW row).
    # The gateway's is_running guard (ScigentGateway._flush_outgoing) fires the LEAVE-FLUSH checkpoint only on
    # an idle session, so no leave-flush checkpoint runs concurrently with this compression (which runs on
    # the active session's own turn). SOFT-1833 C2: the checkpoint() coalesce no longer re-fires on a daemon
    # thread — that trailing re-fire was the one checkpoint entry point the is_running guard did NOT cover,
    # and it could have raced this compression's RAW writer out of order (leaked / prematurely-deleted RAW
    # tip). With the re-fire dropped (a deferred tail is recaptured at the next leave/close instead), there
    # is now no un-gated concurrent RAW writer. The lock still wraps the in-memory splice below as cheap
    # insurance for the _messages read/write against _do_close's own lock-guarded commits.
    # (An earlier value-compare guard here — marker_stable — was both unreachable AND buggy:
    # min(boundary, first_raw)==first_raw made a same-value reach-back rewrite undetectable.)
    with agent._checkpoint_lock, agent._transcript_lock():
        # A shutdown safe-prefix flush can advance both message cursors while the
        # extractor above is running. Snapshot their CURRENT positions only after
        # entering the shared transcript critical section, then translate those
        # positions through the splice below. Using the pre-extract values would
        # regress a committed cursor and make the next flush duplicate rows.
        current_flushed = agent._last_flushed_db_idx
        current_safe = getattr(agent, "_last_protocol_safe_idx", current_flushed)
        assert F <= current_flushed <= current_safe <= len_pre
        # ASYNC (j8 path 2/3 — OFF the critical path): persist findings/facts + the context-delta row on a
        # daemon thread so the DB write never blocks the worker LLM call. delete_raw splices out the RAW row
        # the reach-back folded into this summary (LLM-summary path only), ATOMICALLY inside the write.
        delete_raw = bool(summary and first_raw is not None)
        if payload and (payload["findings"] or payload["facts"] or payload["compact_context"]):
            t = threading.Thread(
                target=_persist_checkpoint,
                args=(
                    agent.state_db,
                    agent.session_id,
                    agent.profile.user_id_int,
                    agent.profile.project_id_int,
                    payload,
                ),
                kwargs={"delete_raw": delete_raw, "router": agent.router, "turn_id": agent._turn_id},
                daemon=True,
                name="ScigentCheckpointWrite",
            )
            agent.state_db.register_bg(t)  # awaited by close_all's flush_background at process exit
            t.start()
        # Capture the pre-splice metrics for the status callback BEFORE the commit overwrites them.
        original_count = len_pre
        tokens_before = agent._messages_tokens
        if summary:
            # Inject as a user->assistant PAIR (mirrors inject_prior_context): the summary reads as the
            # assistant's OWN recall, and the pair keeps _messages role-alternating — a lone user block here
            # would make the in-flight user-ask in [F:] the second consecutive user message.
            # turn_id = -1: this synthetic pair is a SUMMARY of past turns, not a live turn — the same
            # sentinel injected/loaded context uses, so the _turn_id resume max never counts it as a turn.
            recall = f"<compressed-history>\n{summary}\n</compressed-history>\n\n"
            new_messages = (
                agent._messages[:start]
                + [
                    {"role": "user", "turn_id": -1, "content": _COMPACT_REQUEST},
                    {"role": "assistant", "turn_id": -1, "content": recall},
                ]
                + agent._messages[F:]
            )
            # maybe_compress just queued the durable summary row (the async write above); this in-memory
            # pair MIRRORS it, so it JOINS the loaded layer — ALWAYS advance the boundary past it (start + 2),
            # keeping the in-memory loaded layer in lockstep with the DB chain. Normal compression:
            # start == boundary, so the pair protects the live region we just summarised (the NEXT
            # compression won't re-summarise this summary → clean non-overlapping deltas, and close won't
            # re-RAW an already-durable summary). Reach-back: start < boundary, the fold also consumed the
            # reconstituted RAW tail below the boundary.
            new_boundary = start + 2
            # [boundary:F] was just mined (summarize=True) into this pair → it counts as extracted; the
            # cursor tracks the boundary so close/checkpoint won't re-mine it.
            new_last_extract = new_boundary
            # LLM-summary path: any reached-back RAW is superseded by the durable summary (delete_raw above),
            # so the one-shot marker is CONSUMED here — always None afterward (nothing left to fold forward).
            new_first_raw = None
        else:
            # Deterministic fallback (LLM summary unavailable): do NOT fold a reconstituted RAW — that needs
            # a durable summary to supersede its row, which only the LLM path writes. Compress just the live
            # region [boundary:F] (keeping its first/last pairs verbatim), leaving a tracked raw ([0:boundary])
            # protected and its marker valid for a later LLM checkpoint / close to fold. compress_middle is
            # deterministic (no LLM) so building it under the lock adds no LLM-call-in-lock hazard.
            live = [m for m in agent._messages[boundary:F] if not is_ledger_message(m)]
            first, blob, last = compress_middle(live, keep_last_pairs=3, keep_first_pairs=1)
            if not blob:
                # Over threshold but no pairing-safe cut leaves anything to summarise (e.g. one huge
                # in-progress turn): say so — otherwise an over-budget child silently skips compaction.
                logger.info(
                    "maybe_compress: no compressible cut in the live region for %s "
                    "(%d messages, ~%d tokens vs threshold %d); skipping compaction",
                    agent.session_id,
                    len(live),
                    agent._messages_tokens,
                    agent._compression_threshold_tokens,
                )
                return  # nothing compressible in the live region (lock released by the with-block)
            # compact_frame orients the synthetic pair to the head's last role (KR-1: cuts may fall inside
            # a tool-heavy turn), so the splice alternates roles and splits no tool_use/tool_result pair.
            new_messages = agent._messages[:boundary] + first + compact_frame(first, blob) + last + agent._messages[F:]
            new_boundary = agent._context_boundary_idx  # the deterministic fallback never moves the boundary
            # The live region was lossily folded; a _last_extract_idx pushed PAST the boundary (e.g. by a
            # prior /checkpoint) now points at turns that no longer exist distinctly. Clamp it to the
            # boundary so close/checkpoint re-mine the folded region instead of skipping it (content_hash
            # dedups anything already written). The LLM-summary branch re-pins it above.
            new_last_extract = min(agent._last_extract_idx, boundary)
            # An UNTRACKED raw (first_raw >= boundary) sat inside the region we just lossily summarised → its
            # un-summarised form is gone; drop the now-stale marker (close supersedes the old raw row).
            # Otherwise the tracked raw ([0:boundary]) is untouched → carry its marker forward unchanged.
            new_first_raw = None if (first_raw is not None and first_raw >= boundary) else first_raw
        # The only message here without a turn_id is the deterministic compress_middle summary (a synthetic
        # block); every real turn already carries its own. Default it to the -1 sentinel — same as the LLM
        # pair above — so synthetic summaries are never counted as live turns by the _turn_id resume max.
        for m in new_messages:
            m.setdefault("turn_id", -1)
        # ONE atomic geometry commit (SOFT-1833 funnel), under the _checkpoint_lock we already hold:
        # _messages + derived wire/tokens + all four cursors move together or not at all.
        # last_flushed: the synthetic summary block must NOT be re-written (the originals it replaces are
        # already durable from prior turns' _persist), and the unpersisted in-flight tail [F:] MUST still
        # flush — new length minus the still-unpersisted count (len_pre - F) lands the cursor right before it.
        agent._commit_context(
            new_messages,
            boundary=new_boundary,
            last_extract=new_last_extract,
            last_flushed=len(new_messages) - (len_pre - current_flushed),
            last_protocol_safe=len(new_messages) - (len_pre - current_safe),
            first_raw=new_first_raw,
        )
        # h3 PR2: the in-memory transcript diverged from the worker's on-disk SDK JSONL -> force a full
        # reseed next worker call (it must re-send the compressed transcript, not resume the stale one).
        agent._force_worker_reseed = True
    # Both branches (LLM summary and compress_middle fallback) end here: re-inject the session ledger so
    # what it holds survives this compaction verbatim-structured (one pair, inside the protected layer).
    refresh_ledger_pair(agent)
    new_messages = agent._messages
    agent._invalidate_system_prompt()
    try:
        if agent.callbacks.on_status:
            agent.callbacks.on_status(
                "compressed",
                {
                    "original": original_count,
                    "compressed": len(new_messages),
                    "tokens_before": tokens_before,
                    "tokens_after": agent._messages_tokens,
                },
            )
    except Exception:  # noqa: BLE001
        pass
    # NOTE: the atomic write + RAW-splice (LLM-summary reach-back) runs on the async _persist_checkpoint
    # thread fired above — off the critical path — and the in-memory _first_raw_idx marker is cleared sync
    # there. The compress_middle FALLBACK path (summary is None) never folds the raw: a tracked raw stays
    # protected with its marker intact for a later checkpoint, while an untracked raw (already in the
    # compressed live region) had its marker cleared above since its un-summarised form is gone.


_CHAIN_COLLAPSE_PROMPT = """\
You are SCIGENT's session-context compactor. You are given a chronological series of context
checkpoints from a research session and its ancestor sessions (oldest first), each
summarising a slice of past work. Together they have grown too long to load verbatim.

Collapse them into a SINGLE coherent narrative that preserves what a future session must
know: the research question(s), the key decisions and constraints, the findings and
conclusions reached, and the current state plus any open threads. Drop redundancy and
play-by-play detail; keep durable substance, and prefer the most recent state when earlier
checkpoints were later revised or superseded.

Return ONLY the narrative prose (no markdown fence, no preamble, no headings). Aim for
atmost __BUDGET_CHARS__ characters.
"""


def compress_context_chain(
    *,
    router: ModelRouter,
    chain: list[str],
    role: str = "classifier",
    threshold_tokens: int | None = None,
) -> str | None:
    """Collapse a ``session_contexts`` chain into one narrative (j10 load-time compression).

    Called by ``ScigentAgent.load_session_context`` (over-budget chain on load), the crash-net self-heal
    (once per ~threshold-sized group of the transcript), and the j8 loaded-layer fold. ONE router call
    over the concatenated chain.

    Char-budgeted output — the SAME formula as ``extract_checkpoint_payload``: ``summary_budget_chars(
    threshold_tokens)`` = 10% of the compression threshold × CHARS_PER_TOKEN (4000 chars when no threshold
    is given), stated in the prompt as a char budget and enforced as ``max_tokens = budget /
    CHARS_PER_TOKEN`` (≈ 0.1 × threshold tokens). Callers feed ~threshold-sized input, so 10%-of-threshold
    is also ~10% of the input. The input is first capped to the extractor model's ~200K-token window
    (head/tail) so it can't overflow. Returns the narrative, or ``None`` on an empty chain / router error /
    empty response. Best-effort: never raises.
    """
    blocks = [c for c in chain if c and c.strip()]
    if not blocks:
        return None
    joined = "\n\n---\n\n".join(blocks)
    _cap = real_tokens_to_chars(200_000)  # extractor window in chars — head/tail so we never overflow it
    if len(joined) > _cap:
        _half = _cap // 2
        joined = joined[:_half] + "\n\n[... truncated ...]\n\n" + joined[-_half:]
    # Output = 10% of the compression threshold (same as the compaction summary). Callers chunk to
    # ~threshold-sized input, so this is also ~10% of the input; the resulting tip is < threshold, so a
    # loaded summary can't itself re-trigger compaction. budget_chars / CHARS_PER_TOKEN is the token cap.
    budget_chars = summary_budget_chars(threshold_tokens) if threshold_tokens else 4000
    max_tokens = max(1, int(budget_chars / _CHARS_PER_TOKEN))
    try:
        resp = router.send(
            role=role,
            system=_CHAIN_COLLAPSE_PROMPT.replace("__BUDGET_CHARS__", str(budget_chars)),
            messages=[{"role": "user", "content": joined}],
            tools=None,
            max_tokens=max_tokens,
        )
    except Exception:  # noqa: BLE001 — collapse must never fail the caller
        return None
    text = (resp.text or "").strip()
    return text or None


def collapse_to_narrative(
    *, router: ModelRouter, blocks: list[dict[str, Any]], role: str = "classifier", threshold_tokens: int | None = None
) -> str | None:
    """Collapse a list of context blocks (``{role, content}``) into ONE narrative.

    LLM primary — ``compress_context_chain`` over the block contents (``threshold_tokens`` hard-caps the
    output below the compression threshold) — with a deterministic ``compress_middle`` fallback when the
    LLM is unavailable or returns nothing, so an over-budget set still shrinks rather than being kept
    verbatim. Returns the narrative, or ``None`` when there is nothing to collapse.

    Shared by ``ScigentAgent.load_session_context`` (collapse an over-budget chain on load), the crash-net
    self-heal, and j8 path 3 (``_maybe_fold_loaded_layer`` — fold the in-memory loaded layer).
    """
    contents = [b.get("content") for b in blocks]
    if not contents:
        return None
    narrative = compress_context_chain(router=router, chain=contents, role=role, threshold_tokens=threshold_tokens)
    if narrative:
        return narrative
    # LLM unavailable/empty → deterministic fallback: summarise the blocks' middle and join the kept-
    # verbatim ends around the blob (the caller re-wraps the result in its own loaded-context framing).
    # Below the keep threshold this returns the blocks verbatim (first holds all, blob "").
    # respect_turns=False: these are text bodies joined into prose, not a wire history (see compress_middle).
    first, blob, last = compress_middle(blocks, keep_last_pairs=4, keep_first_pairs=0, respect_turns=False)
    parts = [b.get("content", "") for b in first]
    if blob:
        parts.append(blob)
    parts += [b.get("content", "") for b in last]
    narrative = "\n\n".join(p for p in parts if p)
    return narrative or None

"""Best-effort per-sentence embedding of a context delta (emb2, SOFT-1730).

The single orchestration seam between the **model router** (which owns the metered, telemetered
embedding call — see ``ModelRouter.embed``) and the **state DB** (which owns storage + the cost
ledger). This helper is the *only* best-effort catch site: ``router.embed`` returns ``None`` when
embeddings are disabled (no ``OPENAI_API_KEY``) and otherwise **propagates** provider errors, so
this function can tell "disabled" (skip, no cost) from "call failed" (warn) — and a flaky embedding
endpoint can never break, delay, or roll back the durable context write it runs *after*.
"""

from __future__ import annotations

import logging
import os
import time
from typing import TYPE_CHECKING

from openai import APITimeoutError, RateLimitError

if TYPE_CHECKING:
    from scigent.model.router import ModelRouter
    from scigent.state.db import StateDB

logger = logging.getLogger(__name__)

# SOFT-1968: write-path (async) retry for a rate-limited embed. OpenAI embedding limits reset on a
# ~per-minute rolling window, so on a 429 we wait one window and retry rather than back off in
# milliseconds (which would exhaust the attempts before the window clears). This path is ALWAYS off
# the turn's critical path — mid-session checkpoints run on a daemon thread, and the session-close
# flush is behind the CLI's "finishing background work…" note — so a minute-scale wait is acceptable
# here (the READ path, _embed_query, deliberately does NOT retry: a search just degrades to lexical).
RATE_LIMIT_WINDOW_S = float(os.environ.get("SCIGENT_EMBED_RATE_LIMIT_WINDOW_S", "60"))
EMBED_MAX_ATTEMPTS = int(os.environ.get("SCIGENT_EMBED_MAX_ATTEMPTS", "3"))  # 1 initial + 2 waited retries

# SOFT-2844: an embed that TIMES OUT is retried on the same attempt budget as a 429 — it is just as
# transient, and swallowing it (the old bare-`except Exception` path) silently degraded a context to
# sentence-only/lexical for a slow-or-unreachable endpoint. The WAIT differs deliberately: the 429
# wait is sized to the provider's per-minute limit RESET, which a timeout has nothing to do with, so
# waiting a full window here would just stall the flush for minutes on a blip. A short pause is the
# right shape for a timeout; the retry decision is what matters, not the duration.
TIMEOUT_RETRY_WAIT_S = float(os.environ.get("SCIGENT_EMBED_TIMEOUT_RETRY_WAIT_S", "2"))

# embed_status sentinels (SOFT-1833 #3) — recorded on each session_context_embeddings row so a
# boot-time backfill can tell a TRANSIENT failure (retry) from an intentionally-DISABLED write
# (never retry) from a good row. The DB stores these as plain strings (no import from db.py — the
# value simply flows through store_context_embedding), and the backfill query filters on them. A row
# that exhausts the SOFT-1968 retries above lands 'failed' (backfill-eligible), not 'disabled'.
EMBED_STATUS_OK = "ok"  # embedding stored (embedding NOT NULL) — with-vectors write path
EMBED_STATUS_DISABLED = "disabled"  # no OPENAI_API_KEY; sentence-only — NOT eligible for backfill
EMBED_STATUS_FAILED = "failed"  # embed attempt raised; sentence-only — ELIGIBLE for backfill


def embed_and_store(
    *,
    router: ModelRouter,
    state_db: StateDB,
    context_id: int,
    session_id: str,
    turn_id: int | None,
    sentences: list[str],
) -> None:
    """Store the delta's descriptive ``sentences`` (the extractor payload's ``sentences`` field) against
    ``context_id`` — with their embeddings when available — and ledger the embedding cost.

    ``turn_id`` rides onto the cost-ledger row and decides per-case attribution (SOFT-1978): pass the LIVE
    turn for a mid-turn embed whose cost belongs to that user turn (the ``checkpoint`` / ``maybe_compress``
    sites), or ``None`` for a session-level artifact not owned by any turn (the ``_do_close`` teardown embed).
    ``None`` files the cost under the NULL-turn convention — ``session_cost_usd_for_turns`` (``turn_id BETWEEN
    lo AND hi``) EXCLUDES it from every per-case range, while the turn-agnostic ``session_cost_usd`` still
    counts it in the session total. A close embed on the last live turn would otherwise inflate the last
    case's report-time cost.

    The caller passes the sentences directly (they are NOT stored on the ``session_contexts`` row —
    ``tags`` there is the display keyword set). The ``sentence`` rows are the LEXICAL /recall source, so
    they are persisted UNCONDITIONALLY (v7): even when embeddings are disabled (``router.embed`` → None, no
    ``OPENAI_API_KEY``) or the embed call fails, the sentences still land (``embedding``/``dims``/``model``
    NULL) so lexical recall keeps working in the FTS-only degrade path. Only a successful embed persists the
    vectors and a cost-ledger row. No-op when ``sentences`` is empty.

    Best-effort by contract: any failure is logged at WARNING and swallowed (never raised into the
    caller's durable-write path). A failed embed leaves the sentence rows WITHOUT partial vectors —
    ``store_context_embedding`` runs in one transaction, sentence-only when no vectors are supplied.

    SOFT-1968: a rate-limited (429) embed is RETRIED — up to ``EMBED_MAX_ATTEMPTS``, waiting one
    ``RATE_LIMIT_WINDOW_S`` (~the OpenAI per-minute window) between attempts — so a transient limit
    recovers its vectors instead of silently degrading to sentence-only. Safe to block here: this write
    path is off the turn's critical path (see module docstring). ``router.embed`` returning ``None``
    (no key) is not a failure — it breaks immediately, no wait.

    SOFT-2844: an ``APITimeoutError`` retries on that SAME attempt budget, for the same reason (a slow
    or briefly unreachable endpoint is transient, and swallowing it silently cost the context its
    vectors). It waits ``TIMEOUT_RETRY_WAIT_S`` rather than a full rate-limit window — the window is
    sized to a 429's limit RESET, which is meaningless for a timeout. After the attempts are exhausted,
    or on any OTHER provider error, it drops to sentence-only exactly as before.
    """
    if not sentences:
        return
    result = None
    failed = False  # SOFT-1833 #3: set when the embed ultimately fails → row lands 'failed' (backfill-eligible)
    for attempt in range(1, EMBED_MAX_ATTEMPTS + 1):
        try:
            result = router.embed(sentences)  # None when disabled (no key); PROPAGATES provider errors
            break
        except (RateLimitError, APITimeoutError) as exc:
            # Both are TRANSIENT, so both retry on the shared attempt budget; only the wait differs
            # (see TIMEOUT_RETRY_WAIT_S — a 429 waits out the provider's limit window, a timeout does not).
            rate_limited = isinstance(exc, RateLimitError)
            kind = "rate-limited" if rate_limited else "timed out"
            wait_s = RATE_LIMIT_WINDOW_S if rate_limited else TIMEOUT_RETRY_WAIT_S
            if attempt >= EMBED_MAX_ATTEMPTS:
                failed = True  # exhausted the waited retries → sentence-only, but ELIGIBLE for backfill
                logger.warning(
                    "embed %s after %d attempts for context_id=%s; storing sentences without "
                    "vectors (semantic recall skipped)",
                    kind,
                    attempt,
                    context_id,
                )
                break
            logger.warning(
                "embed %s (attempt %d/%d) for context_id=%s; waiting %.0fs then retrying",
                kind,
                attempt,
                EMBED_MAX_ATTEMPTS,
                context_id,
                wait_s,
            )
            time.sleep(wait_s)
        except Exception:  # noqa: BLE001 — other provider error: don't wait, degrade to sentence-only now
            failed = True  # embed raised (non-429) → sentence-only, ELIGIBLE for backfill
            logger.warning(
                "embed failed for context_id=%s; storing sentences without vectors", context_id, exc_info=True
            )
            break
    try:
        if result is None:  # disabled or failed — persist the lexical source alone, no vectors, no cost
            # embed_status sentinel: "failed" rows are eligible for backfill re-embed; "disabled" rows
            # (no key, an intentional degrade) are NOT, so the backfill never surprise-spends on them.
            status = EMBED_STATUS_FAILED if failed else EMBED_STATUS_DISABLED
            state_db.store_context_embedding(context_id, sentences, vectors=None, model=None, embed_status=status)
            return
        state_db.store_context_embedding(
            context_id,
            sentences,
            vectors=result.vectors,
            model=result.model,
            embed_status=EMBED_STATUS_OK,
        )
        state_db.log_cost(
            session_id=session_id,
            turn_id=turn_id,
            provider="openai",
            role="embeddings",
            model=result.model,
            input_tokens=result.input_tokens,
            usd=result.usd,
        )
    except Exception:  # noqa: BLE001 — best-effort: storing must never break the durable write path
        logger.warning("embed_and_store failed for context_id=%s", context_id, exc_info=True)


def _release_claim(state_db: StateDB, row_ids: list[int]) -> None:
    """Revert claimed backfill rows ``'claiming' → 'failed'`` (best-effort, C3).

    Wraps ``state_db.release_claimed_embedding_rows`` in its own swallow so a failure to un-claim can't
    crash the boot sweep — the worst case is a row stuck ``'claiming'`` (logged), which a manual re-run
    or a future release can recover, and which is strictly better than leaking the exception into the
    fire-and-forget backfill thread.
    """
    if not row_ids:
        return
    try:
        state_db.release_claimed_embedding_rows(row_ids)
    except Exception:  # noqa: BLE001 — best-effort: an un-claim failure must never crash the caller
        logger.warning("backfill: releasing %d claimed rows back to 'failed' failed", len(row_ids), exc_info=True)


def backfill_failed_embeddings(*, router: ModelRouter, state_db: StateDB, limit: int) -> int:
    """Re-embed sentence rows that a TRANSIENT failure left un-vectored (SOFT-1833 #3).

    The retry counterpart to ``embed_and_store``'s ``"failed"`` write path: pulls up to ``limit``
    candidate rows (candidates are selected by ``embed_status='failed'`` alone — the status sentinel is
    the single source of truth; never the intentionally ``'disabled'`` ones, never already-good, legacy-
    NULL, or in-flight ``'claiming'`` rows), re-embeds them in ONE metered ``router.embed`` batch, fills
    each row in via ``update_embedding_row`` (which flips it ``'claiming' → 'ok'`` + mirrors to vec0),
    and ledgers the embed cost like the success path — one cost row per metered call, attributed to the
    first candidate's session. Returns the number of rows re-embedded (0 when nothing was eligible or
    the embed was a no-op/failure).

    C3 (PR #287 review): ``find_failed_embedding_rows`` ATOMICALLY CLAIMS the rows it returns
    (``'failed' → 'claiming'``) so two concurrent gateways can't pull, embed, and bill the same
    sentences twice. This function owns closing that claim: on a successful re-embed the row is flipped
    ``'claiming' → 'ok'``; on ANY failure (``router.embed`` raised, or a row update failed mid-loop) the
    still-``'claiming'`` rows are reverted to ``'failed'`` via ``release_claimed_embedding_rows`` so the
    next sweep retries them — a claimed row is NEVER left stuck ``'claiming'``.

    Best-effort by contract (mirrors ``embed_and_store``): any failure is logged at WARNING and
    swallowed. A STILL-transient embed failure simply propagates out of ``router.embed`` and is
    caught here — the rows are un-claimed back to ``'failed'`` and retried on the next run (they are
    NEVER flipped to ``'ok'`` on failure). ``router.embed`` returning None (no ``OPENAI_API_KEY``)
    is likewise a no-op: nothing to retry against with embeddings disabled — the claim is released.
    """
    if limit <= 0:
        return 0
    try:
        candidates = state_db.find_failed_embedding_rows(limit)
    except Exception:  # noqa: BLE001 — best-effort: a query failure must not crash the caller/boot thread
        logger.warning("backfill: find_failed_embedding_rows failed", exc_info=True)
        return 0
    if not candidates:
        return 0
    claimed_ids = [c["id"] for c in candidates]

    sentences = [c["sentence"] for c in candidates]
    try:
        result = router.embed(sentences)  # None when disabled; PROPAGATES provider errors (still-transient)
    except Exception:  # noqa: BLE001 — still failing: revert the claim to 'failed' for the next run, don't flip to 'ok'
        logger.warning(
            "backfill: re-embed of %d rows failed; reverting claim to 'failed'", len(candidates), exc_info=True
        )
        _release_claim(state_db, claimed_ids)
        return 0
    if result is None:  # embeddings disabled (no key) — nothing to backfill against; release the claim
        _release_claim(state_db, claimed_ids)
        return 0

    # I2 (PR #287 review): a provider returning FEWER vectors than sentences would let zip() silently drop
    # the tail rows — they'd stay claimed (then stranded) while the full-batch cost is logged, and be
    # re-embedded + re-billed forever. OpenAI is strictly 1:1, so a mismatch is a contract violation, not
    # a graceful-degrade case: assert it. The except below reverts the whole claim so nothing is stranded.
    updated = 0
    try:
        assert len(result.vectors) == len(candidates), (
            f"embed returned {len(result.vectors)} vectors for {len(candidates)} sentences"
        )
        for cand, vector in zip(candidates, result.vectors):
            state_db.update_embedding_row(cand["id"], vector, result.model)
            updated += 1
    except Exception:  # noqa: BLE001 — best-effort: a persistence failure must never crash the caller
        logger.warning("backfill: persisting re-embedded rows failed after %d updates", updated, exc_info=True)
        # Rows already flipped to 'ok' (0..updated-1) are done; release the still-'claiming' tail so the
        # un-embedded rows revert to 'failed' and get retried (release only touches 'claiming' rows).
        _release_claim(state_db, claimed_ids)
    # Ledger the embed spend in its OWN best-effort try (SOFT-1833 review): the metered router.embed call
    # already happened above, so the cost row MUST be written even if a row-update raised mid-loop — else
    # real spend is silently under-reported. One metered call → one cost row, attributed to the first
    # candidate's session. turn_id is None: a backfill isn't a turn.
    try:
        state_db.log_cost(
            session_id=candidates[0]["session_id"],
            turn_id=None,
            provider="openai",
            role="embeddings",
            model=result.model,
            input_tokens=result.input_tokens,
            usd=result.usd,
        )
    except Exception:  # noqa: BLE001 — best-effort: a ledger failure must never crash the caller
        logger.warning("backfill: log_cost failed", exc_info=True)
    return updated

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

# embed_status sentinels recorded on each session_context_embeddings row: a good row, a write with
# embeddings disabled, or an embed that failed after its retries.
EMBED_STATUS_OK = "ok"  # embedding stored (embedding NOT NULL) — with-vectors write path
EMBED_STATUS_DISABLED = "disabled"  # no OPENAI_API_KEY; sentence-only
EMBED_STATUS_FAILED = "failed"  # embed attempt raised; sentence-only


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
    failed = False  # set when the embed ultimately fails → row lands 'failed'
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
                failed = True  # exhausted the waited retries → sentence-only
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
            failed = True  # embed raised (non-429) → sentence-only
            logger.warning(
                "embed failed for context_id=%s; storing sentences without vectors", context_id, exc_info=True
            )
            break
    try:
        if result is None:  # disabled or failed — persist the lexical source alone, no vectors, no cost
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


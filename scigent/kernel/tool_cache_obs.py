"""Kernel-layer observability wrapper for the tool-result cache (k4 / k8, SOFT-1721 / SOFT-1725).

Owns the two worker-seam obs1 concerns the ``scigent.tool_cache`` storage library deliberately can't:

* :meth:`ToolCacheObserver.drain_worker_events` — reconstructs a ToolPre/ToolPost span pair per worker
  ``tool_event`` after ``router.send`` returns (the kernel never sees the SDK's individual tool calls
  live), carrying the cache facts (``cache_hit`` / ``tokens_saved`` / ``tokens_revealed``) as attributes
  of that Post. There is NO separate ToolCacheSpan — a cache event IS an attribute of the tool call.
* :meth:`ToolCacheObserver.expand` — reveals one stubbed level AND writes the ``expand_tool_result``
  ``tool_audit`` row. The reveal itself lives in ``scigent.tool_cache.expand_for_session``; this is the thin
  audit skin. The drill's SPAN is emitted by the CALLER (kernel seam: a Pre/Post pair in
  ``_invoke_tool``; worker seam: drain, from the ``internal`` ToolEvent the expand wire appends).

Extracted from :class:`~scigent.kernel.agent.ScigentAgent` so the god-object no longer carries it. This is a
COHESION move, not a layer move: it stays kernel-side (it needs the router's instrument, the state DB
ledger, and the ``router.send`` lifecycle — none of which belong in a partition-scoped cache).

Correlation seam (design option B): the mutable per-turn triple (``trace_id`` / ``llm_call_id`` /
``turn_id``) lives in a single :class:`TurnTrace` value object that the agent and this observer hold **by
reference**, so the observer always reads THIS turn's ids with no stale copy and no back-reference into the
agent. The stable dependencies (router, state DB, config, profile, session id) are injected once by value.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from scigent.telemetry.instrument import ToolPostSpan, ToolPreSpan
from scigent.tool_cache import TOOL_NAME, expand_for_session

logger = logging.getLogger(__name__)


@dataclass
class TurnTrace:
    """The current request's correlation triple — the single source of truth shared by
    :class:`~scigent.kernel.agent.ScigentAgent` and its :class:`ToolCacheObserver` by reference (design B).

    All three are TRANSIENT obs1 (SOFT-1706) state: ``trace_id`` is re-minted per user request at the top
    of ``run_conversation``; tool/cache spans parent under ``llm_call_id`` (the LLM span in flight);
    ``turn_id`` advances within the request. Never persisted, never rehydrated.

    INVARIANT (SOFT-1330): sharing this as mutable instance state — and having the tool threads' LATE reads
    always see THIS turn's ids — is safe ONLY because turns are strictly single-in-flight per agent
    (``SessionRegistry.lock_for`` wraps the whole ``run_conversation``; busy-mode steer/queue/interrupt
    folds into the current turn and never re-enters). The agent exposes ``_trace_id`` / ``_active_llm_call_id``
    / ``_turn_id`` as properties over this object for backward compatibility.
    """

    trace_id: str = ""
    llm_call_id: str = ""
    turn_id: int = 0


class ToolCacheObserver:
    """Reconstructs worker-seam tool spans + writes the expand audit row.

    Construction takes the STABLE deps by value and the mutable :class:`TurnTrace` by reference::

        obs = ToolCacheObserver(router=..., state_db=..., config=..., profile=..., session_id=..., trace=...)
    """

    def __init__(
        self, *, router: Any, state_db: Any, config: Any, profile: Any, session_id: str, trace: TurnTrace
    ) -> None:
        self._router = router
        self._state_db = state_db
        self._config = config
        self._profile = profile
        self._session_id = session_id
        self._trace = trace

    # -- the expand_tool_result wire: reveal one level + write the audit row (NO span here) --

    def expand(self, keys: list[str] | str, *, seam: str = "worker") -> tuple[str, bool]:
        """The kernel-side ``expand_tool_result`` reveal (k8, SOFT-1725): open ONE more level of one OR MORE
        stubbed cached results (batched, parallel) AND write its ``tool_audit`` row. Shared by BOTH seams —
        the kernel-direct ``_invoke_tool`` intercept and the worker's ``on_expand`` callback — so one call
        site owns both the reveal and its audit.

        Why the wire needs its OWN audit write: a normal worker tool's ``tool_audit`` row is written by the
        ``can_use_tool`` gate callback (``ScigentAgent._audit_worker_call``). The expand wire is deliberately
        allowlisted PAST that gate (it only surfaces data the worker already had), so it never reaches the
        gate — and would otherwise be invisible to the observability ledger (adoption / debug / cost
        attribution). Gate-bypass is a PERMISSION decision; it must not also silently drop OBSERVABILITY.

        The drill's obs1 SPAN is NOT emitted here — it rides a ToolPre/ToolPost pair (with
        ``tokens_revealed``) built by the caller: inline in ``_invoke_tool`` on the kernel seam, and in
        :meth:`drain_worker_events` on the worker seam (from the ``internal`` ToolEvent the expand wire
        appends). Best-effort: an audit fault never breaks the drill.

        Returns ``(text, ok)``: the revealed level (a fixed re-run sentinel when the reveal soft-fails) and
        ``ok`` — the SAME success written to the ``tool_audit`` row (``False`` iff ``expand_for_session``
        raised). Callers use ``ok`` for their span's success so the span and the audit row agree; the worker
        seam that only needs the text takes ``[0]``.
        """
        if isinstance(keys, str):
            keys = [keys]
        started = time.perf_counter()
        success, error = True, None
        try:
            text = expand_for_session(
                keys,
                user_id=self._profile.user_id,
                project_id=self._profile.project_id,
                config=self._config,
                state_db=self._state_db,
                session_id=self._session_id,
            )
        except Exception as exc:  # noqa: BLE001 — a drill must NEVER crash a turn. expand_for_session is
            # contracted never-raise, but guard here too: the kernel-direct intercept returns this straight
            # into the unguarded single-tool dispatch fast path, and the audit row below must still be
            # written on a fault (gate-bypass must not drop observability).
            logger.warning("expand_tool_result failed for keys %r", keys, exc_info=True)
            text = "expand failed (transient error) — re-run the tool to regenerate these results."
            success, error = False, repr(exc)
        elapsed_ms = (time.perf_counter() - started) * 1000  # float ms — sub-ms drills keep precision
        try:
            self._state_db.log_tool_call(
                session_id=self._session_id,
                turn_id=self._trace.turn_id,
                user_id_int=self._profile.user_id_int,
                tool_name=TOOL_NAME,
                args={"keys": keys},
                result_summary=f"(expand wire · {seam} · {len(keys)} keys)",
                success=success,
                latency_ms=int(elapsed_ms),
                error=error,
                # expand_for_session returns plain text, not an {ok}-contract dict — there's no separate
                # payload verdict to fold, so effective_ok IS success here, same as the kernel-direct
                # expand call site's (boundary_ok, drill_ok) pair (agent.py's _invoke_tool expand branch).
                effective_ok=success,
            )
        except Exception:  # noqa: BLE001 — audit is best-effort; the wire must never break on a log fault
            logger.warning("Failed to audit expand_tool_result call", exc_info=True)
        return text, success

    # -- worker-seam post-return: reconstruct a ToolPre/ToolPost span pair per tool_event --

    def drain_worker_events(self, response: Any) -> None:
        """k4/k8 (SOFT-1721/1725): turn the worker's ``response.tool_events`` into obs1 tool spans.

        The claude_code handler buffers each SDK-run tool call into ``response.tool_events`` (ToolEvent
        shape: key/name/args/result/raw_len/is_error/cache_hit/internal). The kernel never saw these calls
        live (the SDK ran its own loop), so here — the single post-processing path both send call sites
        converge to — we reconstruct ONE span per event as a ToolPre/ToolPost pair sharing a fresh call_id,
        parented under the worker LLM span (``response.call_id``). The cache facts ride the Post:

        * a served **hit** → ``cache_hit=True`` + ``tokens_saved`` (raw kept out of context; ``raw_len``
          rode the event, so no raw here) — a real **miss** (cache-consulted, ``cache_active``) →
          ``cache_hit=False`` + the stub-live ``tokens_saved`` (raw put in cache MINUS the served stub;
          the dominant path — C4#4);
        * an **uncacheable** tool (``cache_active`` False: no partition / volatile / internal) → ``cache_hit``
          stays None so it never counts as a hit OR a miss (parity with the kernel seam — both sinks gate on
          ``is not None``, so a false ``cache_hit=False`` would inflate the miss count — C4#1);
        * the **expand** drill wire (``internal``) → ``tokens_revealed`` (a drill ADDS context), and
          ``cache_hit`` stays None (it isn't a cache hit/miss);
        * an errored tool (``is_error``) → ``success=False``, no cache facts.

        Pre/Post are emitted back-to-back with ``latency_ms=0`` — the kernel has no live timing for a
        worker call (that lives in the SDK's own APM); a per-tool ``latency_ms`` on ToolEvent could carry it
        later. k6 still consumes ``tool_events`` for the recorded transcript; this method only spans them.
        """
        inst = self._router._instrument
        if not inst.has_sinks:
            return
        parent = response.call_id or None
        for ev in response.tool_events or []:
            name = ev.get("name", "")
            internal = bool(ev.get("internal"))  # the k8 expand drill wire
            is_error = bool(ev.get("is_error"))
            cache_active = bool(ev.get("cache_active"))  # C4#1: was the call actually cache-consulted?
            cache_hit = bool(ev.get("cache_hit"))
            result = ev.get("result", "") or ""
            # C4#1: tri-state cache_hit mirroring the kernel seam — None when the tool was NOT cache-consulted
            # (uncacheable / internal / errored), else True/False for the served hit vs. real miss. Both sinks
            # gate on ``is not None``, so a false ``cache_hit=False`` on an uncacheable tool would inflate the
            # miss count and corrupt the hit-rate.
            post_cache_hit = None if (internal or is_error or not cache_active) else cache_hit
            # C4#4: tokens_saved on BOTH cache-consulted paths. On a HIT the raw stayed out of context entirely;
            # on the (dominant) MISS the raw was put in the cache and only the shorter stub was served — either
            # way the saving is ``raw_len - served_len`` (bytes → ~tokens //4), consistent with the kernel
            # _invoke_tool miss-path tokens_saved. Never negative (a stub can't exceed the raw). 0 on the
            # uncacheable / internal / errored paths (no cache envelope to save against).
            tokens_saved = max(0, (int(ev.get("raw_len", 0)) - len(result)) // 4) if post_cache_hit is not None else 0
            call_id = inst.new_call_id()
            inst.emit(
                ToolPreSpan(
                    call_id=call_id,
                    tool_name=name,
                    args=ev.get("args", {}) or {},
                    session_id=self._session_id,
                    turn_id=self._trace.turn_id,
                    trace_id=self._trace.trace_id,
                    parent_span_id=parent,
                )
            )
            inst.emit(
                ToolPostSpan(
                    call_id=call_id,
                    tool_name=name,
                    success=not is_error,
                    latency_ms=0,  # worker latency lives in the SDK's APM; a ToolEvent.latency_ms could carry it later
                    result_chars=len(result),
                    error=(result if is_error else None),
                    trace_id=self._trace.trace_id,
                    parent_span_id=parent,
                    result=result,  # obs5: the served body (1:1 what the model saw); sink persists it only when verbose
                    cache_key=ev.get(
                        "key", ""
                    ),  # F7: the partition key that correlates a hit to its cache entry (parity w/ kernel-direct seam); "" on non-cache/internal events (logger/DD write it gated on truthy)
                    cache_hit=post_cache_hit,
                    tokens_saved=tokens_saved,
                    tokens_revealed=(len(result) // 4) if (internal and not is_error) else 0,
                )
            )

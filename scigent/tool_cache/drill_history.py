"""Session-scoped drill history — learn from what the reader actually drilled (epic k).

The stub tree is built **blind to intent**: it is a pure function of the result text, so the same bytes
always yield the same view whether the reader wanted one field or the whole array. Measured on real
traffic that is the binding constraint — roughly half of all holes get drilled no matter how good the
view is, and every *structural* improvement (finer granularity, deterministic hole placement,
minimal-representation composition) lands on the same ceiling because none of them know what the reader
is looking for.

This module carries the one signal that does move it: **what this session already did with this tool.**

Why per-session rather than per-tool-globally. Within a single session the reader's task is roughly
fixed, so "how often did this session drill this tool" proxies for *this* intent rather than an average
over all intents. Measured on 1,194 real stubs, predicting whether a stub gets drilled:

    session prior:  n=729   accuracy 80.0%   majority baseline 56.9%   lift +23.0pp
    global prior:   n=1119  accuracy 70.2%   majority baseline 59.0%   lift +11.2pp

The session prior's lift is double the global one, and a hybrid that fell back to the global average
scored WORSE than pure session (74.5%) — the average dilutes the signal — so there is deliberately no
fallback. Policy outcome versus always stubbing: 0.61 -> 0.28 drills per call for +9% context chars.

Applied at the **serve boundary**, never at tree construction. An earlier version expressed "serve
whole" as a budget the result could not exceed, which made the stored root a leaf holding the full text
— and cache keys deliberately exclude the session, so one session's appetite then leaked the un-stubbed
result to every other session and process hitting that key until TTL. The tree is now always built the
same way; only what we *hand to this reader* varies.

RAM only, scoped to the process. Nothing is persisted: no schema, no migration, no behavioural data at
rest. With no history the caller behaves exactly as it does today.
"""

from __future__ import annotations

import threading
from collections import OrderedDict, deque

# Rolling window of outcomes per (session, tool). Swept 1-10 against the real 1,194-stub corpus: at the
# chosen operating point the window size makes NO measurable difference (every ">=1 of w" from 1/2 to 1/10
# scored identically), because the median (session, tool) pair sees only ONE stub, so the window almost
# never fills. Kept small so the rare long-running pair still tracks recent behaviour rather than a session
# average.
_WINDOW = 2

# Minimum observations before the policy will act. Swept 1-10: 1 dominates decisively, and every
# increment is expensive because most tool calls in a session are that tool's FIRST — 52% of real stubs are
# a tool's first or second call, so requiring more evidence simply excludes most of the opportunity.
#
#     min=1  agreement 61.1%  recall 51%  drills 0.30/call
#     min=2  agreement 56.3%  recall 38%  drills 0.37/call     (costs 0.59s per call)
#     min=3  agreement 53.4%  recall 32%  drills 0.41/call
#     min=10 agreement 43.6%  recall 11%  drills 0.54/call     (barely better than always stubbing)
#
# Acting on a single observation IS aggressive: one exploratory drill flips the policy. What makes that
# acceptable is that it is cheap to be wrong (a needless whole-serve spends a few thousand chars, while a
# needless stub costs a ~7.8s round trip) and bounded to be wrong for long (see _PROBE_AFTER).
_MIN_SAMPLES = 1

# Drill rate at or above which we serve whole. Must sit ON a value the window can produce — a w-slot
# window only yields k/w — so with _WINDOW = 2 the reachable ladder is 0, 0.5, 1.0 and 0.5 means "either of
# the last two calls was drilled". An earlier 0.7 here silently behaved as 0.8 on a 5-slot window.
_THRESHOLD = 0.5

# Never serve whole beyond this size. This is the one size rail the measurement DEFENDS, and it corrects a
# blind spot in the objective the parameters were tuned on: "the reader drilled it" was scored as "the
# reader wanted the whole thing", but a drill returns a NESTED STUB (~1,547 chars median), not the full
# result. So for the 1.8% of stubs above 20k, serving whole hands over ~34x what the drill would have
# delivered (732,554 chars versus ~21,658 across the corpus). Raw results reach 151,303 chars, and one of
# those served whole and never read would flood the window on its own.
_WHOLE_CEILING = 20_000

# No size FLOOR, deliberately. One was tried and removed: it looked good on precision (80% -> 88%) but
# precision only ever protects context, and the measurement says small results are the CHEAP case to hand
# over — below 1k, serving whole costs 0.5x what the drill it replaces actually delivers. The floor bought
# 10 wasted chars per call and cost 0.36s per call in missed drills.

# Consecutive whole-serves before we force ONE stub to re-measure. Without this the policy is a latch, not
# a controller: a whole-served result has no holes, so it can never be drilled, so no fresh observation
# enters the window and the rate can never fall. The probe is the only path back off.
#
# Swept 1-10. The curve flattens at 7-9 (net cost per call: probe=3 -> 2.56s, 5 -> 2.43, 7 -> 2.34,
# 8 -> 2.30, 9 -> 2.32, unbounded -> 2.15), so 8 keeps ~95% of the available win while bounding a wrong
# belief to eight consecutive whole-serves. Deliberately NOT unbounded even though this corpus prefers it:
# these sessions run a median of 2 turns, so a latch never lives long enough here to be caught being
# wrong, while production sessions reach 89 turns. The probe's cost is measurable on this data and its
# benefit is not — that asymmetry is a reason for caution, not against it.
_PROBE_AFTER = 8

# Bound on tracked (session, tool) keys so a long-lived process cannot grow this without limit.
_MAX_KEYS = 2_048


class DrillHistory:
    """Per-``(session, tool)`` rolling record of whether served stubs were drilled. Thread-safe, RAM only.

    The window holds ``[cache_key, drilled]`` slots rather than bare booleans, which is what makes drill
    attribution exact: a drill finds *its own* slot or is ignored. An earlier version kept a separate
    ``cache_key -> (session, tool)`` map that outlived the window, so a late drill of an already-evicted
    call flipped some *other* undrilled call's slot — enough to cross the threshold with no drilled call
    in the window at all. Carrying identity in the window removes that class of bug, and two side maps
    with it.
    """

    def __init__(
        self,
        *,
        window: int = _WINDOW,
        threshold: float = _THRESHOLD,
        min_samples: int = _MIN_SAMPLES,
        ceiling: int = _WHOLE_CEILING,
        probe_after: int = _PROBE_AFTER,
    ) -> None:
        self._window = window
        self._threshold = threshold
        self._min_samples = min_samples
        self._ceiling = ceiling
        self._probe_after = probe_after
        self._lock = threading.Lock()
        # (session, tool) -> deque of [cache_key, drilled], oldest first. OrderedDict for an O(1) LRU bound.
        self._history: OrderedDict[tuple[str, str], deque[list]] = OrderedDict()
        # (session, tool) -> consecutive whole-serves since the last stub, for the re-measure probe.
        self._streak: dict[tuple[str, str], int] = {}

    # --- observation ---------------------------------------------------------------------------
    def note_offered(self, cache_key: str, session_id: str, tool_name: str) -> None:
        """Record that ``cache_key`` was served AS A STUB for this (session, tool).

        The outcome is appended as not-yet-drilled and :meth:`note_drilled` flips it in place, which is
        what removes any need for a session-close hook: a call that is never drilled has already been
        counted. Re-serving the same ``cache_key`` (a cache hit) is not new evidence and is ignored.
        """
        if not cache_key or not session_id or not tool_name:
            return
        key = (session_id, tool_name)
        with self._lock:
            window = self._history.get(key)
            if window is None:
                window = deque(maxlen=self._window)
                self._history[key] = window  # a fresh insert is already MRU
            else:
                self._history.move_to_end(key)
                if any(slot[0] == cache_key for slot in window):
                    return  # same call re-served — not new evidence
            window.append([cache_key, False])
            self._streak[key] = 0  # a stub was served: the probe streak restarts
            while len(self._history) > _MAX_KEYS:
                evicted, _ = self._history.popitem(last=False)
                self._streak.pop(evicted, None)

    def note_drilled(self, cache_key: str, session_id: str) -> None:
        """Mark this session's slot behind ``cache_key`` as drilled.

        Idempotent and session-scoped: the same content-addressed call key can be offered to several
        sessions sharing one project cache, so attribution must never scan or mutate another session's
        window. A drill whose call aged out changes nothing.
        """
        if not cache_key or not session_id:
            return
        with self._lock:
            for (candidate_session, _tool_name), window in self._history.items():
                if candidate_session != session_id:
                    continue
                for slot in window:
                    if slot[0] == cache_key:
                        slot[1] = True
                        return

    def note_served_whole(self, session_id: str, tool_name: str) -> None:
        """Record that stubbing was skipped for this (session, tool), advancing the probe streak."""
        if not session_id or not tool_name:
            return
        key = (session_id, tool_name)
        with self._lock:
            self._streak[key] = self._streak.get(key, 0) + 1

    # --- decision -----------------------------------------------------------------------------
    def drill_rate(self, session_id: str, tool_name: str) -> float | None:
        """Observed drill rate over the window, or ``None`` when there is no history yet."""
        with self._lock:
            return self._rate_locked((session_id, tool_name))

    def _rate_locked(self, key: tuple[str, str]) -> float | None:
        """The rate, assuming the caller holds the lock — so the decision path takes it exactly once."""
        window = self._history.get(key)
        if not window:
            return None
        return sum(1 for slot in window if slot[1]) / len(window)

    def should_serve_whole(self, session_id: str, tool_name: str, raw_len: int) -> bool:
        """Should this result skip stubbing and be handed to the reader whole?

        False unless this session has shown, over at least ``_MIN_SAMPLES`` observations, that it drills
        this tool at or above the threshold — and the result is small enough to hand over safely, and we
        have not already served whole ``_PROBE_AFTER`` times in a row without re-measuring, and the result
        is within ``_WHOLE_CEILING``. With no history this is False, so a cold
        session behaves exactly as it does today.
        """
        if raw_len > self._ceiling:
            return False  # too big to hand over safely
        key = (session_id, tool_name)
        with self._lock:
            window = self._history.get(key)
            if not window or len(window) < self._min_samples:
                return False
            if self._streak.get(key, 0) >= self._probe_after:
                return False  # forced probe: stub once so a fresh observation can enter the window
            rate = self._rate_locked(key)
            return rate is not None and rate >= self._threshold

    # --- housekeeping -------------------------------------------------------------------------
    def forget_session(self, session_id: str) -> None:
        """Drop everything recorded for one session. Called on session close; the ``_MAX_KEYS`` bound
        means correctness does not depend on it being called."""
        with self._lock:
            for key in [k for k in self._history if k[0] == session_id]:
                del self._history[key]
                self._streak.pop(key, None)

    def stats(self) -> dict:
        """Introspection for tests and diagnostics."""
        with self._lock:
            return {
                "tracked_keys": len(self._history),
                "observations": sum(len(w) for w in self._history.values()),
                "drilled": sum(1 for w in self._history.values() for slot in w if slot[1]),
                "whole_streaks": sum(1 for v in self._streak.values() if v),
            }


__all__ = ["DrillHistory"]

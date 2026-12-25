"""Shared open-span bookkeeping for the telemetry sinks (obs, SOFT-1887).

:class:`~scigent.telemetry.otel_sink.OtelSink` (obs2c) pairs a backend span object to a pre event and
finishes it on the matching post event, keyed by ``call_id`` (the turn's *agent* span is keyed by its
``trace_id``, so a child can parent under it). This helper owns that bookkeeping for any span sink.

It is **payload-agnostic** — it stores opaque span handles and never introspects them. Each sink
supplies a ``close`` callback for its own teardown (e.g. OTel ``span.end()``)
and a ``label`` for the cap-hit warning. The per-sink ``_start``/``_finish`` bodies (OTel's
explicit-``Context`` parenting, annotation) stay in the sinks — only the map + lock + eviction live
here.

**Locking discipline (load-bearing — do not "simplify" into one call).** A caller looks up the
parent with :meth:`parent` under the lock, creates/activates the span *outside* the lock (span
creation must never serialize across every session sharing a sink), then registers it with
:meth:`open`. Eviction never targets an agent key, so a concurrent flood in the gap between
``parent`` and ``open`` can't evict the parent a caller just fetched. The ``close`` callback is
invoked only *after* the lock is released — holding it across a backend ``finish()``/``end()`` would
reintroduce exactly the serialization the two-phase split avoids.
"""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from collections.abc import Callable
from typing import Generic, TypeVar

logger = logging.getLogger(__name__)

# Upper bound on concurrently-open spans held for pre/post pairing across ALL sessions sharing a
# sink. Far above real fan-out, so it only evicts genuine orphans (a Pre whose provider call raised
# before its Post). Bounds memory + the backend's unfinished-span set in a long-lived daemon.
DEFAULT_OPEN_SPANS_CAP = 4096

SpanT = TypeVar("SpanT")


class OpenSpanMap(Generic[SpanT]):
    """A bounded, thread-safe ``key → open span`` map with never-evict-agent FIFO eviction.

    Teardown is split by initiator: spans the map removes on its OWN initiative (a displaced
    duplicate in :meth:`open`, a cap-eviction victim) are closed via ``close``; caller-initiated
    removals (:meth:`pop`, :meth:`drain`) hand the span back UNCLOSED so the caller owns that
    teardown (e.g. a sink ends stragglers before flushing its exporter).
    ``close`` is always called outside the internal lock and guarded so a teardown failure can't
    wedge the map. ``label`` prefixes the cap-hit warning so it names the owning sink.
    """

    def __init__(
        self,
        *,
        close: Callable[[SpanT], None],
        label: str,
        cap: int = DEFAULT_OPEN_SPANS_CAP,
    ) -> None:
        self._close = close
        self._label = label
        self._cap = cap
        # key (call_id, or trace_id for an agent span) → live span, in insertion order.
        self._open: OrderedDict[str, SpanT] = OrderedDict()
        # Keys of open AGENT spans — never evicted (they are the only spans with children).
        self._agent_keys: set[str] = set()
        self._lock = threading.Lock()

    def get(self, key: str | None) -> SpanT | None:
        """Peek the open span registered at ``key`` (a ``call_id``, or a ``trace_id`` for an agent
        span) WITHOUT removing it. ``None``/``""`` → miss.

        Used for cross-sink delegation-parent resolution (SOFT-2095): a delegated child builds its own
        sink, so it peeks a SIBLING sink's map by the ``parent_span_id`` obs3 carried (the
        ``delegate_task`` call_id, which is unique) to find and nest under that span."""
        if not key:
            return None
        with self._lock:
            return self._open.get(key)

    def parent(self, trace_id: str | None) -> SpanT | None:
        """The open span a child with this ``trace_id`` should parent under (the turn's agent span,
        keyed by its trace_id), or ``None`` if there is none. A named alias of :meth:`get` for the
        common in-sink case; ``None``/``""`` are misses (embeddings + out-of-band calls carry no
        trace)."""
        return self.get(trace_id)

    def open(self, key: str, span: SpanT, *, agent: bool = False) -> None:
        """Register a freshly-created ``span`` at ``key``.

        If a *different* live span already sits at ``key`` (a duplicate-``call_id`` bug), it is
        displaced and closed — reassignment is IN PLACE so the key keeps its position in the FIFO
        eviction order. ``_agent_keys`` is reconciled to this call's ``agent`` flag. Finally, if the
        map is over cap, the oldest non-agent orphan is evicted + closed (oldest agent as a last
        resort when every entry is an agent) with one warning. All ``close`` calls happen after the
        lock is released.
        """
        displaced: SpanT | None = None
        victim: SpanT | None = None
        victim_key: str | None = None
        with self._lock:
            existing = self._open.get(key)
            if existing is not None and existing is not span:
                displaced = existing
            self._open[key] = span  # in-place: preserves insertion order for a re-opened key
            if agent:
                self._agent_keys.add(key)
            else:
                self._agent_keys.discard(key)  # reconcile: a re-open may drop agent protection
            if len(self._open) > self._cap:
                # Evict the oldest NON-agent orphan; agents have dependents. If every open key is an
                # agent (pathological), evict the oldest to hold the bound.
                victim_key = next((k for k in self._open if k not in self._agent_keys), None)
                if victim_key is None:
                    victim_key = next(iter(self._open))
                victim = self._open.pop(victim_key)
                self._agent_keys.discard(victim_key)
        if displaced is not None:
            self._safe_close(displaced)
        if victim is not None:
            # Reaching the cap means Pres are systematically not paired with Posts — a call_id keying
            # bug, not normal load. Surface the victim so the break is diagnosable instead of silent.
            logger.warning(
                "%s: open-span cap (%d) hit — evicted unpaired span %r; this signals a pre/post "
                "call_id pairing bug, not normal load",
                self._label,
                self._cap,
                victim_key,
            )
            self._safe_close(victim)

    def pop(self, key: str) -> SpanT | None:
        """Remove + return the span for ``key`` (the finish path), or ``None`` if unpaired. Does NOT
        close — the caller finishes the returned span with its own post-annotation."""
        with self._lock:
            span = self._open.pop(key, None)
            self._agent_keys.discard(key)
        return span

    def drain(self) -> list[SpanT]:
        """Remove + return ALL open spans, clearing the map (and ``_agent_keys``). Does NOT close —
        the caller owns teardown ordering (e.g. ending stragglers before an exporter flush at exit)."""
        with self._lock:
            stragglers = list(self._open.values())
            self._open.clear()
            self._agent_keys.clear()
        return stragglers

    def _safe_close(self, span: SpanT) -> None:
        """Run the per-sink teardown, swallowing failures — teardown must never break the kernel."""
        try:
            self._close(span)
        except Exception:  # noqa: BLE001 — teardown must not raise
            pass

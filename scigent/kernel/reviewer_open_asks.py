"""Open-ask assembly for the reviewer packet (SOFT-3163, unit A1).

``USER REQUEST`` carries only the LATEST user message, so a session running two workstreams
can misreport the one the worker is actually serving. In session ``0e226c6e`` a ``lit_search``
relaunch was refused for "not addressing the user's request" because the most recent message had
moved on to an unrelated analysis, while the literature question was still open, still unanswered,
and had been approved by the reviewer itself 16 minutes earlier. This module assembles the facts
that were missing from that packet: what is still open — the session's delegate activity (the one
source since the research brief and memo were removed, LEDGER_ONLY.md D9).

Design constraints, all load-bearing:

* **Pure.** No DB, no I/O, no clock, no network. Callers read the session state and pass values
  in, which is what makes the assembler unit-testable and free of a fail-open read path.
* **Total.** :func:`build_open_asks` must never raise, for ANY input. It runs inside Layer 2's
  reviewer packet path, where an escaped exception does not merely drop a section — it degrades
  to an UNREVIEWED fail-open. Every source is contained independently (the
  ``_load_reviewer_packet_namespaces`` precedent in :mod:`scigent.kernel.gates`), so one hostile
  row cannot suppress its siblings' asks.
* **Explicit omission.** Nothing is dropped silently: a failed source contributes an
  ``[unavailable]`` record, and exceeding the entry cap appends a ``[truncated]`` record. Purity
  means this module cannot SEE a read fault, so the read half names its failed sources through
  ``unavailable=`` — without which a total reader's fault state would arrive as an indistinguishable
  "nothing here". Both halves of the promise are load-bearing, because the rubric teaches an absent
  block as "not available" and a present one as the session's live workstreams.
* **Facts, not verdicts.** ``OpenAsk.status`` is the workstream's OWN state. This packet never
  carries a reviewer verdict, and the open-ask list is descriptive evidence — a dispatch serving
  no listed ask must still be refusable (SOFT-3163 Fix item 3).

Rendering lives in the reviewer packet renderer, not here: this module's whole output is
``tuple[OpenAsk, ...]``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal

from scigent.kernel.gates import (
    _MAX_REVIEWER_OPEN_ASK_CHARS,
    _MAX_REVIEWER_OPEN_ASKS,
    _REVIEWER_TRUNCATED_MARKER,
    _REVIEWER_UNAVAILABLE_MARKER,
    OpenAsk,
    _bounded_reviewer_value,
)

log = logging.getLogger(__name__)

#: The activity read model tags every row with a ``kind`` (see ``StateDB.background_activity``).
#: Only delegates are workstreams with an ask; any other kind is an artifact of one. The kernel reads delegate rows directly and tags them itself, so this filter is
#: a defensive restatement rather than the budget: a caller that spent its read budget on rows this
#: filter then discards is the SOFT-3163 defect reproduced (see ``ScigentAgent._open_asks``). A row
#: with NO ``kind`` at all is treated as a delegate — surfacing an ask that turns out to be
#: irrelevant is the safe error here, while hiding one is the defect.
_DELEGATE_ACTIVITY_KIND = "delegate"


def build_open_asks(
    *,
    activity: Sequence[Mapping[str, Any]] = (),
    unavailable: Sequence[str] = (),
) -> tuple[OpenAsk, ...]:
    """Assemble the session's live workstreams into a bounded, deterministic tuple.

    TOTAL: never raises. Each row is contained separately, so a hostile or malformed row
    contributes at most an ``[unavailable]`` record while its siblings still report.

    Parameters
    ----------
    activity
        This session's delegate-child rows — UNTRUSTED dicts, ``kind``-tagged as the
        ``background_activity`` read model tags them. Delegate rows that are still live, or that
        terminated without delivering anything usable, become ``origin="activity"`` asks. Delegates
        that delivered are not open.
    unavailable
        The origins whose READ failed, named by the caller. Each contributes exactly one explicit
        ``[unavailable]`` record, and its value above is ignored. This is the half of "explicit
        omission" the assembler cannot see for itself: a caller that passed an empty value and said
        nothing would render "this source is broken" as "this source has nothing open".

    Returns
    -------
    tuple of OpenAsk
        Activity asks, stable in caller order. At most
        :data:`~scigent.kernel.gates._MAX_REVIEWER_OPEN_ASKS` records, each field bounded to
        :data:`~scigent.kernel.gates._MAX_REVIEWER_OPEN_ASK_CHARS`, plus an explicit ``[truncated]``
        record when anything was omitted. Empty when nothing is open.
    """
    asks: list[OpenAsk] = []
    try:
        failed = frozenset(_clean_text(origin) for origin in unavailable)
    except Exception as exc:  # noqa: BLE001 — an un-iterable argument must not cost the peers
        log.warning("reviewer open-ask unavailable set unreadable (%s: %s)", type(exc).__name__, exc)
        failed = frozenset()
    # Per-row containment lives in the helper. This outer net is the belt-and-braces backstop for a future edit that moves an
    # operation outside a helper's own try: at THIS boundary the only alternative to degrading is an
    # exception, and an exception here is an unreviewed fail-open (see the module docstring).
    if "activity" in failed:
        # The caller could not read this source. Its value carries no information, so the record
        # replaces it rather than joining it.
        asks.append(_unavailable_ask("activity"))
    else:
        try:
            asks.extend(_activity_open_asks(activity))
        except Exception as exc:  # noqa: BLE001 — a leak here degrades Layer 2 to no review at all
            log.warning("reviewer open-ask activity source unavailable (%s: %s)", type(exc).__name__, exc)
            asks.append(_unavailable_ask("activity"))
    return _bounded_open_asks(asks)


def _unavailable_ask(origin: Literal["activity"] = "activity") -> OpenAsk:
    """Build the explicit degradation record for a source (or entry) that could not be read."""
    return OpenAsk(origin=origin, detail=_REVIEWER_UNAVAILABLE_MARKER, status=_REVIEWER_UNAVAILABLE_MARKER)


def _clean_text(value: Any) -> str:
    """Coerce an untrusted value to stripped text, yielding ``""`` for anything unusable."""
    if value is None:
        return ""
    try:
        return str(value).strip()
    except Exception:  # noqa: BLE001 — a __str__ that raises must not cost the packet a section
        return ""


def _activity_open_asks(activity: Any) -> list[OpenAsk]:
    """Asks from delegate children that are live, or that ended without delivering anything.

    The second class is the whole point of this source: the SOFT-3163 delegate was stopped
    mid-run and returned nothing, and its RELAUNCH is what got refused. Merit — not lifecycle —
    is the test, so this defers to ``classify_exit(...).delivered_ok``, the single authority on
    "is there usable work here?" (a cancelled child reaches ``completed`` lifecycle but delivered
    nothing). That helper is imported lazily: ``scigent.delegation`` imports ``spawn``, which imports
    back into ``scigent.kernel``, so a module-scope import would be a cycle.
    """
    if activity is None:
        return []
    try:
        rows = list(_iter_entries(activity))
    except Exception as exc:  # noqa: BLE001 — totality prevents Layer 2's unreviewed fail-open
        log.warning("reviewer open-ask activity unavailable (%s: %s)", type(exc).__name__, exc)
        return [_unavailable_ask("activity")]

    try:
        from scigent.delegation.query import classify_exit
    except Exception as exc:  # noqa: BLE001 — without the classifier, surface every delegate row
        log.warning("reviewer open-ask exit classifier unavailable (%s: %s)", type(exc).__name__, exc)
        classify_exit = None  # type: ignore[assignment]

    asks: list[OpenAsk] = []
    for row in rows:
        try:
            get = getattr(row, "get", None)
            if not callable(get):
                asks.append(_unavailable_ask("activity"))
                continue
            if _clean_text(get("kind")) not in ("", _DELEGATE_ACTIVITY_KIND):
                continue
            exit_reason = _clean_text(get("exit_reason"))
            # KNOWN, not missed: ``classify_exit``'s status default is PERMISSIVE — an
            # ``exit_reason`` it does not recognise falls through to ``completed`` with
            # ``delivered_ok=True``, so a delegate that ended for a NOVEL reason is skipped here and
            # drops silently out of the open-asks block. That default is SOFT-2614's, and SOFT-2614
            # owns fixing it; adding a second, divergent exit-reason policy in this reader would
            # make the classifier stop being the single source of truth its docstring claims. When
            # 2614 lands, this call inherits the fix with no edit here.
            if classify_exit is not None and classify_exit(exit_reason or None).delivered_ok:
                continue
            detail = _activity_detail(get)
            persona = _clean_text(get("active_agent_id"))
            asks.append(
                OpenAsk(
                    origin="activity",
                    detail=detail,
                    status=_activity_status(get, exit_reason, persona=persona if detail != persona else ""),
                )
            )
        except Exception as exc:  # noqa: BLE001 — one hostile row must not suppress its siblings
            log.warning("reviewer open-ask activity row unavailable (%s: %s)", type(exc).__name__, exc)
            asks.append(_unavailable_ask("activity"))
    return asks


def _activity_detail(get: Any) -> str:
    """The delegate's bounded spawn brief, then its persona/session identity as fallback.

    ``sessions.delegate_runtime`` is durable child-authored JSON. Its spawn-time ``brief`` (the
    delegation brief) is the only persisted description of the workstream the reviewer needs to
    see. Decode it inside the activity row's containment and
    reject malformed, missing, non-string, empty, or oversized values to the pre-existing persona
    fallback. The later shared bounding pass remains defense in depth for accepted values.
    """
    try:
        runtime_raw = get("delegate_runtime")
        if isinstance(runtime_raw, str):
            runtime = json.loads(runtime_raw)
        elif isinstance(runtime_raw, Mapping):
            runtime = runtime_raw
        else:
            runtime = None
        if isinstance(runtime, Mapping):
            brief = runtime.get("brief")
            if isinstance(brief, str):
                brief = brief.strip()
                if brief and len(brief) <= _MAX_REVIEWER_OPEN_ASK_CHARS:
                    return brief
    except Exception as exc:  # noqa: BLE001 — hostile durable JSON degrades to persona, never out of Layer 2
        log.warning("reviewer open-ask delegate runtime unavailable (%s: %s)", type(exc).__name__, exc)
    return (
        _clean_text(get("active_agent_id"))
        or _clean_text(get("id"))
        or _clean_text(get("session_id"))
        or _REVIEWER_UNAVAILABLE_MARKER
    )


def _activity_status(get: Any, exit_reason: str, *, persona: str = "") -> str:
    """The delegate's status, retaining its persona when the detail is the spawn brief."""
    status = _clean_text(get("status")) or _REVIEWER_UNAVAILABLE_MARKER
    context = "; ".join(value for value in (f"persona: {persona}" if persona else "", exit_reason) if value)
    return f"{status} ({context})" if context else status


def _iter_entries(value: Any) -> Iterable[Any]:
    """Iterate a possibly-hostile sequence, refusing the shapes that would iterate wrongly.

    A ``str`` is iterable but would yield characters, and a bare ``Mapping`` would yield keys;
    both are caller mistakes that must degrade to "no entries", not to a flood of junk asks.
    Anything non-iterable raises here and is caught by the calling source's containment.
    """
    if value is None:
        return []
    if isinstance(value, (str, bytes, Mapping)):
        raise TypeError(f"expected a sequence of entries, got {type(value).__name__}")
    return list(value)


def _bounded_open_asks(asks: list[OpenAsk]) -> tuple[OpenAsk, ...]:
    """Bound the assembled asks by count and per-field length, keeping omission explicit.

    Mirrors ``_bounded_reviewer_persona_scopes``: whole records are dropped only after the cap,
    and the omission is then stated by a ``[truncated]`` record rather than left invisible. The
    block-level char budget belongs to the renderer, not here.
    """
    try:
        bounded = [_bounded_ask(ask) for ask in asks[:_MAX_REVIEWER_OPEN_ASKS]]
        if len(asks) > _MAX_REVIEWER_OPEN_ASKS:
            bounded.append(OpenAsk(origin="activity", detail=_REVIEWER_TRUNCATED_MARKER, status=_REVIEWER_TRUNCATED_MARKER))
        return tuple(bounded)
    except Exception as exc:  # noqa: BLE001 — the last containment before Layer 2's fail-open
        log.warning("reviewer open-ask bounding failed (%s: %s)", type(exc).__name__, exc)
        return ()


def _bounded_ask(ask: OpenAsk) -> OpenAsk:
    """Bound one record's ``detail`` and ``status``, degrading a malformed record explicitly."""
    try:
        return OpenAsk(
            origin=ask.origin,
            detail=_bounded_reviewer_value(str(ask.detail), _MAX_REVIEWER_OPEN_ASK_CHARS),
            status=_bounded_reviewer_value(str(ask.status), _MAX_REVIEWER_OPEN_ASK_CHARS),
        )
    except Exception as exc:  # noqa: BLE001 — a record we cannot bound is stated, never dropped
        log.warning("reviewer open-ask record unavailable (%s: %s)", type(exc).__name__, exc)
        return _unavailable_ask("activity")

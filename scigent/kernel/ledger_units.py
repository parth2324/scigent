"""The deterministic graph state machine behind ledger v2 contract units (LEDGER_V2_PLAN.md section 4).

Every root-session reply arrives as a structured envelope (``scigent.model.reply_envelope``): a
``kind``, the ``msg`` the user sees and an ``info`` list. The model is stateless here: it never says
"new unit" or "update". The ledger state alone decides what an envelope does:

- ``criteria`` with no open unit opens one (a contract node, a criteria version and its criteria);
- ``criteria`` while the open unit has no ``result`` yet refines it (a new criteria version; the old
  one is superseded, never edited);
- ``criteria`` once the open unit has a ``result`` is a switch-over: the open unit closes and
  collapses into one ``unit`` node, and a new unit opens;
- ``result``, ``sub_result``, ``update`` and ``issue`` attach to the open unit, and do nothing when
  there is none (a quick answer never touches the ledger);
- ``question`` attaches to the open unit, or becomes a standalone question.

``plan_reply_envelope`` is pure. ``apply_reply_envelopes`` is the one effectful seam: it re-reads the
unit state per envelope, applies the plan through the store (``StateDB.apply_ledger_unit_plan``, one
transaction, idempotent by source ref) and never raises. The plan and state types are owned by
``scigent.state.session_ledger``; they are resolved through the module at call time.
"""

from __future__ import annotations

import logging
import threading
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any

from scigent.state import session_ledger as _sl
from scigent.state.session_ledger import MAX_LEDGER_DETAIL_CHARS, ledger_title

logger = logging.getLogger(__name__)

#: Envelope kinds that attach to the open unit and are dropped when none is open.
_UNIT_ONLY_KINDS = frozenset({"result", "sub_result", "update", "issue"})

_failure_counts: Counter[str] = Counter()
_failure_counts_lock = threading.Lock()


def _clip_detail(text: str) -> str:
    return text if len(text) <= MAX_LEDGER_DETAIL_CHARS else text[: MAX_LEDGER_DETAIL_CHARS - 1] + "\u2026"


def envelope_base_ref(*, message_id: int | None, turn_id: int | None, ordinal: int) -> str | None:
    """The idempotency base of one envelope: ``m<message_id>:<ord>``, else ``t<turn_id>:<ord>``.

    ``None`` when neither id is known (no stable key, so the envelope has no ledger effect)."""
    if message_id is not None:
        return f"m{message_id}:{ordinal}"
    if turn_id is not None:
        return f"t{turn_id}:{ordinal}"
    return None


def plan_reply_envelope(
    state: Any,
    env: Any,
    *,
    base_ref: str,
    anchor_turn_id: int | None,
    anchor_message_id: int | None,
    resolve_questions: bool,
) -> Any | None:
    """The ``LedgerUnitPlan`` for one envelope against ``state``, or ``None`` for no ledger effect.

    ``state`` is a ``LedgerUnitState``; ``env`` a ``ReplyEnvelope`` (only ``kind``, ``msg`` and
    ``info`` are read). Pure: no I/O, no clock.
    """
    kind = str(getattr(env, "kind", "") or "")
    msg = str(getattr(env, "msg", "") or "")
    info = tuple(str(item) for item in (getattr(env, "info", ()) or ()))
    unit = state.open_contract
    resolve = tuple(state.open_question_ids) if resolve_questions else ()

    open_contract = None
    refine = None
    attach = None
    close_contract_id = None
    if kind == "criteria":
        if unit is not None and state.result_count == 0:
            refine = _sl.LedgerCriteriaDraft(
                contract_id=unit.node_id,
                criteria=info,
                version=int(state.criteria_version_number) + 1,
            )
        else:
            if unit is not None:
                close_contract_id = unit.node_id  # switch-over: the open unit has a result
            open_contract = _sl.LedgerContractDraft(
                title=ledger_title(msg) or "Contract",
                detail=_clip_detail(msg),
                criteria=info,
            )
    elif kind in _UNIT_ONLY_KINDS or kind == "question":
        if unit is not None or kind == "question":
            attach = _sl.LedgerAttachDraft(
                kind=kind,
                title=ledger_title(msg) or kind.replace("_", " "),
                detail=_sl.compose_evidence_detail(msg, info),
                parent_contract_id=unit.node_id if unit is not None else None,
            )
    if open_contract is None and refine is None and attach is None and not resolve:
        return None
    return _sl.LedgerUnitPlan(
        base_ref=base_ref,
        anchor_turn_id=anchor_turn_id,
        anchor_message_id=anchor_message_id,
        resolve_question_ids=resolve,
        close_contract_id=close_contract_id,
        open_contract=open_contract,
        refine=refine,
        attach=attach,
    )


def _record_failure(session_id: str, failure: str, exc: BaseException, *, base_ref: str = "unavailable") -> None:
    with _failure_counts_lock:
        _failure_counts[failure] += 1
    logger.warning(
        "ledger_units_failure session_id=%s failure=%s base_ref=%s error_type=%s",
        session_id,
        failure,
        base_ref,
        type(exc).__name__,
    )


def apply_reply_envelopes(
    db: Any,
    session_id: str,
    envelopes: Sequence[Any],
    *,
    turn_id: int | None,
    message_id: int | None,
    user_turn: bool,
    on_unit_closed: Callable[[str], None] | None = None,
    on_result_attached: Callable[[str], None] | None = None,
) -> None:
    """Apply one turn's envelopes in order; never raises.

    For each envelope: re-read ``db.get_ledger_unit_state``, plan, apply with
    ``db.apply_ledger_unit_plan`` and, when the plan closed a unit, call ``on_unit_closed(unit_id)``;
    when it newly attached a ``result`` / ``sub_result`` to the open unit, call
    ``on_result_attached(contract_id)`` (the live progress check of the open unit).
    Open questions resolve only on a user turn and only for the first envelope (a user message
    answers them; headless wakes leave them open). Failures are logged and counted per envelope.
    """
    for ordinal, env in enumerate(envelopes):
        base_ref = envelope_base_ref(message_id=message_id, turn_id=turn_id, ordinal=ordinal)
        if base_ref is None:
            continue
        try:
            state = db.get_ledger_unit_state(session_id)
            plan = plan_reply_envelope(
                state,
                env,
                base_ref=base_ref,
                anchor_turn_id=turn_id,
                anchor_message_id=message_id,
                resolve_questions=user_turn and ordinal == 0,
            )
            if plan is None:
                continue
            applied = db.apply_ledger_unit_plan(session_id, plan)
        except Exception as exc:  # noqa: BLE001 - ledger health must never decide turn success
            _record_failure(session_id, "apply", exc, base_ref=base_ref)
            continue
        closed = getattr(applied, "closed_unit_id", None)
        if closed and on_unit_closed is not None:
            try:
                on_unit_closed(closed)
            except Exception as exc:  # noqa: BLE001 - a check scheduler must never fail the turn
                _record_failure(session_id, "unit_closed_callback", exc, base_ref=base_ref)
        attach = plan.attach
        if (
            on_result_attached is not None
            and attach is not None
            and attach.kind in ("result", "sub_result")
            and attach.parent_contract_id
            and int(getattr(applied, "written", 0) or 0) > 0
        ):
            try:
                on_result_attached(attach.parent_contract_id)
            except Exception as exc:  # noqa: BLE001 - a check scheduler must never fail the turn
                _record_failure(session_id, "result_attached_callback", exc, base_ref=base_ref)


def ledger_units_failure_counts() -> dict[str, int]:
    with _failure_counts_lock:
        return dict(_failure_counts)


def _reset_ledger_units_failure_counts_for_tests() -> None:
    with _failure_counts_lock:
        _failure_counts.clear()

"""Validated op schema for the ``user_prefs`` reconcile layer (SOFT-2088 [u2] §6).

STATE-LAYER, dependency-light (Pydantic + stdlib only): no imports of ``db``/``kernel`` so
``scigent.state.db`` can import it without a ``state → kernel`` cycle. This is the parse/validate
half of the LLM-judged-at-write / deterministically-applied reconcile design — it turns the raw
op dicts a model emits (via the memory tool) into a typed, validated ``list[PrefOp]`` that
:meth:`StateDB.apply_pref_ops` can trust and apply with NO further judgement (no cosine, no
contradiction heuristic, no embeddings).

WHY HANDLES, NOT CONTENT. Reconcile is judged BY THE MODEL at write time, then applied
deterministically. The render shown to the model prints each active row as ``[#<id>] <content>``
(the format is code, not prose — see :data:`HANDLE_RENDER_TEMPLATE`), so the model references an
existing pref by its integer row id — the *handle* — which it COPIES from the render (it never
invents one). The store then just resolves ``handle → row`` and applies the verb. That is the whole
reason there is no similarity search here: the model already told us exactly which row it means. The
load-bearing part is the ``[#<id>]`` prefix; u4 (``scigent/memory/user_md.py``, a separate PR/worktree)
should import :data:`HANDLE_RENDER_TEMPLATE` rather than re-hardcoding this format so the render and
the parse contract can never drift apart.

OP SHAPES (the LOCKED contract other agents build against):
  * ``AddOp``     — a NEW pref. ``content`` (required, stripped, non-empty), ``category``
                    (coerced to one of the four; mislabeled/blank → ``preference``), and zero or
                    more ``relations`` tying it to EXISTING rows by handle:
                      - ``supersede``  → retract the target AND link the new row's ``supersedes``
                                         to it (the first supersede relation wins the link).
                      - ``contradict`` → retract the target (no link; the new row just displaces it).
                      - ``confirm``    → bump the target's confirm counter/clock.
  * ``RetractOp`` — soft-retract one existing row by ``handle``.
  * ``ConfirmOp`` — bump one existing row by ``handle``.

There is deliberately NO trust, NO evidence, NO embedding field anywhere — those are gone with the
cosine design. A ``handle`` is a strict positive int (:data:`Handle`, ``gt=0`` — row ids start at 1),
which rejects the JSON footguns a model produces: ``0`` (never a real id), ``true`` (Python ``bool``
is an ``int`` subclass, but the strict constraint rejects it), and ``"7"`` (a stringy id).

VERB CASING. A model emits ``"Add"`` / ``"ADD "`` / ``"Confirm"`` interchangeably, so every verb is
lowercased + stripped before it has to match a ``Literal``. On :class:`Relation` (whose ``verb`` is
an ordinary field) this is a ``@field_validator("verb", mode="before")``. On the op classes the
``verb`` is the UNION DISCRIMINATOR, and Pydantic FORBIDS a ``mode="before"`` validator on a
discriminator field — so :func:`parse_pref_ops` pre-normalizes the op-level ``verb``
(``_prenormalize_op_verb``) BEFORE the discriminated dispatch instead, achieving the same effect.

FAIL-OPEN. :func:`parse_pref_ops` NEVER raises: a malformed op is dropped-and-logged, and the good
ops still validate through (mirrors the state-layer, never-raise precedent). The reconcile pass must
not be able to break the live turn just because a model emitted one bad op.
"""

from __future__ import annotations

import logging
from typing import Annotated, Literal, get_args

from pydantic import (
    BaseModel,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
)

logger = logging.getLogger(__name__)

# The render→handle contract as CODE, not prose. The pref render shows the model one active row per
# line as ``[u<id>] <content>``; the ``[u<id>]`` prefix is the load-bearing *handle* the model copies
# back into an op. This template is the single source of truth for that format — u4
# (``scigent/memory/user_md.py``, a separate PR/worktree) should import and format against this rather
# than hardcoding "[u{id}] {content}", so the render side and this parse side can never drift.
HANDLE_RENDER_TEMPLATE = "[u{id}] {content}"

# A pref row handle = the target row's integer id. STRICT so it rejects the two footguns a model
# emits as JSON: ``true`` (Python ``bool`` is an ``int`` subclass — lax coercion would read it as 1)
# and ``"7"`` (a stringy id). ``gt=0`` because row ids start at 1, so ``0`` is never a real handle.
# We use ``Field(strict=True, gt=0)`` rather than ``PositiveInt`` precisely because ``PositiveInt`` is
# LAX (it would accept ``True``/``"7"``); the LLM must copy an exact integer id from the render.
Handle = Annotated[int, Field(strict=True, gt=0)]

# The four subcategories a pref can live in (mirrors the ``ck_user_prefs_category`` CHECK on the
# model). ``preference`` is the safe default for an add that omits it.
_CATEGORY = Literal["identity", "preference", "constraint", "glossary"]

# The canonical category set + fallback, derived ONCE from the Literal so the value list has a
# single source. ``preference`` is the fallback (and is itself in the set).
_CATEGORY_VALUES = frozenset(get_args(_CATEGORY))
SUBCATEGORY_FALLBACK = "preference"


def normalize_category(value: object) -> str:
    """Coerce a pref ``category`` to the canonical set — the SINGLE policy source for every pref
    door. A string is stripped + lowercased (absorbing model casing drift like ``"Preference"``);
    anything not in the set — a typo, ``None``, a non-string, a blank — becomes
    :data:`SUBCATEGORY_FALLBACK` (``preference``). We COERCE rather than drop because a memory-tool
    add is a real user preference: losing it over a mislabel is worse than filing it under
    ``preference``. u2's :class:`AddOp` (the parse door), u4's registry projection, and u6's sync
    insert all call THIS so the DB, the in-proc projection, and the render can never disagree."""
    if isinstance(value, str):
        v = value.strip().lower()
        if v in _CATEGORY_VALUES:
            return v
    return SUBCATEGORY_FALLBACK


def _lower_strip_verb(v: object) -> object:
    """``verb``-normalizer (``mode="before"``): lowercase + strip a string verb so a model that emits
    ``"Add"`` / ``"ADD "`` / ``"Confirm"`` still hits the right ``Literal``/discriminator arm.
    Non-strings pass through untouched so Pydantic raises its own type error (which ``parse_pref_ops``
    catches). Used by :class:`Relation` (as a real ``mode="before"`` field validator) and by
    ``parse_pref_ops`` to pre-normalize each op's discriminator ``verb`` before dispatch."""
    if isinstance(v, str):
        return v.strip().lower()
    return v


class Relation(BaseModel):
    """One tie from a NEW add to an EXISTING row, referenced by ``handle`` (= the target row's id).

    ``supersede`` retracts the target and links the new row back to it; ``contradict`` retracts the
    target without a link; ``confirm`` bumps the target. ``verb`` is a plain field here (not a union
    discriminator), so it CAN carry the ``mode="before"`` lowercase/strip normalizer directly.
    """

    verb: Literal["supersede", "contradict", "confirm"]
    handle: Handle  # = the target row's integer id (copied from the render, never invented)

    _normalize_verb = field_validator("verb", mode="before")(_lower_strip_verb)


# NOTE: the op-level ``verb`` is the union DISCRIMINATOR, and Pydantic forbids a ``mode="before"``
# validator on a discriminator field — so these three classes do NOT carry ``_normalize_verb``. The
# lowercase/strip normalization for the op-level verb is applied by ``_prenormalize_op_verb`` in
# ``parse_pref_ops`` BEFORE the discriminated dispatch. (``Relation.verb`` is a plain field, so it
# keeps its ``mode="before"`` validator above.)
class AddOp(BaseModel):
    """Add a NEW pref. ``content`` is stripped + must be non-empty; ``category`` is coerced to one
    of the four (mislabeled/blank/cased → ``preference``, see :func:`normalize_category`);
    ``relations`` ties it to existing rows by handle (see :class:`Relation`)."""

    verb: Literal["add"]
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    category: _CATEGORY = "preference"
    relations: list[Relation] = []

    # Coerce (never drop) a mislabeled/blank/cased category to ``preference`` — the single policy
    # source shared with u4/u6. ``category`` is NOT the union discriminator (``verb`` is), so a
    # ``mode="before"`` field validator is allowed here (unlike on the op-level ``verb``).
    _coerce_category = field_validator("category", mode="before")(normalize_category)


class RetractOp(BaseModel):
    """Soft-retract one existing row by ``handle``."""

    verb: Literal["retract"]
    handle: Handle


class ConfirmOp(BaseModel):
    """Bump one existing row's confirm counter/clock by ``handle``."""

    verb: Literal["confirm"]
    handle: Handle


# Discriminated union: Pydantic routes each dict to the right op class by its ``verb``, giving one
# precise validation error per op instead of trying every arm. The discriminator field itself can't
# carry a ``mode="before"`` validator, so ``parse_pref_ops`` pre-normalizes the op-level ``verb``.
PrefOp = Annotated[AddOp | RetractOp | ConfirmOp, Field(discriminator="verb")]

# TypeAdapter compiles the discriminated union into one reusable validator (built once at import, not
# per op) so each raw op is validated + routed in a single call with a single focused error.
_PREF_OP_ADAPTER: TypeAdapter[PrefOp] = TypeAdapter(PrefOp)


def _prenormalize_op_verb(entry: object) -> object:
    """Return a copy of ``entry`` with a lowercased/stripped op-level ``verb`` (so the discriminated
    dispatch matches ``"Add"``/``"ADD "``). Non-dict entries pass through untouched — Pydantic will
    reject them. Copied (not mutated in place) so the caller's original op dict is never altered."""
    if isinstance(entry, dict) and "verb" in entry:
        return {**entry, "verb": _lower_strip_verb(entry["verb"])}
    return entry


def parse_pref_ops(raw: list) -> list[PrefOp]:
    """Fail-open parse of raw op dicts into validated :data:`PrefOp` models (SOFT-2088 [u2] §6).

    Validates each entry independently against the discriminated union: a bad op (wrong/missing
    verb, empty content, non-positive/bool handle, wrong shape) is DROPPED-and-logged and the good
    ops still come through. (A mislabeled ``category`` is NOT a drop — :class:`AddOp` coerces it to
    ``preference`` via :func:`normalize_category`.) NEVER raises — a non-list ``raw`` (or a
    non-dict entry) degrades to fewer ops, not a crash, so a model emitting garbage can't break the
    reconcile pass. Order is preserved (the caller applies retracts/adds/confirms in a deterministic
    order downstream regardless).
    """
    if not isinstance(raw, list):
        logger.warning("parse_pref_ops: expected a list, got %r; treating as no ops", type(raw).__name__)
        return []
    out: list[PrefOp] = []
    for entry in raw:
        try:
            out.append(_PREF_OP_ADAPTER.validate_python(_prenormalize_op_verb(entry)))
        except ValidationError as exc:
            # Drop-and-log: one bad op never sinks the batch. Log at WARNING with the op so a
            # misbehaving model surfaces in the logs without raising into the caller.
            logger.warning("parse_pref_ops: dropping invalid op %r (%s)", entry, exc.errors(include_url=False))
    return out


__all__ = [
    "HANDLE_RENDER_TEMPLATE",
    "AddOp",
    "ConfirmOp",
    "PrefOp",
    "Relation",
    "RetractOp",
    "normalize_category",
    "parse_pref_ops",
]

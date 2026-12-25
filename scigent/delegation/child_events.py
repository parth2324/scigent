"""ChildFinishedEvent + CHILD_FINISHED topic — isolated event rail for finished BACKGROUND delegations
(h8, SOFT-1514, SOFT-1898, SOFT-1903).

``delegate_task(background=True)``
(:mod:`scigent.delegation.spawn`) runs a child Mind on a background thread and, on completion, publishes
exactly one ``ChildFinishedEvent`` on the process-global :data:`CHILD_FINISHED` topic. The gateway
queues it under the parent session, spawns a delivery worker that wakes the parent so the fold fires
without waiting for the user to type, and folds it into the parent's next turn.

This rail is DELIBERATELY separate from the host-tool (local-script) finish rail so neither delivery
path is perturbed by the other. Since SOFT-2536 the rail IS
durable: the gateway's subscriber writes each event to the ``child_finished_events`` outbox before
enqueueing it in RAM, and carries the row id back on :attr:`ChildFinishedEvent.event_id`. So the
drain now has a real DB rail: a still-NULL
``drained_at`` read at compose time (``undrained_child_event_ids``), a lazy rehydrate of undrained
rows (``list_undrained_child_events``) and a post-delivery CAS (``stamp_child_drained``). The
in-RAM queue is a latency optimisation over that record, not the record itself; the single-shot pop
plus the per-session lock remain the same-process dedup.

Before SOFT-1903 this module also exposed an ``EventBus`` compat class + ``child_event_bus``
singleton with the old ``register``/``deregister``/``emit`` shape. Both were removed once every
caller migrated to ``CHILD_FINISHED.subscribe`` / ``.publish`` — the topic is the only public seam.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from scigent.pubsub import Topic, registry


class ChildFinishedEvent(BaseModel):
    """Emitted once when a background-delegated child Mind reaches a terminal state.

    Frozen for consistency with the other ``evt.*`` events. ``child_session_id`` is None only when the child never
    produced a session row (a wedged child reaped as ``child_timeout``, or a launch-time raise).
    """

    model_config = ConfigDict(frozen=True)  # extra="ignore": older outbox rows may carry retired keys

    background_task_id: str  # the synthetic handle delegate_task returned at launch
    parent_session_id: str  # the session the result is delivered back to
    child_session_id: str | None  # the real child session (h7 lineage cross-ref); None if it never ran
    persona: str
    ok: bool
    summary: str  # one-line, human-facing: "background task succeeded — …" / "… FAILED — child_timeout"
    result_text: str = ""  # SOFT-1514: the child's FULL output, carried intact; the gateway folds only a
    # ≤160-char gist into the host's next turn (full text via get_delegation_result). "" for failed/wedged
    # children. Additive + default-valued so older constructions validate.
    # SOFT-2536 review (B) — ASYMMETRY, deliberate: the IN-RAM event (this one) carries the full text, but
    # the ``child_finished_events`` OUTBOX ROW stores it truncated to ~2000 chars + a "… (truncated)"
    # marker (``persistable_child_event_json`` below). So an event REHYDRATED from the outbox has a
    # truncated ``result_text``. That is safe because every consumer of this field slices it to 160 anyway
    # and the full output lives in the child's durable transcript; do not "restore" the full text to the
    # row — report-shaped children are 50-200 KB and undrained rows are never pruned.
    exit_reason: str | None  # forwarded opaquely from the child kernel (h5); None on timeout/raise
    cost_usd: float
    error: str | None  # set when not ok: "child_timeout" | "child_raised" | …
    # Additive stop metadata. Defaults preserve every older constructor while giving the gateway a
    # branch that cannot confuse an intentional stop with a failure.
    stop_reason: str | None = None
    partial_result_retrievable: bool = False
    # SOFT-3331: a background child may finish only after the background rail's join bound.
    # Defaults keep every ordinary/legacy constructor byte-compatible.
    completion_timing: Literal["ordinary", "late"] = "ordinary"
    # SOFT-3573: bounded, machine-built completion evidence. Defaults preserve old outbox JSON.
    artifact_manifest: dict[str, Any] | None = None
    event_id: str | None = None  # SOFT-2536: the ``child_finished_events`` outbox row id, stamped on by the
    # gateway subscriber AFTER a successful write (``model_copy``) — the handle the drain's eligibility read
    # and post-delivery ``stamp_child_drained`` CAS key on. None means "no durable row" (a publisher other
    # than the gateway subscriber, or a write that failed) and is treated FAIL-OPEN: always eligible, never
    # stamped. Additive + default-valued so older constructions validate, and EXCLUDED from the drain's
    # same-batch field-equality dedup key so it cannot split two otherwise-identical deliveries.


CHILD_FINISHED: Topic[ChildFinishedEvent] = registry.topic("evt.delegation.child_finished", ChildFinishedEvent)


# SOFT-2536 review (B): how much of a finished child's ``result_text`` the OUTBOX ROW keeps.
#
# The row is not a copy of the child's output — the child's DURABLE TRANSCRIPT is (that is what
# ``get_delegation_result`` reads). The row exists only so the parent's next drain can compose the fold,
# and the fold consumes at most ``_BG_NOTICE_HEAD_CHARS`` (160) of it. Persisting the FULL uncapped text
# made every row a redundant second copy of an arbitrarily large payload, retained INDEFINITELY while
# undrained (``prune_drained_child_events`` spares ``drained_at IS NULL``). Report-shaped children are
# 50-200 KB each.
#
# 2000 is the render cap plus ~12x headroom, chosen so that (a) a future increase of
# ``_BG_NOTICE_HEAD_CHARS`` — even a large one — cannot silently start losing folded text, and (b) the
# stored value stays genuinely useful to a human reading the row during an incident. It is still small
# enough that a backlog of undrained rows is bounded by kilobytes, not megabytes.
PERSISTED_RESULT_TEXT_CHARS = 2000
PERSISTED_TRUNCATION_MARKER = "… (truncated)"


def persistable_child_event_json(event: ChildFinishedEvent) -> str:
    """Serialise ``event`` for the ``child_finished_events`` row, with ``result_text`` truncated.

    ASYMMETRY, DELIBERATE — do not "fix" this by storing the full text again: an event rehydrated from
    the outbox carries a TRUNCATED ``result_text`` while the live in-RAM event carries the full one. That
    is safe because the only consumer of the field on this rail truncates it anyway. Verified consumers:

    * ``_prepend_background_block`` (``scigent.gateway.runner``) — collapses and slices to ``_BG_NOTICE_HEAD_CHARS``;
    * ``scigent.session_host.idle_notify.on_child`` — the idle push, which slices to 160 too AND is a
      RAM-only ``CHILD_FINISHED`` subscriber that never see a rehydrated event (the rehydrate
      deliberately does not re-publish);
    * ``scigent.delegation.spawn.get_delegation_result`` — reads the child's ``load_transcript``, never the
      event or the row.

    Nothing reads ``event_json`` other than the rehydrate. So no consumer anywhere expects the full value
    off a rehydrated event, and the truncation is invisible to every rendered surface.

    The marker makes the truncation legible to a human reading the row, so a short stored value is never
    mistaken for a short child output.
    """
    if len(event.result_text) <= PERSISTED_RESULT_TEXT_CHARS:
        return event.model_dump_json()
    trimmed = event.result_text[:PERSISTED_RESULT_TEXT_CHARS] + PERSISTED_TRUNCATION_MARKER
    return event.model_copy(update={"result_text": trimmed}).model_dump_json()


def _reset_for_tests() -> None:
    """Clear all subscribers on CHILD_FINISHED — test isolation (singleton hatch per scigent_dev rule 6)."""
    CHILD_FINISHED._reset_for_tests()

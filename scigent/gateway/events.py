"""WakeFinishedEvent + WAKE_FINISHED topic — the autonomous wake's END signal (SOFT-2544).

The gateway publishes exactly one ``WakeFinishedEvent`` each time an autonomous wake finishes —
``inject_child_turn`` in ``_deliver_child`` (rail ``"child"``), ``inject_host_tool_turn`` in
``_deliver_host_tool`` (rail ``"host_tool"``), or the first-election kickoff (rail ``"workflow"``).
It is the wake-end rail in the ``evt.*`` family,
alongside ``evt.delegation.child_finished``.

**Why a wake-END signal exists at all.** A user can type while a wake holds the session lock. Since
SOFT-2278 step 2 the kernel loop head no longer folds that message into the headless turn
(``fold_busy_messages=False`` for the wake rails), and a wake is not a POST, so the web's turn-end
drain never spawns — the message sits in the kernel's in-RAM ``_pending_queue`` with **no consumer**
until the user sends again (SOFT-2268/SOFT-2544). The web subscribes to this topic and spawns the
missing drain.

★ **Insight — why the END of the wake and not its start.** The obvious trigger, reusing the
finish event (e.g. ``CHILD_FINISHED``), cannot work: that event is what *starts* the wake, so the message has not been
typed yet and a ``has_pending`` check there is always False. Worse, in the one case it is True — the
user typed during their *own* running turn — draining would pop the message out from under a turn
that was about to fold it. At wake end the lock is released, no user turn is in flight, and
``has_pending`` is true exactly when a message was stranded.

★ **Insight — the payload is deliberately a bare fact.** It carries the session and the rail, and
NEVER a pre-computed ``has_pending`` verdict. The publish happens on a delivery thread, one
``call_soon_threadsafe`` hop before the subscriber acts, and a POST can append inside that hop. A
verdict computed here would be stale on arrival and the message would re-strand. The subscriber
re-derives ``has_pending`` and spawns the drain as a single on-loop unit. Pinned by
``test_wake_finished_payload_is_the_bare_fact`` and
``test_a_message_queued_after_the_publish_is_still_drained``.

**Scope — read this precisely.** It says "a delivery attempt finished for this session", not "a turn
ran". An ``inject_*_turn`` acquires the session lock and can then return without a turn when its rail is
empty or the session is close-fenced; the ``finally`` still publishes. That is deliberate and
harmless (an extra, idempotent chance to drain), but the subscriber must still check ``is_running``:
a new user turn can acquire the released lock during the publish-to-subscriber hop, so the signal
does not prove the session is idle. The paths that skip delivery entirely (shutdown) publish
nothing, so a message stranded by an earlier wake waits for the next wake or POST.

**Waypoint, not permanent API.** In the SOFT-1522/SOFT-1643 end-state each platform installs its own
outcome-surfacing rail and owns the wake, which makes this topic redundant — expect it to be
*deleted* then rather than extended. What survives is the check-then-spawn-on-loop discipline.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from scigent.pubsub import Topic, registry

WakeRail = Literal["child", "host_tool", "workflow"]


class WakeFinishedEvent(BaseModel):
    """Emitted once when an autonomous wake turn finishes, successfully or not.

    Frozen + ``extra="forbid"``, matching the ``evt.*`` siblings. The forbid is load-bearing here
    rather than stylistic: it is what makes "never publish a ``has_pending`` verdict" a schema
    error instead of a code-review convention.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str  # the session whose lock the wake just released
    rail: WakeRail  # which wake produced it — child | host_tool | workflow


WAKE_FINISHED: Topic[WakeFinishedEvent] = registry.topic("evt.gateway.wake_finished", WakeFinishedEvent)
# No module-level ``_reset_for_tests`` shim: ``Topic._reset_for_tests`` IS the seam, and
# ``tests/conftest.py``'s autouse fixture calls it on this topic directly. The siblings' copies
# predate that and are mostly unimported — don't add a third.


class ReviewEscalatedEvent(BaseModel):
    """Emitted by a wake delivery worker when an UNATTENDED wake turn ended on a BLOCKING reviewer outcome
    (SOFT-2518, Goal 6 of the reviewer invocation policy).

    A revisions-exhausted deny or a non-fail-open infra block (reviewer truncated/malformed) on a
    headless wake reaches no human — it lands in ``tool_audit`` + a ``messages`` row nobody sees
    until they reopen the session. This event carries the OUTCOME (not just an event ping) through
    the same idle-notify seam ``ChildFinishedEvent`` uses — the CLI ``ReplEscalationPush`` panel and
    the web ``session.notification`` frame — so the block is human-visible live.

    Scoped to BLOCKING only (SOFT-2471's blocking/advisory severity axis): advisory-only outcomes
    proceed on unattended turns and must NOT spam a notification. Frozen + ``extra="forbid"`` matching
    the ``evt.*`` siblings.

    ★ **Why this event MAY carry a composed verdict where ``WAKE_FINISHED`` may not.** The sibling's
    "payload is a bare fact" discipline exists because a ``has_pending`` verdict computed on the
    delivery thread can be stale one ``call_soon_threadsafe`` hop later (a POST can append inside it).
    That does not apply here: a reviewer outcome is an IMMUTABLE PAST fact — nothing appended after
    publish can make "the reviewer blocked X on turn N" untrue — so pre-composing ``summary`` /
    ``outcomes`` is safe. ``turn_id`` is the per-turn identity that makes each block DISTINCT: the
    subscribers dedupe on it, so two separate blocks that share an outcome tag (``revisions-exhausted``
    recurs across turns, unlike a unique ``run_id``) are not collapsed into one — a genuine repeat
    block still notifies.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str  # the ORIGINATING session (the wake ran here); routed up-lineage by subscribers
    severity: Literal["blocking"]  # the SOFT-2471 axis; the only severity that escalates today
    summary: str  # human-readable one-liner naming the outcome(s), e.g. "reviewer blocked delegate_task — revisions exhausted"
    # The terminal-blocking outcome tags (kernel's ``EscalationOutcome`` Literal). Kept as ``str`` at
    # this boundary deliberately: importing the Literal would pull the heavy ``kernel.gates`` into this
    # widely-imported low-level events module. The runner only ever publishes kernel-typed values.
    outcomes: tuple[str, ...]  # e.g. ("revisions-exhausted",)
    turn_id: int | None = None  # SOFT-2518: per-turn identity for dedupe; distinguishes repeat blocks


REVIEW_ESCALATED: Topic[ReviewEscalatedEvent] = registry.topic("evt.gateway.review_escalated", ReviewEscalatedEvent)

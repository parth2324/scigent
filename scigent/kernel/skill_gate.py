"""Scoped delivery of specialist procedure manuals alongside the calls they govern (SOFT-3395).

The gate resolves the single visible ``governs_tools`` owner for a SCIGENT tool and, the first time a
session reaches a tool that manual governs, hands the body to the model. It does **not** decide
whether the call may run: every governed call executes, including every sibling of a parallel batch,
and the manual rides out with one of those calls' results (see ``ScigentAgent._dispatch_tools_concurrent``).

That is a deliberate reversal of this gate's first shape, which *withheld* the call and returned the
body as an ``is_error`` tool_result so the model would re-issue after reading it. Pre-execution
delivery cost two things the withhold was never worth: the denial was a red-X tool card whose output
was the entire manual, i.e. the procedure leaked into the web user's transcript; and a parallel batch
lost every same-owner sibling to a retry denial, so an LLM's N-way dispatch collapsed to one call.
Delivery is now concurrent with execution — the manual reaches context in the same user message as
the results, so it governs how the model READS this batch and how it issues every later call, but it
no longer governs the arguments of the call that triggered it.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from scigent.agents.capability_policy import EXEMPT_TOOL_NAMES
from scigent.skills.index import SkillEntry, SkillsIndex, normalize_tool_name
from scigent.skills.scope import SkillScope
from scigent.state.transcript import SKILL_MANUAL_FRAME, frame_skill_manual

logger = logging.getLogger(__name__)

# A manual larger than this is not delivered at all (fail open, no delivery, ``skill:unavailable``).
# The body rides a tool_result now rather than a deny message, so no transport limit forces the
# number; it is a context-economy ceiling, kept at the value the withholding gate shipped with.
SKILL_MANUAL_MAX_CHARS = 65_000
# Re-exported so the gate's readers keep one import site for the frame; the framing itself lives in
# ``scigent.state.transcript`` because the human-facing projections that must STRIP it cannot import
# the kernel.
SKILL_INJECTION_FRAME = SKILL_MANUAL_FRAME
# Tools no procedure governs, by construction rather than by curation gap: the four shared hubs, plus
# every INTERNAL mechanism wire. ``EXEMPT_TOOL_NAMES`` is SOURCED, not re-listed — the same reason
# ``session_host/activity.is_internal_mechanism_tool`` sources it: a future internal wire is covered
# the moment it is exempted, instead of quietly acquiring a governance question it can never answer.
# ``expand_tool_result`` (the k4/k8 cache drill) is the live case — asking which skill governs the
# kernel re-revealing a result it already holds is a category error, and it fired a fail-open warning
# on every drill.
UNGOVERNED_HUBS = frozenset({"run_python", "get_variables", "load_skill"}) | EXEMPT_TOOL_NAMES

SkillGateAction = Literal["present", "deliver", "claimed", "unmapped", "unavailable"]


def frame_skill_body(body: str) -> str:
    """Return the exact model-visible manual payload appended to a governed call's result."""
    return frame_skill_manual(body)


@dataclass(frozen=True, slots=True)
class SkillGateOutcome:
    """One call's manual-delivery outcome. Never an authorization verdict — the call always runs."""

    action: SkillGateAction
    audit_segment: str = ""
    #: The framed body, non-empty ONLY on ``deliver``. Exactly one call per manual per session
    #: carries it; siblings that share the manual in the same batch return ``claimed`` with "".
    manual: str = ""
    skill_name: str | None = None
    failure_class: str | None = None

    @property
    def body_bearing(self) -> bool:
        """Whether THIS call carries the manual — the bit transcript tagging and eviction key on."""
        return bool(self.manual)


@dataclass(slots=True)
class SkillGateBatch:
    """One dispatch batch's claimed deliveries, shared across parallel decisions."""

    gate: SkillGate
    claimed: set[str] = field(default_factory=set)

    def decide(self, tool_name: object) -> SkillGateOutcome:
        return self.gate._decide(tool_name, claimed=self.claimed)


class SkillGate:
    """Resolve visible primary owners and converge their loaded-state transitions."""

    def __init__(
        self,
        *,
        index: SkillsIndex | Callable[[], SkillsIndex],
        scope: SkillScope,
        loaded_skills: set[str],
        persona: str,
        on_load: Callable[[SkillEntry, str], None] | None = None,
    ) -> None:
        self._index_resolver = index if callable(index) else lambda: index
        self._scope = scope
        self._loaded_skills = loaded_skills
        self._persona = persona
        self._on_load = on_load
        self._lock = threading.RLock()

    def new_batch(self) -> SkillGateBatch:
        return SkillGateBatch(self)

    def decide(self, tool_name: object) -> SkillGateOutcome:
        """Evaluate one call as a one-call batch."""
        return self.new_batch().decide(tool_name)

    def mark_loaded(self, name: str) -> None:
        """Converge a successful explicit ``load_skill`` with gate-loaded state."""
        with self._lock:
            self._loaded_skills.add(name)

    def evict(self, name: str) -> None:
        """Make one non-resident transcript body eligible for re-delivery."""
        with self._lock:
            self._loaded_skills.discard(name)

    def _warn(self, tool: str, failure_class: str, owner: str | None = None) -> None:
        # Deliberately no exception text, body excerpt, claimant roster, or exc_info.
        logger.warning(
            "skill precondition fail-open: tool=%s persona=%s failure_class=%s owner=%s",
            tool,
            self._persona,
            failure_class,
            owner or "<none>",
        )

    def _unavailable(self, tool: str, failure_class: str, owner: str | None = None) -> SkillGateOutcome:
        self._warn(tool, failure_class, owner)
        return SkillGateOutcome(
            "unavailable",
            audit_segment="skill:unavailable",
            skill_name=owner,
            failure_class=failure_class,
        )

    def _decide(self, tool_name: object, *, claimed: set[str]) -> SkillGateOutcome:
        tool = normalize_tool_name(tool_name)
        if tool is None:
            return self._unavailable(str(tool_name), "malformed_tool_name")
        if tool in UNGOVERNED_HUBS:
            return SkillGateOutcome("present")

        # Owner resolution, body read, batch claim, and loaded-bit publication are one atomic
        # operation. The critical section no longer keeps a sibling from executing pre-manual — it
        # cannot, since every sibling executes — but it still makes the delivery EXACTLY-ONCE: two
        # parallel decisions for the same owner must not both read the body and append two copies of
        # the same manual to the same user message.
        with self._lock:
            try:
                index = self._index_resolver()
            except Exception:  # noqa: BLE001 - a partition/index fault must not strand the call
                return self._unavailable(tool, "index_unavailable")
            try:
                owners = self._scope.owners_for_tool(tool, index=index)
            except Exception:  # noqa: BLE001 - an index/scope fault must not strand the call
                return self._unavailable(tool, "owner_resolution_error")
            if not owners:
                # DEBUG, not WARNING, and that is the honest level: most tools have no governing
                # owner and never will (the governed set is a small minority), so a warning here
                # fires on the majority path and trains readers to ignore the channel. The durable
                # signal is the ``skill:unmapped`` audit segment below, which is queryable long
                # after a log line scrolls away. Every OTHER failure class stays at warning: those
                # are wiring or curation defects, where firing at all is the point.
                logger.debug(
                    "skill precondition unmapped: tool=%s persona=%s failure_class=no_visible_owner",
                    tool,
                    self._persona,
                )
                return SkillGateOutcome(
                    "unmapped",
                    audit_segment="skill:unmapped",
                    failure_class="no_visible_owner",
                )
            if len(owners) != 1:
                return self._unavailable(tool, "multiple_visible_owners")

            owner = owners[0]
            name = owner.name
            if name in claimed:
                # A sibling in THIS batch carries the body. Every result in a batch lands in one
                # user message, so the manual is in context before the model reads this call's
                # output — no second copy, and nothing to re-issue.
                return SkillGateOutcome("claimed", skill_name=name)
            if name in self._loaded_skills:
                return SkillGateOutcome("present", skill_name=name)

            # Re-resolve through the authorization boundary immediately before the read. A skills
            # index reload between owner lookup and body access must not retain stale authority.
            try:
                resolved = self._scope.resolve(name, index=index)
            except Exception:  # noqa: BLE001 - fail open without exposing authority internals
                return self._unavailable(tool, "scope_resolution_error", name)
            if resolved is None:
                return self._unavailable(tool, "scope_resolution_failed", name)
            try:
                body = index.load_body_for(resolved)
            except Exception:  # noqa: BLE001 - fail open without leaking the exception/body
                return self._unavailable(tool, "body_read_error", name)
            if not body:
                return self._unavailable(tool, "body_empty", name)
            payload = frame_skill_body(body)
            if len(payload) > SKILL_MANUAL_MAX_CHARS:
                return self._unavailable(tool, "manual_oversize", name)

            claimed.add(name)
            self._loaded_skills.add(name)
            if self._on_load is not None:
                try:
                    self._on_load(resolved, "gate")
                except Exception:  # noqa: BLE001 - attribution must not strand a valid delivery
                    logger.warning(
                        "skill load attribution failed: tool=%s persona=%s failure_class=attribution_error owner=%s",
                        tool,
                        self._persona,
                        name,
                    )
            return SkillGateOutcome(
                "deliver",
                audit_segment="skill:inject",
                manual=payload,
                skill_name=name,
            )

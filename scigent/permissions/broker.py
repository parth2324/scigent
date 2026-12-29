"""The permission broker (throttling plan §D; owner decisions X3/X4, 2026-12-24).

Resolution chain for a tool call of node N, at ANY depth:

1. The governance gate (``kernel/gates.ToolGate``): a deny is final. The broker never sees it.
2. The mode policy (:mod:`scigent.permissions.policy`): ``allow`` (no objection), ``deny`` (final), or
   ``ask``. Only ``ask`` reaches :meth:`PermissionBroker.resolve` (``GateDecision.ask``).
3. A grant that already covers N - its own, or a ``subtree`` grant held by an ancestor (spawn-time
   inheritance) - allows with no round-trip.
4. The ANCESTOR WALK: the nearest ancestor A that HOLDS the permission decides. A holds it when its own
   mode policy allows the call (its allowlist), or it holds a covering grant it may pass down (granted by
   the user, or re-delegable). A's model is told through a steer-style message and answers with the
   host-only tool ``answer_child_permission``. If A is not live (parked, finished, not in a turn that can
   take the message), or A is stopped before it answers, the request goes to the user.
5. Nobody holds it: the USER is asked, over the frame publisher (Qt bus / web), with the full path, the
   tool, its input (editable) and the scopes once / node / subtree.

Every request waits at most :data:`TIMEOUT_S` (60 minutes) from when it was raised - across every hop -
then resolves as deny with :data:`TIMEOUT_MESSAGE` (owner decision r2).

Lock-release rule (review H3): a request waits INSIDE the turn, i.e. under the session's lock, so every
event that ends the turn must resolve it first: :meth:`PermissionBroker.release_session` is called by the
gateway's interrupt (stop, park - park interrupts through it - and close). A request of the stopped
session resolves as deny with ``interrupt``; a request the stopped session was deciding for a descendant
is re-routed to the user. A request of a session being PARKED is kept as ``parked`` and shown again.

"Always" scopes are kept in scigent's own grant table, keyed by session. A CLI rule is sent only for a
root-level session grant decided by the user, always with ``destination="session"``; the CLI's own
suggestions are never passed through (they default to ``localSettings``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Final, Literal

from scigent.permissions import policy
from scigent.permissions.state import PermissionState, PermissionStateError, RequestRow, ToolGrant, clip_input

logger = logging.getLogger(__name__)

TIMEOUT_S: Final = 3600.0
MAX_CHAIN: Final = 64
SCOPES: Final = ("once", "node", "subtree")

#: Frame names (owned by ``scigent.session_host.frames``; mirrored there and pinned by a test).
EVT_PERMISSION_REQUESTED: Final = "session.permission.requested"
EVT_PERMISSION_RESOLVED: Final = "session.permission.resolved"

UNIT_FILE: Final = Path(__file__).resolve().parents[1] / "prompts" / "permission_broker.md"
_SECTION_RE: Final = re.compile(r"^<!-- section: ([a-z0-9-]+) -->[ \t]*$", re.MULTILINE)
_PLACEHOLDER_RE: Final = re.compile(r"\{\{([a-z_]+)\}\}")


@lru_cache(maxsize=1)
def _sections() -> dict[str, str]:
    text = UNIT_FILE.read_text(encoding="utf-8")
    marks = list(_SECTION_RE.finditer(text))
    out: dict[str, str] = {}
    for k, m in enumerate(marks):
        end = marks[k + 1].start() if k + 1 < len(marks) else len(text)
        out[m.group(1)] = text[m.end() : end].strip()
    return out


def unit(name: str, **values: str) -> str:
    """A filled section of the broker unit. ``KeyError`` for a missing section or placeholder."""
    template = _sections()[name]

    def sub(m: re.Match[str]) -> str:
        if m.group(1) not in values:
            raise KeyError(f"no value for permission-broker placeholder {{{{{m.group(1)}}}}}")
        return str(values[m.group(1)])

    return _PLACEHOLDER_RE.sub(sub, template)


TIMEOUT_MESSAGE: Final = unit("timed-out")

Decision = Literal["allow", "deny"]


@dataclass(frozen=True, slots=True)
class PermissionOutcome:
    """The broker's answer. An "always" answer (scope ``node``/``subtree``) is remembered ONLY in scigent's
    grant table (:meth:`PermissionBroker.covering_grant`), never as a provider-side allow rule: such a rule
    is resolved before the gate, so later calls would skip the gate's write and command policy."""

    allow: bool
    message: str = ""
    updated_input: dict[str, Any] | None = None
    interrupt: bool = False
    scope: str = "once"
    decided_by: str = ""
    request_id: str | None = None


@dataclass(slots=True)
class BrokerPorts:
    """What the broker needs from the running system. Every port is optional except ``ancestors``.

    * ``ancestors(sid)`` - the delegation chain at and above ``sid``, nearest first (reflexive allowed).
    * ``mode_of(sid)`` - the effective autonomy mode 0..3, ``None`` when unconfigured.
    * ``deliver_to_host(host_sid, text)`` - write a steer-style message into the host's RUNNING turn;
      True only when that turn took it and can answer (``None``: no host routing, ask the user).
    * ``publish(sid, event_type, data)`` - the frame publisher (``None``: no UI attached - a request that
      would go to the user is denied at once instead of waiting an hour for nobody).
    * ``is_parking(sid)`` - a park is in progress for ``sid``.
    """

    ancestors: Callable[[str], Iterable[str]]
    mode_of: Callable[[str], int | None] = lambda _sid: None
    deliver_to_host: Callable[[str, str], bool] | None = None
    publish: Callable[[str, str, dict[str, Any]], Any] | None = None
    is_parking: Callable[[str], bool] = lambda _sid: False
    clock: Callable[[], float] = time.time


@dataclass(slots=True)
class _Pending:
    row: RequestRow
    tool_input: dict[str, Any]
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[PermissionOutcome]
    chain: list[str] = field(default_factory=list)  # nearest first


def _short(value: Any, limit: int = 1500) -> str:
    try:
        text = json.dumps(clip_input(value, 400), ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        text = str(value)
    return text if len(text) <= limit else text[:limit] + "..."


class PermissionBroker:
    """One per process (see :func:`broker`). Thread-safe; :meth:`resolve` runs on the caller's loop."""

    def __init__(self, state: PermissionState, ports: BrokerPorts, *, timeout_s: float = TIMEOUT_S) -> None:
        self.state = state
        self.ports = ports
        self.timeout_s = float(timeout_s)
        self._lock = threading.RLock()
        self._pending: dict[str, _Pending] = {}

    # ------------------------------------------------------------------------------ lineage / policy
    def chain(self, session_id: str) -> list[str]:
        """``[session_id, parent, ..., root]``: cycle-guarded, bounded at :data:`MAX_CHAIN` (no silent
        depth cap below the configured delegation depth)."""
        out = [session_id]
        try:
            for sid in self.ports.ancestors(session_id):
                if sid == session_id and len(out) == 1:
                    continue
                if not isinstance(sid, str) or not sid or sid in out:
                    break
                out.append(sid)
                if len(out) > MAX_CHAIN:
                    break
        except Exception:  # noqa: BLE001 - an unreadable lineage reads as a root: the user decides
            logger.warning("permissions: lineage of %s unavailable; treating it as a root", session_id, exc_info=True)
            return [session_id]
        return out

    def _mode(self, session_id: str) -> int | None:
        try:
            mode = self.ports.mode_of(session_id)
        except Exception:  # noqa: BLE001 - an unreadable mode applies the most restrictive row
            return 0
        return mode if isinstance(mode, int) and not isinstance(mode, bool) else None

    def mode_verdict(self, session_id: str, tool_name: str, args: Mapping[str, Any] | None) -> policy.Verdict:
        return policy.mode_verdict(tool_name, dict(args or {}), self._mode(session_id))

    def mode_denial(self, session_id: str, tool_name: str) -> str:
        if policy.classify(tool_name) == "spawn":
            # Q5 has one authored home: the autonomy unit's spawn refusal (composed here, not copied).
            from scigent.runtime.autonomy import unit_section

            return unit_section("spawn-refused")
        mode = self._mode(session_id)
        return unit("mode-denied", tool=tool_name, mode=str(mode if mode is not None else "unset"))

    # ------------------------------------------------------------------------------ grants
    def covering_grant(self, chain: list[str], tool_name: str) -> ToolGrant | None:
        """A grant that lets ``chain[0]`` run ``tool_name`` itself: its own, or an ancestor's subtree grant."""
        if not chain:
            return None
        node, above = chain[0], set(chain[1:])
        for g in self.state.grants_for(chain):
            if g.matches(tool_name) and (g.holder == node or (g.scope == "subtree" and g.holder in above)):
                return g
        return None

    def holds(self, chain: list[str], tool_name: str, args: Mapping[str, Any] | None) -> bool:
        """Whether ``chain[0]`` holds the permission and may decide for its descendants."""
        if self.mode_verdict(chain[0], tool_name, args) == "allow":
            return True
        g = self.covering_grant(chain, tool_name)
        return g is not None and g.can_decide_for_children

    def decider(self, chain: list[str], tool_name: str, args: Mapping[str, Any] | None) -> str | None:
        """The nearest ancestor (``chain[1:]``) that holds the permission, else ``None`` (the user)."""
        for i in range(1, len(chain)):
            if self.holds(chain[i:], tool_name, args):
                return chain[i]
        return None

    def grant(
        self, holder: str, tool: str, *, scope: str = "node", granted_by: str = "user", redelegate: bool = False
    ) -> ToolGrant:
        return self.state.add_grant(
            holder,
            tool,
            scope="subtree" if scope == "subtree" else "node",
            granted_by=granted_by,
            redelegate=redelegate,
        )

    def inherit_grants(
        self, parent_id: str, child_id: str, grant_ids: Iterable[str], *, redelegate: bool = False
    ) -> list[ToolGrant]:
        """Spawn-time inheritance: the parent passes the named grants it can decide with to ``child_id``.
        A grant the parent may not pass down (from an ancestor, not re-delegable) is skipped."""
        wanted = set(grant_ids)
        parent_chain = self.chain(parent_id)
        out: list[ToolGrant] = []
        for g in self.state.grants_for(parent_chain):
            if g.grant_id not in wanted or not g.can_decide_for_children:
                continue
            if g.holder != parent_id and g.scope != "subtree":
                continue
            out.append(self.grant(child_id, g.tool, scope="node", granted_by=parent_id, redelegate=redelegate))
        return out

    # ------------------------------------------------------------------------------ resolve
    async def resolve(
        self,
        session_id: str,
        tool_name: str,
        args: Mapping[str, Any] | None,
        *,
        agent_id: str | None = None,
        user_only: bool = False,
        category: str | None = None,
    ) -> PermissionOutcome:
        """Resolve one ``ask``. Never raises except ``CancelledError`` (the request is then cancelled)."""
        tool_input = dict(args or {})
        chain = self.chain(session_id)
        if not user_only:
            g = self.covering_grant(chain, tool_name)
            if g is not None:
                return PermissionOutcome(True, scope=g.scope, decided_by=f"grant:{g.granted_by}")
        decider = None if user_only else self.decider(chain, tool_name, tool_input)
        now = self.ports.clock()
        row = RequestRow(
            request_id=uuid.uuid4().hex[:16],
            session_id=session_id,
            tool_name=tool_name,
            category=category or policy.classify(tool_name, tool_input),
            chain=list(reversed(chain)),
            raised_at=now,
            deadline_at=now + self.timeout_s,
            routed_to=decider or "user",
            agent_id=agent_id,
            tool_input=tool_input,
            user_only=user_only,
        )
        loop = asyncio.get_running_loop()
        pending = _Pending(row, tool_input, loop, loop.create_future(), chain)
        with self._lock:
            self._pending[row.request_id] = pending
        self._persist(row)

        routed = False
        if decider is not None and self.ports.deliver_to_host is not None:
            text = unit(
                "child-request",
                request_id=row.request_id,
                child=session_id,
                path=" > ".join(row.chain),
                tool=tool_name,
                input=_short(tool_input),
            )
            try:
                routed = bool(await asyncio.to_thread(self.ports.deliver_to_host, decider, text))
            except Exception:  # noqa: BLE001 - a failed delivery falls back to the user
                logger.warning("permissions: delivery to host %s failed", decider, exc_info=True)
                routed = False
        if routed:
            self._publish_requested(pending)
        else:
            self._route_to_user(pending)

        try:
            remaining = max(0.0, row.deadline_at - self.ports.clock())
            return await asyncio.wait_for(asyncio.shield(pending.future), timeout=remaining)
        except TimeoutError:
            self._settle(
                row.request_id, PermissionOutcome(False, TIMEOUT_MESSAGE, request_id=row.request_id), "timed_out", None
            )
            return await pending.future
        except asyncio.CancelledError:
            self._settle(
                row.request_id,
                PermissionOutcome(False, unit("stopped", tool=tool_name, event="cancelled"), interrupt=True),
                "cancelled",
                None,
            )
            raise

    def _route_to_user(self, pending: _Pending) -> None:
        row = pending.row
        row.routed_to = "user"
        if self.ports.publish is None:
            self._settle(
                row.request_id,
                PermissionOutcome(False, unit("unreachable", tool=row.tool_name), request_id=row.request_id),
                "denied",
                "system",
            )
            return
        self._persist(row)
        self._publish_requested(pending)

    # ------------------------------------------------------------------------------ answers
    def answer_user(
        self,
        request_id: str,
        *,
        allow: bool,
        scope: str = "once",
        edited_input: Mapping[str, Any] | None = None,
        reason: str = "",
    ) -> bool:
        """The user's answer (UI). False when the request is no longer pending."""
        with self._lock:
            pending = self._pending.get(request_id)
        if pending is None:
            return False
        row = pending.row
        scope = scope if scope in SCOPES else "once"
        if not allow:
            note = f" {reason.strip()}" if reason and reason.strip() else ""
            msg = unit("denied", who="the user", tool=row.tool_name, reason=note)
            return self._settle(
                request_id,
                PermissionOutcome(False, msg, scope=scope, decided_by="user", request_id=request_id),
                "denied",
                "user",
                scope,
            )
        if scope != "once" and not row.user_only:
            self._try_grant(row.session_id, row.tool_name, scope=scope, granted_by="user", redelegate=True)
        updated = dict(edited_input) if isinstance(edited_input, Mapping) else None
        outcome = PermissionOutcome(
            True,
            updated_input=updated,
            scope=scope,
            decided_by="user",
            request_id=request_id,
        )
        return self._settle(request_id, outcome, "allowed", "user", scope)

    def answer_child_permission(
        self, host_session_id: str, request_id: str, decision: str, scope: str = "once", *, redelegate: bool = False
    ) -> dict[str, Any]:
        """The deciding ancestor's answer (the host-only tool). Only the session the request was routed
        to may answer, and only while it still holds the permission."""
        decision = str(decision or "").strip().lower()
        scope = str(scope or "once").strip().lower()
        if decision not in ("allow", "deny"):
            return {"ok": False, "error": "invalid_decision", "hint": 'decision must be "allow" or "deny"'}
        if scope not in SCOPES:
            return {"ok": False, "error": "invalid_scope", "hint": 'scope must be "once", "node" or "subtree"'}
        with self._lock:
            pending = self._pending.get(request_id)
        if pending is None:
            return {"ok": False, "error": "not_pending", "request_id": request_id}
        row = pending.row
        if row.routed_to != host_session_id:
            return {"ok": False, "error": "not_yours", "request_id": request_id}
        idx = pending.chain.index(host_session_id) if host_session_id in pending.chain else -1
        if idx < 1:
            return {"ok": False, "error": "not_an_ancestor", "request_id": request_id}
        if decision == "allow" and not self.holds(pending.chain[idx:], row.tool_name, pending.tool_input):
            # The host lost the permission since it was asked: the user decides instead.
            self._route_to_user(pending)
            return {"ok": False, "error": "no_longer_held", "routed_to": "user", "request_id": request_id}
        if decision == "deny":
            msg = unit("denied", who=f"the parent agent {host_session_id}", tool=row.tool_name, reason="")
            self._settle(
                request_id,
                PermissionOutcome(False, msg, decided_by=host_session_id, request_id=request_id),
                "denied",
                host_session_id,
                scope,
            )
            return {"ok": True, "request_id": request_id, "decision": "deny"}
        if scope != "once":
            self._try_grant(
                row.session_id, row.tool_name, scope=scope, granted_by=host_session_id, redelegate=redelegate
            )
        outcome = PermissionOutcome(True, scope=scope, decided_by=host_session_id, request_id=request_id)
        self._settle(request_id, outcome, "allowed", host_session_id, scope)
        return {"ok": True, "request_id": request_id, "decision": "allow", "scope": scope}

    def _try_grant(self, holder: str, tool: str, **kw: Any) -> None:
        try:
            self.grant(holder, tool, **kw)
        except (PermissionStateError, ValueError):
            logger.warning("permissions: could not record a %s grant for %s", tool, holder, exc_info=True)

    # ------------------------------------------------------------------------------ lock-release rule
    def release_session(self, session_id: str, *, event: str = "stopped") -> int:
        """Resolve every request that must not outlive ``session_id``'s turn. Returns how many moved.

        Call BEFORE the turn's lock is released (stop / interrupt / park / close). The session's own
        requests resolve as deny with ``interrupt`` (``parked`` while a park is in progress, so they are
        shown again on resume); requests ``session_id`` was deciding for a descendant go to the user."""
        try:
            parking = bool(self.ports.is_parking(session_id))
        except Exception:  # noqa: BLE001
            parking = False
        with self._lock:
            items = list(self._pending.values())
        moved = 0
        for p in items:
            if p.row.session_id == session_id:
                ev = "parked" if parking else event
                outcome = PermissionOutcome(
                    False, unit("stopped", tool=p.row.tool_name, event=ev), interrupt=True, request_id=p.row.request_id
                )
                if self._settle(p.row.request_id, outcome, "parked" if parking else "cancelled", None):
                    moved += 1
            elif p.row.routed_to == session_id:
                self._route_to_user(p)
                moved += 1
        return moved

    # ------------------------------------------------------------------------------ settle / publish
    def _settle(
        self,
        request_id: str,
        outcome: PermissionOutcome,
        status: str,
        answered_by: str | None,
        scope: str | None = None,
    ) -> bool:
        with self._lock:
            pending = self._pending.pop(request_id, None)
        if pending is None:
            return False
        row = pending.row
        row.status = status  # type: ignore[assignment]
        row.answered_by = answered_by
        row.scope = scope
        row.reason = outcome.message
        row.resolved_at = self.ports.clock()
        self._persist(row)
        self._publish(
            row,
            EVT_PERMISSION_RESOLVED,
            {"request_id": request_id, "status": status, "scope": scope, "answered_by": answered_by},
        )
        outcome = outcome if outcome.request_id else PermissionOutcome(**{**_asdict(outcome), "request_id": request_id})

        def _set() -> None:
            if not pending.future.done():
                pending.future.set_result(outcome)

        try:
            pending.loop.call_soon_threadsafe(_set)
        except RuntimeError:  # the requesting loop is closed: nobody waits any more
            pass
        return True

    def _persist(self, row: RequestRow) -> None:
        try:
            self.state.put_request(row)
        except (PermissionStateError, OSError, ValueError):
            logger.warning("permissions: could not persist request %s", row.request_id, exc_info=True)

    def _publish_requested(self, pending: _Pending) -> None:
        row = pending.row
        data = {**self._display(row), "tool_input": clip_input(pending.tool_input)}
        self._publish(row, EVT_PERMISSION_REQUESTED, data)

    def _publish(self, row: RequestRow, event_type: str, data: dict[str, Any]) -> None:
        if self.ports.publish is None:
            return
        targets = [row.chain[0]] if row.chain else []
        if row.session_id not in targets:
            targets.append(row.session_id)
        for sid in targets:
            try:
                self.ports.publish(sid, event_type, {**data, "conversation_id": sid, "session_id": row.session_id})
            except Exception:  # noqa: BLE001 - a UI fault never decides a permission
                logger.warning("permissions: publishing %s to %s failed", event_type, sid, exc_info=True)

    @staticmethod
    def _display(row: RequestRow) -> dict[str, Any]:
        return {
            "request_id": row.request_id,
            "session_id": row.session_id,
            "agent_id": row.agent_id,
            "tool_name": row.tool_name,
            "category": row.category,
            "chain": list(row.chain),
            "raised_at": row.raised_at,
            "deadline_at": row.deadline_at,
            "routed_to": row.routed_to,
            "status": row.status,
            "user_only": row.user_only,
            "scopes": ["once"] if row.user_only else list(SCOPES),
        }

    # ------------------------------------------------------------------------------ read model
    def pending_for(self, session_id: str) -> list[dict[str, Any]]:
        """Open requests in ``session_id``'s subtree (its own and its descendants'), oldest first: live
        pending requests, plus parked rows from the store (shown again on resume)."""
        with self._lock:
            live = [p for p in self._pending.values() if session_id in p.row.chain]
        out = [{**self._display(p.row), "tool_input": clip_input(p.tool_input)} for p in live]
        seen = {d["request_id"] for d in out}
        try:
            stored = self.state.requests(statuses=("parked",))
        except Exception:  # noqa: BLE001
            stored = []
        for r in stored:
            chain = r.get("chain") if isinstance(r.get("chain"), list) else []
            if r.get("request_id") in seen or session_id not in chain:
                continue
            out.append({k: r.get(k) for k in (*self._display_keys(), "tool_input")})
        out.sort(key=lambda d: float(d.get("raised_at") or 0.0))
        return out

    @staticmethod
    def _display_keys() -> tuple[str, ...]:
        return (
            "request_id", "session_id", "agent_id", "tool_name", "category", "chain", "raised_at",
            "deadline_at", "routed_to", "status", "user_only",
        )  # fmt: skip

    def is_pending(self, request_id: str) -> bool:
        with self._lock:
            return request_id in self._pending

    def dismiss_parked(self, session_id: str) -> int:
        """Mark a resumed session's parked rows ``cancelled`` (the resumed turn re-asks if it still needs it)."""
        n = 0
        for r in self.state.requests(statuses=("parked",)):
            if r.get("session_id") != session_id:
                continue
            try:
                row = RequestRow(**{k: r[k] for k in RequestRow.__dataclass_fields__ if k in r})
            except TypeError:
                continue
            row.status = "cancelled"
            row.resolved_at = self.ports.clock()
            self._persist(row)
            n += 1
        return n


def _asdict(outcome: PermissionOutcome) -> dict[str, Any]:
    return {f: getattr(outcome, f) for f in PermissionOutcome.__dataclass_fields__}


# ---------------------------------------------------------------------------------- gate binding


class GateBinding:
    """The per-session seam ``gates.build_can_use_tool`` consults after a gate ALLOW: ``verdict`` (the
    mode policy: allow / ask / deny) and ``resolve`` (an ``ask``)."""

    def __init__(self, broker_: PermissionBroker, session_id: str) -> None:
        self._broker = broker_
        self.session_id = session_id

    def verdict(self, tool_name: str, args: Mapping[str, Any] | None) -> policy.Verdict:
        try:
            return self._broker.mode_verdict(self.session_id, tool_name, args)
        except Exception:  # noqa: BLE001 - a policy fault asks rather than silently allowing
            logger.warning("permissions: mode policy failed for %s", tool_name, exc_info=True)
            return "ask"

    def denial(self, tool_name: str) -> str:
        return self._broker.mode_denial(self.session_id, tool_name)

    async def resolve(self, tool_name: str, args: Mapping[str, Any] | None, ctx: Any = None) -> PermissionOutcome:
        agent_id = getattr(ctx, "agent_id", None)
        return await self._broker.resolve(
            self.session_id, tool_name, args, agent_id=agent_id if isinstance(agent_id, str) else None
        )

    async def resolve_outside(
        self, tool_name: str, args: Mapping[str, Any] | None, path: str, ctx: Any = None
    ) -> PermissionOutcome:
        """A root's write to ``path`` outside its reach: a user-only ask; an approval records a session write
        contract over exactly that path, so no tool grant ever opens other paths."""
        from scigent.permissions.access import AccessError, resolver

        agent_id = getattr(ctx, "agent_id", None)
        outcome = await self._broker.resolve(
            self.session_id,
            tool_name,
            args,
            agent_id=agent_id if isinstance(agent_id, str) else None,
            user_only=True,
            category="access_outside",
        )
        if not outcome.allow:
            return outcome
        try:
            resolver(self._broker).grant("session", self.session_id, path, write=True, granted_by="user")
        except AccessError as exc:
            return PermissionOutcome(False, str(exc), decided_by="user", request_id=outcome.request_id)
        # The approval covers this path only, so an edited input (another path) is not carried.
        return replace(outcome, updated_input=None)


# ---------------------------------------------------------------------------------- process broker


def _default_ancestors(session_id: str) -> Iterable[str]:
    from scigent.state.db import get_state_db

    return get_state_db().session_ancestors(session_id, max_depth=MAX_CHAIN, spawn_kind="delegate")


def _default_mode(session_id: str) -> int | None:
    from scigent.runtime import autonomy

    res = autonomy.resolve(session_id)
    return res.mode if res.configured else None


def _default_is_parking(session_id: str) -> bool:
    from scigent.runtime import park

    return park.parking(session_id) is not None


def default_ports() -> BrokerPorts:
    return BrokerPorts(ancestors=_default_ancestors, mode_of=_default_mode, is_parking=_default_is_parking)


_BROKER_LOCK = threading.Lock()
_broker: PermissionBroker | None = None


def broker() -> PermissionBroker:
    """The process broker (created lazily over the settings-dir store and the default ports)."""
    global _broker
    with _BROKER_LOCK:
        if _broker is None:
            try:
                from scigent.permissions.state import default_store_path

                state = PermissionState(default_store_path())
            except Exception:  # noqa: BLE001 - no settings dir: keep working in memory
                logger.warning("permissions: settings store unavailable; using memory", exc_info=True)
                state = PermissionState.memory()
            _broker = PermissionBroker(state, default_ports())
        return _broker


def install_broker(new: PermissionBroker | None) -> None:
    """Use ``new`` as the process broker (tests; ``None`` re-creates lazily on the next use)."""
    global _broker
    with _BROKER_LOCK:
        _broker = new


def configure(
    *, publish: Callable[[str, str, dict[str, Any]], Any] | None = None, gateway: Any = None
) -> PermissionBroker:
    """Attach the running system's ports to the process broker: the frame publisher (UI elicitation)
    and the gateway (host delivery). Called once by the app that owns them."""
    b = broker()
    if publish is not None:
        b.ports.publish = publish
    if gateway is not None:
        b.ports.deliver_to_host = GatewayHostDelivery(gateway)
    return b


def gate_binding(session_id: str) -> GateBinding | None:
    """The ``build_can_use_tool`` seam for ``session_id`` (``None`` for an empty id)."""
    if not session_id:
        return None
    return GateBinding(broker(), session_id)


class GatewayHostDelivery:
    """``deliver_to_host`` over the gateway: write the message into the host's RUNNING worker call via
    the model router's steer contract. No queue fallback: a host with no running call is not live, and
    its request goes to the user (a queued message would reach it stale). The host must be able to call
    ``answer_child_permission`` (it is in its tool set)."""

    TOOL = "answer_child_permission"

    def __init__(self, gateway: Any) -> None:
        self._gateway = gateway

    def __call__(self, host_session_id: str, text: str) -> bool:
        agents = getattr(self._gateway, "_agents", None)
        agent = agents.get(host_session_id) if agents is not None else None
        if agent is None:
            return False
        names = {getattr(t, "name", None) for t in (getattr(agent, "tools", None) or ())}
        if self.TOOL not in names and f"{policy.MCP_PREFIX}{self.TOOL}" not in names:
            return False
        guard = getattr(agent, "_steer_guard", None)
        steer_fn = getattr(getattr(agent, "router", None), "steer", None)
        if guard is None or not callable(steer_fn):
            return False
        with guard():
            if not getattr(agent, "_steer_window_open", False):
                return False
            delivered = bool(steer_fn(host_session_id, text))
            if delivered:
                delivered_list = getattr(agent, "_delivered_steers", None)
                if isinstance(delivered_list, list):
                    delivered_list.append(text)  # recorded as a user row when the call returns
        return delivered

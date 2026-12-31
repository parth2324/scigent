"""Park: the ONE home of "save work for a later resume" (throttling plan B.3, shared with layer A).

``park`` = stop the work + a model-free ledger checkpoint + a ``paused_*`` session status. It is used by
the usage governor (``paused_quota``, :mod:`scigent.runtime.usage_governor`), by the RAM governor's
sustained-red path (``paused_memory``) and by a turn that runs out of its iteration budget
(``paused_budget``, :func:`pause_for_budget`, called by the session's own kernel). Other layers import
from here; nobody re-implements a park.

Per session (:func:`park_session`), in this order:

1. wait for the in-flight turn to finish, up to a shared grace deadline (plan: ~30 s), then drain
   the session's pending workspace writes to disk (bounded; a no-op for a session that never used the
   workspace), so the buffer drains BEFORE anything is stopped;
2. append a ``checkpoint`` to the session ledger, built from kernel-side state only (ledger goals and
   open questions, recent ledger nodes, the children's statuses) — **no model call**, so it works when
   the quota is exhausted;
3. set ``sessions.status`` to ``paused_quota`` / ``paused_memory`` (a NON-terminal status);
4. interrupt / stop whatever is still running (through :class:`ParkPorts`), then wait a bounded time
   for it to unwind and re-assert the paused status if the unwind stamped ``interrupted``/``active``;
   after an interrupt, drain workspace writes once more (whatever the unwinding turn still queued).

Writing the status BEFORE the interrupt matters: a fan-out child's stop finalizes through a CAS on
``status='active'`` and so loses to the paused row instead of stamping it terminal.

:func:`park_tree` parks **bottom-up through the whole delegation tree at any depth**: every child is
parked before its parent (post-order), so a parent's interrupt never cascades into an unparked child.

Nothing auto-resumes. :func:`unpark` is the resume-side status flip a USER action calls;
:func:`latest_checkpoint` returns the checkpoint text to splice into context on resume.

Ledger shape: the plan left "new kind or tagged note" open; a new kind needs a schema migration, so a
checkpoint is a ``note`` whose ``source_ref`` is ``park:<park_id>`` (idempotent per park) and whose
title starts with :data:`CHECKPOINT_TITLE_PREFIX`. ``resume_after`` lives in the checkpoint's detail
(no new session column), read back by :func:`latest_checkpoint`.

Qt-free; imports the state layer lazily (types only at module level).
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal, Protocol

logger = logging.getLogger(__name__)

ParkReason = Literal["quota", "memory", "budget"]

PAUSED_QUOTA: Final = "paused_quota"
PAUSED_MEMORY: Final = "paused_memory"
PAUSED_BUDGET: Final = "paused_budget"
#: The ``sessions.status`` values a park writes. NON-terminal (absent from
#: ``state.db.SESSION_TERMINAL_STATUSES``), never woken automatically, flipped back only by :func:`unpark`.
PARK_STATUSES: Final[frozenset[str]] = frozenset({PAUSED_QUOTA, PAUSED_MEMORY, PAUSED_BUDGET})
_STATUS_FOR_REASON: Final[dict[str, str]] = {"quota": PAUSED_QUOTA, "memory": PAUSED_MEMORY, "budget": PAUSED_BUDGET}

#: Statuses a park acts on. ``interrupted`` (already resumable, not running), ``ended`` (closed) and
#: every terminal outcome are left as they are.
PARKABLE_STATUSES: Final[frozenset[str]] = frozenset({"active", "awaiting_background"})
#: Statuses a budget pause acts on. The pausing turn is the session's own, so its row reads ``active``;
#: a delegated child resumed from ``interrupted`` keeps that status for its whole resumed run.
BUDGET_PAUSABLE_STATUSES: Final[frozenset[str]] = frozenset({"active", "awaiting_background", "interrupted"})
#: Statuses an interrupt's unwind may stamp over the paused row; the park re-asserts over these.
_REASSERT_FROM: Final[frozenset[str]] = frozenset({"active", "interrupted"})

CHECKPOINT_TITLE_PREFIX: Final = "Checkpoint: parked"
CHECKPOINT_SOURCE_PREFIX: Final = "park:"
_RESUME_AFTER_LABEL: Final = "Resume after: "

DEFAULT_GRACE_S: Final = 30.0
DEFAULT_UNWIND_S: Final = 10.0
#: Bound on each workspace drain (``workspace.integration.flush_session``) inside a park.
DEFAULT_WORKSPACE_FLUSH_S: Final = 10.0
#: Hard bound on the tree walk (a corrupt parent chain must not stall a park).
MAX_TREE_NODES: Final = 2000
MAX_TREE_DEPTH: Final = 32

_parking_lock = threading.Lock()
_parking: dict[str, str] = {}


def status_for(reason: ParkReason) -> str:
    """``"quota"`` -> ``paused_quota``, ``"memory"`` -> ``paused_memory``, ``"budget"`` -> ``paused_budget``."""
    try:
        return _STATUS_FOR_REASON[reason]
    except KeyError:
        raise ValueError(f"unknown park reason: {reason!r}") from None


def is_parked_status(status: object) -> bool:
    return isinstance(status, str) and status in PARK_STATUSES


def parking(session_id: str) -> str | None:
    """The paused status a park is writing for ``session_id`` right now, else ``None``.

    For cooperating unwind code: a session being parked should end ``paused_*``, not ``stopped``."""
    with _parking_lock:
        return _parking.get(session_id)


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# -- ports ------------------------------------------------------------------------------------------


class ParkPorts(Protocol):
    """What a park needs from the running system. The default binding is :class:`GatewayParkPorts`."""

    def is_busy(self, session_id: str) -> bool:
        """Whether this process is running a turn / thread for the session right now."""
        ...

    def interrupt(self, session_id: str, status: str) -> bool:
        """Stop the session's running work. ``status`` is the paused status being written (a stop
        reason for substrates that take one). Returns whether anything was signalled."""
        ...


class _StateDBLike(Protocol):  # the StateDB surface a park uses (tests pass a real sqlite StateDB)
    def get_session(self, session_id: str) -> dict[str, Any] | None: ...
    def list_child_sessions(self, parent_session_id: str, *, spawn_kind: str | None = None) -> list[dict[str, Any]]: ...
    def set_session_status(self, session_id: str, status: str) -> bool: ...
    def add_ledger_node(self, session_id: str, req: Any) -> Any: ...
    def get_ledger_view(self, session_id: str, *, limit: int = 1000) -> Any: ...


# -- tree -------------------------------------------------------------------------------------------


def _is_tree_edge(row: Mapping[str, Any]) -> bool:
    """A delegation edge: a delegate child, or a ``delegation``-mode fork. ``/fork`` branches and
    ``/detach`` record a parent edge for otherwise independent sessions; those are not children."""
    kind = row.get("spawn_kind")
    return kind == "delegate" or (kind == "fork" and row.get("fork_mode") == "delegation")


def park_order(state_db: _StateDBLike, roots: Iterable[str]) -> list[str]:
    """Every session under ``roots`` (inclusive), children before parents, each once.

    Any depth (bounded by :data:`MAX_TREE_DEPTH` / :data:`MAX_TREE_NODES`), cycle-safe. A root that
    is itself a descendant of another root is placed by the tree, not by the input order."""
    roots = [r for r in dict.fromkeys(roots) if isinstance(r, str) and r]
    children: dict[str, list[str]] = {}
    seen: set[str] = set()
    frontier = list(roots)
    depth = 0
    while frontier and depth <= MAX_TREE_DEPTH and len(seen) < MAX_TREE_NODES:
        nxt: list[str] = []
        for sid in frontier:
            if sid in seen or len(seen) >= MAX_TREE_NODES:
                continue
            seen.add(sid)
            try:
                rows = state_db.list_child_sessions(sid)
            except Exception:  # noqa: BLE001 - one unreadable node must not abort the park
                logger.warning("park: could not list children of %s", sid, exc_info=True)
                rows = []
            kids = [str(r["id"]) for r in rows if _is_tree_edge(r) and r.get("id")]
            children[sid] = kids
            nxt.extend(k for k in kids if k not in seen)
        frontier = nxt
        depth += 1
    has_parent = {k for kids in children.values() for k in kids if k in seen}
    order: list[str] = []
    placed: set[str] = set()

    def visit(sid: str, guard: set[str]) -> None:
        if sid in placed or sid in guard:
            return
        guard.add(sid)
        for kid in children.get(sid, ()):
            visit(kid, guard)
        guard.discard(sid)
        if sid in seen and sid not in placed:
            placed.add(sid)
            order.append(sid)

    for sid in [r for r in roots if r not in has_parent] + roots:
        visit(sid, set())
    return order


# -- checkpoint -------------------------------------------------------------------------------------


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


def build_checkpoint(
    state_db: _StateDBLike,
    session_id: str,
    *,
    status: str,
    park_id: str,
    resume_after: float | None,
    in_progress: str | None = None,
    now: float | None = None,
) -> Any:
    """The ledger ``LedgerNodeCreate`` for one session's checkpoint. Model-free: reads the ledger
    view (active goals and questions, recent nodes) and the children rows; never raises for a
    missing ledger. This is the one authored home of the checkpoint's wording."""
    from scigent.state.session_ledger import MAX_LEDGER_DETAIL_CHARS, LedgerNodeCreate

    goals: list[str] = []
    questions: list[str] = []
    recent: list[str] = []
    try:
        view = state_db.get_ledger_view(session_id, limit=500)
        nodes = [n for n in view.nodes if n.kind != "group" and n.status == "active"]
        goals = [n.title for n in nodes if n.kind == "goal"]
        questions = [n.title for n in nodes if n.kind == "question"]
        recent = [
            f"{n.kind}: {n.title}"
            for n in nodes
            if n.kind not in ("goal", "question") and not n.title.startswith(CHECKPOINT_TITLE_PREFIX)
        ][-5:]
    except Exception:  # noqa: BLE001 - a checkpoint without ledger context still records the park
        logger.debug("park: ledger view unavailable for %s", session_id, exc_info=True)
    kids: list[str] = []
    try:
        for row in state_db.list_child_sessions(session_id):
            if _is_tree_edge(row):
                kids.append(f"{row.get('id')} ({row.get('active_agent_id') or '?'}): {row.get('status') or 'active'}")
    except Exception:  # noqa: BLE001
        logger.debug("park: children unavailable for %s", session_id, exc_info=True)

    when = _iso(time.time() if now is None else now)
    lines = [f"Parked as {status} at {when}. Nothing resumes automatically; the user resumes it."]
    lines.append(_RESUME_AFTER_LABEL + (_iso(resume_after) or "when the user resumes"))
    lines.append("In progress: " + (_clip(in_progress, 600) if in_progress else "not recorded; see Recent"))
    if recent:
        lines.append("Recent:")
        lines.extend(f"- {_clip(r, 200)}" for r in recent)
    lines.append("Next step: " + ("; ".join(_clip(g, 200) for g in goals[-3:]) if goals else "continue the open goal"))
    if questions:
        lines.append("Open questions:")
        lines.extend(f"- {_clip(q, 200)}" for q in questions[-5:])
    if kids:
        lines.append("Children:")
        lines.extend(f"- {_clip(k, 200)}" for k in kids[:20])
    detail = "\n".join(lines)[:MAX_LEDGER_DETAIL_CHARS]
    return LedgerNodeCreate(
        kind="note",
        title=f"{CHECKPOINT_TITLE_PREFIX} ({status})",
        detail=detail,
        source_kind="turn",
        source_ref=f"{CHECKPOINT_SOURCE_PREFIX}{park_id}",
    )


def latest_checkpoint(state_db: _StateDBLike, session_id: str) -> dict[str, Any] | None:
    """The newest park checkpoint of a session: ``{"node_id", "title", "detail", "resume_after"}``
    (``resume_after`` = the ISO string or ``None``), or ``None`` when the session was never parked."""
    try:
        view = state_db.get_ledger_view(session_id, limit=5000)
    except Exception:  # noqa: BLE001
        return None
    found = [n for n in view.nodes if (n.source_ref or "").startswith(CHECKPOINT_SOURCE_PREFIX) and n.kind == "note"]
    if not found:
        return None
    node = max(found, key=lambda n: n.seq)
    resume_after = None
    for line in node.detail.splitlines():
        if line.startswith(_RESUME_AFTER_LABEL):
            value = line[len(_RESUME_AFTER_LABEL) :].strip()
            resume_after = value if value[:1].isdigit() else None
            break
    return {"node_id": node.node_id, "title": node.title, "detail": node.detail, "resume_after": resume_after}


def budget_pause_update(turns_used: int) -> str:
    """The one-line update a budget pause posts when the last turn left no reply of its own.

    The one authored home of this wording (user-facing, and the parent's view of a paused child)."""
    return (
        f"Paused after reaching the iteration budget ({int(turns_used)} steps). Progress is saved and "
        "nothing resumes on its own; resume to continue."
    )


def _write_checkpoint(
    state_db: _StateDBLike,
    session_id: str,
    *,
    status: str,
    park_id: str,
    resume_after: float | None,
    in_progress: str | None,
) -> str | None:
    """Append the model-free checkpoint; returns its node id, ``None`` when the write failed."""
    try:
        req = build_checkpoint(
            state_db, session_id, status=status, park_id=park_id, resume_after=resume_after, in_progress=in_progress
        )
        return getattr(state_db.add_ledger_node(session_id, req), "node_id", None)
    except Exception:  # noqa: BLE001 - the status still marks the park; the checkpoint is best effort
        logger.warning("park: checkpoint write failed for %s", session_id, exc_info=True)
        return None


# -- park -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionParkResult:
    session_id: str
    #: ``parked`` | ``already_parked`` | ``skipped`` (not parkable: terminal/ended/interrupted) | ``idle`` |
    #: ``missing`` | ``ended_during_park`` (reached a terminal outcome meanwhile) | ``failed``
    outcome: str
    status: str | None = None
    interrupted: bool = False
    #: False when the session was still busy after the unwind wait (its interrupt stays latched).
    unwound: bool = True
    checkpoint_node_id: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class ParkReport:
    park_id: str
    reason: str
    status: str
    resume_after: float | None
    results: tuple[SessionParkResult, ...] = field(default_factory=tuple)

    @property
    def parked(self) -> tuple[str, ...]:
        return tuple(r.session_id for r in self.results if r.outcome == "parked")


def _wait_idle(
    ports: ParkPorts,
    session_id: str,
    deadline: float,
    *,
    poll_s: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> bool:
    while True:
        try:
            busy = bool(ports.is_busy(session_id))
        except Exception:  # noqa: BLE001
            busy = False
        if not busy:
            return True
        remaining = deadline - clock()
        if remaining <= 0:
            return False
        sleep(min(poll_s, remaining))


def _drain_workspace(session_id: str, timeout_s: float) -> None:
    """Wait (bounded) for the session's pending workspace flushes. Never raises."""
    try:
        from scigent.workspace import integration

        integration.flush_session(session_id, timeout_s=timeout_s)
    except Exception:  # noqa: BLE001 - a failed drain must not block the park
        logger.warning("park: workspace drain failed for %s", session_id, exc_info=True)


def park_session(
    state_db: _StateDBLike,
    session_id: str,
    *,
    reason: ParkReason,
    ports: ParkPorts,
    resume_after: float | None = None,
    park_id: str | None = None,
    grace_deadline: float | None = None,
    unwind_s: float = DEFAULT_UNWIND_S,
    in_progress: str | None = None,
    skip_idle: bool = False,
    poll_s: float = 0.25,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    workspace_flush_s: float = DEFAULT_WORKSPACE_FLUSH_S,
) -> SessionParkResult:
    """Park ONE session (no tree walk; :func:`park_tree` orders the calls). Never raises.

    ``skip_idle``: an ``active`` session with nothing running (an idle chat) is left alone and
    reported ``idle``; ``awaiting_background`` (a pending wake) is always parked."""
    status = status_for(reason)
    park_id = park_id or uuid.uuid4().hex[:16]
    try:
        row = state_db.get_session(session_id)
    except Exception as exc:  # noqa: BLE001
        return SessionParkResult(session_id, "failed", error=f"{type(exc).__name__}: {exc}")
    if row is None:
        return SessionParkResult(session_id, "missing")
    current = row.get("status") or "active"
    if current in PARK_STATUSES:
        return SessionParkResult(session_id, "already_parked", status=current)
    if current not in PARKABLE_STATUSES:
        return SessionParkResult(session_id, "skipped", status=current)
    if skip_idle and current == "active":
        try:
            idle = not ports.is_busy(session_id)
        except Exception:  # noqa: BLE001
            idle = False
        if idle:
            return SessionParkResult(session_id, "idle", status=current)

    with _parking_lock:
        _parking[session_id] = status
    try:
        # 1. Let the running turn finish inside the shared grace window.
        if grace_deadline is not None:
            _wait_idle(ports, session_id, grace_deadline, poll_s=poll_s, clock=clock, sleep=sleep)
        # 1b. The workspace drains first: pending buffered writes reach disk before anything is stopped.
        _drain_workspace(session_id, workspace_flush_s)
        # 2. Model-free checkpoint.
        node_id = _write_checkpoint(
            state_db, session_id, status=status, park_id=park_id, resume_after=resume_after, in_progress=in_progress
        )
        # 3. Paused status BEFORE the interrupt (see module doc).
        if not state_db.set_session_status(session_id, status):
            after = (state_db.get_session(session_id) or {}).get("status")
            return SessionParkResult(session_id, "ended_during_park", status=after, checkpoint_node_id=node_id)
        # 4. Stop what is still running, bounded wait, re-assert over an unwind stamp.
        interrupted = False
        unwound = True
        try:
            busy = bool(ports.is_busy(session_id))
        except Exception:  # noqa: BLE001
            busy = False
        if busy:
            try:
                interrupted = bool(ports.interrupt(session_id, status))
            except Exception:  # noqa: BLE001
                logger.warning("park: interrupt failed for %s", session_id, exc_info=True)
            unwound = _wait_idle(ports, session_id, clock() + unwind_s, poll_s=poll_s, clock=clock, sleep=sleep)
            _drain_workspace(session_id, workspace_flush_s)
        after = (state_db.get_session(session_id) or {}).get("status") or "active"
        if after in _REASSERT_FROM:
            state_db.set_session_status(session_id, status)
            after = (state_db.get_session(session_id) or {}).get("status") or after
        if after != status:
            return SessionParkResult(
                session_id,
                "ended_during_park",
                status=after,
                interrupted=interrupted,
                unwound=unwound,
                checkpoint_node_id=node_id,
            )
        return SessionParkResult(
            session_id, "parked", status=status, interrupted=interrupted, unwound=unwound, checkpoint_node_id=node_id
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("park: session %s failed", session_id, exc_info=True)
        return SessionParkResult(session_id, "failed", error=f"{type(exc).__name__}: {exc}")
    finally:
        with _parking_lock:
            _parking.pop(session_id, None)


def pause_for_budget(
    state_db: _StateDBLike,
    session_id: str,
    *,
    in_progress: str | None = None,
    workspace_flush_s: float = DEFAULT_WORKSPACE_FLUSH_S,
) -> SessionParkResult:
    """Park a session whose turn ran out of its iteration budget (``paused_budget``). Never raises.

    Called by the session's OWN kernel once the exhausted turn has persisted, so nothing is running:
    no grace wait and no interrupt (no :class:`ParkPorts`). Same park otherwise: workspace drain, the
    model-free checkpoint, then the paused status. No model call. Resumed like every park: the user's
    next message (:func:`unpark` in the runner) or, for a delegated child, its parent's
    ``resume_delegation``."""
    status = PAUSED_BUDGET
    park_id = uuid.uuid4().hex[:16]
    try:
        row = state_db.get_session(session_id)
    except Exception as exc:  # noqa: BLE001
        return SessionParkResult(session_id, "failed", error=f"{type(exc).__name__}: {exc}")
    if row is None:
        return SessionParkResult(session_id, "missing")
    current = row.get("status") or "active"
    if current in PARK_STATUSES:
        return SessionParkResult(session_id, "already_parked", status=current)
    if current not in BUDGET_PAUSABLE_STATUSES:
        return SessionParkResult(session_id, "skipped", status=current)
    with _parking_lock:
        _parking[session_id] = status
    try:
        _drain_workspace(session_id, workspace_flush_s)
        node_id = _write_checkpoint(
            state_db, session_id, status=status, park_id=park_id, resume_after=None, in_progress=in_progress
        )
        if not state_db.set_session_status(session_id, status):
            after = (state_db.get_session(session_id) or {}).get("status")
            return SessionParkResult(session_id, "ended_during_park", status=after, checkpoint_node_id=node_id)
        logger.info("park %s (%s): session %s paused at its iteration budget", park_id, status, session_id)
        return SessionParkResult(session_id, "parked", status=status, checkpoint_node_id=node_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("park: budget pause of %s failed", session_id, exc_info=True)
        return SessionParkResult(session_id, "failed", error=f"{type(exc).__name__}: {exc}")
    finally:
        with _parking_lock:
            _parking.pop(session_id, None)


def park_tree(
    state_db: _StateDBLike,
    roots: Iterable[str],
    *,
    reason: ParkReason,
    ports: ParkPorts,
    resume_after: float | None = None,
    grace_s: float = DEFAULT_GRACE_S,
    unwind_s: float = DEFAULT_UNWIND_S,
    in_progress: Mapping[str, str] | None = None,
    skip_idle: bool = False,
    poll_s: float = 0.25,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> ParkReport:
    """Park every session under ``roots`` bottom-up (children first, any depth). Never raises.

    ``grace_s`` is ONE shared window for the whole tree (not per node), so a deep tree costs about
    ``grace_s`` plus the unwinds, not ``grace_s`` per session. Admission must already be stopped by
    the caller (the governor), so no new child appears mid-walk."""
    try:
        order = park_order(state_db, roots)
    except Exception:  # noqa: BLE001
        logger.exception("park: tree walk failed")
        order = list(dict.fromkeys(roots))
    return park_ordered(
        state_db,
        order,
        reason=reason,
        ports=ports,
        resume_after=resume_after,
        grace_s=grace_s,
        unwind_s=unwind_s,
        in_progress=in_progress,
        skip_idle=skip_idle,
        poll_s=poll_s,
        clock=clock,
        sleep=sleep,
    )


def park_ordered(
    state_db: _StateDBLike,
    session_ids: Sequence[str],
    *,
    reason: ParkReason,
    ports: ParkPorts,
    resume_after: float | None = None,
    grace_s: float = DEFAULT_GRACE_S,
    unwind_s: float = DEFAULT_UNWIND_S,
    in_progress: Mapping[str, str] | None = None,
    skip_idle: bool = False,
    poll_s: float = 0.25,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> ParkReport:
    """Park ``session_ids`` in the GIVEN order (the caller already ordered them children-first, e.g.
    the RAM governor's ``ParkRequest.node_ids``). One shared grace window. Never raises."""
    status = status_for(reason)
    park_id = uuid.uuid4().hex[:16]
    order = list(dict.fromkeys(sid for sid in session_ids if isinstance(sid, str) and sid))
    deadline = clock() + max(0.0, float(grace_s))
    results = [
        park_session(
            state_db,
            sid,
            reason=reason,
            ports=ports,
            resume_after=resume_after,
            park_id=park_id,
            grace_deadline=deadline,
            unwind_s=unwind_s,
            in_progress=(in_progress or {}).get(sid),
            skip_idle=skip_idle,
            poll_s=poll_s,
            clock=clock,
            sleep=sleep,
        )
        for sid in order
    ]
    report = ParkReport(park_id, reason, status, resume_after, tuple(results))
    logger.info("park %s (%s): parked %d of %d session(s)", park_id, status, len(report.parked), len(results))
    return report


def reason_for_status(status: str) -> ParkReason:
    """``paused_quota`` -> ``"quota"``, ``paused_memory`` -> ``"memory"``, ``paused_budget`` -> ``"budget"``."""
    for reason, value in _STATUS_FOR_REASON.items():
        if value == status:
            return reason  # type: ignore[return-value]
    raise ValueError(f"not a park status: {status!r}")


def park_request_listener(
    state_db: _StateDBLike, ports: ParkPorts, *, run: Callable[[Callable[[], Any]], Any] | None = None
) -> Callable[[Any], None]:
    """A ``fn(request)`` for a capacity manager's park listener (layer A): parks
    ``request.node_ids`` in order with ``request.reason`` (default ``paused_memory``). ``run`` decides
    where the park runs (default: a daemon thread, so the caller's pressure loop never blocks)."""

    def listener(request: Any) -> None:
        ids = tuple(getattr(request, "node_ids", ()) or ())
        reason = reason_for_status(str(getattr(request, "reason", PAUSED_MEMORY) or PAUSED_MEMORY))

        def job() -> Any:
            return park_ordered(state_db, ids, reason=reason, ports=ports)

        if run is not None:
            run(job)
        else:
            threading.Thread(target=job, name="park-memory", daemon=True).start()

    return listener


def unpark(state_db: _StateDBLike, session_id: str) -> bool:
    """Resume-side flip ``paused_* -> active`` for a USER-initiated resume. Returns whether it flipped.

    Never called automatically (plan: nothing auto-resumes). Leaves the checkpoint in the ledger."""
    row = state_db.get_session(session_id)
    if row is None or not is_parked_status(row.get("status")):
        return False
    return bool(state_db.set_session_status(session_id, "active"))


# -- default binding ------------------------------------------------------------------------------


class GatewayParkPorts:
    """:class:`ParkPorts` over the live process: the gateway (host turns, delegated children through
    its stop registry fallback) and the fan-out supervisor (children running inside a process B).

    Substrate-neutral by construction: it only asks "is this session busy" and "stop it"."""

    def __init__(self, gateway: Any) -> None:
        self._gateway = gateway

    @staticmethod
    def _fanout() -> Any | None:
        try:
            from scigent.delegation.fanout import current_fanout_supervisor

            return current_fanout_supervisor()
        except Exception:  # noqa: BLE001
            return None

    def is_busy(self, session_id: str) -> bool:
        try:
            if self._gateway is not None and self._gateway.is_running(session_id):
                return True
        except Exception:  # noqa: BLE001
            pass
        try:
            from scigent.delegation import stop_registry

            if stop_registry.is_live(session_id):
                return True
        except Exception:  # noqa: BLE001
            pass
        sup = self._fanout()
        try:
            return bool(sup is not None and sup.owns_child(session_id))
        except Exception:  # noqa: BLE001
            return False

    def interrupt(self, session_id: str, status: str) -> bool:
        sup = self._fanout()
        try:
            if sup is not None and sup.owns_child(session_id):
                return bool(sup.stop_child(session_id, status))
        except Exception:  # noqa: BLE001
            logger.warning("park: fan-out stop failed for %s", session_id, exc_info=True)
        if self._gateway is None:
            return False
        return bool(self._gateway.interrupt(session_id))


def parked_sessions(state_db: Any, session_ids: Sequence[str]) -> dict[str, str]:
    """``{session_id: paused_status}`` for the given ids that are parked (a cheap read for UIs)."""
    out: dict[str, str] = {}
    for sid in session_ids:
        row = state_db.get_session(sid)
        if row is not None and is_parked_status(row.get("status")):
            out[sid] = str(row["status"])
    return out

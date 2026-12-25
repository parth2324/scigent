"""Gateway — the caller-facing invocation surface.

Platforms reach SCIGENT's gateway through :class:`~scigent.gateway.runner.ScigentGateway`. ps7-d retired
the daemon socket transport (``RemoteGateway``) — the sole ``Gateway`` implementer is now
``ScigentGateway``, but the Protocol is preserved as documentation of the caller-facing surface
and as a swap point for any future transport (b5 HTTP, etc.). Adapters take a ``Gateway`` in
their function signatures, not the concrete class.

Gateway-internal methods driven by delivery workers — ``inject_child_turn``, ``inject_host_tool_turn``,
``close_all`` — deliberately stay off this Protocol; they have exactly one implementer
(``ScigentGateway``), so there's nothing to drift against.

Conformance is *structural* — the implementation doesn't inherit :class:`Gateway`; it satisfies
the Protocol by shape. ``@runtime_checkable`` lets tests assert conformance via ``isinstance``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from scigent.gateway.ingress import MessageAdmission, SessionLifecycleToken

if TYPE_CHECKING:
    import threading

    from scigent.gateway.runner import GatewayContext
    from scigent.kernel.agent import SteerOutcome
    from scigent.kernel.callbacks import Callbacks

# The closed set of busy modes a mid-turn message can be delivered under (SOFT-1775).
BusyMode = Literal["interrupt", "steer", "queue"]


@dataclass
class TranscriptPage:
    """One cursor-window of a session transcript — what :meth:`Gateway.transcript` returns.

    Transport-neutral by design (a plain dataclass, no web/omnigent types): the gateway must not
    import a platform adapter (``scigent/session_host/*``). ``rows`` are neutral message dicts with a pinned key set —
    ``id`` (== ``session_messages.message_id``, the cursor a caller passes back as ``after``),
    ``role``, ``turn_id`` and decoded ``content`` — so a web adapter maps them to its own envelope
    (first_id/last_id/has_more) without the gateway knowing that namespace. ``has_more`` comes from an
    N+1 fetch (see :meth:`Gateway.transcript`)."""

    rows: list[dict[str, Any]]
    has_more: bool


@dataclass
class GatewaySnapshot:
    """The full session read model in one call — what :meth:`Gateway.snapshot` returns.

    Transport-neutral (see :class:`TranscriptPage`): a web adapter maps this to its own snapshot
    model. ``messages`` is the whole transcript (composed via :meth:`Gateway.transcript` with no
    limit, so there is one message-loading path). ``pending_elicitations`` is an honest ``[]`` until
    an elicitation/approval surface exists; ``permission_level`` is ``None`` until a per-session
    permission is sourced (the install-level access role is not omnigent's per-session int)."""

    id: str
    messages: list[dict[str, Any]]
    pending_elicitations: list[dict[str, Any]] = field(default_factory=list)
    permission_level: int | None = None


@runtime_checkable
class RunResult(Protocol):
    """What :meth:`Gateway.run_turn` returns — anything the CLI can render.

    The concrete implementation is ``ResultDict`` (a pydantic model with an explicit ``to_dict``).
    Adapters only ever call ``.to_dict()`` on the result, so that is the whole contract.
    """

    def to_dict(self) -> dict[str, Any]: ...


@runtime_checkable
class Gateway(Protocol):
    """The caller-facing invocation surface a platform adapter calls.

    Implemented by :class:`~scigent.gateway.runner.ScigentGateway` (ps7-d retired the socket-client
    ``RemoteGateway``). Preserved as a Protocol so adapters take a shape, not a concrete class.
    """

    def new_session(self, *, ctx: GatewayContext | None = None, leaving: str | None = None) -> str:
        """Mint a fresh session. ``leaving`` (the caller's currently-active session id) fires that
        session's leave-flush (async findings/facts + RAW tip) before the swap — a no-op when
        None, unknown, or already evicted."""
        ...

    def run_turn(self, ctx: GatewayContext, *, callbacks: Callbacks | None = None) -> RunResult: ...

    def interrupt(self, session_id: str) -> bool: ...

    def submit(self, session_id: str, text: str, *, mode: BusyMode = "queue") -> SteerOutcome | None:
        """Busy-mode delivery of a mid-turn message to a running turn (SOFT-1775). ``mode`` picks
        the kernel primitive — ``interrupt`` / ``steer`` (plan §5: into the running worker call,
        else the queue; returns the kernel's ``SteerOutcome``, ``"degraded"`` when it waits for the
        next turn) / ``queue`` (FIFO, the default). The caller gates on :meth:`is_running` to choose
        ``submit`` (turn in flight) vs a fresh :meth:`run_turn`; unknown session is a tolerant no-op
        (``None``)."""
        ...

    def admit_message(self, session_id: str, typed_text: str, *, consumer_exists: bool) -> MessageAdmission:
        """Atomically admit, queue, or dedupe exact unanswered human text."""
        ...

    def capture_lifecycle_token(self, session_id: str) -> SessionLifecycleToken:
        """Wait out force-close barriers, then capture the current process-local epoch."""
        ...

    def is_lifecycle_token_current(self, token: SessionLifecycleToken) -> bool:
        """Whether ``token`` still authorizes work in its session lifecycle."""
        ...

    def release_admission(self, session_id: str, typed_text: str) -> bool:
        """Drop a ``fresh`` admission whose caller was cancelled before handing it to a turn."""
        ...

    def has_active_ingress(self, session_id: str) -> bool:
        """Whether runnable fresh/queued/folded human ingress remains for the session."""
        ...

    def settle_ingress(
        self,
        session_id: str,
        *,
        success: bool,
        publish_terminal: Callable[[], None],
    ) -> bool:
        """Settle the turn and publish terminal status only while ingress is quiescent."""
        ...

    def stop_session(
        self,
        session_id: str,
        *,
        wait_timeout: float = 30.0,
        force: bool = False,
        lifecycle_token: SessionLifecycleToken | None = None,
    ) -> bool:
        """Interrupt the live turn, wait for it to unwind, then close the session (SOFT-2848).

        Leaves the conversation readable — only the running session is terminated. Returns False
        if a turn was still running when ``wait_timeout`` elapsed (the interrupt stays latched);
        the caller must not claim the session stopped in that case."""
        ...

    def lock_for(self, session_id: str) -> threading.RLock:
        """The per-session reentrant lock (ps7-d: was ``SessionRegistry.lock_for`` when the
        daemon existed). ``run_turn`` acquires it around the whole drain + fold + LLM call, so
        web + CLI turn handlers use the same source of truth for serialization."""
        ...

    def is_running(self, session_id: str) -> bool:
        """Non-blocking probe: is a turn currently holding this session's lock? Used by
        :meth:`submit`'s busy-mode dispatch."""
        ...

    def lock_project_lifecycle(self, project_id_int: int) -> AbstractContextManager[None]:
        """Serialize one project's DELETE with session MOVEs into that project.

        This process-local lock is blocking and reentrant. Callers acquire it before any session
        lock and hold it across the complete durable + live transition; the lock order is project
        lifecycle -> session lock(s) -> the gateway's agent-registry lock. Registry bookkeeping is
        bounded and never keeps its mutex while waiting for a lifecycle lock or doing DB/filesystem
        work.
        """
        ...

    def lock_sessions(self, session_ids: Iterable[str]) -> AbstractContextManager[None]:
        """Hold every named session's turn lock for the block, or none of them (SOFT-2993).

        Each lock is acquired NON-BLOCKING; ``SessionBusyError`` names the first busy session and
        releases whatever was already taken. Lets an adapter make "this whole set of sessions is
        quiescent" a precondition of a write, rather than discovering a busy member halfway through.
        The project-move route locks a session's whole delegate tree this way BEFORE writing the
        rows, so a busy member is a 409 with nothing written."""
        ...

    def repoint_project(self, session_ids: Sequence[str], *, project_id: str, project_id_int: int) -> int:
        """Point moved sessions' resident agents at the new project partition (SOFT-2993).

        ``session_ids`` is the membership the DB write already committed
        (``move_session_to_project``'s ``moved``: the session plus its DELEGATE descendants, since a
        delegate tree is one partition and a parked child would otherwise wake into the old one; a
        ``/fork`` or ``/detach`` child is excluded — it records a parent edge but is an independent
        session). Returns how many of those ids were resident; the rest need no fix, a cold
        rehydrate reads the row. All-or-nothing across agents: every target's new state is built
        before any of it is assigned.

        Exists because the LIVE agents resolved their partition at construction and a platform
        adapter must not reach into the LRU to fix that. The caller holds every named session's
        :meth:`lock_sessions` lock across both writes.

        ``project_id`` is the project's IDENTITY (``projects.name``), never its ``display_name`` —
        it is interpolated into ``config.project_dir`` and keys the ``resolve_ids`` memo. The
        project DELETE is the second caller (SOFT-3147), repointing every session in the doomed
        project onto ``default``; the project RENAME is deliberately NOT one, because an immutable
        identity means a rename changes nothing an agent holds."""
        ...

    def repoint_partition(self, stale_project_id_int: int, *, project_id: str, project_id_int: int) -> int:
        """Repoint every resident agent still holding ``stale_project_id_int`` (SOFT-3155).

        The membership-free companion to :meth:`repoint_project`, retained as the delete route's
        defense-in-depth backstop. Current DELETE and MOVE-into routes share the target lifecycle
        lock, so the primary membership snapshot is stable against that race; this scan protects a
        future filing path that fails to cooperate with the lifecycle contract.

        Returns how many agents were repointed — normally ZERO. A non-zero return means the race
        actually occurred. Same all-or-nothing build-then-assign shape as :meth:`repoint_project`.
        ``project_id`` is the IDENTITY, with the same warning as above."""
        ...

    def has_pending(self, session_id: str) -> bool:
        """Does the session's resident agent have an un-drained busy-mode QUEUE message (SOFT-2268)?

        The read counterpart to :meth:`submit`. It gates whether a DRAIN is spawned, not how a POST
        is routed: the web adapter routes on ``is_running`` OR a registered drain task — "a consumer
        exists" — because a queue with no consumer must fall through to a fresh turn rather than
        queue behind nothing. Read at two instants: a turn's end, and an autonomous wake's end
        (SOFT-2544), the latter re-derived ON the event loop rather than carried in the event."""
        ...

    def pop_pending_seed(self, session_id: str) -> str | None:
        """Pop the first NON-BLANK queued busy-mode message to seed a turn-end drain turn (SOFT-2268),
        consuming (and discarding) leading blanks. ``None`` when the queue drains empty — the drain
        loop's terminator. Serialized with the kernel's own drain via :meth:`lock_for`."""
        ...

    def close_session(self, session_id: str) -> None: ...

    # The three transcript-carrying operations. Each moves ``source_session_id``'s conversation
    # into another session, so each refuses a source that is a delegated worker
    # (``DelegateLineageError``, SOFT-2364) and raises ``SessionNotFoundError`` for an unknown
    # source. Refusal happens before any side effect: no session row, no agent, no LRU change.
    # Adding a fourth operation of this kind means calling ``_admit_branch_source`` first.

    def load_context(self, session_id: str, source_session_id: str) -> str:
        """Inject ``source_session_id``'s context into ``session_id``. Admits the SOURCE, not the
        target — the conversation flows out of the source. Since SOFT-2617 an unknown source raises
        rather than returning ``""``."""
        ...

    def detach_context(self, session_id: str) -> str | None: ...

    def fork_session(self, session_id: str) -> str: ...

    def branch_at_ledger_node(self, session_id: str, node_id: str) -> str:
        """User-initiated "Fork from here" on a session-ledger node: a ``branch`` fork cut at the
        node's source anchor (the end of its anchor turn, else its anchor message). Returns the new
        session id. Not one of the three transcript-carrying operations above: a ``branch`` fork
        does not call ``_admit_branch_source``; it still refuses a delegated-worker source. Bypasses the
        ``SCIGENT_FORK_PRIMITIVE`` switch because the user asked for it. Raises
        ``SessionNotFoundError`` (unknown session) or ``ValueError`` (unknown/unanchored node)."""
        ...

    def switch_session(self, session_id: str, *, leaving: str | None = None) -> None:
        """Make ``session_id`` active (hot hit or cold rehydrate). ``leaving`` (the caller's
        currently-active session id) fires that session's leave-flush before the swap — a no-op
        when None, unknown, evicted, or equal to ``session_id``."""
        ...

    def leave_session(self, session_id: str | None) -> None:
        """Fire ``session_id``'s leave-flush WITHOUT switching to anything (SOFT-2825).

        The same flush :meth:`switch_session`'s ``leaving`` fires, exposed for callers that
        leave a session without arriving at another one — the web platform evicting a session
        from its per-tab live-stream LRU. Idempotent and best-effort: a no-op when the id is
        None, unknown, already closed, or not LRU-resident, and (per SOFT-1833) when a turn is
        still in flight on it — never raises."""
        ...

    def search_sessions(
        self, query: str, *, session_id: str | None = None, limit: int = 10
    ) -> list[dict[str, Any]]: ...

    def list_mru_sessions(self, *, session_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]: ...

    def recent_sessions(
        self,
        *,
        session_id: str | None = None,
        caller_user_id: str | None = None,
        limit: int = 20,
        include_archived: bool = True,
    ) -> list[dict[str, Any]]:
        """Return recent sessions for the caller.

        Args:
            session_id: Optional session id — when set, scope defaults to the
                owner of that row (today's behavior).
            caller_user_id: Identity string (email under Phase B, ``"local"``
                for CLI/unauthed). When set, resolves to the caller's users.id
                via ``_get_or_create_user`` and scopes the query to it.
                Overrides ``session_id``-derived scope when both are given.
            limit: Max rows to return.
            include_archived: Include archived rows. Defaults true for non-web compatibility;
                web list callers pass their query contract explicitly.

        Returns:
            List of session-summary dicts, ordered by recency.
        """
        ...

    def seed_session_title(self, session_id: str, title: str) -> bool:
        """Name a session after its FIRST user message — seed-only (SOFT-2824).

        The write is guarded by ``title IS NULL``, so this is idempotent and safe to call on every
        message post: only the first call for a session lands and a later message never renames it.
        Seed-only is not immortal — an out-of-band rename/semantic upgrade would be a separate
        compare-and-swap writer (see ``StateDB.seed_session_title``); neither exists yet.
        Lets a platform adapter seed the title it derived from the posted text without reaching into
        the private ``gateway._state_db`` (SOFT-2450).

        Args:
            session_id: The session to name.
            title: The one-line display title (already synthesized/truncated by the caller).

        Returns:
            True when this call seeded the title; False when the row already had one or the id is
            unknown.
        """
        ...

    def live_activity(self) -> list[dict[str, Any]]:
        """Fleet view (obs4 / SOFT-1709): one read-only row per live session — what each concurrent
        agent is doing *right now*, not just the current turn. Each row is a transport-neutral
        dict ``{session_id, persona, current_span, status}``: ``persona`` is the session's
        ``active_agent_id``; ``current_span`` is the tool the session is executing this instant
        (``None`` when the turn is thinking / between tools); ``status`` is ``"running"``/``"idle"``
        sourced from :meth:`is_running`. Strictly read-only — no session-state mutation."""
        ...

    def background_activity(self, session_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        """Per-session background activity (SOFT-1832 / design §4.3): this session's delegate children
        + local script runs as transport-neutral, ``kind``-tagged (``"delegate"`` /
        ``"local_script"``) dicts, newest-first, capped at ``limit``. Distinct from the fleet
        :meth:`live_activity` — this is per-session and covers durable background work, not the live
        span. Strictly read-only. The web adapter maps these neutral rows to the omnigent
        ChildSessionSummary shape the SubagentsPanel renders; the in-process gateway reads the state DB,
        and the daemon client raises (no over-socket consumer — the web adapter holds the in-process
        gateway, like :meth:`snapshot`/:meth:`transcript`).

        Each row promises these neutral keys (the mapper depends on *these*, not on ``SELECT *``
        incidentals): a ``delegate`` row → ``kind, id, active_agent_id, exit_reason, spawn_kind,
        started_at``; ``local_script`` rows carry the fields :meth:`StateDB.background_activity`
        documents. Rows are sorted newest-first."""
        ...

    def session_activity(self, session_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        """The web Agents-panel read (SOFT-1832 v2): this session's *tree*, LIVE-enriched. Composes
        the durable per-session :meth:`background_activity` (delegate children + background runs) with
        the live fleet :meth:`live_activity`, and PREPENDS a ``kind='self'`` row for the host session
        so the panel's MAIN row is live (current persona + ``current_span`` + status), not a static
        snapshot. The self row is always present — a session with no children/jobs yields exactly one
        clean row. Strictly read-only.

        Row keys, beyond the neutral :meth:`background_activity` fields: the ``self`` row →
        ``kind='self', id, active_agent_id, current_span, status``; a live-enriched ``delegate`` row
        adds ``current_span`` (the tool it is running this instant, or ``None``), ``live_status``
        (``'running'``/``'idle'``/``None`` when off the fleet view) and ``last_message_preview`` (its
        latest message, ``None`` when it has none yet); ``local_script`` rows are unchanged (not
        sessions — no live span, no transcript). Distinct from the durable :meth:`background_activity`
        (no self row, no live coupling — that read still feeds the ``list_background_activity`` agent
        tool) and the global :meth:`live_activity` (whole fleet, not this session's tree). The web
        adapter maps these rows to the ChildSessionSummary SubagentsPanel shape; the daemon client
        raises (no over-socket consumer — held by the in-process gateway, like :meth:`snapshot`)."""
        ...

    def session_exists(self, session_id: str) -> bool:
        """Cheap existence check for a session id (an EXISTS, not a transcript load). Unknown → False.
        Lets a web adapter answer ``require_session`` without reaching into ``gateway._state_db``."""
        ...

    def session_owner(self, session_id: str) -> str | None:
        """Return the ``users.name`` string owning this session.

        Args:
            session_id: The session id.

        Returns:
            The owning user's identity string (email under Phase B, ``"local"``
            for pre-auth rows), or ``None`` when the session doesn't exist.
        """
        ...

    def active_agent_id(self, session_id: str) -> str:
        """Return the persona this session is bound to — its authoritative
        ``sessions.active_agent_id`` (SOFT-2058: durable across switch/fork/rehydrate), preferring
        the resident agent when the session is hot. Lets a web adapter report the real bound
        persona without reaching into the private ``gateway._state_db`` (SOFT-2450). An unknown or
        unset session resolves to ``"scigent_host"`` (the ``create_session`` default), so a plain host
        session still reports ``scigent_host``."""
        ...

    def transcript(
        self,
        session_id: str,
        *,
        limit: int | None = None,
        order: Literal["asc", "desc"] = "asc",
        after: int | None = None,
    ) -> TranscriptPage:
        """One cursor-window of ``session_id``'s transcript. ``after`` is a message-id cursor
        (``id`` from a prior page's rows): ``asc`` returns rows with ``message_id > after``,
        ``desc`` returns ``message_id < after``. ``limit`` bounds the page at the query level and
        drives ``has_more`` via an N+1 fetch; ``limit=None`` reads the whole (unbounded) transcript
        with ``has_more=False``. Unknown id / empty → an empty page. See :class:`TranscriptPage`."""
        ...

    def snapshot(self, session_id: str) -> GatewaySnapshot | None:
        """The full session read model for a reconnect/initial load — the transcript plus the
        neutral session fields — in one call. Unknown id → ``None`` (a web adapter maps to 404).
        Composed via :meth:`transcript` so there is a single message-loading path."""
        ...

    def shutdown(
        self, active_session_id: str | None, *, on_progress: Callable[[str, str, str], None] | None = None
    ) -> None:
        """Client-exit teardown. Closes every resident session (the process owns the whole
        cache) — ps7-d retired the daemon path where only ``active_session_id`` was closed.

        ``on_progress(session_id, label, status)`` (SOFT-2266, optional) reports per-session teardown
        progress — ``status`` in ``{"closing", "done", "error"}`` — so a client can render a live panel
        while sessions close concurrently. Omit it (the default) for silent teardown."""
        ...

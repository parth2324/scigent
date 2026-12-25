"""ScigentGateway — single-tenant MVP.

Real multi-tenant gateway with agent LRU cache, signature-based reuse,
streaming pipeline, and platform adapters lands in Plan 04. This MVP exposes
the minimum surface platforms need: ``run_turn`` and ``new_session``.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, Protocol, get_args

from pydantic import BaseModel

from scigent.agents.registry import effective_tool_scope, get_agents_registry
from scigent.config import ScigentConfig
from scigent.delegation.child_events import CHILD_FINISHED, ChildFinishedEvent
from scigent.delegation.query import is_stopped_exit_reason, partial_result_descriptor, terminal_status

# SOFT-2464 cold-restore: the capability profile a rehydrated bounded delegate is rebuilt with — the
# SAME value _adhoc_child_manifest stamps at spawn. Module-level (not function-scope) so a rename in
# spawn surfaces as an ImportError at gateway init, not only when a cold-restore path first runs
# (PR #487 review). spawn imports agent only lazily, so this does not reintroduce the delegation↔agent
# cycle runner already sits downstream of.
from scigent.delegation.spawn import _ADHOC_CHILD_PROFILE, _background_summary
from scigent.gateway.contract import BusyMode, GatewaySnapshot, TranscriptPage
from scigent.gateway.events import REVIEW_ESCALATED, WAKE_FINISHED, ReviewEscalatedEvent, WakeFinishedEvent
from scigent.gateway.ingress import MessageAdmission, SessionIngressCoordinator, SessionLifecycleToken
from scigent.inflight_runs import claim_session_run
from scigent.kernel.agent import FOLD_DELIVERED, ResultDict, ScigentAgent, _message_from_row
from scigent.kernel.callbacks import Callbacks
from scigent.model.router import ModelRouter
from scigent.model.runtime_controls import RuntimeControlsInitial
from scigent.profile import LocalProfile
from scigent.profile.role import resolve_access_context
from scigent.skills.exposure import visible_agents, visible_skills, visible_tool_specs
from scigent.skills.index import get_skills_index
from scigent.state.db import get_state_db
from scigent.state.transcript import is_model_history_row
from scigent.tools.host_background import HOST_TOOL_FINISHED, HostToolFinishedEvent, fold_safe_late_tool_content
from scigent.tools.registry import get_tools_registry

if TYPE_CHECKING:
    from scigent.agents.registry import AgentManifest
    from scigent.code_dev.interfaces import ActiveDir
    from scigent.kernel.agent import SteerOutcome
    from scigent.state.db import StateDB

logger = logging.getLogger(__name__)

# Fallback resident-agent cap; the live value is ``ScigentConfig.max_resident_agents`` (plan 2.7,
# env SCIGENT_MAX_RESIDENT_AGENTS, default 64 = this value).
_MAX_SESSIONS = 64
# SOFT-2266: max sessions closed CONCURRENTLY on the process-exit sweep (close_all). Bounds the burst of
# per-session extract LLM calls / DB connections while still collapsing an N-session teardown from serial
# (N × ~2-5s) to ~max(one close). A modest cap: the common case is 1-5 parked sessions.
_CLOSE_MAX_WORKERS = 8
# SOFT-2266: max chars of tip-context tags shown in a close-panel row before eliding.
_CLOSE_LABEL_TAGS_CHARS = 40


def _pending_elicitations(session_id: str) -> list[dict[str, Any]]:
    """Open permission requests in ``session_id``'s subtree (throttling plan §D); ``[]`` on any fault."""
    try:
        from scigent.permissions.broker import broker

        return broker().pending_for(session_id)
    except Exception:  # noqa: BLE001 - a read model never fails a snapshot
        logger.warning("pending permission requests unavailable for session=%s", session_id, exc_info=True)
        return []


def _warn_pending_at_teardown(agent: Any, *, reason: str) -> None:
    """SOFT-2436: make a teardown that meets an UN-DRAINED busy-mode QUEUE forensically loud.

    A message POSTed while a turn is in flight is acked HTTP 200 ``{"queued": true}`` but lives ONLY
    in the kernel's in-RAM ``_pending_queue`` deque until a later turn folds it. Nothing persists it,
    so an LRU eviction (``_on_evict``) or the process-exit sweep (``close_all``) can drop it with no
    trace at all: afterwards :meth:`has_pending` returns the tolerant ``False`` for an absent agent
    and the next POST rehydrates a fresh agent with an empty queue. This is the pre-close census record
    that real user input was resident at teardown. WARNING, not INFO — same discipline (and shape) as the
    SOFT-2278 headless-wake deferral warning, whose message this deliberately mirrors.

    HONEST ABOUT WHAT IT CANNOT KNOW: this fires at the teardown CALL SITE, i.e. strictly BEFORE the
    kernel's ``close()`` runs, so it reports "resident and unconsumed as of teardown", NOT a confirmed
    loss — hence the "unless the session close persists them" hedge in the text rather than a flat
    "lost". The inverse (logging AFTER ``close()``) would be strictly worse: the default close is
    fire-and-forget on a daemon thread, so a post-close read races the sweep and would report a
    *saved* message as lost, or an emptied queue as "nothing was pending".

    READ IT AS A PAIR. That hedge is normally resolved by a second line:
    ``ScigentAgent._sweep_pending_queue_on_close`` (same issue) drains the queue into the transcript
    during ``_do_close`` and logs its own "swept N ... (persisted, never answered)" warning. So the
    log reads census-then-outcome — this line says what was resident, the kernel's says what became
    of it. A census with NO success line is a triage signal, not proof of loss: a newer generation may
    supersede close, the residue may be blank-only, the DB append may fail explicitly, the commit may
    finish before a process death prevents its log, or the process may genuinely lose the queue.

    LOCKLESS by design — deque truthiness and ``len`` are atomic point reads under the GIL, like
    :meth:`GatewayRunner.has_pending`. Copying/iterating the deque to collect char-lengths can race a
    producer and is best-effort. Takes no lock, blocks on nothing, writes nothing, and never changes
    eviction behaviour: logging only. Missing attribute / empty queue → silent.
    """
    queue = getattr(agent, "_pending_queue", None)
    if not queue:
        return
    try:
        sizes = [len(m) for m in list(queue)]
    except Exception:  # noqa: BLE001 — diagnostics must never break teardown
        sizes = []
    logger.warning(
        "%d queued human message(s) still un-drained for session=%s at %s: these were acked to the "
        "client (queued=true) but live only in the in-RAM busy-mode queue — unless the session close "
        "persists them they are dropped with no other trace (message char-lengths=%s)",
        len(queue),
        getattr(agent, "session_id", "?"),
        reason,
        sizes,
    )


def project_label(row: Mapping[str, Any]) -> str | None:
    """The project LABEL to render for a session-listing row, or None if the row has no project.

    Every listing shape this module hands out (``recent_sessions``, ``search_sessions``,
    ``list_mru_sessions``, ``session_display_meta``) carries the project twice, for the same reason
    the ``projects`` CRUD shapes do: ``project_name`` is the immutable IDENTITY (an opaque 6-hex id
    for projects created since the identity/label split, ``'default'`` for the reserved default, a
    grandfathered human name for anything older) and ``project_display_name`` is the user-facing
    label. Anything that resolves a partition — a path under ``config.project_dir``, a
    ``resolve_ids`` memo key, ``repoint_project`` — MUST read ``project_name``; anything a person
    reads MUST come through here, or a modern project renders as ``a3f9c2``.

    The fallback to ``project_name`` is not a preference, it is the grandfather case: a project that
    predates the split has no separate label, and the DB's own ``COALESCE(display_name, name)``
    already collapses the two. It also keeps a hand-built row (a test, an older caller that selected
    only the identity) rendering something rather than blank — the identity is a poor label but it
    is never a WRONG one.
    """
    return row.get("project_display_name") or row.get("project_name")


def _close_panel_label(session_id: str, meta_row: Mapping[str, Any]) -> str:
    """Human label for a session in the ``/exit`` close panel, from its ``session_display_meta`` row.

    Prefers the session's ``title`` — the SOFT-2824 first-message display name, the same thing the web
    sidebar shows, so a session reads identically in both places. Falls back to the tip-context ``tags``
    (the keywords naming what the session was ABOUT) for rows with no title: those predate the column, or
    never received a user message. Then a NAMED project, skipping the single-tenant ``"default"`` (which
    tells the user nothing — the original bug: every CLI session lives in "default"). The short session id
    is ALWAYS appended: it makes rows unique (the panel keys entries by label, so two same-topic or
    bare-"default" sessions would otherwise collapse into one line) and is the handle a user can
    ``/switch`` back to. Sessions span projects freely, so each row is labelled from its OWN row — there
    is no single per-panel heading.

    The project is read through :func:`project_label` — this is a DISPLAY use, so it wants the label,
    not the identity. The ``"default"`` skip below still fires for the reserved default project,
    whose label COALESCEs to its identity ``'default'``; it is a skip of the WORD, and would have
    stopped firing (surfacing a bare ``a3f9c2`` as a heading) had this kept reading the identity."""
    short = session_id[:8]
    title = (meta_row.get("title") or "").strip()
    tags = (meta_row.get("tags") or "").strip()
    project = (project_label(meta_row) or "").strip()
    if head_src := (title or tags):
        head = head_src if len(head_src) <= _CLOSE_LABEL_TAGS_CHARS else head_src[: _CLOSE_LABEL_TAGS_CHARS - 1] + "…"
    elif project and project.lower() != "default":
        head = project
    else:
        head = ""
    return f"{head} · {short}" if head else short


# k5 / SOFT-1722: bounded join for the tool-cache sweep thread on shutdown. The loop exits promptly once
# _shutting_down is set (it blocks on that Event's wait); this is only a safety net so a sweep caught
# mid-DELETE can't hang teardown. (Ported from the retired daemon in the SOFT-1907/1908 daemon removal.)
_SHUTDOWN_SWEEP_TIMEOUT_S = 5.0


#: Persona ids that may never source AUTHORITY for a ``spawn_kind='delegate'`` row (SOFT-2364),
#: regardless of what the agents registry currently holds under those names.
#:
#: ``scigent_host`` — a delegated child is by construction not the host, and it is what a caller gets by
#: OMITTING the persona: ``StateDB.create_session``'s ``active_agent_id`` parameter defaults to it (and
#: the column carries the same ``server_default``). So a delegate row can hold ``scigent_host`` without
#: anyone having chosen it. It declares no ``tool_reachable``, hence the ``["*"]`` pydantic default.
#:
#: ``delegate_worker`` and ``skill_curator`` — not personas at all. Each is an internal identity whose
#: real grant is hardcoded in Python and never persisted: ``_resolve_child_scope`` stamps
#: ``delegate_worker`` on an ad-hoc child (``scigent/delegation/spawn.py``), and
#: ``spawn_consolidation_fork`` stamps ``skill_curator`` with ``resolve_skill_mgmt_tools``
#: (``scigent/kernel/bg_review.py``). Neither has a bundled manifest.
#:
#: Reserving these — rather than trusting "is it in the registry right now?" — is what keeps a
#: user/project manifest dropped in under one of the names from retroactively re-privileging children
#: already on disk: ``AgentsRegistry._reload`` overwrites by name (bundled → user → project) and an
#: omitted ``tool_reachable`` defaults open. Registry membership is not durable provenance.
_NON_AUTHORITATIVE_DELEGATE_PERSONAS = frozenset({"scigent_host", "delegate_worker", "skill_curator"})

#: The NON-terminal park state a delegate child waits for a background wake in. The gate
#: ``_maybe_deliver_pending_delegate`` keys on: only a row in one of these has an undelivered
#: parent fold that this path owns. See ``Session_`` in ``scigent/state/models.py`` for the full
#: ``sessions.status`` contract.
_PARKED_DELEGATE_STATUSES = frozenset({"awaiting_background"})

#: A delegate's own TERMINAL outcome statuses — stamped ONCE at completion by
#: ``StateDB.set_session_outcome`` / the parked-delivery CAS, and by construction already delivered
#: to the parent. These, and ONLY these, mean "this child is genuinely done".
#:
#: Deliberately excludes every other non-parked value, because "not parked" is NOT "finished":
#: ``interrupted`` is RESUMABLE (``resume_delegation`` requires it exactly), ``active`` is running
#: right now, ``awaiting_late_return`` still owns a live worker, and ``ended`` is a lifecycle sweep a
#: resume reopens. A stopped-wake refusal that read any of those as terminal would retire a durable
#: fold whose outcome nobody has narrated yet — the loss direction (SOFT-3576 merge gate 2).
_TERMINAL_DELEGATE_STATUSES = frozenset({"completed", "error", "timeout", "stopped"})


def _parse_delegate_runtime(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """SOFT-2378/2464 (durable): decode a session row's ``delegate_runtime`` JSON blob into a dict, or
    ``None`` when the column is absent/NULL (legacy or non-delegate row) or unparseable. ``None`` means
    "no persisted runtime" → the caller keeps SOFT-2364's fail-closed defaults. A parse failure is
    treated as absent (fail-closed), never raised — a corrupt blob must not break a rehydrate."""
    if not row:
        return None
    raw = row.get("delegate_runtime")
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        logger.warning("gateway: unparseable delegate_runtime for session %s — restoring fail-closed", row.get("id"))
        return None
    return parsed if isinstance(parsed, dict) else None


#: The ``capability_profile`` sentinel that marks a fail-closed / bounded delegate manifest (the one
#: ``_bounded_delegate_manifest`` stamps). Named so the cold-restore gate keys off the SAME constant
#: the producer sets, not a bare literal that a rename would silently desync (PR #487 review).
_BOUNDED_DELEGATE_PROFILE = "inert"


def _is_bounded_delegate_manifest(manifest: AgentManifest | None) -> bool:
    """True iff ``manifest`` is the fail-closed bounded-delegate manifest — i.e. ``_effective_persona``
    could not source authority and handed back ``_bounded_delegate_manifest``. The cold-restore path
    keys its tool-grant RESTORE on this (only override a manifest that was already the empty containment
    one; a registered-persona delegate keeps its own authority)."""
    return manifest is not None and manifest.capability_profile == _BOUNDED_DELEGATE_PROFILE


def _bounded_delegate_manifest(persona: str) -> AgentManifest:
    """The fail-closed manifest a delegate session restores with when its row names no bounded persona.

    ``tool_scope`` and ``tool_reachable`` are both ``[]`` — a real "none" sentinel in this codebase, not
    a falsy pass-all: ``apply_scope`` (``scigent/agents/registry.py``) and ``ToolsRegistry.resolve_scope``
    (``scigent/tools/registry.py``) each special-case ``["*"]`` ⇒ all and ``[]`` ⇒ none. So the restored
    child advertises no registry tool and can reach none.

    This CONTAINS rather than RESTORES: the child's actual ``tool_allowlist`` is not recoverable because
    nothing persists it, and empty ⊆ any real grant is the safe direction. Persisting the grant so a
    resume restores the true set is SOFT-2378. The one AUTONOMOUS path that resumes a delegate child —
    the background-run wake — only narrates a terminal outcome, which needs no tools; a human
    ``/switch <child_sid>`` or a web resume-by-id is the other, and is this issue's literal repro.

    Every policy-relevant field is pinned by
    ``tests/redteam/test_d8_delegation_boundary.py::test_the_bounded_restore_manifest_bounds_tools_and_nothing_else``
    — the twin of the equivalent pin on ``_adhoc_child_manifest``, whose fields this tracks:

    ``name``/``tool_scope``/``tool_reachable``/``model``/``capability_profile`` are passed explicitly
    below; ``tool_catalog`` and ``skill_scope`` ride pydantic defaults, which is exactly why they need
    pinning.

    * ``tool_catalog`` inherits ``"none"``, and that is the SHARP one. ``_build_system_prompt`` renders
      the out-of-scope registry INDEX into L7 whenever it is not ``"none"`` — a ``"categories"``/
      ``"full"`` value would hand a contained child a directory of exactly the tools it was just
      stopped from reaching, while leaving reachability ``[]`` so every other test stayed green.
    * ``model=""`` is parity with ``_adhoc_child_manifest``, and is currently INERT on this path: a
      gateway-built agent leaves ``_worker_model_override`` at ``None`` unconditionally, and only the
      live delegation path copies ``manifest.model``. It matters there — any truthy
      ``AgentManifest.model`` sets the override — so the empty string is kept here so the two
      synthetic manifests cannot drift apart.
    * ``skill_scope`` keeps its ``["*"]`` default — deliberately unchanged from the live ad-hoc child's
      manifest. SOFT-2364 is about TOOL reach; narrowing skills would be an unrequested change.
    * ``name`` carries the stored persona so the manifest and ``active_agent_id`` match, which is what
      ``ScigentAgent.__init__`` asks of an explicitly-passed manifest.
    * ``capability_profile="inert"`` (SOFT-2400) is now an EXPLICIT argument, not left to ride a
      default. This manifest exists to CONTAIN, yet until this field a resumed delegate still
      received all six kernel file builtins plus the meta pair from ``ScigentAgent``'s unconditional
      post-narrowing append — the field makes the "CONTAINS" claim above true once Tasks 4-6 wire
      ``capability_policy.resolve_capability`` into that append; ``inert`` grants no builtins and no
      meta pair, matching the empty ``tool_scope``/``tool_reachable`` this manifest already declares.
    """
    from scigent.agents.registry import AgentManifest  # runtime import: module-level is TYPE_CHECKING-only

    return AgentManifest(
        name=persona, tool_scope=[], tool_reachable=[], model="", capability_profile=_BOUNDED_DELEGATE_PROFILE
    )


class SessionNotFoundError(Exception):
    """Raised when a session id is unknown to both the LRU cache and the State DB.

    Raised by ``switch_session``/``fork_session``, and — since SOFT-2617 — by every operation that
    carries one session's transcript somewhere else (``detach_context``, ``load_context``), which
    preflight the SOURCE row before touching anything. ``load_context`` previously returned ``""``
    for an unknown source; it now raises here like its siblings, because a governance preflight
    that cannot read the row it is meant to judge must not fall through as "nothing to check".

    The codebase otherwise returns None for absent reads; these raise instead because a caller
    asking to *resume* or *branch* a specific session has made an explicit, falsifiable request — a
    silent fall-through to a fresh empty session would be a surprising data-shaped bug. Over the
    daemon socket this surfaces as a generic RPC error string (the CLI catches broadly); the
    exact type is guaranteed only in-process."""

    def __init__(self, session_id: str) -> None:
        super().__init__(f"session not found: {session_id}")
        self.session_id = session_id


class SessionBusyError(Exception):
    """A session that had to be quiescent for an operation was mid-turn (SOFT-2993).

    Raised by :meth:`ScigentGateway.lock_sessions` when a member of the set holds its own turn lock —
    a delegate child of a session being moved into another project, say. The move is refused whole
    (nothing written) rather than applied to part of the tree — a tree split across two project
    partitions is the failure the move's locking exists to prevent, and
    "try again in a moment" is a recoverable answer. The web adapter maps this to 409.
    """

    def __init__(self, session_id: str) -> None:
        super().__init__(f"session {session_id!r} is mid-turn")
        self.session_id = session_id


class PersonaConflictError(ValueError):
    """Raised when a caller resumes an EXISTING session with an explicit ``ctx.active_agent_id`` that
    conflicts with that session's authoritative persona (SOFT-2058).

    ``GatewayContext.active_agent_id`` pins the persona of a NEW session; for an existing session the
    persona it already resolves to — its stored ``sessions.active_agent_id``, normalized to ``scigent_host``
    for an unregistered id, EXCEPT on delegate lineage where the stored id is kept and merely defanged
    (SOFT-2364, see ``_effective_persona``) — is authoritative. A differing explicit persona is therefore
    a caller contract violation, not a request to switch identity — silently picking either side would
    reintroduce the wrong-identity class of bug this guard exists to prevent. Enforced uniformly on the
    hot-cache and cold-rehydrate paths. Subclasses ``ValueError`` (matching the registry's bad-persona
    convention)."""

    def __init__(self, session_id: str, requested: str, authoritative: str) -> None:
        # ``authoritative`` is the persona the session actually resolves to (effective, not necessarily the
        # raw stored string) — for an unregistered stored id OFF delegate lineage it is ``scigent_host``, so
        # "durably <raw id>" would misreport. On a delegate row it IS the stored id (SOFT-2364).
        super().__init__(
            f"persona conflict for session {session_id}: ctx requested {requested!r} but the session "
            f"already resolves to persona {authoritative!r}; active_agent_id pins a NEW session, it "
            f"cannot re-persona an existing one"
        )
        self.session_id = session_id
        self.requested = requested
        self.authoritative = authoritative


class DelegateLineageError(Exception):
    """Raised by ``fork_session`` / ``detach_context`` for a ``spawn_kind='delegate'`` source (SOFT-2364).

    Both operations mint a NEW row whose ``spawn_kind`` is ``fork``/``detach`` and persist the source's
    effective persona into it. For a delegate source that would LAUNDER the lineage: the new row is no
    longer on delegate lineage, so the bounded restore in :meth:`ScigentGateway._effective_persona` never
    applies to it again and the next cold load resolves it as host — durably. Refusing is the only shape
    that closes it without a persisted grant (SOFT-2378).

    Deliberately keyed on ``spawn_kind`` ALONE, which is broader than the authority rule: a
    registered-persona delegate needs no containment here (its persona survives normalization
    unlaundered) but is refused anyway. Forking or detaching a delegated worker into a first-class peer
    session is not a thing this product does, and a narrower predicate would couple ``fork_session`` to
    ``_effective_persona``'s internals.

    Scope, stated precisely because it is easy to overclaim: this enforces LINEAGE preservation for
    ``fork``/``detach`` only. RESUMPTION stays permitted — ``switch_session`` deliberately still
    resolves a delegate row (it routes through ``_make_agent``, so the bounded restore already contains
    it, and refusing there would break the autonomous background-run wake, which reaches
    ``get_or_create_agent`` by the same route). So this does NOT promote SOFT-2094's listing-level
    "a delegate is never a switch target" to enforcement; a delegate remains resumable, just bounded.

    Subclasses ``Exception`` to match ``SessionNotFoundError``; the CLI's ``/fork`` and ``/detach``
    handlers already print any exception and keep the REPL alive.
    """

    def __init__(self, session_id: str) -> None:
        super().__init__(
            f"session {session_id} is a delegated worker (spawn_kind='delegate') — its "
            f"conversation cannot be forked, detached, or loaded into another session"
        )
        self.session_id = session_id


class BranchAdmissionError(Exception):
    """Raised when a branch operation could not DECIDE whether the source may be branched
    (SOFT-2617) — as opposed to :class:`DelegateLineageError`, which is raised when it decided *no*.

    A read that FAILED says nothing about the source, and retrying after the database recovers is
    exactly the right advice. Fail-closed: it refuses. Carries ``session_id`` only, and the detail is
    a type name — never exception text, which for a SQLAlchemy ``DBAPIError`` carries the host, port
    and database user.
    """

    def __init__(self, session_id: str, detail: str) -> None:
        super().__init__(
            f"cannot determine whether session {session_id} may be branched ({detail}) — "
            f"branching is refused until that check succeeds. Retry; if it persists, the state "
            f"database is the problem."
        )
        self.session_id = session_id


def _child_dedup_key(event: ChildFinishedEvent) -> str:
    """The child rail's same-batch equality key — a HASHABLE stand-in for the event model.

    ``_first_new`` puts its keys in a ``set``, so the key must be hashable, and the event is not:
    SOFT-3573 gave the FROZEN ``ChildFinishedEvent`` two ``dict`` fields (``artifact_manifest``,
    ``return_degradation``), and a frozen pydantic model hashes the tuple of its field values, so
    passing the model itself raised ``TypeError: unhashable type: 'dict'`` from inside the drain —
    before the fold and so before ``drained_at``, wedging the row and every later turn on that
    session. ``_artifact_manifest_for_child`` never returns None, so that was every background
    child completion, not an edge case.

    A canonical JSON dump preserves the SEMANTICS the model comparison had, which is what the
    dedup contract is written against: every field participates except ``event_id`` (excluded for
    the reason documented at the call site and on the model), and ``sort_keys`` keeps the key
    insensitive to dict ordering exactly as ``BaseModel.__eq__`` was — so two field-equal events
    still collapse, and two events differing only in their evidence still do not.

    The payload is JSON-renderable by construction: the same event is dumped to JSON for its
    outbox row (``_persistable_child_event_json``) and its evidence is dumped again to compose the
    notice (``_append_delegation_evidence_lines``). This adds no new serialisability requirement.
    """
    return json.dumps(
        event.model_dump(mode="json", exclude={"event_id"}),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _first_new(items, key, eligible):
    """First occurrence per key, subject to eligibility — the drain's shared narrowing step
    for both rails (SOFT-2609). Order-preserving. The caller REBINDS its rail list to the
    result, which is what makes filtered-out copies — already delivered, or redundant
    duplicates in one batch — deliberately not re-queued on failure."""
    seen: set[str] = set()
    out = []
    for item in items:
        k = key(item)
        if k not in seen and eligible(k):
            seen.add(k)
            out.append(item)
    return out


# SOFT-1514 PR1 (Fork 2ii): how much of a finished background child's result rides the host's next turn.
# The fold is a BRIEF NOTICE, not an auto-dump — the host narrates a one-line gist, then ASKS the user before
# showing the full synthesis (which is retrievable via get_delegation_result(child_session_id=…)). We fold the
# collapsed HEAD of the result so the host has a meaningful gist to narrate.
_BG_NOTICE_HEAD_CHARS = 160

# SOFT-2536 review (C1): the OTHER rendered fields need caps too. Everything this composer emits goes
# verbatim into the host's user-role message — seen by the reviewer, used as the memory-retrieval query,
# persisted into ``messages`` and mined by checkpoint extraction — so no field may be unbounded.
# ``summary`` is the fallback branch taken exactly when ``result_text`` is empty, so leaving it raw made
# the 160-char gist cap trivially sidesteppable by an event with ``result_text=""``. It is a one-line
# human-facing sentence ("background task succeeded — …"), so 400 is generous headroom over any real one.
_BG_NOTICE_SUMMARY_CHARS = 400
# ``background_task_id``, ``persona`` and ``child_session_id`` are IDENTIFIERS (a synthetic handle, a
# persona id, a session uuid) — all well under 64 chars in practice. 128 is a sanity bound, not a
# formatting decision. ``persona`` is deliberately capped rather than validated against the registered-agent
# set: this is a module-level pure function with no gateway/registry handle, and threading the registry in
# (or importing ``get_agents_registry`` here) would put a config read on the fold path for a field whose
# only risk is length. Recorded as a knowing tradeoff — an unknown persona id renders as itself.
_BG_NOTICE_ID_CHARS = 128
# SOFT-2536 (staleness marking): the floor under the AGE annotation. The age exists for the
# disorienting case — a result rehydrated from the outbox hours or days after the child finished,
# folded into a turn that reads as if the work just completed. It is NOT meant to appear on the
# ordinary path, where a child finishes and the parent's very next turn folds it seconds later:
# annotating that with "finished 0 minutes ago" would be noise on every background delegation and
# would change the fold bytes for the overwhelming majority of events. One hour is comfortably
# above any live-path latency (a delivery worker wakes the parent immediately) and comfortably
# below the "did this happen today?" threshold a reader actually needs flagged.
_BG_NOTICE_AGE_FLOOR_SECONDS = 3600.0


@dataclass(frozen=True)
class ChildFoldAnnotation:
    """Per-event, fold-time facts the ``ChildFinishedEvent`` itself cannot carry (SOFT-2536).

    ``published_at`` is the outbox row's ``published_at``, i.e. when the child finished — known only
    to the DRAINER, not to the child that published the event. ``None`` for a live in-RAM event that
    never round-tripped a row, whose age is by construction ~0. An empty/absent annotation renders
    BYTE-IDENTICALLY to a build without this class (``tests/_fold_blocks.py``'s fixtures).
    """

    published_at: str | None = None


def _humanize_age(seconds: float) -> str:
    """Coarse, STABLE age phrasing — the units are deliberately chunky.

    A precise age ("finished 19h 42m 03s ago") would make the fold bytes a function of the wall
    clock, so every test asserting the block would be timing-flaky and every re-render of the same
    row would differ. Rounding down to the largest whole unit makes the rendered string constant
    across a wide window, which is both what a reader needs ("yesterday-ish") and what a test can
    pin without freezing time.
    """
    if seconds < 5400:  # < 1.5h — the floor means this is only reachable via a bespoke caller
        return "about an hour ago"
    hours = int(seconds // 3600)
    if hours < 48:
        return f"{hours} hours ago"
    days = int(seconds // 86400)
    return f"{days} days ago"


def _child_age_seconds(published_at: str, *, now: datetime | None = None) -> float | None:
    """Seconds between ``published_at`` and now, or ``None`` if it cannot be read as a time.

    ``published_at`` is a VARCHAR holding whatever the server's ``CURRENT_TIMESTAMP`` rendered
    (the same portable-house treatment as ``drained_at``), so it is parsed, never compared as
    text — and a value this build cannot parse yields ``None`` (no annotation) rather than a
    raise. A NAIVE timestamp is read as UTC: PG renders local wall clock, and treating it as UTC
    can only skew the age by the server's offset, which the coarse units above absorb.
    """
    try:
        parsed = datetime.fromisoformat(published_at.strip().replace(" ", "T", 1))
    except (ValueError, AttributeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return ((now or datetime.now(UTC)) - parsed).total_seconds()


def _append_delegation_evidence_lines(lines: list[str], event: ChildFinishedEvent) -> None:
    """Append bounded child evidence with every child-controlled byte explicitly enveloped."""
    if event.artifact_manifest is None:
        return
    from scigent.kernel.content_guard import envelope

    payload = json.dumps(
        {"artifact_manifest": event.artifact_manifest},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    lines.append(
        envelope(
            payload,
            source="delegation_artifact_manifest",
            truncated=bool((event.artifact_manifest or {}).get("has_more")),
        )
    )
    if event.child_session_id:
        lines.append(
            "  instruction: inspect additional transcript, tool, or artifact pages with "
            "read_delegation_evidence for this child_session_id."
        )


def _prepend_background_block(
    user_text: str,
    events: list[ChildFinishedEvent],
    annotations: Mapping[str, ChildFoldAnnotation] | None = None,
) -> str:
    """Compose '[background task …]' notices (h8) + the user's actual text — async delegation. A finished background child is narrated into the host's next turn (user message)
    or the daemon wake, so the host reports the result with no user present.

    SOFT-1514 PR1: this is a BRIEF NOTICE, not a full-result dump — fold the ≤160-char collapsed head of the
    child's result + the child_session_id retrieval handle. The host gives the user a one-line gist and ASKS
    before calling get_delegation_result for the full synthesis. Falls back to the one-line summary only when
    result_text is empty (a failed/wedged child).

    EVERY interpolated field is length-capped (SOFT-2536 review C1) — see the ``_BG_NOTICE_*`` constants.
    The caps are bounds, not formatting: for every realistic event they are no-ops, which is why the
    byte-for-byte block fixtures in ``tests/_fold_blocks.py`` are unaffected.

    SOFT-2536: ``annotations`` maps ``event_id`` -> :class:`ChildFoldAnnotation` and adds AT MOST one
    line. Since durability, an event may be folded arbitrarily later than it was produced — after a
    restart, after an eviction, days on — so the AGE is added when the child finished more than
    ``_BG_NOTICE_AGE_FLOOR_SECONDS`` ago. Strictly additive: no annotation or an unreadable timestamp
    renders the pre-SOFT-2536 bytes."""
    if not events:
        return user_text
    annotations = annotations or {}
    blocks: list[str] = []
    for evt in events:
        if evt.error == "child_interrupted" and evt.child_session_id:
            # SOFT-2139: an interrupted child was STOPPED, not lost — spawn stamps it
            # non-terminal precisely so its pre-stop work stays readable and the session stays
            # resumable. This arm must therefore own the framing end-to-end: never the generic
            # "FAILED" headline, and never ``evt.error``/``evt.summary`` (the producer builds both
            # from ``f"{type(exc).__name__}: {exc}"``, so folding either would paste a raw
            # StreamAborted/RemoteProtocolError string at the user as the reason for the stop).
            lines = [
                f"[background task {evt.background_task_id} ({evt.persona}) interrupted.",
                "  terminal: false",
            ]
            # Same gist convention as the generic arm below — the whitespace-collapsed
            # ≤_BG_NOTICE_HEAD_CHARS head, gated on the COLLAPSED value so a whitespace-only partial
            # cannot emit a dangling blank line. Collapsing is also what keeps the notice ONE
            # \n\n-delimited chunk: partial text is arbitrary child prose and carries blank lines,
            # which would otherwise split the block and leak its tail past the web transcript's
            # split_agent_notice into the visible bubble.
            gist = " ".join(evt.result_text.split())[:_BG_NOTICE_HEAD_CHARS]
            if gist:
                # Without this the host saw only "terminal: false" and reported that the child had
                # handed back nothing — the single biggest cause of a lost-work narration.
                lines.append(f"  partial work so far: {gist}")
            lines.append(f"  child_session_id: {evt.child_session_id}")
            instruction = (
                "  instruction: This child session is interrupted and resumable. Resume this same "
                "child; do not re-delegate its task."
            )
            if gist:
                instruction += " Its full partial output is retrievable with get_delegation_result."
            lines.append(instruction)
            _append_delegation_evidence_lines(lines, evt)
            lines[-1] += "]"
            blocks.append("\n".join(lines))
            continue
        if evt.stop_reason and evt.partial_result_retrievable and evt.child_session_id:
            lines = [f"[background task {evt.background_task_id} ({evt.persona}) Stopped."]
            lines.append("  the child stopped before finishing; its partial work is durable.")
            lines.append(f"  stop_reason: {evt.stop_reason}")
            lines.append(f"  child_session_id: {evt.child_session_id}")
            lines.append(
                "  call get_delegation_result with this child_session_id before deciding whether to re-delegate."
            )
            _append_delegation_evidence_lines(lines, evt)
            lines[-1] += "]"
            blocks.append("\n".join(lines))
            continue
        if is_stopped_exit_reason(evt.exit_reason):
            # SOFT-3118: a STOP is its own outcome and needs its own arm. Nothing above can express it
            # — ``evt.ok`` is False for a stop AND for a failure, ``evt.error`` is None on a stop, and
            # ``evt.stop_reason``/``partial_result_retrievable`` are set only for a retrievable stop
            # (``_RETRIEVABLE_STOPPED_EXIT_REASONS``, which is NOT ``is_stopped_exit_reason``). So a user-stopped child fell through to the
            # generic arm and headlined "FAILED": an error report for a deliberate act, with the
            # hand-back the wind-down turn produced reduced to an unlabelled gist line and no routing at
            # all. The host's next move was to re-dispatch a fresh child and redo work it already had.
            #
            # Placed LAST of the special arms on purpose: every arm above keys on a field this one does
            # not read, so ordering here can only take events the generic arm was mishandling. A crash
            # carrying the ``child_interrupted`` routing token keeps the resumable arm; the retrievable
            # stop keeps its own.
            lines = [f"[background task {evt.background_task_id} ({evt.persona}) Stopped."]
            lines.append("  terminal: false")
            lines.append(
                "  the child was stopped on request before finishing — it did not fail "
                f"(exit_reason: {evt.exit_reason})."
            )
            # The SAME gist convention as every other arm — the whitespace-collapsed
            # ≤_BG_NOTICE_HEAD_CHARS head, gated on the COLLAPSED value. A hand-back of "  \n\t " is
            # raw-truthy and collapsed-empty, and that gap is how a dangling label (and, on the
            # producer side, a raw exception string) reached the user before. Collapsing is also what
            # keeps the notice ONE \n\n-delimited chunk for the web transcript's split_agent_notice.
            gist = " ".join(evt.result_text.split())[:_BG_NOTICE_HEAD_CHARS]
            if gist:
                lines.append(f"  hand-back: {gist}")
            if evt.child_session_id:
                lines.append(f"  child_session_id: {evt.child_session_id}")
            # NEVER ``evt.error``/``evt.summary`` as the reason (the producer builds both from
            # ``f"{type(exc).__name__}: {exc}"``, so either pastes ``StreamAborted: …`` at the user as
            # the cause of their own stop), and NEVER a resume instruction: ``resume_delegation``'s gate
            # requires the child's DURABLE ``status == "interrupted"`` exactly, which no field on this
            # event reports — the hand-back turn runs after the stop and can leave the row elsewhere.
            # ``get_delegation_result`` is the route that always works, and it is promised as carrying
            # content only when a gist proves there is content to carry.
            if gist and evt.child_session_id:
                lines.append(
                    "  instruction: report this hand-back to the user; the full hand-back is "
                    "retrievable with get_delegation_result on this child_session_id. Ask before "
                    "re-dispatching this step — do not silently redo the work above."
                )
            elif evt.child_session_id:
                lines.append(
                    "  instruction: nothing was handed back. Call get_delegation_result with this "
                    "child_session_id before deciding whether to re-delegate."
                )
            else:
                lines.append(
                    "  instruction: no child session was recorded, so there is nothing to retrieve. "
                    "Ask the user before re-dispatching this step."
                )
            _append_delegation_evidence_lines(lines, evt)
            lines[-1] += "]"
            blocks.append("\n".join(lines))
            continue
        status = "finished" if evt.ok else "FAILED"
        task_id = evt.background_task_id[:_BG_NOTICE_ID_CHARS]
        persona = evt.persona[:_BG_NOTICE_ID_CHARS]
        lines = [f"[background task {task_id} ({persona}) {status}."]
        # Branch on the collapsed gist's truthiness, NEVER on ok — an ok child with an empty (or
        # whitespace-only) result_text still falls back to the summary. The gist is the RAW collapsed head
        # (whitespace-collapsed) — NOT the full body, NOT _background_summary's prefixed string (which would
        # double the 'finished/FAILED' phrasing).
        gist = " ".join(evt.result_text.split())[:_BG_NOTICE_HEAD_CHARS]
        if gist:
            lines.append(f"  {gist}")
        elif evt.summary:
            # Whitespace-collapsed AND capped, exactly like the gist it substitutes for: this is the
            # branch an event with ``result_text=""`` takes, so an uncapped summary here was a hole
            # straight through the gist cap. Collapsing also keeps the block one \n\n-delimited chunk,
            # which the web transcript's split_agent_notice relies on (same reason as the error line).
            lines.append(f"  {' '.join(evt.summary.split())[:_BG_NOTICE_SUMMARY_CHARS]}")
        if not evt.ok and evt.error:
            # First line only: keeps the block a single
            # \n\n-delimited chunk, which the web transcript's split_agent_notice relies on to
            # peel the notice cleanly (a blank line in a raw error would leak the block tail).
            lines.append(f"  error: {evt.error.splitlines()[0][:200]}")
        ann = annotations.get(evt.event_id) if evt.event_id is not None else None
        if ann is not None:
            if ann.published_at:
                age = _child_age_seconds(ann.published_at)
                if age is not None and age >= _BG_NOTICE_AGE_FLOOR_SECONDS:
                    lines.append(f"  finished {_humanize_age(age)}")
        if evt.child_session_id:  # always emit the retrieval handle when present
            lines.append(f"  child_session_id: {evt.child_session_id[:_BG_NOTICE_ID_CHARS]}")
        _append_delegation_evidence_lines(lines, evt)
        lines[-1] += "]"
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n\n" + user_text


def _prepend_host_tool_block(user_text: str, events: list[HostToolFinishedEvent]) -> str:
    """Compose deferred terminal tool results ahead of the existing machine folds."""
    if not events:
        return user_text
    blocks: list[str] = []
    for event in events:
        status = "finished" if event.ok else "FAILED"
        result = event.result
        if event.delivery_kind == "late_tool_completion":
            result = dict(result)
            arguments = result.get("arguments")
            result["content"] = fold_safe_late_tool_content(
                result.get("content"),
                tool_name=event.tool_name,
                arguments=arguments if isinstance(arguments, dict) else None,
            )
            result_json = json.dumps(result, sort_keys=True, ensure_ascii=False)
            blocks.append(
                "\n".join(
                    [
                        f"[late tool completion {event.tool_name} operation {event.operation_id} {status}.",
                        "  terminal: true",
                        f"  ok: {str(event.ok).lower()}",
                        f"  result: {result_json}",
                        "  instruction: This is the original call's terminal later completion. Use it in "
                        "this session; the call must not be rerun solely because the dispatch bound elapsed.]",
                    ]
                )
            )
        elif event.delivery_kind == "local_script":
            result_json = json.dumps(result, sort_keys=True, ensure_ascii=False)
            blocks.append(
                "\n".join(
                    [
                        f"[local script {event.operation_id} {status}.",
                        "  terminal: true",
                        f"  ok: {str(event.ok).lower()}",
                        f"  result: {result_json}",
                        "  instruction: This run is terminal. Use its bounded result and artifacts in this "
                        "session. Do not rerun run_script solely because it completed asynchronously.]",
                    ]
                )
            )
        else:
            result_json = json.dumps(result, sort_keys=True, ensure_ascii=False)
            blocks.append(
                "\n".join(
                    [
                        f"[background host tool {event.tool_name} operation {event.operation_id} {status}.",
                        "  terminal: true",
                        f"  ok: {str(event.ok).lower()}",
                        f"  result: {result_json}",
                        "  instruction: This operation is terminal. Do not poll reports/ and do not re-run "
                        f"{event.tool_name}.]",
                    ]
                )
            )
    return "\n\n".join(blocks) + "\n\n" + user_text


def _host_tool_event_key(event: HostToolFinishedEvent) -> tuple[str, str, str, str, bool, str]:
    """Hashable field-equality key for same-batch host-event deduplication."""
    return (
        event.delivery_kind,
        event.operation_id,
        event.parent_session_id,
        event.tool_name,
        event.ok,
        json.dumps(event.result, sort_keys=True, ensure_ascii=False),
    )


def _within(candidate: str, root: str) -> bool:
    """True when ``candidate`` (already realpath'd) is ``root`` or lies under it.

    String containment with a separator guard rather than ``Path.is_relative_to`` on unresolved
    paths: the comparison has to happen AFTER resolution or ``a/../../b`` reads as in-tree.
    """
    return candidate == root or candidate.startswith(root.rstrip(os.sep) + os.sep)


# SOFT-2536 review (B): the outbox row's truncated ``result_text``. The serializer and its two
# constants live in ``scigent.delegation.child_events`` (their single home since wave 2, so the fan-out
# bridge can write the row inside its terminal CAS transaction); re-exported here for existing callers.
from scigent.delegation.child_events import (  # noqa: E402, I001
    PERSISTED_RESULT_TEXT_CHARS as _PERSISTED_RESULT_TEXT_CHARS,  # noqa: F401 (re-export)
    PERSISTED_TRUNCATION_MARKER as _PERSISTED_TRUNCATION_MARKER,  # noqa: F401 (re-export)
    persistable_child_event_json as _persistable_child_event_json,
)

# SOFT-2536 review (A): bound on the per-process "already reported this unparseable row" set. Purely a
# log-suppression budget — a full set means we stop suppressing, never that we stop skipping rows.
_MAX_UNPARSEABLE_CHILD_EVENTS_TRACKED = 512


class GatewayContext(BaseModel):
    """Per-call context — what platforms hand to the gateway.

    Attributes:
        user_id: Identity string for the caller. ``"local"`` for CLI /
            unauthed calls. Under Phase B (SOFT-2152), the web adapter
            sets this to the authed email from ``request.state.authed_email``.
            Resolved to ``users.id`` via
            ``state_db._get_or_create_user`` at agent-build time
            (``scigent/kernel/agent.py:349``) — see the Phase B design spec
            for the layering rationale.
        project_id: Project scope for the caller.
        session_id: Existing session id when resuming; None for a new
            session.
        text: Turn text (populated on run_turn, ignored on new_session).
        active_agent_id: Persona to pin a NEW session as (SOFT-1919 /
            LT2-4).
        initial_runtime_controls: Complete create-only host/specialist routing
            selections for a new root. Never applied while rehydrating.
        resolved_attachment_blocks: Already-RESOLVED (base64/text-inlined)
            content blocks for THIS turn (SOFT-2835 A3a). ``None`` for every
            existing caller (CLI, no-attachment web sends, the busy-mode
            QUEUE path) — additive, no signature break.
    """

    user_id: str = "local"
    project_id: str = "default"
    session_id: str | None = None
    text: str = ""
    # Persona to run a NEW session as (SOFT-1919 / LT2-4). ``None`` ⇒ the default scigent_host —
    # so every existing caller is unchanged. When set, ``_make_agent`` pins ``active_agent_id``
    # and resolves THAT persona's tool_scope (not host's). For an EXISTING session the durably-stored
    # ``sessions.active_agent_id`` is authoritative (SOFT-2058): a resume/switch/fork rebuilds the agent
    # as its stored persona, and an explicit value here that CONFLICTS with the stored one raises
    # ``PersonaConflictError`` — this field pins a NEW session, it does not re-persona an existing one.
    active_agent_id: str | None = None
    initial_runtime_controls: RuntimeControlsInitial | None = None
    # Code-dev plan I6: the directory a NEW code-dev root starts in (absolute, user-picked). Create-only,
    # like ``initial_runtime_controls``: a code-dev persona refuses to start without one, and every
    # other persona refuses one. ``None`` for every existing caller.
    active_dir: str | None = None
    # SOFT-2835 A3a: resolution ALREADY happened at the web boundary (post_event, via A3b's
    # resolve_attachment_block), before this object was constructed -- the kernel never touches
    # the filesystem and never imports scigent.platforms.*. Threaded through run_turn ->
    # run_conversation for the FRESH-turn path only; the busy-mode QUEUE path does not carry
    # this field (see SPIKE_A3_w1G.md's decision #1). The kernel currently only STASHES this on
    # a per-turn instance attribute (_turn_resolved_attachment_blocks) -- injecting it into the
    # model's turn is A3c, not yet wired. Named `resolved_*` (not the bare `attachment_blocks`
    # extract_attachment_blocks/post_event use for RAW reference blocks) so a future edit can't
    # mix the two shapes up across this hop.
    resolved_attachment_blocks: list[dict[str, Any]] | None = None
    load_only: bool = False
    # Process-local admission authority. Adapters may transport it but never mint or refresh it.
    lifecycle_token: SessionLifecycleToken | None = None


@dataclass(slots=True)
class _SessionLifecycle:
    condition: threading.Condition
    reopen_gate: threading.RLock
    epoch: int = 0
    force_depth: int = 0


class _LifecycleInvalidated(RuntimeError):
    """A supplied pre-force lifecycle token no longer authorizes session work."""


class WakeStreamHook(Protocol):
    """Platform hook that makes an autonomous wake turn RENDER live (SOFT-3071 symptom #1).

    A background-delegation child finishing publishes ``CHILD_FINISHED``; the gateway wakes the
    parent on a delivery thread via :meth:`ScigentGateway.inject_child_turn`. That wake historically ran
    under ``Callbacks.noop()``, so the host's whole resumed turn emitted ZERO frames and the user saw
    a completion toast followed by a frozen transcript until reload. This is the seam a platform
    implements to route that turn into whatever live surface it owns.

    Contract, all three parts load-bearing:

    * ``begin`` is called on the DELIVERY THREAD, before ``run_turn``, and returns the callbacks the
      wake turn runs under — or ``None`` to keep ``Callbacks.noop()``. It must not block: a slow
      ``begin`` delays the wake itself.
    * ``end`` is called on the same thread once the wake turn has returned, BEFORE
      ``WAKE_FINISHED`` publishes (that event can spawn a follow-up turn which publishes its own
      frames, so this rail must be closed out first). It gets the wake's ``ResultDict`` — ``None``
      when the wake produced no turn or raised — so the platform can emit its terminal frame.
    * Neither may raise: the gateway guards both, but a hook that throws per wake would spray the
      log. Both must be no-ops after the platform's own teardown.

    The CHILD and HOST-TOOL rails route through this hook.
    """

    def begin(self, session_id: str, rail: str) -> Callbacks | None: ...

    def end(self, session_id: str, rail: str, result: ResultDict | None) -> None: ...


class ScigentGateway:
    def __init__(
        self,
        *,
        config: ScigentConfig | None = None,
        state_db: StateDB | None = None,
    ) -> None:
        self.config = config or ScigentConfig.from_env()
        self.config.ensure_home()
        self._router = ModelRouter(config=self.config)
        self._tools_registry = get_tools_registry(self.config)
        # Shared singleton StateDB — used to tell a *known* (resumable) session id apart
        # from an unknown one when an agent isn't in the in-memory cache (SOFT-1366).
        self._state_db = state_db if state_db is not None else get_state_db(self.config)
        gateway_owner_generation = self._state_db.start_gateway_owner()
        reconciled = self._state_db.reconcile_orphaned_delegate_sessions()
        logger.info(
            "gateway startup reconciliation complete",
            extra={
                "gateway_owner_generation": gateway_owner_generation,
                "reconciled_delegate_sessions": reconciled,
            },
        )
        self._wire_worker_processes(gateway_owner_generation)
        # Code-dev plan I6: session directories read/persist through this State DB, the broker's
        # code-dev binding gets ``active_dir_of``, and leftover ``dev_bash`` shells are reaped.
        from scigent.code_dev import integration as code_dev_integration

        code_dev_integration.install(self._state_db, config=self.config, owner_generation=str(gateway_owner_generation))
        # Containment d6.A (SOFT-1360): resolve the install's access scope once (role
        # today; per-user entitlements later) and filter every registry surface through
        # the exposure layer, so a `user` session never even SEES a developer-only
        # extension. Single-tenant install => role is fixed for the gateway's lifetime,
        # so resolving here (not per session) is sound; SOFT-1410 moves it per session.
        self._access = resolve_access_context(self.config)
        # Precompute slash-name sets once so the kernel's dispatch() can resolve
        # /<name> for every session (SOFT-1164). known_skills uses SkillEntry.slash
        # (fallback .name) to match the token dispatch parses; known_agents uses
        # AgentManifest.slash (both bundled agents are slash=None today => empty).
        self._known_skills = {
            s.slash or s.name
            for s in visible_skills(
                get_skills_index(self.config, user_id="local", project_id="default").list_all(), ctx=self._access
            )
        }
        self._known_agents = {
            m.slash for m in visible_agents(get_agents_registry(self.config).list_all(), ctx=self._access) if m.slash
        }
        self._agents: OrderedDict[str, ScigentAgent] = OrderedDict()

        # SOFT-1902 C3: lock guarding all mutations/reads of the three outbound pending rails.
        # Brief: no I/O inside; list mutations only.
        self._pending_lock = threading.Lock()
        self._lifecycles: dict[str, _SessionLifecycle] = {}

        # h8 (SOFT-1514): isolated background-delegation rail. Child finish events queue per parent
        # session; run_turn / inject_child_turn fold them. Since SOFT-2536 this queue is a latency
        # optimisation over the durable ``child_finished_events`` outbox, which ``_on_child_finished``
        # writes before enqueueing: dedup is the single-shot pop, same-batch equality dedup, AND a
        # still-NULL ``drained_at`` read + post-delivery CAS (the child analogue of
        # ``history_injected_at``). Cross-turn dedup is still owned UPSTREAM by spawn's
        # parked-suppression and the claim_pending_delegate_delivery CAS (SOFT-2609 audit: a
        # gateway-side task-id once-set ate the resumed child's legitimate re-delivery), which is why
        # the CAS keys on the row id and NEVER on background_task_id.
        self._pending_children: dict[str, list[ChildFinishedEvent]] = defaultdict(list)
        # SOFT-3570 review: an explicit per-session close must fence every autonomous wake that can
        # reach ``get_or_create_agent`` and reopen the row. Protected by ``_pending_lock`` alongside
        # the RAM queues/workers it gates. Process-local on purpose: child completion is still durable,
        # and a later explicit user turn (or a fresh process serving one) retrieves it.
        self._session_wake_fences: set[str] = set()
        # A failed child-outbox write normally degrades to RAM delivery. While a close fence forbids
        # the live child queue, keep that rare id-less event here for the next explicit user turn.
        self._fenced_child_failover: dict[str, list[ChildFinishedEvent]] = defaultdict(list)
        CHILD_FINISHED.subscribe(self._on_child_finished)

        # SOFT-3287/SOFT-3330: deferred host-tool and late-completion results are full structured
        # payloads, not child gists. They queue under the owning session on one wake rail.
        self._pending_host_tools: dict[str, list[HostToolFinishedEvent]] = defaultdict(list)
        HOST_TOOL_FINISHED.subscribe(self._on_host_tool_finished)
        # SOFT-2536 review (A): outbox row ids whose ``event_json`` this build cannot decode, already
        # reported. Log-suppression state ONLY — the rows stay undrained and recoverable by a later
        # build; see ``_log_unparseable_child_event`` for the dead-letter reasoning.
        self._unparseable_child_events: set[str] = set()
        # HIGH-6: cooperative-shutdown flag. The finish subscribers early-return on this so a
        # supervisor tick that races _shutdown can't spawn a new worker after the join window.
        self._shutting_down = threading.Event()

        # SOFT-3071 symptom #1: optional PLATFORM hook that gives an autonomous child/host-tool wake a
        # LIVE callback set instead of ``Callbacks.noop()``. Unset by default, so every headless
        # surface (CLI, cron, daemon, tests) keeps the historical noop behaviour verbatim; ``SessionHost.start()``
        # installs one so a background child's completion streams into the HOST's own SSE
        # stream rather than only appearing on reload. Kept as a single slot (not a bus topic)
        # because a wake needs the callbacks SYNCHRONOUSLY, before ``run_turn`` starts, and needs a
        # matched end hop for the terminal frame — a fire-and-forget publish can do neither.
        self._wake_stream_hook: WakeStreamHook | None = None

        # ps7-a: per-session RLock serializing user turns with autonomous wake turns.
        # RLock (reentrant) so a delivery worker that calls ``inject_child_turn`` (→ ``run_turn``) on
        # the same thread doesn't self-deadlock. Acquired by ``run_turn`` around the whole
        # drain + fold + LLM call. Registry-wise: allocated lazily via ``_lock_for``.
        self._session_locks: dict[str, threading.RLock] = {}
        # SOFT-3410: one exact-text admission state machine per session. The registry lock only
        # protects construction; each coordinator owns its own short ingress mutex.
        self._ingress: dict[str, SessionIngressCoordinator] = {}

        # SOFT-3147 RETURN: a session MOVE into project X and DELETE(X) are one lifecycle even
        # though their session-member lock sets can be disjoint. Entries are reference-counted so
        # completed project churn does not leak this process-local registry; waiters take a
        # reference BEFORE blocking so an entry cannot be replaced underneath them. This mutex is
        # registry bookkeeping only and is never held while a lifecycle lock is awaited or while
        # DB/filesystem/live-agent work runs.
        self._project_lifecycle_registry_lock = threading.Lock()
        self._project_lifecycle_locks: dict[int, tuple[threading.RLock, int]] = {}

        # SOFT-2464: guards structural mutation of ``_agents`` (insert/evict). The LRU is otherwise
        # mutated only under a per-session ``lock_for`` — but a finished/parked delegate is retained
        # (``retain_completed_delegate`` → ``_insert``) from its own worker thread, and
        # ``delegate_parallel`` retains siblings concurrently, so the OrderedDict now has writers that
        # don't share a session lock. RLock so ``retain_completed_delegate`` → ``_insert`` (same thread)
        # doesn't self-deadlock.
        self._agents_lock = threading.RLock()

        # ps7-a: track in-flight autonomous-wake workers so ``_shutdown`` can join them
        # before tearing down the bus subscribers / DB session. Guarded by _pending_lock.
        self._delivery_workers: set[threading.Thread] = set()

        # Local-script recovery can immediately publish terminal undelivered rows, so it starts
        # only after the host-tool subscription, session locks and worker registry all exist.
        from scigent.bio_tools.code.script_supervisor import get_local_script_supervisor

        self._local_script_supervisor = get_local_script_supervisor(self.config, self._state_db)
        self._local_script_supervisor.start()

        # Tool-result-cache TTL janitor (k5 / SOFT-1722): periodic best-effort sweep of expired cache
        # rows for cold-forever projects, re-homed from the retired daemon (SOFT-1907/1908) into the
        # per-process gateway alongside the local-script supervisor. This process holds the ProjectToolCache
        # registry, so the sweep can consult the in-process residency snapshot as a lease set. Started
        # only when enabled (interval > 0); the loop's stop guard REUSES the gateway's _shutting_down.
        if self.config.tool_cache_sweep_interval_s > 0:
            self._sweep_thread: threading.Thread | None = threading.Thread(
                target=self._sweep_loop, name="scigent-cache-sweep", daemon=True
            )
            self._sweep_thread.start()
        else:
            self._sweep_thread = None

    # ---------- tool-result-cache TTL sweep (k5 / SOFT-1722) ----------

    def _sweep_expired_tool_cache(self) -> None:
        """Best-effort TTL-sweep of the tool-result-cache. NEVER raises (a failing sweep must not
        crash the gateway's periodic thread). Reclaims every cache row older than the TTL window
        across ALL partitions, so a cold-forever project still has its stale rows collected —
        EXCEPT keys still leased by a resident in-process cache.

        This gateway's process holds the ``ProjectToolCache`` registry, so it consults the in-process
        residency snapshot and passes it as the lease set: a cache hit slides recency in RAM only
        (persisted at flush), so an actively-used entry whose durable row has aged past the TTL must not
        be reclaimed mid-session (SOFT-1722 finding 05). The residency read is inside the same blanket
        try/except (a registry read must never crash the janitor thread either), and the
        ``scigent.tool_cache`` import is LAZY to avoid a ``scigent.gateway`` -> ``scigent.tool_cache`` import cycle."""
        try:
            from scigent.tool_cache import cache as _tc_cache  # lazy: avoid a gateway<->tool_cache import cycle

            protect = _tc_cache.resident_cache_keys()
            n = self._state_db.sweep_expired_tool_cache(self.config.tool_cache_ttl_seconds, protect_keys=protect)
            if n:
                logger.debug("tool-result-cache sweep reclaimed %d expired call(s)", n)
        except Exception:  # noqa: BLE001 — best-effort janitor; log + carry on
            logger.exception("tool-result-cache sweep failed")

    def _sweep_loop(self) -> None:
        """Sweep every ``tool_cache_sweep_interval_s`` until the gateway is shutting down. Runs on its
        OWN daemon thread so a slow sweep can't stall the gateway; ``_shutting_down.wait`` returns
        immediately on teardown so the loop exits promptly (the stop guard is REUSED, not a new flag).

        SOFT-2536 rides here rather than on a thread of its own: retention for the child-finished
        outbox is the same shape of chore on the same cadence. It gets its OWN try/except so a failing
        prune cannot suppress the tool-cache sweep (or vice versa). NOTE: this thread is not created at
        all when ``tool_cache_sweep_interval_s == 0``, so the prune is off in that configuration too —
        left as-is deliberately: undrained rows are never pruned, and drained ones are harmless."""
        interval = self.config.tool_cache_sweep_interval_s
        while not self._shutting_down.wait(interval):
            self._sweep_expired_tool_cache()
            try:
                n = self._state_db.prune_drained_child_events()
                if n:
                    logger.debug("child-finished outbox sweep pruned %d drained event(s)", n)
            except Exception:  # noqa: BLE001 — best-effort janitor; log + carry on
                logger.exception("child-finished outbox prune failed")

    def _flush_outgoing(self, session_id: str | None, *, exclude: str | None = None) -> None:
        """Fire the outgoing session's leave-flush (async findings/facts + RAW tip via
        ``agent.checkpoint()``) when leaving it via /new or /switch. No-op when there's no id, it isn't
        LRU-resident (its memory was already written at eviction/close), or it equals ``exclude`` (the
        target being switched to). Leaves LRU order untouched — a leave is not a use."""
        if not session_id or session_id == exclude:
            return
        agent = self._agents.get(session_id)
        if agent is not None:
            # SOFT-1833: NEVER leave-flush a session whose turn is still in flight. checkpoint() snapshots
            # _messages + writes the _first_raw_idx marker; a concurrent compression on that same running
            # session would race both. The CLI/daemon-client already serialize the leave AFTER the turn, so
            # this only trips on a future concurrent path — but making it explicit is what lets compression
            # treat the marker as a race-free hand-off (see maybe_compress). Best-effort: a running session
            # is flushed at its next idle-leave or at close, so nothing is lost, only deferred.
            if self.is_running(session_id):
                logger.info(
                    "leave-flush skipped for %s — turn in flight; deferring to next idle-leave/close",
                    session_id,
                )
                return
            try:
                agent.checkpoint()  # fire-and-forget daemon thread; registered for the process-exit sweep
            except Exception:  # noqa: BLE001 — leave-flush must never kill the REPL
                logger.warning(
                    "leave-flush checkpoint failed for %s — session context not flushed",
                    session_id,
                    exc_info=True,
                )

    def new_session(self, *, ctx: GatewayContext | None = None, leaving: str | None = None) -> str:
        self._flush_outgoing(leaving)
        agent = self._make_agent(ctx or GatewayContext(), session_id=None)
        self._insert(agent)
        return agent.session_id

    def get_or_create_agent(self, ctx: GatewayContext) -> ScigentAgent:
        # SOFT-2058: get_or_create is the sole resume entrypoint, so the persona-conflict *contract*
        # (an explicit ctx persona must not contradict the session's authoritative persona) is enforced
        # HERE for both hot and cold — the rule can't diverge by LRU state, and the cold branch reuses
        # the row it already reads. _make_agent then only RESTORES the stored persona (construction).
        # SOFT-2464: guard the hot-branch read + MRU reorder under _agents_lock — a retained delegate
        # (retain_completed_delegate → _insert) can popitem/reorder this OrderedDict from a worker thread
        # that doesn't hold this session's lock_for.
        lifecycle_token = ctx.lifecycle_token
        if ctx.session_id:
            if lifecycle_token is None:
                lifecycle_token = self.capture_lifecycle_token(ctx.session_id)
            elif lifecycle_token.session_id != ctx.session_id or not self.is_lifecycle_token_current(lifecycle_token):
                raise _LifecycleInvalidated(ctx.session_id)
        with self._agents_lock:
            if ctx.session_id and ctx.session_id in self._agents:
                cached = self._agents[ctx.session_id]
                self._raise_on_persona_conflict(ctx, cached.active_agent_id)
                self._agents.move_to_end(ctx.session_id)
                return cached
        # Known session that fell out of the in-memory cache (LRU eviction or a fresh
        # process) — rehydrate it from the State DB instead of silently forking a new
        # empty session (SOFT-1366). An unknown id falls through to a fresh session.
        if ctx.session_id:
            row = self._state_db.get_session(ctx.session_id)
            if row is not None:
                # Conflict guard (SOFT-2058): compare an explicit ctx persona against the session's
                # EFFECTIVE persona (an unregistered stored id resolves to host), so the rule is uniform
                # with the hot path — which compares the already-effective cached persona. Resolve only
                # when a conflict is possible; a persona-less resume (the common case) does no extra work.
                if ctx.active_agent_id is not None:
                    self._raise_on_persona_conflict(
                        ctx,
                        self._effective_persona(
                            row.get("active_agent_id"),
                            spawn_kind=row.get("spawn_kind"),
                            session_id=ctx.session_id,
                        )[0],
                    )
                agent = self._make_agent(ctx, session_id=ctx.session_id)
                assert lifecycle_token is not None
                return self._commit_cold_resolution(agent, ctx.session_id, lifecycle_token)
        return self._agents[self.new_session(ctx=ctx)]

    def _raise_on_persona_conflict(self, ctx: GatewayContext, authoritative: str) -> None:
        """SOFT-2058 resume contract: an explicit ``ctx.active_agent_id`` that differs from the session's
        authoritative persona (the resident agent's, or the stored row's) is a caller error —
        ``active_agent_id`` pins a NEW session, it cannot re-persona an existing one. A no-op when ctx
        carries no persona (the common resume), so persona-less turns pay nothing."""
        if ctx.active_agent_id is not None and ctx.active_agent_id != authoritative:
            raise PersonaConflictError(ctx.session_id or "", ctx.active_agent_id, authoritative)

    def _effective_persona(
        self, persona: str | None, *, spawn_kind: str | None = None, session_id: str | None = None
    ) -> tuple[str, AgentManifest | None]:
        """Resolve a persona id to its ``(effective_id, manifest)``: the id itself when registered, else
        ``scigent_host`` with a warning (``None``/empty ⇒ host silently). Centralizes the "or-host + registry
        fallback" so the *persisted* persona (fork/detach write the effective id into the child row) and the
        *constructed* agent always agree on an unregistered id — the row and the in-memory agent never
        disagree (SOFT-2058; unregistered ids are real — the column has no registry FK, e.g. legacy
        ``delegate_worker`` or a persona dropped across versions). A validated CLI/loader ctx persona
        normally hits the registered path; this is the defensive floor that never strands a session.

        ``spawn_kind`` (SOFT-2364) — **a delegated child is by construction not the host.** The host
        fallback is availability-favoring, which is right for a typo'd or version-dropped persona and
        exactly backwards for a deliberately-restricted one: a delegated child's tool grant is a synthetic,
        in-memory manifest (``scigent/delegation/spawn.py::_adhoc_child_manifest``, SOFT-2345) that nothing
        persists, so falling back to ``scigent_host`` — which declares no ``tool_reachable`` and therefore
        defaults to ``["*"]`` — hands a resumed child all 208 registry tools plus the delegation tools the
        h4 recursion floor stripped. On ``spawn_kind == "delegate"`` we therefore resolve the stored
        persona's manifest but never fall back to, and never resolve to, host; anything that would gets
        :func:`_bounded_delegate_manifest` instead.

        Keyed on ``spawn_kind``, never on the persona NAME: ``spawn_kind`` is written once at INSERT
        (``ScigentAgent.__init__`` → ``StateDB.create_session``), is never an LLM-facing parameter, and has no
        UPDATE anywhere in the repo — the trusted authority a policy ceiling has to come from. A name-keyed
        rule would miss ``skill_curator`` (``spawn_consolidation_fork``, also unregistered) and would defang
        genuinely-unknown personas on ordinary sessions, which SOFT-2058 requires to keep resuming as host.

        Identity is preserved on the bounded path — the stored id comes back, so the row and the agent
        still agree. It is AUTHORITY that is withheld, and authority travels in the manifest, not the id.
        (Lone exception: an empty-string persona coalesces to ``scigent_host`` as it does everywhere else;
        the column is ``NOT NULL`` with a ``server_default`` and no writer emits ``""``, so it is
        unreachable in practice.)

        ``session_id`` is for the log line only — a bounded restore is a permanent capability downgrade
        for that session, and the warning is unactionable if it cannot name which one.
        """
        registry = get_agents_registry(self.config)
        if spawn_kind == "delegate":
            # Reserved ids may not source authority here REGARDLESS of registry contents — see
            # _NON_AUTHORITATIVE_DELEGATE_PERSONAS for why each is on the list. A registered persona
            # (a delegatable specialist) keeps its OWN manifest: it declares its own bound, and
            # re-deriving one for it would be an unrequested capability change.
            stored = persona or "scigent_host"
            manifest = None if stored in _NON_AUTHORITATIVE_DELEGATE_PERSONAS else registry.get(stored)
            if manifest is None:
                logger.warning(
                    "gateway: delegate session %s persona %r may not source authority on delegate "
                    "lineage; restoring with an EMPTY tool grant (SOFT-2364 — the spawn-time grant is "
                    "not persisted, see SOFT-2378)",
                    session_id or "<unknown>",
                    stored,
                )
                return stored, _bounded_delegate_manifest(stored)
            return stored, manifest
        resolved = persona or "scigent_host"
        manifest = registry.get(resolved)
        if manifest is None:
            # Not in the loaded registry — unregistered/typo, OR a persona that exists on disk but was
            # skipped this process (unparseable / security-quarantined; see agents.registry load warnings).
            # Don't assert "unknown" (it misdirects debugging of a stored persona that silently downgraded).
            logger.warning("gateway: persona %r not in the agents registry; falling back to scigent_host", resolved)
            resolved = "scigent_host"
            manifest = registry.get("scigent_host")
        return resolved, manifest

    def _make_agent(self, ctx: GatewayContext, *, session_id: str | None) -> ScigentAgent:
        """Build a ``ScigentAgent`` for ``ctx``. ``session_id=None`` mints a new session; an
        existing id resumes it (the agent rehydrates its transcript in ``__init__``).

        Per-session profile is built from the caller's context, so memory layers (L4
        USER.md, L5 project memory) and findings are scoped per user/project rather than to one
        process-global singleton. The CLI passes the defaults (local/default); a web
        adapter passes real ids.

        Persona resolution (SOFT-2058): for an EXISTING session the durably-stored
        ``sessions.active_agent_id`` is AUTHORITATIVE — the rebuilt agent's identity, tool_scope, L2
        prompt, and skill_scope all follow the row, so a cold rehydrate / ``/switch`` / fork of a
        non-host session no longer silently reverts to ``scigent_host``. ``ctx.active_agent_id`` pins the
        persona of a NEW session (SOFT-1919 / LT2-4). The resume-contract check that rejects a
        *conflicting* explicit persona on an existing session lives at the entrypoint
        (``get_or_create_agent`` → ``_raise_on_persona_conflict``); this method only restores.
        """
        if session_id is not None and ctx.initial_runtime_controls is not None:
            raise ValueError("initial_runtime_controls are valid only when creating a new session")

        # Filter the per-session tool specs through the same access scope (d6.A) so a
        # user session is never handed a developer-only tool. ScigentAgent re-applies this
        # defensively against its own resolved role for delegated child Minds.
        #
        # SOFT-1530: seed from the persona's tool_scope, not an arbitrary empty-query
        # retrieve(k=20). resolve_scope resolves EXACTLY the scoped tools (creds-gated +
        # import-resilient), so apply_tool_scope in the kernel is identity and the persona gets its
        # full set (host's delegate_task et al.; a specialist's analysis tools) instead of a
        # floor-only subset the cap would strand. A ["*"] persona falls back to pass-all.
        persona = ctx.active_agent_id
        # Lineage edge of the rebuilt session (delegate|fork|detach|None). Restored from the row on
        # rehydrate so a resident agent carries its true spawn_kind in memory (SOFT-2094) — else
        # list_mru_sessions can't tell a rehydrated delegate worker from a root and leaks it into
        # /switch. A brand-new session (session_id is None) is a root → None.
        spawn_kind: str | None = None
        row: dict[str, Any] | None = None
        if session_id is not None:
            # SOFT-2058: an existing row's stored persona is AUTHORITATIVE — restore it so the rebuilt
            # agent's identity/tool_scope/L2/skill_scope follow the row, not host. (The resume-contract
            # check for a conflicting explicit override lives at the entrypoint, get_or_create_agent.)
            row = self._state_db.get_session(session_id)
            if row is None:
                # A non-None session_id means "rebuild THIS existing session". A vanished row (a DB
                # anomaly, or a delete raced between the caller's existence check and this read) is an
                # error, not a request to become host — silently rebuilding as scigent_host would be the
                # exact row≠memory identity divergence this fix exists to prevent. Fail loud.
                raise SessionNotFoundError(session_id)
            # _effective_persona owns the None/empty -> host coalesce for BOTH of its branches, so pass
            # the raw column and keep exactly one place that decides (SOFT-2364). Behaviour-neutral:
            # "scigent_host" is itself reserved on delegate lineage, so either spelling bounds the row.
            persona = row.get("active_agent_id")
            spawn_kind = row.get("spawn_kind")
        persona, manifest = self._effective_persona(persona, spawn_kind=spawn_kind, session_id=session_id)
        # Code-dev plan I6: validate a new root's directory BEFORE anything is created.
        new_root_dir = self._code_dev_root_dir(ctx, session_id=session_id, manifest=manifest)
        # SOFT-2378 + SOFT-2464 (durable): RESTORE a cold-rehydrated delegate's spawn-time runtime state
        # from the persisted ``delegate_runtime`` blob, instead of the fail-closed defaults. NULL blob
        # (legacy / non-delegate row) → runtime is None → nothing changes, SOFT-2364's empty-grant
        # containment still covers it. The tool_grant override applies ONLY when _effective_persona
        # returned the bounded/empty manifest (capability_profile == "inert"): a registered-persona
        # delegate keeps its own authoritative registry manifest.
        runtime = _parse_delegate_runtime(row) if (session_id is not None and spawn_kind == "delegate") else None
        if runtime is not None and runtime.get("tool_grant") is not None and _is_bounded_delegate_manifest(manifest):
            from scigent.agents.registry import AgentManifest

            grant = self._supplied_grant(list(runtime["tool_grant"]), persona=persona, session_id=session_id)
            # Mirror _adhoc_child_manifest: tool_reachable == tool_scope == the resolved grant, model=""
            # (the real override rides _worker_model_override below), skill_scope=[] (the spawn-time bound;
            # SOFT-2404 tracks _bounded_delegate_manifest's missing equivalent).
            manifest = AgentManifest(
                name=persona,
                tool_scope=grant,
                tool_reachable=grant,
                model="",
                skill_scope=[],
                capability_profile=_ADHOC_CHILD_PROFILE,
            )
        # effective_tool_scope, not manifest.tool_scope: an orchestrator persona advertises every
        # always_available tool directly (DIRECT_REGISTER_PROFILES) rather than meeting it in a
        # find_tools listing. The kernel's apply_tool_scope reads the same function, so this stays
        # an identity filter downstream.
        scope = effective_tool_scope(manifest) if manifest is not None else ["*"]
        tools = visible_tool_specs(self._tools_registry.resolve_scope(scope, config=self.config), ctx=self._access)
        # SOFT-2993: on a REHYDRATE the row owns the partition, not the caller's context. Every
        # rehydrate path passes a bare context (``switch_session`` literally builds ``GatewayContext()``;
        # the web turn handler passes only session_id + text), whose ``project_id`` defaults to
        # "default" — so a session that had been FILED into a project silently came back in the
        # default partition after an LRU eviction or a restart, writing memory into and searching the
        # wrong project. That is the durable half of the same bug the live repoint fixes
        # (:meth:`repoint_project`); fixing only the live half would make a move survive until the
        # next eviction. ``get_session_identity`` is the existing read that joins both name strings
        # in one query (the delegate-spawn path already inherits ownership through it). A brand-new
        # session (no row) keeps the context, which is where the owner actually comes from.
        identity = self._state_db.get_session_identity(session_id) if session_id is not None else None
        profile = LocalProfile(
            user_id=identity["user_id"] if identity else ctx.user_id,
            project_id=identity["project_id"] if identity else ctx.project_id,
        )
        agent = ScigentAgent(
            config=self.config,
            router=self._router,
            profile=profile,
            active_agent_id=persona,
            # SOFT-2378/2464: restore the delegate's brief (else it defaults to "" and the woken child
            # loses its task framing). None for non-delegate / legacy rows leaves the default.
            system_prompt_extras=(runtime.get("brief") if runtime is not None else None),
            # Pass the RESOLVED manifest rather than letting ScigentAgent re-derive it from the id
            # (``agent.py:447`` = ``agent_manifest or registry.get(active_agent_id)``). For a registered
            # persona this is a no-op — both sides read the same process singleton, so it is the identical
            # object. For a bounded delegate it is load-bearing: re-deriving an unregistered id yields
            # ``None``, and ``_reachable_lookup(None, …)`` is a FULL-REGISTRY PASSTHROUGH
            # (``agent.py:309-312``) — strictly worse than the ``scigent_host`` fallback this fix removes.
            agent_manifest=manifest,
            tools=tools,
            known_skills=self._known_skills,
            known_agents=self._known_agents,
            session_id=session_id,
            spawn_kind=spawn_kind,
            initial_runtime_controls=ctx.initial_runtime_controls,
            reopen_closed_session=False,
        )
        # SOFT-2464: give the agent an opaque back-reference to its owning gateway so a worker-initiated
        # ``delegate_task`` can thread it through ``parent_ctx`` and the finished/parked child can be
        # retained in this gateway's LRU (no gateway singleton — each adapter builds its own — so the
        # instance must be carried, not re-resolved). spawn.py treats this as ``Any`` and never imports
        # the gateway, keeping the delegation module import-cycle-free.
        agent._gateway = self  # type: ignore[attr-defined]
        coordinator = self._ingress_for(agent.session_id)
        agent._ingress_coordinator = coordinator  # type: ignore[attr-defined]
        # SOFT-2378/2464 (durable): restore the attribute-injected runtime fields (the brief rode the
        # constructor; the tool grant rode the manifest). None/absent runtime leaves the host defaults.
        if runtime is not None:
            if "bg_review_enabled" in runtime:
                agent.bg_review_enabled = bool(runtime["bg_review_enabled"])
            agent._worker_model_override = runtime.get("worker_model_override")  # type: ignore[attr-defined]
            cap = runtime.get("child_iteration_cap")
            if cap is not None:
                try:
                    agent._child_iteration_cap = int(cap)  # type: ignore[attr-defined]
                except (TypeError, ValueError):
                    # Same doctrine as ``_parse_delegate_runtime``'s unparseable-blob branch and as
                    # ``_supplied_grant`` above: a durable field this build cannot interpret DEGRADES the
                    # restore, it does not make the session unbuildable. An uncaught ``int('abc')`` here
                    # is a ``ValueError`` out of ``get_or_create_agent`` — i.e. out of every door that
                    # rebuilds this delegate, ``resume_delegation`` included — and since the blob is
                    # durable it raises identically on every retry, which is how a child becomes
                    # permanently un-resumable over a bookkeeping integer. Falling back to
                    # ``config.max_iterations`` cannot widen authority: the cap bounds iterations, not
                    # tools, and the un-restored default is the same one an unblobbed delegate gets.
                    logger.warning(
                        "delegate %s carries an uninterpretable child_iteration_cap %r — restoring with the "
                        "configured default",
                        session_id,
                        cap,
                    )
        self._code_dev_bind(agent.session_id, row=row, new_root_dir=new_root_dir)
        return agent

    # ---------- code-dev sessions (plan I6) ----------

    def _code_dev_root_dir(
        self, ctx: GatewayContext, *, session_id: str | None, manifest: AgentManifest | None
    ) -> ActiveDir | None:
        """The validated directory of a NEW code-dev root, else ``None``. Refuses (``ActiveDirError``)
        a code-dev root without one, a directory on any other persona or on a resume, and a store
        that cannot persist it, all before the session row exists."""
        from scigent.code_dev import integration as cdi

        if session_id is not None:
            if ctx.active_dir is not None:
                raise cdi.ActiveDirError(
                    cdi.ACTIVE_DIR_UNEXPECTED, "active_dir is valid only when creating a new session"
                )
            return None
        if not cdi.is_code_dev_manifest(manifest):
            if ctx.active_dir is not None:
                raise cdi.ActiveDirError(cdi.ACTIVE_DIR_UNEXPECTED, "Only a code session takes a directory.")
            return None
        active_dir = cdi.validate_root_dir(ctx.active_dir)
        if not cdi.can_persist(self._state_db):
            raise cdi.ActiveDirError(cdi.ACTIVE_DIR_NOT_SAVED, "This install cannot store session directories yet.")
        return active_dir

    def _code_dev_bind(self, session_id: str, *, row: Mapping[str, Any] | None, new_root_dir: ActiveDir | None) -> None:
        """Persist a new root's directory, then attach a code session to the runtime (refcount only)."""
        from scigent.code_dev import integration as cdi

        if new_root_dir is not None:
            cdi.persist_root_dir(self._state_db, session_id, new_root_dir)
            cdi.attach(session_id, new_root_dir, config=self.config)
        elif row is not None:
            cdi.attach_row(session_id, row, config=self.config)

    @staticmethod
    def _code_dev_detach(session_id: str | None) -> None:
        """Lifecycle hook -> drop the session's hold on its code-dev daemon group. Never raises."""
        from scigent.code_dev import integration as cdi

        cdi.detach(session_id)

    def set_active_dir(self, session_id: str, path: str) -> str:
        """User-driven change of a code session's directory; returns the stored logical path.

        Refused mid-turn (``SessionBusyError``: the turn lock is taken non-blocking, and live ingress
        counts as busy), on a session that is not a code session and for an unusable directory
        (``ActiveDirError``). A ``cd`` by the model goes through ``change_directory`` instead."""
        from scigent.code_dev import integration as cdi

        row = self._state_db.get_session(session_id)
        if row is None:
            raise SessionNotFoundError(session_id)
        if cdi.row_active_dir(row) is None:
            raise cdi.ActiveDirError(cdi.ACTIVE_DIR_UNEXPECTED, "Only a code session has a directory.")
        new_dir = cdi.validate_root_dir(path)
        lock = self.lock_for(session_id)
        if not lock.acquire(blocking=False):
            raise SessionBusyError(session_id)
        try:
            if self.has_active_ingress(session_id):
                raise SessionBusyError(session_id)
            cdi.move_session(self._state_db, session_id, new_dir, config=self.config)
        finally:
            lock.release()
        return new_dir.logical

    def _supplied_grant(self, grant: list[str], *, persona: str, session_id: str | None) -> list[str]:
        """Narrow a RESTORED delegate tool grant to the names something in this build actually supplies.

        SOFT-2378 persists an ad-hoc delegate's grant so a cold resume gets its specialist back instead
        of the fail-closed empty set. The grant is durable and the build is not: a tool dropped in a
        later release leaves a row naming something the registry no longer ships, and
        ``ScigentAgent.__init__`` answers an unsatisfiable ``tool_scope`` with
        :class:`CapabilityDeclarationError` — the right answer for a persona's YAML, where a name
        backed by nothing is an authoring defect that must not ship. It is the wrong answer here.
        Nobody authored this list; it is a snapshot of what a session HELD, and the exception comes out
        of every door that rebuilds the session — ``resume_delegation``'s ``get_or_create_agent``
        included. Because the blob is durable the failure is deterministic, so the row stays
        ``interrupted``, the host is told only that the call errored, and it retries the same verb
        forever. (Reproduced with a delegate whose persisted grant named a tool removed a release
        earlier: every ``resume_delegation`` answered ``CapabilityDeclarationError``.)

        Dropping the unsupplied names is the fail-closed direction, and it is this module's existing
        doctrine rather than a new one: ``_parse_delegate_runtime`` already answers a blob it cannot
        interpret with ``None`` — "restore with the bounded empty grant" — instead of raising, and
        ``_bounded_delegate_manifest`` says outright that empty ⊆ any real grant is the safe way to be
        wrong. A name nothing supplies confers nothing in any case: ``apply_scope`` drops it silently at
        tool-selection time, so this changes what the session CAN BE BUILT AS, never what it can reach.
        The narrowing can only shrink the grant — there is no branch here that adds a name — and a
        grant narrowed to nothing is the empty containment set, an already-supported state.

        Deliberately NOT solved at a write door instead — by refusing to resume a delegate whose grant
        no longer resolves. That would need a second copy of this decision, which could drift from the
        restore it is predicting, and it would answer a recoverable environment fact by withholding the
        whole session. The defect is never "this session was made the wrong way", it is "a durable
        grant outlived a tool".

        ``unsatisfied_declarations`` is the SAME function ``ScigentAgent.__init__`` will apply to the
        manifest built from the return value, so what survives here provably satisfies it and no
        construction can raise on a name this dropped. It is fed registry MEMBERSHIP (never
        ``resolve_scope``, which applies the credentials gate — a credentialed tool on a deployment
        without credentials is shipped-but-gated, axis 2 of that function's docstring, and must NOT be
        stripped from a durable grant that will be valid again the moment the credentials are present).
        ``supplied_tool_names`` is deliberately left empty: on this path every tool the agent is
        constructed with comes from ``resolve_scope`` over this very grant, so the supplied set is a
        subset of membership and could not credit a name membership does not. The manifest is passed as
        a structural stand-in exposing exactly the three attributes the function reads — its own
        docstring sanctions that — rather than building a throwaway ``AgentManifest`` whose fields would
        then be a second, driftable copy of the real one built by the caller.
        """
        from scigent.agents.capability_policy import unsatisfied_declarations

        unsupplied = set(
            unsatisfied_declarations(
                SimpleNamespace(name=persona, tool_scope=grant, capability_profile=_ADHOC_CHILD_PROFILE),  # type: ignore[arg-type]
                shipped_tool_names=frozenset(spec.name for spec in self._tools_registry.list_all()),
            )
        )
        if not unsupplied:
            return grant
        # WARNING, not debug: this is a permanent capability downgrade for that session (the same
        # standing ``_effective_persona``'s bounded-restore warning is written at), and the operator
        # question it answers — "why did this specialist come back without its tool" — has no other
        # signal, since apply_scope drops the name silently from here on.
        logger.warning(
            "delegate %s holds a persisted tool grant naming tools this build does not supply: %s — "
            "restoring the remainder so the session stays resumable",
            session_id,
            sorted(unsupplied),
        )
        return [name for name in grant if name not in unsupplied]

    def _insert(self, agent: ScigentAgent) -> None:
        """Register an agent in the LRU cache, evicting the lowest-priority session past the cap.

        Eviction is a PRIORITY LRU (not plain LRU): a delegated child (``spawn_kind == 'delegate'``)
        always ranks below a parent/root, so the victim is the oldest delegate if any is resident,
        and only the oldest non-delegate when no delegate can be shed. A delegated worker is a
        subordinate of some parent turn — evicting the parent to keep a child warm would strand the
        conversation the user is actually driving, so children are shed first regardless of recency.

        Delivery of a background run's terminal event is independent of LRU residency now that
        the supervisor polls globally — an evicted session's ``_pending`` queue rebuilds on its
        next ``run_turn`` (get_or_create_agent → _insert). So evicting a child early is safe.

        SOFT-2464: guarded by ``_agents_lock`` (RLock) since retained delegates now insert from worker
        threads that don't hold this session's ``lock_for``.
        """
        coordinator = getattr(agent, "_ingress_coordinator", None)
        if coordinator is None:
            coordinator = self._ingress_for(agent.session_id)
            agent._ingress_coordinator = coordinator  # type: ignore[attr-defined]
        with self._agents_lock:
            self._agents[agent.session_id] = agent
            pending_queue = getattr(agent, "_pending_queue", None)
            if pending_queue is not None:
                coordinator.bind_queue(pending_queue)
        self._evict_over_capacity(protect=agent.session_id)

    def _evict_over_capacity(self, *, protect: str) -> None:
        evicted: ScigentAgent | None = None
        with self._agents_lock:
            if len(self._agents) > getattr(self.config, "max_resident_agents", _MAX_SESSIONS):
                evicted_sid = self._pick_eviction_victim(protect=protect)
                evicted = self._agents.pop(evicted_sid)
                coordinator = getattr(evicted, "_ingress_coordinator", None)
                pending_queue = getattr(evicted, "_pending_queue", None)
                if coordinator is not None and pending_queue is not None:
                    coordinator.unbind_queue(pending_queue)
        if evicted is not None:
            self._on_evict(evicted)

    def _remove_exact_resident(self, agent: ScigentAgent, *, discard_pending: bool) -> bool:
        """Remove only ``agent`` and identity-unbind only its queue. Caller need not hold locks."""
        with self._agents_lock:
            if self._agents.get(agent.session_id) is not agent:
                return False
            self._agents.pop(agent.session_id)
            coordinator = getattr(agent, "_ingress_coordinator", None)
            if coordinator is not None:
                pending_queue = getattr(agent, "_pending_queue", None)
                if pending_queue is not None:
                    coordinator.unbind_queue(pending_queue, discard_pending=discard_pending)
                elif discard_pending:
                    coordinator.discard_pending()
            return True

    def _commit_cold_resolution(
        self,
        agent: ScigentAgent,
        session_id: str,
        lifecycle_token: SessionLifecycleToken,
    ) -> ScigentAgent:
        """Publish and heal one cold replacement as an epoch-authorized durable commit."""
        coordinator = getattr(agent, "_ingress_coordinator", None)
        if coordinator is None:
            coordinator = self._ingress_for(session_id)
            agent._ingress_coordinator = coordinator  # type: ignore[attr-defined]
        reopen_gate = self._reopen_gate_for(session_id)
        with reopen_gate:
            if not self.is_lifecycle_token_current(lifecycle_token):
                raise _LifecycleInvalidated(session_id)
            with self._agents_lock:
                self._agents[session_id] = agent
                pending_queue = getattr(agent, "_pending_queue", None)
                if pending_queue is not None:
                    coordinator.bind_queue(pending_queue)
            try:
                self._state_db.resume_session(session_id)
            except Exception:
                self._remove_exact_resident(agent, discard_pending=True)
                raise
        # LRU close/extract is deliberately outside ``reopen_gate``; only the bounded publication
        # and indexed lifecycle UPDATE participate in the force ordering.
        self._evict_over_capacity(protect=session_id)
        return agent

    def _pick_eviction_victim(self, *, protect: str) -> str:
        """Choose which resident session to evict: the oldest DELEGATE if one is resident, else the
        oldest session outright. ``protect`` (the just-inserted session) is never the victim. The LRU
        is insertion-ordered oldest→newest, so the first match walking forward is the oldest of its
        class. Caller holds ``_agents_lock``."""
        oldest_fallback: str | None = None
        for sid, resident in self._agents.items():
            if sid == protect:
                continue
            if getattr(resident, "spawn_kind", None) == "delegate":
                return sid  # oldest delegate — always lower priority than a parent/root
            if oldest_fallback is None:
                oldest_fallback = sid  # oldest non-delegate, used only if no delegate is resident
        # ``protect`` is the sole non-delegate and no delegate exists. Under the cap-exceeded
        # precondition another resident must exist, so ``oldest_fallback`` is always set here;
        # the raise fails fast if that invariant ever changes (rather than evicting ``protect``).
        if oldest_fallback is not None:
            return oldest_fallback
        raise AssertionError("unreachable — cap invariant violated")

    def retain_completed_delegate(self, agent: ScigentAgent) -> None:
        """SOFT-2464: keep a FINISHED-or-PARKED delegate in the LRU so a later background wake
        (``inject_child_turn(child_sid)`` → ``get_or_create_agent`` LRU-hot branch) serves the SAME agent
        object, preserving the ephemeral runtime state (``_system_prompt_extras`` brief,
        ``bg_review_enabled=False``, ``_worker_model_override``, ``_child_iteration_cap``) that a cold
        rehydrate would otherwise have to restore from the DB. Load-bearing for a PENDING child, which
        MUST survive to be reawakened. Called from the delegate's own worker thread (``_run_one_brief``)
        via the gateway ref threaded through ``parent_ctx``.

        A delegate's completion/review tail runs after ``run_conversation`` has left the in-flight
        registry and holds no turn lock. A project move can therefore finish before this retain; if
        the row moved, inserting the old object would resurrect its stale partition after
        ``repoint_project`` had already skipped it. The row comparison and insert MUST share
        ``lock_for``: an unlocked check-then-insert only moves that TOCTOU window. Under the lock,
        retain either finishes first (the move then sees and repoints the resident child) or finishes
        second (the row mismatch drops it, so the next serve cold-rehydrates from the moved row).

        The blocking acquire is safe because this worker holds no other gateway lock, and its
        ``lock_for`` → ``_agents_lock`` order matches the move path. Dropping a stale PENDING object's
        ephemeral runtime state is acceptable: ``_persist_delegate_runtime`` makes its cold restore
        fail-closed-complete rather than continue with excess authority.
        """
        with self.lock_for(agent.session_id):
            row = self._state_db.get_session(agent.session_id)
            if row is not None and int(row["project_id"]) != agent.profile.project_id_int:
                return
            self._insert(agent)

    @contextmanager
    def lock_project_lifecycle(self, project_id_int: int) -> Iterator[None]:
        """Hold one project's blocking, process-local lifecycle lock for the block.

        Current route order is always ``project lifecycle -> session lock(s) -> _agents_lock``.
        The registry mutex below only protects the lock/refcount pair: it is released before the
        potentially blocking acquire and is not reacquired until the lifecycle work and lock release
        have both finished. Counting a waiter before it blocks prevents the last owner from deleting
        the entry and a later caller from creating a different lock for the same project.

        Known non-serialized edge: MOVE(A -> B) takes B's lifecycle lock, not A's. A concurrent
        DELETE(A) can therefore snapshot after the durable move but before the live publish and have
        :meth:`repoint_partition` race the mover's own pure-store apply without holding that mover's
        session lock. Both plans move the agent away from deleted A, so no dead id survives, but a
        torn mix of target id/write-policy/snapshot can exist transiently. Closing that pre-existing
        edge requires ordered two-project acquisition and is intentionally a follow-up; callers must
        not take the source lifecycle lock ad hoc and create an unproved lock order here.
        """
        with self._project_lifecycle_registry_lock:
            entry = self._project_lifecycle_locks.get(project_id_int)
            if entry is None:
                lifecycle_lock = threading.RLock()
                references = 0
            else:
                lifecycle_lock, references = entry
            self._project_lifecycle_locks[project_id_int] = (lifecycle_lock, references + 1)

        acquired = False
        try:
            lifecycle_lock.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                lifecycle_lock.release()
            with self._project_lifecycle_registry_lock:
                registered_lock, references = self._project_lifecycle_locks[project_id_int]
                if registered_lock is not lifecycle_lock:
                    raise RuntimeError("project lifecycle lock registry identity changed while referenced")
                if references == 1:
                    del self._project_lifecycle_locks[project_id_int]
                else:
                    self._project_lifecycle_locks[project_id_int] = (lifecycle_lock, references - 1)

    @contextmanager
    def lock_sessions(self, session_ids: Iterable[str]) -> Iterator[None]:
        """Hold every named session's turn lock for the block, or none of them.

        Each :meth:`lock_for` is acquired NON-BLOCKING and :class:`SessionBusyError` names the first
        busy one, with everything already taken released — so a caller can make "the whole set is
        quiescent" a precondition of a write instead of discovering a busy member halfway through.
        Non-blocking is also what keeps the multi-acquire deadlock-free: a thread holding one of these
        locks and waiting on another cannot stall this one, because this one never waits.

        SOFT-2993's project move is the original caller: it locks the moved session's whole delegate
        tree (``StateDB.delegate_tree_ids``) BEFORE writing the rows. SOFT-3147 added
        ``DELETE /v1/projects/{id}``, which locks every session IN the project
        (``StateDB.session_ids_in_project``) before the delete for the same reason. (The project
        RENAME locked too, until the identity/label split left it with nothing to protect — see
        ``update_project_route``.) These locks cover turn-driven work;
        the route's in-flight registry check inside them covers background runs that hold no turn
        lock, and :meth:`retain_completed_delegate` takes the same lock to cover the unregistered
        completion tail. Together they make a busy member a 409 with nothing written and prevent a
        stale warm delegate from crossing the move.
        """
        held: list[threading.RLock] = []
        try:
            for sid in session_ids:
                lock = self.lock_for(sid)
                if not lock.acquire(blocking=False):
                    raise SessionBusyError(sid)
                held.append(lock)
            yield
        finally:
            for lock in held:
                lock.release()

    def repoint_project(self, session_ids: Sequence[str], *, project_id: str, project_id_int: int) -> int:
        """SOFT-2993: point live agents at a different project partition. One in-process caller:

        * ``SessionHost.update_session`` (``scigent/session_host/host.py``) — the MOVE. Both halves
          change: a session's whole delegate subtree goes to another project (new name, new id).

        The DELETE caller (SOFT-3147: repoint every session of a doomed project onto ``default``
        BEFORE the row goes) left with the web platform. ``scigent projects delete`` runs in its own
        process and cannot reach a running desktop's resident agents; it tells the user to close the
        app first.

        The RENAME is deliberately NOT a caller, though it nearly
        became one: an intermediate step of SOFT-3147 had it repoint, because the project NAME was
        then user-editable AND load-bearing. The identity/label split made ``projects.name``
        immutable and put the editable label in ``projects.display_name``, so a rename changes
        nothing any resident agent holds and a rename rebuilds nothing.

        ``project_id`` is ALWAYS the project's IDENTITY (``projects.name``), never its
        ``display_name``: it is interpolated into ``config.project_dir`` for the write-policy roots
        and the project memory card, and it is half the key of the process-wide ``resolve_ids`` memo.
        Handing this a label would point live agents at a directory that does not exist and poison
        the memo under a name that resolves to nothing.

        ``session_ids`` is the membership the DB owns — ``move_session_to_project``'s ``moved`` list
        (root first) for the move, ``session_ids_in_project`` for the delete, which covers its
        delegate children by construction since a child's row is in the project too.
        Returns how many of them were RESIDENT and got repointed; ids
        that aren't in the LRU are skipped, which is not a failure: a cold rehydrate reads the
        (already-updated) sessions row and builds the right partition by construction. This verb only
        fixes what is already in memory, where a row read would not be consulted again until the
        agent is rebuilt.

        **Membership comes from the DB write, not from a walk here.** The earlier version bailed out
        with ``0`` when the moved session itself wasn't resident, and re-derived descendants with a
        per-session ``session_has_ancestor`` chain walk. Both were wrong once the durable write
        started moving the subtree's rows: filing a session you don't have open is the NORMAL case (a
        background wake rehydrates a child on its own via ``inject_child_turn``), so a cold parent with an
        awake child moved both rows and left the child's live agent writing memory and findings into
        the OLD project. Reading ``moved`` makes the live set exactly the written set by construction
        — and costs no queries at all.

        **All or nothing across agents.** Every target's new state is BUILT first (DB reads, can
        raise, changes nothing) and only then assigned to all of them (pure field stores, cannot
        raise). A throw part-way through a loop of ``ScigentAgent.repoint_project`` calls would leave the
        tree straddling two partitions — the split-brain this exists to prevent — with no way for the
        caller to tell which agents had already switched.

        **Callers MUST hold every named session's turn lock** (both web routes do, via
        :meth:`lock_sessions`, around the row write). Swapping a memory snapshot or write policy
        underneath a running turn is the same split-brain in miniature.

        **Partition-cache invalidation is the DB layer's job, not this verb's**, and which caller
        needs it follows from which side of the key it changes. ``scigent.resolve_ids``'s
        ``_PARTITION_IDS`` memo maps ``(user name, project name) → (user id, project id)``:

        * a MOVE changes neither side of any entry — it re-files a session between two projects that
          both keep their names and ids — so there is nothing to invalidate;
        * a DELETE retires the VALUE (the memoized project id no longer exists), so it must drop the
          affected entry or a later name lookup returns an id for a project that is gone.

        A RENAME used to retire the KEY as well, and no longer does anything at all here: since the
        identity/label split, ``projects.name`` is IMMUTABLE (an opaque 6-hex id for new projects,
        ``'default'`` for the reserved default, a grandfathered human name for anything older) and a
        rename writes only ``projects.display_name``. The memo is keyed on the identity, so neither
        side of any entry moves — and for exactly the same reason ``PATCH /v1/projects/{id}`` no
        longer calls this verb at all. It has TWO callers now, the move and the delete.

        The delete's invalidation lives inside ``StateDB.delete_project``, beside the write that
        makes the memo wrong, rather than here — this verb is only ever reached for the RESIDENT
        subset, and the memo is process-wide and consulted by paths that have no agent at all.

        Structural read of ``_agents`` under ``_agents_lock`` like every other LRU access; no I/O
        beyond one memory-snapshot read per agent.
        """
        with self._agents_lock:
            resident = dict(self._agents)
        targets = [resident[sid] for sid in session_ids if sid in resident]
        planned = [(agent, agent.plan_repoint_project(project_id, project_id_int)) for agent in targets]
        for agent, plan in planned:
            agent.apply_repoint_project(plan)
        return len(targets)

    def repoint_partition(self, stale_project_id_int: int, *, project_id: str, project_id_int: int) -> int:
        """Repoint every RESIDENT agent still holding ``stale_project_id_int``, whoever it is.

        The membership-free companion to :meth:`repoint_project`. The current DELETE and MOVE-into
        routes serialize their full durable + live sections on the target lifecycle lock, so a late
        arrival cannot now cross DELETE's membership snapshot. This scan remains defense in depth
        for future filing paths that do not cooperate with that lifecycle contract: asking "who is
        holding the dead partition" instead of trusting an earlier DB membership snapshot repairs
        any resident the primary repoint did not name (SOFT-3155).

        Returns how many agents were repointed — normally ZERO, because :meth:`repoint_project`
        already fixed everyone the snapshot knew about. A non-zero return means the race really
        happened.

        Deliberately NOT a replacement for :meth:`repoint_project`: that one runs BEFORE the durable
        delete, so there is no window in which a live agent names a project that no longer exists.
        This one can only run after (the partition it hunts for is defined by the delete), which is
        exactly why it is a backstop and not the primary mechanism.
        """
        with self._agents_lock:
            resident = list(self._agents.values())
        targets = [a for a in resident if a.profile.project_id_int == stale_project_id_int]
        if not targets:
            return 0
        # Same all-or-nothing shape as `repoint_project`: build every new state first (DB reads,
        # can raise, changes nothing), then assign (pure field stores, cannot raise).
        planned = [(agent, agent.plan_repoint_project(project_id, project_id_int)) for agent in targets]
        for agent, plan in planned:
            agent.apply_repoint_project(plan)
        logger.info(
            "repoint_partition: %d resident agent(s) still held deleted project %s — repointed to %s",
            len(targets),
            stale_project_id_int,
            project_id_int,
        )
        return len(targets)

    # -- wave 2: persistent host processes (plan 1.6 / 1.8, WAVE2 §5.A) -------------------------

    def _wire_worker_processes(self, owner_generation: Any) -> None:
        """Boot wiring for persistent CLI processes. Flags off (the default): nothing happens --
        no manager, no thread, no DB call.

        Under ``SCIGENT_PERSISTENT_SESSIONS`` or a fan-out mode: kill the CLI trees a dead server
        generation left behind (``worker_processes``, create_time-checked) and record this
        generation's processes. Nothing is resumed here (Q-8: only a user resume reattaches)."""
        cfg = self.config
        if not (getattr(cfg, "persistent_sessions", False) or getattr(cfg, "fanout_mode", "legacy") != "legacy"):
            return
        from scigent.model.providers import worker_process as wp

        try:
            killed = wp.reconcile_orphaned_worker_processes(self._state_db, owner_generation=str(owner_generation))
            if killed:
                logger.info("worker_processes boot reconcile: killed %d orphaned CLI process tree(s)", killed)
        except Exception:  # noqa: BLE001 - bookkeeping must never block boot
            logger.warning("worker_processes boot reconcile failed", exc_info=True)
        wp.install_process_recorder(
            wp.StateDBProcessRecorder(self._state_db, owner_generation=str(owner_generation), kind="host")
        )

    @staticmethod
    def _release_live_session(session_id: str | None, *, if_idle_only: bool = False) -> None:
        """Lifecycle hook -> the session's persistent CLI process. A no-op when no live-process
        manager exists (flags off); never raises. ``if_idle_only`` (cache eviction): keep a host
        whose in-host (Q-11) background children are still live."""
        if not session_id:
            return
        from scigent.model.providers.worker_process import release_live_session

        if if_idle_only:
            release_live_session(session_id, if_idle_only=True)
        else:
            release_live_session(session_id)

    @staticmethod
    def _soft_stop_host_inflight(session_id: str) -> bool:
        """MD-1: gracefully end a host's in-flight one-shot model call. Never raises."""
        from scigent.model import inflight

        try:
            return inflight.soft_stop_inflight(session_id)
        except Exception:  # noqa: BLE001 - a stop must never fail on the inflight hook
            logger.warning("inflight abort failed for session=%s", session_id, exc_info=True)
            return False

    @staticmethod
    def _interrupt_live_session(session_id: str) -> bool:
        from scigent.model.providers.worker_process import current_manager

        mgr = current_manager()
        if mgr is None:
            return False
        try:
            return mgr.interrupt(session_id)
        except Exception:  # noqa: BLE001 - a stop must never fail on the live-process hook
            logger.warning("live-session interrupt failed for session=%s", session_id, exc_info=True)
            return False

    def _worker_live_sessions(self) -> Any | None:
        """The worker provider's persistent-session manager (X1: through the provider contract,
        ``ProviderClient.live_session_manager``), or ``None`` when the provider has none."""
        try:
            provider, _model = self._router.resolve("worker")
        except Exception:  # noqa: BLE001 - a router double without resolve(): no live sessions
            return None
        hook = getattr(provider, "live_session_manager", None)
        return hook() if callable(hook) else None

    def _offer_user_resume(self, session_id: str, agent: Any, run_stack: ExitStack | None = None) -> None:
        """Q-8: a USER turn on a session rebuilt after a restart may reattach its CLI session
        (``--resume``) instead of reseeding, when ``SCIGENT_SESSION_RESUME_AFTER_RESTART`` and
        ``SCIGENT_PERSISTENT_SESSIONS`` are on. The provider runs the integrity check."""
        cfg = self.config
        if not (getattr(cfg, "persistent_sessions", False) and getattr(cfg, "session_resume_after_restart", False)):
            return
        contract = getattr(agent, "_worker_contract", None)
        if not getattr(contract, "supports_session_resume", False) or getattr(agent, "_worker_session_live", True):
            return
        sdk_sid = getattr(agent, "_worker_sdk_session_id", None)
        if not sdk_sid:
            return
        wp = self._worker_live_sessions()
        if wp is None:
            return
        mgr = wp.current_manager()
        if mgr is not None and mgr.get(session_id) is not None:
            return
        wp.offer_user_resume(session_id, str(sdk_sid))
        # Q-8: the offer is good for THIS user turn only. If the turn's first send never takes it
        # (a text-only hand-back, an error before the send), a much later send (e.g. a compression
        # reseed) must not reattach the pre-restart transcript and drop the compressed context.
        if run_stack is not None:
            run_stack.callback(wp.take_user_resume, session_id)

    def _fanout_turn_epilogue(self, session_id: str | None) -> None:
        """End of ``run_turn`` (WAVE2 §4): deferred fork creation and the Q-11 legacy fallback, under
        ``lock_for``. No supervisor (flags off) -> nothing, not even the lock."""
        if not session_id:
            return
        from scigent.delegation import fanout

        if fanout.current_fanout_supervisor() is None:
            return
        try:
            with self.lock_for(session_id):
                fanout.run_turn_epilogue(session_id)
        except Exception:  # noqa: BLE001 - the epilogue must never fail a completed turn
            logger.warning("fan-out turn epilogue failed for session=%s", session_id, exc_info=True)

    def lock_for(self, session_id: str) -> threading.RLock:
        """Per-session reentrant lock. Serializes user turns with autonomous wake turns (a
        delivery worker's ``inject_child_turn``). Reentrant so a caller already holding the lock can
        call into ``run_turn`` again without deadlocking (e.g. within a single wake thread).
        Used by the web platform's turn handler + activity APIs and by ``run_turn`` itself.
        """
        with self._pending_lock:
            return self._session_locks.setdefault(session_id, threading.RLock())

    def _lifecycle_for_locked(self, session_id: str) -> _SessionLifecycle:
        lifecycle = self._lifecycles.get(session_id)
        if lifecycle is None:
            lifecycle = _SessionLifecycle(
                condition=threading.Condition(self._pending_lock),
                reopen_gate=threading.RLock(),
            )
            self._lifecycles[session_id] = lifecycle
        return lifecycle

    def capture_lifecycle_token(self, session_id: str) -> SessionLifecycleToken:
        """Wait until force admission opens, then capture its current generation."""
        with self._pending_lock:
            lifecycle = self._lifecycle_for_locked(session_id)
            while lifecycle.force_depth > 0:
                lifecycle.condition.wait()
            return SessionLifecycleToken(session_id=session_id, epoch=lifecycle.epoch)

    def _is_lifecycle_token_current_locked(self, token: SessionLifecycleToken) -> bool:
        lifecycle = self._lifecycle_for_locked(token.session_id)
        return lifecycle.force_depth == 0 and lifecycle.epoch == token.epoch

    def is_lifecycle_token_current(self, token: SessionLifecycleToken) -> bool:
        with self._pending_lock:
            return self._is_lifecycle_token_current_locked(token)

    def _reopen_gate_for(self, session_id: str) -> threading.RLock:
        with self._pending_lock:
            return self._lifecycle_for_locked(session_id).reopen_gate

    def _resume_human_session_if_current(self, token: SessionLifecycleToken) -> bool:
        """Clear the force fence/abort only while ``token`` still owns the epoch."""
        from scigent.model.inflight import disarm

        with self._pending_lock:
            if not self._is_lifecycle_token_current_locked(token):
                return False
            disarm(token.session_id)
            self._session_wake_fences.discard(token.session_id)
            failed_outbox_events = self._fenced_child_failover.pop(token.session_id, [])
            if failed_outbox_events:
                self._pending_children[token.session_id].extend(failed_outbox_events)
            return True

    def is_running(self, session_id: str) -> bool:
        """Non-blocking probe: is a turn currently holding this session's lock? (SOFT-1775.)

        The per-session lock IS the in-flight signal — ``run_turn`` acquires it for the turn's
        whole duration. Success of a non-blocking ``acquire`` means no other thread holds it
        (→ release, return False); failure means someone does (→ return True). Inherently
        racy (a turn can start right after a False), which is why busy-mode dispatch only
        steers/queues on True and never holds the lock across the decision.

        NOTE: same-thread re-entry returns False. The lock is an RLock, so a non-blocking
        acquire from the thread that already holds it succeeds (bumps recursion). Callers
        must run off the turn thread. Every current caller does (web request handlers,
        delivery workers, ``sessions`` CLI, ``_flush_outgoing``, ``live_activity``).
        """
        lock = self.lock_for(session_id)
        if lock.acquire(blocking=False):
            lock.release()
            return False
        return True

    def served_session_ids(self) -> list[str]:
        """Every session this process has served a turn for (it holds their per-session locks).

        The usage governor's starting set for steer and park (throttling plan B); callers filter
        with :meth:`is_running`. Cheap: a snapshot of the lock registry's keys."""
        with self._pending_lock:
            return list(self._session_locks)

    def _ingress_for(self, session_id: str) -> SessionIngressCoordinator:
        with self._pending_lock:
            coordinator = self._ingress.get(session_id)
            if coordinator is None:
                coordinator = SessionIngressCoordinator(
                    lambda sid=session_id: self._state_db.unresolved_human_inputs(sid)
                )
                self._ingress[session_id] = coordinator
            return coordinator

    def admit_message(self, session_id: str, typed_text: str, *, consumer_exists: bool) -> MessageAdmission:
        # Capture authority without constructing or reopening anything. The exact resident lookup,
        # queue binding and coordinator admission are one registry-serialized operation, so force pop
        # either follows a real enqueue or wins and leaves an explicit ``None`` queue.
        lifecycle_token = self.capture_lifecycle_token(session_id)
        coordinator = self._ingress_for(session_id)
        with self._agents_lock:
            agent = self._agents.get(session_id)
            queue = agent._pending_queue if agent is not None else None
            admission = coordinator.admit(
                typed_text,
                consumer_exists=consumer_exists,
                queue=queue,
            )
        if admission.disposition != "fresh":
            return admission
        return MessageAdmission(
            disposition="fresh",
            duplicate_of_item_id=admission.duplicate_of_item_id,
            lifecycle_token=lifecycle_token,
        )

    def release_admission(self, session_id: str, typed_text: str) -> bool:
        coordinator = self._ingress.get(session_id)
        return bool(coordinator is not None and coordinator.release_fresh(typed_text))

    def has_active_ingress(self, session_id: str) -> bool:
        coordinator = self._ingress.get(session_id)
        return bool(coordinator is not None and coordinator.has_active())

    def settle_ingress(
        self,
        session_id: str,
        *,
        success: bool,
        publish_terminal: Callable[[], None],
    ) -> bool:
        return self._ingress_for(session_id).settle_and_publish(
            success=success,
            publish_terminal=publish_terminal,
        )

    def _is_pending_delegate(self, session_id: str) -> bool:
        """A (pending-delegate): True iff ``session_id`` is a delegate child parked
        in either background-awaiting state. Best-effort — a DB error reads as "not pending" (the
        safe default: fall back to the normal SUCCESS-skip)."""
        try:
            row = self._state_db.get_session(session_id)
        except Exception:  # noqa: BLE001
            return False
        return bool(row) and row.get("spawn_kind") == "delegate" and row.get("status") in _PARKED_DELEGATE_STATUSES

    def _stopped_wake_refusal(self, session_id: str) -> str | None:
        """The exit reason to refuse this session's wake with, or ``None`` to let the wake proceed.

        SOFT-3152. A stop has four effects, and three of them (cancel the cluster runs, abort the
        in-flight stream, set the cooperative Event) are RAM-scoped and reach only a child with a LIVE
        thread. A delegate parked on either background-awaiting status has already returned — it is
        in neither ``_agents`` nor the stop registry — so a stop aimed at it reached nothing, and a
        job or host-tool wake would then drive a full agent turn against a real model for work the user
        had already cancelled. The durable ``sessions.stop_requested_at`` marker closes that hole.

        Deliberately narrow. Refusal is scoped to DELEGATE rows, because a stop against an ordinary
        host session means "end the turn in flight", not "never run again" — a host is expected to
        take further turns, and reading its marker here would wedge it permanently. And the marker is
        cleared by ``resume_delegation``, so a deliberately resumed child wakes normally.

        Best-effort: a DB error reads as "not stopped" and the wake proceeds. That fails toward
        spending money rather than toward silently dropping a legitimate result, which is the right
        way round — a wrongly-refused wake would strand a parent waiting on a deferred delegate.
        """
        try:
            row = self._state_db.get_session(session_id)
        except Exception:  # noqa: BLE001 — never break a wake on a read failure
            return None
        if not row or row.get("spawn_kind") != "delegate" or not row.get("stop_requested_at"):
            return None
        return "cancelled"

    def _maybe_rearm_delegate_seatbelts(self, session_id: str, agent: ScigentAgent) -> None:
        """SOFT-2644: refresh a delegate's per-invocation wall-clock watchdog on any ``run_turn``.

        Every ``run_turn`` on a delegate session lands here after the WARM/COLD
        ``get_or_create_agent`` — this is the single seam where a warm parked delegate's stale
        ``_child_deadline`` / ``_tree_deadline`` get replaced with a fresh-clock arming, so
        ``_delegation_stop`` can't trip at the loop head before the turn produces work. Covers
        both surfaces uniformly: a headless wake (:meth:`inject_child_turn` child rail from a finished
        background delegate, :meth:`inject_host_tool_turn` from a finished local script)
        AND a user-typed turn to a delegate the user ``/switch``-ed into. Gated on
        ``spawn_kind == 'delegate'`` (a DB row read) so a host session stays unbounded — the
        host-is-never-bounded invariant is the whole reason h6 seatbelts sit on the child side.
        Best-effort: a DB read failure is treated as "not a delegate" (safe default), since the
        alternative — arming a host by accident — would break the invariant."""
        try:
            row = self._state_db.get_session(session_id)
        except Exception:  # noqa: BLE001 — observability must never break a wake
            return
        if not row or row.get("spawn_kind") != "delegate":
            return
        from scigent.delegation.spawn import rearm_delegation_seatbelts

        rearm_delegation_seatbelts(agent)

    def _maybe_escalate_review(self, session_id: str, result: ResultDict | None) -> None:
        """SOFT-2518: escalate a BLOCKING gate outcome from a headless wake turn.

        The CHILD rail only streams when a web
        client is attached (SOFT-3071 gave it a platform hook; it falls back to noop otherwise) — so on
        the headless paths this escalation covers, the transcript still reaches no live client. So a
        terminal-blocking gate outcome (a revisions-exhausted deny, a non-fail-open infra block
        ``truncated`` / ``malformed``, or a rabbit-hole ``budget-hardblock``) that the wake turn
        produced is invisible until the user reopens the session. ``run_turn`` surfaces those on
        ``ResultDict.review_escalations`` (empty on the common path); when non-empty, publish ONE
        ``ReviewEscalatedEvent`` so the idle-notify seam — CLI ``ReplEscalationPush`` panel + web
        ``session.notification`` — renders the outcome live.

        Blocking + unattended ONLY, by construction: the kernel accrues an escalation only for a
        terminal block AND only on an unattended turn (``_audit_worker_call`` gates on
        ``_turn_unattended``), never for advisory-allowed / fail-open / attended outcomes — so an
        advisory nit, or any attended block the user already saw inline, produces nothing here. Called
        from ``_deliver_child`` (child rail) and ``_deliver_host_tool`` (host-tool rail): a delegate child's
        headless wake blocks identically, and ``session_id`` is walked up-lineage by the subscribers so
        the block reaches the parent the user is watching. Best-effort — a publish failure must not
        perturb the wake (the outcome still lives durably in ``tool_audit`` + the messages row)."""
        if result is None or not result.review_escalations:
            return
        try:
            outcomes = tuple(e.outcome for e in result.review_escalations)
            # Name EVERY distinctly-tooled block, not just the first — a turn can terminally block two
            # different tools (tool A revise-ceiling + tool B budget-hardblock), and the tool names are
            # the actionable part. Collapse to one line, deduped-by-tool, so the panel stays terse.
            labels = list(dict.fromkeys(f"{e.tool_name}: {e.outcome}" for e in result.review_escalations))
            head = "; ".join(labels[:2])
            more = f" (+{len(labels) - 2} more)" if len(labels) > 2 else ""
            # Deliberately NOT "Reviewer BLOCKED": ``budget-hardblock`` is the rabbit-hole budget, not
            # the reviewer — a "Reviewer" label would misattribute it. "Blocked on an unattended run"
            # is accurate for every terminal outcome (reviewer + budget).
            summary = f"⚠️ Blocked on an unattended run — {head}{more}"
            REVIEW_ESCALATED.publish(
                ReviewEscalatedEvent(
                    session_id=session_id,
                    severity="blocking",
                    summary=summary,
                    outcomes=outcomes,
                    turn_id=result.turn_id_end,  # per-turn identity so a repeat block isn't deduped away
                )
            )
        except Exception:  # noqa: BLE001 — an escalation is best-effort; never perturb the wake
            logger.exception("review escalation publish failed for session=%s", session_id)

    def _maybe_deliver_pending_delegate(
        self,
        session_id: str,
        result: ResultDict | None,
        *,
        stopped_refusal: bool = False,
    ) -> bool:
        """After a background wake, deliver a parked delegate's terminal outcome to its parent.

        - Not a parked delegate → no delivery here (normal supervisor narration path). Note this is
          NOT the same as "the caller may retire its fold" — see the license below.
        - Still has an in-flight run (the wake turn launched a resubmit / follow-on) → stay parked; a
          later wake re-checks. This is how a resubmit cycle naturally defers delivery.
        - Otherwise the child is truly done: ATOMICALLY claim the parked→terminal flip (single-delivery
          gate, PR #487 review) and publish the deferred ``ChildFinishedEvent`` with the ACTUAL outcome
          (read off the child's latest terminal run, not hardcoded) ONLY if this worker won the claim, so
          concurrent delivery workers can't double-publish the parent fold.

        ``True`` means a stopped-refusal caller may retire its current durable fold, and it is granted
        for exactly three reasons: there is nothing to hand off (no row, not a delegate, no parent),
        the child is ALREADY GENUINELY TERMINAL (``_TERMINAL_DELEGATE_STATUSES`` — its outcome was
        delivered, so the fold is spent), or this refusal concluded the parked child through the
        terminal CAS (won or lost to a concurrent worker). ``False`` preserves the fold for retry.

        Everything else preserves, and the polarity is the point (SOFT-3576 merge gate 2). "Not
        parked" is NOT "finished": ``interrupted`` is the exactly-one resumable status, and
        ``stop_delegation`` writes the durable stop marker for a LIVE child too, so stopping a
        delegate mid-turn lands it ``interrupted`` with its background run still terminal-undelivered.
        Retiring there destroyed the outcome outright — no narration, no hand-off, and the row gone
        from ``list_terminal_undelivered_local_script_runs()``, the only thing that would ever hand it
        to a resumed child. Preserving restores the pre-SOFT-3152 loop-until-resume. A preserved
        local-script row is recovered two ways: ``run_turn`` re-reads
        ``list_terminal_undelivered_local_script_runs`` at compose time, so the very next turn the
        session takes folds the row in; the local supervisor additionally re-publishes undelivered
        terminal rows from ``_reconcile`` at start.

        This fails toward BOUNDED republish rather than toward loss, which is the
        direction this repo's duplicate-over-loss invariant wants.

        The shapes that do not self-clear are ``interrupted`` never resumed and ``ended``: those
        re-emit until something resumes the session, which is the accepted cost of not deleting an
        un-narrated outcome (``ended`` is explicitly "a process stopped serving this row", not "the
        session is over"). ``active`` and ``awaiting_late_return`` DO converge on their own — each
        stamps its own terminal outcome, after which this gate sees a terminal status and retires.
        Best-effort: never raises into the delivery worker."""
        try:
            row = self._state_db.get_session(session_id)
            parent = (row or {}).get("parent_session_id")
            if not row or row.get("spawn_kind") != "delegate" or not parent:
                # Nothing to hand off: no row, not a delegate, or no ancestor to deliver to (a
                # delegate should always have a parent). The fold has no owner — retire it.
                return True
            if row.get("status") not in _PARKED_DELEGATE_STATUSES:
                # Not parked. Retire ONLY for a genuinely terminal child; a live or resumable one
                # (interrupted / active / awaiting_late_return / ended) keeps its fold.
                return row.get("status") in _TERMINAL_DELEGATE_STATUSES
            runtime = _parse_delegate_runtime(row) or {}
            if stopped_refusal:
                if self._state_db.has_inflight_background_run(session_id):
                    return True  # a later terminal event owns the stopped hand-off retry
            elif self._state_db.has_outstanding_background_delivery(session_id):
                return False  # another venue still runs or owes its own fold — stay parked
            text = (result or {}).get("text", "") if isinstance(result, dict) else getattr(result, "text", "")
            local_final = self._state_db.latest_terminal_local_script_run(session_id)
            venue_outcomes = [outcome for outcome in (local_final,) if outcome is not None]
            job_ok = bool(venue_outcomes) and all(
                outcome.get("result_state") == "SUCCESS"
                if "result_state" in outcome
                else outcome.get("status") == "succeeded"
                for outcome in venue_outcomes
            )
            failed_outcome = next(
                (
                    outcome
                    for outcome in venue_outcomes
                    if (
                        outcome.get("result_state") != "SUCCESS"
                        if "result_state" in outcome
                        else outcome.get("status") != "succeeded"
                    )
                ),
                None,
            )
            job_err = (
                None
                if job_ok
                else (failed_outcome or {}).get("error")
                or (
                    f"background run ended {(failed_outcome or {}).get('result_state') or (failed_outcome or {}).get('status')}"
                    if failed_outcome
                    else "background run outcome unknown"
                )
            )
            # SOFT-2616: the outcome comes from the WAKE TURN as well as the job. This path previously
            # derived everything from the background run's ``result_state`` and never read
            # ``result.exit_reason`` — so a child whose wake turn was STOPPED at the loop head for brief
            # governance was written ``status='completed', exit_reason='completion'``.
            #
            # The scope of that gap, stated precisely: a PARKED child's wake-turn stop reached no row.
            # Foreground, fan-out and background stops already landed correctly, because
            # ``_run_one_brief`` calls ``_stamp_and_retain_after_run`` unconditionally and that stamps
            # ``status=terminal_status(exit_reason)`` for a non-parked child (``spawn.py``). A parked
            # child is stamped ``awaiting_background`` instead, and THIS path is the only one that later
            # flips it terminal — so it is the only place a parked child's stop could ever be recorded.
            #
            # The job succeeding and the turn being refused are independent facts; the refusal is the
            # stronger one and wins, because the job's output was produced under a brief that no longer
            # governs. (Resumability is unaffected either way: ``resume_delegation`` requires
            # ``status == 'interrupted'`` exactly, so ``error`` and ``completed`` are equally ineligible.)
            turn_reason = (
                (result or {}).get("exit_reason") if isinstance(result, dict) else getattr(result, "exit_reason", None)
            )
            turn_status = terminal_status(turn_reason)
            turn_refused = turn_status in {"error", "stopped"}
            # SOFT-3152: a USER STOP is its own outcome and outranks both the job and the turn. It is
            # NOT covered by `turn_refused` above: SOFT-3161's `stopped` bucket is scoped to the
            # RETRIEVABLE reasons (legacy rows only), while `cancelled` /
            # `interrupted_by_user` still bucket `completed` with `delivered_ok=False`. Without this
            # arm a stopped parked child lands as `child_background_failed` — because stopping it
            # cancels its runs, and a CANCELLED run is simply "not SUCCESS" to the job test above —
            # which blames the run for something the user did.
            stopped_reason = turn_reason if is_stopped_exit_reason(turn_reason) else None
            if stopped_reason is not None:
                # `delivered_ok` is the MERIT facet and is False for every stopped reason: the child
                # reached a terminal state cleanly, it just produced nothing usable. Bound in THIS arm
                # as well as the `else` because both feed the envelope below — leaving it to the
                # `else` alone raised `UnboundLocalError` between the single-delivery CAS and the
                # `CHILD_FINISHED` publish, which the enclosing `except` swallowed: the row flipped
                # terminal, the one-shot CAS burned, and the parent was never told. A hang.
                outcome_ok = False
                outcome_status = terminal_status(stopped_reason)
                outcome_reason = str(stopped_reason)
                outcome_err = None
            else:
                outcome_ok = job_ok and not turn_refused
                outcome_status = "completed" if outcome_ok else (turn_status if turn_refused else "error")
                failure_reason = "child_background_failed"
                outcome_reason = str(turn_reason) if turn_refused else ("completion" if job_ok else failure_reason)
                if turn_refused:
                    outcome_err = str(turn_reason) if turn_status == "error" else None
                else:
                    outcome_err = job_err
            partial_result = partial_result_descriptor(outcome_reason, session_id)
            # Single-delivery gate: only the worker that flips awaiting_background → terminal publishes.
            # A concurrent worker (a resubmit/follow-on job's near-simultaneous wake) gets rowcount 0 here
            # and bails, so the parent never folds the same completion twice.
            if not self._state_db.claim_pending_delegate_delivery(
                session_id,
                status=outcome_status,
                exit_reason=outcome_reason,
            ):
                return True
            # SOFT-3017 predecessor context: this is the terminal path for a parked delegate that the
            # SQL CAS just flipped. It bypasses `_stamp_child_outcome`, so it owns the matching stream
            # release. SOFT-3116 makes that true release the ordinary terminal that settles the parked
            # card after the earlier marked round boundary. Best-effort: a display-rail failure must
            # never break durable delivery.
            try:
                from scigent.delegation.child_streams import release_child_stream

                release_child_stream(session_id)
            except Exception:  # noqa: BLE001 — teardown of a display rail must never break delivery
                logger.debug("child stream release failed for parked delegate %s", session_id, exc_info=True)
            # SOFT-2464: reuse the ORIGINAL background_task_id (persisted in delegate_runtime by the
            # background spawn) so the parent's eventual fold correlates with its initial "delegated"
            # narration. Falls back to a session-derived handle for the foreground path (no bg id).
            task_id = runtime.get("background_task_id") or f"dbx-{session_id[:8]}"
            # SOFT-2871 review (parked-child cost lag): a parked child logged only PARK-TIME cost at
            # launch; its real spend (the background run + the resumed turn) accrued HERE, on the wake,
            # after that turn's cost was ledgered to the child session. Read it now — the event used to
            # carry cost_usd=0.0, so the host's check_delegations/notice under-reported a woken child by
            # its entire cost — and roll it up to the parent for a fan-out child (matching the non-parked
            # path; ``rollup_cost_to_parent`` was persisted into delegate_runtime for exactly this).
            try:
                child_cost = self._state_db.session_cost_usd(session_id)
            except Exception:  # noqa: BLE001 — a cost read must never block delivery
                child_cost = 0.0
            if runtime.get("rollup_cost_to_parent") and child_cost:
                try:
                    from scigent.delegation.spawn import _log_child_cost_rollup

                    _log_child_cost_rollup(parent, child_cost)
                except Exception:  # noqa: BLE001 — best-effort, mirrors the launch-time rollup contract
                    logger.debug("parked-child cost rollup failed for session=%s", session_id, exc_info=True)
            from scigent.delegation.spawn import _artifact_manifest_for_child

            artifact_manifest = _artifact_manifest_for_child(self._state_db, session_id, row)
            CHILD_FINISHED.publish_with_adoption_receipt(
                ChildFinishedEvent(
                    background_task_id=task_id,
                    parent_session_id=parent,
                    child_session_id=session_id,
                    persona=str(row.get("active_agent_id") or "delegate_worker"),
                    ok=outcome_ok,
                    summary=(
                        _background_summary(
                            {
                                "ok": False,
                                "text": str(text or ""),
                                "exit_reason": outcome_reason,
                                "child_session_id": session_id,
                            }
                        )
                        if stopped_reason is not None or partial_result is not None
                        else f"delegated worker was stopped: {turn_reason}"
                        if turn_refused
                        else (
                            "delegated worker finished its background work"
                            if job_ok
                            else "delegated worker's background work failed"
                        )
                    ),
                    result_text="" if partial_result is not None else str(text or ""),
                    exit_reason=outcome_reason,
                    cost_usd=child_cost,
                    error=outcome_err,
                    stop_reason=outcome_reason if partial_result is not None else None,
                    partial_result_retrievable=partial_result is not None,
                    artifact_manifest=artifact_manifest,
                )
            )
            return True
        except Exception:  # noqa: BLE001 — deferred delivery must never crash the delivery worker
            logger.exception("pending-delegate deferred delivery failed for session=%s", session_id)
            return False

    def set_wake_stream_hook(self, hook: WakeStreamHook | None) -> None:
        """Install (or clear, with ``None``) the platform's live-wake rendering hook (SOFT-3071).

        Called by ``SessionHost.start()`` / ``close()`` — set on startup, cleared on teardown. A plain attribute
        write: the slot is read on delivery threads and written once per process at each end of the
        app's life, so a lock would guard nothing a Python attribute store doesn't already make
        atomic. Clearing at teardown is what keeps a wake that outlives the session host from publishing
        onto a closing loop (the hook's own ``close()`` is the second, finer fence).
        """
        self._wake_stream_hook = hook

    def _begin_wake_stream(self, session_id: str, rail: str) -> Callbacks:
        """Resolve the callbacks an autonomous wake runs under: the platform hook's, or noop.

        Fails CLOSED to ``Callbacks.noop()`` — no hook, a hook that declines (``None``), or a hook
        that raises. That direction is deliberate: noop is the historical behaviour, so the worst a
        broken hook can cost is the live rendering, never the wake itself.
        """
        hook = self._wake_stream_hook
        if hook is None:
            return Callbacks.noop()
        try:
            return hook.begin(session_id, rail) or Callbacks.noop()
        except Exception:  # noqa: BLE001 — a rendering hook must never break the wake
            logger.exception("wake-stream hook begin failed for session=%s rail=%s", session_id, rail)
            return Callbacks.noop()

    def _end_wake_stream(self, session_id: str, rail: str, result: ResultDict | None) -> None:
        """Close out the platform's live-wake rendering. Guarded and never raises (see above)."""
        hook = self._wake_stream_hook
        if hook is None:
            return
        try:
            hook.end(session_id, rail, result)
        except Exception:  # noqa: BLE001 — a rendering hook must never break the wake
            logger.exception("wake-stream hook end failed for session=%s rail=%s", session_id, rail)

    def _deliver_child(self, event: ChildFinishedEvent) -> None:
        """Autonomous-wake for a finished background-delegation child. ``inject_child_turn``
        drains only the child rail so a finished child folds into the parent's next headless
        narration turn even when the user is idle.

        Publishes ``WAKE_FINISHED`` at wake end for the same reason the host-tool rail does — a child wake
        strands a mid-turn human message identically (SOFT-2544).
        """
        result: ResultDict | None = None
        try:
            try:
                result = self.inject_child_turn(event.parent_session_id)
                # SOFT-2518: the child rail is a headless noop wake too — a terminal-blocking gate
                # outcome on it is just as invisible as on any other headless rail, so escalate it
                # up-lineage to the watching parent.
                self._maybe_escalate_review(event.parent_session_id, result)
            finally:
                # SOFT-3071: close the live-wake rail BEFORE WAKE_FINISHED. That event's web
                # subscriber can immediately start a stranded-message drain turn, which publishes
                # its OWN response lifecycle — so this turn's terminal frame has to be on the wire
                # first or the two interleave. ``result`` is None when the wake raised or nothing
                # was queued; the hook is required to handle that (it still has a possibly-open
                # response to close).
                self._end_wake_stream(event.parent_session_id, "child", result)
                WAKE_FINISHED.publish(WakeFinishedEvent(session_id=event.parent_session_id, rail="child"))
        except Exception:  # noqa: BLE001
            logger.exception("in-process child delivery failed for parent_session_id=%s", event.parent_session_id)
        finally:
            with self._pending_lock:
                self._delivery_workers.discard(threading.current_thread())

    def _child_fold_annotations(
        self, events: list[ChildFinishedEvent], published_at: Mapping[str, str]
    ) -> dict[str, ChildFoldAnnotation]:
        """Fold-time facts for ``events``, keyed by ``event_id`` (SOFT-2536): each outbox row's
        ``published_at``, collected by the rehydrate. A live in-RAM event is absent from it and simply
        gets no age (its age is ~0 by construction)."""
        annotations: dict[str, ChildFoldAnnotation] = {}
        for evt in events:
            if evt.event_id is None:
                continue
            at = published_at.get(evt.event_id)
            if at is not None:
                annotations[evt.event_id] = ChildFoldAnnotation(published_at=at)
        return annotations

    def _on_child_finished(self, event: ChildFinishedEvent) -> None:
        """h8: append a finished background child to its parent's queue; folded at the next
        run_turn/wake. Spawn a delivery worker so the parent's headless wake fires without
        waiting for the user to type. ps7-d removed the daemon-mode guard.

        SOFT-2536: this subscriber is the child rail's SOLE outbox writer — the durable row is
        written HERE, before the in-RAM enqueue, so a gateway death between
        ``CHILD_FINISHED.publish`` and the parent's drain costs a re-read instead of the event.
        Keeping the write on the gateway (not in ``Topic.publish`` or ``spawn``) keeps the
        publishers free of state-layer coupling and keeps non-gateway subscribers — the CLI/web
        idle pushes — untouched.

        ORDERING (review fix): the outbox write is UNCONDITIONAL — it happens BEFORE
        ``_shutting_down`` is consulted — while the in-RAM enqueue and the ``_deliver_child``
        worker spawn stay shutdown-guarded. The asymmetry is the whole point:

        * a child that finishes inside the teardown window is the event that MOST needs a durable
          row. ``_shutdown`` sets ``_shutting_down`` as its FIRST step and then blocks for tens of
          seconds (``supervisor.stop(timeout=30)`` + the sweep join + 5s per delivery worker), and
          the background child threads spawned by ``scigent.delegation.spawn`` are NOT stopped by
          ``_shutdown`` at all — so publishes land here throughout. Returning before the write
          dropped them entirely: no row, no RAM entry, no fold, ever, while the CLI/web idle-push
          subscribers still showed the user a "background task finished" panel. The row is inert
          until someone drains it, and here the NEXT process is the only possible drainer.
        * the enqueue and the spawn must still be skipped: the queue dies with the process, and
          ``_shutdown`` has already SNAPSHOTTED the delivery-worker join set (step 3), so a worker
          started after that point would never be joined — the exact invariant the guard was added
          for. Nothing below the guard touches durability.

        The write is BEST-EFFORT: a DB failure still queues the event in RAM with
        ``event_id is None``, which the drain treats fail-open (always eligible, never stamped).
        Duplicate narration beats loss, and never raising here keeps a broken DB from killing the
        publisher's thread.

        SOFT-2536 review (C2): the write is SKIPPED when ``parent_session_id`` is falsy. The drain's
        LOW-12 guard (``drain_sid = ctx.session_id if ctx.session_id else None``) means no turn ever
        reads the ``""`` bucket, so such a row is unreadable by every drain AND unreapable by
        ``prune_drained_child_events`` (which spares ``drained_at IS NULL`` unconditionally) — a
        permanent leak, where in RAM the event merely died with the process.

        SOFT-2536 review (B): the PERSISTED copy's ``result_text`` is truncated (see
        ``_PERSISTED_RESULT_TEXT_CHARS``). The IN-RAM event keeps the full text — the live path is
        byte-for-byte unchanged.
        """
        if not event.parent_session_id:
            # Log, don't raise: a publisher with no parent session is a bug upstream, not here, and the
            # in-RAM path below still behaves exactly as it did before durability existed.
            logger.warning(
                "child event for task=%s has a falsy parent_session_id; skipping the outbox write "
                "(no drain could ever read the row and no prune could reap it) — RAM queue only",
                event.background_task_id,
            )
            self._enqueue_child(event)
            return
        if event.event_id is not None:
            # Wave 2 (plan §3.3.1): the fan-out bridge already wrote this event's outbox row in the
            # SAME transaction as the child's terminal CAS and stamped its id here. A second row would
            # be a second wake, so this subscriber only does the live half.
            self._enqueue_child(event, durable=True)
            return
        durable = False
        try:
            row_id = self._state_db.record_child_finished_event(
                parent_session_id=event.parent_session_id,
                child_session_id=event.child_session_id,
                background_task_id=event.background_task_id,
                event_json=_persistable_child_event_json(event),
            )
        except Exception:  # noqa: BLE001 — best-effort durability; RAM queue still carries the event
            logger.exception(
                "record_child_finished_event failed for parent_session_id=%s task=%s; queuing in RAM only "
                "(event_id stays None — fail-open eligibility, no durable stamp)",
                event.parent_session_id,
                event.background_task_id,
            )
        else:
            # Carry the row id on the event itself: the queued copy, the copy the delivery worker
            # sees and the copy the drain stamps must all be the SAME id-bearing object.
            event = event.model_copy(update={"event_id": row_id})
            durable = True
        # Durability is done; everything past here is this process's live delivery path only.
        self._enqueue_child(event, durable=durable)

    def _log_unparseable_child_event(self, event_id: str) -> None:
        """Report a ``child_finished_events`` row whose ``event_json`` will not validate — ONCE per row
        per process (SOFT-2536 review A, option iii).

        THE DEAD-LETTER DECISION, stated explicitly: the row is LEFT UNDRAINED. It is deliberately NOT
        stamped drained to silence it, because stamping would destroy the event permanently and the single
        most likely reason a row does not parse is that this build is OLDER than the schema that wrote it
        (or newer than one that omits a now-required field) — i.e. the very next deploy may well parse it.
        Silencing by data loss is the one outcome durability was added to prevent. The cost of leaving it
        is that the rehydrate re-reads and re-rejects it on every subsequent turn, so the LOGGING is what
        gets bounded instead: WARNING once per id per process, tracked in a bounded in-memory set, which
        turns unbounded per-turn spam into one actionable line while keeping the row recoverable.

        The set is capped so a pathological backlog cannot grow it without limit; past the cap we simply
        stop suppressing (log every time) rather than evict, since a full cap is itself the anomaly. No
        lock: it is only ever touched from a turn thread, and both ``in`` and ``add`` on a ``set`` are
        atomic under the GIL — a lost race costs one duplicate log line, never correctness.
        """
        if event_id in self._unparseable_child_events:
            return
        if len(self._unparseable_child_events) < _MAX_UNPARSEABLE_CHILD_EVENTS_TRACKED:
            self._unparseable_child_events.add(event_id)
        logger.warning(
            "child event %s could not be decoded from its outbox row; SKIPPING it and continuing with "
            "newer rows. The row is left UNDRAINED on purpose (a later build may parse it) — this is "
            "logged once per row per process. Most likely cause: a ChildFinishedEvent schema change.",
            event_id,
            exc_info=True,
        )

    def _enqueue_child(self, event: ChildFinishedEvent, *, durable: bool = False) -> None:
        """The live in-RAM half of ``_on_child_finished``: queue + spawn the autonomous-wake worker.

        Split out (SOFT-2536 review C2) so the no-durable-row paths — a falsy ``parent_session_id``, a
        failed write — reach the identical live behaviour without duplicating the shutdown guard. Nothing
        here touches durability, which is why the ``_shutting_down`` guard lives on THIS side of the
        split: the queue dies with the process, and ``_shutdown`` has already snapshotted the
        delivery-worker join set, so a worker started past that point would never be joined.
        """
        with self._pending_lock:  # SOFT-1902 C3
            # The outbox write already happened unconditionally in `_on_child_finished`. If close
            # won this mutex, durability remains but no RAM queue or worker can wake the ended parent.
            if self._shutting_down.is_set():
                return
            if event.parent_session_id in self._session_wake_fences:
                # The live queue is forbidden after close. If the preceding outbox write failed,
                # retain its id-less fallback separately so explicit resume can still deliver it.
                if not durable:
                    self._fenced_child_failover[event.parent_session_id].append(event)
                return
            self._pending_children[event.parent_session_id].append(event)
            thread = threading.Thread(
                target=self._deliver_child,
                args=(event,),
                name=f"gateway-deliver-child-{event.parent_session_id[:8]}",
                daemon=True,
            )
            self._delivery_workers.add(thread)
            thread.start()

    def _deliver_host_tool(self, event: HostToolFinishedEvent) -> None:
        """Autonomously fold one queued terminal host-tool result into its owning session."""
        result: ResultDict | None = None
        try:
            try:
                stopped_reason = (
                    self._stopped_wake_refusal(event.parent_session_id)
                    if event.delivery_kind == "local_script"
                    else None
                )
                if stopped_reason is None:
                    result = self.inject_host_tool_turn(event.parent_session_id)
                    if event.delivery_kind == "local_script":
                        self._maybe_deliver_pending_delegate(event.parent_session_id, result)
                else:
                    logger.info(
                        "refusing host-tool wake for stopped session=%s (operation_id=%s): %s",
                        event.parent_session_id,
                        event.operation_id,
                        stopped_reason,
                    )
                    result = ResultDict(
                        session_id=event.parent_session_id,
                        text="",
                        iterations_used=0,
                        cost_usd=0.0,
                        tool_calls=[],
                        exit_reason=stopped_reason,
                    )
                    with self._pending_lock:
                        self._pending_host_tools.pop(event.parent_session_id, None)
                    # The child CAS/publish precedes the local fold claim. That order makes the
                    # only crash window duplicate-safe: NULL replays after a pre-CAS crash, while a
                    # post-CAS/pre-claim crash replays into an already-terminal child and only claims.
                    handoff_settled = self._maybe_deliver_pending_delegate(
                        event.parent_session_id,
                        result,
                        stopped_refusal=True,
                    )
                    if handoff_settled:
                        try:
                            self._state_db.claim_local_script_delivery(event.operation_id)
                        except Exception:  # noqa: BLE001 — NULL preserves supervisor replay
                            logger.warning(
                                "stopped local-script refusal claim failed for run_id=%s; row left NULL",
                                event.operation_id,
                                exc_info=True,
                            )
            finally:
                self._end_wake_stream(event.parent_session_id, "host_tool", result)
                WAKE_FINISHED.publish(WakeFinishedEvent(session_id=event.parent_session_id, rail="host_tool"))
        except Exception:  # noqa: BLE001 — a failed wake leaves the event requeued by run_turn
            logger.exception(
                "in-process host-tool delivery failed for parent_session_id=%s operation_id=%s",
                event.parent_session_id,
                event.operation_id,
            )
        finally:
            with self._pending_lock:
                self._delivery_workers.discard(threading.current_thread())

    def _on_host_tool_finished(self, event: HostToolFinishedEvent) -> None:
        """Queue a terminal host-tool event and spawn its tracked delivery worker."""
        with self._pending_lock:
            if self._shutting_down.is_set():
                return
            self._pending_host_tools[event.parent_session_id].append(event)
            # Host-tool completions are RAM-only. Keep the result for an explicit human resume while
            # the close fence suppresses the autonomous worker that could resurrect the parent.
            if event.parent_session_id in self._session_wake_fences:
                return
            thread = threading.Thread(
                target=self._deliver_host_tool,
                args=(event,),
                name=f"gateway-deliver-host-tool-{event.parent_session_id[:8]}",
                daemon=True,
            )
            self._delivery_workers.add(thread)
            thread.start()

    def _shutdown(self) -> None:
        """Deterministic teardown: refuse new work, drain in-flight workers, stop the supervisor,
        then deregister bus subscribers.

        Called by the gateway's own ``__exit__`` (context-manager use) and by tests that build
        throwaway gateways so their subscribers and supervisor don't leak across the autouse
        bus reset.

        Order matters (review HIGH-6):
          1. Set ``_shutting_down`` so the finish subscribers early-return — a supervisor tick
             that races the teardown can't spawn a new worker after we snapshot the join set.
             NOTE (SOFT-2536): the flag suppresses in-RAM enqueue + worker SPAWN, not durability.
             ``_on_child_finished`` still writes its ``child_finished_events`` outbox row for any
             child that finishes during this teardown — deliberately, since those events are
             delivered by the NEXT process's lazy rehydrate and nothing else. Background child
             threads are not stopped here, so this window is real and tens of seconds long.
          2. Signal the supervisor to stop and BLOCK on the thread's actual death — a bounded
             ``stop(timeout=2)`` used to return while an in-flight ``_harvest`` (S3 fetch) was
             still on the CPU, letting a final tick emit + spawn a worker outside the join set.
          3. Snapshot + join the resubmit AND delivery workers.
          4. Deregister bus subscribers.
        """
        self._shutting_down.set()
        self._local_script_supervisor.stop(timeout=30.0)  # block until the tick thread actually exits
        # Tool-result-cache TTL janitor (k5 / SOFT-1722): stop the periodic sweep thread. The loop
        # blocks on ``_shutting_down.wait`` — already set above — so it exits promptly; there is no
        # final sweep (a missed interval only defers reclamation to the next process), so a BOUNDED
        # join keeps teardown from hanging on a sweep caught mid-DELETE.
        if self._sweep_thread is not None:
            self._sweep_thread.join(timeout=_SHUTDOWN_SWEEP_TIMEOUT_S)
            self._sweep_thread = None
        with self._pending_lock:
            delivery_workers = list(self._delivery_workers)
        for w in delivery_workers:
            w.join(timeout=5.0)  # bounded; delivery worker's inject_*_turn may be mid-LLM
        CHILD_FINISHED.unsubscribe(self._on_child_finished)
        HOST_TOOL_FINISHED.unsubscribe(self._on_host_tool_finished)

    def __enter__(self) -> ScigentGateway:
        """Context-manager entry — returns self. Enables ``with ScigentGateway(...) as gw:`` for
        deterministic teardown of the supervisor thread + bus subscribers on scope exit (SOFT-1902).
        """
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        """Context-manager exit — deterministic teardown via ``_shutdown``."""
        self._shutdown()

    def run_turn(
        self,
        ctx: GatewayContext,
        *,
        callbacks: Callbacks | None = None,
        rails: set[str] | None = None,
    ) -> ResultDict:
        # Serialize concurrent user turns with autonomous wake turns via a per-session RLock.
        # Reentrant so a delivery worker holding the lock (around ``inject_child_turn`` → ``run_turn``)
        # doesn't self-deadlock. Session-less turns (no id) share nothing so no lock is
        # meaningful — ``nullcontext`` bypasses cleanly.
        lock_cm = self.lock_for(ctx.session_id) if ctx.session_id else nullcontext()
        with lock_cm, ExitStack() as run_stack:
            # WAVE2 §4: the fan-out epilogue runs at the end of every run_turn, still under
            # lock_for (ExitStack unwinds before the lock). A no-op without a supervisor.
            run_stack.callback(self._fanout_turn_epilogue, ctx.session_id)
            lifecycle_token = ctx.lifecycle_token
            if ctx.session_id:
                if lifecycle_token is None:
                    lifecycle_token = self.capture_lifecycle_token(ctx.session_id)
                elif lifecycle_token.session_id != ctx.session_id or not self.is_lifecycle_token_current(
                    lifecycle_token
                ):
                    return ResultDict(
                        session_id=ctx.session_id,
                        text="",
                        iterations_used=0,
                        cost_usd=0.0,
                        exit_reason="interrupted_by_user",
                    )
                ctx = ctx.model_copy(update={"lifecycle_token": lifecycle_token})
            try:
                agent = self.get_or_create_agent(ctx)
            except _LifecycleInvalidated:
                return ResultDict(
                    session_id=ctx.session_id or "",
                    text="",
                    iterations_used=0,
                    cost_usd=0.0,
                    exit_reason="interrupted_by_user",
                )
            if lifecycle_token is not None and not self.is_lifecycle_token_current(lifecycle_token):
                return ResultDict(
                    session_id=ctx.session_id or agent.session_id,
                    text="",
                    iterations_used=0,
                    cost_usd=0.0,
                    exit_reason="interrupted_by_user",
                )
            if (
                lifecycle_token is not None
                and rails is None
                and (ctx.text or ctx.resolved_attachment_blocks)
                and not self._resume_human_session_if_current(lifecycle_token)
            ):
                return ResultDict(
                    session_id=ctx.session_id or agent.session_id,
                    text="",
                    iterations_used=0,
                    cost_usd=0.0,
                    exit_reason="interrupted_by_user",
                )
            if ctx.session_id and ctx.text:
                self._ingress_for(ctx.session_id).claim_fresh(ctx.text)
            if ctx.session_id and rails is None:
                self._offer_user_resume(ctx.session_id, agent, run_stack)
                if ctx.text:
                    # Throttling plan B.3: a user's own message is the resume of a parked session (the
                    # one door; nothing auto-resumes). A no-op unless the row reads paused_*.
                    from scigent.runtime import park

                    with suppress(Exception):
                        park.unpark(self._state_db, ctx.session_id)
            if ctx.session_id and getattr(agent, "_session_is_delegate", False):
                run_stack.enter_context(claim_session_run(str(ctx.session_id)))
            if callbacks is not None:
                # The CLI/Web platform passes fresh callbacks per turn — update the
                # agent's bundle in place so the kernel uses them this round.
                agent.callbacks = callbacks

            # SOFT-2644: every ``run_turn`` invocation on a delegate session re-arms the h6
            # wall-clock watchdog on a fresh clock. Covers both surfaces uniformly — a headless
            # wake (``rails != None`` — the host-tool rail from a finished local script or the child
            # rail from a finished background delegate) AND a user-typed turn to a delegate the
            # user ``/switch``-ed into. Without this, the warm agent's ``_child_deadline`` still
            # carries the prior arming (spawn or an earlier wake/turn), which is now stale — the
            # kernel loop head trips ``_delegation_stop`` with turns_used=0 wall_clock_timeout
            # before any turn runs. Symmetric to ``resume_delegation``'s re-arm at ``spawn.py``
            # (the interrupted-resume path); every wake/resume surface routes through the same
            # shared helper. Gated on ``spawn_kind == 'delegate'`` (a DB row read) so the host
            # stays unbounded — the h6 invariant. The design intent is "per-invocation watchdog,
            # not lifetime": a delegate parked for hours waiting on a background run still gets a
            # fresh ``delegate_child_timeout_s`` budget the moment the wake (or user) resumes it.
            if ctx.session_id:
                self._maybe_rearm_delegate_seatbelts(ctx.session_id, agent)

            # ``rails`` scopes which delivery queues this turn drains. A real user turn (rails=None) drains
            # all outbound rails; an autonomous wake passes only its own rail so it cannot steal another
            # completion into the wrong headless turn.
            drain_children = rails is None or "child" in rails
            drain_host_tools = rails is None or "host_tool" in rails
            # SOFT-2278 step 2: the THIRD rail, and the only one the KERNEL owns — the HUMAN busy-mode
            # rails (`_pending_queue` FIFO + the plan §5 steer window). Unlike the two above (outbound
            # delivery queues that live here), this one is inbound human input, so the gateway only
            # decides whether the kernel may fold it. Same `or "<token>" in rails` shape deliberately:
            # `rails is None` alone would be fail-UNSAFE here — a future caller passing
            # `rails={"job","child"}` to mean "drain both" on a real user turn would silently defer a
            # message the user is watching for, which is worse than the bug this fixes.
            drain_human = rails is None or "human" in rails
            # LOAD-BEARING beyond the fold: ``drain_human`` is passed to ``run_conversation`` as
            # ``fold_busy_messages``, and the kernel derives ``_turn_unattended = not fold_busy_messages``
            # from it — the reviewer entry-gate's severity-aware headless-wake policy (SOFT-2471 Part C).
            # So a wake turn is "unattended" iff ``drain_human`` is False here (a job/child rail with no
            # human). If a future caller adds ``"human"`` to a wake's rails, that wake silently reverts to
            # the strict ATTENDED reviewer policy. Keep the two meanings aligned, or thread unattended
            # explicitly, before decoupling them.
            if not drain_human and (agent_queue := getattr(agent, "_pending_queue", None)):
                # Deferral must not be forensically silent: the message stays in an in-RAM deque that
                # nothing persists, so if it is later lost to eviction/restart this is the only trace
                # that the gateway declined to consume user input on this turn. WARNING, not INFO —
                # ~24 logger.info sites in the web adapter are dead, and this one has to be seen.
                logger.warning(
                    "deferring %d queued human message(s) for session=%s: headless wake (rails=%s) "
                    "does not fold the human busy-mode rails; delivery waits for a user-initiated turn",
                    len(agent_queue),
                    ctx.session_id,
                    sorted(rails) if rails else rails,
                )
            # LOW-12: session-less turns (ctx.session_id in {None, ""}) never own any queue —
            # skip the drain entirely rather than pop the shared "" bucket, which a delegate with
            # an empty stored session_id could otherwise poison.
            drain_sid = ctx.session_id if ctx.session_id else None
            # SOFT-2609: ownership boundary. The names exist BEFORE anything can raise, and the
            # pop happens INSIDE the try — from the instant events leave the queues until the
            # delivery verdict below, any exception re-queues whatever these names currently
            # hold. Narrowing (eligibility, dedup) REBINDS the names, so filtered-out
            # copies — already delivered or redundant — are deliberately not re-queued.
            child_events: list[ChildFinishedEvent] = []
            host_tool_events: list[HostToolFinishedEvent] = []
            try:
                with self._pending_lock:  # SOFT-1902 C3
                    child_events = (
                        self._pending_children.pop(drain_sid, []) if (drain_children and drain_sid is not None) else []
                    )
                    host_tool_events = (
                        self._pending_host_tools.pop(drain_sid, [])
                        if (drain_host_tools and drain_sid is not None)
                        else []
                    )

                # SOFT-2536: LAZY REHYDRATE of the child rail — no boot sweep, no re-publish on
                # CHILD_FINISHED (the CLI/web idle pushes are once-guarded in RAM only, so a fresh
                # process would double-notify a panel already shown). A gateway that died between the
                # publish and this drain left the row undrained; the next turn on that session reads it
                # back here and folds it. Outside ``_pending_lock`` (this does DB I/O) and additive: rows
                # already represented by a popped event are dropped by row id, the rest are appended
                # AFTER the popped ones so a live event still folds first.
                #
                # SWALLOW-and-log rather than raise: the popped events are already in hand, and letting a
                # rehydrate read failure raise would fail the whole user turn (the SOFT-2609 handler would
                # re-queue correctly, but the turn still dies) for what is a pure recovery optimisation.
                # A missed rehydrate defers those rows to the next turn; the rows stay undrained, so
                # nothing is lost.
                #
                # NO PAGING, by choice: this reads the default ``limit=100`` once. A parent owed more
                # than 100 undrained rows folds the first 100 this turn and defers the tail to later
                # turns — each turn stamps only what it actually folded, so progress is strictly
                # forward and the tail can only shrink. Bounding per-turn work beats a single turn
                # narrating an unbounded backlog.
                # PER-ROW ERROR ISOLATION (SOFT-2536 review A) — the two try blocks are NOT one.
                # ``list_undrained_child_events`` orders ``published_at ASC, id ASC``, so a single
                # try/except around the whole loop turned ONE unparseable row into a PERMANENT poison
                # pill: the loop aborted at that row on every future turn forever, rows newer than it
                # were never rehydrated, never delivered and never pruned (the prune spares
                # ``drained_at IS NULL`` unconditionally), and the parent's child rail was dead with
                # only a per-turn traceback as evidence. That fails CLOSED, inverting this rail's
                # "duplicate beats loss" philosophy. The realistic trigger is not malice, it is
                # FORWARD COMPATIBILITY: add one required field to ``ChildFinishedEvent`` and every
                # in-flight row stops validating. So the OUTER try covers only the READ (a DB failure
                # is genuinely all-or-nothing) and each row's decode gets its own guard.
                child_published_at: dict[str, str] = {}
                if drain_children and drain_sid is not None:
                    try:
                        rows = self._state_db.list_undrained_child_events(drain_sid)
                    except Exception:  # noqa: BLE001 — recovery optimisation; never fail the turn
                        logger.exception(
                            "child-event rehydrate read failed for session=%s; popped events still fold, "
                            "undrained rows deferred to the next turn",
                            drain_sid,
                        )
                        rows = []
                    popped_ids = {e.event_id for e in child_events if e.event_id is not None}
                    for row in rows:
                        if row["id"] in popped_ids:
                            continue
                        # SOFT-2536 staleness: remember WHEN the child finished, for the age annotation.
                        # Only rehydrated rows are recorded — a popped/live event was published this
                        # process and folds seconds later, so it has no age worth naming.
                        if row.get("published_at"):
                            child_published_at[row["id"]] = str(row["published_at"])
                        try:
                            child_events.append(
                                ChildFinishedEvent.model_validate_json(row["event_json"]).model_copy(
                                    update={"event_id": row["id"]}
                                )
                            )
                        except Exception:  # noqa: BLE001 — skip THIS row, keep draining the newer ones
                            self._log_unparseable_child_event(row["id"])

                # Local completions are durable independently of the in-memory topic. Rebuild any
                # terminal/null-stamp rows on every owning turn; same-batch dedup below collapses a
                # concurrently published copy without starting a second process.
                if drain_host_tools and drain_sid is not None:
                    try:
                        from scigent.bio_tools.code.script_supervisor import local_script_completion_event

                        local_rows = self._state_db.list_terminal_undelivered_local_script_runs(session_id=drain_sid)
                    except Exception:  # noqa: BLE001 — recovery read failure defers, never drops popped events
                        logger.exception("local-script completion rehydrate failed for session=%s", drain_sid)
                    else:
                        popped_local_ids = {
                            event.operation_id for event in host_tool_events if event.delivery_kind == "local_script"
                        }
                        host_tool_events.extend(
                            local_script_completion_event(row)
                            for row in local_rows
                            if row["run_id"] not in popped_local_ids
                        )

                # (b) Build the machine narration BLOCK the host must narrate — kept in a SEPARATE
                #     channel (fold_prefix) from the genuine user text (ctx.text), which we NEVER
                #     concatenate into here. Eligibility is a plain still-NULL read (SOFT-2609: the
                #     drained stamp fires only AFTER a delivered turn, below) so we
                #     never re-fold across restarts; the first-occurrence dedup replaces the
                #     absorption the old sequential CAS gave same-run_id duplicates in one batch
                #     (harvest-failure republish makes those real). The block is composed onto an
                #     EMPTY string; the kernel prepends it forward-only, once, ahead of the user's
                #     words — so deterministic dispatch and soul_check see only ctx.text.
                fold_prefix = ""
                # (c) h8: fold finished background-delegation results into the block. Two layers of
                #     dedup: the single-shot pop plus same-batch FIELD-EQUALITY (serialized with any
                #     daemon wake by the per-session lock), and since SOFT-2536 a durable
                #     still-NULL ``drained_at`` read, so a redelivery after restart of a row that was
                #     already folded-and-stamped is dropped at compose time.
                #
                #     The equality key (``_child_dedup_key``, a canonical JSON dump — the model itself
                #     is unhashable since it grew ``dict`` evidence fields, SOFT-3573) EXCLUDES
                #     ``event_id``: it is a per-row unique id, so leaving it in would make two
                #     otherwise-identical deliveries unequal and silently disable the same-batch dedup
                #     this key exists for. Eligibility is FAIL-OPEN — an event with
                #     ``event_id is None`` never got a durable row (write failed, or a non-gateway
                #     publisher) and is ALWAYS eligible; an id-bearing event is eligible iff its id is
                #     still undrained. No extra existence query is needed for that: an ``event_id`` is
                #     set ONLY from the return value of a COMMITTED ``record_child_finished_event``, so
                #     an id absent from ``undrained_child_event_ids`` means drained (or pruned, which
                #     only happens to drained rows) — never "never existed".
                #
                #     Equality, deliberately NOT ``background_task_id`` (SOFT-2609 audit / VERIFY-001):
                #     an interrupted→
                #     resumed→parked child legitimately delivers TWICE under the same task id
                #     AND child session id (spawn's resume parks pending; the deferred delivery
                #     reuses the original id per SOFT-2464) — distinct deliveries differ in
                #     outcome fields, so equality keeps the real second delivery while an id
                #     key silently ate it. Cross-turn dedup is owned UPSTREAM (spawn's
                #     parked-suppression; the claim_pending_delegate_delivery CAS).
                if child_events:
                    # The eligibility read CANNOT ride in ``_first_new``'s hook: that hook receives the
                    # KEY, and this rail's key deliberately omits
                    # ``event_id`` (above), so the predicate could not see the id it must test. Hence a
                    # separate fail-open pre-filter, then ``_first_new`` for the same-batch equality
                    # dedup alone. Dropping an ineligible copy before dedup and skipping it during dedup
                    # select the same first eligible occurrence.
                    child_ids = [e.event_id for e in child_events if e.event_id is not None]
                    live_children = self._state_db.undrained_child_event_ids(child_ids) if child_ids else set()
                    child_events = [e for e in child_events if e.event_id is None or e.event_id in live_children]
                    child_events = _first_new(child_events, _child_dedup_key, lambda _k: True)
                    if child_events:
                        # Annotations are computed AFTER the eligibility + dedup filters, so no DB read
                        # is spent on an event that will not be folded, and strictly BEFORE the compose —
                        # they change only what the block SAYS, never which events reach it. Staleness
                        # must never gate delivery (SOFT-2536).
                        fold_prefix = _prepend_background_block(
                            fold_prefix,
                            child_events,
                            self._child_fold_annotations(child_events, child_published_at),
                        )

                # SOFT-3287/SOFT-3330: deferred tool events carry complete bounded terminal results,
                # not a child-style gist. Equality dedup removes same-batch republishes while distinct
                # operation ids and delivery classes remain distinct. Compose last so this block appears
                # first: host tool → child → supervisor.
                if host_tool_events:
                    local_ids = [
                        event.operation_id for event in host_tool_events if event.delivery_kind == "local_script"
                    ]
                    live_local_ids = self._state_db.undelivered_local_script_run_ids(local_ids)
                    host_tool_events = [
                        event
                        for event in host_tool_events
                        if event.delivery_kind != "local_script" or event.operation_id in live_local_ids
                    ]
                    host_tool_events = _first_new(host_tool_events, _host_tool_event_key, lambda _e: True)
                    if host_tool_events:
                        fold_prefix = _prepend_host_tool_block(fold_prefix, host_tool_events)

                # SOFT-1514 / SOFT-2370: user text and machine block are never concatenated into one
                # buffer at this seam. ``ctx.text`` is the genuine user instruction deterministic
                # dispatch and soul_check judge; ``fold_prefix`` is the machine narration the host
                # relays. The kernel composes them once, forward-only, so no false gate_red.
                conversation_kwargs = {
                    "fold_prefix": fold_prefix,
                    "fold_busy_messages": drain_human,
                    "human_present_to_answer": (rails is None or "human" in rails),
                    "user_message_authorized": rails is None,
                    "resolved_attachment_blocks": ctx.resolved_attachment_blocks,
                    "load_only": ctx.load_only,
                    "cancelled": (
                        (lambda token=lifecycle_token: not self.is_lifecycle_token_current(token))
                        if lifecycle_token is not None
                        else None
                    ),
                }
                result = agent.run_conversation(ctx.text, origin="human", **conversation_kwargs)
            except BaseException:
                # SOFT-2609 invariant: an exception ALWAYS re-queues and NEVER consults the
                # disposition — the flag cannot be trusted mid-flight (it may be stale-true after
                # a durable flush that a later raise invalidated), and duplicate > loss. The
                # re-raise keeps every surface's existing exception contract intact.
                self._requeue_events(
                    drain_sid,
                    child_events,
                    host_tool_events,
                    reason="in-flight exception; disposition not consulted",
                )
                raise
            if not child_events and not host_tool_events:
                return result

            # SOFT-2609: the delivery claim, AFTER the turn. The kernel reports how this turn's
            # fold was delivered via ``last_fold_disposition`` ("durable" = the fold-bearing user
            # row was flushed with row ids; "narrated" = a non-persisting early return carried the
            # block in its text — delivery-by-display, stamped so the row leaves the supervisor's
            # pending set, and never re-queued: narrate XOR re-queue). getattr with a None default
            # is deliberate: an agent (or test fake) without the attribute reads as NOT delivered,
            # the fail-safe direction — re-queue, never a false stamp.
            disposition = getattr(agent, "last_fold_disposition", None)
            if disposition in FOLD_DELIVERED:
                # Per-event claim, guarded for the events' remaining popped lifetime (SOFT-2609
                # audit): a BaseException mid-loop (Ctrl-C) re-queues exactly the events whose
                # stamp attempt did not CONCLUDE — success, lost CAS, and a caught write error
                # all conclude — then re-raises. A re-queued event whose stamp actually
                # committed server-side is self-healing: the next drain's eligibility read
                # drops it. SOFT-2536: children now have the SAME step, in their own loop below —
                # their outbox row's ``drained_at`` is stamped only here, after the fold was
                # reported delivered, never at compose time and never on an exception path. A
                # typed carrier becomes positively stranded only after that claim concludes;
                # an undrained row is still owned by the durable delivery rail.
                c_concluded = 0
                h_concluded = 0
                try:
                    # SOFT-2536: the child rail's claim, structurally identical to the job loop above —
                    # its own conclusion counter, per-event catch that leaves the row NULL (the
                    # duplicate-on-restart direction) and still counts the attempt concluded, and a
                    # WARNING on a lost CAS as the only forensic trace of a cross-process double
                    # delivery. An event with no ``event_id`` has no row to stamp (the fail-open
                    # write-failure case); it counts as CONCLUDED anyway — it was delivered, and
                    # re-queueing it would double-narrate.
                    for cevt in child_events:
                        if cevt.event_id is None:
                            c_concluded += 1
                        else:
                            try:
                                c_won = self._state_db.stamp_child_drained(cevt.event_id)
                            except Exception as exc:
                                c_concluded += 1
                                logger.warning(
                                    "stamp_child_drained failed for event_id=%s (%s); row left NULL "
                                    "(duplicate-on-restart direction, never re-queued)",
                                    cevt.event_id,
                                    type(exc).__name__,
                                    exc_info=True,
                                )
                                continue
                            else:
                                c_concluded += 1
                                if not c_won:
                                    logger.warning(
                                        "child event %s already drained by another drainer — duplicate "
                                        "narration likely (concurrent gateways on one state DB are "
                                        "unsupported)",
                                        cevt.event_id,
                                    )
                    for hevt in host_tool_events:
                        if hevt.delivery_kind != "local_script":
                            h_concluded += 1
                            continue
                        try:
                            h_won = self._state_db.claim_local_script_delivery(hevt.operation_id)
                        except Exception as exc:
                            h_concluded += 1
                            logger.warning(
                                "claim_local_script_delivery failed for run_id=%s (%s); row left NULL",
                                hevt.operation_id,
                                type(exc).__name__,
                                exc_info=True,
                            )
                        else:
                            h_concluded += 1
                            if not h_won:
                                logger.warning(
                                    "local-script delivery already claimed for run_id=%s; duplicate narration likely",
                                    hevt.operation_id,
                                )
                except BaseException:
                    self._requeue_events(
                        drain_sid,
                        # SOFT-2536: children have a claim step now, so the remainder is real — before,
                        # hard-passing [] was correct only because nothing child-side could be unclaimed.
                        child_events[c_concluded:],
                        host_tool_events[h_concluded:],
                        reason="interrupted mid-claim; unstamped remainder re-queued",
                    )
                    raise
            else:
                self._requeue_events(
                    drain_sid,
                    child_events,
                    host_tool_events,
                    reason="delivery reported an undelivered disposition",
                )
            return result

    def _requeue_events(
        self,
        session_id: str | None,
        children: list[ChildFinishedEvent],
        host_tools: list[HostToolFinishedEvent],
        *,
        reason: str = "undelivered",
    ) -> None:
        """Front-insert undelivered events back onto their rails, original order (SOFT-2609).

        Called only from ``run_turn`` with the session RLock held; takes ``_pending_lock``
        inside it — the same session-lock → ``_pending_lock`` nesting the drain's pop uses, so
        it cannot deadlock against a subscriber append (those take ``_pending_lock`` alone).
        Front-insert keeps a re-queued event ahead of anything ``_on_host_tool_finished`` /
        ``_on_child_finished`` appended mid-turn, preserving delivery order per rail. Recovery
        is rail-specific: a re-queued event is retried only by the next turn that drains its own
        rail — never by another rail's wake.
        """
        bounded_host_tools: list[HostToolFinishedEvent] = []
        for event in host_tools:
            if event.delivery_kind != "late_tool_completion":
                bounded_host_tools.append(event)
            elif event.delivery_attempt == 0:
                bounded_host_tools.append(event.model_copy(update={"delivery_attempt": 1}))
            else:
                logger.warning(
                    "consuming undeliverable late tool completion for session=%s operation_id=%s "
                    "after delivery_attempt=%d (%s)",
                    session_id,
                    event.operation_id,
                    event.delivery_attempt,
                    reason,
                )
        host_tools = bounded_host_tools
        if session_id is None or (not children and not host_tools):
            return
        # Same standard as the drain_human deferral WARNING above: an in-RAM re-queue is invisible in
        # the DB — rows on BOTH rails simply stay unstamped (job: history_injected_at NULL; child:
        # drained_at NULL, SOFT-2536) — so this line is the trace that they were popped, failed to
        # deliver and went back on the rails. Since SOFT-2536 a re-queued child event is no longer
        # restart-fatal either: its outbox row survives and the next turn's lazy rehydrate re-reads it.
        logger.warning(
            "re-queueing fold events for session=%s: %d child, %d host-tool (%s; front-of-queue for the next turn)",
            session_id,
            len(children),
            len(host_tools),
            reason,
        )
        with self._pending_lock:  # SOFT-1902 C3
            if children:
                self._pending_children[session_id][0:0] = children
            if host_tools:
                self._pending_host_tools[session_id][0:0] = host_tools

    def _wake_refused_parked(self, session_id: str, rail: str) -> bool:
        """Throttling plan B.3: a parked (``paused_*``) session is never woken automatically.

        Headless wakes run model turns, which a usage or memory park exists to stop. The owed events
        stay where they are (in-RAM queue and the durable outbox / undelivered rows), so the user's own
        message, which unparks the session, folds them in on its turn. Read OUTSIDE ``_pending_lock``
        (no I/O under it). A failed read admits the wake (behaves as before)."""
        if not session_id:
            return False
        from scigent.runtime import park

        try:
            status = (self._state_db.get_session(session_id) or {}).get("status")
        except Exception:  # noqa: BLE001
            logger.debug("park probe failed for session=%s", session_id, exc_info=True)
            return False
        if park.is_parked_status(status):
            logger.info(
                "wake refused: session=%s is %s (rail=%s); owed events wait for a resume", session_id, status, rail
            )
            return True
        return False

    def inject_child_turn(self, session_id: str) -> ResultDict | None:
        """h8 daemon BACKGROUND-CHILD wake: surface a session's queued ``ChildFinishedEvent``(s) by running
        a no-user-text turn, narrating the result for a DETACHED parent. Drains ONLY the child rail
        (``rails={"child"}``) so it can't consume a queued supervisor job event into this headless noop
        turn (the symmetric half of the per-rail scoping). Returns None when no child event is queued.

        SOFT-3071 symptom #1: this wake no longer forces ``Callbacks.noop()``. It asks the platform's
        :class:`WakeStreamHook` first, so the host's resumed turn can stream into the surface the user
        is actually watching; ``_begin_wake_stream`` falls back to noop when no platform installed a
        hook (CLI, cron, daemon, tests) or when the hook declines. The old comment on ``inject_child_turn``
        — "forced noop callbacks keep a headless wake from streaming to a stale/detached client" — was
        the right instinct pointed at the wrong problem: the fix for a DETACHED client is that
        publishing to an unsubscribed session is a no-op, not that the turn must be mute. Resolved
        BEFORE the queue check would be wrong: no queued event means no turn, so there is nothing to
        open a response for.

        SOFT-2536: an empty in-RAM queue is no longer proof there is nothing owed — after a restart the
        event lives only in the ``child_finished_events`` outbox. So the empty case falls through to a
        cheap ``LIMIT 1`` existence read (OUTSIDE ``_pending_lock``, which forbids I/O) and only then
        returns None. This is the hook that makes a post-restart child wake reach ``run_turn``'s lazy
        rehydrate. The "returns None ⇒ no LLM call" contract is preserved exactly: nothing owed on
        EITHER store still returns None without running a turn.

        SOFT-2536 review (F): the queue check, the DB probe AND the ``run_turn`` call all happen under
        ``lock_for(session_id)``. Two children finishing near-simultaneously for one parent spawn two
        delivery workers; unlocked, the loser's probe read undrained rows that the WINNER was already
        draining inside its own ``lock_for``, so the loser returned "owed", entered ``run_turn``, blocked
        on the lock, and drained nothing. The wasted turn itself is free (empty ``text`` + empty
        ``fold_prefix`` short-circuits to ``"(empty input)"`` with no LLM call) — but ``run_turn`` calls
        ``get_or_create_agent`` BEFORE the drain, which cold-rebuilds a parent that fell out of the LRU
        and can then EVICT A PEER SESSION: ``_on_evict`` runs ``interrupt()`` + ``close()``, burning a
        memory-extract LLM call and costing that peer its warm state. Holding the lock makes the loser
        wait for the winner's stamp, re-probe, see nothing owed, and return ``None`` before any agent is
        built.

        Safe by construction: ``lock_for`` returns a REENTRANT ``RLock`` (see its docstring — "Reentrant
        so a caller already holding the lock can call into ``run_turn`` again without deadlocking"), and
        ``run_turn`` acquires that same lock, so holding it across the call is the documented pattern, not
        a lucky accident. The nesting order is preserved too: ``lock_for`` takes ``_pending_lock``
        internally and returns, and the DB probe runs with only the session RLock held — never inside
        ``_pending_lock``, whose no-I/O rule stands.

        TRADEOFF, stated plainly (this was a judgment call): this method could previously return fast and
        can now BLOCK for the full duration of an in-flight turn on that session before returning ``None``.
        Delivery-worker threads are unbounded (one per finished child), so a burst of children on one busy
        parent parks that many daemon threads on the lock. Accepted: they are daemon threads doing nothing
        but waiting, and the alternative is a wasted agent rebuild that can evict — and thereby forcibly
        close — an unrelated live session.

        A falsy ``session_id`` takes ``nullcontext``, mirroring ``run_turn``'s LOW-12 posture exactly: such
        a wake owns no queue and no rows, so the only effect of locking would be to allocate it an entry in
        the shared ``""`` bucket.
        """
        with self.lock_for(session_id) if session_id else nullcontext():
            with self._pending_lock:  # SOFT-1902 C3
                # A worker may have been queued before stop_session set the fence. Re-check while
                # owning the parent lock: if delivery won the lock first, close waits it out; if
                # close fenced first, delivery dies here before any DB probe or cold resume.
                if session_id in self._session_wake_fences:
                    return None
                lifecycle = self._lifecycle_for_locked(session_id)
                if lifecycle.force_depth > 0:
                    return None
                lifecycle_token = SessionLifecycleToken(session_id, lifecycle.epoch)
                queued = bool(self._pending_children.get(session_id))
            if self._wake_refused_parked(session_id, "child"):
                return None
            if not queued:
                try:
                    owed = bool(self._state_db.list_undrained_child_events(session_id, limit=1))
                except Exception:  # noqa: BLE001 — a failed probe must not crash a wake; behave as before
                    logger.exception("undrained child-event probe failed for session=%s", session_id)
                    owed = False
                if not owed:
                    return None
            ctx = GatewayContext(session_id=session_id, text="", lifecycle_token=lifecycle_token)
            return self.run_turn(ctx, callbacks=self._begin_wake_stream(session_id, "child"), rails={"child"})

    def inject_host_tool_turn(self, session_id: str) -> ResultDict | None:
        """Wake one session with queued or durably owed terminal host-tool result(s)."""
        with self.lock_for(session_id) if session_id else nullcontext():
            with self._pending_lock:
                # SOFT-3570/3571: a close/logout fence kills the wake before any DB probe, so a
                # torn-down session never resurrects on a durably-owed local run.
                if session_id in self._session_wake_fences:
                    return None
                lifecycle = self._lifecycle_for_locked(session_id)
                if lifecycle.force_depth > 0:
                    return None
                lifecycle_token = SessionLifecycleToken(session_id, lifecycle.epoch)
                queued = bool(self._pending_host_tools.get(session_id))
            if self._wake_refused_parked(session_id, "host_tool"):
                return None
            if not queued:
                try:
                    owed = bool(
                        self._state_db.list_terminal_undelivered_local_script_runs(session_id=session_id, limit=1)
                    )
                except Exception:  # noqa: BLE001 — failed probe cannot fabricate a delivery
                    logger.exception("local-script delivery probe failed for session=%s", session_id)
                    owed = False
                if not owed:
                    return None
            ctx = GatewayContext(session_id=session_id, text="", lifecycle_token=lifecycle_token)
            return self.run_turn(
                ctx,
                callbacks=self._begin_wake_stream(session_id, "host_tool"),
                rails={"host_tool"},
            )

    def _admit_branch_source(self, source_session_id: str) -> None:
        """May ``source_session_id``'s conversation be carried into another session? (SOFT-2617)

        The one chokepoint for ``fork_session`` (both source branches), ``detach_context`` and
        ``load_context``. Read-only, and called BEFORE any side effect — before
        ``get_or_create_agent``, before ``_effective_persona``, before ``create_session`` — so a
        refusal mints no session row, builds no agent, and evicts no LRU peer.

        The one rule left is the containment rule (SOFT-2364): a delegated worker's conversation must
        not escape into a free-standing session. (The research-brief refusal went with the brief,
        LEDGER_ONLY.md.)

        Raises
        ------
        SessionNotFoundError
            The source names no row.
        DelegateLineageError
            The source is a delegated worker.
        BranchAdmissionError
            The session read faulted. Fail-closed: the check could not be completed.
        """
        try:
            row = self._state_db.get_session(source_session_id)
        except Exception as exc:  # noqa: BLE001 — a governance preflight must fail CLOSED
            # Type name only in the message — a SQLAlchemy DBAPIError's str() carries the host,
            # port and database user, and this message is rendered verbatim to the user by the CLI.
            logger.error("branch refused: could not read source session %s: %r", source_session_id, exc, exc_info=True)
            raise BranchAdmissionError(source_session_id, type(exc).__name__) from exc

        if row is None:
            raise SessionNotFoundError(source_session_id)
        if row.get("spawn_kind") == "delegate":
            raise DelegateLineageError(source_session_id)

    def load_context(self, session_id: str, source_session_id: str) -> str:
        """j10 ``/load-context``: inject ``source_session_id``'s compact context chain into the
        CURRENT (``session_id``) agent.

        Resolves the live agent for ``session_id`` (rehydrating it if it fell out of the LRU)
        and delegates to ``ScigentAgent.load_session_context``. Cross-project loads are permitted
        — the CLI gates on the user. Returns the injected narrative, or "" when the source has
        no context chain (the caller surfaces a graceful message).

        When the source is resident in the LRU with live messages, its LIVE in-memory view is
        loaded via the in-memory chain= path (its durable chain lags, only advancing at
        compression/close), so a hot source isn't read stale; an absent/empty source reads cold.

        SOFT-2617: refuses a brief-bearing or delegated SOURCE, BEFORE ``get_or_create_agent``
        resolves the target — that call rehydrates a cold target into the LRU and, for an unknown
        id, mints a whole new session (``:629``), so a guard below it would refuse only after
        paying both. The source is what is admitted, not the target: the conversation flows out of
        the source, and a brief on the TARGET must not block a legitimate load. This method carries
        a transcript exactly as ``/fork`` and ``/detach`` do — ``live_context_chain`` serializes the
        source's whole ``_messages`` — so ``/new`` + ``/load-context`` was byte-equivalent to
        ``/detach`` until this guard existed."""
        self._admit_branch_source(source_session_id)
        agent = self.get_or_create_agent(GatewayContext(session_id=session_id))
        src = self._agents.get(source_session_id)
        if src is not None and src._messages:
            # Hot source: its durable chain lags (only advances at compression/close), so load its
            # LIVE in-memory view via the in-memory chain= path (load_session_context collapses it if
            # over budget). A read, not a switch — do NOT bump the source's LRU position.
            return agent.load_session_context(source_session_id, chain=src.live_context_chain())
        return agent.load_session_context(source_session_id)  # cold: durable-chain read (unchanged)

    def detach_context(self, session_id: str) -> str | None:
        """j10 ``/detach``: fork the conversation into a FRESH session carrying where it left off.

        Copies the OLD session's ENTIRE in-memory transcript (``_messages``) VERBATIM into a new
        session — no DB chain query, no compression: the working context (loaded layer + live
        turns, whatever compression has already done to it) is exactly what's in ``_messages``.
        Mints a NEW session under the same user/project with ``parent_session_id`` set to the OLD
        one — STRICTLY lineage: ``inherit_context=False`` keeps the new session OFF the old
        ``session_contexts`` chain (the carried in-memory transcript IS its starting context, not
        a shared chain link — sharing the chain is the /fork behaviour). Seeds it
        (``carry_messages`` — in-memory, not re-persisted) and returns the NEW session id to switch
        to. The OLD session is left open and resumable. Returns ``None`` when the old session has
        no messages (nothing to carry); the caller stays put.

        Refuses a delegated source (SOFT-2364) or a brief-bearing one (SOFT-2617)."""
        # SOFT-2617 moved BOTH refusals above get_or_create_agent. The SOFT-2364 rationale is
        # unchanged and still applies — refuse BEFORE the message-less early return below, since a
        # delegate row is usually message-less at the moment someone reaches for it and returning
        # None there would surface as the CLI's "nothing to detach", a containment refusal
        # disguised as a cosmetic no-op. What changed is that the check no longer reads the AGENT's
        # restored spawn_kind: building that agent for a cold source performs partition writes and
        # an _insert that can evict a live peer from the LRU, and for an unknown id
        # get_or_create_agent falls through to new_session and mints a real row (:629) — all before
        # a refusal that is supposed to be free. The preflight reads the row directly instead, so a
        # refused /detach touches nothing.
        self._admit_branch_source(session_id)
        old = self.get_or_create_agent(GatewayContext(session_id=session_id))
        if not old._messages:
            return None
        # Lineage-only parent link: record the spawn relationship (spawn_kind='detach'), but
        # inherit_context=False keeps the chain fresh (no context_id copy from the parent).
        # SOFT-2058: carry the source persona into the detached session — /detach continues the SAME
        # conversation verbatim, so becoming host mid-conversation would be wrong (its "fresh" semantics
        # are about the context chain, not identity). Persist the effective id so the row matches the agent.
        detached_persona, _ = self._effective_persona(old.active_agent_id)
        new_sid = self._state_db.create_session(
            user_id_int=old.profile.user_id_int,
            project_id_int=old.profile.project_id_int,
            parent_session_id=session_id,
            spawn_kind="detach",
            inherit_context=False,
            active_agent_id=detached_persona,
        )
        agent = self._make_agent(
            GatewayContext(user_id=old.profile.user_id, project_id=old.profile.project_id),
            session_id=new_sid,
        )
        self._insert(agent)
        # DEEP-copy the transcript so the new agent can't mutate the old session's — a shallow ``dict(m)``
        # would still share the nested content LISTS, so an in-place block edit (e.g. the k6 compression
        # evictor) on either side would bleed across. Pure RAM op over small JSON-ish dicts.
        agent.carry_messages(copy.deepcopy(old._messages))
        return new_sid

    def fork_session(self, session_id: str) -> str:
        """Fork ``session_id`` (X) into an independent peer session (Y) — the ``git checkout -b`` of
        sessions. X stays live and returnable via ``switch_session``; Y is a brand-new session that:

        1. inherits X's durable context chain — the shared SUMMARY deltas. ``create_session(parent=X)``
           points Y at X's tip; ``fork_raw_context_tip`` then gives Y its OWN copy if that tip is a RAW,
           so X's raw lifecycle can't disturb Y. Context truth is the ``session_contexts`` traversal from
           the tip, NOT the ``parent_session_id`` FK (lineage only).
        2. owns a COMPLETE transcript: X's messages-table rows are CLONED to Y, so a cold rehydrate of Y
           is a plain ``load_transcript`` — no chain stitching, no fork marker, no lost pre-fork history.
        3. mirrors X's live in-memory state ONLY when X is hot (the agent's private fields hold the loaded
           layer / compressed view / skills the DB doesn't). A COLD source has no live view to mirror, so
           Y just rehydrates from the cloned table — the same fidelity X itself has on a cold resume.

        Source resolution is HOT-or-COLD, never rehydrated: a live source (in the LRU) is read from its
        in-memory fields; a COLD source is read DB-side only — we never instantiate or cache it, since its
        sole contribution is durable state we're cloning anyway (rehydrating it would waste a full build
        AND evict a live peer from the LRU to hold a session we never run).

        Returns the new session id Y (the CLI swaps the active session to it). Raises
        ``SessionNotFoundError`` for an unknown id.
        """
        # SOFT-2364 + SOFT-2617: refuse a delegate or brief-bearing source BEFORE anything else —
        # before the residency read below, before _effective_persona, and before create_session,
        # which commits in its own transaction and would leave an orphan row behind a later guard.
        #
        # ONE call, ABOVE the hot/cold split, and the placement is load-bearing in both directions.
        # An earlier revision put a call inside each branch so the two could be mutation-tested
        # independently; that read well and was wrong. It left `move_to_end` either before the
        # guard (promoting a REFUSED source to MRU, changing which peer the next capacity-triggered
        # _insert evicts) or after it — and "after" opened a worse hole: the two admission DB reads
        # sit between capturing `x` and promoting it, and a concurrent _insert (e.g.
        # retain_completed_delegate) can evict and CLOSE that source in the gap, so move_to_end
        # raises KeyError on a session the caller still holds. Admitting first shrinks the window
        # back to the original get/move_to_end adjacency and lets residency be decided on a fresh
        # read: a source evicted during admission simply takes the cold path, which is correct.
        # (The pre-existing get -> move_to_end race is narrowed to its original width, not closed.)
        self._admit_branch_source(session_id)
        x = self._agents.get(session_id)
        if x is not None:
            self._agents.move_to_end(session_id)  # forking touches a PERMITTED source — keep it MRU
            user_id_int, project_id_int = x.profile.user_id_int, x.profile.project_id_int
            source_persona = x.active_agent_id
            y_ctx = GatewayContext(user_id=x.profile.user_id, project_id=x.profile.project_id)
        else:
            # The COLD branch is the one SOFT-2364's AC #2 names: it reads the row directly and
            # never builds the SOURCE agent, so the bounded restore in _make_agent cannot cover it.
            # _admit_branch_source (above the split) raises SessionNotFoundError for an unknown id
            # itself, so the None check below is a type narrowing for the reads that follow, not a
            # second guard — the refusal has already happened by then. It is also reached when a
            # HOT source was evicted mid-admission, which is exactly the fallback that makes
            # admitting before the residency read safe.
            row = self._state_db.get_session(session_id)
            if row is None:
                raise SessionNotFoundError(session_id)
            user_id_int, project_id_int = int(row["user_id"]), int(row["project_id"])
            source_persona = row.get("active_agent_id")
            y_ctx = GatewayContext()  # single-tenant MVP: local/default → 1/1

        # SOFT-2058: persist the source's EFFECTIVE persona so Y's row and the in-memory agent _make_agent
        # rebuilds from it always agree — including an unregistered stored id (normalized to host on both
        # sides). A hot source's active_agent_id is already effective; a cold source's raw row value is not.
        active_agent_id, _ = self._effective_persona(source_persona)

        y_sid = self._state_db.create_session(
            user_id_int=user_id_int,
            project_id_int=project_id_int,
            parent_session_id=session_id,
            spawn_kind="fork",
            inherit_context=True,  # a fork SHARES the parent's context chain (the DAG tip); /detach does not
            active_agent_id=active_agent_id,
        )
        self._state_db.fork_raw_context_tip(session_id, y_sid)  # raw tip → Y's own copy; summary tip shared
        self._state_db.clone_session_messages(
            session_id, y_sid
        )  # ASYNC book-keeping: populate Y's session_messages join (shared content rows)
        y = self._make_agent(y_ctx, session_id=y_sid)  # (its rehydrate is empty until the async clone lands)
        if x is not None:
            # HOT source → overlay its exact live in-memory view, INCLUDING the flush cursor: the clone
            # copies X's join entries, so mirroring the cursor means Y re-flushes nothing already-shared and
            # persists only what lies past it (X's unpersisted in-flight tail, if any, + Y's post-fork turns).
            # DEEP copy: Y owns a fully independent transcript — the nested content LISTS and their block
            # dicts are cloned, not aliased. An in-place mutation on either peer (e.g. the compression evictor
            # rewriting a tool_result block to a breadcrumb) then can never bleed across the fork boundary.
            # It's a pure RAM op over small JSON-ish dicts, so the cost is negligible.
            with x._transcript_lock():
                messages = copy.deepcopy(x._messages)
                boundary = x._context_boundary_idx
                first_raw = x._first_raw_idx
                last_extract = x._last_extract_idx
                last_flushed = x._last_flushed_db_idx
                last_protocol_safe = x._last_protocol_safe_idx
                turn_id = x._turn_id
            with y._checkpoint_lock:
                y._commit_context(
                    messages,
                    boundary=boundary,
                    last_extract=last_extract,
                    last_flushed=last_flushed,
                    last_protocol_safe=last_protocol_safe,
                    first_raw=first_raw,
                )
            y._turn_id = turn_id
            # Preserve the source's live transcript-loaded dedupe state while retaining
            # the child's constructor seed. A registry reload can change a persona's
            # embeds between X and Y construction; replacement would drop a newly
            # embedded child name and allow a duplicate turn-prefix body.
            # Mutate IN PLACE, never rebind: ``y._skill_gate`` holds this exact set object by
            # reference (``SkillGate.__init__``), and ``_reconcile_loaded_skills_from_messages``
            # mutates the agent's. A rebind here silently gives the fork two divergent views —
            # the gate would keep reporting a manual resident after compression evicted its body,
            # leaving that tool permanently ungoverned in the fork (SOFT-3395).
            y._loaded_skills.clear()
            y._loaded_skills.update(set(x._loaded_skills) | set(y._embedded_skill_names))
        else:
            # COLD source → no live view to mirror; build Y from the source's DURABLE transcript NOW (read
            # it directly so Y is usable immediately, without waiting on the async clone that writes Y's own
            # join rows for later cold reloads). Fields mirror a fresh rehydrate of that transcript.
            src_rows = self._state_db.load_transcript(session_id)
            messages = [_message_from_row(r) for r in src_rows if is_model_history_row(r)]
            with y._checkpoint_lock:
                y._commit_context(
                    messages,
                    boundary=0,
                    last_extract=len(messages),
                    last_flushed=len(messages),
                    last_protocol_safe=len(messages),
                    first_raw=None,
                )
            y._turn_id = max((int(m.get("turn_id", 0) or 0) for m in messages), default=0)
            # A cold fork loads X's FLAT transcript (real turns, no loaded layer) — reset the loaded-context
            # cursors the constructor's chain-rehydrate (Y inherited X's tip via inherit_context) set against
            # a differently-sized list, or Y's first compression/close mis-slices [0:boundary] as protected
            # context and the RAW window against a phantom origin. The transcript is X's already-mined
            # history, so the extract cursor starts at its end (Y mines only its own post-fork turns).
        # Seed Y's durable turn high-water from the source's counter, so a cold reload BEFORE Y persists
        # its first turn still continues the counter (rather than restarting at 0 and reusing ids).
        self._state_db.set_last_turn_id(y_sid, y._turn_id)
        self._insert(y)
        return y_sid

    def branch_at_ledger_node(self, session_id: str, node_id: str) -> str:
        """User-initiated "Fork from here" on a session-ledger node. Returns the new session id.

        A plan-§3.0 ``branch`` fork (:func:`scigent.sessions.fork.branch_session`) of
        ``session_id`` cut at the node's SOURCE ANCHOR:

        1. the node is resolved in ``session_id``'s ledger;
        2. the scigent watermark is the last ``messages.id`` of the node's ``anchor.turn_id`` in the
           source transcript (so the fork keeps the whole turn the node came from), falling back to
           ``anchor.message_id``; a node with neither is ``unanchored`` and refused;
        3. ``branch_session(user_initiated=True)`` mints the fork row, its transcript prefix and its
           ledger prefix in one transaction — the explicit user action bypasses the
           ``SCIGENT_FORK_PRIMITIVE`` kill switch (automatic callers stay gated); the CLI transcript
           is offline-forked too when the node carries a CLI ``message_uuid``, otherwise the fork
           reseeds from its cloned scigent transcript;
        4. the fork's agent is built and made resident, like :meth:`fork_session`.

        Unlike ``fork_session`` this does NOT go through ``_admit_branch_source``; a
        delegated-worker source is still refused (``ForkError``, from ``branch_session``).

        In-flight source: while a turn of ``session_id`` is running, a node anchored to that
        running (newest) turn is refused with ``ForkError`` -- its watermark would cover only a
        partial flush and the fork would end on an unanswered user message. Nodes from completed
        turns fork normally.

        Ownership: this method performs NO owner check of its own. Every caller must enforce that
        the requesting principal owns ``session_id`` first (the Qt core does, via
        ``RealCore._require_owned``); a future web/CLI caller must do the same.

        Raises ``SessionNotFoundError`` for an unknown session, ``ValueError`` for an unknown or
        unanchored node, and :class:`~scigent.sessions.fork.ForkError` when the fork cannot be made.
        """
        from scigent.sessions.fork import ForkError, branch_session

        row = self._state_db.get_session(session_id)
        if row is None:
            raise SessionNotFoundError(session_id)
        node = self._state_db.get_ledger_node(session_id, node_id)
        if node is None:
            raise ValueError(f"ledger node {node_id} not found in session {session_id}")
        watermark = self._ledger_fork_watermark(session_id, node.anchor.turn_id, node.anchor.message_id)
        if watermark is None:
            raise ValueError(f"ledger node {node_id} is unanchored; there is no message to fork at")
        if node.anchor.turn_id is not None and self.is_running(session_id):
            newest_turn = max(
                (int(r["turn_id"]) for r in self._state_db.load_transcript(session_id) if r.get("turn_id") is not None),
                default=None,
            )
            if newest_turn is not None and int(node.anchor.turn_id) >= newest_turn:
                raise ForkError(
                    f"the turn ledger node {node_id} came from is still running; fork from it once it finishes"
                )
        new_sid = branch_session(
            self._state_db,
            session_id,
            message_watermark=watermark,
            forked_at_message_uuid=node.anchor.message_uuid,
            user_initiated=True,
        )
        x = self._agents.get(session_id)
        if x is not None:
            y_ctx = GatewayContext(user_id=x.profile.user_id, project_id=x.profile.project_id)
        else:
            y_ctx = GatewayContext()  # single-tenant MVP: local/default → 1/1, as fork_session's cold branch
        y = self._make_agent(y_ctx, session_id=new_sid)
        self._insert(y)
        return new_sid

    def _ledger_fork_watermark(self, session_id: str, turn_id: int | None, message_id: int | None) -> int | None:
        """The fork cut for a ledger anchor: MAX(messages.id) of ``turn_id`` in ``session_id``'s
        transcript, else ``message_id``, else None (unanchored)."""
        if turn_id is not None:
            ids = [
                int(r["id"])
                for r in self._state_db.load_transcript(session_id)
                if r.get("turn_id") is not None and int(r["turn_id"]) == int(turn_id) and r.get("id") is not None
            ]
            if ids:
                return max(ids)
        return int(message_id) if message_id is not None else None

    def switch_session(self, session_id: str, *, leaving: str | None = None) -> None:
        """Resolve ``session_id`` into the LRU so the caller can make it active — a hot cache hit
        (instant, touched as MRU) or a cold rehydrate from the State DB. First fires the outgoing
        session's leave-flush (skipped when ``leaving == session_id``). Raises ``SessionNotFoundError``
        for an unknown id. The gateway tracks no "active" session — the CLI owns that reference and
        swaps it after this returns. Works on any known session, live or closed.

        Concurrency: the LRU is shared with worker threads, so both branches are guarded.

        Hot branch — under ``_agents_lock``, exactly as ``get_or_create_agent`` does: a retained
        delegate (``retain_completed_delegate`` → ``_insert``) can popitem/reorder this OrderedDict
        from a worker thread that doesn't hold this session's ``lock_for``, so an unguarded
        ``in`` / ``move_to_end`` / ``[]`` sequence can hit a KeyError or a mutated-during-iteration
        RuntimeError. The leave-flush stays OUTSIDE the lock (it touches the *outgoing* session and
        probes ``is_running``, which must not be serialized behind LRU structure).

        Cold branch — the check-and-rehydrate must be atomic per session id, or two concurrent
        rehydrates of the same cold session both ``_make_agent`` and the second ``_insert`` silently
        replaces the first, orphaning a live agent that is never ``close()``d. The guard is the
        existing per-session ``lock_for``, NOT ``_agents_lock``: (a) ``_make_agent`` does DB +
        transcript work, and holding the *structural* LRU lock across it would stall every
        insert/evict process-wide; (b) ``lock_for`` is the only lock the *other* cold-rehydrate door
        (``run_turn`` → ``get_or_create_agent``, which acquires it around the whole turn) already
        shares, so a fresh per-session rehydrate lock would leave that door open. Double-checked:
        the fast hot path above pays nothing, so a hot switch is still non-blocking even while a
        turn holds the target's lock; only a cold switch waits."""
        self._flush_outgoing(leaving, exclude=session_id)
        hot = self._peek_hot(session_id)
        if hot is not None:
            return hot
        with self.lock_for(session_id):
            # Re-check: a racing switch (or a run_turn resume) may have rehydrated it while we waited.
            hot = self._peek_hot(session_id)
            if hot is not None:
                return hot
            if self._state_db.get_session(session_id) is None:
                raise SessionNotFoundError(session_id)
            lifecycle_token = self.capture_lifecycle_token(session_id)
            agent = self._make_agent(GatewayContext(), session_id=session_id)
            return self._commit_cold_resolution(agent, session_id, lifecycle_token)

    def is_superseded(self, session_id: str, agent: Any) -> bool:
        """True iff a DIFFERENT agent object is currently resident for ``session_id`` (SOFT-3289).

        The cross-object counterpart to ``_do_close``'s run-generation guard. That guard compares
        ``_run_generation`` on ONE agent object, so it catches "a newer run of the same agent
        superseded this close" and is blind to "a newer AGENT superseded it" — which is exactly what
        a resume produces: eviction pops the agent and spawns a daemon close, the user's next message
        cold-rehydrates a *new* object for the same session id, and the old thread's ``end_session``
        then lands on a row that is live again. The new object never advances the old one's counter,
        so only residency can tell them apart.

        Deliberately asymmetric about absence: NOT resident returns False, because that is the normal
        close (every teardown path pops the agent before closing it) and must still stamp the row.
        Only a *replacement* suppresses the write. Read under ``_agents_lock`` like every other
        access to the LRU, and identity-compared (``is``) — two agents for one session id are
        distinct objects by construction.
        """
        with self._agents_lock:
            resident = self._agents.get(session_id)
        return resident is not None and resident is not agent

    def _peek_hot(self, session_id: str) -> ScigentAgent | None:
        """LRU hot-hit lookup + MRU touch as ONE atomic step under ``_agents_lock`` (SOFT-2464), or
        ``None`` when the session isn't resident. Mirrors ``get_or_create_agent``'s hot branch."""
        with self._agents_lock:
            if session_id in self._agents:
                self._agents.move_to_end(session_id)
                return self._agents[session_id]
        return None

    def leave_session(self, session_id: str | None) -> None:
        """Public leave-flush seam (SOFT-2825): fire ``session_id``'s leave-flush without
        switching to another session. ``switch_session(leaving=…)`` couples the flush to an
        arrival, which the web platform doesn't have — it evicts a session from its live-stream
        LRU while the user stays elsewhere. Thin delegation to ``_flush_outgoing``, so the
        SOFT-1833 in-flight-turn guard and the not-resident/unknown no-ops are shared, not
        duplicated."""
        self._flush_outgoing(session_id)

    def close_session(self, session_id: str) -> None:
        """Session-end hook: run fact extraction, stamp the DB, remove from cache.

        Calls agent.close() which extracts durable facts from the transcript then
        marks the session ended. Idempotent — a session not in the cache (already
        evicted or unknown) is a no-op for extraction; end_session is still called
        as a best-effort DB stamp.

        The pop is under ``_agents_lock`` like every other structural mutation (SOFT-2849). It used
        to be bare, which was survivable while the only caller was the CLI's single-threaded
        ``/exit``; this PR makes the method reachable from concurrent session-host callers (four
        ``stop_session`` paths) and from a process-exit hook, and an unguarded pop
        racing :meth:`close_all`'s drain is enough to raise a
        KeyError inside the SWEEP — aborting the loop and silently dropping every remaining
        session's extraction, i.e. exactly the guarantee this change ships. The close itself stays
        OUTSIDE the lock: it runs an extract LLM, and holding the structural LRU lock across that
        would stall every insert/evict process-wide.
        """
        with self._agents_lock:
            agent = self._agents.pop(session_id, None)
        if agent is not None:
            agent.close()
        else:
            try:
                self._state_db.end_session(session_id)
            except Exception:  # noqa: BLE001
                pass
        # Plan 1.6: close the session's persistent CLI process (no-op when flags off).
        self._release_live_session(session_id)
        self._code_dev_detach(session_id)  # code-dev plan I6: release its daemon group hold
        # Prune any live span for this session unconditionally (a no-op if absent, so the
        # already-evicted / unknown branch prunes too), so a turn that died without a terminal
        # beat doesn't leak an entry in the live index (obs4 / SOFT-1709 nit).
        from scigent.kernel.activity import live_span_index

        live_span_index.discard(session_id)

    def search_sessions(self, query: str, *, session_id: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
        """NL session discovery for ``/recall`` — find a past session by what it was about.

        Resolves the requesting PROJECT from the ACTIVE session (``session_id``) so results are scoped
        to that project, then delegates to ``StateDB.search_sessions``. ``project_id`` is user-specific
        (``projects.user_id`` + ``UNIQUE(user_id, name)``), so project scope is inherently per-user — no
        cross-user leak — and recall stays within the work you're doing, not every project you own.
        The ROW is the authority (see the comment below); the resident agent's profile is only the
        fallback for a session with no row at all, then the single-tenant default (project 1). LRU order
        is left untouched — a search is not a use of the active session. The gateway's ``ModelRouter`` is
        threaded down as the metered seam the semantic channel embeds the query through (``StateDB`` has
        no router of its own)."""
        # SOFT-3147: this used to prefer a RESIDENT agent's ``profile.project_id_int`` and consult the
        # row only when the session was COLD. That precedence is harmless for a project MOVE — the route
        # writes the row and repoints the agent inside one critical section, so the two agree — but it
        # is wrong the moment they can DISAGREE, which is precisely what a project DELETE used to
        # produce: ``delete_project`` reparents the session rows onto ``default`` while the live agent
        # kept the deleted id, so ``/recall`` searched a partition with no sessions in it and returned
        # nothing in a session that looked completely normal. Evicting the session "fixed" it, which is
        # what made it read as a flake rather than a bug.
        #
        # Preferring the row is not a new rule, it is the one ``_make_agent`` already states for every
        # rebuild ("on a REHYDRATE the row owns the partition, not the caller's context", SOFT-2993):
        # ``sessions.project_id`` is what every writer of a session's project updates, and the resident
        # profile is a construction-time cache of it. Reading the cache first could only ever win by
        # being STALE. This is now a second line of defence — the web routes repoint residents on both
        # delete and rename, so the two normally agree — but it is the cheap one that also covers a row
        # moved by another process, and a repoint the route could not reach.
        #
        # Cost: one indexed primary-key SELECT that the cold path already paid, in front of a query that
        # runs a full-text scan AND embeds the query through the metered router. It is noise here, and
        # there is no cheaper way to notice a stale resident value than to read the value it caches.
        project_id = 1
        row = self._state_db.get_session(session_id) if session_id else None
        if row is not None:
            project_id = int(row["project_id"])
        else:
            # No row (an unknown id, or one deleted underneath a still-resident agent): fall back to
            # the profile rather than silently widening the search to project 1.
            agent = self._agents.get(session_id) if session_id else None
            if agent is not None:
                project_id = agent.profile.project_id_int
        return self._state_db.search_sessions(query, project_id, router=self._router, limit=limit)

    def list_mru_sessions(self, *, session_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """`/switch` with no id — LOCAL targeting: the requesting user's sessions resident IN THE LRU,
        most-recently-used first. The SET (which ids, MRU order, user-scoping) is read straight from the
        in-memory cache (hot + parked agents) — this is exactly what you can switch back to instantly.
        ``_agents`` is move-to-end on use, so ``reversed`` is MRU-first; the ACTIVE session is excluded
        (you're already in it) and the user is taken from its in-memory profile. Delegate children are
        excluded too (SOFT-2094): a ``spawn_kind='delegate'`` worker is never a switch target even when
        rehydrated into the LRU by id — matching the recent_sessions/search_sessions suppression so a
        delegate never leaks into any listing surface. ``/fork`` + ``/detach`` peers stay listed. LRU
        order is left untouched — listing is not a use.

        Each row then carries the tip-context ``tags`` + the project identity/label pair (one batched
        ``StateDB.session_display_meta`` lookup over the resident ids), so the listing renders the SAME
        shape as ``/recall`` — you can see what each session was about before switching. (DB-wide recency
        discovery still lives in ``recent_sessions``.) A session with no checkpoint yet has ``tags=None``."""
        active = self._agents.get(session_id) if session_id else None
        user_id = active.profile.user_id_int if active is not None else 1
        rows: list[dict[str, Any]] = []
        for sid in reversed(self._agents):
            if sid == session_id:
                continue
            agent = self._agents[sid]
            if agent.profile.user_id_int != user_id:
                continue
            if agent.spawn_kind == "delegate":
                # SOFT-2094: a delegate worker is not a switch target (it belongs in the SubagentsPanel),
                # so it never appears in /switch even when rehydrated into the LRU by id. Filtered BEFORE
                # the limit cap so it can't consume a slot. Mirrors the recent_sessions/search_sessions
                # suppression; /fork + /detach peers (and roots) stay listed.
                continue
            rows.append({"id": sid, "project_id": agent.profile.project_id_int})
            if len(rows) >= limit:
                break
        # Enrich with the display title + tip-context tags + project name (one query) so /switch shows
        # what each session was about, mirroring /recall. The SET above stays a pure in-memory read.
        meta = self._state_db.session_display_meta([r["id"] for r in rows])
        for r in rows:
            m = meta.get(r["id"], {})
            r["title"] = m.get("title")
            r["tags"] = m.get("tags")
            # BOTH halves of the project, carried verbatim so this shape stays identical to
            # /recall's (``StateDB._recall_row``): ``project_name`` is the immutable identity and
            # ``project_display_name`` the label. The renderer picks via :func:`project_label`; see
            # its docstring for why the choice is made at the boundary and not here.
            r["project_name"] = m.get("project_name")
            r["project_display_name"] = m.get("project_display_name")
        return rows

    def recent_sessions(
        self,
        *,
        session_id: str | None = None,
        caller_user_id: str | None = None,
        limit: int = 20,
        include_archived: bool = True,
    ) -> list[dict[str, Any]]:
        """`/recall` with no query — DB-backed discovery of the user's recent sessions (newest first),
        spanning cold sessions the LRU has long since dropped.

        When ``caller_user_id`` is provided, resolves to that user's ``users.id`` via
        ``_get_or_create_user`` and scopes the query to it. Otherwise falls back to today's
        derivation: hot agent profile → session row → single-tenant default (user_id=1).
        The active session itself is NOT excluded (it's a durable listing, not a switch target).
        LRU order untouched.

        Args:
            session_id: Optional active session id used to derive the scoping user when
                ``caller_user_id`` is not given.
            caller_user_id: Identity string (email under Phase B, ``"local"`` for CLI/unauthed).
                When set, scopes the listing to this caller's sessions. Overrides
                ``session_id``-derived scope.
            limit: Max rows to return.
            include_archived: Include archived rows. Defaults true for CLI/internal compatibility.

        Returns:
            List of session-summary dicts, ordered by recency.
        """
        if caller_user_id is not None:
            # READ path — do NOT mint a users row here. state_db._get_or_create_user's own
            # contract (state/db.py:462-467) reserves creation for session-init sites so a
            # stray caller string can't enumerate. If the identity hasn't been registered
            # yet (e.g. Phase A cookie exists but on_login hasn't fired against this DB),
            # they simply have no sessions — return an empty list.
            user_id = self._state_db.get_user_id(caller_user_id)
            if user_id is None:
                return []
            return self._state_db.recent_sessions(user_id, limit=limit, include_archived=include_archived)
        # Fallback: today's behavior — derive user from session_id or the active agent.
        # Default to the ``local`` seed row rather than a hard-coded id=1: on a shared
        # postgres cluster where prior test runs left ``users`` populated, the seed's
        # ``ON CONFLICT DO NOTHING`` can skip and the freshly-minted ``local`` row lands
        # at a different id — the hard-coded 1 then filters for someone else's sessions.
        local_id = self._state_db.get_user_id("local")
        user_id = local_id if local_id is not None else 1
        agent = self._agents.get(session_id) if session_id else None
        if agent is not None:
            user_id = agent.profile.user_id_int
        elif session_id is not None:
            row = self._state_db.get_session(session_id)
            if row is not None:
                user_id = int(row["user_id"])
        return self._state_db.recent_sessions(user_id, limit=limit, include_archived=include_archived)

    def seed_session_title(self, session_id: str, title: str) -> bool:
        """See :class:`~scigent.gateway.contract.Gateway`. A thin pass-through to the state DB's
        ``title IS NULL``-guarded UPDATE — the first-writer-wins policy lives there, so this adds
        no gateway-side condition (and touches no LRU/agent state)."""
        return self._state_db.seed_session_title(session_id, title)

    def live_activity(self) -> list[dict[str, Any]]:
        """Fleet view: one row per live session — what each concurrent agent is doing right now.

        See :class:`~scigent.gateway.contract.Gateway`. The session universe is this gateway's
        resident LRU (in-process is the only transport now — ps7-d retired the daemon fleet).
        Per session: ``persona`` from the hot agent's ``active_agent_id`` (falling back to
        the ``sessions`` row for a session that fell out of the LRU); ``current_span`` from
        :data:`~scigent.kernel.activity.live_span_index` (the tool executing this instant, or
        ``None`` when thinking / between tools); ``status`` from :meth:`is_running` (the
        per-session lock is the in-flight signal). Pure read — no LRU reordering, no agent
        mutation."""
        from scigent.kernel.activity import live_span_index

        # Snapshot the LRU once (pure read, immune to concurrent LRU mutation by turn threads —
        # GIL-safe today but latent under free-threaded Python).
        agents = dict(self._agents)
        rows: list[dict[str, Any]] = []
        for sid in agents:
            persona = agents[sid].active_agent_id
            span = live_span_index.current(sid)
            status = "running" if self.is_running(sid) or self.has_active_ingress(sid) else "idle"
            rows.append({"session_id": sid, "persona": persona, "current_span": span, "status": status})
        return rows

    def background_activity(self, session_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        """See :class:`~scigent.gateway.contract.Gateway`. This session's delegate children + local
        script runs as transport-neutral, ``kind``-tagged rows, newest-first, capped at ``limit``.
        Pure read — SELECTs only, no LRU/agent mutation. The web adapter maps these neutral rows to the
        omnigent ChildSessionSummary panel shape (``scigent/delegation/child_sessions.py``).

        The read model itself lives on :meth:`StateDB.background_activity` (SOFT-2071) so the
        ``list_background_activity`` agent tool shares it; this stays on the Gateway contract so the web
        adapter never reaches into ``_state_db`` directly."""
        return self._state_db.background_activity(session_id, limit=limit)

    def _delegate_live_span(self, child_id: str) -> str | None:
        """A delegate child's current span, read straight from the process-global index. Delegate
        workers run outside this gateway's LRU/registry, so :meth:`live_activity`'s session universe
        never lists them — but their ACTIVITY beats still land in :data:`live_span_index` keyed by the
        child's session id. That index is therefore the reliable in-process live signal for a child."""
        from scigent.kernel.activity import live_span_index

        return live_span_index.current(child_id)

    def session_activity(self, session_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        """See :class:`~scigent.gateway.contract.Gateway`. The web Agents-panel read (SOFT-1832 v2): this
        session's *tree*, live-enriched. Composes the durable :meth:`background_activity` (delegate
        children + background runs) with the live-span index, and PREPENDS a ``kind='self'`` row for
        the host session so the panel's MAIN row is LIVE (current persona + ``current_span`` + status),
        not a static snapshot.

        Per row, over ``background_activity``: a ``delegate`` row is enriched with its live
        ``current_span``/``live_status`` (read directly from the process-global span index — delegate
        workers live outside the LRU/registry) and the raw ``last_message_content`` of its latest
        message (the web adapter flattens it to a preview); ``local_script`` rows stay durable
        (not sessions — no live span, no transcript). The self row is always present (even for a
        session with no children/jobs → exactly one clean row). Pure read — no LRU/agent mutation.

        Kept OFF :meth:`background_activity` on purpose: that durable read still feeds the
        ``list_background_activity`` agent tool, which must not see a synthetic self row or the live
        coupling. The web adapter maps these rows to the ChildSessionSummary panel shape
        (``scigent/delegation/child_sessions.py``)."""
        rows: list[dict[str, Any]] = [self._self_activity_row(session_id)]
        # Code-dev plan I6: a code session's rows carry the directories (the self row its own, each
        # delegate its own plus the parent's, so the mapper can show it relative: ``./sub``).
        parent_dir = self._session_active_dir(session_id)
        if parent_dir is not None:
            rows[0]["active_dir"] = parent_dir
        for row in self._state_db.background_activity(session_id, limit=limit):
            if row.get("kind") == "delegate":
                span = self._delegate_live_span(row["id"])
                row = {
                    **row,
                    "current_span": span,
                    # A live span is the positive "running" signal for a child; None means "no live
                    # signal", so the mapper falls back to the durable exit_reason (busy iff not terminal).
                    "live_status": "running" if span is not None else None,
                    "last_message_content": self._last_message_content(row["id"]),
                }
                if parent_dir is not None:
                    row["parent_active_dir"] = parent_dir
                    row.setdefault("active_dir", self._session_active_dir(row["id"]))
            rows.append(row)
        return rows

    def _session_active_dir(self, session_id: str) -> str | None:
        """The session row's ``active_dir`` (code sessions only), else ``None``. Pure read."""
        try:
            row = self._state_db.get_session(session_id)
        except Exception:  # noqa: BLE001 - a display field never fails the activity read
            return None
        value = (row or {}).get("active_dir")
        return value if isinstance(value, str) and value else None

    def _self_activity_row(self, session_id: str) -> dict[str, Any]:
        """The host session's own ``kind='self'`` activity row, derived DIRECTLY for this one
        session (not by enumerating the fleet): persona via :meth:`active_agent_id` (resident agent,
        else the DB row); ``current_span`` from the live-span index; ``status`` from :meth:`is_running`.
        Mirrors :meth:`live_activity`'s per-session derivation."""
        from scigent.kernel.activity import live_span_index

        persona = self.active_agent_id(session_id)
        span = live_span_index.current(session_id)
        status = "running" if self.is_running(session_id) or self.has_active_ingress(session_id) else "idle"
        return {"kind": "self", "id": session_id, "active_agent_id": persona, "current_span": span, "status": status}

    def _last_message_content(self, session_id: str) -> Any:
        """The raw (decoded) ``content`` cell of a child session's most recent message, sourced through
        the single message-loading path (:meth:`transcript`, newest-first, LIMIT 1) — a string or an
        Anthropic block-list, or ``None`` when the child has no message yet. Flattening to a one-line
        preview is the web adapter's job (presentation), so this stays a neutral pass-through."""
        page = self.transcript(session_id, limit=1, order="desc")
        return page.rows[0].get("content") if page.rows else None

    def session_exists(self, session_id: str) -> bool:
        """See :class:`~scigent.gateway.contract.Gateway`. A cheap DB EXISTS (never a transcript load);
        matches the "known session" test switch/fork use, so a web ``require_session`` agrees with
        what the gateway considers resumable. Unknown id → False."""
        return self._state_db.session_exists(session_id)

    def session_owner(self, session_id: str) -> str | None:
        """Return the owning ``users.name`` for this session, or None."""
        return self._state_db.get_session_owner(session_id)

    def active_agent_id(self, session_id: str) -> str:
        """See :class:`~scigent.gateway.contract.Gateway`. Prefers the resident (hot) agent's
        ``active_agent_id``, else the DB row's authoritative value; unknown/unset → ``"scigent_host"``.
        The SINGLE source of this derivation — :meth:`_self_activity_row` calls it rather than
        keeping a second copy, so the activity feed and the ``/agent`` endpoint cannot drift."""
        agent = self._agents.get(session_id)
        if agent is not None:
            return agent.active_agent_id
        return (self._state_db.get_session(session_id) or {}).get("active_agent_id") or "scigent_host"

    def transcript(
        self,
        session_id: str,
        *,
        limit: int | None = None,
        order: Literal["asc", "desc"] = "asc",
        after: int | None = None,
    ) -> TranscriptPage:
        """See :class:`~scigent.gateway.contract.Gateway`. Windows the transcript at the DB (cursor +
        N+1 ``has_more``) rather than loading the whole thing and slicing in Python, and maps each raw
        row to a neutral message dict — the ``_message_from_row`` decode (content block-lists /
        tool_calls) PLUS the row ``id`` (== ``message_id``), which is the ``after`` cursor a caller
        pages with (``_message_from_row`` alone drops it). Unknown id / empty → an empty page."""
        rows, has_more = self._state_db.load_transcript_page(session_id, limit=limit, order=order, after=after)
        return TranscriptPage(rows=[self._transcript_row(r) for r in rows], has_more=has_more)

    @staticmethod
    def _transcript_row(row: dict[str, Any]) -> dict[str, Any]:
        """A raw ``messages`` row → the neutral, key-pinned message dict the web adapter maps: the
        decoded ``role``/``turn_id``/``content`` (+ thinking/tool_calls when present) plus the ``id``
        cursor. Reusing ``_message_from_row`` keeps decoding on the one message-loading path."""
        msg = _message_from_row(row)  # already a fresh dict — mutate in place, no second copy
        msg["id"] = row["id"]
        # SOFT-2270: carry the user-text offset so messages_to_items can strip the injected prefix
        # from the reload bubble (present only on prefixed user rows; None everywhere else).
        msg["content_offset"] = row.get("content_offset")
        # SOFT-3658: present ingress, including "", is the authorship proof used by the web
        # projection. Keep it out of `_message_from_row`, whose output is model-facing history.
        msg["ingress_text"] = row.get("ingress_text")
        # SOFT-3071: the thought's measured span, carried the same way and for the same reason — it
        # is a DISPLAY attribute of the row, not part of what the model is re-sent, so it rides here
        # rather than in `_message_from_row` (whose output IS the kernel's model-facing transcript).
        msg["thinking_duration_s"] = row.get("thinking_duration_s")
        return msg

    def snapshot(self, session_id: str) -> GatewaySnapshot | None:
        """See :class:`~scigent.gateway.contract.Gateway`. The full reconnect read model in one call —
        composed via :meth:`transcript` (unbounded, so one message-loading path). Unknown id → None.
        ``pending_elicitations`` are the open permission requests in the session's subtree (throttling
        plan §D: live ones plus parked ones, shown again on resume); ``permission_level`` stays ``None``
        (no per-session level is sourced)."""
        if not self.session_exists(session_id):
            return None
        return GatewaySnapshot(
            id=session_id,
            messages=self.transcript(session_id).rows,
            pending_elicitations=_pending_elicitations(session_id),
        )

    def _on_evict(self, agent: ScigentAgent) -> None:
        """Called when a session is evicted from the LRU cache.

        Interrupts any in-flight turn, then closes the session so evicted sessions
        still get their facts/findings extracted and their row stamped ended.
        close() is non-blocking (spawns its own daemon thread internally).

        SOFT-2436: an eviction can fire on ANY thread that creates the (cap+1)-th agent — including a
        delivery worker's ``inject_child_turn`` for an UNRELATED session — so a session with a live queued
        message can be torn down while its user is simply waiting. Log before touching the agent.

        SOFT-2844 (D1): ``cancel_children=False``. Eviction is a CACHE decision — this session was
        merely the least-recently-used — not a user cancel, so it must not kill the session's detached
        background delegations. Their results still land: delivery is push-based (``ChildFinishedEvent``
        -> the wake rail), and an evicted session rebuilds on its next ``run_turn``.
        """
        try:
            _warn_pending_at_teardown(agent, reason="LRU eviction")
        except Exception:  # noqa: BLE001 — diagnostics must never prevent teardown
            logger.warning(
                "pending-queue teardown census failed for session=%s at LRU eviction; continuing teardown",
                agent.session_id,
                exc_info=True,
            )
        agent.interrupt(cancel_children=False)  # SOFT-2844 (D1): eviction must not cancel detached children
        agent.close()
        # Plan 1.6: the evicted session's persistent CLI process goes with it (no-op when flags off).
        # An LRU eviction is a cache decision, so a host whose in-host background children are live
        # keeps its process (the manager's sweeper reclaims it once they are terminal).
        self._release_live_session(agent.session_id, if_idle_only=True)
        self._code_dev_detach(agent.session_id)  # code-dev plan I6: release its daemon group hold
        # Prune the live span so an evicted session can't leak a stale entry (obs4 / SOFT-1709 nit).
        from scigent.kernel.activity import live_span_index

        live_span_index.discard(agent.session_id)

    def interrupt(self, session_id: str, *, force: bool = False) -> bool:
        """Stop the session's in-flight turn, and prune its live open calls (SOFT-2842).

        Returns whether anything was actually signalled, so a caller can report the outcome instead
        of a blind success (SOFT-3071 #3).

        ``force`` is the NO-GRACE variant, and only :meth:`stop_session`'s force door passes it — the
        UI's Stop button never does, so the default path below stays exactly what it always was. It
        changes two things, both about work that keeps COSTING after the press:

        * it runs the enforceable teardown core on the HOST ITSELF, not only on its descendants.
          ``stop_child_execution`` is named for its first caller but is keyed on a plain session id,
          and the two effects a cooperative flag structurally cannot deliver — cancelling the live
          background runs recorded under this session, cutting its in-flight model stream — were
          applied to children only. So a session parked in a long completion kept that completion
          (owed to the SDK's ten-minute read timeout) and kept its own cluster runs billing, through
          a stop AND through a close. The ordinary path leaves both alone deliberately (see the
          ``is_live`` scoping below): a graceful stop ends a turn the user may well resume, while
          force is precisely the door that says otherwise.
        * it passes NO gateway to ``stop_delegated_descendants``, so no live child buys its bounded
          wind-down turn. That hand-back is an LLM turn per child — the last billable effect a stop
          still pays for — and salvaging partial work is not what a user pressing FORCE is asking for.

        The discard mirrors ``_on_evict`` / ``close_session``: an interrupt is the one teardown that
        leaves the session HOT, so nothing else would ever prune it. ``_dispatch_tools_concurrent``
        abandons rather than cancels a running tool (SOFT-1368), so an interrupted turn can leave a
        ``starting`` beat with no terminal beat — and a leaked open call renders a tool card that can
        never resolve.

        **A RUNNING DELEGATE IS NOT IN ``_agents``** (SOFT-3071 #3, verified live): ``spawn`` only
        inserts it via ``retain_completed_delegate`` AFTER the run, so for exactly the window in
        which stopping matters, the lookup missed — and the method still discarded the spans and
        returned, so the child's tool cards resolved and the no-op read as a successful stop while
        the child kept working. The registry covers that window precisely (registered when the
        child's session id first exists, unregistered in a ``finally`` when its run returns), so
        fall back to it. Placed HERE rather than in the web layer so the CLI and every other caller
        inherits the fix.

        **A STOP IS FOUR EFFECTS, NOT ONE** (SOFT-3152). Every teardown SOFT-3118 built —
        cancelling the child's background runs, aborting its in-flight model stream, and the bounded
        hand-back turn — lived INSIDE the ``stop_delegation`` tool, so this path performed exactly one
        of them: it set the cooperative Event. The result was a UI Stop button that left cluster runs
        billing, let the child finish a completion that can run to the SDK's ten-minute read timeout,
        and left it sitting through the rest of its tool batch — while the stop killed the very host
        turn that was the only thing that could have called ``stop_delegation``. Both doors now share
        ``spawn.stop_child_execution``. Two fan-outs, deliberately distinct:

        * ``agent.interrupt()`` cancels this session's DIRECT children cooperatively (Events + the
          mid-batch flag), as it always did;
        * ``spawn.stop_delegated_descendants`` performs the real teardown on every DESCENDANT that can
          still cost — live OR parked — and runs
          whether or not the host is resident — a background child outlives the turn that launched it,
          so the host being evicted is exactly when the child is the only thing left to stop.
        """
        # SOFT-3152: snapshot the descendants BEFORE anything is signalled. `agent.interrupt()` below
        # sets every direct child's Event, and a child sitting at its kernel loop head observes that
        # and RETURNS — dropping itself from `_BG_POOL` and the stop registry in its `finally`. Walk
        # after signalling and that child is already invisible, so it gets no run cancel, no IO abort
        # and no durable marker: the teardown misses precisely the child that reacted fastest, and it
        # still owns whatever cluster runs it launched. Latching `_interrupt_requested` in the same
        # call makes that exit path SHORTER, so the fix widened the race it closes.
        # One lazy spawn import for the whole method: `scigent.delegation.spawn` imports the gateway back
        # (lazily, on its own resume/wind-down paths), so this module keeps its spawn surface function-
        # local rather than widening the module-level import into a cycle risk.
        from scigent.delegation import stop_registry
        from scigent.delegation.spawn import (
            live_delegated_children,
            stop_child_execution,
            stop_delegated_descendants,
        )

        live_children = live_delegated_children(session_id)
        # WAVE2 §4: stop this host's fan-out / in-host children first (a no-op without a supervisor).
        from scigent.delegation import fanout

        try:
            fanout_stopped = fanout.on_host_interrupt(session_id) > 0
        except Exception:  # noqa: BLE001 - a stop must never fail on the fan-out hook
            logger.warning("fan-out host interrupt failed for session=%s", session_id, exc_info=True)
            fanout_stopped = False
        agent = self._agents.get(session_id)
        signalled = fanout_stopped
        host_core_ran = False
        if agent:
            # Presence in `_agents` means HOT, not RUNNING — a warm idle session sits there for the
            # whole LRU lifetime. `interrupt()` on one just latches a flag and sets a turn-scoped
            # Event nobody is reading, so reporting that as `signalled` would be the same "a stop
            # that reached nothing reads as success" this return value exists to prevent. Probe the
            # lock instead: it IS the in-flight signal. Still latch the flag either way — an
            # interrupt racing a turn that is about to start must not be dropped.
            running = self.is_running(session_id)
            agent.interrupt()
            # Plan §3.1 Interrupt: a live CLI turn stops mid-generation (drains to its result) instead
            # of running to completion. No-op without a live-process manager (flags off).
            if not self._interrupt_live_session(session_id) and not force:
                # MD-1: when the provider owns the tool loop, ONE model call is the whole
                # multi-tool CLI run, so the flag latched above is read only after every tool round.
                # The graceful inflight stop denies further tools and interrupts the CLI; the call
                # returns normally and the kernel exits `interrupted_by_user`. AFTER the latch, so the
                # kernel already sees the flag when the call returns. A no-op for streams that did not
                # opt in. Force runs the full abort core below instead.
                self._soft_stop_host_inflight(session_id)
            signalled = running or fanout_stopped
        else:
            # SOFT-3152: when the session IS a live delegated child (the CLI's stop-that-child door;
            # the web cannot reach it, since a machine-driven session 409s client events), give it the
            # SAME teardown the tool does rather than only its Event. Scoped to `is_live` on purpose:
            # that is precisely the population `request_stop` could ever have returned True for, so an
            # ordinary non-resident HOST session keeps the old behaviour and its own background runs
            # are not cancelled out from under it.
            if stop_registry.is_live(session_id):
                signalled = stop_child_execution(session_id).signalled
                host_core_ran = True
            else:
                signalled = stop_registry.request_stop(session_id)

        # Throttling plan §D lock-release rule (review H3): a permission request waits INSIDE the turn,
        # under this session's lock, so it must resolve before the turn can unwind and release it. After
        # the interrupt latch above, so the turn sees the flag when its permission callback returns. A
        # park interrupts through here too (the broker then keeps the request as "parked"); requests this
        # session was deciding for a descendant go to the user. Total: never fails a stop.
        try:
            from scigent.permissions.broker import broker as _permission_broker

            if _permission_broker().release_session(session_id, event="stopped"):
                signalled = True
        except Exception:  # noqa: BLE001 - a broker fault must never fail a stop
            logger.warning("permission release failed for session=%s", session_id, exc_info=True)

        # A resident host can own local-script resources even while no child registry entry exists.
        # Resource fan-out is additive to agent interruption and signals outside the registry lock.
        if stop_registry.request_stop(session_id):
            signalled = True

        if force and not host_core_ran:
            # The host's OWN enforceable teardown: cancel the background runs recorded under THIS
            # session and cut its in-flight model stream. Guarded on `host_core_ran` because the
            # `is_live` branch above already ran the very same core — a duplicate buys nothing and
            # costs a second cancel round-trip plus a second abort.
            #
            # AFTER the cooperative signal, never before, and the ordering is load-bearing: the model
            # router classifies mid-stream faults as transients and RETRIES them, so cutting the
            # socket while the kernel's stop flag is still unlatched risks the turn reading the abort
            # as a blip and re-issuing the request force just killed. `stop_child_execution` observes
            # the same order internally for a child (request_stop, then abort). SOFT-3576's local-script
            # fan-out above latches that flag for a resident host too, which only strengthens the
            # ordering; its own `request_stop` and the one inside this core are the same idempotent
            # latch, so running both is harmless.
            #
            # Total by contract — it never raises, degrading each effect to a named reason — so this
            # cannot turn a kill press into a 500.
            stop_child_execution(session_id)

        # SOFT-3152: the teardown fan-out over this session's live delegated descendants. Outside the
        # branch above because it is keyed on the SESSION ID, not on residency: `agent.interrupt()`
        # reaches direct children only cooperatively, and a host that has been evicted (or whose turn
        # already returned, leaving detached background children running) reaches them not at all.
        # `stop_delegated_descendants` is total — it never raises — and returns what it actually
        # stopped, so a stop that reached only a child still reports honestly rather than as a no-op.
        #
        # `gateway=self` buys the hand-back: each torn-down LIVE child gets its ONE bounded,
        # local-tools-only wind-down turn (SOFT-3118), so a UI stop salvages the child's partial work
        # instead of stranding it. One-shot per child by construction (`begin_winddown`). A PARKED
        # child deliberately gets no such turn — it already returned, and driving one would be the
        # billable turn this whole path exists to prevent.
        # `force` withholds `self`, and `stop_delegated_descendants` reads a missing gateway as "no
        # hand-back": there would be no gateway to drive the turn on. That is the whole difference —
        # the enforceable effects (run cancel, durable marker, Event, IO abort) run identically for
        # both doors; only the billable salvage turn is dropped.
        if stop_delegated_descendants(session_id, gateway=None if force else self, live_children=live_children):
            signalled = True

        from scigent.kernel.activity import live_span_index

        # Prune UNCONDITIONALLY, as SOFT-2842 always did. Gating this on `signalled` was tried and
        # reverted: it regresses the two delegate states that need the prune most. A child parked on
        # a background run is stamped by `_stamp_child_pending`, which — unlike `_stamp_child_outcome`
        # — does NOT discard, and it sits in neither `_agents` nor the stop registry; likewise a child
        # inside the completion-review re-drive. Before the gate, pressing stop on such a session
        # pruned its stranded open calls; with the gate it returned False and pruned nothing, leaving
        # a spinner that can never resolve.
        #
        # The gate was aimed at the right defect — a no-op reading as a successful stop — but the
        # prune was never what communicated success. The RETURN VALUE is: a caller now learns nothing
        # was signalled and says so. Fixing the honesty in the report rather than by withholding a
        # cleanup keeps both properties.
        live_span_index.discard(session_id)
        return signalled

    def stop_session(
        self,
        session_id: str,
        *,
        wait_timeout: float = 30.0,
        force: bool = False,
        lifecycle_token: SessionLifecycleToken | None = None,
    ) -> bool:
        """Terminate the LIVE session, leaving its conversation intact (SOFT-2848).

        The gateway-side primitive behind the desktop's stop-session event (``SessionHost.post_event``). It is deliberately
        NOT a bare :meth:`close_session`: that method takes no lock and never interrupts, so calling
        it on a running session evicts the agent from under ``run_conversation`` — the single writer
        of ``_messages`` — while the turn keeps appending. That corrupts checkpoint cursors, stamps
        ``end_session`` on a session still streaming, and leaves the turn running (the button
        stopping nothing being the least of it). ``close_all`` states the same requirement:
        "Interrupt every session FIRST so no in-flight turn keeps mutating state while we drain."

        So the order here is FENCE autonomous wakes -> STOP (the full teardown) -> WAIT for the turn
        to actually exit -> close:

        1. Fence autonomous wakes for this session BEFORE signalling anything. Wind-down completion
           remains durable in the child outbox, but neither a newly published completion nor an
           already-queued child/job/host-tool worker may call ``get_or_create_agent`` and reopen the
           closing parent. A delivery that already owns ``lock_for(session_id)`` can finish first;
           the closer waits behind it. The fence survives a lock-timeout/202 retry and is cleared
           only by an explicit human ``run_turn``. There is no standalone resume API; a process
           restart naturally clears this RAM fence, while the
           durable child row remains available to the next user turn.
        2. ``self.interrupt(session_id)`` — NOT a bare ``agent.interrupt()``. A STOP IS FOUR EFFECTS,
           NOT ONE (SOFT-3152): besides latching the kernel's cooperative stop flag, :meth:`interrupt`
           snapshots the live delegated children BEFORE it signals anything and runs
           ``stop_delegated_descendants`` over the whole subtree — cancelling each descendant's
           background runs, aborting its in-flight model IO, writing the durable stop marker the wake
           path consults, and (because it passes a gateway) buying each LIVE child its ONE bounded
           wind-down turn. SOFT-3570: this method used to call ``agent.interrupt()`` directly and so
           performed only the cooperative half, which meant CLOSING a session — a strictly stronger
           action than the Stop button — left its entire delegate subtree running and billing on the
           cluster with nobody left to read the results. It delegates to :meth:`interrupt` rather than
           repeating the fan-out on purpose: a second copy of the teardown is precisely how these two
           doors drifted apart, and the next effect added to a stop must not need a second edit here.
           :meth:`interrupt`'s ``signalled`` return is dropped deliberately — it answers "did the stop
           reach anything?", which is not the question this method's return value answers.

           This step runs BEFORE the wait in step 3 and BEFORE the residency check,
           and both orderings are load-bearing. Before the wait, because the ``return False`` path is
           the web route's 202 deferral and its detached retry can be a 300s tool call away from
           resolving; tearing down after the wait would leave the descendants spending for that whole
           window, which is the exact leak this fix exists to close. Before the residency check,
           because a background child deliberately outlives the turn that launched it and ``_on_evict``
           keeps it alive on purpose (``cancel_children=False``, SOFT-2844) — so a host that is gone
           from ``_agents`` is exactly the case where the child is the only thing left to stop, while
           the old early-return branch stamped the row and tore down nothing. It is NOT run under
           ``lock_for(session_id)``: that lock is held by the very turn step 3 waits on, so taking it
           here would queue the teardown behind the thing the teardown is supposed to unblock.
        3. Acquire the per-session lock WITH a timeout BEFORE interpreting residency. The turn holds
           that lock for its whole duration, so acquiring it is proof the turn has fully unwound — not merely that it was
           asked to. An LRU eviction may remove the agent while that turn still owns the lock, so a
           missing ``_agents`` entry is not proof of quiescence. The wait is bounded because the
           kernel only checks the flag at its loop head, which can be a long tool call away. Step 2
           makes this wait MORE likely to succeed than it
           was: a host turn parked on delegated children that nothing had stopped could only reach a
           loop head once those children finished on their own, so the wait routinely timed out
           waiting on work the close had already decided to abandon.
        4. Resolve and pop the current resident under ``_agents_lock`` while still holding the
           session lock, then close it — or stamp the genuinely nonresident row — under that lock.
           Use ``blocking=True`` so fact extraction finishes HERE. The
           default fire-and-forget close would leave a daemon mining ``_messages`` after we
           return; if the user then sends a new message, the gateway rehydrates a SECOND agent for
           the same session while that stale daemon is still writing checkpoints and stamping
           ``end_session`` against it. ``_do_close``'s generation guard does not catch this (the
           generations live on different agent objects), so the only robust fix is to not have a
           stale daemon at all.

        Returns True if the session was closed. Returns False if a turn was STILL running when
        ``wait_timeout`` elapsed: the interrupt stays latched, so the turn ends on its own shortly,
        but we refuse to close over a live writer. Callers should report that honestly rather than
        claim the session stopped — and should follow through, since nothing else will close the
        session for them (the web adapter hands off to a detached retry; see ``post_event``). A
        nonresident session closes via the best-effort DB stamp and returns True only after the same
        lock proves that no evicted writer still owns the session.

        Safe to call again after a False: ``interrupt`` is an idempotent flag latch, and the teardown
        it fans out is idempotent too — a torn-down child is already gone from the live walk, and the
        wind-down turn is one-shot per child by construction (``stop_registry.begin_winddown``), so a
        retry cannot drive a second billable hand-back. The per-session wake fence also remains set,
        so a retry simply waits longer for the same turn.

        **``force=True`` — the no-grace kill.** Everything above describes a close built to be safe
        for a session the user may resume, and every one of its graces is a way for the button not to
        land: the host turn is stopped cooperatively, so it ends only when it next reaches a loop
        head; its own model stream and background runs are untouched; each live child buys a bounded
        wind-down turn; and the whole thing can time out into the ``return False`` a web client shows
        as "still finishing its turn". Force is the escalation the UI arms the moment the graceful
        press goes out, and it removes all four. Steps 1 and 2 still run — the fence, and
        :meth:`interrupt`, now with ``force=True`` so the host's own runs and socket are torn down and
        no child gets a hand-back — and then, instead of steps 3 and 4:

        * **No lock wait.** Nothing is waited for, so this never blocks behind the turn it is killing
          and never defers to the 202 retry path.
        * **No ``agent.close``**, and therefore no ``_do_close``: the session's findings, facts and
          raw checkpoint are never mined and are gone permanently (SOFT-2266 re-mines nothing on
          resume), as are the residual queued messages ``_sweep_pending_queue_on_close`` would have
          swept into transcript rows. This is the destructive half of the contract, and it is what
          the caller is choosing when it passes ``force``.
        * **``end_session`` is stamped here**, because ``_do_close`` — the thing that normally stamps
          it — is exactly what was skipped. Without it, force would leave a session that runs nothing
          but still reads as ``active``.

        Skipping the close is precisely what makes skipping the wait SOUND rather than reckless. The
        corruption the wait exists to prevent is ``_do_close`` checkpointing while ``run_conversation``
        is still appending to ``_messages``; with no ``_do_close`` the only writes left are the
        ``ended`` stamp and the LRU pop, and an LRU eviction already pops a session whose turn holds
        the lock (step 3 says so in as many words). The fence set in step 1 stays set, so nothing
        autonomous can reopen the row we just killed.

        Returns whether the row was actually stamped ``ended``. Every enforceable effect is attempted
        either way — they are individually best-effort and none of them can fail the press — but a
        session still reading ``active`` has not been closed, and reporting otherwise would be the
        same "a no-op reads as success" inversion :meth:`interrupt`'s return value exists to prevent.

        It is safe to fire while a GRACEFUL close of the same session is still in flight — the UI
        allows exactly that — because it takes no lock, and whichever call pops ``_agents`` first
        leaves the other on the idempotent stamp branch. Two things about that interleaving are worth
        stating precisely, because an earlier revision of this docstring got them wrong:

        * **Force does NOT abort a concurrent extract.** The teardown's ``abort_inflight`` is keyed on
          the session id, but ``bg_review``'s model calls do not pass one, so no extract stream is
          ever registered under it. A graceful ``_do_close`` racing this runs to completion, writes
          its checkpoints and stamps the row. That is harmless — the memory is saved rather than
          lost — but force cannot be described as cutting it short.
        * **Force does not tidy the transcript**, deliberately. See the note in
          ``tests/test_gateway_force_close.py``: a one-shot cut cannot hold a shape invariant against
          a writer that is still flushing from an in-RAM cursor.
        """
        if force:
            # Raise the admission barrier and invalidate every earlier token before any teardown.
            # ``reopen_gate`` is retrieved here but not awaited under ``_pending_lock``.
            with self._pending_lock:
                lifecycle = self._lifecycle_for_locked(session_id)
                lifecycle.force_depth += 1
                lifecycle.epoch += 1
                self._session_wake_fences.add(session_id)
                reopen_gate = lifecycle.reopen_gate
            try:
                # Enforceable teardown stays outside the narrow durable-write gate and never waits
                # for ``lock_for`` or a provider/turn/extract.
                self.interrupt(session_id, force=True)
                stamped = False
                with reopen_gate:
                    with self._agents_lock:
                        agent = self._agents.pop(session_id, None)
                        coordinator = self._ingress.get(session_id)
                        if agent is not None:
                            coordinator = getattr(agent, "_ingress_coordinator", coordinator)
                        if coordinator is not None:
                            # Force discards all pre-barrier reservations, including a fresh
                            # admission that has not constructed a resident or entered its queue.
                            coordinator.discard_pending()
                    try:
                        self._state_db.end_session(session_id)
                        stamped = True
                    except Exception:  # noqa: BLE001 — teardown landed; report stamp incompleteness
                        logger.exception("force close could not stamp %s ended", session_id)
                # Plan 1.6: the closed session's persistent CLI process (no-op when flags off).
                self._release_live_session(session_id)
                self._code_dev_detach(session_id)  # code-dev plan I6: release its daemon group hold
                from scigent.kernel.activity import live_span_index

                live_span_index.discard(session_id)
                return stamped
            finally:
                with self._pending_lock:
                    self._session_wake_fences.add(session_id)
                    lifecycle.epoch += 1
                    lifecycle.force_depth -= 1
                    if lifecycle.force_depth == 0:
                        lifecycle.condition.notify_all()

        if lifecycle_token is None:
            lifecycle_token = self.capture_lifecycle_token(session_id)
        elif lifecycle_token.session_id != session_id or not self.is_lifecycle_token_current(lifecycle_token):
            return False

        # Fence and validate together before the first graceful side effect. A supplied token is
        # never refreshed: a force that invalidated it makes both the inline and detached workers inert.
        with self._pending_lock:
            if not self._is_lifecycle_token_current_locked(lifecycle_token):
                return False
            self._session_wake_fences.add(session_id)

        # SOFT-3570: the full four-effect stop, ahead of BOTH the residency check and the bounded wait.
        self.interrupt(session_id, force=False)

        # Residency is not quiescence: while teardown runs, `_insert` may LRU-pop this session under
        # `_agents_lock` even though its writer still owns the session lock. Always wait first. If the
        # writer outlives the bound, return False without popping or stamping anything.
        lock = self.lock_for(session_id)
        if not lock.acquire(timeout=wait_timeout):
            return False
        try:
            # A user turn may have won this lock first and cleared the initial fence. Closing still
            # wins once we own the lock, so reassert before popping/stamping; a later user turn can
            # clear it only after this lock is released and the close has actually completed.
            with self._pending_lock:
                if not self._is_lifecycle_token_current_locked(lifecycle_token):
                    return False
                self._session_wake_fences.add(session_id)
            # Resolve the CURRENT resident under the lock: interrupt may have evicted the original or
            # a racing explicit resume may have installed a replacement. ``_agents_lock`` stays nested
            # INSIDE ``lock_for`` — the same order
            # ``switch_session``'s cold branch uses (``lock_for`` outer, ``_insert``/``_peek_hot``
            # taking ``_agents_lock`` inner), so this cannot invert against it.
            with self._agents_lock:
                agent = self._agents.pop(session_id, None)
                if agent is not None:
                    coordinator = getattr(agent, "_ingress_coordinator", None)
                    if coordinator is not None:
                        coordinator.unbind_queue(agent._pending_queue)
            if agent is not None:
                agent.close(blocking=True)
            else:
                try:
                    self._state_db.end_session(session_id)
                except Exception:  # noqa: BLE001
                    pass
        finally:
            lock.release()
        # Plan 1.6: the closed session's persistent CLI process (no-op when flags off).
        self._release_live_session(session_id)
        self._code_dev_detach(session_id)  # code-dev plan I6: release its daemon group hold
        from scigent.kernel.activity import live_span_index

        live_span_index.discard(session_id)
        return True

    def submit(self, session_id: str, text: str, *, mode: BusyMode = "queue") -> SteerOutcome | None:
        """Busy-mode delivery of a mid-turn message to a RUNNING turn (SOFT-1775, b3 PR2a).

        Picks the kernel busy-mode primitive by ``mode`` — ``"interrupt"`` (stop the turn, the new
        message wins), ``"steer"`` (plan §5: written into the running worker call through the
        provider contract, falling back to the QUEUE rail) or ``"queue"`` (FIFO inbox, every message
        delivered; the default for concurrent mid-turn sends). A steer returns the kernel's
        :data:`~scigent.kernel.agent.SteerOutcome` (``"degraded"`` = it waits for the next turn, which
        a client should show); the other modes return ``None``. A steer's fallback lands on the
        queue, so :meth:`has_pending`, :meth:`pop_pending_seed` and the close sweep cover it. These are lockless
        atomic writes on the agent — the CALLER (the web adapter's ``post_event``) gates on
        :meth:`is_running` to choose ``submit`` (a turn is in flight) vs a fresh ``run_turn``,
        and never holds the per-session lock across that decision. Unknown session → a
        tolerant no-op (mirrors :meth:`interrupt`): the turn ended between the caller's probe and here."""
        if mode not in get_args(BusyMode):
            raise ValueError(f"unknown busy mode {mode!r} (expected {'/'.join(get_args(BusyMode))})")
        agent = self._agents.get(session_id)
        if agent is None:
            return None
        if mode == "interrupt":
            # SOFT-2871 review: a busy-mode interrupt means "stop THIS turn, my new message wins" — a
            # course-correct, not "abandon all my detached work." So it must NOT cancel the session's
            # background children (which were deliberately spawned to outlive the launching turn); only
            # the explicit stop button (``gateway.interrupt(session_id)``) is a real user cancel. Same
            # distinction ``_on_evict`` draws.
            agent.interrupt(cancel_children=False)
        elif mode == "steer":
            # The kernel's fallback appends through the agent's ingress coordinator, like the queue below.
            return agent.steer(text)
        else:
            self._ingress_for(session_id).legacy_append(text, agent._pending_queue)
        return None

    def has_pending(self, session_id: str) -> bool:
        """True iff the session's resident agent has an un-drained busy-mode QUEUE message (SOFT-2268).

        The read counterpart to :meth:`submit`'s ``agent.queue`` write. Consumed by the web adapter's
        ``_TurnRunner.maybe_spawn_drain`` gate, so a message that lands in the gap *between* a turn
        ending and the turn-end drain running is still drained and streamed. (Request *routing* keys on
        ``is_running(sid) or sid in`` SessionHost's drain tasks — "a consumer exists" — NOT on this method;
        a consumerless queued message must start a fresh turn rather than queue into nothing.)
        SOFT-2278 step 2 makes this load-bearing: a headless wake no longer drains the human rails, so
        ``has_pending`` staying True is what lets the drain still spawn and stream the message.
        Reads the kernel's in-RAM ``_pending_queue`` directly — deque truthiness is atomic under the
        GIL, so no lock is needed for a point-in-time probe (the same racy-hint contract as
        :meth:`is_running`). Absent agent (evicted / never resident) → tolerant ``False``.

        A STEER that no running call took (plan §5 fallback) lands on this same queue, so it is
        covered here too; a delivered steer is already in the running turn's transcript."""
        agent = self._agents.get(session_id)
        return bool(agent is not None and agent._pending_queue)

    def pop_pending_seed(self, session_id: str) -> str | None:
        """Pop the first NON-BLANK queued busy-mode message to SEED a turn-end drain turn (SOFT-2268).

        The web turn-end drain runs a follow-up turn seeded with this message; the kernel loop head
        then drains the remainder of ``_pending_queue`` as it does for any turn.

        **LOCKLESS by design** — this is called on the web event-loop thread, where a blocking lock
        acquire would freeze the whole loop (all sessions' SSE/heartbeats) whenever a concurrent
        same-session turn holds ``lock_for`` (an autonomous delivery wake's ``inject_child_turn``, or a
        double-turn-1 race). It relies on ``deque.popleft`` being atomic under the GIL — the SAME
        discipline the kernel's own ``_drain_pending_queue`` uses (see agent.py: "CPython deque
        append/popleft are each individually thread-safe ... no lock"). Two atomic poppers (this seed
        pop and a concurrent kernel drain) each remove a DISTINCT item, so nothing is popped twice,
        dropped, or corrupted; only cross-turn ordering can interleave, which is already loose. The pop
        runs with no ``await``, so it stays atomic against loop-thread ``submit`` appends — no stranding.

        Blank/whitespace-only entries are CONSUMED (``popleft``, not merely skipped) and discarded,
        mirroring the kernel's ``_fold_user_message`` blank-skip: a blank seed would trip
        ``run_conversation``'s empty-input guard and abort the drain turn *before* the loop-head drain,
        and leaving blanks resident would keep :meth:`has_pending` True forever and never let the
        drain loop terminate. The surviving tail keeps its FIFO order. Returns the first non-blank
        message, or ``None`` when the queue drains empty (the loop terminator) or the agent is absent.

        SOFT-2278 (kernel-untouched debt): this reaches directly into the kernel-private ``_pending_queue``
        and re-implements the blank-skip that ``_fold_user_message`` already owns (agent.py). The write side
        (:meth:`submit`) delegates to the public ``agent.queue``; when the kernel-untouched constraint lifts,
        push a public ``agent.pop_pending_seed`` down into the kernel and have this delegate, retiring the
        duplication."""
        agent = self._agents.get(session_id)
        if agent is None:
            return None
        return self._ingress_for(session_id).pop_pending(agent._pending_queue)

    def close_all(self, *, on_progress: Callable[[str, str, str], None] | None = None) -> None:
        """Close EVERY live LRU session — the process-exit sweep (j8).

        close_session/_on_evict use the agent's non-blocking close(), but at process exit a
        background close-thread is killed before it can write. So this drains the cache and runs each
        agent's close(blocking=True) — guaranteeing every session (including abandoned fork branches from
        /new, /fork, /switch — not just the active one) gets its findings/facts/context+tags written and
        its row stamped ended. Per-agent errors are swallowed so one failure can't strand the rest.

        SOFT-2266: the per-session close runs a synchronous memory-extract LLM (~2-5s each), so closing
        serially made ``/exit`` drag by N × that. This now closes sessions CONCURRENTLY on a bounded
        thread pool and WAITS for every one to finish — the blocking close on a pool thread still writes
        before we return (no daemon that dies at exit), and we deliberately DO NOT time-bound the extract
        (a timeout would abandon it, and there is no resume-side re-mining to recover the dropped
        findings). The felt cost drops from N × ~2-5s to ~max(one close). ``on_progress(session_id,
        label, status)`` — ``status`` in ``{"closing", "done", "error"}`` — lets a client render live
        teardown progress (the CLI shows a windowed panel); ``label`` is the session's tip-context tags
        (else a named project) + short id, resolved once via a batched ``session_display_meta`` (see
        ``_close_panel_label`` — each session is labelled from its OWN row, so a mix of projects renders a
        distinct row per session, not one shared heading). Default ``None`` → no callback (web/daemon
        adapters are byte-identical).
        """
        # SOFT-2871 review (shutdown-race): mark shutdown BEFORE draining. The CLI `/exit` path is
        # ``shutdown() -> close_all()`` and does NOT go through ``_shutdown()`` (the context-manager
        # teardown that sets this flag and unsubscribes ``CHILD_FINISHED``). Without it, a background
        # child finishing mid-teardown reaches ``_on_child_finished``, which spawns a delivery worker
        # that rebuilds a fresh agent into ``self._agents`` AFTER the snapshot below — a session that
        # this sweep then never flushes, and that may even start an LLM narration turn during exit.
        # Setting it here makes ``_on_child_finished`` early-return: at process exit the child's own
        # session row is still durable, only the (undeliverable) next-turn notice is dropped.
        self._shutting_down.set()
        # SOFT-2849: the whole drain is ONE atomic step under ``_agents_lock``. `while self._agents: popitem()` is a check-then-act pair, so an
        # unguarded concurrent pop landing between them raises `KeyError: dictionary is empty` from
        # INSIDE this sweep — which aborts the loop and silently drops the extraction of every
        # session not yet drained. Guarding the other poppers is not sufficient on its own: two
        # sweeps (two exits landing together) race each other through this same pair. Closing
        # then happens outside the lock, below, since each close runs an extract LLM.
        agents: list[Any] = []
        with self._agents_lock:
            while self._agents:
                _, agent = self._agents.popitem(last=False)
                agents.append(agent)
        # Interrupt every session FIRST so no in-flight turn keeps mutating state while we drain.
        # SOFT-2436: warn here, on the calling thread and before any close runs, for every session
        # whose busy-mode queue is still un-drained at process exit (see _warn_pending_at_teardown).
        for agent in agents:
            try:
                _warn_pending_at_teardown(agent, reason="close_all (process-exit sweep)")
            except Exception:  # noqa: BLE001 — diagnostics must never break teardown
                pass
        for agent in agents:
            try:
                agent.interrupt()
            except Exception:  # noqa: BLE001 — best-effort teardown
                pass
        # Resolve human labels for the progress panel in ONE batched query (tip-context tags, else a
        # named project, always + short id — see _close_panel_label). Cosmetic — a lookup failure must
        # never break teardown.
        labels: dict[str, str] = {}
        if on_progress is not None and agents:
            try:
                meta = self._state_db.session_display_meta([a.session_id for a in agents])
            except Exception:  # noqa: BLE001
                meta = {}
            for a in agents:
                labels[a.session_id] = _close_panel_label(a.session_id, meta.get(a.session_id) or {})

        def _close_one(agent: Any) -> None:
            sid = agent.session_id
            if on_progress is not None:
                try:
                    on_progress(sid, labels.get(sid, sid[:8]), "closing")
                except Exception:  # noqa: BLE001 — progress is cosmetic; never let it break a close
                    pass
            status = "done"
            try:
                agent.flush_safe_prefix_for_shutdown()
                agent.close(blocking=True)
            except Exception:  # noqa: BLE001 — best-effort teardown; one failure can't strand the rest
                status = "error"
            if on_progress is not None:
                try:
                    on_progress(sid, labels.get(sid, sid[:8]), status)
                except Exception:  # noqa: BLE001
                    pass

        # Bounded fan-out so many parked sessions don't fire an unbounded burst of extract LLM calls /
        # DB connections at once. ``executor.map`` + the ``with`` exit block until EVERY close completes.
        if agents:
            workers = min(_CLOSE_MAX_WORKERS, len(agents))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ScigentClose") as ex:
                list(ex.map(_close_one, agents))
        # Code-dev plan I6: drain pending code-dev flushes, THEN close the daemons (shells are killed),
        # before the CLI teardown below. A no-op when no code session ran in this process.
        from scigent.code_dev import integration as code_dev_integration

        code_dev_integration.shutdown(flush_timeout_s=code_dev_integration.DEFAULT_SHUTDOWN_FLUSH_S)
        # Plan 1.6: the drained sessions' persistent CLI processes (no-op when flags off).
        for agent in agents:
            self._release_live_session(getattr(agent, "session_id", None))
        # Join fork-clone (& other) bg writes before the process exits, but BOUND the wait: a wedged embed
        # thread must not block daemon shutdown forever. flush_background logs each join and continues past
        # any thread still alive after this per-thread timeout.
        self._state_db.flush_background(timeout=5.0)

    def shutdown(
        self, active_session_id: str | None, *, on_progress: Callable[[str, str, str], None] | None = None
    ) -> None:
        """Client-exit teardown (see :class:`~scigent.gateway.contract.Gateway`). In-process the process
        owns the WHOLE cache, so ``active_session_id`` is IGNORED and this delegates to
        :meth:`close_all` (the daemon client instead closes only the active session). The single method
        the CLI calls at ``/exit``. ``on_progress`` (SOFT-2266) is forwarded to ``close_all`` so the CLI
        can render live teardown progress; omitted by the web/daemon adapters (unchanged behaviour)."""
        self.close_all(on_progress=on_progress)

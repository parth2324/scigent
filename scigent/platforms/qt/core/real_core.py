"""RealCore: the in-process ``CoreFacade`` over ``ScigentGateway`` + ``StateDB`` (ARCHITECTURE.md §2-3).

The desktop is the only UI and serves nothing over HTTP. Boot:

1. ``install_server_job()`` (kill-on-close job: ``claude`` workers die with the app), config from env
   (``SCIGENT_DB_*`` as the launcher sets them), docling weight priming in the background.
2. ``ScigentGateway(config)`` entered as a context manager;
   constructing its ``StateDB`` connects and runs ``alembic upgrade head``.
3. A private asyncio loop thread (:class:`~.loop.LoopThread`) and the composition root
   ``SessionHost(gateway, config, publisher, caller="local")`` (``scigent.session_host``), whose
   publisher is a :class:`~.sink.QtFrameSink` + :class:`~.wire.WireTranslator` turning every frame into
   EventHub posts.
4. ``await host.start()`` on that loop arms every app-lifetime rail (``IdleNotify`` on
   ``CHILD_FINISHED``/``REVIEW_ESCALATED``, ``WakeDrainSubscriber`` on ``WAKE_FINISHED``, ``WakeStream``
   via ``set_wake_stream_hook`` and ``child_streams``); then RealCore subscribes to
   ``scigent.delegation.updates_hub`` (fan-out child PATCHes). No rail is re-implemented here.
5. ``coreStatusChanged(ready)``.

Facade methods call the host's methods (session list/create/update, transcript paging, admission +
busy routing + turn runner in ``post_event``, runtime controls, visible skills) and the shared modules
(gateway / StateDB / ``state.workspace_fs`` / ``delegation.child_sessions``) directly. The share export
is ``scigent.share.export.export_session_share_html``.

Shutdown (reverse order): stop pollers → interrupt in-flight turns and wait (bounded) → unsubscribe the
updates hub → ``await host.close()`` (rails unsubscribed) → ``gateway.shutdown`` memory sweep
(deliberately NOT time-bounded, SOFT-2266) → leave the gateway context (supervisor, bus, DB) → stop the
loop.

Threading: every facade method is blocking and runs on a worker thread; turns run on the loop's
``anyio`` worker threads; EventHub posts happen from the loop thread / poll thread (thread-safe, queued).
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scigent.platforms.qt.contracts import (
    DATA_PAGE_SIZE,
    EFFORTS,
    MODELS,
    RUNTIME_CONTROL_KEYS,
    RUNTIME_PROFILES,
    Artifact,
    CapacitySnapshot,
    ChildSummary,
    CodeDevStatus,
    ContextFill,
    ContractScope,
    CoreError,
    CoreStatus,
    DataColumn,
    DataPage,
    DataTable,
    FileContent,
    FileEntry,
    FolderContract,
    Ledger,
    LedgerNode,
    MemoryEntry,
    MemoryScope,
    Notification,
    PermissionPrompt,
    PlanUsage,
    ProjectSummary,
    ProviderUsage,
    RuntimeControls,
    RuntimeProfile,
    SendResult,
    SessionNotFound,
    SessionSummary,
    SessionUsage,
    ShareExport,
    SlashCommand,
    ThrottleMode,
    TranscriptPage,
    TurnStatus,
    UsageLimitState,
    UsageSnapshot,
    coerce_throttle_mode,
    manual_order_keys,
    normalize_project_name,
    profiles_for,
    sorted_by_sort_key,
)
from scigent.platforms.qt.core import projections, wire
from scigent.platforms.qt.core.loop import LoopThread
from scigent.platforms.qt.core.sink import QtFrameSink

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.events import EventHub
    from scigent.whiteboard.model import Board

logger = logging.getLogger(__name__)

#: How deep ``list_children`` walks the delegation tree (host = 0; a child may delegate again).
MAX_CHILD_DEPTH = 4
#: Upper bound on tree rows per host (a pathological fan-out must not stall the panel).
MAX_CHILD_NODES = 300
#: ``send_message`` waits at most this long to learn whether its turn started or was queued/refused.
SEND_DECISION_TIMEOUT_S = 30.0
#: Graceful wait for in-flight turns to unwind after the shutdown interrupt.
SHUTDOWN_TURN_WAIT_S = 15.0
#: How long ``shutdown`` waits for a boot it cancelled to unwind (alembic / gateway construction).
BOOT_CANCEL_WAIT_S = 120.0
#: How long a positive ownership check is reused (seconds).
OWNER_CACHE_S = 5.0
#: Coalescing window for ``workspaceChanged(files)`` posts driven by workspace file writes.
FILES_CHANGED_COALESCE_S = 0.25
#: Consecutive failed rail refreshes before the core reports itself ``degraded``.
DEGRADED_AFTER_FAILURES = 2
#: The desktop's caller identity: accounts are gone, every session is owned by ``local``.
LOCAL_CALLER = "local"
#: "not passed" for an optional argument whose None is meaningful
_UNSET: Any = object()


def _default_gateway_factory(config: Any) -> Any:
    from scigent.gateway.runner import ScigentGateway

    return ScigentGateway(config=config)


def _default_session_host_factory(gateway: Any, config: Any, publisher: Any) -> Any:
    from scigent.session_host import SessionHost

    return SessionHost(gateway, config, publisher, caller=LOCAL_CALLER)


def _install_kill_on_close_job() -> None:
    from scigent.model.providers.proc_tree import install_server_job

    install_server_job()


def _prime_docling_weights() -> None:
    try:
        from scigent.tools.documents.priming import ensure_docling_weights

        ensure_docling_weights()
    except Exception:  # noqa: BLE001 — priming must never break startup (same rule as cli._ensure_docling_weights_bg)
        logger.debug("docling weight priming skipped", exc_info=True)


class RealCore:
    """The in-process ``CoreFacade``. See the module docstring."""

    def __init__(
        self,
        *,
        config: Any = None,
        gateway_factory: Callable[[Any], Any] | None = None,
        session_host_factory: Callable[[Any, Any, Any], Any] | None = None,
        install_job: bool = True,
        prime_docling: bool = True,
        poll_interval_s: float = 3.0,
    ) -> None:
        self._config_in = config
        self._gateway_factory = gateway_factory or _default_gateway_factory
        self._session_host_factory = session_host_factory or _default_session_host_factory
        self._install_job = install_job
        self._prime_docling = prime_docling
        self._poll_interval_s = poll_interval_s

        self.config: Any = None
        self.gateway: Any = None
        self.host: Any = None  # scigent.session_host.SessionHost
        self._hub: EventHub | None = None
        self._loop = LoopThread()
        self._translator: wire.WireTranslator | None = None
        self._qt_sink: QtFrameSink | None = None
        self._host_started = False
        self._gateway_entered = False
        self._caller = LOCAL_CALLER

        self._lock = threading.RLock()
        self._owned_until: dict[str, float] = {}
        self._roots: dict[str, Path] = {}
        self._summaries: dict[str, SessionSummary] = {}
        self._costs: dict[str, float] = {}
        self._children: dict[str, dict[str, ChildSummary]] = {}
        self._child_parent: dict[str, str] = {}
        self._watched_hosts: set[str] = set()
        self._dirty_hosts: set[str] = set()
        self._rail_dirty = False
        self._turn_waiters: dict[str, list[threading.Event]] = {}
        self._inflight: list[tuple[str, concurrent.futures.Future[Any]]] = []

        self._stop = threading.Event()
        self._wake = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self._ledger_revisions: dict[str, int] = {}
        self._updates_queue: Any = None
        self._updates_future: concurrent.futures.Future[Any] | None = None
        self._started = False
        self._shut_down = False
        # start/shutdown coordination: a quit while the boot is still running (splash, --stop,
        # --quit-after-ms) cancels the boot between stages instead of racing it.
        self._boot_done = threading.Event()
        self._cancel_boot = threading.Event()
        self._teardown_lock = threading.Lock()
        self._sweep_on_cancel = True
        self._db_lost = False
        self._rail_failures = 0
        self._degraded = False
        self._code_dev_unsubscribe: Callable[[], None] | None = None
        self._files_unsubscribe: Callable[[], None] | None = None
        self._files_pending: set[str] = set()
        self._files_timer: threading.Timer | None = None

    # ============================================================================== lifecycle
    def start(self, hub: EventHub) -> None:
        if self._started:
            raise CoreError("RealCore.start called twice")
        self._started = True
        self._hub = hub
        try:
            self._boot(hub)
            self._check_cancel()
            hub.post("coreStatusChanged", CoreStatus("ready"))
        except _BootCancelled as exc:
            # shutdown() arrived mid-boot and is waiting on us: tear down what the boot built. The
            # gateway may already hold sessions, so honour the sweep the caller asked for.
            logger.info("RealCore boot cancelled by shutdown")
            self._teardown(sweep=self._sweep_on_cancel and not self._db_lost)
            raise CoreError("cancelled") from exc
        except CoreError:
            self._teardown(sweep=False)
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced to the splash as a user-presentable error
            logger.exception("RealCore boot failed")
            self._teardown(sweep=False)
            raise CoreError(f"The SCIGENT core could not start: {exc}") from exc
        finally:
            self._boot_done.set()

    def _check_cancel(self) -> None:
        if self._cancel_boot.is_set():
            raise _BootCancelled()

    def _status(self, state: str, message: str = "") -> None:
        if self._hub is not None:
            self._hub.post("coreStatusChanged", CoreStatus(state, message))  # type: ignore[arg-type]

    def _boot(self, hub: EventHub) -> None:
        self._status("starting", "Preparing the workspace…")
        if self._install_job:
            _install_kill_on_close_job()
        from scigent.config import ScigentConfig

        cfg = self._config_in if self._config_in is not None else ScigentConfig.from_env()
        self.config = cfg
        if self._prime_docling:
            threading.Thread(target=_prime_docling_weights, name="scigent-docling-prime", daemon=True).start()
        _check_vocabularies(cfg)

        self._status("starting", "Connecting to the database…")
        self._check_cancel()
        gateway = self._gateway_factory(cfg)
        enter = getattr(gateway, "__enter__", None)
        self.gateway = enter() if callable(enter) else gateway
        self._gateway_entered = True
        self._check_cancel()

        self._status("starting", "Starting the session runtime…")
        self._loop.start()
        self._check_cancel()
        translator = wire.WireTranslator(
            hub,
            on_turn_end=self._on_turn_end,
            on_child_activity=self._on_child_activity,
            on_notification=self._on_notification,
            on_status=self._on_status,
            on_usage=self._on_usage,
            parent_of=self._parent_of,
        )
        self._translator = translator
        self._qt_sink = QtFrameSink(translator)
        host = self._session_host_factory(self.gateway, cfg, self._qt_sink)
        self.host = host

        # Arm the app-lifetime rails on the loop that owns publishing (SessionHost.start captures it).
        self._loop.run(host.start(), timeout=120)
        self._host_started = True
        self._check_cancel()
        self._subscribe_session_updates()
        self._install_usage_governor()
        self._configure_permission_broker()
        self._subscribe_code_dev_status()
        self._subscribe_workspace_changes()

        self._poll_thread = threading.Thread(target=self._poll_loop, name="scigent-qt-core-poll", daemon=True)
        self._poll_thread.start()

    def _install_usage_governor(self) -> None:
        """Throttling plan B: the usage governor acts on this process's gateway (soft steer, hard park).

        Only the real default gateway is governed; an injected test double is left alone."""
        if self._gateway_factory is not _default_gateway_factory:
            return
        try:
            from scigent.runtime import usage_governor

            usage_governor.install(self.gateway)
            self._usage_governor_installed = True
        except Exception:  # noqa: BLE001 - the app runs ungoverned rather than not at all
            logger.exception("usage governor did not start")

    def _configure_permission_broker(self) -> None:
        """Throttling plan §D: user elicitation over the Qt bus (``permissionRequested`` /
        ``permissionResolved``) and host delivery through this process's gateway. Only the real default
        gateway is wired; an injected test double is left alone."""
        if self._gateway_factory is not _default_gateway_factory or self._qt_sink is None:
            return
        try:
            from scigent.permissions.broker import configure

            configure(publish=self._qt_sink.publish, gateway=self.gateway)
            self._permission_broker_configured = True
        except Exception:  # noqa: BLE001 - without it, user-routed requests deny at once (never hang)
            logger.exception("permission broker was not configured")

    def answer_permission(
        self,
        request_id: str,
        *,
        allow: bool,
        scope: str = "once",
        edited_input: Mapping[str, Any] | None = None,
        reason: str = "",
    ) -> bool:
        """The user's answer to a ``permissionRequested`` card. False when it is no longer pending."""
        from scigent.permissions.broker import broker

        return broker().answer_user(request_id, allow=allow, scope=scope, edited_input=edited_input, reason=reason)

    def pending_permissions(self, session_id: str) -> list[PermissionPrompt]:
        """Open permission requests in ``session_id``'s subtree (re-shown after a reload or a park)."""
        from scigent.permissions.broker import broker
        from scigent.platforms.qt.core.wire import permission_prompt

        try:
            rows = broker().pending_for(session_id)
        except Exception:  # noqa: BLE001 - a read model fault shows no cards, never breaks the chat
            logger.warning("pending permissions unreadable for %s", session_id, exc_info=True)
            return []
        out: list[PermissionPrompt] = []
        for row in rows:
            chain = row.get("chain") if isinstance(row.get("chain"), list) else []
            prompt = permission_prompt(chain[0] if chain else session_id, row)
            if prompt is not None:
                out.append(prompt)
        return out

    # -------------------------------------------------- exclusive access contracts (Q1/Q2, user-only)
    @staticmethod
    def _access_resolver() -> Any:
        from scigent.workspace.access import resolver

        return resolver()

    def list_access_contracts(self, owner: str, *, scope: ContractScope = "session") -> list[FolderContract]:
        try:
            if scope == "project":
                rows = [
                    (r["path"], r["write"], r["granted_at"])
                    for r in self._call_host("list_project_contracts", int(owner))["data"]
                ]
            else:
                rows = [(c.logical, c.write, c.granted_at) for c in self._access_resolver().contracts(scope, owner)]
        except Exception:  # noqa: BLE001 - an unreadable store lists nothing
            logger.warning("access contracts unreadable for %s %s", scope, owner, exc_info=True)
            return []
        return sorted(
            (FolderContract(owner, path, bool(write), float(at), scope) for path, write, at in rows),
            key=lambda c: c.path.lower(),
        )

    def grant_access_contract(
        self, owner: str, path: str, *, write: bool = False, scope: ContractScope = "session"
    ) -> FolderContract:
        """User-only: called from the contracts UI and the composer's attach button (``granted_by="user"``)."""
        from scigent.workspace.access import AccessError

        if scope == "project":
            r = self._call_host("grant_project_contract", int(owner), path, write=write)
            return FolderContract(owner, r["path"], bool(r["write"]), float(r["granted_at"]), scope)
        try:
            c = self._access_resolver().grant(scope, owner, path, write=write, granted_by="user")
        except AccessError as exc:
            raise CoreError(str(exc)) from exc
        return FolderContract(owner, c.logical, bool(c.write), float(c.granted_at), scope)

    def revoke_access_contract(self, owner: str, path: str, *, scope: ContractScope = "session") -> bool:
        if scope == "project":
            return bool(self._call_host("revoke_project_contract", int(owner), path)["revoked"])
        return bool(self._access_resolver().revoke(scope, owner, path))

    # ------------------------------------------------------------------ session-updates hub (fan-out)
    def _subscribe_session_updates(self) -> None:
        """Subscribe to ``scigent.delegation.updates_hub`` (the fan-out child-event channel).

        The fan-out sink (``delegation.fanout_sink``, plan §3.3) publishes a fan-out child's live panel
        PATCHes (launching -> running -> tool beats -> terminal) ONLY there, and only while a subscriber
        exists. The desktop is that subscriber: each ``child_event`` frame carries the same
        ``session.child_session.updated`` payload the host's publisher carries for a legacy child, so it
        goes through the same :class:`~.wire.WireTranslator` handler.
        """
        from scigent.delegation import updates_hub as updates

        caller = self._caller

        async def _subscribe() -> Any:
            return updates.subscribe(caller)

        queue = self._loop.run(_subscribe(), timeout=10)
        self._updates_queue = queue

        async def _pump() -> None:
            while True:
                frame = await queue.get()
                self._on_updates_frame(frame)

        self._updates_future = self._loop.submit(_pump())

    def _on_updates_frame(self, frame: Any) -> None:
        if not isinstance(frame, Mapping) or frame.get("type") != "child_event" or self._translator is None:
            return
        event = frame.get("event")
        if not isinstance(event, Mapping):
            return
        host = str(event.get("conversation_id") or frame.get("host_session_id") or "")
        if host:
            self._translator.publish(host, wire.EVT_CHILD_SESSION_UPDATED, event)

    def _unsubscribe_session_updates(self) -> None:
        queue, self._updates_queue = self._updates_queue, None
        future, self._updates_future = self._updates_future, None
        if queue is not None:
            with contextlib.suppress(Exception):
                from scigent.delegation import updates_hub as updates

                updates.unsubscribe(queue)
        if future is not None and self._loop.running:
            loop = self._loop.loop
            if loop is not None:
                with contextlib.suppress(Exception):
                    loop.call_soon_threadsafe(future.cancel)

    def mark_database_lost(self) -> None:
        """The supervisor saw PostgreSQL die: shutdown skips the memory sweep (it would only time out
        against a dead server) and goes straight to releasing the gateway."""
        self._db_lost = True

    def shutdown(self) -> None:
        if self._shut_down:
            return
        if self._started and not self._boot_done.is_set():
            # Quit during boot: let the boot notice at its next stage and tear itself down.
            self._cancel_boot.set()
            if not self._boot_done.wait(BOOT_CANCEL_WAIT_S):
                logger.warning("RealCore boot did not stop within %.0fs; tearing down anyway", BOOT_CANCEL_WAIT_S)
        # Either the cancelled boot already tore down (no-op below), or it finished past its last
        # checkpoint and this tears the fully booted core down.
        self._teardown(sweep=not self._db_lost)

    def _teardown(self, *, sweep: bool) -> None:
        with self._teardown_lock:
            if self._shut_down:
                return
            self._shut_down = True
        if self._db_lost:
            sweep = False
        self._status("stopping", "Stopping…")
        self._stop.set()
        self._wake.set()
        if self._poll_thread is not None:
            self._poll_thread.join(5)
            self._poll_thread = None

        # 1. Stop in-flight turns (the desktop window closing means "stop working").
        with self._lock:
            inflight = [(sid, fut) for sid, fut in self._inflight if not fut.done()]
        if inflight and self.gateway is not None:
            for sid in {sid for sid, _ in inflight}:
                with contextlib.suppress(Exception):
                    self.gateway.interrupt(sid)
            concurrent.futures.wait([f for _, f in inflight], timeout=SHUTDOWN_TURN_WAIT_S)

        if getattr(self, "_usage_governor_installed", False):
            with contextlib.suppress(Exception):
                from scigent.runtime import usage_governor

                usage_governor.uninstall()

        unsubscribe, self._code_dev_unsubscribe = self._code_dev_unsubscribe, None
        if unsubscribe is not None:
            with contextlib.suppress(Exception):
                unsubscribe()
        unsubscribe, self._files_unsubscribe = self._files_unsubscribe, None
        if unsubscribe is not None:
            unsubscribe()
        with self._lock:
            timer, self._files_timer = self._files_timer, None
        if timer is not None:
            timer.cancel()

        if getattr(self, "_permission_broker_configured", False):
            with contextlib.suppress(Exception):
                from scigent.permissions.broker import broker

                broker().ports.publish = None  # no UI any more: user-routed requests deny at once
                broker().ports.deliver_to_host = None

        # 2. Leave the updates hub, then close the session host (rails fenced + unsubscribed in the
        #    reverse order of start()).
        self._unsubscribe_session_updates()
        if self.host is not None and self._host_started and self._loop.running:
            try:
                self._loop.run(self.host.close(), timeout=30)
            except Exception:  # noqa: BLE001
                logger.exception("closing the session host failed")
            self._host_started = False

        # 3. Memory sweep (SOFT-2849) — deliberately NOT time-bounded (SOFT-2266).
        if sweep and self.gateway is not None and self._gateway_entered:
            self._status("stopping", "Saving session memory…")

            def _on_close(_sid: str, label: str, status: str) -> None:
                if status != "closing":
                    self._status("stopping", f"Saving session memory: {label} — {status}")

            try:
                self.gateway.shutdown(None, on_progress=_on_close)
            except Exception:  # noqa: BLE001 - teardown must never be blocked by the sweep
                logger.exception("desktop core: session-memory sweep failed at shutdown")

        # 4. Leave the gateway context (supervisor, bus subscribers, DB).
        if self.gateway is not None and self._gateway_entered:
            exit_ = getattr(self.gateway, "__exit__", None)
            if callable(exit_):
                try:
                    exit_(None, None, None)
                except Exception:  # noqa: BLE001
                    logger.exception("gateway teardown failed")
            self._gateway_entered = False

        if self._qt_sink is not None:
            self._qt_sink.close()
        self._loop.stop()
        self._status("stopped")

    # ============================================================================== helpers
    def _require_running(self) -> Any:
        if self.host is None or self._shut_down:
            raise CoreError("The SCIGENT core is not running.")
        return self.host

    def _state_db(self) -> Any:
        from scigent.state.db import get_state_db

        return get_state_db(self.config)

    def _require_owned(self, session_id: str) -> None:
        self._require_running()
        now = time.monotonic()
        with self._lock:
            if self._owned_until.get(session_id, 0.0) > now:
                return
        owner = self.gateway.session_owner(session_id)
        if owner is None or owner != self._caller:
            raise SessionNotFound(session_id)
        with self._lock:
            # A short positive cache: a Files walk calls list_files once per folder and the rail asks
            # turn_status per row; ownership does not change within seconds (a session is never
            # re-owned), so one DB read covers the burst.
            if len(self._owned_until) > 2048:
                self._owned_until = {k: v for k, v in self._owned_until.items() if v > now}
            self._owned_until[session_id] = now + OWNER_CACHE_S

    def _call_host(self, name: str, *args: Any, session_id: str | None = None, **kwargs: Any) -> Any:
        """Call a SYNC ``SessionHost`` method on this (worker) thread, mapping host refusals."""
        host = self._require_running()
        from scigent.session_host import HostRefused, SessionNotOwned

        call_args = (session_id, *args) if session_id is not None else args
        try:
            return getattr(host, name)(*call_args, **kwargs)
        except SessionNotOwned as exc:
            raise SessionNotFound(session_id or "") from exc
        except HostRefused as exc:
            raise CoreError(exc.message) from exc

    def _artifact_root(self, session_id: str) -> Path:
        self._require_owned(session_id)
        with self._lock:
            cached = self._roots.get(session_id)
        if cached is not None and cached.is_dir():
            return cached
        from scigent.artifacts import artifacts_dir
        from scigent.state.sessions import ensure_session_home

        root = artifacts_dir(ensure_session_home(session_id, config=self.config))
        with self._lock:
            if len(self._roots) > 512:
                self._roots.clear()
            self._roots[session_id] = root
        return root

    def _remember(self, summary: SessionSummary) -> SessionSummary:
        with self._lock:
            cost = self._costs.get(summary.id)
            if cost is not None and summary.total_cost_usd is None:
                summary = replace(summary, total_cost_usd=cost)
            prior = self._summaries.get(summary.id)
            if summary.tokens_total is None and prior is not None and prior.tokens_total is not None:
                summary = replace(summary, tokens_total=prior.tokens_total)  # keep the last known total
            self._summaries[summary.id] = summary
        return summary

    # ============================================================================== translator hooks
    # These run on the loop thread: no DB, no blocking — cache updates and hub posts only.
    def _on_status(self, session_id: str, state: str) -> None:
        if state == "running":
            with self._lock:
                waiters = self._turn_waiters.pop(session_id, [])
            for ev in waiters:
                ev.set()
        rail_state = "running" if state in ("running", "interrupting") else ("failed" if state == "failed" else "idle")
        with self._lock:
            cur = self._summaries.get(session_id)
            if cur is not None and cur.status != rail_state:
                cur = self._summaries[session_id] = replace(cur, status=rail_state, updated_at=time.time())  # type: ignore[arg-type]
            else:
                cur = None
            self._rail_dirty = True
        if cur is not None and self._hub is not None:
            self._hub.post("sessionUpserted", cur)

    def _on_usage(self, session_id: str, total_cost_usd: float) -> None:
        with self._lock:
            self._costs[session_id] = total_cost_usd
            cur = self._summaries.get(session_id)
            if cur is not None:
                cur = self._summaries[session_id] = replace(cur, total_cost_usd=total_cost_usd)
        if cur is not None and self._hub is not None:
            self._hub.post("sessionUpserted", cur)

    def _on_turn_end(self, session_id: str) -> None:
        if self._hub is not None:
            for aspect in ("files", "ledger", "artifacts"):
                self._hub.post("workspaceChanged", session_id, aspect)
        with self._lock:
            parent = self._child_parent.get(session_id)
            self._dirty_hosts.add(session_id)
            if parent:
                self._dirty_hosts.add(self._root_of(parent))
            self._rail_dirty = True
        self._wake.set()

    def _on_child_activity(self, host_id: str, _child_id: str) -> None:
        with self._lock:
            self._dirty_hosts.add(self._root_of(host_id))
        self._wake.set()

    def _on_notification(self, note: Notification) -> None:
        with self._lock:
            self._dirty_hosts.add(self._root_of(note.session_id))
            self._rail_dirty = True
        self._wake.set()

    def _parent_of(self, session_id: str) -> str | None:
        with self._lock:
            return self._child_parent.get(session_id)

    def _root_of(self, session_id: str) -> str:
        seen = 0
        cur = session_id
        while seen < MAX_CHILD_DEPTH + 2:
            parent = self._child_parent.get(cur)
            if parent is None:
                return cur
            cur, seen = parent, seen + 1
        return cur

    # ============================================================================== poller
    def _poll_loop(self) -> None:
        """Session-rail diff + delegation-tree refresh."""
        last_rail = 0.0
        while not self._stop.is_set():
            woke = self._wake.wait(self._poll_interval_s)
            if self._stop.is_set():
                return
            if woke:
                self._wake.clear()
                time.sleep(0.25)  # coalesce a burst of deltas into one refresh
            now = time.monotonic()
            with self._lock:
                rail_due = self._rail_dirty or now - last_rail >= self._poll_interval_s
                self._rail_dirty = False
                hosts = set(self._dirty_hosts)
                self._dirty_hosts.clear()
                for host in self._watched_hosts:
                    if any(not c.terminal for c in self._children.get(host, {}).values()):
                        hosts.add(host)
            if rail_due:
                last_rail = now
                try:
                    self._refresh_rail()
                except Exception as exc:  # noqa: BLE001 - a poll failure must not kill the poller
                    logger.debug("session rail refresh failed", exc_info=True)
                    self._note_rail_failure(exc)
                else:
                    self._note_rail_ok()
            self._prune_children()
            self._poll_active_ledger()
            for host in hosts:
                if self._stop.is_set():
                    return
                try:
                    self._refresh_children(host)
                except SessionNotFound:
                    with self._lock:
                        self._watched_hosts.discard(host)
                except Exception:  # noqa: BLE001
                    logger.debug("children refresh failed for %s", host, exc_info=True)

    def _poll_active_ledger(self) -> None:
        """Post ``workspaceChanged(sid, "ledger")`` whenever the ACTIVE session's
        ``sessions.ledger_revision`` moved -- a backstop for ledger writes no wire event announces: the
        interim recorder (after a tool batch whose output event already went out) while a turn runs,
        and the async contract-check verdicts that land after it, while the session is idle. One
        one-row revision read per poll interval."""
        if self._hub is None:
            return
        sid = getattr(self._hub, "active_session_id", None)
        if not sid:
            return
        try:
            revision = int(self._state_db().get_ledger_revision(sid))
        except Exception:  # noqa: BLE001 - a poll failure must not kill the poller
            logger.debug("ledger revision poll failed for %s", sid, exc_info=True)
            return
        with self._lock:
            last = self._ledger_revisions.get(sid)
            self._ledger_revisions[sid] = revision
        if last is not None and last != revision:
            self._hub.post("workspaceChanged", sid, "ledger")

    def _note_rail_failure(self, exc: BaseException) -> None:
        self._rail_failures += 1
        if self._rail_failures >= DEGRADED_AFTER_FAILURES and not self._degraded and not self._stop.is_set():
            self._degraded = True
            logger.warning("desktop core degraded: %s", exc)
            self._status("degraded", f"Database unreachable: {exc}")

    def _note_rail_ok(self) -> None:
        self._rail_failures = 0
        if self._degraded and not self._stop.is_set():
            self._degraded = False
            self._status("ready", "Reconnected")

    def _prune_children(self) -> None:
        """Forget finished delegation trees of hosts nobody is looking at (bounded memory)."""
        active = getattr(self._hub, "active_session_id", None) if self._hub is not None else None
        with self._lock:
            for host in list(self._children):
                kids = self._children[host]
                if (
                    not kids
                    or host == active
                    or host in self._dirty_hosts
                    or any(not c.terminal for c in kids.values())
                ):
                    continue
                for cid in kids:
                    if self._child_parent.get(cid) is not None:
                        self._child_parent.pop(cid, None)
                del self._children[host]
                self._watched_hosts.discard(host)
            for sid in [k for k, v in self._turn_waiters.items() if not v]:
                del self._turn_waiters[sid]

    def _refresh_rail(self) -> None:
        with self._lock:
            before = dict(self._summaries)
        rows = self._fetch_sessions(include_archived=False, limit=100)
        if self._hub is None:
            return
        for row in rows:
            old = before.get(row.id)
            if old != row:
                self._hub.post("sessionUpserted", row)

    def _refresh_children(self, host: str) -> None:
        if host not in self._watched_hosts:
            return
        with self._lock:
            old = dict(self._children.get(host, {}))
        new = self._compute_children(host)
        self._store_children(host, new)
        if self._hub is None:
            return
        for child in new:
            prev = old.get(child.id)
            if prev == child:
                continue
            if child.terminal and (prev is None or not prev.terminal):
                self._hub.post("childFinished", child.parent_id, child)
            else:
                self._hub.post("childUpserted", child.parent_id, child)

    # ============================================================================== sessions
    def _fetch_sessions(self, *, include_archived: bool, limit: int) -> list[SessionSummary]:
        envelope = self._call_host(
            "list_sessions", limit=max(1, min(int(limit), 200)), include_archived=include_archived
        )
        index = self._project_index_or_none()
        rows = []
        tokens = self._session_token_totals([str(w.get("id")) for w in envelope.get("data", [])])
        for wire_item in envelope.get("data", []):
            with self._lock:
                cost = self._costs.get(str(wire_item.get("id")))
            summary = wire.file_summary(wire.session_list_item_to_summary(wire_item, total_cost_usd=cost), index)
            if summary.id in tokens:
                summary = replace(summary, tokens_total=tokens[summary.id])
            if self._translator is not None:
                live = self._translator.turn_status(summary.id)
                if live is not None and live.state == "failed" and summary.status == "idle":
                    summary = replace(summary, status="failed")
            rows.append(summary)
        keys = self._session_sort_keys([r.id for r in rows])
        placed = sorted_by_sort_key([replace(r, sort_key=keys.get(r.id)) for r in rows])
        return [self._remember(r) for r in placed]

    def _session_sort_keys(self, session_ids: list[str]) -> dict[str, float | None]:
        """The manual rail positions of ``session_ids``. Best effort: an unreadable store yields
        ``{}`` (every row unplaced, i.e. the natural newest-first order)."""
        if not session_ids:
            return {}
        try:
            return dict(self._call_host("session_sort_keys", session_ids))
        except Exception:  # noqa: BLE001 - the order is decoration; the session list must still load
            logger.debug("session sort keys unavailable", exc_info=True)
            return {}

    def _apply_session_order(self, project_id: str | None, ordered_ids: list[str]) -> None:
        """Write the ``manual_order_keys`` of one project bucket (``None`` = no project). The bucket
        is read whole from the store (every owned member, archived and old ones included, by
        ``sort_key``), not from a recency-capped listing, so no placed member outside the listed
        window keeps a stale key that collides with the new order."""
        host_pid = self._host_project_id(project_id) if project_id else self._project_index().default_id
        if host_pid is None:
            raise CoreError("There is no default project to order.")
        rows = self._call_host("project_session_sort_keys", host_pid)
        current = [(str(sid), None if key is None else float(key)) for sid, key in rows]
        keys = manual_order_keys(current, ordered_ids)
        if keys:
            self._call_host("set_session_sort_keys", keys)
            with self._lock:
                for sid, key in keys.items():
                    cur = self._summaries.get(sid)
                    if cur is not None:
                        self._summaries[sid] = replace(cur, sort_key=key)

    def _session_token_totals(self, session_ids: list[str]) -> dict[str, int]:
        """Tokens spent per session (input + output + cache; the cost ledger's non-delegation rows,
        the same scope as the rail's cost). Best effort: an unreadable ledger yields ``{}``."""
        try:
            totals = _token_totals(self._state_db(), [s for s in session_ids if s and s != "None"][:500])
        except Exception:  # noqa: BLE001 - tokens are decoration
            logger.debug("session token totals unavailable", exc_info=True)
            return {}
        return {sid: sum(v) for sid, v in totals.items()}

    def list_sessions(self, *, include_archived: bool = False, limit: int = 100) -> list[SessionSummary]:
        return self._fetch_sessions(include_archived=include_archived, limit=limit)

    def create_session(
        self,
        *,
        runtime: Mapping[str, object] | None = None,
    ) -> SessionSummary:
        from pydantic import ValidationError

        from scigent.session_host.contract import SessionCreateRequest

        fields: dict[str, Any] = {}
        if runtime:
            fields["runtime_controls"] = dict(runtime)
        try:
            body = SessionCreateRequest.model_validate(fields) if fields else None
        except ValidationError as exc:
            raise CoreError(f"Invalid session settings: {exc.errors()[0].get('msg', exc)}") from exc
        snap = self._call_host("create_session", body)
        sid = str(snap["id"])
        summary = next((s for s in self._fetch_sessions(include_archived=False, limit=20) if s.id == sid), None)
        if summary is None:
            now = time.time()
            summary = self._remember(SessionSummary(id=sid, title=None, created_at=now, updated_at=now))
        if self._hub is not None:
            self._hub.post("sessionUpserted", summary)
        return summary

    def _update_session(self, session_id: str, **fields: Any) -> SessionSummary:
        from pydantic import ValidationError

        from scigent.session_host.contract import UpdateSessionRequest

        try:
            body = UpdateSessionRequest(**fields)
        except ValidationError as exc:
            raise CoreError(str(exc.errors()[0].get("msg", exc))) from exc
        resp = self._call_host("update_session", body, session_id=session_id)
        with self._lock:
            cur = self._summaries.get(session_id)
        base = cur or SessionSummary(id=session_id, title=None)
        project_name, project_id = base.project_name, base.project_id
        if resp.get("project_id"):
            index = self._project_index_or_none()
            if index is not None:
                project_id = index.facade_id(resp["project_id"])
                project_name = resp.get("project_name") if project_id is not None else None
        summary = self._remember(
            replace(
                base,
                title=resp.get("title", base.title),
                archived=bool(resp.get("archived", base.archived)),
                project_name=project_name,
                project_id=project_id,
                updated_at=float(resp.get("updated_at") or base.updated_at),
                # a bucket change unplaced the row in the store (StateDB.move_session_to_project)
                sort_key=base.sort_key if project_id == base.project_id else None,
            )
        )
        if self._hub is not None:
            self._hub.post("sessionUpserted", summary)
        return summary

    def archive_session(self, session_id: str, archived: bool = True) -> SessionSummary:
        return self._update_session(session_id, archived=bool(archived))

    def rename_session(self, session_id: str, title: str) -> SessionSummary:
        return self._update_session(session_id, title=title)

    # ============================================================================== projects
    def _project_index(self) -> wire.ProjectIndex:
        envelope = self._call_host("list_projects")
        index = wire.project_index(envelope)
        keys: dict[str, float | None] = {}
        for row in envelope.get("data", []):
            raw = row.get("sort_key")
            keys[str(int(row["id"]))] = None if raw is None else float(raw)
        placed = sorted_by_sort_key([replace(p, sort_key=keys.get(p.id)) for p in index.projects])
        return replace(index, projects=tuple(placed))

    def _project_index_or_none(self) -> wire.ProjectIndex | None:
        """The project index for filing a listing; None (rows stay unfiled) if the host cannot say."""
        try:
            return self._project_index()
        except Exception:  # noqa: BLE001 - grouping is decoration; the session list must still load
            logger.debug("project listing unavailable", exc_info=True)
            return None

    @staticmethod
    def _host_project_id(project_id: str) -> int:
        try:
            return int(project_id)
        except (TypeError, ValueError):
            raise CoreError("That project no longer exists.") from None

    def _post_projects_changed(self, *, sessions: bool) -> None:
        if self._hub is not None:
            self._hub.post("projectsChanged")
            if sessions:
                self._hub.post("sessionsChanged")

    def list_projects(self) -> list[ProjectSummary]:
        return list(self._project_index().projects)

    def _require_unique_label(self, label: str, *, exclude: str | None = None) -> None:
        """The facade contract (and FakeCore): labels are unique REGARDLESS OF CASE. The host's index
        is case-sensitive, so check here first."""
        folded = label.casefold()
        if any(p.name.casefold() == folded and p.id != exclude for p in self.list_projects()):
            raise CoreError(f"A project named \u201c{label}\u201d already exists.")

    def create_project(self, name: str) -> ProjectSummary:
        label = normalize_project_name(name)
        self._require_unique_label(label)
        row = self._call_host("create_project", label)
        project = ProjectSummary(id=str(int(row["id"])), name=str(row.get("display_name") or row.get("name")))
        self._post_projects_changed(sessions=False)
        return project

    def rename_project(self, project_id: str, name: str) -> ProjectSummary:
        label = normalize_project_name(name)
        self._require_unique_label(label, exclude=project_id)
        row = self._call_host("rename_project", self._host_project_id(project_id), label)
        project = ProjectSummary(id=str(int(row["id"])), name=str(row.get("display_name") or row.get("name")))
        self._post_projects_changed(sessions=True)
        return project

    def delete_project(self, project_id: str) -> list[str]:
        resp = self._call_host("delete_project", self._host_project_id(project_id))
        moved = [str(sid) for sid in resp.get("moved", [])]
        # A position in the deleted project means nothing in "no project": StateDB.delete_project
        # unplaced the moved rows in the same transaction; mirror that in the cache.
        with self._lock:
            for sid in moved:
                cur = self._summaries.get(sid)
                if cur is not None:
                    self._summaries[sid] = replace(cur, project_id=None, project_name=None, sort_key=None)
        self._post_projects_changed(sessions=True)
        return moved

    def move_session_to_project(
        self, session_id: str, project_id: str | None, index: int | None = None
    ) -> SessionSummary:
        if project_id:
            target = self._host_project_id(project_id)
        else:
            default_id = self._project_index().default_id
            if default_id is None:
                raise CoreError("There is no default project to move this session to.")
            target = default_id
        # StateDB.move_session_to_project unplaces a session that changes bucket in the same write
        # (a position in the old bucket means nothing in the new one); _update_session mirrors it.
        summary = self._update_session(session_id, project_id=target)
        if index is None:
            return summary
        try:
            visible = [
                r.id
                for r in self._fetch_sessions(include_archived=False, limit=200)
                if r.project_id == summary.project_id and r.parent_session_id is None and r.id != session_id
            ]
            at = max(0, min(int(index), len(visible)))
            visible.insert(at, session_id)
            # The WHOLE listed bucket, not just the prefix: unplaced rows list first, so leaving the
            # ones after ``at`` unplaced would lift them above the moved row.
            self._apply_session_order(summary.project_id, visible)
        except Exception:  # noqa: BLE001 - the move succeeded; only the placement is lost
            logger.warning("could not place session %s at %s", session_id, index, exc_info=True)
        with self._lock:
            summary = self._summaries.get(session_id, summary)
        if self._hub is not None:
            self._hub.post("sessionsChanged")
        return summary

    def reorder_sessions(self, project_id: str | None, ordered_ids: list[str]) -> None:
        if project_id and project_id not in {p.id for p in self._project_index().projects}:
            raise CoreError("That project no longer exists.")
        self._apply_session_order(project_id or None, list(ordered_ids))
        if self._hub is not None:
            self._hub.post("sessionsChanged")

    def reorder_projects(self, ordered_ids: list[str]) -> None:
        current = [(p.id, p.sort_key) for p in self._project_index().projects]
        keys = manual_order_keys(current, list(ordered_ids))
        if keys:
            self._call_host("set_project_sort_keys", {int(pid): key for pid, key in keys.items()})
        self._post_projects_changed(sessions=False)

    # ============================================================================== chat
    def load_transcript(self, session_id: str, *, before: str | None = None, limit: int = 50) -> TranscriptPage:
        envelope = self._call_host(
            "list_items",
            session_id=session_id,
            limit=max(1, min(int(limit), 200)),
            order="desc",
            after=before,
            around=None,
            window=40,
        )
        data = list(envelope.get("data", []))
        has_more = bool(envelope.get("has_more"))
        items = wire.wire_items_oldest_first(session_id, data, newest_first=True)
        if before is None and self._translator is not None:
            # A view opened mid-turn: the open live segments / tool calls are not persisted yet. They
            # join the page, and are re-posted on the hub so in-flight deltas resolve exactly
            # (``WireTranslator.republish_live``).
            known = {i.id for i in items}
            items = items + tuple(i for i in self._translator.live_items(session_id) if i.id not in known)
            self._translator.republish_live(session_id)
        older = str(data[-1]["id"]) if has_more and data else None
        return TranscriptPage(session_id, items, has_more_older=has_more and older is not None, older_cursor=older)

    def turn_status(self, session_id: str) -> TurnStatus:
        self._require_owned(session_id)
        gw = self.gateway
        running = bool(
            gw.is_running(session_id)
            or gw.has_active_ingress(session_id)
            or self._require_running().is_child_streaming(session_id)
        )
        live = self._translator.turn_status(session_id) if self._translator is not None else None
        if running:
            phase = live.phase if live is not None and live.state == "running" else None
            return TurnStatus(session_id, "running", phase=phase)
        if live is not None and live.state == "failed":
            return live
        return TurnStatus(session_id, "idle")

    def _submit_event(self, session_id: str, ev: Any, *, expect_turn: bool) -> SendResult:
        """Run ``SessionHost.post_event`` on the loop; return as soon as the turn STARTED, was queued or
        was refused."""
        host = self._require_running()
        from scigent.session_host import HostRefused, SessionNotOwned

        waiter = threading.Event()
        if expect_turn:
            with self._lock:
                self._turn_waiters.setdefault(session_id, []).append(waiter)
        future = self._loop.submit(host.post_event(session_id, ev))
        with self._lock:
            self._inflight = [(s, f) for s, f in self._inflight if not f.done()]
            self._inflight.append((session_id, future))
        future.add_done_callback(_log_turn_failure)
        deadline = time.monotonic() + SEND_DECISION_TIMEOUT_S
        while time.monotonic() < deadline and not future.done() and not waiter.is_set():
            waiter.wait(0.02)
        with self._lock:
            pending = self._turn_waiters.get(session_id)
            if pending and waiter in pending:
                pending.remove(waiter)
            if pending is not None and not pending:
                self._turn_waiters.pop(session_id, None)
        if waiter.is_set() and not future.done():
            return SendResult(True, queued=False)
        if not future.done():
            return SendResult(True, queued=False, reason="still starting")
        exc = future.exception()
        if isinstance(exc, SessionNotOwned):
            raise SessionNotFound(session_id) from exc
        if isinstance(exc, HostRefused):
            return SendResult(False, reason=exc.message)
        if exc is not None:
            raise CoreError(f"Sending failed: {exc}") from exc
        result = future.result() or {}
        if result.get("deduped"):
            # GW-2: a dedupe means this send did NOT start or queue anything; the identical message is
            # still in flight. Report it as not sent so the composer restores the draft and says why.
            # Plain words only: the host's machine code (``reason``) stays out of the user's view, and
            # the text does not claim which turn holds the original (a wake may be the live consumer).
            return SendResult(
                False,
                item_id=result.get("duplicate_of_item_id"),
                reason="Not sent: this exact message is still waiting for a reply.",
            )
        return SendResult(True, queued=not waiter.is_set())

    def send_message(self, session_id: str, text: str, *, attachments: Sequence[str] = ()) -> SendResult:
        from scigent.session_host.contract import EventRequest

        body = (text or "").strip()
        if not body:
            return SendResult(False, reason="empty message")
        if attachments:
            # The @-mention preamble: one `[Attached: <path>]` marker per line, a blank line, then the
            # typed text — the kernel and the title synthesiser both key on exactly this shape.
            body = "\n".join(f"[Attached: {p}]" for p in attachments) + "\n\n" + body
        return self._submit_event(session_id, EventRequest(type="message", content=body), expect_turn=True)

    def run_slash_command(self, session_id: str, name: str, arguments: str = "") -> SendResult:
        from scigent.session_host.contract import EventRequest

        ev = EventRequest(type="slash_command", data={"kind": "skill", "name": name, "arguments": arguments})
        return self._submit_event(session_id, ev, expect_turn=True)

    def interrupt(self, session_id: str) -> bool:
        from scigent.session_host import HostRefused, SessionNotOwned
        from scigent.session_host.contract import EventRequest

        host = self._require_running()
        if self._translator is not None:
            self._translator.mark_interrupting(session_id)
        future = self._loop.submit(host.post_event(session_id, EventRequest(type="interrupt")))
        try:
            result = future.result(timeout=60) or {}
        except SessionNotOwned as exc:
            raise SessionNotFound(session_id) from exc
        except HostRefused as exc:
            raise CoreError(exc.message) from exc
        except concurrent.futures.TimeoutError as exc:
            raise CoreError("Stopping is taking longer than expected.") from exc
        return bool(result.get("signalled"))

    def list_slash_commands(self, session_id: str | None = None) -> list[SlashCommand]:  # noqa: ARG002
        skills = self._call_host("visible_skills")
        return [SlashCommand(name=str(s["name"]), description=str(s.get("description") or "")) for s in skills]

    def _controls_from_view(self, view: Mapping[str, Any], *, editable: bool) -> RuntimeControls:
        """The host view's effective selections plus the provider-served picker vocabulary (X1); a view
        without one keeps the ``contracts`` fallback."""
        eff = view["effective"]
        models = tuple(str(m) for m in view.get("models") or ()) or MODELS
        efforts = tuple(str(e) for e in view.get("efforts") or ()) or EFFORTS
        return RuntimeControls(
            host_model=str(eff["host_model"]),
            specialist_model=str(eff["specialist_model"]),
            host_effort=str(eff["host_effort"]),
            specialist_effort=str(eff["specialist_effort"]),
            editable=editable,
            models=models,
            efforts=efforts,
        )

    def get_runtime_controls(self, session_id: str) -> RuntimeControls:
        host = self._require_running()
        from scigent.session_host import HostRefused, SessionNotOwned

        try:
            view = host.runtime_controls_view(session_id)
            editable = bool(host.runtime_controls_editable(session_id))
        except SessionNotOwned as exc:
            raise SessionNotFound(session_id) from exc
        except HostRefused as exc:
            if exc.code == "conflict":  # invalid stored runtime controls
                raise CoreError("This session's stored model settings are invalid.") from exc
            raise CoreError(exc.message) from exc
        return self._controls_from_view(view, editable=editable)

    def set_runtime_controls(self, session_id: str, changes: Mapping[str, object]) -> RuntimeControls:
        from pydantic import ValidationError

        from scigent.session_host.contract import RuntimeControlsPatch

        unknown = set(changes) - RUNTIME_CONTROL_KEYS
        if unknown:
            raise CoreError(f"Unknown runtime control(s): {', '.join(sorted(unknown))}")
        try:
            body = RuntimeControlsPatch.model_validate(dict(changes))
        except ValidationError as exc:
            raise CoreError(f"Invalid runtime controls: {exc.errors()[0].get('msg', exc)}") from exc
        view = self._call_host("update_runtime_controls", body, session_id=session_id)
        return self._controls_from_view(view, editable=True)

    def list_runtime_profiles(self, session_id: str) -> list[RuntimeProfile]:
        """``contracts.RUNTIME_PROFILES`` whose models/efforts the session's runtime controls offer."""
        return profiles_for(self.get_runtime_controls(session_id), RUNTIME_PROFILES)

    def _known_delegate_chain(self, session_id: str) -> list[str]:
        """``session_id`` and its delegation ancestors as this core has listed them (no host call)."""
        from scigent.runtime import autonomy

        chain = [session_id]
        with self._lock:
            while len(chain) <= autonomy.MAX_CHAIN_HOPS:
                parent = self._child_parent.get(chain[-1])
                if not parent or parent in chain:
                    break
                chain.append(parent)
        return chain

    def get_throttle_mode(self, session_id: str) -> ThrottleMode:
        """The session's EFFECTIVE autonomy mode (``scigent.runtime.autonomy``, throttling plan §C).

        Its own choice, narrowed by what it inherits down the delegation chain (a child only narrows),
        else the default. Persisted in the per-user settings store OUTSIDE ``SCIGENT_HOME`` and injected
        into every turn by the kernel. No host call: lineage comes from the children this core has
        listed, so an unknown id reads its own choice or the default. A fork
        (``fork_from_ledger_node``) is an independent session: it does not inherit.
        """
        from scigent.runtime import autonomy

        return ThrottleMode(autonomy.effective_mode(session_id, ancestors=self._known_delegate_chain))

    def set_throttle_mode(self, session_id: str, mode: ThrottleMode | int) -> ThrottleMode:
        """Persist the session's own mode (even mode 3: once chosen, its text rides every turn) and
        return the resulting EFFECTIVE mode. ``CoreError`` outside 0..3 or when the store cannot be
        written."""
        from scigent.runtime import autonomy

        value = coerce_throttle_mode(mode)
        try:
            autonomy.store().set_session(session_id, int(value))
        except (autonomy.AutonomyStoreError, ValueError) as exc:
            raise CoreError(f"Could not save the autonomy mode: {exc}") from exc
        return self.get_throttle_mode(session_id)

    # ============================================================================== active directory
    def _session_row(self, session_id: str) -> Mapping[str, Any] | None:
        """The session row; None when unknown or unreadable."""
        try:
            return self._state_db().get_session(session_id)
        except Exception:  # noqa: BLE001 - display fields never fail the caller
            logger.debug("session row unreadable for %s", session_id, exc_info=True)
            return None

    def _code_dev_status_for(self, session_id: str, buffer: Any = _UNSET) -> CodeDevStatus | None:
        row = self._session_row(session_id)
        if row is None or row.get("parent_session_id"):
            return None
        active_dir = wire.dir_or_none(row.get("active_dir"))
        if buffer is _UNSET:
            buffer = _runtime_buffer_status(session_id) if active_dir else None
        return wire.code_dev_status(
            session_id,
            active_dir=active_dir,
            buffer=buffer,
            dir_missing=active_dir is not None and not Path(active_dir).is_dir(),
        )

    def get_code_dev_status(self, session_id: str) -> CodeDevStatus | None:
        self._require_owned(session_id)
        return self._code_dev_status_for(session_id)

    def _after_dir_change(self, session_id: str, active_dir: str | None) -> SessionSummary:
        with self._lock:
            base = self._summaries.get(session_id) or SessionSummary(id=session_id, title=None)
        summary = self._remember(replace(base, active_dir=active_dir))
        status = self._code_dev_status_for(session_id)
        if self._hub is not None:
            self._hub.post("sessionUpserted", summary)
            if status is not None:
                self._hub.post("codeDevStatusChanged", status)
        return summary

    def set_active_dir(self, session_id: str, path: str) -> SessionSummary:
        """User-only (the chip's folder chooser); host refusals surface as :class:`CoreError`."""
        from scigent.session_host.contract import SetActiveDirRequest

        self._require_owned(session_id)
        if not isinstance(path, str) or not path.strip():
            raise CoreError("Choose a folder for this session.")
        resp = self._call_host("set_active_dir", SetActiveDirRequest(active_dir=path), session_id=session_id)
        return self._after_dir_change(session_id, wire.dir_or_none(resp.get("active_dir")))

    # ============================================================================== stored data
    # The data browser (scigent.state.browse): tables READ-ONLY on a read-only connection, values
    # redacted there; memory edits/deletes only through the memory API it wraps.
    def _browse_db(self) -> Any:
        self._require_running()
        return self._state_db()

    @staticmethod
    def _memory_user_id() -> int:
        from scigent.profile import get_profile

        try:
            return int(get_profile().user_id_int)
        except Exception:  # noqa: BLE001 - the desktop is single-user: the seeded local user
            return 1

    def list_data_tables(self) -> list[DataTable]:
        from scigent.state import browse

        try:
            tables = browse.list_tables(self._browse_db()._engine)  # noqa: SLF001 - the state DB's engine
        except browse.BrowseError as exc:
            raise CoreError(str(exc)) from exc
        return [DataTable(t.name) for t in tables]

    def read_data_page(self, table: str, *, offset: int = 0, limit: int = DATA_PAGE_SIZE, query: str = "") -> DataPage:
        from scigent.state import browse

        try:
            page = browse.read_page(
                self._browse_db()._engine,  # noqa: SLF001
                table,
                offset=offset,
                limit=limit,
                query=query,
            )
        except browse.BrowseError as exc:
            raise CoreError(str(exc)) from exc
        return DataPage(
            page.table,
            tuple(_data_column(c) for c in page.columns),
            page.rows,
            page.offset,
            page.limit,
            page.has_more,
            page.query,
        )

    def read_data_row_count(self, table: str, *, query: str = "") -> int:
        from scigent.state import browse

        try:
            return browse.count_rows(self._browse_db()._engine, table, query=query)  # noqa: SLF001
        except browse.BrowseError as exc:
            raise CoreError(str(exc)) from exc

    def list_memory_entries(self) -> list[MemoryEntry]:
        from scigent.state import browse

        rows = browse.list_memory(self._browse_db(), user_id=self._memory_user_id())
        return [
            MemoryEntry(
                r.scope,
                r.id,
                r.content,
                r.category,
                r.updated_at,
                r.project_name,
                r.pinned,
                r.reinforcement_count,
                r.in_prompt,
            )
            for r in rows
        ]

    def edit_memory_entry(self, scope: MemoryScope, entry_id: int, content: str) -> None:
        from scigent.state import browse

        try:
            browse.edit_memory(self._browse_db(), scope, entry_id, content, user_id=self._memory_user_id())
        except browse.BrowseError as exc:
            raise CoreError(str(exc)) from exc

    def delete_memory_entry(self, scope: MemoryScope, entry_id: int) -> None:
        from scigent.state import browse

        try:
            browse.delete_memory(self._browse_db(), scope, entry_id, user_id=self._memory_user_id())
        except browse.BrowseError as exc:
            raise CoreError(str(exc)) from exc

    def set_memory_entry_pinned(self, scope: MemoryScope, entry_id: int, pinned: bool) -> None:
        from scigent.state import browse

        try:
            browse.set_memory_pinned(self._browse_db(), scope, entry_id, pinned, user_id=self._memory_user_id())
        except browse.BrowseError as exc:
            raise CoreError(str(exc)) from exc

    def load_whiteboard(self, session_id: str) -> Board:
        from scigent.whiteboard import feed, render, store

        try:
            board = store.load_board(store.board_path(self._artifact_root(session_id)))
        except OSError as exc:
            raise CoreError(str(exc)) from exc
        if board.strokes:
            feed.prime(session_id, render.snapshot(board, since_seq=0))
        return board

    def save_whiteboard(self, session_id: str, board: Board) -> None:
        from scigent.whiteboard import store

        try:
            store.save_board(store.board_path(self._artifact_root(session_id)), board)
        except OSError as exc:
            raise CoreError(str(exc)) from exc

    def push_whiteboard(self, session_id: str, board: Board) -> None:
        from scigent.whiteboard import feed, render

        self._require_owned(session_id)
        feed.offer(session_id, render.snapshot(board, since_seq=board.pushed_seq))

    def _subscribe_code_dev_status(self) -> None:
        """Buffer changes from the workspace runtime (coalesced, off the UI thread) -> the hub. Only the
        real default gateway is wired; an injected test double is left alone."""
        if self._gateway_factory is not _default_gateway_factory:
            return
        try:
            from scigent.workspace.runtime import get_runtime

            self._code_dev_unsubscribe = get_runtime(self.config).subscribe(self._on_code_dev_status)
        except Exception:  # noqa: BLE001 - the chip still reads on demand; it just is not live
            logger.exception("code-dev status subscription failed")

    def _subscribe_workspace_changes(self) -> None:
        """Files the workspace writes (or an external op over them) refresh the files panel mid-turn."""
        from scigent.workspace import changes

        self._files_unsubscribe = changes.subscribe(self._on_workspace_change)

    def _on_workspace_change(self, change: Any) -> None:
        """Writer thread: queue ``workspaceChanged(files)`` for each session whose workspace the change
        touches, posted once per coalescing window. Never raises into the writer."""
        if self._hub is None or self._shut_down:
            return
        try:
            from scigent.workspace.active_dir import dir_key, is_within

            with self._lock:
                roots = list(self._roots.items())
            key = None if change.path is None else dir_key(change.path)
            touched = {
                sid
                for sid, root in roots
                if key is None
                or is_within(key, rk := dir_key(root))
                or (change.stage == "external" and is_within(rk, key))
            }
        except Exception:  # noqa: BLE001
            logger.debug("workspace change unmapped", exc_info=True)
            return
        if not touched:
            return
        with self._lock:
            self._files_pending |= touched
            if self._files_timer is not None:
                return
            timer = self._files_timer = threading.Timer(FILES_CHANGED_COALESCE_S, self._post_file_changes)
        timer.daemon = True
        timer.start()

    def _post_file_changes(self) -> None:
        with self._lock:
            pending, self._files_pending = self._files_pending, set()
            self._files_timer = None
        if self._hub is None or self._shut_down:
            return
        for sid in sorted(pending):
            self._hub.post("workspaceChanged", sid, "files")

    def _on_code_dev_status(self, session_id: str, buffer: Any) -> None:
        """Runtime timer thread: map and post. Never raises into the runtime."""
        if self._hub is None or self._shut_down:
            return
        try:
            status = self._code_dev_status_for(session_id, buffer)
        except Exception:  # noqa: BLE001
            logger.debug("code-dev status for %s unreadable", session_id, exc_info=True)
            return
        if status is not None:
            self._hub.post("codeDevStatusChanged", status)

    # ============================================================================== delegation
    def _compute_children(self, host: str) -> list[ChildSummary]:
        self._require_owned(host)
        from scigent.delegation.child_sessions import to_child_session_summary
        from scigent.delegation.query import presented_status

        state_db = self._state_db()
        out: list[ChildSummary] = []
        queue: list[tuple[str, int]] = [(host, 1)]
        while queue and len(out) < MAX_CHILD_NODES:
            parent, depth = queue.pop(0)
            rows = [r for r in self.gateway.session_activity(parent, limit=50) if r.get("kind") != "self"]
            rows.sort(key=lambda r: wire.epoch_of(r.get("started_at") or r.get("submitted_at")))
            for row in rows:
                if len(out) >= MAX_CHILD_NODES:
                    break
                try:
                    summary = to_child_session_summary(row).model_dump()
                except ValueError:
                    continue
                durable = None
                cost = None
                contract = (0, 0)
                if row.get("kind") == "delegate":
                    durable = presented_status(row.get("status"), row.get("exit_reason"))
                    try:
                        cost = state_db.session_visible_cost_usd_if_recorded(row["id"])
                    except Exception:  # noqa: BLE001 - cost is decoration
                        cost = None
                    try:
                        contract = state_db.ledger_unit_progress(row["id"])
                    except Exception:  # noqa: BLE001 - progress is decoration
                        contract = (0, 0)
                child = wire.child_summary_from_row(
                    wire.ChildRowView(
                        row=row, summary=summary, durable_status=durable, cost_usd=cost, contract_progress=contract
                    ),
                    root_id=host,
                    host_id=parent,
                    depth=depth,
                )
                out.append(child)
                if row.get("kind") == "delegate" and depth < MAX_CHILD_DEPTH:
                    queue.append((child.id, depth + 1))
        return out

    def _store_children(self, host: str, children: list[ChildSummary]) -> None:
        with self._lock:
            self._children[host] = {c.id: c for c in children}
            for c in children:
                if c.kind == "delegate":
                    self._child_parent[c.id] = c.parent_id
            self._watched_hosts.add(host)

    def list_children(self, session_id: str) -> list[ChildSummary]:
        children = self._compute_children(session_id)
        self._store_children(session_id, children)
        return children

    def _delegate_root(self, child_id: str) -> str:
        """The owned host at the top of ``child_id``'s DELEGATE lineage (``SessionNotFound`` otherwise).

        Walks only ``spawn_kind='delegate'`` edges (``StateDB.session_ancestors``), so a fork/detach
        parent edge never makes an unrelated session stoppable, and checks the root like every route's
        ``_assert_owned`` does.
        """
        self._require_running()
        chain = [str(s) for s in self._state_db().session_ancestors(child_id, spawn_kind="delegate")]
        if len(chain) < 2:  # reflexive: [child_id] alone means it is not a delegated child
            raise SessionNotFound(child_id)
        root = chain[-1]
        self._require_owned(root)
        return root

    def stop_child(self, child_id: str) -> bool:
        """Stop ONE delegated child (and its own descendants) via the gateway's stop-that-child door.

        ``gateway.interrupt(child_id)`` is the core's shared seam for this (SOFT-3152: for a live
        delegate it runs ``spawn.stop_child_execution`` — durable stop marker, cooperative stop, in-flight
        IO abort — then ``stop_delegated_descendants`` with the bounded wind-down hand-back). The
        host's ``post_event`` refuses client events on a machine-driven session; the CLI and this
        desktop reach the child through this door instead.
        Returns whether anything was actually signalled.
        """
        root = self._delegate_root(child_id)
        with self._lock:
            known = self._children.get(root, {}).get(child_id)
        if known is not None and known.terminal:
            return False
        try:
            signalled = bool(self.gateway.interrupt(child_id))
        except Exception as exc:  # noqa: BLE001 - surfaced to the panel as a user-presentable error
            logger.exception("stop_child(%s) failed", child_id)
            raise CoreError(f"Stopping the subagent failed: {exc}") from exc
        with self._lock:
            self._dirty_hosts.add(root)
            self._watched_hosts.add(root)
        self._wake.set()
        return signalled

    def resume_child(self, child_id: str) -> bool:
        # GAP (ARCHITECTURE.md §6): `tools.delegation.resume_delegation` is a model tool that needs the kernel's
        # parent ContextVar (parent tools / cancel event / gateway); no human-facing resume door exists.
        self._delegate_root(child_id)
        logger.info("resume_child(%s): no core seam for a human single-child resume yet", child_id)
        return False

    def load_child_transcript(self, child_id: str, *, before: str | None = None, limit: int = 50) -> TranscriptPage:
        return self.load_transcript(child_id, before=before, limit=limit)

    # ============================================================================== workspace
    def list_files(self, session_id: str, path: str = "") -> list[FileEntry]:
        from scigent.state import workspace_fs as fs

        root = self._artifact_root(session_id)
        listing = fs.dir_entries(root, path or "", limit=5000, order="asc")
        if listing is None:
            raise CoreError(f"Not a folder: {path or '/'}")
        entries, _ = listing
        out = [_file_entry(e) for e in entries]
        out.sort(key=lambda e: (not e.is_dir, e.name.lower()))
        return out

    def search_files(self, session_id: str, query: str, *, limit: int = 50) -> list[FileEntry]:
        from scigent.state import workspace_fs as fs

        root = self._artifact_root(session_id)
        return [
            _file_entry(e)
            for e in fs.search(root, q=query or "", include="", exclude="", limit=max(1, min(limit, 500)))
        ]

    def read_file(self, session_id: str, path: str, *, max_bytes: int = 8_000_000) -> FileContent:
        import base64

        from scigent.state import workspace_fs as fs

        root = self._artifact_root(session_id)
        payload = fs.file_content(root, path, max_bytes=max(1, int(max_bytes)))
        if payload is None:
            raise CoreError(f"File not found: {path}")
        target = fs.resolve_within(root, path)
        size = target.stat().st_size if target is not None else 0
        kind = wire.classify_path(path)
        raw_text = payload["content"] if payload["encoding"] == "utf-8" else None
        raw_bytes = base64.b64decode(payload["content"]) if payload["encoding"] == "base64" else None
        mime = payload.get("content_type") or wire.mime_for(path)
        truncated = bool(payload.get("truncated"))
        if kind in ("image", "svg", "pdf", "binary"):
            data = raw_bytes if raw_bytes is not None else (raw_text or "").encode("utf-8")
            return FileContent(path=path, kind=kind, size=size, data=data, truncated=truncated, mime=mime)
        if raw_text is None:
            return FileContent(path=path, kind="binary", size=size, data=raw_bytes, truncated=truncated, mime=mime)
        return FileContent(
            path=path,
            kind=kind,
            size=size,
            text=raw_text,
            truncated=truncated,
            language=wire.language_for(path),
            mime=mime,
        )

    def file_path(self, session_id: str, path: str) -> Path | None:
        from scigent.state import workspace_fs as fs

        root = self._artifact_root(session_id)
        target = fs.resolve_within(root, path)
        return target if target is not None and target.exists() else None

    def _relative_to_root(self, root: Path, declared: str) -> str | None:
        from scigent.state import workspace_fs as fs

        p = Path(declared)
        if not p.is_absolute():
            return declared if fs.resolve_within(root, declared) is not None else None
        try:
            rel = p.resolve().relative_to(root.resolve())
        except (OSError, ValueError):
            return None
        return rel.as_posix()

    def list_artifacts(self, session_id: str) -> list[Artifact]:
        root = self._artifact_root(session_id)
        state_db = self._state_db()
        out: list[Artifact] = []
        # Artifacts are the session ledger's ``artifact`` nodes (LEDGER_ONLY.md 4.7), whatever wrote them
        # (the turn-end workspace scan, the agent's ``ledger`` tool, a user note): detail line 1 is the
        # path. Nodes whose path is not inside this workspace are not files to show.
        for node in self._ledger_view(state_db, session_id).nodes:
            if node.kind != "artifact" or node.status == "superseded":
                continue
            declared = (node.detail or "").strip().splitlines()
            rel = self._relative_to_root(root, declared[0].strip()) if declared and declared[0].strip() else None
            if rel is None:
                continue
            out.append(
                Artifact(
                    ref=node.node_id,
                    label=node.title,
                    path=rel,
                    kind=wire.classify_path(rel),
                    updated_at=wire.epoch_of(node.updated_at),
                )
            )
        return out

    # ---------------------------------------------------------------- session ledger
    @staticmethod
    def _ledger_view(state_db: Any, session_id: str) -> Any:
        try:
            return state_db.get_ledger_view(session_id)
        except KeyError as exc:  # get_ledger_view: unknown session
            raise SessionNotFound(session_id) from exc

    def _ledger_forkable(self, session_id: str) -> bool:
        """False for a delegated worker (``branch_session`` refuses them); every other session forks."""
        row = self._state_db().get_session(session_id)
        if row is None:
            raise SessionNotFound(session_id)
        return row.get("spawn_kind") != "delegate"

    def get_ledger(self, session_id: str) -> Ledger:
        self._require_owned(session_id)
        view = self._ledger_view(self._state_db(), session_id)
        return projections.ledger_from_view(session_id, view, forkable=self._ledger_forkable(session_id))

    def get_ledger_node(self, session_id: str, node_id: str) -> LedgerNode | None:
        self._require_owned(session_id)
        node = self._state_db().get_ledger_node(session_id, node_id)
        return None if node is None else projections.ledger_node_from_model(node, session_id=session_id)

    def _latest_user_anchor(self, session_id: str) -> tuple[int | None, int | None]:
        """(turn_id, messages.id) of the session's newest human message (None, None when there is none).

        A human row is a ``user`` row with ``ingress_text`` (the authorship proof the transcript
        projection uses); tool-result ``user`` rows are skipped. Scans the newest page only (bounded).
        """
        page = self.gateway.transcript(session_id, limit=100, order="desc")
        fallback: tuple[int | None, int | None] = (None, None)
        for row in getattr(page, "rows", []) or []:
            if row.get("role") != "user" or row.get("id") is None:
                continue
            turn = row.get("turn_id")
            anchor = (int(turn) if turn is not None else None, int(row["id"]))
            if row.get("ingress_text") is not None:
                return anchor
            if fallback == (None, None) and isinstance(row.get("content"), str):
                fallback = anchor
        return fallback

    def add_ledger_node(
        self, session_id: str, *, title: str, detail: str = "", kind: str = "note", parent_id: str | None = None
    ) -> LedgerNode:
        self._require_owned(session_id)
        from pydantic import ValidationError

        from scigent.platforms.qt.contracts import AUTHORED_LEDGER_NODE_KINDS
        from scigent.state.session_ledger import LedgerError, LedgerNodeCreate

        if kind not in AUTHORED_LEDGER_NODE_KINDS:  # ``group`` is minted only by the fold pass
            raise CoreError(f"A ledger note cannot be of kind {kind!r}.")
        state_db = self._state_db()
        turn_id: int | None
        message_id: int | None
        message_uuid: str | None = None
        if parent_id is not None:
            parent = state_db.get_ledger_node(session_id, parent_id)
            if parent is None:
                raise CoreError("That ledger node no longer exists.")
            turn_id, message_id = parent.anchor.turn_id, parent.anchor.message_id
            message_uuid = parent.anchor.message_uuid
        else:
            turn_id, message_id = self._latest_user_anchor(session_id)
        try:
            req = LedgerNodeCreate(
                kind=kind,  # type: ignore[arg-type]
                title=" ".join((title or "").split())[:200],
                detail=detail or "",
                parent_id=parent_id,
                source_kind="user",
                source_ref=None,
                anchor_turn_id=turn_id,
                anchor_message_id=message_id,
                anchor_message_uuid=message_uuid,
            )
        except ValidationError as exc:
            raise CoreError(f"Invalid ledger note: {exc.errors()[0].get('msg', exc)}") from exc
        try:
            node = state_db.add_ledger_node(session_id, req)
        except LedgerError as exc:
            raise CoreError(str(exc)) from exc
        except KeyError as exc:
            raise SessionNotFound(session_id) from exc
        if self._hub is not None:
            self._hub.post("workspaceChanged", session_id, "ledger")
        return projections.ledger_node_from_model(node, session_id=session_id)

    def set_ledger_node_status(self, session_id: str, node_id: str, status: str) -> LedgerNode:
        self._require_owned(session_id)
        from scigent.platforms.qt.contracts import LEDGER_USER_STATUSES
        from scigent.state.session_ledger import LedgerError

        if status not in LEDGER_USER_STATUSES:
            raise CoreError(f"A ledger node can be set to {' or '.join(LEDGER_USER_STATUSES)} here, not {status!r}.")
        try:
            node = self._state_db().update_ledger_node(session_id, node_id, status=status)
        except LedgerError as exc:
            raise CoreError(str(exc)) from exc
        except KeyError as exc:
            raise CoreError("That ledger node no longer exists.") from exc
        if self._hub is not None:
            self._hub.post("workspaceChanged", session_id, "ledger")
        return projections.ledger_node_from_model(node, session_id=session_id)

    def fork_from_ledger_node(self, session_id: str, node_id: str) -> str:
        """User-initiated "Fork from here" -> ``ScigentGateway.branch_at_ledger_node`` (which bypasses
        the ``SCIGENT_FORK_PRIMITIVE`` switch for user forks, SESSION_LEDGER.md section 6)."""
        self._require_owned(session_id)
        from scigent.gateway.runner import SessionNotFoundError
        from scigent.sessions.fork import ForkError

        try:
            new_sid = str(self.gateway.branch_at_ledger_node(session_id, node_id))
        except SessionNotFoundError as exc:
            raise SessionNotFound(session_id) from exc
        except ForkError as exc:
            raise CoreError(f"Could not fork: {exc}") from exc
        except ValueError as exc:
            raise CoreError(f"Could not fork from this node: {exc}") from exc
        summary = next((s for s in self._fetch_sessions(include_archived=False, limit=20) if s.id == new_sid), None)
        if summary is None:
            now = time.time()
            summary = self._remember(SessionSummary(id=new_sid, title=None, created_at=now, updated_at=now))
        if self._hub is not None:
            self._hub.post("sessionUpserted", summary)
        return new_sid

    # ============================================================================== share
    def export_share(self, session_id: str, *, include_tool_results: bool = False) -> ShareExport:
        """The static HTML share export (``scigent.share.export``): transcript + ledger tree, no script.

        CPU-heavy (freeze, redaction, render); the UI calls it through ``run_async``.
        """
        self._require_running()
        from scigent.share.export import ShareExportError, ShareExportNotFound, export_session_share_html

        try:
            export = export_session_share_html(
                self.config,
                self._state_db(),
                session_id,
                caller=self._caller,
                include_tool_results=bool(include_tool_results),
            )
        except ShareExportNotFound as exc:
            raise SessionNotFound(session_id) from exc
        except ShareExportError as exc:
            raise CoreError(exc.user_message) from exc
        except Exception as exc:  # noqa: BLE001 — never put a raw (possibly SQL-bearing) error in the UI
            logger.exception("share export of %s failed", session_id)
            raise CoreError("The share export failed; see the log.") from exc
        summary = getattr(export.report, "summary", None)
        report_summary = str(summary() if callable(summary) else (summary or ""))
        return ShareExport(filename=export.filename, html=export.html, report_summary=report_summary)

    # ============================================================================== usage
    def usage_snapshot(self, session_ids: Sequence[str] = ()) -> UsageSnapshot | None:
        self._require_running()
        ids = [str(s) for s in session_ids][:500]
        totals: dict[str, tuple[int, int, int, int]] = {}
        try:
            totals = _token_totals(self._state_db(), ids)
        except Exception:  # noqa: BLE001 - tokens are decoration; capacity can still be shown
            logger.debug("token totals unavailable", exc_info=True)
        with self._lock:
            costs = dict(self._costs)
            summaries = dict(self._summaries)
        rows = []
        for sid in ids:
            tin, tout, tcr, tcc = totals.get(sid, (0, 0, 0, 0))
            cost = costs.get(sid)
            if cost is None and sid in summaries:
                cost = summaries[sid].total_cost_usd
            rows.append(SessionUsage(sid, tin, tout, tcr, tcc, cost))
        try:
            capacity: CapacitySnapshot | None = _capacity_snapshot(self.config)
        except Exception:  # noqa: BLE001
            logger.debug("capacity snapshot unavailable", exc_info=True)
            capacity = None
        return UsageSnapshot(tuple(rows), capacity, taken_at=time.time())

    def plan_usage(self) -> PlanUsage | None:
        """The process-wide plan-usage store (fed by the CLI's ``rate_limit_event``); no I/O."""
        try:
            from scigent.runtime import plan_usage as store
        except ImportError:
            return None
        try:
            return wire.plan_usage_from_store(store.latest())
        except Exception:  # noqa: BLE001 - the meter is decoration; never fail the caller
            logger.debug("plan usage unavailable", exc_info=True)
            return None

    def provider_usage(self) -> tuple[ProviderUsage, ...]:
        """The worker provider first (plan windows + ledger tokens), then every other provider that has
        ever had ledger tokens; each row carries today's and its lifetime tokens (``tokens_total``: 0 =
        never used, which the meter hides). Never raises."""
        try:
            tokens: dict[str, tuple[int, int]] = _provider_token_totals(self._state_db())
        except Exception:  # noqa: BLE001 - decoration
            logger.debug("provider token totals unavailable", exc_info=True)
            tokens = {}
        try:
            plan = self.plan_usage()
            from scigent.model.providers.registry import configured_worker_provider

            return _provider_usage_rows(configured_worker_provider(self.config), plan, tokens)
        except Exception:  # noqa: BLE001
            logger.debug("provider usage unavailable", exc_info=True)
            return ()

    def context_fill(self, session_id: str) -> ContextFill | None:
        """The latest host call's prompt size (input + cache tokens, cost ledger) vs the session's
        effective context budget (``config.effective_context_budget(model)``: the user's budget capped
        by the model's window), with the real window for the tooltip. The model is the session's
        effective host model; without one the config-level window (``config.context_window_tokens``)
        is used. None when unknown; never raises."""
        try:
            model = self._session_host_model(str(session_id))
            window, budget = _context_window_and_budget(self.config, model)
            if window <= 0:
                return None
            used = _last_prompt_tokens(self._state_db(), str(session_id))
        except Exception:  # noqa: BLE001 - the ring is decoration; never fail the caller
            logger.debug("context fill unavailable", exc_info=True)
            return None
        return None if used is None else ContextFill(used, window, budget)

    def _session_host_model(self, session_id: str) -> str | None:
        """The session's effective host model from its runtime controls view (None when unknown)."""
        try:
            view = self._require_running().runtime_controls_view(session_id)
            model = (view.get("effective") or {}).get("host_model")
        except Exception:  # noqa: BLE001 - fall back to the config-level window
            return None
        return str(model) if model else None

    def usage_state(self, session_id: str) -> UsageLimitState:
        """The usage governor's FRESH classification (``usage_governor.get_governor().current()``: a pure
        read of the process-wide plan-usage store, no action) plus the session's own ``paused_*`` status
        (read only for a session this caller owns). Never raises: what cannot be read stays unknown."""
        level, utilization, window, resets_at = "ok", None, None, None
        try:
            from scigent.runtime import usage_governor

            state = usage_governor.get_governor().current()
            level = state.level.label
            utilization = _float_or_none(state.utilization)
            window = state.window if isinstance(state.window, str) else None
            resets_at = _float_or_none(state.resets_at)
        except Exception:  # noqa: BLE001 - the banner is advisory; never fail the caller
            logger.debug("usage governor state unavailable", exc_info=True)
        parked: str | None = None
        if session_id:
            try:
                from scigent.runtime import park

                self._require_owned(session_id)
                row = self._state_db().get_session(session_id) or {}
                status = row.get("status")
                parked = status if park.is_parked_status(status) else None
            except Exception:  # noqa: BLE001 - unknown / foreign / not started: not parked as far as we know
                logger.debug("parked status unavailable for %s", session_id, exc_info=True)
        return UsageLimitState(level=level, utilization=utilization, window=window, resets_at=resets_at, parked=parked)


# ================================================================================================
# module helpers
# ================================================================================================


#: cost-ledger provider -> (meter key, name, short mark): display identity only, never routing. Claude's
#: subscription CLI rows and older direct-API rows count as one. An unlisted provider is title-cased.
_PROVIDER_IDENTITY: dict[str, tuple[str, str, str]] = {
    "anthropic": ("claude", "Claude", "C"),
    "claude_code": ("claude", "Claude", "C"),
    "openai": ("openai", "OpenAI", "O"),
}


def _runtime_buffer_status(session_id: str) -> Any:
    """The workspace runtime's ``BufferStatus`` for an attached session, else None (never creates or
    attaches anything)."""
    try:
        from scigent.workspace import integration
        from scigent.workspace.runtime import get_runtime

        if not integration.is_attached(session_id):
            return None
        return get_runtime().status(session_id)
    except Exception:  # noqa: BLE001 - a buffer read never fails the caller
        logger.debug("code-dev buffer status unreadable for %s", session_id, exc_info=True)
        return None


def _float_or_none(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _provider_identity(provider: str) -> tuple[str, str, str]:
    return _PROVIDER_IDENTITY.get(provider) or (provider, provider.replace("_", " ").title(), provider[:1].upper())


_PROVIDER_TOKENS_SQL = (
    "SELECT provider, "
    "COALESCE(SUM(CASE WHEN created_at >= :since THEN input_tokens + output_tokens + cache_create_tokens "
    "ELSE 0 END), 0), "
    "COALESCE(SUM(input_tokens + output_tokens + cache_create_tokens), 0) "
    "FROM cost_ledger WHERE provider != 'delegation' GROUP BY provider"
)


def _provider_token_totals(state_db: Any) -> dict[str, tuple[int, int]]:
    """Ledger tokens (input + output + cache writes; cache reads excluded) per provider: ``(since local
    midnight, lifetime)``, in one aggregate pass. ``created_at`` is the DB's UTC ``CURRENT_TIMESTAMP``
    text, so compare in UTC."""
    session_cm = getattr(state_db, "_session", None)
    if not callable(session_cm):
        return {}
    from sqlalchemy import text

    lt = time.localtime()
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(midnight))
    with session_cm() as session:
        rows = session.execute(text(_PROVIDER_TOKENS_SQL), {"since": since}).all()
    return {str(r[0]): (int(r[1] or 0), int(r[2] or 0)) for r in rows}


def _provider_usage_rows(
    worker_provider: str | None, plan: PlanUsage | None, tokens: Mapping[str, tuple[int, int]]
) -> tuple[ProviderUsage, ...]:
    """The worker provider always (it carries the plan windows: the plan is the worker's), then every
    other ledger provider that was ever used. ``tokens``: ledger provider -> ``(today, lifetime)``.

    X1: driven by the configured worker provider and the ledger, never by API-key env vars or a vendor
    list; a provider with no ledger tokens is not a row (the meter would hide it anyway)."""
    totals: dict[str, tuple[int, int]] = {}
    idents: dict[str, tuple[str, str, str]] = {}
    for provider, (today, lifetime) in tokens.items():
        ident = _provider_identity(str(provider))
        idents.setdefault(ident[0], ident)
        t0, l0 = totals.get(ident[0], (0, 0))
        totals[ident[0]] = (t0 + int(today), l0 + int(lifetime))
    out: list[ProviderUsage] = []
    if worker_provider:
        key, name, short = _provider_identity(worker_provider)
        today, lifetime = totals.pop(key, (0, 0))
        out.append(ProviderUsage(key, name, short, plan.windows if plan is not None else (), today, lifetime))
    for key, (today, lifetime) in sorted(totals.items()):
        if lifetime > 0 or today > 0:
            _key, name, short = idents[key]
            out.append(ProviderUsage(key, name, short, (), today, lifetime))
    return tuple(out)


_TOKEN_TOTALS_SQL = (
    "SELECT session_id, COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0), "
    "COALESCE(SUM(cache_read_tokens), 0), COALESCE(SUM(cache_create_tokens), 0) "
    "FROM cost_ledger WHERE provider != 'delegation' AND session_id IN :ids GROUP BY session_id"
)


def _token_totals(state_db: Any, session_ids: Sequence[str]) -> dict[str, tuple[int, int, int, int]]:
    """Per-session token sums from the cost ledger (the columns ``StateDB.log_cost`` writes).

    Uses ``StateDB.session_token_totals`` when the state owner provides it (requested); until then a
    read-only aggregate over ``cost_ledger`` through the StateDB's own session.
    """
    if not session_ids:
        return {}
    method = getattr(state_db, "session_token_totals", None)
    if callable(method):
        return {str(k): tuple(int(x) for x in v) for k, v in method(list(session_ids)).items()}  # type: ignore[misc]
    session_cm = getattr(state_db, "_session", None)
    if not callable(session_cm):
        return {}
    from sqlalchemy import bindparam, text

    stmt = text(_TOKEN_TOTALS_SQL).bindparams(bindparam("ids", expanding=True))
    with session_cm() as session:
        rows = session.execute(stmt, {"ids": list(session_ids)}).all()
    return {str(r[0]): (int(r[1]), int(r[2]), int(r[3]), int(r[4])) for r in rows}


_LAST_PROMPT_SQL = (
    "SELECT input_tokens + cache_read_tokens + cache_create_tokens FROM cost_ledger "
    "WHERE session_id = :sid AND provider != 'delegation' "
    "AND input_tokens + cache_read_tokens + cache_create_tokens > 0 ORDER BY id DESC LIMIT 1"
)


def _context_window_and_budget(config: Any, model: str | None) -> tuple[int, int]:
    """``(window, budget)`` for ``model`` (None = the config-level default window).

    ``window`` comes from the worker provider's contract (``context_window_tokens_for_model``), the
    same resolution the kernel uses; ``budget`` is ``config.effective_context_budget(model)`` (the
    enforcing code's cap), never above that window.
    """
    window = 0
    if model:
        try:
            from scigent.model.runtime_controls import context_window_tokens_for_model

            window = int(context_window_tokens_for_model(model, config) or 0)
        except Exception:  # noqa: BLE001 - an unknown model falls back to the config-level window
            logger.debug("model window unavailable for %r", model, exc_info=True)
    if window <= 0:
        window = int(config.context_window_tokens or 0)
    budget = int(config.effective_context_budget(model) or 0)
    return window, max(0, min(budget, window) if window > 0 else budget)


def _last_prompt_tokens(state_db: Any, session_id: str) -> int | None:
    """The prompt size of the session's latest token-bearing cost-ledger row (None = no row)."""
    session_cm = getattr(state_db, "_session", None)
    if not callable(session_cm):
        return None
    from sqlalchemy import text

    with session_cm() as session:
        row = session.execute(text(_LAST_PROMPT_SQL), {"sid": session_id}).first()
    return None if row is None else int(row[0])


def _capacity_snapshot(config: Any) -> CapacitySnapshot:
    if not getattr(config, "capacity_manager", False):
        return CapacitySnapshot(enabled=False)
    from scigent.runtime.capacity import get_capacity_manager

    g = get_capacity_manager(config).gauges()
    sem = g.get("semaphore") if isinstance(g.get("semaphore"), Mapping) else {}
    pressure = g.get("pressure")
    return CapacitySnapshot(
        enabled=bool(g.get("enabled", True)),
        pressure=str(getattr(pressure, "value", pressure)) if pressure is not None else None,
        in_use_mb=float(sem.get("in_use_mb") or 0.0),
        capacity_mb=float(sem.get("capacity_mb") or 0.0),
        held=int(sem.get("held") or 0),
        queued=int(sem.get("queued") or 0),
        paused=bool(sem.get("paused")),
        max_live_sessions=_int_or_none(g.get("max_live_sessions")),
        max_children_per_fanout=_int_or_none(g.get("max_children_per_fanout")),
        effective_children_per_fanout=_int_or_none(g.get("effective_children_per_fanout")),
        backoff_alpha=float(g["alpha"]) if isinstance(g.get("alpha"), (int, float)) else None,
    )


def _int_or_none(value: Any) -> int | None:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


class _BootCancelled(Exception):
    """Raised between boot stages once ``shutdown`` asked the boot to stop."""


def _file_entry(e: Mapping[str, Any]) -> FileEntry:
    is_dir = e.get("type") == "directory"
    path = str(e.get("path") or "")
    return FileEntry(
        path=path,
        name=str(e.get("name") or path.rsplit("/", 1)[-1]),
        kind=wire.classify_path(path, is_dir=is_dir),
        size=int(e.get("bytes") or 0),
        mtime=float(e.get("modified_at") or 0),
    )


def _log_turn_failure(future: concurrent.futures.Future[Any]) -> None:
    if future.cancelled():
        return
    exc = future.exception()
    if exc is None:
        return
    try:
        from scigent.session_host import HostRefused
    except Exception:  # noqa: BLE001 - logging must not raise
        HostRefused = ()  # type: ignore[assignment,misc]  # noqa: N806
    if not isinstance(exc, HostRefused):
        logger.error("desktop turn failed: %s", exc, exc_info=exc)


def _check_vocabularies(config: Any = None) -> None:
    """``contracts`` keeps fallback runtime-control vocabularies as plain data; warn when they offer what
    the worker provider does not serve (the per-session picker uses the provider's list, X1)."""
    try:
        from scigent.model.runtime_controls import HOST_EFFORTS, worker_models

        served = set(worker_models(config))
    except Exception:  # noqa: BLE001 - a diagnostic; never fail boot
        return
    if not set(MODELS) <= served or set(EFFORTS) != set(HOST_EFFORTS):
        logger.warning(
            "Qt contracts fallback runtime-control vocabularies drifted from the worker provider "
            "(models %s vs %s; efforts %s vs %s)",
            sorted(MODELS),
            sorted(served),
            sorted(EFFORTS),
            sorted(HOST_EFFORTS),
        )


def _data_column(column: Any) -> DataColumn:
    """``scigent.state.browse.ColumnInfo`` -> the contract's :class:`DataColumn`."""
    return DataColumn(column.name, column.type_name, column.kind, column.primary_key)

"""The fan-out bridge's live sink: child-panel updates over the session-updates hub
(``scigent.delegation.updates_hub``) and the child page stream (wave 2, workstream D; plan §3.3, WAVE2_INTERFACES.md §4 / §5.D "UI transport").

:class:`~scigent.delegation.fanout_bridge.FanoutBridge` owns every DURABLE effect of a fan-out child
(its row, ``fanout_state``, transcript, cost, the one ``ChildFinishedEvent``). Its
:class:`~scigent.delegation.fanout_bridge.FanoutSink` receives the LIVE ones, and this sink routes them
onto the two rails a legacy child already uses, so a fan-out child looks the same on screen:

=============================  ===============================================================
Bridge signal                  Rail
=============================  ===============================================================
``state_changed`` (minted →    one ``child_event`` frame on the session-updates hub carrying the
queued → dispatched)           row's panel PATCH (``child_sessions.delegate_child_patch``: still
                               ``launching``)
``child_started``              the child page stream opens (``child_streams.child_stream_callbacks``,
                               acked on the pre-minted brief row) + a frame (running, busy)
``beat`` (``starting`` only)   a frame ``{busy, tool}`` (same shape as ``activity.child_session_delta``)
``stream_text`` /              the child page stream only (text never rides the multiplexed WS)
``stream_thinking``
``child_released`` (terminal)  the child page stream is released + a frame with the terminal PATCH
``message_relayed``            a frame ``{relayed: true}``: the child's transcript gained a relayed
                               user row (a viewer re-reads the page)
=============================  ===============================================================

The hub is the ONE multiplexed channel (I4): nothing here opens a stream per child for the panel.
The child page stream is the existing per-SESSION channel the child's own page subscribes to; with no
platform registered (CLI, headless, tests) ``child_stream_callbacks`` returns None and nothing streams.
Every method is best-effort and never raises (the bridge also wraps each call).
"""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable
from typing import Any

from scigent.delegation.fanout_bridge import ChildRecord, FanoutSink

logger = logging.getLogger(__name__)

__all__ = ["SessionUpdatesFanoutSink", "emit_activity"]

_UNRESOLVED = object()

_HUB_MODULE = "scigent.delegation.updates_hub"
#: ``scigent.session_host.frames.EVT_CHILD_SESSION_UPDATED`` (the child-panel PATCH event); pinned
#: equal by a test so the sink need not import the session host.
_EVT_CHILD_SESSION_UPDATED = "session.child_session.updated"


class SessionUpdatesFanoutSink(FanoutSink):
    """One per fan-out (one per B, or per Q-11 host ``InHostDelegates``)."""

    def __init__(
        self,
        host_session_id: str,
        *,
        store: Any | None = None,
        publish: Callable[..., int] | None = None,
        open_stream: Callable[[str], Any] | None = None,
        release_stream: Callable[[str], None] | None = None,
    ) -> None:
        """``store`` (default ``get_state_db()``) supplies the host owner and the child rows;
        ``publish`` / ``open_stream`` / ``release_stream`` default to ``updates_hub.publish`` and
        the ``child_streams`` seam (injectable for tests)."""
        self.host_session_id = host_session_id
        self._store = store
        self._publish = publish
        self._open_stream = open_stream
        self._release_stream = release_stream
        self._owner: Any = _UNRESOLVED
        self._lock = threading.Lock()
        self._streams: dict[str, Any] = {}

    # -- plumbing -----------------------------------------------------------------------------------

    def _db(self) -> Any:
        if self._store is None:
            from scigent.state.db import get_state_db

            self._store = get_state_db()
        return self._store

    def _host_owner(self) -> str | None:
        if self._owner is _UNRESOLVED:
            try:
                self._owner = self._db().get_session_owner(self.host_session_id)
            except Exception:  # noqa: BLE001 — unknown owner → frames go nowhere (fail closed)
                logger.debug("owner lookup failed for host %s", self.host_session_id, exc_info=True)
                return None
        return self._owner  # type: ignore[return-value]

    def _hub(self) -> Any | None:
        """The hub module iff a UI loaded it and a subscriber exists; else None.

        Deliberately NOT an import: no subscriber can exist unless the subscribing UI (the desktop
        core) imported the hub already. So a headless / CLI fan-out with no viewer reads no row to
        build a frame."""
        hub = sys.modules.get(_HUB_MODULE)
        if self._publish is not None:
            return hub
        if hub is None or not hub.subscriber_count():
            return None
        return hub

    def _frame(self, child_session_id: str, child_patch: dict[str, Any]) -> None:
        hub = self._hub()
        if hub is None:
            return
        event = {
            "type": _EVT_CHILD_SESSION_UPDATED,
            "conversation_id": self.host_session_id,
            "child_session_id": child_session_id,
            "child": child_patch,
        }
        frame = hub.child_event_frame(
            host_session_id=self.host_session_id, child_session_id=child_session_id, event=event
        )
        publish = self._publish or hub.publish
        try:
            publish(frame, owner=self._host_owner())
        except Exception:  # noqa: BLE001 — display rail
            logger.debug("session-updates frame failed for %s", child_session_id, exc_info=True)

    def _row_frame(self, child: ChildRecord) -> None:
        if self._hub() is None:
            return
        from scigent.delegation.child_sessions import delegate_child_patch

        try:
            row = self._db().get_session(child.child_session_id)
        except Exception:  # noqa: BLE001
            logger.debug("row read failed for fan-out child %s", child.child_session_id, exc_info=True)
            return
        if row is None:
            return
        self._frame(child.child_session_id, delegate_child_patch(row))

    def _stream(self, child: ChildRecord) -> Any | None:
        with self._lock:
            return self._streams.get(child.child_session_id)

    # -- FanoutSink ---------------------------------------------------------------------------------

    def state_changed(self, child: ChildRecord) -> None:
        self._row_frame(child)

    def child_started(self, child: ChildRecord) -> None:
        opener = self._open_stream
        if opener is None:
            from scigent.delegation.child_streams import child_stream_callbacks

            opener = child_stream_callbacks
        callbacks = None
        try:
            callbacks = opener(child.child_session_id)
        except Exception:  # noqa: BLE001
            logger.debug("child page stream open failed for %s", child.child_session_id, exc_info=True)
        if callbacks is not None:
            with self._lock:
                self._streams[child.child_session_id] = callbacks
            if child.brief_row_id is not None:
                from scigent.kernel.callbacks import InputConsumed

                # Opens the child page's response group on the pre-minted brief row, exactly as a
                # legacy child's `_persist_and_ack` does for its first user row.
                callbacks.input_consumed(InputConsumed(item_id=child.brief_row_id, turn_id=child.turn_id))
        self._row_frame(child)

    def beat(self, child: ChildRecord, tool_name: str, status: str, call_id: str) -> None:
        if status != "starting":
            return  # per-tool done/error do not settle a row (activity.child_session_delta contract)
        self._frame(child.child_session_id, {"busy": True, "tool": child.persona or "delegated_worker"})

    def message_relayed(self, child: ChildRecord) -> None:
        self._frame(child.child_session_id, {"relayed": True})

    def stream_text(self, child: ChildRecord, text: str) -> None:
        callbacks = self._stream(child)
        if callbacks is not None:
            callbacks.stream_delta(text)

    def stream_thinking(self, child: ChildRecord, text: str) -> None:
        callbacks = self._stream(child)
        if callbacks is not None:
            callbacks.thinking(text)

    def child_released(self, child: ChildRecord) -> None:
        with self._lock:
            had_stream = self._streams.pop(child.child_session_id, None) is not None
        release = self._release_stream
        if release is None:
            from scigent.delegation.child_streams import release_child_stream

            release = release_child_stream
        if had_stream or self._release_stream is None:
            try:
                release(child.child_session_id)
            except Exception:  # noqa: BLE001
                logger.debug("child page stream release failed for %s", child.child_session_id, exc_info=True)
        self._row_frame(child)


def emit_activity(event: Any) -> None:
    """The fan-out bridge's ``emit_activity`` (B's default wiring): a child tool beat on the existing
    ``ACTIVITY`` topic, so the host's panel delta (``activity.child_session_delta``) and the child
    page's tool cards (``child_stream.ChildStreams.on_activity``) render a fan-out child exactly as
    they render a legacy one. Never raises."""
    try:
        from scigent.kernel.activity import ACTIVITY

        ACTIVITY.publish(event)
    except Exception:  # noqa: BLE001 — display rail
        logger.debug("fan-out activity publish failed", exc_info=True)

"""The named assembly seam between the session host's live rails and the Qt ``EventHub``.

Every session-host publisher — ``turns.streaming_callbacks``, ``activity.activity_observer``,
``child_stream.ChildStreams``, ``wake_stream.WakeStream``, ``idle_notify.IdleNotify`` and the host's
turn runner — writes frames (``scigent.session_host.frames.EVT_*``) through the host's
``FramePublisher``: ``publish(session_id, event_type, data)``. RealCore hands the host a
:class:`QtFrameSink`, which translates each frame into ``EventHub`` posts. One implementation of
streaming exists; the desktop is its subscriber.

Loop affinity: every publisher runs on the owning loop — RealCore's private loop thread.
"""

from __future__ import annotations

from collections.abc import Callable

from scigent.platforms.qt.core.wire import WireTranslator


class QtFrameSink:
    """``FramePublisher``: ``publish`` translates a frame; the in-flight/flush surface is a no-op.

    The Qt UI is a permanent, in-process subscriber of every session, so it never needs a reconnect
    replay (``end_inflight`` / ``checkpoint_inflight`` / flush hooks).
    """

    def __init__(self, translator: WireTranslator) -> None:
        self.translator = translator
        self._closed = False

    def close(self) -> None:
        self._closed = True

    def publish(self, session_id: str, event_type: str, data: dict) -> int:
        if self._closed:
            return 0
        self.translator.publish(session_id, event_type, data)
        # The desktop is always "a live subscriber": IdleNotify's dedupe counts this as delivered.
        return 1

    def end_inflight(self, session_id: str) -> None:  # noqa: ARG002 - FramePublisher surface
        return None

    def checkpoint_inflight(self, session_id: str, response_id: str) -> None:  # noqa: ARG002
        return None

    def set_flush_hook(
        self,
        session_id: str,  # noqa: ARG002
        hook: Callable[[], bool] | None,  # noqa: ARG002
        *,
        if_current: Callable[[], bool] | None = None,  # noqa: ARG002
    ) -> None:
        return None

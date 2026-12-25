"""Chat surface: transcript view with streaming markdown, and the composer (``/`` commands, ``@`` mentions
typed inline, one send/stop action button, the runtime-profile label).

Public widgets (all take ``(core, hub)`` and talk to the core only through ``workers.run_async``):

* :class:`ChatView` — the central chat for ``hub.active_session_id`` (the shell's central widget).
* :class:`TranscriptView` — a reusable live transcript; ``TranscriptView(core, hub, child=True)`` +
  ``set_session(child_id)`` shows a delegated child's transcript (delegation panel).

Ownership and the UI<->core contract: ../ARCHITECTURE.md.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

__all__ = ["ChatView", "TranscriptView"]

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.chat.transcript import TranscriptView
    from scigent.platforms.qt.chat.view import ChatView


def __getattr__(name: str) -> Any:  # lazy: importing the package must not build Qt widgets classes eagerly
    if name == "ChatView":
        from scigent.platforms.qt.chat.view import ChatView

        return ChatView
    if name == "TranscriptView":
        from scigent.platforms.qt.chat.transcript import TranscriptView

        return TranscriptView
    raise AttributeError(name)

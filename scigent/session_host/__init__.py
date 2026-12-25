"""The in-process session host: the desktop's composition root over a running gateway.

:class:`SessionHost` owns the turn runner, the app-lifetime rails (background-child notifications,
wake drains, wake/child streaming) and the session-scoped reads and writes the desktop UI needs.
It speaks plain Python — sync methods returning JSON-shaped dicts, one async ``post_event`` — and
publishes live frames through a :class:`FramePublisher`. There is no HTTP anywhere in it.

``SessionHost`` is imported lazily so ``import scigent.session_host`` (or one of its light
submodules such as :mod:`~scigent.session_host.frames`) does not pull in the gateway.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from scigent.session_host.errors import HostRefused, SessionNotOwned
from scigent.session_host.publisher import FramePublisher, NullFramePublisher

if TYPE_CHECKING:
    from scigent.session_host.host import SessionHost

__all__ = ["FramePublisher", "HostRefused", "NullFramePublisher", "SessionHost", "SessionNotOwned"]


def __getattr__(name: str) -> Any:
    if name == "SessionHost":
        from scigent.session_host.host import SessionHost

        return SessionHost
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

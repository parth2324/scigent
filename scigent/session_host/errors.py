"""The refusals a :class:`~scigent.session_host.host.SessionHost` answers with.

These replace the HTTP status codes the session API used to speak. ``code`` is a small closed
vocabulary a caller can branch on; ``message`` is user-presentable; ``detail`` keeps the old
machine-readable detail for logs and tests.
"""

from __future__ import annotations

#: The closed set of :attr:`HostRefused.code` values.
HOST_REFUSAL_CODES = frozenset({"invalid", "not_found", "forbidden", "conflict", "busy"})


class HostRefused(Exception):
    """A request the host refuses. ``code`` in {"invalid", "not_found", "forbidden", "conflict", "busy"}."""

    def __init__(self, code: str, message: str, detail: object = None) -> None:
        if code not in HOST_REFUSAL_CODES:
            raise ValueError(f"unknown HostRefused code {code!r}")
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail if detail is not None else message


class SessionNotOwned(HostRefused):
    """Session missing or not owned by the host's caller. ``code`` is ``"not_found"``.

    One refusal for both cases, so a caller cannot probe which session ids exist.
    """

    def __init__(self, session_id: str, detail: object = "not authorized") -> None:
        super().__init__("not_found", "This session no longer exists.", detail)
        self.session_id = session_id


__all__ = ["HOST_REFUSAL_CODES", "HostRefused", "SessionNotOwned"]

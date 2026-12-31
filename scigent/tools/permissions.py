"""The host-only tool ``answer_child_permission`` (manifest: ``tools/_bundled/answer_child_permission.yaml``).

The calling session is the one whose turn is running (``kernel.session_context.active_session_id``);
the broker accepts the answer only from the session the request was routed to.
"""

from __future__ import annotations

from typing import Any


def answer_child_permission(
    request_id: str, decision: str, scope: str = "once", redelegate: bool = False
) -> dict[str, Any]:
    from scigent.kernel.session_context import get_active_session_id
    from scigent.permissions.broker import broker

    host = get_active_session_id()
    if not host:
        return {"ok": False, "error": "no_session", "hint": "only a running session can answer a permission request"}
    return broker().answer_child_permission(host, str(request_id or ""), decision, scope, redelegate=bool(redelegate))

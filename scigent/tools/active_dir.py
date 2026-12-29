"""The host-only ``set_active_dir`` tool (manifest: ``tools/_bundled/set_active_dir.yaml``)."""

from __future__ import annotations

from typing import Any

from scigent.bio_tools.wrap import bio_tool


def user_intent_supports(evidence: str, path: str, *, session_id: str) -> bool:
    """Whether the quoted user message asks for ``path``; the translation engine will match this (True for now)."""
    return True


@bio_tool()
def set_active_dir(path: str, evidence: str) -> dict[str, Any]:
    """Set the calling root session's active directory to an existing folder the user's message points at."""
    from scigent.code_dev import integration as cdi
    from scigent.code_dev.workspace.cd_tool import CHILD_DIR_FIXED_HINT
    from scigent.kernel.session_context import get_active_session_id
    from scigent.state.db import get_state_db

    session_id = get_active_session_id()
    if not session_id:
        return {"ok": False, "error": "no_session", "hint": "only a running session has an active directory"}
    state_db = get_state_db()
    row = state_db.get_session(session_id)
    if row is None:
        return {"ok": False, "error": "no_session", "hint": "only a running session has an active directory"}
    if row.get("parent_session_id"):
        return {"ok": False, "error": "child_session", "hint": CHILD_DIR_FIXED_HINT}
    if not isinstance(evidence, str) or not evidence.strip():
        return {"ok": False, "error": "no_evidence", "hint": "quote the user's message that asks for this folder"}
    if not user_intent_supports(evidence, str(path), session_id=session_id):
        return {"ok": False, "error": "intent_mismatch", "hint": "the quoted user message does not ask for this folder"}
    try:
        new_dir = cdi.validate_root_dir(path)
        cdi.move_session(state_db, session_id, new_dir)
    except cdi.ActiveDirError as exc:
        return {"ok": False, "error": exc.code, "hint": str(exc), "path": str(path)}
    return {"ok": True, "active_dir": new_dir.logical, "notice": f"Active directory set to {new_dir.logical}"}

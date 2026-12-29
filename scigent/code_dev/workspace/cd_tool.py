"""The ``change_directory`` tool (plan 01 3.2/4.1, item WS3; owner decisions Q1/Q2/Q5).

Moves the calling session's active directory, like a shell ``cd``: the path resolves against the
current active directory (``..`` allowed), must be an existing directory, and must be reachable under
the session's privileges (``authority.check("cd", ...)``):

- a root session may ``cd`` anywhere inside its scope or a user contract; elsewhere the permission
  broker asks the user for an access contract (``ACCESS_CONTRACT_REQUIRED``);
- a delegated child never moves: its directory is fixed at spawn (``CHILD_DIR_FIXED``).

``cd`` changes nothing on disk, so it is allowed in every autonomy mode (no step-budget charge).

Result shape (pinned)::

    {"ok": True, "active_dir": "<new logical path>", "previous": "<old logical path>"}
    {"ok": False, "error": "<CODE>", "hint": "<what to do>", "path": "<path judged>"}

Seams (Wave 5 wires the real ones; until then the tool refuses ``CODE_DEV_UNAVAILABLE``):
:class:`CdBackend` gives the caller's :class:`~scigent.code_dev.authority.AccessView` (RT2's
``session_dir.resolve``) and commits a move (I3's ``StateDB.set_session_active_dir`` plus the
runtime's ``CodeDevRuntime.move``). Install them with :func:`install`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import threading
from collections.abc import Callable, Coroutine
from typing import Any, Protocol, TypeVar, runtime_checkable

from scigent.bio_tools.wrap import bio_tool
from scigent.code_dev import authority
from scigent.code_dev.interfaces import (
    ACCESS_CONTRACT_REQUIRED,
    ACTIVE_DIR_MISSING,
    BROKER_DENIED,
    CHANGE_DIRECTORY,
    INVALID_PATH,
    OUTSIDE_PARENT_SCOPE,
    ActiveDir,
)
from scigent.code_dev.workspace.active_dir import Refusal, change_dir, make_active_dir, resolve_path
from scigent.code_dev.workspace.context import active_dir_or_none

__all__ = [
    "CD_NOT_SAVED",
    "CHILD_DIR_FIXED",
    "CHILD_DIR_FIXED_HINT",
    "CODE_DEV_UNAVAILABLE",
    "CdBackend",
    "change_directory",
    "change_directory_async",
    "install",
    "is_stubbed",
    "reset",
]

CODE_DEV_UNAVAILABLE = "CODE_DEV_UNAVAILABLE"
"""No code-dev session is bound to this call (a non-code session, or the seams are not wired).
Not yet in ``interfaces.ERROR_CODES`` (K0's file); Wave 5 moves it there."""

CD_NOT_SAVED = "CD_NOT_SAVED"
"""The move was allowed but could not be recorded; the session stays where it was."""

CHILD_DIR_FIXED = "CHILD_DIR_FIXED"
"""A delegated child's active directory is fixed at spawn."""

#: Model-facing; also ``set_active_dir``'s child refusal (``scigent.tools.active_dir``).
CHILD_DIR_FIXED_HINT = "a delegated session keeps the directory it was given; work there or report back"

T = TypeVar("T")


@runtime_checkable
class CdBackend(Protocol):
    """What the tool needs from the rest of the runtime."""

    def access_view(self, session_id: str) -> authority.AccessView | None:
        """The session's current directory and privileges, or ``None`` for a non-code session."""
        ...

    def commit(self, session_id: str, previous: ActiveDir, new: ActiveDir) -> None:
        """Persist the move and re-attach the session's daemon group. Raise to refuse."""
        ...


class _UnwiredBackend:
    def access_view(self, session_id: str) -> authority.AccessView | None:
        return None

    def commit(self, session_id: str, previous: ActiveDir, new: ActiveDir) -> None:
        raise RuntimeError("change_directory backend is not wired")


def _kernel_session_id() -> str:
    from scigent.kernel.session_context import get_active_session_id  # lazy: scigent.kernel is heavy

    return get_active_session_id()


_STUB_BACKEND = _UnwiredBackend()
_LOCK = threading.Lock()
_backend: CdBackend = _STUB_BACKEND
_session_id_fn: Callable[[], str] = _kernel_session_id


def install(*, backend: CdBackend | None = None, session_id: Callable[[], str] | None = None) -> None:
    """Wire the real backend (or a test fake). Arguments left ``None`` keep their binding."""
    global _backend, _session_id_fn
    with _LOCK:
        if backend is not None:
            _backend = backend
        if session_id is not None:
            _session_id_fn = session_id


def reset() -> None:
    """Restore the unwired stubs (test hook)."""
    global _backend, _session_id_fn
    with _LOCK:
        _backend, _session_id_fn = _STUB_BACKEND, _kernel_session_id


def is_stubbed() -> bool:
    return _backend is _STUB_BACKEND


# --------------------------------------------------------------------------------------------
# Model-facing wording (its one authored home)
# --------------------------------------------------------------------------------------------

_HINTS: dict[str, str] = {
    CODE_DEV_UNAVAILABLE: "change_directory works only in a code-dev session with an active directory",
    INVALID_PATH: "not a usable directory path; pass a relative path (.. allowed) or an absolute one",
    ACCESS_CONTRACT_REQUIRED: (
        "that directory is outside your scope and the user has not granted access to it; "
        "stay in scope or ask the user to grant access to that folder"
    ),
    OUTSIDE_PARENT_SCOPE: (
        "that directory is outside what your parent may reach; stay inside it or report back and "
        "let your parent do the work there"
    ),
    BROKER_DENIED: "moving there was not approved",
    CD_NOT_SAVED: "the move could not be recorded; you are still in your previous directory",
    CHILD_DIR_FIXED: CHILD_DIR_FIXED_HINT,
}
_NOT_A_DIRECTORY_HINT = "no such directory; check the path with list_dir"


def _refuse(code: str, path: str, hint: str | None = None) -> dict[str, Any]:
    return {"ok": False, "error": code, "hint": hint or _HINTS.get(code, "change_directory refused"), "path": path}


def _from_refusal(refusal: Refusal, fallback_path: str) -> dict[str, Any]:
    path = str(refusal.detail.get("path") or fallback_path)
    if refusal.code == INVALID_PATH and refusal.detail.get("reason") == "not_a_directory":
        return _refuse(INVALID_PATH, path, _NOT_A_DIRECTORY_HINT)
    return _refuse(refusal.code, path)


def _split_denial(reason: str) -> str:
    """``authorize`` denies with ``"<CODE>: <reason>"``; return the code."""
    code, sep, _ = reason.partition(":")
    code = code.strip()
    return code if sep and code.isupper() else BROKER_DENIED


def _current(view: authority.AccessView) -> ActiveDir | None:
    bound = active_dir_or_none()
    if bound is not None:
        return bound
    try:
        return make_active_dir(view.active_dir)
    except ValueError:
        return None


# --------------------------------------------------------------------------------------------
# The tool
# --------------------------------------------------------------------------------------------


async def change_directory_async(
    path: str,
    *,
    session_id: str | None = None,
    backend: CdBackend | None = None,
    is_dir: Callable[[str], bool] = os.path.isdir,
) -> dict[str, Any]:
    """The tool body. ``session_id``/``backend`` default to the installed seams."""
    raw = path if isinstance(path, str) else ""
    be = backend if backend is not None else _backend
    sid = session_id if session_id is not None else _session_id_fn()
    view = be.access_view(sid) if sid else None
    if view is None:
        return _refuse(CODE_DEV_UNAVAILABLE, raw)
    if view.scope.is_child:
        return _refuse(CHILD_DIR_FIXED, raw)
    cur = _current(view)
    if cur is None:
        return _refuse(
            ACTIVE_DIR_MISSING, view.active_dir, "your active directory is unusable; ask the user to set one"
        )

    res = resolve_path(cur, path)
    if res.refusal is not None:
        return _from_refusal(res.refusal, raw)
    decision = await authority.authorize("cd", res.logical, view, tool_name=CHANGE_DIRECTORY)
    if not decision.allow:
        return _refuse(_split_denial(decision.reason), res.logical)
    target = change_dir(cur, path, is_dir=is_dir)
    if isinstance(target, Refusal):
        return _from_refusal(target, res.logical)

    if target != cur:
        try:
            be.commit(sid, cur, target)
        except Exception:  # noqa: BLE001 - a failed commit leaves the session where it was
            return _refuse(CD_NOT_SAVED, target.logical)
    return {"ok": True, "active_dir": target.logical, "previous": cur.logical}


def _run_sync(make: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """Run a coroutine from sync code: directly when no loop runs in this thread (the MCP handler's
    ``asyncio.to_thread`` hop), else on a helper thread so a running loop is never blocked re-entrantly."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(make())
    import contextvars

    ctx = contextvars.copy_context()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(ctx.run, asyncio.run, make()).result()


@bio_tool()
def change_directory(path: str) -> dict[str, Any]:
    """Change your active directory (relative paths resolve against it; .. allowed)."""
    return _run_sync(lambda: change_directory_async(path))

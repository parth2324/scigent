"""The code-dev binding of the broker and the exclusive access contract (``code_dev/x4_adapters``).

:func:`install` wires, once at startup (the integration wave calls it):

* ``broker`` - :func:`code_dev_broker`: ``access_outside`` / ``write_outside`` go to the USER only
  (contracts are user-only grants, Q1); an allowed ``access_outside`` records the contract (a folder and
  every subfolder) with the request's write bit (``detail["write"]`` or ``detail["op"] == "write"``). Every other category runs the normal resolution chain (ancestor walk, then the user).
* ``contracts`` - the session's whole reach (:func:`scigent.permissions.access.session_reach`).
* ``mode`` - the effective autonomy mode (``None`` when unconfigured).

The adapters never assume which model router or provider is behind a session.
"""

from __future__ import annotations

import os

from scigent.code_dev import x4_adapters
from scigent.code_dev.interfaces import BROKER_DENIED
from scigent.code_dev.x4_adapters import BrokerAnswer, BrokerRequest
from scigent.permissions import access
from scigent.permissions.access import AccessError, AccessResolver
from scigent.permissions.broker import PermissionBroker, broker

_USER_ONLY = frozenset({"access_outside", "write_outside"})


def resolver(b: PermissionBroker | None = None) -> AccessResolver:
    """The process access resolver (:func:`scigent.permissions.access.resolver`)."""
    return access.resolver(b)


def _is_write(request: BrokerRequest) -> bool:
    return (
        request.category == "write_outside"
        or request.detail.get("write") is True
        or request.detail.get("op") == "write"
    )


def _folder_of(request: BrokerRequest) -> str | None:
    folder = request.detail.get("folder") if isinstance(request.detail.get("folder"), str) else None
    path = folder or request.path
    if not path or not os.path.isabs(path):
        return None
    if folder is None and not os.path.isdir(path):
        path = os.path.dirname(path)
    return os.path.normpath(path)


async def code_dev_broker(request: BrokerRequest) -> BrokerAnswer:
    """Answer one code-dev :class:`~scigent.code_dev.x4_adapters.BrokerRequest`. Never raises."""
    b = broker()
    if request.category == "code_read":
        return BrokerAnswer(allowed=True)
    if request.category in _USER_ONLY:
        res = resolver(b)
        write = _is_write(request)
        if request.path:
            verdict = res.check(request.session_id, request.path, write=write)
            if verdict.verdict == "allow":
                return BrokerAnswer(allowed=True)
            if verdict.verdict == "deny":
                return BrokerAnswer(allowed=False, code=verdict.code, reason=verdict.reason)
        args = {"path": request.path, "write": write, **{k: v for k, v in request.detail.items() if k != "path"}}
        outcome = await b.resolve(
            request.session_id,
            request.tool_name,
            args,
            agent_id=request.agent_id,
            user_only=True,
            category=request.category,
        )
        if not outcome.allow:
            return BrokerAnswer(allowed=False, code=BROKER_DENIED, reason=outcome.message)
        if request.category == "access_outside":
            folder = _folder_of(request)
            if folder is None:
                return BrokerAnswer(allowed=False, code=BROKER_DENIED, reason="no folder to grant")
            try:
                res.grant("session", request.session_id, folder, write=write, granted_by="user")
            except AccessError as exc:
                return BrokerAnswer(allowed=False, code=exc.code, reason=str(exc))
        return BrokerAnswer(allowed=True)
    outcome = await b.resolve(
        request.session_id,
        request.tool_name,
        dict(request.detail),
        agent_id=request.agent_id,
        category=request.category,
    )
    if outcome.allow:
        return BrokerAnswer(allowed=True)
    return BrokerAnswer(allowed=False, code=BROKER_DENIED, reason=outcome.message)


def effective_mode(session_id: str) -> int | None:
    return broker()._mode(session_id)  # noqa: SLF001 - the broker's own mode port


def install() -> None:
    """Wire the real broker, contracts and mode into ``code_dev.x4_adapters``."""
    x4_adapters.install(broker=code_dev_broker, contracts=access.session_reach, mode=effective_mode)

"""The code-dev binding of the broker and the exclusive access contract (``code_dev/x4_adapters``).

:func:`install` wires, once at startup (the integration wave calls it):

* ``broker`` - :func:`code_dev_broker`: ``access_outside`` / ``write_outside`` go to the USER only
  (contracts are user-only grants, Q1); an allowed ``access_outside`` records the contract (a folder and
  every subfolder) with the request's write bit (``detail["write"]`` or ``detail["op"] == "write"``). Every other category runs the normal resolution chain (ancestor walk, then the user).
* ``contracts`` - the session's EFFECTIVE contracts (inherited, narrowing only, Q2).
* ``mode`` - the effective autonomy mode (``None`` when unconfigured).

The adapters never assume which model router or provider is behind a session.
"""

from __future__ import annotations

import os
from collections.abc import Callable

from scigent.code_dev import x4_adapters
from scigent.code_dev.interfaces import BROKER_DENIED, AccessContract
from scigent.code_dev.x4_adapters import BrokerAnswer, BrokerRequest
from scigent.permissions.access import AccessError, AccessResolver
from scigent.permissions.broker import PermissionBroker, broker

ActiveDirFn = Callable[[str], "str | None"]

_USER_ONLY = frozenset({"access_outside", "write_outside"})


def _no_active_dir(_session_id: str) -> str | None:
    return None


def session_write_root(session_id: str) -> str | None:
    """The session's write root from ``code_dev.session_dir`` (never its ``cd``-moved active dir)."""
    from scigent.code_dev import session_dir

    view = session_dir.resolve(session_id)
    root = None if view is None else view.write_root
    return None if root is None else root.logical


_active_dir_of: ActiveDirFn = _no_active_dir
_write_root_of: ActiveDirFn = session_write_root


def resolver(
    b: PermissionBroker | None = None,
    *,
    active_dir_of: ActiveDirFn | None = None,
    write_root_of: ActiveDirFn | None = None,
) -> AccessResolver:
    b = b or broker()
    return AccessResolver(
        b.state,
        ancestors=b.ports.ancestors,
        active_dir_of=active_dir_of or _active_dir_of,
        write_root_of=write_root_of or _write_root_of,
    )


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
                res.grant(request.session_id, folder, write=write, granted_by="user")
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


def effective_contracts(session_id: str) -> tuple[AccessContract, ...]:
    return resolver().effective_contracts(session_id)


def effective_mode(session_id: str) -> int | None:
    return broker()._mode(session_id)  # noqa: SLF001 - the broker's own mode port


def install(*, active_dir_of: ActiveDirFn | None = None, write_root_of: ActiveDirFn | None = None) -> None:
    """Wire the real broker, contracts and mode into ``code_dev.x4_adapters``. ``write_root_of`` defaults
    to :func:`session_write_root`; ``active_dir_of`` is read reach only."""
    global _active_dir_of, _write_root_of
    if active_dir_of is not None:
        _active_dir_of = active_dir_of
    if write_root_of is not None:
        _write_root_of = write_root_of
    x4_adapters.install(broker=code_dev_broker, contracts=effective_contracts, mode=effective_mode)

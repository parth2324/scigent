"""Authority for code-dev operations (plan 06 3.4, item RT1; owner decisions Q1/Q2/Q5, 2026-12-24).

:func:`check` is a pure decision over ``(op, path, view, mode)``; :func:`authorize` is the thin async
wrapper a tool calls: it runs :func:`check`, sends an ``ask`` to the permission broker through
:mod:`scigent.code_dev.x4_adapters`, emits ``code_dev.authority_deny`` on a refusal and returns the
canonical two-state :class:`scigent.kernel.policy_types.Decision`.

The rules
---------
A session's privileges are a :class:`Scope`: its reach entries from ``permissions/access.py``
(scratchpad, active directory and user-granted :class:`~scigent.code_dev.interfaces.AccessContract` s,
each covering a folder and every subfolder or one file; a child's are already clipped and narrowed).
``owns(path, write)`` is pre-approved.

=======  ====================================================================================
op       decision
=======  ====================================================================================
read     ALLOW if owned; root outside: ASK the user for a contract (``access_outside``,
         ``ACCESS_CONTRACT_REQUIRED``); child outside: DENY ``OUTSIDE_PARENT_SCOPE``.
cd       as ``read`` but needs write reach: the new active directory is read-write.
write    protected prefix or agent settings file: DENY ``PROTECTED_PATH`` (no contract lifts it);
         owned (write): ALLOW (per-turn mode-0 caps are :mod:`.workspace.step_policy`'s job); root
         outside: ASK the user for a write contract; child outside: DENY ``OUTSIDE_PARENT_SCOPE``.
bash     the command's cwd follows the ``read`` rule; a child's path arguments outside its reach
         DENY ``OUTSIDE_PARENT_SCOPE`` (best effort); then ``command_policy.evaluate_bash`` (DENY
         ``COMMAND_DENIED``); then the mode: at mode 0 only a ``read_only`` command is allowed, any
         other (or unclassified) command ASKs (``shell``). Modes 1-3 and ``None`` allow.
=======  ====================================================================================

Protected writes (system trees, the installed scigent package, agent settings and Scigent's own state)
are ``kernel/fs_policy.is_protected_write_path``, not copied. Reads outside the session's scope already
need a user contract, so a read of a system tree is never silent.
"""

from __future__ import annotations

import functools
import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypeAlias

from scigent.code_dev import events, x4_adapters
from scigent.code_dev.interfaces import (
    ACCESS_CONTRACT_REQUIRED,
    INVALID_PATH,
    OUTSIDE_PARENT_SCOPE,
    PROTECTED_PATH,
    AccessContract,
    dir_key,
)

if TYPE_CHECKING:
    from scigent.kernel.policy_types import Decision

Op: TypeAlias = Literal["read", "write", "bash", "cd"]
OPS: tuple[Op, ...] = ("read", "write", "bash", "cd")
Verdict: TypeAlias = Literal["allow", "ask", "deny"]
ShellClass: TypeAlias = Literal["read_only", "verify", "mutating", "destructive"]
"""Shape of devd's ``classify_shell(cmd)`` (plan 01 4.2, owned by 03); passed in, not computed here."""

COMMAND_DENIED = "COMMAND_DENIED"
"""``command_policy.evaluate_bash`` refused the command. Not yet in ``interfaces.ERROR_CODES`` (K0's
file); Wave 5 moves it there."""

_MODE_STEP = 0


# --------------------------------------------------------------------------------------------
# Scope and view
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Scope:
    """One session's privileges: its reach entries (``permissions/access.py``'s ``session_reach``)."""

    contracts: tuple[AccessContract, ...] = ()
    is_child: bool = False

    @classmethod
    def over(cls, folder: str, contracts: Iterable[AccessContract] = (), *, is_child: bool = False) -> Scope:
        """A scope with ``folder`` read-write plus ``contracts`` (a fixed reach, e.g. in tests)."""
        entry = AccessContract(logical=os.path.normpath(folder), key=dir_key(folder), write=True, granted_at=0.0)
        return cls((entry, *contracts), is_child=is_child)

    def owns(self, path: str, *, write: bool) -> bool:
        """Pre-approved: inside a covering entry (``write`` needs a write entry)."""
        return any((c.write or not write) and _within(path, c.logical) for c in self.contracts)

    def roots(self) -> tuple[str, ...]:
        """Own write-capable directories (for ``evaluate_bash``'s in-tree delete allowance)."""
        return tuple(c.logical for c in self.contracts if c.write)


@dataclass(frozen=True, slots=True)
class AccessView:
    """What :func:`check` needs about the calling session (built by ``session_dir.resolve``)."""

    session_id: str
    active_dir: str  # absolute; the cwd for ``bash`` when no path is given
    scope: Scope
    agent_id: str | None = None


@dataclass(frozen=True, slots=True)
class AuthorityDecision:
    """Three-way result of :func:`check`. Deliberately NOT a ``policy_types.Decision``: an ``ask``
    must never be read as an allow by a generic consumer, so only :func:`authorize` (after the broker
    answers) turns it into one."""

    verdict: Verdict
    code: str | None = None  # interfaces error code (or COMMAND_DENIED) unless allowed
    reason: str = ""
    category: x4_adapters.BrokerCategory | None = None  # set when verdict == "ask"
    path: str | None = None  # the absolute path judged
    detail: dict[str, object] = field(default_factory=dict)

    @property
    def allowed(self) -> bool:
        return self.verdict == "allow"


_ALLOW = AuthorityDecision("allow")


# --------------------------------------------------------------------------------------------
# Imported policy (one home each: kernel/fs_policy.py, kernel/command_policy.py)
# --------------------------------------------------------------------------------------------


def _within(path: str, root: str) -> bool:
    from scigent.kernel.fs_policy import is_within_any

    return is_within_any(path, (Path(root),))


@functools.cache
def _protected_prefixes() -> tuple[str, ...]:
    from scigent.kernel.fs_policy import DENY_PREFIXES

    return tuple(os.fspath(p) for p in DENY_PREFIXES)


def protected_prefixes() -> tuple[str, ...]:
    """The hard-deny write prefixes, as fs_policy defines them."""
    return _protected_prefixes()


def _is_protected_write(path: str) -> bool:
    from scigent.kernel.fs_policy import is_protected_write_path

    return is_protected_write_path(path)


def _evaluate_bash(command: str, roots: Iterable[str]) -> Decision:
    from scigent.kernel.command_policy import evaluate_bash

    return evaluate_bash(command, allowed_roots=tuple(roots))


def _path_arguments(command: str, cwd: str) -> tuple[str, ...]:
    from scigent.kernel.command_policy import path_arguments

    return tuple(os.path.normpath(os.path.join(cwd, p)) for p in path_arguments(command))


# --------------------------------------------------------------------------------------------
# The pure check
# --------------------------------------------------------------------------------------------


def _deny(code: str, reason: str, path: str | None, **detail: object) -> AuthorityDecision:
    return AuthorityDecision("deny", code=code, reason=reason, path=path, detail=dict(detail))


def _ask(category: x4_adapters.BrokerCategory, code: str, reason: str, path: str | None) -> AuthorityDecision:
    return AuthorityDecision("ask", code=code, reason=reason, category=category, path=path)


def _normalize(path: object) -> str | None:
    """Absolute normalized path, or ``None`` when unusable (empty, relative, NUL, non-str)."""
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if not isinstance(path, str) or not path or "\x00" in path or not os.path.isabs(path):
        return None
    return os.path.normpath(path)


def _normalize_mode(mode: object) -> int | None:
    if isinstance(mode, bool) or not isinstance(mode, int) or mode not in x4_adapters.AUTONOMY_MODES:
        return None
    return mode


def _check_reach(op: Op, path: str, scope: Scope, *, write: bool = False) -> AuthorityDecision:
    if scope.owns(path, write=write):
        return _ALLOW
    if scope.is_child:
        return _deny(OUTSIDE_PARENT_SCOPE, f"{op} outside this delegated session's reach: {path}", path)
    need = "a write access contract" if write else "an access contract"
    reason = f"{op} outside the session's reach needs {need}: {path}"
    return _ask("access_outside", ACCESS_CONTRACT_REQUIRED, reason, path)


def check(
    op: Op,
    path: str | os.PathLike[str] | None,
    view: AccessView,
    mode: int | None,
    *,
    command: str | None = None,
    shell_class: ShellClass | None = None,
) -> AuthorityDecision:
    """Decide ``op`` on ``path`` (absolute; relative paths are resolved by the caller against the
    active dir) for the session described by ``view`` at autonomy ``mode``.

    ``bash`` takes ``command`` (the shell text) and ``shell_class`` (devd's classification); its
    ``path`` is the command's cwd and defaults to ``view.active_dir``. Never raises on bad input: an
    unknown op or unusable path is a deny."""
    mode = _normalize_mode(mode)
    if op not in OPS:
        return _deny(INVALID_PATH, f"unknown operation: {op!r}", None)
    if op == "bash" and path is None:
        path = view.active_dir
    norm = _normalize(path)
    if norm is None:
        return _deny(INVALID_PATH, f"not a usable absolute path: {path!r}", None)
    scope = view.scope

    if op in ("read", "cd"):
        return _check_reach(op, norm, scope, write=op == "cd")

    if op == "write":
        if _is_protected_write(norm):
            return _deny(PROTECTED_PATH, f"write to a protected path: {norm}", norm)
        return _check_reach("write", norm, scope, write=True)

    # bash
    reach = _check_reach("bash", norm, scope)
    if not reach.allowed:
        return reach
    if not isinstance(command, str) or not command.strip():
        return _deny(COMMAND_DENIED, "empty shell command", norm)
    if scope.is_child:
        for arg in _path_arguments(command, norm):
            outside = _check_reach("bash", arg, scope)
            if not outside.allowed:
                return outside
    policy = _evaluate_bash(command, scope.roots())
    if not policy.allow:
        return _deny(COMMAND_DENIED, policy.reason, norm)
    if mode == _MODE_STEP and shell_class != "read_only":
        return _ask(
            "shell", COMMAND_DENIED, "step-by-step mode: a shell command that may change files needs approval", norm
        )
    return _ALLOW


# --------------------------------------------------------------------------------------------
# The async wrapper tools call
# --------------------------------------------------------------------------------------------

_READ_MODE = object()


async def authorize(
    op: Op,
    path: str | os.PathLike[str] | None,
    view: AccessView,
    *,
    tool_name: str,
    mode: int | None | object = _READ_MODE,
    command: str | None = None,
    shell_class: ShellClass | None = None,
) -> Decision:
    """:func:`check`, then the broker for an ``ask``. Returns ALLOW or a deny whose reason starts
    with the error code (``"<CODE>: <reason>"``). ``mode`` defaults to the persisted mode
    (:func:`x4_adapters.get_mode`). Emits ``code_dev.authority_deny`` on every refusal."""
    from scigent.kernel.policy_types import ALLOW, deny

    if mode is _READ_MODE:
        mode = x4_adapters.get_mode(view.session_id)
    decision = check(op, path, view, mode if isinstance(mode, int) else None, command=command, shell_class=shell_class)
    if decision.verdict == "allow":
        return ALLOW
    code, reason = decision.code or INVALID_PATH, decision.reason
    if decision.verdict == "ask" and decision.category is not None:
        answer = await x4_adapters.broker_ask(
            x4_adapters.BrokerRequest(
                session_id=view.session_id,
                category=decision.category,
                tool_name=tool_name,
                path=decision.path,
                agent_id=view.agent_id,
                # The broker must judge (and record any grant for) a write as a write: without the flag a
                # read-only contract would satisfy it and a prompt would store a read-only grant.
                detail={"op": op, "write": op in ("write", "cd")},
            )
        )
        if answer.allowed:
            return ALLOW
        if answer.reason:
            reason = f"{reason} ({answer.reason})"
    events.emit_authority_deny(session_id=view.session_id, op=op, reason=code)
    return deny(f"{code}: {reason}")

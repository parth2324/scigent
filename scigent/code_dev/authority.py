"""Authority for code-dev operations (plan 06 3.4, item RT1; owner decisions Q1/Q2/Q5, 2026-12-24).

:func:`check` is a pure decision over ``(op, path, view, mode)``; :func:`authorize` is the thin async
wrapper a tool calls: it runs :func:`check`, sends an ``ask`` to the permission broker through
:mod:`scigent.code_dev.x4_adapters`, emits ``code_dev.authority_deny`` on a refusal and returns the
canonical two-state :class:`scigent.kernel.policy_types.Decision`.

The rules
---------
A session's privileges are a :class:`Scope`: its ``root`` (the directory picked at creation, set only
by the user or inherited; the model cannot move it, so ``change_directory`` never widens authority)
plus its user-granted exclusive :class:`~scigent.code_dev.interfaces.AccessContract` s, each covering a
folder and every subfolder (Q1). A child's scope carries its parent's scope.

- ``owns(path, write)``: inside the session's own root or a covering contract (``write`` needs a
  write contract), AND the parent owns it too (children inherit and only narrow, Q2). Pre-approved.
- ``reaches(path, write)``: owns it, or some ancestor does (Q2: a child reaches above its spawn
  directory only as far as its parent's privileges allow).

=======  ====================================================================================
op       decision
=======  ====================================================================================
read     ALLOW if reached; root outside: ASK the user for a contract (``access_outside``,
cd       ``ACCESS_CONTRACT_REQUIRED``); child outside its parent's reach: DENY
         ``OUTSIDE_PARENT_SCOPE``.
write    protected prefix or agent settings file: DENY ``PROTECTED_PATH`` (no contract lifts it);
         owned: ALLOW (per-turn mode-0 caps are :mod:`.workspace.step_policy`'s job); reached through
         an ancestor: ASK the ancestor walk (``write_outside``), ALLOW at mode 3 where the host holds
         the permission; root outside: ASK the user for a write contract (mode 3 does not lift it,
         contracts are user-only); child outside: DENY ``OUTSIDE_PARENT_SCOPE``.
bash     the command's cwd follows the ``read`` rule; then ``command_policy.evaluate_bash`` (DENY
         ``COMMAND_DENIED``); then the mode: at mode 0 only a ``read_only`` command is allowed, any
         other (or unclassified) command ASKs (``shell``). Modes 1-3 and ``None`` allow.
=======  ====================================================================================

An unknown mode (``None``: not yet persisted core-side) applies no mode limit, except that it never
counts as mode 3 (no autonomous grant of an ancestor's write).

Protected prefixes (system trees and the installed scigent package) are imported from
``kernel/fs_policy.py``, not copied, and are applied to writes, as fs_policy applies them to its own
write branch. Reads outside the session's scope already need a user contract, so a read of a system
tree is never silent.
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

_MODE_AUTONOMOUS = 3
_MODE_STEP = 0


# --------------------------------------------------------------------------------------------
# Scope and view
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Scope:
    """One session's privileges, linked to its parent's (``None`` for a root session)."""

    root: str | None  # absolute directory picked at creation (user-set or inherited); None = none
    contracts: tuple[AccessContract, ...] = ()
    parent: Scope | None = None

    def _own(self, path: str, write: bool) -> bool:
        if self.root and _within(path, self.root):
            return True
        return any((c.write or not write) and _within(path, c.logical) for c in self.contracts)

    def owns(self, path: str, *, write: bool) -> bool:
        """Pre-approved: covered by this session's own grants and by every ancestor's."""
        if not self._own(path, write):
            return False
        return self.parent is None or self.parent.owns(path, write=write)

    def reaches(self, path: str, *, write: bool) -> bool:
        """Owned here or by some ancestor (the bound of Q2)."""
        node: Scope | None = self
        while node is not None:
            if node.owns(path, write=write):
                return True
            node = node.parent
        return False

    @property
    def is_child(self) -> bool:
        return self.parent is not None

    def roots(self) -> tuple[str, ...]:
        """Own write-capable directories (for ``evaluate_bash``'s in-tree delete allowance)."""
        out = [self.root] if self.root else []
        out.extend(c.logical for c in self.contracts if c.write)
        return tuple(out)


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
    from scigent.kernel.fs_policy import is_agent_settings_path, is_within_any

    if is_agent_settings_path(path):
        return True
    return is_within_any(path, tuple(Path(p) for p in _protected_prefixes()))


def _evaluate_bash(command: str, roots: Iterable[str]) -> Decision:
    from scigent.kernel.command_policy import evaluate_bash

    return evaluate_bash(command, allowed_roots=tuple(roots))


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


def _check_reach(op: Op, path: str, scope: Scope) -> AuthorityDecision:
    if scope.reaches(path, write=False):
        return _ALLOW
    if scope.is_child:
        return _deny(OUTSIDE_PARENT_SCOPE, f"{op} outside the parent's access scope: {path}", path)
    return _ask(
        "access_outside",
        ACCESS_CONTRACT_REQUIRED,
        f"{op} outside the active directory needs an access contract: {path}",
        path,
    )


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
        return _check_reach(op, norm, scope)

    if op == "write":
        if _is_protected_write(norm):
            return _deny(PROTECTED_PATH, f"write to a protected path: {norm}", norm)
        if scope.owns(norm, write=True):
            return _ALLOW
        if scope.reaches(norm, write=True):  # only possible for a child: an ancestor holds it
            if mode == _MODE_AUTONOMOUS:
                return _ALLOW
            return _ask("write_outside", OUTSIDE_PARENT_SCOPE, f"write outside this session's directory: {norm}", norm)
        if scope.is_child:
            return _deny(OUTSIDE_PARENT_SCOPE, f"write outside the parent's access scope: {norm}", norm)
        return _ask(
            "access_outside",
            ACCESS_CONTRACT_REQUIRED,
            f"write outside the active directory needs a write access contract: {norm}",
            norm,
        )

    # bash
    reach = _check_reach("bash", norm, scope)
    if not reach.allowed:
        return reach
    if not isinstance(command, str) or not command.strip():
        return _deny(COMMAND_DENIED, "empty shell command", norm)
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
                detail={"op": op, "write": op == "write"},
            )
        )
        if answer.allowed:
            return ALLOW
        if answer.reason:
            reason = f"{reason} ({answer.reason})"
    events.emit_authority_deny(session_id=view.session_id, op=op, reason=code)
    return deny(f"{code}: {reason}")

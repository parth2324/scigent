"""The one authority for workspace operations (read, write, bash) over the session's reach.

:func:`check` is a pure decision over ``(op, path, view, mode)``; :func:`authorize` is the async wrapper a
tool calls: it runs :func:`check`, asks the permission broker on an ``ask`` (:func:`ask_broker`), emits
``workspace.authority_deny`` on a refusal and returns a two-state :class:`~scigent.kernel.policy_types.Decision`.

=======  ====================================================================================
op       decision
=======  ====================================================================================
read     the session's reach (:class:`~scigent.workspace.access.AccessResolver`): inside ALLOWs;
         outside, a root ASKs the user for a contract (``access_outside``, ``ACCESS_CONTRACT_REQUIRED``)
         and a child is DENIED ``OUTSIDE_PARENT_SCOPE``; a secret path is never reachable.
write    as ``read`` with write reach; a protected path (``kernel/fs_policy``) is DENIED ``PROTECTED_PATH``
         and no contract lifts it. The mode-0 per-turn caps are :mod:`scigent.workspace.step_mode`'s.
bash     the cwd follows ``read``; a path argument (best effort) at a secret path DENIES for every session,
         and outside its reach for a child; then ``command_policy.evaluate_command`` (DENY
         ``COMMAND_DENIED``); then the methodology hard rules (``gates.soul_check``, DENY ``COMMAND_DENIED``);
         then the mode: at mode 0 only a read-only command is allowed, any other ASKs (``shell``). Modes
         1-3 and ``None`` allow.
=======  ====================================================================================
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, TypeAlias

from scigent.workspace import access, events, step_mode
from scigent.workspace.access import AccessError, AccessResolver
from scigent.workspace.errors import ACCESS_CONTRACT_REQUIRED, COMMAND_DENIED, INVALID_PATH

if TYPE_CHECKING:
    from scigent.kernel.policy_types import Decision

__all__ = [
    "OPS",
    "AccessView",
    "AskCategory",
    "AuthorityDecision",
    "Op",
    "ask_broker",
    "authorize",
    "check",
    "view",
]

log = logging.getLogger(__name__)

Op: TypeAlias = Literal["read", "write", "bash"]
OPS: tuple[Op, ...] = ("read", "write", "bash")
Verdict: TypeAlias = Literal["allow", "ask", "deny"]
AskCategory: TypeAlias = Literal["access_outside", "shell", "code_write"]


@dataclass(frozen=True, slots=True)
class AccessView:
    """The calling session as the authority sees it: its id, base directory and reach."""

    session_id: str
    active_dir: str  # where relative paths and a path-less bash resolve: the active dir, else the scratchpad
    resolver: AccessResolver

    @property
    def is_child(self) -> bool:
        return self.resolver.is_child(self.session_id)

    def write_roots(self) -> tuple[str, ...]:
        """The session's write-capable reach (``evaluate_command``'s in-tree delete allowance)."""
        return tuple(c.logical for c in self.resolver.reach(self.session_id) if c.write)


def view(session_id: str, *, resolver: AccessResolver | None = None) -> AccessView | None:
    """The session's view over the process resolver, or ``None`` when it has no base directory."""
    if not isinstance(session_id, str) or not session_id:
        return None
    res = resolver if resolver is not None else access.resolver()
    try:
        base = res.base_dir(session_id)
    except Exception:  # noqa: BLE001 - an unreadable session has no workspace
        log.warning("workspace authority: reach lookup failed for %s", session_id, exc_info=True)
        return None
    return None if base is None else AccessView(session_id, base, res)


@dataclass(frozen=True, slots=True)
class AuthorityDecision:
    """Three-way result of :func:`check`; only :func:`authorize` turns an ``ask`` into a decision."""

    verdict: Verdict
    code: str | None = None
    reason: str = ""
    category: AskCategory | None = None  # set when verdict == "ask"
    path: str | None = None

    @property
    def allowed(self) -> bool:
        return self.verdict == "allow"


_ALLOW = AuthorityDecision("allow")


def _normalize(path: object) -> str | None:
    """Absolute normalized path, or ``None`` when unusable (empty, relative, NUL, non-str)."""
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if not isinstance(path, str) or not path or "\x00" in path or not os.path.isabs(path):
        return None
    return os.path.normpath(path)


def _reach(v: AccessView, path: str, *, write: bool) -> AuthorityDecision:
    got = v.resolver.check(v.session_id, path, write=write)
    if got.verdict == "allow":
        return _ALLOW
    if got.verdict == "ask":
        return AuthorityDecision("ask", ACCESS_CONTRACT_REQUIRED, got.reason, "access_outside", path)
    return AuthorityDecision("deny", got.code or INVALID_PATH, got.reason, path=path)


def check(
    op: Op, path: str | os.PathLike[str] | None, v: AccessView, mode: int | None, *, command: str | None = None
) -> AuthorityDecision:
    """Decide ``op`` on ``path`` (absolute) for the session ``v`` at autonomy ``mode``; ``bash`` takes ``command`` and
    its ``path`` is the cwd (default: the base directory). Never raises on bad input."""
    if op not in OPS:
        return AuthorityDecision("deny", INVALID_PATH, f"unknown operation: {op!r}")
    if op == "bash" and path is None:
        path = v.active_dir
    norm = _normalize(path)
    if norm is None:
        return AuthorityDecision("deny", INVALID_PATH, f"not a usable absolute path: {path!r}")
    if op != "bash":
        return _reach(v, norm, write=op == "write")
    from scigent.kernel import command_policy

    cwd = _reach(v, norm, write=False)
    if not cwd.allowed:
        return cwd
    if not isinstance(command, str) or not command.strip():
        return AuthorityDecision("deny", COMMAND_DENIED, "empty shell command", path=norm)
    child = v.is_child
    for arg in command_policy.path_arguments(command, norm):
        got = _reach(v, arg, write=False)
        if got.verdict == "deny" or (child and not got.allowed):
            return got
    policy = command_policy.evaluate_command(command, allowed_roots=v.write_roots())
    if not policy.allow:
        return AuthorityDecision("deny", COMMAND_DENIED, policy.reason, path=norm)
    from scigent.kernel.gates import soul_check

    soul = soul_check(command)
    if not soul.passed:
        return AuthorityDecision("deny", COMMAND_DENIED, "; ".join(soul.issues), path=norm)
    if step_mode.normalize_mode(mode) == 0 and not command_policy.is_read_only_command(command):
        reason = "step-by-step mode: a shell command that may change files needs approval"
        return AuthorityDecision("ask", COMMAND_DENIED, reason, "shell", norm)
    return _ALLOW


def _folder_of(path: str) -> str:
    return path if os.path.isdir(path) else os.path.dirname(path)


async def ask_broker(
    session_id: str,
    category: AskCategory,
    *,
    tool_name: str,
    path: str | None = None,
    write: bool = False,
    detail: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Ask the permission broker; ``access_outside`` goes to the user only and an approval records a session
    contract over the path's folder. Returns ``(allowed, reason)``; fails closed and never raises."""
    from scigent.permissions.broker import broker

    try:
        b = broker()
        if category != "access_outside":
            outcome = await b.resolve(session_id, tool_name, dict(detail or {}), category=category)
            return outcome.allow, outcome.message
        if not path or not os.path.isabs(path):
            return False, "no folder to grant"
        res = access.resolver(b)
        current = res.check(session_id, path, write=write)
        if current.verdict != "ask":
            return current.verdict == "allow", current.reason
        args = {"path": path, "write": write, **(detail or {})}
        outcome = await b.resolve(session_id, tool_name, args, user_only=True, category=category)
        if not outcome.allow:
            return False, outcome.message
        res.grant("session", session_id, os.path.normpath(_folder_of(path)), write=write, granted_by="user")
        return True, ""
    except AccessError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001 - a broker fault must deny, not crash the tool call
        log.warning("workspace authority: broker ask failed for %s", session_id, exc_info=True)
        return False, f"permission broker error: {type(exc).__name__}"


_MODE_UNSET: Any = object()


async def authorize(
    op: Op,
    path: str | os.PathLike[str] | None,
    v: AccessView,
    *,
    tool_name: str,
    mode: int | None = _MODE_UNSET,
    command: str | None = None,
) -> Decision:
    """:func:`check`, then the broker for an ``ask``; a deny's reason starts with its code (``"<CODE>: <reason>"``).
    ``mode`` defaults to the session's configured autonomy mode."""
    from scigent.kernel.policy_types import ALLOW, deny

    if mode is _MODE_UNSET:
        mode = step_mode.mode_of(v.session_id)
    decision = check(op, path, v, mode, command=command)
    if decision.allowed:
        return ALLOW
    code, reason = decision.code or INVALID_PATH, decision.reason
    if decision.verdict == "ask" and decision.category is not None:
        write = op == "write"
        allowed, why = await ask_broker(
            v.session_id,
            decision.category,
            tool_name=tool_name,
            path=decision.path,
            write=write,
            detail={"op": op, "write": write},
        )
        if allowed:
            return ALLOW
        if why:
            reason = f"{reason} ({why})"
    events.emit_authority_deny(session_id=v.session_id, op=op, reason=code)
    return deny(f"{code}: {reason}")

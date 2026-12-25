"""The universal PreToolUse hook that NEVER allows (review G3 / X4).

SDK constraint: a PreToolUse ``permissionDecision: "allow"`` bypasses ``can_use_tool``, and with it the
governance gate and the permission broker. ``"ask"`` would open the CLI's own prompt, outside the broker
(``ask`` lives only on ``GateDecision``). So this hook answers exactly two ways: a ``deny`` with a reason,
or ``{}`` (no opinion - the CLI's normal permission flow continues, which reaches ``can_use_tool`` for
every tool that is not pre-allowed).

It runs for EVERY tool call (matcher ``None``), so it is where checks that must also see the CLI's
auto-allowed tools (Read / Glob / Grep, read-only Bash) live. The secret-read check is the first; other
modules add theirs with :func:`register_check` (a check returns a refusal string or ``None`` and must be
cheap and synchronous: no network, no model).

The one audited exception to "never allow" is the fan-out gate's ``Agent`` rewrite (``updatedInput``),
which is its own hook in its own process and is not composed through here.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from typing import Any, Final

logger = logging.getLogger(__name__)

#: ``check(tool_name, tool_input, cwd) -> refusal | None``.
PreToolCheck = Callable[[str, dict[str, Any], "str | None"], "str | None"]

_LOCK = threading.Lock()
_CHECKS: list[tuple[str, PreToolCheck]] = []

_DECISIONS_KEPT: Final = frozenset({"deny"})


def _secret_read_check(tool_name: str, tool_input: dict[str, Any], cwd: str | None) -> str | None:
    from scigent.kernel.secret_paths import secret_read_denial

    return secret_read_denial(tool_name, tool_input, cwd=cwd)


def register_check(name: str, check: PreToolCheck) -> None:
    """Add (or replace, by ``name``) a check every tool call passes through."""
    with _LOCK:
        _CHECKS[:] = [(n, c) for n, c in _CHECKS if n != name]
        _CHECKS.append((name, check))


def unregister_check(name: str) -> None:
    with _LOCK:
        _CHECKS[:] = [(n, c) for n, c in _CHECKS if n != name]


def checks() -> list[tuple[str, PreToolCheck]]:
    with _LOCK:
        return [("secret_read", _secret_read_check), *_CHECKS]


def deny_output(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def never_allow(output: Any) -> dict[str, Any]:
    """Normalize a composed PreToolUse output so it can only deny or say nothing: ``allow`` and ``ask``
    decisions are dropped (with their ``updatedInput``), anything malformed becomes ``{}``."""
    if not isinstance(output, Mapping):
        return {}
    spec = output.get("hookSpecificOutput")
    if not isinstance(spec, Mapping):
        return {}
    if spec.get("permissionDecision") in _DECISIONS_KEPT:
        return deny_output(str(spec.get("permissionDecisionReason") or "denied"))
    return {}


async def universal_pre_tool_use(hook_input: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
    """PreToolUse for every tool: the first refusal of :func:`checks` as a deny, else ``{}``.

    Registered with ``on_failure="block"``: a raising check fails closed (the CLI does not run the tool).
    ``cwd`` is the worker's cwd from the hook input, so relative paths resolve where the tool would."""
    data = hook_input if isinstance(hook_input, Mapping) else {}
    tool_name = str(data.get("tool_name") or "")
    raw = data.get("tool_input")
    tool_input = dict(raw) if isinstance(raw, Mapping) else {}
    cwd = data.get("cwd") or None
    for name, check in checks():
        reason = check(tool_name, tool_input, cwd)
        if reason:
            logger.warning("worker %s call refused by the universal PreToolUse check %s", tool_name, name)
            return deny_output(str(reason))
    return {}


def universal_hooks() -> dict[str, list[Any]]:
    """``{"PreToolUse": [HookMatcher(matcher=None -> universal_pre_tool_use, fail closed)]}``."""
    from claude_agent_sdk import HookMatcher  # type: ignore[import-not-found]

    return {"PreToolUse": [HookMatcher(matcher=None, hooks=[universal_pre_tool_use], on_failure="block")]}

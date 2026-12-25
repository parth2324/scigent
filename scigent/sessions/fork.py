"""The fork primitive (plan §3.0): one primitive, four modes, never a deep copy of complex state.

A session is an ordered list of user/assistant exchanges and may be forked at ANY message. A fork
copies the transcript PREFIX. Complex state — live or finished children, pending delegations,
background jobs — is never copied: the fork gets a *forked representation*
of it (a stub), so a fork structurally cannot re-run child work.

This module owns four things and nothing else:

1. **Offline CLI fork** (:func:`offline_fork`): ``claude_agent_sdk.fork_session`` semantics (fresh
   UUIDs, prefix up to ``up_to_message_id`` inclusive, parent untouched), with an EXPLICIT config
   dir. ``os.environ`` is never read-modified-written: the SDK's public ``fork_session`` resolves the
   config dir from ``os.environ`` only, so an explicit ``config_dir`` goes through the SDK's own
   transform (``_parse_fork_transcript`` / ``_build_fork_lines``) and this module writes the file.
2. **Stub-entry writer** (:func:`append_stub_tool_results`): appends one CLI-shaped ``user`` entry
   carrying a ``tool_result`` per dangling ``tool_use`` (``parentUuid`` = the last assistant entry).
   Verified on CLI 2.1.337: the CLI uses the stub verbatim on resume and does NOT synthesize its
   "[Tool call interrupted…]" result.
3. **Per-mode complex-state policy** (:data:`POLICIES`, :func:`plan_fork_state`) and the
   scigent-side fork of the ``sessions`` row (:func:`branch_session`, :func:`recover_session`).
4. **The no-re-dispatch structural check** (:func:`redispatch_hazards`): no dispatch-class
   ``tool_use`` (``delegate_*``, ``resume_delegation``, ``Agent``/``Task``) in a forked prefix may
   lack a matching ``tool_result`` (stub or real).

Kill switch: ``SCIGENT_FORK_PRIMITIVE`` (default OFF). The scigent-side entry points
(:func:`branch_session`, :func:`recover_session`) refuse while it is off; the pure CLI helpers are
library code with no side effect until a caller (itself behind its own switch) invokes them.
One exemption: a ``branch`` the USER explicitly asked for (``branch_session(user_initiated=True)``,
e.g. "Fork from here" on a session-ledger node) is not gated — the switch exists to keep automatic
callers from minting forks, and a direct user action is not one. The delegate refusal still holds.

Model-facing text: the stub bodies in :data:`_STUB_TEXT` are runtime prompt material and this is
their ONE authored home. The ``delegation`` mode's coordinator stub is NOT authored here — the
fan-out coordinator seam owns it and passes it in through ``stub_overrides``.
"""

from __future__ import annotations

import json
import os
import unicodedata
import uuid as uuid_mod
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:  # pragma: no cover - typing only
    from scigent.state.db import StateDB

__all__ = [
    "fork_children_notice",
    "DISPATCH_TOOL_NAMES",
    "FORK_MODES",
    "FORK_PRIMITIVE_ENV",
    "FORK_STATE_VERSION",
    "POLICIES",
    "STUB_MARKER",
    "CliFork",
    "ComplexStateInputs",
    "ForkError",
    "ForkPrimitiveDisabled",
    "ModePolicy",
    "OfflineFork",
    "RedispatchHazard",
    "ToolUseRef",
    "append_stub_tool_results",
    "assert_no_redispatch",
    "bare_tool_name",
    "branch_session",
    "build_stub_entry",
    "dangling_tool_uses",
    "default_stub_text",
    "fork_cli_session",
    "fork_primitive_enabled",
    "locate_session_file",
    "offline_fork",
    "plan_fork_state",
    "read_chain_entries",
    "recover_session",
    "redispatch_hazards",
]

#: Kill switch. Off (the default) = the scigent-side fork entry points refuse; nothing else changes.
FORK_PRIMITIVE_ENV = "SCIGENT_FORK_PRIMITIVE"

ForkMode = Literal["branch", "delegation", "context", "recovery"]
FORK_MODES: tuple[str, ...] = ("branch", "delegation", "context", "recovery")

#: ``sessions.fork_state`` JSON envelope version.
FORK_STATE_VERSION = 1

#: Every stub body this module writes starts with this marker, so a reader can tell a forked
#: representation from a real tool result without a side channel in the CLI's JSONL.
STUB_MARKER = "[FORKED]"

#: Tools whose ``tool_use`` dispatches child work. Compared on the bare name (MCP prefix stripped).
DISPATCH_TOOL_NAMES: frozenset[str] = frozenset(
    {"delegate_task", "delegate_parallel", "resume_delegation", "Agent", "Task"}
)

def fork_primitive_enabled() -> bool:
    """``SCIGENT_FORK_PRIMITIVE`` in {1,true,yes} (case-insensitive). Default OFF."""
    return os.environ.get(FORK_PRIMITIVE_ENV, "").strip().lower() in ("1", "true", "yes")


class ForkError(RuntimeError):
    """A fork could not be made consistently; nothing durable was left behind."""


class ForkPrimitiveDisabled(ForkError):
    """The ``SCIGENT_FORK_PRIMITIVE`` kill switch is off."""


class RedispatchHazard(ForkError):
    """A forked prefix holds a dispatch-class ``tool_use`` with no ``tool_result`` (stub or real)."""


# ---------------------------------------------------------------------------------------------
# Mode policy table (plan §3.0)
# ---------------------------------------------------------------------------------------------

StatePolicy = Literal["stub", "snapshot_ref", "owned", "none", "drop", "not_applicable"]


@dataclass(frozen=True)
class ModePolicy:
    """How one fork mode treats the transcript and each kind of complex state.

    ``stub``           — represented by a stub that names the session where the work lives.
    ``snapshot_ref``   — a read-only reference to the source's object at fork time (no copy).
    ``owned``          — the object stays with the same session (recovery relinks, no new row).
    ``none``           — the fork neither owns nor references it (B reads it through A).
    ``drop``           — not carried at all.
    ``not_applicable`` — the mode does not go through this module (in-process ``fork`` subagent).
    """

    mode: str
    offline_cli_fork: bool
    creates_session_row: bool
    visible_to_user: bool
    stub_text_from_caller: bool
    children: StatePolicy
    delegations: StatePolicy
    background_jobs: StatePolicy


POLICIES: Mapping[str, ModePolicy] = MappingProxyType(
    {
        "branch": ModePolicy(
            mode="branch",
            offline_cli_fork=True,
            creates_session_row=True,
            visible_to_user=True,
            stub_text_from_caller=False,
            children="stub",
            delegations="stub",
            background_jobs="stub",
        ),
        # B is internal: no sessions row; the fan-out's children are parented to A, never to B.
        # The cut tool_use's stub (coordinator role + brief ids) is authored by the coordinator seam.
        "delegation": ModePolicy(
            mode="delegation",
            offline_cli_fork=True,
            creates_session_row=False,
            visible_to_user=False,
            stub_text_from_caller=True,
            children="stub",
            delegations="stub",
            background_jobs="stub",
        ),
        # The CLI's built-in ``fork`` subagent type inside B: in-process, never through this module.
        "context": ModePolicy(
            mode="context",
            offline_cli_fork=False,
            creates_session_row=False,
            visible_to_user=True,
            stub_text_from_caller=False,
            children="not_applicable",
            delegations="not_applicable",
            background_jobs="not_applicable",
        ),
        # User-initiated resume after restart found an integrity mismatch: the SAME scigent session
        # is relinked to a fork cut at the last consistent message (plan §7.1 Q-8).
        "recovery": ModePolicy(
            mode="recovery",
            offline_cli_fork=True,
            creates_session_row=False,
            visible_to_user=True,
            stub_text_from_caller=False,
            children="stub",
            delegations="stub",
            background_jobs="stub",
        ),
    }
)


def _policy(mode: str) -> ModePolicy:
    try:
        return POLICIES[mode]
    except KeyError:
        raise ValueError(f"unknown fork mode {mode!r}; expected one of {FORK_MODES}") from None


# ---------------------------------------------------------------------------------------------
# Stub text — the ONE authored home of these model-facing strings
# ---------------------------------------------------------------------------------------------

_STUB_TEXT: Mapping[str, str] = MappingProxyType(
    {
        "branch_dispatch": (
            STUB_MARKER + " This `{tool}` call was made in the parent session {parent} before this "
            "fork. Its work ran (or is running) there and its result is not part of this fork. "
            "Nothing was re-run here; do not repeat it unless the user asks. The user can open "
            "session {parent} to see its outcome."
        ),
        "branch_other": (
            STUB_MARKER + " This `{tool}` call was in flight in the parent session {parent} when "
            "this fork was made. Its result is not part of this fork."
        ),
        "recovery": (
            STUB_MARKER + " This `{tool}` call was in flight when the session's process was lost. "
            "Its result was not recorded and it was not re-run. Check its status before repeating it."
        ),
        "delegation_other": (
            STUB_MARKER + " This `{tool}` call belongs to the parent session {parent}; it is not "
            "part of this fork and must not be repeated here."
        ),
        # The scigent-side counterpart of the per-call stubs: a fork that reseeds from its cloned
        # scigent transcript (no CLI uuid) still holds the parent's raw delegation results, so the
        # fork's load path re-injects this notice (kernel.compression, with the ledger pair).
        "branch_children_notice": (
            STUB_MARKER + " This session is a fork of session {parent}. Delegated work and background "
            "jobs started there before the fork ({children}) belong to that session: any result not "
            "already shown in this transcript will NOT be delivered here. Do not wait for it, cite it "
            "or repeat it unless the user asks; the user can open session {parent} to see its outcome."
        ),
    }
)


def fork_children_notice(fork_state: Mapping[str, Any] | None) -> str:
    """The model-facing notice for a ``branch`` fork's child stubs, or ``""`` when it has none."""
    if not isinstance(fork_state, Mapping) or fork_state.get("mode") != "branch":
        return ""
    stubs = fork_state.get("child_stubs") or ()
    ids = [str(s.get("child_session_id")) for s in stubs if isinstance(s, Mapping) and s.get("child_session_id")]
    if not ids:
        return ""
    shown = ", ".join(ids[:8]) + (f", +{len(ids) - 8} more" if len(ids) > 8 else "")
    parent = str(fork_state.get("source_session_id") or "the parent")
    return _STUB_TEXT["branch_children_notice"].format(parent=parent, children=shown)


@dataclass(frozen=True)
class ToolUseRef:
    """One ``tool_use`` block found in a transcript."""

    tool_use_id: str
    name: str
    input: Mapping[str, Any]
    assistant_uuid: str

    @property
    def bare_name(self) -> str:
        return bare_tool_name(self.name)


def bare_tool_name(name: str) -> str:
    """Strip an MCP prefix: ``mcp__scigent_tools__delegate_parallel`` -> ``delegate_parallel``."""
    if name.startswith("mcp__") and "__" in name[5:]:
        return name.rsplit("__", 1)[-1]
    return name


def default_stub_text(mode: str, call: ToolUseRef, *, parent_label: str) -> str:
    """The stub body this module authors for ``call`` under ``mode``."""
    policy = _policy(mode)
    if not policy.offline_cli_fork:
        raise ValueError(f"fork mode {mode!r} does not write stubs")
    if mode == "recovery":
        key = "recovery"
    elif mode == "delegation":
        key = "delegation_other"
    elif call.bare_name in DISPATCH_TOOL_NAMES:
        key = "branch_dispatch"
    else:
        key = "branch_other"
    return _STUB_TEXT[key].format(tool=call.bare_name, parent=parent_label)


# ---------------------------------------------------------------------------------------------
# Transcript reading
# ---------------------------------------------------------------------------------------------


def _read_entries(path: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    # split("\n"), not splitlines(): U+2028/U+2029 may stand unescaped inside a message.
    for line in path.read_bytes().decode("utf-8", errors="replace").split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def read_chain_entries(path: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """The main-chain ``user``/``assistant`` entries of a CLI transcript, in file order."""
    return [
        e
        for e in _read_entries(Path(path))
        if e.get("type") in ("user", "assistant") and isinstance(e.get("uuid"), str) and not e.get("isSidechain")
    ]


def _blocks(entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _tool_uses(entries: Iterable[Mapping[str, Any]]) -> list[ToolUseRef]:
    uses: list[ToolUseRef] = []
    for entry in entries:
        if entry.get("type") != "assistant":
            continue
        for block in _blocks(entry):
            if block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                uses.append(
                    ToolUseRef(
                        tool_use_id=block["id"],
                        name=str(block.get("name", "")),
                        input=dict(block.get("input") or {}),
                        assistant_uuid=str(entry["uuid"]),
                    )
                )
    return uses


def _tool_result_ids(entries: Iterable[Mapping[str, Any]]) -> set[str]:
    return {
        str(block.get("tool_use_id"))
        for entry in entries
        if entry.get("type") == "user"
        for block in _blocks(entry)
        if block.get("type") == "tool_result"
    }


def dangling_tool_uses(entries: Sequence[Mapping[str, Any]]) -> list[ToolUseRef]:
    """``tool_use`` blocks with no ``tool_result``, in order. Only the trailing assistant turn may
    hold them — a dangling call followed by a later user entry is an inconsistent transcript."""
    answered = _tool_result_ids(entries)
    dangling = [u for u in _tool_uses(entries) if u.tool_use_id not in answered]
    if dangling:
        last_user = max((i for i, e in enumerate(entries) if e.get("type") == "user"), default=-1)
        position = {str(e["uuid"]): i for i, e in enumerate(entries)}
        early = [u for u in dangling if position.get(u.assistant_uuid, -1) < last_user]
        if early:
            raise ForkError(
                "transcript has unanswered tool_use blocks before its last user entry: "
                + ", ".join(u.tool_use_id for u in early)
            )
    return dangling


def redispatch_hazards(entries: Sequence[Mapping[str, Any]]) -> list[ToolUseRef]:
    """Dispatch-class ``tool_use`` blocks with no matching ``tool_result`` (stub or real)."""
    answered = _tool_result_ids(entries)
    return [u for u in _tool_uses(entries) if u.bare_name in DISPATCH_TOOL_NAMES and u.tool_use_id not in answered]


def assert_no_redispatch(entries: Sequence[Mapping[str, Any]]) -> None:
    """Raise :class:`RedispatchHazard` when resuming ``entries`` could re-dispatch a child."""
    hazards = redispatch_hazards(entries)
    if hazards:
        raise RedispatchHazard(
            "forked prefix would re-dispatch: " + ", ".join(f"{u.bare_name}:{u.tool_use_id}" for u in hazards)
        )


# ---------------------------------------------------------------------------------------------
# Stub-entry writer
# ---------------------------------------------------------------------------------------------

#: Envelope keys copied from the last assistant entry, in the CLI's own order.
_ENVELOPE_KEYS = ("userType", "entrypoint", "cwd")
_TRAILING_KEYS = ("version", "gitBranch")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def build_stub_entry(
    entries: Sequence[Mapping[str, Any]],
    results: Sequence[tuple[str, str]],
    *,
    session_id: str | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """One CLI-shaped ``user`` entry answering ``results`` = [(tool_use_id, text), ...].

    Same shape as a CLI ``tool_result`` entry (verified against 2.1.337): ``parentUuid`` is the last
    assistant entry, the envelope (cwd/entrypoint/version/gitBranch/userType) is copied from it,
    ``promptId`` from the latest prompt entry. CLI-internal UI fields (``toolUseResult``,
    ``sourceToolAssistantUUID``, permission bookkeeping) are omitted, as in the verified experiment.
    """
    if not results:
        raise ValueError("build_stub_entry needs at least one (tool_use_id, text) pair")
    assistants = [e for e in entries if e.get("type") == "assistant"]
    if not assistants:
        raise ForkError("transcript has no assistant entry to attach a stub to")
    last = assistants[-1]
    prompt_id = next((e.get("promptId") for e in reversed(entries) if e.get("promptId")), None)
    entry: dict[str, Any] = {"parentUuid": last["uuid"], "isSidechain": False}
    if prompt_id:
        entry["promptId"] = prompt_id
    entry["type"] = "user"
    entry["message"] = {
        "role": "user",
        "content": [{"tool_use_id": tid, "type": "tool_result", "content": body} for tid, body in results],
    }
    entry["uuid"] = str(uuid_mod.uuid4())
    entry["timestamp"] = timestamp or _utc_now()
    for key in _ENVELOPE_KEYS:
        if last.get(key) is not None:
            entry[key] = last[key]
    entry["sessionId"] = session_id or last.get("sessionId")
    for key in _TRAILING_KEYS:
        if last.get(key) is not None:
            entry[key] = last[key]
    return entry


def append_stub_tool_results(
    path: str | os.PathLike[str],
    stub_text: Callable[[ToolUseRef], str] | Mapping[str, str],
    *,
    session_id: str | None = None,
) -> tuple[dict[str, Any] | None, list[ToolUseRef]]:
    """Answer every dangling ``tool_use`` in the transcript at ``path`` with one appended stub entry.

    ``stub_text`` maps a dangling call (or its ``tool_use_id``) to its stub body. Returns
    ``(entry, calls)``; ``(None, [])`` when nothing dangles (the file is untouched).
    """
    p = Path(path)
    entries = read_chain_entries(p)
    calls = dangling_tool_uses(entries)
    if not calls:
        return None, []
    if isinstance(stub_text, Mapping):
        missing = [c.tool_use_id for c in calls if c.tool_use_id not in stub_text]
        if missing:
            raise ForkError(f"no stub text for dangling tool_use ids {missing}")
        texts = [(c.tool_use_id, stub_text[c.tool_use_id]) for c in calls]
    else:
        texts = [(c.tool_use_id, stub_text(c)) for c in calls]
    entry = build_stub_entry(entries, texts, session_id=session_id)
    raw = p.read_bytes()
    with p.open("ab") as fh:
        if raw and not raw.endswith(b"\n"):
            fh.write(b"\n")
        fh.write((json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8"))
    return entry, calls


# ---------------------------------------------------------------------------------------------
# Offline CLI fork with an explicit config dir
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class OfflineFork:
    session_id: str
    path: Path
    source_session_id: str
    up_to_message_id: str | None


def _config_home(config_dir: str | os.PathLike[str] | None) -> Path:
    if config_dir is not None:
        return Path(unicodedata.normalize("NFC", os.fspath(config_dir)))
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(unicodedata.normalize("NFC", env)) if env else Path.home() / ".claude"


def locate_session_file(
    session_id: str,
    *,
    directory: str | os.PathLike[str] | None = None,
    config_dir: str | os.PathLike[str] | None = None,
) -> Path:
    """The CLI JSONL for ``session_id``: the project dir for ``directory`` first, then any project.

    ``config_dir=None`` resolves the way the CLI does (``CLAUDE_CONFIG_DIR``, else ``~/.claude``);
    the environment is only read.
    """
    from claude_agent_sdk._internal.sessions import _canonicalize_path, _sanitize_path

    projects = _config_home(config_dir) / "projects"
    name = f"{session_id}.jsonl"
    if directory is not None:
        candidate = projects / _sanitize_path(_canonicalize_path(os.fspath(directory))) / name
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    for candidate in sorted(projects.glob(f"*/{name}")):
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    raise FileNotFoundError(f"session {session_id} not found under {projects}")


def offline_fork(
    session_id: str,
    *,
    directory: str | os.PathLike[str] | None = None,
    up_to_message_id: str | None = None,
    config_dir: str | os.PathLike[str] | None = None,
    title: str | None = None,
) -> OfflineFork:
    """Fork a CLI session file without a process (``claude_agent_sdk.fork_session`` semantics).

    With ``config_dir=None`` this is the SDK's public ``fork_session``. With an explicit
    ``config_dir`` it applies the SDK's own fork transform to the file under that dir — the public
    function cannot be pointed at a config dir without mutating ``os.environ``.
    """
    import claude_agent_sdk

    if config_dir is None:
        result = claude_agent_sdk.fork_session(
            session_id,
            directory=None if directory is None else os.fspath(directory),
            up_to_message_id=up_to_message_id,
            title=title,
        )
        path = locate_session_file(result.session_id, directory=directory)
        _register_with_provider_ledger(result.session_id, session_id)
        return OfflineFork(result.session_id, path, session_id, up_to_message_id)

    from claude_agent_sdk._internal.session_mutations import (
        LITE_READ_BUF_SIZE,
        _build_fork_lines,
        _extract_first_prompt_from_head,
        _extract_last_json_string_field,
        _parse_fork_transcript,
        _validate_uuid,
    )

    if not _validate_uuid(session_id):
        raise ValueError(f"Invalid session_id: {session_id}")
    if up_to_message_id and not _validate_uuid(up_to_message_id):
        raise ValueError(f"Invalid up_to_message_id: {up_to_message_id}")
    source = locate_session_file(session_id, directory=directory, config_dir=config_dir)
    content = source.read_bytes()
    if not content:
        raise ValueError(f"Session {session_id} has no messages to fork")
    transcript, replacements = _parse_fork_transcript(content, session_id)

    def derive_title() -> str | None:  # the SDK's own precedence (session_mutations.fork_session)
        head = content[:LITE_READ_BUF_SIZE].decode("utf-8", errors="replace")
        tail = content[max(0, len(content) - LITE_READ_BUF_SIZE) :].decode("utf-8", errors="replace")
        return (
            _extract_last_json_string_field(tail, "customTitle")
            or _extract_last_json_string_field(head, "customTitle")
            or _extract_last_json_string_field(tail, "aiTitle")
            or _extract_last_json_string_field(head, "aiTitle")
            or _extract_first_prompt_from_head(head)
            or None
        )

    fork_id, lines = _build_fork_lines(transcript, replacements, session_id, up_to_message_id, title, derive_title)
    fork_path = source.parent / f"{fork_id}.jsonl"
    fd = os.open(fork_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, ("\n".join(lines) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    _register_with_provider_ledger(fork_id, session_id)
    return OfflineFork(fork_id, fork_path, session_id, up_to_message_id)


def _register_with_provider_ledger(fork_session_id: str, parent_session_id: str) -> None:
    """Seed the provider's SDK-session ledger so the fork's first resume is a KNOWN session.

    Without it that resume is priced from usage and skips the system-prompt snapshot check; a
    forked session's cumulative cost restarts at zero (verified on CLI 2.1.337).

    X1: through the provider contract (``ProviderClient.register_forked_session``) of the configured
    worker provider, never a concrete provider module.
    """
    from scigent.model.providers.registry import worker_provider

    worker_provider().register_forked_session(fork_session_id, parent_session_id)


@dataclass(frozen=True)
class CliFork:
    """A forked CLI transcript, stubbed and checked."""

    mode: str
    session_id: str
    path: Path
    source_session_id: str
    up_to_message_id: str | None
    stub_entry_uuid: str | None
    stubbed_calls: tuple[ToolUseRef, ...]


def fork_cli_session(
    mode: str,
    source_session_id: str,
    *,
    directory: str | os.PathLike[str] | None = None,
    up_to_message_id: str | None = None,
    config_dir: str | os.PathLike[str] | None = None,
    parent_label: str | None = None,
    stub_overrides: Mapping[str, str] | None = None,
    title: str | None = None,
) -> CliFork:
    """Offline-fork ``source_session_id`` under ``mode``, stub every dangling call, then verify.

    ``stub_overrides`` maps ``tool_use_id`` -> stub body for calls whose stub the CALLER authors
    (required for ``delegation``: the coordinator stub). Every other dangling call gets this
    module's :func:`default_stub_text`. On any failure the fork file is removed.
    """
    policy = _policy(mode)
    if not policy.offline_cli_fork:
        raise ValueError(f"fork mode {mode!r} is in-process (built-in fork subagent); it is not an offline fork")
    overrides = dict(stub_overrides or {})
    if policy.stub_text_from_caller and not overrides:
        raise ValueError(f"fork mode {mode!r} requires stub_overrides for the cut tool_use (caller-authored stub)")
    label = parent_label or source_session_id
    fork = offline_fork(
        source_session_id, directory=directory, up_to_message_id=up_to_message_id, config_dir=config_dir, title=title
    )
    try:
        dangling_ids = {c.tool_use_id for c in dangling_tool_uses(read_chain_entries(fork.path))}
        unknown = sorted(set(overrides) - dangling_ids)
        if unknown:
            raise ForkError(f"stub_overrides name tool_use ids that do not dangle at the cut: {unknown}")
        entry, calls = append_stub_tool_results(
            fork.path,
            lambda c: overrides.get(c.tool_use_id) or default_stub_text(mode, c, parent_label=label),
            session_id=fork.session_id,
        )
        final = read_chain_entries(fork.path)
        assert_no_redispatch(final)
        still = dangling_tool_uses(final)
        if still:
            raise ForkError(f"fork left dangling tool_use ids {[c.tool_use_id for c in still]}")
    except BaseException:
        fork.path.unlink(missing_ok=True)
        raise
    return CliFork(
        mode=mode,
        session_id=fork.session_id,
        path=fork.path,
        source_session_id=source_session_id,
        up_to_message_id=up_to_message_id,
        stub_entry_uuid=None if entry is None else str(entry["uuid"]),
        stubbed_calls=tuple(calls),
    )


# ---------------------------------------------------------------------------------------------
# Scigent-side complex-state policy and session-row fork
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ComplexStateInputs:
    """The source session's complex state at fork time (``StateDB.fork_state_inputs``).

    ``children``: ``spawn_kind='delegate'`` rows ``{id, status}`` (a child parked on
    ``awaiting_background`` is the source's background job).
    """

    children: Sequence[Mapping[str, Any]] = ()


_BACKGROUND_STATUSES = frozenset({"awaiting_background"})


def plan_fork_state(mode: str, inputs: ComplexStateInputs, *, source_session_id: str) -> dict[str, Any]:
    """The JSON ``fork_state`` a fork row records under ``mode``'s policy. Pure; never copies.

    Children/delegations/background jobs become stub references to the source (the fork gets NO
    child rows, so nothing can be resumed or re-dispatched from it).

    Readers of a stored ``fork_state`` must ignore unknown keys: rows written before LEDGER_ONLY.md
    also carry ``memo_ref`` / ``brief_ref`` / ``dropped``, which mean nothing now.
    """
    policy = _policy(mode)
    if not policy.creates_session_row:
        raise ValueError(f"fork mode {mode!r} does not create a sessions row")
    stubs: list[dict[str, Any]] = []
    for child in inputs.children:
        status = child.get("status")
        is_bg = status in _BACKGROUND_STATUSES
        if (policy.background_jobs if is_bg else policy.children) != "stub":
            continue
        stubs.append(
            {
                "kind": "background_job" if is_bg else "delegation",
                "child_session_id": str(child["id"]),
                "status_at_fork": status,
                "lives_in_session_id": source_session_id,
            }
        )
    return {
        "v": FORK_STATE_VERSION,
        "mode": mode,
        "source_session_id": source_session_id,
        "child_stubs": stubs,
    }


def _require_enabled() -> None:
    if not fork_primitive_enabled():
        raise ForkPrimitiveDisabled(f"the fork primitive is off (set {FORK_PRIMITIVE_ENV}=1)")


def branch_session(
    db: StateDB,
    source_session_id: str,
    *,
    message_watermark: int | None,
    forked_at_message_uuid: str | None = None,
    directory: str | os.PathLike[str] | None = None,
    config_dir: str | os.PathLike[str] | None = None,
    user_initiated: bool = False,
) -> str:
    """User fork (``branch``) of ``source_session_id`` at a message. Returns the new session id.

    ``user_initiated=True`` marks a fork the user explicitly invoked (a UI action such as the
    session ledger's "Fork from here"); it bypasses the ``SCIGENT_FORK_PRIMITIVE`` kill switch,
    which still governs every other caller. Every other refusal (unknown or delegate source) holds.

    ``message_watermark`` cuts the scigent transcript (``messages.id`` inclusive; None = whole).
    ``forked_at_message_uuid`` is the matching CLI transcript uuid; when given and the source has a
    worker CLI session, that transcript is offline-forked and stubbed too, and the new row links to
    it. Without it the new row has no CLI session and reseeds from its cloned transcript; that clone
    still holds the parent's raw delegation results, so the children/background jobs started at or
    before the cut (``fork_state['child_stubs']``) are represented by :func:`fork_children_notice`,
    which the fork agent's load/compaction path re-injects (never persisted). The per-call stubs
    are applied only on the CLI path. The uuid must name the LAST CLI entry of the cut turn
    (SESSION_LEDGER.md section 7, question 3): the scigent cut is the end of the anchor turn.

    A code session's fork keeps working where the source is: the new row copies the source's
    ``active_dir`` (its current directory, not its creation directory) and ``write_root``, by
    ``StateDB.create_session``'s child inheritance (the one home of that rule).
    """
    if not user_initiated:
        _require_enabled()
    row = db.get_session(source_session_id)
    if row is None:
        raise ForkError(f"unknown session {source_session_id}")
    if row.get("spawn_kind") == "delegate":
        raise ForkError(f"session {source_session_id} is a delegated worker; it cannot be branched")
    inputs = (
        db.fork_state_inputs(source_session_id)
        if message_watermark is None
        else db.fork_state_inputs(source_session_id, as_of_message_id=message_watermark)
    )
    fork_state = plan_fork_state("branch", inputs, source_session_id=source_session_id)
    cli: CliFork | None = None
    worker_sid = row.get("worker_sdk_session_id")
    if forked_at_message_uuid is not None and worker_sid:
        cli = fork_cli_session(
            "branch",
            str(worker_sid),
            directory=directory,
            up_to_message_id=forked_at_message_uuid,
            config_dir=config_dir,
            parent_label=source_session_id,
        )
        fork_state["cli_stubbed_tool_use_ids"] = [c.tool_use_id for c in cli.stubbed_calls]
    try:
        return db.create_fork_session(
            source_session_id,
            fork_mode="branch",
            forked_at_message_uuid=forked_at_message_uuid,
            message_watermark=message_watermark,
            worker_sdk_session_id=None if cli is None else cli.session_id,
            fork_state=fork_state,
            active_agent_id=str(row.get("active_agent_id") or "scigent_host"),
        )
    except BaseException:
        if cli is not None:
            cli.path.unlink(missing_ok=True)
        raise


def recover_session(
    db: StateDB,
    session_id: str,
    *,
    up_to_message_id: str,
    directory: str | os.PathLike[str] | None = None,
    config_dir: str | os.PathLike[str] | None = None,
) -> CliFork:
    """``recovery`` fork: relink ``session_id``'s worker CLI session to a fork cut at the last
    consistent message. Same scigent row; only the live link changes, by
    compare-and-swap, so a concurrent relink loses cleanly and its fork file is removed."""
    _require_enabled()
    row = db.get_session(session_id)
    if row is None:
        raise ForkError(f"unknown session {session_id}")
    old = row.get("worker_sdk_session_id")
    if not old:
        raise ForkError(f"session {session_id} has no worker CLI session to recover")
    cli = fork_cli_session(
        "recovery",
        str(old),
        directory=directory,
        up_to_message_id=up_to_message_id,
        config_dir=config_dir,
        parent_label=session_id,
    )
    try:
        relinked = db.relink_worker_session_for_recovery(
            session_id, expected_sdk_session_id=str(old), new_sdk_session_id=cli.session_id
        )
    except BaseException:
        cli.path.unlink(missing_ok=True)
        raise
    if not relinked:
        cli.path.unlink(missing_ok=True)
        raise ForkError(f"session {session_id}'s worker link changed during recovery; not relinked")
    return cli

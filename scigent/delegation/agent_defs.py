"""Persona → Claude Code ``AgentDefinition`` compiler (plan §3.2.3 / §3.2.7 / task 4.2, workstream E).

Pinned by ``scigent/delegation/WAVE2_INTERFACES.md`` (§5.E, §6). Pure data compilation: nothing
here spawns a process, writes a row, or runs a turn, and nothing is reachable with every wave-2 flag
off (callers are the fan-out supervisor, the spawn-path fan-out branch and the Q-11 host options).

The child system prompt has ONE assembly seam: ``scigent.kernel.prompt_assembly.compose_system_prompt``
(extracted by workstream E from ``ScigentAgent._build_system_prompt``, which then calls it). This
module never re-authors a layer; it only feeds that seam and packages the result. Structural test
(A15, workstream E): for every delegatable persona and the ad-hoc ``delegate_worker``,
``build_agent_definition(..., brief=BriefContext(prompt_inputs=prompt_inputs_from_agent(child)))
.prompt == child._build_system_prompt()`` byte for byte.

Two shapes:

* **Per-brief** (process B; ``brief`` given): one agent type per brief, named
  ``agent_type_name(persona, brief_id)``. The prompt is the FULL legacy child prompt including the
  L10 runtime tail (child session id), so it is byte-identical to the legacy child.
* **Per-persona** (Q-11 in-host single delegate; ``brief=None``): registered on the HOST client at
  connect time, before any child exists. The prompt is the static part only (L1-L9, snapshot at host
  spawn); the per-child L10 tail travels in the dispatched prompt via
  :func:`render_child_runtime_block` (allowed varying layer in the A15 test: ``L10``).

Also the ONE home of the child brief prefix (moved from ``spawn.py`` ``_run_one_brief`` inline text
to ``delegation/prompts/child_brief_prefix.md``); legacy ``system_prompt_extras`` and fan-out briefs
both go through :func:`compose_child_brief`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:  # pragma: no cover - typing only
    from scigent.config import ScigentConfig
    from scigent.kernel.prompt_assembly import ComposedSystemPrompt, PromptLayerInputs

__all__ = [
    "AGENT_TYPE_PREFIX",
    "CHILD_BRIEF_PREFIX_FILE",
    "MCP_TOOL_PREFIX",
    "AgentDefinitionSpec",
    "BriefContext",
    "agent_type_name",
    "build_agent_definition",
    "compose_child_brief",
    "definition_tool_names",
    "host_agent_definitions",
    "persona_builtin_tools",
    "prompt_inputs_for_persona",
    "prompt_inputs_from_agent",
    "render_child_runtime_block",
]

logger = logging.getLogger(__name__)

CHILD_BRIEF_PREFIX_FILE = Path(__file__).resolve().parent / "prompts" / "child_brief_prefix.md"

#: Agent type names must be valid CLI agent names: ``[a-z0-9_-]``, <= 64 chars.
AGENT_TYPE_PREFIX = "scigent-"
_AGENT_TYPE_MAX = 64
_AGENT_TYPE_BAD = re.compile(r"[^a-z0-9_-]+")

#: The name the CLI gives a tool of the in-process ``scigent_tools`` server
#: (``f"mcp__{bio_tools.mcp_server.SERVER_NAME}__"``; structurally tested against SERVER_NAME).
MCP_SERVER_NAME = "scigent_tools"
MCP_TOOL_PREFIX = f"mcp__{MCP_SERVER_NAME}__"

#: The reserved ad-hoc worker id (``spawn._resolve_child_scope``'s persona-less path).
ADHOC_AGENT_ID = "delegate_worker"

#: Claude Code tools a definition may never carry (S1c / S5: children cannot recurse or message).
_FORBIDDEN_BUILTINS = frozenset({"Agent", "Task", "SendMessage", "TaskStop"})

_PLACEHOLDER = "{{parent_session_id}}"


@dataclass(frozen=True)
class BriefContext:
    """What a per-brief definition needs beyond the persona manifest."""

    brief_id: str
    child_session_id: str
    #: The composed layer inputs of THIS child (L4 user md, memory snapshot, skills, L7, L8 extras
    #: incl. :func:`compose_child_brief`, L10 session id). Built by :func:`prompt_inputs_from_agent`.
    prompt_inputs: PromptLayerInputs
    model: str | None = None
    effort: str | None = None
    max_turns: int | None = None  # clamped iteration budget ([8, max_delegate_iterations])


@dataclass(frozen=True)
class AgentDefinitionSpec:
    """A JSON-serializable mirror of ``claude_agent_sdk.AgentDefinition`` (it rides ``initialize``).

    Kept as our own frozen type so fingerprints and tests do not depend on SDK dataclass identity.
    """

    name: str
    description: str
    prompt: str
    tools: tuple[str, ...]  # builtin + ``mcp__scigent_tools__<name>`` tool names for this child
    model: str | None = None
    effort: str | None = None
    max_turns: int | None = None
    permission_mode: str | None = None
    #: Names of top-level ``mcp_servers`` the child may use (S1: in-process server INSTANCES cannot
    #: travel inside an AgentDefinition; only names of B's top-level servers).
    mcp_servers: tuple[str, ...] = ()
    #: Structural digest (name, tools, model, effort, max_turns) for the live-host fingerprint; the
    #: prompt body is deliberately excluded (Q-11: snapshot at host spawn, see WAVE2 doc §Q-11).
    structural_digest: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_sdk(self) -> Any:
        """``claude_agent_sdk.AgentDefinition(...)`` for ``ClaudeAgentOptions.agents``."""
        from claude_agent_sdk import AgentDefinition

        return AgentDefinition(
            description=self.description,
            prompt=self.prompt,
            tools=list(self.tools),
            model=self.model,
            mcpServers=list(self.mcp_servers) or None,
            maxTurns=self.max_turns,
            effort=self.effort,  # type: ignore[arg-type]
            permissionMode=self.permission_mode,  # type: ignore[arg-type]
        )


def _structural_digest(
    *, name: str, tools: Sequence[str], model: str | None, effort: str | None, max_turns: int | None
) -> str:
    payload = json.dumps(
        {"name": name, "tools": sorted(tools), "model": model, "effort": effort, "max_turns": max_turns},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def agent_type_name(persona: str, brief_id: str | None = None) -> str:
    """``scigent-<persona>`` (per-persona) or ``scigent-<persona>-<brief_id>`` (per-brief); sanitized
    and length-capped deterministically. ``persona == ""`` means the ad-hoc ``delegate_worker``."""
    raw = f"{AGENT_TYPE_PREFIX}{persona or ADHOC_AGENT_ID}"
    if brief_id:
        raw = f"{raw}-{brief_id}"
    name = _AGENT_TYPE_BAD.sub("-", raw.lower()).strip("-")
    if len(name) > _AGENT_TYPE_MAX:
        # Deterministic and collision-resistant: keep a readable head, append a digest of the raw id.
        tail = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
        name = f"{name[: _AGENT_TYPE_MAX - len(tail) - 1].rstrip('-')}-{tail}"
    return name


def compose_child_brief(parent_session_id: str, *, advisory: str | None = None) -> str:
    """The child brief prefix (L8 ``system_prompt_extras``) from ``prompts/child_brief_prefix.md``.

    Byte-identical to today's inline text in ``spawn._run_one_brief`` for the same inputs (test).
    Workstream D switches ``spawn.py`` to call this.
    """
    template = CHILD_BRIEF_PREFIX_FILE.read_text(encoding="utf-8").strip()
    if template.count(_PLACEHOLDER) != 1:
        raise ValueError(f"{CHILD_BRIEF_PREFIX_FILE.name} must contain exactly one {_PLACEHOLDER} placeholder")
    brief = template.replace(_PLACEHOLDER, parent_session_id)
    if advisory:
        brief = f"{brief}\n\n{advisory}"
    return brief


def prompt_inputs_from_agent(agent: Any) -> PromptLayerInputs:
    """The layer inputs of a constructed (not run) ``ScigentAgent`` — the same values its own
    ``_build_system_prompt`` feeds ``compose_system_prompt``. Used for per-brief definitions."""
    return agent.prompt_layer_inputs()


def _child_manifest(manifest: Any) -> Any:
    """The manifest a legacy delegated child runs under (bounded persona / synthetic ad-hoc)."""
    from scigent.delegation.spawn import _adhoc_child_manifest, _bounded_persona_manifest

    if manifest is None:
        return _adhoc_child_manifest([])
    child = _bounded_persona_manifest(manifest)
    # Unit passthrough: the child composes the persona's shared ``prompt_units`` at the same seam
    # (``prompt_assembly.compose_identity``) as a root session of that persona, so the bounded copy
    # must carry them unchanged whatever else it narrows.
    units = list(getattr(manifest, "prompt_units", None) or ())
    if list(getattr(child, "prompt_units", None) or ()) != units:
        child = child.model_copy(update={"prompt_units": units})
    return child


def prompt_inputs_for_persona(
    manifest: Any,
    *,
    config: ScigentConfig,
    host_session_id: str,
    user_id_int: int | None,
    project_id: str | None,
    state_db: Any = None,
    access: Any = None,
    user_id: str | None = None,
    tool_names: Iterable[str] | None = None,
    advisory: str | None = None,
) -> PromptLayerInputs:
    """Layer inputs for a per-persona definition registered on the host (Q-11), with no child row
    yet: memory snapshot / L4 / skills as of the host process spawn; L10 left to
    :func:`render_child_runtime_block`.

    The same gatherer the kernel uses (``prompt_assembly.gather_prompt_layer_inputs``), fed what
    ``spawn._run_one_brief`` would build the child from: the bounded persona manifest (or the
    synthetic ad-hoc manifest for ``manifest=None``), the host's owner partition (a delegated child
    inherits its parent's user/project, SOFT-2818), the persona's resolved tool names and the
    availability advisory in the brief prefix. ``session_id`` is ``""``: L10 is not part of a
    per-persona prompt.

    Additive keywords (wave-2 E): ``state_db`` (default: the process StateDB), ``access`` (default:
    resolved from ``config``), ``user_id`` (owner NAME; default: resolved from the host row),
    ``tool_names`` / ``advisory`` (default: ``spawn._resolve_child_scope`` for the persona).
    """
    from scigent.kernel import agent as kernel_agent
    from scigent.kernel import prompt_assembly
    from scigent.memory.snapshot import build_snapshot
    from scigent.profile.role import resolve_access_context
    from scigent.skills.scope import SkillScope, UnscopedPolicy

    if state_db is None:
        from scigent.state.db import get_state_db

        state_db = get_state_db(config)
    if access is None:
        access = resolve_access_context(config)
    if user_id is None or project_id is None:
        identity = state_db.get_session_identity(host_session_id)
        if identity is None:
            raise RuntimeError(f"agent_defs: host session not found: {host_session_id!r} — cannot resolve the owner")
        user_id = user_id if user_id is not None else identity["user_id"]
        project_id = project_id if project_id is not None else identity["project_id"]

    child_manifest = _child_manifest(manifest)
    agent_id = manifest.name if manifest is not None else ADHOC_AGENT_ID
    if tool_names is None:
        tool_names, scope_advisory = _persona_scope(manifest, config=config)
        advisory = advisory if advisory is not None else scope_advisory

    skill_embed = tuple(child_manifest.skill_embed)
    snapshot = build_snapshot(
        persona=child_manifest.name,
        config=config,
        user_id=user_id,
        project_id=project_id,
        state_db=state_db,
    )
    return prompt_assembly.gather_prompt_layer_inputs(
        config=config,
        state_db=state_db,
        user_id_int=user_id_int,
        active_agent_id=agent_id,
        manifest=child_manifest,
        snapshot=snapshot,
        skill_index_factory=lambda: kernel_agent.get_skills_index(config, user_id=user_id, project_id=project_id),
        skill_scope=SkillScope(access=access, manifest=child_manifest, unscoped=UnscopedPolicy.DENY),
        skill_embed=skill_embed,
        embedded_skill_names=frozenset(skill_embed),
        advertised_tool_names=tuple(tool_names),
        access=access,
        system_prompt_extras=compose_child_brief(host_session_id, advisory=advisory),
        session_id="",
        role=access.role,
    )


def _persona_scope(
    manifest: Any, *, config: Any, parent_tools: Sequence[Any] = ()
) -> tuple[tuple[str, ...], str | None]:
    """(scoped ToolSpec names, availability advisory) exactly as ``_resolve_child_scope`` resolves them."""
    from scigent.delegation.spawn import _resolve_child_scope

    scope = _resolve_child_scope(
        persona=manifest.name if manifest is not None else "",
        tool_allowlist="",
        parent_tools=list(parent_tools),
        config=config,
    )
    if "error" in scope:
        raise ValueError(f"agent_defs: persona cannot be delegated: {scope['error']!r}")
    return tuple(t.name for t in scope["child_tools"]), scope["child_advisory"]


def _capability(manifest: Any) -> Any:
    from scigent.agents.capability_policy import resolve_capability

    return resolve_capability(_child_manifest(manifest))


def persona_builtin_tools(manifest: Any, *, config: ScigentConfig) -> tuple[str, ...]:
    """The persona's builtin Claude Code tools after ``_resolve_child_scope`` /
    ``_bounded_persona_manifest`` / capability derivation (``claude_code._build_worker_options``).
    Never contains ``Agent``. Feeds S1c: B's session ``tools`` = {Agent} ∪ union of these."""
    del config  # the capability profile is config-independent today; kept for the pinned signature
    return tuple(sorted(set(_capability(manifest).builtins) - _FORBIDDEN_BUILTINS))


def definition_tool_names(
    *, builtins: Iterable[str], scigent_tool_names: Iterable[str], meta: bool, expand: bool = True
) -> tuple[str, ...]:
    """A child's full definition tool list: builtins + ``mcp__scigent_tools__*`` names.

    ``scigent_tool_names`` are the child's scoped ToolSpec names; ``meta`` adds ``find_tools`` /
    ``request_tool`` (the claude_code worker wires them only when the capability grants the meta
    pair); ``expand`` adds the internal ``expand_tool_result`` wire. Additive (wave-2 E).
    """
    from scigent.agents.capability_policy import META_TOOL_NAMES
    from scigent.tool_cache import TOOL_NAME as expand_tool_name

    names = set(scigent_tool_names)
    if meta:
        names |= set(META_TOOL_NAMES)
    if expand:
        names.add(expand_tool_name)
    return tuple(sorted(set(builtins))) + tuple(f"{MCP_TOOL_PREFIX}{n}" for n in sorted(names))


def _check_tools(tools: Sequence[str], *, delegation_granted: Iterable[str] = ()) -> None:
    from scigent.delegation.spawn import _HOST_ONLY_TOOLS, _NO_CHILD_TOOLS

    # X3: a delegation tool may appear only when the spawn path granted it to a child holding a depth
    # budget (``spawn._with_delegation_grant``, passed as ``delegation_granted``); the gate re-checks
    # every call. CLI dispatch builtins and host-only tools never may.
    refused = (_NO_CHILD_TOOLS - set(delegation_granted)) | set(_HOST_ONLY_TOOLS)
    forbidden_mcp = {f"{MCP_TOOL_PREFIX}{n}" for n in refused}
    bad = sorted(t for t in tools if t in _FORBIDDEN_BUILTINS or t in forbidden_mcp)
    if bad:
        raise ValueError(f"agent definition tools may not include delegation/host-only tools: {bad}")


def _definition_model(manifest: Any, override: str | None) -> str | None:
    """Explicit override, else the persona's declared model; ``None`` (inherit) for the ad-hoc worker.

    Mirrors ``_run_one_brief``: a persona child runs on ``manifest.model``; the ad-hoc manifest's
    ``model=""`` keeps the worker default. The id goes through the CLI's one model rule
    (``claude_code._cli_model``): a requested ``[1m]`` passes through where the model has the 1M
    window (never Haiku); any other bracketed suffix is dropped.
    """
    from scigent.model.providers.claude_code import _cli_model

    model = override or (getattr(manifest, "model", None) if manifest is not None else None) or None
    return (_cli_model(model) or None) if model else None


def _definition_max_turns(requested: int | None, *, config: Any) -> int:
    from scigent.delegation.spawn import _CHILD_ITERATION_FLOOR

    ceiling = int(config.max_delegate_iterations)
    if requested is None:
        return ceiling
    return max(_CHILD_ITERATION_FLOOR, min(int(requested), ceiling))


_ADHOC_DESCRIPTION = "Ad-hoc delegated scigent worker: runs one brief with a parent-scoped tool set."


def build_agent_definition(
    manifest: Any,
    *,
    role: Literal["delegate"] = "delegate",
    brief: BriefContext | None,
    config: ScigentConfig,
    tools: Sequence[str],
    prompt: ComposedSystemPrompt | None = None,
    delegation_granted: Iterable[str] = (),
) -> AgentDefinitionSpec:
    """Compile one persona (``manifest``; ``None`` = ad-hoc ``delegate_worker``) to a definition.

    ``tools``: the child's full tool-name list (builtins from :func:`persona_builtin_tools` plus
    ``mcp__scigent_tools__*`` names of its scoped ToolSpecs); never ``Agent``/``delegate_*``/host-only.
    ``prompt``: an already composed prompt (tests / callers that composed it); else composed here from
    ``brief.prompt_inputs`` (per-brief) or :func:`prompt_inputs_for_persona` (``brief=None``).

    Per-brief: ``prompt`` = the FULL composed prompt (L1–L10, the child's own session id in L10) —
    byte-identical to the legacy child's ``_build_system_prompt()``. Per-persona: the static L1–L9
    only; the L10 tail rides the dispatched prompt (:func:`render_child_runtime_block`).
    ``permission_mode`` is ``"default"`` (as the legacy worker: the gate is consulted, never
    auto-accept). ``max_turns`` is the brief's budget clamped to ``[8, max_delegate_iterations]``.
    """
    from scigent.kernel import prompt_assembly

    if role != "delegate":
        raise ValueError(f"unsupported agent definition role {role!r}")
    tools = tuple(tools)
    _check_tools(tools, delegation_granted=delegation_granted)
    persona = manifest.name if manifest is not None else ""
    if prompt is None:
        if brief is not None:
            prompt = prompt_assembly.compose_system_prompt(brief.prompt_inputs)
        else:
            raise ValueError(
                "a per-persona definition needs a composed prompt: pass "
                "prompt=compose_system_prompt(prompt_inputs_for_persona(...)) (see host_agent_definitions)"
            )
    prompt_text = prompt.full if brief is not None else prompt.static
    name = agent_type_name(persona, brief.brief_id if brief is not None else None)
    model = _definition_model(manifest, brief.model if brief is not None else None)
    effort = brief.effort if brief is not None else None
    max_turns = _definition_max_turns(brief.max_turns if brief is not None else None, config=config)
    mcp_servers = (MCP_SERVER_NAME,) if any(t.startswith(MCP_TOOL_PREFIX) for t in tools) else ()
    description = (getattr(manifest, "description", "") or "") if manifest is not None else _ADHOC_DESCRIPTION
    extra: dict[str, Any] = {"persona": persona or ADHOC_AGENT_ID, "role": role}
    if brief is not None:
        extra.update(brief_id=brief.brief_id, child_session_id=brief.child_session_id)
    return AgentDefinitionSpec(
        name=name,
        description=description or _ADHOC_DESCRIPTION,
        prompt=prompt_text,
        tools=tools,
        model=model,
        effort=effort,
        max_turns=max_turns,
        permission_mode="default",
        mcp_servers=mcp_servers,
        structural_digest=_structural_digest(name=name, tools=tools, model=model, effort=effort, max_turns=max_turns),
        extra=extra,
    )


def host_agent_definitions(
    *,
    config: ScigentConfig,
    host_session_id: str,
    user_id_int: int | None,
    project_id: str | None,
    access: Any,
    state_db: Any = None,
    user_id: str | None = None,
    parent_tools: Sequence[Any] = (),
) -> dict[str, AgentDefinitionSpec]:
    """Q-11: one per-persona definition per visible delegatable specialist, plus ``delegate_worker``.

    Keyed by the definition name (``scigent-<persona>``). Prompts are the static L1–L9 snapshot at
    host spawn; the fingerprint uses only ``structural_digest`` (§6.3). ``parent_tools`` (additive)
    are the host's advertised ToolSpecs, from which the ad-hoc worker's MCP tools are derived exactly
    as ``_resolve_child_scope``'s persona-less path does (empty → builtins only).
    """
    from scigent.agents.registry import get_agents_registry
    from scigent.kernel import prompt_assembly
    from scigent.skills.exposure import visible_agents

    out: dict[str, AgentDefinitionSpec] = {}
    manifests: list[Any] = list(visible_agents(get_agents_registry().delegatable_specialists(), ctx=access))
    manifests.append(None)
    for manifest in manifests:
        try:
            scoped, advisory = _persona_scope(
                manifest, config=config, parent_tools=parent_tools if manifest is None else ()
            )
        except ValueError:
            # The legacy rail would refuse this persona too (e.g. every scoped tool gated out by
            # missing credentials): register no definition rather than fail the host spawn.
            logger.warning(
                "Q-11: persona %r not delegatable here; no agent definition", getattr(manifest, "name", ADHOC_AGENT_ID)
            )
            continue
        inputs = prompt_inputs_for_persona(
            manifest,
            config=config,
            host_session_id=host_session_id,
            user_id_int=user_id_int,
            project_id=project_id,
            state_db=state_db,
            access=access,
            user_id=user_id,
            tool_names=scoped,
            advisory=advisory,
        )
        capability = _capability(manifest)
        tools = definition_tool_names(
            builtins=persona_builtin_tools(manifest, config=config),
            scigent_tool_names=scoped,
            meta=bool(capability.meta),
        )
        spec = build_agent_definition(
            manifest,
            brief=None,
            config=config,
            tools=tools,
            prompt=prompt_assembly.compose_system_prompt(inputs),
        )
        out[spec.name] = spec
    return out


def render_child_runtime_block(
    *,
    child_session_id: str,
    persona: str,
    role: str = "delegate",
    config: ScigentConfig | None = None,
) -> str:
    """The L10 runtime tail for a per-persona (in-host) child, rendered by the SAME function
    ``compose_system_prompt`` uses for L10, and prefixed to the dispatched prompt.

    ``role`` is the definition role (only ``"delegate"``); the L10 ``role:`` field is the ACCESS role,
    exactly as in the legacy child's L10. ``config`` (additive) defaults to ``ScigentConfig.from_env``.
    """
    from scigent.agents.registry import get_agents_registry
    from scigent.discovery_metadata import render_capability_status
    from scigent.kernel import prompt_assembly
    from scigent.profile.role import resolve_access_context
    from scigent.tools.registry import get_tools_registry

    if role != "delegate":
        raise ValueError(f"unsupported agent definition role {role!r}")
    if config is None:
        from scigent.config import ScigentConfig

        config = ScigentConfig.from_env()
    return prompt_assembly.render_runtime_metadata(
        session_id=child_session_id,
        active_agent_id=persona or ADHOC_AGENT_ID,
        role=resolve_access_context(config).role,
        capability_status=render_capability_status(
            get_agents_registry(config).list_all(),
            get_tools_registry(config).list_all(),
        ),
    )

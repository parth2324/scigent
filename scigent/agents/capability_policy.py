"""Map each capability profile to the built-in and meta tools it may use."""

from __future__ import annotations
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING
if TYPE_CHECKING:  # avoid an agents <-> agents.registry import cycle; type-level only
    from scigent.agents.registry import AgentManifest
PROFILES: tuple[str, ...] = ('orchestrator', 'analyst', 'retrieval', 'inert', 'code_dev')
READ_BUILTINS: tuple[str, ...] = ('Read', 'Glob', 'Grep')
WRITE_BUILTINS: tuple[str, ...] = ('Write', 'Edit', 'Bash')
ALL_BUILTINS: tuple[str, ...] = READ_BUILTINS + WRITE_BUILTINS
META_TOOL_NAMES: frozenset[str] = frozenset({'find_tools', 'request_tool'})
EXEMPT_TOOL_NAMES: frozenset[str] = frozenset({'expand_tool_result'})
HOST_ONLY_TOOL_NAMES: frozenset[str] = frozenset({'set_active_dir'})
DENIED_SDK_TOOLS: tuple[str, ...] = ('WebFetch', 'WebSearch', 'Agent', 'AskUserQuestion', 'EnterPlanMode', 'ExitPlanMode', 'TodoWrite', 'ToolSearch', 'NotebookEdit')
_PROFILE_BUILTINS: dict[str, frozenset[str]] = {
    'orchestrator': frozenset(ALL_BUILTINS),
    'analyst': frozenset(ALL_BUILTINS),
    'retrieval': frozenset(),
    'inert': frozenset(),
    'code_dev': frozenset(),
}
_PROFILE_META: dict[str, bool] = {
    'orchestrator': True,
    'analyst': False,
    'retrieval': False,
    'inert': False,
    'code_dev': False,
}


class Namespace(str, Enum):
    """Where a tool name comes from."""
    REGISTRY = 'registry'
    BUILTIN = 'builtin'
    META = 'meta'
    INTERNAL = 'internal'
    UNKNOWN = 'unknown'


def profile_builtins(profile: str) -> frozenset[str]:
    """Return the built-in tools a profile grants."""
    try:
        return _PROFILE_BUILTINS[profile]
    except KeyError:
        raise ValueError(f'Unknown capability profile {profile!r}: expected one of {PROFILES} (closed taxonomy).') from None


def profile_grants_meta(profile: str) -> bool:
    """Return whether a profile may use find_tools and request_tool."""
    try:
        return _PROFILE_META[profile]
    except KeyError:
        raise ValueError(f'Unknown capability profile {profile!r}: expected one of {PROFILES} (closed taxonomy).') from None


@dataclass(frozen=True, slots=True)


class Capability:
    """The resolved tool permissions for one agent."""
    profile: str
    builtins: frozenset[str]
    meta: bool
    denied_builtins: frozenset[str]
    denied_sdk: frozenset[str]
    adhoc_allowlist: frozenset[str] | None

    def classify(self, tool_name: str) -> Namespace:
        """Return the namespace a tool name belongs to."""
        if tool_name in EXEMPT_TOOL_NAMES:
            return Namespace.INTERNAL
        if tool_name in META_TOOL_NAMES:
            return Namespace.META
        if tool_name in ALL_BUILTINS:
            return Namespace.BUILTIN
        if self.adhoc_allowlist is not None and tool_name in self.adhoc_allowlist:
            return Namespace.REGISTRY
        if tool_name in self.denied_sdk:
            return Namespace.UNKNOWN
        return Namespace.REGISTRY

    def allows(self, tool_name: str) -> bool:
        """Return whether this agent may use a tool."""
        namespace = self.classify(tool_name)
        if namespace is Namespace.INTERNAL:
            return True
        if namespace is Namespace.META:
            return self.meta
        if namespace is Namespace.BUILTIN:
            return tool_name in self.builtins
        if namespace is Namespace.REGISTRY:
            return True
        return False


class CapabilityDeclarationError(ValueError):
    """Raised when a persona declares tools that resolve to nothing."""


def unsatisfied_declarations(manifest: AgentManifest, *, shipped_tool_names: frozenset[str], supplied_tool_names: frozenset[str]=frozenset()) -> tuple[str, ...]:
    """Return the declared tool names that no shipped, built-in or supplied tool backs."""
    if manifest.tool_scope == ['*']:
        return ()
    declared = [name for name in manifest.tool_scope if name != '*']
    granted_builtins = profile_builtins(manifest.capability_profile)
    missing: list[str] = []
    seen: set[str] = set()
    for name in declared:
        if name in seen:
            continue
        seen.add(name)
        if (name in shipped_tool_names) or (name in granted_builtins) or (name in supplied_tool_names):
            continue
        missing.append(name)
    return tuple(missing)


def resolve_capability(manifest: AgentManifest | None, *, policy: str | None=None, adhoc_allowlist: list[str] | None=None) -> Capability:
    """Build the Capability for a manifest or an explicit policy."""
    if manifest is not None and policy is not None:
        raise ValueError(f"resolve_capability for {getattr(manifest, 'name', manifest)!r} got both a manifest and policy={policy!r}: ambiguous - pass exactly one.")
    if manifest is not None:
        profile = getattr(manifest, 'capability_profile', None)
        if profile is None:
            persona = getattr(manifest, 'name', repr(manifest))
            raise ValueError(f'persona {persona!r} has no capability_profile set: every persona must declare its kernel capability explicitly; valid profiles: {PROFILES}.')
    else:
        if policy is None:
            raise ValueError(f'manifest-less agent must declare its capability explicitly via policy=...; valid profiles: {PROFILES}.')
        profile = policy
    builtins = profile_builtins(profile)
    meta = profile_grants_meta(profile)
    return Capability(profile=profile, builtins=builtins, meta=meta, denied_builtins=frozenset(ALL_BUILTINS) - builtins, denied_sdk=frozenset(DENIED_SDK_TOOLS), adhoc_allowlist=frozenset(adhoc_allowlist) if adhoc_allowlist is not None else None)

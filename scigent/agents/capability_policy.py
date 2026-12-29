"""Kernel capability-policy resolver — one persona, one capability (SOFT-2400, PCAP-2).

A SCIGENT persona's manifest decides what that persona can reach. For registry tools it already
does, via ``tool_scope``/``tool_reachable`` (:mod:`scigent.agents.registry`). For the two families
the **kernel** supplies — the six file builtins (``Read``/``Glob``/``Grep``/``Write``/``Edit``/
``Bash``) and the meta pair (``find_tools``/``request_tool``) — it has not: each worker backend
has handed those out on rules of its own. This module is the single place that answers "what may
this persona use" for kernel-supplied capability, so exactly one copy of that logic exists in the
tree.

Both worker backends consume it. :mod:`scigent.kernel.agent` filters the whole assembled tool set
through :meth:`Capability.allows` and appends only the builtins/meta the profile grants (the ``api``
path); ``scigent/model/providers/claude_code.py``'s ``_build_worker_options`` takes a **required**
:class:`Capability` and derives the SDK's ``tools``/``allowed_tools``/``disallowed_tools`` from it.
:mod:`scigent.agents.registry` reads :data:`PROFILES` to VALIDATE a manifest's ``capability_profile`` at
load (it never resolves a :class:`Capability` itself). Two further importers take individual helpers
rather than the resolver: ``scigent/delegation/spawn.py`` (:data:`ALL_BUILTINS`,
:func:`profile_builtins`) and ``scigent/kernel/bg_review.py``
(:class:`CapabilityDeclarationError`).

Scope, deliberately
--------------------
This module owns **kernel** capability only — the builtins and the meta pair. Registry-tool
selection stays exactly where it already lives (``tool_scope``/``tool_reachable``); see
:meth:`Capability.allows`, whose ``REGISTRY`` branch always returns ``True`` for that reason.

No runtime import of :mod:`scigent.agents.registry`
--------------------------------------------------
``registry.py`` imports this module (for :data:`PROFILES`), so the reverse import must never happen
here — ``AgentManifest`` is referenced only under ``TYPE_CHECKING``, the same cycle-break
``scigent/tools/inventory.py`` uses. That one-way edge is load-bearing: this module keeps **zero**
runtime imports from ``scigent``, which is also why it is deliberately ``str``-only and never imports
``ToolSpec``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # avoid an agents <-> agents.registry import cycle; type-level only
    from scigent.agents.registry import AgentManifest

#: The closed set of kernel-capability profiles, in ratified order. Adding a profile here without
#: a matching row in ``_PROFILE_BUILTINS``/``_PROFILE_META`` fails
#: ``test_every_profile_has_a_builtin_and_meta_row`` (the CI pin).
PROFILES: tuple[str, ...] = ("orchestrator", "analyst", "inspector", "retrieval", "inert", "supervised", "code_dev")

#: Read-only file builtins.
READ_BUILTINS: tuple[str, ...] = ("Read", "Glob", "Grep")
#: Mutating file builtins.
WRITE_BUILTINS: tuple[str, ...] = ("Write", "Edit", "Bash")
#: All six kernel file builtins — ``READ_BUILTINS`` followed by ``WRITE_BUILTINS``.
ALL_BUILTINS: tuple[str, ...] = READ_BUILTINS + WRITE_BUILTINS

#: The kernel meta-tool pair (SOFT-1979) — and the ONLY definition of it under ``scigent/``.
#: :mod:`scigent.kernel.agent` imports this name rather than declaring its own, so
#: ``from scigent.kernel.agent import META_TOOL_NAMES`` (``scigent/delegation/spawn.py``) and this module's
#: own :meth:`Capability.classify` resolve to the same object. Pinned by
#: ``tests/test_meta_tool_specs.py::test_meta_tool_names_is_single_sourced`` (identity, so a
#: reintroduced local literal with equal contents still fails) and
#: ``::test_meta_tool_names_defined_once_under_scigent`` (repo-wide, so a definition added to some OTHER
#: ``scigent/`` module fails too). ``tests/**`` is deliberately OUTSIDE that rule: test oracles such as
#: ``tests/test_capability_matrix.py``'s ``_META_PAIR`` re-declare the pair as a hand-written literal
#: on purpose, so that a bug shrinking THIS set cannot silently rescale their expectations too.
#:
#: Why the pair is excluded from the api content-guard envelope (``agent.py``'s ``governed`` flag), per
#: tool — the two reasons are different, and neither is "the payload is trusted":
#:
#: * ``find_tools`` returns a registry-formatted listing that is deliberately served unwrapped. Note
#:   this is NOT the same as the payload being kernel-authored: ``format_find_tools_result`` emits the
#:   FIRST line of each ``ToolSpec.description``, capped at 160 characters — and that first line is the
#:   manifest-authored ``semantic_description``, from a manifest that may come from a user/project root
#:   where ``extension_guard`` permits ``caution`` verdicts. (``used_for``/``not_used_for`` follow a
#:   blank line and so cannot reach this listing.) A bounded slice of authored text rides out bare;
#:   treat it as an accepted, scoped exposure, not as trusted text.
#: * ``request_tool`` returns the escalated tool's output, which IS untrusted external text, but it has
#:   normally been enveloped **exactly once** by the inner ``_invoke_tool`` under the escalated tool's
#:   own name — so enveloping again at the outer call would double-wrap it. "Normally", not
#:   "invariably": the ``governed`` predicate matches by NAME, so a registry tool that occupied a meta
#:   name would defeat it. Nothing reserves these names at registry load — tracked as SOFT-2428.
#:
#: The ``claude_code`` backend gets there by two mechanisms, not one. For EVERY profile that grants
#: meta, ``make_meta_tools`` mints ``SdkMcpTool``s that ride in as MCP ``extra_tools`` and so bypass
#: ``_make_sdk_tool``'s guard entirely (``build_bio_mcp_server``'s own docstring says "meta-tools are
#: not guarded"), while ``WorkerSession._run_tool_on_behalf`` envelopes exactly once itself.
#: ADDITIONALLY, for a no-meta profile the pair is never constructed at all, because the kernel
#: withholds ``registry_lookup`` (design record §1.3).
META_TOOL_NAMES: frozenset[str] = frozenset({"find_tools", "request_tool"})

#: Tool names deliberately exempt from capability gating regardless of profile — SCIGENT/kernel
#: -authored routing, not untrusted external surface. See ``Namespace.INTERNAL``.
INTERNAL_EXEMPT: frozenset[str] = frozenset({"expand_tool_result"})

#: SDK tool names denied for every profile, on both worker backends. Matching against this tuple
#: is EXACT-NAME and CASE-SENSITIVE — do not normalize, lowercase, or fuzzy-match. A registry tool
#: named ``web_fetch`` (``scigent/tools/_bundled/web/web_fetch.yaml``) coexists with the SDK
#: ``WebFetch`` builtin and is one of only two tools the ``retrieval``-profile ``websearch``
#: persona has; a normalizing match would silently deny it (RT-07).
DENIED_SDK_TOOLS: tuple[str, ...] = (
    "WebFetch",
    "WebSearch",
    "Agent",
    "AskUserQuestion",
    "EnterPlanMode",
    "ExitPlanMode",
    "TodoWrite",
    "ToolSearch",
    "NotebookEdit",
)

# The ratified builtin/meta matrix (see the module's task brief). Key sets are pinned equal to
# ``set(PROFILES)`` by ``test_every_profile_has_a_builtin_and_meta_row`` — a new profile cannot be
# added to the tuple above without a row here.
_PROFILE_BUILTINS: dict[str, frozenset[str]] = {
    # SOFT-3574 deliberately restores bounded host glue execution after SOFT-1964/2110 shed
    # ``run_python`` to reduce exposure. Scientific analysis remains specialist-owned and the host's
    # sandbox companions remain unadvertised; purpose is constrained by the host prompt and ordinary
    # execution gates rather than by this name-only resolver. ``scigent_host`` is the SOLE bundled persona
    # on this profile, so this grant reaches it and nothing else bundled; a user/project-root manifest
    # that declares ``capability_profile: orchestrator`` inherits it too, the documented consequence of
    # profiles being the grant unit.
    "orchestrator": frozenset(ALL_BUILTINS),
    "analyst": frozenset(ALL_BUILTINS),
    "inspector": frozenset(READ_BUILTINS),
    "retrieval": frozenset(),
    "inert": frozenset(),
    "supervised": frozenset(),
    # Code-dev (owner decision Q3): NO native file builtins. Native reads bypass the edit buffer and
    # native writes bypass region locks and flush ordering; the persona uses the buffered scigent
    # tools (code_read/code_search/list_dir, code_* edits) and the barrier-ordered ``bash`` instead.
    "code_dev": frozenset(),
}

_PROFILE_META: dict[str, bool] = {
    "orchestrator": True,
    # ``analyst`` lost the meta pair deliberately. Every analyst persona hard-binds
    # ``tool_reachable`` to mirror its ``tool_scope`` (the convention ``_adhoc_child_manifest``
    # also follows), so ``_reachable_lookup`` could only ever return tools the persona ALREADY
    # carries in-context with a full JSON schema. ``find_tools`` was therefore a strictly worse
    # view of the advertised set, and ``request_tool`` a second, less-governed way to invoke it.
    # Granting the pair cost two schemas per turn and bought nothing. Only ``orchestrator``
    # — whose ``tool_reachable`` genuinely exceeds its ``tool_scope`` — can acquire a tool it
    # does not hold, so only ``orchestrator`` keeps the pair.
    "analyst": False,
    "inspector": False,
    "retrieval": False,
    "inert": False,
    "supervised": False,
    # Hard-mirrored reach (tool_reachable == tool_scope), like analyst: the pair would buy nothing.
    "code_dev": False,
}

#: Profiles whose personas get every ``always_available`` registry tool registered DIRECTLY into
#: their advertised set (T1), rather than discovering them through the ``find_tools`` retrieval
#: floor. ``always_available`` means "this tool must always be in front of this agent"; expressing
#: that as a *search-result floor* made it reachable only via the meta pair, cost a schema-less
#: truncated one-liner instead of a real schema, and — because the floor was emitted before ranked
#: results under a ``max(k, len(floor))`` cutoff — crowded genuine search results out of the
#: response entirely. Direct registration states the intent in the same vocabulary every other
#: advertised tool uses. Consumed by :func:`scigent.agents.registry.effective_tool_scope`.
DIRECT_REGISTER_PROFILES: frozenset[str] = frozenset({"orchestrator"})

#: Tools every TOOL-BEARING session is advertised, whatever its persona declares: the per-session
#: state every session owns by construction. ``ledger`` reads and writes only the CALLING session's
#: own ledger (scigent/state/SESSION_LEDGER.md s2; session from ``get_active_session_id()``) -- it
#: touches no filesystem, network or other session, so it widens no inspector/retrieval boundary.
#: Unioned in by :func:`scigent.agents.registry.effective_tool_scope` for every profile except
#: :data:`UNIVERSAL_TOOL_EXEMPT_PROFILES`, and exempt from the delegated-child strip in
#: ``scigent.delegation.spawn._strip_non_advertisable`` (it is not parent-local authority).
UNIVERSAL_SESSION_TOOLS: frozenset[str] = frozenset({"ledger"})

#: Prompt-only personas: no production path gives them tools at all, so they get no universal
#: tools either (their sessions still HAVE a ledger; they just cannot call the tool).
UNIVERSAL_TOOL_EXEMPT_PROFILES: frozenset[str] = frozenset({"inert"})

#: Declared-but-unshipped tool names, waived for the named persona only. Narrow and temporary:
#: the waiver expired when its tools shipped. ``view_as_image``/``annotate_render`` landed with
#: D7/D8; ``process_document`` landed with **D9 (SOFT-2139)** — its manifest
#: (``scigent/tools/_bundled/process_document.yaml``) now resolves in the registry, so its persona's whole
#: ``tool_scope`` is satisfied by real supply and no exemption remains. Now EMPTY by design (the
#: self-expiry ``tests/test_agents_registry.py::test_pending_manifest_exemption_is_still_needed``
#: fired exactly here). Kept as the canonical home for the mechanism should a future persona again
#: need to declare a not-yet-shipped tool; the guard in ``tests/test_agents_registry.py`` imports
#: this constant (``:18``) rather than keeping its own literal, pinned by
#: ``::test_pending_manifests_is_single_sourced``.
PENDING_MANIFESTS: frozenset[str] = frozenset()

#: Personas the :data:`PENDING_MANIFESTS` waiver applies to. Empty while no waiver is needed.
PENDING_PERSONAS: frozenset[str] = frozenset()


class Namespace(str, Enum):
    """The four-way bucket a tool name resolves into under a persona's :class:`Capability`.

    ``str``-valued so it round-trips through logs/config and compares equal to its value.
    """

    REGISTRY = "registry"
    """A registry tool. Membership is decided by ``tool_scope``/``tool_reachable``, not here."""

    BUILTIN = "builtin"
    """One of the six kernel file builtins (``ALL_BUILTINS``)."""

    META = "meta"
    """One of the two kernel meta tools (``META_TOOL_NAMES``)."""

    INTERNAL = "internal"
    """A deliberate, always-allowed internal exemption (``INTERNAL_EXEMPT``)."""

    UNKNOWN = "unknown"
    """A denied SDK tool (``DENIED_SDK_TOOLS``) not rescued by the ad-hoc allowlist."""


def profile_builtins(profile: str) -> frozenset[str]:
    """Return the builtin file tools a capability ``profile`` grants.

    Parameters
    ----------
    profile
        A member of :data:`PROFILES`.

    Returns
    -------
    frozenset[str]
        The subset of :data:`ALL_BUILTINS` this profile grants (per the ratified matrix).

    Raises
    ------
    ValueError
        If ``profile`` is not one of :data:`PROFILES` — the taxonomy is closed and fails loudly
        rather than silently defaulting.
    """
    try:
        return _PROFILE_BUILTINS[profile]
    except KeyError:
        raise ValueError(
            f"Unknown capability profile {profile!r}: expected one of {PROFILES} (closed taxonomy)."
        ) from None


def profile_grants_meta(profile: str) -> bool:
    """Return whether a capability ``profile`` grants the meta tools (``find_tools``/``request_tool``).

    Parameters
    ----------
    profile
        A member of :data:`PROFILES`.

    Returns
    -------
    bool
        Whether this profile grants the meta pair (per the ratified matrix).

    Raises
    ------
    ValueError
        If ``profile`` is not one of :data:`PROFILES` — the taxonomy is closed and fails loudly
        rather than silently defaulting.
    """
    try:
        return _PROFILE_META[profile]
    except KeyError:
        raise ValueError(
            f"Unknown capability profile {profile!r}: expected one of {PROFILES} (closed taxonomy)."
        ) from None


def pending_exemption(persona: str) -> frozenset[str]:
    """Return the pending-manifest exemption for ``persona``, or empty.

    Parameters
    ----------
    persona
        A persona id (e.g. ``"librarian"``).

    Returns
    -------
    frozenset[str]
        :data:`PENDING_MANIFESTS` when ``persona`` is in :data:`PENDING_PERSONAS`, otherwise an empty frozenset.
        Consumed by :func:`unsatisfied_declarations` as the third of its four supply sources.
    """
    return PENDING_MANIFESTS if persona in PENDING_PERSONAS else frozenset()


@dataclass(frozen=True, slots=True)
class Capability:
    """One persona's resolved kernel capability — which builtins, and whether meta is granted.

    Frozen (and slotted) so it is a cheap, cache-stable value safe to share across concurrent
    readers — the same L0 code-shape rule ``scigent.kernel.policy_types.Decision`` and
    ``scigent.skills.scope.SkillScope`` follow.

    Parameters
    ----------
    profile
        The resolved profile name (a member of :data:`PROFILES`).
    builtins
        The builtin file tools this persona may use (``profile_builtins(profile)``).
    meta
        Whether this persona may use ``find_tools``/``request_tool``.
    denied_builtins
        ``frozenset(ALL_BUILTINS) - builtins`` — the complement, precomputed for callers that
        want to enumerate what was denied (e.g. an audit log or a denial message).
    denied_sdk
        :data:`DENIED_SDK_TOOLS`, carried on the instance so a caller need not import the module
        constant separately.
    adhoc_allowlist
        Optional extra registry names to recognize during :meth:`classify`. This is the ONLY
        thing that consumes it: a name in the allowlist classifies :attr:`Namespace.REGISTRY`
        (see :meth:`classify`'s precedence) even if it would otherwise fall into
        :data:`DENIED_SDK_TOOLS`. Deliberately this narrow — do not grow its semantics without a
        matching test proving the new behavior.
    """

    profile: str
    builtins: frozenset[str]
    meta: bool
    denied_builtins: frozenset[str]
    denied_sdk: frozenset[str]
    adhoc_allowlist: frozenset[str] | None

    def classify(self, tool_name: str) -> Namespace:
        """Classify ``tool_name`` into one of the four namespaces. First match wins.

        Precedence: :attr:`Namespace.INTERNAL` (``INTERNAL_EXEMPT``), then
        :attr:`Namespace.META` (``META_TOOL_NAMES``), then :attr:`Namespace.BUILTIN`
        (``ALL_BUILTINS``), then :attr:`Namespace.REGISTRY` via ``adhoc_allowlist`` membership,
        then :attr:`Namespace.UNKNOWN` (``DENIED_SDK_TOOLS`` — exact-name, case-sensitive; see
        the module docstring's RT-07 note), and otherwise :attr:`Namespace.REGISTRY` by default.
        """
        if tool_name in INTERNAL_EXEMPT:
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
        """Whether this capability allows ``tool_name``.

        ``INTERNAL`` is always ``True`` (deliberate exemption); ``META`` tracks :attr:`meta`;
        ``BUILTIN`` tracks membership in :attr:`builtins`; ``REGISTRY`` is always ``True`` —
        **deliberately**: registry-tool selection is decided by ``tool_scope``/``tool_reachable``
        elsewhere, and this module must not re-implement that scope filtering. ``UNKNOWN`` is
        always ``False``.
        """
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
    """A persona declared capability that does not exist. Raised at construction."""


def unsatisfied_declarations(
    manifest: AgentManifest,
    *,
    shipped_tool_names: frozenset[str],
    supplied_tool_names: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """Return the persona's declared ``tool_scope`` names satisfied by nothing (SOFT-2400).

    A persona's manifest DECLARES what it needs (``tool_scope``); this function answers
    whether that declaration is actually satisfiable, by checking each declared name against
    four sources of supply: a shipped registry tool, a kernel file builtin granted by the
    persona's capability profile, a narrow per-persona pending-manifest exemption, or a tool
    actually SUPPLIED to this construction as an already-resolved live object. A declared name
    backed by none of the four is an authoring defect — the caller
    (:class:`~scigent.kernel.agent.ScigentAgent`) raises :class:`CapabilityDeclarationError` on a
    non-empty result.

    The four-axis distinction this function exists to encode (see the module's task brief):
    axis 1 (no shipped manifest of that name — an authoring bug) is the ONLY case this
    function flags. Axis 2 (the manifest exists but is environment-gated off, e.g.
    ``scope_gate_credentials: true`` with a missing credential, or an absent optional extra) must
    NOT be flagged — which is exactly why ``shipped_tool_names`` must be **registry membership**,
    never ``ToolsRegistry.resolve_scope`` (which applies the environment gates and would refuse
    construction on every deployment lacking that credential or extra for any persona declaring
    such a tool). Axis 3 (a kernel file builtin, e.g. ``Read``) resolves via
    ``profile_builtins``, not the registry. Axis 4 (a quarantined tool: its YAML is on disk
    but the loader refused it) is also NOT an existence proof — the caller must source
    ``shipped_tool_names`` from registry membership (e.g. ``{m.name for m in
    get_tools_registry(...).list_all()}``), never a disk glob, so a quarantined manifest is
    correctly NOT credited.

    A fifth case, found only by the full-suite regression run rather than anticipated up
    front: an AD-HOC delegated child's manifest
    (``scigent.delegation.spawn._adhoc_child_manifest``) derives its ``tool_scope`` from
    ``ToolSpec`` objects the caller has ALREADY RESOLVED and is handing to the agent at
    construction — not from a human-authored YAML that could contain a typo or a
    not-yet-shipped name. Those tools demonstrably exist (they are the very objects the agent
    is being given), so "is this name in the tools registry" is the wrong question for them —
    a synthetic/test ``ToolSpec``, or a live tool resolved through a non-registry path, would
    never be registry membership, yet declaring it is not an authoring defect.
    ``supplied_tool_names`` is that fourth source. It does not weaken the check: a name absent
    from all four sources — including one merely claimed as "supplied" that was not actually
    passed — still raises.

    Parameters
    ----------
    manifest
        The persona's manifest. Read for ``tool_scope``, ``capability_profile``, and ``name``
        only — never imported at runtime (this module stays ``str``-only; see the module
        docstring's cycle-avoidance note), so any object exposing those three attributes
        satisfies this function structurally (a test may pass a ``SimpleNamespace`` stand-in).
    shipped_tool_names
        The full set of tool names the registry actually shipped, by MEMBERSHIP — i.e. names
        for which the loader inserted a manifest (``registry.get(name) is not None`` /
        ``name in {m.name for m in registry.list_all()}``). Never
        ``ToolsRegistry.resolve_scope`` output (applies the creds gate; see axis 2 above)
        and never a filesystem glob (would credit a quarantined manifest; see axis 4 above).
    supplied_tool_names
        Names of the tools the caller is ACTUALLY CONSTRUCTING THIS AGENT WITH — e.g.
        ``ScigentAgent.__init__``'s ``tools`` argument (the pre-``apply_tool_scope`` candidate
        list), never the post-narrowing ``self.tools``, which would make the check partly
        circular (``apply_tool_scope`` filters BY ``tool_scope``). Defaults to empty, so every
        caller that does not pass it (every construction with a real, registry-backed
        manifest) is unaffected.

    Returns
    -------
    tuple[str, ...]
        The declared names satisfied by none of the four sources — in declaration order,
        deduplicated. An empty tuple means fully satisfied (this includes the
        empty-``tool_scope`` and wildcard-``tool_scope`` cases below, which are not errors).

    Notes
    -----
    * ``manifest.tool_scope == ["*"]`` returns ``()`` immediately — the wildcard declares
      "everything the registry has," which is satisfied by definition. This is a dedicated
      early return, not merely filtering ``"*"`` out of a general list: an implementation
      that filtered ``"*"`` and then proceeded to the (now-empty) remaining-names loop would
      also return ``()``, but for the wrong reason, and would compute the wrong answer the
      moment a **mixed** scope needs the *other* branch below.
    * A ``tool_scope`` that MIXES ``"*"`` with explicit names (e.g. ``["*", "foo"]``) — a
      shape ``ToolsRegistry.resolve_scope`` treats as the literal name set, which is already
      an odd construction — has its explicit names checked normally (``"*"`` itself is
      filtered out, not treated as an addressable name). No bundled persona is shaped this
      way today; this branch is exercised by a dedicated test rather than left latent.
    * An empty ``tool_scope`` (``[]``) also returns ``()`` — ``inert``, ``retrieval``, and
      ``supervised`` personas legitimately declare nothing, and that is not an error.
    * Every declared name is checked, independently — this is NOT "at least one name
      survived." ``apply_scope`` (``scigent/agents/registry.py``) already drops an unknown
      declared name SILENTLY at tool-selection time, so nothing downstream would ever repair
      a declaration this function let through unflagged.
    """
    if manifest.tool_scope == ["*"]:
        return ()

    declared = [name for name in manifest.tool_scope if name != "*"]
    granted_builtins = profile_builtins(manifest.capability_profile)
    exempt = pending_exemption(manifest.name)

    missing: list[str] = []
    seen: set[str] = set()
    for name in declared:
        if name in seen:
            continue
        seen.add(name)
        if name in shipped_tool_names or name in granted_builtins or name in exempt or name in supplied_tool_names:
            continue
        missing.append(name)
    return tuple(missing)


def resolve_capability(
    manifest: AgentManifest | None,
    *,
    policy: str | None = None,
    adhoc_allowlist: list[str] | None = None,
) -> Capability:
    """Resolve a persona's :class:`Capability` from its manifest, or an explicit ``policy``.

    Parameters
    ----------
    manifest
        The persona's manifest, or ``None`` for a manifest-less agent. When given, its
        ``capability_profile`` is read defensively via ``getattr`` and the "absent" branch below is
        **reachable and load-bearing** — not dead code.

        ``AgentManifest.capability_profile`` is declared ``str | None = None``, deliberately NOT a
        required pydantic field. Making it required is a tempting "cleanup" that must not be done:
        the same model is constructed at module scope in tests, and the AUTHORED (user/project)
        loader branch — reachable only behind SOFT-2399's authored-personas opt-in
        (``ScigentConfig.agents_authoring_env``; it defaults to off, so this path is closed in the
        shipped posture) — wraps
        ``AgentManifest(**raw)`` in a broad ``except Exception: continue``. A required field would
        therefore drop an authored manifest that merely omits the profile, with nothing but a
        ``logger.warning`` to show for it, and the gateway then resolves the now-absent persona to
        ``scigent_host`` (also only a warning), which carries real builtins and meta. That is a
        capability INCREASE, not a safe failure.
        Enforcement therefore lives at the loader instead: ``_require_bundled_capability_profile``
        (``scigent/agents/registry.py``) runs only on the bundled branch, which has no ``try``/``except``,
        so a shipped persona missing its profile still aborts ``AgentsRegistry.__init__``. This
        function's raise is the backstop for anything that loads anyway and is then constructed
        against. See the design record §2.2/§5.
    policy
        Required when ``manifest is None`` — a manifest-less agent (e.g. ``skill_curator``, via
        ``spawn_consolidation_fork``) must state its capability posture explicitly rather than
        inherit an implicit default. Mirrors how ``UnscopedPolicy`` (``scigent/skills/scope.py``)
        solves the identical manifest-less problem for skills. Must not be supplied together with
        a non-``None`` manifest — that combination is ambiguous.
    adhoc_allowlist
        Optional extra registry tool names; see :attr:`Capability.adhoc_allowlist`.

    Returns
    -------
    Capability
        The resolved capability for this persona.

    Raises
    ------
    ValueError
        If ``manifest`` and ``policy`` are both ``None`` (a manifest-less agent must declare its
        capability); if both are given (ambiguous); if a non-``None`` manifest has no
        ``capability_profile`` (naming the persona); or if the resolved profile is not one of
        :data:`PROFILES` (via :func:`profile_builtins`/:func:`profile_grants_meta`).
    """
    if manifest is not None and policy is not None:
        raise ValueError(
            f"resolve_capability for {getattr(manifest, 'name', manifest)!r} got both a manifest "
            f"and policy={policy!r}: ambiguous — pass exactly one."
        )

    if manifest is not None:
        profile = getattr(manifest, "capability_profile", None)
        if profile is None:
            persona = getattr(manifest, "name", repr(manifest))
            raise ValueError(
                f"persona {persona!r} has no capability_profile set: every persona must declare "
                f"its kernel capability explicitly; valid profiles: {PROFILES}."
            )
    else:
        if policy is None:
            raise ValueError(
                "manifest-less agent must declare its capability explicitly via policy=...; "
                f"valid profiles: {PROFILES}."
            )
        profile = policy

    builtins = profile_builtins(profile)
    meta = profile_grants_meta(profile)

    return Capability(
        profile=profile,
        builtins=builtins,
        meta=meta,
        denied_builtins=frozenset(ALL_BUILTINS) - builtins,
        denied_sdk=frozenset(DENIED_SDK_TOOLS),
        adhoc_allowlist=frozenset(adhoc_allowlist) if adhoc_allowlist is not None else None,
    )

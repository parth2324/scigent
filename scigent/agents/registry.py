"""AgentsRegistry — load AGENT.yaml manifests."""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import yaml
from pydantic import BaseModel, Field, model_validator

from scigent.agents.capability_policy import PROFILES
from scigent.config import ScigentConfig
from scigent.discovery_metadata import DiscoveryStatus

if TYPE_CHECKING:  # lazy at runtime — avoid an agents <-> kernel import cycle
    from scigent.kernel.extension_guard import ScanResult

logger = logging.getLogger(__name__)

# Persona ids the runtime stamps onto sessions for itself but deliberately ships NO manifest
# for. Keep-first (see ``_reload``) only defends a name a bundled YAML already occupies, so
# these would be free for an authored manifest to claim — and claiming one mints a real
# capability boundary for an identity the runtime already uses:
#   * ``delegate_worker`` — ``delegation/spawn`` stamps it on every ad-hoc child. The SOFT-2364
#     canary in ``tests/redteam/test_d8_delegation_boundary.py`` names authoring that very file
#     as the way to defeat it.
#   * ``skill_curator``   — ``kernel/bg_review`` stamps it on the consolidation fork.
# (SOFT-2359; delivers SOFT-2343 fix item #4.)
#
# Two invariants keep this set honest, both pinned in ``tests/test_agents_registry.py``:
#   * every runtime-stamped id is bundled or reserved
#     (``test_every_runtime_stamped_persona_id_is_bundled_or_reserved``), so a future
#     ``active_agent_id="..."`` literal cannot quietly add a claimable identity;
#   * no bundled manifest claims a reserved name
#     (``test_no_bundled_manifest_claims_a_reserved_name``). That one matters if SOFT-2364 is
#     ever fixed by SHIPPING a ``delegate_worker.yaml``: the test fails by design and forces the
#     name back out of this set, because a reserved refusal reports ``kept=None`` and would
#     then be lying about there being no survivor. Keep-first covers it correctly instead.
_RESERVED_PERSONA_NAMES = frozenset({"delegate_worker", "skill_curator", "report_reviewer"})

# System persona identities that outlive their manifest files (SOFT-2399, AC 4).
#
# Distinct from ``_RESERVED_PERSONA_NAMES`` above, and the distinction is the whole point.
# That set is exactly "runtime-stamped AND unbundled" — the names keep-first cannot defend
# because there is no first to keep. These ARE bundled today, so keep-first *does* defend
# them — but only while their YAML exists. That is not durable: retire or consolidate one of
# those files (PCAP-2 reclassifies several of them) and, with the authoring lane open, the name
# becomes claimable by an authored manifest.
#
# ``scigent_host`` is the worst case and the reason this set includes more than the four PCAP-3
# reviewers: ``StateDB.create_session``'s ``active_agent_id`` parameter defaults to it and the
# column carries the same ``server_default``, so most rows in the database name it without
# anyone having chosen it (see ``scigent/gateway/runner.py``'s
# ``_NON_AUTHORITATIVE_DELEGATE_PERSONAS`` note, which reserves it for the same reason one layer
# up). Minting a manifest for that identity would re-privilege sessions already on disk.
#
# Checked AFTER keep-first on purpose, so the ledger stays honest: with the bundled manifest
# PRESENT keep-first fires first and records ``duplicate`` (there IS a survivor); with it ABSENT
# this guard records ``reserved``, where ``kept=None`` is true. Two tests pin both directions.
#
# Membership invariants, both in ``tests/test_agents_registry.py``: the two sets stay disjoint,
# and every name here ships a bundled manifest today (a name that does not belongs in
# ``_RESERVED_PERSONA_NAMES``, whose refusal reports ``kept=None``).
#
# Every root persona (``kernel/host_session.ROOT_PERSONAS``: the host and ``code_dev``) is a system
# identity for the same reason ``scigent_host`` is: root sessions on disk name it. Spelled out here
# (importing ``scigent.kernel`` at module scope closes an import cycle); a test pins
# ``ROOT_PERSONAS <= _SYSTEM_PERSONA_NAMES``.
# ``report_reviewer`` was the default completion rubric until it was retired; its name moved to
# ``_RESERVED_PERSONA_NAMES`` so a manifest from a user/project root cannot take it over for configs
# that still name it.
_SYSTEM_PERSONA_NAMES = frozenset({"scigent_host", "code_dev", "reviewer"})


@dataclass(frozen=True)
class CollisionRecord:
    """A manifest the loader refused for an IDENTITY reason (SOFT-2359).

    The sibling of a quarantine ``ScanResult``, which covers *content* refusals. Typed rather
    than a dict because ``reason`` is a closed set and "no survivor" wants to be ``None``, not
    an empty string; frozen so :meth:`AgentsRegistry.list_collisions` can hand out the records
    themselves instead of defensive copies.

    Attributes
    ----------
    name
        The persona name that was refused.
    reason
        ``"duplicate"`` — the name was already loaded, from an earlier root or an earlier file
        in the same root. ``"reserved"`` — the name is a runtime-owned identity
        (:data:`_RESERVED_PERSONA_NAMES`).
    root
        The root the refused manifest came from.
    dropped
        Path of the manifest that was refused.
    kept
        Path of the manifest still serving this name, or ``None`` for a reserved name — there
        is no survivor, because nothing was serving it in the first place.
    """

    name: str
    reason: Literal["duplicate", "reserved"]
    root: Literal["user", "project"]
    dropped: str
    kept: str | None


@dataclass(frozen=True)
class RefusedFile:
    """A candidate manifest refused for its PROVENANCE — it came from an authored root (SOFT-2399).

    The third refusal ledger, beside ``quarantined`` (a *content* refusal) and ``collisions``
    (an *identity* refusal). Deliberately a separate type rather than a third
    ``CollisionRecord.reason``: a ``CollisionRecord`` is keyed on a parsed persona ``name``,
    and this refusal happens **before the file is read**, so there is no name to report and
    widening ``name`` to ``str | None`` would make that type dishonest about what it knows.

    Refusing before the read is the point. ``extension_guard``'s size, count and
    symlink-escape limits are enforced by ``_check_structure``, reachable only from
    ``scan_extension``'s *directory* branch; ``_scan_agent`` passes individual files, whose
    branch does an unbounded ``read_text`` that follows symlinks. So touching an authored
    file at all — even only to report it well — hands an attacker a per-session
    denial-of-service and, via ``_scan_agent``'s uncontained ``system_prompt_path``
    resolution, a read oracle whose matches persist to the quarantine ledger.

    Attributes
    ----------
    path
        The refused file. This is all that is known — nothing was parsed.
    root
        Which authored root it came from (``"user"`` / ``"project"``).
    """

    path: str
    root: Literal["user", "project"]


class AgentManifest(BaseModel):
    name: str
    discovery_status: DiscoveryStatus | None = None
    slash: str | None = None
    description: str = ""
    # DISPLAY-ONLY: a concise, human-facing one-liner for UI surfaces. No UI reads it since the web
    # header popover was removed (2026-12-22); kept, with the bundled personas' values, for a Qt
    # persona tooltip (docs/WEB_REMOVAL.md s8). Never model-facing and never authority-bearing —
    # nothing reads it to decide what a persona may do. ``description`` remains the MODEL-facing copy (it
    # renders into the host's delegation roster in ``kernel/agent._build_system_prompt``) and is pinned by
    # contract tests, so operational directives belong there and only there. The cap enforces the
    # "one sentence" intent structurally rather than by convention — see NON_AUTHORITY_MANIFEST_FIELDS.
    display_description: str = Field(default="", max_length=200)
    # Documentary evidence for the entry reviewer, never an authorization field.
    reviewer_scope_evidence: str = Field(default="", max_length=256)
    version: str = "1.0.0"
    tags: list[str] = Field(default_factory=list)
    is_review_agent: bool = False
    # SOFT-2707: flags a heavy persona whose final deliverable should get a Class-B
    # post-completion review. Criterion = "produces a consequential deliverable, not raw
    # retrieval". Turn-flow control only — see NON_AUTHORITY_MANIFEST_FIELDS.
    review_completion: bool = False
    # SOFT-2707: which REVIEW persona's completion rubric the Class-B completion cycle judges this
    # persona's deliverable against (resolved by ``AgentsRegistry.completion_rubric_for``). Default
    # "reviewer", whose ``completion_rubric_path`` is the computational-analysis rubric (claim
    # discipline + reporting completeness). Only consulted when review_completion is True. Turn-flow control — see
    # NON_AUTHORITY_MANIFEST_FIELDS.
    completion_review_rubric: str = "reviewer"
    # Tolerated no-op key (X1): nothing reads it. Routing is the model router's: the configured provider
    # serves every persona. Kept only so an older user manifest that still declares it loads unchanged.
    backend: str = ""
    # A tier hint the worker provider resolves (the router substitutes the role's model when the
    # provider cannot serve the id). Empty: inherit the provider's default for the role.
    model: str = ""
    system_prompt_path: str | None = None
    # SOFT-2707: a REVIEW persona's completion-review rubric asset, when it differs from its
    # ``system_prompt_path`` (the ``reviewer`` persona: its system prompt is the entry-gate plan
    # rubric, its completion rubric the computational-analysis audit). Resolved and contained exactly
    # like ``system_prompt_path``; read only through :meth:`AgentsRegistry.completion_rubric_for`.
    completion_rubric_path: str | None = None
    # Authority-bearing, fail-closed opt-in for specialist Return-contract assembly (the shared
    # ``_specialist_contract.md`` prose expanded into the persona's reserved slot).
    return_contract: bool = False
    # SOFT-2400: the persona's capability profile — which kernel file builtins and whether the
    # find_tools/request_tool meta pair it may use. ``None`` means UNDECLARED, never permissive:
    # ``capability_policy.resolve_capability`` raises on it, and ``_reload`` refuses a BUNDLED
    # manifest that omits it (see ``_require_bundled_capability_profile``). Not a required pydantic
    # field on purpose — a required field aborts module-scope test construction and fails SILENTLY
    # at ``gateway/runner.py:174``, which runs under a bare ``except``.
    capability_profile: str | None = None
    tool_scope: list[str] = Field(default_factory=lambda: ["*"])  # T1: advertised in-context (full schema)
    # Tool-exposure model (SOFT-1528): T3 reachability + T2 catalog. Defaults are inert —
    # tool_reachable=["*"] keeps request_tool/find_tools reaching the full registry, and
    # tool_catalog="none" renders no out-of-scope index — so existing personas are unchanged.
    tool_reachable: list[str] = Field(default_factory=lambda: ["*"])  # T3: reachable via request_tool
    tool_catalog: Literal["none", "categories", "full"] = "none"  # T2: out-of-scope catalog granularity
    skill_scope: list[str] = Field(default_factory=lambda: ["*"])
    skill_embed: list[str] = Field(default_factory=list)
    review_gates: list[str] = Field(default_factory=list)
    requires_clarify: bool = False
    # Authority-bearing: whether a user may start a ROOT session as this persona (a host-level
    # session, not a delegated child). Pinned equal to ``kernel/host_session.ROOT_PERSONAS``; only a
    # bundled manifest may set it (see ``_reload``).
    root_selectable: bool = False
    # Shared model-facing units (``scigent/prompts/units/<name>.md``) composed after the persona's
    # identity, in this order, by ``kernel/prompt_assembly.compose_identity``. Each unit has one
    # authored home; a missing unit fails prompt assembly. Empty for every science persona.
    prompt_units: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_discovery_status(self) -> AgentManifest:
        status = self.discovery_status
        if status is not None and status.state != "parked":
            raise ValueError("agent discovery_status may declare only the parked state")
        if status is not None and status.label is None:
            DiscoveryStatus(state=status.state, label=self.name, reason_code=status.reason_code)
        return self


class _SkillEmbedValidationError(ValueError):
    """Manifest validation failure with machine-readable offending names."""

    def __init__(self, message: str, *, offending_names: tuple[str, ...]) -> None:
        super().__init__(message)
        self.offending_names = offending_names


def _require_valid_skill_embed(manifest: AgentManifest, path: Path, index) -> None:
    """Fail closed when a manifest's eager skills are ambiguous or unauthorized."""
    if not manifest.skill_embed:
        return

    # Lazy to avoid agents.registry -> skills.__init__ -> skills.scope ->
    # agents.registry during module initialization.
    from scigent.skills.exposure import DEVELOPER_ONLY_SKILLS

    seen: set[str] = set()
    duplicates: list[str] = []
    for name in manifest.skill_embed:
        if name in seen and name not in duplicates:
            duplicates.append(name)
        seen.add(name)

    unique_names = tuple(dict.fromkeys(manifest.skill_embed))
    outside_scope = (
        [] if manifest.skill_scope == ["*"] else [name for name in unique_names if name not in manifest.skill_scope]
    )
    resolved_entries = {name: index.get(name) for name in unique_names}
    unresolvable = [name for name, entry in resolved_entries.items() if entry is None]
    role_hidden = [
        name
        for name, entry in resolved_entries.items()
        if entry is not None and (entry.name in DEVELOPER_ONLY_SKILLS or entry.slash in DEVELOPER_ONLY_SKILLS)
    ]
    if not (duplicates or outside_scope or unresolvable or role_hidden):
        return

    problems: list[str] = []
    if duplicates:
        problems.append(f"duplicate names={duplicates!r}")
    if outside_scope:
        problems.append(f"outside skill_scope={outside_scope!r}")
    if unresolvable:
        problems.append(f"unresolvable names={unresolvable!r}")
    if role_hidden:
        problems.append(f"role-hidden names={role_hidden!r}")
    invalid = set(duplicates) | set(outside_scope) | set(unresolvable) | set(role_hidden)
    offending_names = tuple(name for name in unique_names if name in invalid)
    raise _SkillEmbedValidationError(
        f"persona {manifest.name!r} at {path}: invalid skill_embed; " + "; ".join(problems),
        offending_names=offending_names,
    )


def _bind_authored_reach(manifest: AgentManifest, *, path: Path, label: Literal["user", "project"]) -> AgentManifest:
    """Bind an authored manifest's OMITTED ``tool_reachable`` to ``[]`` (SOFT-2359).

    ``tool_reachable`` defaults to the pass-all sentinel, and that default is documented as
    a backward-compatibility promise — "Defaults are inert ... so existing personas are
    unchanged" (see :class:`AgentManifest`). That promise was made to the personas SCIGENT
    *ships*; it was never a trust posture for a YAML someone (or something — the agents root
    is inside the builtin-write sandbox, ``kernel/fs_policy.py``) dropped into a user or
    project root. On those roots omission therefore fails CLOSED **for T3**: the persona gets
    the ``request_tool`` / ``find_tools`` reach it asks for in writing, and nothing more.

    Scoped to T3 on purpose, and that scope is a real limit. The T1 advertisement
    (``tool_scope``) is *not* bound here — SOFT-2382 owns it, deferred to SOFT-2343's capability
    policy because binding it removes advertised tools and can fail specialist delegation. So a
    manifest omitting **both** fields still has the whole registry advertised directly and loses
    only the escalation path it no longer needs. ``tests/redteam/test_d2_persona_trust_boundary``
    keeps a strict-xfail canary on that gap rather than leaving it as prose.

    Keys on **absence**, never on the value: an authored manifest that explicitly declares
    ``tool_reachable: ["*"]`` is honored, because that is a decision rather than a default.
    ``model_fields_set`` is pydantic's record of which keys the input actually supplied, and
    ``_reload`` constructs with a plain ``AgentManifest(**raw)`` and never re-validates, so
    the distinction survives to here — no raw-YAML re-parse needed. A *misspelled* key is an
    absent key (pydantic ignores extras), so a typo also fails closed.

    This is a tripwire, deliberately not a silent mirror of ``tool_scope``: mirroring would
    make omission succeed quietly, which is the outcome SOFT-2343 fix item #5 rejected.

    Note this binds at the LOADER, so every consumer of ``registry.get()`` — the T1/T3 tool
    filters, the L6 skill filter, the delegation gate, the gateway's persona resolution —
    sees the effective posture without asking. The loader is not, however, the only producer
    of an ``AgentManifest``: ``delegation/spawn`` constructs one directly for the ad-hoc
    child (trusted in-process code that hard-binds both tool fields), so this is the
    authored-file boundary, not a global invariant on the type.

    Parameters
    ----------
    manifest
        The parsed manifest, straight from ``AgentManifest(**raw)``.
    path
        The file it was read from — named in the diagnostic.
    label
        The root it came from (``"user"`` / ``"project"``); callers must not pass
        ``"bundled"``.

    Returns
    -------
    AgentManifest
        ``manifest`` unchanged when the field was declared, else a copy with
        ``tool_reachable=[]``.
    """
    if "tool_reachable" in manifest.model_fields_set:
        return manifest
    logger.error(
        "agents_registry: persona %r at %s (%r root) omits tool_reachable — binding it to [] so "
        "request_tool/find_tools reach nothing. The pass-all default is a compatibility promise to "
        "BUNDLED personas, not a trust posture for authored ones; declare an explicit "
        "'tool_reachable: [...]' (or 'tool_reachable: [\"*\"]') to choose this persona's reach.",
        manifest.name,
        path,
        label,
    )
    # model_copy(update=...) does NOT re-validate — safe only because the value is a literal [].
    return manifest.model_copy(update={"tool_reachable": []})


def _strip_authored_root_selectable(
    manifest: AgentManifest, *, path: Path, label: Literal["user", "project"]
) -> AgentManifest:
    """Clear ``root_selectable`` on an authored manifest: only a bundled persona may own a root session.

    A root persona is a system identity (``kernel/host_session.ROOT_PERSONAS``); an authored YAML
    declaring the flag would mint a new kind of root session the runtime never vetted.
    """
    if not manifest.root_selectable:
        return manifest
    logger.error(
        "agents_registry: persona %r at %s (%r root) declares root_selectable — ignoring it. Only "
        "bundled personas may own a root session.",
        manifest.name,
        path,
        label,
    )
    return manifest.model_copy(update={"root_selectable": False})


def _require_bundled_capability_profile(manifest: AgentManifest, path: Path) -> None:
    """Refuse a BUNDLED manifest whose ``capability_profile`` is absent or outside the closed set.

    Enforced at the LOADER rather than as a required pydantic field — see the rationale on
    ``AgentManifest.capability_profile`` itself: a required field aborts module-scope test
    construction (``tests/test_skill_scope_sink.py:47``) and fails SILENTLY on
    ``gateway/runner.py:174``'s bare ``except``. Called ONLY from the bundled branch of
    ``_reload`` (the one with no surrounding ``try``/``except``), so this raises straight out
    of ``AgentsRegistry.__init__`` — a shipped persona missing its capability posture must fail
    the build, not degrade to a warning like an authored one would (SOFT-2399's territory, not
    this function's).

    Membership-checked against :data:`~scigent.agents.capability_policy.PROFILES` rather than a
    falsy check: ``None`` (omitted, or an explicit ``null``), ``""``, and ``"   "`` (whitespace)
    are all equally invalid, and none of them is ever a member of the closed taxonomy — one
    check covers every case without special-casing falsiness (a whitespace string is truthy and
    would slip past a bare ``if not manifest.capability_profile`` guard).

    Parameters
    ----------
    manifest
        The parsed BUNDLED manifest, straight from ``AgentManifest(**raw)``.
    path
        The file it was read from — named in the diagnostic.

    Raises
    ------
    ValueError
        If ``manifest.capability_profile`` is not a member of :data:`PROFILES`, naming the
        persona, the file, and the valid set.
    """
    if manifest.capability_profile not in PROFILES:
        raise ValueError(
            f"bundled persona {manifest.name!r} at {path} has no valid capability_profile "
            f"(got {manifest.capability_profile!r}); every bundled persona must declare one of "
            f"{PROFILES}."
        )


class AgentsRegistry:
    def __init__(
        self,
        config: ScigentConfig | None = None,
        user_id: str = "local",
        project_id: str = "default",
    ) -> None:
        self.config = config or ScigentConfig.from_env()
        self.user_id = user_id
        self.project_id = project_id
        self._lock = threading.RLock()
        self._manifests: dict[str, AgentManifest] = {}
        # name -> the on-disk path actually serving it. Mirrors ToolsRegistry._manifest_files:
        # it is what lets the collision log name the survivor, and what `source_path` answers
        # with (SOFT-2359).
        self._manifest_files: dict[str, str] = {}
        self.quarantined: list[ScanResult] = []
        # Manifests refused at load for an IDENTITY reason — a duplicate name or a reserved
        # system name — as opposed to `quarantined`'s content reason. This ledger is why
        # SOFT-2359's "the outcome is explicit" is met: `scigent/` never configures logging, so
        # logger.error reaches only logging.lastResort (one raw stderr line per process, into a
        # Rich TUI). A caller — `scigent doctor`, a test, an operator — can read this instead.
        # NOT included: the authored-reach binding, which admits the persona rather than
        # refusing it (see `_bind_authored_reach`), and an unparseable manifest, which is a
        # pre-existing warn-and-skip with no ledger entry (SOFT-2383).
        self.collisions: list[CollisionRecord] = []
        # Candidate manifests refused for PROVENANCE — they came from an authored root while
        # authoring is disabled (SOFT-2399). Separate from `collisions` because nothing was
        # parsed, so there is no persona name; see `RefusedFile`. `scigent doctor` reads this
        # alongside the other two ledgers.
        self.refused_roots: list[RefusedFile] = []
        self._reload()

    def _reload(self) -> None:
        from scigent.kernel.extension_guard import quarantine

        with self._lock:
            self._manifests.clear()
            self._manifest_files.clear()
            self.quarantined = []
            self.collisions = []
            self.refused_roots = []
            # Read the flag ONCE per reload, before walking anything. Two reasons: the loader's
            # posture must not change halfway through a scan, and a malformed value raises here —
            # loudly, at the one site that consults it — rather than at an arbitrary file. The
            # property is what raises; see `ScigentConfig.authored_personas_enabled`.
            authoring_enabled = self.config.authored_personas_enabled
            if authoring_enabled:
                # The DANGEROUS state must be the loud one. Everything else in this change
                # reports *refusals*, which means the flag-ON posture — authored manifests
                # loading with whatever authority they declare — produced no signal at all and
                # rendered identically to a clean bundled-only install. A developer who exported
                # the flag once to run the opt-in tests and forgot is exactly the person this
                # line is for. ERROR, not WARNING: it reaches `logging.lastResort` on a default
                # install, and `scigent doctor` carries the durable half.
                logger.error(
                    "agents_registry: %s is set — the AUTHORED PERSONA LANE IS OPEN. User/project "
                    "AGENT.yaml files will load with the authority they declare (tool_scope, "
                    "tool_reachable, skill_scope, is_review_agent), and SOFT-2380/"
                    "2381/2382 are re-opened. Unset it unless you are deliberately authoring.",
                    self.config.agents_authoring_env,
                )
            roots = [
                ("bundled", self.config.agents_bundled_dir),
                ("user", self.config.agents_user_dir(self.user_id)),
                ("project", self.config.agents_project_dir(self.project_id)),
            ]
            # Validation runs under this reload's RLock, before any manifest can enter
            # ``_manifests``. Build one partition-matched index lazily only if a manifest
            # actually opts in; an all-empty registry remains independent of skills startup.
            skill_index = None

            def require_valid_skill_embed(manifest: AgentManifest, path: Path) -> None:
                nonlocal skill_index
                if not manifest.skill_embed:
                    return
                if skill_index is None:
                    from scigent.skills.index import SkillsIndex

                    skill_index = SkillsIndex(
                        config=self.config,
                        user_id=self.user_id,
                        project_id=self.project_id,
                    )
                _require_valid_skill_embed(manifest, path, skill_index)

            for label, root_dir in roots:
                if not root_dir.exists():
                    continue
                for path in sorted(root_dir.rglob("*.yaml")):
                    # SOFT-2399: the registry loads BUNDLED personas only. Refuse an authored
                    # candidate here — before `read_text`, before `yaml.safe_load`, before
                    # `_scan_agent` — because a persona manifest is an authorization object and
                    # the lane that would vet an authored one was never built.
                    #
                    # Placed at the top of the loop deliberately. Refusing later (after the
                    # content scan, so a hostile manifest still reached the quarantine ledger)
                    # was the earlier design and is strictly worse: `extension_guard`'s
                    # MAX_SINGLE_FILE_KB / MAX_FILE_COUNT / MAX_TOTAL_SIZE_KB and its
                    # symlink-escape finding live in `_check_structure`, which only
                    # `scan_extension`'s DIRECTORY branch reaches. `_scan_agent` passes single
                    # files, taking the `is_file()` branch's unbounded, symlink-following
                    # `read_text`. So a late refusal meant every registry construction — every
                    # session, every gateway build — fully read, parsed and regex-scanned bytes
                    # an attacker controls, and `_scan_agent`'s uncontained
                    # `path.parent / system_prompt_path` made a planted manifest a read oracle
                    # whose matched snippets persist into `<scigent_home>/quarantine/`.
                    #
                    # The forensic trail that bought was evidence about a lane that no longer
                    # exists in production. Under the opt-in the full pipeline still runs, which
                    # is where those guarantees are now pinned.
                    if label != "bundled" and not authoring_enabled:
                        logger.error(
                            "agents_registry: refusing authored persona manifest %s (%r root) — the "
                            "registry loads bundled personas only. Set %s=1 to re-enable the authored "
                            "lane (SOFT-2399); doing so re-opens SOFT-2380/2381/2382.",
                            path,
                            label,
                            self.config.agents_authoring_env,
                        )
                        self.refused_roots.append(RefusedFile(path=str(path), root=label))
                        continue
                    if label == "bundled":
                        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
                        manifest = AgentManifest(**raw)
                        require_valid_skill_embed(manifest, path)
                        # SOFT-2400: no try/except wraps this branch, so this raises straight out
                        # of AgentsRegistry.__init__ — a shipped persona missing its capability
                        # posture fails the build. Deliberately NOT in the authored (else) branch
                        # below: that branch's except Exception would just swallow it into a
                        # warning, and authored-root enforcement is SOFT-2399's territory.
                        _require_bundled_capability_profile(manifest, path)
                    else:
                        try:
                            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
                            manifest = AgentManifest(**raw)
                        except Exception:  # noqa: BLE001 — one bad manifest must not nuke the registry
                            logger.warning("agents_registry: skipping unparseable manifest %s", path, exc_info=True)
                            continue
                        try:
                            require_valid_skill_embed(manifest, path)
                        except Exception as exc:  # noqa: BLE001 — invalid embeds skip only this authored manifest
                            logger.warning(
                                "agents_registry: skipping manifest with invalid skill_embed",
                                extra={
                                    "event": "skill_embed_validation_failed",
                                    "persona": manifest.name,
                                    "manifest_path": str(path),
                                    "offending_skill_names": getattr(
                                        exc,
                                        "offending_names",
                                        tuple(manifest.skill_embed),
                                    ),
                                },
                                exc_info=True,
                            )
                            continue
                        # LOAD-time scan of the AGENT.yaml AND its system_prompt body
                        # (d2.4): a critical finding in either quarantines the persona.
                        blocked = self._scan_agent(path, manifest)
                        if blocked is not None:
                            quarantine(blocked, config=self.config)
                            self.quarantined.append(blocked)
                            logger.warning(
                                "agents_registry: quarantined agent %r from %r root (%s)", manifest.name, label, path
                            )
                            continue
                        # A persona id the runtime already uses for itself but ships no
                        # manifest for. Keep-first below cannot defend it — there is no
                        # first — so refuse it here, on authored roots only (a future
                        # bundled manifest for the name stays legitimate). SOFT-2359.
                        if manifest.name in _RESERVED_PERSONA_NAMES:
                            logger.error(
                                "agents_registry: persona %r at %s (%r root) uses a reserved system "
                                "persona name — refusing it. Reserved names identify personas the "
                                "runtime creates itself; choose another name.",
                                manifest.name,
                                path,
                                label,
                            )
                            self.collisions.append(
                                CollisionRecord(
                                    name=manifest.name,
                                    reason="reserved",
                                    root=label,
                                    dropped=str(path),
                                    kept=None,  # nothing was serving this name — no survivor
                                )
                            )
                            continue
                    # Persona names are globally unique and KEEP-FIRST. The registry keys by
                    # name, so a duplicate would silently shadow the earlier persona — and a
                    # persona manifest is an authorization boundary (tool_scope / tool_reachable
                    # / skill_scope), so the shadow would inherit the victim's identity while
                    # choosing its own limits. Roots load bundled -> user -> project, so
                    # keep-first means BUNDLED WINS; it equally stops project-shadows-user and
                    # two same-`name:` files inside one root. Mirrors ToolsRegistry's guard.
                    # (Contrast SkillsIndex, where project > user > bundled shadowing is a
                    # deliberate ADR'd feature: a skill body is prose, a persona is authority.)
                    if manifest.name in self._manifests:
                        # `_manifests` and `_manifest_files` are written together below and
                        # cleared together above, so this lookup always hits.
                        kept = self._manifest_files[manifest.name]
                        logger.error(
                            "agents_registry: persona %r at %s collides with %s — keeping the first, "
                            "dropping this one. A user/project manifest must not shadow a bundled "
                            "persona; rename it. Persona names must be globally unique.",
                            manifest.name,
                            path,
                            kept,
                        )
                        self.collisions.append(
                            CollisionRecord(
                                name=manifest.name,
                                reason="duplicate",
                                root=label,
                                dropped=str(path),
                                kept=kept,
                            )
                        )
                        continue
                    # SOFT-2399 AC 4: a system persona identity outlives its manifest file.
                    # Reached only when keep-first did NOT fire, i.e. nothing is currently
                    # serving the name — which is exactly the case keep-first cannot defend
                    # (the bundled YAML was retired or consolidated). Ordering is load-bearing:
                    # placed BEFORE the collision guard this would report `reserved` with
                    # `kept=None` while a bundled manifest was still serving the name, which
                    # would be a lie. Both directions are pinned by test.
                    if label != "bundled" and manifest.name in _SYSTEM_PERSONA_NAMES:
                        logger.error(
                            "agents_registry: persona %r at %s (%r root) claims a system persona "
                            "identity — refusing it. The runtime uses this name for itself (it is the "
                            "default `sessions.active_agent_id` for `scigent_host`, or a review/synthesis "
                            "role), so minting a manifest for it would re-privilege sessions already "
                            "on disk. Choose another name.",
                            manifest.name,
                            path,
                            label,
                        )
                        self.collisions.append(
                            CollisionRecord(
                                name=manifest.name,
                                reason="reserved",
                                root=label,
                                dropped=str(path),
                                kept=None,  # keep-first did not fire, so nothing is serving it
                            )
                        )
                        continue
                    if label != "bundled":
                        # AFTER the collision guard on purpose: a dropped manifest must not
                        # also emit "persona X omits tool_reachable — binding to []", which
                        # would send an operator debugging "X has no tools" to a file that
                        # never loaded.
                        manifest = _bind_authored_reach(manifest, path=path, label=label)
                        manifest = _strip_authored_root_selectable(manifest, path=path, label=label)
                    self._manifests[manifest.name] = manifest
                    self._manifest_files[manifest.name] = str(path)

    def _scan_agent(self, path, manifest: AgentManifest) -> ScanResult | None:
        """Scan a non-bundled AGENT.yaml and its prompt bodies (``system_prompt_path`` and
        ``completion_rubric_path``); return the first blocking ScanResult (critical) or None. Each
        body path resolves relative to the manifest's own directory (authored personas are
        self-contained)."""
        from scigent.kernel.extension_guard import scan_extension

        result = scan_extension(path, "agent", name=manifest.name)
        if result.blocked:
            return result
        for rel in (manifest.system_prompt_path, manifest.completion_rubric_path):
            if not rel:
                continue
            body = path.parent / rel
            if body.exists():
                body_result = scan_extension(body, "agent", name=manifest.name)
                if body_result.blocked:
                    return body_result
        return None

    def list_quarantined(self) -> list[ScanResult]:
        """ScanResults for agent personas refused at load (critical findings)."""
        with self._lock:
            return list(self.quarantined)

    def list_collisions(self) -> list[CollisionRecord]:
        """Personas refused at load for an identity reason — see :class:`CollisionRecord`.

        The sibling of :meth:`list_quarantined`, which covers *content* refusals. Exists
        because a log line is not an inspectable outcome: ``scigent/`` never configures logging,
        so the ``logger.error`` these refusals emit reaches only ``logging.lastResort``.
        ``scigent doctor`` reads this to surface the count.

        Does **not** cover the authored-reach binding — that admits the persona rather than
        refusing it (see :func:`_bind_authored_reach`) and surfaces only as a log line.
        """
        with self._lock:
            return list(self.collisions)  # records are frozen; a shallow copy is full isolation

    def list_refused_roots(self) -> list[RefusedFile]:
        """Manifests refused because they came from an authored root — see :class:`RefusedFile`.

        The third sibling of :meth:`list_quarantined` (content refusals) and
        :meth:`list_collisions` (identity refusals). Exists for the same reason they do: a log
        line is not an inspectable outcome, because ``scigent/`` never configures logging, so the
        ``logger.error`` these refusals emit reaches only ``logging.lastResort``. ``scigent doctor``
        reads this to surface the count.
        """
        with self._lock:
            return list(self.refused_roots)  # records are frozen; a shallow copy is full isolation

    def source_path(self, name: str) -> str | None:
        """The on-disk path a persona's manifest was loaded from (or ``None`` if unknown).

        Signature-identical to :meth:`scigent.tools.registry.ToolsRegistry.source_path`. With
        three unioned roots and a keep-first collision policy, "which file is serving this
        persona" is no longer answerable from the name alone.
        """
        with self._lock:
            return self._manifest_files.get(name)

    def is_bundled(self, name: str) -> bool:
        """True when ``name`` is served from the trusted shipped-manifest root.

        Reviewer-facing persona evidence must not be authored by the reviewed party.
        Missing or unresolvable provenance therefore fails closed as non-bundled.
        """
        source = self.source_path(name)
        if not source:
            return False
        try:
            return Path(source).resolve().is_relative_to(Path(self.config.agents_bundled_dir).resolve())
        except Exception:  # noqa: BLE001 — path faults must not break the entry gate
            return False

    def list_all(self) -> list[AgentManifest]:
        with self._lock:
            return list(self._manifests.values())

    def get(self, name: str) -> AgentManifest | None:
        with self._lock:
            return self._manifests.get(name)

    def delegatable_specialists(self) -> list[AgentManifest]:
        """The personas a host may delegate to: the ``"specialist"``-tagged manifests, name-sorted.

        The single authoritative "what is delegatable" predicate (SOFT-1514 capstone) — reused by the
        host's persona-catalog prompt layer (``kernel/agent._build_system_prompt``) AND the
        persona-resolution gate (``delegation/spawn._run_one_brief``). Excludes the host, the reviewers,
        the supervisor, and the synth writer (none carry the ``"specialist"`` tag). Name-sorted so the
        rendered prompt catalog is deterministic + byte-stable.
        """
        with self._lock:
            return sorted(
                (m for m in self._manifests.values() if "specialist" in m.tags),
                key=lambda m: m.name,
            )

    def root_selectable_personas(self) -> list[AgentManifest]:
        """The personas a user may start a root session as (``root_selectable``), name-sorted.

        Equal by test to ``kernel/host_session.ROOT_PERSONAS``; a UI persona picker reads this.
        """
        with self._lock:
            return sorted((m for m in self._manifests.values() if m.root_selectable), key=lambda m: m.name)

    def slash_to_agent(self, slash: str) -> AgentManifest | None:
        with self._lock:
            for m in self._manifests.values():
                if m.slash == slash:
                    return m
        return None

    def system_prompt_for(self, name: str) -> str | None:
        """Read an agent's system prompt from its ``system_prompt_path``.

        Resolves ``system_prompt_path`` relative to the directory of the manifest **actually
        serving this persona** (:meth:`source_path`), and refuses a path that escapes that
        directory. Returns ``None`` (never raises) when there is no manifest, no path declared,
        the file is missing, or the resolved path is out of root — so a caller can fall back to
        an inline default prompt.

        **SOFT-2381.** This used to resolve against ``config.agents_bundled_dir`` regardless of
        where the manifest came from, with no containment check. Two defects fell out of that
        single line:

        * The file SCANNED was never the file LOADED. ``_scan_agent`` resolves the body against
          the manifest's own directory, so for an authored persona a ``../``-escaping path read
          arbitrary text **verbatim into the L2 identity layer, unscanned**. For a
          prompt-injection payload, "read into L2" and "executed" are the same outcome.
        * The everyday consequence: an authored persona's ``prompt.md`` sitting *beside* its
          YAML was looked for under ``_bundled/``, never found, and the persona silently wore
          the **host** identity instead of its own.

        Resolving against the serving manifest's directory fixes both and is a no-op for
        bundled personas, whose manifests are flat in ``agents_bundled_dir`` (pinned by
        ``test_bundled_manifests_are_flat_in_the_bundled_root`` — ``_reload`` enumerates with
        ``rglob``, which would otherwise permit a subdirectory and silently reintroduce the
        divergence).

        Containment uses ``os.path.realpath`` on both sides, so a **symlink** pointing out of
        the root is refused too — rejecting ``..`` textually would miss it.
        """
        manifest = self.get(name)
        if manifest is None or not manifest.system_prompt_path:
            return None
        return self._read_contained_asset(
            name,
            "system_prompt_path",
            manifest.system_prompt_path,
            consequence="the persona will fall back to the host identity while keeping its own tool scope",
        )

    def completion_rubric_for(self, name: str) -> str | None:
        """The completion-review rubric REVIEW persona ``name`` supplies (SOFT-2707).

        A worker's ``completion_review_rubric`` names a review persona; this resolves it to rubric
        text: the persona's ``completion_rubric_path`` asset when declared (``reviewer`` — whose
        system prompt is the entry-gate PLAN rubric and must never grade a finished deliverable),
        else its ``system_prompt_path`` asset. Both resolve and are contained exactly as :meth:`system_prompt_for` resolves.

        Returns ``None`` (never raises) when the persona is unknown, is not a review agent, declares
        no asset, or the asset is unreadable / out of root — the completion cycle then falls back to
        its generic inline report-shaped rubric. A non-review persona is refused on purpose: a
        worker's identity prompt is not a grading rubric.
        """
        manifest = self.get(name)
        if manifest is None or not manifest.is_review_agent:
            return None
        if manifest.completion_rubric_path:
            return self._read_contained_asset(
                name,
                "completion_rubric_path",
                manifest.completion_rubric_path,
                consequence="the completion cycle will fall back to its generic inline rubric",
            )
        return self.system_prompt_for(name)

    def _read_contained_asset(self, name: str, field: str, rel: str, *, consequence: str) -> str | None:
        """Read persona ``name``'s prompt asset ``rel`` (declared by manifest ``field``), contained
        to the directory of the manifest actually serving it. ``None`` on any refusal or failure;
        see :meth:`system_prompt_for` for why each branch exists."""
        serving = self.source_path(name)
        if serving is None:
            # No provenance means no root to contain against, so there is nothing safe to
            # resolve. Fail closed rather than falling back to a fixed directory.
            return None
        root = Path(os.path.realpath(Path(serving).parent))
        path = Path(os.path.realpath(root / rel))
        # `root not in path.parents` alone, deliberately: an earlier version also allowed
        # `path == root`, so a `system_prompt_path` like "sub/.." resolved to the directory itself
        # and then died in the OSError branch below with no diagnostic. A prompt body is a file.
        if root not in path.parents:
            logger.error(
                "agents_registry: persona %r declares %s %r which resolves outside its "
                "own root (%s) — refusing to read it. A prompt body is read verbatim into the identity "
                "layer, so an out-of-root path is an injection channel, not a convenience.",
                name,
                field,
                rel,
                root,
            )
            return None
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            # Logged because this was the ONE `None` branch here that said nothing, and `None`
            # makes the kernel fall back to the HOST identity — so a persona keeps its own
            # authority while wearing the most capable instruction set in the system. A missing
            # `prompts/` directory (an incomplete wheel) reaches exactly here.
            logger.error(
                "agents_registry: persona %r declares %s %r but reading %s failed "
                "(%s) — %s. Check the install is complete.",
                name,
                field,
                rel,
                path,
                exc,
                consequence,
            )
            return None


_REGISTRY: AgentsRegistry | None = None
_LOCK = threading.RLock()


def get_agents_registry(config: ScigentConfig | None = None) -> AgentsRegistry:
    global _REGISTRY
    with _LOCK:
        if _REGISTRY is None:
            _REGISTRY = AgentsRegistry(config=config)
        return _REGISTRY


def validate_persona(name: str | None, *, config: ScigentConfig | None = None) -> str | None:
    """Validate a pinnable persona name against the agents registry (SOFT-1919).

    The registry is the source of truth for valid personas, so this lives here — shared by the
    livetest suite loader and the ``scigent livetest run`` admin command so a persona typo
    fails identically at every entry point. ``None`` is the host default and always passes.

    Parameters
    ----------
    name
        Persona id to validate, or ``None`` for the ``scigent_host`` default.
    config
        Optional ``ScigentConfig``; defaults to the process config.

    Returns
    -------
    str | None
        ``name`` unchanged when valid (``None`` stays ``None``).

    Raises
    ------
    ValueError
        If ``name`` is a non-empty string that resolves to no registered persona.
    """
    if name is None:
        return None
    if get_agents_registry(config).get(name) is None:
        raise ValueError(f"unknown persona {name!r} — not a registered agent")
    return name


def apply_scope(scope: list[str], items: list) -> list:
    """Filter ``items`` against a scope sentinel list.

    Sentinels: ``["*"]`` passes everything through unchanged; ``[]`` returns the
    empty list; an explicit name list keeps only items whose ``.name`` is in the
    set (unknown names are silently dropped so a stale manifest can't break the
    kernel). Input order is always preserved — the scope is an allowlist, not a
    sequence — and the ``["*"]`` branch returns an order-preserving copy, which
    keeps the host system prompt byte-stable.

    Parameters
    ----------
    scope : list[str]
        Sentinel list: ``["*"]`` (all), ``[]`` (none), or explicit ``.name`` values.
    items : list
        Objects each exposing a ``.name`` attribute (e.g. ``ToolSpec``, ``SkillEntry``).

    Returns
    -------
    list
        The filtered items, in their original input order.
    """
    if scope == ["*"]:
        return list(items)
    if not scope:
        return []
    allowed = set(scope)
    return [it for it in items if it.name in allowed]


def effective_tool_scope(manifest: AgentManifest) -> list[str]:
    """The persona's DECLARED ``tool_scope`` plus any tools its profile registers directly.

    For a profile in :data:`~scigent.agents.capability_policy.DIRECT_REGISTER_PROFILES`
    (``orchestrator`` today) this unions in every ``always_available`` registry manifest, so those
    tools are advertised with a real schema instead of surfacing only as truncated one-liners in a
    ``find_tools`` listing. For every other profile it returns ``manifest.tool_scope`` unchanged.

    Every other non-inert profile gets :data:`~scigent.agents.capability_policy.UNIVERSAL_SESSION_TOOLS`
    (the ``ledger`` tool: each session reads/writes only its own ledger) unioned in the same way;
    ``inert`` (prompt-only) personas are returned unchanged.

    This is the SINGLE definition of a persona's advertised name set. Both the resolution seams
    (``ToolsRegistry.resolve_scope`` callers in ``scigent/gateway/runner.py`` and
    ``scigent/delegation/spawn.py``) and the kernel's narrowing filter (:func:`apply_tool_scope`) read
    it. That symmetry is load-bearing rather than tidiness: resolving an expanded set while
    narrowing against the raw ``tool_scope`` would have the kernel filter the unioned tools straight
    back out, leaving the union silently inert.

    The ``["*"]`` sentinel short-circuits — it already means "every tool", so a union cannot widen
    it, and rewriting it into an explicit 222-name list would destroy the sentinel that
    :func:`apply_scope` and ``resolve_scope`` both branch on.

    Reads the registry INDEX (``list_all``), never ``to_tool_spec``, so no tool implementation is
    imported to answer the question. Environment gates (opted-in credentials, optional extras) are NOT
    applied here — ``resolve_scope`` applies them downstream, so a name unioned in on a machine
    that cannot run it is dropped at resolution exactly like a declared one.

    Parameters
    ----------
    manifest
        The persona manifest. Read for ``tool_scope`` and ``capability_profile``.

    Returns
    -------
    list[str]
        The effective advertised name list. Declared names keep their manifest order and come
        first; unioned names follow, sorted, so the host system prompt stays byte-stable.
    """
    # Local import: scigent.tools.registry imports ToolSpec from scigent.kernel.agent, which imports this
    # module — a module-level import here would close that cycle. Mirrors _reachable_lookup.
    from scigent.tools.registry import get_tools_registry

    from .capability_policy import DIRECT_REGISTER_PROFILES, UNIVERSAL_SESSION_TOOLS, UNIVERSAL_TOOL_EXEMPT_PROFILES

    scope = manifest.tool_scope
    if scope == ["*"]:
        return scope
    profile = getattr(manifest, "capability_profile", None)
    declared = set(scope)
    if profile in DIRECT_REGISTER_PROFILES:
        extra = sorted(m.name for m in get_tools_registry().list_all() if m.always_available and m.name not in declared)
        return [*scope, *extra]
    if profile in UNIVERSAL_TOOL_EXEMPT_PROFILES:
        return scope
    # Every other tool-bearing persona: the universal per-session tools (the session ledger).
    known = {m.name for m in get_tools_registry().list_all()}
    universal = sorted(name for name in UNIVERSAL_SESSION_TOOLS if name in known and name not in declared)
    return [*scope, *universal] if universal else scope


def apply_tool_scope(manifest: AgentManifest, tools: list) -> list:
    """Filter ``tools`` against the persona's :func:`effective_tool_scope` (see :func:`apply_scope`).

    Deliberately NOT ``manifest.tool_scope`` — see :func:`effective_tool_scope` for why narrowing
    must read the same set that resolution widened.
    """
    return apply_scope(effective_tool_scope(manifest), tools)


def apply_tool_reachable(manifest: AgentManifest, tools: list) -> list:
    """Filter ``tools`` against ``manifest.tool_reachable`` — the T3 reachability allowlist
    that gates the worker's ``request_tool`` / ``find_tools`` lookup (SOFT-1528). Soft default
    ``["*"]`` reaches everything; a hard-bounded persona mirrors its ``tool_scope`` here so its
    identity is its authorization boundary. See :func:`apply_scope`."""
    return apply_scope(manifest.tool_reachable, tools)


def apply_skill_scope(manifest: AgentManifest, entries: list) -> list:
    """Filter skill-index ``entries`` against ``manifest.skill_scope`` (see :func:`apply_scope`)."""
    return apply_scope(manifest.skill_scope, entries)

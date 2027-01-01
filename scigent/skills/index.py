"""Skills index — scan bundled + per-user + per-project ``skills/`` roots for
SKILL.md files; parse frontmatter only.

Three roots are unioned into one logical registry (ADR 2026-06-06 skill write
model): the read-only package ``_bundled/`` plus the home-anchored config roots
``~/.scigent/users/<user>/skills/`` and ``~/.scigent/users/<user>/projects/<project>/skills/``. Entries are keyed by ``(root, name)``;
name/slash collisions resolve by precedence ``project > user > bundled``. Skills
carrying ``status: draft`` frontmatter are excluded — they become live only via
``skill_promote`` (f2). The L1 spec's 3-layer cache (LRU → disk snapshot → FS scan)
is still deferred to Plan 03 Task 3.3; this is the FS-scan tier only.
"""

from __future__ import annotations

import logging
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import yaml
from pydantic import BaseModel, Field

from scigent.config import ScigentConfig

# Module-level, not lazy: ``scope_sink`` is a leaf (it imports only ``contextvars`` at
# runtime — ``SkillScope`` is TYPE_CHECKING-only there), so it cannot cycle back into this
# module, and ``consult_skill_for`` runs on the tool-serve path where a per-call import
# would be pure overhead. Contrast ``skill_for_data_class``'s lazy ``content_guard`` import,
# which IS cyclic and has to stay deferred.
from scigent.skills.scope_sink import current_skill_scope

if TYPE_CHECKING:  # lazy at runtime — avoid a skills <-> kernel import cycle
    from scigent.kernel.extension_guard import ScanResult

logger = logging.getLogger(__name__)

SkillRoot = Literal["bundled", "user", "project"]

# Highest precedence first: a project-local skill shadows a user-global one,
# which shadows a bundled one (ADR: "customize a bundled recipe").
_PRECEDENCE: tuple[SkillRoot, ...] = ("project", "user", "bundled")

# HP-6 / SOFT-2227 — provenance data-class grammar. A data class is a machine key emitted
# by a tool manifest (``data_class:``) and claimed by a skill (``covers:``); it is NEVER
# free text, so the grammar is deliberately narrow: lowercase, digits, underscores, max 64.
# Matching is EXACT — no strip, no case-fold, no fuzzy fallback (AC1: the producer emits
# the key, the consumer never guesses it). The resolved value is also interpolated into
# TRUSTED prompt text, so a narrow grammar is a containment boundary, not just tidiness.
# ``fullmatch`` below, not ``match``: Python's ``$`` also matches immediately BEFORE a terminal
# newline, so a key like ``"bad\n"`` would otherwise validate and be carried through (diff review,
# Codex F3).
_DATA_CLASS_RE = re.compile(r"[a-z0-9][a-z0-9_]{0,63}")


def normalize_data_class(value: object) -> str | None:
    """Return *value* if it is a well-formed data-class key, else ``None``.

    Total over every input: a non-str (``None``/int/list/dict — a list or dict would raise
    ``TypeError: unhashable`` if it reached a dict-keyed lookup), an empty/whitespace
    string, a case variant, a whitespace-padded key, or an over-length key all return
    ``None`` rather than raising. This is the single validation point shared by the
    manifest side (``ToolSpec.data_class``) and the skill side (``covers:``).
    """
    if not isinstance(value, str) or _DATA_CLASS_RE.fullmatch(value) is None:
        return None
    return value


def consult_skill_for(data_class: object) -> str | None:
    """Covering-skill name for a tool's declared ``data_class``, or ``None`` (HP-6/SOFT-2227).

    The single resolver every serve seam calls, so the api / worker-MCP / request-tool paths
    can never drift apart. Seams pass the DATA CLASS (not a precomputed skill name) and
    resolve here at serve time, so a skills-index reload propagates to all of them at once
    rather than leaving one seam holding a stale mapping.

    **Scoped (SOFT-2286, B5).** A hint is emitted iff the named skill is loadable by THIS
    session. The filter lives here, in the shared resolver, rather than at each of the six
    emit seams (``kernel/agent.py`` ×2, ``providers/claude_code.py`` ×2,
    ``tools/mcp_server.py`` ×2) — filtering at the seams is the drift this function
    exists to prevent, and a seventh seam inherits the check by construction.

    Why it must be scoped: the resolved name is interpolated into the **trusted** region of
    the tool envelope as "⚠ Consult the ``{skill}`` playbook (load_skill) before
    interpreting". Unfiltered, that (a) disclosed an out-of-scope — possibly
    ``DEVELOPER_ONLY`` — skill name, and (b) once B1–B4 closed the read paths, became a
    dead-end instruction *the authorization fix itself created*: the envelope told a persona
    to ``load_skill`` a name the new filter would refuse. (b) was measured live on
    Databricks against ``lit_search``: the persona obeyed, burned four ``find_tools`` and
    four ``expand_tool_result`` calls, was refused at turn 7, then withheld its analysis
    because it could not see the foot-guns the advisory warned of — 7 iterations / 33.4s
    against ~2 / 12s for a clean denial.

    **Fail-closed**, matching ``load_skill``: an unpublished scope yields no hint. All six
    seams run inside a turn, where ``run_conversation`` has published authority (verified by
    instrumenting a real turn, not assumed), so this costs nothing in production — and an
    absent advisory is always safe, which is precisely why fail-closed is affordable here.

    Never raises: a malformed key, a failing index, **or a failing scope check** degrades to
    "no hint", because a provenance advisory must never be able to break the tool call it
    decorates.
    """
    key = normalize_data_class(data_class)
    if key is None:
        return None
    try:
        index = get_skills_index()
        name = index.skill_for_data_class(key)
        if name is None:
            return None
        scope = current_skill_scope()
        # ``resolve`` (exact NAME match), deliberately NOT ``allows``/``resolve_slash``.
        # ``skill_for_data_class`` returns a NAME, and ``load_skill`` resolves a name with
        # exactly this call — so using it here makes the hint's predicate identical, by
        # construction, to the check the persona will actually hit. ``resolve_slash`` matches
        # ``.slash`` BEFORE ``.name``, so a visible skill whose slash equals a hidden skill's
        # name would report "loadable" for a name ``load_skill`` then refuses — reinstating
        # the dead-end advisory this filter exists to remove.
        if scope is None or scope.resolve(name, index=index) is None:
            return None
        return name
    except Exception:  # noqa: BLE001 — an advisory must never break a tool call
        logger.warning("skills_index: consult-skill lookup failed for data_class %r", key, exc_info=True)
        return None


def _parse_covers(raw: object) -> list[str]:
    """Parse a skill's ``covers:`` frontmatter into validated data-class keys.

    STRICT by design (AC2 "malformed metadata → no hint"): only a ``list`` of
    well-formed strings claims anything. A scalar (``covers: nci60_gi50``), a null, a
    mapping, or ANY malformed member rejects the WHOLE claim and yields ``[]``. Coercing a
    scalar into a one-element list was considered and rejected — it would turn malformed
    input into a valid claim, and a bare string would otherwise iterate character-wise.
    Duplicates within one list collapse (AC2 "duplicate keys dedup to one hint").
    """
    if not isinstance(raw, list):
        return []
    keys: list[str] = []
    for item in raw:
        key = normalize_data_class(item)
        if key is None:
            return []  # one bad member invalidates the whole claim — never partial-trust
        keys.append(key)
    return list(dict.fromkeys(keys))


# SOFT-2287 — registry tool-name grammar for ``required_tools:``. Deliberately NOT
# ``_DATA_CLASS_RE``: that one is a provenance-key grammar and the two are free to diverge.
# Admits every one of the shipped registry names, including the double-underscore family
# (``network__ppi_analysis``). Anchored with ``fullmatch`` below, and ``$`` is avoided for the
# same reason ``_DATA_CLASS_RE`` avoids it — Python's ``$`` also matches before a terminal
# newline, so ``"query_compound\n"`` would otherwise validate.
_TOOL_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_]{0,63}")

# Sentinel separating an ABSENT ``required_tools:`` key from an explicit null (the key
# written with nothing after it). ``fm.get(name)`` collapses the two and both are
# fail-closed ``None`` — but only the second is a curation typo, and it is the SILENCE on
# a legitimate omission that makes the warning on a malformed value diagnostic at all
# (review finding F5).
_MISSING = object()


def normalize_tool_name(value: object) -> str | None:
    """Return an exact registry tool name, or ``None`` for malformed input."""
    if not isinstance(value, str) or _TOOL_NAME_RE.fullmatch(value) is None:
        return None
    return value


def _parse_required_tools(raw: object = _MISSING, *, path: Path | None = None) -> list[str] | None:
    """Parse a skill's ``required_tools:`` frontmatter (SOFT-2287).

    Returns the declared tool names, ``[]`` for an explicit empty declaration, or ``None``.

    ``None`` vs ``[]`` is the load-bearing distinction and the reason this returns an
    Optional rather than defaulting to ``[]`` like :func:`_parse_covers`:

    * ``None`` — the key is ABSENT, or its value is malformed. The ownership tripwire treats
      this as "no persona may scope this skill".
    * ``[]``   — the author DECLARED that the skill needs no tools. Freely scopeable.

    Collapsing them would make the ownership rule vacuously true for every undeclared skill,
    because ``set() <= anything``. That is the "authority defaults fail closed" rule: omission
    must never read as a grant.

    STRICT, mirroring :func:`_parse_covers`: a non-list, or ANY malformed member, rejects the
    WHOLE claim. Partial-trust is the failure mode to avoid — silently dropping a bad member
    would ship a claim NARROWER than the author wrote, which then satisfies an ownership check
    it should not. A malformed value is LOGGED, because a curation typo and an omission both
    resolve to ``None`` and the tripwire's "you did not declare it" message is misleading for
    the former.

    An ABSENT key is the only silent path to ``None``. An explicit null falls through to the
    non-list branch and warns like any other malformed value, because ``required_tools:``
    written with nothing after it is a typo, not a decision — the deliberate way to say "needs
    no tools" is ``[]``.

    This remains a curation contract, not an authorization boundary: ``load_skill`` does not
    consult it and callers gain no tool authority from it. The kernel may read valid bundled
    declarations to route first required-tool use, preferring a unique curated ``auto_inject``
    match and falling back to uniqueness across ``required_tools`` declarations.
    """
    if raw is _MISSING:
        return None
    if not isinstance(raw, list):
        logger.warning(
            "skills_index: required_tools must be a list, got %s (%s) — treating as UNDECLARED",
            type(raw).__name__,
            path or "<unknown skill>",
        )
        return None
    names: list[str] = []
    for item in raw:
        if normalize_tool_name(item) is None:
            logger.warning(
                "skills_index: required_tools member %r is malformed (%s) — rejecting the WHOLE "
                "claim and treating the skill as UNDECLARED",
                item,
                path or "<unknown skill>",
            )
            return None
        names.append(item)
    return list(dict.fromkeys(names))


def _parse_auto_inject(raw: object = _MISSING, *, path: Path | None = None) -> bool:
    """Parse the curated ``auto_inject:`` preference bit.

    Omission is the normal disabled posture and is silent. The only enabling value is the exact
    YAML boolean ``true``; every other authored value warns and remains disabled so malformed
    metadata can never become a routing grant through coercion.
    """
    if raw is _MISSING:
        return False
    if raw is True:
        return True
    logger.warning(
        "skills_index: auto_inject must be the YAML boolean true, got %r (%s) — treating as disabled",
        raw,
        path or "<unknown skill>",
    )
    return False


def _parse_user_only(raw: object = _MISSING, *, path: Path | None = None) -> bool:
    """Parse the restrictive ``user_only:`` bit.

    Omission preserves the legacy model-loadable posture. Exact YAML ``true`` restricts
    the skill to explicit user invocation. Every other present value also restricts and
    warns: malformed authority metadata must fail toward less model authority.
    """
    if raw is _MISSING:
        return False
    if raw is True:
        return True
    logger.warning(
        "skills_index: user_only must be the YAML boolean true, got %r (%s) — treating as restricted",
        raw,
        path or "<unknown skill>",
    )
    return True


def _parse_governs_tools(raw: object = _MISSING, *, path: Path | None = None) -> list[str]:
    """Parse the optional primary-procedure tool claim used by the runtime gate.

    Absence is the ordinary quiet ``[]`` case. An explicit malformed shape or member rejects
    the whole claim and warns; a partial map would be more dangerous than no map because it could
    demote a manual without reliably delivering it.
    """
    if raw is _MISSING:
        return []
    if not isinstance(raw, list):
        logger.warning(
            "skills_index: governs_tools must be a list, got %s (%s) — rejecting the WHOLE claim",
            type(raw).__name__,
            path or "<unknown skill>",
        )
        return []
    names: list[str] = []
    for item in raw:
        name = normalize_tool_name(item)
        if name is None:
            logger.warning(
                "skills_index: governs_tools member %r is malformed (%s) — rejecting the WHOLE claim",
                item,
                path or "<unknown skill>",
            )
            return []
        names.append(name)
    return list(dict.fromkeys(names))


class SkillEntry(BaseModel):
    name: str
    slash: str | None
    description: str
    path: Path
    root: SkillRoot
    domain: str = "general"
    tags: list[str] = Field(default_factory=list)
    # Provenance data classes this skill is the covering playbook for (HP-6 / SOFT-2227).
    # Parsed strictly via :func:`_parse_covers`; drives :meth:`SkillsIndex.skill_for_data_class`.
    covers: list[str] = Field(default_factory=list)
    # Tools this skill's own primary procedure calls DIRECTLY (SOFT-2287). ``None`` means
    # UNDECLARED (no persona may scope it); ``[]`` means declared tool-free. See
    # :func:`_parse_required_tools` for why this is Optional rather than a defaulted list.
    required_tools: list[str] | None = None
    # Curated routing preference among bundled skills that declare the same required tool.
    # Omission and every value other than exact YAML boolean ``true`` fail closed to False.
    auto_inject: bool = False
    # Explicit user invocation remains visible while model-initiated discovery/loading is denied.
    user_only: bool = False
    # Tools for which this skill is the authored singular primary procedure (SOFT-3395).
    # Runtime gating reads this field; it never inverts ``required_tools``.
    governs_tools: list[str] = Field(default_factory=list)


class SkillsIndex:
    """Filesystem scan of the unioned skill roots for one (user, project) partition."""

    def __init__(
        self,
        config: ScigentConfig | None = None,
        user_id: str = "local",
        project_id: str = "default",
    ) -> None:
        self.config = config or ScigentConfig.from_env()
        # String names drive filesystem roots (skills_user_dir/skills_project_dir); the integer
        # FK ids are for skill_usage telemetry writes. Read-only either way — the partition is
        # established at session init, never by the index — and left as None while this partition
        # has no row, in which case _record_use skips the bump (see _resolve_partition_ints for
        # why the resolution is retried rather than latched here).
        self.user_id = user_id
        self.project_id = project_id
        self.user_id_int: int | None = None
        self.project_id_int: int | None = None
        self._resolve_partition_ints()
        self._lock = threading.RLock()
        self._entries: dict[tuple[str, str], SkillEntry] = {}
        self.quarantined: list[ScanResult] = []
        self._reload()

    def _resolve_partition_ints(self) -> tuple[int | None, int | None]:
        """Resolve (and memoize on the instance) this partition's integer FK ids.

        Re-attempted while UNRESOLVED rather than latched once at construction (SOFT-3175).
        The index is now cached per partition (:func:`get_skills_index`), so an instance can
        legitimately outlive the moment its partition was registered — a project row is minted
        at session init, and an index built before that (a direct ``create_skill``, a CLI probe)
        would otherwise carry ``None`` for its whole life and silently drop every ``skill_usage``
        write for that project. ``resolve_ids`` is LRU-memoized and only caches a FULLY-resolved
        pair, so the retry costs one indexed SELECT while the partition genuinely does not exist
        and nothing once it does.
        """
        if self.user_id_int is not None and self.project_id_int is not None:
            return self.user_id_int, self.project_id_int
        from scigent import resolve_ids
        from scigent.state.db import get_state_db

        try:
            self.user_id_int, self.project_id_int = resolve_ids(
                self.user_id, self.project_id, state_db=get_state_db(self.config)
            )
        except Exception:  # DB-less index (pure filesystem scan) still builds
            self.user_id_int = None
            self.project_id_int = None
        return self.user_id_int, self.project_id_int

    def _reload(self) -> None:
        with self._lock:
            self._entries.clear()
            self.quarantined = []
            roots: list[tuple[SkillRoot, Path]] = [
                ("bundled", self.config.skills_bundled_dir),
                ("user", self.config.skills_user_dir(self.user_id)),
                ("project", self.config.skills_project_dir(self.user_id, self.project_id)),
            ]
            for label, root_dir in roots:
                if not root_dir.exists():
                    continue
                for path in self._iter_skill_files(root_dir):
                    entry = self._parse_skill_file(path, label)
                    if entry is None:
                        continue
                    # LOAD-time safety scan (d2.4): a non-bundled skill with a
                    # critical finding is quarantined and never indexed. Bundled
                    # skills are scan-exempt (SCIGENT's own shipped extensions).
                    if label != "bundled" and self._quarantine_if_critical(path, entry.name, label):
                        continue
                    key = (label, entry.name)
                    if key in self._entries:
                        logger.warning(
                            "skills_index: duplicate skill %r in root %r; %s shadows the earlier file",
                            entry.name,
                            label,
                            path,
                        )
                    self._entries[key] = entry

    def _quarantine_if_critical(self, path: Path, name: str, label: SkillRoot) -> bool:
        """Scan a non-bundled skill; quarantine + record it if critical. Returns True if blocked."""
        from scigent.kernel.extension_guard import quarantine, scan_extension

        result = scan_extension(path, "skill", name=name)
        if result.blocked:
            quarantine(result, config=self.config)
            self.quarantined.append(result)
            logger.warning("skills_index: quarantined skill %r from %r root (%s)", name, label, path)
            return True
        return False

    def list_quarantined(self) -> list[ScanResult]:
        """ScanResults for skills refused at load (critical findings)."""
        with self._lock:
            return list(self.quarantined)

    @staticmethod
    def _iter_skill_files(root_dir: Path) -> list[Path]:
        """Skill files = top-level ``*.md`` (bundled flat shape) plus ``*/SKILL.md``
        (authored dir shape). Deliberately NOT a recursive glob, so a skill's own
        ``references/*.md`` support files are never mis-indexed as skills."""
        flat = sorted(root_dir.glob("*.md"))
        authored = sorted(root_dir.glob("*/SKILL.md"))
        return flat + authored

    def _parse_skill_file(self, path: Path, root: SkillRoot) -> SkillEntry | None:
        """Parse one file's frontmatter. Returns None to skip it (not a skill, a
        draft, or malformed) — a single bad file must never abort the whole scan."""
        try:
            text = path.read_text(encoding="utf-8")
            if not text.startswith("---"):
                return None
            _, _, after = text.partition("---")
            fm_raw, _, _ = after.partition("---")
            fm = yaml.safe_load(fm_raw) or {}
            if not isinstance(fm, dict):
                return None
            if fm.get("status") == "draft":
                return None
            # Authored skills live at ``<name>/SKILL.md`` — fall back to the
            # DIRECTORY name there (path.stem would be the literal "SKILL").
            default_name = path.parent.name if path.name == "SKILL.md" else path.stem
            name = fm.get("name") or default_name
            user_only = _parse_user_only(fm.get("user_only", _MISSING), path=path)
            governs_tools = _parse_governs_tools(fm.get("governs_tools", _MISSING), path=path)
            if root == "bundled" and user_only and governs_tools:
                logger.warning(
                    "skills_index: bundled user_only skill %s cannot declare governs_tools; skipping %s",
                    name,
                    path,
                )
                return None
            return SkillEntry(
                name=name,
                slash=fm.get("slash"),
                description=fm.get("description", ""),
                path=path,
                root=root,
                domain=fm.get("domain", "general"),
                tags=fm.get("tags", []),
                covers=_parse_covers(fm.get("covers")),
                required_tools=_parse_required_tools(fm.get("required_tools", _MISSING), path=path),
                auto_inject=_parse_auto_inject(fm.get("auto_inject", _MISSING), path=path),
                user_only=user_only,
                governs_tools=governs_tools,
            )
        except Exception:  # noqa: BLE001 — one bad file must not nuke the index
            logger.warning("skills_index: skipping unparseable skill file %s", path, exc_info=True)
            return None

    def _resolve(self, name: str) -> SkillEntry | None:
        """Highest-precedence entry for a bare name (caller holds the lock)."""
        for root in _PRECEDENCE:
            entry = self._entries.get((root, name))
            if entry is not None:
                return entry
        return None

    def list_all(self) -> list[SkillEntry]:
        """One winning (precedence-resolved) entry per name, sorted by name."""
        with self._lock:
            names = {name for (_root, name) in self._entries}
            resolved = (self._resolve(name) for name in sorted(names))
            return [e for e in resolved if e is not None]

    def get(self, name: str) -> SkillEntry | None:
        with self._lock:
            return self._resolve(name)

    def skill_for_data_class(self, key: object) -> str | None:
        """Reverse-map a provenance data class to its covering skill name (HP-6/SOFT-2227).

        EXACT match only — a malformed, unknown, case-variant, or whitespace-padded key
        returns ``None``; there is deliberately NO inference from tool name or result text
        (AC1: "the producer emits the key, the consumer never guesses it").

        When several DIFFERENT skills claim one key the winner is deterministic and
        independent of filesystem enumeration order: highest-precedence root first
        (``project > user > bundled``), then lowest name. (Same-NAME collisions across
        roots are already collapsed upstream by :meth:`_resolve`.)
        """
        from scigent.kernel.content_guard import is_renderable_skill_name

        normalized = normalize_data_class(key)
        if normalized is None:
            return None
        with self._lock:
            claimants: list[SkillEntry] = []
            for name in {n for (_root, n) in self._entries}:
                entry = self._resolve(name)
                if entry is None or normalized not in entry.covers:
                    continue
                # Skip a claimant the RENDERER would refuse. Skill names come from user-authorable
                # frontmatter, so a project-root skill named e.g. "bad name" out-ranks a bundled one
                # here and would then render nothing — silently suppressing the advisory instead of
                # merely failing to add its own (diff review, Grok F2).
                if not is_renderable_skill_name(entry.name):
                    logger.warning(
                        "skills_index: skill %r claims data_class %r but its name is not renderable; ignoring",
                        entry.name,
                        normalized,
                    )
                    continue
                claimants.append(entry)
        if not claimants:
            return None
        return min(claimants, key=lambda e: (_PRECEDENCE.index(e.root), e.name)).name

    def slash_to_skill(self, token: str) -> SkillEntry | None:
        """Resolve a user-typed slash token to its SkillEntry.

        An exact ``.slash`` match wins over a ``.name`` match; within each pass,
        the higher-precedence root wins.
        """
        with self._lock:
            ordered = sorted(self._entries.values(), key=lambda e: _PRECEDENCE.index(e.root))
        for entry in ordered:
            if entry.slash == token:
                return entry
        for entry in ordered:
            if entry.name == token:
                return entry
        return None

    def load_body_for(self, entry: SkillEntry) -> str:
        """Read the body of a SPECIFIC resolved entry.

        Use this after ``slash_to_skill`` so the body loaded matches the entry
        the slash resolved to. ``load_body(name)`` re-resolves by precedence,
        which can pick a different root's same-named skill when their slashes
        diverge.
        """
        text = entry.path.read_text(encoding="utf-8")
        _, _, body = text.partition("---")
        _, _, after_fm = body.partition("---")
        self._record_use(entry)
        return after_fm.strip()

    def _record_use(self, entry: SkillEntry) -> None:
        """Best-effort use telemetry (f4, SOFT-1322): bump use_count for a loaded
        writable-lane skill. Bundled skills are read-only and never curated, so
        they are excluded. A telemetry failure must never break a body load, so
        the whole path (including the state-db import) is swallowed at debug.
        """
        if entry.root not in ("user", "project"):
            return
        user_id_int, project_id_int = self._resolve_partition_ints()
        if user_id_int is None or project_id_int is None:
            return  # partition not registered — nothing to attribute (best-effort telemetry)
        try:
            from scigent.state.db import get_state_db

            get_state_db().bump_skill_use(
                user_id_int=user_id_int,
                project_id_int=project_id_int,
                root=entry.root,
                name=entry.name,
            )
        except Exception:  # best-effort: telemetry never breaks a load
            logger.debug("skill_usage use-bump failed for %s/%s", entry.root, entry.name, exc_info=True)

    def load_body(self, name: str) -> str:
        entry = self.get(name)
        if not entry:
            raise KeyError(name)
        return self.load_body_for(entry)

    def reload(self) -> None:
        """Re-scan the roots in place — the public invalidation hook the f2 writer
        calls after a successful ``skill_manage``/``skill_promote`` write."""
        self._reload()

    def bundled_names(self) -> set[str]:
        """Names of skills in the read-only bundled root.

        Used by the f2 writer to refuse authoring a name that would shadow a
        shipped bundled skill (authored roots out-rank bundled in ``_resolve``,
        so an un-guarded write could silently override a vetted recipe)."""
        with self._lock:
            return {name for (root, name) in self._entries if root == "bundled"}


# ---------- per-partition registry ----------
#
# One SkillsIndex per HOT ``(user_id, project_id)`` partition, in a small bounded LRU — the same
# shape as ``tool_cache.cache.get_project_cache`` and the ``resolve_ids`` memo. The key is the
# STRING pair, not the integer FK ids, because the strings are what select the filesystem roots
# (``skills_user_dir``/``skills_project_dir``) and because an index must still build for a partition
# that has no DB row yet (``_resolve_partition_ints`` degrades to None and telemetry is skipped).
# On this branch a project's string identity is opaque and immutable, so the key is stable across a
# rename (which only touches ``projects.display_name``).
_INDEXES: OrderedDict[tuple[str, str], SkillsIndex] = OrderedDict()
_LOCK = threading.RLock()
_INDEX_GENERATION = 0

# Bound: an index holds parsed frontmatter for bundled + user + project roots and a build re-scans
# them all, so unbounded growth in a many-project gateway is real memory and a cold rebuild is real
# I/O. Eight hot partitions is the same order as the tool-cache default and far above the 1 a CLI
# ever needs. Eviction is free — the index is a pure cache over the filesystem, so the next touch
# just re-scans (contrast ProjectToolCache, whose eviction must flush).
_MAX_INDEXES = 8


def _caller_partition() -> tuple[str, str]:
    """The ``(user_id, project_id)`` of the session whose work is running on this thread.

    ``get_profile()`` — the ambient per-dispatch binding the kernel publishes in ``_invoke_tool``
    (``set_active_profile``), falling back to the process default outside any dispatch. This is the
    same seam ``tools/memory.py`` and ``tools/search_findings.py`` read for exactly this
    reason (SOFT-2993): in a gateway the process default is nobody's profile, so anything partitioned
    that reads it instead of the binding silently serves project 1.
    """
    from scigent.profile import get_profile

    profile = get_profile()
    return profile.user_id, profile.project_id


def get_skills_index(
    config: ScigentConfig | None = None,
    *,
    user_id: str | None = None,
    project_id: str | None = None,
) -> SkillsIndex:
    """Return the cached :class:`SkillsIndex` for a ``(user, project)`` partition (SOFT-3175).

    The partition defaults to :func:`_caller_partition` — the running session's — so a caller with
    no partition in hand still gets the right index rather than a hardcoded ``local``/``default``.
    Callers that DO hold one (the kernel holds ``self.profile``; the curator and the f2 writers take
    it as a parameter) must pass it explicitly: off the tool-dispatch thread there is no ambient
    binding, and guessing there is what this fix removes.

    Before SOFT-3175 this was a single process-wide index pinned to ``local``/``default``, which made
    a project-scoped skill authored in project X **unloadable** — ``load_skill`` resolves through this
    index and the index only ever scanned ``projects/default/skills``. That is also why the writer fix
    (threading the live partition into ``create_skill``) could not land alone: correctly filing a skill
    into project X, against a reader that only reads ``default``, hides it completely.

    ``config`` is honored on the first construction OF EACH PARTITION and ignored on a hit — the same
    build-once semantics the old singleton had, now per key. Tests wanting a different config must
    call :func:`reset_skills_index_for_tests` (the ``tmp_scigent_home`` fixture does).
    """
    if user_id is None or project_id is None:
        caller_user, caller_project = _caller_partition()
        user_id = user_id if user_id is not None else caller_user
        project_id = project_id if project_id is not None else caller_project
    key = (user_id, project_id)
    while True:
        with _LOCK:
            index = _INDEXES.get(key)
            if index is not None:
                _INDEXES.move_to_end(key)
                return index
            generation = _INDEX_GENERATION

        # Build OUTSIDE the lock: construction is a full filesystem scan plus an
        # ``extension_guard`` scan per non-bundled skill, and holding a process-wide lock across it
        # would stall every other partition's lookup on one cold start.
        built = SkillsIndex(config=config, user_id=user_id, project_id=project_id)

        # Double-checked publication: a racing builder wins first. If a successful write/reset
        # advanced the generation while this object scanned, discard it and rebuild from a fresh
        # sample; an unpublished object cannot be refreshed by resident-only fan-out.
        with _LOCK:
            published = _INDEXES.get(key)
            if published is not None:
                _INDEXES.move_to_end(key)
                return published
            if generation != _INDEX_GENERATION:
                continue
            _INDEXES[key] = built
            _INDEXES.move_to_end(key)
            while len(_INDEXES) > _MAX_INDEXES:
                _INDEXES.popitem(last=False)
            return built


def reload_skills_index(user_id: str, project_id: str, *, scope: str = "project") -> int:
    """Re-scan the RESIDENT indexes a write to ``scope`` could have changed. Returns how many.

    The invalidation hook the f2 writers call after a successful ``create``/``patch``/``promote``/
    ``archive``. Two rules, both load-bearing:

    * **Resident only.** A partition nobody has an index for needs no invalidation, and building one
      just to reload it would turn every write into a full scan of a partition the process is not using.
    * **A ``user``-scope write fans out.** ``skills_user_dir`` is unioned into EVERY project's index for
      that user, so refreshing only ``(user, project)`` would leave a sibling project's resident index
      blind to a user-lane skill until it was evicted. This is a hazard the old single-index design did
      not have and the per-partition cache introduces, so it is handled here rather than left to the
      caller to remember.

    Reload runs OUTSIDE ``_LOCK`` (it re-scans the filesystem and each index has its own lock).
    """
    global _INDEX_GENERATION
    with _LOCK:
        _INDEX_GENERATION += 1
        if scope == "user":
            targets = [index for (uid, _pid), index in _INDEXES.items() if uid == user_id]
        else:
            resident = _INDEXES.get((user_id, project_id))
            targets = [resident] if resident is not None else []
    for index in targets:
        index.reload()
    return len(targets)


def reset_skills_index_for_tests() -> None:
    """Drop every cached partition index so the next ``get_skills_index`` rebuilds it.

    Mirrors ``scigent.state.db._reset_singleton_for_tests`` (scigent_dev rule 6).
    """
    global _INDEX_GENERATION
    with _LOCK:
        _INDEX_GENERATION += 1
        _INDEXES.clear()

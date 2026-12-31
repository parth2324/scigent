"""Load persona manifests from the bundled and project roots.

Bundled personas are copied from the package into ``scigent_home/agents`` and loaded from there. A
home file is refreshed while unmodified (its hash is the one last seeded, ``.seeded.json``, or any
shipped version, ``_bundled/.shipped_hashes.json``) and removed once retired from the bundle; an
edited copy is kept and logged. User-authored personas live in a project's
``agents`` folder (every user has at least the ``default`` project).

A persona's name comes from where its manifest is, never from a manifest field. Each manifest is
``<base>.yaml`` directly in its root, and ``<base>`` has no dot. A bundled persona is named
``<base>`` and a user-authored one ``<user_id>.<project_id>.<base>``.

A persona's system prompt sits next to its manifest at ``prompts/<base>.system_prompt.md``; a
persona with no such file has none.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import yaml
from pydantic import BaseModel, Field

from scigent.agents.capability_policy import PROFILES
from scigent.config import ScigentConfig
from scigent.kernel.host_session import ROOT_PERSONAS

if TYPE_CHECKING:  # lazy at runtime — avoid an agents <-> kernel import cycle
    from scigent.kernel.extension_guard import ScanResult
    from scigent.skills.index import SkillsIndex

logger = logging.getLogger(__name__)

class AgentManifest(BaseModel):
    """One persona's YAML manifest; ``name`` is set by the loader from the file's location."""
    name: str
    description: str = ""
    display_description: str = Field(default="", max_length=256)
    version: str = "1.0.0"
    model: str = ""
    capability_profile: str | None = None
    tool_scope: list[str] = Field(default_factory=lambda: ["*"])
    tool_reachable: list[str]
    skill_scope: list[str] = Field(default_factory=lambda: ["*"])
    skill_embed: list[str] = Field(default_factory=list)
    review_gates: list[Literal["pre_exec", "post_exec"]] = Field(default_factory=list)


class _SkillEmbedValidationError(ValueError):
    """Raised when a persona's skill_embed list is invalid."""
    def __init__(self, message: str, *, names: tuple[str, ...]) -> None:
        super().__init__(message)
        self.names = names


def _require_valid_skill_embed(manifest: AgentManifest, index: SkillsIndex) -> None:
    """Raise if skill_embed has duplicates, out-of-scope or unknown skills."""
    seen: dict[str, None] = {}
    duplicates: list[str] = []
    for name in manifest.skill_embed:
        if name in seen and name not in duplicates:
            duplicates.append(name)
        seen[name] = None

    unique_names = tuple(seen)
    outside_scope = (
        [] if manifest.skill_scope == ["*"] else [name for name in unique_names if name not in manifest.skill_scope]
    )
    unresolvable = [name for name in unique_names if index.get(name) is None]
    if not (duplicates or outside_scope or unresolvable):
        return

    problems: list[str] = []
    if duplicates:
        problems.append(f"duplicate names={duplicates!r}")
    if outside_scope:
        problems.append(f"outside skill_scope={outside_scope!r}")
    if unresolvable:
        problems.append(f"unresolvable names={unresolvable!r}")
    invalid_set = set(duplicates) | set(outside_scope) | set(unresolvable)
    invalid_names = tuple(name for name in unique_names if name in invalid_set)
    raise _SkillEmbedValidationError(
        f"persona {manifest.name!r}: invalid skill_embed; " + "; ".join(problems),
        names=invalid_names,
    )


SHIPPED_HASHES = ".shipped_hashes.json"
SEEDED_HASHES = ".seeded.json"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_hashes(path: Path) -> dict[str, list[str] | str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _seed_bundled(config: ScigentConfig) -> None:
    """Sync the home copy with the package's bundled persona files, refreshing unmodified copies and keeping edited ones."""
    source = config.agents_package_dir
    home = config.agents_bundled_dir
    shipped = _read_hashes(source / SHIPPED_HASHES)
    seeded = _read_hashes(home / SEEDED_HASHES)
    current: dict[str, str] = {}
    bundle: set[str] = set()
    for src in sorted(source.rglob("*")):
        if not src.is_file() or "__pycache__" in src.parts or src.name == SHIPPED_HASHES:
            continue
        rel = src.relative_to(source).as_posix()
        bundle.add(rel)
        dest = home / rel
        want = _sha256(src)
        have = _sha256(dest) if dest.is_file() else None
        if have is not None and have != want and have != seeded.get(rel) and have not in shipped.get(rel, ()):
            logger.warning("agents_registry: keeping edited bundled persona file %s; it is not refreshed", dest)
            if rel in seeded:
                current[rel] = str(seeded[rel])
            continue
        if have != want:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
        current[rel] = want
    for rel in sorted(set(shipped) - bundle):
        dest = home / rel
        if dest.is_file() and _sha256(dest) in shipped[rel]:
            dest.unlink()
            logger.info("agents_registry: removed retired bundled persona file %s", dest)
    if current != seeded:
        home.mkdir(parents=True, exist_ok=True)
        (home / SEEDED_HASHES).write_text(json.dumps(current, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def _load_manifest(path: Path, name: str) -> AgentManifest:
    """Parse a manifest file and name it; raise if the file declares a name itself."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return AgentManifest(**raw, name=name)


def _require_bundled_capability_profile(manifest: AgentManifest) -> None:
    """Raise if a bundled persona lacks a valid capability_profile."""
    if manifest.capability_profile not in PROFILES:
        raise ValueError(
            f"bundled persona {manifest.name!r} has no valid capability_profile "
            f"(got {manifest.capability_profile!r}); every bundled persona must declare one of "
            f"{PROFILES}."
        )


class AgentsRegistry:
    """Thread-safe index of the loaded persona manifests."""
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
        self.quarantined: list[ScanResult] = []
        self._reload()

    def _roots(self) -> list[tuple[str, Path, str]]:
        """Return each root's label, directory and persona-name prefix."""
        return [
            ("bundled", self.config.agents_bundled_dir, ""),
            ("project", self.config.agents_project_dir(self.user_id, self.project_id), f"{self.user_id}.{self.project_id}."),
        ]

    def _locate(self, name: str) -> tuple[Path, str]:
        """Return the root directory and base name a persona name points at."""
        (_, bundled_dir, _), (_, project_dir, prefix) = self._roots()
        if name.startswith(prefix):
            return project_dir, name[len(prefix):]
        return bundled_dir, name

    def _reload(self) -> None:
        """Rebuild the index from every root, refusing or quarantining bad manifests."""

        with self._lock:
            _seed_bundled(self.config)
            self._manifests.clear()
            self.quarantined = []
            skill_index: SkillsIndex | None = None
            for label, root_dir, prefix in self._roots():
                if not root_dir.exists():
                    continue
                for path in sorted(root_dir.glob("*.yaml")):
                    if "." in path.stem:
                        logger.error("agents_registry: skipping %s - a manifest's file name must not contain a dot", path)
                        continue
                    name = f"{prefix}{path.stem}"
                    if label == "bundled":
                        manifest = _load_manifest(path, name)
                        _require_bundled_capability_profile(manifest)
                    else:
                        try:
                            manifest = _load_manifest(path, name)
                        except Exception:  # noqa: BLE001 — one bad manifest must not break the registry
                            logger.warning("agents_registry: skipping unparseable manifest %s", path, exc_info=True)
                            continue
                    if manifest.skill_embed:
                        if skill_index is None:
                            from scigent.skills.index import SkillsIndex

                            skill_index = SkillsIndex(
                                config=self.config,
                                user_id=self.user_id,
                                project_id=self.project_id,
                            )
                        try:
                            _require_valid_skill_embed(manifest, skill_index)
                        except Exception as exc:  # noqa: BLE001 — an invalid embed skips only an authored manifest
                            logger.warning(
                                "agents_registry: skipping manifest with invalid skill_embed",
                                extra={
                                    "event": "skill_embed_validation_failed",
                                    "persona": manifest.name,
                                    "manifest_path": str(path),
                                    "invalid_skill_names": getattr(
                                        exc,
                                        "names",
                                        tuple(manifest.skill_embed),
                                    ),
                                },
                                exc_info=True,
                            )
                            continue
                    if label != "bundled":
                        from scigent.kernel.extension_guard import quarantine

                        blocked = self._scan_agent(path, path.stem, manifest)
                        if blocked is not None:
                            quarantine(blocked, config=self.config)
                            self.quarantined.append(blocked)
                            logger.warning("agents_registry: quarantined agent %r from %r root (%s)", manifest.name, label, path)
                            continue
                    self._manifests[manifest.name] = manifest

    def _scan_agent(self, path: Path, base: str, manifest: AgentManifest) -> ScanResult | None:
        """Scan a manifest and its system prompt; return the blocking result, if any."""
        from scigent.kernel.extension_guard import scan_extension

        persona_result = scan_extension(path, "agent", name=manifest.name)
        if persona_result.blocked:
            return persona_result
        sys_prompt = path.parent / "prompts" / f"{base}.system_prompt.md"
        if sys_prompt.exists():
            sys_prompt_result = scan_extension(sys_prompt, "agent", name=manifest.name)
            if sys_prompt_result.blocked:
                return sys_prompt_result
        return None

    def list_quarantined(self) -> list[ScanResult]:
        """Return the quarantined manifests."""
        with self._lock:
            return list(self.quarantined)

    def source_path(self, name: str) -> str | None:
        """Return the file a persona was loaded from, derived from its name."""
        if self.get(name) is None:
            return None
        root_dir, base = self._locate(name)
        return str(root_dir / f"{base}.yaml")

    def list_all(self) -> list[AgentManifest]:
        """Return every loaded persona."""
        with self._lock:
            return list(self._manifests.values())

    def get(self, name: str) -> AgentManifest | None:
        """Return a persona by name."""
        with self._lock:
            return self._manifests.get(name)

    def delegatable_specialists(self) -> list[AgentManifest]:
        """Return the personas a session may delegate to (every non-root persona), sorted by name."""
        with self._lock:
            return sorted((m for m in self._manifests.values() if m.name not in ROOT_PERSONAS), key=lambda m: m.name)

    def get_system_prompt(self, name: str) -> str | None:
        """Return a persona's system prompt text, found by its name."""
        if self.get(name) is None:
            return None
        return self._read_contained_asset(name, f"prompts/{self._locate(name)[1]}.system_prompt.md")

    def _read_contained_asset(self, name: str, rel: str) -> str | None:
        """Read a prompt file next to the persona's manifest, refusing paths outside its root."""
        serving = self.source_path(name)
        if serving is None:
            return None
        root = Path(os.path.realpath(Path(serving).parent))
        path = Path(os.path.realpath(root / rel))
        if root not in path.parents:
            logger.error(
                "agents_registry: persona %r prompt file %r resolves outside its own root (%s) - refusing to read it.",
                name,
                rel,
                root,
            )
            return None
        if not path.is_file():
            return None
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            logger.error("agents_registry: persona %r prompt file %s could not be read (%s)", name, path, exc)
            return None


_REGISTRY: AgentsRegistry | None = None
_LOCK = threading.RLock()


def get_agents_registry(config: ScigentConfig | None = None) -> AgentsRegistry:
    """Return the process-wide registry, creating it on first use."""
    global _REGISTRY
    with _LOCK:
        if _REGISTRY is None:
            _REGISTRY = AgentsRegistry(config=config)
        return _REGISTRY


def validate_persona(name: str | None, *, config: ScigentConfig | None = None) -> str | None:
    """Return the name if it is a registered persona; raise otherwise."""
    if name is None:
        return None
    if get_agents_registry(config).get(name) is None:
        raise ValueError(f"unknown persona {name!r} - not a registered agent")
    return name


def apply_scope(scope: list[str], items: list) -> list:
    """Filter items by name against a scope list, where ["*"] keeps everything."""
    if scope == ["*"]:
        return list(items)
    if not scope:
        return []
    allowed = set(scope)
    return [it for it in items if it.name in allowed]


def effective_tool_scope(manifest: AgentManifest) -> list[str]:
    """Return the persona's tool_scope plus the tools its profile adds."""
    from scigent.tools.registry import get_tools_registry

    scope = manifest.tool_scope
    if scope == ["*"]:
        return scope
    profile = getattr(manifest, "capability_profile", None)
    declared = set(scope)
    if profile == "orchestrator":
        extra = sorted(m.name for m in get_tools_registry().list_all() if m.always_available and m.name not in declared)
        return [*scope, *extra]
    return scope


def apply_tool_scope(manifest: AgentManifest, tools: list) -> list:
    """Filter tools by the persona's effective tool scope."""
    return apply_scope(effective_tool_scope(manifest), tools)


def apply_tool_reachable(manifest: AgentManifest, tools: list) -> list:
    """Filter tools by the persona's tool_reachable list."""
    return apply_scope(manifest.tool_reachable, tools)


def apply_skill_scope(manifest: AgentManifest, entries: list) -> list:
    """Filter skills by the persona's skill_scope list."""
    return apply_scope(manifest.skill_scope, entries)

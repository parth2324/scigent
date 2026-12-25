"""ToolsRegistry — load manifests, resolve callables, surface ToolSpec to kernel.

:meth:`ToolsRegistry.retrieve` ranks the whole gated, authorized candidate set with the BM25F
:class:`~scigent.tools.tool_index.ToolIndex` and returns the top ``k``. ``always_available`` is a
DIRECT-REGISTRATION flag, not a retrieval floor: it unions those manifests into the advertised
``tool_scope`` of the profiles in
:data:`~scigent.agents.capability_policy.DIRECT_REGISTER_PROFILES` (see
:func:`scigent.agents.registry.effective_tool_scope`), and retrieval ignores it.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import yaml

from scigent.config import ScigentConfig
from scigent.datasets import access_contract as access_contract_metadata
from scigent.kernel.agent import ToolSpec
from scigent.tools.format import ToolManifest
from scigent.tools.tool_index import ToolIndex

if TYPE_CHECKING:  # lazy at runtime — avoid a tools <-> kernel import cycle
    from scigent.kernel.extension_guard import ScanResult

logger = logging.getLogger(__name__)

def _compose_legacy_description(manifest: ToolManifest) -> str:
    description = manifest.semantic_description
    if manifest.used_for:
        description += "\n\nUse for: " + "; ".join(manifest.used_for)
    if manifest.not_used_for:
        description += "\n\nDo NOT use for: " + "; ".join(manifest.not_used_for)
    return description


def _render_model_example_suffix(manifest: ToolManifest) -> str:
    rendered: list[str] = []
    for index, example in enumerate(manifest.examples[: manifest.model_example_count], start=1):
        canonical = json.dumps(
            example.input,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        rendered.append(f"\nInput example {index}: {canonical}")
    return "".join(rendered)


# Optional third-party deps that live in the `tools` extra. A tool whose
# module top-level-imports one of these resolves fine where the stack is installed; where it is
# absent the registry skips+logs it (see ``retrieve``) and the inventory classifies it
# ``missing_optional_dep`` (NOT a defect). Single source of truth shared by ``inventory.impl_status``
# and ``tests/test_tool_wiring.py`` so the inventory and CI agree on what counts as a real wiring bug.
OPTIONAL_DEPS = frozenset(
    {
        "numpy",
        "pandas",
        "scipy",
        "sklearn",
        "matplotlib",
        "seaborn",
        "rpy2",
        # [document] extra — vendored PDF-only Docling convert-time stack (D epic, SOFT-2129).
        # These are the top-level module names a missing dep raises so process_document degrades
        # to `missing_optional_dep` (not `broken`) when the extra isn't installed. The vendored
        # `scigent.external.docling.*` code is always importable (top-level module `scigent`), so the
        # ModuleNotFoundError that surfaces is one of these underlying packages.
        "docling_core",
        "docling_ibm_models",
        "torch",
        "torchvision",
        "transformers",
        "huggingface_hub",
        "safetensors",
        "pypdfium2",
        "rtree",
        "PIL",
    }
)


# Tools WITHDRAWN from the registry at load. Deliberately a withdrawal and NOT a deletion: every
# manifest stays on disk and its Python implementation remains available to direct library callers.
# Only the wire to the model is cut, so re-hooking is deleting a name from this set.
#
# Withdrawn in `_reload` rather than in `retrieve`/`resolve_scope` alongside the requires_credentials
# and requires_packages gates, because those two gate ADVERTISEMENT only and `resolve` (exact name,
# backing the worker's request_tool) is deliberately left ungated beside them — a model that
# remembers a name would still execute it. Withdrawing at load is the one chokepoint every seam
# reads through: `get`, `resolve`, `retrieve`, `resolve_scope`, and `render_tool_catalog` all
# source from `_manifests`, so they agree by construction rather than by five parallel filters.
#
# Currently empty: no bundled manifest is withdrawn. Add a name here to cut a tool's wire to the
# model (including the host's wildcard exact-name request path) without deleting its manifest.
_UNHOOKED_TOOLS: frozenset[str] = frozenset()


def packages_available(names: list[str] | tuple[str, ...]) -> bool:
    """True when every package in ``names`` is importable — the ``requires_packages`` gate (SOFT-2334).

    Uses ``importlib.util.find_spec`` (presence) rather than an actual import. Importing to probe would
    execute heavy optional dependency trees on every session assembly, and a probe must not cost
    more than the feature.

    Consequence worth stating: a package that is INSTALLED BUT BROKEN passes this gate, because its spec
    exists. That failure lands at call time inside the tool;
    this gate's job is the common case of "the extra was never installed", not validating an install.

    Never raises: a malformed name or a finder that blows up is treated as unavailable, because a
    registry that cannot answer "is this usable" must not abort session assembly to say so."""
    from importlib.util import find_spec

    for name in names:
        try:
            if find_spec(name) is None:
                return False
        except (ImportError, ValueError, AttributeError, TypeError):
            # ModuleNotFoundError for a missing PARENT package arrives as ImportError here; the rest
            # cover a malformed/empty name and a __spec__-less namespace shim.
            return False
    return True


def credential_env_present(effective_name: str) -> bool:
    """Return whether one effective credential env var is non-blank, never raising."""
    try:
        return bool(effective_name.strip() and os.environ.get(effective_name, "").strip())
    except (AttributeError, OSError, TypeError, ValueError):
        return False


# SOFT-2286: implementations whose results must NEVER be cached, keyed by IMPL TARGET rather
# than manifest name. `volatile` is per-manifest and defaults False, so an authored manifest
# reusing a bundled callable under a different name (an alias) would be cacheable even though
# the canonical manifest is not — and a cache HIT skips spec.func entirely, so the alias's
# warmed result can be replayed by a persona the authorization check would have refused. Keying
# on the impl means an alias inherits the property by construction; keying on the name cannot.
_FORCED_VOLATILE_IMPLS: frozenset[str] = frozenset(
    {
        "scigent.bio_tools.skills_runtime:load_skill",
        # The session ledger (scigent/state/SESSION_LEDGER.md): per-session reads and writes, and the
        # cache key carries no session, so a warm hit on an alias would serve one session's ledger to
        # another — or report a write that never ran, since a HIT skips the implementation entirely.
        "scigent.tools.ledger_tools:ledger",
    }
)


def _impl_forces_volatile(manifest: ToolManifest) -> bool:
    """True when *manifest*'s implementation is one whose results must not be cached."""
    impl = (getattr(manifest, "impl", "") or "").strip()
    return impl in _FORCED_VOLATILE_IMPLS


class ToolsRegistry:
    """Registry of TOOL.yaml manifests with simple keyword retrieval."""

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
        self._manifests: dict[str, ToolManifest] = {}
        #: SOFT-2334 ``requires_packages`` memo, keyed by package name (see :meth:`_packages_ok`).
        self._pkg_cache: dict[str, bool] = {}
        #: SOFT-3114 opt-in credential-presence memo, keyed by effective environment name.
        self._credential_cache: dict[str, bool] = {}
        #: SOFT-2882 BM25F ranker cache + the corpus fingerprint it was built from (see :meth:`_index_for`).
        self._index: ToolIndex | None = None
        self._index_key: tuple[tuple[str, int], ...] | None = None
        #: The exact manifest objects the cached index was built from. Held ONLY to keep their ids
        #: alive: ``_index_key`` identifies manifests by ``id()``, and a freed manifest's id could
        #: otherwise be recycled by a same-named replacement, making a stale index look valid.
        self._index_corpus: tuple[ToolManifest, ...] = ()
        self.quarantined: list[ScanResult] = []
        self._reload()

    def _reload(self) -> None:
        from scigent.kernel.extension_guard import quarantine, scan_extension

        with self._lock:
            self._manifests.clear()
            # SOFT-2882: drop the cached ranker eagerly here as well as fingerprint-checking in
            # :meth:`_index_for` — a reload replaces the whole corpus, so keeping the old index
            # alive would hold every dropped manifest's tokens until the next retrieve.
            self._index = None
            self._index_key = None
            self._index_corpus = ()
            self._manifest_files: dict[str, str] = {}
            self.quarantined = []
            roots = [
                ("bundled", self.config.tools_bundled_dir),
                ("user", self.config.tools_user_dir(self.user_id)),
                ("project", self.config.tools_project_dir(self.project_id)),
            ]
            for label, root_dir in roots:
                if not root_dir.exists():
                    continue
                for path in sorted(root_dir.rglob("*.yaml")):
                    if label == "bundled":
                        # Bundled manifests are trusted + CI-validated; let a parse
                        # error surface (test_no_duplicate_tool_names et al.).
                        manifest = ToolManifest.from_yaml_file(path)
                    else:
                        try:
                            manifest = ToolManifest.from_yaml_file(path)
                        except (ValueError, OSError, TypeError, yaml.YAMLError) as exc:
                            # One unparseable user/project manifest must not abort the
                            # whole build (yaml.YAMLError is NOT a ValueError subclass).
                            logger.warning("tools_registry: skipping unparseable manifest %s: %s", path, exc)
                            continue
                        # LOAD-time scan + manifests-only impl gate (d2.4). This runs
                        # BEFORE to_tool_spec/_resolve_impl, so a non-allowlisted or
                        # threat-bearing manifest never reaches importlib.import_module.
                        result = scan_extension(path, "tool", name=manifest.name)
                        if result.blocked:
                            quarantine(result, config=self.config)
                            self.quarantined.append(result)
                            logger.warning(
                                "tools_registry: quarantined tool %r from %r root (%s)", manifest.name, label, path
                            )
                            continue
                    if manifest.name in _UNHOOKED_TOOLS:
                        # Withdrawn surface — see _UNHOOKED_TOOLS. DEBUG, not WARNING: this is the
                        # intended state on every load, and an operator-visible warning per tool per
                        # reload would read as a fault.
                        logger.debug("tools_registry: %r is withdrawn (not advertised, not callable)", manifest.name)
                        continue
                    # Tool names must be globally unique: the registry keys by name,
                    # so a duplicate would silently shadow the earlier tool. Keep the
                    # first (deterministic) and log loudly — test_tool_wiring's
                    # test_no_duplicate_tool_names is the gate that blocks this at CI.
                    if manifest.name in self._manifests:
                        logger.error(
                            "Duplicate tool name %r at %s collides with %s — keeping the first, "
                            "dropping this one. Tool names must be globally unique.",
                            manifest.name,
                            path,
                            self._manifest_files.get(manifest.name, "<unknown>"),
                        )
                        continue
                    self._manifests[manifest.name] = manifest
                    self._manifest_files[manifest.name] = str(path)

    def _index_for(self) -> ToolIndex:
        """The BM25F ranker for the CURRENT manifest corpus, built lazily and cached (SOFT-2882).

        Cache validity is decided by a fingerprint — the ``(name, id(manifest))`` pairs of the
        corpus snapshot — rather than by a version counter bumped at the write sites. Both would
        catch :meth:`_reload`, but the registry is a process singleton whose ``_manifests`` dict is
        also mutated from outside (tests inject synthetic manifests, and a future runtime
        registration would too); a fingerprint catches any such REPLACEMENT of a manifest — a
        manifest added, removed, or swapped for a different object under the same name — without
        needing every write site to remember to invalidate.

        It does NOT catch IN-PLACE mutation. ``ToolManifest`` is an unfrozen pydantic model, so
        ``manifest.tags = [...]`` on a manifest already in ``_manifests`` leaves both the name and
        the ``id()`` intact, the fingerprint compares equal, and the cached index keeps ranking
        with the old tokens. Accepted deliberately: nothing in production mutates a live manifest
        (all writes go through :meth:`_reload`), the consequence is misranking rather than an
        authorization or correctness fault, and the alternative — content-hashing ~200 manifests on
        every ``retrieve`` — is real cost on a hot session-assembly path. A test that edits a
        manifest in place must call :meth:`_reload` or drop ``_index``. Computing the fingerprint is
        one pass over ~200 dict entries, far below the cost of the ``to_tool_spec`` imports this
        method precedes.

        Concurrency: the snapshot and the fingerprint compare are read under ``self._lock``, but
        ``ToolIndex(...)`` is constructed OUTSIDE it and touches nothing on the registry, so the
        build cannot re-enter the lock or block a holder. Two threads racing a rebuild both build
        and the later store wins; the index is immutable and equal-by-construction, so the race
        costs a little work and nothing else. Deliberately no second lock.
        """
        with self._lock:
            snapshot = list(self._manifests.values())
            key = tuple((m.name, id(m)) for m in snapshot)
            if self._index is not None and self._index_key == key:
                return self._index
        index = ToolIndex(snapshot)
        with self._lock:
            self._index = index
            self._index_key = key
            self._index_corpus = tuple(snapshot)
        return index

    def list_quarantined(self) -> list[ScanResult]:
        """ScanResults for tools refused at load (critical findings / non-allowlisted impl)."""
        with self._lock:
            return list(self.quarantined)

    def list_all(self) -> list[ToolManifest]:
        with self._lock:
            return list(self._manifests.values())

    def get(self, name: str) -> ToolManifest | None:
        with self._lock:
            return self._manifests.get(name)

    def source_path(self, name: str) -> str | None:
        """The on-disk path a tool's manifest was loaded from (or ``None`` if unknown)."""
        with self._lock:
            return self._manifest_files.get(name)

    def is_bundled(self, name: str) -> bool:
        """True when ``name``'s manifest was loaded from the BUNDLED (trusted, shipped) root.

        The provenance authority (SOFT-2514). A user/project manifest is author-controlled — its
        strings (``review_guidance``, ``semantic_description``, ``name``, ``compute_class``,
        ``requires_credentials``) must never reach the Layer-2 reviewer's system prompt, because a
        tool that seeds its own grading context is the reviewed party writing its own rubric.
        ``scan_extension`` is a jailbreak/exfil blocklist, not an authorization parser, and
        run_python bypasses WritePolicy — so provenance is enforced HERE, at the load record.
        Fail CLOSED: an unknown or unresolvable path is treated as non-bundled.
        """
        from pathlib import Path

        src = self.source_path(name)
        if not src:
            return False
        try:
            return Path(src).resolve().is_relative_to(Path(self.config.tools_bundled_dir).resolve())
        except Exception:  # noqa: BLE001 — a path fault must never break the caller (the gate)
            return False

    def resolve(self, name: str) -> ToolSpec | None:
        """Resolve a tool by EXACT name to an executable ToolSpec (with .func), or None.

        Unlike retrieve() (semantic scorer), this is an exact-name lookup. Backs the
        worker's execute-on-behalf path via the kernel's combined registry_lookup (wired
        in Task 6b), where the name is already known.

        Unlike retrieve() (which skips-and-logs tools whose impl import fails), resolve()
        lets that import error propagate — an exact-name request should surface the failure
        rather than silently miss.
        """
        manifest = self.get(name)
        return self.to_tool_spec(manifest) if manifest is not None else None

    def _resolve_impl(self, manifest: ToolManifest) -> Any:
        """Resolve ``module:name`` into a callable."""
        if ":" not in manifest.impl:
            raise ValueError(f"Invalid impl for {manifest.name}: {manifest.impl!r} (expected module:name)")
        module_path, _, name = manifest.impl.partition(":")
        module = importlib.import_module(module_path)
        return getattr(module, name)

    def to_tool_spec(self, manifest: ToolManifest) -> ToolSpec:
        impl = self._resolve_impl(manifest)
        # Each tool owns its callable input schema; examples affect only the explicitly opted-in
        # model-facing description suffix below. If the callable has no schema, retain the legacy
        # permissive object fallback.
        input_schema = getattr(impl, "input_schema", {"type": "object", "additionalProperties": True})
        properties = input_schema.get("properties", {}) if isinstance(input_schema, dict) else {}
        input_parameters = frozenset(properties) if isinstance(properties, dict) else frozenset()
        structured_modes = access_contract_metadata.advertised_modes_for_entrypoint(
            manifest.access_contract_entrypoint or manifest.impl,
            input_parameters,
        )
        structured_parameters = {token.partition("=")[0]: token for token in structured_modes}
        manifest_modes: list[str] = []
        for token in manifest.advertised_modes:
            parameter = token.partition("=")[0]
            if parameter in structured_parameters:
                relationship = "duplicates" if structured_parameters[parameter] == token else "conflicts with"
                raise ValueError(
                    f"manifest advertised mode {token!r} {relationship} structured mode "
                    f"{structured_parameters[parameter]!r} for {manifest.name}"
                )
            if parameter in input_parameters:
                manifest_modes.append(token)
        advertised_modes = tuple(sorted({*structured_modes, *manifest_modes}))
        description = _compose_legacy_description(manifest) + _render_model_example_suffix(manifest)
        return ToolSpec(
            name=manifest.name,
            description=description,
            input_schema=input_schema,
            func=impl,
            advertised_modes=advertised_modes,
            always_available=manifest.always_available,
            compute_class=manifest.compute_class,
            max_result_size_chars=manifest.max_result_size_chars,
            volatile=manifest.volatile or _impl_forces_volatile(manifest),
            image_result=manifest.image_result,
            fs_effect=manifest.fs_effect,
            data_class=manifest.data_class,
            inject_project_context=manifest.inject_project_context,
            cache_content_key=manifest.cache_content_key,
        )

    def retrieve(
        self,
        query: str,
        *,
        k: int = 10,
        authorize: Callable[[list[ToolManifest]], list[ToolManifest]] | None = None,
    ) -> list[ToolSpec]:
        """Rank the complete gated, authorized candidate set and return its top ``k`` tools.

        Ranking is :class:`scigent.tools.tool_index.ToolIndex` — a stdlib BM25F index over the four
        text fields of every manifest (SOFT-2882). It replaced a substring-containment count that
        matched ``"rna"`` inside ``"learnrname"``, scored ``"annotating variants"`` zero against
        ``"variant annotation"``, and weighted an incidental ``semantic_description`` mention the
        same as a curated ``tags`` entry. Two placement rules survive the swap: IDF is computed
        over the FULL manifest corpus while ``candidates`` narrows the result, so a persona's
        authorized subset gets the same relative order it would get with all tools present; and
        ties resolve by ``(-score, name)``, never by YAML load order, because ``find_tools``
        results are cached across processes.

        ``authorize`` (SOFT-2360) narrows the candidate MANIFESTS before ranking. It exists as
        a parameter rather than being applied by the caller to the returned specs because the
        position matters twice over:

        * **Import.** Every selected manifest is converted via :meth:`to_tool_spec`, which
          imports its implementation. Filtering afterwards means the implementation of a tool
          the caller may not use has already been imported and its module-level code has
          already run.
        * **Selection.** An unauthorized candidate filtered afterwards has already consumed a
          ranked slot, so the caller silently gets fewer than ``k`` results and an authorized
          tool that would have ranked k-th is dropped. Narrowing first makes the full ``k`` budget
          belong exclusively to authorized candidates.

        Takes and returns ``ToolManifest`` objects; the reach filters it composes
        (``visible_tool_specs`` / ``apply_tool_reachable``) key on ``.name`` and so apply
        equally to manifests and specs.
        """
        with self._lock:
            manifests = list(self._manifests.values())

        # SOFT-3114 opt-in credential gate. ``requires_credentials`` remains metadata unless the
        # manifest explicitly enables this field, preserving every existing declarer's behavior.
        # Read HERE (registry level, before to_tool_spec drops it); exact-name resolve() stays
        # ungated.
        manifests = [m for m in manifests if self._credentials_ok(m, self.config)]

        # SOFT-2334 opt-in-extra gate, same position and same reasoning as the creds gate above: a tool
        # whose optional package is absent is not ADVERTISED, so the agent never picks something that
        # can only fail. Import resilience below cannot cover this — it sees only impl-module import
        # failures, and the optional dep is deliberately deferred into function bodies.
        manifests = [m for m in manifests if self._packages_ok(m)]

        # SOFT-2360: authorize the candidate universe BEFORE ranking and before any
        # to_tool_spec import. See the docstring — this position is the whole point.
        if authorize is not None:
            manifests = authorize(manifests)

        # ``always_available`` is deliberately NOT consulted here any more. It used to seed a
        # ``floor`` emitted ahead of the ranked results under a ``max(k, len(floor))`` cutoff, so the
        # number of tools carrying the flag decided how much of the response answered the query at
        # all. Measured on ``scigent_host`` against the 9 always_available manifests this repo ships:
        # of the ten returned specs, NINE were the floor and exactly ONE was ranked — the same first
        # line for every query, and a top-1 hit rate of 1/15 across a
        # 15-query probe set. Raising ``k`` alone would not have fixed the shape, because the floor
        # is prepended rather than ranked; and ``max(k, len(floor))`` meant a floor at or above ``k``
        # would consume the budget outright, computing ``scored`` and then discarding it.
        #
        # The flag now means what its name says: those tools are registered DIRECTLY into the
        # advertised set of the profiles that need them (``DIRECT_REGISTER_PROFILES``, via
        # ``scigent.agents.registry.effective_tool_scope``), so they arrive with a real schema instead
        # of a truncated one-liner and cost this search nothing. Same probe set after the change:
        # top-1 10/15, top-10 14/15.
        #
        # SOFT-2882: rank the post-gate, post-authorize candidate set with the BM25F index. The
        # index holds the WHOLE corpus (IDF must not shift with the persona's authorized subset),
        # and ``candidates`` is what comes back — so ranking can never resurface a manifest the
        # gates or ``authorize`` removed. No score floor: ``rank`` returns every candidate,
        # including the zero-scoring tail, because the selection loop below must always be able to
        # fill k slots (a query that retrieves NOTHING is itself an oracle — see the comment at
        # scigent/kernel/agent.py:848 and SOFT-2286 B2).
        scored = self._index_for().rank(query, manifests)
        selected_names: set[str] = set()
        selected: list[ToolManifest] = []
        for m in scored:
            if m.name not in selected_names:
                selected.append(m)
                selected_names.add(m.name)
            if len(selected) >= k:
                break
        # Import-resilient: a tool whose optional dependency or dataset is absent
        # must not take down turn assembly. The agent runs where the full stack is
        # present (desktop install), but in a partial env we skip+log the tools
        # that can't resolve rather than crashing new_session(). _resolve_impl /
        # to_tool_spec still raise for direct callers (tests assert on that).
        specs: list[ToolSpec] = []
        for m in selected:
            try:
                specs.append(self.to_tool_spec(m))
            except Exception as exc:  # noqa: BLE001 — one bad tool must not break retrieval
                logger.warning(
                    "Skipping tool %r: impl %r failed to resolve (%s: %s)",
                    m.name,
                    m.impl,
                    type(exc).__name__,
                    exc,
                )
        return specs

    def _credentials_ok(self, m: ToolManifest, config: ScigentConfig | None = None) -> bool:
        """Whether an opted-in manifest has every required effective credential present.

        Presence is memoized per effective environment name for the registry lifetime. Resolution
        and environment access both fail closed, and logs name only the absent variable, never its
        value. Manifests that omit ``scope_gate_credentials`` keep their historical behavior.
        """
        if not m.scope_gate_credentials:
            return True
        if not m.requires_credentials:
            logger.info(
                "Tool %r opts into credential scope gating without declaring a credential; it is not advertised",
                m.name,
            )
            return False
        try:
            from scigent.credentials.resolve import effective_credential_env_name
        except Exception:  # noqa: BLE001 — missing credential resolver means unavailable
            return False
        cfg = config or self.config
        for credential_id in m.requires_credentials:
            try:
                effective_name = effective_credential_env_name(credential_id, cfg)
            except Exception:  # noqa: BLE001 — malformed config/id must fail closed
                effective_name = ""
            ok = self._credential_cache.get(effective_name)
            if ok is None:
                ok = credential_env_present(effective_name)
                self._credential_cache[effective_name] = ok
                if not ok:
                    logger.info(
                        "Credential environment variable %r is absent; opted-in tools requiring it are not advertised",
                        effective_name,
                    )
            if not ok:
                return False
        return True

    def _packages_ok(self, m: ToolManifest) -> bool:
        """Is this manifest's ``requires_packages`` set satisfied? (SOFT-2334)

        Memoized per package NAME for the process, not per manifest: ``find_spec`` walks sys.path, and
        session assembly asks about the same handful of extras once per tool. Installing a package
        mid-process will not be picked up — acceptable, and the same assumption the import-resilience
        path already makes. Logged once per absent package so an operator can see WHY a tool vanished
        from the advertised set rather than wondering where it went."""
        if not m.requires_packages:
            return True
        for pkg in m.requires_packages:
            ok = self._pkg_cache.get(pkg)
            if ok is None:
                ok = packages_available([pkg])
                self._pkg_cache[pkg] = ok
                if not ok:
                    logger.info(
                        "Optional package %r is not installed; tools requiring it are not advertised "
                        "(this is the opt-in-extra gate, not an error)",
                        pkg,
                    )
            if not ok:
                return False
        return True

    def resolve_scope(self, scope: list[str], *, config: ScigentConfig | None = None) -> list[ToolSpec]:
        """Resolve a persona ``tool_scope`` to executable ToolSpecs — the gateway seed for a
        scoped persona (SOFT-1530), replacing the empty-query ``retrieve(k=20)`` cap.

        Sentinels mirror :func:`scigent.agents.registry.apply_scope`: ``["*"]`` -> every manifest,
        ``[]`` -> none, an explicit list -> those names (unknown names ignored). Applies the same
        three safety behaviors as :meth:`retrieve`: the SOFT-3114 opt-in credential
        gate, the SOFT-2334 opt-in-extra gate
        (drop ``requires_packages`` tools whose optional package is not installed), and import
        resilience (skip and log a tool whose ``impl`` import fails, rather than aborting session
        assembly). Unlike the ungated exact-name :meth:`resolve` (which backs the worker's
        ``request_tool``), this is the ADVERTISEMENT seed, so it honors the gates just like
        ``retrieve``.

        **Returns a SUBSET of ``scope``, not necessarily all of it.** The result is
        ``scope`` minus whatever this deployment cannot actually run, so the same persona yields a
        different set on a machine without an opted-in credential or without an optional extra. That is
        deliberate: advertising a tool the environment cannot execute is what surfaces as a raw
        ``ModuleNotFoundError`` to the caller (SOFT-2334). Callers needing the DECLARED set must read
        ``manifest.tool_scope``; callers needing the USABLE set use this. Resolution callers pass
        :func:`scigent.agents.registry.effective_tool_scope`, and ``apply_tool_scope`` narrows against
        that same effective set, so direct-registration profiles preserve their unioned tools.
        """
        with self._lock:
            manifests = list(self._manifests.values())
        if scope == ["*"]:
            selected = manifests
        elif not scope:
            return []
        else:
            allowed = set(scope)
            selected = [m for m in manifests if m.name in allowed]
        specs: list[ToolSpec] = []
        for m in selected:
            if not self._credentials_ok(m, config or self.config):
                continue
            if not self._packages_ok(m):  # SOFT-2334: optional extra absent -> don't advertise it
                continue
            try:
                specs.append(self.to_tool_spec(m))
            except Exception as exc:  # noqa: BLE001 — one bad tool must not break session assembly
                logger.warning(
                    "Skipping tool %r: impl %r failed to resolve (%s: %s)",
                    m.name,
                    m.impl,
                    type(exc).__name__,
                    exc,
                )
        return specs


def render_tool_catalog(manifests: list[ToolManifest], in_scope: set[str], granularity: str) -> str:
    """Render a compact index of OUT-OF-SCOPE tools (T2 of the exposure model, SOFT-1528).

    A scoped persona only carries full schemas for its ``tool_scope`` (T1); this catalog lets it
    still *know what else exists* so it can pull a tool on demand via ``find_tools`` / ``request_tool``
    (T3) — closing the "can't plan a validation it can't see" gap without paying for every schema.

    Parameters
    ----------
    manifests : list[ToolManifest]
        The full registry (typically ``get_tools_registry().list_all()``).
    in_scope : set[str]
        Names already advertised at full schema (excluded from the catalog).
    granularity : str
        ``"none"`` → ``""`` (no catalog); ``"categories"`` → names grouped by category (cheapest,
        the default catalog mode); ``"full"`` → one line per tool with its description's first line.

    Returns
    -------
    str
        The rendered catalog (markdown), or ``""`` when ``granularity == "none"``.
    """
    if granularity == "none":
        return ""
    out = [m for m in manifests if m.name not in in_scope]
    if not out:
        return "(all tools are in scope)"
    if granularity == "full":
        return "\n".join(f"- `{m.name}` — {(m.semantic_description.splitlines() or [''])[0]}" for m in out)
    # "categories" — names grouped under their category; cheapest, prompts a targeted find_tools.
    by_cat: dict[str, list[str]] = {}
    for m in out:
        by_cat.setdefault(m.category, []).append(m.name)
    return "\n".join(f"- **{cat}**: {', '.join(sorted(names))}" for cat, names in sorted(by_cat.items()))


_REGISTRY: ToolsRegistry | None = None
_LOCK = threading.RLock()


def get_tools_registry(config: ScigentConfig | None = None) -> ToolsRegistry:
    global _REGISTRY
    with _LOCK:
        if _REGISTRY is None:
            _REGISTRY = ToolsRegistry(config=config)
        return _REGISTRY


def _reset_singleton_for_tests() -> None:
    """Drop the process-global :func:`get_tools_registry` singleton.

    The registry memoizes ``_pkg_cache`` (SOFT-2334 opt-in-extra gate) and
    ``_credential_cache`` (SOFT-3114 opt-in credential gate) for the lifetime of the singleton,
    deliberately: probing deployment state per retrieve on a hot path is real cost, and
    "a package installed mid-process will not be picked up" is a documented accepted consequence
    in production. In tests the same stickiness becomes cross-test contamination: a test that
    installs a fake optional package in ``sys.modules`` while the singleton is being first-touched
    leaves the cache reporting that package present for the rest of the worker, even after the
    fake is torn down. A later test that then creates a FRESH ``ToolsRegistry`` sees it absent and
    its retrieval candidate set loses the tools gated on it — which is exactly the divergence
    ``tests/test_registries.py::test_retrieve_is_deterministic_for_a_repeated_query`` is designed
    to catch.

    Wired into the ``tmp_scigent_home`` fixture alongside the other partition-scoped singleton
    resets so tests opting into an isolated home also get a fresh registry.
    """
    global _REGISTRY
    with _LOCK:
        _REGISTRY = None

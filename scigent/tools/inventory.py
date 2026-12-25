"""Tool inventory — a deterministic, import-safe projection of the tool registry (SOFT-1580, a1).

This module is the input to a2 (dedup, SOFT-1216), a3 (validation, SOFT-1355), and the
table-backed catalog (SOFT-1681). It must stay **import-safe**: importing it never imports a bio
dependency. Only :func:`impl_status` / :func:`token_cost` resolve an ``impl``, and only when called
per-tool.

The committed keep-list (``docs/tools/keep_list.csv``) holds only environment-invariant,
manifest-derived columns, so it is byte-stable across CI / local / ``scigent[all]`` envs. The
environment-coupled columns (``impl_status`` / ``token_cost`` / ``input_arg_count`` / ``env``) are
computed on demand and shown by ``scigent tools inventory`` but never committed.
"""

from __future__ import annotations

import csv
import importlib.util
import io
import json
import sys
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel

from scigent.kernel.compression import _CHARS_PER_TOKEN
from scigent.tools.registry import OPTIONAL_DEPS

if TYPE_CHECKING:  # avoid importing the registry/manifest at module load beyond the type level
    from scigent.kernel.agent import ToolSpec
    from scigent.tools.format import ToolManifest
    from scigent.tools.registry import ToolsRegistry

ImplStatus = Literal["resolves", "missing_optional_dep", "broken"]
Decision = Literal["keep", "merge", "drop"]

# The single live-count drift guard (Phase 1 acceptance). Bump deliberately when tools are
# added/removed; ``test_expected_tool_count_matches_bundled`` fails until it matches the registry.
# It counts SHIPPED MANIFESTS ON DISK; ``registry.py``'s ``_UNHOOKED_TOOLS`` (currently empty) is
# subtracted explicitly by any comparison against the live registry rather than loosening to an
# inequality (an inequality would stop catching a genuine drop).
EXPECTED_TOOL_COUNT = 41  # minimal harness: session ledger, delegation, documents, sandbox/run_script,
# web, memory/findings, skills, Linear, PaperClip literature + assess_novelty (LEDGER_ONLY.md: the
# research brief/ask_user/memo/workflow/report tools are gone).

# Closed family taxonomy (SOFT-1580 / SOFT-1579): orchestration (host/runtime) and literature.
# ``family_for`` raises on any category not here, so adding a tool in a new category fails CI until
# the map is extended — the fail-loud contract Phase 1 requires.
FAMILIES: tuple[str, ...] = (
    "orchestration",
    "literature",
)

CATEGORY_TO_FAMILY: dict[str, str] = {
    # orchestration — host, runtime, code sandbox, campaign workflow, web fetch,
    # document ingestion (scout: view/annotate external files)
    "meta": "orchestration",
    "sandbox": "orchestration",
    "web": "orchestration",
    "schedulers": "orchestration",
    "documents": "orchestration",
    # literature
    "literature": "literature",
}


def family_for(category: str) -> str:
    """Map a tool ``category`` to its family. Raises ``ValueError`` on an unmapped category.

    Closed + fail-loud by design (Phase 1): a new category must be added to
    :data:`CATEGORY_TO_FAMILY` before its tools can be inventoried, which surfaces in CI.
    """
    try:
        return CATEGORY_TO_FAMILY[category]
    except KeyError:
        raise ValueError(
            f"Unmapped tool category {category!r}: add it to CATEGORY_TO_FAMILY (closed taxonomy)."
        ) from None


def impl_status(manifest: ToolManifest, registry: ToolsRegistry) -> ImplStatus:
    """Classify a manifest's ``impl`` into resolves / missing_optional_dep / broken.

    Mirrors the exact ladder ``tests/test_tool_wiring.py`` uses (shared :data:`OPTIONAL_DEPS`): a
    ``ModuleNotFoundError`` whose top-level module is a known optional dep is ``missing_optional_dep``
    (the stack just isn't installed here — not a defect); a resolved callable is ``resolves``; a
    renamed/missing function (``AttributeError``), a bad intra-``scigent`` import, a typo'd non-optional
    dep, or a malformed ``impl`` (``ValueError``) is a real wiring ``broken``. Uses ``_resolve_impl``
    (import only), never ``to_tool_spec``, so the verdict is about wiring, not spec assembly.
    """
    try:
        impl = registry._resolve_impl(manifest)  # noqa: SLF001 — registry is the impl owner
    except ModuleNotFoundError as exc:
        top = (exc.name or "").split(".")[0]
        return "missing_optional_dep" if top in OPTIONAL_DEPS else "broken"
    except Exception:  # noqa: BLE001 — AttributeError / ImportError / ValueError / etc. = real defect
        return "broken"
    return "resolves" if callable(impl) else "broken"


def _token_cost_from_spec(name: str, spec: ToolSpec | None) -> int | None:
    """Char-heuristic token cost from an already-resolved ToolSpec, or ``None`` when unresolved.

    Measures the three fields actually sent on the wire (``name`` + composed ``description`` + JSON
    ``input_schema``) with the same ``int(chars / _CHARS_PER_TOKEN)`` convention as
    ``compression.estimate_tokens``. A heuristic, not the exact tokenizer (SOFT-1681); ``json.dumps``
    options are pinned so two runs in the same env agree byte-for-byte.
    """
    if spec is None:
        return None
    payload = name + spec.description + json.dumps(spec.input_schema, sort_keys=True, separators=(",", ":"))
    return int(len(payload) / _CHARS_PER_TOKEN)


def _arg_count_from_spec(spec: ToolSpec | None) -> int | None:
    """Number of declared input parameters from a resolved spec, or ``None`` when unresolved."""
    if spec is None:
        return None
    props = spec.input_schema.get("properties") if isinstance(spec.input_schema, dict) else None
    return len(props) if isinstance(props, dict) else 0


def token_cost(manifest: ToolManifest, registry: ToolsRegistry) -> int | None:
    """Char-heuristic token cost over the composed ``to_tool_spec`` payload, or ``None`` when the
    impl can't resolve (``input_schema`` lives on the resolved callable)."""
    try:
        spec = registry.to_tool_spec(manifest)
    except Exception:  # noqa: BLE001 — unresolvable impl (missing dep / broken) => cost unknown
        return None
    return _token_cost_from_spec(manifest.name, spec)


def env_tag() -> str:
    """A stable tag for the env an inventory was measured in (impl_status/token_cost depend on it).

    ``py{major.minor};deps={sorted importable optional deps}``. Uses ``find_spec`` (no import) so it
    never triggers a heavy bio import. Report/CLI only — never committed (see module docstring).
    """
    present = sorted(d for d in OPTIONAL_DEPS if importlib.util.find_spec(d) is not None)
    return f"py{sys.version_info.major}.{sys.version_info.minor};deps={','.join(present)}"


def _rel_dir(path: str | None) -> str:
    """The manifest's directory relative to ``_bundled/`` (the ``dir`` column), or ``''``."""
    if not path:
        return ""
    rel = path.split("_bundled/", 1)[-1]
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


# Manual keep/merge/drop overrides (the "manual override" half of the heuristic). Empty today —
# a1 confirmed no safe drops, and semantic merges are a2's (SOFT-1216) job. Add ``name: (decision,
# rationale)`` entries here when a tool is deliberately pruned/flagged; every other tool defaults to
# ``keep``. Keys are validated against the live registry by ``test_manual_overrides_exist``.
MANUAL_OVERRIDES: dict[str, tuple[Decision, str]] = {}


def decide(name: str, *, overrides: dict[str, tuple[Decision, str]] | None = None) -> tuple[Decision, str]:
    """Curated keep/merge/drop decision for a tool — ``keep`` by default, else a manual override.

    The committed keep-list decision is deliberately NOT derived from the env-coupled ``impl_status``:
    a genuinely ``broken`` impl is already a hard CI failure (``test_tool_wiring``), so it can never
    silently ship as ``keep``, and keeping the decision off live resolution makes the committed CSV
    byte-stable across a thin CI env and a full ``scigent[all]`` env. ``impl_status`` carries the
    resolution-health nuance as an advisory CLI-only column. ``merge`` is reserved for a2 (SOFT-1216).
    """
    table = MANUAL_OVERRIDES if overrides is None else overrides
    if name in table:
        return table[name]
    return "keep", "curation default — no manual drop/merge override"


class InventoryRow(BaseModel):
    """One row of the tool inventory (the SOFT-1681 catalog-schema contract).

    Env-invariant (manifest-derived) columns are committed to ``docs/tools/keep_list.csv``;
    env-coupled columns (``impl_status`` / ``token_cost`` / ``input_arg_count`` / ``env``) are
    computed on demand and shown by the CLI but never committed; SOFT-1681 cross-layer columns stay
    nullable.
    """

    # env-invariant (committed)
    name: str
    family: str
    category: str
    dir: str
    impl: str
    mcp_server: str | None
    compute_class: str
    has_examples: bool
    decision: Decision
    rationale: str
    # env-coupled (CLI / report only)
    impl_status: ImplStatus
    token_cost: int | None
    input_arg_count: int | None
    env: str
    # SOFT-1681 follow-up (nullable here)
    tier: str | None = None
    n_personas_advertising: int | None = None
    n_calls: int | None = None
    success_rate: float | None = None
    p50_latency: float | None = None
    output_schema: str | None = None
    typical_next_step: str | None = None

    @classmethod
    def from_manifest(cls, manifest: ToolManifest, registry: ToolsRegistry, *, env: str) -> InventoryRow:
        status = impl_status(manifest, registry)
        decision, rationale = decide(manifest.name)
        # Resolve the spec at most once: only a tool that imports cleanly can build one, and
        # token_cost/arg_count both derive from it (avoids the redundant re-resolve flagged in review).
        spec: ToolSpec | None = None
        if status == "resolves":
            try:
                spec = registry.to_tool_spec(manifest)
            except Exception:  # noqa: BLE001 — defensive; status==resolves implies it builds
                spec = None
        return cls(
            name=manifest.name,
            family=family_for(manifest.category),
            category=manifest.category,
            dir=_rel_dir(registry.source_path(manifest.name)),
            impl=manifest.impl,
            mcp_server=manifest.mcp_server,
            compute_class=manifest.compute_class,
            has_examples=bool(manifest.examples),
            decision=decision,
            rationale=rationale,
            impl_status=status,
            token_cost=_token_cost_from_spec(manifest.name, spec),
            input_arg_count=_arg_count_from_spec(spec),
            env=env,
        )


def bundled_manifests(registry: ToolsRegistry) -> list[ToolManifest]:
    """The manifests loaded from the **bundled** root only (not user/project roots).

    a1 curates the bundled registry (``scigent/tools/_bundled/``); per-developer user/project tools must
    never enter the committed keep-list — including them would make the CSV non-deterministic across
    machines and leak host-specific paths. Filtering by ``source_path`` keeps the inventory bundled-
    scoped regardless of what local tools a developer has.
    """
    bundled_dir = registry.config.tools_bundled_dir
    out: list[ToolManifest] = []
    for m in registry.list_all():
        sp = registry.source_path(m.name)
        if sp is not None and Path(sp).is_relative_to(bundled_dir):
            out.append(m)
    return out


def build_inventory(registry: ToolsRegistry, *, env: str | None = None) -> list[InventoryRow]:
    """Inventory over the **bundled** registry, sorted deterministically by ``(family, category, name)``.

    ``len(build_inventory(reg)) == len(bundled_manifests(reg))`` (Phase 1 totality, bundled-scoped).
    ``env`` defaults to :func:`env_tag` for the current process.
    """
    tag = env if env is not None else env_tag()
    rows = [InventoryRow.from_manifest(m, registry, env=tag) for m in bundled_manifests(registry)]
    rows.sort(key=lambda r: (r.family, r.category, r.name))
    return rows


class CountReport(BaseModel):
    """Phase-0 reconciliation: the three bundled tool-count denominators, reported separately.

    They coincide in a healthy registry; reporting them apart is the point — a divergence pinpoints
    where it went wrong (``fs_glob != registry_loaded`` => on-disk duplicate-name shadowing within
    the bundled tree; ``tool_spec_survivors < registry_loaded`` => tools whose impl can't resolve
    in this env).
    """

    fs_glob: int  # *.yaml files under tools_bundled_dir
    registry_loaded: int  # bundled manifests the registry actually loaded (de-duped by name)
    tool_spec_survivors: int  # of those, the ones to_tool_spec builds in this env
    expected: int  # EXPECTED_TOOL_COUNT — the pinned drift guard
    duplicates: list[str]  # tool names appearing in >1 bundled file (should be empty)


def reconcile_counts(registry: ToolsRegistry, rows: list[InventoryRow] | None = None) -> CountReport:
    """Compute the three bundled denominators + on-disk duplicate names (Phase 0). Never by subtraction.

    Bundled-scoped throughout (matching :func:`build_inventory`). ``rows`` is reused when supplied so
    the CLI doesn't resolve every impl twice; ``tool_spec_survivors`` counts rows whose impl resolves
    (the only way an impl fails to build a spec is failing to resolve).
    """
    from scigent.tools.format import ToolManifest

    paths = sorted(registry.config.tools_bundled_dir.rglob("*.yaml"))
    names = Counter(ToolManifest.from_yaml_file(p).name for p in paths)
    duplicates = sorted(n for n, c in names.items() if c > 1)

    rows = rows if rows is not None else build_inventory(registry)
    survivors = sum(1 for r in rows if r.impl_status == "resolves")
    return CountReport(
        fs_glob=len(paths),
        registry_loaded=len(rows),
        tool_spec_survivors=survivors,
        expected=EXPECTED_TOOL_COUNT,
        duplicates=duplicates,
    )


# --- renderers -------------------------------------------------------------------------------

# Env-invariant (manifest-derived) columns — the only ones committed to docs/tools/keep_list.csv,
# so the file is byte-stable regardless of which optional deps are installed.
_COMMITTED_COLUMNS: tuple[str, ...] = (
    "name",
    "family",
    "category",
    "dir",
    "impl",
    "mcp_server",
    "compute_class",
    "has_examples",
    "decision",
    "rationale",
)


def _cell(value: object) -> str:
    """Render a single cell deterministically; None -> '' (empty), bools -> true/false."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def render_csv(rows: list[InventoryRow]) -> str:
    """The committed keep-list CSV — env-invariant columns only, LF newlines, minimal quoting."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(_COMMITTED_COLUMNS)
    for row in rows:
        writer.writerow([_cell(getattr(row, col)) for col in _COMMITTED_COLUMNS])
    return buf.getvalue()


def render_md(rows: list[InventoryRow]) -> str:
    """Human-readable inventory (CLI only, not committed): a summary + full per-tool table."""
    families = Counter(r.family for r in rows)
    statuses = Counter(r.impl_status for r in rows)
    decisions = Counter(r.decision for r in rows)

    lines = [
        "# Tool inventory",
        "",
        f"- tools: {len(rows)}",
        "- families: " + ", ".join(f"{fam}={families[fam]}" for fam in FAMILIES),
        "- impl_status: " + ", ".join(f"{s}={statuses[s]}" for s in ("resolves", "missing_optional_dep", "broken")),
        "- decision: " + ", ".join(f"{d}={decisions[d]}" for d in ("keep", "merge", "drop")),
        "",
        "| name | family | category | impl_status | token_cost | args | decision | rationale |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        cost = "NA" if r.token_cost is None else str(r.token_cost)
        args = "NA" if r.input_arg_count is None else str(r.input_arg_count)
        lines.append(
            f"| {r.name} | {r.family} | {r.category} | {r.impl_status} | {cost} | {args} | {r.decision} | {r.rationale} |"
        )
    return "\n".join(lines) + "\n"

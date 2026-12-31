"""Vault push at session end (j12, SOFT-1597; interpretability redesign SOFT-1682).

Opt-in, best-effort export of a human-readable session note into a vault directory. Gated behind
``ScigentConfig.vault_path`` (``SCIGENT_VAULT``): when unset, the export is a no-op. Export failure
NEVER raises — it logs a warning and returns ``None`` — so it can never block session close.

The note is rendered **deterministically, with no model call**: the expensive semantic work (the
compaction ``deltas`` and the ``findings``) was already produced by the classifier model *during*
the session and is frozen in the DB; the renderer just lays it out, alongside the session's
artifacts (figures, data tables, code) when those have been materialized locally under
``<vault>/assets/<session_id>/``.

``get_session_for_vault`` gathers the note fields. The DB-sourced body fields (``deltas``, ``raw``,
``findings``) are scoped to THIS session (not the cross-session context chain); ``tags`` deliberately
union the FULL context chain (crossing fork/ancestor boundaries via ``get_session_context_tags``) so a
forked note stays discoverable by an inherited keyword. The artifact fields (``goal``, ``figures``,
``tables``, ``code``, ``experiment_ids``) are read from the local assets dir + the optional
meta sidecar (``<vault>/manifests/<session_id>.meta.json``) — absent when nothing has been materialized.

SECURITY: the note (especially the verbatim Raw Transcript) is written UNFILTERED — SCIGENT has no
credential scrubber, so any secret that surfaced in tool output is reproduced here. Point ``SCIGENT_VAULT``
at a PRIVATE directory; a cloud/git-synced vault widens exposure of anything in the transcript.

``export_session_to_vault`` renders the gathered payload into ``<vault>/<session_id>.md`` with
YAML frontmatter followed by, in order: Goal/Hypothesis, Findings, Deltas, Figures,
Data Tables, Code, and a collapsed Raw Transcript. **Any section with no data is omitted entirely**
(heading and all) — there are no ``_None_`` placeholders.
"""

from __future__ import annotations

import ast
import csv
import io
import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scigent.artifacts import artifacts_dir, home_of_row
from scigent.state.transcript import parse_messages_jsonl

if TYPE_CHECKING:
    from scigent.config import ScigentConfig
    from scigent.state.db import StateDB

logger = logging.getLogger(__name__)

# Image extensions we can embed in markdown (PDF figures are deduped away in favour of these).
_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".svg", ".gif"}
_TABLE_EXT = {".csv", ".tsv"}
_PREVIEW_EDGE = 5  # first/last N columns and rows in a data-table preview (≤ (2N)^2 cells)
_CELL_MAX = 40  # truncate a table cell to this many chars


# ===========================================================================
# Pure helpers (stdlib only — no network, no model). Unit-tested in isolation.
# ===========================================================================


def _figure_caption(filename: str) -> str:
    """Humanize a figure filename into a caption.

    Drops the extension and any leading ``fig``/``figure``/``panel`` + index tokens, then
    turns separators into spaces: ``fig2_pathway_bars.png`` -> ``Pathway bars``. Falls back to
    the bare stem when stripping would leave nothing.
    """
    stem = Path(filename).stem
    parts = re.split(r"[_\-.]+", stem)
    while parts and re.fullmatch(r"(fig|figure|panel|plot)?\d*", parts[0], flags=re.IGNORECASE):
        parts.pop(0)
    cleaned = " ".join(parts).strip()
    if not cleaned:
        cleaned = stem.replace("_", " ").replace("-", " ").strip()
    return cleaned[:1].upper() + cleaned[1:] if cleaned else stem


def _figure_dedup_key(path: str) -> str:
    """Normalized key grouping duplicate figures: lowercased basename without extension and
    without a trailing ``_<n>`` copy suffix (e.g. ``fig1_heatmap_1`` -> ``fig1_heatmap``)."""
    stem = Path(path).stem.lower()
    return re.sub(r"_\d+$", "", stem)


def _dedup_figures(paths: list[str]) -> list[str]:
    """Pick one canonical path per logical figure from a list of figure paths.

    Sessions store each figure 2-3× (an exemplar at the experiment root, an identical copy in a
    ``figures/`` subdir, plus a ``.pdf`` of the ``.png``). Group by ``_figure_dedup_key`` and keep
    one per group, preferring a raster image over a PDF and a top-level path over a ``figures/``
    subdir copy. Returns the kept paths sorted for stable output.
    """
    best: dict[str, str] = {}
    for p in paths:
        key = _figure_dedup_key(p)
        cur = best.get(key)
        if cur is None or _figure_rank(p) < _figure_rank(cur):
            best[key] = p
    return sorted(best.values())


def _figure_rank(path: str) -> int:
    """Lower is more preferred when choosing a canonical figure copy."""
    ext = Path(path).suffix.lower()
    rank = 0 if ext in _IMAGE_EXT else 1  # raster preferred over .pdf
    rank = rank * 2 + (1 if "/figures/" in path.replace("\\", "/") else 0)  # exp-root preferred
    return rank


def _table_preview(text: str, *, delimiter: str = ",") -> str:
    """Render a CSV/TSV string as a bounded markdown table: the first & last ``_PREVIEW_EDGE``
    columns and rows (≤100 cells), with ``…``/``⋮`` ellipsis markers where content is elided.

    Returns ``""`` when the text has no parseable rows.
    """
    rows = [r for r in csv.reader(io.StringIO(text), delimiter=delimiter) if r]
    if not rows:
        return ""
    header, body = rows[0], rows[1:]
    ncols = len(header)

    col_idx, col_gap = _edge_indices(ncols)
    row_idx, row_gap = _edge_indices(len(body))

    def pick(row: list[str]) -> list[str]:
        cells = [_cell(row[i]) if i < len(row) else "" for i in col_idx]
        if col_gap is not None:
            cells.insert(col_gap, "…")
        return cells

    out = ["| " + " | ".join(pick(header)) + " |"]
    out.append("| " + " | ".join("---" for _ in pick(header)) + " |")
    for n, i in enumerate(row_idx):
        if row_gap is not None and n == row_gap:
            ncol = len(col_idx) + (1 if col_gap is not None else 0)
            out.append("| " + " | ".join("⋮" for _ in range(ncol)) + " |")
        out.append("| " + " | ".join(pick(body[i])) + " |")
    return "\n".join(out)


def _edge_indices(n: int) -> tuple[list[int], int | None]:
    """Indices of the first & last ``_PREVIEW_EDGE`` items, plus the position to insert an ellipsis
    (None when nothing is elided because ``n`` already fits)."""
    if n <= 2 * _PREVIEW_EDGE:
        return list(range(n)), None
    return list(range(_PREVIEW_EDGE)) + list(range(n - _PREVIEW_EDGE, n)), _PREVIEW_EDGE


def _cell(value: str) -> str:
    """Sanitize a single table cell for markdown: collapse newlines, escape pipes, truncate."""
    v = " ".join(value.split())
    if len(v) > _CELL_MAX:
        v = v[: _CELL_MAX - 1] + "…"
    return v.replace("|", "\\|")


class _ReturnCollector(ast.NodeVisitor):
    """Collect ``return`` statements that belong directly to one function — without descending
    into nested functions/classes (whose returns belong to *them*)."""

    def __init__(self) -> None:
        self.returns: list[ast.Return] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:  # noqa: N802
        return  # do not recurse into nested defs

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def visit_Return(self, node: ast.Return) -> None:  # noqa: N802
        self.returns.append(node)


def _func_signature(node: ast.AST) -> str:
    """``def name(args) -> ret:`` (or ``async def``/``class``) for a def/class node, signature only."""
    if isinstance(node, ast.ClassDef):
        bases = ", ".join(ast.unparse(b) for b in node.bases)
        return f"class {node.name}({bases}):" if bases else f"class {node.name}:"
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args = ast.unparse(node.args)
    ret = f" -> {ast.unparse(node.returns)}" if getattr(node, "returns", None) else ""
    return f"{prefix} {node.name}({args}){ret}:"


def _summarize_def(node: ast.AST, indent: str = "") -> list[str]:
    """Emit signature + docstring + ``return`` lines for one def/class (recursing into class
    methods). Bodies are omitted."""
    lines = [indent + _func_signature(node)]
    doc = ast.get_docstring(node)  # type: ignore[arg-type]
    if doc:
        first = doc.strip().splitlines()[0].strip()
        lines.append(f'{indent}    """{first}"""')
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        col = _ReturnCollector()
        for stmt in node.body:
            col.visit(stmt)
        seen: list[str] = []
        for r in col.returns:
            expr = "return " + ast.unparse(r.value) if r.value is not None else "return"
            if expr not in seen:
                seen.append(expr)
        for expr in seen[:6]:
            lines.append(f"{indent}    {expr}")
    elif isinstance(node, ast.ClassDef):
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                lines.append("")
                lines.extend(_summarize_def(child, indent + "    "))
    return lines


def _extract_code_summary(src: str) -> str:
    """A signatures+docstrings+returns skeleton of a Python source string (no function bodies).

    Returns ``""`` when the source has no top-level defs/classes or fails to parse.
    """
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return ""
    blocks: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            blocks.append("\n".join(_summarize_def(node)))
    return "\n\n".join(blocks)


# ===========================================================================
# Gather — read DB + local assets/sidecars into a render payload
# ===========================================================================


def _load_json(path: Path) -> Any:
    """Best-effort JSON load; ``None`` on missing/unreadable/bad file."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _exp_label(rel_path: str) -> str:
    """Derive an ``exp-NNN`` label from an asset's relative path, else its parent dir name."""
    m = re.search(r"exp-\d+", rel_path)
    return m.group(0) if m else Path(rel_path).parent.name


def _gather_assets(assets_dir: Path, vault_path: Path) -> dict[str, Any]:
    """Read the materialized local assets for a session into render-ready fields.

    Figures/tables/code are discovered by walking ``assets_dir``; figure paths are deduped and
    returned vault-root-relative (for markdown embedding); tables are parsed into bounded previews;
    code files are reduced to signature skeletons. Empty when nothing was materialized.
    """
    out: dict[str, Any] = {"figures": [], "tables": [], "code": []}
    if not assets_dir.is_dir():
        return out
    files = [p for p in assets_dir.rglob("*") if p.is_file()]

    figs = _dedup_figures([str(p) for p in files if p.suffix.lower() in _IMAGE_EXT])
    out["figures"] = [
        {"rel": Path(p).relative_to(vault_path).as_posix(), "caption": _figure_caption(Path(p).name)} for p in figs
    ]

    seen_tables: set[str] = set()
    for p in sorted(files):
        if p.suffix.lower() not in _TABLE_EXT:
            continue
        key = _figure_dedup_key(str(p)) + p.suffix.lower()
        if key in seen_tables:
            continue
        seen_tables.add(key)
        delim = "\t" if p.suffix.lower() == ".tsv" else ","
        preview = _table_preview(p.read_text(encoding="utf-8", errors="replace"), delimiter=delim)
        if preview:
            out["tables"].append({"name": p.name, "preview": preview})

    for p in sorted(files):
        if p.name != "experiment.py":
            continue
        summary = _extract_code_summary(p.read_text(encoding="utf-8", errors="replace"))
        if summary:
            rel = p.relative_to(vault_path).as_posix()
            out["code"].append({"label": _exp_label(rel), "summary": summary, "rel": rel})
    return out


def get_session_for_vault(
    state_db: StateDB,
    session_id: str,
    *,
    vault_path: Path | None,
    config: ScigentConfig | None = None,
) -> dict[str, Any] | None:
    """Gather the session-end vault note fields. Best-effort, never raises.

    Returns the gathered payload when the vault is configured and the session exists, else
    ``None`` — when the export is disabled (``vault_path`` is None), the session is unknown, or
    any error occurs. DB-sourced body components (``deltas`` / ``raw`` / ``findings``) are scoped
    to this session only; artifact fields come from the local ``<vault>/assets/<id>`` tree and the
    optional ``<vault>/manifests/<id>.meta.json`` sidecar (both absent until materialized).
    """
    if vault_path is None:
        return None
    try:
        session = state_db.get_session(session_id)
        if session is None:
            logger.debug("vault export skipped: session %s not found", session_id)
            return None
        vault = Path(vault_path)
        # This session's own context rows only (cross_sessions=False stops the chain walk at the
        # fork/ancestor boundary), split into summary deltas vs the verbatim RAW transcript.
        contexts = state_db.get_session_context_chain(session_id, cross_sessions=False)
        deltas = [c["content"] for c in contexts if not c["is_raw"]]
        raw_messages: list[dict[str, Any]] = []
        for c in contexts:
            if c["is_raw"]:
                raw_messages.extend(parse_messages_jsonl(c["content"]))

        meta = _load_json(vault / "manifests" / f"{session_id}.meta.json") or {}
        assets = _gather_assets(vault / "assets" / session_id, vault)
        home = home_of_row(session, config)

        payload = {
            "session_id": session_id,
            "project_id": session.get("project_id"),
            "parent_session_id": session.get("parent_session_id"),
            "started_at": session.get("started_at"),
            "ended_at": session.get("ended_at"),
            "artifacts_dir": str(artifacts_dir(home)) if home is not None else None,
            "tags": state_db.get_session_context_tags(session_id),
            "deltas": deltas,
            "raw": raw_messages,
            "findings": state_db.get_session_user_findings(session_id),
            "goal": (meta.get("hypothesis") or "").strip() or None,
            "experiment_ids": meta.get("experiment_ids") or [],
            "figures": assets["figures"],
            "tables": assets["tables"],
            "code": assets["code"],
        }
        logger.info(
            "vault export for session %s -> vault %s: %d delta(s), %d raw msg(s), %d finding(s), "
            "%d figure(s), %d table(s), %d code file(s), goal=%s, tags=%s",
            session_id,
            vault_path,
            len(deltas),
            len(raw_messages),
            len(payload["findings"]),
            len(payload["figures"]),
            len(payload["tables"]),
            len(payload["code"]),
            bool(payload["goal"]),
            payload["tags"],
        )
        return payload
    except Exception:  # noqa: BLE001 — opt-in export must never break session close
        logger.warning("vault export failed for session %s", session_id, exc_info=True)
        return None


# ===========================================================================
# Render — payload -> markdown (pure; omits empty sections)
# ===========================================================================


def _scalar_line(key: str, value: Any) -> str:
    """A frontmatter scalar line. A None/empty value yields a bare ``key:`` (no trailing
    space — YAML reads it as null and renders an empty property)."""
    return f"{key}: {value}" if value is not None else f"{key}:"


def _block_text(content: Any) -> str:
    """Flatten a message ``content`` to text. A plain string passes through; a block list
    (e.g. ``[{"type": "text", "text": "…"}]``, as assistant turns carry) is reduced to the
    ``text``/``content`` of each block. Anything else is stringified. Never raises."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [str(b.get("text") or b.get("content") or "") if isinstance(b, dict) else str(b) for b in content]
        return "\n".join(p for p in parts if p)
    return str(content)


def _render_deltas(deltas: list[str]) -> str:
    """The Deltas body: the LLM-summary context rows, oldest first, blank-line separated."""
    return "\n\n".join(d for d in deltas if d and d.strip())


def _render_findings(findings: list[dict[str, Any]]) -> str:
    """One bullet per finding: title, optional confidence, body, and any entity tags."""
    lines = []
    for f in findings:
        conf = f.get("confidence")
        conf_str = f" (confidence {conf})" if conf is not None else ""
        ents = [
            f"{label}: {f[key]}"
            for key, label in (("entity_drug", "drug"), ("entity_gene", "gene"), ("entity_cell_line", "cell line"))
            if f.get(key)
        ]
        ent_str = f" _[{'; '.join(ents)}]_" if ents else ""
        lines.append(f"- **{f.get('title', '')}**{conf_str}: {f.get('body', '')}{ent_str}")
    return "\n".join(lines)


def _render_figures(figures: list[dict[str, str]]) -> str:
    """Figures body: each embedded image with an italic caption."""
    return "\n\n".join(f"![{f['caption']}]({f['rel']})\n\n*{f['caption']}*" for f in figures)


def _render_tables(tables: list[dict[str, str]]) -> str:
    """Data Tables body: a bounded markdown preview per table under an h3 of its filename."""
    return "\n\n".join(f"### {t['name']}\n\n{t['preview']}" for t in tables)


def _render_code(code: list[dict[str, str]]) -> str:
    """Code body: a signatures-only skeleton per experiment, with a link to the full source."""
    blocks = []
    for c in code:
        blocks.append(f"### {c['label']}\n\n```python\n{c['summary']}\n```\n\n[full source]({c['rel']})")
    return "\n\n".join(blocks)


def _render_raw(messages: list[dict[str, Any]]) -> str:
    """The Raw Transcript body: the decoded RAW transcript, one ``**role**`` block per message."""
    return "\n\n".join(f"**{m.get('role', 'user')}**:\n\n{_block_text(m.get('content', ''))}" for m in messages)


def _render_note(payload: dict[str, Any]) -> str:
    """Render the gathered payload into a markdown note: YAML frontmatter followed by the ordered
    body sections. **Any section with an empty body is omitted entirely** (no ``_None_``)."""
    # json.dumps renders a valid, properly-escaped YAML flow sequence (JSON is a YAML subset), so a
    # tag/id bearing a comma or bracket stays one list item instead of mis-splitting the array.
    tags = payload.get("tags") or []
    tags_line = f"tags: {json.dumps(tags)}"
    exp_ids = payload.get("experiment_ids") or []
    exp_line = f"experiment_ids: {json.dumps(exp_ids)}"
    frontmatter = [
        "---",
        _scalar_line("session_id", payload["session_id"]),
        _scalar_line("project_id", payload["project_id"]),
        _scalar_line("parent_session_id", payload.get("parent_session_id")),
        _scalar_line("started_at", payload["started_at"]),
        _scalar_line("ended_at", payload["ended_at"]),
        tags_line,
        exp_line,
        _scalar_line("figures", len(payload.get("figures") or [])),
        _scalar_line("tables", len(payload.get("tables") or [])),
        "---",
    ]

    raw_body = _render_raw(payload.get("raw") or [])
    raw_section = f"<details>\n<summary>Show transcript</summary>\n\n{raw_body}\n\n</details>" if raw_body else ""
    # (heading, body) in the agreed order; empty-body sections are dropped below.
    sections = [
        ("# Goal / Hypothesis", (payload.get("goal") or "").strip()),
        ("# Findings", _render_findings(payload.get("findings") or [])),
        ("# Deltas", _render_deltas(payload.get("deltas") or [])),
        ("# Figures", _render_figures(payload.get("figures") or [])),
        ("# Data Tables", _render_tables(payload.get("tables") or [])),
        ("# Code", _render_code(payload.get("code") or [])),
        ("# Raw Transcript", raw_section),
    ]
    body = [f"{h}\n\n{b}" for h, b in sections if b]
    return "\n".join(frontmatter) + "\n\n" + "\n\n".join(body) + "\n"


def export_session_to_vault(
    state_db: StateDB,
    session_id: str,
    *,
    vault_path: Path | None,
    config: ScigentConfig | None = None,
) -> Path | None:
    """Write the session-end note to ``<vault>/<session_id>.md``. Best-effort, never raises.

    Gathers the fields via ``get_session_for_vault`` (which gates on ``vault_path``), renders
    them, and writes the note. Returns the written ``Path``, or ``None`` when the export is
    disabled / the session is missing / on any error.
    """
    payload = get_session_for_vault(state_db, session_id, vault_path=vault_path, config=config)
    if payload is None or vault_path is None:
        return None
    try:
        vault = Path(vault_path)
        vault.mkdir(parents=True, exist_ok=True)
        note_path = vault / f"{session_id}.md"
        note_path.write_text(_render_note(payload), encoding="utf-8")
        logger.info("vault note written for session %s -> %s", session_id, note_path)
        return note_path
    except Exception:  # noqa: BLE001 — opt-in export must never break session close
        logger.warning("vault note write failed for session %s", session_id, exc_info=True)
        return None

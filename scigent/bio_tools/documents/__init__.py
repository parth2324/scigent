"""Documents package — `process_document` router (D1, SOFT-2130).

Tier-1 extractors (D2–D8) each own a single ``_<fmt>.py`` module and register
themselves in ``_DISPATCH`` below.  Until they land, every extension returns an
error-status stub so the router logic (read-through cache + library/ persistence)
is fully testable now.

Read-through cache (library/):
    Before invoking an extractor, the router checks ``library/<key>/`` on
    disk (``key = library_key(path)``, content-addressed and stem-embedding).  A
    cache hit skips the extractor entirely
    and returns the stored markdown — deduplicated across the k-cache (keyed on the
    single ``path``) and cross-session (durable root, not per-session).  A miss runs
    the extractor, writes the result, and returns it.

One file per call: the scout persona fans out parallel ``process_document`` calls (one per
source file) rather than the tool batching internally, so a slow or corrupt file never blocks
its siblings.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from scigent.bio_tools.documents import _manifest
from scigent.bio_tools.documents._common import (
    WILDCARD,
    ExtractResult,
    FormatHandler,
    Section,
    _atomic_write_text,
    estimate_tokens,
    format_error_marker,
    format_file_header,
    is_complete,
    library_dir,
    library_key,
    mark_complete,
    normalize_sections,
    sanitize_label,
    sections_from_markdown,
    slice_markdown_sections,
)
from scigent.bio_tools.documents._docx import _docx_to_md  # D3 (SOFT-2132)
from scigent.bio_tools.documents._html import _html_to_md  # D6 (SOFT-2135)
from scigent.bio_tools.documents._pdf import _pdf_needs_vision, _pdf_outline, _pdf_section, _pdf_to_md  # D2
from scigent.bio_tools.documents._pptx import _pptx_to_md  # D4 (SOFT-2133)
from scigent.bio_tools.documents._xlsx import _xlsx_outline, _xlsx_section, _xlsx_to_md
from scigent.bio_tools.wrap import bio_tool

# ---------------------------------------------------------------------------
# Stub extractor (replaced by real modules in D2–D8)
# ---------------------------------------------------------------------------


def _stub_extractor(path: str) -> ExtractResult:
    body = format_error_marker(path, "extractor not yet implemented")
    return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))


# ---------------------------------------------------------------------------
# Extension → extractor dispatch table
# ---------------------------------------------------------------------------
# Each Tier-1 issue replaces its stub entry with a real import (see the top of
# this file), e.g. `from scigent.bio_tools.documents._pdf import _pdf_to_md`.

# A format supplies ``outline``/``extract_section`` ONLY when its parse is expensive enough that
# probing it by running the full extractor would defeat the point:
#
#   pdf   — Docling is ~3s; pypdfium reads the page structure in ~1ms.
#   xlsx  — ``chunk_large_table`` is lossless, so a million-row sheet is a million markdown rows;
#           openpyxl read-only lists sheets without touching cells.
#
# docx/pptx/html parse in milliseconds, so they leave both ``None`` and inherit the shared
# ``##``-slicing fallback rather than growing a second, divergent partial-parse code path. This is
# what keeps a NEW format at one file exporting one function: it gets discovery and section-scoped
# extraction for free, and only opts into a custom probe if profiling says it must.
_DISPATCH: dict[str, FormatHandler] = {
    ".pdf": FormatHandler(extract=_pdf_to_md, outline=_pdf_outline, extract_section=_pdf_section),
    ".docx": FormatHandler(extract=_docx_to_md),
    ".pptx": FormatHandler(extract=_pptx_to_md),
    ".xlsx": FormatHandler(extract=_xlsx_to_md, outline=_xlsx_outline, extract_section=_xlsx_section),
    ".html": FormatHandler(extract=_html_to_md),
    ".htm": FormatHandler(extract=_html_to_md),
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _file_type(path: str) -> str:
    ext = Path(path).suffix.lower().lstrip(".")
    return ext or "unknown"


def _handler(path: str) -> FormatHandler | None:
    return _DISPATCH.get(Path(path).suffix.lower())


def _unsupported(path: str) -> ExtractResult:
    ext = Path(path).suffix.lower()
    body = format_error_marker(path, f"unsupported format {ext!r}")
    return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))


def _process_one(path: str) -> ExtractResult:
    handler = _handler(path)
    if handler is None:
        return _unsupported(path)
    return handler.extract(path)


def _process_section(path: str, section_id: str) -> ExtractResult:
    """Extract ONE section, by the format's own partial path or the shared ``##`` fallback.

    The fallback runs the full (millisecond-cheap) extractor and slices its markdown, narrowing
    ``media`` to the refs the slice actually mentions so the section's :class:`ExtractResult`
    describes the section and not the document. Nothing writes those blobs to disk (see
    :func:`_cache_write`); the narrowing keeps the in-memory result honest for any other consumer.
    """
    handler = _handler(path)
    if handler is None:
        return _unsupported(path)
    if handler.extract_section is not None:
        return handler.extract_section(path, section_id)

    full = handler.extract(path)
    if full.status == "error":
        return full
    for sid, _label, body in slice_markdown_sections(full.body):
        if sid == section_id:
            media = {ref: blob for ref, blob in full.media.items() if ref in body}
            return ExtractResult(
                body=body,
                status=full.status,
                token_estimate=estimate_tokens(body),
                media=media,
            )
    body = format_error_marker(path, f"unknown section {section_id!r}")
    return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))


def _outline(path: str) -> list[Section]:
    """Section list for *path* — the format's cheap probe when it has one, else render-and-slice.

    Callers that are about to pay for a full extraction anyway must NOT route through here for a
    format without a cheap ``outline``: the fallback runs the extractor, so a pre-flight would
    double the work. See :func:`process_document`, which gates cheap-outline formats BEFORE
    extraction and everything else on the result it already has.
    """
    handler = _handler(path)
    if handler is None:
        return []
    if handler.outline is not None:
        try:
            return handler.outline(path)
        except Exception:  # noqa: BLE001 — a probe failure degrades to "no structure", never raises
            return []
    result = handler.extract(path)
    if result.status == "error":
        return []
    return sections_from_markdown(result.body)


def _doc_dir(key: str, project_id: int, project_name: str, subdir: str | None = None) -> Path:
    """Resolve the library doc dir for a whole document, or for ONE of its sections.

    THE INVARIANT THIS EXISTS TO PROTECT: a partial extraction must never be readable as a
    complete document. ``.complete`` means, and continues to mean, exactly "the whole document is
    present here". If section markdown were written into ``library/<key>/`` beside that sentinel, a
    later whole-document request would hit :func:`_cache_lookup`, find a complete-looking dir, and
    return a fraction of the document AS the document — silent truncation that never self-heals,
    because the key is content-addressed and so the bad entry is what every future call resolves to.

    Sections therefore live one level down, in their own dir with their own sentinel::

        library/<key>/report.md          <- whole doc
        library/<key>/.complete          <- "whole document present"
        library/<key>/sections/p3-7/report.md
        library/<key>/sections/p3-7/.complete   <- "this section present"

    A whole-document call never reads ``sections/``; a section call never reads ``report.md``. The
    sentinel/atomic-write machinery is reused verbatim for both.
    """
    root = library_dir(project_id, project_name) / key
    return root if subdir is None else root / "sections" / subdir


def _cache_lookup(path: str, key: str, project_id: int, project_name: str, subdir: str | None = None) -> str | None:
    """Return cached markdown for *key* if a complete ``<key>/`` doc dir exists.

    ``key`` (``library_key``) is content-addressed and already embeds the source stem
    (``report-afd0c877``), so the doc dir is named exactly ``key`` and we resolve it by a
    single direct stat — no glob (which would mis-handle stems containing glob metachars
    like ``report[1]``) and no stem-prefix filter (the old collision guard for the pure-hex
    stat-key predecessor, now moot).

    Gates on the ``.complete`` sentinel: a dir without it (crash / in-progress /
    racing writer mid-write) is treated as a miss and falls through to reprocess.
    """
    doc_dir = _doc_dir(key, project_id, project_name, subdir)
    if doc_dir.is_dir() and is_complete(doc_dir):
        md_files = list(doc_dir.glob("*.md"))
        if md_files:
            try:
                return md_files[0].read_text(encoding="utf-8")
            except OSError:
                pass  # dir removed between is_complete and read → treat as miss
    return None


def _cache_write(
    path: str,
    key: str,
    result: ExtractResult,
    project_id: int,
    project_name: str,
    subdir: str | None = None,
) -> None:
    """Persist ONE extraction under its doc dir: markdown, then the ``.complete`` sentinel LAST.

    NO media is written. The router used to also dump ``result.media`` here, and that was wrong on
    both counts:

    * Nothing in ``scigent/`` ever read those files back — ``write_media`` had exactly one caller (this
      one) and zero readers. The kernel goes further and puts ``library_dir`` on scout's
      ``deny_paths`` (``agent.py``), precisely so a model cannot address library files by name.
      ⟨needs-vision⟩ markers are resolved by ``view_as_image`` against the SOURCE file, never here.
    * The media ``ref`` is extractor-derived from document content, so it was attacker-influenced
      through the document itself. A ref of ``<stem>.md`` — reachable from an HTML file containing
      ``<img src="report.md">`` — overwrote the extracted markdown written on the line above, and
      ``mark_complete`` then certified the substituted bytes as the complete document. Because the
      library key is content-addressed and ``library/`` has no eviction, every future call for those
      bytes resolved to the poisoned entry: permanent, silent cache poisoning.

    Writing only the markdown removes the write primitive that made both possible.
    ``write_media`` itself stays in ``_common`` (unused by the router, still unit-tested).
    """
    stem = Path(path).stem
    doc_dir = _doc_dir(key, project_id, project_name, subdir)
    doc_dir.mkdir(parents=True, exist_ok=True)  # race-safe (exist_ok)
    _atomic_write_text(doc_dir / f"{stem}.md", result.body)  # 1. md first (atomic)
    mark_complete(doc_dir)  # 2. sentinel LAST (atomic)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


# Section ids come from the MODEL, so they reach the filesystem as untrusted input. A raw id would
# let ``sections=["../../.."]`` escape the library root on both the read and the write path, so every
# id is slugged to a safe dir name before it is ever joined to a path. Non-conforming ids keep a
# short content hash so two different ids can never collide onto one dir.
_SAFE_SUBDIR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _section_subdir(section_id: str) -> str:
    """Map a model-supplied section id to a path-safe library subdir name."""
    if _SAFE_SUBDIR_RE.match(section_id) and ".." not in section_id:
        return section_id
    return "sec-" + hashlib.sha256(section_id.encode("utf-8", "replace")).hexdigest()[:16]


def _wildcard_ceiling() -> int:
    """Byte ceiling (in tokens) on ONE durable ``library/`` entry.

    Config knob; see ``_default_document_wildcard_max_tokens``.
    """
    try:
        from scigent.config import ScigentConfig

        return int(ScigentConfig().document_wildcard_max_tokens)
    except Exception:  # noqa: BLE001 — config trouble must never break a tool call
        return 60000


def _persistable(body: str) -> bool:
    """True when *body* is small enough to earn a durable ``library/`` entry.

    THE CEILING IS A PERSISTENCE GATE, NOT A REFUSAL. The model always gets what it asked for; what
    the ceiling decides is whether the result also lands in the un-evictable durable store.

    It used to be a refusal on ``["*"]``, and that was broken three ways, each of which this shape
    removes rather than patches:

    1. The refusal listed ids from ``sections_from_markdown`` (``s1``, ``s2``…) even for pdf/xlsx,
       which own a DIFFERENT id space (``p3-7``, sheet index). Every id it offered was one the
       retry would reject as unknown — the "actionable in one round-trip" claim was false exactly
       where the ceiling actually bit.
    2. Only the wildcard branch was gated, so ``sections=["s1"]`` walked straight past it. For a
       single-sheet workbook ``s1`` IS the whole document, so the biggest documents had the
       cheapest bypass.
    3. ``sections=["p1-500"]`` on a 4-page PDF silently returned everything, because a page range
       is clamped by the format, not checked against the ceiling.

    Gating PERSISTENCE instead is uniform by construction: every write to ``library/`` goes through
    ``_cache_write``, and every call site of ``_cache_write`` is gated here, so NO addressing mode
    can persist something oversized. Nothing is refused, so no id-space mismatch can arise.

    Context is still bounded, and by the mechanism that was always doing that job: the k-cache
    ``put`` renders the top stub the model actually sees (``agent.py`` — ``served`` falls back to
    the RAW text only when there is no put). That put is untouched here; only the durable write is
    conditional.

    Measured on the body we would actually write, not on the extractor's self-reported estimate —
    the gate is about bytes on disk.
    """
    return estimate_tokens(body) <= _wildcard_ceiling()


def _source_problem(path: str) -> str | None:
    """Return why *path* is unusable as a document source, or ``None`` when it reads fine.

    ``discover_document`` needs this because its two probes each swallow their own exceptions by
    design — ``_pdf_needs_vision`` returns ``False`` on an unopenable file (deferring the reason to
    the real extractor) and ``_outline`` degrades a probe failure to "no structure". Correct
    individually, but together they made the OUTER handler unreachable: a missing file came back
    ``supported: true, needs_vision: false, total_tokens: 0, sections: []`` — byte-identical to a
    genuinely empty document, and cached under that verdict. The absence has to be detected up
    front, before either swallowing probe runs.
    """
    p = Path(path)
    if not p.exists():
        return "no such file"
    if p.is_dir():
        return "path is a directory"
    try:
        with open(p, "rb") as fh:
            fh.read(1)
    except OSError as exc:  # permissions, dangling mount, device error…
        return f"unreadable: {exc.strerror or exc.__class__.__name__}"
    return None


def _payload(
    path: str,
    fmt: str,
    *,
    supported: bool,
    needs_vision: bool = False,
    sections: list[Section] | None = None,
    problem: str | None = None,
) -> dict:
    """Build a ``discover_document`` payload with a UNIFORM key set.

    Every branch — supported, unsupported, and the degrade path — carries the same keys. A payload
    whose shape depended on the answer would make ``payload["needs_vision"]`` a KeyError on exactly
    the files a caller is most likely to probe defensively, so the verdict lives in the VALUES
    (``supported``/``needs_vision``), never in a key's presence. The degrade path adds ``error`` on
    top; nothing is ever removed.
    """
    secs = sections or []
    return {
        "path": path,
        # ``ok`` is the k-cache's CACHE-POISON gate, not a second verdict channel for the model.
        # ``is_error_payload`` (mcp_server.py) recognizes exactly three failure shapes -- an
        # ``{"ok": false}`` envelope, a leading ``ERROR:`` line, or an ``⟨error: …⟩`` marker -- and a
        # payload speaking none of them is cached like a success. That is how a "no such file"
        # verdict was being re-served by path for the whole 8h TTL: create the file a minute later
        # and the probe still denied it. Emitted on EVERY payload, not just failures, so the key set
        # stays uniform; ``ok: true`` is inert to the gate, which only excludes ``ok is False``.
        # The model is unaffected either way -- ``wrap.payload_ok`` treats a string result as
        # opaque-True, so the two readers intentionally disagree here (see is_error_payload's note).
        # False ONLY for a genuine source problem (absent/unreadable/unhandled). An unsupported
        # EXTENSION is a correct and permanently stable verdict -- a .zip will never gain an
        # extractor mid-TTL -- so it stays cacheable; re-deriving it on every call would be pure
        # waste. What must not be cached is a verdict the filesystem can invalidate a second later.
        "ok": problem is None,
        "format": fmt,
        "supported": supported,
        "needs_vision": needs_vision,
        "total_tokens": sum(sec.tokens for sec in secs),
        "sections": [{"id": sec.id, "label": sanitize_label(sec.label), "tokens": sec.tokens} for sec in secs],
    }


#: Max per-file rows a directory index returns. The real cost driver is not ``iterdir`` but
#: ``_manifest.read_manifest``, which resolves a CONTENT-ADDRESSED path and therefore sha256s each
#: candidate file (``library_key``). That is cheap per file and unbounded per directory, so the row
#: count is capped and ``file_count``/``truncated`` report the truth about what was left out.
_DIR_MAX_FILES = 200


def _directory_index(d: Path, project_id: int, project_name: str) -> dict:
    """Aggregate the STORED manifests for the supported files directly inside *d*.

    A pure READER. It converts nothing and discovers nothing — that is what makes it cheap, and it
    is also what makes ``unexplored`` mean something: a file reports ``unexplored`` precisely
    because no one has spent a probe on it yet. If the directory call silently discovered as it
    walked, every file would come back ``structure_only`` and the state would carry no information.

    SINGLE-LEVEL, not recursive. Two reasons, both about bounding: a recursive walk over an
    unknown tree has no natural size limit, and the caller already holds a better recursion tool
    (``Glob``) that this one cannot second-guess. A caller who wants a subtree indexes each
    directory it names — explicit and per-level bounded — instead of one call whose cost depends on
    a tree it has not seen.

    Bounded at :data:`_DIR_MAX_FILES` rows, taken in sorted name order so the truncation point is
    deterministic rather than dependent on filesystem order. ``file_count`` is the true number of
    supported files found and ``truncated`` says whether rows were dropped, so an over-cap
    directory is never silently reported as a small one.

    Each row carries the same key set (states differ in VALUES, not in which keys exist) — the same
    rule :func:`_payload` follows, for the same reason.
    """
    # A file belongs in the index if it is CONVERTIBLE (so "unexplored" is a real invitation) or if
    # someone has already recorded something about it. The second half matters: scout legitimately
    # learns things about a .csv or .md by Read-ing them and calls write_manifest, and filtering the
    # index to _DISPATCH extensions silently orphaned exactly that work — the manifest was written,
    # returned ok, and could never be surfaced again. Caught by the live scout, which noticed its own
    # notes going missing. The index is "what we know", not "what we can convert".
    known = _manifest.manifests_by_source(project_id, project_name)

    rows: list[dict] = []
    total = 0
    truncated = False
    for name in sorted(p.name for p in d.iterdir()):
        child = d / name
        try:
            resolved = str(child.resolve())
        except OSError:  # noqa: PERF203 — a broken symlink is skipped, not fatal
            continue
        if _handler(str(child)) is None and resolved not in known:
            continue
        try:
            if not child.is_file():
                continue
        except OSError:  # noqa: PERF203 — a broken symlink is skipped, not fatal
            continue
        total += 1
        if len(rows) >= _DIR_MAX_FILES:
            truncated = True
            continue
        stored = known.get(resolved, {})
        summary = stored.get("summary")
        sections = stored.get("sections")
        rows.append(
            {
                "path": str(child),
                "format": _file_type(str(child)),
                "state": _manifest.manifest_state(stored or None),
                "needs_vision": bool(stored.get("needs_vision", False)),
                "total_tokens": int(stored.get("total_tokens") or 0),
                "sections": sections if isinstance(sections, list) else [],
                "summary": summary if isinstance(summary, str) else None,
            }
        )

    payload = _payload(str(d), "directory", supported=True)
    payload["total_tokens"] = sum(row["total_tokens"] for row in rows)
    payload["directory"] = True
    payload["file_count"] = total
    payload["truncated"] = truncated
    payload["files"] = rows
    return payload


@bio_tool()
def discover_document(path: str, *, project_id: int, project_name: str) -> str:
    """Report a document's structure as JSON — cheaply, WITHOUT converting it.

    The front door to :func:`process_document`. Measured on real fixtures, probing costs 0.2–4.2 ms
    against Docling's ~3 s, so a scout can survey a directory for the price of one conversion.

    Two results are worth more than the section list itself:

    * ``supported: false`` — an unregistered extension, answered without paying a failed heavy call.
    * ``needs_vision: true`` — a scanned/image-only PDF. Today that verdict costs a FULL Docling run
      over every page before the marker can be emitted (see ``_pdf_to_md``); here it is a text-layer
      check on the pypdfium page objects, and the caller goes straight to ``view_as_image``.

    Three behaviors beyond the section list:

    * **A missing or unreadable source is reported as such** (``error`` on the payload) instead of
      as an empty document — see :func:`_source_problem` for why the outer handler could not catch
      it on its own.
    * **The structure layer is persisted** via ``_manifest.write_layer``. This is what ``library/``
      now stores in place of whole-document markdown: hundreds of bytes per source rather than
      megabytes, so durable growth tracks file COUNT rather than document SIZE. It is the same
      auto-cache split ``view_as_image`` uses, and it is what lets a later directory call answer
      from storage. Best-effort — ``write_layer`` never raises and its failure never changes what
      the caller is told.
    * **A DIRECTORY path returns an aggregated index** instead of a single manifest — one row per
      supported file with its ``unexplored``/``structure_only``/``summarized`` state. See
      :func:`_directory_index` for the recursion and bounding decisions.

    ``project_id``/``project_name`` are kernel-injected (``inject_project_context`` in the yaml
    manifest), exactly as for :func:`process_document`, and are hidden from ``input_schema``: the
    manifest store is project-scoped, so discovery needs the same scope its writes and reads use.

    Never raises: any failure degrades to ``supported``/``sections`` reflecting what could be
    determined, matching ``process_document``'s M6 contract.
    """
    try:
        p = Path(path)
        if p.is_dir():
            return json.dumps(_directory_index(p, project_id, project_name), ensure_ascii=False)

        fmt = _file_type(path)
        handler = _handler(path)

        problem = _source_problem(path)
        if problem is not None:
            # ``supported`` keeps meaning "an extractor is registered for this extension" — a
            # missing .pdf is still a format we handle, and saying otherwise would push the caller
            # to ``Read``/``view_as_image``, which cannot read it either. The FILE-level verdict
            # rides ``error``.
            payload = _payload(path, fmt, supported=handler is not None, problem=problem)
            payload["error"] = problem
            return json.dumps(payload, ensure_ascii=False)

        if handler is None:
            return json.dumps(_payload(path, fmt, supported=False), ensure_ascii=False)

        needs_vision = False
        if p.suffix.lower() == ".pdf":
            try:
                needs_vision = bool(_pdf_needs_vision(path))
            except Exception:  # noqa: BLE001 — a probe failure is not a discovery failure
                needs_vision = False

        sections = [] if needs_vision else _outline(path)
        payload = _payload(path, fmt, supported=True, needs_vision=needs_vision, sections=sections)
        _manifest.write_layer(
            path,
            project_id,
            project_name,
            format=fmt,
            supported=True,
            needs_vision=needs_vision,
            total_tokens=payload["total_tokens"],
            sections=payload["sections"],
        )
        return json.dumps(payload, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001 — degrade, never raise
        payload = _payload(str(path), "unknown", supported=False, problem="unhandled")
        payload["error"] = str(exc) or exc.__class__.__name__
        return json.dumps(payload, ensure_ascii=False)


@bio_tool()
def process_document(
    path: str,
    sections: list[str] | None = None,
    *,
    project_id: int,
    project_name: str,
    content_key: str | None = None,
) -> str:
    """Extract the document at *path* into markdown — ONE file per call, scoped to *sections*.

    ``sections`` is REQUIRED and names what to extract. Ids come from ``discover_document``; the
    sentinel ``["*"]`` means the whole document and is legal. Requiring it means a document is never
    converted blind — the caller has to say what it wants, and for a PDF that turns a 400-page
    Docling run into a page-ranged one.

    Resolution order, per section:

    1. **Cache hit** — ``library/<key>/sections/<id>/`` (or ``library/<key>/`` for ``["*"]``),
       gated on ``.complete``. Skips the extractor entirely.
    2. **Cache miss** — the format's own partial path (pdf page range, xlsx sheet) or the shared
       ``##`` slice, written back under the matching dir.

    Size never changes WHAT is returned: whatever was asked for is always served. The ceiling gates
    only the durable ``library/`` write, because ``library/`` has no eviction and would otherwise
    pin megabytes per entry forever. What the model SEES is bounded by the k-cache top stub, which
    is unaffected. See :func:`_persistable`.

    ``content_key`` is kernel-supplied (``cache_content_key`` manifest flag): the kernel already
    hashed the file to content-address the k-cache key, so we REUSE that hash as the library key
    rather than re-reading the file. Not LLM-facing (hidden from ``input_schema``).

    Never raises — a corrupt/unreadable file, a bad section id, or a cache-write failure degrades to
    an inline error marker (M6). Returns the file's markdown (header + body).
    """
    try:
        wanted = normalize_sections(sections)
        key = content_key or library_key(path)

        if wanted == [WILDCARD]:
            # No pre-flight probe: the ceiling no longer decides whether to CONVERT, so there is
            # nothing to learn before converting. (The old probe also had to special-case
            # cheap-outline formats, because ``_outline`` runs the extractor for the rest and would
            # have doubled the work.) The document is converted, served, and then gated on whether
            # it earns a durable entry.
            cached = _cache_lookup(path, key, project_id, project_name)
            if cached is not None:
                body, tok = cached, estimate_tokens(cached)
            else:
                result = _process_one(path)
                body, tok = result.body, result.token_estimate
                if result.status != "error" and _persistable(result.body):
                    _cache_write(path, key, result, project_id, project_name)
        else:
            parts: list[str] = []
            for section_id in wanted:
                subdir = _section_subdir(section_id)
                cached = _cache_lookup(path, key, project_id, project_name, subdir)
                if cached is not None:
                    parts.append(cached)
                    continue
                result = _process_section(path, section_id)
                parts.append(result.body)
                # Per SECTION, on the bytes this write would store. A section is the persisted
                # unit, so gating it here is what closes the old wildcard-only hole: a single-sheet
                # workbook addressed as ``["s1"]`` is the whole document and is bounded identically.
                if result.status != "error" and _persistable(result.body):
                    _cache_write(path, key, result, project_id, project_name, subdir)
            body = "\n\n".join(parts)
            tok = estimate_tokens(body)

        header = format_file_header(path, _file_type(path), tok)
    except Exception as exc:  # noqa: BLE001 — degrade to a marker, never raise (M6)
        body = format_error_marker(path, str(exc) or exc.__class__.__name__)
        tok = estimate_tokens(body)
        header = format_file_header(str(path), "unknown", tok)
    return header + "\n" + body


process_document.input_schema = {  # type: ignore[attr-defined]
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": (
                "Absolute or working-directory-relative path to ONE document to convert to "
                "markdown (.pdf/.docx/.pptx/.xlsx/.html/.htm). Issue parallel calls — one per "
                "file — to convert several documents; the tool converts a single file per call."
            ),
        },
        "sections": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "REQUIRED. Which parts of the document to extract, as section ids from "
                '`discover_document` (e.g. ["p3-7"] for a PDF page range, ["s2"] for a sheet or '
                'heading section). Use ["*"] for the whole document — correct for a single small '
                "file you already hold, but for a large or unfamiliar one call `discover_document` "
                "first and name only the sections you need: extracting 8 pages of a 400-page PDF "
                "costs a fraction of converting all of it."
            ),
        },
    },
    "required": ["path", "sections"],
    "additionalProperties": False,
}


discover_document.input_schema = {  # type: ignore[attr-defined]
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": (
                "Absolute or working-directory-relative path to ONE document "
                "(.pdf/.docx/.pptx/.xlsx/.html/.htm) to inspect. Returns its structure as JSON "
                "without converting it — cheap enough to call on every candidate file before "
                "deciding which are worth extracting. A DIRECTORY path instead returns an index of "
                "the supported files directly inside it (not recursive), each with what is already "
                "known about it: `unexplored`, `structure_only`, or `summarized`."
            ),
        },
    },
    "required": ["path"],
    "additionalProperties": False,
}

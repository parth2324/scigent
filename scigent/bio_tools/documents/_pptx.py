"""PPTX extractor: `_pptx_to_md` (D4, SOFT-2133).

**Layer 1 — a PURE parse.** No filesystem access, no path resolution, no writes:
the extractor reads a ``.pptx`` and returns an :class:`ExtractResult`.  Embedded
images are returned *as blobs* in ``ExtractResult.media`` keyed by a stable
relative ``ref`` filename; the Layer-2 router (``write_media``) is what actually
writes them beside the ``.md``.  This keeps the extractor testable with zero I/O.

Converts a PPTX to structural markdown using python-pptx (MIT):

* one ``## Slide N`` section per slide (``#`` is reserved for the router's file
  delimiter; sub-structure lives at ``###``);
* text frames → prose/bullets; tables → markdown tables, large ones routed
  through ``chunk_large_table()`` → ``### Rows a–b`` holes;
* group shapes are recursed (nested text / tables / pictures all survive);
* **embedded pictures (spec §7.4)** — each significant raster (per the shared
  ``is_significant`` predicate, capped at ``MEDIA_CAP`` per file) is assigned a
  stable ref ``slide{N}-img{M}.<ext>``, added to ``ExtractResult.media`` as
  ``ref → (bytes, ext, w, h, "slide N")``, and surfaced under its slide with a
  ``⟨needs-vision: <ref> – slide N⟩`` marker so the reader drills it via
  ``view_as_image``.  Excess images collapse into one
  ``⟨+K more images not shown⟩`` note.  Sub-threshold decorative rasters are dropped.
* charts → a lightweight ``_[chart: …]_`` breadcrumb (vector objects, not rasters
  — out of §7.4's extract scope).

``ExtractResult.status`` is always ``"ok"`` (or ``"error"``): the needs-vision
signal for embedded pictures is an inline body *marker*, not a whole-file status
— a text-only slide never emits one.
"""

from __future__ import annotations

from scigent.bio_tools.documents._common import (
    MEDIA_CAP,
    ExtractResult,
    chunk_large_table,
    estimate_tokens,
    format_error_marker,
    format_needs_vision_marker,
    format_overflow_marker,
    is_significant,
    sanitize_table_cell,
)

_MAX_TABLE_ROWS = 100

# Cache the enum values at import time; degrades gracefully if the enum import
# fails (e.g. missing optional dep) — the shape-type checks below then no-op.
try:
    from pptx.enum.shapes import MSO_SHAPE_TYPE as _MSO
    from pptx.enum.shapes import PP_PLACEHOLDER as _PP_PH

    _TITLE_PLACEHOLDER_TYPES: frozenset = frozenset({_PP_PH.TITLE, _PP_PH.CENTER_TITLE})
    _PICTURE_TYPES: frozenset = frozenset({_MSO.PICTURE, _MSO.LINKED_PICTURE})
    _GROUP_TYPE = _MSO.GROUP
except Exception:  # pragma: no cover
    _TITLE_PLACEHOLDER_TYPES = frozenset()
    _PICTURE_TYPES = frozenset()
    _GROUP_TYPE = object()  # sentinel that never equals a real shape_type


# ---------------------------------------------------------------------------
# Text / table / chart rendering
# ---------------------------------------------------------------------------


def _is_title_shape(shape) -> bool:
    # ``placeholder_format`` RAISES ValueError on a non-placeholder shape (e.g. a
    # plain textbox or a grouped shape), so gate on the safe ``is_placeholder``
    # boolean first rather than relying on getattr's AttributeError-only default.
    if not getattr(shape, "is_placeholder", False):
        return False
    ph = shape.placeholder_format
    if _TITLE_PLACEHOLDER_TYPES and ph.type in _TITLE_PLACEHOLDER_TYPES:
        return True
    # idx 0 is the title placeholder by convention in every standard layout.
    return ph.idx == 0


def _text_frame_lines(shape) -> list[str]:
    """Render a text-frame shape to a list of markdown lines.

    Title placeholders → ``### <text>`` (sub-heading inside ``## Slide N``).
    Body placeholders / text boxes → bullet lines with level-based indentation.
    Empty paragraphs are silently skipped.
    """
    is_title = _is_title_shape(shape)
    lines: list[str] = []
    for para in shape.text_frame.paragraphs:
        text = para.text.strip()
        if not text:
            continue
        if is_title:
            lines.append(f"### {text}")
        else:
            indent = "  " * para.level
            lines.append(f"{indent}- {text}")
    return lines


def _table_md(shape) -> str:
    """Render a table shape to a markdown table string.

    The header row and ``---`` separator are always emitted literally.
    Body rows are routed through ``chunk_large_table()`` — small tables
    are returned as-is; large tables are split into ``### Rows a–b``
    sub-sections so the k-cache stubber can carve selectable holes.
    """
    table = shape.table
    all_rows = list(table.rows)
    if not all_rows:
        return ""

    def _cell_text(cell) -> str:
        return sanitize_table_cell(cell.text)

    def _row_to_md(row) -> str:
        return "| " + " | ".join(_cell_text(c) for c in row.cells) + " |"

    header_md = _row_to_md(all_rows[0])
    n_cols = len(list(all_rows[0].cells))
    sep_md = "| " + " | ".join(["---"] * n_cols) + " |"
    body_mds = [_row_to_md(r) for r in all_rows[1:]]

    chunked = chunk_large_table(body_mds, max_rows=_MAX_TABLE_ROWS)
    # filter(None, ...) drops the empty string produced by chunk_large_table([])
    if "### Rows " not in chunked:
        return "\n".join(filter(None, [header_md, sep_md, chunked]))
    # Large table: blank line before first chunk + repeat header inside each chunk.
    repeated = []
    for line in chunked.split("\n"):
        repeated.append(line)
        if line.startswith("### Rows "):
            repeated.append(header_md)
            repeated.append(sep_md)
    return header_md + "\n" + sep_md + "\n\n" + "\n".join(repeated)


def _clean_label(text: str, fallback: str) -> str:
    """Collapse whitespace/newlines in a breadcrumb label; fall back if empty."""
    label = " ".join((text or "").split()).strip()
    return label or fallback


def _chart_label(shape) -> str:
    """The chart's title text if present, else the shape name."""
    try:
        chart = shape.chart
        if chart.has_title:
            title = chart.chart_title.text_frame.text
            if title and title.strip():
                return _clean_label(title, shape.name)
    except Exception:  # pragma: no cover
        pass
    return _clean_label(getattr(shape, "name", ""), "chart")


# ---------------------------------------------------------------------------
# Embedded-picture collection (blobs only — the router writes them)
# ---------------------------------------------------------------------------


def _picture_blob(shape) -> tuple[bytes, str, int, int] | None:
    """Return a picture shape's ``(data, ext, width, height)`` or None.

    ``None`` on any failure (linked-but-missing image, odd part type) so a bad
    picture never fails the slide.  Pure — reads the in-memory blob only.
    """
    try:
        image = shape.image
        width, height = image.size
        return (image.blob, f".{image.ext}", width, height)
    except Exception:  # pragma: no cover — best-effort; skip unreadable pictures
        return None


def _collect_shapes(shapes, slide_num: int, out_lines: list[str], pics: list) -> None:
    """Walk *shapes*, appending text/table/chart lines to *out_lines* and picture
    candidates ``(data, ext, w, h, slide_num)`` to *pics*.  Recurses into groups.

    Dispatch order (a shape matches at most one arm): group → recurse · text frame
    → prose/bullets · table → markdown table · chart → ``_[chart: …]_`` breadcrumb ·
    picture → collected as a blob (§7.4).  Other shape types contribute nothing.
    """
    for shape in shapes:
        # ``shape_type`` is a property that can RAISE on a broken/unrecognized
        # shape (not just AttributeError) — guard the access so one bad shape
        # is skipped rather than aborting an otherwise-readable deck.
        try:
            shape_type = getattr(shape, "shape_type", None)
        except Exception:  # noqa: BLE001 — one bad shape must not fail the slide
            # Fall THROUGH rather than skip: a <p:sp> with no geometry raises here yet still reports
            # has_text_frame, so `continue` would silently drop readable text with no marker. Only the
            # TYPE is unknown; the text/table branches below can still extract from it.
            shape_type = None
        if shape_type == _GROUP_TYPE:
            _collect_shapes(shape.shapes, slide_num, out_lines, pics)
        elif getattr(shape, "has_text_frame", False):
            out_lines.extend(_text_frame_lines(shape))
        elif getattr(shape, "has_table", False):
            tmd = _table_md(shape)
            if tmd:
                out_lines.append(tmd)
        elif getattr(shape, "has_chart", False):
            out_lines.append(f"_[chart: {_chart_label(shape)}]_")
        elif shape_type in _PICTURE_TYPES:
            blob = _picture_blob(shape)
            if blob is not None:
                pics.append((*blob, slide_num))


# ---------------------------------------------------------------------------
# Public extractor (Layer 1 — pure)
# ---------------------------------------------------------------------------


def _pptx_to_md(path: str) -> ExtractResult:
    """Extract *path* (PPTX) to a structural markdown ``ExtractResult``.

    Pure: no filesystem writes.  Significant embedded pictures are returned as
    blobs in ``ExtractResult.media`` (``ref → (bytes, ext, w, h, "slide N")``) and
    surfaced with ``⟨needs-vision: <ref> – slide N⟩`` markers; the router writes
    them.  Returns ``status="error"`` on any parse failure.
    """
    try:
        from pptx import Presentation
    except ImportError:  # pragma: no cover
        body = format_error_marker(path, "python-pptx not installed")
        return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))

    try:
        prs = Presentation(path)
    except Exception as exc:
        body = format_error_marker(path, f"{type(exc).__name__}: {exc}")
        return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))

    # Pass 1 — render text/tables/charts per slide; collect picture candidates.
    slide_lines: list[list[str]] = []
    pics: list[tuple[bytes, str, int, int, int]] = []
    for slide_num, slide in enumerate(prs.slides, start=1):
        lines: list[str] = [f"## Slide {slide_num}"]
        _collect_shapes(slide.shapes, slide_num, lines, pics)
        slide_lines.append(lines)

    # Pass 2 — keep significant pictures (shared predicate), cap per file, and for
    # each keeper mint a stable ref + media entry + needs-vision marker under its
    # slide. No I/O here — the router writes media[ref] beside the .md.
    media: dict[str, tuple[bytes, str, int, int, str]] = {}
    per_slide_count: dict[int, int] = {}
    overflow = 0
    for data, ext, w, h, slide_num in pics:
        if not is_significant(len(data), w, h):
            continue
        if len(media) >= MEDIA_CAP:
            overflow += 1
            continue
        m = per_slide_count.get(slide_num, 0) + 1
        per_slide_count[slide_num] = m
        ref = f"slide{slide_num}-img{m}{ext}"
        where = f"slide {slide_num}"
        media[ref] = (data, ext, w, h, where)
        slide_lines[slide_num - 1].append(format_needs_vision_marker(ref, 0, where=where))

    body = "\n\n".join("\n".join(lines) for lines in slide_lines)
    if overflow > 0:
        overflow_marker = format_overflow_marker(overflow)
        body = f"{body}\n\n{overflow_marker}" if body else overflow_marker

    return ExtractResult(
        body=body,
        status="ok",
        page_count=len(prs.slides),
        section_count=len(slide_lines),
        token_estimate=estimate_tokens(body),
        media=media,
    )

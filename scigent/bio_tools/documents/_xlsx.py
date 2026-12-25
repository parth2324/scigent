"""XLSX extractor (D5, SOFT-2134).

``_xlsx_to_md(path) -> ExtractResult`` renders a workbook to markdown using
**openpyxl** (MIT):

* Opened with ``data_only=True`` so cells show computed values, never formula text.
* One ``## <sheet name>`` section per sheet — level-2, because ``#`` is reserved
  for the per-file delimiter the batch router prepends (heading contract, spec §5.3).
* Each sheet's first row is treated as the table header; the data rows are passed
  through the shared :func:`chunk_large_table` (D1) so a sheet over the row
  threshold splits into ``### Rows a–b`` sub-sections — labelled, directly-selectable
  holes instead of one edge-biased megahole (spec §5.4; XLSX is the main beneficiary).
  The header row + ``| --- |`` delimiter are **re-emitted inside every chunk** so each
  ``### Rows a–b`` hole is a self-describing, valid markdown table when drilled.

``_xlsx_outline(path) -> list[Section]`` and ``_xlsx_section(path, "s3")`` are the
*discovery pair* (``discover_document`` design §2.3).  XLSX owns a custom outline
rather than using the shared ``##``-slicing fallback because probing a workbook by
running ``_xlsx_to_md`` would materialise every row: ``chunk_large_table`` is lossless
by design, so a million-row sheet becomes a million markdown rows.  The outline reads
sheet *metadata* only — never a cell — and therefore costs a dimension parse per sheet.

The extractor never returns ``needs_vision`` — spreadsheets are always text.  A load
failure (corrupt / encrypted / missing openpyxl) yields ``status="error"`` with an
``⟨error: …⟩`` marker.

Known limitations (values are always truthful, just not display-faithful):

* Values are stringified with ``str()`` — a ``datetime`` renders with its time
  component (``2024-03-15 00:00:00``) and number formats (``%``, currency, rounding)
  are not applied (``data_only`` yields the raw value, not the formatted string).
* The first row is always treated as the header, so a leading blank/spacer row
  becomes an empty header.  Hidden sheets are included (data is never hidden from the
  agent).  A workbook openpyxl cannot parse at all (e.g. an empty chart-sheet) yields
  a per-file ``⟨error: …⟩`` marker — the batch's other files are unaffected.
"""

from __future__ import annotations

import re

from scigent.bio_tools.documents._common import (
    ExtractResult,
    Section,
    chunk_large_table,
    estimate_tokens,
    format_error_marker,
    sanitize_table_cell,
)


def _cell_to_str(value: object) -> str:
    """Render one cell value for a markdown table cell.

    ``None`` (blank / uncached-formula) → empty string.  Newlines are flattened to
    spaces and pipes escaped so a cell value can never break the table grid.
    """
    if value is None:
        return ""
    return sanitize_table_cell(str(value))


def _row_to_md(cells: list, ncols: int) -> str:
    """Render a single spreadsheet row as a markdown table row, padded to *ncols*."""
    vals = [_cell_to_str(cells[i]) if i < len(cells) else "" for i in range(ncols)]
    return "| " + " | ".join(vals) + " |"


def _trim_trailing_empty(rows: list[list]) -> list[list]:
    """Drop trailing all-blank rows (openpyxl read-only can over-report the range)."""
    while rows and all(cell is None for cell in rows[-1]):
        rows.pop()
    return rows


def _repeat_header_per_chunk(chunked: str, header_row: str, delimiter: str) -> str:
    """Re-emit ``header_row`` + ``delimiter`` after every ``### Rows a–b`` heading.

    ``chunk_large_table`` produces the labelled sub-section headings; this makes each
    one a self-describing, valid markdown table (otherwise the heading would break the
    grid and chunks 2..N would have no column header when drilled).
    """
    # Convention: every chunk is self-describing — header + delimiter follow each heading.
    out: list[str] = []
    for line in chunked.split("\n"):
        out.append(line)
        if line.startswith("### Rows "):
            out.append(header_row)
            out.append(delimiter)
    return "\n".join(out)


def _sheet_to_md(title: str, rows: list[list]) -> str:
    """Render one worksheet as a ``## <title>`` section."""
    header = f"## {title}"
    if not rows:
        return f"{header}\n\n_(empty sheet)_"

    ncols = max(len(row) for row in rows)
    md_rows = [_row_to_md(row, ncols) for row in rows]

    header_row = md_rows[0]
    delimiter = "| " + " | ".join(["---"] * ncols) + " |"
    data_rows = md_rows[1:]

    body = chunk_large_table(data_rows)  # "" when there are no data rows
    if not body:
        # Header-only sheet: emit the header + delimiter, no body.
        return f"{header}\n\n{header_row}\n{delimiter}"
    if "### Rows " in body:
        # Large sheet: repeat header + delimiter inside each labelled chunk.
        return f"{header}\n\n{_repeat_header_per_chunk(body, header_row, delimiter)}"
    # Small sheet: one contiguous table.
    return f"{header}\n\n{header_row}\n{delimiter}\n{body}"


def _ws_to_md(ws) -> str:
    """Walk one open worksheet's cells and render it as a ``## <title>`` section.

    The single authored home for "worksheet object → markdown section", shared by the
    whole-document path (:func:`_xlsx_to_md`) and the section-scoped path
    (:func:`_xlsx_section`) so a section's bytes are identical to that sheet's bytes in
    the whole-document render.

    Reads every cell (via ``iter_rows``) — the expensive walk the cheap
    :func:`_xlsx_outline` exists to avoid.  Raises whatever openpyxl raises; both callers
    funnel that into an error marker.
    """
    return _sheet_to_md(ws.title, _trim_trailing_empty([list(r) for r in ws.iter_rows(values_only=True)]))


def _error_reason(exc: Exception) -> str:
    """Condense an exception to a single short line for the error marker."""
    text = str(exc).strip()
    first = text.splitlines()[0] if text else exc.__class__.__name__
    return first[:120]


def _xlsx_to_md(path: str) -> ExtractResult:
    """Extract an ``.xlsx`` workbook at *path* to markdown."""
    try:
        from openpyxl import load_workbook
    except ImportError:
        body = format_error_marker(path, "openpyxl not installed — install the '[document]' extra")
        return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))

    try:
        wb = load_workbook(path, data_only=True, read_only=True)
    except Exception as exc:  # noqa: BLE001 — corrupt/encrypted/unsupported all funnel to one marker
        body = format_error_marker(path, _error_reason(exc))
        return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))

    try:
        # openpyxl read-only ``iter_rows`` parses LAZILY — a corruption can surface
        # mid-iteration as a raw ValueError. Funnel it to the same error marker the
        # load path uses so one bad sheet/file degrades to a marker instead of
        # raising out and killing the whole process_document batch.
        sections = [_ws_to_md(ws) for ws in wb.worksheets]
    except Exception as exc:  # noqa: BLE001 — mid-walk corruption must not abort the batch
        body = format_error_marker(path, _error_reason(exc))
        return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))
    finally:
        wb.close()

    body = "\n\n".join(sections)
    return ExtractResult(
        body=body,
        status="ok",
        section_count=len(sections),
        token_estimate=estimate_tokens(body),
    )


# ---------------------------------------------------------------------------
# Discovery pair — cheap outline + section-scoped extract (discover_document §2.3)
# ---------------------------------------------------------------------------

# Section ids are ``s<N>``, N 1-based. Anchored + no leading zeros so ``s01``/``s1x``/``s0``
# are rejected rather than silently coerced to a neighbouring sheet.
_SECTION_ID_RE = re.compile(r"^s([1-9][0-9]*)$")

# Rendered width assumed by the metadata-only outline: ~10 characters per markdown table
# cell — a ~7-character value (an id, a float, a short label) plus the ``" | "`` separator
# ``_row_to_md`` emits around it.  Deliberately rounded UP: measured 6.5–8.9 real chars/cell
# on livetest/fixtures/d_epic/small/biomarker_results.xlsx and ~10.0 on a 100k-row float
# sheet, so this over-reports a small dense sheet (harmless — it is far under any gate) and
# stays honest on the huge sheet the ``["*"]`` pre-flight gate exists to stop.
_EST_CHARS_PER_CELL = 10

# Per-row grid overhead: the leading ``"| "``, the trailing ``" |"``, and the newline.
_EST_CHARS_PER_ROW = 3


def _estimate_sheet_tokens(title: str, max_row: int | None, max_column: int | None) -> int:
    """Project a sheet's rendered token count from its DIMENSIONS alone.

    Mirrors :func:`~scigent.bio_tools.documents._common.estimate_tokens`' 4-chars-per-token
    rule applied to a projected character count, since the real characters cannot be
    counted without reading the cells this whole path exists to avoid.

    Assumption: ``rows x cols`` cells at :data:`_EST_CHARS_PER_CELL` characters each, plus
    :data:`_EST_CHARS_PER_ROW` of grid per row, plus the ``## <title>`` heading.  An
    unsized sheet (``max_row``/``max_column`` ``None`` — the workbook's XML carries no
    ``<dimension>``) yields ``0``; counting it would mean scanning every row.
    """
    if not max_row or not max_column:
        return 0
    chars = len(title) + 5  # "## " + title + the blank line after the heading
    chars += max_row * (max_column * _EST_CHARS_PER_CELL + _EST_CHARS_PER_ROW)
    return max(0, chars // 4)


def _xlsx_outline(path: str) -> list[Section]:
    """List a workbook's sheets as :class:`Section` s **without reading a single cell**.

    XLSX is one of the two formats that cannot be probed by running its extractor:
    ``chunk_large_table`` is lossless by design, so ``_xlsx_to_md`` on a million-row sheet
    materialises a million markdown rows — exactly the blow-up ``discover_document``
    exists to prevent.  This reads only ``ws.title`` and the ``<dimension>`` bounds
    openpyxl already parsed at load (``ReadOnlyWorksheet._get_size``, which stops at the
    ``<sheetData>`` tag), so cost is independent of the number of rows.

    ``data_only`` is deliberately NOT passed: it only selects which value a *cell* yields
    (cached result vs. formula text), and this pass never touches a cell.

    Ids are ``s<N>``, 1-based over ``wb.worksheets`` in workbook order — the SAME
    numbering the shared ``##``-slicer would derive from the rendered markdown, because
    ``_xlsx_to_md`` emits exactly one ``## <sheet title>`` section per worksheet.  The two
    must agree or a discovered id would resolve to the wrong sheet.

    ``tokens`` is an ESTIMATE (see :func:`_estimate_sheet_tokens`), not a count: it is
    derived from the row/column dimensions and assumes a short value in every cell of the
    declared rectangle, tuned to err HIGH (a size gate that under-reports is the one that
    fails).  It over-reports a SPARSE or VERY WIDE sheet — blank cells inside the declared
    rectangle are charged as if populated — and under-reports a sheet of long free-text
    cells; a sheet whose XML declares no ``<dimension>`` reports ``0``.  Callers must treat
    it as a size signal for navigation and gating, never as a byte contract.

    Never raises — an outline is a best-effort probe, so a missing openpyxl, a corrupt or
    encrypted workbook, or a mid-walk parse failure all degrade to ``[]``, which the router
    reads as "no cheap outline available".
    """
    try:
        from openpyxl import load_workbook
    except ImportError:
        return []

    wb = None
    try:
        wb = load_workbook(path, read_only=True)
        # openpyxl read-only parses LAZILY, so a corruption can surface here rather than at
        # load; ``.title``/``.max_row`` are metadata, but building the sheet list is not free
        # of parsing. Same funnel as _xlsx_to_md, degraded to [] instead of a marker.
        return [
            Section(
                id=f"s{idx}",
                label=ws.title,
                tokens=_estimate_sheet_tokens(ws.title, ws.max_row, ws.max_column),
            )
            for idx, ws in enumerate(wb.worksheets, start=1)
        ]
    except Exception:  # noqa: BLE001 — a probe never raises; absent outline == fall back
        return []
    finally:
        if wb is not None:
            try:
                wb.close()
            except Exception:  # noqa: BLE001 — closing a half-parsed archive must not raise
                pass


def _xlsx_section(path: str, section_id: str) -> ExtractResult:
    """Extract the single worksheet addressed by *section_id* (``s<N>``, 1-based).

    Renders through the same :func:`_ws_to_md` the whole-document path uses, so this body
    is byte-identical to that sheet's slice of ``_xlsx_to_md(path).body``.

    Never raises (M6): a malformed or out-of-range id, a missing openpyxl, a corrupt
    workbook, or a mid-walk parse failure all return ``status="error"`` with an
    ``⟨error: …⟩`` marker body.
    """
    m = _SECTION_ID_RE.match(section_id.strip() if isinstance(section_id, str) else "")
    if not m:
        body = format_error_marker(path, f"unknown section id {section_id!r} – expected 's<N>' (1-based sheet index)")
        return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))
    index = int(m.group(1))

    try:
        from openpyxl import load_workbook
    except ImportError:
        body = format_error_marker(path, "openpyxl not installed — install the '[document]' extra")
        return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))

    try:
        wb = load_workbook(path, data_only=True, read_only=True)
    except Exception as exc:  # noqa: BLE001 — corrupt/encrypted/unsupported all funnel to one marker
        body = format_error_marker(path, _error_reason(exc))
        return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))

    try:
        sheets = wb.worksheets
        if index > len(sheets):
            body = format_error_marker(
                path, f"section '{section_id}' out of range – workbook has {len(sheets)} sheet(s)"
            )
            return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))
        section = _ws_to_md(sheets[index - 1])
    except Exception as exc:  # noqa: BLE001 — mid-walk corruption must not abort the batch
        body = format_error_marker(path, _error_reason(exc))
        return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))
    finally:
        wb.close()

    return ExtractResult(
        body=section,
        status="ok",
        section_count=1,
        token_estimate=estimate_tokens(section),
    )

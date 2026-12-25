"""D3 — DOCX extractor: `_docx_to_md` using python-docx (MIT).

Layer-1 **pure parse** (no IO, no ``doc_dir``, no writes).  Paragraph styles map
to markdown headings starting at ``##`` (``#`` is reserved for the per-file
delimiter emitted by the router).  Tables render as markdown, routed through
``chunk_large_table`` past the row threshold so they collapse into labelled
``### Rows a–b`` holes rather than one edge-biased megahole.

Embedded images (spec §7.4) are surfaced without touching the filesystem: the
extractor finds significant rasters, returns each blob in ``ExtractResult.media``
keyed by a stable relative ``ref``, and emits the *final*
``⟨needs-vision: <ref> – <where>⟩`` marker in the body at the figure's position.
The router (Layer 2) writes each ``ref`` beside the ``.md`` — no rewrite, because
junk is filtered here (before a ref exists) so every ref is guaranteed a file.
"""

from __future__ import annotations

import re

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table as _DocxTable
from docx.text.paragraph import Paragraph as _DocxParagraph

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

# XML tags for body-level block elements + embedded-image resolution.
_W_P = qn("w:p")
_W_TBL = qn("w:tbl")
_A_BLIP = qn("a:blip")
_R_EMBED = qn("r:embed")
_W_PSTYLE = qn("w:pStyle")
_W_VAL = qn("w:val")
_W_NUMPR = qn("w:numPr")
_W_ILVL = qn("w:ilvl")
_W_NUMID = qn("w:numId")

# Style-name OR style-ID → ATX heading prefix.
# python-docx exposes the name ("Heading 1") but the OOXML style ID is "Heading1" (no space).
# We read the ID directly from the raw XML element (bypassing the slow styles registry) so the
# regex accepts both forms: \s* makes the space optional.
# 'Heading 1'/'Heading1' → '##', …, 'Heading 6'/'Heading6' → '######'.
# '#' (level-1) is reserved for the per-file delimiter — document headings start at '##'.
_HEADING_RE = re.compile(r"^Heading\s*(\d+)$", re.IGNORECASE)

# A ref is a safe *relative* filename (no path separators, no leading dot/dash).
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# List style ID → (kind, level).  Word's built-in list styles carry the nesting depth in the
# style name itself ('ListBullet2' = depth 2); the un-suffixed form is depth 1.  Accepts the
# spaced style *name* ('List Bullet 2') as well, for the same reason _HEADING_RE does.
#
# 'ListParagraph' is deliberately NOT matched.  Word applies it to plain indented paragraphs
# constantly — it means "this paragraph is list-shaped", not "this paragraph is a list item".
# Only the numPr below makes a ListParagraph an actual item, so matching the style alone would
# turn ordinary indented prose into false bullets.
_LIST_STYLE_RE = re.compile(r"^List\s*(Bullet|Number)\s*(\d*)$", re.IGNORECASE)

# numFmt values that render as an ordered (numbered) list.  Anything else — 'bullet', the
# picture/custom formats — renders as '-'.
_ORDERED_NUM_FMTS = frozenset(
    {
        "decimal",
        "decimalZero",
        "decimalEnclosedCircle",
        "decimalEnclosedParen",
        "lowerLetter",
        "upperLetter",
        "lowerRoman",
        "upperRoman",
        "ordinal",
        "ordinalText",
        "cardinalText",
    }
)


def _heading_prefix(style_name: str) -> str | None:
    m = _HEADING_RE.match(style_name)
    if not m:
        return None
    level = int(m.group(1))
    # level 1 → '##' (2 hashes), level 2 → '###', …, capped at '######'.
    hashes = min(level + 1, 6)
    return "#" * hashes


class _Numbering:
    """Resolves ``numId`` → ``numFmt`` through the document's ``numbering.xml``.

    A ``numPr`` only names a numbering *definition*; whether that definition renders as
    ``-`` or ``1.`` lives one or two indirections away (``num`` → ``abstractNum`` → ``lvl``).
    Resolving it is what separates a bullet list from an ordered one, and an ordered list
    flattened to bullets loses sequence — the thing that makes a dosing schedule or a
    stepwise protocol readable.

    Lookups are memoised per ``(numId, ilvl)``.  Documents with no numbering part (common
    for simple/style-only docs) degrade to "everything is a bullet" rather than raising.
    """

    def __init__(self, doc) -> None:
        self._cache: dict[tuple[str, int], bool] = {}
        self._num_to_abstract: dict[str, str] = {}
        self._abstract: dict[str, object] = {}
        try:
            root = doc.part.numbering_part.element
        except (AttributeError, KeyError, NotImplementedError, ValueError):
            return  # no numbering part — every numPr degrades to a bullet
        for num in root.findall(qn("w:num")):
            ref = num.find(qn("w:abstractNumId"))
            if ref is not None:
                self._num_to_abstract[num.get(_W_NUMID, "")] = ref.get(_W_VAL, "")
        for abstract in root.findall(qn("w:abstractNum")):
            self._abstract[abstract.get(qn("w:abstractNumId"), "")] = abstract

    def is_ordered(self, num_id: str, ilvl: int) -> bool:
        key = (num_id, ilvl)
        if key in self._cache:
            return self._cache[key]
        ordered = False
        abstract = self._abstract.get(self._num_to_abstract.get(num_id, ""))
        if abstract is not None:
            for lvl in abstract.findall(qn("w:lvl")):  # type: ignore[attr-defined]
                if lvl.get(_W_ILVL, "") == str(ilvl):
                    fmt = lvl.find(qn("w:numFmt"))
                    ordered = fmt is not None and fmt.get(_W_VAL, "") in _ORDERED_NUM_FMTS
                    break
        self._cache[key] = ordered
        return ordered


def _list_info(pPr, style_id: str, numbering: _Numbering | None) -> tuple[int, bool] | None:
    """Return ``(level, ordered)`` for a list paragraph, or None when it isn't one.

    ``numPr`` is checked FIRST because it is what Word actually writes: a real .docx marks
    items with ``ListParagraph`` + ``numPr`` and carries the depth in ``ilvl``.  The style-ID
    branch is the fallback for the ``ListBullet``/``ListNumber`` styles that python-docx and
    other generators emit *without* a numPr — that shape carries its depth in the style name.
    """
    if pPr is None:
        return None

    numPr = pPr.find(_W_NUMPR)
    if numPr is not None:
        ilvl_el = numPr.find(_W_ILVL)
        num_id_el = numPr.find(_W_NUMID)
        try:
            level = int(ilvl_el.get(_W_VAL, "0")) if ilvl_el is not None else 0
        except ValueError:
            level = 0
        num_id = num_id_el.get(_W_VAL, "") if num_id_el is not None else ""
        ordered = numbering.is_ordered(num_id, level) if numbering is not None else False
        return max(level, 0), ordered

    m = _LIST_STYLE_RE.match(style_id)
    if m:
        # 'ListBullet' → depth 1 → level 0; 'ListBullet2' → depth 2 → level 1.
        try:
            depth = int(m.group(2)) if m.group(2) else 1
        except ValueError:
            depth = 1
        return max(depth - 1, 0), m.group(1).lower() == "number"

    return None


def _para_to_md(
    para: _DocxParagraph, numbering: _Numbering | None = None
) -> tuple[str, tuple[int, bool] | None] | None:
    """Convert a paragraph to ``(markdown_line, list_info)``.  Returns None to skip blanks.

    ``list_info`` is ``(level, ordered)`` for a list item and None otherwise.  The caller
    needs it for two things it cannot recover from the rendered line: renumbering ordered
    items, and joining consecutive items tightly instead of as separate paragraphs.

    Style ID is read directly from the paragraph's raw pPr XML element — a single
    attribute lookup — rather than going through python-docx's styles registry, which
    triggers an O(n_styles) XML walk on every call and dominates runtime for large docs.
    ``numPr`` is read the same way, so list detection costs one more ``find`` — the same
    cost class, no registry walk.

    List items render with two-space-per-level indentation, matching the PPTX extractor's
    convention (``_pptx.py``).  Ordered items are emitted as ``1.`` and renumbered by the
    caller, which owns the per-level counters.
    """
    text = para.text.strip()
    if not text:
        return None

    # Read style ID (e.g. "Heading1") straight from XML — no registry lookup.
    style_id = ""
    pPr = para._element.pPr
    if pPr is not None:
        ps = pPr.find(_W_PSTYLE)
        if ps is not None:
            style_id = ps.get(_W_VAL, "")

    prefix = _heading_prefix(style_id)
    if prefix:
        return f"{prefix} {text}", None

    info = _list_info(pPr, style_id, numbering)
    if info is not None:
        level, ordered = info
        return f"{'  ' * level}{'1.' if ordered else '-'} {text}", info

    return text, None


def _row_to_md(row) -> str:
    cells = [sanitize_table_cell(c.text) for c in row.cells]
    return "| " + " | ".join(cells) + " |"


def _table_to_md(table: _DocxTable, *, max_rows: int) -> str:
    """Convert a DOCX table to a markdown table string.

    The header row + separator are emitted once as a preamble; only the *data*
    rows are routed through ``chunk_large_table``.  So the ``### Rows a–b``
    labels are true data-row numbers (not offset by the header/separator lines).
    For chunked tables, the header + separator are re-emitted after every
    ``### Rows a–b`` heading so each chunk is self-describing.
    """
    rows = table.rows
    if not rows:
        return ""

    header_cells = [sanitize_table_cell(c.text) for c in rows[0].cells]
    header_line = "| " + " | ".join(header_cells) + " |"
    sep_line = "|" + "|".join("---" for _ in header_cells) + "|"

    data_rows = [_row_to_md(r) for r in rows[1:]]
    if not data_rows:
        return header_line + "\n" + sep_line

    body = chunk_large_table(data_rows, max_rows=max_rows)
    if "### Rows " not in body:
        # Small table — no chunk headings, plain assembly.
        return header_line + "\n" + sep_line + "\n" + body

    # Chunked table: re-insert header + sep after every ### Rows … heading line.
    result_lines: list[str] = []
    first_chunk = True
    for line in body.splitlines():
        if line.startswith("### Rows "):
            if first_chunk:
                result_lines.append("")  # blank line so heading renders correctly
                first_chunk = False
            result_lines.append(line)
            result_lines.append(header_line)
            result_lines.append(sep_line)
        else:
            result_lines.append(line)
    return header_line + "\n" + sep_line + "\n" + "\n".join(result_lines)


def _para_images(para: _DocxParagraph, doc) -> list[tuple[bytes, str, int, int, str]]:
    """Return ``(blob, ext, px_w, px_h, partname)`` for each embedded raster in *para*.

    Resolves modern DrawingML pictures (inline + floating) via each ``a:blip``'s
    ``r:embed`` relationship → the document's image part.  Linked images
    (``r:link``, no local blob) and any unresolvable/corrupt part are skipped so
    a bad image never fails the whole extraction.  Legacy VML ``w:pict`` images
    are not handled.
    """
    out: list[tuple[bytes, str, int, int, str]] = []
    for blip in para._p.findall(".//" + _A_BLIP):
        rid = blip.get(_R_EMBED)
        if not rid:
            continue
        try:
            part = doc.part.related_parts[rid]
            image = part.image
            out.append((part.blob, image.ext, image.px_width, image.px_height, str(part.partname)))
        except Exception:
            continue
    return out


def _ref_for(partname: str, fig_n: int, ext: str) -> str:
    """Stable relative filename for a kept image: source media name if clean, else imgN.ext.

    *ext* is expected to be dotted (e.g. ``.png``); the fallback filename is
    constructed as ``img{fig_n}{ext}`` so no extra dot is introduced.
    """
    name = partname.rsplit("/", 1)[-1]
    if _SAFE_REF_RE.match(name):
        return name
    return f"img{fig_n}{ext}"


def _docx_to_md(path: str, *, _max_table_rows: int = 100) -> ExtractResult:
    """Extract *path* (a .docx file) to structured markdown + embedded-image refs.

    * Paragraph heading styles map to ``##`` / ``###`` / … (``#`` reserved for
      the router's file-delimiter).
    * Tables render as markdown; tables over ``_max_table_rows`` *data* rows are
      chunked into ``### Rows a–b`` sub-sections via ``chunk_large_table``.
    * Significant embedded images (``is_significant`` + ``MEDIA_CAP``) are
      returned in ``ExtractResult.media`` keyed by a stable ``ref``, with a final
      ``⟨needs-vision: <ref> – <where>⟩`` marker emitted at the figure position;
      images past the cap collapse into one ``⟨+K more images not shown⟩``.
      Decorative sub-threshold blobs are dropped (no ref, no media entry).
    * Pure: no filesystem writes.  Any parse failure returns an ``⟨error…⟩``
      marker so the router can continue the batch.
    """
    try:
        doc = Document(path)
    except Exception as exc:
        body = format_error_marker(path, str(exc))
        return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))

    lines: list[str] = []
    is_item: list[bool] = []  # parallel to `lines`: True where the line is a list item
    section_count = 0
    section: str | None = None  # nearest preceding heading text, for the <where> label
    media: dict[str, tuple[bytes, str, int, int, str]] = {}
    kept = 0  # significant images kept so far (also the figure ordinal)
    overflow = 0  # significant images dropped for exceeding MEDIA_CAP
    numbering = _Numbering(doc)
    counters: dict[int, int] = {}  # ordered-list running count, per nesting level

    def _emit(line: str, *, item: bool = False) -> None:
        lines.append(line)
        is_item.append(item)

    for child in doc.element.body:
        tag = child.tag
        if tag == _W_P:
            para = _DocxParagraph(child, doc)
            rendered = _para_to_md(para, numbering)
            if rendered is not None:
                md, info = rendered
                if info is None:
                    counters.clear()  # a non-item ends any run of ordered items
                else:
                    level, ordered = info
                    for deeper in [lv for lv in counters if lv > level]:
                        del counters[deeper]  # a shallower item restarts its sub-lists
                    if ordered:
                        counters[level] = counters.get(level, 0) + 1
                        # _para_to_md emits a placeholder '1.'; only the caller knows the
                        # item's position in the run, so the real ordinal is stamped here.
                        md = md.replace("1.", f"{counters[level]}.", 1)
                _emit(md, item=info is not None)
                if md.startswith("#"):  # _para_to_md only prefixes headings with '#'
                    section_count += 1
                    section = para.text.strip()

            for blob, ext, width, height, partname in _para_images(para, doc):
                if not is_significant(len(blob), width, height):
                    continue  # decorative — dropped before a ref exists
                if kept >= MEDIA_CAP:
                    overflow += 1
                    continue
                kept += 1
                dotted_ext = f".{ext}"
                where = f"§{section} figure {kept}" if section else f"figure {kept}"
                ref = _ref_for(partname, kept, dotted_ext)
                if ref in media and media[ref][0] != blob:
                    ref = f"img{kept}{dotted_ext}"  # disambiguate a same-name/different-bytes collision
                media[ref] = (blob, dotted_ext, width, height, where)
                _emit(format_needs_vision_marker(ref, 0, where=where))
        elif tag == _W_TBL:
            counters.clear()  # a table ends any run of ordered items
            tbl = _DocxTable(child, doc)
            md = _table_to_md(tbl, max_rows=_max_table_rows)
            if md:
                _emit(md)

    if overflow:
        _emit(format_overflow_marker(overflow))

    # Blocks are separated by a blank line, EXCEPT consecutive list items, which are joined
    # tightly so a list reads as one block instead of N loose paragraphs — the whole point of
    # detecting the list in the first place.
    parts: list[str] = []
    for i, line in enumerate(lines):
        if i:
            parts.append("\n" if is_item[i] and is_item[i - 1] else "\n\n")
        parts.append(line)
    body = "".join(parts)
    return ExtractResult(
        body=body,
        status="ok",
        section_count=section_count,
        token_estimate=estimate_tokens(body),
        media=media,
    )

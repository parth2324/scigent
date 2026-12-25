"""PDF extractor (D2, SOFT-2131) — born-digital PDF → Markdown via vendored Docling.

Uses the PDF-only vendored Docling (``scigent.external.docling``, PyPdfium backend,
OCR disabled by design). The heavy convert-time deps (torch, docling-ibm-models,
transformers, onnxruntime) are imported lazily by Docling *inside* the conversion
call — importing this module only pulls in ``docling-core``, so the package stays
light to import.

needs-vision: born-digital PDFs carry a text layer; scanned/image-only PDFs do
not. We detect the latter by summing the extracted cell text across all pages and
comparing against a per-page floor — an empty/near-empty text layer means the
content is trapped in pixels and needs the vision fallback (D-epic). We NEVER run
OCR here (``do_ocr`` stays ``False``).

Note: we do NOT chunk large tables here. Docling emits already-rendered markdown
tables (``chunk_large_table`` takes a row *list* and is for the row-building
extractors D3–D5). Large uniform tables degrade gracefully via the k-cache. The
one required transform on this path is heading demotion (``normalize_headings``):
the router reserves level-1 ``#`` for its per-file delimiter, so all document
headings must start at ``##``.

Cheap probes (``discover_document``): :func:`_pdf_outline` and
:func:`_pdf_needs_vision` answer "what is in here?" and "is this scanned?" from
pypdfium2's text layer in ~1-4 ms. They MUST NOT import or invoke Docling — that
~1000x gap is the whole point of the discover/process split, and a test asserts
``scigent.external.docling`` never enters ``sys.modules`` across either call.
"""

from __future__ import annotations

import contextlib
import os
import re
import threading

from scigent.bio_tools.documents._common import (
    ExtractResult,
    Section,
    estimate_tokens,
    format_error_marker,
    format_needs_vision_marker,
    normalize_headings,
)

# Silence the transformers "Loading weights" tqdm bar (and HF download bars) so a first-convert never
# dumps a progress bar into the host's stdout (SOFT-2139). transformers reads this env at
# import (`_tqdm_active = not are_progress_bars_disabled()`); docling imports it lazily on convert, so
# setting it here — at _pdf import, before that — disables it.
os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"

# needs-vision floor: a born-digital page carries far more than this many chars
# of text layer; a scanned/image-only page carries ~0. Overridable via env for
# tuning without a code change.
MIN_CHARS_PER_PAGE = int(os.environ.get("SCIGENT_PDF_NEEDS_VISION_MIN_CHARS_PER_PAGE", "16"))


def _build_converter():
    """Construct a Docling ``DocumentConverter`` for the born-digital PDF path.

    Imports the vendored Docling lazily so importing ``_pdf`` stays light
    (docling-core only). ``artifacts_path`` comes from ``DOCLING_ARTIFACTS_PATH``
    when set (a primed offline model dir); in that case we also force
    ``HF_HUB_OFFLINE=1`` so a conversion never reaches out to the network. When
    the env var is unset we leave ``artifacts_path`` unset and let Docling resolve
    models normally.
    """
    from scigent.external.docling.backend.pypdfium2_backend import PyPdfiumDocumentBackend
    from scigent.external.docling.datamodel.base_models import InputFormat
    from scigent.external.docling.datamodel.pipeline_options import PdfPipelineOptions
    from scigent.external.docling.document_converter import DocumentConverter, PdfFormatOption

    opts = PdfPipelineOptions()
    opts.do_ocr = False  # OCR is disabled by design; image-only PDFs → needs_vision.
    opts.generate_parsed_pages = True  # REQUIRED so result.pages[*].cells survive assembly.

    artifacts_path = os.environ.get("DOCLING_ARTIFACTS_PATH")
    if artifacts_path:
        opts.artifacts_path = artifacts_path
        # Primed offline dir → never hit the network.
        os.environ["HF_HUB_OFFLINE"] = "1"
        # Verify integrity of primed weights — the download path also verifies on fresh
        # download, but pre-primed artifacts bypass that path entirely.
        from pathlib import Path

        from scigent.external.docling.models.utils.hf_model_download import _verify_manifest

        _root = Path(artifacts_path)
        for _repo_id in (
            "docling-project/docling-layout-heron",
            "docling-project/docling-models",
        ):
            _verify_manifest(_root / _repo_id.replace("/", "--"), _repo_id)

    return DocumentConverter(
        allowed_formats=[InputFormat.PDF],
        format_options={
            InputFormat.PDF: PdfFormatOption(pipeline_options=opts, backend=PyPdfiumDocumentBackend),
        },
    )


# Thread-local converter memo (SOFT-2139). Building a DocumentConverter re-instantiates the layout/
# table pipeline (~1s measured — the model WEIGHTS are cached process-globally by docling, but the
# pipeline objects are not), so rebuilding on every process_document call is wasteful. We memoize it
# per THREAD, not globally: the kernel dispatches tool calls concurrently (up to 8 via
# _dispatch_tools_concurrent), and a single shared converter could then see concurrent convert()
# calls on one object — a docling pipeline is not documented reentrant. A thread-local instance
# amortizes the build across a thread's calls while giving each concurrent conversion its own
# converter. Keyed on DOCLING_ARTIFACTS_PATH so a mid-process change (rare) rebuilds rather than
# serving a converter bound to a stale artifacts dir.
_converter_tls = threading.local()


def _get_converter():
    """Return this thread's memoized :class:`DocumentConverter`, building it on first use."""
    key = os.environ.get("DOCLING_ARTIFACTS_PATH") or ""
    conv = getattr(_converter_tls, "conv", None)
    if conv is not None and getattr(_converter_tls, "key", None) == key:
        return conv
    conv = _build_converter()
    _converter_tls.conv = conv
    _converter_tls.key = key
    return conv


def _reset_converter_cache():
    """Clear this thread's memoized converter (test-isolation seam; a no-op in prod)."""
    _converter_tls.conv = None
    _converter_tls.key = None


def _result_from_conversion(path: str, result, *, where: str | None = None) -> ExtractResult:
    """Turn a Docling ``ConversionResult`` into an :class:`ExtractResult`.

    The single authored home for the two transforms every PDF conversion needs — the
    needs-vision text-layer floor and heading demotion — shared by the whole-file
    (:func:`_pdf_to_md`) and section-scoped (:func:`_pdf_section`) paths so the two can
    never drift. Only the CALL differs between them (``page_range``), not the verdict.

    *where* is the human-readable span for a partial extraction; when set, the
    needs-vision marker names it (and passes ``pages=0``, per the marker contract).
    Raises whatever Docling raises — both callers wrap this in their own try/except.
    """
    page_count = len(result.pages)
    total_text = sum(len(c.text) for page in result.pages for c in page.cells)

    # needs-vision: pages exist but the text layer is empty/near-empty.
    if page_count > 0 and total_text < page_count * MIN_CHARS_PER_PAGE:
        marker = (
            format_needs_vision_marker(path, 0, where=where) if where else format_needs_vision_marker(path, page_count)
        )
        return ExtractResult(
            body=marker,
            status="needs_vision",
            page_count=page_count,
            token_estimate=estimate_tokens(marker),
        )

    # ok: demote headings (router owns level-1 '#') and count '##' sections.
    md = normalize_headings(result.document.export_to_markdown())
    section_count = sum(1 for line in md.splitlines() if line.startswith("## ") or line == "##")
    return ExtractResult(
        body=md,
        status="ok",
        page_count=page_count,
        section_count=section_count,
        token_estimate=estimate_tokens(md),
    )


def _pdf_to_md(path: str) -> ExtractResult:
    """Extract a born-digital PDF to Markdown.

    Returns:
        - ``status="ok"`` with demoted-heading markdown for a text-bearing PDF.
        - ``status="needs_vision"`` (a marker body, no OCR) when the text layer is
          empty/near-empty — the content is image-only and needs the vision path.
        - ``status="error"`` (a marker body) on ANY conversion failure (missing
          heavy dep like torch/docling-ibm-models, corrupt file, etc.). Exceptions
          never escape — the batch router must continue past a bad file.
    """
    try:
        conv = _get_converter()
        # NOTE: no ``page_range`` kwarg on the whole-file path — the call signature here is
        # part of this function's unchanged external behavior (fakes in the existing suite
        # accept exactly one argument).
        result = conv.convert(path)
        return _result_from_conversion(path, result)
    except Exception as exc:  # noqa: BLE001 — never let a bad file abort the batch.
        body = format_error_marker(path, str(exc) or exc.__class__.__name__)
        return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))


# ---------------------------------------------------------------------------
# Cheap probes — pypdfium2 only, NEVER Docling
# ---------------------------------------------------------------------------

#: Upper bound on sections emitted by :func:`_pdf_outline`. Pages are grouped into equal
#: runs so a 300-page report browses as a dozen spans rather than 300 one-page ones; a
#: document with fewer pages than this gets per-page granularity for free.
MAX_OUTLINE_SECTIONS = 12

#: Section-id grammar owned by THIS module: ``p<start>-<end>``, 1-based INCLUSIVE page
#: numbers. The router never parses it (see :class:`Section`); Docling's ``page_range``
#: consumes the same pair verbatim.
_SECTION_ID_RE = re.compile(r"^p(\d+)-(\d+)$")

_LABEL_SCAN_LINES = 5
_MAX_LABEL_CHARS = 60


def _probe(path: str) -> tuple[list[str], list[tuple[int, str]]]:
    """Read the per-page text layer and the bookmark table with pypdfium2.

    Returns ``(page_texts, toc_entries)`` where *page_texts* is one string per page (in
    order, ``""`` for a page whose text layer is unreadable) and *toc_entries* is
    ``(0-based page index, title)`` for each top-level bookmark.

    Measured at 1-4 ms on the ``d_epic`` fixtures — three orders of magnitude under a
    Docling convert, which is what makes discovery free enough to run as a pre-flight on
    every ``process_document`` call. Raises on a file pypdfium2 cannot open; callers
    convert that into their own never-raises contract.
    """
    import pypdfium2

    doc = pypdfium2.PdfDocument(path)
    try:
        texts: list[str] = []
        for i in range(len(doc)):
            try:
                texts.append(doc.get_page(i).get_textpage().get_text_bounded() or "")
            except Exception:  # noqa: BLE001,PERF203 — one bad page must not blind the rest.
                texts.append("")

        toc: list[tuple[int, str]] = []
        try:
            for item in doc.get_toc():
                # Bookmarks are a BONUS path: 0 of 6 real fixtures carry one, so every
                # field here is optional as far as this code is concerned.
                if getattr(item, "level", 0) != 0:
                    continue
                idx = getattr(item, "page_index", None)
                title = (getattr(item, "title", None) or "").strip()
                if isinstance(idx, int) and 0 <= idx < len(texts) and title:
                    toc.append((idx, title))
        except Exception:  # noqa: BLE001 — a malformed outline degrades to the page-run path.
            toc = []
        return texts, toc
    finally:
        with contextlib.suppress(Exception):
            doc.close()


def _sniff_label(text: str) -> str:
    """Best-effort label for a page range, from its text layer.

    Deliberately TINY: prefer the first heading-ish line (short, non-sentence, has
    letters), else the opening words. Spec §4 rules out a font-size/semantic heading
    parser — page ranges are the contract, so a poor label degrades browsing only, never
    correctness. Never raises.
    """
    lines = [ln.strip() for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    lines = [ln for ln in lines if ln]
    if not lines:
        return "(no text layer)"

    for line in lines[:_LABEL_SCAN_LINES]:
        short = 3 <= len(line) <= _MAX_LABEL_CHARS
        if short and not line.endswith((".", ";", ",", ":")) and any(c.isalpha() for c in line):
            return line

    words = " ".join(lines[0].split()[:8])
    return words[: _MAX_LABEL_CHARS - 1].rstrip() + "…" if len(words) > _MAX_LABEL_CHARS else words


def _page_runs(n_pages: int) -> list[tuple[int, int]]:
    """Split *n_pages* into at most :data:`MAX_OUTLINE_SECTIONS` equal 1-based runs."""
    per = max(1, -(-n_pages // MAX_OUTLINE_SECTIONS))  # ceil
    return [(start + 1, min(start + per, n_pages)) for start in range(0, n_pages, per)]


def _pdf_outline(path: str) -> list[Section]:
    """Cheap structural probe for a PDF — page ranges, labels, and token estimates.

    Bookmark-derived spans when the file carries a usable outline; otherwise (the normal
    case — 0 of 6 real fixtures have a TOC) equal page runs. Either way ids are
    ``p<start>-<end>`` and :func:`_pdf_section` is the only thing that parses them back.

    Never imports or invokes Docling. Never raises: any failure (missing pypdfium2,
    corrupt file, empty document) returns ``[]``, which the router reads as "no cheap
    outline available".
    """
    try:
        texts, toc = _probe(path)
        n = len(texts)
        if n == 0:
            return []

        ranges: list[tuple[int, int]]
        labels: dict[tuple[int, int], str] = {}
        # Bonus path: 2+ usable top-level bookmarks, few enough to stay browsable.
        starts = sorted({idx for idx, _ in toc})
        if 2 <= len(starts) <= MAX_OUTLINE_SECTIONS:
            titles = {}
            for idx, title in toc:
                titles.setdefault(idx, title)
            ranges = []
            for i, s in enumerate(starts):
                end = (starts[i + 1] - 1) if i + 1 < len(starts) else n - 1
                rng = (s + 1, max(s, end) + 1)
                ranges.append(rng)
                labels[rng] = titles[s]
            if starts[0] > 0:  # content before the first bookmark must stay addressable
                head = (1, starts[0])
                ranges.insert(0, head)
                labels[head] = _sniff_label("\n".join(texts[: starts[0]]))
        else:
            ranges = _page_runs(n)

        out: list[Section] = []
        for start, end in ranges:
            body = "\n".join(texts[start - 1 : end])
            out.append(
                Section(
                    id=f"p{start}-{end}",
                    label=labels.get((start, end)) or _sniff_label(body),
                    tokens=estimate_tokens(body),
                )
            )
        return out
    except Exception:  # noqa: BLE001 — a probe that fails is "no outline", never an error.
        return []


def _pdf_needs_vision(path: str) -> bool:
    """True when the PDF's text layer is empty/near-empty (scanned / image-only).

    The same floor :func:`_result_from_conversion` applies (``MIN_CHARS_PER_PAGE``), but
    read off pypdfium2 in ~2 ms instead of after a ~3 s Docling run — that is the whole
    reason ``discover_document`` can report ``needs_vision`` for free. Verified: scanned
    fixtures yield exactly 0 chars.

    Never raises: an unopenable file returns ``False`` (let the real extractor produce the
    error marker, which carries the reason).
    """
    try:
        texts, _toc = _probe(path)
        if not texts:
            return False
        return sum(len(t) for t in texts) < len(texts) * MIN_CHARS_PER_PAGE
    except Exception:  # noqa: BLE001
        return False


def _page_count(path: str) -> int:
    """Page count via pypdfium (~1ms, no Docling). Returns 0 when it cannot be determined."""
    try:
        import pypdfium2

        doc = pypdfium2.PdfDocument(str(path))
        try:
            return len(doc)
        finally:
            doc.close()
    except Exception:  # noqa: BLE001 — an unreadable file is handled by the caller's own paths
        return 0


def _pdf_section(path: str, section_id: str) -> ExtractResult:
    """Extract ONE ``p<start>-<end>`` page range of a PDF to Markdown.

    Runs the same converter and the same post-conversion transforms as
    :func:`_pdf_to_md` (via :func:`_result_from_conversion`); the only difference is
    Docling's ``page_range``, which bounds the layout pipeline to those pages.

    Never raises — the router's M6 contract depends on it. A malformed or unparseable
    *section_id* returns ``status="error"`` with a marker body rather than an exception,
    because the id came from the model and may not correspond to any real span.
    """
    try:
        m = _SECTION_ID_RE.match((section_id or "").strip())
        if not m:
            body = format_error_marker(path, f"unrecognized section id {section_id!r} (expected p<start>-<end>)")
            return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))
        start, end = int(m.group(1)), int(m.group(2))
        if start < 1 or end < start:
            body = format_error_marker(path, f"invalid page range in section id {section_id!r}")
            return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))

        # Bound the range against the real page count BEFORE converting. Docling silently CLAMPS an
        # over-wide end, so `p1-500` on a 4-page PDF returned the whole document with no signal --
        # indistinguishable from a correct narrow read, and the natural guess for a model that has
        # been told to narrow its ask. Counting pages costs ~1ms via pypdfium against a multi-second
        # convert, so the check is free. A start past the end is already Docling's own error; it is
        # the silent success that had to go.
        n_pages = _page_count(path)
        if n_pages and end > n_pages:
            body = format_error_marker(
                path,
                f"section id {section_id!r} runs past the end of a {n_pages}-page document; "
                f"valid ids end at p{n_pages}",
            )
            return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))

        conv = _get_converter()
        result = conv.convert(path, page_range=(start, end))
        return _result_from_conversion(path, result, where=f"pages {start}-{end}")
    except Exception as exc:  # noqa: BLE001 — never let a bad section abort the batch.
        body = format_error_marker(path, str(exc) or exc.__class__.__name__)
        return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))

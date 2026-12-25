"""Common contracts, dataclasses, and utility functions for D1–D8 document extractors.

All Tier-1 extractors import from this module. The interfaces here are the
stable public surface; changing them requires updating every D2–D8 extractor.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

# Bump to invalidate rendered-PNG caches (e.g. when render pipeline changes DPI/params).
_RENDER_VERSION = "1"


@dataclass
class ExtractResult:
    """Return value from every Tier-1 document extractor."""

    body: str
    """Markdown body of the extracted content."""

    status: Literal["ok", "needs_vision", "error"] = "ok"
    page_count: int | None = None
    section_count: int | None = None
    token_estimate: int = 0
    media: dict[str, tuple[bytes, str, int, int, str]] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Section discovery contracts (discover_document)
# ---------------------------------------------------------------------------


#: Control characters and marker glyphs stripped from a section label. A label is built from bytes
#: the DOCUMENT chose (a PDF text layer, a sheet name, a heading), so it is untrusted input that is
#: rendered straight into the model's context. Newlines let it forge structure, and the guillemets
#: are the delimiters this package's own ``needs-vision``/``error`` markers use, so a document could
#: otherwise mint a convincing one. Observed live: a PDF produced the label "Section 4 the sole CR"
#: and the reading agent paused to consider whether it carried instructions.
_LABEL_STRIP_RE = re.compile(r"[\x00-\x1f\x7f\u2028\u2029⟨⟩]")
LABEL_MAX_CHARS = 120


def sanitize_label(text: str) -> str:
    """Flatten a document-derived label to one short, inert line.

    Never raises; a non-string degrades to an empty label rather than propagating.
    """
    if not isinstance(text, str):
        return ""
    try:
        flat = " ".join(_LABEL_STRIP_RE.sub(" ", text).split())
    except Exception:  # noqa: BLE001
        return ""
    return flat[:LABEL_MAX_CHARS].rstrip()


@dataclass(frozen=True)
class Section:
    """One addressable span of a document, as reported by ``discover_document``.

    ``id`` is **self-describing and format-owned**: the router never parses it, only the
    owning ``_<fmt>.py`` module does. That keeps the discover/process pair STATELESS —
    ``process_document`` never needs a prior ``discover_document`` response to exist, so
    there is no id registry, no session state, and the k-cache key stays a pure function
    of the call args.

    Conventions in use today (each owned by its format module, not by this contract):
    ``p3-7`` (pdf page range, 1-based inclusive) and ``s3`` (index into the ``## ``
    sections of the rendered markdown, 1-based).
    """

    id: str
    label: str
    tokens: int


#: The whole-document selector. Legal in ``process_document(sections=...)`` and resolved
#: by the ROUTER before dispatch, straight into the unchanged whole-file extract path —
#: so wildcard output stays byte-identical to the pre-discover behavior.
WILDCARD = "*"


@dataclass(frozen=True)
class FormatHandler:
    """A format's entry in the router's dispatch table.

    ``extract`` is the only required member — a new format ships one ``_<fmt>.py`` file
    exporting one function and gets discovery plus section-scoped extraction for free via
    the shared ``##``-slicing fallback (:func:`slice_markdown_sections`).

    ``outline`` / ``extract_section`` exist for the formats whose PARSE is expensive and
    which therefore must not be probed by running the full extractor:

    * ``pdf`` — Docling is ~3s; pypdfium reads the outline in ~1ms.
    * ``xlsx`` — a million-row sheet is millions of markdown rows; openpyxl read-only
      lists sheet names without touching cells.

    ``docx``/``pptx``/``html`` parse in milliseconds, so they leave both ``None`` and use
    the fallback rather than growing a second, divergent partial-parse code path.
    """

    extract: Callable[[str], ExtractResult]
    outline: Callable[[str], list[Section]] | None = None
    extract_section: Callable[[str, str], ExtractResult] | None = None


# Candidate heading levels, shallowest first. The router reserves level-1 ``#`` for its per-file
# delimiter (``format_file_header``), so every extractor demotes its own headings to ``##`` or deeper
# — which is what lets ONE shared slicer serve docx/pptx/html/xlsx alike.
#
# We try levels in order and take the FIRST that actually divides the document, because the shallowest
# level is not always the meaningful one. Measured on the D-epic fixtures:
#
#   pptx  -> ``## Slide 1``, ``## Slide 2``, …          ``##`` divides:     6 sections
#   xlsx  -> ``## <sheet title>`` per worksheet          ``##`` divides:     2 sections
#   docx  -> ONE ``## <document title>``, sections at ``###``   ``##`` gives 1 -> fall to ``###``
#   html  -> ONE ``## <page title>``,     sections at ``###``   ``##`` gives 1 -> fall to ``###``
#
# docx/html carry a single H1 title that demotes to ``##``, so cutting only at ``##`` would collapse
# the entire document into one section and hand the model nothing to choose between — the feature
# would silently do nothing for two of the five formats.
_SECTION_LEVELS = tuple(re.compile(rf"^{'#' * n} +(.*)$", re.MULTILINE) for n in range(2, 7))


def slice_markdown_sections(md: str) -> list[tuple[str, str, str]]:
    """Split rendered markdown into ``(id, label, body)`` triples on ``## `` boundaries.

    The shared fallback behind :class:`FormatHandler` for every format that does not own a
    cheap ``outline``. Ids are ``s1..sN`` (1-based, in document order) — deterministic from
    the content, so the same document always yields the same ids without any stored state.

    Cuts at the shallowest heading level that yields more than one section (see
    :data:`_SECTION_LEVELS` for why the shallowest is not always the meaningful one). Any preamble
    before the first heading becomes ``s1`` labelled ``(preamble)`` so no content is unaddressable;
    a document with no headings at all is therefore one section covering the whole body.
    Never raises.
    """
    if not md:
        return []
    matches: list = []
    for pattern in _SECTION_LEVELS:
        found = list(pattern.finditer(md))
        if len(found) >= 2:  # this level genuinely divides the document
            matches = found
            break
        if found and not matches:
            matches = found  # remember a single-heading level as the fallback
    if not matches:
        return [("s1", "(preamble)", md)]

    out: list[tuple[str, str, str]] = []
    first = matches[0].start()
    if md[:first].strip():
        out.append(("s1", "(preamble)", md[:first].rstrip()))

    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(md)
        out.append((f"s{len(out) + 1}", sanitize_label(m.group(1)) or "(untitled)", md[m.start() : end].rstrip()))
    return out


def sections_from_markdown(md: str) -> list[Section]:
    """Build the :class:`Section` list for a format that has no cheap ``outline``."""
    return [
        Section(id=sid, label=label, tokens=estimate_tokens(body)) for sid, label, body in slice_markdown_sections(md)
    ]


def normalize_sections(sections: object) -> list[str]:
    """Canonicalize a ``sections`` argument: dedupe, sort, collapse a wildcard.

    Shared by the kernel (which must normalize BEFORE the k-cache key is computed, so a
    reordered list is not a self-inflicted miss on a call that costs seconds) and by the
    router (so a direct/test call behaves identically). Any occurrence of :data:`WILDCARD`
    collapses the whole request to ``["*"]`` — asking for the whole document plus a part of
    it is the whole document.

    Never raises: a non-list, ``None``, or a list with non-string members degrades to
    ``["*"]`` rather than erroring, preserving the tool's never-raises (M6) contract.
    """
    if isinstance(sections, str):
        sections = [sections]
    if not isinstance(sections, (list, tuple)):
        return [WILDCARD]
    ids = [s for s in sections if isinstance(s, str) and s.strip()]
    if not ids or WILDCARD in ids:
        return [WILDCARD]
    return sorted(set(ids))


# ---------------------------------------------------------------------------
# Token estimation
# ---------------------------------------------------------------------------


def estimate_tokens(text: str) -> int:
    """Cheap heuristic: 1 token ≈ 4 characters.  Never raises."""
    return max(0, len(text) // 4)


# ---------------------------------------------------------------------------
# Heading normalisation
# ---------------------------------------------------------------------------

# ATX heading: line starts with 1–6 '#' chars followed by a space or end-of-line.
_ATX_RE = re.compile(r"^(#{1,6})([ \t]|$)", re.MULTILINE)


def normalize_headings(md: str) -> str:
    """Demote every ATX heading by one level.

    ``#`` → ``##``, ``##`` → ``###``, …, ``######`` stays ``######``
    (capped at 6 hashes — the Markdown maximum).

    Setext-style headings and body text are left untouched.  The function
    does NOT track fenced-code-block context; it is intentionally simple for
    this scaffold layer.
    """
    if not md:
        return md

    def _demote(m: re.Match) -> str:
        hashes = m.group(1)
        rest = m.group(2)  # space/tab or empty string
        if len(hashes) >= 6:
            # Already at max level — leave as-is.
            return m.group(0)
        return "#" + hashes + rest

    return _ATX_RE.sub(_demote, md)


# ---------------------------------------------------------------------------
# Table cell sanitization
# ---------------------------------------------------------------------------


def sanitize_table_cell(text: str) -> str:
    """Normalize a raw cell value for safe markdown table output.

    * Collapses ALL vertical whitespace (newlines, CR, vtab, formfeed, runs of
      spaces) via ``' '.join(text.split())`` — a cell value can never inject a
      mid-row line break.
    * Escapes ``|`` → ``\\|`` so a pipe in a cell value never breaks the table
      grid.

    Used by every extractor (D3/D4/D5) so all table output goes through one
    sanitizer rather than three hand-rolled variants.
    """
    return " ".join(text.split()).replace("|", "\\|")


# ---------------------------------------------------------------------------
# Table chunking
# ---------------------------------------------------------------------------

# Convention: every ``### Rows a–b`` chunk produced by ``chunk_large_table``
# is a self-describing, valid markdown table.  Callers are responsible for
# re-emitting the header row + ``| --- |`` delimiter line immediately after
# each ``### Rows`` heading.  This keeps drilled holes usable without relying
# on the k-cache to surface an enclosing section's header.


def chunk_large_table(rows: list[str], *, max_rows: int = 100) -> str:
    """Split a flat list of markdown table rows into labelled subsections.

    If ``len(rows) <= max_rows``, returns the rows joined by newlines with no
    section headers.  Otherwise, chunks into groups of ``max_rows`` rows and
    emits::

        ### Rows 1–100
        | … |

        ### Rows 101–200
        | … |

    Row numbers are 1-indexed.  Groups are separated by a blank line (``\\n\\n``);
    the ``–`` in each heading is an en-dash (U+2013).

    **Header repetition contract**: callers must re-emit the table header row
    and ``| --- |`` delimiter after every ``### Rows`` heading so each chunk
    is self-describing (see module-level convention comment above).
    """
    if len(rows) <= max_rows:
        return "\n".join(rows)

    parts: list[str] = []
    for start in range(0, len(rows), max_rows):
        chunk = rows[start : start + max_rows]
        first = start + 1
        last = start + len(chunk)
        header = f"### Rows {first}–{last}"
        parts.append(header + "\n" + "\n".join(chunk))

    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Marker formatters
# ---------------------------------------------------------------------------


def format_needs_vision_marker(path: str, pages: int, *, where: str | None = None) -> str:
    """Return the ``⟨needs-vision: …⟩`` marker string (U+27E8 / U+27E9).

    Without *where*: ``⟨needs-vision: {path} pages={pages}⟩``
    With *where*:    ``⟨needs-vision: {path} – {where}⟩``  (en-dash U+2013)

    Note: extractors that supply *where* always pass ``pages=0`` — the *pages*
    argument is only meaningful on the whole-file ``needs_vision`` path (no *where*).
    """
    if where is not None:
        return f"⟨needs-vision: {path} – {where}⟩"
    return f"⟨needs-vision: {path} pages={pages}⟩"


def format_overflow_marker(count: int) -> str:
    """Return the ``⟨+K more images not shown⟩`` overflow marker."""
    return f"⟨+{count} more images not shown⟩"


def format_error_marker(path: str, reason: str) -> str:
    """Return the ``⟨error: … — …⟩`` marker string (en-dash U+2013)."""
    return f"⟨error: {path} – {reason}⟩"


def format_file_header(path: str, file_type: str, token_estimate: int) -> str:
    """Return the level-1 file delimiter used by the batch router.

    Example::

        # ==== File: report.pdf (pdf, ~1234 tokens) ====
    """
    return f"# ==== File: {path} ({file_type}, ~{token_estimate} tokens) ===="


# ---------------------------------------------------------------------------
# Library directory + cache key
# ---------------------------------------------------------------------------


def _stat_cache_key(path: Path, extra: str, length: int = 12) -> str:
    """Compute a cache key from a file's stat + resolved path + an extra discriminator.

    Key input: ``<size>:<mtime_ns>:<abspath>:<extra>`` → SHA-256, truncated to *length*
    hex chars.  Cheap — no file read.  Any content change updates mtime; the resolved
    absolute path disambiguates two different files with identical size+mtime_ns (routine
    after unzip/tar restores whole-second mtimes); *extra* carries a version token or
    dimension string so callers can invalidate independently.

    Falls back to hashing the path string when the file is unreadable (so callers can
    still produce a key for non-existent paths in tests).
    """
    try:
        st = path.stat()
        key_input = f"{st.st_size}:{st.st_mtime_ns}:{path.resolve()}:{extra}"
    except OSError:
        key_input = f"{path}:{extra}"
    return hashlib.sha256(key_input.encode()).hexdigest()[:length]


def _project_slug(project_id: int, project_name: str) -> str:
    """Return a filesystem-safe project subdir name.

    Format: ``<id>-<slugified-name>`` — globally unique (id) + stable (name).

    ``project_name`` is the project's IDENTITY (``projects.name``, kernel-injected from
    ``profile.project_id``), not its editable ``display_name``: this string is baked into a durable
    cache directory, so a label would strand every cached conversion the moment a user renamed the
    project. For projects created since the identity/label split the identity is an opaque 6-hex id,
    which makes the slug half less readable and correspondingly more stable — the intended trade.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", project_name.lower()).strip("-") or "project"
    return f"{project_id:03d}-{slug}"


def library_dir(project_id: int, project_name: str) -> Path:
    """Resolve (and create) the project-scoped durable library directory.

    Anchored on ``ScigentConfig.artifacts_root`` (durable, session-independent) with a
    per-project subdir so cached conversions don't cross project boundaries.

    Args:
        project_id: Numeric project id, formatted as a zero-padded triple in the slug.
        project_name: The project's immutable IDENTITY (never its display label — see
            ``_project_slug``); slugified into filesystem-safe form.

    Returns:
        Path of the created library directory
        ``<ScigentConfig.artifacts_root>/library/<id>-<slug>/``.
    """
    from scigent.config import ScigentConfig

    base = ScigentConfig.from_env().artifacts_root
    lib = base / "library" / _project_slug(project_id, project_name)
    lib.mkdir(parents=True, exist_ok=True)
    return lib


def library_key(path: str) -> str:
    """Compute the read-through cache key for *path*.

    Key: ``<stem>-<sha8(content)>`` — content-addressed, so a changed source always produces a new
    key (cache miss → re-extract).  The STEM is part of the key, so the dedup property is narrower
    than "same content anywhere": the same file under the same NAME in different directories shares
    a key (free cross-dir dedup), while identical content under a different name gets its own key.
    Costs one full file read per lookup, but that is negligible relative to Docling extraction
    (100–1000×).
    """
    stem = Path(path).stem[:40]
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
    except OSError:
        h.update(path.encode())  # fallback for non-existent paths (tests)
    return f"{stem}-{h.hexdigest()[:8]}"


# ---------------------------------------------------------------------------
# Atomic IO helpers + .complete sentinel
# ---------------------------------------------------------------------------

COMPLETE_SENTINEL = ".complete"


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    """Write *data* to *dest* atomically via a unique temp file in the same dir.

    Same-dir placement guarantees ``os.replace`` is a single-filesystem rename
    (POSIX-atomic, assuming ``dest.parent`` is on the same filesystem as ``dest``
    — true for all normally constructed library paths).  Unique temp name
    (mkstemp) means concurrent writers to the same *dest* never share a temp
    file.  The temp is cleaned up on any failure so no residue is left behind.
    """
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    try:
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
        except BaseException:
            # os.fdopen may raise before taking ownership of fd; close defensively.
            # If fdopen succeeded and write raised, fh.__exit__ already closed fd —
            # os.close then raises EBADF which we suppress.
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        os.replace(tmp, dest)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _atomic_write_text(dest: Path, text: str) -> None:
    """Write *text* (UTF-8) to *dest* atomically."""
    _atomic_write_bytes(dest, text.encode("utf-8"))


def mark_complete(doc_dir: Path) -> None:
    """Write the ``.complete`` sentinel to *doc_dir* atomically.

    Called **last**, after all content files are in place. A dir that lacks
    the sentinel (crash / in-progress / racing writer) is treated as a cache
    miss by ``_cache_lookup`` and reprocessed idempotently.
    """
    _atomic_write_bytes(doc_dir / COMPLETE_SENTINEL, b"")


def is_complete(doc_dir: Path) -> bool:
    """Return True iff *doc_dir* contains the ``.complete`` sentinel."""
    return (doc_dir / COMPLETE_SENTINEL).exists()


# ---------------------------------------------------------------------------
# Embedded-image helpers (Layer-1 predicate + Layer-2 writer)
# ---------------------------------------------------------------------------

_MIN_IMAGE_BYTES: int = 1024
_MIN_IMAGE_DIM: int = 32
MEDIA_CAP: int = 20


def is_significant(nbytes: int, w: int, h: int) -> bool:
    """Return True if the image blob is worth surfacing (non-decorative).

    Filters tiny/icon blobs by byte size and minimum dimension.  Used by
    Layer-1 extractors (D3/D4/D6) before adding an image to ``ExtractResult.media``.
    Pure — no filesystem access.
    """
    return nbytes >= _MIN_IMAGE_BYTES and min(w, h) >= _MIN_IMAGE_DIM


def write_media(
    media: dict[str, tuple[bytes, str, int, int, str]],
    doc_dir: Path,
) -> None:
    """Write each image blob in *media* to ``doc_dir/<ref>``.

    *media* is ``ExtractResult.media`` — keyed by stable ``ref`` (filename),
    value is ``(data, ext, w, h, where)``.  The ref already encodes the
    extension; remaining fields are informational and not used here.

    Called by the Layer-2 router after creating the per-file doc dir.
    Extractors must never call this directly.
    """
    for ref, (data, _ext, _w, _h, _where) in media.items():
        _atomic_write_bytes(doc_dir / ref, data)

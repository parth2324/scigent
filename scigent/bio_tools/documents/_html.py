"""HTML extractor (D6, SOFT-2135) — HTML → Markdown via BeautifulSoup + markdownify.

Parses HTML with the stdlib ``html.parser`` (no ``lxml`` dependency), strips
``script``/``style``/``nav`` noise, selects the main content region
(``<main>`` → ``<article>`` → ``<body>`` → whole document), handles embedded
``<img>`` tags (§7.4), and renders to Markdown with ``markdownify`` (ATX
headings).

The one required transform on this path is heading demotion
(``normalize_headings``): the batch router reserves level-1 ``#`` for its
per-file delimiter, so all document headings must start at ``##``. We render
with ``heading_style="ATX"`` so ``normalize_headings`` (an ATX-only rewriter)
can operate on the output.

Embedded images (§7.4): the extractor walks ``<img>`` tags in document order
*before* markdownify and, for each **resolvable** image (a ``data:`` URI or a
readable local file), decides whether it is significant enough to surface
(``is_significant`` on decoded byte-length + intrinsic dimensions). Significant
images are added to ``ExtractResult.media`` under a stable relative ``ref`` and
the ``<img>`` is replaced in-place with a ``⟨needs-vision: {ref} – {where}⟩``
marker paragraph; the Layer-2 router later writes each ``ref`` blob co-located
with the ``.md``. Sub-threshold images (tracking pixels / spacers / icons) are
dropped from the tree entirely (so no giant base64 data-URI is inlined). Remote
(``http(s)`` / protocol-relative) srcs are NEVER fetched — they pass through as
plain ``![alt](src)`` refs. Once ``MEDIA_CAP`` significant images are captured,
further ones are dropped and counted into a trailing overflow marker.

The extractor performs ZERO filesystem writes — it only READS local image
files. Persisting the ``media`` blobs is the router's job (``write_media``).

needs-vision: HTML is *always* text — this extractor NEVER returns
``status="needs_vision"``. It returns ``ok`` on success and ``error`` (a marker
body, no exception escaping) on any failure, so the batch router continues past
a bad file. The per-image ``⟨needs-vision: …⟩`` markers are inline signals, not
a document-level status.

Licensing note: we intentionally use beautifulsoup4 (MIT) + markdownify (MIT)
ONLY. ``html2text`` is GPL-3 and is deliberately NOT imported here.
"""

from __future__ import annotations

import base64
import re
import struct
from pathlib import Path

from bs4 import BeautifulSoup
from markdownify import markdownify

from scigent.bio_tools.documents._common import (
    MEDIA_CAP,
    ExtractResult,
    estimate_tokens,
    format_error_marker,
    format_needs_vision_marker,
    format_overflow_marker,
    is_significant,
    normalize_headings,
)

# Tags whose text/content is chrome or non-content noise — dropped wholesale.
_NOISE_TAGS = ("script", "style", "nav")

# Collapse 3+ consecutive blank lines down to a single blank line.
_EXCESS_BLANKS_RE = re.compile(r"\n{3,}")

# A "clean" basename: filename chars only, no path separators / traversal.
_CLEAN_BASENAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# mime → extension for decoded data: URIs.
_MIME_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
}

# data:<mime>;base64,<payload>
_DATA_URI_RE = re.compile(r"^data:([^;,]+);base64,(.*)$", re.IGNORECASE | re.DOTALL)

# Charset sniff is done by parsing ``<meta>`` tags with BeautifulSoup in ``_sniff_charset``
# (a regex cannot reliably tell a real ``charset=`` attribute from ``charset=`` inside another
# attribute's quoted value — see that function's docstring, SOFT-2136 review M5).

# Codecs we trust from an untrusted in-document declaration. Anything else
# (or an unknown alias) falls back to utf-8/replace rather than decoding bytes
# with an arbitrary codec that would silently emit mojibake.
_ALLOWED_CHARSETS = frozenset(
    {
        "utf-8",
        "utf8",
        "utf-16",
        "utf16",
        "utf-16le",
        "utf-16be",
        "latin-1",
        "latin1",
        "iso-8859-1",
        "iso8859-1",
        "l1",
        "windows-1252",
        "cp1252",
        "ascii",
        "us-ascii",
    }
)


def _sniff_charset(head: str) -> str:
    """Return a trusted declared charset from *head*, else ``"utf-8"``.

    Parses the ``<meta>`` tags with BeautifulSoup rather than regex-scanning the raw text:
    a regex cannot reliably distinguish a real ``charset=`` attribute from the string
    ``charset=`` sitting INSIDE another attribute's quoted value (e.g.
    ``<meta name="description" content="how to set charset=utf-16 in html">``), because an
    unquoted-value branch lets it walk word-by-word into the quoted span (SOFT-2136 review M5).
    A real parser respects attribute boundaries, so only a genuine declaration is honoured:
      * HTML5 short form — ``<meta charset="…">``
      * legacy long form — ``<meta http-equiv="Content-Type" content="…; charset=…">``
    The sniffed codec is validated against :data:`_ALLOWED_CHARSETS` before it is trusted.
    """

    def _accept(value: str | None) -> str | None:
        if not value:
            return None
        v = value.strip().lower()
        return v if v in _ALLOWED_CHARSETS else None

    try:
        soup = BeautifulSoup(head, "html.parser")
    except Exception:  # noqa: BLE001 — a parse failure just means fall back to utf-8
        return "utf-8"

    for meta in soup.find_all("meta"):
        # HTML5 short form: <meta charset="utf-8">
        declared = _accept(meta.get("charset"))
        if declared:
            return declared
        # Legacy long form: <meta http-equiv="Content-Type" content="text/html; charset=utf-8">
        if (meta.get("http-equiv") or "").strip().lower() == "content-type":
            content = meta.get("content") or ""
            m = re.search(r"charset\s*=\s*([A-Za-z0-9_-]+)", content, re.IGNORECASE)
            if m:
                declared = _accept(m.group(1))
                if declared:
                    return declared
    return "utf-8"


def _select_main(soup: BeautifulSoup):
    """Return the most content-bearing region of the parsed document.

    Preference order: ``<main>`` → ``<article>`` → ``<body>`` → the whole
    document (soup itself, when there is no ``<body>``).
    """
    for selector in ("main", "article", "body"):
        node = soup.find(selector)
        if node is not None:
            return node
    return soup


def _image_dims(data: bytes) -> tuple[int, int]:
    """Best-effort, dependency-free intrinsic ``(width, height)`` reader.

    Handles the common web raster formats (PNG, GIF, JPEG, WebP) by reading
    the format's header directly — no Pillow. Returns ``(0, 0)`` when the
    dimensions can't be determined (unknown/corrupt format). Never raises.
    """
    try:
        # --- PNG ---------------------------------------------------------
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            # IHDR: width @ offset 16, height @ offset 20 (big-endian uint32).
            w, h = struct.unpack(">II", data[16:24])
            return int(w), int(h)

        # --- GIF ---------------------------------------------------------
        if data[:6] in (b"GIF87a", b"GIF89a"):
            # Logical screen descriptor: width @ 6, height @ 8 (LE uint16).
            w, h = struct.unpack("<HH", data[6:10])
            return int(w), int(h)

        # --- JPEG --------------------------------------------------------
        if data[:2] == b"\xff\xd8":
            i = 2
            n = len(data)
            while i + 1 < n:
                # Each marker begins with 0xFF; skip any fill bytes.
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                # Standalone markers with no length payload.
                if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                if i + 3 >= n:
                    break
                seg_len = struct.unpack(">H", data[i + 2 : i + 4])[0]
                # SOF markers carry the frame dimensions (exclude DHT/JPG/DAC/DNL).
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    if i + 9 <= n:
                        h = struct.unpack(">H", data[i + 5 : i + 7])[0]
                        w = struct.unpack(">H", data[i + 7 : i + 9])[0]
                        return int(w), int(h)
                    break
                i += 2 + seg_len
            return 0, 0

        # --- WebP --------------------------------------------------------
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            fourcc = data[12:16]
            if fourcc == b"VP8 ":
                # Lossy: 0x9d 0x01 0x2a then 14-bit width/height (LE uint16).
                if len(data) >= 30:
                    w = struct.unpack("<H", data[26:28])[0] & 0x3FFF
                    h = struct.unpack("<H", data[28:30])[0] & 0x3FFF
                    return int(w), int(h)
            elif fourcc == b"VP8L":
                # Lossless: 1-byte signature (0x2f) then 14+14 bits packed LE.
                if len(data) >= 25 and data[20] == 0x2F:
                    b0, b1, b2, b3 = data[21], data[22], data[23], data[24]
                    bits = b0 | (b1 << 8) | (b2 << 16) | (b3 << 24)
                    w = (bits & 0x3FFF) + 1
                    h = ((bits >> 14) & 0x3FFF) + 1
                    return int(w), int(h)
            elif fourcc == b"VP8X":
                # Extended: 24-bit (width-1)/(height-1) LE at offset 24/27.
                if len(data) >= 30:
                    w = (data[24] | (data[25] << 8) | (data[26] << 16)) + 1
                    h = (data[27] | (data[28] << 8) | (data[29] << 16)) + 1
                    return int(w), int(h)
            return 0, 0
    except Exception:  # noqa: BLE001 — dimension reading is strictly best-effort.
        return 0, 0
    return 0, 0


def _decode_data_uri(src: str) -> tuple[bytes, str] | None:
    """Decode a base64 ``data:image/*`` URI to ``(bytes, ext)``.

    Returns ``None`` when the URI isn't a decodable base64 ``image/*`` payload
    (non-image mime, non-base64, or a corrupt payload) — the caller then treats
    the ``<img>`` like a remote ref and leaves it untouched.
    """
    m = _DATA_URI_RE.match(src)
    if m is None:
        return None
    mime = m.group(1).strip().lower()
    if not mime.startswith("image/"):
        return None
    try:
        data = base64.b64decode(m.group(2), validate=False)
    except Exception:  # noqa: BLE001
        return None
    if not data:
        return None
    ext = _MIME_EXT.get(mime, ".bin")
    return data, ext


def _resolve_local(src: str, base_dir: Path) -> tuple[bytes, str] | None:
    """Read a local-path image relative to *base_dir* → ``(bytes, ext)``.

    Absolute srcs are used as-is; relative ones resolve against *base_dir*.
    Returns ``None`` when the file is missing / unreadable / empty, so the
    caller leaves the ``<img>`` as a plain ref.
    """
    try:
        p = Path(src)
        if not p.is_absolute():
            p = base_dir / p
        if not p.is_file():
            return None
        data = p.read_bytes()
    except OSError:
        return None
    if not data:
        return None
    return data, p.suffix or ".bin"


def _is_clean_basename(src: str) -> bool:
    """True when *src*'s basename is a safe, extension-bearing filename.

    The basename (last path component) must be filename-safe
    (``^[A-Za-z0-9._-]+$``) and carry a real extension; the full *src* must not
    contain a ``..`` traversal segment. A directory prefix (``assets/…``) is
    fine — only the basename becomes the ref.
    """
    name = Path(src).name
    return bool(_CLEAN_BASENAME_RE.match(name)) and ".." not in src and bool(Path(name).suffix)


def _process_images(
    content, soup: BeautifulSoup, base_dir: Path
) -> tuple[dict[str, tuple[bytes, str, int, int, str]], int]:
    """Mutate the bs4 *content* tree in place, returning ``(media, overflow)``.

    Walks every ``<img>`` in document order and applies the §7.4 policy:
    remote refs pass through, data:/local refs are decoded, sub-threshold blobs
    are dropped, significant blobs become ``media`` entries with an in-place
    ``⟨needs-vision …⟩`` marker paragraph, and images past ``MEDIA_CAP`` are
    dropped and counted into *overflow*.
    """
    media: dict[str, tuple[bytes, str, int, int, str]] = {}
    overflow = 0

    for n, img in enumerate(content.find_all("img"), start=1):
        src = (img.get("src") or "").strip()

        # 1. Remote / protocol-relative — never fetched, left as a plain ref.
        low = src.lower()
        if low.startswith(("http://", "https://", "//")):
            continue

        # 2/3. Resolve a data: URI or a local file to bytes + ext.
        resolved: tuple[bytes, str] | None
        if low.startswith("data:"):
            resolved = _decode_data_uri(src)
        else:
            resolved = _resolve_local(src, base_dir)

        if resolved is None:
            # Undecodable data: URI or missing/unreadable local file →
            # leave the <img> as a plain ref (markdownify emits ![alt](src)).
            continue

        data, ext = resolved
        w, h = _image_dims(data)
        # Unknown dims (0) pass the dimension gate; the byte-size gate still applies.
        keep = is_significant(len(data), w or 10**9, h or 10**9)

        if not keep:
            # Tracking pixel / spacer / tiny icon — remove entirely so no
            # ![](…) ref and no giant base64 data-URI is inlined.
            img.decompose()
            continue

        if len(media) >= MEDIA_CAP:
            overflow += 1
            img.decompose()
            continue

        # Assign a stable, unique ref: prefer a clean source basename.
        ref = ""
        if _is_clean_basename(src):
            candidate = Path(src).name
            if candidate not in media:
                ref = candidate
        if not ref:
            ref = f"img{n}{ext}"
            # Guarantee uniqueness within media.
            suffix = 0
            while ref in media:
                suffix += 1
                ref = f"img{n}_{suffix}{ext}"

        alt = (img.get("alt") or "").strip()
        where = alt if alt else f"image {n}"
        media[ref] = (data, ext, w, h, where)

        marker = format_needs_vision_marker(ref, 0, where=where)
        p = soup.new_tag("p")
        p.string = marker
        img.replace_with(p)

    return media, overflow


def _html_to_md(path: str) -> ExtractResult:
    """Extract an HTML file to Markdown.

    Returns:
        - ``status="ok"`` with demoted-heading markdown on success (embedded
          significant images surfaced as ``⟨needs-vision …⟩`` markers +
          ``media`` blobs).
        - ``status="error"`` (a marker body) on ANY failure (unreadable file,
          conversion error, etc.). Exceptions never escape — the batch router
          must continue past a bad file.

    NEVER returns ``status="needs_vision"``: HTML is always text. Performs ZERO
    filesystem writes (persisting ``media`` is the router's job) and NEVER
    fetches remote image srcs.
    """
    try:
        raw = Path(path).read_bytes()

        # BOM detection — try strict BOM-based decoding first.
        if raw[:3] == b"\xef\xbb\xbf":
            encoding = "utf-8-sig"
        elif raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
            encoding = "utf-16"
        else:
            # Sniff <meta charset="…"> or <meta http-equiv="Content-Type" …> in the
            # first 4 KiB (ASCII-safe read) to get the declared charset.
            head = raw[:4096].decode("ascii", errors="replace")
            encoding = _sniff_charset(head)

        try:
            html = raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            html = raw.decode("utf-8", errors="replace")

        soup = BeautifulSoup(html, "html.parser")

        # Strip script/style/nav noise before selecting/rendering content.
        for tag in soup.find_all(_NOISE_TAGS):
            tag.decompose()

        content = _select_main(soup)

        # §7.4: handle embedded <img> tags (mutates the tree before markdownify).
        base_dir = Path(path).parent
        media, overflow = _process_images(content, soup, base_dir)

        # ATX headings so normalize_headings (ATX-only) can demote them.
        md = markdownify(str(content), heading_style="ATX")

        # Router owns level-1 '#'; demote every document heading to start at '##'.
        md = normalize_headings(md)

        # Collapse excessive blank lines and trim edge whitespace for clean output.
        md = _EXCESS_BLANKS_RE.sub("\n\n", md).strip()

        # Trailing overflow marker for images dropped past MEDIA_CAP.
        if overflow > 0:
            md = (md + "\n\n" + format_overflow_marker(overflow)).strip()

        section_count = sum(1 for line in md.splitlines() if line.startswith("## ") or line == "##")
        return ExtractResult(
            body=md,
            status="ok",
            page_count=None,
            section_count=section_count,
            token_estimate=estimate_tokens(md),
            media=media,
        )
    except Exception as exc:  # noqa: BLE001 — never let a bad file abort the batch.
        body = format_error_marker(path, str(exc) or exc.__class__.__name__)
        return ExtractResult(body=body, status="error", token_estimate=estimate_tokens(body))

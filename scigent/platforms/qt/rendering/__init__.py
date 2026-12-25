"""Rendering interface for the Qt UI (pure Qt + Pygments + pypdfium2 + markdown-it-py; no web engine).

The seven contract functions keep the signatures the architect defined (``markdown_to_document``
gained optional keyword-only ``breaks`` and ``highlight="sync"|"deferred"``; ``render_svg`` an
optional ``device_pixel_ratio`` / ``keep_aspect``). Trade-offs vs a web engine are recorded in ``../RENDERING_NOTES.md``.

Threading: everything is safe on a non-GUI thread EXCEPT ``markdown_to_document``,
``PygmentsHighlighter`` and the ``*_pixmap`` helpers (a QTextDocument should
be created on the thread that uses it). QImage results are thread-safe to pass to the GUI thread.

Modules:

* :mod:`.markdown` — markdown → Qt HTML subset → ``QTextDocument`` (``MarkdownDocument`` loads
  images off the GUI thread); ``table_kind`` / ``iter_tables`` for structure checks.
* :mod:`.code` — ``highlight_code`` (HTML) and the incremental ``PygmentsHighlighter``.
* :mod:`.media` — SVG / PDF (cached, lock-serialised pdfium) / raster image helpers.
* :mod:`.texmath` — LaTeX maths fallback (matplotlib mathtext if present, else Unicode HTML).
* :mod:`.links` — ``resolve_link``: the click policy for agent-authored hrefs.
* :mod:`.theme` — palette snapshot (``current_theme``), ``is_dark``, monospace family.
"""

from __future__ import annotations

from .code import PygmentsHighlighter, code_char_spans, highlight_code, highlight_inner_html, lexer_for
from .links import LinkTarget, resolve_link
from .markdown import (
    MarkdownDocument,
    RenderedMarkdown,
    ResourceLoader,
    clear_render_caches,
    code_language,
    iter_tables,
    markdown_to_document,
    markdown_to_html,
    repair_streaming_markdown,
    table_kind,
)
from .media import (
    clear_pdf_cache,
    fit_size,
    image_from_bytes,
    image_from_file,
    pdf_page_count,
    pdf_page_sizes,
    pdf_page_text,
    render_pdf_page,
    render_svg,
    scaled_for_display,
    svg_pixmap,
)
from .texmath import tex_to_html
from .theme import RenderTheme, current_theme, is_dark, mono_font

__all__ = [
    # architect contract
    "markdown_to_document",
    "highlight_code",
    "render_svg",
    "render_pdf_page",
    "pdf_page_count",
    "image_from_bytes",
    "is_dark",
    # additive
    "LinkTarget",
    "MarkdownDocument",
    "PygmentsHighlighter",
    "RenderTheme",
    "RenderedMarkdown",
    "ResourceLoader",
    "clear_pdf_cache",
    "clear_render_caches",
    "code_char_spans",
    "code_language",
    "current_theme",
    "fit_size",
    "highlight_inner_html",
    "image_from_file",
    "iter_tables",
    "lexer_for",
    "markdown_to_html",
    "mono_font",
    "pdf_page_sizes",
    "pdf_page_text",
    "repair_streaming_markdown",
    "resolve_link",
    "scaled_for_display",
    "svg_pixmap",
    "table_kind",
    "tex_to_html",
]

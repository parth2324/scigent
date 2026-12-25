"""Markdown → Qt rich text (QTextDocument), pure Qt.

Pipeline: ``markdown-it-py`` (CommonMark + GFM tables/strikethrough, plus local plugins for task
lists, GitHub alerts and ``$…$``/``$$…$$``/``\\(…\\)``/``\\[…\\]`` maths) → tokens → HTML restricted to
the subset ``QTextDocument`` supports, with inline palette colours → ``QTextDocument.setHtml``.

Why not ``QTextDocument.setMarkdown`` (md4c)? It parses GFM well but gives no hook for fenced-code
highlighting, alerts, maths, link policy or image sizing; post-processing the resulting document
with cursors is fragile (moving blocks into frames corrupts block formats). Emitting our own HTML
subset keeps every decision in one renderer and stays fast (see tests: 20 KB < 50 ms).

Block decorations use single-cell tables because Qt rich text has no padded/bordered ``<div>``:
fenced code (bordered box), block quotes and alerts (coloured left rule). Each table in the produced
document is stamped with its kind (:func:`table_kind`) so consumers/tests can tell a GFM table from
a code box.

Raw HTML in markdown is *not* passed through: a small allowlist of attribute-less inline tags
(``br sub sup kbd b strong i em u s del ins code small big``) is kept; every other tag is dropped
(its text content stays). Links go through :mod:`.links` policy at render time (unsafe hrefs render
as plain text). Remote images are never fetched (rendered as a link).
"""

from __future__ import annotations

import base64
import functools
import hashlib
import html
import re
import threading
import weakref
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from markdown_it import MarkdownIt
from PySide6.QtCore import QObject, QSize, QUrl, Signal
from PySide6.QtGui import (
    QGuiApplication,
    QImage,
    QPalette,
    QTextCursor,
    QTextDocument,
    QTextFormat,
    QTextFrame,
    QTextTable,
)

from .code import clear_code_caches, code_char_spans, highlight_inner_html, lex_code_spans
from .links import resolve_link
from .media import image_from_bytes, image_from_file, scaled_for_display
from .texmath import HAVE_MATHTEXT, tex_to_html, tex_to_image
from .theme import RenderTheme, current_theme

__all__ = [
    "MarkdownDocument",
    "RenderedMarkdown",
    "ResourceLoader",
    "TABLE_KIND_PROPERTY",
    "clear_render_caches",
    "iter_tables",
    "markdown_to_document",
    "markdown_to_html",
    "repair_streaming_markdown",
    "table_kind",
]

#: ``QTextTableFormat`` property carrying ``"table" | "code" | "quote" | "alert"``.
TABLE_KIND_PROPERTY = QTextFormat.Property.UserProperty + 101
#: ``QTextTableFormat`` property carrying a code block's language (``""`` when none).
CODE_LANGUAGE_PROPERTY = QTextFormat.Property.UserProperty + 102

#: Called on a worker thread with the absolute (base-resolved) image URL; returns encoded bytes, a
#: ``QImage``, or ``None`` (unavailable). Lets a view load workspace images through the core.
ResourceLoader = Callable[[QUrl], "bytes | QImage | None"]

ALERT_KINDS = ("note", "tip", "important", "warning", "caution")
_ALERT_TITLES = {
    "note": ("ⓘ", "Note"),
    "tip": ("💡", "Tip"),
    "important": ("❗", "Important"),
    "warning": ("⚠", "Warning"),
    "caution": ("⛔", "Caution"),
}
_ALERT_RE = re.compile(r"^\[!(note|tip|important|warning|caution)\][ \t]*", re.IGNORECASE)
_TASK_RE = re.compile(r"^\[([ xX])\](?:[ \t]+|$)")
_ALLOWED_INLINE_TAGS = {
    "br",
    "sub",
    "sup",
    "kbd",
    "b",
    "strong",
    "i",
    "em",
    "u",
    "s",
    "del",
    "ins",
    "code",
    "small",
    "big",
}
_TAG_RE = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9-]*)\b[^>]*?(/?)>", re.S)
_COMMENT_RE = re.compile(r"<!--.*?(-->|$)", re.S)
_DROP_CONTENT_RE = re.compile(r"<(script|style|template|iframe|object|svg|math)\b.*?(</\1\s*>|$)", re.S | re.I)
_TAG_MAP = {"strong": "b", "em": "i", "del": "s", "ins": "u", "kbd": "code"}


# ------------------------------------------------------------------------------------ md plugins
def _math_inline_rule(state, silent: bool) -> bool:
    src, pos, maximum = state.src, state.pos, state.posMax
    if pos >= maximum:
        return False
    ch = src[pos]
    display = False
    if ch == "\\" and src.startswith("\\(", pos):
        end = src.find("\\)", pos + 2, maximum)
        if end < 0:
            return False
        content, new_pos, markup = src[pos + 2 : end], end + 2, "\\("
    elif ch == "\\" and src.startswith("\\[", pos):
        end = src.find("\\]", pos + 2, maximum)
        if end < 0:
            return False
        content, new_pos, markup, display = src[pos + 2 : end], end + 2, "\\[", True
    elif ch == "$":
        if src.startswith("$$", pos):
            end = src.find("$$", pos + 2, maximum)
            if end < 0:
                return False
            content, new_pos, markup, display = src[pos + 2 : end], end + 2, "$$", True
        else:
            nxt = src[pos + 1 : pos + 2]
            if not nxt or nxt.isspace() or nxt == "$":
                return False
            if pos > 0 and (src[pos - 1].isalnum()):
                return False  # "US$5"
            i = pos + 1
            while True:
                j = src.find("$", i, maximum)
                if j < 0:
                    return False
                if src[j - 1] == "\\" or src[j - 1].isspace() or (j + 1 < len(src) and src[j + 1].isdigit()):
                    i = j + 1
                    continue
                break
            content, new_pos, markup = src[pos + 1 : j], j + 1, "$"
    else:
        return False
    if not content.strip():
        return False
    if not silent:
        token = state.push("math_inline", "math", 0)
        token.content = content
        token.markup = markup
        token.meta = {"display": display}
    state.pos = new_pos
    return True


def _math_block_rule(state, start_line: int, end_line: int, silent: bool) -> bool:
    pos = state.bMarks[start_line] + state.tShift[start_line]
    maximum = state.eMarks[start_line]
    if state.sCount[start_line] - state.blkIndent >= 4:
        return False
    line = state.src[pos:maximum]
    if line.startswith("$$"):
        closer = "$$"
    elif line.startswith("\\["):
        closer = "\\]"
    else:
        return False
    rest = line[2:]
    if silent:
        return True
    stripped = rest.rstrip()
    next_line = start_line + 1
    if stripped.endswith(closer) and len(stripped) >= len(closer) and stripped[: -len(closer)].strip():
        content = stripped[: -len(closer)]
        if closer in content:  # "$$a$$ text $$b$$" is inline maths in a paragraph, not a block
            return False
    elif stripped.endswith(closer) and not stripped[: -len(closer)].strip() and stripped != "":
        return False  # "$$$$" or "\[\]" — not maths
    else:
        lines = [rest] if rest.strip() else []
        while next_line < end_line:
            p = state.bMarks[next_line] + state.tShift[next_line]
            mx = state.eMarks[next_line]
            if p < mx and state.sCount[next_line] < state.blkIndent:
                break
            text = state.src[p:mx]
            if text.rstrip().endswith(closer):
                lines.append(text.rstrip()[: -len(closer)])
                next_line += 1
                break
            lines.append(text)
            next_line += 1
        content = "\n".join(lines)
    state.line = next_line
    token = state.push("math_block", "math", 0)
    token.block = True
    token.content = content
    token.markup = line[:2]
    token.map = [start_line, next_line]
    return True


def _strip_content_prefix(inline, pattern: re.Pattern) -> re.Match | None:
    """Remove ``pattern`` from the start of an ``inline`` token's source (before inline parsing)."""
    m = pattern.match(inline.content)
    if not m:
        return None
    # "[!NOTE]\nbody": the line break after the marker goes too
    inline.content = inline.content[m.end() :].lstrip(" \t").removeprefix("\n")
    return m


def _gfm_core_rule(state) -> None:
    """Task-list items and GitHub alerts, detected on the (not yet inline-parsed) source text."""
    tokens = state.tokens
    for i, tok in enumerate(tokens):
        if tok.type != "inline" or i < 2:
            continue
        para, outer = tokens[i - 1], tokens[i - 2]
        if para.type != "paragraph_open":
            continue
        if outer.type == "list_item_open" and (outer.meta or {}).get("task") is None:
            m = _strip_content_prefix(tok, _TASK_RE)
            if m:
                outer.meta = dict(outer.meta or {}, task=m.group(1).lower() == "x")
        elif outer.type == "blockquote_open" and not (outer.meta or {}).get("alert"):
            m = _strip_content_prefix(tok, _ALERT_RE)
            if m:
                outer.meta = dict(outer.meta or {}, alert=m.group(1).lower())
                if not tok.content.strip():
                    para.meta = dict(para.meta or {}, empty=True)


_PARSE_LOCK = threading.Lock()  # MarkdownIt instances are not documented as thread-safe


@functools.lru_cache(maxsize=4)
def _parser(breaks: bool) -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": True, "breaks": breaks, "linkify": False, "typographer": False})
    md.enable(["table", "strikethrough"])
    md.inline.ruler.before("escape", "math_inline", _math_inline_rule)
    md.block.ruler.before(
        "fence", "math_block", _math_block_rule, {"alt": ["paragraph", "reference", "blockquote", "list"]}
    )
    md.core.ruler.push("scigent_gfm", _gfm_core_rule)
    # Inline content is parsed lazily by the renderer (and memoised per paragraph, so a streaming
    # re-render only parses the paragraphs that changed).
    md.disable(["inline", "text_join"])
    return md


#: Inline-parse memo: paragraph/heading/cell source text → token children (never mutated after).
_INLINE_CACHE: OrderedDict[str, list] = OrderedDict()
_INLINE_CACHE_MAX = 2048
_INLINE_CACHE_MAX_CHARS = 20_000  # longer runs are parsed but not kept


def _join_text_tokens(tokens: list) -> list:
    """markdown-it's ``text_join``: ``text_special`` → ``text`` and merge adjacent text tokens."""
    out: list = []
    for tok in tokens:
        if tok.type == "text_special":
            tok.type = "text"
        if tok.children:
            tok.children = _join_text_tokens(tok.children)
        if tok.type == "text" and out and out[-1].type == "text":
            out[-1].content += tok.content
        else:
            out.append(tok)
    return out


def _inline_children(md: MarkdownIt, content: str, env: dict) -> list:
    """Parsed inline tokens for ``content``; cached unless link reference definitions are in play."""
    cacheable = not env.get("references") and len(content) <= _INLINE_CACHE_MAX_CHARS
    if cacheable:
        with _PARSE_LOCK:
            hit = _INLINE_CACHE.get(content)
            if hit is not None:
                _INLINE_CACHE.move_to_end(content)
                return hit
    children: list = []
    with _PARSE_LOCK:
        md.inline.parse(content, md, env, children)
    children = _join_text_tokens(children)
    if cacheable:
        with _PARSE_LOCK:
            _INLINE_CACHE[content] = children
            if len(_INLINE_CACHE) > _INLINE_CACHE_MAX:
                _INLINE_CACHE.popitem(last=False)
    return children


def clear_render_caches() -> None:
    """Drop memoised inline parses and code highlighting (cold-render measurements, memory)."""
    with _PARSE_LOCK:
        _INLINE_CACHE.clear()
    clear_code_caches()


# -------------------------------------------------------------------------------------- renderer
@dataclass
class RenderedMarkdown:
    """Result of :func:`markdown_to_html`."""

    html: str
    #: kinds of the ``<table>`` elements in emission (= document pre-order) order
    table_kinds: list[tuple[str, str]] = field(default_factory=list)
    #: rasterised maths (mathtext tier) to register as document image resources: url → QImage
    images: dict[str, QImage] = field(default_factory=dict)
    #: GitHub-style heading anchors in order: (level, text, anchor name)
    headings: list[tuple[int, str, str]] = field(default_factory=list)
    #: (code, language) of each code box in order, when emitted without inline colour spans
    #: (``inline_code_styles=False``); :func:`markdown_to_document` colours them with a cursor.
    code_blocks: list[tuple[str, str]] = field(default_factory=list)


def _slug(text: str, used: dict[str, int]) -> str:
    base = re.sub(r"[^\w\- ]", "", text.lower()).strip().replace(" ", "-") or "section"
    n = used.get(base, 0)
    used[base] = n + 1
    return base if n == 0 else f"{base}-{n}"


class _Renderer:
    def __init__(
        self,
        theme: RenderTheme,
        base_url: QUrl | None,
        math_images: bool,
        breaks: bool = False,
        *,
        md: MarkdownIt | None = None,
        env: dict | None = None,
        inline_code_styles: bool = True,
    ) -> None:
        self.t = theme
        self.md = md
        self.env = env if env is not None else {}
        self.inline_code_styles = inline_code_styles
        self.code_blocks: list[tuple[str, str]] = []
        self.breaks = breaks
        self.base_url = base_url
        self.math_images = math_images and HAVE_MATHTEXT
        self.out: list[str] = []
        self.kinds: list[tuple[str, str]] = []
        self.images: dict[str, QImage] = {}
        self.headings: list[tuple[int, str, str]] = []
        self._slugs: dict[str, int] = {}
        self._list_stack: list[bool] = []  # tight?
        self._open_inline_tags: list[str] = []
        self._in_table_head = False
        mono = html.escape(theme.mono_family)
        self.mono_css = f"font-family:'{mono}'"

    # ------------------------------------------------------------------ block
    def render(self, tokens) -> str:
        out = self.out
        t = self.t
        para_stack: list[bool] = []
        i = 0
        n = len(tokens)
        while i < n:
            tok = tokens[i]
            typ = tok.type
            if typ == "paragraph_open":
                shown = not tok.hidden and not (tok.meta or {}).get("empty")
                para_stack.append(shown)
                if shown:
                    out.append("<p>")
            elif typ == "paragraph_close":
                if para_stack and para_stack.pop():
                    out.append("</p>")
            elif typ == "inline":
                children = tok.children  # [] from the block parser: inline parsing is deferred to here
                if not children and tok.content and self.md is not None:
                    children = _inline_children(self.md, tok.content, self.env)
                self.inline(children)
            elif typ == "heading_open":
                level = int(tok.tag[1])
                text = tokens[i + 1].content if i + 1 < n else ""
                anchor = _slug(text, self._slugs)
                self.headings.append((level, text, anchor))
                out.append(f'<{tok.tag}><a name="{html.escape(anchor)}"></a>')
            elif typ == "heading_close":
                out.append(f"</{tok.tag}>")
            elif typ == "bullet_list_open":
                self._list_stack.append(True)
                out.append("<ul>")
            elif typ == "bullet_list_close":
                self._list_stack.pop()
                out.append("</ul>")
            elif typ == "ordered_list_open":
                self._list_stack.append(True)
                start = tok.attrGet("start")
                out.append(f'<ol start="{int(start)}">' if start and str(start).isdigit() else "<ol>")
            elif typ == "ordered_list_close":
                self._list_stack.pop()
                out.append("</ol>")
            elif typ == "list_item_open":
                task = (tok.meta or {}).get("task")
                if task is None:
                    out.append("<li>")
                else:
                    out.append(f'<li class="{"checked" if task else "unchecked"}">')
            elif typ == "list_item_close":
                out.append("</li>")
            elif typ == "blockquote_open":
                alert = (tok.meta or {}).get("alert")
                self.box_open("alert" if alert else "quote", alert or "")
            elif typ == "blockquote_close":
                self.box_close()
            elif typ in ("fence", "code_block"):
                info = (tok.info or "").strip().split()[0] if typ == "fence" and (tok.info or "").strip() else ""
                self.code_box(tok.content, info)
            elif typ == "math_block":
                self.math(tok.content, display=True)
            elif typ == "hr":
                out.append(f'<hr style="background-color:{t.hr}"/>')
            elif typ == "html_block":
                cleaned = self.sanitize_html(tok.content)
                if cleaned.strip():
                    out.append(f"<p>{cleaned}</p>")
            elif typ == "table_open":
                self.kinds.append(("table", ""))
                out.append(
                    f'<table border="1" cellspacing="0" cellpadding="5" '
                    f'style="border-collapse:collapse; border-color:{t.table_border}; border-style:solid; '
                    f'margin-top:4px; margin-bottom:10px">'
                )
            elif typ == "table_close":
                out.append("</table>")
            elif typ == "thead_open":
                self._in_table_head = True
            elif typ == "thead_close":
                self._in_table_head = False
            elif typ in ("tbody_open", "tbody_close"):
                pass
            elif typ == "tr_open":
                out.append("<tr>")
            elif typ == "tr_close":
                out.append("</tr>")
            elif typ in ("th_open", "td_open"):
                style = tok.attrGet("style") or ""
                align = "left"
                for a in ("right", "center", "left"):
                    if a in style:
                        align = a
                        break
                if typ == "th_open":
                    out.append(f'<th align="{align}">')  # header tint comes from the stylesheet
                else:
                    out.append("<td>" if align == "left" else f'<td align="{align}">')
            elif typ in ("th_close", "td_close"):
                out.append("</th>" if typ == "th_close" else "</td>")
            i += 1
        return "".join(out)

    def box_open(self, kind: str, alert: str) -> None:
        t = self.t
        self.kinds.append((kind, alert))
        if kind == "alert":
            color = t.alert_color(alert)
            icon, title = _ALERT_TITLES[alert]
            self.out.append(
                f'<table width="100%" cellspacing="0" cellpadding="8" style="margin-top:4px; margin-bottom:10px">'
                f'<tr><td style="border-left:3px solid {color}; background-color:{t.alert_bg(alert)}">'
                f'<p style="color:{color}"><b>{icon} {title}</b></p>'
            )
        else:
            self.out.append(
                f'<table width="100%" cellspacing="0" cellpadding="6" style="margin-top:2px; margin-bottom:10px">'
                f'<tr><td style="border-left:3px solid {t.quote_border}; color:{t.muted}">'
            )

    def box_close(self) -> None:
        self.out.append("</td></tr></table>")

    def code_box(self, code: str, language: str) -> None:
        t = self.t
        if code.endswith("\n"):
            code = code[:-1]
        self.kinds.append(("code", language))
        if self.inline_code_styles:
            inner = highlight_inner_html(code, language or None, dark=t.dark)
        else:
            code = code.replace("\r\n", "\n").replace("\r", "\n")
            inner = html.escape(code, quote=False)
            self.code_blocks.append((code, language))
        self.out.append(
            f'<table width="100%" cellspacing="0" cellpadding="8" '
            f'style="background-color:{t.code_bg}; border:1px solid {t.code_border}; border-style:solid; '
            f'border-color:{t.code_border}; margin-top:4px; margin-bottom:10px">'
            f'<tr><td><pre style="{self.mono_css}; margin-top:0px; margin-bottom:0px">{inner}</pre></td></tr></table>'
        )

    def math(self, tex: str, *, display: bool) -> None:
        t = self.t
        if self.math_images:
            dpr = _screen_dpr()
            image = tex_to_image(
                tex, point_size=t.font_point_size * (1.15 if display else 1.0), color=t.text, device_pixel_ratio=dpr
            )
            if image is not None:
                key = (
                    "scigent-math:"
                    + hashlib.blake2b(f"{tex}|{display}|{t.text}|{dpr}".encode(), digest_size=10).hexdigest()
                )
                self.images[key] = image
                img = f'<img src="{key}" alt="{html.escape(tex, quote=True)}"/>'
                self.out.append(f'<p align="center">{img}</p>' if display else img)
                return
        self.out.append(tex_to_html(tex, display=display, family=t.math_family))

    # ----------------------------------------------------------------- inline
    def inline(self, children) -> None:
        out = self.out
        link_open_stack: list[bool] = []
        for tok in children:
            typ = tok.type
            if typ in ("text", "text_special"):
                out.append(html.escape(tok.content, quote=False))
            elif typ == "softbreak":
                out.append("<br/>" if self.breaks else "\n")
            elif typ == "hardbreak":
                out.append("<br/>")
            elif typ == "code_inline":
                out.append(
                    "<code>"  # font + tint come from the stylesheet (smaller HTML → faster setHtml)
                    f"{html.escape(tok.content, quote=False)}</code>"
                )
            elif typ == "strong_open":
                out.append("<b>")
            elif typ == "strong_close":
                out.append("</b>")
            elif typ == "em_open":
                out.append("<i>")
            elif typ == "em_close":
                out.append("</i>")
            elif typ == "s_open":
                out.append("<s>")
            elif typ == "s_close":
                out.append("</s>")
            elif typ == "link_open":
                href = tok.attrGet("href") or ""
                target = resolve_link(href, self.base_url)
                if target is None:
                    link_open_stack.append(False)
                else:
                    link_open_stack.append(True)
                    title = tok.attrGet("title")
                    title_attr = f' title="{html.escape(title)}"' if title else ""
                    out.append(f'<a href="{html.escape(href, quote=True)}"{title_attr}>')
            elif typ == "link_close":
                if link_open_stack and link_open_stack.pop():
                    out.append("</a>")
            elif typ == "image":
                self.image(tok)
            elif typ == "math_inline":
                self.math(tok.content, display=bool((tok.meta or {}).get("display")))
            elif typ == "html_inline":
                out.append(self.sanitize_html(tok.content))
            else:
                out.append(html.escape(tok.content or "", quote=False))

    def image(self, tok) -> None:
        src = tok.attrGet("src") or ""
        alt = tok.content or "".join(c.content for c in (tok.children or []))
        t = self.t
        lowered = src.strip().lower()
        if lowered.startswith("data:image/"):
            self.out.append(f'<img src="{html.escape(src, quote=True)}" alt="{html.escape(alt, quote=True)}"/>')
            return
        target = resolve_link(src, self.base_url)
        if target is None:
            self.out.append(f'<span style="color:{t.muted}">[image: {html.escape(alt or src)}]</span>')
        elif target.kind == "external":
            # Never fetch remote images (privacy; no network from the renderer): show a link instead.
            self.out.append(
                f'<a href="{html.escape(src, quote=True)}" style="color:{t.link}">🖼 {html.escape(alt or src)}</a>'
            )
        else:
            self.out.append(f'<img src="{html.escape(src, quote=True)}" alt="{html.escape(alt, quote=True)}"/>')

    @staticmethod
    def sanitize_html(raw: str) -> str:
        raw = _DROP_CONTENT_RE.sub("", _COMMENT_RE.sub("", raw))
        parts: list[str] = []
        last = 0
        for m in _TAG_RE.finditer(raw):
            parts.append(html.escape(html.unescape(raw[last : m.start()]), quote=False))
            closing, name, _self_closing = m.group(1), m.group(2).lower(), m.group(3)
            if name in _ALLOWED_INLINE_TAGS:
                name = _TAG_MAP.get(name, name)
                if name == "br":
                    parts.append("<br/>")
                else:
                    parts.append(f"<{closing}{name}>")
            elif name in ("p", "div", "li", "tr") and closing:
                parts.append("<br/>")
            last = m.end()
        parts.append(html.escape(html.unescape(raw[last:]), quote=False))
        return "".join(parts).strip("\n")


def _palette_text() -> str:
    if QGuiApplication.instance() is None:
        return ""
    return QGuiApplication.palette().color(QPalette.ColorRole.Text).name()


def _screen_dpr() -> float:
    if QGuiApplication.instance() is None:
        return 1.0
    screen = QGuiApplication.primaryScreen()
    return screen.devicePixelRatio() if screen is not None else 1.0


def markdown_to_html(
    markdown: str,
    *,
    dark: bool | None = None,
    breaks: bool = False,
    base_url: QUrl | None = None,
    math_images: bool = True,
    theme: RenderTheme | None = None,
    inline_code_styles: bool = True,
) -> RenderedMarkdown:
    """Markdown → Qt-subset HTML (+ table kinds, maths images, heading anchors). Any thread.

    ``inline_code_styles=False`` leaves fenced code as plain text and lists it in
    ``RenderedMarkdown.code_blocks`` instead (what :func:`markdown_to_document` uses: colouring the
    imported document with a cursor is ~2x cheaper than importing styled spans).
    """
    theme = theme or current_theme(dark)
    md = _parser(breaks)
    env: dict = {}
    with _PARSE_LOCK:
        tokens = md.parse(markdown or "", env)
    r = _Renderer(theme, base_url, math_images, breaks, md=md, env=env, inline_code_styles=inline_code_styles)
    body = r.render(tokens)
    return RenderedMarkdown(
        html=body, table_kinds=r.kinds, images=r.images, headings=r.headings, code_blocks=r.code_blocks
    )


def document_stylesheet(theme: RenderTheme) -> str:
    """Default stylesheet for rendered documents (sizes relative to the application font)."""
    b = theme.font_point_size
    sizes = {1: 1.6, 2: 1.35, 3: 1.18, 4: 1.05, 5: 1.0, 6: 0.95}
    heads = " ".join(
        f"h{lvl} {{ font-size:{b * f:.1f}pt; font-weight:600; margin-top:{12 if lvl <= 2 else 10}px; margin-bottom:6px; }}"
        for lvl, f in sizes.items()
    )
    return (
        f"body {{ color:{theme.text}; }} "
        "p { margin-top:0px; margin-bottom:8px; } "
        f"{heads} "
        f"h6 {{ color:{theme.muted}; }} "
        "ul, ol { margin-top:0px; margin-bottom:8px; } "
        "li { margin-top:1px; margin-bottom:1px; } "
        f"a {{ color:{theme.link}; }} "
        "th { font-weight:600; } "
        f"th {{ background-color:{theme.table_header_bg}; }} "
        f"code {{ font-family:'{theme.mono_family}'; background-color:{theme.inline_code_bg}; }} "
        f"pre {{ font-family:'{theme.mono_family}'; }}"
    )


# ----------------------------------------------------------------------------- tables / kinds
def iter_tables(document: QTextDocument) -> list[QTextTable]:
    """Every ``QTextTable`` in document pre-order (outer before nested)."""
    found: list[QTextTable] = []

    def walk(frame: QTextFrame) -> None:
        for child in frame.childFrames():
            if isinstance(child, QTextTable):
                found.append(child)
            walk(child)

    walk(document.rootFrame())
    return found


def table_kind(table: QTextTable) -> str:
    """``"table"`` (GFM table), ``"code"``, ``"quote"`` or ``"alert"`` — ``"table"`` if unstamped."""
    value = table.format().property(TABLE_KIND_PROPERTY)
    return value if isinstance(value, str) and value else "table"


def code_language(table: QTextTable) -> str:
    value = table.format().property(CODE_LANGUAGE_PROPERTY)
    return value if isinstance(value, str) else ""


def _stamp_tables(
    document: QTextDocument,
    kinds: list[tuple[str, str]],
    code_blocks: list[tuple[str, str]] | None = None,
    dark: bool | None = None,
    *,
    defer: bool = False,
) -> list[tuple[int, str, str]]:
    """Stamp each table's kind (and code language) and colour the plain code boxes.

    Returns ``(table index, code, language)`` for code boxes left uncoloured because ``defer`` is set
    and their highlighting is not memoised yet (the caller lexes them on a worker).
    """
    tables = iter_tables(document)
    if len(tables) != len(kinds):  # pragma: no cover - defensive: never mislabel
        return []
    pending = list(code_blocks or ())
    deferred: list[tuple[int, str, str]] = []
    painter = _CodePainter(document)
    try:
        for index, (table, (kind, extra)) in enumerate(zip(tables, kinds, strict=True)):
            fmt = table.format()
            fmt.setProperty(TABLE_KIND_PROPERTY, kind)
            if kind in ("code", "alert"):
                fmt.setProperty(CODE_LANGUAGE_PROPERTY, extra)
            table.setFormat(fmt)
            if kind == "code" and pending:
                code, language = pending.pop(0)
                if not language:
                    continue
                code = painter.cell_code(table, code)
                spans = code_char_spans(code, language, dark=dark, lex=not defer)
                if spans is None:
                    deferred.append((index, code, language))
                else:
                    painter.paint(table, spans)
    finally:
        painter.done()
    return deferred


class _CodePainter:
    """Applies highlighting spans to code-box cells with one cursor, outside the undo stack."""

    def __init__(self, document: QTextDocument) -> None:
        self.doc = document
        self.cursor: QTextCursor | None = None
        self.undo = document.isUndoRedoEnabled()

    def _cur(self) -> QTextCursor:
        if self.cursor is None:
            self.cursor = QTextCursor(self.doc)
            if self.undo:
                self.doc.setUndoRedoEnabled(False)  # formatting is not an undoable edit
        return self.cursor

    def cell_code(self, table: QTextTable, code: str) -> str:
        """``code`` if the cell holds exactly that many characters, else the cell's actual text."""
        cell = table.cellAt(0, 0)
        base = cell.firstCursorPosition().position()
        length = cell.lastCursorPosition().position() - base
        if length == len(code):
            return code
        cur = self._cur()  # the HTML import normalised something: lex what is really there
        cur.setPosition(base)
        cur.setPosition(base + length, QTextCursor.MoveMode.KeepAnchor)
        return cur.selectedText().replace("\u2029", "\n")

    def paint(self, table: QTextTable, spans) -> None:
        if not spans:
            return
        base = table.cellAt(0, 0).firstCursorPosition().position()
        cur = self._cur()
        keep = QTextCursor.MoveMode.KeepAnchor
        for start, n, char_fmt in spans:
            cur.setPosition(base + start)
            cur.setPosition(base + start + n, keep)
            cur.mergeCharFormat(char_fmt)

    def done(self) -> None:
        if self.cursor is not None:
            if self.undo:
                self.doc.setUndoRedoEnabled(True)
            self.doc.setModified(False)


#: Render generation per document: deferred highlighting for an older render is discarded.
_GENERATIONS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _apply_deferred_code(ref, generation: int, items: list[tuple[int, str, str]], dark: bool | None) -> None:
    """GUI thread: colour code boxes whose spans a worker just lexed (if the render is still current)."""
    doc = ref()
    if doc is None or _GENERATIONS.get(doc) != generation:
        return
    tables = iter_tables(doc)
    painter = _CodePainter(doc)
    try:
        for index, code, language in items:
            if index >= len(tables) or table_kind(tables[index]) != "code":
                return  # pragma: no cover - defensive: the document changed under us
            table = tables[index]
            if painter.cell_code(table, code) != code:
                continue  # pragma: no cover - defensive
            painter.paint(table, code_char_spans(code, language, dark=dark) or [])
    finally:
        painter.done()
    if isinstance(doc, MarkdownDocument):
        doc.codeHighlighted.emit()


def _lex_job(ref, generation: int, items: list[tuple[int, str, str]], dark: bool | None, style: str) -> None:
    for _index, code, language in items:
        try:
            lex_code_spans(code, language, style)
        except Exception:  # noqa: BLE001 - a lexer bug leaves the block plain, never breaks the doc
            return
    relay, _executor = _image_infra()
    relay.call.emit(functools.partial(_apply_deferred_code, ref, generation, items, dark))


# ------------------------------------------------------------------------------- the document
class _ImageRelay(QObject):
    """GUI-thread relay for images decoded on worker threads."""

    delivered = Signal(object, str, object)  # weakref(doc), key, QImage | None
    call = Signal(object)  # a callable to run on the GUI thread (deferred code highlighting)

    def __init__(self) -> None:
        super().__init__()
        self.delivered.connect(self._deliver)
        self.call.connect(self._call)

    @staticmethod
    def _call(fn) -> None:
        fn()

    @staticmethod
    def _deliver(ref, key: str, image) -> None:
        doc = ref()
        if doc is not None:
            doc._image_arrived(key, image)


_relay: _ImageRelay | None = None
_executor: ThreadPoolExecutor | None = None
_init_lock = threading.Lock()


def _image_infra() -> tuple[_ImageRelay, ThreadPoolExecutor]:
    global _relay, _executor
    with _init_lock:
        if _relay is None:
            _relay = _ImageRelay()
            app = QGuiApplication.instance()
            if app is not None:
                _relay.moveToThread(app.thread())
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="scigent-qt-img")
        return _relay, _executor


def _decode_data_url(src: str) -> QImage:
    header, _, payload = src.partition(",")
    try:
        data = base64.b64decode(payload) if ";base64" in header else QUrl.fromPercentEncoding(payload.encode()).encode()
    except ValueError:
        return QImage()
    return image_from_bytes(data, header[5:].split(";")[0])


class MarkdownDocument(QTextDocument):
    """``QTextDocument`` whose images load off the GUI thread and are scaled to a readable width.

    ``resource_loader(url)`` runs on a worker thread (so it may call the core); without one, local
    ``file:`` URLs (relative paths resolve against ``baseUrl``) are decoded directly. Until an image
    arrives a small placeholder is laid out; ``imagesLoaded`` fires after each arrival (the layout is
    refreshed automatically).
    """

    imagesLoaded = Signal()
    #: deferred code highlighting (``highlight="deferred"``) was applied; repaint / re-measure
    codeHighlighted = Signal()

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        resource_loader: ResourceLoader | None = None,
        max_image_width: int = 720,
    ) -> None:
        super().__init__(parent)
        self._loader = resource_loader
        self.max_image_width = max_image_width
        self._images: dict[str, QImage] = {}
        self._pending: set[str] = set()
        self._self_ref = weakref.ref(self)
        self.markdown_headings: list[tuple[int, str, str]] = []

    def set_resource_loader(self, loader: ResourceLoader | None) -> None:
        self._loader = loader
        self._images.clear()

    def clear_image_cache(self) -> None:
        self._images.clear()

    def loadResource(self, type_: int, url: QUrl):  # noqa: N802 - Qt override
        if getattr(type_, "value", type_) != QTextDocument.ResourceType.ImageResource.value:
            return super().loadResource(type_, url)
        key = url.toString()
        image = self._images.get(key)
        if image is not None:
            return image
        if url.scheme() == "data":
            image = scaled_for_display(_decode_data_url(key), self._max_width(), _screen_dpr())
            self._images[key] = image
            return image
        if url.scheme() == "scigent-math":
            return super().loadResource(type_, url)
        if key not in self._pending:
            self._pending.add(key)
            relay, executor = _image_infra()
            loader = self._loader
            ref = self._self_ref
            max_w, dpr = self._max_width(), _screen_dpr()
            executor.submit(_load_image_job, relay, ref, key, QUrl(url), loader, max_w, dpr)
        return _placeholder()

    def _max_width(self) -> int:
        width = self.textWidth()
        return int(min(self.max_image_width, width - 24)) if width and width > 48 else self.max_image_width

    def _image_arrived(self, key: str, image) -> None:
        self._pending.discard(key)
        self._images[key] = image if isinstance(image, QImage) and not image.isNull() else _broken()
        self.markContentsDirty(0, self.characterCount())
        self.imagesLoaded.emit()


def _load_image_job(relay, ref, key: str, url: QUrl, loader, max_w: int, dpr: float) -> None:
    image: QImage | None = None
    try:
        if loader is not None:
            result = loader(url)
            if isinstance(result, QImage):
                image = result
            elif isinstance(result, (bytes, bytearray)):
                image = image_from_bytes(bytes(result))
        elif url.isLocalFile():
            image = image_from_file(url.toLocalFile(), max_size=QSize(int(max_w * dpr), int(max_w * dpr * 4)))
        if image is not None and not image.isNull():
            image = scaled_for_display(image, max_w, dpr)
    except Exception:  # noqa: BLE001 - a broken image must not break the message
        image = None
    relay.delivered.emit(ref, key, image)


@functools.lru_cache(maxsize=1)
def _placeholder_cached() -> QImage:
    img = QImage(16, 16, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(0)
    return img


def _placeholder() -> QImage:
    return _placeholder_cached()


@functools.lru_cache(maxsize=1)
def _broken() -> QImage:
    """A small outlined "missing image" glyph (neutral grey works on light and dark)."""
    from PySide6.QtGui import QPainter, QPen

    from .theme import muted_color, with_alpha

    img = QImage(20, 20, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(0)
    painter = QPainter(img)
    try:
        painter.setPen(QPen(with_alpha(muted_color(dark=False), 0.8), 1.5))
        painter.drawRect(2, 2, 15, 15)
        painter.drawLine(5, 5, 14, 14)
        painter.drawLine(14, 5, 5, 14)
    finally:
        painter.end()
    return img


# --------------------------------------------------------------------------------- public API
def markdown_to_document(
    markdown: str,
    *,
    base_url: QUrl | None = None,
    dark: bool | None = None,
    document: QTextDocument | None = None,
    breaks: bool = False,
    highlight: str = "sync",
) -> QTextDocument:
    """Markdown (CommonMark + GFM tables, task lists, strikethrough, alerts, maths) → QTextDocument.

    ``base_url`` resolves relative image/link paths (``QUrl.fromLocalFile(workspace_root + "/")``).
    ``document`` is reused when given (streaming re-render); otherwise a :class:`MarkdownDocument` is
    created. ``dark`` overrides the detected scheme for colours. ``breaks=True`` renders single
    newlines as line breaks (chat bubbles, like the web's remark-breaks). GUI thread only.

    ``highlight="sync"`` (default) colours every fenced code block before returning. ``"deferred"``
    colours only blocks whose highlighting is memoised and lexes the rest on a worker thread; their
    colours are applied on the GUI thread shortly after (``MarkdownDocument.codeHighlighted``; any
    document also emits ``contentsChanged``). Use it where a cold render must stay cheap (loading a
    long transcript) and the view repaints on that signal. Bold keywords (light style) can change
    line widths, so a view that caches row heights should re-measure on that signal too.
    """
    if highlight not in ("sync", "deferred"):
        raise ValueError(f"highlight must be 'sync' or 'deferred', not {highlight!r}")
    doc = document if document is not None else MarkdownDocument()
    theme = current_theme(dark)
    result = markdown_to_html(markdown, theme=theme, breaks=breaks, base_url=base_url, inline_code_styles=False)
    if base_url is not None:
        doc.setBaseUrl(base_url)
    sheet = document_stylesheet(theme)
    if doc.defaultStyleSheet() != sheet:
        doc.setDefaultStyleSheet(sheet)
    for key, image in result.images.items():
        doc.addResource(QTextDocument.ResourceType.ImageResource, QUrl(key), image)
    generation = _GENERATIONS.get(doc, 0) + 1
    _GENERATIONS[doc] = generation
    body = result.html
    if theme.text != _palette_text():
        # ``dark`` overrides the live palette (preview of the other scheme): the widget's palette text
        # and base would be unreadable with the scheme's fills, so pin the theme's text and background.
        body = f'<body bgcolor="{theme.base}" style="color:{theme.text}">{body}</body>'
    doc.setHtml(body)
    deferred = _stamp_tables(doc, result.table_kinds, result.code_blocks, theme.dark, defer=highlight == "deferred")
    if deferred:
        _relay_obj, executor = _image_infra()
        executor.submit(_lex_job, weakref.ref(doc), generation, deferred, theme.dark, theme.pygments_style)
    if isinstance(doc, MarkdownDocument):
        doc.markdown_headings = result.headings
    return doc


# ------------------------------------------------------------------------------ streaming help
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})", re.M)


def repair_streaming_markdown(text: str) -> str:
    """Close dangling inline markers in a *partial* message so it renders sensibly mid-stream.

    Only the trailing paragraph is touched, never text inside an open code fence: an unmatched
    ``**``/``__``/``~~``/`` ` `` gets closed, a half-typed link ``[text](`` shows as text, and a
    trailing lone ``$``/``$$`` is hidden until the formula completes.
    """
    if not text:
        return text
    fences = _FENCE_RE.findall(text)
    if len(fences) % 2 == 1:
        return text  # inside an open fence: markdown-it renders it as code to the end
    cut = text.rfind("\n\n")
    head, tail = (text[: cut + 2], text[cut + 2 :]) if cut >= 0 else ("", text)
    if tail.count("$$") % 2 == 1 and tail.lstrip().startswith("$$"):
        return text  # an open display formula: the block rule shows it as maths so far
    fixed = tail
    m = re.search(r"\[([^\]]*)\]\([^)]*$", fixed)
    if m:
        fixed = fixed[: m.start()] + m.group(1)
    elif re.search(r"\[[^\]]*$", fixed) and "](" not in fixed[fixed.rfind("[") :]:
        pass
    if fixed.count("`") % 2 == 1:
        fixed += "`"
    else:
        for marker in ("**", "__", "~~"):
            if fixed.count(marker) % 2 == 1:
                fixed += marker
        stars = len(re.findall(r"(?<![*\\])\*(?!\*)", fixed))
        if stars % 2 == 1 and not re.search(r"(^|\n)\s*\*\s", fixed):
            fixed += "*"
    if fixed.endswith("$") and not fixed.endswith("\\$") and fixed.count("$") % 2 == 1:
        fixed = fixed[:-1]
    return head + fixed

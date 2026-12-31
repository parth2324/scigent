"""Row rendering for the transcript: Row + width → :class:`RowLayout` (cached), paint, hit-test.

Pure Qt: assistant markdown goes through :func:`scigent.platforms.qt.rendering.markdown_to_document`
into an :class:`ItemDocument` (a ``QTextDocument`` whose ``loadResource`` resolves workspace-relative
figure paths through the :class:`~.images.ImageStore`). Fenced code blocks are detected by the
``BlockCodeFence`` / ``BlockCodeLanguage`` block properties Qt's markdown importer sets; they get a
background, soft wrapping and Pygments colours applied IN PLACE (unless the rendering module already
coloured them) and a borderless copy icon (top right) that appears while the pointer is over the block
or the row holds keyboard focus on it; it turns into a check mark briefly after copying.

Tool / delegation rows carry a small status DOT left of their label, in the theme status colours (the
Subagents graph's node dots): green = completed, red = failed, gray = stopped / unknown, and a gray dot
that breathes (opacity, :data:`PULSE_PERIOD_S`) while the call is running. The renderer only computes
the opacity for "now" (:meth:`RowRenderer.pulse_opacity`); the view drives the repaints and stops them
when no running dot is visible or motion is reduced (``flash.animations_enabled``): then it is static.

Caches (all bounded or O(rows) ints):

* documents — LRU keyed ``(row.key, row.rev, theme)``; a width change reuses the document.
* layouts — LRU keyed ``(row.key, row.rev, width, theme)``.
* heights — ``row.key -> (rev, width, theme, height)`` for every row ever laid out, so relayouts of a
  long transcript never rebuild documents.

Rows whose exact height is unknown get a cheap text-length estimate (:meth:`RowRenderer.size_for`);
the delegate replaces it with the exact height the first time the row is painted.
"""

from __future__ import annotations

import json
import math
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QPointF, QRectF, QSizeF, Qt, QUrl
from PySide6.QtGui import (
    QAbstractTextDocumentLayout,
    QColor,
    QFont,
    QFontDatabase,
    QFontMetricsF,
    QImage,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QTextBlock,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextFormat,
    QTextOption,
)
from PySide6.QtWidgets import QApplication, QStyle

from scigent.platforms.qt import rendering
from scigent.platforms.qt.contracts import (
    AssistantText,
    ImageItem,
    SystemNotice,
    Thinking,
    ToolCall,
    ToolResult,
    UserText,
)
from scigent.platforms.qt.rendering.theme import SHAPE, muted_color, status_color, status_text_color, with_alpha
from scigent.platforms.qt.rendering.theme import palette as theme_palette

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.chat.images import ImageStore
    from scigent.platforms.qt.chat.model import Row

# geometry (logical px)
MARGIN_X = 14
PAD_Y = 6
BUBBLE_PAD = 10
HEADER_H = 24
INDENT = 22
MAX_TEXT_WIDTH = 980
MAX_FIGURE_W = 720
MAX_FIGURE_H = 480
PLACEHOLDER_W, PLACEHOLDER_H = 260, 140
#: The borderless copy icon: a COPY_W x COPY_H hit box (a hover fill), COPY_GLYPH px glyph, COPY_INSET from the block corner.
COPY_W, COPY_H = 24, 24
COPY_GLYPH = 16
COPY_INSET = 4
#: Accessible names / tooltips of the copy icon.
COPY_LABEL = "Copy code"
COPIED_LABEL = "Copied"
MAX_TOOL_CHARS = 40_000
#: Tool-row status dot: radius (px); the running dot breathes between PULSE_MIN and 1 opacity.
STATUS_DOT_R = 3.5
PULSE_PERIOD_S = 1.6
PULSE_MIN = 0.3
MAX_TOOL_LINES = 400
OVERLAY_IMAGE_OPACITY = 0.5

_IMAGE_RESOURCE = int(QTextDocument.ResourceType.ImageResource.value)
_CODE_FENCE = QTextFormat.Property.BlockCodeFence
_CODE_LANG = QTextFormat.Property.BlockCodeLanguage


# ------------------------------------------------------------------------------------------ theme
_MONO_FAMILIES = ("Cascadia Mono", "Consolas", "SF Mono", "Menlo", "DejaVu Sans Mono", "Liberation Mono", "Courier New")


def monospace_font(point_size: float) -> QFont:
    """A readable fixed-pitch UI font (platform system fixed font as the fallback)."""
    available = set(QFontDatabase.families())
    family = next((f for f in _MONO_FAMILIES if f in available), None)
    if family is not None:
        mono = QFont(family)
    else:
        mono = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
    mono.setStyleHint(QFont.StyleHint.Monospace)
    mono.setPointSizeF(max(7.0, point_size))
    return mono


@dataclass(slots=True)
class Theme:
    """Colours and fonts derived from the application palette (native style, light or dark)."""

    serial: int
    dark: bool
    palette: QPalette
    text: QColor
    muted: QColor
    base: QColor
    bubble: QColor
    border: QColor
    code_bg: QColor
    link: QColor
    error: QColor
    warning: QColor
    ok: QColor
    font: QFont
    small: QFont
    bold: QFont
    mono: QFont
    line_h: float
    char_w: float
    small_h: float

    @staticmethod
    def mix(a: QColor, b: QColor, t: float) -> QColor:
        return QColor(
            round(a.red() + (b.red() - a.red()) * t),
            round(a.green() + (b.green() - a.green()) * t),
            round(a.blue() + (b.blue() - a.blue()) * t),
        )

    @classmethod
    def current(cls, serial: int, font: QFont | None = None) -> Theme:
        app = QApplication.instance()
        palette = QApplication.palette() if app is not None else QPalette()
        dark = rendering.is_dark() or palette.color(QPalette.ColorRole.Window).lightness() < 110
        text = palette.color(QPalette.ColorRole.Text)
        base = palette.color(QPalette.ColorRole.Base)
        fixed = theme_palette(dark)
        font = QFont(font) if font is not None else QApplication.font()
        small = QFont(font)
        small.setPointSizeF(max(7.0, font.pointSizeF() * 0.9))
        bold = QFont(font)
        bold.setBold(True)
        mono = monospace_font(font.pointSizeF() * 0.95)
        fm = QFontMetricsF(font)
        return cls(
            serial=serial,
            dark=dark,
            palette=QPalette(palette),
            text=text,
            muted=QColor(fixed.muted),
            base=base,
            bubble=QColor(fixed.user_bubble),
            border=QColor(fixed.code_border),
            code_bg=QColor(fixed.code_bg),
            link=QColor(fixed.accent),
            error=status_text_color("failed", dark=dark),  # used as text: the text-safe variants
            warning=status_text_color("needs_you", dark=dark),
            ok=status_text_color("done", dark=dark),
            font=font,
            small=small,
            bold=bold,
            mono=mono,
            line_h=fm.lineSpacing(),
            char_w=fm.averageCharWidth(),
            small_h=QFontMetricsF(small).lineSpacing(),
        )


# ------------------------------------------------------------------------------------------ docs
class ItemDocument(QTextDocument):
    """A transcript document that resolves relative image paths through the ImageStore."""

    def __init__(self, store: ImageStore | None, session_id: str, on_ref: Callable[[str], None] | None) -> None:
        super().__init__()
        self._store = store
        self._session_id = session_id
        self._on_ref = on_ref
        self.image_paths: set[str] = set()

    def loadResource(self, type: int, name: QUrl) -> Any:  # noqa: A002 - Qt signature
        if int(type) == _IMAGE_RESOURCE and self._store is not None:
            raw = name.toString()
            if not raw.startswith(("http:", "https:", "data:", "qrc:", ":")):
                path = raw[len("file:") :] if raw.startswith("file:") and not name.isLocalFile() else raw
                path = path.removeprefix("./")
                self.image_paths.add(path)
                if self._on_ref is not None:
                    self._on_ref(path)
                image = self._store.get(self._session_id, path)
                if image is not None:
                    return image
                return _placeholder_image()
        return super().loadResource(type, name)


_PLACEHOLDER: QImage | None = None


def _placeholder_image() -> QImage:
    global _PLACEHOLDER
    if _PLACEHOLDER is None:
        _PLACEHOLDER = QImage(PLACEHOLDER_W, 40, QImage.Format.Format_ARGB32_Premultiplied)
        _PLACEHOLDER.fill(with_alpha(muted_color(dark=False), 0.16))
    return _PLACEHOLDER


_LEXERS: dict[str, Any] = {}
_STYLE_FORMATS: dict[tuple[str, Any], QTextCharFormat | None] = {}


def _lexer(language: str | None, code: str) -> Any:
    from pygments.lexers import TextLexer, get_lexer_by_name, guess_lexer
    from pygments.util import ClassNotFound

    lang = (language or "").strip().lower()
    if lang in _LEXERS:
        return _LEXERS[lang]
    try:
        lexer = get_lexer_by_name(lang, stripnl=False, ensurenl=False) if lang else None
    except ClassNotFound:
        lexer = None
    if lexer is None:
        if lang:
            lexer = TextLexer(stripnl=False, ensurenl=False)
        else:
            try:
                lexer = guess_lexer(code, stripnl=False, ensurenl=False) if len(code) > 40 else TextLexer()
            except ClassNotFound:
                lexer = TextLexer(stripnl=False, ensurenl=False)
            return lexer  # guessed lexers are not cached (depend on content)
    _LEXERS[lang] = lexer
    return lexer


def _token_format(style_name: str, ttype: Any) -> QTextCharFormat | None:
    key = (style_name, ttype)
    if key in _STYLE_FORMATS:
        return _STYLE_FORMATS[key]
    from pygments.styles import get_style_by_name

    style = get_style_by_name(style_name)
    spec = style.style_for_token(ttype)
    fmt: QTextCharFormat | None = None
    if spec.get("color") or spec.get("bold") or spec.get("italic"):
        fmt = QTextCharFormat()
        if spec.get("color"):
            fmt.setForeground(QColor(f"#{spec['color']}"))
        if spec.get("bold"):
            fmt.setFontWeight(QFont.Weight.Bold)
        if spec.get("italic"):
            fmt.setFontItalic(True)
    _STYLE_FORMATS[key] = fmt
    return fmt


def highlight_range(doc: QTextDocument, start: int, code: str, language: str | None, dark: bool) -> None:
    """Apply Pygments colours to ``code`` which occupies ``doc`` from position ``start``."""
    if not code.strip():
        return
    try:
        lexer = _lexer(language, code)
    except Exception:  # noqa: BLE001 - highlighting is cosmetic
        return
    style_name = "monokai" if dark else "default"
    cursor = QTextCursor(doc)
    pos = start
    end_limit = start + len(code)
    for ttype, value in lexer.get_tokens(code):
        n = len(value)
        if n and pos < end_limit:
            fmt = _token_format(style_name, ttype)
            if fmt is not None:
                cursor.setPosition(pos)
                cursor.setPosition(min(pos + n, end_limit), QTextCursor.MoveMode.KeepAnchor)
                cursor.mergeCharFormat(fmt)
        pos += n


def _already_coloured(block: QTextBlock) -> bool:
    it = block.begin()
    while not it.atEnd():
        frag = it.fragment()
        if frag.isValid() and frag.charFormat().hasProperty(QTextFormat.Property.ForegroundBrush):
            return True
        it += 1
    return False


@dataclass(slots=True)
class CodeBlock:
    first: int  # block numbers (-1 when ``table`` locates the block)
    last: int
    text: str
    language: str | None
    table: Any = None  # QTextTable of a rendering-module code box


def _code_tables(doc: QTextDocument) -> list[CodeBlock]:
    """Code boxes produced by :mod:`scigent.platforms.qt.rendering` (single-cell tables stamped "code")."""
    iter_tables = getattr(rendering, "iter_tables", None)
    table_kind = getattr(rendering, "table_kind", None)
    code_language = getattr(rendering, "code_language", None)
    if iter_tables is None or table_kind is None:
        return []
    out: list[CodeBlock] = []
    for table in iter_tables(doc):
        if table_kind(table) != "code":
            continue
        cell = table.cellAt(0, 0)
        cursor = cell.firstCursorPosition()
        cursor.setPosition(cell.lastCursorPosition().position(), QTextCursor.MoveMode.KeepAnchor)
        text = cursor.selectedText().replace("\u2029", "\n").replace("\u2028", "\n")
        lang = code_language(table) if code_language is not None else ""
        out.append(CodeBlock(-1, -1, text, lang or None, table))
    return out


def decorate_code_fences(doc: QTextDocument, theme: Theme) -> list[CodeBlock]:
    """Find code blocks. Rendering-module code boxes are used as they are; md4c-style fenced blocks
    (``BlockCodeFence``) get a background, soft wrap, a monospace font and syntax colours."""
    blocks: list[CodeBlock] = _code_tables(doc)
    block = doc.begin()
    group: list[QTextBlock] = []

    def flush() -> None:
        if not group:
            return
        first, last = group[0], group[-1]
        lang = first.blockFormat().stringProperty(_CODE_LANG) or None
        code = "\n".join(b.text() for b in group)
        fmt = QTextBlockFormat()
        fmt.setBackground(theme.code_bg)
        fmt.setNonBreakableLines(False)
        fmt.setLeftMargin(8)
        fmt.setRightMargin(8)
        cur = QTextCursor(doc)
        for b in group:
            cur.setPosition(b.position())
            cur.mergeBlockFormat(fmt)
        first_fmt = QTextBlockFormat()
        first_fmt.setTopMargin(4)
        cur.setPosition(first.position())
        cur.mergeBlockFormat(first_fmt)
        mono_fmt = QTextCharFormat()
        mono_fmt.setFontFamilies([theme.mono.family()])
        mono_fmt.setFontPointSize(theme.mono.pointSizeF())
        cur.setPosition(first.position())
        cur.setPosition(last.position() + max(0, last.length() - 1), QTextCursor.MoveMode.KeepAnchor)
        cur.mergeCharFormat(mono_fmt)
        if not any(_already_coloured(b) for b in group):
            highlight_range(doc, first.position(), code, lang, theme.dark)
        blocks.append(CodeBlock(first.blockNumber(), last.blockNumber(), code, lang))
        group.clear()

    while block.isValid():
        if block.blockFormat().hasProperty(_CODE_FENCE):
            group.append(block)
        else:
            flush()
        block = block.next()
    flush()
    return blocks


def code_document(code: str, language: str | None, theme: Theme) -> QTextDocument:
    doc = QTextDocument()
    doc.setDefaultFont(theme.mono)
    doc.setDocumentMargin(6)
    opt = QTextOption()
    opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    doc.setDefaultTextOption(opt)
    doc.setPlainText(code)
    if language:
        highlight_range(doc, 0, code, language, theme.dark)
    return doc


def plain_document(text: str, font: QFont, *, margin: float = 0) -> QTextDocument:
    doc = QTextDocument()
    doc.setDefaultFont(font)
    doc.setDocumentMargin(margin)
    opt = QTextOption()
    opt.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    doc.setDefaultTextOption(opt)
    doc.setPlainText(text)
    return doc


def _pretty_json(text: str) -> tuple[str, str | None]:
    try:
        return json.dumps(json.loads(text), indent=2, ensure_ascii=False), "json"
    except (ValueError, TypeError):
        return text, None


def _clip_output(text: str) -> tuple[str, str | None]:
    note = None
    lines = text.splitlines()
    if len(lines) > MAX_TOOL_LINES:
        note = f"… {len(lines) - MAX_TOOL_LINES} more lines (right-click → Copy to get everything)"
        text = "\n".join(lines[:MAX_TOOL_LINES])
    if len(text) > MAX_TOOL_CHARS:
        note = note or f"… {len(text) - MAX_TOOL_CHARS} more characters (right-click → Copy to get everything)"
        text = text[:MAX_TOOL_CHARS]
    return text, note


# ------------------------------------------------------------------------------------------ layout
@dataclass(slots=True)
class DocPart:
    doc: QTextDocument
    origin: QPointF
    color: QColor
    background: QColor | None = None
    code_blocks: list[CodeBlock] = field(default_factory=list)
    selectable: bool = True

    def rect(self) -> QRectF:
        return QRectF(self.origin, self.doc.size())


@dataclass(slots=True)
class TextLine:
    rect: QRectF
    text: str
    font: QFont
    color: QColor
    align: Qt.AlignmentFlag = Qt.AlignmentFlag.AlignLeft


@dataclass(slots=True)
class RowLayout:
    key: str
    rev: int
    width: int
    height: int
    kind: str
    docs: list[DocPart] = field(default_factory=list)
    lines: list[TextLine] = field(default_factory=list)
    bubble: QRectF | None = None
    bubble_color: QColor | None = None
    card: QRectF | None = None
    header: QRectF | None = None  # click target that toggles expansion
    expanded: bool = False
    status: str | None = None  # tool status mark: in_progress | completed | failed
    status_pos: QPointF | None = None
    image: QImage | None = None
    image_rect: QRectF | None = None
    image_ref: tuple[str, str] | None = None  # (session_id, path) or ("data:<id>", "")
    placeholder_text: str | None = None
    icon: QStyle.StandardPixmap | None = None
    icon_rect: QRectF | None = None
    rule: tuple[QPointF, QPointF] | None = None
    opacity: float = 1.0
    code_buttons: list[tuple[QRectF, str]] = field(default_factory=list)  # (copy icon box, code)
    code_areas: list[QRectF] = field(default_factory=list)  # the block each copy icon belongs to (same order)


def _add_copy(lay: RowLayout, area: QRectF, code: str) -> None:
    """Register a copy icon in the top-right corner of code block ``area`` (row-local coordinates)."""
    box = QRectF(area.right() - COPY_W - COPY_INSET, area.top() + COPY_INSET, COPY_W, COPY_H)
    lay.code_buttons.append((box, code))
    lay.code_areas.append(QRectF(area))


@dataclass(slots=True)
class Hit:
    kind: str  # toggle | copy | link | image | text | none
    payload: Any = None
    doc_index: int = -1


class _LRU(OrderedDict):
    def __init__(self, cap: int) -> None:
        super().__init__()
        self.cap = cap

    def get_touch(self, key: Any) -> Any:
        value = self.get(key)
        if value is not None:
            self.move_to_end(key)
        return value

    def put(self, key: Any, value: Any) -> None:
        self[key] = value
        self.move_to_end(key)
        while len(self) > self.cap:
            self.popitem(last=False)


class RowRenderer:
    """Builds, caches, paints and hit-tests row layouts. GUI thread only."""

    def __init__(self, store: ImageStore | None = None, *, doc_cache: int = 300, layout_cache: int = 400) -> None:
        self.store = store
        self._theme_serial = 0
        self._font: QFont | None = None
        self.theme = Theme.current(0)
        self._docs: _LRU = _LRU(doc_cache)
        self._layouts: _LRU = _LRU(layout_cache)
        self._heights: dict[str, tuple[int, int, int, int]] = {}
        #: image key -> row keys that display it (for invalidation when it arrives)
        self.image_refs: dict[tuple[str, str], set[str]] = {}
        self.copied: tuple[str, str] | None = None  # (row key, code) showing the "copied" check
        #: (row key, index into code_buttons) of the keyboard-focused copy icon, or None.
        self.focus_copy: tuple[str, int] | None = None
        self._glyphs: dict[tuple[str, int, float], QImage] = {}
        self.hover: tuple[str, QPointF] | None = None
        self.builds = 0  # documents built (for tests / perf counters)
        #: Opacity of running status dots; None = breathe with the clock, a float = static (reduced motion).
        self.pulse_fixed: float | None = None
        #: Set whenever a running dot is painted, so the view knows to keep the pulse going.
        self.painted_running = False
        self.overlay = False

    # ------------------------------------------------------------------------------------ theme
    def set_font(self, font: QFont) -> None:
        self._font = QFont(font)
        self.refresh_theme()

    def refresh_theme(self) -> None:
        self._theme_serial += 1
        self.theme = Theme.current(self._theme_serial, self._font)
        self._glyphs.clear()
        self._docs.clear()
        self._layouts.clear()
        self._heights.clear()

    def forget(self, key: str) -> None:
        self._heights.pop(key, None)

    def clear(self) -> None:
        self._docs.clear()
        self._layouts.clear()
        self._heights.clear()
        self.image_refs.clear()

    @property
    def cached_documents(self) -> int:
        return len(self._docs)

    # ------------------------------------------------------------------------------------ sizes
    def cached_height(self, row: Row, width: int) -> int | None:
        hit = self._heights.get(row.key)
        if hit is not None and hit[0] == row.rev and hit[1] == width and hit[2] == self._theme_serial:
            return hit[3]
        lay = self._layouts.get((row.key, row.rev, width, self._theme_serial))
        return lay.height if lay is not None else None

    def seen_at_width(self, row: Row, width: int) -> bool:
        """True when some revision of ``row`` was laid out at ``width`` (it is likely on screen)."""
        hit = self._heights.get(row.key)
        return hit is not None and hit[1] == width and hit[2] == self._theme_serial

    def is_cheap(self, row: Row) -> bool:
        item = row.item
        if isinstance(item, SystemNotice | ImageItem):
            return True
        if isinstance(item, ToolCall | ToolResult | Thinking):
            return not row.expanded
        return False

    def estimate_height(self, row: Row, width: int) -> int:
        t = self.theme
        item = row.item
        if isinstance(item, UserText):
            avail = max(80.0, (width - 2 * MARGIN_X) * 0.78 - 2 * BUBBLE_PAD)
            h = self._estimate_text(item.text, avail) + 2 * BUBBLE_PAD
            if item.attachments:
                h += t.small_h + 4
            return int(h + 2 * PAD_Y)
        if isinstance(item, AssistantText):
            avail = min(MAX_TEXT_WIDTH, width - 2 * MARGIN_X)
            text = item.text or " "
            h = self._estimate_text(text, avail) * 1.15
            h += text.count("![") * (PLACEHOLDER_H + 20) + text.count("```") * 6
            return int(h + 2 * PAD_Y)
        return int(HEADER_H + 2 * PAD_Y + (12 * t.line_h if row.expanded else 0))

    def _estimate_text(self, text: str, avail: float) -> float:
        per_line = max(8, int(avail / max(1.0, self.theme.char_w)))
        lines = 0
        for para in text.split("\n"):
            lines += max(1, math.ceil(len(para) / per_line))
        return lines * self.theme.line_h

    def exact_height(self, row: Row, width: int) -> int:
        return self.layout(row, width).height

    # ------------------------------------------------------------------------------------ layout
    def layout(self, row: Row, width: int) -> RowLayout:
        width = max(160, int(width))
        key = (row.key, row.rev, width, self._theme_serial)
        lay = self._layouts.get_touch(key)
        if lay is None:
            lay = self._build_layout(row, width)
            self._layouts.put(key, lay)
            self._heights[row.key] = (row.rev, width, self._theme_serial, lay.height)
        return lay

    def _doc_cached(self, row: Row, slot: str, build: Callable[[], QTextDocument]) -> QTextDocument:
        key = (row.key, row.rev, self._theme_serial, slot)
        doc = self._docs.get_touch(key)
        if doc is None:
            doc = build()
            self.builds += 1
            self._docs.put(key, doc)
        return doc

    def _ref(self, image_key: tuple[str, str], row_key: str) -> None:
        self.image_refs.setdefault(image_key, set()).add(row_key)

    def _markdown_doc(self, row: Row, text: str) -> tuple[QTextDocument, list[CodeBlock]]:
        item = row.item

        def build() -> QTextDocument:
            doc = ItemDocument(self.store, item.session_id, lambda path: self._ref((item.session_id, path), row.key))
            doc.setDefaultFont(self.theme.font)
            doc.setDocumentMargin(0)
            source = text
            repair = getattr(rendering, "repair_streaming_markdown", None)
            if getattr(item, "streaming", False) and repair is not None:
                source = repair(text)  # close dangling ** / ` / [link]( mid-stream
            rendering.markdown_to_document(source, dark=self.theme.dark, document=doc)
            doc._code_blocks = decorate_code_fences(doc, self.theme)  # type: ignore[attr-defined]
            doc._has_images = "![" in text or "<img" in text  # type: ignore[attr-defined]
            return doc

        doc = self._doc_cached(row, "md", build)
        return doc, getattr(doc, "_code_blocks", [])

    def _fit_images(self, doc: QTextDocument, avail: float) -> None:
        """Constrain inline figures to the available width (keeping aspect)."""
        if not getattr(doc, "_has_images", False):
            return
        block = doc.begin()
        cursor = QTextCursor(doc)
        while block.isValid():
            it = block.begin()
            while not it.atEnd():
                frag = it.fragment()
                fmt = frag.charFormat()
                if frag.isValid() and fmt.isImageFormat():
                    img_fmt = fmt.toImageFormat()
                    res = doc.resource(_IMAGE_RESOURCE, QUrl(img_fmt.name()))
                    if isinstance(res, QImage) and not res.isNull():
                        w, h = float(res.width()), float(res.height())
                    else:
                        w, h = float(PLACEHOLDER_W), 40.0
                    limit_w = min(avail, MAX_FIGURE_W)
                    scale = min(1.0, limit_w / w if w else 1.0, MAX_FIGURE_H / h if h else 1.0)
                    if abs(img_fmt.width() - w * scale) > 0.5:
                        img_fmt.setWidth(w * scale)
                        img_fmt.setHeight(h * scale)
                        cursor.setPosition(frag.position())
                        cursor.setPosition(frag.position() + frag.length(), QTextCursor.MoveMode.KeepAnchor)
                        cursor.setCharFormat(img_fmt)
                it += 1
            block = block.next()

    def _add_code_rects(self, lay: RowLayout, part: DocPart) -> None:
        layout = part.doc.documentLayout()
        for cb in part.code_blocks:
            if cb.table is not None:
                # frameBoundingRect is reported shifted by the cell padding + border and includes the
                # vertical margins; the box actually painted starts that far up-left of the cell text.
                fmt = cb.table.format()
                frame = layout.frameBoundingRect(cb.table)
                cell = layout.blockBoundingRect(cb.table.cellAt(0, 0).firstCursorPosition().block())
                inset = fmt.cellPadding() + fmt.border()
                height = frame.height() - fmt.topMargin() - fmt.bottomMargin()
                left = cell.left() - inset
                right = min(left + frame.width(), part.doc.textWidth() - part.doc.documentMargin())
                rect = QRectF(left, cell.top() - inset, right - left, height).translated(part.origin)
            else:
                first = part.doc.findBlockByNumber(cb.first)
                last = part.doc.findBlockByNumber(cb.last)
                if not first.isValid() or not last.isValid():
                    continue
                rect = layout.blockBoundingRect(first).united(layout.blockBoundingRect(last)).translated(part.origin)
            _add_copy(lay, rect, cb.text)

    def _build_layout(self, row: Row, width: int) -> RowLayout:
        t = self.theme
        item = row.item
        lay = RowLayout(row.key, row.rev, width, 0, type(item).__name__, expanded=row.expanded)
        x0 = float(MARGIN_X)
        avail = float(width - 2 * MARGIN_X)
        y = float(PAD_Y)

        if isinstance(item, UserText):
            max_inner = max(60.0, avail * 0.78 - 2 * BUBBLE_PAD)
            doc = self._doc_cached(row, "user", lambda: plain_document(item.text, t.font))
            doc.setTextWidth(max_inner)
            inner_w = min(max_inner, math.ceil(doc.idealWidth()) + 2)
            doc.setTextWidth(inner_w)
            text_h = doc.size().height()
            att_h = 0.0
            att_text = ""
            if item.attachments:
                att_text = "Attached: " + ", ".join(item.attachments)
                att_w = QFontMetricsF(t.small).horizontalAdvance(att_text)
                inner_w = max(inner_w, min(max_inner, att_w + 2))
                att_h = t.small_h + 4
            bubble_w = inner_w + 2 * BUBBLE_PAD
            bx = x0 + avail - bubble_w
            bubble_h = text_h + att_h + 2 * BUBBLE_PAD
            lay.bubble = QRectF(bx, y, bubble_w, bubble_h)
            lay.bubble_color = t.bubble
            lay.docs.append(DocPart(doc, QPointF(bx + BUBBLE_PAD, y + BUBBLE_PAD), t.text))
            if att_text:
                lay.lines.append(
                    TextLine(
                        QRectF(bx + BUBBLE_PAD, y + BUBBLE_PAD + text_h + 4, inner_w, t.small_h),
                        att_text,
                        t.small,
                        t.muted,
                    )
                )
            lay.opacity = 0.6 if item.pending else 1.0
            y += bubble_h

        elif isinstance(item, AssistantText):
            text_w = min(avail, float(MAX_TEXT_WIDTH))
            if item.text:
                doc, code_blocks = self._markdown_doc(row, item.text)
                self._fit_images(doc, text_w)
                doc.setTextWidth(text_w)
                part = DocPart(doc, QPointF(x0, y), t.text, code_blocks=code_blocks)
                lay.docs.append(part)
                self._add_code_rects(lay, part)
                y += doc.size().height()
            else:
                lay.lines.append(TextLine(QRectF(x0, y, avail, t.line_h), "…", t.font, t.muted))
                y += t.line_h

        elif isinstance(item, Thinking):
            if item.streaming:
                label = "Thinking…"
            elif item.duration_s:
                label = f"Thought for {item.duration_s:g}s"
            else:
                label = "Thinking"
            y = self._header(lay, x0, y, avail, label, None)
            if row.expanded and item.text:
                doc = self._doc_cached(row, "think", lambda: plain_document(item.text, t.font))
                doc.setTextWidth(min(avail, MAX_TEXT_WIDTH) - INDENT)
                lay.docs.append(DocPart(doc, QPointF(x0 + INDENT, y + 2), t.muted))
                h = doc.size().height()
                lay.rule = (QPointF(x0 + 6, y + 2), QPointF(x0 + 6, y + 2 + h))
                y += h + 4

        elif isinstance(item, ToolCall):
            label = item.title or item.name or "Tool"
            suffix = {"in_progress": "  running…", "failed": "  failed"}.get(item.status, "")
            if item.title and item.name:
                suffix = f"  · {item.name}{suffix}"
            y = self._header(lay, x0, y, avail, label, suffix, status=item.status)
            if row.expanded:
                y = self._tool_body(row, lay, x0 + INDENT, y, avail - INDENT, item.arguments, row.result)

        elif isinstance(item, ToolResult):
            label = "Tool error" if item.is_error else "Tool output"
            y = self._header(lay, x0, y, avail, label, None, status="failed" if item.is_error else "completed")
            if row.expanded:
                y = self._tool_body(row, lay, x0 + INDENT, y, avail - INDENT, None, item)

        elif isinstance(item, ImageItem):
            if item.data is not None:
                image_key = (f"data:{item.id}", "")
                image = self.store.get_inline(item.id, item.data, item.mime) if self.store else None
                failed = None
            else:
                image_key = (item.session_id, item.path or "")
                image = self.store.get(item.session_id, item.path or "") if self.store and item.path else None
                failed = self.store.failed(item.session_id, item.path or "") if self.store else "no image store"
            self._ref(image_key, row.key)
            lay.image_ref = image_key
            if image is not None and not image.isNull():
                limit_w = min(avail, float(MAX_FIGURE_W))
                scale = min(1.0, limit_w / image.width(), MAX_FIGURE_H / image.height())
                w, h = image.width() * scale, image.height() * scale
                lay.image = image
                lay.image_rect = QRectF(x0, y, w, h)
            else:
                lay.image_rect = QRectF(x0, y, min(avail, PLACEHOLDER_W), PLACEHOLDER_H)
                lay.placeholder_text = (
                    f"Figure unavailable: {failed}" if failed else f"Loading {item.path or 'figure'}…"
                )
            y += lay.image_rect.height()
            if item.caption:
                fm = QFontMetricsF(t.small)
                rect = fm.boundingRect(
                    QRectF(x0, 0, min(avail, MAX_FIGURE_W), 10_000), int(Qt.TextFlag.TextWordWrap), item.caption
                )
                lay.lines.append(
                    TextLine(QRectF(x0, y + 4, min(avail, MAX_FIGURE_W), rect.height()), item.caption, t.small, t.muted)
                )
                y += rect.height() + 4

        elif isinstance(item, SystemNotice):
            fm = QFontMetricsF(t.small)
            text_w = min(avail - 24, fm.horizontalAdvance(item.text) + 2)
            rect = fm.boundingRect(QRectF(0, 0, text_w, 10_000), int(Qt.TextFlag.TextWordWrap), item.text)
            total_w = 18 + rect.width()
            left = x0 + (avail - total_w) / 2
            color = {"error": t.error, "warning": t.warning}.get(item.level, t.muted)
            lay.icon = {
                "error": QStyle.StandardPixmap.SP_MessageBoxCritical,
                "warning": QStyle.StandardPixmap.SP_MessageBoxWarning,
            }.get(item.level, QStyle.StandardPixmap.SP_MessageBoxInformation)
            lay.icon_rect = QRectF(left, y + 1, 14, 14)
            lay.lines.append(TextLine(QRectF(left + 18, y, rect.width() + 1, rect.height()), item.text, t.small, color))
            y += max(16.0, rect.height())

        lay.height = int(math.ceil(y + PAD_Y))
        return lay

    def _header(
        self,
        lay: RowLayout,
        x: float,
        y: float,
        avail: float,
        label: str,
        suffix: str | None,
        *,
        status: str | None = None,
    ) -> float:
        t = self.theme
        lay.header = QRectF(x - 4, y, min(avail, MAX_TEXT_WIDTH) + 4, HEADER_H)
        text_x = x + 16
        if status is not None:
            lay.status = status
            lay.status_pos = QPointF(text_x + 5, y + HEADER_H / 2)
            text_x += 16
        fm = QFontMetricsF(t.font)
        label_w = min(fm.horizontalAdvance(label) + 2, avail - (text_x - x))
        lay.lines.append(
            TextLine(QRectF(text_x, y, label_w, HEADER_H), label, t.font, t.text, Qt.AlignmentFlag.AlignVCenter)
        )
        if suffix:
            sx = text_x + label_w + 2
            color = t.error if "failed" in suffix else t.muted
            lay.lines.append(
                TextLine(
                    QRectF(sx, y, max(0.0, x + avail - sx), HEADER_H),
                    suffix,
                    t.small,
                    color,
                    Qt.AlignmentFlag.AlignVCenter,
                )
            )
        return y + HEADER_H

    def _tool_body(
        self,
        row: Row,
        lay: RowLayout,
        x: float,
        y: float,
        avail: float,
        arguments: str | None,
        result: ToolResult | None,
    ) -> float:
        t = self.theme
        width = min(avail, float(MAX_TEXT_WIDTH))
        if arguments:
            lay.lines.append(TextLine(QRectF(x, y + 2, width, t.small_h), "Input", t.small, t.muted))
            y += t.small_h + 4
            pretty, lang = _pretty_json(arguments)
            doc = self._doc_cached(row, "args", lambda: code_document(pretty, lang, t))
            doc.setTextWidth(width)
            part = DocPart(
                doc, QPointF(x, y), t.text, background=t.code_bg, code_blocks=[CodeBlock(0, 0, pretty, lang)]
            )
            lay.docs.append(part)
            _add_copy(lay, part.rect(), arguments)
            y += doc.size().height() + 6
        if result is not None:
            label = "Error" if result.is_error else "Output"
            lay.lines.append(
                TextLine(QRectF(x, y + 2, width, t.small_h), label, t.small, t.error if result.is_error else t.muted)
            )
            y += t.small_h + 4
            clipped, note = _clip_output(result.output or "(no output)")
            doc = self._doc_cached(row, "out", lambda: code_document(clipped, None, t))
            doc.setTextWidth(width)
            out_part = DocPart(doc, QPointF(x, y), t.error if result.is_error else t.text, background=t.code_bg)
            lay.docs.append(out_part)
            _add_copy(lay, out_part.rect(), result.output)
            y += doc.size().height() + 4
            if note:
                lay.lines.append(TextLine(QRectF(x, y, width, t.small_h), note, t.small, t.muted))
                y += t.small_h + 2
        elif isinstance(row.item, ToolCall) and row.item.status == "in_progress":
            lay.lines.append(TextLine(QRectF(x, y + 2, width, t.small_h), "Waiting for output…", t.small, t.muted))
            y += t.small_h + 4
        return y

    # ------------------------------------------------------------------------------------ paint
    def paint(
        self, painter: QPainter, rect: QRectF, lay: RowLayout, *, hovered: bool, hover_pos: QPointF | None
    ) -> None:
        t = self.theme
        ink = muted_color(dark=False) if self.overlay else None
        painter.save()
        painter.translate(rect.topLeft())
        painter.setClipRect(QRectF(0, 0, rect.width(), rect.height()))
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if lay.opacity < 1.0:
            painter.setOpacity(lay.opacity)
        if lay.bubble is not None and not self.overlay:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(lay.bubble_color or t.bubble)
            painter.drawRoundedRect(lay.bubble, SHAPE.radius_bubble, SHAPE.radius_bubble)
        if lay.card is not None and not self.overlay:
            painter.setPen(QPen(t.border, SHAPE.border_rest))
            painter.setBrush(t.code_bg)
            painter.drawRoundedRect(lay.card.adjusted(0.5, 0.5, -0.5, -0.5), SHAPE.radius_button, SHAPE.radius_button)
        if lay.header is not None:
            if hovered and hover_pos is not None and lay.header.contains(hover_pos):
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(t.code_bg)
                painter.drawRoundedRect(lay.header, SHAPE.radius_block, SHAPE.radius_block)
            self._chevron(painter, QPointF(lay.header.left() + 12, lay.header.center().y()), lay.expanded)
        if lay.status and lay.status_pos is not None:
            self._status_mark(painter, lay.status_pos, lay.status)
        if lay.rule is not None:
            painter.setPen(QPen(t.border, 2))
            painter.drawLine(*lay.rule)
        for part in lay.docs:
            if part.background is not None and not self.overlay:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(part.background)
                painter.drawRoundedRect(part.rect(), SHAPE.radius_block, SHAPE.radius_block)
            painter.save()
            painter.translate(part.origin)
            ctx = QAbstractTextDocumentLayout.PaintContext()
            pal = QPalette(t.palette)
            pal.setColor(QPalette.ColorRole.Text, part.color if ink is None else ink)
            ctx.palette = pal
            ctx.clip = QRectF(QPointF(0, 0), part.doc.size())
            part.doc.documentLayout().draw(painter, ctx)
            painter.restore()
        for line in lay.lines:
            painter.setFont(line.font)
            painter.setPen(line.color if ink is None else ink)
            flags = int(line.align) | int(Qt.TextFlag.TextWordWrap)
            if line.align == Qt.AlignmentFlag.AlignVCenter:
                elided = painter.fontMetrics().elidedText(
                    line.text, Qt.TextElideMode.ElideRight, int(line.rect.width())
                )
                painter.drawText(line.rect, int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft), elided)
            else:
                painter.drawText(line.rect, flags, line.text)
        if lay.icon is not None and lay.icon_rect is not None:
            icon = QApplication.style().standardIcon(lay.icon)
            icon.paint(painter, lay.icon_rect.toRect())
        if lay.image_rect is not None:
            if lay.image is not None:
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                if self.overlay:
                    painter.setOpacity(painter.opacity() * OVERLAY_IMAGE_OPACITY)
                    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Multiply)
                painter.drawImage(lay.image_rect, lay.image)
                if hovered:
                    painter.setPen(QPen(t.border, SHAPE.border_rest))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawRect(lay.image_rect)
            else:
                painter.setPen(QPen(t.border, SHAPE.border_rest))  # a solid hairline: calm at rest
                painter.setBrush(t.code_bg)
                painter.drawRoundedRect(lay.image_rect, SHAPE.radius_block, SHAPE.radius_block)
                painter.setFont(t.small)
                painter.setPen(t.muted)
                painter.drawText(
                    lay.image_rect.adjusted(8, 8, -8, -8),
                    int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap),
                    lay.placeholder_text or "",
                )
        self._paint_copy_icons(painter, lay, hover_pos if hovered else None)
        painter.restore()

    # ------------------------------------------------------------------------------------ copy icon
    def copy_icon_state(self, lay: RowLayout, i: int, hover_pos: QPointF | None) -> str:
        """``hidden`` | ``shown`` | ``hot`` (pointer on it) | ``focused`` (keyboard) | ``copied``."""
        rect, code = lay.code_buttons[i]
        if self.copied is not None and self.copied == (lay.key, code):
            return "copied"
        if self.focus_copy == (lay.key, i):
            return "focused"
        if hover_pos is None:
            return "hidden"
        if rect.contains(hover_pos):
            return "hot"
        area = lay.code_areas[i] if i < len(lay.code_areas) else rect
        return "shown" if area.contains(hover_pos) else "hidden"

    def _glyph(self, name: str, color: QColor, dpr: float) -> QImage:
        key = (name, color.rgba(), dpr)
        img = self._glyphs.get(key)
        if img is None:
            from scigent.platforms.qt.chrome import render_glyph

            img = render_glyph(name, COPY_GLYPH, color, dpr=dpr)
            if len(self._glyphs) > 32:
                self._glyphs.clear()
            self._glyphs[key] = img
        return img

    def _paint_copy_icons(self, painter: QPainter, lay: RowLayout, hover_pos: QPointF | None) -> None:
        if not lay.code_buttons:
            return
        t = self.theme
        device = painter.device()
        dpr = float(device.devicePixelRatioF()) if device is not None else 1.0
        for i, (rect, _code) in enumerate(lay.code_buttons):
            state = self.copy_icon_state(lay, i, hover_pos)
            if state == "hidden":
                continue
            if state in ("hot", "focused"):  # borderless at rest; a soft fill only under the pointer / focus
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(t.bubble)
                painter.drawRoundedRect(rect, SHAPE.radius_badge, SHAPE.radius_badge)
            if state == "focused":
                painter.setPen(QPen(t.link, SHAPE.focus_ring))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), SHAPE.radius_badge, SHAPE.radius_badge)
            if state == "copied":
                name, color = "check", t.ok
            else:
                name, color = "copy", (t.text if state in ("hot", "focused") else t.muted)
            glyph = self._glyph(name, color, dpr)
            g = QRectF(0, 0, COPY_GLYPH, COPY_GLYPH)
            g.moveCenter(rect.center())
            painter.drawImage(g, glyph)

    def _chevron(self, painter: QPainter, c: QPointF, expanded: bool) -> None:
        path = QPainterPath()
        if expanded:
            path.moveTo(c.x() - 4, c.y() - 2)
            path.lineTo(c.x() + 4, c.y() - 2)
            path.lineTo(c.x(), c.y() + 3)
        else:
            path.moveTo(c.x() - 2, c.y() - 4)
            path.lineTo(c.x() + 3, c.y())
            path.lineTo(c.x() - 2, c.y() + 4)
        path.closeSubpath()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.theme.muted)
        painter.drawPath(path)

    def pulse_opacity(self, now: float | None = None) -> float:
        """Opacity of a running status dot at ``now`` (monotonic s): a slow cosine breath."""
        if self.pulse_fixed is not None:
            return self.pulse_fixed
        phase = ((time.monotonic() if now is None else now) % PULSE_PERIOD_S) / PULSE_PERIOD_S
        return PULSE_MIN + (1.0 - PULSE_MIN) * (0.5 - 0.5 * math.cos(2 * math.pi * phase))

    @staticmethod
    def status_dot_rect(c: QPointF) -> QRectF:
        """The padded box a status dot centred on ``c`` paints into: the pulse's repaint rect."""
        r = STATUS_DOT_R + 2
        return QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r)

    def status_dot_color(self, status: str) -> QColor:
        """Green done, red failed, gray otherwise (a running dot is gray too; it pulses instead)."""
        return status_color("stopped" if status == "in_progress" else status, dark=self.theme.dark)

    def _status_mark(self, painter: QPainter, c: QPointF, status: str) -> None:
        painter.save()
        if status == "in_progress":
            painter.setOpacity(painter.opacity() * self.pulse_opacity())
            self.painted_running = True
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self.status_dot_color(status))
        painter.drawEllipse(c, STATUS_DOT_R, STATUS_DOT_R)
        painter.restore()

    # ------------------------------------------------------------------------------------ hit test
    def hit_test(self, lay: RowLayout, pos: QPointF) -> Hit:
        for rect, code in lay.code_buttons:
            if rect.contains(pos):
                return Hit("copy", code)
        if lay.header is not None and lay.header.contains(pos):
            return Hit("toggle")
        if lay.image_rect is not None and lay.image_rect.contains(pos):
            return Hit("image", lay.image_ref)
        for i, part in enumerate(lay.docs):
            rect = part.rect()
            if not rect.contains(pos):
                continue
            local = pos - part.origin
            dl = part.doc.documentLayout()
            href = dl.anchorAt(local)
            if href:
                return Hit("link", href, i)
            cpos = dl.hitTest(local, Qt.HitTestAccuracy.ExactHit)
            if cpos >= 0 and isinstance(part.doc, ItemDocument):
                name = _image_name_at(part.doc, cpos)
                if name:
                    return Hit("image", (part.doc._session_id, name), i)  # noqa: SLF001
            return Hit("text", None, i)
        return Hit("none")


def _image_name_at(doc: QTextDocument, pos: int) -> str | None:
    block = doc.findBlock(pos)
    it = block.begin()
    while not it.atEnd():
        frag = it.fragment()
        if frag.isValid() and frag.position() <= pos < frag.position() + frag.length():
            fmt = frag.charFormat()
            if fmt.isImageFormat():
                return fmt.toImageFormat().name().removeprefix("./")
            return None
        it += 1
    return None


def doc_size(doc: QTextDocument) -> QSizeF:
    return doc.size()

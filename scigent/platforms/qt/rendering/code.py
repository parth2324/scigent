"""Pygments-driven code highlighting: inline-styled HTML for QTextDocument, and an incremental
``QSyntaxHighlighter`` for ``QPlainTextEdit`` / ``QTextEdit`` (code viewer, source editors).

Incremental strategy (``PygmentsHighlighter``)
-----------------------------------------------
For ``RegexLexer`` lexers (almost all of Pygments) the highlighter runs its own copy of Pygments'
state-machine loop so it can observe the lexer's *state stack* at every line start. A block's Qt
``userState`` is the interned id of the stack at the start of the next line, so ``QSyntaxHighlighter``'s
own propagation ("re-highlight the next block while the end state keeps changing") gives true
incremental re-highlighting: typing inside a function re-lexes one line; opening a triple-quoted
string re-lexes until the state converges again.

Lexing always starts at a *clean* line start (a line whose start coincides with a token boundary) and
runs over the remaining document text, so multi-line regexes (``/* … */`` written as one pattern)
still match. Lines that start in the middle of a token get a deterministic *continuation* state id;
their spans come from the run that covered them (cached per block, validated by block text + entry
state). If a re-lex changes the spans of earlier blocks (e.g. deleting a closing ``*/``), those blocks
are re-highlighted on the next event-loop turn. Lexers we cannot drive (non-``RegexLexer``s, and
``RegexLexer``s that override ``get_tokens_unprocessed`` such as C/C++) fall back to lexing the whole
document once per revision; blocks whose spans changed are re-highlighted on the next turn.
"""

from __future__ import annotations

import bisect
import functools
import html
import re
import threading
from collections import OrderedDict
from collections.abc import Iterator

from PySide6.QtCore import QTimer
from PySide6.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QSyntaxHighlighter,
    QTextCharFormat,
    QTextDocument,
)

from .theme import current_theme

try:  # Pygments is a hard dependency of the qt extra (and of rich); degrade to plain text without it.
    from pygments.lexer import ExtendedRegexLexer, RegexLexer
    from pygments.lexers import (
        TextLexer,
        get_lexer_by_name,
        get_lexer_for_filename,
        guess_lexer,
    )
    from pygments.styles import get_style_by_name
    from pygments.token import Error, _TokenType
    from pygments.util import ClassNotFound

    HAVE_PYGMENTS = True
except ImportError:  # pragma: no cover
    HAVE_PYGMENTS = False

__all__ = [
    "HAVE_PYGMENTS",
    "PygmentsHighlighter",
    "clear_code_caches",
    "code_char_spans",
    "lex_code_spans",
    "pygments_style_name",
    "highlight_code",
    "highlight_inner_html",
    "lexer_for",
]

#: ``guess_lexer`` runs every lexer's analyser (tens of ms); only worth it for short snippets.
GUESS_MAX_CHARS = 4000

_LEXER_LOCK = threading.Lock()


# ----------------------------------------------------------------------------------------- lexers
_ALIASES = {
    "py": "python",
    "py3": "python",
    "sh": "bash",
    "shell": "bash",
    "zsh": "bash",
    "console": "console",
    "js": "javascript",
    "ts": "typescript",
    "jsx": "jsx",
    "tsx": "tsx",
    "yml": "yaml",
    "md": "markdown",
    "r": "r",
    "rscript": "r",
    "ipython": "python",
    "jsonl": "json",
    "text": "text",
    "txt": "text",
    "plain": "text",
    "plaintext": "text",
}


@functools.lru_cache(maxsize=256)
def _lexer_class_by_name(name: str):
    try:
        return type(get_lexer_by_name(name))
    except ClassNotFound:
        return None


def lexer_for(language: str | None = None, *, filename: str | None = None, code: str | None = None):
    """A fresh Pygments lexer for a fence language / file name; guesses from short ``code``; else text.

    Never raises. Lexers are configured not to strip leading/trailing newlines (offsets must match
    the source exactly).
    """
    if not HAVE_PYGMENTS:  # pragma: no cover
        return None
    opts = {"stripnl": False, "stripall": False, "ensurenl": False}
    cls = None
    if language:
        lang = language.strip().lower().split()[0] if language.strip() else ""
        lang = lang.lstrip(".{").rstrip("}")
        lang = _ALIASES.get(lang, lang)
        if lang:
            cls = _lexer_class_by_name(lang)
    if cls is None and filename:
        try:
            return get_lexer_for_filename(filename, **opts)
        except ClassNotFound:
            pass
    if cls is None and code is not None and language is None and len(code) <= GUESS_MAX_CHARS and code.strip():
        try:
            guessed = guess_lexer(code)
            cls = type(guessed)
        except ClassNotFound:
            cls = None
    if cls is None:
        cls = TextLexer
    return cls(**opts)


# ------------------------------------------------------------------------------------ html output
@functools.lru_cache(maxsize=4096)
def _css_for(style_name: str, ttype) -> str:
    style = get_style_by_name(style_name)
    s = style.style_for_token(ttype)
    parts = []
    if s["color"]:
        parts.append(f"color:#{s['color']}")
    if s["bgcolor"]:
        parts.append(f"background-color:#{s['bgcolor']}")
    if s["bold"]:
        parts.append("font-weight:600")
    if s["italic"]:
        parts.append("font-style:italic")
    if s["underline"]:
        parts.append("text-decoration:underline")
    return ";".join(parts)


@functools.lru_cache(maxsize=512)
def _highlight_inner_cached(code: str, language: str | None, style_name: str) -> str:
    lexer = lexer_for(language, code=code if language is None else None)
    if lexer is None or isinstance(lexer, TextLexer):
        return html.escape(code, quote=False)
    out: list[str] = []
    # Merge consecutive tokens with identical styles (fewer spans → faster QTextDocument import).
    cur_css: str | None = None
    buf: list[str] = []
    with _LEXER_LOCK:  # some lexers keep per-instance state; a fresh instance is used, but be safe
        tokens = list(lexer.get_tokens(code))
    for ttype, value in tokens:
        css = _css_for(style_name, ttype)
        if css != cur_css:
            if buf:
                text = html.escape("".join(buf), quote=False)
                out.append(f'<span style="{cur_css}">{text}</span>' if cur_css else text)
                buf = []
            cur_css = css
        buf.append(value)
    if buf:
        text = html.escape("".join(buf), quote=False)
        out.append(f'<span style="{cur_css}">{text}</span>' if cur_css else text)
    return "".join(out)


_SPAN_CACHE: OrderedDict[tuple[str, str, str], tuple[tuple[int, int, object], ...]] = OrderedDict()
_SPAN_CACHE_MAX = 512
_SPAN_CACHE_LOCK = threading.Lock()


def _lex_spans(code: str, language: str, style_name: str) -> tuple[tuple[int, int, object], ...]:
    """``(start, length, token type)`` for every styled run of ``code`` (same-style tokens merged)."""
    lexer = lexer_for(language)
    if lexer is None or isinstance(lexer, TextLexer):
        return ()
    with _LEXER_LOCK:
        tokens = list(lexer.get_tokens_unprocessed(code))
    spans: list[tuple[int, int, object]] = []
    cur_css = ""
    cur_start = cur_end = 0
    cur_type = None
    for pos, ttype, value in tokens:
        if not value:
            continue
        css = _css_for(style_name, ttype)
        if css == cur_css and pos == cur_end:
            cur_end = pos + len(value)
            continue
        if cur_css:
            spans.append((cur_start, cur_end - cur_start, cur_type))
        cur_css, cur_start, cur_end, cur_type = css, pos, pos + len(value), ttype
    if cur_css:
        spans.append((cur_start, cur_end - cur_start, cur_type))
    return tuple(spans)


def _code_spans(code: str, language: str, style_name: str, *, lex: bool = True):
    """Memoised :func:`_lex_spans`; with ``lex=False`` returns ``None`` on a cache miss. Any thread."""
    key = (code, language, style_name)
    with _SPAN_CACHE_LOCK:
        hit = _SPAN_CACHE.get(key)
        if hit is not None:
            _SPAN_CACHE.move_to_end(key)
            return hit
    if not lex:
        return None
    spans = _lex_spans(code, language, style_name)
    with _SPAN_CACHE_LOCK:
        _SPAN_CACHE[key] = spans
        if len(_SPAN_CACHE) > _SPAN_CACHE_MAX:
            _SPAN_CACHE.popitem(last=False)
    return spans


def pygments_style_name(dark: bool | None = None) -> str:
    return current_theme(dark).pygments_style


def lex_code_spans(code: str, language: str, style_name: str) -> None:
    """Warm the span cache for ``code`` (worker threads: the deferred-highlighting path)."""
    if HAVE_PYGMENTS and language:
        _code_spans(code, language, style_name)


@functools.lru_cache(maxsize=1024)
def _char_format_cached(style_name: str, ttype) -> QTextCharFormat:
    return _char_format_for(style_name, ttype)


def code_char_spans(
    code: str, language: str | None, *, dark: bool | None = None, lex: bool = True
) -> list[tuple[int, int, QTextCharFormat]] | None:
    """``(start, length, QTextCharFormat)`` runs highlighting ``code`` — for applying with a cursor.

    Applying formats to an already-imported plain-text code box is much cheaper than importing
    hundreds of inline-styled ``<span>``s through ``setHtml`` (Qt parses every ``style`` attribute).
    ``language`` empty/``None`` → ``[]`` (no guessing). ``lex=False`` → ``None`` unless the spans
    are already memoised (lets a caller defer the lexing to a worker). GUI thread.
    """
    if not HAVE_PYGMENTS or not language:
        return []
    style = current_theme(dark).pygments_style
    spans = _code_spans(code, language, style, lex=lex)
    if spans is None:
        return None
    return [(s, n, _char_format_cached(style, t)) for s, n, t in spans]


def highlight_inner_html(code: str, language: str | None, *, dark: bool | None = None) -> str:
    """Highlighted, HTML-escaped ``code`` as inline-styled ``<span>``s (no ``<pre>`` wrapper).

    ``language=None`` → no guessing here (fences without a language are plain); use
    :func:`highlight_code` for guessing. Cached per (code, language, scheme).
    """
    if not HAVE_PYGMENTS:  # pragma: no cover
        return html.escape(code, quote=False)
    theme = current_theme(dark)
    return _highlight_inner_cached(code, language or "text", theme.pygments_style)


def highlight_code(code: str, language: str | None = None, *, dark: bool | None = None) -> str:
    """Syntax-highlight ``code`` → an HTML fragment (``<pre>`` with inline styles) for QTextDocument.

    ``language`` is a fence info string / Pygments alias; ``None`` guesses for short snippets.
    Safe on any thread once a QGuiApplication exists.
    """
    theme = current_theme(dark)
    if HAVE_PYGMENTS:
        inner = _highlight_inner_cached(code, language, theme.pygments_style)
    else:  # pragma: no cover
        inner = html.escape(code, quote=False)
    family = html.escape(theme.mono_family)
    return (
        f"<pre style=\"font-family:'{family}'; color:{theme.text}; background-color:{theme.code_bg}; "
        f'margin-top:0px; margin-bottom:0px">{inner}</pre>'
    )


# ------------------------------------------------------------------------- QSyntaxHighlighter
def _char_format_for(style_name: str, ttype, base_point_size: float | None = None) -> QTextCharFormat:
    style = get_style_by_name(style_name)
    s = style.style_for_token(ttype)
    fmt = QTextCharFormat()
    if s["color"]:
        fmt.setForeground(QColor("#" + s["color"]))
    if s["bgcolor"]:
        fmt.setBackground(QColor("#" + s["bgcolor"]))
    if s["bold"]:
        fmt.setFontWeight(QFont.Weight.DemiBold)
    if s["italic"]:
        fmt.setFontItalic(True)
    if s["underline"]:
        fmt.setFontUnderline(True)
    return fmt


class _BlockEntry:
    __slots__ = ("text", "entry", "exit", "spans")

    def __init__(self, text: str, entry: int, exit_: int, spans: list) -> None:
        self.text = text
        self.entry = entry
        self.exit = exit_
        self.spans = spans


_NL = re.compile(r"\n")
NEWLINE = "\n"


class PygmentsHighlighter(QSyntaxHighlighter):
    """Incremental Pygments highlighter for a ``QTextDocument`` (see module docstring).

    ``language`` / ``filename`` choose the lexer (``set_language`` switches later). ``dark=None``
    follows the application scheme live. Documents larger than ``max_chars`` are left plain (a
    multi-megabyte file would block the GUI thread on the first full pass).
    """

    def __init__(
        self,
        document: QTextDocument | None = None,
        *,
        language: str | None = None,
        filename: str | None = None,
        dark: bool | None = None,
        max_chars: int = 1_000_000,
    ) -> None:
        # Initialise our state BEFORE the base class attaches the document (that triggers highlighting).
        self._dark_override = dark
        self._max_chars = max_chars
        self._formats: dict = {}
        self._state_ids: dict[object, int] = {}
        self._states: list[object] = []
        self._cache: dict[int, _BlockEntry] = {}
        self._text_rev = -1
        self._text = ""
        self._whole: tuple[int, dict[int, list], int] | None = None
        self._pending_rehighlight: set[int] = set()
        self._enabled = True
        self._lexer = lexer_for(language, filename=filename)
        self._style_name = current_theme(dark).pygments_style
        super().__init__(document)
        self._rehighlight_timer = QTimer(self)
        self._rehighlight_timer.setSingleShot(True)
        self._rehighlight_timer.setInterval(0)
        self._rehighlight_timer.timeout.connect(self._flush_pending)
        if dark is None and QGuiApplication.instance() is not None:
            QGuiApplication.styleHints().colorSchemeChanged.connect(self._on_scheme_changed)

    # -------------------------------------------------------------------------------- public API
    @property
    def lexer_name(self) -> str:
        return self._lexer.name if self._lexer is not None else "Text"

    def set_language(self, language: str | None = None, *, filename: str | None = None) -> None:
        self._lexer = lexer_for(language, filename=filename)
        self._reset_caches()
        self.rehighlight()

    def set_dark(self, dark: bool | None) -> None:
        self._dark_override = dark
        self._apply_scheme()

    def _on_scheme_changed(self, *_args) -> None:
        if self._dark_override is None:
            self._apply_scheme()

    def _apply_scheme(self) -> None:
        style = current_theme(self._dark_override).pygments_style
        if style != self._style_name:
            self._style_name = style
            self._formats.clear()
            self._cache.clear()  # cached spans hold the old scheme's formats
            self._whole = None
            self.rehighlight()

    def _reset_caches(self) -> None:
        self._cache.clear()
        self._whole = None
        self._state_ids.clear()
        self._states.clear()

    # ------------------------------------------------------------------------------- internals
    def _fmt(self, ttype) -> QTextCharFormat | None:
        fmt = self._formats.get(ttype)
        if fmt is None:
            fmt = _char_format_for(self._style_name, ttype)
            if not fmt.properties():
                fmt = False  # no styling → skip setFormat
            self._formats[ttype] = fmt
        return fmt or None

    def _state_id(self, key: object) -> int:
        sid = self._state_ids.get(key)
        if sid is None:
            sid = len(self._states)
            self._state_ids[key] = sid
            self._states.append(key)
        return sid

    def _doc_text(self) -> str:
        doc = self.document()
        rev = doc.revision()
        if rev != self._text_rev:
            self._text = doc.toPlainText()
            self._text_rev = rev
        return self._text

    def _plain(self) -> bool:
        lex = self._lexer
        return lex is None or not HAVE_PYGMENTS or isinstance(lex, TextLexer) or not self._enabled

    def highlightBlock(self, text: str) -> None:  # noqa: N802 - Qt override
        doc = self.document()
        if doc is None or self._plain():
            return
        if doc.characterCount() > self._max_chars:
            return
        block = self.currentBlock()
        n = block.blockNumber()
        lexer = self._lexer
        incremental = (
            isinstance(lexer, RegexLexer)
            and not isinstance(lexer, ExtendedRegexLexer)
            and type(lexer).get_tokens_unprocessed is RegexLexer.get_tokens_unprocessed
        )
        if not incremental:
            self._highlight_whole(n)
            return
        prev = self.previousBlockState()
        if n == 0 or prev < 0:
            prev = self._state_id(("root",))
        entry = self._cache.get(n)
        if entry is None or entry.text != text or entry.entry != prev:
            self._relex_from(block, n)
            entry = self._cache.get(n)
        if entry is None:  # pragma: no cover - defensive
            return
        for start, length, fmt in entry.spans:
            self.setFormat(start, length, fmt)
        self.setCurrentBlockState(entry.exit)

    def _clean_start(self, block):
        """Walk back to a block whose start state is a real lexer stack; returns (block, stack)."""
        b = block
        while b.blockNumber() > 0:
            prev_state = b.previous().userState()
            key = self._states[prev_state] if 0 <= prev_state < len(self._states) else None
            if isinstance(key, tuple) and key and key[0] != "~":
                return b, key
            b = b.previous()
        return b, ("root",)

    def _relex_from(self, block, n: int) -> None:
        """Lex from the nearest clean line start at/before block ``n`` to the first clean line start after it."""
        start_block, stack = self._clean_start(block)
        text = self._doc_text()
        end_text = len(text)
        sb = start_block.blockNumber()
        lexer = self._lexer
        tokendefs = lexer._tokens
        statestack = list(stack)
        statetokens = tokendefs[statestack[-1]]
        pos = start_block.position()
        tokens: list[tuple[int, int, object]] = []
        line_starts = [pos]
        states = [self._state_id(tuple(stack))]
        nl = text.find(NEWLINE, pos)
        next_ls = nl + 1 if nl >= 0 else -1
        stopped = False
        fmt_for = self._fmt

        def add(tpos: int, ttype, value: str) -> None:
            if value:
                fmt = fmt_for(ttype)
                if fmt is not None:
                    tokens.append((tpos, len(value), fmt))

        while True:
            token_start = pos
            token_is_ws = False
            prev_stack = tuple(statestack)
            for rexmatch, action, new_state in statetokens:
                m = rexmatch(text, pos)
                if m:
                    value = m.group()
                    if action is not None:
                        if type(action) is _TokenType:
                            add(pos, action, value)
                        else:
                            for tpos, ttype, tvalue in action(lexer, m):
                                add(tpos, ttype, tvalue)
                    token_is_ws = not value.strip()
                    pos = m.end()
                    if new_state is not None:
                        if isinstance(new_state, tuple):
                            for state in new_state:
                                if state == "#pop":
                                    if len(statestack) > 1:
                                        statestack.pop()
                                elif state == "#push":
                                    statestack.append(statestack[-1])
                                else:
                                    statestack.append(state)
                        elif isinstance(new_state, int):
                            if abs(new_state) >= len(statestack):
                                del statestack[1:]
                            else:
                                del statestack[new_state:]
                        elif new_state == "#push":
                            statestack.append(statestack[-1])
                        statetokens = tokendefs[statestack[-1]]
                    break
            else:
                if pos >= end_text:
                    break
                if text[pos] == NEWLINE:
                    statestack = ["root"]
                    statetokens = tokendefs["root"]
                    token_is_ws = True
                else:
                    add(pos, Error, text[pos])
                pos += 1
            # record every line start this step crossed or reached
            while next_ls >= 0 and next_ls <= pos:
                clean = next_ls == pos or token_is_ws
                if clean:
                    sid = self._state_id(tuple(statestack))
                else:
                    sid = self._state_id(("~", prev_stack, hash(text[token_start:next_ls])))
                line_starts.append(next_ls)
                states.append(sid)
                nl = text.find(NEWLINE, next_ls)
                next_ls = nl + 1 if nl >= 0 else -1
                if clean and sb + len(line_starts) - 1 > n:
                    stopped = True
                    break
            if stopped or pos >= end_text:
                break
        if not stopped:
            states.append(self._state_id(tuple(statestack)))
            n_blocks = len(line_starts)
        else:
            n_blocks = len(line_starts) - 1
        # line end (exclusive, without the newline) per block
        ends = [line_starts[i + 1] - 1 if i + 1 < len(line_starts) else end_text for i in range(n_blocks)]
        if n_blocks and not stopped:
            nl = text.find(NEWLINE, line_starts[n_blocks - 1])
            ends[-1] = end_text if nl < 0 else nl
        per_block: list[list] = [[] for _ in range(n_blocks)]
        for tpos, length, fmt in tokens:
            s, e = tpos, tpos + length
            i = bisect.bisect_right(line_starts, s, 0, n_blocks) - 1
            while s < e and 0 <= i < n_blocks:
                seg_end = min(e, ends[i])
                if seg_end > s:
                    per_block[i].append((s - line_starts[i], seg_end - s, fmt))
                i += 1
                if i < n_blocks:
                    s = max(s, line_starts[i])
        for i in range(n_blocks):
            bn = sb + i
            entry = _BlockEntry(text[line_starts[i] : ends[i]], states[i], states[i + 1], per_block[i])
            old = self._cache.get(bn)
            self._cache[bn] = entry
            if bn < n and (old is None or old.spans != entry.spans or old.exit != entry.exit):
                self._pending_rehighlight.add(bn)
        if self._pending_rehighlight:
            self._rehighlight_timer.start()

    def _flush_pending(self) -> None:
        doc = self.document()
        if doc is None:
            self._pending_rehighlight.clear()
            return
        pending = sorted(self._pending_rehighlight)
        self._pending_rehighlight.clear()
        for bn in pending:
            block = doc.findBlockByNumber(bn)
            if block.isValid():
                self.rehighlightBlock(block)

    def _highlight_whole(self, n: int) -> None:
        """Fallback for lexers we cannot drive incrementally (``RegexLexer`` subclasses that override
        ``get_tokens_unprocessed``, e.g. C/C++ which post-process names; non-regex lexers): lex the
        whole text once per document revision. Blocks other than the ones Qt is re-highlighting whose
        spans changed (e.g. text after a newly opened ``/*``) are re-highlighted on the next
        event-loop turn; unchanged blocks are left alone."""
        doc = self.document()
        rev = doc.revision()
        if self._whole is None or self._whole[0] != rev:
            text = self._doc_text()
            per_block: dict[int, list] = {}
            line_starts = [0] + [m.end() for m in _NL.finditer(text)]
            for tpos, ttype, value in _iter_tokens(self._lexer, text):
                fmt = self._fmt(ttype)
                if fmt is None or not value:
                    continue
                s, e = tpos, tpos + len(value)
                bn = bisect.bisect_right(line_starts, s) - 1
                while s < e and bn < len(line_starts):
                    ls = line_starts[bn]
                    le = line_starts[bn + 1] - 1 if bn + 1 < len(line_starts) else len(text)
                    seg_end = min(e, le)
                    if seg_end > s:
                        per_block.setdefault(bn, []).append((s - ls, seg_end - s, fmt))
                    bn += 1
                    if bn < len(line_starts):
                        s = max(s, line_starts[bn])
            old = self._whole
            self._whole = (rev, per_block, len(line_starts))
            if old is not None:
                # Qt re-highlights the edited blocks itself (starting at ``n``); blocks after the
                # edit moved by ``shift`` lines, so compare them with their old counterpart.
                _old_rev, old_blocks, old_count = old
                shift = len(line_starts) - old_count
                empty: list = []
                for bn in range(len(line_starts)):
                    if bn == n:
                        continue
                    old_bn = bn if bn < n else bn - shift
                    if old_bn < 0 or bn - n <= max(0, shift) and bn > n:
                        changed = True  # inside the edited range: Qt may or may not revisit it
                    else:
                        changed = per_block.get(bn, empty) != old_blocks.get(old_bn, empty)
                    if changed:
                        self._pending_rehighlight.add(bn)
                if self._pending_rehighlight:
                    self._rehighlight_timer.start()
        for start, length, fmt in self._whole[1].get(n, []):
            self.setFormat(start, length, fmt)


def _iter_tokens(lexer, text: str) -> Iterator[tuple[int, object, str]]:
    with _LEXER_LOCK:
        yield from list(lexer.get_tokens_unprocessed(text))


def clear_code_caches() -> None:
    """Drop memoised highlighting (tests measuring cold renders; memory pressure)."""
    _highlight_inner_cached.cache_clear()
    with _SPAN_CACHE_LOCK:
        _SPAN_CACHE.clear()

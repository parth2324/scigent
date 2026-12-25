"""The ONE colour module of the Qt UI: fixed accent palette, status / flash colours, render theme, fonts.

User decision (TODO.md "Palette spec", 2026-12-22): the platform style (Windows 11 / macOS / Fusion)
and the window background stay native; a small FIXED palette tints on top of it: one Indigo accent
(selection, primary buttons, active session, links, focus), soft neutral fills (surfaces, user
bubbles, code / tool blocks), status colours (running / needs-you / done / failed / stopped) and the
thin-border row flashes. Every widget reads its colours from here; ``tests/qt/test_theme.py`` fails
on a colour literal anywhere else in the package.

* :func:`palette` — the :class:`ThemePalette` for the current (or a given) scheme.
* :func:`tinted_palette` / :func:`dark_base_palette` — what ``app.apply_color_scheme`` installs.
* :func:`set_scheme_override` — the Settings "Theme" choice (system / light / dark), live.
* :func:`fill_surface` — give a pane (rail, drawers) the soft surface fill.
* :class:`RenderTheme` (``current_theme``) — the snapshot renderers bake into HTML.
* :data:`SHAPE` — the geometry tokens (radii, border widths, spacing, sizes): the ONE home for every
  radius / border width (``tests/qt/test_theme.py`` guards ``drawRoundedRect`` and ``border-radius``
  literals elsewhere; ``flash.py`` and ``chrome.py`` excepted).
* :func:`build_stylesheet` / :func:`apply_app_stylesheet` — the ONE app stylesheet. Every rule is
  keyed on a widget property (``variant``, ``dimmed``, ``paneGutter``), so widgets that are not opted
  in (``chrome.set_variant``) keep the pure native style. The one type-keyed exception is ``QComboBox``
  (every combo box is rounded: a native square one never matches). ``SCIGENT_QT_NO_STYLESHEET=1``
  turns it off.
* Palette VARIANTS (:func:`apply_palette_variant`): ``SCIGENT_QT_PALETTE=<name>`` lays
  ``rendering/palettes/<name>.json`` over the built-in values below (per scheme: :class:`ThemePalette`
  fields, status / status-text / flash entries, and the logo scheme). Unset = the built-in indigo,
  unchanged. The JSON files are data this module loads, so they are a colour home too (schema:
  ``palettes/README.md``; ``tests/qt/test_palettes.py`` checks every file's schema and contrast).

Rendered HTML carries inline colours, so a consumer re-renders when the scheme changes
(``PygmentsHighlighter`` does that itself when constructed with ``dark=None``).
"""

from __future__ import annotations

import dataclasses
import functools
import json
import logging
import math
import os
import re
import warnings
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QGuiApplication, QPalette

#: Monospace faces tried in order before falling back to Qt's FixedFont (which may resolve to an odd
#: bitmap face on Windows when the generic ``monospace`` family is used).
MONO_FAMILIES: tuple[str, ...] = (
    "Cascadia Mono",
    "Cascadia Code",
    "Consolas",
    "SF Mono",
    "Menlo",
    "JetBrains Mono",
    "DejaVu Sans Mono",
    "Liberation Mono",
    "Noto Sans Mono",
    "Ubuntu Mono",
    "Courier New",
)

#: Faces with good maths glyph coverage for the pure-Qt LaTeX fallback.
MATH_FAMILIES: tuple[str, ...] = (
    "Cambria Math",
    "STIX Two Math",
    "STIXGeneral",
    "Latin Modern Math",
    "DejaVu Serif",
    "Times New Roman",
    "Noto Serif",
)

# GitHub-style alert accents (light, dark). Hues are semantic (note/tip/…), not branding.
_ALERT_COLORS: dict[str, tuple[str, str]] = {
    "note": ("#0969da", "#4493f8"),
    "tip": ("#1a7f37", "#3fb950"),
    "important": ("#8250df", "#ab7df8"),
    "warning": ("#9a6700", "#d29922"),
    "caution": ("#cf222e", "#f85149"),
}


#: Semantic status colours (light, dark): the ONE table every widget uses (palette spec in TODO.md).
#: Keys are semantic roles; :func:`status_role` maps raw status words onto them.
STATUS_COLORS: dict[str, tuple[str, str]] = {
    "running": ("#4F46E5", "#818CF8"),  # == the accent
    "needs_you": ("#D97706", "#FBBF24"),
    "done": ("#16A34A", "#4ADE80"),
    "failed": ("#DC2626", "#F87171"),
    "stopped": ("#6B7280", "#9CA3AF"),
    # a soft limit reached (usage meter / context ring >= 80%): AMBER, its own role so a palette whose
    # ``needs_you`` is not amber (champagne: azure) still warns in amber; see :func:`warn_color`
    "warn": ("#D97706", "#FBBF24"),
    # The Subagents tab's own scheme (user, 2026-12-23; :func:`subagent_role`): DERIVED FROM THE ACCENT
    # (:func:`derive_subagent_family`, applied by :func:`resolve_palette` for every scheme unless a
    # palette file names the role): running = the accent (its border breathes), failed / interrupted /
    # done = the accent's lightness and chroma rotated to red / yellow / green, other = the accent
    # drained to grey. The values below are what the resolver derives from the built-in indigo
    # (``tests/qt/test_palettes.py`` checks they match). Only the Subagents tab and the delegation
    # status line use these; the transcript dots keep the roles above.
    "subagent_running": ("#4F46E5", "#818CF8"),
    "subagent_failed": ("#B32E30", "#EA6B65"),
    "subagent_interrupted": ("#7B7500", "#BFB615"),
    "subagent_done": ("#007B37", "#52AF6A"),
    "subagent_other": ("#75777F", "#84868E"),
}

#: Text-safe variants (light, dark) for when a status colour becomes a TEXT foreground: at least
#: 4.5:1 on ``surface`` and the window base in both schemes (``STATUS_COLORS`` stays for dots,
#: borders and flashes, where 3:1 non-text contrast is the rule).
STATUS_TEXT_COLORS: dict[str, tuple[str, str]] = {
    "running": ("#4F46E5", "#818CF8"),
    "needs_you": ("#B45309", "#FBBF24"),
    "done": ("#15803D", "#4ADE80"),
    "failed": ("#B91C1C", "#F87171"),
    "stopped": ("#4B5563", "#9CA3AF"),
    "warn": ("#B45309", "#FBBF24"),
    "subagent_running": ("#4F46E5", "#818CF8"),
    "subagent_failed": ("#B32E30", "#EA6B65"),
    "subagent_interrupted": ("#787200", "#BFB615"),
    "subagent_done": ("#007B37", "#52AF6A"),
    "subagent_other": ("#6E7077", "#86878F"),
}

#: Thin-border row flashes (light, dark): stopping = continuous, started / finished = ~2 pulses.
FLASH_COLORS: dict[str, tuple[str, str]] = {
    "stopping": ("#DC2626", "#F87171"),
    "started": ("#16A34A", "#22C55E"),
    "finished": ("#22C55E", "#86EFAC"),
}

_STATUS_ROLES: dict[str, str] = {
    "running": "running",
    "interrupting": "running",
    "launching": "stopped",
    "idle": "needs_you",
    "needs_you": "needs_you",
    "completed": "done",
    "done": "done",
    "failed": "failed",
    "error": "failed",
    "stopped": "stopped",
    "warn": "warn",
    "interrupted": "stopped",
}


# ------------------------------------------------------------------------------- geometry tokens
@dataclass(frozen=True, slots=True)
class Shape:
    """Geometry tokens (UI_POLISH §2): the same in light and dark. No other module spells a radius."""

    radius_pane: int = 14
    radius_input: int = 12  # composer is drawn at radius_input + 2 == radius_pane
    radius_button: int = 8
    radius_primary: int = 10
    radius_node: int = 10
    radius_popup: int = 10
    radius_badge: int = 4  # small inline badges (ledger kind badge, transcript copy buttons)
    radius_bubble: int = 10  # chat user-message bubble
    radius_block: int = 6  # code / document blocks, tool headers, image placeholders in the transcript
    chip_h: int = 22  # radius_chip == chip_h // 2
    border_rest: float = 1.0
    border_active: float = 1.5
    focus_ring: float = 2.0
    focus_gap: float = 2.0
    pane_gutter: int = 6
    pane_padding: int = 10
    space_xs: int = 4
    space_sm: int = 8
    space_md: int = 12
    space_lg: int = 16
    space_xl: int = 24
    button_h: int = 28
    icon_button: int = 28  # widget incl. the 3 px ring margin
    icon_body: int = 22
    primary_size: int = 32  # body
    primary_widget: int = 38  # body + 2 * 3 px ring margin
    glyph: int = 18
    primary_glyph: int = 20
    action_glyph: int = 24  # throttle glyphs on the action button: the user-approved preview size
    slider_track: int = 7  # §5a "thick" effort track (6-8 px)
    slider_dot: int = 4  # faded level dots
    slider_handle: int = 16
    combo_drop: int = 26  # the combo box's drop-down button column (text keeps clear of it)
    combo_arrow: int = 16  # the combo box's chevron ("expand" glyph) box
    chat_column: int = 840  # max readable width of the chat column (transcript + composer); extra = side padding

    @property
    def radius_chip(self) -> int:
        return self.chip_h // 2

    @property
    def button_margin(self) -> int:
        """QSS ``margin`` every button variant reserves for the focus ring (``focus_gap + 1``)."""
        return int(self.focus_gap) + 1


SHAPE: Final[Shape] = Shape()


def snap_px(width: float, dpr: float) -> float:
    """``width`` snapped to whole device pixels (never under one): ``max(1, round(width*dpr)) / dpr``."""
    dpr = dpr if dpr and dpr > 0 else 1.0
    return max(1, round(width * dpr)) / dpr


# ------------------------------------------------------------------------------------- fixed palette
@dataclass(frozen=True)
class ThemePalette:
    """One scheme's fixed colours (``#rrggbb``). Light/dark pairs are the spec table in TODO.md."""

    dark: bool
    accent: str  # selection, primary button, active session, links, focus ring, status "running"
    on_accent: str  # text/glyphs drawn ON the accent (primary button label)
    accent_fill: str  # selected row, active tab background
    surface: str  # rail, side drawer, bottom drawer
    user_bubble: str  # neutral user-message bubble
    code_bg: str  # code / tool block background
    code_border: str  # code / tool block border
    muted: str  # secondary text
    text: str  # body text on surfaces (also the text drawn on ``accent_fill``)
    paper: str  # PDF pages / transparent figures sit on paper, in both schemes
    find_match: str  # search-hit background in the code viewer
    syntax_code: str  # code-ish accent: inline code / fences (also the ledger artifact hue)
    syntax_alt: str  # second accent: tables / maths (also the ledger decision hue)
    doc_base: str  # rendered-document base when previewing the OTHER scheme than the app's
    doc_text: str
    window: str  # dark base palette (Fusion / offscreen) only; native styles keep their own
    window_base: str
    window_alt: str
    button: str
    tooltip: str
    placeholder: str
    disabled: str

    def color(self, role: str) -> QColor:
        return QColor(getattr(self, role))

    # derived, alpha-based colours (UI_POLISH §2): the body text / accent at an alpha, no new hex.
    def _text_alpha(self, light: float, dark: float) -> QColor:
        return with_alpha(self.text, dark if self.dark else light)

    def hairline(self) -> QColor:
        """Inactive pane border, separators."""
        return self._text_alpha(0.10, 0.14)

    def hover_fill(self) -> QColor:
        """Button hover background."""
        return self._text_alpha(0.06, 0.08)

    def hover_border(self) -> QColor:
        """Button hover hairline (and the splitter grip)."""
        return self._text_alpha(0.16, 0.20)

    def pressed_fill(self) -> QColor:
        """Pressed / checked button background."""
        return self._text_alpha(0.11, 0.14)

    def accent_hover(self) -> QColor:
        """Primary button hover fill."""
        acc = QColor(self.accent)
        return acc.lighter(110) if self.dark else acc.darker(110)

    def accent_pressed(self) -> QColor:
        """Primary button pressed fill."""
        acc = QColor(self.accent)
        return acc.lighter(120) if self.dark else acc.darker(122)

    def accent_disabled(self) -> QColor:
        """Primary button disabled / dimmed ("nothing to send") fill: the accent at alpha 0.38."""
        return with_alpha(self.accent, 0.38)


LIGHT = ThemePalette(
    dark=False,
    accent="#4F46E5",
    on_accent="#FFFFFF",
    accent_fill="#EEF0FD",
    surface="#F6F7F9",
    user_bubble="#F1F3F5",
    code_bg="#F4F4F5",
    code_border="#E4E4E7",
    muted="#6B7280",
    text="#1F2328",
    paper="#FFFFFF",
    find_match="#FFF3A0",
    syntax_code="#116329",
    syntax_alt="#8250DF",
    doc_base="#FFFFFF",
    doc_text="#1F2328",
    window="#F3F3F3",
    window_base="#FFFFFF",
    window_alt="#F6F7F9",
    button="#FBFBFB",
    tooltip="#FFFFFF",
    placeholder="#6B7280",
    disabled="#A0A4AB",
)

DARK = ThemePalette(
    dark=True,
    accent="#818CF8",
    on_accent="#0B0D12",
    accent_fill="#23264A",
    surface="#1C1F24",
    user_bubble="#262A31",
    code_bg="#17191D",
    code_border="#2A2E35",
    muted="#9CA3AF",
    text="#E6E8EB",
    paper="#FFFFFF",
    find_match="#7A6A00",
    syntax_code="#7EE787",
    syntax_alt="#D2A8FF",
    doc_base="#0D1117",
    doc_text="#E6EDF3",
    window="#202227",
    window_base="#16181C",
    window_alt="#1C1F24",
    button="#2A2D33",
    tooltip="#2A2D33",
    placeholder="#8B919A",
    disabled="#6B7079",
)


def palette(dark: bool | None = None) -> ThemePalette:
    """The fixed palette for the current scheme (``dark`` forces one)."""
    return DARK if (is_dark() if dark is None else dark) else LIGHT


def accent_color(*, dark: bool | None = None) -> QColor:
    return QColor(palette(dark).accent)


def muted_color(*, dark: bool | None = None) -> QColor:
    return QColor(palette(dark).muted)


def with_alpha(color: QColor | str, alpha: float) -> QColor:
    """A copy of ``color`` with alpha ``0..1`` (placeholders, translucent strokes)."""
    out = QColor(color)
    out.setAlphaF(max(0.0, min(1.0, alpha)))
    return out


def dark_base_palette() -> QPalette:
    """A complete dark palette for styles that do not follow the scheme themselves (Fusion, offscreen)."""
    t = DARK
    p = QPalette()
    for role, value in (
        (QPalette.ColorRole.Window, t.window),
        (QPalette.ColorRole.WindowText, t.text),
        (QPalette.ColorRole.Base, t.window_base),
        (QPalette.ColorRole.AlternateBase, t.window_alt),
        (QPalette.ColorRole.Text, t.text),
        (QPalette.ColorRole.Button, t.button),
        (QPalette.ColorRole.ButtonText, t.text),
        (QPalette.ColorRole.ToolTipBase, t.tooltip),
        (QPalette.ColorRole.ToolTipText, t.text),
        (QPalette.ColorRole.PlaceholderText, t.placeholder),
        (QPalette.ColorRole.BrightText, t.on_accent),
    ):
        p.setColor(role, QColor(value))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
        p.setColor(QPalette.ColorGroup.Disabled, role, QColor(t.disabled))
    return p


def tinted_palette(base: QPalette, *, dark: bool) -> QPalette:
    """``base`` (the native/platform palette) with the fixed accent roles laid on top.

    Selection becomes the soft accent fill with normal text (readable in both schemes); links,
    the ``Accent`` role (Windows 11 / macOS default buttons, checkboxes, focus) and the inactive
    selection follow suit. Window / Base / Text stay whatever the platform says.
    """
    t = palette(dark)
    p = QPalette(base)
    text = p.color(QPalette.ColorRole.Text)
    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
        p.setColor(group, QPalette.ColorRole.Highlight, QColor(t.accent_fill))
        p.setColor(group, QPalette.ColorRole.HighlightedText, text)
        p.setColor(group, QPalette.ColorRole.Link, QColor(t.accent))
        p.setColor(group, QPalette.ColorRole.LinkVisited, QColor(t.accent))
        p.setColor(group, QPalette.ColorRole.Accent, QColor(t.accent))
    return p


def fill_surface(widget: Any, *, role: str = "surface", dark: bool | None = None) -> None:
    """Paint ``widget`` (and the Base of item views inside it) with a soft palette fill."""
    color = QColor(getattr(palette(dark), role))
    pal = QPalette(widget.palette())
    for r in (QPalette.ColorRole.Window, QPalette.ColorRole.Base):
        pal.setColor(r, color)
    widget.setPalette(pal)
    widget.setAutoFillBackground(True)


def style_primary_button(button: Any, *, dark: bool | None = None) -> None:
    """Deprecated shim (kept one release): ``chrome.set_variant(button, "primary")``.

    The app stylesheet paints the primary variant flat in every style (Fusion included), so the old
    palette tint + Fusion paint filter are gone. So that a caller that never installed the app
    stylesheet (or asks for the other scheme via ``dark``) still gets a readable button, the shim also
    puts the primary rules for ``palette(dark)`` on the button itself; re-call it on a scheme change.
    """
    from scigent.platforms.qt import chrome  # lazy: chrome imports this module

    chrome.set_variant(button, "primary")
    if os.environ.get(NO_STYLESHEET_ENV, "").strip() == "1":
        return
    button.setStyleSheet(_primary_rules(palette(dark)))


def make_accent_tab_bar(parent: Any = None) -> Any:
    """A ``QTabBar`` whose CURRENT tab carries the ``accent_fill`` tint (the spec's active-tab look).

    The native style paints the tab first; the tint (a ``SHAPE.radius_button`` rounded "pill") is
    composited over it (multiply in light mode, screen in dark) so the style's own text, frame and
    focus cues stay intact. The tab BODY is flat via the app stylesheet's property-scoped
    ``QTabBar[flatTabs="true"]`` rules (no native box, no baseline), which this bar opts into.
    """
    from PySide6.QtWidgets import QTabBar

    class AccentTabBar(QTabBar):
        def paintEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
            super().paintEvent(event)
            i = self.currentIndex()
            if i < 0:
                return
            from PySide6.QtGui import QPainter

            dark = is_dark()
            p = QPainter(self)
            try:
                p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                p.setCompositionMode(
                    QPainter.CompositionMode.CompositionMode_Screen
                    if dark
                    else QPainter.CompositionMode.CompositionMode_Multiply
                )
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(palette(dark).accent_fill))
                r = SHAPE.radius_button
                p.drawRoundedRect(QRectF(self.tabRect(i)).adjusted(1, 1, -1, 0), r, r)
            finally:
                p.end()

    bar = AccentTabBar(parent)
    bar.setObjectName("accentTabBar")
    # flat tabs (the app stylesheet's QTabBar[flatTabs="true"] rules): no native box, no baseline
    bar.setProperty("flatTabs", True)
    bar.setDrawBase(False)
    return bar


# --------------------------------------------------------------------------------- app stylesheet
#: ``SCIGENT_QT_NO_STYLESHEET=1`` keeps the pure native style (debugging a platform style issue).
NO_STYLESHEET_ENV: Final = "SCIGENT_QT_NO_STYLESHEET"
#: Marks the stylesheet text as ours (a header comment), so re-applying is idempotent.
STYLESHEET_MARKER: Final = "/* scigent app stylesheet */"
BUTTON_VARIANTS: Final[tuple[str, ...]] = ("flat", "icon", "primary", "chip", "danger")


def _qss(c: QColor | str) -> str:
    c = QColor(c)
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {c.alpha()})"


def _sel(variant: str, suffix: str = "", extra: str = "") -> str:
    return ", ".join(f'{w}[variant="{variant}"]{extra}{suffix}' for w in ("QToolButton", "QPushButton"))


def _box(*, background: str, border: str, radius: int, padding: str, color: str) -> str:
    """One full variant body. Every rule sets ALL of background / border / radius / padding / margin /
    outline (UI_POLISH §4.6: windows11 + QSS falls back to native primitives for anything unset)."""
    return (
        f"background: {background}; border: {border}; border-radius: {radius}px; padding: {padding}; "
        f"margin: {SHAPE.button_margin}px; color: {color}; outline: none;"
    )


def _primary_rules(t: ThemePalette) -> str:
    on = _qss(t.on_accent)
    lines = [
        f"{_sel('primary')} {{ "
        + _box(
            background=_qss(t.accent),
            border="1px solid transparent",
            radius=SHAPE.radius_primary,
            padding="0px",
            color=on,
        )
        + " }",
        # a TEXT primary (a dialog's OK, the node window's Ask) needs room around its label; the
        # composer's glyph-only action button is a QToolButton and keeps the 0 padding above
        f'QPushButton[variant="primary"] {{ padding: 3px {SHAPE.space_lg}px; min-height: {SHAPE.button_h - 8}px; }}',
        f"{_sel('primary', ':hover')} {{ background: {_qss(t.accent_hover())}; }}",
        f"{_sel('primary', ':pressed')} {{ background: {_qss(t.accent_pressed())}; }}",
        f"{_sel('primary', ':disabled')} {{ background: {_qss(t.accent_disabled())}; color: {on}; }}",
    ]
    dimmed = '[dimmed="true"]'
    for state in ("", ":hover", ":pressed"):  # dimmed is a no-op click: no hover / press feedback
        lines.append(f"{_sel('primary', state, dimmed)} {{ background: {_qss(t.accent_disabled())}; }}")
    return "\n".join(lines)


def _glyph_url(name: str, size: int, color: QColor | str) -> str:
    """``url(...)`` of a glyph SVG file (``chrome.glyph_svg_file``), or ``none`` if none could be written."""
    from scigent.platforms.qt import chrome  # lazy: chrome imports this module

    path = chrome.glyph_svg_file(name, size, QColor(color))
    return f'url("{path}")' if path else "none"


def _combo_rules(t: ThemePalette) -> list[str]:
    """Every ``QComboBox`` (type-keyed, the one exception): a ``radius_input`` field like the search box,
    a painted chevron, and a rounded drop-down list whose current row has the accent selected-row look.

    Under the Windows 11 style an unset box key falls back to the native primitive, so the field sets
    all of background / border / radius / padding / margin.
    """
    text, hover_b, accent = _qss(t.text), _qss(t.hover_border()), _qss(t.accent)
    hairline = _qss(t.hairline())
    sz = SHAPE.combo_arrow
    return [
        f"QComboBox {{ background: {_qss(t.surface)}; border: 1px solid {hairline}; "
        f"border-radius: {SHAPE.radius_input}px; padding: 3px {SHAPE.combo_drop}px 3px {SHAPE.space_sm}px; "
        f"margin: 0px; min-height: {SHAPE.button_h - 8}px; color: {text}; outline: none; combobox-popup: 0; "
        f"selection-background-color: {_qss(t.accent_fill)}; selection-color: {accent}; }}",
        f"QComboBox:hover {{ border-color: {hover_b}; }}",
        f"QComboBox:focus, QComboBox:on {{ border-color: {accent}; }}",
        f"QComboBox:disabled {{ color: {_qss(t.disabled)}; border-color: {hairline}; }}",
        f"QComboBox::drop-down {{ subcontrol-origin: border; subcontrol-position: center right; "
        f"width: {SHAPE.combo_drop}px; border: none; background: transparent; }}",
        f"QComboBox::down-arrow {{ image: {_glyph_url('expand', sz, t.muted)}; width: {sz}px; height: {sz}px; }}",
        f"QComboBox::down-arrow:disabled {{ image: {_glyph_url('expand', sz, t.disabled)}; }}",
        "QComboBoxPrivateContainer { background: transparent; border: none; padding: 0px; margin: 0px; }",
        f"QComboBox QAbstractItemView {{ background: {_qss(t.window_base)}; border: 1px solid {hairline}; "
        f"border-radius: {SHAPE.radius_popup}px; padding: {SHAPE.space_xs}px; margin: 0px; color: {text}; "
        f"outline: none; selection-background-color: {_qss(t.accent_fill)}; selection-color: {accent}; }}",
        f"QComboBox QAbstractItemView::item {{ min-height: {SHAPE.button_h - 4}px; padding: 0px {SHAPE.space_sm}px; "
        f"border: none; border-radius: {SHAPE.radius_button}px; color: {text}; }}",
        f"QComboBox QAbstractItemView::item:selected {{ background: {_qss(t.accent_fill)}; color: {accent}; }}",
    ]


def build_stylesheet(t: ThemePalette) -> str:
    """The app stylesheet for ``t`` (UI_POLISH §4.1). Every selector is property-scoped."""
    text, hover, hover_b = _qss(t.text), _qss(t.hover_fill()), _qss(t.hover_border())
    pressed, disabled = _qss(t.pressed_fill()), _qss(t.disabled)
    transparent_border = "1px solid transparent"
    rb = SHAPE.radius_button
    failed = status_text_color("failed", dark=t.dark)
    out = [STYLESHEET_MARKER]
    # flat (text or text + icon) and icon (glyph only): no boundary at rest, soft fill + hairline on hover
    for variant, padding in (("flat", "3px 8px"), ("icon", "1px")):
        out += [
            f"{_sel(variant)} {{ "
            + _box(background="transparent", border=transparent_border, radius=rb, padding=padding, color=text)
            + " }",
            f"{_sel(variant, ':hover')} {{ background: {hover}; border-color: {hover_b}; }}",
            f"{_sel(variant, ':pressed')}, {_sel(variant, ':checked')} "
            f"{{ background: {pressed}; border-color: {hover_b}; }}",
            f"{_sel(variant, ':disabled')} {{ background: transparent; border-color: transparent; color: {disabled}; }}",
        ]
    out.append(_primary_rules(t))
    out += [
        f"{_sel('chip')} {{ "
        + _box(
            background=_qss(t.accent_fill),
            border=transparent_border,
            radius=SHAPE.radius_chip,
            padding="1px 8px",
            color=text,
        )
        + " }",
        f"{_sel('chip', ':hover')} {{ border-color: {hover_b}; }}",
        f"{_sel('chip', ':pressed')}, {_sel('chip', ':checked')} {{ background: {pressed}; }}",
        f"{_sel('chip', ':disabled')} {{ color: {disabled}; }}",
        f"{_sel('danger')} {{ "
        + _box(background="transparent", border=transparent_border, radius=rb, padding="3px 8px", color=_qss(failed))
        + " }",
        f"{_sel('danger', ':hover')} {{ background: {_qss(with_alpha(failed, 0.10))}; border-color: {hover_b}; }}",
        f"{_sel('danger', ':pressed')} {{ background: {_qss(with_alpha(failed, 0.16))}; border-color: {hover_b}; }}",
        f"{_sel('danger', ':disabled')} {{ background: transparent; border-color: transparent; color: {disabled}; }}",
    ]
    # a checkable flat button marked selection="accent" (the popover's profile choice): the selected-row look
    out.append(
        ", ".join(f'{w}[variant="flat"][selection="accent"]:checked' for w in ("QToolButton", "QPushButton"))
        + f" {{ background: {_qss(t.accent_fill)}; border-color: transparent; color: {_qss(t.accent)}; }}"
    )
    # search fields (the rail's "Search sessions"): radius_input, hairline at rest, accent on focus
    out += [
        f'QLineEdit[field="search"] {{ background: {_qss(t.window_base)}; border: 1px solid {_qss(t.hairline())}; '
        f"border-radius: {SHAPE.radius_input}px; padding: 3px 8px; color: {text}; }}",
        f'QLineEdit[field="search"]:hover {{ border-color: {hover_b}; }}',
        f'QLineEdit[field="search"]:focus {{ border-color: {_qss(t.accent)}; }}',
    ]
    out += _combo_rules(t)
    # flat drawer tabs (make_accent_tab_bar): borderless at rest, hover fill; the current tab's accent
    # pill is the bar's own tint (painted over this transparent body)
    out += [
        f'QTabBar[flatTabs="true"]::tab {{ background: transparent; border: none; border-radius: {rb}px; '
        f"padding: 4px {SHAPE.space_md}px; margin: 2px 1px; color: {_qss(t.muted)}; }}",
        f'QTabBar[flatTabs="true"]::tab:hover {{ background: {hover}; }}',
        f'QTabBar[flatTabs="true"]::tab:selected {{ background: transparent; color: {text}; }}',
        'QTabWidget[flatTabs="true"]::pane { border: none; margin: 0px; padding: 0px; }',
    ]
    # thin scroll bars on the graph views (GraphView sets graphView="true"): no arrow buttons, a rounded
    # handle (calm at rest)
    handle, handle_hover = _qss(t.hairline()), _qss(t.hover_border())
    gv = 'QGraphicsView[graphView="true"] QScrollBar'
    out += [
        f"{gv}:horizontal {{ background: transparent; border: none; height: 8px; margin: 0px; }}",
        f"{gv}:vertical {{ background: transparent; border: none; width: 8px; margin: 0px; }}",
        f"{gv}::handle {{ background: {handle}; border: none; border-radius: 3px; margin: 1px; }}",
        f"{gv}::handle:horizontal {{ min-width: 24px; }}",
        f"{gv}::handle:vertical {{ min-height: 24px; }}",
        f"{gv}::handle:hover {{ background: {handle_hover}; }}",
        f"{gv}::add-line, {gv}::sub-line {{ width: 0px; height: 0px; border: none; background: transparent; }}",
        f"{gv}::add-page, {gv}::sub-page {{ background: transparent; }}",
    ]
    # bare text inputs (the composer edit): the pane around them is the frame
    out.append(
        ", ".join(f'{w}[variant="bare"]' for w in ("QPlainTextEdit", "QLineEdit", "QTextEdit"))
        + " { background: transparent; border: none; }"
    )
    # pane gutters: transparent handle; a centred 2 px grip on hover keeps resizing discoverable
    grip = _qss(t.hover_border())
    out.append('QSplitter[paneGutter="true"]::handle { background: transparent; }')
    for orient, axis in (("horizontal", "x1: 0, y1: 0, x2: 1, y2: 0"), ("vertical", "x1: 0, y1: 0, x2: 0, y2: 1")):
        out.append(
            f'QSplitter[paneGutter="true"]::handle:{orient}:hover {{ background: qlineargradient({axis}, '
            f"stop: 0 transparent, stop: 0.3333 transparent, stop: 0.3334 {grip}, stop: 0.6666 {grip}, "
            f"stop: 0.6667 transparent, stop: 1 transparent); }}"
        )
    return "\n".join(out) + "\n"


def apply_app_stylesheet(app: Any, dark: bool) -> None:
    """Install :func:`build_stylesheet` for the scheme on ``app`` (idempotent; call on scheme change).

    A no-op with ``SCIGENT_QT_NO_STYLESHEET=1``: an earlier scigent stylesheet is then removed, so the
    switch works live too.
    """
    if app is None:
        return
    current = app.styleSheet() or ""
    if os.environ.get(NO_STYLESHEET_ENV, "").strip() == "1":
        if current.startswith(STYLESHEET_MARKER):
            app.setStyleSheet("")
        return
    sheet = build_stylesheet(palette(dark))
    if current != sheet:
        app.setStyleSheet(sheet)
    from scigent.platforms.qt import chrome  # lazy: chrome imports this module

    chrome.install_combo_chrome(app)  # rounded combo popups (translucent container, styled delegate)


# ---------------------------------------------------------------------------- scheme override
_SCHEME_OVERRIDE: Qt.ColorScheme | None = None
THEME_MODES: tuple[str, ...] = ("system", "light", "dark")


def scheme_override() -> str:
    """The Settings theme choice: ``"system"``, ``"light"`` or ``"dark"``."""
    if _SCHEME_OVERRIDE == Qt.ColorScheme.Dark:
        return "dark"
    if _SCHEME_OVERRIDE == Qt.ColorScheme.Light:
        return "light"
    return "system"


def set_scheme_override(mode: str) -> Qt.ColorScheme:
    """Force light/dark (or follow the system again) for the whole app, live.

    Asks the platform first (``QStyleHints.setColorScheme``). Platforms that cannot (offscreen, some
    Linux desktops) leave the hint unchanged, so the change is then announced by emitting
    ``colorSchemeChanged`` ourselves: every listener (palette, renderers) re-reads :func:`is_dark`,
    which honours the override. Returns the effective scheme.
    """
    global _SCHEME_OVERRIDE
    mode = mode if mode in THEME_MODES else "system"
    hints = QGuiApplication.styleHints()
    before = hints.colorScheme()
    if mode == "system":
        _SCHEME_OVERRIDE = None
        hints.unsetColorScheme()
        effective = hints.colorScheme()
    else:
        _SCHEME_OVERRIDE = Qt.ColorScheme.Dark if mode == "dark" else Qt.ColorScheme.Light
        hints.setColorScheme(_SCHEME_OVERRIDE)
        effective = _SCHEME_OVERRIDE
    if hints.colorScheme() == before or hints.colorScheme() != effective:
        hints.colorSchemeChanged.emit(effective)
    return effective


def effective_scheme(scheme: Qt.ColorScheme | None = None) -> Qt.ColorScheme:
    """The scheme to paint with: the override if set, else ``scheme`` / the platform hint."""
    if _SCHEME_OVERRIDE is not None:
        return _SCHEME_OVERRIDE
    return QGuiApplication.styleHints().colorScheme() if scheme is None else scheme


def status_role(status: str) -> str:
    """The semantic role (``running``/``needs_you``/``done``/``failed``/``stopped``) of a status word."""
    return _STATUS_ROLES.get((status or "").lower(), "stopped")


def status_color(status: str, *, dark: bool | None = None) -> QColor:
    """The theme colour for a status word (child/session/turn status) in the current or given scheme."""
    use_dark = is_dark() if dark is None else dark
    light, dark_hex = STATUS_COLORS[status_role(status)]
    return QColor(dark_hex if use_dark else light)


def status_text_color(status: str, *, dark: bool | None = None) -> QColor:
    """Like :func:`status_color`, but readable as TEXT (see :data:`STATUS_TEXT_COLORS`)."""
    use_dark = is_dark() if dark is None else dark
    light, dark_hex = STATUS_TEXT_COLORS[status_role(status)]
    return QColor(dark_hex if use_dark else light)


def warn_color(*, dark: bool | None = None) -> QColor:
    """The soft-limit warning colour (amber; fills, arcs, borders): the ``warn`` role of
    :data:`STATUS_COLORS`, deliberately apart from ``needs_you`` (azure in champagne)."""
    return status_color("warn", dark=dark)


def warn_text_color(*, dark: bool | None = None) -> QColor:
    """Like :func:`warn_color`, but readable as TEXT (4.5:1; :data:`STATUS_TEXT_COLORS`)."""
    return status_text_color("warn", dark=dark)


def flash_color(kind: str, *, dark: bool | None = None) -> QColor:
    """Border colour for a row flash: ``stopping``, ``started`` or ``finished``."""
    use_dark = is_dark() if dark is None else dark
    light, dark_hex = FLASH_COLORS[kind]
    return QColor(dark_hex if use_dark else light)


#: Session-ledger node hues: each kind borrows a role that already exists in the fixed palette
#: (``"status:<role>"`` = a :data:`STATUS_COLORS` role), so the ledger adds no colour of its own.
LEDGER_KIND_ROLES: dict[str, str] = {
    "goal": "accent",
    "question": "status:needs_you",
    "decision": "syntax_alt",
    "fact": "status:done",
    "result": "status:stopped",
    "artifact": "syntax_code",
    "note": "text",
    "group": "muted",  # a fold group summarizes older steps: deliberately quiet
    # Ledger v2 (contract units): borrowed roles only, no new colour.
    "contract": "accent",
    "unit": "accent",  # a closed contract unit: the contract's hue, drawn as a stack
    "criteria": "muted",
    "criterion": "text",
    "sub_result": "status:stopped",
    "update": "muted",
    "issue": "status:needs_you",
    "verdict": "muted",
}

#: A criterion / contract verdict state -> the status word whose DOT colour it borrows
#: (:func:`status_dot_color`): met = done (sage), unmet = failed (red), unknown = stopped (gray),
#: pending (no verdict yet) = running (accent).
LEDGER_VERDICT_STATUS: Final[dict[str, str]] = {
    "met": "done",
    "unmet": "failed",
    "unknown": "stopped",
    "pending": "running",
}


def ledger_verdict_status(verdict: str | None) -> str:
    """The status word of a verdict state (:data:`LEDGER_VERDICT_STATUS`); ``None`` / unlisted = pending."""
    return LEDGER_VERDICT_STATUS.get((verdict or "pending").lower(), "running")


def ledger_verdict_dot_color(verdict: str | None, *, dark: bool | None = None) -> QColor:
    """The verdict DOT hue on a criterion / contract / unit node (the existing status-dot scheme)."""
    return status_dot_color(ledger_verdict_status(verdict), dark=dark)


def ledger_verdict_text_color(verdict: str | None, *, dark: bool | None = None) -> QColor:
    """Like :func:`ledger_verdict_dot_color`, but readable as TEXT (:data:`STATUS_TEXT_COLORS`)."""
    return status_text_color(ledger_verdict_status(verdict), dark=dark)


def _ledger_hue(kind: str, t: ThemePalette) -> QColor:
    role = LEDGER_KIND_ROLES.get((kind or "").lower(), "muted")
    if role.startswith("status:"):
        light, dark_hex = STATUS_COLORS[role.split(":", 1)[1]]
        return QColor(dark_hex if t.dark else light)
    return QColor(getattr(t, role))


def ledger_node_colors(kind: str, status: str, *, dark: bool | None = None) -> tuple[QColor, QColor, QColor]:
    """``(fill, border, text)`` for a session-ledger graph node of ``kind`` in ``status``.

    The kind picks the hue (:data:`LEDGER_KIND_ROLES`); the fill is a soft tint of it on the window
    base, the border is the hue itself, the text is the body text. ``resolved`` fades the tint and
    border toward the surface (done, still readable); ``superseded`` drops the tint (surface fill,
    muted border and text): it is history, not state.
    """
    t = palette(dark)
    hue = _ledger_hue(kind, t)
    base = QColor(t.window_base)
    text = QColor(t.text)
    s = (status or "active").lower()
    if s == "superseded":
        return QColor(t.surface), QColor(_mix(QColor(t.surface), QColor(t.muted), 0.6)), QColor(t.muted)
    if s == "resolved":  # done: a step quieter than active in each scheme
        return (
            QColor(_mix(base, hue, 0.07 if t.dark else 0.025)),
            QColor(_mix(QColor(t.surface), hue, 0.45 if t.dark else 0.24)),
            text,
        )
    if (kind or "").lower() == "question":  # an open question waits on the user: it keeps full hue
        return QColor(_mix(base, hue, 0.20 if t.dark else 0.12)), hue, text
    # Calm at rest (user, 2026-12-22): an active node is resting content, so the border is the kind
    # hue mixed into the surface and the tint is faint; the KIND LABEL keeps the full hue
    # (:func:`ledger_kind_color`), so the kind still reads at a glance without a wall of colour. Light
    # mode is quieter still (a hue on white reads louder than on the dark base): a near-white tint and
    # a border under a third of the way from the surface to the hue.
    if t.dark:
        return QColor(_mix(base, hue, 0.10)), QColor(_mix(QColor(t.surface), hue, 0.5)), text
    return QColor(_mix(base, hue, 0.03)), QColor(_mix(QColor(t.surface), hue, 0.30)), text


#: The animated mark's "warm" scheme: the gold of the ray-traced black-hole render (user, 2026-12-22,
#: "for now"): (base gas, hot approaching side, dim receding side, shadow), the same in both schemes.
LOGO_ORBIT_WARM: tuple[str, str, str, str] = ("#C9A063", "#FFF1D6", "#6E5224", "#0B0B0D")

#: Opacity of the large animated mark behind the session list (shell/rail_sections.RailBackgroundMark):
#: faint enough that the rows stay dominant, strong enough that the moving gas reads.
RAIL_MARK_ALPHA: Final = 0.30


#: Opacity (light, dark) of the animated S spanning the Subagents pane's background
#: (``delegation/backdrop.SubagentsBackdrop``; user, 2026-12-23: moved there from the session rail and
#: "more visible"): it reads behind the graph / list without competing with the nodes.
SUBAGENTS_MARK_ALPHA: Final = (0.30, 0.38)


def subagents_mark_alpha(*, dark: bool | None = None) -> float:
    """:data:`SUBAGENTS_MARK_ALPHA` for the current (or a given) scheme."""
    return SUBAGENTS_MARK_ALPHA[1 if (is_dark() if dark is None else dark) else 0]


#: Opaque ink for internal coverage masks (only "drawn or not" matters, never shown).
MASK_INK: Final = "#FFFFFF"


def logo_orbit_colors(*, dark: bool | None = None, scheme: str = "accent") -> tuple[QColor, QColor, QColor, QColor]:
    """``(base, highlight, receding, shadow)`` for the animated mark: ``"accent"`` (brand indigo, derived
    from the palette) or ``"warm"`` (:data:`LOGO_ORBIT_WARM`, the render's gold)."""
    if scheme == "warm":
        return tuple(QColor(c) for c in LOGO_ORBIT_WARM)  # type: ignore[return-value]
    if scheme != "accent":
        raise ValueError(f"unknown logo scheme {scheme!r}; expected 'warm' or 'accent'")
    return _logo_orbit_accent(dark=dark)


def _logo_orbit_accent(*, dark: bool | None = None) -> tuple[QColor, QColor, QColor, QColor]:
    """``(base, highlight, receding, shadow)`` for the animated "black hole" mark (shell/logo_orbit.py).

    All derived from the accent: the arms are the accent, a travelling highlight (the Doppler-bright,
    approaching gas) lifts it toward white, the receding side sinks toward the pane fill, and the
    shadow (the black hole inside the dot) is the DARK window base in both schemes: a hole reads as a
    hole even on a light pane, while the S keeps the brand colour.
    """
    t = palette(dark)
    accent = QColor(t.accent)
    surface = QColor(t.surface)
    lift = 0.55 if t.dark else 0.4
    return (
        accent,
        QColor(_mix(accent, QColor("#FFFFFF"), lift)),
        QColor(_mix(accent, surface, 0.45)),
        QColor(DARK.window_base),
    )


def ledger_kind_color(kind: str, *, dark: bool | None = None) -> QColor:
    """The full kind hue (:data:`LEDGER_KIND_ROLES`), for the node's KIND label text."""
    return _ledger_hue(kind, palette(dark))


def ledger_kind_text_color(kind: str, *, dark: bool | None = None) -> QColor:
    """The kind hue made safe as small TEXT (>= 4.5:1 on the tooltip and window base): a kind that
    borrows a status role takes that role's text-safe twin (:data:`STATUS_TEXT_COLORS`, same hue,
    deeper in light / brighter in dark); the other roles are text colours already. The ledger hover
    card's KIND label uses it (light ``fact`` / ``result`` hues fall under 4.5:1 on white)."""
    t = palette(dark)
    role = LEDGER_KIND_ROLES.get((kind or "").lower(), "muted")
    if role.startswith("status:"):
        light, dark_hex = STATUS_TEXT_COLORS[role.split(":", 1)[1]]
        return QColor(dark_hex if t.dark else light)
    return QColor(getattr(t, role))


def child_card_colors(status: str, *, dark: bool | None = None) -> tuple[QColor, QColor, QColor]:
    """``(fill, border, text)`` for a subagent graph card in ``status`` (SUBAGENTS_GRAPH §2.5).

    Same recipe as :func:`ledger_node_colors`, keyed on :func:`status_role`: a soft status tint on the
    window base with the status hue as the border and body text while live (running / needs you /
    failed / launching); terminal ``completed`` uses the faded "resolved" recipe; ``stopped`` /
    ``interrupted`` use the muted one (surface fill, muted border, text-safe grey). No new colour.
    """
    t = palette(dark)
    word = (status or "").lower()
    role = status_role(word)
    hue = status_color(word, dark=t.dark)
    base = QColor(t.window_base)
    if word in ("stopped", "interrupted"):
        return (
            QColor(t.surface),
            QColor(_mix(QColor(t.surface), QColor(t.muted), 0.6)),
            status_text_color("stopped", dark=t.dark),
        )
    if role == "done":
        # Calm at rest (user, 2026-12-22): a finished card is quiet; the bright green belongs to the
        # finish FLASH (FLASH_COLORS) and the progress bar, not to a border that stays on screen.
        return (
            QColor(_mix(base, hue, 0.04 if t.dark else 0.03)),
            QColor(_mix(QColor(t.surface), hue, 0.22)),
            QColor(t.text),
        )
    return QColor(_mix(base, hue, 0.12 if t.dark else 0.07)), hue, QColor(t.text)


def status_dot_color(status: str, *, dark: bool | None = None) -> QColor:
    """The status DOT / overview hue: like :func:`status_color`, but calm at rest.

    A terminal ``done`` dot is a quiet sage (the green mixed into ``surface``) so a column of finished
    work does not glow; live and needs-attention statuses (running, needs you, failed) keep full hue.
    """
    t = palette(dark)
    hue = status_color(status, dark=t.dark)
    if status_role(status) == "done":
        return QColor(_mix(QColor(t.surface), hue, 0.55))
    return hue


#: The Subagents tab's status roles (keys of :data:`STATUS_COLORS` / :data:`STATUS_TEXT_COLORS`).
SUBAGENT_ROLES: Final[tuple[str, ...]] = (
    "subagent_running",
    "subagent_failed",
    "subagent_interrupted",
    "subagent_done",
    "subagent_other",
)
#: Raw status word -> Subagents role. ``idle`` (waiting on the user) keeps the ``needs_you`` role: it
#: is live and actionable, never the calm grey. Anything unlisted (unknown, cancelled before it
#: started, skipped, pending without activity) is ``subagent_other``.
_SUBAGENT_WORDS: Final[dict[str, str]] = {
    "running": "subagent_running",
    "launching": "subagent_running",
    "queued": "subagent_running",
    "spawning": "subagent_running",
    "started": "subagent_running",
    "interrupting": "subagent_running",
    "failed": "subagent_failed",
    "error": "subagent_failed",
    "interrupted": "subagent_interrupted",
    "stopped": "subagent_interrupted",
    "deadline": "subagent_interrupted",
    "timeout": "subagent_interrupted",
    "completed": "subagent_done",
    "done": "subagent_done",
    "finished": "subagent_done",
    "idle": "needs_you",
    "needs_you": "needs_you",
}


def subagent_role(status: str) -> str:
    """The Subagents-tab role of a status word: one of :data:`SUBAGENT_ROLES`, or ``needs_you``."""
    return _SUBAGENT_WORDS.get((status or "").lower(), "subagent_other")


def subagent_color(status: str, *, dark: bool | None = None) -> QColor:
    """Dot / border / progress hue of a status word in the Subagents tab (non-text, >= 3:1)."""
    use_dark = is_dark() if dark is None else dark
    light, dark_hex = STATUS_COLORS[subagent_role(status)]
    return QColor(dark_hex if use_dark else light)


def subagent_text_color(status: str, *, dark: bool | None = None) -> QColor:
    """Like :func:`subagent_color`, but readable as TEXT (>= 4.5:1)."""
    use_dark = is_dark() if dark is None else dark
    light, dark_hex = STATUS_TEXT_COLORS[subagent_role(status)]
    return QColor(dark_hex if use_dark else light)


def subagent_card_fill(*, dark: bool | None = None) -> QColor:
    """The ONE neutral interior of every Subagents node (card, fan-out pill), whatever its status
    (user, 2026-12-23: the border carries the status, the interior stays uniform)."""
    return palette(dark).color("window_base")


def subagent_card_colors(status: str, *, dark: bool | None = None) -> tuple[QColor, QColor, QColor]:
    """``(fill, border, text)`` of a Subagents graph node in ``status``: the uniform neutral fill
    (:func:`subagent_card_fill`), the status hue as the border (>= 3:1 on the fill, the accent-derived
    family of :func:`derive_subagent_family`) and the body text."""
    t = palette(dark)
    return subagent_card_fill(dark=t.dark), subagent_color(status, dark=t.dark), QColor(t.text)


# ----------------------------------------------------------------------- accent-derived status family
#: OKLCH hue (deg) each Subagents state is rotated to from the accent: failed a red, interrupted a
#: yellow, done a green. ``running`` is the accent itself; ``other`` the accent drained to a grey.
SUBAGENT_TARGET_HUES: Final[dict[str, float]] = {
    "subagent_failed": 25.0,
    "subagent_interrupted": 106.0,
    "subagent_done": 150.0,
}
#: A failed / done target within this many degrees of the accent's hue is pushed away from it (by at
#: most :data:`_SUBAGENT_HUE_PUSH`). Interrupted keeps its yellow (pushed, it turns lime): near a gold
#: accent it is set apart by chroma and lightness instead.
_SUBAGENT_NEAR_DEG: Final = 40.0
_SUBAGENT_HUE_PUSH: Final = 12.0
#: The family's chroma: the accent's, kept inside this band so a muted accent (champagne) still yields
#: hues that read as red / yellow / green, and a loud one does not shout.
_SUBAGENT_CHROMA: Final = (0.11, 0.17)
_SUBAGENT_GREY_CHROMA: Final = 0.012


def _srgb_to_linear(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _linear_to_srgb(c: float) -> float:
    return 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055


def to_oklch(color: QColor | str) -> tuple[float, float, float]:
    """``(L, C, h)`` of an sRGB colour in OKLCH (L 0..1, h in degrees)."""
    c = QColor(color)
    r, g, b = (_srgb_to_linear(v) for v in (c.redF(), c.greenF(), c.blueF()))
    lms = (
        0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b,
        0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b,
        0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b,
    )
    l_, m_, s_ = (math.copysign(abs(v) ** (1 / 3), v) for v in lms)
    lightness = 0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_
    a = 1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_
    bb = 0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_
    return lightness, math.hypot(a, bb), math.degrees(math.atan2(bb, a)) % 360.0


def _oklch_linear_rgb(lightness: float, chroma: float, hue: float) -> tuple[float, float, float]:
    a, b = chroma * math.cos(math.radians(hue)), chroma * math.sin(math.radians(hue))
    l_ = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3
    m_ = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3
    s_ = (lightness - 0.0894841775 * a - 1.2914855480 * b) ** 3
    return (
        4.0767416621 * l_ - 3.3077115913 * m_ + 0.2309699292 * s_,
        -1.2684380046 * l_ + 2.6097574011 * m_ - 0.3413193965 * s_,
        -0.0041960863 * l_ - 0.7034186147 * m_ + 1.7076147010 * s_,
    )


def from_oklch(lightness: float, chroma: float, hue: float) -> QColor:
    """The sRGB colour for OKLCH ``(L, C, h)``; out of gamut, the chroma is reduced (hue and L kept)."""

    def inside(c: float) -> bool:
        return all(-1e-4 <= v <= 1 + 1e-4 for v in _oklch_linear_rgb(lightness, c, hue))

    if not inside(chroma):
        lo, hi = 0.0, chroma
        for _ in range(24):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if inside(mid) else (lo, mid)
        chroma = lo
    rgb = [_linear_to_srgb(max(0.0, min(1.0, v))) for v in _oklch_linear_rgb(lightness, chroma, hue)]
    return QColor.fromRgbF(*rgb)


def _relative_luminance(color: QColor) -> float:
    r, g, b = (_srgb_to_linear(v) for v in (color.redF(), color.greenF(), color.blueF()))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(a: QColor | str, b: QColor | str) -> float:
    """WCAG contrast ratio of two colours (1..21)."""
    la, lb = sorted((_relative_luminance(QColor(a)), _relative_luminance(QColor(b))), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _reach_contrast(
    lightness: float, chroma: float, hue: float, backgrounds: tuple[str, ...], ratio: float, dark: bool
) -> str:
    """Walk L away from the backgrounds (up in dark, down in light) until ``ratio`` holds on all."""
    step = 0.005 if dark else -0.005
    color = from_oklch(lightness, chroma, hue)
    for _ in range(200):
        if all(contrast_ratio(color, bg) >= ratio for bg in backgrounds):
            break
        lightness = max(0.0, min(1.0, lightness + step))
        color = from_oklch(lightness, chroma, hue)
    return color.name().upper()


def derive_subagent_family(
    accent: str, backgrounds: tuple[str, ...], *, dark: bool, ratio: float = 3.05
) -> dict[str, str]:
    """The Subagents status family DERIVED FROM ``accent`` (user, 2026-12-23: "I want my accent colour
    involved"; option A of the status-colour study):

    * ``subagent_running`` = the accent itself;
    * failed / interrupted / done = the accent's OKLCH lightness and chroma (chroma kept inside
      :data:`_SUBAGENT_CHROMA`) with the hue rotated to :data:`SUBAGENT_TARGET_HUES`; a target near the
      accent's own hue is pushed away from it (failed / done), or gets extra chroma and a lift
      (interrupted, which stays yellow) so it never reads as the accent; done is a touch softer (calm
      at rest);
    * ``subagent_other`` = the accent drained to a grey.

    Each colour's lightness is then walked away from ``backgrounds`` until it reaches ``ratio`` on every
    one (3:1 for borders, 4.5:1 for the text-safe twins). Returns ``#RRGGBB`` per role."""
    lightness, chroma, hue = to_oklch(accent)
    lo, hi = _SUBAGENT_CHROMA
    family_chroma = min(max(chroma, lo), hi)
    out = {"subagent_running": QColor(accent).name().upper()}
    for role, target in SUBAGENT_TARGET_HUES.items():
        delta = ((target - hue + 180.0) % 360.0) - 180.0
        near = abs(delta) < _SUBAGENT_NEAR_DEG
        h = target
        if near and role != "subagent_interrupted":
            h = target + math.copysign(min(_SUBAGENT_HUE_PUSH, _SUBAGENT_NEAR_DEG - abs(delta)), delta or 1.0)
        c = family_chroma * (0.85 if role == "subagent_done" else 1.0)
        start = lightness
        if role == "subagent_interrupted":
            start = lightness + (0.08 if dark else 0.04)
            if near:
                c = max(c, 0.15)
        out[role] = _reach_contrast(start, c, h, backgrounds, ratio, dark)
    out["subagent_other"] = _reach_contrast(
        lightness - (0.06 if dark else -0.06), _SUBAGENT_GREY_CHROMA, hue, backgrounds, ratio, dark
    )
    return out


def is_dark() -> bool:
    """True when the application currently follows a dark colour scheme.

    Uses ``QStyleHints.colorScheme``; when the platform reports ``Unknown`` (some Linux desktops), the
    window colour's lightness decides.
    """
    if _SCHEME_OVERRIDE is not None:
        return _SCHEME_OVERRIDE == Qt.ColorScheme.Dark
    app = QGuiApplication.instance()
    if app is None:
        return False
    scheme = QGuiApplication.styleHints().colorScheme()
    if scheme == Qt.ColorScheme.Dark:
        return True
    if scheme == Qt.ColorScheme.Light:
        return False
    return QGuiApplication.palette().color(QPalette.ColorRole.Window).lightness() < 128


def _first_family(candidates: tuple[str, ...]) -> str | None:
    available = set(QFontDatabase.families())
    return next((f for f in candidates if f in available), None)


@functools.lru_cache(maxsize=1)
def mono_family() -> str:
    """The monospace family used for code (cached; requires a Q(Gui)Application)."""
    return _first_family(MONO_FAMILIES) or QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont).family()


@functools.lru_cache(maxsize=1)
def math_family() -> str | None:
    return _first_family(MATH_FAMILIES)


def mono_font(point_size: float | None = None) -> QFont:
    font = QFont(mono_family())
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setFixedPitch(True)
    base = point_size if point_size is not None else QGuiApplication.font().pointSizeF()
    if base > 0:
        font.setPointSizeF(base)
    return font


def _mix(a: QColor, b: QColor, t: float) -> str:
    """``a`` blended toward ``b`` by ``t`` (0..1) as ``#rrggbb``."""
    r = round(a.red() + (b.red() - a.red()) * t)
    g = round(a.green() + (b.green() - a.green()) * t)
    bl = round(a.blue() + (b.blue() - a.blue()) * t)
    return QColor(r, g, bl).name()


@dataclass(frozen=True)
class RenderTheme:
    dark: bool
    text: str
    muted: str
    link: str
    base: str
    code_bg: str
    code_border: str
    inline_code_bg: str
    table_border: str
    table_header_bg: str
    quote_border: str
    hr: str
    font_point_size: float
    mono_family: str
    math_family: str | None
    pygments_style: str

    def alert_color(self, kind: str) -> str:
        light, dark = _ALERT_COLORS.get(kind, _ALERT_COLORS["note"])
        return dark if self.dark else light

    def alert_bg(self, kind: str) -> str:
        return _mix(QColor(self.base), QColor(self.alert_color(kind)), 0.10 if self.dark else 0.06)

    @property
    def cache_key(self) -> tuple:
        return (self.dark, self.text, self.base, self.link, self.font_point_size, self.mono_family)


#: Pygments styles per scheme (both ship with Pygments >= 2.14).
LIGHT_PYGMENTS_STYLE = "default"
DARK_PYGMENTS_STYLE = "github-dark"


def current_theme(dark: bool | None = None) -> RenderTheme:
    """Snapshot the application palette. ``dark`` overrides the detected scheme (e.g. for previews)."""
    use_dark = is_dark() if dark is None else dark
    fixed = palette(use_dark)
    pal = QGuiApplication.palette() if QGuiApplication.instance() is not None else QPalette()
    base = pal.color(QPalette.ColorRole.Base)
    text = pal.color(QPalette.ColorRole.Text)
    # The palette may disagree with an explicit ``dark`` override (preview of the other scheme):
    # then use the fixed document colours for that scheme rather than unreadable text-on-base pairs.
    if (base.lightness() < 128) != use_dark:
        base, text = QColor(fixed.doc_base), QColor(fixed.doc_text)
    font_pt = QGuiApplication.font().pointSizeF() if QGuiApplication.instance() is not None else 10.0
    return RenderTheme(
        dark=use_dark,
        text=text.name(),
        muted=fixed.muted,
        link=fixed.accent,
        base=base.name(),
        code_bg=fixed.code_bg,
        code_border=fixed.code_border,
        inline_code_bg=fixed.code_border if not use_dark else fixed.user_bubble,
        table_border=_mix(base, text, 0.25 if use_dark else 0.20),
        table_header_bg=fixed.code_bg,
        quote_border=fixed.code_border if not use_dark else _mix(base, text, 0.30),
        hr=_mix(base, text, 0.22),
        font_point_size=font_pt if font_pt > 0 else 10.0,
        mono_family=mono_family() if QGuiApplication.instance() is not None else "monospace",
        math_family=math_family() if QGuiApplication.instance() is not None else None,
        pygments_style=DARK_PYGMENTS_STYLE if use_dark else LIGHT_PYGMENTS_STYLE,
    )


# ------------------------------------------------------------------------- palette variants (JSON)
#: ``SCIGENT_QT_PALETTE=<name>`` selects ``palettes/<name>.json``; unset / empty = the built-in values.
PALETTE_ENV: Final = "SCIGENT_QT_PALETTE"
#: One JSON file per variant (schema: ``palettes/README.md``). Data loaded by this module, so it is a
#: colour home like this file (the colour-literal guard scans ``*.py`` only).
PALETTES_DIR: Final[Path] = Path(__file__).with_name("palettes")
#: The schemes the animated mark knows (:func:`logo_orbit_colors`).
LOGO_SCHEMES: Final[tuple[str, ...]] = ("warm", "accent")
#: The two per-scheme sections a variant may carry, keyed like the ``dark`` flag of :class:`ThemePalette`.
PALETTE_SCHEMES: Final[tuple[str, ...]] = ("light", "dark")

_log = logging.getLogger(__name__)
_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_TOP_KEYS: Final = frozenset({"name", "description", "logo_scheme", "light", "dark"})

# The built-in values, captured before any variant is applied (a variant always starts from these).
_BASE_LIGHT: Final = LIGHT
_BASE_DARK: Final = DARK
_BASE_STATUS: Final = dict(STATUS_COLORS)
_BASE_STATUS_TEXT: Final = dict(STATUS_TEXT_COLORS)
_BASE_FLASH: Final = dict(FLASH_COLORS)

#: Per-scheme section -> the keys it may override.
PALETTE_SECTIONS: Final[dict[str, tuple[str, ...]]] = {
    "palette": tuple(f.name for f in dataclasses.fields(ThemePalette) if f.name != "dark"),
    "status": tuple(_BASE_STATUS),
    "status_text": tuple(_BASE_STATUS_TEXT),
    "flash": tuple(_BASE_FLASH),
}


class PaletteError(ValueError):
    """A palette variant file is missing, unreadable or does not match the schema."""


@dataclass(frozen=True)
class ResolvedPalette:
    """Every colour a variant yields: the built-in values with the variant's overrides laid on top."""

    name: str | None
    light: ThemePalette
    dark: ThemePalette
    status: dict[str, tuple[str, str]]
    status_text: dict[str, tuple[str, str]]
    flash: dict[str, tuple[str, str]]
    logo_scheme: str | None  # None: the caller's default (``shell/logo_orbit.DEFAULT_SCHEME``)


def available_palettes() -> tuple[str, ...]:
    """The variant names shipped in :data:`PALETTES_DIR` (file stems, sorted)."""
    if not PALETTES_DIR.is_dir():
        return ()
    return tuple(sorted(p.stem for p in PALETTES_DIR.glob("*.json")))


def validate_palette_data(data: Any, name: str) -> dict[str, Any]:
    """Check one variant's parsed JSON against the schema; returns it, or raises :class:`PaletteError`."""
    where = f"palette {name!r}"
    if not isinstance(data, dict):
        raise PaletteError(f"{where}: the top level must be an object")
    unknown = set(data) - _TOP_KEYS
    if unknown:
        raise PaletteError(f"{where}: unknown keys {sorted(unknown)}; allowed {sorted(_TOP_KEYS)}")
    if data.get("name") != name:
        raise PaletteError(f"{where}: 'name' must be present and equal the file stem {name!r}")
    if not isinstance(data.get("description", ""), str):
        raise PaletteError(f"{where}: 'description' must be a string")
    logo = data.get("logo_scheme")
    if logo is not None and logo not in LOGO_SCHEMES:
        raise PaletteError(f"{where}: 'logo_scheme' must be one of {list(LOGO_SCHEMES)}, got {logo!r}")
    for scheme in PALETTE_SCHEMES:
        block = data.get(scheme, {})
        if not isinstance(block, dict):
            raise PaletteError(f"{where}: '{scheme}' must be an object")
        bad_sections = set(block) - set(PALETTE_SECTIONS)
        if bad_sections:
            raise PaletteError(
                f"{where}: '{scheme}' has unknown sections {sorted(bad_sections)}; allowed {list(PALETTE_SECTIONS)}"
            )
        for section, entries in block.items():
            if not isinstance(entries, dict):
                raise PaletteError(f"{where}: '{scheme}.{section}' must be an object")
            allowed = PALETTE_SECTIONS[section]
            for key, value in entries.items():
                if key not in allowed:
                    raise PaletteError(f"{where}: '{scheme}.{section}.{key}' is not one of {list(allowed)}")
                if not isinstance(value, str) or not _HEX_RE.match(value):
                    raise PaletteError(f"{where}: '{scheme}.{section}.{key}' must be '#RRGGBB', got {value!r}")
    return data


def load_palette_data(name: str) -> dict[str, Any]:
    """Read and validate ``palettes/<name>.json`` (raises :class:`PaletteError`)."""
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise PaletteError(f"palette name {name!r} must match {_NAME_RE.pattern}")
    path = PALETTES_DIR / f"{name}.json"
    if not path.is_file():
        raise PaletteError(f"no palette {name!r} ({path}); available: {list(available_palettes())}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PaletteError(f"palette {name!r}: cannot read {path}: {exc}") from exc
    return validate_palette_data(data, name)


def resolve_palette(data: Mapping[str, Any] | None) -> ResolvedPalette:
    """The built-in values with a (validated) variant laid on top; ``None`` = the built-in values.

    Status ``running`` is the accent: when a scheme overrides ``palette.accent`` but not that status /
    status-text entry, it follows the new accent. The ``subagent_*`` roles a file does not name are
    derived from the scheme's (final) accent (:func:`derive_subagent_family`; 3:1 on ``surface`` and
    ``window_base`` for ``status``, 4.5:1 for ``status_text``).
    """
    status, status_text, flash = dict(_BASE_STATUS), dict(_BASE_STATUS_TEXT), dict(_BASE_FLASH)
    schemes = {"light": _BASE_LIGHT, "dark": _BASE_DARK}
    data = data or {}
    for scheme in PALETTE_SCHEMES:
        block = data.get(scheme) or {}
        half = 1 if scheme == "dark" else 0
        fields = dict(block.get("palette") or {})
        if fields:
            schemes[scheme] = dataclasses.replace(schemes[scheme], **fields)
        t = schemes[scheme]
        backgrounds = (t.surface, t.window_base)
        derived = {
            "status": derive_subagent_family(t.accent, backgrounds, dark=half == 1, ratio=3.05),
            "status_text": derive_subagent_family(t.accent, backgrounds, dark=half == 1, ratio=4.6),
        }
        for table, section in ((status, "status"), (status_text, "status_text"), (flash, "flash")):
            entries = dict(block.get(section) or {})
            if section != "flash" and "accent" in fields:
                entries.setdefault("running", fields["accent"])
            if section != "flash":
                # the Subagents family follows the scheme's accent unless the file names a role itself
                for role, value in derived[section].items():
                    entries.setdefault(role, value)
            for key, value in entries.items():
                pair = list(table[key])
                pair[half] = value
                table[key] = (pair[0], pair[1])
    return ResolvedPalette(
        name=data.get("name"),
        light=schemes["light"],
        dark=schemes["dark"],
        status=status,
        status_text=status_text,
        flash=flash,
        logo_scheme=data.get("logo_scheme"),
    )


_ACTIVE: ResolvedPalette = resolve_palette(None)
_REQUESTED: str | None = None  # the last name asked for (so a bad name warns once, not per scheme change)


def _install(resolved: ResolvedPalette) -> None:
    """Make ``resolved`` the module's colours. The status / flash dicts are updated IN PLACE (modules
    hold references to them); ``LIGHT`` / ``DARK`` are rebound, so read them as ``theme.LIGHT`` (or via
    :func:`palette`) rather than ``from theme import LIGHT``, which freezes the import-time value."""
    global LIGHT, DARK, _ACTIVE
    LIGHT, DARK = resolved.light, resolved.dark
    for table, values in ((STATUS_COLORS, resolved.status), (STATUS_TEXT_COLORS, resolved.status_text)):
        table.update(values)
    FLASH_COLORS.update(resolved.flash)
    _ACTIVE = resolved


def apply_palette_variant(name: str | None) -> str | None:
    """Switch to the variant ``name`` (``None`` / ``""`` = the built-in values); returns the active name.

    An unknown or invalid variant logs a warning and falls back to the built-in values (returns
    ``None``). Widgets pick the change up on the next ``app.apply_color_scheme`` (which also re-reads
    :data:`PALETTE_ENV`); the logo scheme default is read when ``shell/logo_orbit`` is imported.
    """
    global _REQUESTED
    _REQUESTED = (name or "").strip() or None
    if _REQUESTED is None:
        _install(resolve_palette(None))
        return None
    try:
        resolved = resolve_palette(load_palette_data(_REQUESTED))
    except PaletteError as exc:
        message = f"{PALETTE_ENV}={_REQUESTED!r} ignored, using the built-in palette: {exc}"
        _log.warning(message)
        warnings.warn(message, RuntimeWarning, stacklevel=2)
        _install(resolve_palette(None))
        return None
    _install(resolved)
    return resolved.name


#: The app's palette when :data:`PALETTE_ENV` is unset (user, 2026-12-23: champagne in light and dark,
#: matching the gold logo). ``SCIGENT_QT_PALETTE=builtin`` (or ``none``) selects the built-in indigo values.
DEFAULT_PALETTE: Final = "champagne"
_BUILTIN_NAMES: Final = frozenset({"builtin", "none"})


def requested_palette() -> str | None:
    """The palette the environment asks for: :data:`PALETTE_ENV`, else :data:`DEFAULT_PALETTE`; ``None``
    means the built-in values."""
    name = os.environ.get(PALETTE_ENV, "").strip() or DEFAULT_PALETTE
    return None if name.lower() in _BUILTIN_NAMES else name


def sync_palette_from_env() -> str | None:
    """Apply :data:`PALETTE_ENV` if it changed since the last call (cheap; ``apply_color_scheme`` calls it)."""
    requested = requested_palette()
    if requested != _REQUESTED:
        return apply_palette_variant(requested)
    return active_palette_name()


def active_palette_name() -> str | None:
    """The applied variant's name, or ``None`` for the built-in palette."""
    return _ACTIVE.name


def logo_scheme(default: str = "warm") -> str:
    """The animated mark's colour scheme: the active variant's ``logo_scheme``, else ``default``."""
    return _ACTIVE.logo_scheme or default


sync_palette_from_env()

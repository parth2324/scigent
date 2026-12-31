"""Widget chrome shared by every Qt surface: button variants, focus ring, rounded cards, glyph icons.

UI_POLISH §4 and UI_PHASE_B §2.2. Colours come from :mod:`rendering.theme` (the one colour home) and
geometry from ``theme.SHAPE``; this module imports nothing else of the package but :mod:`flash`.

* :func:`set_variant` — opt a widget into one of the app-stylesheet variants (``flat``, ``icon``,
  ``primary``, ``chip``, ``danger`` for buttons; ``bare`` for text inputs). Buttons also get a
  keyboard-only :class:`FocusRing`.
* :func:`set_dimmed` — the "nothing to send" look of a primary button. It never disables the widget,
  so a dimmed button still takes a long press (UI_PHASE_B §1 #12).
* :func:`paint_rounded_card` — the antialiased, half-pixel-inset, device-pixel-snapped rounded rect
  that panes, cards and the splash share.
* :func:`glyph_path` / :func:`render_glyph` / :func:`glyph_icon` — the code-drawn icon set
  (:data:`GLYPH_NAMES`), including the four throttle-mode glyphs (:data:`THROTTLE_GLYPHS`). Paths are
  fill-only: strokes are pre-stroked with round caps, so one ``fillPath`` paints any glyph at any size.
  Whoever holds a ``glyph_icon`` rebuilds it on ``ApplicationPaletteChange``; this module is pure.
* :func:`glyph_svg_file` — a glyph written once as a tiny SVG file in a temp cache, for the one place
  that needs a file (a QSS ``image: url(...)``: the app stylesheet's combo-box chevron).
* :func:`install_combo_chrome` — the app-wide hook that lets the stylesheet round every ``QComboBox``
  popup (a translucent popup container, a styled item delegate). ``apply_app_stylesheet`` installs it.
"""

from __future__ import annotations

import functools
import hashlib
import tempfile
from pathlib import Path
from typing import Final, Literal

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QIcon,
    QImage,
    QPainter,
    QPainterPath,
    QPainterPathStroker,
    QPaintEvent,
    QPen,
    QPixmap,
    QTransform,
)
from PySide6.QtWidgets import QAbstractButton, QApplication, QComboBox, QStyledItemDelegate, QWidget

from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.rendering.theme import SHAPE

__all__ = [
    "GLYPH_NAMES",
    "THROTTLE_GLYPHS",
    "VARIANTS",
    "FocusRing",
    "GlyphRole",
    "glyph_icon",
    "glyph_path",
    "glyph_svg",
    "glyph_svg_file",
    "install_combo_chrome",
    "install_focus_ring",
    "paint_rounded_card",
    "render_glyph",
    "set_dimmed",
    "set_glyph",
    "set_variant",
    "throttle_glyph_name",
]

# ----------------------------------------------------------------------------------- variants
VARIANTS: Final = frozenset({"flat", "icon", "primary", "chip", "danger", "bare"})
_FOCUS_RING_ATTR = "_scigent_focus_ring"


def _body_radius(variant: str) -> float:
    if variant == "primary":
        return SHAPE.radius_primary
    if variant == "chip":
        return SHAPE.radius_chip
    return SHAPE.radius_button


def _repolish(w: QWidget) -> None:
    # Re-fetch the style after unpolish: under an app stylesheet a widget with its own style gets a
    # per-widget QStyleSheetStyle proxy that unpolish may delete (holding it across both calls crashes).
    w.style().unpolish(w)
    w.style().polish(w)
    w.update()


def set_variant(w: QWidget, variant: str) -> None:
    """Set the ``variant`` property the app stylesheet keys on, and re-polish ``w``.

    Buttons (any ``QAbstractButton``) also get :func:`install_focus_ring` with the variant's body
    radius, and ``autoRaise`` where the widget has it: the flat-at-rest fallback when the stylesheet is
    off (``SCIGENT_QT_NO_STYLESHEET=1``).
    """
    if variant not in VARIANTS:
        raise ValueError(f"unknown variant {variant!r}; expected one of {sorted(VARIANTS)}")
    w.setProperty("variant", variant)
    if isinstance(w, QAbstractButton) and variant != "bare":
        if variant in ("flat", "icon", "danger") and hasattr(w, "setAutoRaise"):
            w.setAutoRaise(True)
        install_focus_ring(w, _body_radius(variant))
    _repolish(w)


def set_dimmed(w: QWidget, dimmed: bool) -> None:
    """Set the ``dimmed`` property (``[variant="primary"][dimmed="true"]`` paints ``accent_disabled``).

    Never calls ``setEnabled``: a disabled button receives no mouse events, so it could not be
    long-pressed. The caller makes a dimmed click a no-op.
    """
    dimmed = bool(dimmed)
    if bool(w.property("dimmed")) == dimmed and w.property("dimmed") is not None:
        return
    w.setProperty("dimmed", dimmed)
    _repolish(w)


# --------------------------------------------------------------------------------- focus ring
_KEYBOARD_REASONS: Final = frozenset(
    {Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason, Qt.FocusReason.ShortcutFocusReason}
)


class FocusRing(QWidget):
    """A child overlay that draws the keyboard-focus ring ABOVE its widget (UI_POLISH §4.4).

    Shown only for keyboard focus (Tab / Backtab / shortcut): ``:focus-visible`` behaviour, so a mouse
    click never leaves a ring behind. Hidden on focus out and on any mouse press. Geometry follows the
    target's rect; the ring is ``SHAPE.focus_ring`` wide in the accent, at radius = body radius +
    ``SHAPE.focus_gap``. The 3 px QSS button margin keeps the ring clear of the body.

    Pop-over round trip: a pop-over takes focus and gives it back with ``PopupFocusReason``, which is
    not a keyboard reason. When the ring was showing as the pop-over took focus, the focus that the
    pop-over hands back counts as keyboard focus and the ring comes back; a mouse press on the target,
    or any other focus change, forgets that.
    """

    def __init__(self, target: QWidget, radius: float) -> None:
        super().__init__(target)
        self.target = target
        self.radius = float(radius)
        self.setObjectName("scigentFocusRing")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setGeometry(target.rect())
        #: The ring was showing when a pop-over took focus: show it again when focus comes back.
        self._resume_after_popup = False
        target.installEventFilter(self)
        self.hide()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        if obj is self.target:
            kind = event.type()
            if kind == QEvent.Type.Resize:
                self.setGeometry(self.target.rect())
            elif kind == QEvent.Type.FocusIn:
                reason = event.reason()
                resume = reason == Qt.FocusReason.PopupFocusReason and self._resume_after_popup
                self._resume_after_popup = False
                if (reason in _KEYBOARD_REASONS or resume) and self.target.isEnabled():
                    self.setGeometry(self.target.rect())
                    self.raise_()
                    self.show()
                else:
                    self.hide()
            elif kind == QEvent.Type.FocusOut:
                popup = event.reason() == Qt.FocusReason.PopupFocusReason or QApplication.activePopupWidget()
                if not popup:
                    self._resume_after_popup = False
                elif self.isVisible():
                    self._resume_after_popup = True  # (a second focus-out for the same pop-over keeps it)
                self.hide()
            elif kind == QEvent.Type.MouseButtonPress:
                self._resume_after_popup = False
                self.hide()
            elif kind == QEvent.Type.Hide:
                self.hide()
            elif kind == QEvent.Type.EnabledChange and not self.target.isEnabled():
                self.hide()
        return False

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        p = QPainter(self)
        try:
            paint_rounded_card(
                p,
                QRectF(self.rect()),
                fill=None,
                border=theme.accent_color(),
                width=SHAPE.focus_ring,
                radius=self.radius + SHAPE.focus_gap,
            )
        finally:
            p.end()


def install_focus_ring(w: QWidget, radius: float) -> FocusRing:
    """Give ``w`` a keyboard-only :class:`FocusRing` (idempotent: a second call updates the radius)."""
    ring = getattr(w, _FOCUS_RING_ATTR, None)
    if isinstance(ring, FocusRing):
        ring.radius = float(radius)
        ring.update()
        return ring
    ring = FocusRing(w, radius)
    setattr(w, _FOCUS_RING_ATTR, ring)
    return ring


# ------------------------------------------------------------------------------ rounded cards
def paint_rounded_card(
    p: QPainter,
    rect: QRectF,
    *,
    fill: QColor | None,
    border: QColor | None,
    width: float,
    radius: float,
) -> None:
    """Fill and/or stroke a rounded rect INSIDE ``rect`` (antialiased; the painter state is restored).

    The border width is snapped to whole device pixels (:func:`theme.snap_px`) and the rect is inset
    by half of it, so the stroke lands crisply inside ``rect`` and nothing is painted outside it.
    """
    device = p.device()
    dpr = device.devicePixelRatioF() if device is not None else 1.0
    rect = QRectF(rect)
    p.save()
    try:
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        stroke = border is not None and width > 0
        w = theme.snap_px(width, dpr) if stroke else 0.0
        r = rect.adjusted(w / 2, w / 2, -w / 2, -w / 2) if stroke else rect
        rad = max(0.0, float(radius) - w / 2)
        p.setPen(QPen(QColor(border), w) if stroke else Qt.PenStyle.NoPen)
        p.setBrush(QColor(fill) if fill is not None else Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(r, rad, rad)
    finally:
        p.restore()


# ------------------------------------------------------------------------------------- glyphs
GLYPH_NAMES: Final[frozenset[str]] = frozenset(
    {
        "send",
        "stop",
        "attach",
        "close",
        "more",
        "plus",
        "arrow_down",
        "chevron_left",
        "chevron_right",
        "expand",
        "collapse",
        "view_graph",
        "view_list",
        "open",
        "play",
        "refresh",
        "copy",
        "check",
        "menu",
        "minimize",
        "maximize",
        "restore",
        "minus",
        "history",
        "export",
        "fit",
        "tree",
        "throttle_step",
        "throttle_plan",
        "throttle_checkpoint",
        "throttle_auto",
    }
)
#: Index == ``contracts.ThrottleMode`` int (0 step-by-step, 1 plan first, 2 checkpoints, 3 autonomous).
THROTTLE_GLYPHS: Final[tuple[str, str, str, str]] = (
    "throttle_step",
    "throttle_plan",
    "throttle_checkpoint",
    "throttle_auto",
)
GlyphRole = Literal["muted", "text", "accent", "on_accent", "danger"]
_ROLES: Final = ("muted", "text", "accent", "on_accent", "danger")

#: Design box: every glyph is drawn in 24 x 24 units, then scaled to the requested size.
_UNIT: Final = 24.0
#: Line glyphs: 2.2 units == 1.8 px at the 20 px primary glyph (UI_POLISH §4.2).
_LINE: Final = 2.2


def throttle_glyph_name(mode: int) -> str:
    """The glyph for throttle mode ``mode`` (0..3); ``ValueError`` outside that range."""
    try:
        m = int(mode)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"throttle mode must be an int 0..3, got {mode!r}") from exc
    if not 0 <= m < len(THROTTLE_GLYPHS):
        raise ValueError(f"throttle mode must be 0..3, got {mode!r}")
    return THROTTLE_GLYPHS[m]


class _Ink:
    """Accumulates fill-only geometry: strokes go through ``QPainterPathStroker`` (round caps)."""

    def __init__(self) -> None:
        self.path = QPainterPath()
        self.path.setFillRule(Qt.FillRule.WindingFill)

    def _add(self, shape: QPainterPath) -> None:
        self.path = self.path.united(shape)

    def stroke(self, points: list[tuple[float, float]], width: float = _LINE) -> None:
        line = QPainterPath(QPointF(*points[0]))
        for pt in points[1:]:
            line.lineTo(QPointF(*pt))
        self.stroke_path(line, width)

    def stroke_path(self, path: QPainterPath, width: float = _LINE) -> None:
        stroker = QPainterPathStroker()
        stroker.setWidth(width)
        stroker.setCapStyle(Qt.PenCapStyle.RoundCap)
        stroker.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        self._add(stroker.createStroke(path))

    def polygon(self, points: list[tuple[float, float]]) -> None:
        poly = QPainterPath(QPointF(*points[0]))
        for pt in points[1:]:
            poly.lineTo(QPointF(*pt))
        poly.closeSubpath()
        self._add(poly)

    def dot(self, x: float, y: float, r: float) -> None:
        circle = QPainterPath()
        circle.addEllipse(QPointF(x, y), r, r)
        self._add(circle)

    def rounded(self, x: float, y: float, w: float, h: float, r: float) -> None:
        box = QPainterPath()
        box.addRoundedRect(QRectF(x, y, w, h), r, r)
        self._add(box)


def _g_send(ink: _Ink) -> None:
    ink.stroke([(12, 19), (12, 5)])
    ink.stroke([(6, 11), (12, 5), (18, 11)])


def _g_stop(ink: _Ink) -> None:
    """Running (stop): a rounded-square OUTLINE (user design, branding/throttle/running-stop.svg)."""
    box = QPainterPath()
    box.addRoundedRect(QRectF(3.5, 3.5, 17, 17), 4.5, 4.5)
    ink.stroke_path(box, _LINE)


def _g_attach(ink: _Ink) -> None:  # a paper clip
    clip = QPainterPath(QPointF(15.5, 8))
    clip.lineTo(15.5, 15.5)
    clip.arcTo(QRectF(8.5, 12, 7, 7), 0, -180)
    clip.lineTo(8.5, 6.5)
    clip.arcTo(QRectF(8.5, 3.5, 5, 5), 180, -180)
    clip.lineTo(13.5, 15)
    ink.stroke_path(clip, 2.0)


def _g_close(ink: _Ink) -> None:
    ink.stroke([(7, 7), (17, 17)])
    ink.stroke([(17, 7), (7, 17)])


def _g_more(ink: _Ink) -> None:
    for x in (6, 12, 18):
        ink.dot(x, 12, 1.9)


def _g_plus(ink: _Ink) -> None:
    ink.stroke([(12, 6), (12, 18)])
    ink.stroke([(6, 12), (18, 12)])


def _g_chevron_left(ink: _Ink) -> None:
    ink.stroke([(14.5, 6), (8.5, 12), (14.5, 18)])


def _g_chevron_right(ink: _Ink) -> None:
    ink.stroke([(9.5, 6), (15.5, 12), (9.5, 18)])


def _g_arrow_down(ink: _Ink) -> None:
    ink.stroke([(12, 5), (12, 18.5)])
    ink.stroke([(6.5, 13), (12, 18.5), (17.5, 13)])


def _g_expand(ink: _Ink) -> None:  # chevron down: open the section
    ink.stroke([(6, 9.5), (12, 15.5), (18, 9.5)])


def _g_collapse(ink: _Ink) -> None:  # chevron up
    ink.stroke([(6, 14.5), (12, 8.5), (18, 14.5)])


def _g_view_graph(ink: _Ink) -> None:  # a root on the left fanning out to two children (grows right)
    ink.rounded(2.5, 9, 6, 6, 1.5)
    ink.rounded(15.5, 3, 6, 6, 1.5)
    ink.rounded(15.5, 15, 6, 6, 1.5)
    ink.stroke([(8.5, 12), (12, 12), (12, 6), (15.5, 6)], 1.8)
    ink.stroke([(12, 12), (12, 18), (15.5, 18)], 1.8)


def _g_view_list(ink: _Ink) -> None:
    for y in (6.5, 12, 17.5):
        ink.dot(5, y, 1.6)
        ink.stroke([(9.5, y), (19.5, y)], 2.0)


def _g_open(ink: _Ink) -> None:  # a transcript page: a rounded sheet with three text lines
    sheet = QPainterPath()
    sheet.addRoundedRect(QRectF(5, 3, 14, 18), 2.5, 2.5)
    ink.stroke_path(sheet, 2.0)
    for y, x2 in ((8.5, 15), (12.5, 15), (16.5, 12.5)):
        ink.stroke([(9, y), (x2, y)], 1.8)


def _g_play(ink: _Ink) -> None:  # resume: one filled right-pointing triangle
    ink.polygon([(7, 4.5), (19, 12), (7, 19.5)])


def _g_refresh(ink: _Ink) -> None:  # an open circular arrow, clockwise, head at the top right
    arc = QPainterPath()
    rect = QRectF(5, 5, 14, 14)
    arc.arcMoveTo(rect, 40)
    arc.arcTo(rect, 40, 290)
    ink.stroke_path(arc, _LINE)
    ink.polygon([(19.6, 3.6), (19.8, 10.2), (13.4, 9.0)])


def _g_copy(ink: _Ink) -> None:  # two overlapping rounded sheets: the back one peeks out top-left
    front = QPainterPath()
    front.addRoundedRect(QRectF(9, 9, 11.5, 11.5), 2.5, 2.5)
    ink.stroke_path(front, 2.0)
    ink.stroke([(15, 5.5), (15, 5.0), (13.5, 3.5), (6, 3.5), (3.5, 6), (3.5, 13.5), (5.0, 15), (5.5, 15)], 2.0)


def _g_check(ink: _Ink) -> None:  # copied / done: a tick
    ink.stroke([(5, 12.5), (10, 17.5), (19, 7)])


def _g_menu(ink: _Ink) -> None:  # three lines: the window menu (the pop-over of every action)
    for y in (7, 12, 17):
        ink.stroke([(5, y), (19, y)])


def _g_minimize(ink: _Ink) -> None:  # window button: one low line
    ink.stroke([(6.5, 12), (17.5, 12)], 1.4)


def _g_maximize(ink: _Ink) -> None:  # window button: one square outline
    box = QPainterPath()
    box.addRoundedRect(QRectF(6.5, 6.5, 11, 11), 1.5, 1.5)
    ink.stroke_path(box, 1.4)


def _g_restore(ink: _Ink) -> None:  # window button: a square with a second one peeking out top-right
    box = QPainterPath()
    box.addRoundedRect(QRectF(6, 8.5, 9.5, 9.5), 1.5, 1.5)
    ink.stroke_path(box, 1.4)
    ink.stroke([(9, 8.5), (9, 6), (18, 6), (18, 15), (15.5, 15)], 1.4)


def _g_minus(ink: _Ink) -> None:  # zoom out: the plus glyph's bar alone (same weight, same length)
    ink.stroke([(6, 12), (18, 12)])


def _g_history(ink: _Ink) -> None:  # back in time: a clock face whose open rim turns anticlockwise
    arc = QPainterPath()  # the refresh arrow mirrored: the head sits at the top left
    rect = QRectF(5, 5, 14, 14)
    arc.arcMoveTo(rect, 140)
    arc.arcTo(rect, 140, -290)
    ink.stroke_path(arc, _LINE)
    ink.polygon([(4.4, 3.6), (4.2, 10.2), (10.6, 9.0)])
    ink.stroke([(12, 8.5), (12, 12), (14.8, 13.8)], 2.0)


def _g_export(ink: _Ink) -> None:  # an arrow leaving an open tray (unlike send: the tray says "out of here")
    ink.stroke([(4.5, 14), (4.5, 19.5), (19.5, 19.5), (19.5, 14)], 2.0)
    ink.stroke([(12, 15), (12, 3.5)])
    ink.stroke([(7.5, 8), (12, 3.5), (16.5, 8)])


def _g_fit(ink: _Ink) -> None:  # fit the view: four corner brackets framing the whole
    for pts in (
        [(4, 9), (4, 4), (9, 4)],
        [(15, 4), (20, 4), (20, 9)],
        [(20, 15), (20, 20), (15, 20)],
        [(9, 20), (4, 20), (4, 15)],
    ):
        ink.stroke(pts, 2.0)


def _g_tree(ink: _Ink) -> None:  # a folder tree: a parent with two indented children on one trunk
    ink.rounded(3, 2.5, 6, 6, 1.5)
    ink.rounded(14.5, 9.5, 7, 5, 1.5)
    ink.rounded(14.5, 15.5, 7, 5, 1.5)
    ink.stroke([(6, 8.5), (6, 18), (14.5, 18)], 1.8)
    ink.stroke([(6, 12), (14.5, 12)], 1.8)


# Throttle glyphs: the user's approved design (2026-12-22). branding/throttle/*.svg are the
# reference drawings and tests/qt/test_throttle_glyphs.py checks these paths against them. Every
# throttle glyph is the same up-arrow over an OPEN cup (left wall + bottom, no right wall) plus a
# small mode mark on its right. The SVGs are 24 units tall and up to 28 wide; they are drawn here
# in SVG units, then scaled by ONE factor (so the arrow is the same size in every mode) and centred.
_SVG_MAX_W: Final = 28.0  # plan-first, the widest (viewBox 1..29)
_SVG_SCALE: Final = _UNIT / _SVG_MAX_W


def _svg_line(pts: list[tuple[float, float]], *, closed: bool = False) -> QPainterPath:
    line = QPainterPath(QPointF(*pts[0]))
    for pt in pts[1:]:
        line.lineTo(QPointF(*pt))
    if closed:
        line.closeSubpath()
    return line


def _svg_cup() -> QPainterPath:
    """``M2.5 13.5v4.5a3.5 3.5 0 0 0 3.5 3.5H16``: left wall, rounded corner, bottom."""
    cup = QPainterPath(QPointF(2.5, 13.5))
    cup.lineTo(2.5, 18.0)
    cup.arcTo(QRectF(2.5, 14.5, 7.0, 7.0), 180.0, 90.0)
    cup.lineTo(16.0, 21.5)
    return cup


def _svg_glyph(ink: _Ink, x0: float, width: float, parts: list[QPainterPath]) -> None:
    """Stroke ``parts`` (SVG units, viewBox ``x0 0 width 24``) at 2.2, scale and centre into 24 x 24."""
    s = _SVG_SCALE
    tx = (_UNIT - width * s) / 2.0 - x0 * s
    ty = (_UNIT - 24.0 * s) / 2.0
    xf = QTransform(s, 0.0, 0.0, s, tx, ty)
    for part in parts:
        stroker = QPainterPathStroker()
        stroker.setWidth(_LINE)
        stroker.setCapStyle(Qt.PenCapStyle.RoundCap)
        stroker.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        ink._add(xf.map(stroker.createStroke(part)))


_ARROW: Final = ((9.5, 17.0), (9.5, 3.0))
_HEAD: Final = ((4.5, 8.0), (9.5, 3.0), (14.5, 8.0))


def _g_throttle_step(ink: _Ink) -> None:
    """Step-by-step: the arrow stops under a bar (one step, then stop). step-by-step.svg."""
    _svg_glyph(
        ink,
        1.0,
        17.0,
        [
            _svg_line([(4.5, 2.2), (14.5, 2.2)]),
            _svg_line([(9.5, 17.5), (9.5, 7.2)]),
            _svg_line([(5.0, 11.7), (9.5, 7.2), (14.0, 11.7)]),
            _svg_cup(),
        ],
    )


def _g_throttle_plan(ink: _Ink) -> None:
    """Plan first: arrow + a two-row checklist. plan-first.svg."""
    _svg_glyph(
        ink,
        1.0,
        28.0,
        [
            _svg_line(list(_ARROW)),
            _svg_line(list(_HEAD)),
            _svg_cup(),
            _svg_line([(18.2, 10.6), (19.6, 12.0), (22.2, 9.2)]),
            _svg_line([(18.2, 15.8), (19.6, 17.2), (22.2, 14.4)]),
            _svg_line([(24.0, 10.8), (27.0, 10.8)]),
            _svg_line([(24.0, 16.0), (27.0, 16.0)]),
        ],
    )


def _g_throttle_checkpoint(ink: _Ink) -> None:
    """Checkpoints: arrow + a diamond (a waypoint). checkpoints.svg."""
    _svg_glyph(
        ink,
        1.0,
        27.0,
        [
            _svg_line(list(_ARROW)),
            _svg_line(list(_HEAD)),
            _svg_cup(),
            _svg_line([(22.4, 10.3), (26.0, 13.9), (22.4, 17.5), (18.8, 13.9)], closed=True),
        ],
    )


def _g_throttle_auto(ink: _Ink) -> None:
    """Autonomous: arrow + a small double chevron (fast-forward). autonomous.svg."""
    _svg_glyph(
        ink,
        1.0,
        26.0,
        [
            _svg_line(list(_ARROW)),
            _svg_line(list(_HEAD)),
            _svg_cup(),
            _svg_line([(18.2, 10.4), (21.2, 13.5), (18.2, 16.6)]),
            _svg_line([(22.0, 10.4), (25.0, 13.5), (22.0, 16.6)]),
        ],
    )


_DRAW: Final = {
    "send": _g_send,
    "stop": _g_stop,
    "attach": _g_attach,
    "close": _g_close,
    "more": _g_more,
    "plus": _g_plus,
    "chevron_left": _g_chevron_left,
    "chevron_right": _g_chevron_right,
    "arrow_down": _g_arrow_down,
    "expand": _g_expand,
    "collapse": _g_collapse,
    "view_graph": _g_view_graph,
    "view_list": _g_view_list,
    "open": _g_open,
    "play": _g_play,
    "refresh": _g_refresh,
    "copy": _g_copy,
    "check": _g_check,
    "menu": _g_menu,
    "minimize": _g_minimize,
    "maximize": _g_maximize,
    "restore": _g_restore,
    "minus": _g_minus,
    "history": _g_history,
    "export": _g_export,
    "fit": _g_fit,
    "tree": _g_tree,
    "throttle_step": _g_throttle_step,
    "throttle_plan": _g_throttle_plan,
    "throttle_checkpoint": _g_throttle_checkpoint,
    "throttle_auto": _g_throttle_auto,
}
assert set(_DRAW) == GLYPH_NAMES  # noqa: S101 - import-time consistency of the table


@functools.lru_cache(maxsize=64)
def _unit_path(name: str) -> QPainterPath:
    ink = _Ink()
    _DRAW[name](ink)
    return ink.path.simplified()


def glyph_path(name: str, size: float) -> QPainterPath:
    """Fill-only geometry of glyph ``name`` in a ``size`` x ``size`` box (``ValueError`` if unknown)."""
    if name not in GLYPH_NAMES:
        raise ValueError(f"unknown glyph {name!r}")
    scale = float(size) / _UNIT
    path = QPainterPath(_unit_path(name))  # a copy: callers may mutate it
    if scale == 1.0:
        return path
    return QTransform.fromScale(scale, scale).map(path)


def render_glyph(name: str, size: int, color: QColor, *, dpr: float = 1.0) -> QImage:
    """Glyph ``name`` filled with ``color`` on transparent: a ``size*dpr`` square image at ``dpr``."""
    dpr = dpr if dpr and dpr > 0 else 1.0
    px = max(1, round(size * dpr))
    img = QImage(px, px, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    img.setDevicePixelRatio(dpr)
    path = glyph_path(name, size)
    p = QPainter(img)
    try:
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.fillPath(path, QColor(color))
    finally:
        p.end()
    return img


def glyph_svg(name: str, size: int, color: QColor) -> str:
    """Glyph ``name`` as a standalone ``size`` x ``size`` SVG document filled with ``color``.

    The geometry is :func:`glyph_path` itself (moves, lines and cubic curves), so the SVG and the
    painted glyph are the same shape.
    """
    path = glyph_path(name, size)
    parts: list[str] = []
    i, n = 0, path.elementCount()
    while i < n:
        e = path.elementAt(i)
        if e.type == QPainterPath.ElementType.MoveToElement:
            parts.append(f"M{e.x:.3f} {e.y:.3f}")
        elif e.type == QPainterPath.ElementType.LineToElement:
            parts.append(f"L{e.x:.3f} {e.y:.3f}")
        else:  # CurveToElement + its two CurveToDataElements
            c2, end = path.elementAt(i + 1), path.elementAt(i + 2)
            parts.append(f"C{e.x:.3f} {e.y:.3f} {c2.x:.3f} {c2.y:.3f} {end.x:.3f} {end.y:.3f}")
            i += 2
        i += 1
    c = QColor(color)
    rule = "evenodd" if path.fillRule() == Qt.FillRule.OddEvenFill else "nonzero"
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 {size} {size}">'
        f'<path fill="{c.name()}" fill-opacity="{c.alphaF():.3f}" fill-rule="{rule}" d="{" ".join(parts)}"/></svg>\n'
    )


#: Where :func:`glyph_svg_file` writes (one small file per glyph / size / colour; content-addressed).
GLYPH_FILE_DIR: Final = Path(tempfile.gettempdir()) / "scigent-glyphs"


@functools.lru_cache(maxsize=32)
def _glyph_file(name: str, size: int, rgba: int) -> str:
    svg = glyph_svg(name, size, QColor.fromRgba(rgba))
    digest = hashlib.sha256(svg.encode("utf-8")).hexdigest()[:12]
    target = GLYPH_FILE_DIR / f"{name}-{size}-{digest}.svg"
    try:
        if not target.is_file() or target.read_text(encoding="utf-8") != svg:
            GLYPH_FILE_DIR.mkdir(parents=True, exist_ok=True)
            target.write_text(svg, encoding="utf-8", newline="\n")
    except OSError:
        return ""
    return target.as_posix()


def glyph_svg_file(name: str, size: int, color: QColor) -> str:
    """Path (forward slashes) of an SVG file holding :func:`glyph_svg`, or ``""`` if it can't be written.

    For a QSS ``image: url(...)``, which needs a file; the SVG scales crisply at any device pixel ratio.
    """
    return _glyph_file(name, int(size), QColor(color).rgba())


# -------------------------------------------------------------------------- combo-box popups
#: Qt's own combo-box delegates (not stylable by ``::item`` rules); anything else is the caller's choice.
_QT_COMBO_DELEGATES: Final = ("QComboMenuDelegate", "QComboBoxDelegate")


class _ComboChrome(QObject):
    """App event filter: lets the app stylesheet round every ``QComboBox`` popup.

    On ``Polish`` (before the popup's native window exists) the popup container gets
    ``WA_TranslucentBackground`` so the rounded list view's corners show through, and a combo box
    still on Qt's own delegate gets a ``QStyledItemDelegate`` so ``QAbstractItemView::item`` rules
    (the rounded, accent selected row) apply.
    """

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        if event.type() == QEvent.Type.Polish and isinstance(obj, QWidget):
            if obj.metaObject().className() == "QComboBoxPrivateContainer":
                obj.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            elif isinstance(obj, QComboBox):
                view = obj.view()
                current = view.itemDelegate() if view is not None else None
                if current is not None and current.metaObject().className() in _QT_COMBO_DELEGATES:
                    obj.setItemDelegate(QStyledItemDelegate(obj))
        return False


_COMBO_CHROME_NAME: Final = "scigentComboChrome"


def install_combo_chrome(app: QObject) -> None:
    """Install the :class:`_ComboChrome` filter on ``app`` once (idempotent; a child named
    ``scigentComboChrome`` marks it)."""
    if app.findChild(QObject, _COMBO_CHROME_NAME, Qt.FindChildOption.FindDirectChildrenOnly) is not None:
        return
    hook = _ComboChrome(app)
    hook.setObjectName(_COMBO_CHROME_NAME)
    app.installEventFilter(hook)


def _role_colors(role: str) -> tuple[QColor, QColor]:
    """``(normal, disabled)`` glyph colours for ``role`` in the current scheme."""
    if role not in _ROLES:
        raise ValueError(f"unknown glyph role {role!r}; expected one of {_ROLES}")
    t = theme.palette()
    if role == "danger":
        normal = theme.status_text_color("failed", dark=t.dark)
    else:
        normal = QColor(getattr(t, role))
    # On the accent fill (the primary variant) a disabled glyph stays on_accent, only fainter;
    # everywhere else it takes the palette's disabled grey (Fusion's automatic one vanishes in dark).
    disabled = theme.with_alpha(t.on_accent, 0.55) if role == "on_accent" else QColor(t.disabled)
    return normal, disabled


def glyph_icon(name: str, *, role: GlyphRole = "muted", size: int = 18) -> QIcon:
    """A ``QIcon`` of glyph ``name``: 1x + 2x pixmaps for Normal, and an explicit Disabled pair."""
    normal, disabled = _role_colors(role)
    icon = QIcon()
    for dpr in (1.0, 2.0):
        for color, mode in ((normal, QIcon.Mode.Normal), (disabled, QIcon.Mode.Disabled)):
            pm = QPixmap.fromImage(render_glyph(name, size, color, dpr=dpr))
            pm.setDevicePixelRatio(dpr)
            icon.addPixmap(pm, mode, QIcon.State.Off)
    return icon


# ------------------------------------------------------------------- live-tinted glyph buttons
_GLYPH_PROP = "scigentGlyph"


class _GlyphRetint(QObject):
    """Re-sets a button's :func:`glyph_icon` when the palette changes (scheme switch)."""

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        if event.type() in (QEvent.Type.ApplicationPaletteChange, QEvent.Type.PaletteChange):
            spec = obj.property(_GLYPH_PROP)
            if spec:
                name, role, size = str(spec).split("|")
                obj.setIcon(glyph_icon(name, role=role, size=int(size)))  # type: ignore[arg-type]
        return False


def set_glyph(button: QAbstractButton, name: str, *, role: GlyphRole = "muted", size: int | None = None) -> None:
    """Additive convenience over :func:`glyph_icon`: set ``button``'s glyph and keep it re-tinted.

    Sets the icon and icon size, and installs one small event filter that rebuilds the icon on
    ``ApplicationPaletteChange`` / ``PaletteChange``, so the holder needs no ``changeEvent`` of its own.
    """
    size = SHAPE.glyph if size is None else int(size)
    button.setIcon(glyph_icon(name, role=role, size=size))
    button.setIconSize(QSize(size, size))
    first = button.property(_GLYPH_PROP) is None
    button.setProperty(_GLYPH_PROP, f"{name}|{role}|{size}")
    if first:
        retint = _GlyphRetint(button)
        button.installEventFilter(retint)

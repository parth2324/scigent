"""Provider marks: compact monochrome glyphs for model providers (the rail's usage meter, one per row).

One home for the shapes. Each mark is drawn here as plain vector geometry (``QPainterPath`` on a
24-unit grid, filled with one colour), recognisable but simplified, so it tints with the palette and
stays legible at the meter's text height (~12 px). No bitmaps, no downloaded assets.

* ``claude`` (also ``anthropic``, ``claude_code``): a radiating starburst;
* ``openai``: a hexagonal knot (three interlaced rings);
* ``gemini`` (``google``): a four-point sparkle with concave sides;
* ``deepseek``: a whale silhouette;
* ``grok`` (``xai``): a bold slash crossed by a broken back-slash;
* ``mistral``: stepped pixel blocks forming an M;
* ``ollama`` (``local``): a llama head with two ears;
* anything else: a neutral ring around the provider's first letter (:func:`provider_icon_id` = ``"letter"``).
"""

from __future__ import annotations

import functools
import math
from typing import Final

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QImage,
    QPainter,
    QPainterPath,
    QPainterPathStroker,
    QTransform,
)

_UNIT: Final = 24.0

#: Provider key (lower case) -> the mark it shows. Keys not listed fall back to a lettered ring.
_ALIASES: Final[dict[str, str]] = {
    "claude": "claude",
    "anthropic": "claude",
    "claude_code": "claude",
    "openai": "openai",
    "gpt": "openai",
    "chatgpt": "openai",
    "gemini": "gemini",
    "google": "gemini",
    "deepseek": "deepseek",
    "grok": "grok",
    "xai": "grok",
    "mistral": "mistral",
    "ollama": "ollama",
    "local": "ollama",
}

FALLBACK_ID: Final = "letter"


def provider_icon_id(key: str) -> str:
    """The mark provider ``key`` shows (``"claude"``, ``"openai"``, ...), or :data:`FALLBACK_ID`."""
    return _ALIASES.get(str(key or "").strip().lower().replace("-", "_"), FALLBACK_ID)


# ------------------------------------------------------------------------------------------- shapes
def _polygon(points: list[tuple[float, float]]) -> QPainterPath:
    path = QPainterPath(QPointF(*points[0]))
    for pt in points[1:]:
        path.lineTo(QPointF(*pt))
    path.closeSubpath()
    return path


def _ellipse(cx: float, cy: float, rx: float, ry: float) -> QPainterPath:
    path = QPainterPath()
    path.addEllipse(QPointF(cx, cy), rx, ry)
    return path


def _claude() -> QPainterPath:
    """A starburst: twelve round-capped rays of two lengths around a solid hub."""
    cx = cy = 12.0
    rays = QPainterPath()
    for i in range(12):
        a = math.radians(i * 30 - 90)
        reach = 10.6 if i % 2 == 0 else 7.8
        rays.moveTo(QPointF(cx, cy))
        rays.lineTo(QPointF(cx + reach * math.cos(a), cy + reach * math.sin(a)))
    stroker = QPainterPathStroker()
    stroker.setWidth(2.6)
    stroker.setCapStyle(Qt.PenCapStyle.RoundCap)
    return stroker.createStroke(rays).united(_ellipse(cx, cy, 3.4, 3.4))


def _openai() -> QPainterPath:
    """A hexagonal knot: a six-lobed rosette outline around a hexagon, the two tied by swirling spokes."""
    lobes = QPainterPath()
    for k in range(6):
        a = math.radians(k * 60 - 90)
        lobes = lobes.united(_ellipse(12 + 6.2 * math.cos(a), 12 + 6.2 * math.sin(a), 4.6, 4.6))
    inner = [
        (12 + 3.4 * math.cos(math.radians(k * 60 - 60)), 12 + 3.4 * math.sin(math.radians(k * 60 - 60)))
        for k in range(6)
    ]
    lines = QPainterPath(lobes)
    lines.addPath(_polygon(inner))
    for k in range(6):  # each hexagon corner runs out to the lobe one step round: the knot's swirl
        a = math.radians(k * 60 - 90)
        lines.moveTo(QPointF(*inner[k]))
        lines.lineTo(QPointF(12 + 10.6 * math.cos(a + 0.35), 12 + 10.6 * math.sin(a + 0.35)))
    stroker = QPainterPathStroker()
    stroker.setWidth(2.0)
    stroker.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    stroker.setCapStyle(Qt.PenCapStyle.RoundCap)
    outline = stroker.createStroke(lines)
    return outline.intersected(_ellipse(12, 12, 11.8, 11.8))


def _gemini() -> QPainterPath:
    """A four-point sparkle: concave curves between the four tips."""
    c = 12.0
    path = QPainterPath(QPointF(c, 0.5))
    for tip in ((23.5, c), (c, 23.5), (0.5, c), (c, 0.5)):
        path.quadTo(QPointF(c, c), QPointF(*tip))
    path.closeSubpath()
    return path


def _deepseek() -> QPainterPath:
    """A whale: a rounded body, a raised tail fluke and a cut-out eye."""
    body = QPainterPath(QPointF(1.0, 13.5))
    body.cubicTo(QPointF(1.0, 6.5), QPointF(11.0, 5.5), QPointF(16.0, 10.0))
    body.cubicTo(QPointF(17.5, 11.4), QPointF(18.6, 12.0), QPointF(19.8, 11.0))
    body.lineTo(QPointF(18.6, 5.8))  # tail, upper lobe
    body.lineTo(QPointF(23.4, 7.6))
    body.lineTo(QPointF(21.0, 11.8))
    body.cubicTo(QPointF(20.6, 15.0), QPointF(17.6, 19.6), QPointF(10.5, 19.6))
    body.cubicTo(QPointF(4.4, 19.6), QPointF(1.0, 17.4), QPointF(1.0, 13.5))
    body.closeSubpath()
    return body.subtracted(_ellipse(5.6, 12.4, 1.25, 1.25))


def _grok() -> QPainterPath:
    """A bold forward slash crossed by a back-slash broken at the centre (the xAI mark, simplified)."""
    slash = _polygon([(15.6, 1.5), (21.6, 1.5), (8.4, 22.5), (2.4, 22.5)])
    upper = _polygon([(2.4, 1.5), (7.4, 1.5), (11.2, 7.4), (8.6, 11.4)])
    lower = _polygon([(14.4, 15.6), (17.0, 11.6), (21.6, 22.5), (16.6, 22.5)])
    return slash.united(upper).united(lower)


def _mistral() -> QPainterPath:
    """Stepped blocks: a 5 x 5 pixel M in separate stripes (the Mistral mark, one colour)."""
    rows = ("X...X", "XX.XX", "X.X.X", "X...X", "X...X")
    cell = 22.0 / 5
    stripe = cell * 0.8  # a hairline of air between the rows keeps the blocks stepped
    path = QPainterPath()
    for r, row in enumerate(rows):
        for c, on in enumerate(row):
            if on == "X":
                block = QPainterPath()
                block.addRect(QRectF(1.0 + c * cell, 1.0 + r * cell + (cell - stripe) / 2, cell, stripe))
                path = path.united(block)
    return path


def _ollama() -> QPainterPath:
    """A llama head: two tall pointed ears over a long face, with cut-out eyes and nostrils."""
    head = QPainterPath()
    head.addRoundedRect(QRectF(5.5, 8.5, 13.0, 14.5), 5.5, 5.5)
    for x, lean in ((5.6, -1.4), (13.4, 1.4)):  # ears: narrow leaves, tips leaning outward
        ear = QPainterPath(QPointF(x, 11.0))
        ear.cubicTo(QPointF(x - 0.6, 6.0), QPointF(x + 0.8 + lean, 1.4), QPointF(x + 2.5 + lean, 0.6))
        ear.cubicTo(QPointF(x + 4.2 + lean, 1.4), QPointF(x + 5.6, 6.0), QPointF(x + 5.0, 11.0))
        ear.closeSubpath()
        head = head.united(ear)
    for x in (9.2, 14.8):
        head = head.subtracted(_ellipse(x, 13.4, 1.3, 1.3))
    for x in (10.6, 13.4):
        head = head.subtracted(_ellipse(x, 19.2, 0.9, 0.7))
    return head


def _letter_ring() -> QPainterPath:
    """The fallback's frame: a thin ring (the letter is added per provider)."""
    return _ellipse(12, 12, 11.2, 11.2).subtracted(_ellipse(12, 12, 9.4, 9.4))


_DRAW: Final = {
    "claude": _claude,
    "openai": _openai,
    "gemini": _gemini,
    "deepseek": _deepseek,
    "grok": _grok,
    "mistral": _mistral,
    "ollama": _ollama,
}
#: Every mark id with its own shape (the fallback is :data:`FALLBACK_ID`).
ICON_IDS: Final = tuple(_DRAW)


@functools.lru_cache(maxsize=64)
def _unit_path(icon: str, letter: str, family: str) -> QPainterPath:
    if icon != FALLBACK_ID:
        return _DRAW[icon]().simplified()
    path = _letter_ring()
    if letter:
        font = QFont(family)
        font.setPixelSize(13)
        font.setBold(True)
        glyph = QPainterPath()
        glyph.addText(0, 0, font, letter)
        box = glyph.boundingRect()
        glyph.translate(12 - box.center().x(), 12 - box.center().y())
        path = path.united(glyph)
    return path


def _letter(key: str, name: str) -> str:
    for text in (name, key):
        for ch in str(text or ""):
            if ch.isalnum():
                return ch.upper()
    return ""


def provider_icon_path(key: str, size: float, *, name: str = "") -> QPainterPath:
    """Fill-only geometry of provider ``key``'s mark in a ``size`` x ``size`` box at the origin.

    Unknown providers get a ring around the first letter of ``name`` (else of ``key``).
    """
    icon = provider_icon_id(key)
    letter = _letter(key, name) if icon == FALLBACK_ID else ""
    family = QGuiApplication.font().family() if letter else ""
    path = QPainterPath(_unit_path(icon, letter, family))  # a copy: callers may move it
    scale = float(size) / _UNIT
    return path if scale == 1.0 else QTransform.fromScale(scale, scale).map(path)


def paint_provider_icon(painter: QPainter, rect: QRectF, key: str, color: QColor, *, name: str = "") -> None:
    """Fill provider ``key``'s mark with ``color``, centred in ``rect`` (a square of its shorter side)."""
    side = min(rect.width(), rect.height())
    if side <= 0:
        return
    path = provider_icon_path(key, side, name=name)
    path.translate(rect.center().x() - side / 2, rect.center().y() - side / 2)
    painter.save()
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillPath(path, QColor(color))
    finally:
        painter.restore()


def render_provider_icon(key: str, size: int, color: QColor, *, dpr: float = 1.0, name: str = "") -> QImage:
    """Provider ``key``'s mark filled with ``color`` on transparent: a ``size*dpr`` square image."""
    dpr = dpr if dpr and dpr > 0 else 1.0
    px = max(1, round(size * dpr))
    img = QImage(px, px, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    img.setDevicePixelRatio(dpr)
    p = QPainter(img)
    try:
        paint_provider_icon(p, QRectF(0, 0, size, size), key, color, name=name)
    finally:
        p.end()
    return img

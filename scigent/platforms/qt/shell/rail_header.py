"""The rail's top: the SCIGENT wordmark, "+" new session and the collapse chevron; the usage meter below.

The window keeps the native title bar (user, 2026-12-23), so the wordmark lives here; the animated S
lives behind the session list (``rail_sections.RailBackgroundMark``). Two parts:

* row 1 (:data:`HEADER_ROW_H`): the wordmark (:data:`WORDMARK_H` tall, text colour) at the left, then,
  right-aligned, the "+" button (borderless until hovered; new session, Ctrl+N stays the shortcut) and the
  collapse chevron. A narrow rail steps the wordmark down (:data:`WORDMARK_TIERS`) so it keeps the brand;
  it hides only when even the smallest tier does not fit beside the two buttons. Tab order follows the
  drawing: "+", collapse, then the meter;
* row 2: :class:`UsageMeter` spanning the full rail width (user, 2026-12-23: "below than next to it"),
  one row per provider, stacked, always (user, 2026-12-23: "stack all always but only show providers
  which were used at least once"): the provider's monochrome mark (``rendering.provider_icons``, in a
  fixed :data:`METER_ICON` column; user, 2026-12-23: "instead of provider name, perhaps we can just show
  the icon"), a bar that takes the rest of the width, then "42/18%" (a split bar for Claude's 5-hour / weekly windows) or,
  when no limit is known, an unfilled hairline track and today's tokens ("1.2M"). A configured provider
  that was never used (``ProviderUsage.ever_used``) gets no row. Calm (muted) fill at rest; amber
  (``theme.warn_color``) from 80 %, red from 95 %. The header grows by :data:`METER_ROW_H` per row
  (:data:`HEADER_H` = one row). No used provider = one hairline empty track. Click = Usage & Settings;
  the tooltip (and the accessible description) lists every row by its full provider name.

:class:`RailHeader` refreshes the meter from ``CoreFacade.provider_usage`` (``plan_usage`` on a core
without it) off the GUI thread.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from PySide6.QtCore import QEvent, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QKeyEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QHBoxLayout,
    QLabel,
    QLayout,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import chrome
from scigent.platforms.qt.contracts import PLAN_USAGE_HARD, PLAN_USAGE_SOFT, PlanUsage, ProviderUsage
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.rendering.provider_icons import paint_provider_icon
from scigent.platforms.qt.rendering.theme import SHAPE
from scigent.platforms.qt.rendering.tokens import format_tokens  # the one shared formatter (re-exported)
from scigent.platforms.qt.shell.branding import brand_pixmap
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:
    from scigent.platforms.qt.contracts import CoreFacade
    from scigent.platforms.qt.events import EventHub

logger = logging.getLogger(__name__)

#: Row 1: the wordmark and the icon buttons, vertically centred.
HEADER_ROW_H: Final[int] = round(SHAPE.icon_button + 2 * SHAPE.focus_gap)  # focus_gap is a float token
#: One provider row of the usage meter (icon, bar, figure).
METER_ROW_H: Final[int] = 16
#: Space above the first and below the last meter row (keeps the focus ring clear of the text).
METER_PAD_Y: Final[int] = 2


def meter_height(rows: int) -> int:
    """The meter's height for ``rows`` provider rows (no rows = one empty row)."""
    return 2 * METER_PAD_Y + max(1, int(rows)) * METER_ROW_H


#: The meter with one row (or none: the hairline empty track); it grows by :data:`METER_ROW_H` per row.
METER_H: Final[int] = meter_height(1)
#: The header with a one-row meter (the shortest it gets): the controls row over the meter.
HEADER_H: Final[int] = HEADER_ROW_H + METER_H
#: The wordmark's height (logical px; its width follows the SVG's aspect, ~8:1).
WORDMARK_H: Final = 13
#: The heights the wordmark steps down through as the rail narrows (largest that fits wins).
WORDMARK_TIERS: Final = (WORDMARK_H, 11, 9)
#: Space after the wordmark's left edge, so its ink lines up with the rows' text below.
WORDMARK_INSET: Final = SHAPE.space_xs
METER_MIN_W: Final = 48  # the narrowest the meter (and so the header) goes
METER_BAR_H: Final = SHAPE.space_xs
METER_ICON: Final = 12  # the provider mark's square (about the figures' text height), a fixed column
METER_COL_GAP: Final = 6  # icon -> bar -> figure
METER_SPLIT_GAP: Final = 2  # between one provider's window bars (the split bar)
USAGE_REFRESH_MS: Final = 60_000
NO_USAGE_TEXT: Final = "No usage data yet"
_WINDOW_LABELS: Final = {"five_hour": "5-hour", "seven_day": "Weekly"}
_LEVEL_ORDER: Final = ("ok", "soft", "hard")


def usage_level(utilization: float) -> str:
    """``"ok"`` below the soft limit, ``"soft"`` from it, ``"hard"`` from the hard limit."""
    u = float(utilization)
    if u >= PLAN_USAGE_HARD:
        return "hard"
    if u >= PLAN_USAGE_SOFT:
        return "soft"
    return "ok"


def level_color(level: str) -> QColor:
    """The meter fill for ``level``: calm (muted) below the soft limit, amber (warn), red (failed)."""
    if level == "hard":
        return theme.status_color("failed")
    if level == "soft":
        return theme.warn_color()
    return QColor(theme.palette().muted)


def level_text_color(level: str) -> QColor:
    """Like :func:`level_color`, but readable as TEXT (the percentages): muted below the soft limit."""
    if level == "hard":
        return theme.status_text_color("failed")
    if level == "soft":
        return theme.warn_text_color()
    return QColor(theme.palette().muted)


def provider_level(prov: ProviderUsage) -> str:
    """The worst level over ``prov``'s windows (``"ok"`` without windows)."""
    return max((usage_level(w.utilization) for w in prov.windows), key=_LEVEL_ORDER.index, default="ok")


def _format_reset(ts: float | None, now: float | None = None) -> str:
    if not ts:
        return ""
    now = time.time() if now is None else now
    fmt = "%H:%M" if 0 <= ts - now < 86_400 else "%a %H:%M"
    return time.strftime(fmt, time.localtime(ts))


# --------------------------------------------------------------------------------------- usage meter
@dataclass(frozen=True, slots=True)
class MeterItem:
    """One painted piece of the meter (see :meth:`UsageMeter.items`)."""

    kind: str  # "icon" (text = provider key) | "track" | "open" (a token-only provider's unfilled track) | "value" | "empty"
    rect: QRectF
    text: str = ""
    provider: int = -1  # index into ``UsageMeter.rows()``
    window: int = -1  # index into that provider's windows (tracks only)


def _plan_providers(usage: PlanUsage | None) -> tuple[ProviderUsage, ...]:
    if usage is None or not usage.windows:
        return ()
    return (ProviderUsage("claude", "Claude", "C", tuple(usage.windows)),)


class UsageMeter(QAbstractButton):
    """One full-width row per provider that was ever used, stacked; click = Usage & Settings.

    A button (``QAbstractButton``: assistive tech announces it as one, with its accessible name and the
    tooltip, which lists every row, as its description; the accessible "press" action clicks it).

    Each row: the provider's mark (:func:`~scigent.platforms.qt.rendering.provider_icons.paint_provider_icon`,
    muted, in a fixed :data:`METER_ICON` column; the full name is in the tooltip and the accessible
    description), then a bar taking the rest of the width, then a figure. A provider with rate-limit windows (Claude's 5-hour / weekly)
    gets a split bar (one pill per window) and "42/18%"; one without gets an unfilled hairline track (no
    limit known) and today's tokens ("1.2M"). Icons, bars and figures line up in columns. A provider
    that was never used (:attr:`ProviderUsage.ever_used`) gets no row. The meter's height follows the
    row count (:func:`meter_height`); :attr:`rowsChanged` tells the header.
    """

    rowsChanged = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("UsageMeter")
        self.setAccessibleName("Provider usage")
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumWidth(METER_MIN_W)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(METER_H)
        chrome.install_focus_ring(self, SHAPE.radius_button)
        self._providers: tuple[ProviderUsage, ...] = ()
        self._rows: tuple[ProviderUsage, ...] = ()
        self._apply_tooltip()

    # -- data
    def set_providers(self, providers: Sequence[ProviderUsage] | None) -> None:
        self._providers = tuple(providers or ())
        old = len(self._rows)
        self._rows = tuple(p for p in self._providers if p.ever_used)
        self._apply_tooltip()
        height = meter_height(len(self._rows))
        if height != self.height() or len(self._rows) != old:
            self.setFixedHeight(height)
            self.updateGeometry()
            self.rowsChanged.emit(len(self._rows))
        self.update()

    def set_usage(self, usage: PlanUsage | None) -> None:
        """Claude's plan windows only (a core without ``provider_usage``)."""
        self.set_providers(_plan_providers(usage))

    def providers(self) -> tuple[ProviderUsage, ...]:
        """Everything the core reported (used or not)."""
        return self._providers

    def rows(self) -> tuple[ProviderUsage, ...]:
        """The providers with a row: those used at least once, in the core's order."""
        return self._rows

    def shown_providers(self) -> list[str]:
        return [p.key for p in self._rows]

    def usage(self) -> PlanUsage | None:
        """The first windowed provider's windows as a :class:`PlanUsage` (None = no window data)."""
        for prov in self._rows:
            if prov.windows:
                return PlanUsage(tuple(prov.windows))
        return None

    def levels(self) -> tuple[str, ...]:
        return tuple(usage_level(w.utilization) for prov in self._rows for w in prov.windows)

    def tooltip_text(self) -> str:
        if not self._rows:
            return NO_USAGE_TEXT
        now = time.time()
        lines: list[str] = []
        for prov in self._rows:
            tokens = f"{format_tokens(prov.tokens_today)} tokens today"
            if not prov.windows:
                lines.append(f"{prov.name}  · {tokens}  (no plan limit known)")
                continue
            lines.append(f"{prov.name}  · {tokens}")
            for w in prov.windows:
                label = w.label or _WINDOW_LABELS.get(w.key, w.key)
                line = f"  {label}  {round(w.utilization * 100)}%"
                reset = _format_reset(w.resets_at, now)
                if reset:
                    line += f"  · resets {reset}"
                if w.status and w.status != "allowed":
                    line += f"  ({w.status.replace('_', ' ')})"
                lines.append(line)
        lines.append("Click for Usage & Settings")
        return "\n".join(lines)

    def _apply_tooltip(self) -> None:
        text = self.tooltip_text()
        self.setToolTip(text)
        self.setAccessibleDescription(text.replace("\n", "; "))

    # -- geometry
    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return QSize(METER_MIN_W, meter_height(len(self._rows)))

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return QSize(METER_MIN_W, meter_height(len(self._rows)))

    def _label_font(self) -> QFont:
        font = QFont(self.font())
        font.setPointSizeF(max(7.5, font.pointSizeF() * 0.8))
        return font

    @staticmethod
    def _value_text(prov: ProviderUsage) -> str:
        if not prov.windows:
            return format_tokens(prov.tokens_today)
        return "/".join(str(round(max(0.0, float(w.utilization)) * 100)) for w in prov.windows) + "%"

    def items(self) -> list[MeterItem]:
        """The meter as painted, row by row. Without a used provider: one full-width hairline ``empty`` track."""
        inset = float(SHAPE.focus_gap)  # keeps the pill ends clear of the focus ring
        width = max(0.0, self.width() - 2 * inset)
        bar_h = float(METER_BAR_H)
        if not self._rows:
            top = METER_PAD_Y + (METER_ROW_H - bar_h) / 2
            return [MeterItem("empty", QRectF(inset, top, width, bar_h))]
        fm = QFontMetricsF(self._label_font())
        values = [self._value_text(p) for p in self._rows]
        value_w = max(fm.horizontalAdvance(v) for v in values)
        icon = float(METER_ICON)
        track_x = inset + icon + METER_COL_GAP  # the icon column is fixed: the bars get the rest
        track_w = max(0.0, width - icon - value_w - 2 * METER_COL_GAP)
        value_x = track_x + track_w + METER_COL_GAP
        items: list[MeterItem] = []
        for i, prov in enumerate(self._rows):
            y = float(METER_PAD_Y + i * METER_ROW_H)
            bar_top = y + (METER_ROW_H - bar_h) / 2
            icon_rect = QRectF(inset, y + (METER_ROW_H - icon) / 2, icon, icon)
            items.append(MeterItem("icon", icon_rect, prov.key, i))
            if prov.windows:
                n = len(prov.windows)
                seg = max(0.0, (track_w - (n - 1) * METER_SPLIT_GAP) / n)
                for j in range(n):
                    x = track_x + j * (seg + METER_SPLIT_GAP)
                    items.append(MeterItem("track", QRectF(x, bar_top, seg, bar_h), "", i, j))
            else:
                items.append(MeterItem("open", QRectF(track_x, bar_top, track_w, bar_h), "", i))
            items.append(MeterItem("value", QRectF(value_x, y, value_w, METER_ROW_H), values[i], i))
        return items

    def bar_rects(self) -> list[QRectF]:
        """Every window's track rect, in row order (the one hairline track without data)."""
        return [it.rect for it in self.items() if it.kind in ("track", "empty")]

    # -- painting
    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        t = theme.palette()
        muted = QColor(t.muted)
        align_right = int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setFont(self._label_font())
            for it in self.items():
                if it.kind in ("empty", "open"):  # no data / no limit known: a solid hairline, unfilled
                    if it.rect.width() <= 0:
                        continue
                    path = QPainterPath()
                    path.addRoundedRect(it.rect, it.rect.height() / 2, it.rect.height() / 2)
                    p.setPen(QPen(t.hairline(), 1.0))
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.drawPath(path)
                elif it.kind == "icon":  # always muted: the figure alone carries the warning colour
                    paint_provider_icon(p, it.rect, it.text, muted, name=self._rows[it.provider].name)
                elif it.kind == "value":  # calm; it takes the warning colour past the soft limit
                    p.setPen(level_text_color(provider_level(self._rows[it.provider])))
                    p.drawText(it.rect, align_right, it.text)
                elif it.kind == "track":
                    self._paint_track(p, it, t)
        finally:
            p.end()

    def _paint_track(self, p: QPainter, it: MeterItem, t: Any) -> None:
        track = it.rect
        if track.width() <= 0:
            return
        radius = track.height() / 2
        path = QPainterPath()
        path.addRoundedRect(track, radius, radius)
        p.setPen(Qt.PenStyle.NoPen)
        p.fillPath(path, t.hairline())
        window = self._rows[it.provider].windows[it.window]
        frac = min(1.0, max(0.0, float(window.utilization)))
        if frac <= 0:
            return
        fill = QRectF(track)
        fill.setWidth(min(track.width(), max(track.height(), track.width() * frac)))
        fill_path = QPainterPath()
        fill_path.addRoundedRect(fill, radius, radius)
        p.fillPath(fill_path, level_color(usage_level(window.utilization)))

    # -- input (the mouse is QAbstractButton's: press + release inside = one click, a stray release none)
    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            if not event.isAutoRepeat():  # one activation per key press, however long it is held
                self.click()
            event.accept()
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            event.accept()  # activated on press already
            return
        super().keyReleaseEvent(event)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        if event.type() in (QEvent.Type.ApplicationPaletteChange, QEvent.Type.PaletteChange):
            self.update()
        super().changeEvent(event)


# ---------------------------------------------------------------------------------------- rail header
class RailHeader(QWidget):
    """Wordmark, "+" new session and the collapse chevron in one row; the usage meter full-width below."""

    newSessionRequested = Signal()
    usageRequested = Signal()
    collapseRequested = Signal()

    def __init__(self, core: CoreFacade, hub: EventHub, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("RailHeader")
        self._core = core
        self._generation = 0

        self.wordmark = QLabel(self)
        self.wordmark.setObjectName("RailWordmark")
        self.wordmark.setAccessibleName("Scigent")
        self.wordmark.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.wordmark.setContentsMargins(WORDMARK_INSET, 0, 0, 0)
        self._wordmark_h = WORDMARK_H
        self._wordmark_dpr = 0.0  # the dpr the wordmark pixmap was rendered at
        self._tier_widths: dict[int, int] = {}  # tier height -> label width (the SVG's aspect + inset)
        self.new_session_button = self._icon_button(
            "NewSessionButton", "plus", "New session", "New session (Ctrl+N)", self.newSessionRequested
        )
        self.collapse_button = self._icon_button(
            "CollapseRailButton",
            "chevron_left",
            "Collapse session list",
            "Hide the session list (Ctrl+B)",
            self.collapseRequested,
        )
        self.meter = UsageMeter(self)  # after the buttons: it is drawn below them
        self.meter.clicked.connect(self._on_meter_clicked)
        self.meter.rowsChanged.connect(self._sync_height)
        QWidget.setTabOrder(self.new_session_button, self.collapse_button)
        QWidget.setTabOrder(self.collapse_button, self.meter)

        top = QWidget(self)  # row 1
        top.setObjectName("RailHeaderRow")
        top.setFixedHeight(HEADER_ROW_H)
        row = QHBoxLayout(top)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(SHAPE.space_xs)
        row.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        row.addWidget(self.wordmark, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addStretch(1)
        row.addWidget(self.new_session_button, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.collapse_button, 0, Qt.AlignmentFlag.AlignVCenter)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        # the header never forces the rail wider than minimumSizeHint (the wordmark gives way)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        layout.addWidget(top)
        layout.addWidget(self.meter)  # row 2: the full rail width
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self._sync_height()
        self.retint()

        self._timer = QTimer(self)
        self._timer.setInterval(USAGE_REFRESH_MS)
        self._timer.timeout.connect(self.refresh_usage)
        self._timer.start()
        hub.coreStatusChanged.connect(self._on_core_status)
        hub.turnStateChanged.connect(self._on_turn_state)
        self.refresh_usage()

    def _sync_height(self, _rows: int = 0) -> None:
        """Row 1 plus the meter's current height (it grows by one row per used provider)."""
        self.setFixedHeight(HEADER_ROW_H + self.meter.height())

    def _on_meter_clicked(self) -> None:
        self.usageRequested.emit()

    def _icon_button(self, name: str, glyph: str, accessible: str, tip: str, signal: Any) -> QToolButton:
        """A glyph-only, borderless-until-hover button (the ``icon`` variant), one icon-button square."""
        btn = QToolButton(self)
        btn.setObjectName(name)
        btn.setAccessibleName(accessible)
        btn.setToolTip(tip)
        btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        chrome.set_variant(btn, "icon")
        chrome.set_glyph(btn, glyph, role="muted")
        btn.setFixedSize(SHAPE.icon_button, SHAPE.icon_button)  # the app stylesheet would pad it larger
        btn.clicked.connect(signal)
        return btn

    # -- wordmark
    def retint(self) -> None:
        """Re-render the wordmark in the current text colour, the header's dpr and the current tier."""
        self._render_wordmark(self._wordmark_h)
        self._update_wordmark()

    def _render_wordmark(self, height: int) -> None:
        dpr = self.devicePixelRatioF() or None
        color = theme.palette().color("text")
        self._wordmark_h = height
        pix = brand_pixmap("wordmark", height=height, color=color, dpr=dpr)
        self._wordmark_dpr = pix.devicePixelRatio()
        self.wordmark.setPixmap(pix)
        size = pix.deviceIndependentSize()  # explicit: the label's cached hint lags a smaller pixmap
        self.wordmark.setFixedSize(math.ceil(size.width()) + WORDMARK_INSET, math.ceil(size.height()))

    def wordmark_shown(self) -> bool:
        return not self.wordmark.isHidden()

    def wordmark_dpr(self) -> float:
        """The device pixel ratio the wordmark was last rendered at (``QLabel.pixmap()`` does not keep it)."""
        return self._wordmark_dpr

    def wordmark_height(self) -> int:
        """The wordmark tier in use (one of :data:`WORDMARK_TIERS`), shown or not."""
        return self._wordmark_h

    def _controls_min_width(self) -> int:
        """Row 1's two buttons, or the meter's minimum, whichever is wider."""
        return max(METER_MIN_W, 2 * SHAPE.icon_button + SHAPE.space_xs)

    def _update_wordmark(self) -> None:
        """Pick the largest :data:`WORDMARK_TIERS` height that fits beside the buttons; hide below the last."""
        room = self.width() - SHAPE.space_xs - self._controls_min_width()
        tier = next((h for h in WORDMARK_TIERS if self._tier_width(h) <= room), None)
        if tier is not None and tier != self._wordmark_h:
            self._render_wordmark(tier)
        fits = tier is not None
        if fits == self.wordmark.isHidden():
            self.wordmark.setHidden(not fits)

    def _tier_width(self, height: int) -> int:
        """The label width a tier needs: the SVG's ~8:1 aspect plus the left inset (measured once)."""
        if height not in self._tier_widths:
            pix = brand_pixmap("wordmark", height=height, color=QColor(theme.palette().text), dpr=1.0)
            self._tier_widths[height] = math.ceil(pix.deviceIndependentSize().width()) + WORDMARK_INSET
        return self._tier_widths[height]

    def resizeEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        self._update_wordmark()

    def _retint_if_dpr_changed(self) -> None:
        if abs(self._wordmark_dpr - (self.devicePixelRatioF() or 1.0)) > 1e-3:
            self.retint()  # on a screen with another dpr: a stale pixmap would go blurry

    def showEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        self._retint_if_dpr_changed()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        if event.type() in (QEvent.Type.ApplicationPaletteChange, QEvent.Type.PaletteChange):
            self.retint()
        super().changeEvent(event)

    def event(self, event: QEvent) -> bool:  # Qt override: these two never reach changeEvent
        handled = super().event(event)
        if event.type() in (QEvent.Type.DevicePixelRatioChange, QEvent.Type.ScreenChangeInternal):
            self._retint_if_dpr_changed()  # moved to a monitor with another scale (or its scale changed)
        return handled

    # -- layout
    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt override: the controls only, no wordmark
        return QSize(self._controls_min_width(), HEADER_ROW_H + self.meter.height())

    # -- usage
    def refresh_usage(self) -> None:
        """Read ``core.provider_usage`` (else ``plan_usage``) off the GUI thread; newer supersedes older."""
        fn = getattr(self._core, "provider_usage", None) or getattr(self._core, "plan_usage", None)
        if fn is None:
            self.meter.set_providers(())
            return
        self._generation += 1
        gen = self._generation
        run_async(
            fn,
            on_result=lambda usage, g=gen: self._on_usage(g, usage),
            on_error=lambda exc: logger.debug("usage read failed: %s", exc),
            context=self,
        )

    def _on_usage(self, generation: int, usage: Sequence[ProviderUsage] | PlanUsage | None) -> None:
        """Apply a result: a ``provider_usage`` tuple, or a bare ``PlanUsage`` (Claude only)."""
        if generation != self._generation:
            return
        if usage is None or isinstance(usage, PlanUsage):
            self.meter.set_usage(usage)
        else:
            self.meter.set_providers(usage)

    def _on_core_status(self, status: Any) -> None:
        if getattr(status, "state", None) == "ready":
            self.refresh_usage()

    def _on_turn_state(self, status: Any) -> None:
        state = getattr(status, "state", None)
        if state is not None and state not in ("running", "interrupting"):
            self.refresh_usage()  # a finished turn has used some of the plan

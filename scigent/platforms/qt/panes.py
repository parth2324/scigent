"""Rounded panes and the ONE active-pane highlight (UI_POLISH.md §3, UI_PHASE_B.md §2.3).

* :class:`PaneFrame` — a ``QFrame`` that PAINTS its rounded card (fill from a palette role, a hairline at
  rest, an accent border while it is the active pane). Painted, not QSS: QSS cannot draw 1.5 px, does not
  clip children to the radius and cascades into every child.
* :class:`ActivePaneTracker` (one per ``QApplication``, :func:`tracker`) — decides which registered pane
  of a top-level window is "active" from focus and mouse presses (an application event filter).
* :func:`register_pane` — marks any widget as a pane (``PaneFrame`` registers itself).
* :func:`flatten_scroll_areas` — item views / text browsers inside a pane lose their own frame and sit on
  the pane fill, so no square viewport shows inside the rounded card.

Coupling is by dynamic properties only (:data:`PROP_PANE`, :data:`PROP_RINGS`, :data:`PROP_ACTIVE`,
:data:`PROP_WINDOW_ACTIVE`); painting reads them, the tracker writes them.

Rules (UI_POLISH §3.2):

* the innermost registered pane that holds the focus, or that took the last mouse press, is active —
  focus in the composer (a pane nested in the chat pane) rings ONLY the composer;
* exactly one active pane per top-level window (a node window has its own);
* sticky: focus or a press outside every pane (menu bar, a popup, a ``QMenu``, a dialog) leaves the ring
  where it is, and so does focus coming BACK from a popup or a re-activated window;
* a ``rings=False`` pane (the session rail) never rings and does not take the ring away;
* while its window (or the application) is inactive, the ring is drawn at accent alpha 0.45.

No transition: the optional 120 ms fade of the spec is not built (the change is a repaint).
"""

from __future__ import annotations

import math
from typing import Any, Final

from PySide6.QtCore import QEvent, QObject, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QPainter, QPalette
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QApplication,
    QCheckBox,
    QFrame,
    QGraphicsView,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import chrome
from scigent.platforms.qt.rendering import theme

try:
    import shiboken6

    def _valid(obj: Any) -> bool:
        return obj is not None and shiboken6.isValid(obj)

except ImportError:  # pragma: no cover - PySide6 always ships shiboken6

    def _valid(obj: Any) -> bool:
        return obj is not None


#: Dynamic properties (the only coupling between panes, the tracker and painting).
PROP_PANE: Final = "scigentPane"
PROP_RINGS: Final = "paneRings"
PROP_ACTIVE: Final = "paneActive"
PROP_WINDOW_ACTIVE: Final = "paneWindowActive"
#: Set on scroll areas :func:`flatten_scroll_areas` handled (their Base follows the pane fill).
PROP_FLATTENED: Final = "paneFlattened"
#: Ring alpha while the pane's window (or the whole application) is inactive.
INACTIVE_RING_ALPHA: Final = 0.45
#: Set on check boxes whose Window :func:`_tune_check_indicators` raised (dark Fusion).
_PROP_TUNED: Final = "paneIndicatorTuned"

_TRACKER_NAME = "scigentActivePaneTracker"


# ------------------------------------------------------------------------------------- helpers
def is_pane(w: QObject | None) -> bool:
    return isinstance(w, QWidget) and _valid(w) and bool(w.property(PROP_PANE))


def _rings(w: QWidget) -> bool:
    value = w.property(PROP_RINGS)
    return True if value is None else bool(value)


def pane_for(widget: QWidget | None) -> QWidget | None:
    """The innermost registered pane at or above ``widget``, never crossing a window boundary."""
    w = widget
    while isinstance(w, QWidget) and _valid(w):
        if is_pane(w):
            return w
        if w.isWindow():
            return None
        w = w.parentWidget()
    return None


def register_pane(w: QWidget, *, rings: bool = True) -> None:
    """Mark ``w`` as a pane; the tracker considers it from now on."""
    w.setProperty(PROP_PANE, True)
    w.setProperty(PROP_RINGS, bool(rings))
    if w.property(PROP_ACTIVE) is None:
        w.setProperty(PROP_ACTIVE, False)
    if w.property(PROP_WINDOW_ACTIVE) is None:
        w.setProperty(PROP_WINDOW_ACTIVE, True)
    if QApplication.instance() is not None:
        tracker()  # the event filter must be in place before the first focus / press


# ------------------------------------------------------------------------------------- tracker
class ActivePaneTracker(QObject):
    """One per ``QApplication`` (see :func:`tracker`): the active pane of each top-level window."""

    activePaneChanged = Signal(object)  # QWidget | None

    _WATCHED: Final = frozenset(
        {
            QEvent.Type.FocusIn,
            QEvent.Type.MouseButtonPress,
            QEvent.Type.MouseButtonDblClick,
            QEvent.Type.WindowActivate,
            QEvent.Type.WindowDeactivate,
            QEvent.Type.ApplicationStateChange,
        }
    )
    #: Focus that comes BACK (a popup closed, a window re-activated) never moves an existing ring.
    _RETURN_REASONS: Final = frozenset(
        {
            Qt.FocusReason.PopupFocusReason,
            Qt.FocusReason.ActiveWindowFocusReason,
            Qt.FocusReason.MenuBarFocusReason,
        }
    )

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.setObjectName(_TRACKER_NAME)
        self._active: dict[int, QWidget] = {}  # id(top-level window) -> pane
        self._window_active: dict[int, bool] = {}  # id(top-level window) -> last (de)activation seen
        self._windows: set[int] = set()  # windows whose ``destroyed`` is connected
        self._last_press: tuple[Any, ...] | None = None
        self._app_active = True
        self._last: QWidget | None = None

    # ------------------------------------------------------------------ queries
    def active_pane(self, window: QWidget | None = None) -> QWidget | None:
        """The active pane of ``window``'s top level (default: the active window, else the last one rung)."""
        if window is None:
            window = QApplication.activeWindow()
            if window is None:
                return self._last if _valid(self._last) else None
        if not _valid(window):
            return None
        pane = self._active.get(id(window.window()))
        return pane if _valid(pane) else None

    def window_active(self, window: QWidget) -> bool:
        return self._app_active and self._window_active.get(id(window.window()), True)

    # ------------------------------------------------------------------ changes
    def activate(self, pane: QWidget) -> None:
        """Make ``pane`` its window's active pane (a ``rings=False`` pane or a non-pane is ignored)."""
        if not is_pane(pane) or not _rings(pane):
            return
        win = pane.window()
        key = id(win)
        self._watch_window(win)
        old = self._active.get(key)
        self._last = pane
        self._set_window_flag(pane, self.window_active(win))
        if old is pane:
            return
        self._active[key] = pane
        if _valid(old):
            old.setProperty(PROP_ACTIVE, False)
            old.update()
        pane.setProperty(PROP_ACTIVE, True)
        pane.update()
        self.activePaneChanged.emit(pane)

    def _watch_window(self, win: QWidget) -> None:
        key = id(win)
        if key in self._windows:
            return
        self._windows.add(key)
        win.destroyed.connect(lambda *_a, k=key: self._forget(k))

    def _forget(self, key: int) -> None:
        self._windows.discard(key)
        self._window_active.pop(key, None)
        pane = self._active.pop(key, None)
        if pane is self._last:
            self._last = None

    @staticmethod
    def _set_window_flag(pane: QWidget, active: bool) -> None:
        if bool(pane.property(PROP_WINDOW_ACTIVE)) != active:
            pane.setProperty(PROP_WINDOW_ACTIVE, active)
            pane.update()

    def _refresh_window(self, win: QWidget) -> None:
        pane = self._active.get(id(win))
        if _valid(pane):
            self._set_window_flag(pane, self.window_active(win))

    # ------------------------------------------------------------------ the app event filter
    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        etype = event.type()
        if etype not in self._WATCHED:
            return False
        if etype == QEvent.Type.ApplicationStateChange:
            self._app_active = QApplication.applicationState() == Qt.ApplicationState.ApplicationActive
            for key, pane in list(self._active.items()):
                if _valid(pane):
                    self._set_window_flag(pane, self._app_active and self._window_active.get(key, True))
            return False
        if not isinstance(obj, QWidget):
            return False
        if etype in (QEvent.Type.WindowActivate, QEvent.Type.WindowDeactivate):
            if obj.isWindow():
                self._window_active[id(obj)] = etype == QEvent.Type.WindowActivate
                self._watch_window(obj)
                self._refresh_window(obj)
            return False
        if etype == QEvent.Type.FocusIn:
            self._on_focus(obj, event.reason())  # type: ignore[attr-defined]
            return False
        self._on_press(obj, event)
        return False

    def _on_focus(self, widget: QWidget, reason: Qt.FocusReason) -> None:
        if reason in self._RETURN_REASONS and self.active_pane(widget) is not None:
            return  # sticky: a popup / dialog / menu handed the focus back
        pane = pane_for(widget)
        if pane is not None and _rings(pane):
            self.activate(pane)

    def _on_press(self, widget: QWidget, event: QEvent) -> None:
        # An ignored press propagates to the parents and passes this filter again: handle it once.
        try:
            key = (event.timestamp(), event.globalPosition().toPoint().toTuple(), event.button())  # type: ignore[attr-defined]
        except AttributeError:
            key = None
        if key is not None and key == self._last_press:
            return
        self._last_press = key
        pane = pane_for(widget)
        if pane is not None and _rings(pane):
            self.activate(pane)


_TRACKERS: dict[int, ActivePaneTracker] = {}


def tracker() -> ActivePaneTracker:
    """The application's tracker (created lazily, parented to the app, filtering its events)."""
    app = QApplication.instance()
    if app is None:
        raise RuntimeError("panes.tracker() needs a QApplication")
    found = _TRACKERS.get(id(app))
    if found is not None and _valid(found) and found.parent() is app:
        return found
    found = ActivePaneTracker(app)
    app.installEventFilter(found)
    _TRACKERS.clear()
    _TRACKERS[id(app)] = found
    return found


# ------------------------------------------------------------------------------------- frame
class PaneFrame(QFrame):
    """A painted rounded pane: fill ``fill_role``, hairline at rest, accent border when active."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        fill_role: str = "window_base",
        radius: int | None = None,
        rings: bool = True,
        padding: int | None = None,
    ) -> None:
        super().__init__(parent)
        shape = theme.SHAPE
        self.fill_role = fill_role
        self.radius = int(shape.radius_pane if radius is None else radius)
        self.rings = bool(rings)
        pad = int(shape.pane_padding if padding is None else padding)
        pad = max(pad, math.ceil(0.3 * self.radius))  # children must clear the corner arc
        self.setContentsMargins(pad, pad, pad, pad)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAutoFillBackground(False)
        self._content: QWidget | None = None
        self._resync_pending = False
        register_pane(self, rings=self.rings)
        self.apply_fill()

    # ------------------------------------------------------------------ content
    def set_content(self, w: QWidget) -> None:
        layout = self.layout()
        if layout is None:
            layout = QVBoxLayout(self)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)
        if self._content is not None and self._content is not w:
            layout.removeWidget(self._content)
        self._content = w
        layout.addWidget(w)

    def content(self) -> QWidget | None:
        return self._content if _valid(self._content) else None

    def is_active(self) -> bool:
        return bool(self.property(PROP_ACTIVE))

    # ------------------------------------------------------------------ colours
    def fill_color(self) -> QColor:
        return theme.palette().color(self.fill_role)

    def apply_fill(self) -> None:
        """Window/Base of this pane (inherited by its children) = the fill; re-run on a scheme change."""
        color = self.fill_color()
        pal = QPalette(self.palette())
        changed = False
        for role in (QPalette.ColorRole.Window, QPalette.ColorRole.Base):
            if pal.color(role) != color:
                pal.setColor(role, color)
                changed = True
        if changed:
            self.setPalette(pal)
        self.sync_scroll_areas()
        self.update()

    def sync_scroll_areas(self) -> None:
        """Flattened scroll areas whose innermost pane is this one: viewport Base = the pane fill.

        Also run on show, because panels are usually flattened before they are inserted into a pane.
        """
        color = self.fill_color()
        for area in self.findChildren(QAbstractScrollArea):
            if area.property(PROP_FLATTENED) and pane_for(area) is self:
                _set_base(area, color)
        _tune_check_indicators(self, color)

    def ring_active(self) -> bool:
        """Whether the accent border is drawn (subclasses may narrow it, e.g. node windows)."""
        return self.rings and self.is_active()

    def border_spec(self, dpr: float | None = None) -> tuple[QColor, float]:
        """``(colour, width)`` of the border as painted now."""
        shape = theme.SHAPE
        dpr = float(dpr if dpr is not None else self.devicePixelRatioF() or 1.0)
        t = theme.palette()
        if self.ring_active():
            color = QColor(t.accent)
            if self.property(PROP_WINDOW_ACTIVE) is False:
                color.setAlphaF(INACTIVE_RING_ALPHA)
            return color, theme.snap_px(shape.border_active, dpr)
        return t.hairline(), theme.snap_px(shape.border_rest, dpr)

    # ------------------------------------------------------------------ Qt overrides
    def paintEvent(self, _event: Any) -> None:  # noqa: N802 - Qt override
        p = QPainter(self)
        border, width = self.border_spec()
        chrome.paint_rounded_card(
            p, QRectF(self.rect()), fill=self.fill_color(), border=border, width=width, radius=self.radius
        )
        p.end()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        if event.type() in (QEvent.Type.ApplicationPaletteChange, QEvent.Type.StyleChange):
            self.apply_fill()
            # The app stylesheet's repolish (same scheme switch) restores the palettes it saved at the
            # previous polish, undoing the viewport Base just set: sync once more after it settles.
            if not self._resync_pending:
                self._resync_pending = True
                QTimer.singleShot(0, self, self._resync)
        super().changeEvent(event)

    def _resync(self) -> None:
        self._resync_pending = False
        self.apply_fill()

    def showEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        self.sync_scroll_areas()
        super().showEvent(event)


def _set_base(area: QAbstractScrollArea, color: QColor) -> None:
    """Base (and Window) of ``area`` AND of its viewport = ``color``; a graphics view's background too.

    The viewport is set explicitly: under the app stylesheet it does not inherit the area's palette,
    so it would keep the application Base (``window_base``) as a square well inside the rounded card.
    """
    targets: list[QWidget] = [area]
    viewport = area.viewport()
    if viewport is not None:
        targets.append(viewport)
    for w in targets:
        pal = QPalette(w.palette())
        if pal.color(QPalette.ColorRole.Base) != color or pal.color(QPalette.ColorRole.Window) != color:
            pal.setColor(QPalette.ColorRole.Base, color)
            pal.setColor(QPalette.ColorRole.Window, color)
            w.setPalette(pal)
    if isinstance(area, QGraphicsView) and area.backgroundBrush().color() != color:
        area.setBackgroundBrush(QBrush(color))


def is_fusion() -> bool:
    """Whether the application style is Fusion (``QStyle.name()`` is empty under a style sheet)."""
    app = QApplication.instance()
    style = QApplication.style()
    if app is None or style is None:
        return False
    recorded = app.property("scigentBaseStyle")  # app.STYLE_NAME_PROPERTY (set by create_application)
    names = (str(recorded or ""), style.name(), style.objectName(), style.metaObject().className())
    return "fusion" in " ".join(names).lower()


def _tune_check_indicators(pane: QWidget, fill: QColor) -> None:
    """Dark Fusion: give check-box indicators a visible frame on the pane fill.

    Fusion draws the indicator frame in ``Window.darker(140)``; on a dark pane that is near-black, so
    the box vanishes. The check box's own Window is raised so the frame lands on ``hover_border()``
    composited over the fill. Other styles (and the light scheme) are left alone.
    """
    tune = is_fusion() and theme.is_dark()
    window = fill
    if tune:
        edge = theme.palette().hover_border()
        a = edge.alphaF()
        frame = QColor.fromRgbF(
            edge.redF() * a + fill.redF() * (1 - a),
            edge.greenF() * a + fill.greenF() * (1 - a),
            edge.blueF() * a + fill.blueF() * (1 - a),
        )
        window = frame.lighter(140)
    for box in pane.findChildren(QCheckBox):
        if pane_for(box) is not pane or not (tune or box.property(_PROP_TUNED)):
            continue
        box.setProperty(_PROP_TUNED, tune)  # back on a light scheme: Window = the fill it inherited
        pal = QPalette(box.palette())
        if pal.color(QPalette.ColorRole.Window) != window:
            pal.setColor(QPalette.ColorRole.Window, window)
            box.setPalette(pal)


def _inside_popup(area: QWidget, root: QWidget) -> bool:
    """True when a window (a combo's popup, a dialog) lies between ``area`` and ``root``."""
    w = area
    while _valid(w) and w is not root:
        if w.isWindow():
            return True
        w = w.parentWidget()
    return False


def flatten_scroll_areas(root: QWidget) -> None:
    """``NoFrame`` on every scroll area in ``root`` (itself included), viewport Base = the pane fill.

    Scroll areas inside popups or dialogs (a combo box's list) are left alone. The Base is set when a
    pane already encloses ``root``; otherwise it is inherited from the pane once ``root`` is inserted,
    and :meth:`PaneFrame.apply_fill` keeps it in step with the scheme.
    """
    areas: list[QAbstractScrollArea] = [root] if isinstance(root, QAbstractScrollArea) else []
    areas.extend(a for a in root.findChildren(QAbstractScrollArea) if not _inside_popup(a, root))
    for area in areas:
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setProperty(PROP_FLATTENED, True)
        pane = pane_for(area)
        if isinstance(pane, PaneFrame):
            _set_base(area, pane.fill_color())


def active_panes(window: QWidget) -> list[QWidget]:
    """Every pane of ``window`` whose ``paneActive`` is set (tests: exactly one)."""
    top = window.window()
    found = [w for w in top.findChildren(QWidget) if is_pane(w) and w.property(PROP_ACTIVE) and w.window() is top]
    if is_pane(top) and top.property(PROP_ACTIVE):
        found.insert(0, top)
    return found


__all__ = [
    "INACTIVE_RING_ALPHA",
    "PROP_ACTIVE",
    "PROP_FLATTENED",
    "PROP_PANE",
    "PROP_RINGS",
    "PROP_WINDOW_ACTIVE",
    "ActivePaneTracker",
    "PaneFrame",
    "active_panes",
    "flatten_scroll_areas",
    "is_pane",
    "pane_for",
    "register_pane",
    "tracker",
]

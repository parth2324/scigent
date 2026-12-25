"""The animated black-hole S behind the Subagents pane (user, 2026-12-23: moved here from the session
rail, "more visible", spanning the pane).

:class:`SubagentsBackdrop` owns the motion (:class:`~scigent.platforms.qt.shell.logo_orbit.OrbitMark`:
slow at rest, fast while a turn or a child of the shown session runs, paused while the pane is hidden,
the window inactive or minimised, a still frame under reduced motion) and the frames (a cached
:class:`~scigent.platforms.qt.shell.logo_orbit.OrbitLoop` built off the GUI thread, at most
:data:`RENDER_MAX_H` device px tall and scaled up: a background at this opacity does not need more).

It paints into whichever surface shows: the graph's viewport (``SubagentsGraphView.drawBackground``,
in viewport coordinates, so it never pans or zooms with the scene), the list's viewport
(:class:`BackdropTreeView`) or, with no children yet, the panel behind its placeholder. The mark is
centred and fits :data:`MARK_FILL` of the area's smaller side, at ``theme.subagents_mark_alpha``.

First show (user, 2026-12-24: "background load delay for first load"): the pane is built hidden at
startup, and :data:`PREWARM_DELAY_MS` later the backdrop starts its loop for the size the pane will
likely use and renders :data:`PREWARM_FRAMES` of it off the GUI thread, before anyone opens it. A loop with no
frame yet takes the still frame persisted by an earlier launch (``logo_orbit.load_still_frame``, a raw
read of about a millisecond), else a cheap untextured still (:data:`PLACEHOLDER_H` px, scaled), so the
mark shows on the very first paint; frame 0 is persisted once rendered (``logo_orbit.save_still_frame``).
"""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any, Final

import shiboken6
from PySide6.QtCore import QEvent, QObject, QRect, QRectF, QTimer
from PySide6.QtGui import QGuiApplication, QImage, QPainter
from PySide6.QtWidgets import QTreeView, QWidget

from scigent.platforms.qt import flash
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.shell import logo_orbit
from scigent.platforms.qt.shell.logo_orbit import OrbitLoop, OrbitMark

__all__ = [
    "MARK_FILL",
    "PREWARM_DELAY_MS",
    "PREWARM_FRAMES",
    "RENDER_MAX_H",
    "BackdropTreeView",
    "SubagentsBackdrop",
    "mark_rect",
]

#: The mark spans this share of the area's smaller side (centred).
MARK_FILL: Final = 0.88
#: Frames are rendered at most this tall (device px) and scaled to the mark rect.
RENDER_MAX_H: Final = 320
#: Render heights snap to this step (fewer loop rebuilds while a pane is resized).
RENDER_STEP: Final = 40
#: Below this mark height (logical px) nothing is drawn.
MARK_MIN_H: Final = 48
#: After construction (the pane is built hidden at startup), start rendering the likely loop this late:
#: after the window's first paint, well before a user opens the pane.
PREWARM_DELAY_MS: Final = 800
#: The cheap warm-up (stand-in still, raster setup; see ``SubagentsBackdrop._warm_up``) runs this soon.
WARMUP_DELAY_MS: Final = 150
#: The prewarm renders only this many frames, evenly spread (``OrbitLoop.fill`` builds coarse to fine),
#: so a pane nobody opens costs a second of worker time, not the whole loop; the first paint fills the rest.
PREWARM_FRAMES: Final = 8
#: The stand-in still while a loop has no frame yet: rendered this tall (below ``logo_orbit.GAS_MIN_PX``,
#: so untextured and cheap; on the frame worker at construction) and scaled to the mark.
PLACEHOLDER_H: Final = logo_orbit.GAS_MIN_PX - 1
_RUNNING_TURN: Final = frozenset({"running", "interrupting"})


def mark_rect(area: QRect) -> QRect:
    """The mark's rect in ``area``: centred, :data:`MARK_FILL` of the smaller side (aspect kept);
    empty when that is under :data:`MARK_MIN_H`."""
    aspect = logo_orbit.mark_aspect()
    h = min(area.height(), area.width() / aspect) * MARK_FILL
    if h < MARK_MIN_H:
        return QRect()
    w = h * aspect
    x = area.left() + (area.width() - w) / 2
    y = area.top() + (area.height() - h) / 2
    return QRectF(x, y, w, h).toAlignedRect()


class SubagentsBackdrop(QObject):
    """See the module docstring. ``target`` returns the widget showing now and its area (in that
    widget's coordinates); the owner calls :meth:`set_busy_children` and :meth:`set_session`."""

    def __init__(self, owner: QWidget, target: Callable[[], tuple[QWidget | None, QRect]], hub: Any = None) -> None:
        super().__init__(owner)
        self._owner = owner
        self._target = target
        self.orbit = OrbitMark(self)
        self.orbit.changed.connect(self.repaint)
        self._loop: OrbitLoop | None = None
        self._loop_key: tuple | None = None
        self._fallback: OrbitLoop | None = None
        self._placeholder: tuple[tuple, QImage] | None = None
        self._filling_all = False
        self._children_busy = False
        self._turn_busy = False
        self._session = ""
        self.paints = 0  # tests
        owner.installEventFilter(self)
        if hub is not None:
            hub.turnStateChanged.connect(self._on_turn_state)
        gui = QGuiApplication.instance()
        if gui is not None:
            gui.focusWindowChanged.connect(self._sync_active)
            gui.applicationStateChanged.connect(self._sync_active)
        self._sync_active()
        QTimer.singleShot(WARMUP_DELAY_MS, self, self._warm_up)
        QTimer.singleShot(PREWARM_DELAY_MS, self, self.prewarm)

    # ------------------------------------------------------------------ motion
    @property
    def busy(self) -> bool:
        return self.orbit.busy

    def set_session(self, session_id: str) -> None:
        if session_id != self._session:
            self._session = session_id
            self._turn_busy = False
            self.orbit.set_busy(self._children_busy)

    def set_busy_children(self, busy: bool) -> None:
        """True while a child of the shown session runs (the panel's activity summary)."""
        self._children_busy = bool(busy)
        self.orbit.set_busy(self._children_busy or self._turn_busy)

    def _on_turn_state(self, status: Any) -> None:
        if getattr(status, "session_id", None) != self._session or not self._session:
            return
        self._turn_busy = getattr(status, "state", None) in _RUNNING_TURN
        self.orbit.set_busy(self._children_busy or self._turn_busy)

    def _sync_active(self, *_: Any) -> None:
        owner = self._owner
        if not shiboken6.isValid(owner):  # app-wide signals may still arrive while the pane is torn down
            return
        win = owner.window()
        self.orbit.set_active(owner.isVisible() and win is not None and win.isActiveWindow() and not win.isMinimized())

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        if watched is self._owner and event.type() in (
            QEvent.Type.Show,
            QEvent.Type.Hide,
            QEvent.Type.WindowStateChange,
            QEvent.Type.WindowActivate,
            QEvent.Type.WindowDeactivate,
        ):
            self._sync_active()
        return False

    # ------------------------------------------------------------------ frames
    def render_size(self, rect: QRect) -> tuple[int, int]:
        """The loop's frame size (device px at dpr 1) for a mark drawn in ``rect`` on this screen."""
        dpr = float(self._owner.devicePixelRatioF() or 1.0)
        h = min(RENDER_MAX_H, math.ceil(rect.height() * dpr / RENDER_STEP) * RENDER_STEP)
        return max(1, round(h * logo_orbit.mark_aspect())), max(1, h)

    def loop(self) -> OrbitLoop | None:
        return self._loop

    def _warm_up(self) -> None:
        """Off the GUI thread, both tiny: the stand-in still, and Qt's one-off raster setup (so the
        first paint of a cached frame is a blit)."""
        if self._placeholder is None:
            key = self._placeholder_key()
            logo_orbit.render_orbit_async(
                *self._placeholder_size(),
                logo_orbit.STATIC_ANGLE,
                dark=key[0],
                on_result=lambda image, k=key: self._set_placeholder(k, image),
                context=self,
            )
        logo_orbit.warm_painting()

    def prewarm(self) -> None:
        """Start the loop for the size the pane will likely show (its current area, else the largest
        render size) before it is ever shown; a no-op once a loop exists. The first paint then finds
        frames, or at worst a loop already rendering."""
        if self._loop is not None or not shiboken6.isValid(self._owner):
            return
        _widget, area = self._target()
        rect = mark_rect(area) if area.isValid() else QRect()
        if rect.isEmpty():
            dpr = float(self._owner.devicePixelRatioF() or 1.0)
            h = math.ceil(RENDER_MAX_H / dpr)
            rect = QRect(0, 0, math.ceil(h * logo_orbit.mark_aspect()), h)
        self._ensure_loop(rect, limit=PREWARM_FRAMES)

    def _ensure_loop(self, rect: QRect, *, limit: int | None = None) -> None:
        """The loop for a mark drawn in ``rect``, filling: every frame, or at most ``limit`` (the
        prewarm's coarse frames; a later call without a limit fills the rest)."""
        dark = theme.is_dark()
        colours = tuple(c.rgba() for c in theme.logo_orbit_colors(dark=dark, scheme=logo_orbit.DEFAULT_SCHEME))
        key = (*self.render_size(rect), dark, colours)
        if key == self._loop_key:
            if limit is None and not self._filling_all:
                self._fill(None)
            return
        old = self._loop
        if old is not None:
            try:
                old.frameReady.disconnect(self._on_frame_ready)
            except (RuntimeError, TypeError):
                pass
            if old.built_count():
                self._fallback = old  # scaled meanwhile, until the new loop has a frame
        w, h = key[0], key[1]
        loop = logo_orbit.orbit_frames(w, h, dark=dark, dpr=1.0)
        self._loop, self._loop_key = loop, key
        if not loop.built_count():
            logo_orbit.load_still_frame(loop)  # an earlier launch's frame 0: shows on this very paint
        loop.frameReady.connect(self._on_frame_ready)
        if loop.built_count():
            self._fallback = None
        elif self._fallback is None:
            self._placeholder_image()  # (if it must render now: before the fill competes for the GIL)
        self._filling_all = False
        self._fill(limit)

    def _fill(self, limit: int | None) -> None:
        loop = self._loop
        if loop is None:
            return
        self._filling_all = limit is None
        if loop.complete():
            return
        if not flash.animations_enabled():
            limit = 1  # under reduced motion only the still frame (the loop's frame 0) is ever shown
        loop.fill(self.orbit.angle, limit=limit)

    def _on_frame_ready(self, index: int) -> None:
        self._fallback = None
        if index == 0 and self._loop is not None:
            logo_orbit.save_still_frame(self._loop)  # the next launch shows it on its first paint
        self.repaint()

    @staticmethod
    def _placeholder_key() -> tuple:
        dark = theme.is_dark()
        return dark, tuple(c.rgba() for c in theme.logo_orbit_colors(dark=dark, scheme=logo_orbit.DEFAULT_SCHEME))

    @staticmethod
    def _placeholder_size() -> tuple[int, int]:
        return max(1, round(PLACEHOLDER_H * logo_orbit.mark_aspect())), PLACEHOLDER_H

    def _set_placeholder(self, key: tuple, image: QImage) -> None:
        if self._placeholder is None and key == self._placeholder_key():
            self._placeholder = (key, image)

    def _placeholder_image(self) -> QImage:
        """The untextured still (:data:`PLACEHOLDER_H`), for paints before any frame exists: the one
        rendered off the GUI thread at construction, else (opened at once, or a theme switch) now."""
        key = self._placeholder_key()
        if self._placeholder is None or self._placeholder[0] != key:
            image = logo_orbit.render_orbit(*self._placeholder_size(), logo_orbit.STATIC_ANGLE, dark=key[0])
            self._placeholder = (key, image)
        return self._placeholder[1]

    # ------------------------------------------------------------------ painting
    def paint(self, painter: QPainter, area: QRect) -> None:
        """Draw the current frame centred in ``area`` (device-independent widget coordinates)."""
        rect = mark_rect(area)
        if rect.isEmpty():
            return
        self._ensure_loop(rect)
        image = self._loop.compose(self.orbit.angle) if self._loop is not None else None
        if image is None and self._fallback is not None:
            image = self._fallback.compose(self.orbit.angle)
        if image is None:
            image = self._placeholder_image()
        self.paints += 1
        painter.save()
        try:
            painter.setOpacity(theme.subagents_mark_alpha())
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            painter.drawImage(QRectF(rect), image, QRectF(image.rect()))
        finally:
            painter.restore()

    def repaint(self) -> None:
        """Repaint only the mark's rect on the surface that shows now."""
        widget, area = self._target()
        if widget is None or not shiboken6.isValid(widget) or not widget.isVisible():
            return
        rect = mark_rect(area)
        if not rect.isEmpty():
            widget.update(rect.adjusted(-1, -1, 1, 1))


class BackdropTreeView(QTreeView):
    """The Subagents list: a ``QTreeView`` with the backdrop painted under its rows, fixed to the
    viewport (a scroll repaints the whole viewport instead of blitting the mark along)."""

    backdrop: SubagentsBackdrop | None = None

    def paintEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        if self.backdrop is not None:
            p = QPainter(self.viewport())
            try:
                p.setClipRegion(event.region())
                self.backdrop.paint(p, self.viewport().rect())
            finally:
                p.end()
        super().paintEvent(event)

    def scrollContentsBy(self, dx: int, dy: int) -> None:  # noqa: N802 - Qt override
        super().scrollContentsBy(dx, dy)
        if self.backdrop is not None:
            self.viewport().update()

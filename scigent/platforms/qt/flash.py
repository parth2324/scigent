"""Thin-border flash feedback (TODO.md "Row flash feedback", user decision 2026-12-22).

Three kinds, coloured by ``rendering.theme.FLASH_COLORS``:

* ``stopping`` — pulses continuously from the stop request until :meth:`FlashTracker.stop` (the
  child reached a terminal state);
* ``started`` — about two pulses, then off;
* ``finished`` — about two pulses in the brighter green, then off.

One :class:`FlashTracker` drives any number of keys (tree rows) from ONE ``QVariantAnimation``
(~600 ms period, border alpha). Each tick emits :attr:`FlashTracker.updated` with the keys that are
flashing, so a view repaints only those rows. When the OS asks for reduced motion (see
:func:`animations_enabled`) the border is drawn statically instead: ``started`` / ``finished`` show
for the same ~1.2 s and ``stopping`` stays on until stopped.
"""

from __future__ import annotations

import math
import os
import sys
import time

from PySide6.QtCore import QEasingCurve, QObject, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QApplication

from scigent.platforms.qt.rendering.theme import flash_color, with_alpha

PULSE_MS = 600
PULSES = 2
FLASH_KINDS: tuple[str, ...] = ("stopping", "started", "finished")
BORDER_WIDTH = 1.5
#: ``SCIGENT_QT_REDUCE_MOTION=1`` forces the static border; ``=0`` forces pulsing (tests, demos).
REDUCE_MOTION_ENV = "SCIGENT_QT_REDUCE_MOTION"


def _windows_animations_off() -> bool:
    """Windows "Animation effects" off (Settings → Accessibility → Visual effects)."""
    try:
        import ctypes

        value = ctypes.c_int(1)
        spi_getclientareaanimation = 0x1042
        if ctypes.windll.user32.SystemParametersInfoW(spi_getclientareaanimation, 0, ctypes.byref(value), 0):
            return not bool(value.value)
    except Exception:  # noqa: BLE001 - cosmetic probe, never fatal
        pass
    return False


def animations_enabled() -> bool:
    """False when the user asked the OS (or the env override) for reduced motion."""
    forced = os.environ.get(REDUCE_MOTION_ENV)
    if forced is not None and forced.strip() != "":
        return forced.strip() in ("0", "false", "no")
    if sys.platform == "win32" and _windows_animations_off():
        return False
    app = QApplication.instance()
    if app is not None and QApplication.platformName() not in ("offscreen", "minimal"):
        return QApplication.isEffectEnabled(Qt.UIEffect.UI_General)
    return True


class FlashTracker(QObject):
    """Per-key flash state + one shared animation; see the module docstring."""

    #: Keys whose border changed this tick (or just ended): repaint those rows.
    updated = Signal(object)  # frozenset[str]

    def __init__(self, parent: QObject | None = None, *, animate: bool | None = None) -> None:
        super().__init__(parent)
        self._flashes: dict[str, tuple[str, float]] = {}  # key -> (kind, monotonic start)
        self._phase = 0.0
        self.animate = animations_enabled() if animate is None else animate
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setDuration(PULSE_MS)
        self._anim.setLoopCount(-1)
        self._anim.setEasingCurve(QEasingCurve.Type.Linear)
        self._anim.valueChanged.connect(self._tick)
        self._expiry = QTimer(self)
        self._expiry.setSingleShot(True)
        self._expiry.timeout.connect(self._expire)

    # ------------------------------------------------------------------------------------- API
    def flash(self, key: str, kind: str) -> None:
        if kind not in FLASH_KINDS or not key:
            return
        current = self._flashes.get(key)
        if current is not None and current[0] == "stopping" and kind == "started":
            return  # a stop in flight outranks a late "started"
        self._flashes[key] = (kind, time.monotonic())
        self._run()
        self.updated.emit(frozenset({key}))

    def stop(self, key: str) -> None:
        if self._flashes.pop(key, None) is not None:
            self.updated.emit(frozenset({key}))
        self._run()

    def clear(self) -> None:
        keys = frozenset(self._flashes)
        self._flashes.clear()
        self._run()
        if keys:
            self.updated.emit(keys)

    def kind(self, key: str) -> str | None:
        entry = self._flashes.get(key)
        return entry[0] if entry is not None else None

    def keys(self) -> frozenset[str]:
        return frozenset(self._flashes)

    @property
    def active(self) -> bool:
        return bool(self._flashes)

    def alpha(self, key: str) -> float:
        """Border opacity now (0 = no border)."""
        entry = self._flashes.get(key)
        if entry is None:
            return 0.0
        if not self.animate:
            return 1.0
        kind, start = entry
        elapsed_ms = (time.monotonic() - start) * 1000.0
        if kind != "stopping" and elapsed_ms >= PULSE_MS * PULSES:
            return 0.0
        # each pulse rises and falls once; never fully transparent while "stopping"
        wave = math.sin(math.pi * ((elapsed_ms % PULSE_MS) / PULSE_MS))
        return (0.35 + 0.65 * wave) if kind == "stopping" else wave

    def color(self, key: str, *, dark: bool | None = None) -> QColor | None:
        entry = self._flashes.get(key)
        if entry is None:
            return None
        a = self.alpha(key)
        if a <= 0.01:
            return None
        return with_alpha(flash_color(entry[0], dark=dark), a)

    # ------------------------------------------------------------------------------- internals
    def _run(self) -> None:
        if not self._flashes:
            self._anim.stop()
            self._expiry.stop()
            return
        if self.animate:
            if self._anim.state() != QVariantAnimation.State.Running:
                self._anim.start()
        self._schedule_expiry()

    def _schedule_expiry(self) -> None:
        now = time.monotonic()
        ends = [s + PULSE_MS * PULSES / 1000.0 for k, s in self._flashes.values() if k != "stopping"]
        if not ends:
            self._expiry.stop()
            return
        self._expiry.start(max(1, int((min(ends) - now) * 1000) + 1))

    def _expire(self) -> None:
        now = time.monotonic()
        done = [
            key
            for key, (kind, start) in self._flashes.items()
            if kind != "stopping" and (now - start) * 1000.0 >= PULSE_MS * PULSES
        ]
        for key in done:
            del self._flashes[key]
        self._run()
        if done:
            self.updated.emit(frozenset(done))

    def _tick(self, _value: object) -> None:
        if self._flashes:
            self.updated.emit(frozenset(self._flashes))


def paint_flash_border(
    painter: QPainter,
    rect,
    color: QColor | None,
    *,
    left: bool = True,
    right: bool = True,
    radius: float = 0.0,
) -> None:
    """Draw the thin flash border inside ``rect`` (a QRect/QRectF). ``left``/``right`` False draw only
    the top and bottom edges, for the middle cells of a multi-column row."""
    if color is None:
        return
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(color, BORDER_WIDTH)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    half = BORDER_WIDTH / 2.0
    r = rect.toRectF() if hasattr(rect, "toRectF") else rect
    r = r.adjusted(half, half, -half, -half)
    if left and right:
        painter.drawRoundedRect(r, radius, radius)
    else:
        painter.drawLine(r.topLeft(), r.topRight())
        painter.drawLine(r.bottomLeft(), r.bottomRight())
        if left:
            painter.drawLine(r.topLeft(), r.bottomLeft())
        if right:
            painter.drawLine(r.topRight(), r.bottomRight())
    painter.restore()

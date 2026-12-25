"""Runtime controls for the active session: the composer's profile label and its popover.

UI_POLISH §5a.2-3, UI_PHASE_B §3 WS3.6. The only thing in the composer row is a flat, muted **profile
label** reading the active runtime profile's name ("Balanced", "Deep", "Fast" — served by
``CoreFacade.list_runtime_profiles``) or **"Custom"** when the session's model + effort match none
(:func:`~scigent.platforms.qt.contracts.match_profile`). Clicking it (or Enter/Space on it) opens the
:class:`RuntimeControlsPopover`, the one editing surface: the profile list (a choice applies
``set_runtime_controls(sid, profile.changes())``, specialist keys included), the host model combo and the
magnetic effort slider. The specialist model + effort are not edited here (UI_SHELL_D §3.7); a profile
still carries them.

Shown only when ``get_runtime_controls(sid).editable`` is True (the session host hides the controls for
machine-driven sessions and non-api worker backends); otherwise the bar hides itself. A change calls
``set_runtime_controls`` off the GUI thread; on error the previous values are restored and ``failed``
carries the message. Esc closes the popover and ``popoverClosed`` lets the chat view refocus the edit.

The context ring is NOT part of this bar (the bar hides when not editable; the ring must not): it is its
own composer accessory, :class:`~.context_ring.ContextRing`, docked right of this bar by the chat view.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from PySide6.QtCore import QPoint, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QFontMetrics, QHideEvent, QKeyEvent, QMouseEvent, QPainter, QPaintEvent
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QStyle,
    QStyleOptionToolButton,
    QStylePainter,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import chrome
from scigent.platforms.qt.chat.effort_slider import EffortSlider
from scigent.platforms.qt.contracts import RuntimeControls, RuntimeProfile, match_profile
from scigent.platforms.qt.rendering.theme import SHAPE, palette
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade

CUSTOM_LABEL = "Custom"


def _short(model: str) -> str:
    return model.removeprefix("claude-")


class ProfileLabel(QToolButton):
    """A flat button whose text is painted in ``muted`` (the ``flat`` QSS paints the hover/pressed box)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("profileButton")
        chrome.set_variant(self, "flat")
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.key_click = False

    def _chevron(self) -> int:
        return SHAPE.glyph - SHAPE.space_xs

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        fm = QFontMetrics(self.font())
        margin = int(SHAPE.focus_gap) + 1
        w = fm.horizontalAdvance(self.text()) + SHAPE.space_xs + self._chevron() + 2 * SHAPE.space_sm + 2 * margin
        return QSize(w, max(SHAPE.button_h, fm.height() + 2 * margin + SHAPE.space_xs))

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Enter opens like Space
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.key_click = True
            self.click()
            return
        if event.key() == Qt.Key.Key_Space:
            self.key_click = True
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        self.key_click = False
        super().mousePressEvent(event)

    def take_key_click(self) -> bool:
        """Whether the current click came from the keyboard (and forget it)."""
        was, self.key_click = self.key_click, False
        return was

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        sp = QStylePainter(self)
        opt = QStyleOptionToolButton()
        self.initStyleOption(opt)
        opt.text = ""
        sp.drawComplexControl(QStyle.ComplexControl.CC_ToolButton, opt)
        t = palette()
        margin = int(SHAPE.focus_gap) + 1
        r = self.rect().adjusted(margin + SHAPE.space_sm, 0, -(margin + SHAPE.space_sm), 0)
        sp.setPen(t.color("muted") if self.isEnabled() else t.color("disabled"))
        sp.drawText(r, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), self.text())
        size = self._chevron()
        icon = chrome.glyph_icon("expand", role="muted", size=size)
        icon.paint(sp, r.right() - size + 1, r.center().y() - size // 2 + 1, size, size)
        sp.end()


class _ProfileChoice(QToolButton):
    """A profile in the popover: flat, checkable, the accent selected-row look when checked; Enter
    activates it like Space (as on the profile label)."""

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        chrome.set_variant(self, "flat")
        self.setProperty("selection", "accent")  # app QSS: accent_fill + accent text when checked
        self.setCheckable(True)
        self.setText(text)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.click()
            return
        super().keyPressEvent(event)


class RuntimeControlsPopover(QFrame):
    """A ``Qt.Popup`` holding the profile list and the host model + effort."""

    profileChosen = Signal(object)  # RuntimeProfile
    closed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setObjectName("runtimeControlsPopover")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAccessibleName("Model and effort")
        self.profile_buttons: dict[str, QToolButton] = {}

        # The profile choices are a form row like Model and Effort (one label column, left-aligned fields).
        self._profiles_box = QWidget(self)
        self._profiles_box.setObjectName("profileChoices")
        self._profiles_row = QHBoxLayout(self._profiles_box)
        self._profiles_row.setContentsMargins(0, 0, 0, 0)
        self._profiles_row.setSpacing(SHAPE.space_xs)
        self._profiles_row.addStretch(1)

        self.model_combo = QComboBox(self)
        self.model_combo.setObjectName("hostModel")
        self.model_combo.setToolTip("Host model")
        self.effort_slider = EffortSlider(self)
        self.effort_slider.setObjectName("hostEffort")

        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(SHAPE.space_md)
        form.addRow("Profile", self._profiles_box)
        form.addRow("Model", self.model_combo)
        form.addRow("Effort", self.effort_slider)

        layout = QVBoxLayout(self)
        pad = SHAPE.space_md
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(SHAPE.space_sm)
        layout.addLayout(form)
        self.setMinimumWidth(320)

    # ------------------------------------------------------------------------------------ content
    def set_profiles(self, profiles: Sequence[RuntimeProfile], current: RuntimeProfile | None) -> None:
        names = [p.name for p in profiles]
        if names != list(self.profile_buttons):
            for btn in self.profile_buttons.values():
                self._profiles_row.removeWidget(btn)
                btn.deleteLater()
            self.profile_buttons = {}
            for profile in profiles:
                btn = _ProfileChoice(profile.name, self._profiles_box)
                btn.setObjectName(f"profile_{profile.name}")
                btn.clicked.connect(lambda _c=False, p=profile: self._choose(p))
                self._profiles_row.insertWidget(self._profiles_row.count() - 1, btn)  # before the stretch
                self.profile_buttons[profile.name] = btn
        for profile in profiles:
            btn = self.profile_buttons[profile.name]
            btn.setChecked(current is not None and profile.name == current.name)
            btn.setToolTip(f"{_short(profile.host_model)} · {profile.host_effort}")

    def _choose(self, profile: RuntimeProfile) -> None:
        self.profileChosen.emit(profile)

    # ------------------------------------------------------------------------------------ popup
    def popup_above(self, anchor: QWidget, *, keyboard: bool = False) -> None:
        """Show left-aligned above ``anchor`` (the profile label), clamped to its screen.

        ``keyboard``: opened with Enter/Space, so focus lands with a keyboard reason and its ring shows.
        """
        self.adjustSize()
        size = self.size()
        gap = SHAPE.space_xs
        pos = anchor.mapToGlobal(QPoint(0, -size.height() - gap))
        screen = anchor.screen()
        if screen is not None:
            area = screen.availableGeometry()
            if pos.y() < area.top():
                pos.setY(anchor.mapToGlobal(QPoint(0, anchor.height() + gap)).y())
            pos.setX(max(area.left(), min(pos.x(), area.right() - size.width() + 1)))
            pos.setY(max(area.top(), min(pos.y(), area.bottom() - size.height() + 1)))
        self.move(pos)
        self.show()
        self.raise_()
        self.activateWindow()
        first = next((b for b in self.profile_buttons.values() if b.isChecked()), None)
        first = first or next(iter(self.profile_buttons.values()), None)
        reason = Qt.FocusReason.ShortcutFocusReason if keyboard else Qt.FocusReason.PopupFocusReason
        (first or self.model_combo).setFocus(reason)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
            return
        super().keyPressEvent(event)

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802 - Qt override
        super().hideEvent(event)
        self.closed.emit()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        t = palette()
        p = QPainter(self)
        chrome.paint_rounded_card(
            p,
            QRectF(self.rect()),
            fill=t.color("window_base"),
            border=t.hairline(),
            width=SHAPE.border_rest,
            radius=SHAPE.radius_popup,
        )
        p.end()


class RuntimeControlsBar(QWidget):
    changed = Signal(object)  # RuntimeControls (after a successful set)
    failed = Signal(str)
    popoverClosed = Signal()

    def __init__(self, core: CoreFacade, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("runtimeControls")
        self.core = core
        self.session_id = ""
        self.controls: RuntimeControls | None = None
        self.profiles: list[RuntimeProfile] = []
        self._gen = 0
        self._updating = False

        #: the profile label: the one compact control docked in the composer row
        self.button = ProfileLabel(self)
        self.popover = RuntimeControlsPopover(self)
        self.model_combo = self.popover.model_combo
        self.effort_slider = self.popover.effort_slider
        self._set_label(CUSTOM_LABEL)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.button)

        self.button.clicked.connect(self.open_popover)
        self.popover.closed.connect(self.popoverClosed.emit)
        self.popover.profileChosen.connect(lambda p: self._set(p.changes()))
        self.model_combo.activated.connect(lambda _i: self._set({"host_model": self.model_combo.currentText()}))
        self.effort_slider.valueChanged.connect(lambda v: self._set({"host_effort": v}))
        self.hide()

    # ------------------------------------------------------------------------------------ session
    def set_session(self, session_id: str | None) -> None:
        self.session_id = session_id or ""
        self._gen += 1
        self.controls = None
        self.popover.hide()
        self.hide()
        if not self.session_id:
            return
        gen, sid, core = self._gen, self.session_id, self.core

        def job() -> tuple[RuntimeControls, list[RuntimeProfile]]:
            controls = core.get_runtime_controls(sid)
            try:
                profiles = list(core.list_runtime_profiles(sid))
            except Exception:  # noqa: BLE001 - no profiles: the label reads "Custom", the popover still edits
                profiles = []
            return controls, profiles

        run_async(
            job,
            on_result=lambda res: self._apply(gen, res[0], res[1]),
            on_error=lambda _exc: self.hide(),
            context=self,
        )

    def _apply(self, gen: int, controls: RuntimeControls, profiles: Sequence[RuntimeProfile] | None = None) -> None:
        if gen != self._gen:
            return
        if profiles is not None:
            self.profiles = list(profiles)
        self.controls = controls
        if not controls.editable:
            self.popover.hide()
            self.hide()
            return
        self._updating = True
        try:
            self._fill(self.model_combo, controls.models, controls.host_model)
            self.effort_slider.set_levels(controls.efforts)
            self.effort_slider.set_value(controls.host_effort)
            self.popover.set_profiles(self.profiles, match_profile(controls, self.profiles))
        finally:
            self._updating = False
        self._set_label(self.label_text(controls, self.profiles))
        self.button.setToolTip(f"{_short(controls.host_model)} · {controls.host_effort} — click to change")
        self.show()

    @staticmethod
    def label_text(controls: RuntimeControls, profiles: Sequence[RuntimeProfile]) -> str:
        """What the profile label reads: the matching profile's name, else ``"Custom"``."""
        profile = match_profile(controls, profiles)
        return profile.name if profile is not None else CUSTOM_LABEL

    def text(self) -> str:
        return self.button.text()

    def _set_label(self, text: str) -> None:
        self.button.setText(text)
        self.button.setAccessibleName(f"Model profile: {text}")
        self.button.updateGeometry()

    @staticmethod
    def _fill(combo: QComboBox, values: tuple[str, ...], current: str) -> None:
        combo.clear()
        combo.addItems(list(values))
        if current not in values:
            combo.addItem(current)
        combo.setCurrentText(current)

    # ------------------------------------------------------------------------------------ popover
    def open_popover(self) -> None:
        if self.controls is None or not self.controls.editable:
            return
        self.popover.popup_above(self.button, keyboard=self.button.take_key_click())

    # ------------------------------------------------------------------------------------ changes
    def _set(self, changes: Mapping[str, object]) -> None:
        if self._updating or not self.session_id or self.controls is None:
            return
        previous = self.controls
        gen, sid = self._gen, self.session_id
        run_async(
            self.core.set_runtime_controls,
            sid,
            dict(changes),
            on_result=lambda rc: self._on_set(gen, rc),
            on_error=lambda exc: self._on_set_error(gen, previous, exc),
            context=self,
        )

    def _on_set(self, gen: int, controls: RuntimeControls) -> None:
        if gen != self._gen:
            return
        self._apply(gen, controls)
        self.changed.emit(controls)

    def _on_set_error(self, gen: int, previous: RuntimeControls, exc: BaseException) -> None:
        if gen != self._gen:
            return
        self._apply(gen, previous)
        self.failed.emit(str(exc) or type(exc).__name__)

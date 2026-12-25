"""The window menu as a pop-over: a short, single-column list of the commands worth a menu row.

The main window has no menu bar. A borderless three-line button at the bottom left opens
:class:`MenuPopover`: a ``Qt.Popup`` card with ONE column of groups stacked top to bottom (no grid,
so no ragged empty corner). A group with a title gets a small muted section label; a group with an
empty title is a footer set off by a hairline (the main window's Settings and Quit). Each row is one
``QAction`` and mirrors it live: text (mnemonics stripped), enabled state, a check mark for a checked
checkable action, the first shortcut as a muted hint, and a chevron for a submenu (``Move to
Project``), which pops its ``QMenu`` beside the row.

ONE active row, as in ``QMenu``: hovering an enabled row focuses it, so the mouse and the keyboard
never highlight two rows at once. The active row (focused or pressed) gets the pressed fill and a short
accent bar at its left edge (the focus indicator, >= 3:1 against the card; the text colour when the
accent is too faint). Nothing carries an accent while no row is active (calm at rest). The shortcut
hint is muted, lifted toward the text colour where needed to keep 4.5:1 on the active row's fill.

A plain separator is a small gap; a separator WITH text is a muted sub-heading. Keyboard: Up / Down
walk the enabled rows (wrapping), Home / End, Enter / Return / Space activate, Right opens a submenu
row with its first item active (Left or Escape in that submenu comes back to the pop-over on the same
row), Escape closes, and so do the keys that opened it (``close_keys``: F10, Ctrl+Shift+P) and a lone
Alt tap; a click away closes too (``Qt.Popup``). A letter jumps to the row with that mnemonic (the
``&`` letter, else the label's first letter): one match activates it, several cycle the focus. Opened
from the keyboard, the rows underline their mnemonic letters. Activating a row closes the pop-over
first, then triggers the action on the next event-loop turn (so a dialog sees the window's own focus
again).

Accessibility: the pop-over reports the ``PopupMenu`` role and each row ``MenuItem`` (checkable /
checked from its action, ``hasPopup`` for a submenu row), through an accessible-interface factory
installed once (:func:`install_accessibility`).

The shortcuts themselves stay on the window's actions, so they work with the pop-over closed.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAccessible,
    QAccessibleInterface,
    QAccessibleStateChangeEvent,
    QAction,
    QColor,
    QFont,
    QHideEvent,
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPaintEvent,
)
from PySide6.QtWidgets import QAbstractButton, QAccessibleWidget, QFrame, QLabel, QMenu, QVBoxLayout, QWidget
from shiboken6 import isValid

from scigent.platforms.qt import chrome
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.rendering.theme import SHAPE

__all__ = [
    "MenuGroup",
    "MenuPopover",
    "MenuRow",
    "action_label",
    "contrast_ratio",
    "focus_indicator_color",
    "hint_color",
    "install_accessibility",
    "mnemonic",
    "shortcut_hint",
]

#: One group: its title (``""``: an unlabelled footer under a hairline) and its actions (separators included).
MenuGroup = tuple[str, Sequence[QAction]]

_CHECK_W: Final = 16  # the check-mark column
_PAD_X: Final = SHAPE.space_sm
_ROW_V_PAD: Final = 5
_HINT_GAP: Final = SHAPE.space_xl
_NAV_KEYS: Final = frozenset(
    {Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Home, Qt.Key.Key_End}
)
_MODIFIER_KEYS: Final = frozenset({Qt.Key.Key_Shift, Qt.Key.Key_Control, Qt.Key.Key_Alt, Qt.Key.Key_Meta})
#: Modifiers a mnemonic letter may carry (Shift for capitals; Alt: "menu mode" the Windows way).
_MNEMONIC_MODS: Final = (
    Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.KeypadModifier
)
_BAR_W: Final = 3  # the active row's accent bar (focus indicator)
_BAR_INSET_Y: Final = 6
#: WCAG AA: small text 4.5:1; a focus indicator (non-text) 3:1.
TEXT_CONTRAST: Final = 4.5
FOCUS_CONTRAST: Final = 3.0


def _parse_mnemonic(text: str) -> tuple[str, int]:
    """``text`` without ``&`` markers (``&&`` is a literal ampersand) and the index of its mnemonic letter
    in that label (``-1``: none marked)."""
    out: list[str] = []
    index = -1
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "&" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt == "&":
                out.append("&")
            else:
                if index < 0:
                    index = len(out)
                out.append(nxt)
            i += 2
            continue
        if ch != "&":
            out.append(ch)
        i += 1
    return "".join(out), index


def action_label(action: QAction) -> str:
    """``action``'s text without mnemonics (``&&`` is a literal ampersand)."""
    return _parse_mnemonic(action.text())[0]


def _mnemonic_index(action: QAction) -> int:
    """Index (in :func:`action_label`) of the row's mnemonic: the ``&`` letter, else the first letter."""
    label, index = _parse_mnemonic(action.text())
    if index >= 0 and label[index].isalnum():
        return index
    return next((i for i, ch in enumerate(label) if ch.isalnum()), -1)


def mnemonic(action: QAction) -> str:
    """The lower-case letter that jumps to ``action``'s row (``""``: none)."""
    index = _mnemonic_index(action)
    return action_label(action)[index].casefold() if index >= 0 else ""


def _luminance(c: QColor) -> float:
    def chan(v: float) -> float:
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    return 0.2126 * chan(c.redF()) + 0.7152 * chan(c.greenF()) + 0.0722 * chan(c.blueF())


def contrast_ratio(a: QColor | str, b: QColor | str) -> float:
    """WCAG contrast of two opaque colours."""
    la, lb = sorted((_luminance(QColor(a)), _luminance(QColor(b))), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _over(fg: QColor, bg: QColor) -> QColor:
    """``fg`` (with alpha) composited over opaque ``bg``."""
    a = fg.alphaF()
    return QColor.fromRgbF(
        fg.redF() * a + bg.redF() * (1 - a),
        fg.greenF() * a + bg.greenF() * (1 - a),
        fg.blueF() * a + bg.blueF() * (1 - a),
    )


def _mix(a: QColor, b: QColor, f: float) -> QColor:
    return QColor.fromRgbF(
        a.redF() + (b.redF() - a.redF()) * f,
        a.greenF() + (b.greenF() - a.greenF()) * f,
        a.blueF() + (b.blueF() - a.blueF()) * f,
    )


def _row_background(t: theme.ThemePalette, active: bool) -> QColor:
    card = t.color("window_base")
    return _over(t.pressed_fill(), card) if active else card


def hint_color(t: theme.ThemePalette, *, active: bool) -> QColor:
    """The shortcut hint's colour: ``muted``, lifted toward ``text`` until it reads at 4.5:1 on the row."""
    bg = _row_background(t, active)
    muted, text = QColor(t.muted), QColor(t.text)
    for step in range(11):
        c = _mix(muted, text, step / 10)
        if contrast_ratio(c, bg) >= TEXT_CONTRAST:
            return c
    return text


def focus_indicator_color(t: theme.ThemePalette) -> QColor:
    """The active row's bar: the accent when it reads at 3:1 on the active fill, else the text colour."""
    bg = _row_background(t, True)
    accent = QColor(t.accent)
    return accent if contrast_ratio(accent, bg) >= FOCUS_CONTRAST else QColor(t.text)


def shortcut_hint(action: QAction) -> str:
    """The first shortcut in the platform's native notation, or ``""``."""
    keys = action.shortcuts()
    return keys[0].toString(QKeySequence.SequenceFormat.NativeText) if keys else ""


class MenuRow(QAbstractButton):
    """One action row (see the module docstring); paints itself from the theme and the live action."""

    def __init__(self, action: QAction, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.action = action
        self.setObjectName(f"MenuRow.{action.objectName() or action_label(action)}")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        #: Underline the mnemonic letter (the pop-over sets it when opened from the keyboard).
        self.show_mnemonic = False
        #: The last activation came from the keyboard (Enter / Return / Space), not a click.
        self.keyboard_activation = False
        self._checked: bool | None = None
        action.changed.connect(self._sync)
        self._sync()

    def is_submenu(self) -> bool:
        return self.action.menu() is not None

    def is_checkable(self) -> bool:
        return self.action.isCheckable()

    def is_checked(self) -> bool:
        return self.action.isCheckable() and self.action.isChecked()

    def _sync(self) -> None:
        self.setText(action_label(self.action))
        self.setAccessibleName(self.text())
        # the check state is the MenuItem's accessible state (_MenuRowAccessible); the hint is the description
        self.setAccessibleDescription(shortcut_hint(self.action))
        checked = self.is_checked()
        if self._checked is not None and checked != self._checked and QAccessible.isActive():
            changed = QAccessible.State()
            changed.checked = True
            QAccessible.updateAccessibility(QAccessibleStateChangeEvent(self, changed))
        self._checked = checked
        self.setEnabled(self.action.isEnabled())
        self.setVisible(self.action.isVisible())
        tip = self.action.toolTip()
        self.setToolTip(tip if tip and tip != self.text() else "")
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        fm = self.fontMetrics()
        hint = shortcut_hint(self.action)
        tail = fm.horizontalAdvance(hint) if hint else (SHAPE.glyph if self.is_submenu() else 0)
        width = _PAD_X + _CHECK_W + _PAD_X + fm.horizontalAdvance(self.text()) + _HINT_GAP + tail + _PAD_X
        return QSize(width, fm.height() + 2 * _ROW_V_PAD)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return self.sizeHint()

    def is_active(self) -> bool:
        """The ONE highlighted row: focused (keyboard or hover) or pressed."""
        return self.isEnabled() and (self.hasFocus() or self.isDown())

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        if event.key() in _NAV_KEYS:
            event.ignore()  # the pop-over walks the rows
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.keyboard_activation = True
            self.click()
            return
        if event.key() == Qt.Key.Key_Space:
            self.keyboard_activation = True  # QAbstractButton clicks on the release
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        self.keyboard_activation = False
        super().mousePressEvent(event)

    def event(self, e: QEvent) -> bool:
        if e.type() == QEvent.Type.HoverEnter and self.isEnabled() and not self.hasFocus():
            self.setFocus(Qt.FocusReason.MouseFocusReason)  # hover and keyboard share one active row
        if e.type() in (
            QEvent.Type.HoverEnter,
            QEvent.Type.HoverLeave,
            QEvent.Type.FocusIn,
            QEvent.Type.FocusOut,
        ):
            self.update()
        return super().event(e)

    def _display_text(self) -> str:
        """The label as ``drawText`` input with ``Qt.TextShowMnemonic``: ``&&`` for a literal ampersand
        and one ``&`` before the mnemonic letter."""
        label = self.text()
        index = _mnemonic_index(self.action)
        if index < 0:
            return label.replace("&", "&&")
        return label[:index].replace("&", "&&") + "&" + label[index:].replace("&", "&&")

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        t = theme.palette()
        enabled = self.isEnabled()
        active = self.is_active()
        text = QColor(t.text) if enabled else QColor(t.disabled)
        muted = hint_color(t, active=active) if enabled else QColor(t.disabled)
        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            r = QRectF(self.rect())
            if active:
                chrome.paint_rounded_card(p, r, fill=t.pressed_fill(), border=None, width=0, radius=SHAPE.radius_button)
                bar = QRectF(2, _BAR_INSET_Y, _BAR_W, max(2.0, r.height() - 2 * _BAR_INSET_Y))
                chrome.paint_rounded_card(
                    p, bar, fill=focus_indicator_color(t), border=None, width=0, radius=_BAR_W / 2
                )
            if self.is_checked():
                g = 14
                path = chrome.glyph_path("check", g)
                path.translate(_PAD_X + (_CHECK_W - g) / 2, r.center().y() - g / 2)
                p.fillPath(path, QColor(t.accent) if enabled else QColor(t.disabled))
            x = _PAD_X + _CHECK_W + _PAD_X
            right = int(r.width()) - _PAD_X
            p.setPen(text)
            mn = Qt.TextFlag.TextShowMnemonic if self.show_mnemonic else Qt.TextFlag.TextHideMnemonic
            p.drawText(
                QRect(x, 0, max(0, right - x), self.height()),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter) | int(mn),
                self._display_text(),
            )
            hint = shortcut_hint(self.action)
            if hint:
                p.setPen(muted)
                p.drawText(
                    QRect(x, 0, max(0, right - x), self.height()),
                    int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                    hint,
                )
            elif self.is_submenu():
                g = SHAPE.glyph - 4
                path = chrome.glyph_path("chevron_right", g)
                path.translate(right - g, r.center().y() - g / 2)
                p.fillPath(path, muted)
        finally:
            p.end()


class _MenuRowAccessible(QAccessibleWidget):
    """A :class:`MenuRow` as a screen reader should hear it: a menu item, checkable when its action is."""

    def __init__(self, row: MenuRow) -> None:
        super().__init__(row, QAccessible.Role.MenuItem)

    def role(self) -> QAccessible.Role:
        return QAccessible.Role.MenuItem

    def state(self) -> QAccessible.State:
        s = super().state()
        row = self.widget()
        if isinstance(row, MenuRow):
            s.checkable = row.is_checkable()
            s.checked = row.is_checked()
            s.hasPopup = row.is_submenu()
            s.focusable = True
        return s

    def text(self, t: QAccessible.Text) -> str:
        row = self.widget()
        if t == QAccessible.Text.Accelerator and isinstance(row, MenuRow):
            return shortcut_hint(row.action)
        return super().text(t)


class _PopoverAccessible(QAccessibleWidget):
    def __init__(self, popover: QWidget) -> None:
        super().__init__(popover, QAccessible.Role.PopupMenu)

    def role(self) -> QAccessible.Role:
        return QAccessible.Role.PopupMenu


def _accessible_factory(_key: str, obj: QObject) -> QAccessibleInterface | None:
    if isinstance(obj, MenuRow):
        return _MenuRowAccessible(obj)
    if isinstance(obj, MenuPopover):
        return _PopoverAccessible(obj)
    return None


_ACCESSIBILITY_INSTALLED = False


def install_accessibility() -> None:
    """Install the menu-item / popup-menu accessible interfaces (once per process)."""
    global _ACCESSIBILITY_INSTALLED  # noqa: PLW0603 - a process-wide, install-once hook
    if not _ACCESSIBILITY_INSTALLED:
        QAccessible.installFactory(_accessible_factory)
        _ACCESSIBILITY_INSTALLED = True


class _Hairline(QWidget):
    """The footer's divider: one hairline across the card, inset like the rows."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("MenuDivider")
        self.setFixedHeight(2 * SHAPE.space_xs + 1)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        p = QPainter(self)
        try:
            y = self.height() // 2
            p.fillRect(QRect(_PAD_X, y, max(0, self.width() - 2 * _PAD_X), 1), theme.palette().hairline())
        finally:
            p.end()


class MenuPopover(QFrame):
    """A ``Qt.Popup`` of :class:`MenuRow` groups in one column (see the module docstring).

    ``groups`` are stacked top to bottom. ``close_keys``: shortcuts that close the open pop-over (the
    ones that open it), so the same key toggles menu mode the Windows way.
    """

    #: The action a row activated (emitted just before it is triggered).
    activated = Signal(QAction)
    #: Shown (:meth:`popup_from`); :attr:`anchor` is the widget it opened from.
    opened = Signal()
    closed = Signal()

    def __init__(
        self,
        groups: Sequence[MenuGroup],
        parent: QWidget | None = None,
        *,
        close_keys: Sequence[QKeySequence] = (),
    ) -> None:
        install_accessibility()
        super().__init__(parent, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.setObjectName("MenuPopover")
        self.setAccessibleName("Menu")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.close_keys: list[QKeySequence] = [k for k in close_keys if not k.isEmpty()]
        #: Rows in keyboard order (top to bottom).
        self.rows: list[MenuRow] = []
        #: Group title -> its section label (labelled groups only).
        self.headers: dict[str, QLabel] = {}
        self._subheads: list[QLabel] = []
        self.dividers: list[_Hairline] = []
        self._alt_armed = False
        #: The widget the pop-over last opened from (a submenu's Left / Escape reopens it there).
        self.anchor: QWidget | None = None
        self._filtered_menus: set[int] = set()
        #: The submenu row whose QMenu is open (Left / Escape there comes back to it).
        self._submenu_row: MenuRow | None = None

        col = QVBoxLayout(self)
        pad = SHAPE.space_md
        col.setContentsMargins(pad, pad, pad, pad)
        col.setSpacing(0)
        for gi, (title, actions) in enumerate(groups):
            if not title:
                if gi:
                    divider = _Hairline(self)
                    self.dividers.append(divider)
                    col.addWidget(divider)
            else:
                if gi:
                    col.addSpacing(SHAPE.space_sm)
                head = QLabel(title.upper(), self)
                head.setObjectName(f"MenuGroup.{title}")
                head.setAccessibleName(title)
                head.setContentsMargins(_PAD_X, SHAPE.space_xs, _PAD_X, 2)
                font = QFont(head.font())
                font.setPointSizeF(max(6.0, font.pointSizeF() - 1.5))
                font.setWeight(QFont.Weight.DemiBold)
                font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 108)
                head.setFont(font)
                self.headers[title] = head
                col.addWidget(head)
            for action in actions:
                if action.isSeparator():
                    if action.text():
                        sub = QLabel(action.text(), self)
                        sub.setObjectName("MenuSubheading")
                        sub.setContentsMargins(_PAD_X, SHAPE.space_sm, _PAD_X, 2)
                        sf = QFont(sub.font())
                        sf.setPointSizeF(max(6.0, sf.pointSizeF() - 1))
                        sub.setFont(sf)
                        self._subheads.append(sub)
                        col.addWidget(sub)
                    else:
                        col.addSpacing(SHAPE.space_xs + 2)
                    continue
                row = MenuRow(action, self)
                row.clicked.connect(lambda _c=False, r=row: self.activate(r, keyboard=r.keyboard_activation))
                self.rows.append(row)
                col.addWidget(row)
        self.retint()

    # ---------------------------------------------------------------------------------- content
    def retint(self) -> None:
        t = theme.palette()
        for label in (*self.headers.values(), *self._subheads):
            pal = label.palette()
            pal.setColor(label.foregroundRole(), QColor(t.muted))
            label.setPalette(pal)
        for divider in self.dividers:
            divider.update()
        self.update()

    def row_for(self, action: QAction) -> MenuRow | None:
        return next((r for r in self.rows if r.action is action), None)

    def actions_in_order(self) -> list[QAction]:
        return [r.action for r in self.rows]

    # ------------------------------------------------------------------------------------ popup
    def popup_from(self, anchor: QWidget, *, keyboard: bool = False, focus: MenuRow | None = None) -> None:
        """Open above ``anchor``, left-aligned, clamped to its screen (below it when there is no room).

        ``focus``: the row to make active (default: the first enabled row)."""
        self.retint()
        self._alt_armed = False
        self.anchor = anchor
        for row in self.rows:
            row._sync()  # noqa: SLF001 - rows mirror their action; refresh before showing
            row.show_mnemonic = keyboard
            row.keyboard_activation = False
        self.adjustSize()
        size = self.sizeHint().expandedTo(self.minimumSizeHint())
        self.resize(size)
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
        # no activateWindow(): like QMenu, the popup's keyboard grab is enough, and the main window keeps
        # its active title bar (a Qt.Popup counts as active for setFocus while it is visible)
        self.show()
        self.raise_()
        self.opened.emit()
        rows = self._enabled_rows()
        target = focus if focus is not None and focus in rows else (rows[0] if rows else None)
        if target is not None:
            reason = Qt.FocusReason.ShortcutFocusReason if keyboard else Qt.FocusReason.PopupFocusReason
            target.setFocus(reason)

    def activate(self, row: MenuRow, *, keyboard: bool = False) -> None:
        """Close, then run ``row``'s action (a submenu pops beside where the row was; from the keyboard,
        with its first enabled item active)."""
        action = row.action
        if not action.isEnabled():
            return
        menu = action.menu()
        anchor = row.mapToGlobal(QPoint(row.width(), 0))
        self.hide()
        self.activated.emit(action)
        if isinstance(menu, QMenu):  # QMenu.popup emits aboutToShow (Move to Project fills itself then)
            self._submenu_row = row
            if id(menu) not in self._filtered_menus:
                self._filtered_menus.add(id(menu))
                menu.installEventFilter(self)
            QTimer.singleShot(0, lambda: self._popup_submenu(menu, anchor, keyboard=keyboard))
            return
        QTimer.singleShot(0, action.trigger)

    @staticmethod
    def _popup_submenu(menu: QMenu, at: QPoint, *, keyboard: bool) -> None:
        menu.popup(at)
        if keyboard:
            first = next((a for a in menu.actions() if a.isEnabled() and not a.isSeparator() and a.isVisible()), None)
            if first is not None:
                menu.setActiveAction(first)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        """Left / Escape in a submenu this pop-over opened: close it and come back to its row."""
        if (
            isinstance(obj, QMenu)
            and event.type() == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
            and event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Escape)
            and event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier == Qt.KeyboardModifier.NoModifier
        ):
            row = self._submenu_row
            anchor = self.anchor if self.anchor is not None and isValid(self.anchor) else None
            obj.hide()
            if row is not None and anchor is not None and anchor.isVisible():
                QTimer.singleShot(0, lambda: self.popup_from(anchor, keyboard=True, focus=row))
            return True
        return super().eventFilter(obj, event)

    # ---------------------------------------------------------------------------------- keyboard
    def _enabled_rows(self) -> list[MenuRow]:
        return [r for r in self.rows if r.isEnabled() and not r.isHidden()]

    def focused_row(self) -> MenuRow | None:
        fw = self.focusWidget()
        return fw if isinstance(fw, MenuRow) and fw in self.rows else None

    def _move(self, key: Qt.Key) -> None:
        rows = self._enabled_rows()
        if not rows:
            return
        current = self.focused_row()
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            return  # one column; Right on a submenu row is handled in keyPressEvent
        if key == Qt.Key.Key_Home or current is None or current not in rows:
            target = rows[0] if key != Qt.Key.Key_Up else rows[-1]
        elif key == Qt.Key.Key_End:
            target = rows[-1]
        else:
            step = 1 if key == Qt.Key.Key_Down else -1
            target = rows[(rows.index(current) + step) % len(rows)]
        target.setFocus(Qt.FocusReason.TabFocusReason)

    def _is_close_key(self, event: QKeyEvent) -> bool:
        if not self.close_keys or event.key() in _MODIFIER_KEYS:
            return False
        pressed = QKeySequence(event.keyCombination())
        return any(k.matches(pressed) == QKeySequence.SequenceMatch.ExactMatch for k in self.close_keys)

    def rows_for_mnemonic(self, letter: str) -> list[MenuRow]:
        """The enabled rows whose mnemonic is ``letter`` (case-insensitive), top to bottom."""
        letter = letter.casefold()
        return [r for r in self._enabled_rows() if letter and mnemonic(r.action) == letter]

    def _mnemonic_key(self, event: QKeyEvent) -> bool:
        """A letter: activate its only row, or cycle the focus through several. True when handled."""
        text = event.text()
        if len(text) != 1 or not text.isprintable() or text.isspace():
            return False
        if event.modifiers() & ~_MNEMONIC_MODS:
            return False  # Ctrl / Meta combinations are shortcuts, not mnemonics
        matches = self.rows_for_mnemonic(text)
        if not matches:
            return False
        if len(matches) == 1:
            self.activate(matches[0], keyboard=True)
            return True
        current = self.focused_row()
        nxt = matches[(matches.index(current) + 1) % len(matches)] if current in matches else matches[0]
        nxt.setFocus(Qt.FocusReason.TabFocusReason)
        return True

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        key = event.key()
        if not event.isAutoRepeat():
            others = event.modifiers() & ~(Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.KeypadModifier)
            self._alt_armed = key == Qt.Key.Key_Alt and others == Qt.KeyboardModifier.NoModifier
        if key == Qt.Key.Key_Escape or self._is_close_key(event):
            self.hide()
            return
        if key in _NAV_KEYS:
            if key == Qt.Key.Key_Right:
                current = self.focused_row()
                if current is not None and current.is_submenu():
                    self.activate(current, keyboard=True)
                return
            self._move(Qt.Key(key))
            return
        if self._mnemonic_key(event):
            return
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt override
        if event.key() == Qt.Key.Key_Alt and self._alt_armed and not event.isAutoRepeat():
            self._alt_armed = False
            self.hide()  # a lone Alt tap leaves menu mode, as it entered it
            return
        super().keyReleaseEvent(event)

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802 - Qt override
        super().hideEvent(event)
        self.closed.emit()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        t = theme.palette()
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

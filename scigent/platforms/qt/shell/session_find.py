"""The rail's transient "Find session" bar (Session > Find Session…, Ctrl+K).

A child overlay of the rail (not a ``Qt.Popup`` window): the rail places it over its header with
:meth:`SessionFindBar.open_over`, filters its lists on :attr:`SessionFindBar.textChanged`, and activates
the first match on :attr:`SessionFindBar.activated`. Escape closes and clears it; Down hands focus to
the list; losing focus with an empty field closes it.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QRect, Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLineEdit, QWidget


class SessionFindBar(QFrame):
    """One search field laid over the rail header; hidden until :meth:`open_over`."""

    textChanged = Signal(str)
    activated = Signal()  # Enter: activate the first match
    closed = Signal(bool)  # True when the field had focus (Escape): the rail then focuses its list
    focusListRequested = Signal()  # Down: move focus into the session list

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SessionFindBar")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAutoFillBackground(True)  # covers the header it sits over (window background role)
        self.field = QLineEdit(self)
        self.field.setObjectName("SessionSearch")
        self.field.setProperty("field", "search")  # app QSS: radius_input, hairline, accent on focus
        self.field.setPlaceholderText("Find session")
        self.field.setAccessibleName("Find session")
        self.field.setClearButtonEnabled(True)
        self.field.textChanged.connect(self.textChanged)
        self.field.returnPressed.connect(self.activated)
        self.field.installEventFilter(self)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.field)
        self.hide()

    def open_over(self, rect: QRect) -> None:
        """Cover ``rect`` (parent coordinates), raise, show and focus the field with its text selected."""
        self.setGeometry(rect)
        self.raise_()
        self.show()
        self.field.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.field.selectAll()

    def close_bar(self) -> None:
        """Clear the filter, hide, and emit :attr:`closed` (with whether the field had focus: hiding
        the focused field makes Qt move focus on BEFORE the signal, so the rail cannot ask afterwards)."""
        had_focus = self.field.hasFocus()
        self.field.clear()
        self.hide()
        self.closed.emit(had_focus)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        if obj is self.field:
            kind = event.type()
            if kind == QEvent.Type.ShortcutOverride and isinstance(event, QKeyEvent):
                if event.key() == Qt.Key.Key_Escape:
                    event.accept()  # Escape belongs to the bar, not to a window shortcut
                    return True
            elif kind == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
                if event.key() == Qt.Key.Key_Escape:
                    self.close_bar()
                    return True
                if event.key() == Qt.Key.Key_Down:
                    self.focusListRequested.emit()
                    return True
            elif kind == QEvent.Type.FocusOut and not self.field.text() and self.isVisible():
                self.close_bar()
        return super().eventFilter(obj, event)

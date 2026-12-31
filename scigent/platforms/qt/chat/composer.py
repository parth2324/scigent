"""The composer: multi-line input, ``/`` command menu, ``@`` file mentions, attachments, one action button.

A rounded :class:`~scigent.platforms.qt.panes.PaneFrame` nested in the chat pane (UI_POLISH §5/§5a,
UI_PHASE_B §2.4): chips → edit (frameless, ``bare``) → action row ``[+ | ✎ | accessory | stretch | action]``.
The checkable **✎** button toggles the whiteboard pane (``whiteboardToggled``), over which
:meth:`Composer.set_collapsible` folds the composer to its action row while it is not hovered, focused or holding a draft.
The accessories are the profile label, the context ring and the delegation status the chat view docks
(:meth:`Composer.add_accessory`). The ONE
:class:`~.action_button.ActionButton` sends when idle (its glyph shows the session's throttle mode),
stops while a turn runs, and is dimmed — never disabled — when there is nothing to send. A long press,
right-click, the Menu key or Ctrl+Shift+M opens the 4-mode throttle picker — the ONE autonomy-mode
control (there is no separate mode button); a choice is stored with
``CoreFacade.set_throttle_mode`` (optimistic, reverted on error). ``send_button`` / ``stop_button`` are
aliases of ``action_button``.

The edit grows upward up to ``min(MAX_LINES lines, 40 % of the height reference)`` (the chat view;
:meth:`Composer.set_height_reference`), starting at ``MIN_LINES`` (1) line; beyond the cap it scrolls.

Keys: Enter sends, Shift+Enter inserts a newline; with a menu open Up/Down move, Enter/Tab accept and
Esc closes it; Esc with no menu open stops a running turn; Up in an empty composer recalls the last
message sent in this session.

``/name args`` is sent with ``CoreFacade.run_slash_command`` when ``name`` is one of
``list_slash_commands``; anything else goes through ``send_message``. ``@`` opens a workspace
browser fed by ``search_files`` / ``list_files``: Enter on a folder drills in, Tab attaches it whole;
a file attaches on Enter/Tab/click. Attachments ride in ``send_message(attachments=...)`` as
workspace-relative paths and show as removable chips. The **+** button picks files or a folder anywhere
on disk in one chooser: each pick is granted to the session as a read access contract and attached as
its absolute path. ``/dir <path> [read only]`` is handled here: it sets the session's active directory
(a relative path is taken from the current one) and grants it (read and write unless read only). While a turn runs the message is queued by the
core (``SendResult.queued``) and listed under the composer until the core consumes it. Enter / Send
while the previous ``send_message`` is still in flight is never dropped: the message is cleared from the
edit, listed as queued at once and sent (in order) when the in-flight call returns; if that call fails,
the failed message and everything held behind it go back into the draft. A mouse click on Send returns
the focus to the edit.
"""

from __future__ import annotations

import logging
import math
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFontMetrics,
    QIcon,
    QImage,
    QKeyEvent,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPainterPathStroker,
    QPalette,
    QPixmap,
    QShortcut,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QSizePolicy,
    QStyle,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import chrome
from scigent.platforms.qt.chat.action_button import ActionButton
from scigent.platforms.qt.contracts import (
    DEFAULT_THROTTLE_MODE,
    FileEntry,
    SendResult,
    SlashCommand,
    ThrottleMode,
    ledger_ref_token,
)
from scigent.platforms.qt.panes import PaneFrame
from scigent.platforms.qt.rendering.theme import SHAPE, palette, status_text_color
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade

logger = logging.getLogger(__name__)

SLASH_RE = re.compile(r"^/(\S+)(?:\s+(.*))?$", re.DOTALL)
DIR_COMMAND = SlashCommand("dir", "Set the active directory (no path: choose a folder; add ro for read only)")
DIR_MODES: dict[str, str] = {
    "rw": "rw",
    "wr": "rw",
    "readwrite": "rw",
    "writeread": "rw",
    "ro": "ro",
    "readonly": "ro",
    "wo": "wo",
    "writeonly": "wo",
}
DIR_USAGE = "Usage: /dir <path> [rw | ro]"
WRITE_ONLY_REFUSED = "Write-only access is not available: write access always allows reading. Use rw or ro."
MAX_LINES = 10
#: An empty composer is one line tall; it grows upward with its content (throttling plan §7).
MIN_LINES = 1
#: The edit never grows past this fraction of the height reference (the chat view).
MAX_HEIGHT_FRACTION = 0.40
MENTION_DEBOUNCE_MS = 120
COLLAPSE_DELAY_MS = 600
MODE_PICKER_SHORTCUT = "Ctrl+Shift+M"
#: QSS margin every button variant reserves for its focus ring (``focus_gap + 1``, UI_POLISH §4.1).
_RING_MARGIN = int(SHAPE.focus_gap) + 1
#: Inner margins (left, top, right, bottom) — 10/8/6/6 in the mockup. Right/bottom sit closer because
#: the action button already reserves its focus-ring margin.
COMPOSER_MARGINS: tuple[int, int, int, int] = (
    SHAPE.pane_padding,
    SHAPE.space_sm,
    SHAPE.space_sm - int(SHAPE.focus_gap),
    SHAPE.space_sm - int(SHAPE.focus_gap),
)


@dataclass(frozen=True, slots=True)
class Completion:
    kind: str  # "slash" | "file" | "dir"
    value: str  # command name or workspace path
    label: str
    detail: str = ""


class CompletionPopup(QListWidget):
    """A non-activating overlay list placed above the composer (keys are routed from the editor)."""

    accepted = Signal(object, bool)  # Completion, via_tab

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("composerCompletion")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        # a painted rounded card (radius_popup): no style frame, a transparent viewport inset clear of
        # the corner arcs, and the card drawn on the list itself (see ``event``)
        self.setFrameShape(QFrame.Shape.NoFrame)
        inset = math.ceil(0.3 * SHAPE.radius_popup)
        self.setViewportMargins(inset, inset, inset, inset)
        self.viewport().setAutoFillBackground(False)
        self.setUniformItemSizes(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.itemClicked.connect(lambda it: self.accepted.emit(it.data(Qt.ItemDataRole.UserRole), False))
        self.kind = ""
        self.title = ""
        self.hide()

    def show_items(self, kind: str, items: list[Completion], *, title: str = "") -> None:
        self.kind = kind
        self.title = title
        self.clear()
        if not items:
            self.hide()
            return
        dir_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        file_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon)
        for c in items:
            text = c.label if not c.detail else f"{c.label}    {c.detail}"
            it = QListWidgetItem(text)
            it.setData(Qt.ItemDataRole.UserRole, c)
            it.setToolTip(c.detail or c.value)
            if c.kind == "dir":
                it.setIcon(dir_icon)
            elif c.kind == "file":
                it.setIcon(file_icon)
            self.addItem(it)
        self.setCurrentRow(0)
        self.show()
        self.raise_()

    def event(self, e: QEvent) -> bool:  # noqa: D401 - Qt override: paint the card under the viewport
        if e.type() == QEvent.Type.Paint:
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
            return True
        return super().event(e)

    def move_selection(self, step: int) -> None:
        if self.count():
            self.setCurrentRow((self.currentRow() + step) % self.count())

    def current(self) -> Completion | None:
        it = self.currentItem()
        return it.data(Qt.ItemDataRole.UserRole) if it is not None else None

    def labels(self) -> list[str]:
        return [self.item(i).data(Qt.ItemDataRole.UserRole).label for i in range(self.count())]

    def place(self, anchor: QWidget) -> None:
        host = self.parentWidget()
        fm = QFontMetrics(self.font())
        row_h = max(fm.height() + 8, self.sizeHintForRow(0) if self.count() else 0)
        inset = math.ceil(0.3 * SHAPE.radius_popup)
        h = min(8, max(1, self.count())) * row_h + 2 * inset + SHAPE.space_xs
        w = min(max(320, anchor.width() // 2), anchor.width())
        top_left = anchor.mapTo(host, QPoint(0, 0))
        self.setGeometry(top_left.x(), max(0, top_left.y() - h - SHAPE.space_xs), w, h)
        self.raise_()


class ComposerEdit(QPlainTextEdit):
    """Plain-text editor that auto-grows and turns Enter into ``submitted``."""

    submitted = Signal()
    escapePressed = Signal()
    historyUp = Signal()
    historyDown = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("composerEdit")
        self.setFrameShape(QFrame.Shape.NoFrame)
        chrome.set_variant(self, "bare")
        self.setTabChangesFocus(False)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.popup: CompletionPopup | None = None
        #: Extra pixel cap from the composer (40 % of its height reference minus its own chrome).
        self.cap_px: int | None = None
        self.document().contentsChanged.connect(self._fit_height)
        self._fit_height()

    def _height_for(self, lines: int) -> int:
        fm = QFontMetrics(self.font())
        margins = self.contentsMargins()
        doc_margin = self.document().documentMargin()
        return int(lines * fm.lineSpacing() + 2 * doc_margin + margins.top() + margins.bottom() + SHAPE.space_xs)

    def max_height(self) -> int:
        """The current cap: ``min(MAX_LINES lines, cap_px)``, never under ``MIN_LINES`` lines."""
        cap = self._height_for(MAX_LINES)
        if self.cap_px is not None:
            cap = min(cap, self.cap_px)
        return max(cap, self._height_for(MIN_LINES))

    def set_cap(self, cap_px: int | None) -> None:
        if cap_px != self.cap_px:
            self.cap_px = cap_px
            self._fit_height()

    def _fit_height(self) -> None:
        lines = max(MIN_LINES, int(math.ceil(self.document().size().height())))
        self.setFixedHeight(min(self._height_for(lines), self.max_height()))

    def resizeEvent(self, event) -> None:  # noqa: N802, ANN001 - re-wrap changes the line count
        super().resizeEvent(event)
        if event.oldSize().width() != event.size().width():
            QTimer.singleShot(0, self._fit_height)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        key, mods = event.key(), event.modifiers()
        popup = self.popup
        if popup is not None and popup.isVisible():
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
                popup.move_selection(-1 if key == Qt.Key.Key_Up else 1)
                return
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Tab):
                current = popup.current()
                if current is not None:
                    popup.accepted.emit(current, key == Qt.Key.Key_Tab)
                    return
            if key == Qt.Key.Key_Escape:
                popup.hide()
                return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if mods & Qt.KeyboardModifier.ShiftModifier:
                self.textCursor().insertText("\n")
            else:
                self.submitted.emit()
            return
        if key == Qt.Key.Key_Escape:
            self.escapePressed.emit()
            return
        if key == Qt.Key.Key_Up and not self.toPlainText():
            self.historyUp.emit()
            return
        if key == Qt.Key.Key_Down and self.textCursor().atEnd() and self.property("recalled"):
            self.historyDown.emit()
            return
        super().keyPressEvent(event)


class AttachmentChips(QWidget):
    """Removable chips for the workspace paths attached to the next message."""

    changed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._paths: list[str] = []
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(SHAPE.space_xs)
        self._layout.addStretch(1)
        self.hide()

    def paths(self) -> list[str]:
        return list(self._paths)

    def add(self, path: str) -> None:
        if path in self._paths:
            return
        self._paths.append(path)
        self._rebuild()

    def remove(self, path: str) -> None:
        if path in self._paths:
            self._paths.remove(path)
            self._rebuild()

    def set_paths(self, paths: list[str]) -> None:
        self._paths = list(dict.fromkeys(paths))
        self._rebuild()

    def clear(self) -> None:
        self.set_paths([])

    def _rebuild(self) -> None:
        while self._layout.count() > 1:
            w = self._layout.takeAt(0).widget()
            if w is not None:
                w.deleteLater()
        for path in self._paths:
            chip = QToolButton(self)
            chip.setObjectName("attachmentChip")
            chrome.set_variant(chip, "chip")
            chip.setFixedHeight(SHAPE.chip_h + 2 * _RING_MARGIN)
            name = path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or path
            chip.setText(f"{name}  ×")
            chip.setToolTip(f"{path} — click to remove")
            chip.setAutoRaise(False)
            chip.clicked.connect(lambda _=False, p=path: self.remove(p))
            self._layout.insertWidget(self._layout.count() - 1, chip)
        self.setVisible(bool(self._paths))
        self.changed.emit()


class PathDialog(QFileDialog):
    """A non-native chooser that accepts existing files or a selected folder."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, "Attach files or a folder")
        self.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        self.setFileMode(QFileDialog.FileMode.ExistingFiles)
        self.setLabelText(QFileDialog.DialogLabel.Accept, "Attach")
        self._view = self.findChild(QListView, "listView")
        self._edit = self.findChild(QLineEdit, "fileNameEdit")
        self._button = self.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Open)
        self._view.selectionModel().selectionChanged.connect(self._name_selection)
        self._edit.textChanged.connect(self._relabel)

    def _name_selection(self) -> None:
        """Put every selected row, folders included, into the file name field."""
        names = [str(i.data()) for i in self._view.selectionModel().selectedRows()]
        if names and not self._edit.hasFocus():
            self._edit.setText(names[0] if len(names) == 1 else " ".join(f'"{n}"' for n in names))
        self._relabel()

    def _relabel(self) -> None:
        """Keep the accept button reading Attach, also when a folder is selected."""
        self._button.setText("Attach")

    def accept(self) -> None:
        picked = self.selectedFiles()
        if picked and all(os.path.exists(p) for p in picked):
            QDialog.accept(self)
        else:
            super().accept()


def pick_folder(parent: QWidget | None, start: str = "") -> str:
    """A folder chosen in a folder browser starting at ``start``; empty when cancelled."""
    folder = QFileDialog.getExistingDirectory(parent, "Choose the active directory", start)
    return os.path.normpath(folder) if folder else ""


def pick_paths(parent: QWidget | None) -> list[str]:
    """Files or a folder from :class:`PathDialog`; empty when cancelled."""
    dialog = PathDialog(parent)
    return [os.path.normpath(p) for p in dialog.selectedFiles()] if dialog.exec() else []


def _dir_mode(words: list[str]) -> str | None:
    """The access mode the words spell (``rw``, ``ro`` or ``wo``), ignoring case, dashes, underscores and spaces."""
    key = re.sub(r"[-_\s]", "", "".join(words).lower())
    return DIR_MODES.get(key)


def _split_dir_mode(text: str) -> tuple[str, str]:
    """Split an access-mode word or flag off either end of ``text``; ``rw`` when there is none."""
    if mode := _dir_mode(text.split()):
        return "", mode
    for n in (2, 1):
        parts = text.rsplit(None, n)
        if len(parts) == n + 1 and (mode := _dir_mode(parts[1:])):
            return parts[0], mode
        parts = text.split(None, n)
        if len(parts) == n + 1 and (mode := _dir_mode(parts[:n])):
            return parts[n], mode
    return text, "rw"


def parse_dir_args(args: str, base: str | None = None) -> tuple[str, bool]:
    """The ``/dir`` arguments as ``(path, write)``; ``ValueError`` for write-only, a relative path joins ``base``."""
    text, mode = _split_dir_mode(args.strip())
    if mode == "wo":
        raise ValueError(WRITE_ONLY_REFUSED)
    write, text = mode == "rw", text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    if not text:
        return "", write
    path = os.path.expanduser(os.path.expandvars(text))
    if base and not os.path.isabs(path):
        path = os.path.normpath(os.path.join(base, path))
    return path, write


def _set_dir(core: CoreFacade, session_id: str, args: str) -> tuple[SendResult, str]:
    """Run ``/dir``: set the active directory and grant it, restoring the previous one if the grant fails."""
    status = core.get_code_dev_status(session_id)
    previous = status.active_dir if status is not None else None
    path, write = parse_dir_args(args, previous)
    if not path:
        return SendResult(False, reason=DIR_USAGE), ""
    target = core.set_active_dir(session_id, path).active_dir or path
    try:
        core.grant_access_contract(session_id, target, write=write)
    except Exception:
        if previous and previous != target:
            core.set_active_dir(session_id, previous)
        raise
    return SendResult(True), f"{target} ({'read and write' if write else 'read only'})"


def pen_icon(size: int, color: QColor) -> QIcon:
    """A pen over a baseline (the whiteboard glyph) in ``color``, at 1x and 2x."""
    outline = QPainterPath(QPointF(4.5, 19.5))
    for x, y in ((5.8, 14.6), (15.2, 5.2), (18.8, 8.8), (9.4, 18.2)):
        outline.lineTo(x, y)
    outline.closeSubpath()
    outline.moveTo(12.8, 7.6)
    outline.lineTo(16.4, 11.2)
    outline.moveTo(13.5, 20.0)
    outline.lineTo(20.0, 20.0)
    stroker = QPainterPathStroker()
    stroker.setWidth(2.0)
    stroker.setCapStyle(Qt.PenCapStyle.RoundCap)
    stroker.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    shape = stroker.createStroke(outline).simplified()
    icon = QIcon()
    for dpr in (1.0, 2.0):
        px = round(size * dpr)
        img = QImage(px, px, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.scale(px / 24.0, px / 24.0)
        p.fillPath(shape, color)
        p.end()
        pm = QPixmap.fromImage(img)
        pm.setDevicePixelRatio(dpr)
        icon.addPixmap(pm)
    return icon


def _after(job: Callable[[], None], fn: Callable[..., Any]) -> Callable[..., Any]:
    """``fn`` run after ``job``, whose failure is logged and ignored."""

    def run(*args: Any, **kwargs: Any) -> Any:
        try:
            job()
        except Exception:
            logger.exception("before-send job failed")
        return fn(*args, **kwargs)

    return run


def _merge_drafts(draft: str, restored: str) -> str:
    """``restored`` (a refused message) back into ``draft``: ``draft`` empty -> ``restored``; already there
    -> unchanged; else the refused text first, a blank line, then what the draft held."""
    if not draft.strip():
        return restored
    if restored.strip() in draft:
        return draft
    return f"{restored}\n\n{draft}"


class Composer(PaneFrame):
    """Input area for one host session. Calls the core itself (via ``run_async``)."""

    messageSent = Signal(object)  # SendResult (accepted)
    sendFailed = Signal(str)  # user-presentable reason
    interruptRequested = Signal()
    throttleModeChanged = Signal(int)  # the shown mode changed (optimistic, confirmed or reverted)
    whiteboardToggled = Signal(bool)
    noticePosted = Signal(str, str)

    def __init__(self, core: CoreFacade, parent: QWidget | None = None, *, popup_host: QWidget | None = None) -> None:
        super().__init__(parent, fill_role="window_base", radius=SHAPE.radius_input + 2, rings=True)
        self.setObjectName("composer")
        self.core = core
        self.session_id = ""
        self._busy = False
        self._sending = False
        self._commands: list[SlashCommand] = []
        self._drafts: dict[str, tuple[str, list[str]]] = {}
        #: last known throttle mode per session (shown at once on a switch, before the fetch returns)
        self._modes: dict[str, int] = {}
        self._history: dict[str, list[str]] = {}
        self._history_pos = -1
        self._queued: list[str] = []
        #: submits made while a send was in flight: (session_id, text, attachments), sent in order
        self._pending: list[tuple[str, str, list[str]]] = []
        self._mention_gen = 0
        self._throttle_gen = 0
        self._popup_host = popup_host
        self._height_ref: QWidget | None = None
        self._collapsible = False
        self._hovered = False

        self.edit = ComposerEdit(self)
        self.edit.setPlaceholderText("Message Scigent…")  # the / and @ hints live in the tooltip
        self.edit.setAccessibleName("Message")  # a placeholder is not a name for screen readers
        self.edit.setToolTip("Enter to send · Shift+Enter for a new line · / for commands · @ to attach files")
        self.chips = AttachmentChips(self)
        self.pick_paths: Callable[[QWidget | None], list[str]] = pick_paths
        self.pick_folder: Callable[[QWidget | None, str], str] = pick_folder
        self.attach_button = self._icon_button("attachButton", "Attach files or a folder")
        chrome.set_glyph(self.attach_button, "plus", size=SHAPE.primary_glyph)
        self.attach_button.clicked.connect(lambda: self.attach(self.pick_paths(self.window())))
        self.whiteboard_button = self._icon_button("whiteboardButton", "Whiteboard")
        self.whiteboard_button.setCheckable(True)
        self._paint_whiteboard_icon()
        self.whiteboard_button.toggled.connect(self.whiteboardToggled.emit)
        self.before_send: Callable[[str], Callable[[], None] | None] | None = None
        self.queued_label = QLabel(self)
        self.queued_label.setObjectName("queuedLabel")
        self.queued_label.setWordWrap(True)
        self.queued_label.hide()
        self.error_label = QLabel(self)
        self.error_label.setObjectName("composerError")
        self.error_label.setWordWrap(True)
        self.error_label.hide()

        self.action_button = ActionButton(self)
        self.action_button.picker_frame = self  # the mode picker opens above the pane, never over the edit
        #: Aliases kept for callers and tests (UI_PHASE_B §2.4): the SAME widget as ``action_button``.
        self.send_button = self.action_button
        self.stop_button = self.action_button
        self.action_button.sendClicked.connect(self._on_send_clicked)
        self.action_button.stopClicked.connect(self.interruptRequested.emit)
        self.action_button.modeChosen.connect(self._on_mode_chosen)
        self.action_button.pickerClosed.connect(self._after_picker)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(SHAPE.space_xs)
        self._accessories = QHBoxLayout()
        self._accessories.setContentsMargins(0, 0, 0, 0)
        self._accessories.setSpacing(SHAPE.space_xs)
        row.addWidget(self.attach_button, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.whiteboard_button, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addLayout(self._accessories)
        row.addStretch(1)
        row.addWidget(self.action_button, 0, Qt.AlignmentFlag.AlignBottom)
        self._row = row
        layout = QVBoxLayout(self)
        layout.setContentsMargins(*COMPOSER_MARGINS)
        layout.setSpacing(SHAPE.space_xs)
        layout.addWidget(self.chips)
        layout.addWidget(self.edit)
        layout.addLayout(row)
        layout.addWidget(self.queued_label)
        layout.addWidget(self.error_label)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

        self._mention_timer = QTimer(self)
        self._mention_timer.setSingleShot(True)
        self._mention_timer.setInterval(MENTION_DEBOUNCE_MS)
        self._mention_timer.timeout.connect(self._query_mentions)

        self._collapse_timer = QTimer(self)
        self._collapse_timer.setSingleShot(True)
        self._collapse_timer.setInterval(COLLAPSE_DELAY_MS)
        self._collapse_timer.timeout.connect(self._sync_collapsed)

        self.mode_shortcut = QShortcut(QKeySequence(MODE_PICKER_SHORTCUT), self)
        self.mode_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.mode_shortcut.activated.connect(self.open_mode_picker)

        self.edit.submitted.connect(self.submit)
        self.edit.escapePressed.connect(self._on_escape)
        self.edit.historyUp.connect(lambda: self._recall(-1))
        self.edit.historyDown.connect(lambda: self._recall(1))
        self.edit.textChanged.connect(self._on_text_changed)
        self.edit.cursorPositionChanged.connect(self._update_completion)
        self.edit.textChanged.connect(self._update_send_enabled)
        self.chips.changed.connect(self._update_send_enabled)
        self.edit.textChanged.connect(self._schedule_collapse)
        self.chips.changed.connect(self._schedule_collapse)
        app = QApplication.instance()
        if app is not None:
            app.focusChanged.connect(self._on_focus_changed)
        self._update_send_enabled()
        self.setEnabled(False)

    # ------------------------------------------------------------------------------------ popup
    @property
    def popup(self) -> CompletionPopup:
        if self.edit.popup is None:
            host = self._popup_host or self.window()
            self.edit.popup = CompletionPopup(host)
            self.edit.popup.accepted.connect(self._accept_completion)
        return self.edit.popup

    def hide_popup(self) -> None:
        if self.edit.popup is not None:
            self.edit.popup.hide()

    # ------------------------------------------------------------------------------------ session
    def set_session(self, session_id: str | None) -> None:
        session_id = session_id or ""
        if self.session_id:
            self._drafts[self.session_id] = (self.edit.toPlainText(), self.chips.paths())
        self.session_id = session_id
        self.hide_popup()
        self._queued.clear()
        self._render_queued()  # submits still held for another session stay held (and are sent there)
        self.error_label.hide()
        text, paths = self._drafts.pop(session_id, ("", []))
        self.edit.blockSignals(True)
        self.edit.setPlainText(text)
        self.edit.blockSignals(False)
        self.edit.moveCursor(QTextCursor.MoveOperation.End)
        self.chips.set_paths(paths)
        self._history_pos = -1
        self.setEnabled(bool(session_id))
        self._update_send_enabled()
        self._throttle_gen += 1
        self.action_button.cancel_press()  # a long press held across the switch must not open the picker
        # The last known mode of this session (else the default) at once, through _show_mode so
        # throttleModeChanged stays consistent; the get_throttle_mode fetch below corrects it.
        self._show_mode(self._modes.get(session_id, int(DEFAULT_THROTTLE_MODE)))
        if self.action_button.picker is not None:
            self.action_button.picker.hide()
        if session_id:
            gen = self._throttle_gen
            run_async(
                self.core.get_throttle_mode,
                session_id,
                on_result=lambda mode: self._apply_mode(gen, mode),
                on_error=lambda _exc: None,
                context=self,
            )
            run_async(
                self.core.list_slash_commands,
                session_id,
                on_result=lambda cmds, sid=session_id: self._set_commands(sid, cmds),
                on_error=lambda _exc: None,
                context=self,
            )

    def _set_commands(self, session_id: str, commands: list[SlashCommand]) -> None:
        if session_id == self.session_id:
            self._commands = list(commands)

    def set_whiteboard_checked(self, checked: bool) -> None:
        """Show the whiteboard button as checked or not, without emitting ``whiteboardToggled``."""
        self.whiteboard_button.blockSignals(True)
        self.whiteboard_button.setChecked(checked)
        self.whiteboard_button.blockSignals(False)

    def _icon_button(self, name: str, label: str) -> QToolButton:
        """A glyph-only action-row button as tall as its neighbours."""
        button = QToolButton(self)
        button.setObjectName(name)
        button.setToolTip(label)
        button.setAccessibleName(label)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        chrome.set_variant(button, "icon")
        button.setFixedSize(SHAPE.button_h, SHAPE.button_h)
        return button

    def _paint_whiteboard_icon(self) -> None:
        """Set the whiteboard button's pen glyph in the current muted colour."""
        self.whiteboard_button.setIcon(pen_icon(SHAPE.primary_glyph, QColor(palette().muted)))
        self.whiteboard_button.setIconSize(QSize(SHAPE.primary_glyph, SHAPE.primary_glyph))

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        super().changeEvent(event)
        palette_change = event.type() in (QEvent.Type.ApplicationPaletteChange, QEvent.Type.PaletteChange)
        if palette_change and hasattr(self, "whiteboard_button"):
            self._paint_whiteboard_icon()

    def set_collapsible(self, on: bool) -> None:
        """Fold to the action row while idle (hover, focus or a draft unfolds it), or always stay open."""
        self._collapsible = bool(on)
        self._collapse_timer.stop()
        self._sync_collapsed()

    @property
    def collapsible(self) -> bool:
        """Whether the composer folds to its action row while idle."""
        return self._collapsible

    @property
    def collapsed(self) -> bool:
        """Whether the message field is folded away."""
        return self.edit.isHidden()

    def _wants_open(self) -> bool:
        focus = QApplication.focusWidget()
        popups = (self.edit.popup, self.action_button.picker)
        return (
            not self._collapsible
            or self._hovered
            or (focus is not None and self.isAncestorOf(focus))
            or bool(self.edit.toPlainText())
            or bool(self.chips.paths())
            or any(p is not None and p.isVisible() for p in popups)
        )

    def _schedule_collapse(self) -> None:
        if self._wants_open():
            self._collapse_timer.stop()
            self._sync_collapsed()
        elif not self.collapsed:
            self._collapse_timer.start()

    def _sync_collapsed(self) -> None:
        self.edit.setVisible(self._wants_open())

    def _on_focus_changed(self, old: QWidget | None, new: QWidget | None) -> None:
        if self._collapsible and any(w is not None and (w is self or self.isAncestorOf(w)) for w in (old, new)):
            self._schedule_collapse()

    def enterEvent(self, event) -> None:  # noqa: N802, ANN001 - Qt override
        self._hovered = True
        self._schedule_collapse()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802, ANN001 - Qt override
        self._hovered = False
        self._schedule_collapse()
        super().leaveEvent(event)

    def add_accessory(self, widget: QWidget) -> None:
        """Dock a compact control (profile label, context ring, delegation status) at the LEFT of the action row, in order."""
        self._accessories.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)

    # ------------------------------------------------------------------------------------ height
    def set_height_reference(self, widget: QWidget) -> None:
        """Cap the edit at ``min(MAX_LINES lines, 40 % of widget's height)`` (min ``MIN_LINES``), live."""
        if self._height_ref is not None:
            self._height_ref.removeEventFilter(self)
        self._height_ref = widget
        widget.installEventFilter(self)
        self._update_cap()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        if obj is self._height_ref and event.type() == QEvent.Type.Resize:
            self._update_cap()
        return super().eventFilter(obj, event)

    def max_height(self) -> int | None:
        """The composer's own height cap (``MAX_HEIGHT_FRACTION`` of the reference), if one is set."""
        if self._height_ref is None:
            return None
        return int(MAX_HEIGHT_FRACTION * self._height_ref.height())

    def _update_cap(self) -> None:
        cap = self.max_height()
        if cap is None:
            self.edit.set_cap(None)
            return
        chrome_h = max(0, self.sizeHint().height() - self.edit.height())
        self.edit.set_cap(max(0, cap - chrome_h))

    # ------------------------------------------------------------------------------------ throttle
    @property
    def throttle_mode(self) -> int:
        return self.action_button.mode

    def open_mode_picker(self) -> None:
        """Open the 4-mode throttle picker (the keyboard path: Ctrl+Shift+M)."""
        if self.session_id:
            self.action_button.open_picker()

    def _after_picker(self) -> None:
        """The picker closed and the widget focused before it could not take focus back: the edit."""
        if QApplication.focusWidget() is None and self.isVisible() and self.edit.isEnabled():
            self.edit.setFocus(Qt.FocusReason.PopupFocusReason)

    def _apply_mode(self, gen: int, mode: int) -> None:
        if gen != self._throttle_gen:
            return
        self._show_mode(int(mode))

    def _show_mode(self, mode: int) -> None:
        if self.session_id:
            self._modes[self.session_id] = int(mode)
        if mode != self.action_button.mode:
            self.action_button.set_mode(mode)
            self.throttleModeChanged.emit(mode)

    def _on_mode_chosen(self, mode: int) -> None:
        if not self.session_id:
            return
        previous = self.action_button.mode
        self._throttle_gen += 1  # a late get_throttle_mode must not overwrite the choice
        gen, sid = self._throttle_gen, self.session_id
        self._show_mode(int(mode))  # optimistic

        def failed(exc: BaseException) -> None:
            if gen == self._throttle_gen and sid == self.session_id:
                self._show_mode(previous)
                self._show_error(f"Could not change the mode: {exc}" if str(exc) else "Could not change the mode.")

        run_async(
            self.core.set_throttle_mode,
            sid,
            ThrottleMode(int(mode)),
            on_result=lambda stored: self._apply_mode(gen, stored) if sid == self.session_id else None,
            on_error=failed,
            context=self,
        )

    # ------------------------------------------------------------------------------------ busy
    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.action_button.set_state("busy" if busy else "idle")

    @property
    def busy(self) -> bool:
        return self._busy

    def focus_input(self) -> None:
        self.edit.show()
        self.edit.setFocus(Qt.FocusReason.OtherFocusReason)
        self._schedule_collapse()

    def insert_ledger_ref(self, node_id: str) -> str:
        """'Ask about this' on a ledger node: insert ``@ledger:<node_id> `` at the cursor and focus.

        The token makes the sent message carry that node (and its subtree) as context; the core
        resolves it (``kernel.ledger_refs``). An already-present token is not duplicated. Returns the
        token.
        """
        token = ledger_ref_token(node_id)
        text = self.edit.toPlainText()
        if not re.search(re.escape(token) + r"(?![0-9a-f])", text):
            cursor = self.edit.textCursor()
            before = text[: cursor.position()]
            lead = "" if not before or before[-1].isspace() else " "
            cursor.insertText(f"{lead}{token} ")
            self.edit.setTextCursor(cursor)
        self.focus_input()
        return token

    def note_consumed(self, text: str) -> None:
        """A user item with ``text`` appeared in the transcript: drop it from the queued list."""
        stripped = text.strip()
        if stripped in self._queued:
            self._queued.remove(stripped)
            self._render_queued()

    def _render_queued(self) -> None:
        items = self._queued + [text for sid, text, _paths in self._pending if sid == self.session_id]
        if not items:
            self.queued_label.hide()
            return
        preview = "; ".join(q if len(q) <= 60 else q[:57] + "…" for q in items)
        self.queued_label.setText(f"Queued ({len(items)}): {preview}")
        self.queued_label.show()

    # ------------------------------------------------------------------------------------ attach
    def attach(self, paths: list[str]) -> None:
        """Grant each picked path to the session (a read access contract), then attach it."""
        sid = self.session_id
        for path in paths if sid else ():
            run_async(
                self.core.grant_access_contract,
                sid,
                path,
                on_result=lambda c, s=sid: self._restore(s, "", [c.path]),
                on_error=lambda exc, p=path: self._show_error(f"Could not attach {p}: {exc}"),
                context=self,
            )

    # ------------------------------------------------------------------------------------ sending
    def _update_send_enabled(self) -> None:
        """Dim (never disable) the action button when there is nothing to send."""
        has_content = bool(self.edit.toPlainText().strip()) or bool(self.chips.paths())
        self.action_button.set_empty(not (has_content and bool(self.session_id)))

    def _on_send_clicked(self) -> None:
        """Send from the button: the edit gets the focus back, so the next message can be typed at once."""
        self.submit()
        self.focus_input()

    def submit(self) -> None:
        if not self.session_id:
            return
        text = self.edit.toPlainText().strip()
        attachments = self.chips.paths()
        if not text and not attachments:
            return
        if not text:
            text = "Please look at the attached files."
        text = self._choose_dir_folder(text, attachments)
        if not text:
            return
        self.hide_popup()
        self.error_label.hide()
        session_id = self.session_id
        self._history.setdefault(session_id, []).append(text)
        self._history_pos = -1
        # optimistic clear; restored if the core refuses
        self.edit.clear()
        self.chips.clear()
        if self._sending:  # the previous send has not returned yet: hold this one (listed as queued)
            self._pending.append((session_id, text, attachments))
            self._render_queued()
            return
        self._dispatch(session_id, text, attachments)

    def _choose_dir_folder(self, text: str, attachments: list[str]) -> str:
        """Fill a path-less ``/dir`` with a folder from the folder browser; empty when the browser is cancelled."""
        match = SLASH_RE.match(text)
        if not match or match.group(1) != DIR_COMMAND.name or attachments:
            return text
        args = match.group(2) or ""
        try:
            path, write = parse_dir_args(args)
        except ValueError:
            return text
        if path:
            return text
        status = self.core.get_code_dev_status(self.session_id)
        folder = self.pick_folder(self.window(), (status.active_dir if status is not None else None) or "")
        if not folder:
            return ""
        return f'/dir "{folder}" {"rw" if write else "ro"}'

    def _dispatch(self, session_id: str, text: str, attachments: list[str]) -> None:
        match = SLASH_RE.match(text)
        known = {c.name for c in self._commands}
        builtin = bool(match) and match.group(1) == DIR_COMMAND.name and not attachments
        if builtin:
            fn, args, kwargs = _set_dir, (self.core, session_id, match.group(2) or ""), {}
        elif match and match.group(1) in known and not attachments:
            fn, args, kwargs = self.core.run_slash_command, (session_id, match.group(1), match.group(2) or ""), {}
        else:
            fn, args, kwargs = self.core.send_message, (session_id, text), {"attachments": tuple(attachments)}
        job = self.before_send(session_id) if self.before_send and not builtin else None
        self._sending = True
        self._update_send_enabled()
        on_result = partial(self._on_dir_set if builtin else self._on_sent, session_id, text, attachments)
        run_async(
            fn if job is None else _after(job, fn),
            *args,
            on_result=on_result,
            on_error=lambda exc: self._on_send_error(session_id, text, attachments, exc),
            context=self,
            **kwargs,
        )

    def _on_sent(self, session_id: str, text: str, attachments: list[str], result: SendResult) -> None:
        self._sending = False
        self._update_send_enabled()
        if not result.accepted:
            self._fail(session_id, text, attachments, result.reason or "The message was not accepted.")
            return
        if result.queued and session_id == self.session_id:
            self._queued.append(text.strip())
            self._render_queued()
        self.messageSent.emit(result)
        if self._pending:  # the next held submit, in order
            self._dispatch(*self._pending.pop(0))
            self._render_queued()

    def _on_dir_set(self, session_id: str, text: str, attachments: list[str], outcome: tuple[SendResult, str]) -> None:
        """Finish ``/dir`` like a send and, when it worked, post the new active directory as a notice."""
        result, note = outcome
        self._on_sent(session_id, text, attachments, result)
        if result.accepted:
            self.noticePosted.emit("Active directory", note)

    def _on_send_error(self, session_id: str, text: str, attachments: list[str], exc: BaseException) -> None:
        self._sending = False
        self._update_send_enabled()
        self._fail(session_id, text, attachments, str(exc) or type(exc).__name__)

    def _fail(self, session_id: str, text: str, attachments: list[str], message: str) -> None:
        """A send failed: it and every submit held behind it go back into their drafts (order kept)."""
        held, self._pending = self._pending, []
        # last first: each restore goes in FRONT of the draft, so the draft reads in the order they were sent
        for sid, held_text, held_paths in reversed([(session_id, text, attachments), *held]):
            self._restore(sid, held_text, held_paths)
        self._render_queued()
        self._show_error(message)

    def _restore(self, session_id: str, text: str, attachments: list[str]) -> None:
        """Put a refused message back: into the edit (or the session's stored draft), never over a draft.

        An empty draft takes ``text``; a non-empty one keeps its text after it (blank line between), so
        neither the refused message nor what was typed meanwhile is lost.
        """
        if session_id != self.session_id:
            draft, paths = self._drafts.get(session_id, ("", []))
            self._drafts[session_id] = (
                _merge_drafts(draft, text),
                [*paths, *(p for p in attachments if p not in paths)],
            )
            return
        current = self.edit.toPlainText()
        merged = _merge_drafts(current, text)
        if merged != current:
            self.edit.setPlainText(merged)
            self.edit.moveCursor(QTextCursor.MoveOperation.End)
        for path in attachments:
            self.chips.add(path)

    def _show_error(self, message: str) -> None:
        self.error_label.setText(message)
        pal = self.error_label.palette()
        pal.setColor(QPalette.ColorRole.WindowText, status_text_color("failed"))
        self.error_label.setPalette(pal)
        self.error_label.show()
        self.sendFailed.emit(message)

    def _on_escape(self) -> None:
        if self._busy:
            self.interruptRequested.emit()

    def _recall(self, step: int) -> None:
        history = self._history.get(self.session_id, [])
        if not history:
            return
        if self._history_pos == -1:
            pos = len(history) - 1 if step < 0 else -1
        else:
            pos = self._history_pos + step
        if not 0 <= pos < len(history):
            self._history_pos = -1
            self.edit.setProperty("recalled", False)
            self.edit.clear()
            return
        self._history_pos = pos
        self.edit.setPlainText(history[pos])
        self.edit.setProperty("recalled", True)
        self.edit.moveCursor(QTextCursor.MoveOperation.End)

    # ------------------------------------------------------------------------------------ completion
    def _on_text_changed(self) -> None:
        if self.error_label.isVisible() and self.edit.toPlainText():
            self.error_label.hide()
        self._update_completion()

    def _token_before_cursor(self) -> tuple[str, int]:
        cursor = self.edit.textCursor()
        text = self.edit.toPlainText()
        pos = cursor.position()
        start = pos
        while start > 0 and not text[start - 1].isspace():
            start -= 1
        return text[start:pos], start

    def _update_completion(self) -> None:
        if not self.session_id:
            return
        text = self.edit.toPlainText()
        pos = self.edit.textCursor().position()
        if text.startswith("/") and not any(ch.isspace() for ch in text[:pos]) and pos > 0:
            query = text[1:pos].lower()
            commands = [*(c for c in self._commands if c.name != DIR_COMMAND.name), DIR_COMMAND]
            ranked = [c for c in commands if c.name.lower().startswith(query)]
            ranked += [c for c in commands if query in c.name.lower() and c not in ranked]
            items = [Completion("slash", c.name, f"/{c.name}", c.description) for c in ranked]
            self.popup.show_items("slash", items)
            if items:
                self.popup.place(self.edit)
            return
        token, _start = self._token_before_cursor()
        if token.startswith("@"):
            self._mention_timer.start()
            return
        self._mention_timer.stop()
        self.hide_popup()

    def _query_mentions(self) -> None:
        token, _start = self._token_before_cursor()
        if not token.startswith("@") or not self.session_id:
            return
        query = token[1:]
        self._mention_gen += 1
        gen, session_id, core = self._mention_gen, self.session_id, self.core

        def job() -> tuple[str, list[FileEntry]]:
            if query.endswith("/"):
                folder = query.rstrip("/")
                return folder, core.list_files(session_id, folder)
            if "/" in query:
                folder, _, stem = query.rpartition("/")
                entries = core.list_files(session_id, folder)
                return folder, [e for e in entries if e.name.lower().startswith(stem.lower())]
            if not query:
                return "", core.list_files(session_id, "")
            return "", core.search_files(session_id, query, limit=30)

        run_async(
            job,
            on_result=lambda res: self._show_mentions(gen, res),
            on_error=lambda _exc: self._show_mentions(gen, ("", [])),
            context=self,
        )

    def _show_mentions(self, gen: int, result: tuple[str, list[FileEntry]]) -> None:
        if gen != self._mention_gen:
            return
        token, _start = self._token_before_cursor()
        if not token.startswith("@"):
            return
        folder, entries = result
        items = [
            Completion("dir" if e.is_dir else "file", e.path, e.name + ("/" if e.is_dir else ""), e.path)
            for e in entries[:50]
        ]
        self.popup.show_items("mention", items, title=folder)
        if items:
            self.popup.place(self.edit)

    def _accept_completion(self, completion: Completion, via_tab: bool) -> None:
        if completion.kind == "slash":
            text = self.edit.toPlainText()
            rest = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
            self.edit.setPlainText(f"/{completion.value} {rest}")
            self.edit.moveCursor(QTextCursor.MoveOperation.End)
            self.hide_popup()
            return
        token, start = self._token_before_cursor()
        cursor = self.edit.textCursor()
        cursor.setPosition(start)
        cursor.setPosition(start + len(token), QTextCursor.MoveMode.KeepAnchor)
        if completion.kind == "dir" and not via_tab:
            cursor.insertText(f"@{completion.value}/")
            self.edit.setTextCursor(cursor)
            self._mention_timer.start()
            return
        cursor.removeSelectedText()
        self.edit.setTextCursor(cursor)
        self.chips.add(completion.value + ("/" if completion.kind == "dir" else ""))
        self.hide_popup()

    # ------------------------------------------------------------------------------------ misc
    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(600, super().sizeHint().height())

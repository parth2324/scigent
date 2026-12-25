"""System notifications for background events, shown only while the main window is inactive.

Triggers (hub signals):

* ``turnStateChanged`` running → idle / failed: "turn finished" / "turn failed".
* ``childFinished`` for depth-1 children: coalesced per parent over :data:`CHILD_COALESCE_MS`
  ("3 subagents finished"); a core ``notification`` of kind ``child_finished`` for the same parent
  inside that window replaces the coalesced one (the core's summary is better).
* ``notification``: the core's own nudges (child finished, review escalation).

Display goes through a :class:`QSystemTrayIcon` message when the platform has a tray, otherwise the
taskbar/dock is alerted (``QApplication.alert``) and the window shows the text as an in-window toast
(``MainWindow.show_status``). Tests inject a ``sink(Toast)`` instead.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QApplication, QMainWindow, QMenu, QSystemTrayIcon

from scigent.platforms.qt.contracts import ChildSummary, Notification, TurnStatus
from scigent.platforms.qt.events import EventHub
from scigent.platforms.qt.shell.icons import app_icon, template_icon

logger = logging.getLogger(__name__)

CHILD_COALESCE_MS = 1500
_RUNNING = frozenset({"running", "interrupting"})


@dataclass(frozen=True, slots=True)
class Toast:
    session_id: str
    kind: str  # "turn_finished" | "turn_failed" | "child_finished" | core Notification.kind
    title: str
    body: str
    critical: bool = False


def tray_icon(platform: str | None = None) -> QIcon:
    """The tray icon: on macOS the menu-bar template (a mask the system tints) when shipped, else the app icon."""
    if (platform or sys.platform) == "darwin":
        template = template_icon()
        if template is not None:
            return template
    return app_icon()


class Notifier(QObject):
    """Turns hub events into system notifications; owns the tray icon."""

    toastShown = Signal(object)  # Toast — every toast actually shown (also for tests)
    sessionRequested = Signal(str)  # user clicked a notification / tray item for this session

    def __init__(
        self,
        window: QMainWindow,
        hub: EventHub,
        *,
        title_of: Callable[[str], str],
        sink: Callable[[Toast], None] | None = None,
        is_window_active: Callable[[], bool] | None = None,
        use_tray: bool = True,
    ) -> None:
        super().__init__(window)
        self._window = window
        self._title_of = title_of
        self._sink = sink
        self._is_active = is_window_active or (lambda: window.isActiveWindow() and not window.isMinimized())
        self._turn_state: dict[str, str] = {}
        self._pending_children: dict[str, list[ChildSummary]] = {}
        self._child_timers: dict[str, QTimer] = {}
        self._last_session = ""
        self.enabled = True

        self.tray: QSystemTrayIcon | None = None
        if use_tray and sink is None and QSystemTrayIcon.isSystemTrayAvailable():
            self._make_tray()

        hub.turnStateChanged.connect(self._on_turn)
        hub.childFinished.connect(self._on_child_finished)
        hub.notification.connect(self._on_notification)

    # ------------------------------------------------------------------------------------ tray
    def _make_tray(self) -> None:
        self._base_icon = tray_icon()
        tray = QSystemTrayIcon(self._base_icon, self)
        tray.setToolTip(QApplication.applicationDisplayName() or "Scigent")
        menu = QMenu()
        show = QAction("Show Scigent", menu)
        show.triggered.connect(self._raise_window)
        quit_ = QAction("Quit", menu)
        quit_.triggered.connect(self._window.close)
        menu.addAction(show)
        menu.addSeparator()
        menu.addAction(quit_)
        tray.setContextMenu(menu)
        self._tray_menu = menu
        tray.messageClicked.connect(self._on_message_clicked)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self.tray = tray

    def hide_tray(self) -> None:
        if self.tray is not None:
            self.tray.hide()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self._raise_window()

    def _on_message_clicked(self) -> None:
        self._raise_window()
        if self._last_session:
            self.sessionRequested.emit(self._last_session)

    def _raise_window(self) -> None:
        w = self._window
        if w.isMinimized():
            w.showNormal()
        w.show()
        w.raise_()
        w.activateWindow()

    # ---------------------------------------------------------------------------------- events
    def _on_turn(self, status: TurnStatus) -> None:
        prev = self._turn_state.get(status.session_id)
        self._turn_state[status.session_id] = status.state
        if prev not in _RUNNING:
            return
        title = self._title_of(status.session_id)
        if status.state == "idle":
            self.show(Toast(status.session_id, "turn_finished", "Turn finished", title))
        elif status.state == "failed":
            body = f"{title}\n{status.error}" if status.error else title
            self.show(Toast(status.session_id, "turn_failed", "Turn failed", body, critical=True))

    def _on_child_finished(self, parent_id: str, child: ChildSummary) -> None:
        if child.depth > 1:
            return  # grandchildren are reported through their parent
        self._pending_children.setdefault(parent_id, []).append(child)
        timer = self._child_timers.get(parent_id)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(CHILD_COALESCE_MS)
            timer.timeout.connect(lambda pid=parent_id: self._flush_children(pid))
            self._child_timers[parent_id] = timer
        timer.start()

    def _flush_children(self, parent_id: str) -> None:
        children = self._pending_children.pop(parent_id, [])
        timer = self._child_timers.pop(parent_id, None)
        if timer is not None:
            timer.deleteLater()
        if not children:
            return
        failed = sum(1 for c in children if c.status == "failed")
        if len(children) == 1:
            c = children[0]
            head = f"Subagent {c.status}: {c.title}"
        else:
            head = f"{len(children)} subagents finished" + (f" ({failed} failed)" if failed else "")
        self.show(Toast(parent_id, "child_finished", head, self._title_of(parent_id), critical=bool(failed)))

    def _on_notification(self, note: Notification) -> None:
        if note.kind == "child_finished":
            # the core's summary supersedes our coalesced per-child toast for this parent
            self._pending_children.pop(note.session_id, None)
            timer = self._child_timers.pop(note.session_id, None)
            if timer is not None:
                timer.stop()
                timer.deleteLater()
        critical = (note.severity or "").lower() in ("error", "critical", "high")
        self.show(Toast(note.session_id, note.kind, note.summary, self._title_of(note.session_id), critical=critical))

    # ---------------------------------------------------------------------------------- output
    def show(self, toast: Toast, *, force: bool = False) -> bool:
        """Show ``toast`` unless the window is active (or notifications are disabled). True if shown."""
        if not self.enabled or (not force and self._is_active()):
            return False
        self._last_session = toast.session_id
        if self._sink is not None:
            self._sink(toast)
        elif self.tray is not None and QSystemTrayIcon.supportsMessages():
            icon = QSystemTrayIcon.MessageIcon.Warning if toast.critical else QSystemTrayIcon.MessageIcon.Information
            self.tray.showMessage(toast.title, toast.body, icon, 8000)
        else:
            QApplication.alert(self._window, 0)
            # no tray: an in-window toast (never ``statusBar()``, which would recreate the removed bar)
            text = toast.body.splitlines()[0] if toast.body else toast.title
            show_status = getattr(self._window, "show_status", None)
            if callable(show_status):
                level = "warning" if toast.critical else "info"
                show_status(text, 10_000, level=level, toast=True, title=toast.title)
            else:
                logger.info("notification: %s: %s", toast.title, text)
        self.toastShown.emit(toast)
        return True

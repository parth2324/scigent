"""``MainWindow``: collapsible session rail | session-scoped chat pane (+ on-demand side drawer), and a
global on-demand bottom drawer. Title bar, the menu pop-over, shortcuts, layout persistence, close
confirmation.

Contract (ARCHITECTURE.md §4.4): ``MainWindow(core, hub, parent=None)``. Extra keyword-only arguments
exist for tests and embedding (settings store, explicit panel list, chat factory, notification sink).

Layout (TODO.md "Layout spec", user decision 2026-12-22)::

    +--------+---------------------------------------------+
    |Sessions|  chat pane: transcript + composer | drawer  |
    | (rail) |  "2 agents running →"            | [tabs]  |
    +--------+---------------------------------------------+
    | bottom drawer (on demand): Usage | Settings           |
    +------------------------------------------------------+

Purpose-built panes, no docks: ``vsplit`` (QSplitter, vertical) holds ``hsplit`` (rail | chat pane) and
the :class:`~.bottom_drawer.BottomDrawer`; the chat pane is ``chat_split`` (ChatHost | :class:`~.drawers.SideDrawer`).
Every ``panels.panels()`` widget is built once and hosted in a drawer tab (``drawers.SIDE_DRAWER_TABS``
groups panel ids into tabs). Default: rail + chat + composer, plus the side drawer open on the Ledger tab
for a session (the ONE exception to hidden-by-default drawers, see below); the bottom drawer hidden.

Ledger pane (SESSION_LEDGER.md section 6, user decision): every session has a ledger and its tab opens
by default. ONE GLOBAL ``QSettings`` key, :data:`LEDGER_PANE_OPEN_KEY` (default True), decides it: when
a session becomes active while the drawer is hidden, or a new session is created, the drawer opens on
the Ledger tab if the key is True. Closing the drawer (by any user action, whichever tab is showing)
writes False, so it then stays closed for later sessions; showing the Ledger tab again writes True.
Global, not per session — like the drawer's tab and width.

Persistence (``QSettings``, ``mainWindow/`` + ``shell/``): geometry, rail visibility + width, the side
drawer's last tab + width (GLOBAL, not per session — see ``drawers``), the bottom drawer's last tab +
height. Drawers start hidden; the Ledger tab then opens with the first active session if
:data:`LEDGER_PANE_OPEN_KEY` says so. ``LAYOUT_VERSION`` 5 (the native title bar is back): geometry saved
by another version is not restored (the frameless v4 geometry put the title bar off-screen), but the
``shell/`` preferences of any splitter-era layout (v2+) are; a v1 dock layout is ignored entirely.
"Reset Layout" re-applies the defaults and re-enables the Ledger pane.

Chat-pane tabs (user decision 2026-12-23, ``center_tabs``): what the panels OPEN — a subagent transcript
(``hub.openChildRequested``), a workspace file (``hub.openFileRequested``: Files, Artifacts, chat links),
a ledger node (left-click in the Ledger, through ``hub.request_open_item``) — is a tab of the chat pane
(:attr:`MainWindow.center`), one tab set per session, persisted in ``QSettings``; never a drawer area, so
no drawer is ever left empty. :meth:`MainWindow.open_item` is the one entry point (installed as the hub's
item opener). Ctrl+W closes the current tab when it is not the Chat tab (else the window, as before);
Ctrl+Tab / Ctrl+Shift+Tab cycle the tabs.

Panes (UI_POLISH §3, ``panes``): the rail, the rail stub, the chat pane (:class:`ChatHost`), the side
drawer and the bottom drawer are rounded :class:`~scigent.platforms.qt.panes.PaneFrame` cards
(:attr:`MainWindow.pane_frames`) separated by ``SHAPE.pane_gutter`` gutters (transparent splitter
handles, ``paneGutter`` property) and the same root margin. The rail and the stub never ring; the
active pane of the window (one, from focus / the last press) carries the accent border, and the
composer is the active pane at startup and on every session switch.

Chrome (UI shell round D): there is NO status bar. Usage & Settings lives in the window menu (View,
Ctrl+J); transient messages go through :meth:`MainWindow.show_status` (recorded in
``last_status_message``; warnings, errors and explicit toasts become a chat toast). The side drawer
collapses from its hover-reveal chevron (or Side Panel, Ctrl+Alt+B) into ``drawer_stub``, a slim
right-edge strip mirroring the rail stub, whose chevron brings it back.

Window frame and menu (user decision 2026-12-23): the window keeps the NATIVE title bar and its
native minimise / maximise / close (the title is the session's; the platform appends " - Scigent").
The native title bar shows the app icon (the black hole) at its top left, as do the taskbar and
Alt+Tab (user, 2026-12-23). There is NO menu bar:
:attr:`MainWindow.menu_groups` holds the window menu (Session, View, Help, then an unlabelled footer with
Settings and Quit; :data:`MENU_GROUPS`) as action lists, shown in one column by
:class:`~.menu_popover.MenuPopover` from the borderless three-line
``menu_button`` at the bottom left of the rail (beside the Archived toggle; ``stub_menu_button`` at
the bottom of the rail stub while the rail is collapsed), or from the keyboard (F10, Ctrl+Shift+P, or
Alt pressed and released alone; the same keys close it). The button looks pressed while the pop-over is
open (``setDown``, not a checkable button: a screen reader hears a button, pressed while open). The
menu is deliberately short (user, 2026-12-23): the commands that live elsewhere or are keyboard-only
(New Session, Find, Next / Previous, Focus Composer, Stop, the pane and drawer-tab toggles, Full
Screen, Minimize, Close Window) are NOT rows, but each of them stays on the window with its shortcut,
so it works with the pop-over closed, and :meth:`MainWindow.shortcut_rows` (Help > Keyboard Shortcuts)
lists it. Commands with no shortcut and no row are not kept (Show Archived is the rail's own toggle;
text widgets handle Undo / Cut / Copy / Paste / Select All themselves; the native title bar maximises).
"""

from __future__ import annotations

import html
import logging
import time
from collections.abc import Callable, Sequence
from typing import Any

from PySide6.QtCore import QByteArray, QEvent, QObject, QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QCloseEvent, QCursor, QGuiApplication, QKeyEvent, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QSplitter,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import chrome, panes
from scigent.platforms.qt import panels as panel_registry
from scigent.platforms.qt.contracts import (
    TERMINAL_CHILD_STATUSES,
    ChildSummary,
    CoreFacade,
    CoreStatus,
    SessionSummary,
    TurnStatus,
)
from scigent.platforms.qt.events import EventHub
from scigent.platforms.qt.panels import PanelSpec
from scigent.platforms.qt.panes import PaneFrame
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.share_export import export_share_for
from scigent.platforms.qt.shell import branding
from scigent.platforms.qt.shell.bottom_drawer import (
    THEME_KEY,
    BottomDrawer,
    SettingsPane,
    UsagePane,
    default_runtime,
)
from scigent.platforms.qt.shell.chat_host import ChatFactory, ChatHost
from scigent.platforms.qt.shell.drawers import SideDrawer, build_tab_specs, panel_reveal_shortcuts
from scigent.platforms.qt.shell.icons import app_icon
from scigent.platforms.qt.shell.menu_popover import MenuGroup, MenuPopover, action_label
from scigent.platforms.qt.shell.notifier import Notifier, Toast
from scigent.platforms.qt.shell.session_rail import SessionRail, session_title
from scigent.platforms.qt.workers import run_async

logger = logging.getLogger(__name__)

#: Bump when the arrangement changes incompatibly; older saved layouts are then ignored.
#: v1 = QDockWidget layout (``saveState``); v2 = rail | chat pane + drawers (splitters);
#: v3 = the Ledger got its own first drawer tab (it used to sit inside Memo);
#: v4 = ledger-only: the Brief, Memo and Reports tabs are gone (ledger, subagents, files, artifacts);
#: v5 = the native title bar again: only geometry from another version is discarded (v4's was frameless).
LAYOUT_VERSION = 5
#: The oldest saved layout whose ``shell/`` preferences (rail, drawers) still apply: v2 introduced them.
MIN_SHELL_LAYOUT_VERSION = 2
SETTINGS_PREFIX = "mainWindow"
SHELL_PREFIX = "shell"
_RUNNING = frozenset({"running", "interrupting"})

DEFAULT_RAIL_WIDTH = 264
DEFAULT_DRAWER_WIDTH = 460
#: The drawer opens no wider than this share of the chat pane until the user sizes it themselves.
DRAWER_MAX_SHARE = 0.38
#: The chat column keeps at least this width when the drawer opens (the composer row must fit).
CHAT_MIN_WIDTH = 520
DEFAULT_BOTTOM_HEIGHT = 240
DEFAULT_DRAWER_TAB = "ledger"
LEDGER_TAB = "ledger"
#: GLOBAL: whether the Ledger pane opens for a session (see the module docstring).
LEDGER_PANE_OPEN_KEY = "shell/ledgerPaneOpen"
#: The window menu's groups, top to bottom in ONE column. ``MENU_FOOTER`` has no section label: it sits
#: under a hairline at the bottom (Settings, Quit).
MENU_FOOTER = "Footer"
MENU_GROUPS: tuple[str, ...] = ("Session", "View", "Help", MENU_FOOTER)

#: Shell shortcuts: portable strings or standard keys (resolved lazily — a QKeySequence built from a
#: StandardKey needs a QGuiApplication). Ctrl maps to Cmd on macOS. Drawer-tab shortcuts live in
#: ``drawers.SIDE_DRAWER_TABS``.
SHORTCUTS: dict[str, tuple[str | QKeySequence.StandardKey, ...]] = {
    "new_session": (QKeySequence.StandardKey.New,),
    "next_session": ("Ctrl+PgDown", "Ctrl+Shift+]"),
    "prev_session": ("Ctrl+PgUp", "Ctrl+Shift+["),
    "focus_composer": ("Ctrl+L",),
    "find_session": ("Ctrl+K",),
    "stop_turn": ("Ctrl+.",),
    "toggle_rail": ("Ctrl+B",),
    "toggle_drawer": ("Ctrl+Alt+B",),
    "toggle_bottom": ("Ctrl+J",),
    "settings": ("Ctrl+,",),
    "rename_session": ("F2",),
    "close_window": (QKeySequence.StandardKey.Close,),  # closes the current chat-pane tab first
    # Ctrl+Shift+Tab arrives as Ctrl+Shift+Backtab on most platforms (Qt's own PreviousChild binding)
    "next_tab": ("Ctrl+Tab",),
    "prev_tab": ("Ctrl+Shift+Tab", "Ctrl+Shift+Backtab"),
    "quit": ("Ctrl+Q",),
    "full_screen": (QKeySequence.StandardKey.FullScreen,),
    "minimize": ("Ctrl+M",),
    "menu": ("F10", "Ctrl+Shift+P"),  # and Alt pressed + released alone (:class:`_AltTapFilter`)
}
#: Display-only rows of the Keyboard Shortcuts list: keys a widget handles itself, not window actions.
#: (label, portable key strings); the rail's Alt+Up / Alt+Down reorder (``session_rail``).
EXTRA_SHORTCUT_ROWS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Move session or project up / down", ("Alt+Up", "Alt+Down")),
    ("Close the current tab (not Chat)", ("Ctrl+W",)),
)
#: A click on the menu button this soon after a press on it closed the pop-over only closes it.
_MENU_RECLICK_S = 1.0


def shortcut_keys(name: str) -> list[QKeySequence]:
    keys: list[QKeySequence] = []
    for key in SHORTCUTS[name]:
        if isinstance(key, str):
            keys.append(QKeySequence(key))
        else:
            keys.extend(QKeySequence.keyBindings(key))
    return [k for k in keys if not k.isEmpty()]


#: Qt key codes from here up are media / browser / launch keys (Key_Back = 0x01000061 ...), which a
#: StandardKey may also bind (StandardKey.New includes the "New" media key). Not worth listing.
_FIRST_MEDIA_KEY = 0x01000061


def listed_keys(keys: Sequence[QKeySequence]) -> str:
    """``keys`` in native notation for the Keyboard Shortcuts list, without media-key bindings."""
    shown = [k for k in keys if not k.isEmpty() and k[0].key().value < _FIRST_MEDIA_KEY]
    # a Backtab binding is the same keys as its Shift+Tab twin: list it once
    if any(k[0].key() == Qt.Key.Key_Tab for k in shown):
        shown = [k for k in shown if k[0].key() != Qt.Key.Key_Backtab]
    return ", ".join(k.toString(QKeySequence.SequenceFormat.NativeText) for k in shown)


class _PanelError(QLabel):
    def __init__(self, spec: PanelSpec, exc: BaseException, parent: QWidget | None = None) -> None:
        super().__init__(f"The “{spec.title}” panel failed to load:\n{exc}", parent)
        self.setWordWrap(True)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)


class _AltTapFilter(QObject):
    """Opens the window menu when Alt is pressed and released with nothing in between (Windows-style).

    Installed on the application; only key events for widgets in ``window`` count. Any other key,
    a mouse press, or focus leaving the window disarms it (Alt+Tab, Alt+F4, Alt+click stay untouched).
    """

    def __init__(self, window: MainWindow) -> None:
        super().__init__(window)
        self._window = window
        self._armed = False

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        et = event.type()
        if et in (QEvent.Type.MouseButtonPress, QEvent.Type.WindowDeactivate, QEvent.Type.ApplicationDeactivate):
            self._armed = False
            return False
        if et not in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease) or not isinstance(obj, QWidget):
            return False
        if not isinstance(event, QKeyEvent) or obj.window() is not self._window:
            return False
        if event.isAutoRepeat():
            return False
        alt = event.key() == Qt.Key.Key_Alt
        if et == QEvent.Type.KeyPress:
            others = event.modifiers() & ~(Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.KeypadModifier)
            self._armed = alt and others == Qt.KeyboardModifier.NoModifier
        elif alt and self._armed:
            self._armed = False
            if QApplication.activePopupWidget() is None and QApplication.activeModalWidget() is None:
                QTimer.singleShot(0, self._window.open_menu_from_keyboard)
        return False


class MainWindow(QMainWindow):
    """The single main window (see module docstring)."""

    layoutReset = Signal()

    def __init__(
        self,
        core: CoreFacade,
        hub: EventHub,
        parent: QWidget | None = None,
        *,
        settings: QSettings | None = None,
        panel_specs: Sequence[PanelSpec] | None = None,
        chat_factory: ChatFactory | None = None,
        notification_sink: Callable[[Toast], None] | None = None,
        is_window_active: Callable[[], bool] | None = None,
        use_tray: bool = True,
        restore_layout: bool = True,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("MainWindow")
        # the taskbar / dock / Alt+Tab icon; the native title bar shows it too
        self.setWindowIcon(app_icon())
        self.menu_popover: MenuPopover | None = None
        #: (button, monotonic time) when a press on that menu button closed the pop-over (_on_menu_button)
        self._menu_closed_by: tuple[QWidget, float] | None = None
        self.core, self.hub = core, hub
        self.settings = settings if settings is not None else QSettings()
        self._turn_state: dict[str, str] = {}
        self._running_children: dict[str, str] = {}  # child id -> root session id
        self._close_confirmed = False
        self._saved_on_close = False
        self.close_prompt: QMessageBox | None = None
        self.core_status: CoreStatus | None = None
        self._rail_width = DEFAULT_RAIL_WIDTH
        self._drawer_width = DEFAULT_DRAWER_WIDTH
        self._drawer_width_chosen = False  # True once the user sized it (or a saved layout did)
        self._drawer_open_width = 0  # what the last programmatic open applied
        self._bottom_height = DEFAULT_BOTTOM_HEIGHT
        self._ledger_open_pending = False  # a session became active before the window was shown
        #: The last transient message (:meth:`show_status`); the window has no status bar.
        self.last_status_message = ""
        self._last_core_alert: tuple[str, str] | None = None
        self._apply_theme_setting()
        panes.tracker()  # the active-pane tracker filters the app's focus / press events
        shape = theme.SHAPE

        # ---- panes
        self.rail = SessionRail(core, hub, settings=self.settings)
        self.rail.sessionActivated.connect(self.hub.set_active_session)
        self.rail.newSessionRequested.connect(self.new_session)
        self.rail.collapseRequested.connect(lambda: self.set_rail_visible(False))
        self.rail.usageRequested.connect(lambda: self.open_bottom("usage"))  # the header's usage meter
        self.rail.set_preferred_session(self._setting("lastSession", "") or None)
        # the rail sits in a neutral rounded pane that never rings (its selected row carries the accent)
        self.rail_frame = PaneFrame(fill_role="surface", rings=False)
        self.rail_frame.setObjectName("RailPane")
        self.rail_frame.set_content(self.rail)
        panes.flatten_scroll_areas(self.rail)  # the session list sits on the rail's surface fill
        self.menu_button = self._make_menu_button("MenuButton", self.rail)
        self._place_menu_button()

        self.chat = ChatHost(core, hub, self, factory=chat_factory)  # the chat pane (window_base, ringed)
        #: the chat pane's per-session tabs: Chat first, then the opened items (``center_tabs``)
        self.center = self.chat.tabs
        self.center.settings = self.settings
        hub.set_item_opener(self.open_item)
        self.destroyed.connect(lambda *_a, h=hub, f=self.open_item: h.clear_item_opener(f))
        # a slim strip that replaces the rail while it is collapsed: one button to bring it back, the menu
        self.rail_stub = PaneFrame(fill_role="surface", rings=False, padding=0)  # padding: the arc minimum
        self.rail_stub.setObjectName("RailStub")
        stub_pad = self.rail_stub.contentsMargins().left()
        self.rail_stub.setFixedWidth(shape.icon_button + 2 * stub_pad)
        self.expand_rail_button = QToolButton(self.rail_stub)
        self.expand_rail_button.setObjectName("ExpandRailButton")
        self.expand_rail_button.setText("»")
        self.expand_rail_button.setAccessibleName("Show session list")
        self.expand_rail_button.setToolTip("Show the session list (Ctrl+B)")
        self.expand_rail_button.setAutoRaise(True)
        self.expand_rail_button.clicked.connect(lambda: self.set_rail_visible(True))
        stub_layout = QVBoxLayout(self.rail_stub)
        stub_layout.setContentsMargins(0, 0, 0, 0)
        stub_layout.setSpacing(shape.space_sm)
        stub_layout.addWidget(self.expand_rail_button, 0, Qt.AlignmentFlag.AlignHCenter)
        stub_layout.addStretch(1)
        # the window menu stays reachable while the rail is collapsed: bottom of the stub
        self.stub_menu_button = self._make_menu_button("StubMenuButton", self.rail_stub)
        stub_layout.addWidget(self.stub_menu_button, 0, Qt.AlignmentFlag.AlignHCenter)
        self.rail_stub.hide()
        # its mirror on the right edge: replaces the collapsed side drawer, one button brings it back
        self.drawer_stub = PaneFrame(fill_role="surface", rings=False, padding=0)
        self.drawer_stub.setObjectName("DrawerStub")
        self.drawer_stub.setFixedWidth(shape.icon_button + 2 * self.drawer_stub.contentsMargins().left())
        self.expand_drawer_button = QToolButton(self.drawer_stub)
        self.expand_drawer_button.setObjectName("ExpandDrawerButton")
        self.expand_drawer_button.setAccessibleName("Show side panel")
        self.expand_drawer_button.setToolTip("Show the side panel (Ctrl+Alt+B)")
        self.expand_drawer_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.expand_drawer_button.setAutoRaise(True)
        self.expand_drawer_button.clicked.connect(lambda: self.set_drawer_visible(True))
        drawer_stub_layout = QVBoxLayout(self.drawer_stub)
        drawer_stub_layout.setContentsMargins(0, 0, 0, 0)
        drawer_stub_layout.addWidget(self.expand_drawer_button, 0, Qt.AlignmentFlag.AlignHCenter)
        drawer_stub_layout.addStretch(1)
        self.drawer_stub.hide()
        self._refresh_stub_chrome()

        self.panel_specs: list[PanelSpec] = list(
            panel_specs if panel_specs is not None else panel_registry.load_builtin_panels()
        )
        self.panels: dict[str, QWidget] = {spec.id: self._build_panel(spec) for spec in self.panel_specs}
        self.drawer_tabs = build_tab_specs(self.panel_specs)
        self.drawer = SideDrawer(self.drawer_tabs, self.panels, {s.id: s.title for s in self.panel_specs})
        self.drawer.closeRequested.connect(lambda: self.set_drawer_visible(False))
        self.drawer.currentTabChanged.connect(self._on_drawer_tab_changed)

        self.usage = UsagePane(
            lambda: self.rail.model.summaries(),
            lambda: (len(self.running_session_ids()), len(self._running_children)),
            core=core,
            status_label=lambda s: self.rail.model.status_label(s.id),
        )
        self.settings_pane = SettingsPane(self.settings)
        self.settings_pane.themeChanged.connect(self.set_theme)
        self.settings_pane.resetLayoutRequested.connect(self.reset_layout)
        self.bottom = BottomDrawer(self.usage, self.settings_pane)
        self.bottom.closeRequested.connect(lambda: self.set_bottom_visible(False))

        #: The rounded panes of the window (visibility toggles and sizes act on these).
        self.pane_frames: dict[str, PaneFrame] = {
            "rail": self.rail_frame,
            "stub": self.rail_stub,
            "chat": self.chat,
            "drawer": self.drawer,
            "drawer_stub": self.drawer_stub,
            "bottom": self.bottom,
        }

        self.chat_split = QSplitter(Qt.Orientation.Horizontal)
        self.chat_split.setObjectName("ChatSplit")
        self.chat_split.addWidget(self.chat)
        self.chat_split.addWidget(self.drawer)
        self.chat_split.addWidget(self.drawer_stub)
        self.hsplit = QSplitter(Qt.Orientation.Horizontal)
        self.hsplit.setObjectName("ShellSplit")
        self.hsplit.addWidget(self.rail_stub)
        self.hsplit.addWidget(self.rail_frame)
        self.hsplit.addWidget(self.chat_split)
        self.vsplit = QSplitter(Qt.Orientation.Vertical)
        self.vsplit.setObjectName("ShellVSplit")
        self.vsplit.addWidget(self.hsplit)
        self.vsplit.addWidget(self.bottom)
        for split, stretch in ((self.chat_split, (1, 0, 0)), (self.hsplit, (0, 0, 1)), (self.vsplit, (1, 0))):
            split.setChildrenCollapsible(False)
            split.setHandleWidth(shape.pane_gutter)  # the gutter between panes (transparent handle)
            split.setProperty("paneGutter", True)
            for i, factor in enumerate(stretch):
                split.setStretchFactor(i, factor)
        self.chat_split.splitterMoved.connect(lambda *_: self._remember_sizes())
        self.hsplit.splitterMoved.connect(lambda *_: self._remember_sizes())
        self.vsplit.splitterMoved.connect(lambda *_: self._remember_sizes())
        root = QWidget(self)
        root.setObjectName("ShellRoot")
        layout = QVBoxLayout(root)
        gutter = shape.pane_gutter  # outer panes are rounded on all four corners
        layout.setContentsMargins(gutter, gutter, gutter, gutter)
        layout.addWidget(self.vsplit)
        self.setCentralWidget(root)
        self._apply_surfaces()

        self._build_actions()
        self._build_menu_groups()
        self._build_delegation_status()
        self._build_permissions_ui()
        self.apply_default_layout()
        if restore_layout:
            self.restore_layout()
            if self.center.load_settings():
                self._prune_center_tabs()
        else:
            self.resize(1400, 900)

        self.notifier = Notifier(
            self,
            hub,
            title_of=self.session_title,
            sink=notification_sink,
            is_window_active=is_window_active,
            use_tray=use_tray,
        )
        self.notifier.sessionRequested.connect(self.show_session)

        hub.activeSessionChanged.connect(self._on_active_session)
        hub.turnStateChanged.connect(self._on_turn_state)
        hub.sessionUpserted.connect(self._on_session_upserted)
        self.rail.model.modelReset.connect(self._update_session_actions)
        self.rail.model.rowsInserted.connect(lambda *_: self._update_session_actions())
        hub.childUpserted.connect(self._on_child)
        hub.childFinished.connect(self._on_child)
        hub.coreStatusChanged.connect(self._on_core_status)
        hub.openFileRequested.connect(self._on_open_file)
        hub.openChildRequested.connect(self._on_open_child)
        QGuiApplication.styleHints().colorSchemeChanged.connect(self._on_color_scheme)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._on_about_to_quit)

        self._on_active_session(hub.active_session_id)
        self.rail.refresh()

    # ============================================================================ construction
    def _build_panel(self, spec: PanelSpec) -> QWidget:
        try:
            widget = spec.factory(self.core, self.hub)
        except Exception as exc:  # noqa: BLE001 - one broken panel must not take the window down
            logger.exception("panel %s failed to construct", spec.id)
            return _PanelError(spec, exc)
        if widget is None:
            return _PanelError(spec, RuntimeError("factory returned None"))
        widget.setProperty("panelId", spec.id)
        return widget

    def _apply_surfaces(self) -> None:
        """Pane fills from the theme: the chat pane on ``window_base``; the rail and drawers on ``surface``."""
        # The rail's widgets read the surface Window/Base, but the rail itself never paints: it is
        # transparent over RailPane's painted fill (an autofilled rail lost its palette to a repolish /
        # scheme switch and showed a box of the stale app colour inside the rounded pane).
        theme.fill_surface(self.rail)
        self.rail.setAutoFillBackground(False)
        for frame in self.pane_frames.values():
            frame.apply_fill()

    def _refresh_stub_chrome(self) -> None:
        """The stubs' chevrons in the current scheme's colours (the S lives in the session pane)."""
        chrome.set_variant(self.expand_rail_button, "icon")
        self.expand_rail_button.setIcon(chrome.glyph_icon("chevron_right"))
        self.expand_rail_button.setText("")
        button = getattr(self, "expand_drawer_button", None)
        if button is not None:
            chrome.set_variant(button, "icon")
            button.setIcon(chrome.glyph_icon("chevron_left"))
            button.setText("")

    def _activate_composer_pane(self) -> None:
        """Ring the composer's pane (the innermost pane around the chat view's composer)."""
        try:
            composer = getattr(self.chat.view, "composer", None)
        except RuntimeError:  # pragma: no cover - torn down
            return
        target = composer if isinstance(composer, QWidget) else self.chat
        pane = panes.pane_for(target)
        if pane is not None:
            panes.tracker().activate(pane)

    def _action(
        self,
        text: str,
        slot: Callable[..., Any] | None = None,
        *,
        name: str,
        shortcut: str | None = None,
        keys: Sequence[QKeySequence] = (),
        role: QAction.MenuRole | None = None,
        checkable: bool = False,
    ) -> QAction:
        action = QAction(text, self)
        action.setObjectName(f"action.{name}")
        if shortcut:
            action.setShortcuts(shortcut_keys(shortcut))
        elif keys:
            action.setShortcuts(list(keys))
        if role is not None:
            action.setMenuRole(role)
        action.setCheckable(checkable)
        if slot is not None:
            action.triggered.connect(slot)
        self.addAction(action)  # window-wide shortcuts: there is no menu bar to carry them
        return action

    def _build_actions(self) -> None:
        a = self._action
        self.act_new = a("&New Session", self.new_session, name="new_session", shortcut="new_session")
        self.act_rename = a(
            "&Rename Session…",
            lambda: self._with_active(self.rail.prompt_rename),
            name="rename",
            shortcut="rename_session",
        )
        self.act_archive = a("&Archive Session", self.archive_active_session, name="archive")
        self.act_export_share = a(
            "&Export Share…", lambda: self._with_active(self.export_share_for), name="export_share"
        )
        self.act_new_project = a("New &Project…", self.new_project, name="new_project")
        self.act_next = a(
            "&Next Session", lambda: self.rail.select_relative(1), name="next_session", shortcut="next_session"
        )
        self.act_prev = a(
            "&Previous Session", lambda: self.rail.select_relative(-1), name="prev_session", shortcut="prev_session"
        )
        self.act_focus_composer = a(
            "Focus &Composer", self.focus_composer, name="focus_composer", shortcut="focus_composer"
        )
        self.act_find = a("&Find Session…", self.find_session, name="find_session", shortcut="find_session")
        self.act_stop = a("&Stop Turn", self.stop_turn, name="stop_turn", shortcut="stop_turn")
        self.act_stop.setEnabled(False)

        self.act_close = a("&Close Window", self.close_tab_or_window, name="close_window", shortcut="close_window")
        self.act_next_tab = a("Next &Tab", lambda: self.center.cycle(1), name="next_tab", shortcut="next_tab")
        self.act_prev_tab = a("Previous Ta&b", lambda: self.center.cycle(-1), name="prev_tab", shortcut="prev_tab")
        self.act_quit = a("&Quit", self.close, name="quit", shortcut="quit", role=QAction.MenuRole.QuitRole)
        # mnemonics are unique within the pop-over (A: Archive, so About takes b; R: Rename, so Reset takes L)
        self.act_about = a("A&bout Scigent", self.show_about, name="about", role=QAction.MenuRole.AboutRole)
        self.act_shortcuts = a("&Keyboard Shortcuts", self.show_shortcuts, name="shortcuts")

        self.act_reset_layout = a("Reset &Layout", self.reset_layout, name="reset_layout")
        # the data browser: what scigent has stored (memory editable, every table read-only)
        self.act_data_browser = a("Stored &Data…", self.open_data_browser, name="data_browser")
        self.act_full_screen = a(
            "Enter &Full Screen", self.toggle_full_screen, name="full_screen", shortcut="full_screen"
        )
        self.act_minimize = a("Mi&nimize", self.showMinimized, name="minimize", shortcut="minimize")
        self.act_menu = a("&Menu", self.open_menu_from_keyboard, name="menu", shortcut="menu")

        # pane toggles (checkable; state mirrors the panes)
        self.rail_toggle = a(
            "Session &List", self.set_rail_visible, name="toggle.sessions", shortcut="toggle_rail", checkable=True
        )
        self.act_toggle_drawer = a(
            "Side &Panel", self.set_drawer_visible, name="toggle.drawer", shortcut="toggle_drawer", checkable=True
        )
        self.act_toggle_bottom = a(
            "&Usage && Settings",
            self.set_bottom_visible,
            name="toggle.bottom",
            shortcut="toggle_bottom",
            checkable=True,
        )
        self.act_settings = a("&Settings…", lambda: self.open_bottom("settings"), name="settings", shortcut="settings")
        self.act_settings.setMenuRole(QAction.MenuRole.PreferencesRole)
        self.drawer_actions: dict[str, QAction] = {}
        for tab in self.drawer_tabs:
            keys = [QKeySequence(tab.shortcut)] if tab.shortcut else []
            act = a(tab.title, name=f"drawer.{tab.id}", keys=keys, checkable=True)
            act.triggered.connect(lambda _checked=False, t=tab.id: self.toggle_drawer_tab(t))
            self.drawer_actions[tab.id] = act
        #: Panels that share a tab but have their own shortcut reveal themselves.
        self.panel_reveal_actions: dict[str, QAction] = {}
        for pid, key in panel_reveal_shortcuts(self.panel_specs, self.drawer_tabs).items():
            title = next((s.title for s in self.panel_specs if s.id == pid), pid)
            act = a(f"Show {title}", name=f"reveal.{pid}", keys=[QKeySequence(key)])
            act.triggered.connect(lambda _checked=False, p=pid: self.reveal_panel(p))
            self.panel_reveal_actions[pid] = act
        #: panel id -> the action that opens the drawer tab hosting it (several panels may share one)
        self.panel_toggles: dict[str, QAction] = {
            pid: self.drawer_actions[tab_id] for pid, tab_id in self.drawer.panel_tab.items()
        }

    def _build_menu_groups(self) -> None:
        """The window menu as action lists (:data:`MENU_GROUPS`), shown by the menu pop-over."""
        # keyboard path to filing a session (the rail's context menu has the same submenu)
        self.move_menu = QMenu("&Move to Project", self)
        self.move_menu.setObjectName("menu.session.moveToProject")
        self.move_menu.aboutToShow.connect(self._populate_move_menu)
        # one home per action, and only the commands worth a row (see the module docstring); the rest
        # keep their shortcuts on the window
        self.menu_groups: dict[str, list[QAction]] = {
            "Session": [
                self.act_new_project,
                self.act_rename,
                self.act_archive,
                self.act_export_share,
                self.move_menu.menuAction(),
            ],
            "View": [self.act_toggle_bottom, self.act_data_browser, self.act_reset_layout],
            "Help": [self.act_shortcuts, self.act_about],
            MENU_FOOTER: [self.act_settings, self.act_quit],
        }
        for button in (self.menu_button, self.stub_menu_button):
            button.clicked.connect(lambda _c=False, b=button: self._on_menu_button(b))
        self._alt_tap = _AltTapFilter(self)
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self._alt_tap)

    def _make_menu_button(self, name: str, parent: QWidget) -> QToolButton:
        """The borderless three-line button that opens the window menu."""
        button = QToolButton(parent)
        button.setObjectName(name)
        button.setAccessibleName("Menu")
        button.setToolTip("Menu (F10, Ctrl+Shift+P or Alt)")
        button.setAutoRaise(True)
        # NOT checkable (a screen reader would hear a toggle): setDown gives the pressed look while open
        chrome.set_variant(button, "icon")
        chrome.set_glyph(button, "menu", role="muted")
        return button

    def _place_menu_button(self) -> None:
        """Put :attr:`menu_button` on the rail's bottom row, left of the Archived toggle (no overlap:
        they share one row layout; the drop-up list opens above that row)."""
        layout = self.rail.layout()
        archived = getattr(self.rail, "archived_button", None)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(theme.SHAPE.space_xs)
        row.addWidget(self.menu_button, 0, Qt.AlignmentFlag.AlignVCenter)
        index = layout.indexOf(archived) if isinstance(archived, QWidget) and layout is not None else -1
        if index >= 0 and isinstance(layout, QVBoxLayout):
            layout.removeWidget(archived)
            row.addWidget(archived, 0, Qt.AlignmentFlag.AlignVCenter)
            row.addStretch(1)
            layout.insertLayout(index, row)
        elif isinstance(layout, QVBoxLayout):
            row.addStretch(1)
            layout.addLayout(row)

    def menu_actions(self, group: str) -> list[QAction]:
        """The actions of one window-menu group (:data:`MENU_GROUPS`), separators included."""
        return list(self.menu_groups[group])

    def _visible_menu_button(self) -> QToolButton:
        return self.menu_button if self.rail_visible() else self.stub_menu_button

    def open_menu(self, anchor: QWidget | None = None, *, keyboard: bool = False) -> MenuPopover:
        """Show the window menu pop-over above ``anchor`` (default: the visible menu button)."""
        if anchor is None:
            anchor = self._visible_menu_button()
        if self.menu_popover is None:
            groups: list[MenuGroup] = [
                ("" if title == MENU_FOOTER else title, self.menu_groups[title]) for title in MENU_GROUPS
            ]
            self.menu_popover = MenuPopover(groups, self, close_keys=self.act_menu.shortcuts())
            self.menu_popover.opened.connect(self._on_menu_opened)
            self.menu_popover.closed.connect(self._on_menu_closed)
        self._update_session_actions()
        self.menu_popover.popup_from(anchor, keyboard=keyboard)
        return self.menu_popover

    def open_menu_from_keyboard(self) -> MenuPopover | None:
        """F10 / Ctrl+Shift+P / a lone Alt: the pop-over with its first row focused."""
        if self.menu_popover is not None and self.menu_popover.isVisible():
            return self.menu_popover
        if not self.isVisible() or self.isMinimized():
            return None
        return self.open_menu(keyboard=True)

    def _on_menu_button(self, button: QToolButton) -> None:
        # a click on the open menu's button closes it (the press closed the Qt.Popup); it does not reopen
        closed_by, self._menu_closed_by = self._menu_closed_by, None
        if closed_by is not None and closed_by[0] is button and time.monotonic() - closed_by[1] < _MENU_RECLICK_S:
            button.setDown(False)
            return
        self.open_menu(button)

    def _on_menu_opened(self) -> None:
        anchor = self.menu_popover.anchor if self.menu_popover is not None else None
        for button in (self.menu_button, self.stub_menu_button):
            button.setDown(button is anchor)

    def _on_menu_closed(self) -> None:
        self._menu_closed_by = None
        pressed = QApplication.mouseButtons() != Qt.MouseButton.NoButton
        for button in (self.menu_button, self.stub_menu_button):
            if pressed and button.isVisible() and button.rect().contains(button.mapFromGlobal(QCursor.pos())):
                self._menu_closed_by = (button, time.monotonic())
            button.setDown(False)

    def _build_delegation_status(self) -> None:
        """The compact delegation status right of the context ring, fed by the Subagents panel's model."""
        self.delegation_status = None
        panel = self.panels.get("subagents")
        activity = getattr(panel, "activityChanged", None)
        if panel is None or activity is None:
            return
        from scigent.platforms.qt.delegation.status_line import DelegationStatusLine

        line = DelegationStatusLine()
        activity.connect(line.set_summary)
        model = getattr(panel, "model", None)
        if model is not None:
            line.set_summary(model.summary)
        line.activated.connect(lambda: self.open_drawer("subagents"))
        self.chat.set_status_widget(line)
        self.delegation_status = line

    def _build_permissions_ui(self) -> None:
        """Permission cards above the composer, Subagents-tree badges, Settings > Access contracts."""
        from scigent.platforms.qt.permissions.contracts_section import AccessContractsSection
        from scigent.platforms.qt.permissions.install import install_permission_ui

        self.permission_ui = install_permission_ui(self)
        self.access_contracts = AccessContractsSection(self.core, self.hub)
        self.settings_pane.add_section(self.access_contracts)
        panes.flatten_scroll_areas(self.access_contracts)  # the list sits on the drawer's card, like Usage

    # ================================================================================== panes
    def set_rail_visible(self, visible: bool) -> None:
        visible = bool(visible)
        if not visible and self.rail_frame.isVisible():
            self._remember_sizes()
        fw = QApplication.focusWidget()
        self.rail_frame.setVisible(visible)
        self.rail_stub.setVisible(not visible)
        if visible:
            self._resize_side(self.hsplit, 1, self._rail_width)
        self.rail_toggle.setChecked(visible)
        # a keyboard collapse / expand keeps the user's place: focus moves to the control that undoes it
        if not visible and fw is not None and (fw is self.rail.collapse_button or self.rail_frame.isAncestorOf(fw)):
            self.expand_rail_button.setFocus(Qt.FocusReason.OtherFocusReason)
        elif visible and fw is self.expand_rail_button:
            self.rail.collapse_button.setFocus(Qt.FocusReason.OtherFocusReason)

    def rail_visible(self) -> bool:
        return not self.rail_frame.isHidden()

    def set_drawer_visible(self, visible: bool) -> None:
        visible = bool(visible)
        if not visible and not self.drawer.isHidden():
            self._remember_sizes()
            # Every caller hiding the drawer is a user action (close button, toggle.drawer, a tab
            # toggle). Whatever tab is showing, the user closed the pane the Ledger lives in: keep
            # it closed for later sessions instead of re-opening it on the next session switch.
            self.set_ledger_pane_open(False)
        elif visible and self.drawer.current_tab_id() == LEDGER_TAB:
            self.set_ledger_pane_open(True)
        fw = QApplication.focusWidget()
        self.drawer.setVisible(visible)
        self.drawer_stub.setVisible(not visible)
        if not visible and fw is not None and self.drawer.isAncestorOf(fw):
            self.expand_drawer_button.setFocus(Qt.FocusReason.OtherFocusReason)  # keep the keyboard's place
        elif visible and fw is self.expand_drawer_button:
            self.drawer.collapse_button.setFocus(Qt.FocusReason.OtherFocusReason)
        if visible:
            total = sum(self.chat_split.sizes())
            width = self._drawer_width
            if not self._drawer_width_chosen and total > 0:
                # First open (no width chosen yet): keep the composer row comfortable.
                width = min(width, int(total * DRAWER_MAX_SHARE), max(240, total - CHAT_MIN_WIDTH))
            self._resize_side(self.chat_split, 1, width, main=0)
            self._drawer_open_width = self.chat_split.sizes()[1]
        self._sync_drawer_actions()

    def drawer_visible(self) -> bool:
        return not self.drawer.isHidden()

    # ---------------------------------------------------------------- ledger pane (open by default)
    def ledger_pane_open(self) -> bool:
        """The GLOBAL "Ledger pane opens for a session" choice (default True)."""
        value = self.settings.value(LEDGER_PANE_OPEN_KEY, True)
        return str(value).lower() not in ("false", "0", "no")

    def set_ledger_pane_open(self, value: bool) -> None:
        if self.ledger_pane_open() != bool(value) or self.settings.value(LEDGER_PANE_OPEN_KEY) is None:
            self.settings.setValue(LEDGER_PANE_OPEN_KEY, bool(value))

    def _open_ledger_by_default(self, *, new_session: bool = False) -> None:
        """Open the drawer on the Ledger tab when the user has not closed it (see the module docstring).

        A plain session switch only opens a HIDDEN drawer (a tab the user is looking at is not taken
        away); a new session also brings the Ledger tab forward.
        """
        if LEDGER_TAB not in self.drawer.pages or not self.ledger_pane_open():
            return
        if not self.isVisible():
            self._ledger_open_pending = True  # sized properly once the window is shown
            return
        if new_session or not self.drawer_visible():
            self.open_drawer(LEDGER_TAB)

    def _on_drawer_tab_changed(self, tab_id: str) -> None:
        if tab_id == LEDGER_TAB and self.drawer_visible():
            self.set_ledger_pane_open(True)
        self._sync_drawer_actions()

    def showEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        if panes.tracker().active_pane(self) is None:
            self._activate_composer_pane()  # the composer is the active pane at startup
        if self._ledger_open_pending:
            self._ledger_open_pending = False
            if self.hub.active_session_id:
                self._open_ledger_by_default()

    def open_drawer(self, tab_id: str | None = None) -> None:
        """Show the side drawer at ``tab_id`` (default: the remembered tab)."""
        if tab_id:
            self.drawer.set_current(tab_id)
        self.set_drawer_visible(True)

    def toggle_drawer_tab(self, tab_id: str) -> None:
        """Menu/shortcut behaviour: open at ``tab_id``; hide when it is already the open tab."""
        if self.drawer_visible() and self.drawer.current_tab_id() == tab_id:
            self.set_drawer_visible(False)
        else:
            self.open_drawer(tab_id)

    def reveal_panel(self, panel_id: str) -> bool:
        """Open the drawer at the tab hosting ``panel_id`` (and show it inside that tab)."""
        tab_id = self.drawer.reveal_panel(panel_id)
        if tab_id is None:
            return False
        self.set_drawer_visible(True)
        return True

    def set_bottom_visible(self, visible: bool) -> None:
        visible = bool(visible)
        if not visible and not self.bottom.isHidden():
            self._remember_sizes()
        fw = QApplication.focusWidget()
        self.bottom.setVisible(visible)
        if not visible:
            self._refocus_if_hidden(fw)
        if visible:
            self._resize_side(self.vsplit, 1, self._bottom_height)
        self.act_toggle_bottom.setChecked(visible)

    def bottom_visible(self) -> bool:
        return not self.bottom.isHidden()

    def open_bottom(self, tab_id: str = "usage") -> None:
        self.bottom.set_tab(tab_id)
        self.set_bottom_visible(True)

    def _sync_drawer_actions(self) -> None:
        shown = self.drawer_visible()
        current = self.drawer.current_tab_id()
        self.act_toggle_drawer.setChecked(shown)
        for tab_id, act in self.drawer_actions.items():
            act.setChecked(shown and tab_id == current)

    @staticmethod
    def _resize_side(split: QSplitter, index: int, size: int, *, main: int | None = None) -> None:
        """Give widget ``index`` ``size`` px; the splitter's main (stretching) pane absorbs the rest
        (``main``: default the last widget, or the first when ``index`` is the last)."""
        sizes = split.sizes()
        total = sum(sizes)
        if total <= 0:
            return
        if main is None:
            main = len(sizes) - 1 if index != len(sizes) - 1 else 0
        size = max(120, min(size, total - 200))
        others = sum(v for i, v in enumerate(sizes) if i not in (index, main))
        sizes[index] = size
        sizes[main] = max(0, total - size - others)
        split.setSizes(sizes)

    def _remember_sizes(self) -> None:
        if self.rail_frame.isVisible() and self.hsplit.sizes()[1] > 0:
            self._rail_width = self.hsplit.sizes()[1]
        current = self.chat_split.sizes()[1] if self.drawer.isVisible() else 0
        if current > 0 and (self._drawer_width_chosen or abs(current - self._drawer_open_width) > 2):
            # A width the user chose is remembered; the computed first-open size is not.
            self._drawer_width_chosen = True
            self._drawer_width = current
        if self.bottom.isVisible() and self.vsplit.sizes()[1] > 0:
            self._bottom_height = self.vsplit.sizes()[1]

    # ================================================================================== theme
    def _apply_theme_setting(self) -> None:
        mode = str(self.settings.value(THEME_KEY, "system") or "system")
        if mode != theme.scheme_override():
            self.set_theme(mode)

    def set_theme(self, mode: str) -> None:
        """Settings → Theme: system / light / dark, applied live to the whole app."""
        scheme = theme.set_scheme_override(mode)
        app = QApplication.instance()
        if app is not None:
            from scigent.platforms.qt.app import apply_color_scheme

            apply_color_scheme(app, scheme)  # idempotent; covers platforms that ignore the hint
        if hasattr(self, "rail"):
            self._on_color_scheme()

    # ================================================================================== layout
    def apply_default_layout(self) -> None:
        """The minimal default (also "Reset Layout"): rail + chat + composer; both drawers hidden.

        The Ledger pane is not part of this: it opens per session (:meth:`_open_ledger_by_default`).
        """
        if self.isFullScreen():
            self.showNormal()
        self._rail_width = DEFAULT_RAIL_WIDTH
        self._drawer_width = DEFAULT_DRAWER_WIDTH
        self._drawer_width_chosen = False
        self._bottom_height = DEFAULT_BOTTOM_HEIGHT
        self.drawer.set_current(DEFAULT_DRAWER_TAB if DEFAULT_DRAWER_TAB in self.drawer.pages else "")
        self.bottom.set_tab("usage")
        self.rail_frame.setVisible(True)
        self.rail_stub.hide()
        self.drawer.setVisible(False)
        self.drawer_stub.setVisible(True)
        self.bottom.setVisible(False)
        self.rail_toggle.setChecked(True)
        self.act_toggle_bottom.setChecked(False)
        self._sync_drawer_actions()
        width = max(self.width(), 900)
        self.hsplit.setSizes([0, DEFAULT_RAIL_WIDTH, width - DEFAULT_RAIL_WIDTH])

    def _refocus_if_hidden(self, fw: QWidget | None) -> None:
        """Hiding a pane that held keyboard focus would leave Qt to pick an arbitrary widget: send the
        keyboard to the composer instead (``fw`` = the focus widget from before the hide)."""
        if fw is not None and self.isAncestorOf(fw) and not fw.isVisibleTo(self):
            self.focus_composer()

    def reset_layout(self) -> None:
        fw = QApplication.focusWidget()  # e.g. Settings > Reset layout, in the drawer it is about to hide
        self.apply_default_layout()
        self._refocus_if_hidden(fw)
        self.set_ledger_pane_open(True)  # the default includes the Ledger pane
        if self.hub.active_session_id:
            self._open_ledger_by_default()
        self.layoutReset.emit()
        self.show_status("Layout reset", 3000)

    def _setting(self, key: str, default: Any = None) -> Any:
        return self.settings.value(f"{SETTINGS_PREFIX}/{key}", default)

    def _shell(self, key: str, default: Any = None) -> Any:
        return self.settings.value(f"{SHELL_PREFIX}/{key}", default)

    def save_layout(self) -> None:
        self._remember_sizes()
        s = self.settings
        s.setValue(f"{SETTINGS_PREFIX}/geometry", self.saveGeometry())
        s.setValue(f"{SETTINGS_PREFIX}/layoutVersion", LAYOUT_VERSION)
        s.remove(f"{SETTINGS_PREFIX}/state")  # the v1 dock state is meaningless now
        s.setValue(f"{SETTINGS_PREFIX}/lastSession", self.hub.active_session_id)
        s.setValue(f"{SHELL_PREFIX}/railVisible", self.rail_visible())
        s.setValue(f"{SHELL_PREFIX}/railWidth", int(self._rail_width))
        s.setValue(f"{SHELL_PREFIX}/drawerTab", self.drawer.current_tab_id())
        s.setValue(f"{SHELL_PREFIX}/drawerWidth", int(self._drawer_width))
        s.setValue(f"{SHELL_PREFIX}/bottomTab", self.bottom.tab_id())
        s.setValue(f"{SHELL_PREFIX}/bottomHeight", int(self._bottom_height))
        s.sync()

    def _keep_title_bar_on_screen(self) -> None:
        """A restored normal (not maximised) window whose title bar would be off every screen moves
        down/inside the nearest screen's available area, so its native buttons stay reachable."""
        if self.isMaximized() or self.isFullScreen():
            return
        frame = self.frameGeometry()
        screen = QGuiApplication.screenAt(frame.center()) or self.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        x = min(max(frame.x(), area.left()), max(area.left(), area.right() - frame.width() + 1))
        y = min(max(frame.y(), area.top()), max(area.top(), area.bottom() - 40))
        if (x, y) != (frame.x(), frame.y()):
            self.move(x, y)

    def restore_layout(self) -> bool:
        """Restore what :meth:`save_layout` stored: the geometry only from this :data:`LAYOUT_VERSION`, the
        ``shell/`` preferences (rail, drawers) from any version since :data:`MIN_SHELL_LAYOUT_VERSION`.
        True when the saved layout is the current version (everything was restored)."""
        try:
            version = int(self._setting("layoutVersion", 0) or 0)
        except (TypeError, ValueError):
            version = 0
        geometry = self._setting("geometry")
        # Geometry saved by another layout version (e.g. the retired frameless title bar, v4) does not
        # fit the native frame: it put the title bar off-screen. Only same-version geometry is restored.
        if (
            version == LAYOUT_VERSION
            and isinstance(geometry, QByteArray | bytes)
            and geometry
            and self.restoreGeometry(QByteArray(geometry))
        ):
            if self.isFullScreen() or self.windowState() & Qt.WindowState.WindowFullScreen:
                # never come back in full screen: it hides the title bar; F11 enters it on purpose
                self.setWindowState(
                    self.windowState() & ~Qt.WindowState.WindowFullScreen | Qt.WindowState.WindowMaximized
                )
            self._keep_title_bar_on_screen()
        else:
            self._default_geometry()
        if not MIN_SHELL_LAYOUT_VERSION <= version <= LAYOUT_VERSION:
            return False  # nothing saved, a v1 dock layout, or one from a newer build

        def _int(key: str, default: int, lo: int, hi: int) -> int:
            try:
                return max(lo, min(hi, int(self._shell(key, default))))
            except (TypeError, ValueError):
                return default

        self._rail_width = _int("railWidth", DEFAULT_RAIL_WIDTH, 160, 600)
        self._drawer_width = _int("drawerWidth", DEFAULT_DRAWER_WIDTH, 240, 1400)
        self._drawer_width_chosen = self._drawer_width != DEFAULT_DRAWER_WIDTH
        self._bottom_height = _int("bottomHeight", DEFAULT_BOTTOM_HEIGHT, 120, 900)
        tab = str(self._shell("drawerTab", "") or "")
        if tab in self.drawer.pages:
            self.drawer.set_current(tab)
        self.bottom.set_tab(str(self._shell("bottomTab", "usage") or "usage"))
        rail = self._shell("railVisible", True)
        self.set_rail_visible(str(rail).lower() not in ("false", "0"))
        self.drawer_stub.setVisible(self.drawer.isHidden())
        self._sync_drawer_actions()
        return version == LAYOUT_VERSION

    def _default_geometry(self) -> None:
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            self.resize(1400, 900)
            return
        avail = screen.availableGeometry()
        w, h = min(1440, int(avail.width() * 0.9)), min(920, int(avail.height() * 0.9))
        self.resize(w, h)
        self.move(avail.center().x() - w // 2, avail.center().y() - h // 2)

    # ================================================================================ chat-pane tabs
    def open_item(
        self,
        session_id: str,
        kind: str,
        key: str,
        title: str = "",
        factory: Callable[[], QWidget | None] | None = None,
    ) -> QWidget | None:
        """THE way an item opens (the hub's item opener): a tab of the chat pane in ``session_id``'s tab
        set (default: the active session), focused if already open."""
        return self.center.open(session_id or self.hub.active_session_id, kind, key, title, factory)

    def _on_open_file(self, session_id: str, path: str) -> None:
        """A workspace file was opened (Files, Artifacts, a chat link, "Show in workspace"): a ``file`` tab
        of the active session (a file of another session — a child's figure — keeps its own session)."""
        from scigent.platforms.qt.workspace.viewer import file_key, file_title

        owner = self.hub.active_session_id or session_id
        if owner and path.strip().strip("/"):
            key = file_key(owner, session_id or owner, path)
            self.open_item(owner, "file", key, file_title(key))

    def _on_open_child(self, child_id: str) -> None:
        """A subagent was opened (graph / list / a delegation card): its transcript as a ``subagent`` tab."""
        model = getattr(self.panels.get("subagents"), "model", None)
        child = model.child(child_id) if model is not None and hasattr(model, "child") else None
        self.open_item(self.hub.active_session_id, "subagent", child_id, getattr(child, "title", "") or "")

    def close_tab_or_window(self) -> None:
        """Ctrl+W: close the current chat-pane tab; on the Chat tab (or with no tabs) close the window."""
        if not self.center.close_current():
            self.close()

    def _prune_center_tabs(self) -> None:
        """Drop restored tab sets of sessions that no longer exist (one async session listing)."""

        def known(sessions: list[SessionSummary]) -> None:
            if sessions:
                self.center.prune(s.id for s in sessions)

        run_async(
            lambda: self.core.list_sessions(include_archived=True, limit=1000),
            on_result=known,
            on_error=lambda _e: None,
            context=self,
        )

    # ================================================================================ commands
    def new_session(self) -> None:
        self.show_status("Creating session…", 0)
        runtime = default_runtime(self.settings)  # Settings → default model / effort
        run_async(
            lambda: self.core.create_session(runtime=runtime),
            on_result=self._on_session_created,
            on_error=self._show_error,
            context=self,
        )

    def new_project(self) -> None:
        """Session > New Project…: the rail's name prompt (the rail owns project CRUD)."""
        if not self.rail_visible():
            self.set_rail_visible(True)
        self.rail.prompt_new_project()

    def find_session(self) -> None:
        """Session > Find Session… (Ctrl+K): show the rail if collapsed, then its find bar."""
        if not self.rail_visible():
            self.set_rail_visible(True)
        self.rail.open_find()

    def _on_session_created(self, summary: SessionSummary) -> None:
        self.show_status("")
        self.rail.model.upsert(summary)
        self.show_session(summary.id)
        self._open_ledger_by_default(new_session=True)
        self.focus_composer()

    def show_session(self, session_id: str) -> None:
        if not session_id:
            return
        self.rail.select_session(session_id)  # emits sessionActivated when the selection moves
        self.hub.set_active_session(session_id)  # no-op if already active; covers rows the rail hides

    def archive_active_session(self) -> None:
        sid = self.hub.active_session_id
        if not sid:
            return
        s = self.rail.model.summary(sid)
        self.rail.archive_session(sid, not (s and s.archived))

    def export_share_for(self, session_id: str) -> None:
        """Session → Export Share…: the shared handler (``share_export.export_share_for``)."""
        export_share_for(self.core, session_id, self)

    def focus_composer(self) -> None:
        if self.isMinimized():
            self.showNormal()
        self.chat.focus_composer()

    def stop_turn(self) -> None:
        sid = self.hub.active_session_id
        if not sid or not self.rail.model.is_running(sid):
            return
        self.show_status("Stopping…", 3000)
        run_async(self.core.interrupt, sid, on_error=self._show_error, context=self)

    def toggle_full_screen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def bring_to_front(self) -> None:
        """Called when a second launch asks this instance to show itself."""
        if self.isMinimized():
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()
        QApplication.alert(self, 0)

    def _with_active(self, fn: Callable[[str], Any]) -> None:
        if self.hub.active_session_id:
            fn(self.hub.active_session_id)

    def show_about(self) -> QMessageBox:
        status = self.core_status.message if self.core_status else ""
        return branding.about_dialog(self, status)

    def shortcut_rows(self) -> list[tuple[str, str]]:
        """Help > Keyboard Shortcuts: (label, keys) for every window action with a shortcut, plus
        :data:`EXTRA_SHORTCUT_ROWS`."""
        rows: list[tuple[str, str]] = []
        for action in (
            self.act_new,
            self.act_next,
            self.act_prev,
            self.act_find,
            self.act_rename,
            self.act_focus_composer,
            self.act_stop,
            self.rail_toggle,
            self.act_toggle_drawer,
            *self.drawer_actions.values(),
            self.act_toggle_bottom,
            self.act_settings,
            self.act_full_screen,
            self.act_minimize,
            self.act_menu,
            self.act_next_tab,
            self.act_prev_tab,
            self.act_close,
            self.act_quit,
        ):
            keys = listed_keys(action.shortcuts())
            if keys:
                label = action_label(action)  # mnemonics stripped; "&&" is a literal ampersand
                if action is self.act_menu:
                    keys += ", Alt"  # pressed and released alone (_AltTapFilter)
                rows.append((label, keys))
        for label, strings in EXTRA_SHORTCUT_ROWS:
            rows.append((label, listed_keys([QKeySequence(k) for k in strings])))
        return rows

    def open_data_browser(self) -> QWidget:
        """Window menu > Stored Data: the non-modal data browser (raised when already open)."""
        from scigent.platforms.qt.data_browser import open_data_browser

        return open_data_browser(self.core, self)

    def show_shortcuts(self) -> QMessageBox:
        body = "".join(
            f"<tr><td>{html.escape(label)}</td><td>&nbsp;&nbsp;<b>{html.escape(keys)}</b></td></tr>"
            for label, keys in self.shortcut_rows()
        )
        box = QMessageBox(self)
        box.setObjectName("ShortcutsBox")
        box.setWindowTitle("Keyboard Shortcuts")
        box.setTextFormat(Qt.TextFormat.RichText)
        box.setText(f"<table>{body}</table>")
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.open()
        return box

    def _show_error(self, exc: BaseException) -> None:
        self.show_status(str(exc), 8000, level="error")
        logger.warning("core call failed: %s", exc)

    def show_status(
        self,
        text: str,
        timeout_ms: int = 4000,
        *,
        level: str = "info",
        toast: bool = False,
        title: str | None = None,
    ) -> None:
        """A transient message (the window has no status bar; NEVER calls ``statusBar()``, which would
        recreate it). Always recorded in :attr:`last_status_message`; a warning, an error or an explicit
        ``toast`` also shows as a chat toast (``title`` or a title for the level, then ``text``). Plain
        info is only logged: the chat status line already shows turn phases. ``timeout_ms`` is advisory
        (toasts keep their own lifetime); an empty ``text`` clears the message and never toasts."""
        self.last_status_message = text if title is None or not text else f"{title}: {text}"
        if not text:
            return
        if toast or level in ("warning", "error"):
            heading = title or {"error": "Something went wrong", "warning": "Attention"}.get(level, "Scigent")
            self.chat.show_message(heading, text, level if level in ("warning", "error") else "info")
        else:
            logger.debug("status (%d ms): %s", timeout_ms, text)

    # ================================================================================== state
    def session_title(self, session_id: str) -> str:
        return session_title(self.rail.model.summary(session_id)) or session_id

    def running_session_ids(self) -> list[str]:
        ids = {sid for sid, st in self._turn_state.items() if st in _RUNNING}
        ids.update(self.rail.model.running_ids())
        return sorted(ids)

    def running_children(self) -> list[str]:
        return sorted(self._running_children)

    def _on_active_session(self, session_id: str) -> None:
        if session_id:
            self.rail.mark_unread(session_id, False)
            self.settings.setValue(f"{SETTINGS_PREFIX}/lastSession", session_id)
            self._open_ledger_by_default()
            # the chat view (connected to the hub before this window) focused its composer for the new
            # session: ring it, also while the window is not focused, so the ring is right once it is
            self._activate_composer_pane()
        self.setWindowTitle(self.session_title(session_id) if session_id else "")
        self._update_session_actions()

    def _on_session_upserted(self, summary: SessionSummary) -> None:
        if summary.id == self.hub.active_session_id:
            self.setWindowTitle(session_title(summary))
        self._update_session_actions()

    def _on_turn_state(self, status: TurnStatus) -> None:
        prev = self._turn_state.get(status.session_id)
        self._turn_state[status.session_id] = status.state
        finished = prev in _RUNNING and status.state not in _RUNNING
        if finished and (status.session_id != self.hub.active_session_id or not self.isActiveWindow()):
            self.rail.mark_unread(status.session_id, True)
        if status.session_id == self.hub.active_session_id and status.phase and status.state in _RUNNING:
            self.show_status(status.phase, 4000)
        self._update_session_actions()

    def _on_child(self, _parent_id: str, child: ChildSummary) -> None:
        if child.status in TERMINAL_CHILD_STATUSES:
            self._running_children.pop(child.id, None)
        else:
            self._running_children[child.id] = child.root_id

    def _update_session_actions(self) -> None:
        sid = self.hub.active_session_id
        has = bool(sid)
        s = self.rail.model.summary(sid) if has else None
        self.act_rename.setEnabled(has)
        self.act_archive.setEnabled(has)
        self.act_export_share.setEnabled(has)
        self.act_archive.setText("Un&archive Session" if s is not None and s.archived else "&Archive Session")
        self.act_stop.setEnabled(has and self.rail.model.is_running(sid))
        move_menu = getattr(self, "move_menu", None)
        if move_menu is not None:
            move_menu.menuAction().setEnabled(has)
        # the real core mints the user (and so can store projects) with the first session
        has_sessions = bool(self.rail.model.summaries())
        self.act_new_project.setEnabled(has_sessions)
        self.act_new_project.setToolTip(
            "" if has_sessions else "Start a session first, then group sessions into projects"
        )

    def _populate_move_menu(self) -> None:
        """Session > Move to Project for the active session (rebuilt each time it opens)."""
        sid = self.hub.active_session_id
        if sid:
            self.rail.populate_move_menu(sid, self.move_menu)
        else:
            self.move_menu.clear()

    def _on_core_status(self, status: CoreStatus) -> None:
        """Core health: a degraded / error state shows ONE toast per distinct message (Help > About shows
        the current status); recovering clears the de-duplication."""
        self.core_status = status
        if status.state in ("degraded", "error") and status.message:
            key = (status.state, status.message)
            if key != self._last_core_alert:
                self._last_core_alert = key
                level = "error" if status.state == "error" else "warning"
                title = "Core error" if status.state == "error" else "Core degraded"
                self.show_status(status.message, 15_000, level=level, title=title)
        elif status.state == "ready":
            self._last_core_alert = None

    def _on_color_scheme(self, *_: Any) -> None:
        self._apply_surfaces()  # explicit fills keep their old colour otherwise
        self._refresh_stub_chrome()
        if self.menu_popover is not None:
            self.menu_popover.retint()
        self.rail.view.viewport().update()
        if self.delegation_status is not None:
            self.delegation_status.update()

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            sid = self.hub.active_session_id
            if sid:
                self.rail.mark_unread(sid, False)
        elif event.type() == QEvent.Type.WindowStateChange:
            self.act_full_screen.setText("Exit &Full Screen" if self.isFullScreen() else "Enter &Full Screen")
        elif event.type() == QEvent.Type.ApplicationPaletteChange and hasattr(self, "expand_rail_button"):
            self._refresh_stub_chrome()  # the chevrons are re-tinted
        super().changeEvent(event)

    # ================================================================================== close
    def confirm_quit(self) -> None:
        """Quit without the running-work prompt (OS session end, signals, ``--stop``, smoke runs)."""
        self._close_confirmed = True
        if self.close_prompt is not None:
            self.close_prompt.reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        running = self.running_session_ids()
        # Subagents outlive their host's turn (the host goes idle while its children keep working), so
        # they count on their own. The rail's status also covers hosts whose tree was never opened:
        # the core's session list reports a delegating host as running.
        if (running or self._running_children) and not self._close_confirmed:
            event.ignore()
            self._prompt_close(running)
            return
        self._persist_on_close()
        self.notifier.hide_tray()
        event.accept()

    def _prompt_close(self, running: list[str]) -> None:
        if self.close_prompt is not None:
            self.close_prompt.raise_()
            return
        n, kids = len(running), len(self._running_children)
        box = QMessageBox(self)
        box.setObjectName("ConfirmQuitBox")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Quit Scigent?")
        parts = []
        if n:
            parts.append(f"{n} session{'s are' if n != 1 else ' is'} still running")
        if kids:
            parts.append(f"{kids} subagent{'s are' if kids != 1 else ' is'} still running")
        box.setText("; ".join(parts).capitalize() + ".")
        box.setInformativeText("Quitting stops them. Everything recorded so far is kept.")
        quit_button = box.addButton("Quit", QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel)

        def done(_result: int) -> None:
            self.close_prompt = None
            if box.clickedButton() is quit_button:
                self._close_confirmed = True
                self.close()

        box.finished.connect(done)
        self.close_prompt = box
        box.open()  # window-modal, non-blocking

    def _persist_on_close(self) -> None:
        if self._saved_on_close:
            return
        self._saved_on_close = True
        try:
            self.save_layout()
        except RuntimeError:  # pragma: no cover - window already torn down
            pass

    def _on_about_to_quit(self) -> None:
        try:
            if self.isVisible():
                self._persist_on_close()
        except RuntimeError:  # pragma: no cover - C++ object already deleted
            pass

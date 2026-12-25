"""Tabs of the chat pane: the session's Chat plus the items opened from it (user decision 2026-12-23).

Opening a subagent transcript, a workspace file (Files, Artifacts, a link in the chat) or a ledger node
used to squeeze it into a drawer. It now opens as a TAB of the chat pane, one tab set per session:

* The first tab is the session's **Chat**: pinned, never closable. Opened items follow it. While only the
  chat is open there is NO tab bar; the bar appears with the first extra tab and goes again with the last.
* Opening an item that is already open focuses its tab (identity = ``kind`` + ``key``). A new tab opens
  right after the current one and becomes current.
* A tab closes from its close button, a middle-click, or :meth:`CenterTabs.close_current` (Ctrl+W, wired by
  the main window, which keeps Ctrl+W = close window while the Chat tab is current). :meth:`CenterTabs.cycle`
  is Ctrl+Tab / Ctrl+Shift+Tab.
* Switching sessions swaps in that session's tab set and current tab. Each session's open tabs and current
  tab persist in ``QSettings`` (:data:`STATE_KEY`, JSON) — bounded to the :data:`MAX_SESSIONS` most recently
  used sessions and :data:`MAX_TABS` tabs each. Restoring is lazy: a restored tab is only a title until it
  is first shown, and a restored item that no longer exists (its viewer emits ``itemMissing``) is dropped
  silently.

A viewer is built either by the caller's ``factory`` or, for hub-routed opens and restored tabs, from its
registered :class:`~scigent.platforms.qt.panels.ItemKind`. The chat view itself is one widget that follows
the active session; it is page 0 of the stack for every session.

Look (calm at rest): a slim borderless tab row on the pane's own fill, the drawer tabs' rounded accent
tint on the current tab (``theme.make_accent_tab_bar``), titles elided to :func:`max_title_width` with the
full title in the tooltip, the kind's ``chrome`` glyph, and a small ``close`` glyph button per closable tab.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from PySide6.QtCore import QEvent, QObject, QSettings, QSize, Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QStackedWidget, QTabBar, QToolButton, QVBoxLayout, QWidget

from scigent.platforms.qt import chrome, panes
from scigent.platforms.qt import panels as panel_registry
from scigent.platforms.qt.contracts import CoreFacade
from scigent.platforms.qt.events import EventHub
from scigent.platforms.qt.rendering import theme

logger = logging.getLogger(__name__)

#: ``QSettings`` key of the persisted tab sets (a JSON document, see :meth:`CenterTabs.state`).
STATE_KEY = "shell/centerTabs"
#: Persisted tab sets: only the most recently used sessions are kept.
MAX_SESSIONS = 24
#: Persisted tabs per session (the opened items after Chat).
MAX_TABS = 12
CHAT_TITLE = "Chat"
#: ``(kind, key)`` of the Chat tab as :meth:`CenterTabs.current` reports it.
CHAT = ("chat", "")

ViewFactory = Callable[[], "QWidget | None"]


def max_title_width() -> int:
    """Widest tab title in px before it is elided (a quarter of the capped chat column)."""
    return theme.SHAPE.chat_column // 4


@dataclass(eq=False)
class TabEntry:
    """One opened item of a session's tab set (the Chat tab is implicit)."""

    kind: str
    key: str
    title: str
    factory: ViewFactory | None = None
    widget: QWidget | None = None
    #: True for a tab rebuilt from the saved state and not yet shown: its viewer may find the item gone
    restored: bool = False
    extra: dict = field(default_factory=dict)

    @property
    def ident(self) -> tuple[str, str]:
        return (self.kind, self.key)


class CenterTabs(QWidget):
    """The chat pane's per-session tab set (see the module docstring)."""

    #: (kind, key) of the new current tab; ("chat", "") for the Chat tab
    currentChanged = Signal(str, str)
    #: the tab bar appeared (True) or went away (False)
    barVisibilityChanged = Signal(bool)

    def __init__(
        self,
        chat: QWidget,
        core: CoreFacade,
        hub: EventHub,
        parent: QWidget | None = None,
        *,
        settings: QSettings | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("CenterTabs")
        self.core, self.hub = core, hub
        self.chat = chat
        self.settings = settings
        self._sets: dict[str, list[TabEntry]] = {}
        #: session id -> the current tab's ident (missing / CHAT = the Chat tab)
        self._current: dict[str, tuple[str, str]] = {}
        #: session ids, most recently shown last (bounds what is persisted)
        self._mru: list[str] = []
        self._session = ""
        self._syncing = False
        #: writes to ``settings`` start once the saved state was read (:meth:`load_settings`) or the first
        #: item opens, so a fresh instance never overwrites a saved state it has not read yet
        self._persisting = False

        shape = theme.SHAPE
        self.bar = theme.make_accent_tab_bar(self)
        self.bar.setObjectName("CenterTabBar")
        self.bar.setExpanding(False)
        self.bar.setMovable(False)
        self.bar.setUsesScrollButtons(True)
        self.bar.setElideMode(Qt.TextElideMode.ElideNone)  # titles are elided by us (max_title_width)
        self.bar.setDocumentMode(True)
        self.bar.setIconSize(QSize(shape.glyph - shape.space_xs, shape.glyph - shape.space_xs))
        self.bar.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.bar.setAccessibleName("Open items")
        self.bar.currentChanged.connect(self._on_bar_current)
        self.bar.installEventFilter(self)  # middle-click closes
        self.bar_row = QWidget(self)
        self.bar_row.setObjectName("CenterTabRow")
        row = QHBoxLayout(self.bar_row)
        row.setContentsMargins(shape.space_sm, shape.space_xs, shape.space_sm, 0)
        row.setSpacing(0)
        row.addWidget(self.bar, 0)
        row.addStretch(1)
        self.bar_row.hide()

        self.stack = QStackedWidget(self)
        self.stack.setObjectName("CenterTabStack")
        self.stack.addWidget(chat)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.bar_row)
        layout.addWidget(self.stack, 1)
        self.setFocusProxy(chat)

        hub.activeSessionChanged.connect(self.set_session)
        if hub.active_session_id:
            self.set_session(hub.active_session_id)

    # ================================================================================ queries
    @property
    def session_id(self) -> str:
        return self._session

    def entries(self, session_id: str | None = None) -> list[TabEntry]:
        """The opened items of ``session_id`` (default: the shown session), in tab order."""
        return list(self._sets.get(self._session if session_id is None else session_id, ()))

    def current(self) -> tuple[str, str]:
        """``(kind, key)`` of the shown session's current tab; :data:`CHAT` for the Chat tab."""
        return self._current.get(self._session, CHAT)

    def chat_is_current(self) -> bool:
        return self.current() == CHAT

    def current_widget(self) -> QWidget:
        return self.stack.currentWidget()

    def widget_for(self, kind: str, key: str, session_id: str | None = None) -> QWidget | None:
        entry = self._find(self._session if session_id is None else session_id, kind, key)
        return entry.widget if entry is not None else None

    def bar_visible(self) -> bool:
        return not self.bar_row.isHidden()

    # ================================================================================ commands
    def open(
        self,
        session_id: str | None,
        kind: str,
        key: str,
        title: str = "",
        factory: ViewFactory | None = None,
    ) -> QWidget | None:
        """Open (or focus) item ``kind``/``key`` in ``session_id``'s tab set (default: the shown session).

        ``factory`` builds the viewer; without one the registered :class:`ItemKind` does. Returns the
        viewer, or None when it could not be built (nothing is left open then). Opening into a session
        that is not shown adds the tab there and makes it that session's current tab.
        """
        sid = session_id or self._session
        if not sid or not kind or not key:
            return None
        self._persisting = True
        entry = self._find(sid, kind, key)
        if entry is None:
            spec = panel_registry.item_kind(kind)
            if not title:
                title = spec.title(key) if spec is not None else key
            entry = TabEntry(kind, key, title, factory)
            tabs = self._sets.setdefault(sid, [])
            cur = self._index_of(sid, self._current.get(sid, CHAT))  # -1 = the Chat tab
            tabs.insert(cur + 1, entry)
        elif factory is not None and entry.widget is None:
            entry.factory, entry.restored = factory, False
        if title and entry.title != title and entry.widget is None:
            entry.title = title
        self._current[sid] = entry.ident
        if sid != self._session:
            self._persist()
            return None
        widget = self._materialize(sid, entry)
        if widget is None:
            return None
        self._sync()
        return widget

    def close_item(self, kind: str, key: str, session_id: str | None = None) -> bool:
        """Close one item's tab; the tab to its left (or Chat) becomes current if it was current."""
        sid = self._session if session_id is None else session_id
        entry = self._find(sid, kind, key)
        if entry is None:
            return False
        self._drop(sid, entry)
        return True

    def close_current(self) -> bool:
        """Close the current tab unless it is the Chat tab (Ctrl+W); True when a tab closed."""
        kind, key = self.current()
        if (kind, key) == CHAT:
            return False
        return self.close_item(kind, key)

    def close_all(self, session_id: str | None = None) -> None:
        sid = self._session if session_id is None else session_id
        for entry in list(self._sets.get(sid, ())):
            self._drop(sid, entry, sync=False)
        self._sync()

    def show_chat(self) -> None:
        """Make the Chat tab current (the composer lives there)."""
        if self._session and self.current() != CHAT:
            self._current[self._session] = CHAT
            self._sync()

    def set_current(self, kind: str, key: str) -> bool:
        if (kind, key) == CHAT:
            self.show_chat()
            return True
        entry = self._find(self._session, kind, key)
        if entry is None:
            return False
        self._current[self._session] = entry.ident
        if self._materialize(self._session, entry) is None:
            return False
        self._sync()
        return True

    def cycle(self, step: int) -> bool:
        """Ctrl+Tab (+1) / Ctrl+Shift+Tab (-1): the next / previous tab, wrapping; False with no extra tab."""
        tabs = self._sets.get(self._session, [])
        if not tabs:
            return False
        idents = [CHAT, *(e.ident for e in tabs)]
        i = idents.index(self.current()) if self.current() in idents else 0
        return self.set_current(*idents[(i + step) % len(idents)])

    def set_title(self, kind: str, key: str, title: str, session_id: str | None = None) -> None:
        entry = self._find(self._session if session_id is None else session_id, kind, key)
        if entry is not None and title and entry.title != title:
            entry.title = title
            if (session_id or self._session) == self._session:
                self._sync_bar()
            self._persist()

    def set_session(self, session_id: str) -> None:
        """Show ``session_id``'s tab set (hub.activeSessionChanged)."""
        self._session = session_id or ""
        if self._session:
            if self._session in self._mru:
                self._mru.remove(self._session)
            self._mru.append(self._session)
        cur = self.current()
        if cur != CHAT:
            entry = self._find(self._session, *cur)
            if entry is None or self._materialize(self._session, entry) is None:
                self._current[self._session] = CHAT
        self._sync()

    def prune(self, known_sessions: Iterable[str]) -> None:
        """Forget the tab sets of sessions that no longer exist (``known_sessions`` = every live id)."""
        known = set(known_sessions)
        for sid in [s for s in self._sets if s not in known and s != self._session]:
            for entry in self._sets.pop(sid):
                self._dispose(entry)
            self._current.pop(sid, None)
        self._mru = [s for s in self._mru if s in known or s == self._session]
        self._persist()

    # ================================================================================ persistence
    def state(self) -> dict:
        """The persisted form: ``{"sessions": {sid: {"tabs": [[kind, key, title], ...], "current": [kind,
        key] | null}}, "order": [sid, ...]}`` for the :data:`MAX_SESSIONS` most recently used sessions."""
        order = [s for s in self._mru if self._sets.get(s)]
        order += [s for s in self._sets if self._sets[s] and s not in order]
        order = order[-MAX_SESSIONS:]
        sessions = {}
        for sid in order:
            tabs = self._sets[sid][:MAX_TABS]
            cur = self._current.get(sid, CHAT)
            sessions[sid] = {
                "tabs": [[e.kind, e.key, e.title] for e in tabs],
                "current": list(cur) if cur != CHAT and any(e.ident == cur for e in tabs) else None,
            }
        return {"sessions": sessions, "order": order}

    def restore(self, data: object) -> int:
        """Rebuild tab sets from :meth:`state` output (lazily: no viewer is built here). Returns how many
        tabs were restored; malformed parts are skipped."""
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                return 0
        if not isinstance(data, dict):
            return 0
        sessions = data.get("sessions")
        if not isinstance(sessions, dict):
            return 0
        count = 0
        for sid, saved in list(sessions.items())[-MAX_SESSIONS:]:
            if not isinstance(sid, str) or not sid or not isinstance(saved, dict) or sid in self._sets:
                continue
            tabs: list[TabEntry] = []
            for row in (saved.get("tabs") or [])[:MAX_TABS]:
                if not (isinstance(row, list) and len(row) == 3 and all(isinstance(v, str) for v in row)):
                    continue
                kind, key, title = row
                if (
                    kind
                    and key
                    and panel_registry.item_kind(kind) is not None
                    and (kind, key) not in {t.ident for t in tabs}
                ):
                    tabs.append(TabEntry(kind, key, title or key, restored=True))
            if not tabs:
                continue
            self._sets[sid] = tabs
            cur = saved.get("current")
            if isinstance(cur, list) and len(cur) == 2 and any(t.ident == tuple(cur) for t in tabs):
                self._current[sid] = (str(cur[0]), str(cur[1]))
            count += len(tabs)
        order = data.get("order")
        if isinstance(order, list):
            self._mru = [s for s in order if isinstance(s, str) and s in self._sets] + [
                s for s in self._mru if s not in order
            ]
        if self._session in self._sets:
            self.set_session(self._session)
        return count

    def load_settings(self) -> int:
        """Restore the tab sets saved in ``settings`` (lazily); from now on every change is saved."""
        if self.settings is None:
            return 0
        count = self.restore(self.settings.value(STATE_KEY, ""))
        self._persisting = True
        return count

    def _persist(self) -> None:
        if self.settings is not None and self._persisting:
            self.settings.setValue(STATE_KEY, json.dumps(self.state(), separators=(",", ":")))

    # ================================================================================ internals
    def _find(self, sid: str, kind: str, key: str) -> TabEntry | None:
        return next((e for e in self._sets.get(sid, ()) if e.kind == kind and e.key == key), None)

    def _index_of(self, sid: str, ident: tuple[str, str]) -> int:
        return next((i for i, e in enumerate(self._sets.get(sid, ())) if e.ident == ident), -1)

    def _materialize(self, sid: str, entry: TabEntry) -> QWidget | None:
        """The entry's viewer, building it on first show; a viewer that cannot be built drops the tab."""
        if entry.widget is not None:
            return entry.widget
        widget: QWidget | None = None
        try:
            if entry.factory is not None:
                widget = entry.factory()
            else:
                spec = panel_registry.item_kind(entry.kind)
                widget = spec.build(self.core, self.hub, sid, entry.key) if spec is not None else None
        except Exception:  # noqa: BLE001 - one broken viewer must not take the pane down
            logger.exception("could not open %s %s", entry.kind, entry.key)
            widget = None
        entry.factory = None
        if widget is None:
            self._drop(sid, entry, sync=sid == self._session)
            return None
        entry.widget = widget
        widget.setProperty("centerTabKind", entry.kind)
        panes.flatten_scroll_areas(widget)  # the viewer sits on the chat pane's fill: no square frames
        self.stack.addWidget(widget)
        title_changed = getattr(widget, "titleChanged", None)
        if title_changed is not None:
            title_changed.connect(lambda t, s=sid, e=entry: self.set_title(e.kind, e.key, t, s))
        missing = getattr(widget, "itemMissing", None)
        if entry.restored and missing is not None:
            missing.connect(lambda s=sid, e=entry: self._on_missing(s, e))
        return widget

    def _on_missing(self, sid: str, entry: TabEntry) -> None:
        if entry.restored and entry in self._sets.get(sid, ()):
            logger.info("restored %s %s no longer exists; dropping its tab", entry.kind, entry.key)
            self._drop(sid, entry)

    def _drop(self, sid: str, entry: TabEntry, *, sync: bool = True) -> None:
        tabs = self._sets.get(sid, [])
        if entry not in tabs:
            return
        i = tabs.index(entry)
        if self._current.get(sid, CHAT) == entry.ident:
            # the tab to its left becomes current (Chat for the first one)
            self._current[sid] = tabs[i - 1].ident if i > 0 else CHAT
        tabs.remove(entry)
        if not tabs:
            self._sets.pop(sid, None)
            self._current.pop(sid, None)
        self._dispose(entry)
        if sync and sid == self._session:
            cur = self.current()
            if cur != CHAT:
                nxt = self._find(sid, *cur)
                if nxt is None or self._materialize(sid, nxt) is None:
                    self._current[sid] = CHAT
            self._sync()
        else:
            self._persist()

    def _dispose(self, entry: TabEntry) -> None:
        w, entry.widget = entry.widget, None
        if w is not None:
            self.stack.removeWidget(w)
            w.deleteLater()

    def _sync(self) -> None:
        """Bar, stack and persisted state after any change to the shown session's tabs."""
        self._sync_bar()
        cur = self.current()
        entry = self._find(self._session, *cur) if cur != CHAT else None
        target = entry.widget if entry is not None and entry.widget is not None else self.chat
        fw = self.focusWidget()
        had_focus = fw is not None and self.stack.currentWidget().isAncestorOf(fw)
        if self.stack.currentWidget() is not target:
            self.stack.setCurrentWidget(target)
            if had_focus:
                target.setFocus(Qt.FocusReason.OtherFocusReason)
            self.currentChanged.emit(*cur)
        self._persist()

    def _sync_bar(self) -> None:
        tabs = self._sets.get(self._session, [])
        was_visible = self.bar_visible()
        self._syncing = True
        try:
            while self.bar.count():
                self.bar.removeTab(self.bar.count() - 1)
            if tabs:
                self.bar.addTab(CHAT_TITLE)
                self.bar.setTabToolTip(0, f"{CHAT_TITLE} — this session's conversation")
                self.bar.setTabButton(0, QTabBar.ButtonPosition.RightSide, None)
                self.bar.setTabButton(0, QTabBar.ButtonPosition.LeftSide, None)
                for entry in tabs:
                    self._add_bar_tab(entry)
                cur = self.current()
                idx = 0 if cur == CHAT else 1 + self._index_of(self._session, cur)
                self.bar.setCurrentIndex(max(0, idx))
        finally:
            self._syncing = False
        self.bar_row.setVisible(bool(tabs))
        if was_visible != bool(tabs):
            self.barVisibilityChanged.emit(bool(tabs))

    def _add_bar_tab(self, entry: TabEntry) -> None:
        spec = panel_registry.item_kind(entry.kind)
        fm = self.bar.fontMetrics()
        text = fm.elidedText(entry.title, Qt.TextElideMode.ElideRight, max_title_width())
        index = self.bar.addTab(text.replace("&", "&&"))
        label = spec.label if spec is not None else entry.kind
        self.bar.setTabToolTip(index, f"{entry.title}\n{label}")
        if spec is not None and spec.glyph:
            shape = theme.SHAPE
            self.bar.setTabIcon(index, chrome.glyph_icon(spec.glyph, role="muted", size=shape.glyph - shape.space_xs))
        close = QToolButton(self.bar)
        close.setObjectName("CenterTabClose")
        close.setAutoRaise(True)
        close.setAccessibleName(f"Close {entry.title}")
        close.setToolTip("Close (Ctrl+W)")
        style_tab_close(close)
        close.clicked.connect(lambda _c=False, e=entry, s=self._session: self._drop(s, e))
        self.bar.setTabButton(index, QTabBar.ButtonPosition.RightSide, close)

    def _on_bar_current(self, index: int) -> None:
        if self._syncing or index < 0:
            return
        tabs = self._sets.get(self._session, [])
        if index == 0:
            self.show_chat()
        elif index - 1 < len(tabs):
            self.set_current(*tabs[index - 1].ident)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        if (
            obj is self.bar
            and event.type() == QEvent.Type.MouseButtonRelease
            and event.button() == Qt.MouseButton.MiddleButton  # type: ignore[attr-defined]
        ):
            index = self.bar.tabAt(event.position().toPoint())  # type: ignore[attr-defined]
            tabs = self._sets.get(self._session, [])
            if 0 < index <= len(tabs):
                self._drop(self._session, tabs[index - 1])
                return True
        return super().eventFilter(obj, event)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt override
        if event.type() == QEvent.Type.ApplicationPaletteChange and hasattr(self, "bar"):
            self._sync_bar()  # glyph colours follow the scheme
        super().changeEvent(event)


def style_tab_close(button: QToolButton) -> None:
    """A tab's close button: the ``icon`` variant with a small ``close`` glyph (palette changes re-run it)."""
    shape = theme.SHAPE
    chrome.set_variant(button, "icon")
    size = shape.glyph - shape.space_xs
    button.setIcon(chrome.glyph_icon("close", role="muted", size=size))
    button.setIconSize(QSize(size, size))
    button.setFixedSize(shape.icon_body, shape.icon_body)
    button.setText("")


__all__ = ["CHAT", "MAX_SESSIONS", "MAX_TABS", "STATE_KEY", "CenterTabs", "TabEntry", "max_title_width"]

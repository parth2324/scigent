"""The chat pane's per-session tabs (``shell/center_tabs``): Chat pinned first, opened items after it."""

from __future__ import annotations

import json

from PySide6.QtCore import QSettings, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QTabBar, QWidget

from scigent.platforms.qt import panels
from scigent.platforms.qt.panels import ItemKind
from scigent.platforms.qt.shell import center_tabs as ct
from scigent.platforms.qt.shell.center_tabs import CHAT, STATE_KEY, CenterTabs


class _Viewer(QLabel):
    itemMissing = Signal()
    titleChanged = Signal(str)

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


BUILT: list[tuple[str, str]] = []


def _build(_core, _hub, owner: str, key: str) -> QWidget | None:
    BUILT.append((owner, key))
    return None if key.startswith("broken") else _Viewer(key)


panels.register_item_kind(ItemKind("probe", "Probe item", "open", _build, lambda k: f"T:{k}"))


def _tabs(qtbot, fake_core, hub, settings: QSettings | None = None) -> CenterTabs:
    BUILT.clear()
    hub.set_active_session("sess_a")
    tabs = CenterTabs(QLabel("chat"), fake_core, hub, settings=settings)
    qtbot.addWidget(tabs)
    tabs.resize(700, 400)
    tabs.show()
    return tabs


def _keys(tabs: CenterTabs, sid: str | None = None) -> list[str]:
    return [e.key for e in tabs.entries(sid)]


def test_chat_only_has_no_tab_bar_and_the_bar_comes_and_goes(qtbot, fake_core, hub) -> None:
    tabs = _tabs(qtbot, fake_core, hub)
    assert not tabs.bar_visible() and tabs.current() == CHAT and tabs.current_widget() is tabs.chat
    view = tabs.open(None, "probe", "one")
    assert isinstance(view, _Viewer) and tabs.bar_visible() and tabs.current_widget() is view
    assert tabs.bar.count() == 2 and tabs.bar.tabText(0) == "Chat" and tabs.bar.tabText(1) == "T:one"
    # Chat is pinned: no close button; an item tab has one
    assert tabs.bar.tabButton(0, QTabBar.ButtonPosition.RightSide) is None
    assert tabs.bar.tabButton(1, QTabBar.ButtonPosition.RightSide) is not None
    assert not tabs.bar.tabIcon(1).isNull()  # the kind's chrome glyph
    assert tabs.close_current() and not tabs.bar_visible() and tabs.current_widget() is tabs.chat
    assert not tabs.close_current()  # on the Chat tab nothing closes (the window keeps Ctrl+W)


def test_open_focuses_existing_and_inserts_after_the_current_tab(qtbot, fake_core, hub) -> None:
    tabs = _tabs(qtbot, fake_core, hub)
    a = tabs.open(None, "probe", "a")
    tabs.open(None, "probe", "b")
    assert _keys(tabs) == ["a", "b"]
    assert tabs.open(None, "probe", "a") is a and tabs.current() == ("probe", "a")  # focused, not reopened
    tabs.open(None, "probe", "c")  # right after the current one (a)
    assert _keys(tabs) == ["a", "c", "b"] and tabs.current() == ("probe", "c")
    tabs.show_chat()
    tabs.open(None, "probe", "d")  # from Chat: right after Chat
    assert _keys(tabs) == ["d", "a", "c", "b"]
    assert BUILT.count(("sess_a", "a")) == 1


def test_close_paths_and_cycling(qtbot, fake_core, hub) -> None:
    tabs = _tabs(qtbot, fake_core, hub)
    for k in ("a", "b", "c"):
        tabs.open(None, "probe", k)
    # closing the current tab makes the one to its left current
    assert tabs.close_current() and tabs.current() == ("probe", "b")
    assert tabs.cycle(1) and tabs.current() == CHAT  # wraps through Chat
    assert tabs.cycle(1) and tabs.current() == ("probe", "a")
    assert tabs.cycle(-1) and tabs.current() == CHAT
    # middle-click closes that tab (never Chat)
    QTest.mouseClick(tabs.bar, Qt.MouseButton.MiddleButton, pos=tabs.bar.tabRect(0).center())
    assert _keys(tabs) == ["a", "b"]
    QTest.mouseClick(tabs.bar, Qt.MouseButton.MiddleButton, pos=tabs.bar.tabRect(1).center())
    assert _keys(tabs) == ["b"]
    tabs.bar.tabButton(1, QTabBar.ButtonPosition.RightSide).click()
    assert _keys(tabs) == [] and not tabs.bar_visible() and not tabs.cycle(1)
    # clicking a tab selects it
    tabs.open(None, "probe", "x")
    tabs.bar.setCurrentIndex(0)
    assert tabs.current() == CHAT and tabs.current_widget() is tabs.chat


def test_tab_sets_are_per_session(qtbot, fake_core, hub) -> None:
    tabs = _tabs(qtbot, fake_core, hub)
    tabs.open(None, "probe", "a")
    tabs.open(None, "probe", "b")
    tabs.set_current("probe", "a")
    hub.set_active_session("sess_b")
    assert _keys(tabs) == [] and not tabs.bar_visible() and tabs.current_widget() is tabs.chat
    tabs.open("sess_a", "probe", "c")  # into a session that is not shown: added there, nothing shown here
    assert not tabs.bar_visible() and _keys(tabs, "sess_a") == ["a", "c", "b"]
    hub.set_active_session("sess_a")
    assert tabs.current() == ("probe", "c") and tabs.bar.currentIndex() == 2


def test_titles_are_elided_with_a_full_tooltip_and_follow_the_viewer(qtbot, fake_core, hub) -> None:
    tabs = _tabs(qtbot, fake_core, hub)
    long = "A very long subagent title that keeps going well past any sensible tab width at all"
    view = tabs.open(None, "probe", "a", long)
    text = tabs.bar.tabText(1)
    assert text != long and text.endswith("…") and tabs.bar.tabToolTip(1).startswith(long)
    assert tabs.bar.fontMetrics().horizontalAdvance(text) <= ct.max_title_width()
    view.titleChanged.emit("Short")
    assert tabs.bar.tabText(1) == "Short"


def test_a_viewer_that_cannot_be_built_leaves_nothing_open(qtbot, fake_core, hub) -> None:
    tabs = _tabs(qtbot, fake_core, hub)
    assert tabs.open(None, "probe", "broken") is None
    assert _keys(tabs) == [] and not tabs.bar_visible()
    assert tabs.open(None, "no-such-kind", "x") is None and _keys(tabs) == []


def test_state_persists_bounded_and_restores_lazily(qtbot, fake_core, hub, tmp_path) -> None:
    settings = QSettings(str(tmp_path / "tabs.ini"), QSettings.Format.IniFormat)
    tabs = _tabs(qtbot, fake_core, hub, settings)
    tabs.open(None, "probe", "a")
    tabs.open(None, "probe", "b")
    tabs.set_current("probe", "a")
    hub.set_active_session("sess_b")
    tabs.open(None, "probe", "z")
    tabs.show_chat()
    saved = json.loads(settings.value(STATE_KEY))
    assert saved["sessions"]["sess_a"] == {
        "tabs": [["probe", "a", "T:a"], ["probe", "b", "T:b"]],
        "current": ["probe", "a"],
    }
    assert saved["sessions"]["sess_b"]["current"] is None and saved["order"] == ["sess_a", "sess_b"]

    hub.set_active_session("sess_c")
    BUILT.clear()
    again = CenterTabs(QLabel("chat"), fake_core, hub, settings=settings)
    qtbot.addWidget(again)
    assert again.load_settings() == 3 and BUILT == []  # lazy: titles only
    assert _keys(again, "sess_a") == ["a", "b"] and again.bar.count() == 0
    hub.set_active_session("sess_a")
    assert BUILT == [("sess_a", "a")] and again.current() == ("probe", "a") and again.bar.count() == 3
    again.set_current("probe", "b")
    assert BUILT == [("sess_a", "a"), ("sess_a", "b")]

    # bounded: the most recently used MAX_SESSIONS sessions, MAX_TABS tabs each
    big = CenterTabs(QLabel("chat"), fake_core, hub)
    qtbot.addWidget(big)
    for i in range(ct.MAX_SESSIONS + 3):
        for k in range(ct.MAX_TABS + 2):
            big.open(f"s{i:02d}", "probe", f"k{k}")
    state = big.state()
    assert len(state["sessions"]) == ct.MAX_SESSIONS
    assert all(len(v["tabs"]) <= ct.MAX_TABS for v in state["sessions"].values())


def test_restore_skips_malformed_and_missing_items_and_prunes_deleted_sessions(qtbot, fake_core, hub) -> None:
    tabs = _tabs(qtbot, fake_core, hub)
    assert tabs.restore("not json") == 0 and tabs.restore({"sessions": []}) == 0
    count = tabs.restore(
        {
            "sessions": {
                "sess_a": {
                    "tabs": [["probe", "a", "A"], ["bogus"], ["unknown-kind", "x", "X"], ["probe", "a", "dup"]],
                    "current": ["probe", "a"],
                },
                "sess_gone": {"tabs": [["probe", "g", "G"]], "current": None},
            },
            "order": ["sess_gone", "sess_a"],
        }
    )
    assert count == 2 and _keys(tabs) == ["a"]
    view = tabs.current_widget()
    assert isinstance(view, _Viewer)
    view.itemMissing.emit()  # a restored item that no longer exists: dropped silently
    assert _keys(tabs) == [] and not tabs.bar_visible() and tabs.current_widget() is tabs.chat
    tabs.prune(["sess_a"])
    assert "sess_gone" not in tabs.state()["sessions"] and _keys(tabs, "sess_gone") == []
    # a user-opened item reporting missing stays (its viewer shows the error)
    opened = tabs.open(None, "probe", "fresh")
    opened.itemMissing.emit()
    assert _keys(tabs) == ["fresh"]


def test_ctrl_w_on_the_chat_tab_still_closes_the_window(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core)
    w.show()
    qtbot.waitUntil(lambda: w.rail.loaded and bool(hub.active_session_id), timeout=5000)
    closed: list[bool] = []
    w.close = lambda: closed.append(True)  # type: ignore[method-assign]
    w.open_item(hub.active_session_id, "probe", "a")
    w.close_tab_or_window()
    assert closed == [] and w.center.entries() == []  # a non-chat tab closes first
    w.close_tab_or_window()
    assert closed == [True]
    keys = dict(w.shortcut_rows())
    assert keys["Next Tab"] == "Ctrl+Tab" and keys["Previous Tab"] == "Ctrl+Shift+Tab"
    assert "Close the current tab (not Chat)" in keys

"""Clicking the rail's "+" new-session button creates a session AND switches to it."""

from __future__ import annotations

from PySide6.QtCore import Qt

from scigent.platforms.qt.shell.main_window import MainWindow


def _wait_loaded(qtbot, window: MainWindow, hub) -> None:
    qtbot.waitUntil(lambda: window.rail.loaded and bool(hub.active_session_id), timeout=5000)


def _new_id(before: set[str], window: MainWindow) -> str:
    fresh = [s.id for s in window.rail.model.summaries() if s.id not in before]
    return fresh[0] if len(fresh) == 1 else ""


def _assert_switched(qtbot, window: MainWindow, hub, before: set[str], old_active: str) -> str:
    qtbot.waitUntil(lambda: bool(_new_id(before, window)), timeout=5000)
    sid = _new_id(before, window)
    assert sid != old_active
    qtbot.waitUntil(lambda: hub.active_session_id == sid, timeout=5000)  # the chat follows the hub
    qtbot.waitUntil(lambda: window.rail.current_session_id() == sid, timeout=5000)  # the rail shows it
    assert window.rail.delegate.active_id == sid
    view = window.chat.view
    if hasattr(view, "session_id"):
        qtbot.waitUntil(lambda: view.session_id == sid, timeout=5000)
    return sid


def test_plus_button_creates_and_switches_to_the_new_session(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core)
    w.show()
    _wait_loaded(qtbot, w, hub)
    old = hub.active_session_id
    before = {s.id for s in w.rail.model.summaries()}
    qtbot.mouseClick(w.rail.header.new_session_button, Qt.MouseButton.LeftButton)
    sid = _assert_switched(qtbot, w, hub, before, old)
    # a later re-listing (sessionsChanged) keeps the new session selected and active
    w.rail.refresh()
    qtbot.wait(100)
    qtbot.waitUntil(lambda: w.rail.current_session_id() == sid, timeout=5000)
    assert hub.active_session_id == sid


def test_new_session_switches_even_when_the_list_is_filtered(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core)
    w.show()
    _wait_loaded(qtbot, w, hub)
    w.rail.set_filter_text("zzz-no-such-session")  # the new row would be hidden by the filter
    old = hub.active_session_id
    before = {s.id for s in w.rail.model.summaries()}
    w.rail.header.new_session_button.click()
    _assert_switched(qtbot, w, hub, before, old)
    assert w.rail.filter_text() == ""


def test_two_quick_new_sessions_end_on_the_last(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core)
    w.show()
    _wait_loaded(qtbot, w, hub)
    before = {s.id for s in w.rail.model.summaries()}
    w.rail.header.new_session_button.click()
    qtbot.waitUntil(lambda: len({s.id for s in w.rail.model.summaries()} - before) == 1, timeout=5000)
    first = _new_id(before, w)
    qtbot.waitUntil(lambda: hub.active_session_id == first, timeout=5000)
    before2 = {s.id for s in w.rail.model.summaries()}
    w.rail.header.new_session_button.click()
    _assert_switched(qtbot, w, hub, before2, first)


def test_a_stale_listing_does_not_drop_the_new_session(qtbot, hub, fake_core, make_window, monkeypatch) -> None:
    """A re-listing that started BEFORE the create (and lands after it) must keep the new session
    listed, selected and active."""
    import threading

    w = make_window(fake_core)
    w.show()
    _wait_loaded(qtbot, w, hub)
    real_list = fake_core.list_sessions
    entered, release = threading.Event(), threading.Event()

    def slow_list(**kw):
        rows = real_list(**kw)  # read now: cannot contain the session created below
        entered.set()
        release.wait(5.0)
        return rows

    monkeypatch.setattr(fake_core, "list_sessions", slow_list)
    w.rail.refresh()
    qtbot.waitUntil(entered.is_set, timeout=5000)
    monkeypatch.setattr(fake_core, "list_sessions", real_list)  # the create path's own reads are live
    old = hub.active_session_id
    before = {s.id for s in w.rail.model.summaries()}
    w.rail.header.new_session_button.click()
    sid = _assert_switched(qtbot, w, hub, before, old)
    with qtbot.waitSignal(w.rail.loadedChanged, timeout=5000):
        release.set()  # the stale listing lands now
    assert w.rail.model.summary(sid) is not None
    assert w.rail.current_session_id() == sid and hub.active_session_id == sid

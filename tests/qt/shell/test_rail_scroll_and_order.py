"""Session rail stability: the list never jumps under the user (a row rebuild keeps the scroll
position; only an explicit reveal scrolls), new sessions land on top in the order the CORE keeps,
a press that becomes a drag never activates a session, a cross-group drop is persisted as the rail
shows it, and the drop indicator survives the drag's auto-scroll (shell/session_rail.py,
shell/rail_sections.py)."""

from __future__ import annotations

import dataclasses

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QSettings, Qt
from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from scigent.platforms.qt.shell import rail_sections
from scigent.platforms.qt.shell.rail_sections import DRAG_SESSION, IdRole, decode_drag, encode_drag
from scigent.platforms.qt.shell.session_rail import SessionRail


@pytest.fixture
def rail_settings(tmp_path):
    return QSettings(str(tmp_path / "rail.ini"), QSettings.Format.IniFormat)


def _make_rail(qtbot, hub, core, settings, height: int = 520) -> SessionRail:
    w = SessionRail(core, hub, settings=settings)
    w.sessionActivated.connect(hub.set_active_session)
    qtbot.addWidget(w)
    w.resize(280, height)
    w.show()
    w.refresh()
    qtbot.waitUntil(lambda: w.loaded and bool(hub.active_session_id), timeout=5000)
    return w


@pytest.fixture
def many(qtbot, hub, fake_core, rail_settings) -> SessionRail:
    """A rail with 30+ sessions in a short window: the list scrolls."""
    for _ in range(30):
        fake_core.create_session()
    rail = _make_rail(qtbot, hub, fake_core, rail_settings)
    qtbot.waitUntil(lambda: len(rail.proxy.session_ids()) >= 30, timeout=5000)
    assert rail.view.verticalScrollBar().maximum() > 200, "set-up: the list must scroll"
    return rail


def _calls(core, name: str) -> list[tuple]:
    return [args for n, args in core.calls if n == name]


def _rect(rail: SessionRail, session_id: str):
    return rail.view.visualRect(rail.proxy.index(rail.proxy.row_of(session_id), 0))


def _activate(qtbot, hub, rail: SessionRail, session_id: str) -> None:
    hub.set_active_session(session_id)
    qtbot.waitUntil(lambda: rail.current_session_id() == session_id, timeout=3000)


# ------------------------------------------------------------------------------------------ scroll
def test_a_reorder_by_another_sessions_activity_keeps_the_scroll(qtbot, hub, fake_core, many) -> None:
    rail = many
    ids = rail.proxy.group_order(None)
    _activate(qtbot, hub, rail, ids[0])  # active at the top
    bar = rail.view.verticalScrollBar()
    bar.setValue(bar.maximum())
    kept = bar.value()
    # another session's activity re-sorts the unplaced rows (newest first): a structural rebuild
    other = rail.model.summary(ids[-1])
    rail._on_upserted(dataclasses.replace(other, updated_at=other.updated_at + 10**6, title="busy elsewhere"))
    assert rail.proxy.group_order(None)[0] == other.id, "set-up: the rows were rebuilt in a new order"
    QApplication.processEvents()
    assert bar.value() == kept  # no yank to the active session
    assert rail.current_session_id() == ids[0]  # its highlight is still there


def test_collapsing_a_project_keeps_the_scroll(qtbot, hub, fake_core, many) -> None:
    rail = many
    _activate(qtbot, hub, rail, rail.proxy.group_order(None)[-1])  # active at the bottom
    bar = rail.view.verticalScrollBar()
    bar.setValue(0)
    rail.toggle_project(rail.proxy.project_order()[0])
    QApplication.processEvents()
    assert bar.value() == 0
    rail.toggle_project(rail.proxy.project_order()[0])
    QApplication.processEvents()
    assert bar.value() == 0


def test_a_reorder_at_the_top_keeps_the_scroll(qtbot, hub, fake_core, many) -> None:
    rail = many
    _activate(qtbot, hub, rail, rail.proxy.group_order(None)[-1])
    bar = rail.view.verticalScrollBar()
    bar.setValue(0)
    rail.place_session("sess_lactate", "proj_hypoxia", 0)
    QApplication.processEvents()
    assert bar.value() == 0


def test_explicit_activation_still_reveals_the_session(qtbot, hub, fake_core, many) -> None:
    rail = many
    bar = rail.view.verticalScrollBar()
    bar.setValue(0)
    last = rail.proxy.group_order(None)[-1]
    _activate(qtbot, hub, rail, last)
    assert rail.view.viewport().rect().intersects(_rect(rail, last))


def test_alt_arrows_keep_the_moved_session_in_view(qtbot, hub, fake_core, many) -> None:
    rail = many
    sid = rail.proxy.group_order(None)[0]
    _activate(qtbot, hub, rail, sid)
    rail.view.verticalScrollBar().setValue(0)
    rail.view.setFocus()
    for _ in range(20):
        QTest.keyClick(rail.view, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
    assert rail.proxy.group_order(None).index(sid) == 20
    assert rail.view.viewport().rect().intersects(_rect(rail, sid))


# ------------------------------------------------------------------------------------------- order
def test_a_new_session_lands_on_top_of_a_reordered_group_and_is_shown(qtbot, hub, fake_core, many) -> None:
    rail = many
    unfiled = rail.proxy.group_order(None)
    rail.place_session(unfiled[3], None, 0)  # the user ordered the group: every row is placed
    qtbot.waitUntil(lambda: bool(_calls(fake_core, "reorder_sessions")), timeout=3000)
    bar = rail.view.verticalScrollBar()
    bar.setValue(bar.maximum())
    new = fake_core.create_session().id
    hub.set_active_session(new)
    qtbot.waitUntil(lambda: rail.proxy.row_of(new) >= 0, timeout=3000)
    qtbot.waitUntil(lambda: rail.current_session_id() == new, timeout=3000)
    assert rail.proxy.group_order(None)[0] == new  # on top, not under the manual order
    assert [s.id for s in fake_core.list_sessions() if s.project_id is None][0] == new  # the core agrees
    QApplication.processEvents()
    assert rail.view.viewport().rect().intersects(_rect(rail, new))  # and it is scrolled into view


def test_projects_are_listed_in_the_cores_order(qtbot, hub, fake_core, rail_settings) -> None:
    fake_core.create_project("Zeta")
    fake_core.create_project("Alpha")
    rail = _make_rail(qtbot, hub, fake_core, rail_settings, height=700)
    qtbot.waitUntil(lambda: len(rail.proxy.project_order()) >= 4, timeout=3000)
    assert rail.proxy.project_order() == [p.id for p in fake_core.list_projects()]  # not re-sorted by name


def test_a_cross_group_drop_is_persisted_as_the_rail_shows_it(qtbot, hub, fake_core, rail_settings) -> None:
    rail = _make_rail(qtbot, hub, fake_core, rail_settings, height=700)
    rail.place_session("sess_question", "proj_hypoxia", 1)
    shown = rail.proxy.group_order("proj_hypoxia")
    assert shown == ["sess_fanout", "sess_question", "sess_lactate"]
    qtbot.waitUntil(lambda: ("proj_hypoxia", shown) in _calls(fake_core, "reorder_sessions"), timeout=3000)
    core_order = [s.id for s in fake_core.list_sessions() if s.project_id == "proj_hypoxia"]
    assert core_order == shown
    assert all(s.sort_key is not None for s in fake_core.list_sessions() if s.project_id == "proj_hypoxia")
    # every row is placed, so a restart (or a neighbour getting newer) shows the same order
    again = _make_rail(qtbot, hub, fake_core, rail_settings, height=700)
    assert again.proxy.group_order("proj_hypoxia") == shown


# --------------------------------------------------------------------------------- press vs drag
class _FakeDrag:
    started: list = []

    def __init__(self, _source) -> None:
        self._mime = None

    def setMimeData(self, mime) -> None:  # noqa: N802 - QDrag API
        self._mime = mime

    def setPixmap(self, _pix) -> None:  # noqa: N802
        pass

    def setHotSpot(self, _pt) -> None:  # noqa: N802
        pass

    def exec(self, *_a):
        _FakeDrag.started.append(decode_drag(self._mime))
        return Qt.DropAction.IgnoreAction


def _mouse(rail: SessionRail, kind: QEvent.Type, pos: QPoint, buttons: Qt.MouseButton) -> None:
    vp = rail.view.viewport()
    button = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseMove else Qt.MouseButton.LeftButton
    ev = QMouseEvent(kind, QPointF(pos), QPointF(vp.mapToGlobal(pos)), button, buttons, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(vp, ev)


def test_a_press_selects_a_session_only_on_release(qtbot, hub, fake_core, rail_settings) -> None:
    rail = _make_rail(qtbot, hub, fake_core, rail_settings, height=700)
    first = hub.active_session_id
    other = next(sid for sid in rail.proxy.session_ids() if sid != first)
    pos = _rect(rail, other).center()
    _mouse(rail, QEvent.Type.MouseButtonPress, pos, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert hub.active_session_id == first and rail.current_session_id() == first  # not yet
    _mouse(rail, QEvent.Type.MouseButtonRelease, pos, Qt.MouseButton.NoButton)
    qtbot.waitUntil(lambda: hub.active_session_id == other, timeout=3000)
    assert rail.current_session_id() == other


def test_dragging_a_session_never_activates_it(qtbot, hub, fake_core, rail_settings, monkeypatch) -> None:
    monkeypatch.setattr(rail_sections, "QDrag", _FakeDrag)
    _FakeDrag.started = []
    rail = _make_rail(qtbot, hub, fake_core, rail_settings, height=700)
    first = hub.active_session_id
    other = next(sid for sid in rail.proxy.session_ids() if sid != first)
    start = _rect(rail, other).center()
    far = start + QPoint(0, QApplication.startDragDistance() + 6)
    _mouse(rail, QEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton)
    _mouse(rail, QEvent.Type.MouseMove, far, Qt.MouseButton.LeftButton)
    _mouse(rail, QEvent.Type.MouseButtonRelease, far, Qt.MouseButton.NoButton)
    QApplication.processEvents()
    assert _FakeDrag.started == [(DRAG_SESSION, other)]
    assert hub.active_session_id == first and rail.current_session_id() == first


def test_a_plain_click_still_activates(qtbot, hub, fake_core, rail_settings) -> None:
    rail = _make_rail(qtbot, hub, fake_core, rail_settings, height=700)
    other = next(sid for sid in rail.proxy.session_ids() if sid != hub.active_session_id)
    QTest.mouseClick(rail.view.viewport(), Qt.MouseButton.LeftButton, pos=_rect(rail, other).center())
    qtbot.waitUntil(lambda: hub.active_session_id == other, timeout=3000)
    assert rail.view.currentIndex().data(IdRole) == other


# ------------------------------------------------------------------------------ indicator / scroll
def test_the_drop_indicator_follows_the_rows_while_auto_scrolling(qtbot, hub, fake_core, many) -> None:
    rail = many
    view, vp = rail.view, rail.view.viewport()
    bar = view.verticalScrollBar()
    bar.setValue(0)
    payload = (DRAG_SESSION, rail.proxy.group_order(None)[-1])  # far below: never under the pointer
    pos = QPoint(vp.width() // 2, vp.height() - 5)  # in the bottom auto-scroll margin
    mime = encode_drag(*payload)
    args = (Qt.DropAction.MoveAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(vp, QDragEnterEvent(QPointF(pos), *args))
    QApplication.sendEvent(vp, QDragMoveEvent(QPointF(pos), *args))
    assert view.drop_plan is not None
    before = bar.value()
    view._auto_scroll()  # one timer tick, the pointer still
    assert bar.value() > before
    plan = view.drop_plan
    assert plan is not None  # still shown, re-aimed at the row now under the pointer
    assert plan == rail_sections.plan_drop(view, pos, payload)
    view._end_drag()
    assert view.drop_plan is None


def test_the_list_grows_all_the_way_down(qtbot, many) -> None:
    """No band is reserved under the list (the background S moved to the Subagents pane): it ends one
    layout gap above the archived section, or at the rail's bottom margin when that is hidden."""
    rail = many
    assert not hasattr(rail, "mark_band") and not hasattr(rail, "background_mark")
    assert not hasattr(rail_sections, "RailBackgroundMark") and not hasattr(rail_sections, "RailMarkBand")
    layout = rail.layout()
    below = [w for w in (rail.archived_view, rail.archived_button) if not w.isHidden()]
    if below:
        assert rail.view.geometry().bottom() + 1 + layout.spacing() == below[0].geometry().top()
    else:
        assert rail.view.geometry().bottom() == rail.height() - layout.contentsMargins().bottom() - 1

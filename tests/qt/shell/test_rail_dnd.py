"""Manual order in the session rail: drag and drop (sessions within / across groups, onto a project,
to no project; project headers), the drop indicator, the Alt+Up / Alt+Down keyboard alternative, and
persistence through the core's ``sort_key`` (shell/session_rail.py, shell/rail_sections.py)."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QSettings, Qt
from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDragMoveEvent, QDropEvent, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from scigent.platforms.qt.contracts import CoreError
from scigent.platforms.qt.shell import rail_sections
from scigent.platforms.qt.shell.rail_sections import (
    DRAG_PROJECT,
    DRAG_SESSION,
    REORDER_HINT,
    IdRole,
    KindRole,
    decode_drag,
    encode_drag,
    plan_drop,
)
from scigent.platforms.qt.shell.session_rail import SessionRail

# seeded rail: Hypoxia (fanout, lactate), Methods (question), then the unfiled "blank"


@pytest.fixture
def rail_settings(tmp_path):
    return QSettings(str(tmp_path / "rail.ini"), QSettings.Format.IniFormat)


def _make_rail(qtbot, hub, core, settings) -> SessionRail:
    w = SessionRail(core, hub, settings=settings)
    w.sessionActivated.connect(hub.set_active_session)
    qtbot.addWidget(w)
    w.resize(300, 700)
    w.show()
    w.refresh()
    qtbot.waitUntil(lambda: w.loaded and bool(hub.active_session_id), timeout=5000)
    return w


@pytest.fixture
def rail(qtbot, hub, fake_core, rail_settings):
    return _make_rail(qtbot, hub, fake_core, rail_settings)


def _rows(rail: SessionRail) -> list[str]:
    out = []
    for r in range(rail.proxy.rowCount()):
        idx = rail.proxy.index(r, 0)
        kind = idx.data(KindRole)
        out.append(idx.data(IdRole) if kind == "session" else f"{kind}:{idx.data(Qt.ItemDataRole.DisplayRole)}")
    return out


def _session_rect(rail: SessionRail, session_id: str):
    return rail.view.visualRect(rail.proxy.index(rail.proxy.row_of(session_id), 0))


def _header_rect(rail: SessionRail, project_id: str):
    return rail.view.visualRect(rail.proxy.index(rail.proxy.header_row(project_id), 0))


def _upper(rect) -> QPoint:
    return QPoint(rect.center().x(), rect.top() + 3)


def _lower(rect) -> QPoint:
    return QPoint(rect.center().x(), rect.bottom() - 3)


def _drag_event(kind: QEvent.Type, pos: QPoint, payload: tuple[str, str]):
    mime = encode_drag(*payload)
    args = (Qt.DropAction.MoveAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    if kind == QEvent.Type.Drop:
        ev = QDropEvent(QPointF(pos), *args)
    elif kind == QEvent.Type.DragEnter:
        ev = QDragEnterEvent(QPointF(pos), *args)
    else:
        ev = QDragMoveEvent(QPointF(pos), *args)
    ev._mime = mime  # keep the payload alive while Qt holds the raw pointer
    return ev


def _drop(rail: SessionRail, pos: QPoint, payload: tuple[str, str]) -> bool:
    vp = rail.view.viewport()
    enter = _drag_event(QEvent.Type.DragEnter, pos, payload)
    QApplication.sendEvent(vp, enter)
    move = _drag_event(QEvent.Type.DragMove, pos, payload)
    QApplication.sendEvent(vp, move)
    drop = _drag_event(QEvent.Type.Drop, pos, payload)
    QApplication.sendEvent(vp, drop)
    return drop.isAccepted()


def _calls(core, name: str) -> list[tuple]:
    return [args for n, args in core.calls if n == name]


def _restarted(qtbot, hub, core, rail_settings) -> list[str]:
    """The rows a NEW rail lists from the same core (what the user sees after a restart)."""
    again = _make_rail(qtbot, hub, core, rail_settings)
    return _rows(again)


# ---------------------------------------------------------------------------------------- payload
def test_payload_round_trips_and_rejects_foreign_data() -> None:
    assert decode_drag(encode_drag(DRAG_SESSION, "sess_1")) == (DRAG_SESSION, "sess_1")
    assert decode_drag(encode_drag(DRAG_PROJECT, "proj_a")) == (DRAG_PROJECT, "proj_a")
    from PySide6.QtCore import QMimeData

    other = QMimeData()
    other.setText("session:sess_1")
    assert decode_drag(other) is None and decode_drag(None) is None


# ------------------------------------------------------------------------------------- sessions
def test_drag_reorders_a_session_within_its_group_and_it_persists(qtbot, hub, rail, fake_core, rail_settings) -> None:
    assert _rows(rail)[:3] == ["header:Hypoxia", "sess_fanout", "sess_lactate"]
    assert _drop(rail, _upper(_session_rect(rail, "sess_fanout")), (DRAG_SESSION, "sess_lactate"))
    assert _rows(rail)[:3] == ["header:Hypoxia", "sess_lactate", "sess_fanout"]  # at once
    qtbot.waitUntil(lambda: bool(_calls(fake_core, "reorder_sessions")), timeout=3000)
    assert _calls(fake_core, "reorder_sessions")[-1] == ("proj_hypoxia", ["sess_lactate", "sess_fanout"])
    qtbot.wait(100)  # the core's sessionsChanged re-lists: the order holds
    assert _rows(rail)[:3] == ["header:Hypoxia", "sess_lactate", "sess_fanout"]
    assert _restarted(qtbot, hub, fake_core, rail_settings)[:3] == ["header:Hypoxia", "sess_lactate", "sess_fanout"]


def test_drop_on_a_project_header_moves_the_session_into_it_first(qtbot, hub, rail, fake_core, rail_settings) -> None:
    assert _drop(rail, _header_rect(rail, "proj_methods").center(), (DRAG_SESSION, "sess_blank"))
    rows = _rows(rail)
    assert rows[rows.index("header:Methods") + 1] == "sess_blank"  # at once, first in the group
    qtbot.waitUntil(lambda: bool(_calls(fake_core, "move_session_to_project")), timeout=3000)
    assert _calls(fake_core, "move_session_to_project")[-1] == ("sess_blank", "proj_methods", 0)
    qtbot.waitUntil(lambda: rail.model.summary("sess_blank").project_id == "proj_methods", timeout=3000)
    after = _restarted(qtbot, hub, fake_core, rail_settings)
    assert after[after.index("header:Methods") + 1 : after.index("header:Methods") + 3] == [
        "sess_blank",
        "sess_question",
    ]


def test_drop_between_rows_of_another_group_moves_it_there(qtbot, rail, fake_core) -> None:
    assert _drop(rail, _lower(_session_rect(rail, "sess_fanout")), (DRAG_SESSION, "sess_question"))
    assert _rows(rail)[:4] == ["header:Hypoxia", "sess_fanout", "sess_question", "sess_lactate"]
    qtbot.waitUntil(lambda: bool(_calls(fake_core, "move_session_to_project")), timeout=3000)
    assert _calls(fake_core, "move_session_to_project")[-1] == ("sess_question", "proj_hypoxia", 1)


def test_drop_below_the_rows_moves_a_session_to_no_project(qtbot, rail, fake_core) -> None:
    last = _session_rect(rail, "sess_blank")
    below = QPoint(last.center().x(), last.bottom() + 20)
    assert not rail.view.indexAt(below).isValid(), "set-up: empty list space below the rows"
    assert _drop(rail, below, (DRAG_SESSION, "sess_fanout"))
    assert _rows(rail)[-2:] == ["sess_blank", "sess_fanout"]  # the end of the unfiled sessions
    qtbot.waitUntil(lambda: bool(_calls(fake_core, "move_session_to_project")), timeout=3000)
    assert _calls(fake_core, "move_session_to_project")[-1] == ("sess_fanout", None, 1)
    qtbot.waitUntil(lambda: rail.model.summary("sess_fanout").project_id is None, timeout=3000)


# ------------------------------------------------------------------------------------- projects
def test_drag_reorders_projects_and_it_persists(qtbot, hub, rail, fake_core, rail_settings) -> None:
    assert _drop(rail, _upper(_header_rect(rail, "proj_hypoxia")), (DRAG_PROJECT, "proj_methods"))
    assert [r for r in _rows(rail) if r.startswith("header:")] == ["header:Methods", "header:Hypoxia"]
    rows = _rows(rail)
    assert rows[rows.index("header:Methods") + 1] == "sess_question"  # its sessions travel with it
    qtbot.waitUntil(lambda: bool(_calls(fake_core, "reorder_projects")), timeout=3000)
    assert _calls(fake_core, "reorder_projects")[-1] == (["proj_methods", "proj_hypoxia"],)
    qtbot.wait(100)
    assert [r for r in _rows(rail) if r.startswith("header:")] == ["header:Methods", "header:Hypoxia"]
    after = _restarted(qtbot, hub, fake_core, rail_settings)
    assert [r for r in after if r.startswith("header:")] == ["header:Methods", "header:Hypoxia"]


def test_project_dropped_on_the_unfiled_part_goes_last(qtbot, rail, fake_core) -> None:
    assert _drop(rail, _session_rect(rail, "sess_blank").center(), (DRAG_PROJECT, "proj_hypoxia"))
    assert [r for r in _rows(rail) if r.startswith("header:")] == ["header:Methods", "header:Hypoxia"]


# ------------------------------------------------------------------------------------ indicator
def test_drag_shows_a_calm_indicator_and_clears_it(qtbot, rail) -> None:
    vp = rail.view.viewport()
    fanout = _session_rect(rail, "sess_fanout")
    payload = (DRAG_SESSION, "sess_lactate")
    QApplication.sendEvent(vp, _drag_event(QEvent.Type.DragEnter, _upper(fanout), payload))
    move = _drag_event(QEvent.Type.DragMove, _upper(fanout), payload)
    QApplication.sendEvent(vp, move)
    plan = rail.view.drop_plan
    assert move.isAccepted() and plan is not None and plan.line_y == fanout.top() and plan.box is None
    rail.view.viewport().repaint()  # paints the line without error
    on_header = _drag_event(QEvent.Type.DragMove, _header_rect(rail, "proj_methods").center(), payload)
    QApplication.sendEvent(vp, on_header)
    assert rail.view.drop_plan.box == _header_rect(rail, "proj_methods")  # "into this project"
    rail.view.viewport().repaint()
    own = _drag_event(QEvent.Type.DragMove, _session_rect(rail, "sess_lactate").center(), payload)
    QApplication.sendEvent(vp, own)
    assert rail.view.drop_plan is None and not own.isAccepted()  # over itself: nothing to do
    QApplication.sendEvent(vp, _drag_event(QEvent.Type.DragMove, _upper(fanout), payload))
    assert rail.view.drop_plan is not None
    QApplication.sendEvent(vp, QDragLeaveEvent())
    assert rail.view.drop_plan is None


def test_no_drop_while_filtering_or_in_the_archived_list(qtbot, rail, fake_core) -> None:
    rail.set_filter_text("a")
    pos = _upper(_session_rect(rail, "sess_lactate")) if rail.proxy.row_of("sess_lactate") >= 0 else QPoint(5, 5)
    assert plan_drop(rail.view, pos, (DRAG_SESSION, "sess_fanout")) is None
    assert not rail.proxy.draggable(0)
    rail.set_filter_text("")
    assert plan_drop(rail.archived_view, QPoint(5, 5), (DRAG_SESSION, "sess_fanout")) is None
    assert not rail.archived_rows.draggable(0)
    assert not _calls(fake_core, "reorder_sessions")


def test_core_refusal_puts_the_order_back(qtbot, rail, fake_core, monkeypatch) -> None:
    def refuse(*_a, **_k):
        raise CoreError("cannot reorder now")

    monkeypatch.setattr(fake_core, "reorder_sessions", refuse)
    assert _drop(rail, _upper(_session_rect(rail, "sess_fanout")), (DRAG_SESSION, "sess_lactate"))
    qtbot.waitUntil(lambda: rail.last_error == "cannot reorder now", timeout=3000)
    qtbot.waitUntil(lambda: _rows(rail)[1:3] == ["sess_fanout", "sess_lactate"], timeout=3000)


# ------------------------------------------------------------------------------------ mouse drag
class _FakeDrag:
    started: list[tuple[str, str] | None] = []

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


def _press_and_drag(rail: SessionRail, start: QPoint) -> None:
    vp = rail.view.viewport()
    far = start + QPoint(0, QApplication.startDragDistance() + 6)
    for kind, pos, buttons in (
        (QEvent.Type.MouseButtonPress, start, Qt.MouseButton.LeftButton),
        (QEvent.Type.MouseMove, far, Qt.MouseButton.LeftButton),
        (QEvent.Type.MouseButtonRelease, far, Qt.MouseButton.NoButton),
    ):
        ev = QMouseEvent(
            kind,
            QPointF(pos),
            QPointF(vp.mapToGlobal(pos)),
            Qt.MouseButton.NoButton if kind == QEvent.Type.MouseMove else Qt.MouseButton.LeftButton,
            buttons,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(vp, ev)


def test_dragging_a_header_starts_a_project_drag_without_toggling_it(qtbot, rail, monkeypatch) -> None:
    monkeypatch.setattr(rail_sections, "QDrag", _FakeDrag)
    _FakeDrag.started = []
    _press_and_drag(rail, _header_rect(rail, "proj_hypoxia").center())
    assert _FakeDrag.started == [(DRAG_PROJECT, "proj_hypoxia")]
    assert not rail.is_project_collapsed("proj_hypoxia")  # the press became a drag, not a click
    QTest.mouseClick(rail.view.viewport(), Qt.MouseButton.LeftButton, pos=_header_rect(rail, "proj_hypoxia").center())
    assert rail.is_project_collapsed("proj_hypoxia")  # a plain click still toggles


def test_dragging_a_session_starts_a_session_drag(qtbot, rail, monkeypatch) -> None:
    monkeypatch.setattr(rail_sections, "QDrag", _FakeDrag)
    _FakeDrag.started = []
    _press_and_drag(rail, _session_rect(rail, "sess_lactate").center())
    assert _FakeDrag.started == [(DRAG_SESSION, "sess_lactate")]


# -------------------------------------------------------------------------------------- keyboard
def test_alt_arrows_move_the_focused_session_within_its_group(qtbot, hub, rail, fake_core) -> None:
    rail.select_session("sess_fanout")
    rail.view.setFocus()
    QTest.keyClick(rail.view, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
    assert _rows(rail)[1:3] == ["sess_lactate", "sess_fanout"]
    assert rail.current_session_id() == "sess_fanout" and hub.active_session_id == "sess_fanout"
    QTest.keyClick(rail.view, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)  # the group's edge: stays
    assert _rows(rail)[1:3] == ["sess_lactate", "sess_fanout"]
    qtbot.waitUntil(lambda: bool(_calls(fake_core, "reorder_sessions")), timeout=3000)
    assert len(_calls(fake_core, "reorder_sessions")) == 1
    QTest.keyClick(rail.view, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
    assert _rows(rail)[1:3] == ["sess_fanout", "sess_lactate"]


def test_alt_arrows_move_the_focused_project_and_keep_focus_on_it(qtbot, rail, fake_core) -> None:
    rail.view.setFocus()
    idx = rail.proxy.index(rail.proxy.header_row("proj_methods"), 0)
    rail.view.selectionModel().setCurrentIndex(idx, rail.view.selectionModel().SelectionFlag.NoUpdate)
    QTest.keyClick(rail.view, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
    assert [r for r in _rows(rail) if r.startswith("header:")] == ["header:Methods", "header:Hypoxia"]
    assert rail.view.currentIndex().data(KindRole) == "header"
    assert rail.view.currentIndex().row() == rail.proxy.header_row("proj_methods")
    qtbot.waitUntil(lambda: bool(_calls(fake_core, "reorder_projects")), timeout=3000)


def test_reorder_is_named_in_the_row_tooltips(rail) -> None:
    session = rail.proxy.index(rail.proxy.row_of("sess_fanout"), 0)
    header = rail.proxy.index(rail.proxy.header_row("proj_hypoxia"), 0)
    assert REORDER_HINT in session.data(Qt.ItemDataRole.ToolTipRole)
    assert REORDER_HINT in header.data(Qt.ItemDataRole.ToolTipRole)
    assert "Alt+Up" in REORDER_HINT

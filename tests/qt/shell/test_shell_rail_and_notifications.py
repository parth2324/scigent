"""Session rail (projects, find filter, archived drop-up, rename, indicators) and system
notifications, against FakeCore."""

from __future__ import annotations

import json

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

from scigent.platforms.qt.contracts import ChildSummary, Notification, SessionSummary, TurnStatus
from scigent.platforms.qt.shell import notifier as notifier_mod
from scigent.platforms.qt.shell.session_rail import (
    ARCHIVED_OPEN_KEY,
    COLLAPSED_PROJECTS_KEY,
    CountRole,
    FailedRole,
    IdRole,
    KindRole,
    ProjectIdRole,
    RunningRole,
    SessionListModel,
    NO_ACTIVE_DIR,
    SessionRail,
    UnreadRole,
    session_tokens_text,
)

#: FakeCore's seed, grouped: Hypoxia (fanout, lactate), Methods (question), then unfiled (blank).
SEEDED_ORDER = ["sess_fanout", "sess_lactate", "sess_question", "sess_blank"]


def _row_data(rail: SessionRail, session_id: str, role: int):
    for model in (rail.proxy, rail.archived_rows):
        for r in range(model.rowCount()):
            idx = model.index(r, 0)
            if idx.data(IdRole) == session_id:
                return idx.data(role)
    raise AssertionError(f"{session_id} not visible")


def _rows(rail: SessionRail) -> list[tuple[str, str]]:
    out = []
    for r in range(rail.proxy.rowCount()):
        idx = rail.proxy.index(r, 0)
        kind = idx.data(KindRole)
        out.append((kind, idx.data(IdRole) if kind == "session" else idx.data(Qt.ItemDataRole.DisplayRole)))
    return out


def _header_index(rail: SessionRail, project_id: str):
    return rail.proxy.index(rail.proxy.header_row(project_id), 0)


@pytest.fixture
def rail_settings(tmp_path):
    return QSettings(str(tmp_path / "rail.ini"), QSettings.Format.IniFormat)


@pytest.fixture
def rail(qtbot, hub, fake_core, rail_settings):
    w = SessionRail(fake_core, hub, settings=rail_settings)
    w.sessionActivated.connect(hub.set_active_session)
    qtbot.addWidget(w)
    w.resize(300, 600)
    w.show()
    w.refresh()
    qtbot.waitUntil(lambda: w.loaded and bool(hub.active_session_id), timeout=5000)
    return w


# ------------------------------------------------------------------------------------------- rail


def test_rail_groups_projects_by_name_with_counts_then_unfiled(qtbot, rail) -> None:
    assert _rows(rail) == [
        ("header", "Hypoxia"),
        ("session", "sess_fanout"),
        ("session", "sess_lactate"),
        ("header", "Methods"),
        ("session", "sess_question"),
        ("label", "Sessions"),
        ("session", "sess_blank"),
    ]
    assert _header_index(rail, "proj_hypoxia").data(CountRole) == 2
    assert _header_index(rail, "proj_methods").data(CountRole) == 1
    assert rail.visible_session_ids() == SEEDED_ORDER
    assert [p.name for p in rail.projects()] == ["Hypoxia", "Methods"]
    # inside a group the delegate drops the project subtitle (the header names it); the tooltip keeps it
    assert _row_data(rail, "sess_lactate", Qt.ItemDataRole.UserRole + 14) is True
    assert "Project: Hypoxia" in _row_data(rail, "sess_lactate", Qt.ItemDataRole.ToolTipRole)
    assert not rail.header.isHidden() and not hasattr(rail, "search") and not hasattr(rail, "new_button")


def test_session_tooltip_shows_the_active_directory(qtbot, rail, fake_core, tmp_path) -> None:
    assert NO_ACTIVE_DIR in _row_data(rail, "sess_blank", Qt.ItemDataRole.ToolTipRole).splitlines()
    fake_core.set_active_dir("sess_blank", str(tmp_path))
    qtbot.waitUntil(
        lambda: NO_ACTIVE_DIR not in _row_data(rail, "sess_blank", Qt.ItemDataRole.ToolTipRole), timeout=3000
    )
    summary = fake_core.list_sessions()
    active = next(s.active_dir for s in summary if s.id == "sess_blank")
    assert active in _row_data(rail, "sess_blank", Qt.ItemDataRole.ToolTipRole).splitlines()


def test_empty_project_still_shows_a_header(qtbot, rail, fake_core) -> None:
    fake_core.create_project("Imaging")
    qtbot.waitUntil(lambda: any(r == ("header", "Imaging") for r in _rows(rail)), timeout=3000)
    assert _header_index(rail, rail.projects()[-1].id).data(CountRole) == 0


def test_header_click_collapses_and_persists(qtbot, hub, rail, rail_settings, fake_core) -> None:
    rail.select_session("sess_blank")
    idx = _header_index(rail, "proj_hypoxia")
    pos = rail.view.visualRect(idx).center()
    QTest.mouseClick(rail.view.viewport(), Qt.MouseButton.LeftButton, pos=pos)
    assert rail.is_project_collapsed("proj_hypoxia")
    assert "sess_fanout" not in rail.visible_session_ids()
    assert json.loads(rail_settings.value(COLLAPSED_PROJECTS_KEY)) == ["proj_hypoxia"]
    assert hub.active_session_id == "sess_blank" and rail.current_session_id() == "sess_blank"
    # a new rail over the same settings restores the collapsed group
    again = SessionRail(fake_core, hub, settings=rail_settings)
    qtbot.addWidget(again)
    again.refresh()
    qtbot.waitUntil(lambda: again.loaded, timeout=3000)
    assert again.is_project_collapsed("proj_hypoxia") and "sess_lactate" not in again.visible_session_ids()
    QTest.mouseClick(rail.view.viewport(), Qt.MouseButton.LeftButton, pos=rail.view.visualRect(idx).center())
    assert not rail.is_project_collapsed("proj_hypoxia")
    assert json.loads(rail_settings.value(COLLAPSED_PROJECTS_KEY)) == []


def test_header_keyboard_toggles(qtbot, rail) -> None:
    rail.view.setFocus()
    idx = _header_index(rail, "proj_methods")
    rail.view.selectionModel().setCurrentIndex(idx, rail.view.selectionModel().SelectionFlag.NoUpdate)
    QTest.keyClick(rail.view, Qt.Key.Key_Left)
    assert rail.is_project_collapsed("proj_methods")
    assert rail.view.currentIndex().data(ProjectIdRole) == "proj_methods"  # focus stays on the header
    QTest.keyClick(rail.view, Qt.Key.Key_Right)
    assert not rail.is_project_collapsed("proj_methods")
    QTest.keyClick(rail.view, Qt.Key.Key_Return)
    assert rail.is_project_collapsed("proj_methods")


def test_active_session_group_auto_expands(qtbot, hub, rail) -> None:
    rail.set_project_collapsed("proj_methods", True)
    assert "sess_question" not in rail.visible_session_ids()
    hub.set_active_session("sess_question")
    assert not rail.is_project_collapsed("proj_methods")
    assert rail.current_session_id() == "sess_question"


def test_collapsed_group_shows_aggregated_activity(qtbot, rail) -> None:
    rail.set_project_collapsed("proj_hypoxia", True)
    rail.mark_unread("sess_lactate", True)
    assert _header_index(rail, "proj_hypoxia").data(UnreadRole)
    rail.model.set_turn_state(TurnStatus("sess_fanout", "running"))
    assert _header_index(rail, "proj_hypoxia").data(RunningRole)


def test_select_relative_skips_headers(qtbot, hub, rail) -> None:
    rail.select_session("sess_lactate")
    assert rail.select_relative(1) == "sess_question"  # over the Methods header
    assert rail.select_relative(1) == "sess_blank"  # over the Sessions caption
    assert rail.select_relative(1) == "sess_fanout"  # wraps past the Hypoxia header
    assert rail.select_relative(-1) == "sess_blank"
    assert hub.active_session_id == "sess_blank"


def test_filter_matches_title_and_project_and_expands_groups(qtbot, rail) -> None:
    rail.set_project_collapsed("proj_hypoxia", True)
    rail.set_filter_text("knockout")
    assert rail.visible_session_ids() == ["sess_fanout"]  # shown although its group is collapsed
    assert rail.is_project_collapsed("proj_hypoxia")  # ... without touching the remembered state
    assert ("header", "Methods") not in _rows(rail)  # groups without a match are hidden
    rail.set_filter_text("hypoxia")  # project name
    assert set(rail.visible_session_ids()) == {"sess_fanout", "sess_lactate"}
    rail.set_filter_text("lactate HYPOXIA")  # every word must match, case-insensitive
    assert rail.visible_session_ids() == ["sess_lactate"]
    assert rail.filter_text() == "lactate HYPOXIA"
    rail.set_filter_text("")
    assert "sess_fanout" not in rail.visible_session_ids()  # collapsed again


def test_find_bar_filters_and_escape_clears(qtbot, rail) -> None:
    rail.open_find()
    assert rail.find_bar.isVisible() and rail.find_bar.geometry() == rail.header.geometry()
    QTest.keyClicks(rail.find_bar.field, "normalis")
    assert rail.visible_session_ids() == ["sess_question"]
    QTest.keyClick(rail.find_bar.field, Qt.Key.Key_Return)
    assert rail.current_session_id() == "sess_question"
    rail.open_find()
    QTest.keyClick(rail.find_bar.field, Qt.Key.Key_Escape)
    assert not rail.find_bar.isVisible() and rail.filter_text() == ""
    assert rail.visible_session_ids() == SEEDED_ORDER


def test_archived_drop_up_counts_opens_upward_and_persists(qtbot, hub, rail, rail_settings) -> None:
    assert "sess_archived" not in rail.visible_session_ids()
    assert rail.archived_button.text() == "Archived (1)" and rail.archived_button.isVisible()
    assert not rail.archived_view.isVisible() and not rail.archived_open()
    seen = []
    rail.archivedOpenChanged.connect(seen.append)
    rail.archived_button.click()
    assert rail.archived_open() and seen == [True]
    QApplication.processEvents()
    assert rail.archived_view.isVisible()
    assert rail.archived_view.geometry().bottom() <= rail.archived_button.geometry().top()  # opens UPWARD
    assert rail.archived_view.height() <= int(rail.height() * 0.4)
    assert rail.visible_session_ids() == [*SEEDED_ORDER, "sess_archived"]
    assert rail_settings.value(ARCHIVED_OPEN_KEY) in (True, "true")
    rail.set_archived_open(False)
    assert not rail.archived_view.isVisible() and seen == [True, False]


def test_select_archived_session_opens_the_drop_up(qtbot, hub, rail) -> None:
    rail.set_filter_text("zzz-no-match")
    assert rail.select_session("sess_archived")  # clears the filter and opens the archived section
    assert rail.filter_text() == "" and rail.archived_open()
    assert hub.active_session_id == "sess_archived"
    assert rail.current_session_id() == "sess_archived"
    assert not rail.view.selectionModel().hasSelection()  # one selection across both lists
    rail.select_session("sess_blank")
    assert not rail.archived_view.selectionModel().hasSelection()


def test_archived_section_is_hidden_when_empty_and_closed(qtbot, hub, rail, fake_core) -> None:
    fake_core.archive_session("sess_archived", False)
    qtbot.waitUntil(lambda: rail.archived_count() == 0, timeout=3000)
    assert not rail.archived_button.isVisible()


def test_archived_toggle_hides_when_emptied_even_if_open(qtbot, rail, fake_core) -> None:
    rail.set_archived_open(True)
    fake_core.archive_session("sess_archived", False)
    qtbot.waitUntil(lambda: rail.archived_count() == 0, timeout=3000)
    assert not rail.archived_button.isVisible()  # no empty "Archived (0)" clutter
    assert rail.archived_open()  # remembered: reopens when something is archived again
    fake_core.archive_session("sess_blank", True)
    qtbot.waitUntil(lambda: rail.archived_count() == 1, timeout=3000)
    assert rail.archived_button.isVisible()
    assert rail.archived_button.accessibleDescription() == "expanded"


def test_header_accessible_text_says_expanded_or_collapsed(qtbot, rail) -> None:
    idx = _header_index(rail, "proj_hypoxia")
    assert idx.data(Qt.ItemDataRole.AccessibleTextRole) == "Hypoxia, 2 sessions, expanded"
    rail.set_project_collapsed("proj_hypoxia", True)
    idx = _header_index(rail, "proj_hypoxia")
    assert idx.data(Qt.ItemDataRole.AccessibleTextRole) == "Hypoxia, 2 sessions, collapsed"


def test_header_double_click_toggles_once(qtbot, rail) -> None:
    idx = _header_index(rail, "proj_hypoxia")
    pos = rail.view.visualRect(idx).center()
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QMouseEvent

    def send(kind: QEvent.Type, ms: int) -> None:
        buttons = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseButtonRelease else Qt.MouseButton.LeftButton
        ev = QMouseEvent(
            kind, QPointF(pos), QPointF(pos), Qt.MouseButton.LeftButton, buttons, Qt.KeyboardModifier.NoModifier
        )
        ev.setTimestamp(ms)
        QApplication.sendEvent(rail.view.viewport(), ev)

    # what Qt 6 delivers for a real double-click: Press, Release, Press, DblClick, Release
    for kind, ms in (
        (QEvent.Type.MouseButtonPress, 10_000),
        (QEvent.Type.MouseButtonRelease, 10_050),
        (QEvent.Type.MouseButtonPress, 10_150),
        (QEvent.Type.MouseButtonDblClick, 10_150),
        (QEvent.Type.MouseButtonRelease, 10_200),
    ):
        send(kind, ms)
    assert rail.is_project_collapsed("proj_hypoxia")  # one toggle, not collapse-and-reopen
    QTest.mouseDClick(rail.view.viewport(), Qt.MouseButton.LeftButton, pos=pos)  # a lone DblClick: no toggle
    assert rail.is_project_collapsed("proj_hypoxia")
    send(QEvent.Type.MouseButtonPress, 20_000)  # a later, separate click toggles again (on release:
    assert rail.is_project_collapsed("proj_hypoxia")  # a press that becomes a drag moves the project)
    send(QEvent.Type.MouseButtonRelease, 20_050)
    assert not rail.is_project_collapsed("proj_hypoxia")


def test_keyboard_context_menu_targets_the_current_row(qtbot, rail, monkeypatch) -> None:
    from PySide6.QtGui import QContextMenuEvent

    built: list[tuple[str, str]] = []
    monkeypatch.setattr(rail, "build_context_menu", lambda sid: built.append(("session", sid)) or _Menu())
    monkeypatch.setattr(rail, "build_project_menu", lambda pid: built.append(("project", pid)) or _Menu())
    rail.select_session("sess_fanout")
    centre = rail.view.viewport().rect().center()
    event = QContextMenuEvent(QContextMenuEvent.Reason.Keyboard, centre, rail.view.mapToGlobal(centre))
    QApplication.sendEvent(rail.view, event)
    assert built == [("session", "sess_fanout")]
    idx = _header_index(rail, "proj_methods")
    rail.view.selectionModel().setCurrentIndex(idx, rail.view.selectionModel().SelectionFlag.NoUpdate)
    QApplication.sendEvent(
        rail.view, QContextMenuEvent(QContextMenuEvent.Reason.Keyboard, centre, rail.view.mapToGlobal(centre))
    )
    assert built[-1] == ("project", "proj_methods")


class _Menu:
    def popup(self, *_a) -> None:
        pass


def test_find_bar_closes_on_escape_in_the_list_and_on_activation(qtbot, hub, rail) -> None:
    rail.open_find()
    QTest.keyClicks(rail.find_bar.field, "lact")
    QTest.keyClick(rail.find_bar.field, Qt.Key.Key_Down)  # focus into the filtered list
    assert rail.find_bar.isVisible()
    QTest.keyClick(rail.view, Qt.Key.Key_Escape)
    assert not rail.find_bar.isVisible() and rail.filter_text() == ""
    # picking a row from the filtered list closes the bar too
    rail.select_session("sess_blank")
    rail.open_find()
    QTest.keyClicks(rail.find_bar.field, "lact")
    rail.view.setFocus()
    row = rail.proxy.row_of("sess_lactate")
    rail.view.setCurrentIndex(rail.proxy.index(row, 0))
    assert hub.active_session_id == "sess_lactate"
    assert not rail.find_bar.isVisible()


def test_find_bar_escape_returns_focus_to_the_list(qtbot, rail) -> None:
    rail.activateWindow()
    rail.open_find()
    if not rail.find_bar.field.hasFocus():
        pytest.skip("offscreen window did not take focus")
    QTest.keyClick(rail.find_bar.field, Qt.Key.Key_Escape)
    assert rail.view.hasFocus()


def test_move_to_project_submenu_moves_the_session(qtbot, rail, fake_core) -> None:
    menu = rail.build_context_menu("sess_blank")
    texts = [a.text() for a in menu.actions() if a.text()]
    assert texts == ["Rename…", "Archive", "Export Share…", "Move to Project", "Mark as unread", "Copy session ID"]
    sub = next(a for a in menu.actions() if a.text() == "Move to Project").menu()
    sub_texts = [a.text() for a in sub.actions() if a.text()]
    assert sub_texts == ["Hypoxia", "Methods", "New Project…", "Remove from Project"]
    assert not next(a for a in sub.actions() if a.text() == "Remove from Project").isEnabled()
    next(a for a in sub.actions() if a.text() == "Methods").trigger()
    qtbot.waitUntil(lambda: rail.model.summary("sess_blank").project_id == "proj_methods", timeout=3000)
    assert ("move_session_to_project", ("sess_blank", "proj_methods")) in fake_core.calls
    assert _header_index(rail, "proj_methods").data(CountRole) == 2
    menu.deleteLater()

    menu = rail.build_context_menu("sess_blank")
    sub = next(a for a in menu.actions() if a.text() == "Move to Project").menu()
    current = next(a for a in sub.actions() if a.text() == "Methods")
    assert current.isChecked() and not current.isEnabled()
    next(a for a in sub.actions() if a.text() == "Remove from Project").trigger()
    qtbot.waitUntil(lambda: rail.model.summary("sess_blank").project_id is None, timeout=3000)
    menu.deleteLater()


def test_new_project_dialog_creates_and_files(qtbot, rail, fake_core) -> None:
    dlg = rail.prompt_new_project("sess_blank")
    assert isinstance(dlg, QInputDialog) and dlg.objectName() == "NewProjectDialog"
    dlg.setTextValue("  Imaging ")
    dlg.accept()
    qtbot.waitUntil(lambda: rail.model.summary("sess_blank").project_name == "Imaging", timeout=3000)
    assert any(p.name == "Imaging" for p in rail.projects())
    dup = rail.prompt_new_project()
    dup.setTextValue("imaging")  # duplicate label: the core refuses, the rail says why
    dup.accept()
    qtbot.waitUntil(lambda: bool(rail.last_error), timeout=3000)
    assert "already exists" in rail.last_error


def test_project_menu_rename_and_delete_keep_sessions(qtbot, rail, fake_core) -> None:
    menu = rail.build_project_menu("proj_hypoxia")
    assert [a.text() for a in menu.actions()] == ["Rename Project…", "Access Contracts…", "Delete Project…"]
    menu.deleteLater()
    dlg = rail.prompt_rename_project("proj_hypoxia")
    assert dlg.textValue() == "Hypoxia"
    dlg.setTextValue("Low oxygen")
    dlg.accept()
    qtbot.waitUntil(lambda: ("header", "Low oxygen") in _rows(rail), timeout=3000)

    box = rail.delete_project("proj_hypoxia")
    assert isinstance(box, QMessageBox)
    assert (
        box.text()
        == "Delete project \u201cLow oxygen\u201d? Its 2 sessions move out of the project; nothing is deleted."
    )
    next(b for b in box.buttons() if b.text() == "Delete Project").click()
    qtbot.waitUntil(lambda: all(r[1] != "Low oxygen" for r in _rows(rail)), timeout=3000)
    qtbot.waitUntil(lambda: rail.model.summary("sess_lactate").project_id is None, timeout=3000)
    assert {"sess_lactate", "sess_fanout"} <= set(rail.visible_session_ids())


def test_project_access_contracts_dialog_grants_to_the_project(qtbot, rail, fake_core, tmp_path) -> None:
    dlg = rail.open_project_contracts("proj_hypoxia")
    assert dlg is not None and dlg.windowTitle().endswith("Hypoxia")
    section = dlg.section
    assert section.scope == "project"
    target = tmp_path / "notes.txt"
    target.write_text("x", encoding="utf-8")
    section.choose_file = lambda: str(target)
    section.grant_file_button.click()
    qtbot.waitUntil(lambda: section.table.topLevelItemCount() == 1, timeout=3000)
    assert section.table.topLevelItem(0).text(1) == "Read only"
    assert [c.path for c in fake_core.list_access_contracts("proj_hypoxia", scope="project")] == [str(target)]
    assert fake_core.list_access_contracts("proj_hypoxia") == []
    dlg.close()


def test_logo_click_and_meter_click_are_relayed(qtbot, rail) -> None:
    fired = []
    rail.newSessionRequested.connect(lambda: fired.append(True))
    rail.header.new_session_button.click()
    assert fired == [True]
    usage = []
    rail.usageRequested.connect(lambda: usage.append(True))
    rail.header.usageRequested.emit()
    assert usage == [True]


def test_archive_active_session_moves_selection(qtbot, hub, rail, fake_core) -> None:
    rail.select_session("sess_fanout")
    ids = rail.visible_session_ids()
    expected_next = ids[ids.index("sess_fanout") + 1]
    rail.archive_session("sess_fanout")
    qtbot.waitUntil(lambda: "sess_fanout" not in rail.visible_session_ids(), timeout=3000)
    assert hub.active_session_id == expected_next
    assert ("archive_session", ("sess_fanout", True)) in fake_core.calls


def test_rename_via_dialog(qtbot, rail) -> None:
    dlg = rail.prompt_rename("sess_blank")
    assert isinstance(dlg, QInputDialog)
    dlg.setTextValue("  Plate reader QC  ")
    dlg.accept()
    qtbot.waitUntil(lambda: rail.model.summary("sess_blank").title == "Plate reader QC", timeout=3000)


def test_context_menu_actions(qtbot, rail) -> None:
    menu = rail.build_context_menu("sess_lactate")
    texts = [a.text() for a in menu.actions() if a.text()]
    assert texts == ["Rename…", "Archive", "Export Share…", "Move to Project", "Mark as unread", "Copy session ID"]
    next(a for a in menu.actions() if a.text() == "Mark as unread").trigger()
    assert _row_data(rail, "sess_lactate", UnreadRole)
    menu.deleteLater()


def test_a_question_asked_in_chat_needs_no_rail_indicator(qtbot, rail) -> None:
    # sess_question's model asked in plain chat (no ask_user picker): an idle session, nothing to flag
    qtbot.waitUntil(lambda: rail.model.summary("sess_question") is not None, timeout=3000)
    assert rail.model.status_label("sess_question") is None
    assert not _row_data(rail, "sess_question", RunningRole) and not _row_data(rail, "sess_question", FailedRole)


def test_running_then_unread_for_background_session(qtbot, hub, fake_core_factory, make_window, kit, shot) -> None:
    core = fake_core_factory(delay_scale=0.5)
    w = make_window(core)
    w.show()
    qtbot.waitUntil(lambda: w.rail.loaded and bool(hub.active_session_id), timeout=5000)
    w.show_session("sess_question")
    core.send_message("sess_lactate", "refit the growth curves")
    qtbot.waitUntil(lambda: bool(_row_data(w.rail, "sess_lactate", RunningRole)), timeout=3000)
    assert w.rail._spinner.isActive()
    qtbot.wait(200)
    shot(w.rail, "shell_rail_running")
    qtbot.waitUntil(lambda: not _row_data(w.rail, "sess_lactate", RunningRole), timeout=15000)
    assert _row_data(w.rail, "sess_lactate", UnreadRole)
    shot(w.rail, "shell_rail_unread")
    w.show_session("sess_lactate")
    assert not _row_data(w.rail, "sess_lactate", UnreadRole)


def test_failed_turn_shows_failed_indicator(qtbot, hub, rail, fake_core) -> None:
    fake_core.send_message("sess_blank", "this will fail")
    qtbot.waitUntil(lambda: bool(_row_data(rail, "sess_blank", FailedRole)), timeout=5000)


def test_model_ignores_children_and_stale_polls() -> None:
    m = SessionListModel()
    assert not m.upsert(SessionSummary(id="c1", title="child", parent_session_id="p"))
    assert m.upsert(SessionSummary(id="s1", title="one"))
    snap = m.turn_seq_snapshot()
    m.set_turn_state(TurnStatus("s1", "running"))  # live update after the poll started
    m.prime_turn_states({"s1": TurnStatus("s1", "idle")}, snap)  # stale poll result
    assert m.is_running("s1")
    m.set_turn_state(TurnStatus("s1", "idle"))
    assert not m.is_running("s1")
    m.upsert(SessionSummary(id="s1", title="one", unread=True))
    assert m.is_unread("s1")
    m.set_unread("s1", False)
    assert not m.is_unread("s1")


def test_session_tokens_text_is_compact_and_blank_when_unknown() -> None:
    def text(n):
        return session_tokens_text(SessionSummary(id="s", title="t", tokens_total=n))

    assert text(None) == "" and text(0) == ""
    assert text(834) == "834 tok"
    assert text(41_200) == "41k tok"
    assert text(1_208_340) == "1.2M tok"
    assert text(12_500_000) == "12M tok"


def test_session_row_shows_tokens_not_money(qtbot, rail) -> None:
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtWidgets import QStyleOptionViewItem

    drawn: list[str] = []

    class _Recorder(QPainter):
        def drawText(self, *args):  # noqa: N802 - Qt override
            drawn.extend(a for a in args if isinstance(a, str))
            return super().drawText(*args)

    idx = next(
        rail.proxy.index(r, 0)
        for r in range(rail.proxy.rowCount())
        if rail.proxy.index(r, 0).data(IdRole) == "sess_fanout"
    )
    view = rail.view
    opt = QStyleOptionViewItem()
    opt.initFrom(view)
    opt.widget = view
    opt.rect = view.visualRect(idx)
    image = QImage(max(1, opt.rect.right() + 1), max(1, opt.rect.bottom() + 1), QImage.Format.Format_ARGB32)
    painter = _Recorder(image)
    try:
        view.itemDelegate().paint(painter, opt, idx)
    finally:
        painter.end()
    sub = " ".join(drawn)
    assert "1.2M tok" in sub
    assert "$" not in sub
    tip = _row_data(rail, "sess_fanout", Qt.ItemDataRole.ToolTipRole)
    assert "Tokens: 1,208,340" in tip and "Cost: $1.37" in tip


# ---------------------------------------------------------------------------------- notifications


@pytest.fixture
def window(qtbot, hub, fake_core, make_window):
    w = make_window(fake_core)
    w.show()
    qtbot.waitUntil(lambda: w.rail.loaded and bool(hub.active_session_id), timeout=5000)
    return w


def test_turn_finished_and_failed_notify_when_inactive(qtbot, hub, fake_core, window, kit) -> None:
    fake_core.send_message("sess_lactate", "refit please")
    qtbot.waitUntil(lambda: any(t.kind == "turn_finished" for t in kit.toasts), timeout=8000)
    toast = next(t for t in kit.toasts if t.kind == "turn_finished")
    assert toast.session_id == "sess_lactate" and toast.body == "Lactate shift under hypoxia"
    fake_core.send_message("sess_blank", "make it fail")
    qtbot.waitUntil(lambda: any(t.kind == "turn_failed" for t in kit.toasts), timeout=8000)
    assert next(t for t in kit.toasts if t.kind == "turn_failed").critical


def test_no_notifications_while_window_active(qtbot, hub, fake_core, window, kit, recorder) -> None:
    kit.window_active = True
    fake_core.send_message("sess_lactate", "refit please")
    qtbot.waitUntil(lambda: recorder.turn_states("sess_lactate")[-1:] == ["idle"], timeout=8000)
    qtbot.wait(50)
    assert kit.toasts == []


def test_a_question_in_chat_notifies_as_a_finished_turn(qtbot, hub, fake_core, window, kit) -> None:
    fake_core.send_message("sess_blank", "ask me a question")
    qtbot.waitUntil(lambda: any(t.kind == "turn_finished" for t in kit.toasts), timeout=8000)
    assert not any(t.kind == "ask_user" for t in kit.toasts)  # no ask_user toast kind any more


def test_child_finished_coalesces_and_core_summary_wins(qtbot, hub, window, kit, monkeypatch) -> None:
    monkeypatch.setattr(notifier_mod, "CHILD_COALESCE_MS", 50)

    def child(cid: str, status: str, depth: int = 1) -> ChildSummary:
        return ChildSummary(
            id=cid, parent_id="sess_lactate", root_id="sess_lactate", title=cid, status=status, depth=depth
        )

    n = window.notifier
    n._on_child_finished("sess_lactate", child("a", "completed"))
    n._on_child_finished("sess_lactate", child("b", "failed"))
    n._on_child_finished("sess_lactate", child("g", "completed", depth=2))  # grandchild: ignored
    qtbot.waitUntil(lambda: any(t.kind == "child_finished" for t in kit.toasts), timeout=2000)
    (toast,) = [t for t in kit.toasts if t.kind == "child_finished"]
    assert toast.title == "2 subagents finished (1 failed)" and toast.critical

    kit.toasts.clear()
    n._on_child_finished("sess_lactate", child("c", "completed"))
    hub.post("notification", Notification("sess_lactate", "child_finished", "Fan-out finished — 6 completed"))
    qtbot.wait(200)
    assert [t.title for t in kit.toasts] == ["Fan-out finished — 6 completed"]


def test_live_fanout_produces_one_child_toast_from_core(qtbot, hub, fake_core, window, kit, monkeypatch) -> None:
    monkeypatch.setattr(notifier_mod, "CHILD_COALESCE_MS", 5000)  # the core's own summary arrives first
    fake_core.send_message("sess_blank", "fan out the screen")
    qtbot.waitUntil(lambda: any(t.kind == "turn_finished" for t in kit.toasts), timeout=20000)
    child_toasts = [t for t in kit.toasts if t.kind == "child_finished"]
    assert len(child_toasts) == 1 and child_toasts[0].title.startswith("Fan-out finished")


def test_toast_click_selects_session(qtbot, hub, window) -> None:
    n = window.notifier
    n.show(notifier_mod.Toast("sess_lactate", "turn_finished", "Turn finished", "x"), force=True)
    n._on_message_clicked()
    assert hub.active_session_id == "sess_lactate"


def test_fallback_display_without_tray(qtbot, hub, fake_core, kit) -> None:
    w = kit.make(fake_core, hub, notification_sink=None, is_window_active=lambda: False)  # no sink, no tray
    w.show()
    assert w.notifier.tray is None
    shown = w.notifier.show(notifier_mod.Toast("sess_lactate", "x", "Job finished", "Lactate"))
    assert shown and "Job finished" in w.last_status_message


def test_notifier_handles_failed_turn_state_direct(qtbot, hub, window, kit) -> None:
    n = window.notifier
    n._on_turn(TurnStatus("sess_lactate", "running"))
    n._on_turn(TurnStatus("sess_lactate", "failed", error="provider 500"))
    assert kit.toasts[-1].kind == "turn_failed" and "provider 500" in kit.toasts[-1].body

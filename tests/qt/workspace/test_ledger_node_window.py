"""Ledger node window (LEFT-click), right-click menu, and the Ask / Jump / Fork wiring into the chat.

Screenshots go to ``$SCIGENT_QT_SHOTS`` (the ``shot`` fixture).
"""

from __future__ import annotations

from typing import Any

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication, QWidget

from scigent.platforms.qt import contracts as c
from scigent.platforms.qt.chat.view import ChatView
from scigent.platforms.qt.workspace import ledger_actions as actions
from scigent.platforms.qt.workspace.ledger_node_window import (
    LedgerNodeWindow,
    open_ledger_node_window,
    open_windows,
    preview_path,
    relative_time,
)

WAIT_MS = 8000
SID = "sess_lactate"


def _ledger(core: Any, sid: str = SID) -> c.Ledger:
    return core.inner.get_ledger(sid)


def _node(ledger: c.Ledger, pred: Any) -> c.LedgerNode:
    return next(n for n in ledger.nodes if pred(n))


@pytest.fixture
def chat(qtbot, core, hub) -> ChatView:
    view = ChatView(core, hub)
    view.transcript.lightbox_enabled = False
    qtbot.addWidget(view)
    view.resize(900, 700)
    view.show()
    qtbot.waitExposed(view)
    hub.set_active_session(SID)
    qtbot.waitUntil(lambda: not view.transcript.loading, timeout=WAIT_MS)
    return view


# ------------------------------------------------------------------------------------------ window
def test_node_window_shows_the_full_node_provenance_and_subtree(qtbot, core, hub, shot) -> None:
    hub.set_active_session(SID)
    ledger = _ledger(core)
    goal = _node(ledger, lambda n: n.kind == "goal")
    win = open_ledger_node_window(core, hub, ledger, goal)
    qtbot.addWidget(win)
    assert isinstance(win, LedgerNodeWindow) and win.isWindow() and not win.isModal()
    qtbot.waitExposed(win)
    assert win.title_label.text() == goal.title
    assert win.detail.toPlainText() == goal.detail
    assert win.prov_fields["source"].text() == "You"
    assert win.prov_fields["ref"].text() == goal.source_ref
    assert win.prov_fields["turn"].text() == "1" and win.prov_fields["message"].text() == str(goal.message_id)
    assert win.prov_fields["created"].text() and win.prov_fields["updated"].text()
    # Subtree: every descendant, nested (the artifact sits under the current finding).
    subtree = ledger.subtree(goal.node_id)
    count = 0
    stack = [win.subtree.topLevelItem(i) for i in range(win.subtree.topLevelItemCount())]
    while stack:
        item = stack.pop()
        count += 1
        stack.extend(item.child(i) for i in range(item.childCount()))
    assert count == len(subtree) and count >= 6
    assert win.fork_button.isEnabled() and win.jump_button.isEnabled() and win.ask_button.isEnabled()
    assert win.status_button.text() == "Mark resolved"
    shot(win, "ledger_node_window_goal")

    # A second open of the same node raises the same window; another node gets its own window.
    assert open_ledger_node_window(core, hub, ledger, goal) is win
    fact = _node(ledger, lambda n: n.kind == "fact" and n.status == "active" and n.source_kind == "turn")
    other = open_ledger_node_window(core, hub, ledger, fact, parent=win)
    qtbot.addWidget(other)
    assert other is not win and len(open_windows()) >= 2
    assert goal.title[:20] in other.breadcrumb.text()  # ancestors as a breadcrumb
    shot(other, "ledger_node_window_fact_with_artifact")


def test_node_window_superseded_links_to_replacement(qtbot, core, hub, shot) -> None:
    ledger = _ledger(core)
    old = _node(ledger, lambda n: n.status == "superseded")
    win = open_ledger_node_window(core, hub, ledger, old)
    qtbot.addWidget(win)
    assert not win.superseded_note.isHidden()
    assert old.superseded_by in win.superseded_note.text()
    assert not win.status_button.isEnabled() and win.status_button.text() == "Superseded"
    win._open_link(f"node:{old.superseded_by}")
    replacement = [w for w in open_windows() if w.node_id == old.superseded_by]
    assert replacement
    shot(win, "ledger_node_window_superseded")


def test_status_toggle_goes_through_the_core_and_the_window_follows(qtbot, core, hub) -> None:
    ledger = _ledger(core)
    q = _node(ledger, lambda n: n.kind == "question")
    win = open_ledger_node_window(core, hub, ledger, q)
    qtbot.addWidget(win)
    win.status_button.click()
    qtbot.waitUntil(lambda: win.status_button.text() == "Reopen", timeout=WAIT_MS)
    assert core.inner.get_ledger_node(SID, q.node_id).status == "resolved"
    assert [m for m, _t in core.calls if m == "set_ledger_node_status"] == ["set_ledger_node_status"]
    win.status_button.click()
    qtbot.waitUntil(lambda: win.status_button.text() == "Mark resolved", timeout=WAIT_MS)
    assert core.inner.get_ledger_node(SID, q.node_id).status == "active"


def test_window_reloads_on_ledger_change(qtbot, core, hub) -> None:
    hub.set_active_session(SID)
    ledger = _ledger(core)
    goal = _node(ledger, lambda n: n.kind == "goal")
    win = open_ledger_node_window(core, hub, ledger, goal)
    qtbot.addWidget(win)
    before = len(ledger.subtree(goal.node_id))
    core.inner.add_ledger_node(SID, title="Late note", parent_id=goal.node_id)  # posts workspaceChanged(ledger)
    qtbot.waitUntil(lambda: len(win.ledger.subtree(goal.node_id)) == before + 1, timeout=WAIT_MS)
    assert "Late note" in [n.title for n, _d in win.ledger.subtree(goal.node_id)]


# ------------------------------------------------------------------------------------------ menu
def test_right_click_menu_entries_and_gating(qtbot, core, hub, shot) -> None:
    host = QWidget()
    qtbot.addWidget(host)
    ledger = _ledger(core)
    goal = _node(ledger, lambda n: n.kind == "goal")
    menu = actions.build_ledger_node_menu(core, hub, ledger, goal, host)
    texts = [a.text() for a in menu.actions() if not a.isSeparator()]
    assert texts[:3] == [actions.FORK_TEXT, actions.ASK_TEXT, actions.JUMP_TEXT]
    assert all(a.isEnabled() for a in menu.actions() if not a.isSeparator())
    menu.popup(QPoint(40, 40))
    qtbot.waitExposed(menu)
    shot(menu, "ledger_node_context_menu")
    menu.close()

    # Unanchored node: no fork, no jump (tooltips say why); ask still works.
    bare = c.LedgerNode(
        node_id="00000000aa", parent_id=None, kind="note", status="active", title="Loose note", detail="",
        source_kind="user", source_ref=None, session_id=SID, turn_id=None, message_id=None, message_uuid=None,
        created_at=0.0, updated_at=0.0,
    )  # fmt: skip
    m2 = actions.build_ledger_node_menu(core, hub, ledger, bare, host)
    fork, ask, jump = (a for a in m2.actions() if not a.isSeparator() and a.text() != actions.COPY_REF_TEXT)
    assert not fork.isEnabled() and fork.toolTip() == actions.UNANCHORED_REASON
    assert not jump.isEnabled() and ask.isEnabled()

    # A delegated worker's ledger: fork disabled with the ledger's reason.
    blocked = c.Ledger(SID, 1, (goal,), forkable=False, fork_block_reason=c.LEDGER_FORK_BLOCK_DELEGATE)
    m3 = actions.build_ledger_node_menu(core, hub, blocked, goal, host)
    fork3 = next(a for a in m3.actions() if a.text() == actions.FORK_TEXT)
    assert not fork3.isEnabled() and fork3.toolTip() == c.LEDGER_FORK_BLOCK_DELEGATE

    m4 = actions.build_ledger_node_menu(core, hub, ledger, goal, host)
    next(a for a in m4.actions() if a.text() == actions.COPY_REF_TEXT).trigger()
    assert QApplication.clipboard().text() == f"@ledger:{goal.node_id}"


# ------------------------------------------------------------------------------------------ actions → chat
def test_ask_about_this_inserts_the_ref_token_in_the_composer(qtbot, core, hub, chat, recorder, shot) -> None:
    ledger = _ledger(core)
    fact = _node(ledger, lambda n: n.kind == "fact" and n.status == "active" and n.source_kind == "turn")
    chat.composer.edit.setPlainText("Why is")
    chat.composer.edit.moveCursor(chat.composer.edit.textCursor().MoveOperation.End)
    menu = actions.build_ledger_node_menu(core, hub, ledger, fact, chat)
    next(a for a in menu.actions() if a.text() == actions.ASK_TEXT).trigger()
    assert recorder.named("ledgerAskRequested") == [(SID, fact.node_id)]
    assert chat.composer.edit.toPlainText() == f"Why is @ledger:{fact.node_id} "
    # Asking again does not duplicate the token.
    actions.ask_about_node(hub, ledger, fact)
    assert chat.composer.edit.toPlainText().count(f"@ledger:{fact.node_id}") == 1
    shot(chat, "ledger_ask_about_this_composer")

    # Sending carries the token verbatim (the core resolves it: kernel.ledger_refs).
    chat.composer.submit()
    qtbot.waitUntil(lambda: any(call[0] == "send_message" for call in core.inner.calls), timeout=WAIT_MS)
    sent = next(call for call in core.inner.calls if call[0] == "send_message")
    assert f"@ledger:{fact.node_id}" in sent[1][1]


def test_ask_from_another_session_switches_the_chat(qtbot, core, hub, chat) -> None:
    other = _ledger(core, "sess_question")
    q = _node(other, lambda n: n.kind == "question")
    actions.ask_about_node(hub, other, q)
    assert hub.active_session_id == "sess_question" and chat.session_id == "sess_question"
    assert f"@ledger:{q.node_id}" in chat.composer.edit.toPlainText()


def test_jump_to_turn_scrolls_and_outlines_the_anchor_message(qtbot, core, hub, chat, shot) -> None:
    ledger = _ledger(core)
    first = _node(ledger, lambda n: n.kind == "goal")
    assert chat.transcript.stuck_to_bottom
    with qtbot.waitSignal(chat.transcript.jumpFinished, timeout=WAIT_MS) as blocker:
        actions.jump_to_node(hub, ledger, first)
    assert blocker.args == [SID, True]
    key = f"msg_{first.message_id:05d}"
    assert chat.transcript.flashed_key == key and not chat.transcript.stuck_to_bottom
    idx = chat.transcript.model_.index_for_id(key)
    rect = chat.transcript.visualRect(idx)
    assert chat.transcript.viewport().rect().intersects(rect)
    shot(chat, "ledger_jump_to_turn")


def test_jump_pages_older_until_found(qtbot, core, hub, chat) -> None:
    chat.transcript.page_size = 2
    chat.transcript.reload()
    qtbot.waitUntil(lambda: not chat.transcript.loading, timeout=WAIT_MS)
    assert chat.transcript.has_more_older
    first_id = core.inner.load_transcript(SID, limit=200).items[0].id
    msg = int(first_id.split("_")[1])
    assert chat.transcript.item_key_for_message(msg) is None
    with qtbot.waitSignal(chat.transcript.jumpFinished, timeout=WAIT_MS) as blocker:
        chat.transcript.jump_to_message(msg)
    assert blocker.args == [SID, True] and chat.transcript.flashed_key == first_id


def test_jump_to_an_unknown_message_reports_not_found(qtbot, core, hub, chat) -> None:
    with qtbot.waitSignal(chat.transcript.jumpFinished, timeout=WAIT_MS) as blocker:
        hub.request_jump_to_turn(SID, 9, 99_999)
    assert blocker.args == [SID, False]
    qtbot.waitUntil(lambda: bool(chat.toasts.toasts), timeout=WAIT_MS)


def test_fork_from_here_opens_the_new_session(qtbot, core, hub, chat, recorder, shot) -> None:
    sid = core.inner.create_session().id
    for text in ("Load the plate-reader export.", "Now compare lactate across conditions."):
        core.inner.send_message(sid, text)
        assert core.inner.wait_quiet(10.0)
    hub.set_active_session(sid)
    qtbot.waitUntil(lambda: chat.session_id == sid and not chat.transcript.loading, timeout=WAIT_MS)
    ledger = _ledger(core, sid)
    first = ledger.nodes[0]
    assert first.turn_id == 1  # ledger v2 records no goal node per turn: the turn's first node anchors
    win = open_ledger_node_window(core, hub, ledger, first, parent=chat)
    qtbot.addWidget(win)
    win.fork_button.click()
    qtbot.waitUntil(lambda: hub.active_session_id not in ("", sid), timeout=WAIT_MS)
    new_sid = hub.active_session_id
    assert ("fork_from_ledger_node", (sid, first.node_id)) in core.inner.calls
    qtbot.waitUntil(lambda: chat.session_id == new_sid and not chat.transcript.loading, timeout=WAIT_MS)
    users = [r for r in chat.transcript.model_.rows() if isinstance(r.item, c.UserText)]
    assert len(users) == 1  # cut at the end of the node's turn
    # the fork keeps the first turn's nodes (e.g. the figure that turn wrote, a file artifact)
    first_turn = [n.node_id for n in ledger.nodes if n.turn_id == 1]
    assert [n.node_id for n in core.inner.get_ledger(new_sid).nodes] == first_turn
    assert first_turn[0] == first.node_id
    qtbot.waitUntil(lambda: "Forked" in win.message.text(), timeout=WAIT_MS)
    shot(win, "ledger_node_window_after_fork")
    shot(chat, "ledger_forked_session_chat")


def test_fork_failure_is_shown_in_the_window(qtbot, core, hub) -> None:
    child_id = next(ch.id for ch in core.inner.list_children("sess_fanout"))
    goal = _node(_ledger(core), lambda n: n.kind == "goal")
    fake_child_ledger = c.Ledger(child_id, 1, (goal,))  # pretend forkable so the core refuses it
    win = open_ledger_node_window(core, hub, fake_child_ledger, goal)
    qtbot.addWidget(win)
    win.fork()
    qtbot.waitUntil(lambda: "Could not fork" in win.message.text(), timeout=WAIT_MS)
    assert hub.active_session_id != child_id
    qtbot.waitUntil(lambda: win.fork_button.isEnabled(), timeout=WAIT_MS)  # retry is possible again


def _artifact(base: c.Ledger, node_id: str, title: str, detail: str, source_kind: str = "file") -> c.LedgerNode:
    goal = _node(base, lambda n: n.kind == "goal")
    return c.LedgerNode(
        node_id=node_id,
        parent_id=goal.node_id,
        kind="artifact",
        status="active",
        title=title,
        detail=detail,
        source_kind=source_kind,
        source_ref=f"file:{detail}" if source_kind == "file" else None,
        session_id=SID,
        turn_id=goal.turn_id,
        message_id=goal.message_id,
        message_uuid=None,
        created_at=goal.created_at,
        updated_at=goal.updated_at,
    )


def test_artifact_node_previews_a_workspace_image_and_hides_a_title_only_detail(qtbot, core, hub, tmp_path) -> None:
    """Any ``artifact`` node whose detail line 1 is an image INSIDE the workspace previews it, whatever
    wrote the node (the turn-end file scan, the agent's ``ledger`` tool); the file is resolved through
    ``core.file_path`` off the GUI thread."""
    from PySide6.QtGui import QColor, QImage

    base = _ledger(core)
    by_scan = _artifact(base, "f1f1f1f1f1", "Growth curves", "figures/growth_curve.png\nscanned at turn end")
    by_agent = _artifact(base, "f2f2f2f2f2", "Pathway", "figures/pathway.svg", source_kind="turn")
    outside_png = tmp_path / "volcano.png"  # a real image, but not a workspace file: never previewed
    img = QImage(40, 30, QImage.Format.Format_RGB32)
    img.fill(QColor("#336699"))
    assert img.save(str(outside_png), "PNG")
    outside = _artifact(base, "f3f3f3f3f3", "Volcano", str(outside_png), source_kind="turn")
    table = _artifact(base, "f4f4f4f4f4", "Table", "analysis/results.csv")
    same = c.LedgerNode(
        node_id="e1e1e1e1e1",
        parent_id=by_scan.parent_id,
        kind="note",
        status="active",
        title="Same text",
        detail="Same text",
        source_kind="user",
        source_ref=None,
        session_id=SID,
        turn_id=by_scan.turn_id,
        message_id=by_scan.message_id,
        message_uuid=None,
        created_at=by_scan.created_at,
        updated_at=by_scan.updated_at,
    )
    assert preview_path(by_scan) == "figures/growth_curve.png" and preview_path(table) is None
    assert preview_path(same) is None
    ledger = c.Ledger(SID, base.revision, (*base.nodes, by_scan, by_agent, outside, table, same))
    win = open_ledger_node_window(core, hub, ledger, by_scan)
    qtbot.addWidget(win)
    qtbot.waitUntil(lambda: not win.preview.isHidden(), timeout=WAIT_MS)
    assert win.preview.pixmap() is not None and not win.preview.pixmap().isNull()
    assert win.prov_fields["source"].text() == "Workspace file"
    agent = open_ledger_node_window(core, hub, ledger, by_agent)
    qtbot.addWidget(agent)
    qtbot.waitUntil(lambda: not agent.preview.isHidden(), timeout=WAIT_MS)
    away = open_ledger_node_window(core, hub, ledger, outside)
    qtbot.addWidget(away)
    qtbot.wait(300)
    assert away.preview.isHidden()  # outside the workspace: file_path refuses it
    other = open_ledger_node_window(core, hub, ledger, same)
    qtbot.addWidget(other)
    assert other.preview.isHidden() and other.detail.isHidden()  # detail == title: not shown twice
    assert not core.violations  # file resolution ran off the GUI thread


# ------------------------------------------------------------------------------------------ fold groups
def _group(ledger: c.Ledger) -> c.LedgerNode:
    return _node(ledger, lambda n: n.kind == "group")


def test_group_window_lists_the_folded_steps_in_order(qtbot, core, hub, shot) -> None:
    hub.set_active_session(SID)
    ledger = _ledger(core)
    group = _group(ledger)
    members = ledger.members(group.node_id)
    win = open_ledger_node_window(core, hub, ledger, group)
    qtbot.addWidget(win)
    qtbot.waitExposed(win)
    assert win.windowTitle().startswith("Folded steps · ") and "FOLDED STEPS" in win.kind_badge.text()
    assert win.prov_fields["source"].text().startswith("Folded by the ledger")
    assert not win.folded.isHidden() and win.subtree.isHidden()
    assert win.folded_label.text().startswith(f"Folded steps ({len(members)}, oldest first)")
    assert win.folded_member_ids() == [m.node_id for m in members]
    first = win.folded.topLevelItem(0)
    m0 = members[0]
    assert [first.text(i) for i in range(4)] == [m0.kind, m0.title, m0.status, f"turn {m0.turn_id}"]
    assert first.text(4) == relative_time(m0.created_at)
    assert not win.status_button.isEnabled() and win.status_button.text() == "Folded"
    assert win.fork_button.isEnabled() and win.jump_button.isEnabled()  # anchored at its first member
    shot(win, "ledger_node_window_folded_steps")


def test_folded_step_opens_on_activate_and_jumps_from_its_row(qtbot, core, hub, recorder) -> None:
    ledger = _ledger(core)
    group = _group(ledger)
    members = ledger.members(group.node_id)
    win = open_ledger_node_window(core, hub, ledger, group)
    qtbot.addWidget(win)
    second = win.folded.topLevelItem(1)
    win.folded.itemActivated.emit(second, 1)  # double-click / Enter
    opened = [w for w in open_windows() if w.node_id == members[1].node_id]
    assert opened and opened[0].title_label.text() == members[1].title
    for w in opened:
        qtbot.addWidget(w)

    jump = win.folded.itemWidget(win.folded.topLevelItem(2), 5)
    assert jump.text() == "Jump" and jump.isEnabled()
    jump.click()
    m2 = members[2]
    assert recorder.named("jumpToTurnRequested")[-1] == (SID, m2.turn_id, m2.message_id)


def test_parent_window_nests_folded_members_under_their_group(qtbot, core, hub) -> None:
    ledger = _ledger(core)
    group = _group(ledger)
    goal = _node(ledger, lambda n: n.node_id == group.parent_id)
    win = open_ledger_node_window(core, hub, ledger, goal)
    qtbot.addWidget(win)
    tops = {
        win.subtree.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole): win.subtree.topLevelItem(i)
        for i in range(win.subtree.topLevelItemCount())
    }
    assert group.node_id in tops
    members = ledger.members(group.node_id)
    assert not any(m.node_id in tops for m in members)
    group_item = tops[group.node_id]
    assert [group_item.child(i).data(0, Qt.ItemDataRole.UserRole) for i in range(group_item.childCount())] == [
        m.node_id for m in members
    ]


def test_ledger_panel_left_and_right_click_use_these_builders(qtbot, core, hub, make_panel) -> None:
    """The qt-graph panel's mouse model reaches this module (LEFT = window, RIGHT = menu)."""
    from scigent.platforms.qt.workspace.ledger import LedgerPanel

    panel = make_panel(LedgerPanel)
    qtbot.waitUntil(lambda: panel.ledger is not None and bool(panel.visible_node_ids()), timeout=WAIT_MS)
    nid = panel.visible_node_ids()[0]
    win = panel.open_node_window(nid)
    qtbot.addWidget(win)
    assert isinstance(win, LedgerNodeWindow) and win.node_id == nid
    shown: list[Any] = []
    panel.exec_menu = lambda menu, pos: shown.append(menu)
    panel.show_node_menu(nid, QPoint(10, 10))
    assert shown and [a.text() for a in shown[0].actions()][:3] == [
        actions.FORK_TEXT,
        actions.ASK_TEXT,
        actions.JUMP_TEXT,
    ]
    assert Qt.WindowType.Window & win.windowFlags()


# ------------------------------------------------------------------------------------------ ledger v2
class _UnitsCore:
    def __init__(self, ledger: Any) -> None:
        self.ledger = ledger

    def get_ledger(self, session_id: str) -> Any:
        return self.ledger


def test_a_unit_node_window_hosts_the_unit_view_with_the_contract_subtree(qtbot, hub, shot) -> None:
    from qt.workspace.ledger_v2_support import C1, K1, K2, K3, R1, R2, UNIT, V2, units_nodes, v2_ledger

    from scigent.platforms.qt.workspace.ledger_unit_view import LedgerUnitView

    ledger = v2_ledger(units_nodes())
    unit = ledger.node(UNIT)
    win = open_ledger_node_window(_UnitsCore(ledger), hub, ledger, unit)
    qtbot.addWidget(win)
    qtbot.waitExposed(win)
    assert isinstance(win.unit_view, LedgerUnitView) and win.unit_view.isVisible()
    assert not win.unit_view.live  # the window feeds it
    assert not win.folded.isVisible() and not win.subtree.isVisible()
    qtbot.waitUntil(lambda: bool(win.unit_view.view.items_by_id), timeout=3000)
    assert set(win.unit_view.visible_node_ids()) == {C1, V2, K1, K2, K3, R1, R2}
    assert win.status_button.text() == "Closed" and not win.status_button.isEnabled()
    assert "CONTRACT · CLOSED" in win.kind_badge.text()
    assert "Unmet" in win.verdict_label.text() and not win.verdict_history.isVisible()
    # a newer ledger read reaches the hosted view
    win.set_ledger(v2_ledger(units_nodes(), revision=2))
    assert win.unit_view.ledger.revision == 2
    shot(win, "ledger_unit_node_window")


def test_a_criterion_window_shows_its_verdict_reason_and_history(qtbot, hub) -> None:
    from qt.workspace.ledger_v2_support import K2, K3, units_nodes, v2_ledger

    from scigent.platforms.qt.workspace.ledger_node_window import verdict_history_rows

    ledger = v2_ledger(units_nodes())
    win = open_ledger_node_window(_UnitsCore(ledger), hub, ledger, ledger.node(K2))
    qtbot.addWidget(win)
    qtbot.waitExposed(win)
    text = win.verdict_label.text()
    assert "Unmet" in text and "no test ran" in text
    assert theme_dot("unmet") in text
    rows = verdict_history_rows(ledger, K2)
    assert rows[0].startswith("unmet · contract check") and rows[1].startswith("unknown · evidence check")
    assert win.verdict_history.isVisible() and win.verdict_history.text().splitlines()[1:] == rows
    assert win.unit_view is None  # only units host the graph
    # verdicts are not subtree rows
    assert win.subtree.topLevelItemCount() == 0
    pending = open_ledger_node_window(_UnitsCore(ledger), hub, ledger, ledger.node(K3))
    qtbot.addWidget(pending)
    assert "Pending check" in pending.verdict_label.text() and not pending.verdict_history.isVisible()


def theme_dot(verdict: str) -> str:
    from scigent.platforms.qt.rendering import theme

    return theme.ledger_verdict_dot_color(verdict).name()

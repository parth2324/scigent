"""Child page relay box, subagent Stop and the absence of Resume (FakeCore, pytest-qt)."""

from __future__ import annotations

import dataclasses
import time

from PySide6.QtCore import Qt

from scigent.platforms.qt import contracts as c
from scigent.platforms.qt.delegation.subagents_panel import SubagentsPanel
from scigent.platforms.qt.delegation.transcript import ChildTranscriptTab
from scigent.platforms.qt.fake_core import FakeCore


def _running_tab(qtbot, hub, core: FakeCore) -> ChildTranscriptTab:
    core.send_message("sess_blank", "fan out")
    qtbot.waitUntil(lambda: any(ch.status == "running" for ch in core.list_children("sess_blank")), timeout=10000)
    running = [ch for ch in core.list_children("sess_blank") if ch.status == "running" and ch.depth == 1]
    target = next(ch for ch in running if "HIF1A" not in ch.title)
    tab = ChildTranscriptTab(core, hub, target.id, target, session_id="sess_blank")
    qtbot.addWidget(tab)
    tab.show()
    qtbot.waitUntil(lambda: len(tab.view.item_ids()) >= 1, timeout=5000)
    return tab


def test_relay_box_sends_the_text_through_the_core_and_shows_it(qtbot, hub, fake_core_factory) -> None:
    core = fake_core_factory(delay_scale=4.0)
    tab = _running_tab(qtbot, hub, core)
    assert tab.relay_input.isEnabled() and tab.relay_btn.isEnabled()
    qtbot.keyClicks(tab.relay_input, "Also look up golgi.")
    qtbot.keyClick(tab.relay_input, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: ("relay_to_child", (tab.child_id, "Also look up golgi.")) in core.calls, timeout=3000)
    qtbot.waitUntil(lambda: tab.relay_input.text() == "", timeout=3000)
    assert tab.relay_note.text() == "Message passed on."
    qtbot.waitUntil(
        lambda: any(
            isinstance(tab.view.item(i), c.UserText) and tab.view.item(i).text == "Also look up golgi."
            for i in tab.view.item_ids()
        ),
        timeout=3000,
    )
    tab.relay_btn.click()
    assert sum(1 for name, _ in core.calls if name == "relay_to_child") == 1
    core.interrupt("sess_blank")


def test_relay_refused_keeps_the_text_and_says_why(qtbot, hub, fake_core_factory, monkeypatch) -> None:
    core = fake_core_factory(delay_scale=4.0)
    tab = _running_tab(qtbot, hub, core)
    monkeypatch.setattr(core, "relay_to_child", lambda child_id, text: False)
    tab.relay_input.setText("hello")
    tab.relay_btn.click()
    qtbot.waitUntil(lambda: tab.relay_note.text() != "", timeout=3000)
    assert tab.relay_input.text() == "hello" and "not running" in tab.relay_note.text()
    assert tab.relay_btn.isEnabled()

    def boom(child_id: str, text: str) -> bool:
        raise c.CoreError("Relaying the message failed: gone")

    monkeypatch.setattr(core, "relay_to_child", boom)
    tab.relay_btn.click()
    qtbot.waitUntil(lambda: "gone" in tab.relay_note.text(), timeout=3000)
    assert tab.relay_input.text() == "hello"
    core.interrupt("sess_blank")


def test_stop_button_uses_the_core_stop_and_closes_the_relay_box(qtbot, hub, fake_core_factory) -> None:
    core = fake_core_factory(delay_scale=4.0)
    tab = _running_tab(qtbot, hub, core)
    assert tab.stop_btn.isEnabled() and tab.stop_btn.isVisible()
    tab.stop_btn.click()
    assert tab.status_label() == "Stopping…" and not tab.relay_btn.isEnabled()
    qtbot.waitUntil(lambda: tab.summary is not None and tab.summary.status == "stopped", timeout=10000)
    assert ("stop_child", (tab.child_id,)) in core.calls
    assert not tab.stop_btn.isVisible() and not tab.relay_input.isEnabled() and not tab.relay_btn.isEnabled()
    core.interrupt("sess_blank")


def test_a_finished_child_has_no_relay_and_no_resume(qtbot, hub, fake_core) -> None:
    child = next(ch for ch in fake_core.list_children("sess_fanout") if ch.status == "stopped")
    tab = ChildTranscriptTab(fake_core, hub, child.id, child, session_id="sess_fanout")
    qtbot.addWidget(tab)
    assert not tab.relay_input.isEnabled() and not tab.relay_btn.isEnabled()
    assert not hasattr(tab, "resume_btn") and not hasattr(tab, "resume")
    assert all("resum" not in b.text().lower() for b in tab.findChildren(type(tab.stop_btn)))


def test_resume_is_gone_from_the_panel_and_the_core_contract(qtbot, hub, fake_core) -> None:
    panel = SubagentsPanel(fake_core, hub)
    qtbot.addWidget(panel)
    assert not hasattr(panel, "act_resume") and "resume" not in panel.buttons
    assert all("resum" not in a.text().lower() for a in panel.actions())
    menu = panel.build_graph_menu("")
    assert all("resum" not in a.text().lower() for a in menu.actions())
    assert not hasattr(c.CoreFacade, "resume_child") and hasattr(c.CoreFacade, "relay_to_child")
    assert "can_resume" not in {f.name for f in dataclasses.fields(c.ChildSummary)}
    assert not hasattr(fake_core, "resume_child")


def test_children_of_either_placement_get_their_own_box(qtbot, hub) -> None:
    root = "sess_mixed"
    now = time.time()
    kids = [
        c.ChildSummary(id="same_0", parent_id=root, root_id=root, title="same 0", started_at=now),
        c.ChildSummary(id="same_1", parent_id=root, root_id=root, title="same 1", started_at=now),
        c.ChildSummary(id="new_0", parent_id=root, root_id=root, title="new 0", fanout_id="fo-1", started_at=now),
        c.ChildSummary(id="new_1", parent_id=root, root_id=root, title="new 1", fanout_id="fo-1", started_at=now),
    ]

    class Core:
        def list_children(self, session_id: str) -> list[c.ChildSummary]:
            return list(kids)

    panel = SubagentsPanel(Core(), hub)
    panel.set_view_mode("graph")
    qtbot.addWidget(panel)
    panel.resize(760, 480)
    panel.show()
    hub.set_active_session(root)
    qtbot.waitUntil(lambda: panel.model.summary.total == 4, timeout=3000)
    qtbot.waitUntil(lambda: {k.id for k in kids} <= set(panel.graph.items_by_id), timeout=3000)

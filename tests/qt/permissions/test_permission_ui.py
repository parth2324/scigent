"""Permission UI (throttling plan §D; owner decisions X3/X4/Q1/Q2): tracker, chat cards, Subagents-tree
badges, Settings > Access contracts, and the FakeCore / RealCore / wire additions behind them."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from scigent.platforms.qt import contracts as c
from scigent.platforms.qt.contracts import PermissionPrompt, PermissionResolution
from scigent.platforms.qt.permissions.badges import PermissionBadgeBinder, badge_text, badges_for
from scigent.platforms.qt.permissions.cards import (
    PermissionCardStack,
    asker_text,
    format_remaining,
    input_preview,
    route_text,
)
from scigent.platforms.qt.permissions.contracts_section import AccessContractsSection
from scigent.platforms.qt.permissions.store import PermissionTracker
from scigent.platforms.qt.workers import wait_for_pool

WAIT_MS = 8000


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _prompt(
    rid: str = "r1", *, chain=("root", "kid", "grandkid"), routed_to="user", conv=None, **kw
) -> PermissionPrompt:
    base = dict(
        request_id=rid,
        session_id=chain[-1],
        conversation_id=conv or chain[0],
        tool_name="Bash",
        tool_input={"command": "rm -rf build"},
        category="shell",
        chain=tuple(chain),
        raised_at=1_000_000.0,
        deadline_at=1_000_000.0 + 3600,
        routed_to=routed_to,
    )
    base.update(kw)
    return PermissionPrompt(**base)


def _labels(sid: str) -> str:
    return {"root": "Host", "kid": "Analyst", "grandkid": "Scout"}.get(sid, sid)


# ------------------------------------------------------------------------------------------ pure text


def test_countdown_and_preview_text() -> None:
    assert format_remaining(3600) == "1:00:00"
    assert format_remaining(59 * 60 + 7.2) == "59:08"  # a running clock shows the ceiling
    assert format_remaining(0) == "0:00" and format_remaining(-5) == "0:00"
    assert input_preview({"command": "ls   -la\n x"}) == "ls -la x"
    assert input_preview({"a": 1}) == '{"a": 1}'
    assert input_preview({}) == ""
    assert len(input_preview({"command": "x" * 1000})) == 240


def test_asker_names_the_node_and_its_ancestor() -> None:
    assert asker_text(_prompt(), _labels) == "Scout (level-2 subagent of Analyst) is asking"
    assert asker_text(_prompt(chain=("root", "kid")), _labels) == "Analyst (subagent of Host) is asking"
    assert asker_text(_prompt(chain=("root",)), _labels) == "Host (the host agent) is asking"
    assert route_text(_prompt(), _labels) == "No agent above it holds this permission, so you decide."
    assert route_text(_prompt(routed_to="kid"), _labels) == "Analyst is deciding."
    assert route_text(_prompt(status="parked"), _labels).startswith("Parked")
    assert route_text(_prompt(user_only=True), _labels) == "Only you can grant this."


# ------------------------------------------------------------------------------------------ tracker


def test_tracker_dedupes_resolves_and_expires(qapp) -> None:
    clock = Clock()
    t = PermissionTracker(None, None, clock=clock)
    fired: list[int] = []
    t.changed.connect(lambda: fired.append(1))
    t.add(_prompt())
    t.add(_prompt(conv="grandkid"))  # the node-published copy of the same request
    assert t.count() == 1 and len(fired) == 1
    assert t.get("r1").conversation_id == "root"
    t.add(_prompt(routed_to="kid"))  # re-routed: updated in place
    assert t.get("r1").routed_to == "kid" and len(fired) == 2
    assert [p.request_id for p in t.for_session("kid")] == ["r1"] and t.for_session("other") == []
    t.resolve(PermissionResolution("r1", "grandkid", "root", "allowed"))
    assert t.count() == 0
    t.add(_prompt("r2"))
    clock.t += 3601
    assert t.expire() == 1 and t.count() == 0
    t.add(_prompt("r3"))  # already past its deadline: never shown
    assert t.count() == 0


def test_tracker_replace_subtree_keeps_other_sessions(qapp) -> None:
    t = PermissionTracker(None, None, clock=Clock())
    t.add(_prompt("a"))
    t.add(_prompt("b", chain=("other",)))
    t.replace_subtree("root", [_prompt("c", chain=("root", "kid"))])
    assert sorted(p.request_id for p in t.prompts()) == ["b", "c"]


# ------------------------------------------------------------------------------------------ cards


def _stack(core, hub, sid: str) -> PermissionCardStack:
    hub.set_active_session(sid)
    tracker = PermissionTracker(core, hub)
    stack = PermissionCardStack(core, hub, tracker, label_of=lambda s: s)
    stack.resize(700, 400)
    return stack


def _deep_child(core, root: str = "sess_fanout"):
    kids = core.list_children(root)
    return next(k for k in kids if k.depth == 2)


def test_card_shows_the_asker_countdown_and_approve_answers(qtbot, hub, fake_core) -> None:
    stack = _stack(fake_core, hub, "sess_fanout")
    qtbot.addWidget(stack)
    child = _deep_child(fake_core)
    prompt = fake_core.raise_permission(child.id, "Bash", {"command": "make test"})
    qtbot.waitUntil(lambda: prompt.request_id in stack.cards, timeout=WAIT_MS)
    card = stack.cards[prompt.request_id]
    assert len(prompt.chain) == 3 and prompt.chain[0] == "sess_fanout" and prompt.chain[-1] == child.id
    assert "level-2 subagent" in card.asker.text() and child.parent_id in card.asker.text()
    assert card.path.text().startswith("Path: sess_fanout › ")
    assert card.detail.text() == "make test"
    assert card.countdown.text().endswith("left") and card.countdown.text().startswith(("59:", "1:00:00"))
    scopes = [a.objectName() for a in card.always_menu.actions()]
    assert scopes == ["PermissionScope_node", "PermissionScope_subtree"]
    assert not stack.isHidden()
    card.approve_button.click()
    qtbot.waitUntil(lambda: not stack.cards, timeout=WAIT_MS)
    assert ("answer_permission", (prompt.request_id, True, "once")) in fake_core.calls
    assert stack.isHidden()
    assert fake_core.pending_permissions("sess_fanout") == []


def test_always_menu_sends_the_subtree_scope_and_user_only_has_no_always(qtbot, hub, fake_core) -> None:
    stack = _stack(fake_core, hub, "sess_fanout")
    qtbot.addWidget(stack)
    child = _deep_child(fake_core)
    p1 = fake_core.raise_permission(child.id, "Write", {"path": "/tmp/x"})
    p2 = fake_core.raise_permission(child.id, "code_open", {"path": "/elsewhere"}, user_only=True)
    qtbot.waitUntil(lambda: {p1.request_id, p2.request_id} <= set(stack.cards), timeout=WAIT_MS)
    assert stack.cards[p2.request_id].always_button.isHidden()
    stack.cards[p1.request_id].always_menu.actions()[1].trigger()
    qtbot.waitUntil(lambda: p1.request_id not in stack.cards, timeout=WAIT_MS)
    assert ("answer_permission", (p1.request_id, True, "subtree")) in fake_core.calls
    stack.cards[p2.request_id].deny_button.click()
    qtbot.waitUntil(lambda: not stack.cards, timeout=WAIT_MS)
    assert ("answer_permission", (p2.request_id, False, "once")) in fake_core.calls


def test_agent_routed_requests_get_no_card_and_extra_cards_collapse(qtbot, hub, fake_core) -> None:
    stack = _stack(fake_core, hub, "sess_fanout")
    qtbot.addWidget(stack)
    child = _deep_child(fake_core)
    fake_core.raise_permission(child.id, "Bash", routed_to=child.parent_id)
    rids = [fake_core.raise_permission(child.id, f"T{i}").request_id for i in range(5)]
    qtbot.waitUntil(lambda: stack.tracker.count() == 6, timeout=WAIT_MS)
    assert list(stack.cards) == rids[:3]
    assert stack.more.text() == "+2 more permission requests waiting" and not stack.more.isHidden()
    hub.set_active_session("sess_lactate")  # another session: none of these are its requests
    assert not stack.cards and stack.isHidden()


def test_resolution_echo_and_deadline_remove_the_card(qtbot, hub, fake_core) -> None:
    clock = Clock(10_000.0)
    hub.set_active_session("sess_fanout")
    tracker = PermissionTracker(fake_core, hub, clock=clock)
    stack = PermissionCardStack(fake_core, hub, tracker)
    qtbot.addWidget(stack)
    tracker.add(_prompt("x1", chain=("sess_fanout", "k"), raised_at=9_990.0, deadline_at=10_060.0))
    tracker.add(_prompt("x2", chain=("sess_fanout", "k"), raised_at=9_991.0, deadline_at=99_999.0))
    assert set(stack.cards) == {"x1", "x2"}
    assert stack.cards["x1"].countdown.text() == "1:00 left"
    tracker.resolve(PermissionResolution("x2", "k", "sess_fanout", "allowed", "node", "sess_fanout"))
    assert set(stack.cards) == {"x1"}
    clock.t = 10_061.0
    stack.tick()
    assert not stack.cards and stack.isHidden()


def test_a_stale_answer_drops_the_card_and_reports(qtbot, hub, fake_core) -> None:
    stack = _stack(fake_core, hub, "sess_fanout")
    qtbot.addWidget(stack)
    msgs: list[tuple[str, str]] = []
    stack.message.connect(lambda t, b: msgs.append((t, b)))
    stack.tracker.add(_prompt("ghost", chain=("sess_fanout", "k"), raised_at=0.0, deadline_at=0.0))
    assert "ghost" in stack.cards
    stack.cards["ghost"].approve_button.click()
    qtbot.waitUntil(lambda: not stack.cards, timeout=WAIT_MS)
    assert msgs and msgs[0][0] == "Permission request closed"


def test_parked_requests_show_without_buttons(qtbot, hub, fake_core) -> None:
    stack = _stack(fake_core, hub, "sess_fanout")
    qtbot.addWidget(stack)
    stack.tracker.add(_prompt("pk", chain=("sess_fanout", "k"), status="parked", raised_at=0.0, deadline_at=0.0))
    card = stack.cards["pk"]
    assert card.approve_button.isHidden() and card.deny_button.isHidden() and card.always_button.isHidden()
    assert "Parked" in card.asker.text()


def test_cards_reload_from_the_core_on_session_switch(qtbot, hub, fake_core) -> None:
    child = _deep_child(fake_core)
    hub.set_active_session("sess_lactate")
    prompt = fake_core.raise_permission(child.id, "Bash")
    tracker = PermissionTracker(fake_core, None)  # missed the live frame
    stack = PermissionCardStack(fake_core, hub, tracker)
    qtbot.addWidget(stack)
    hub.activeSessionChanged.connect(tracker.load)
    hub.set_active_session("sess_fanout")
    qtbot.waitUntil(lambda: prompt.request_id in stack.cards, timeout=WAIT_MS)


# ------------------------------------------------------------------------------------------ badges


def test_badge_text_and_mapping() -> None:
    assert badge_text(_prompt()) == "Permission"
    assert badge_text(_prompt(routed_to="root")) == "Asking host"
    assert badge_text(_prompt(routed_to="kid")) == "Asking parent"
    assert badge_text(_prompt(chain=("root", "a", "b", "c"), routed_to="a")) == "Asking ancestor"
    assert badge_text(_prompt(status="parked")) == "Permission (parked)"
    rows = [_prompt("1", routed_to="kid"), _prompt("2"), _prompt("3", chain=("root",)), _prompt("4", chain=("x", "y"))]
    assert badges_for(rows, "root") == {"grandkid": "Permission"}  # user beats agent; host and foreign skipped


def test_tree_nodes_and_graph_cards_show_the_badge(qtbot, hub, fake_core) -> None:
    from scigent.platforms.qt.delegation.graph import ChildCardItem
    from scigent.platforms.qt.delegation.model import COL_STATUS, ChildTreeModel, PermissionRole

    model = ChildTreeModel()
    model.reset("sess_fanout")
    model.apply_snapshot(fake_core.list_children("sess_fanout"))
    model.flush()
    child = _deep_child(fake_core)
    tracker = PermissionTracker(None, None, clock=Clock(0.0))
    PermissionBadgeBinder(tracker, model)
    card = ChildCardItem(child.id, model=model)
    assert card._badge != "Permission"
    tracker.add(_prompt("b1", chain=("sess_fanout", child.parent_id, child.id), deadline_at=0.0))
    idx = model.index_for(child.id)
    assert idx.data(PermissionRole) == "Permission"
    assert model.index_for(child.id, COL_STATUS).data() == "Permission"
    card.refresh()
    assert card._badge == "Permission" and card.needs_you()
    tracker.drop("b1")
    assert model.index_for(child.id).data(PermissionRole) is None
    card.refresh()
    assert card._badge != "Permission"


# ------------------------------------------------------------------------------------------ settings


def test_access_contracts_section_grants_and_revokes(qtbot, hub, fake_core, tmp_path: Path) -> None:
    hub.set_active_session("sess_lactate")
    section = AccessContractsSection(fake_core, hub)
    qtbot.addWidget(section)
    section.show()
    folder = str(tmp_path / "data")
    section.choose_folder = lambda: folder
    section.write_check.setChecked(True)
    section.grant_button.click()
    qtbot.waitUntil(lambda: section.table.topLevelItemCount() == 1, timeout=WAIT_MS)
    item = section.table.topLevelItem(0)
    assert item.text(0) == os.path.normpath(folder) and item.text(1) == "Read and write"
    assert section.status.text().startswith("Granted")
    assert ("grant_access_contract", ("sess_lactate", folder, True, "session")) in fake_core.calls
    section.table.setCurrentItem(item)
    assert section.revoke_button.isEnabled()
    section.revoke_button.click()
    qtbot.waitUntil(lambda: section.table.topLevelItemCount() == 0, timeout=WAIT_MS)
    assert section.status.text().startswith("Revoked")
    section.choose_folder = lambda: "relative/path"
    section.grant_button.click()
    qtbot.waitUntil(lambda: section.status.text().startswith("Not granted"), timeout=WAIT_MS)
    section.choose_folder = lambda: ""  # cancelled picker: no core call
    before = len(fake_core.calls)
    section.grant_button.click()
    wait_for_pool()
    assert len(fake_core.calls) == before


def test_access_contracts_follow_the_active_session(qtbot, hub, fake_core, tmp_path: Path) -> None:
    fake_core.grant_access_contract("sess_fanout", str(tmp_path), write=False)
    hub.set_active_session("sess_lactate")
    section = AccessContractsSection(fake_core, hub)
    qtbot.addWidget(section)
    section.show()
    qtbot.waitUntil(lambda: "No contracts" in section.status.text(), timeout=WAIT_MS)
    hub.set_active_session("sess_fanout")
    qtbot.waitUntil(lambda: section.table.topLevelItemCount() == 1, timeout=WAIT_MS)
    assert section.table.topLevelItem(0).text(1) == "Read only"
    hub.set_active_session("")
    qtbot.waitUntil(lambda: section.status.text() == "Open a session to see its access contracts.", timeout=WAIT_MS)
    assert not section.grant_button.isEnabled()


# ------------------------------------------------------------------------------------------ cores


def test_fake_core_permission_and_contract_contract(qtbot, hub, fake_core, recorder, tmp_path: Path) -> None:
    p = fake_core.raise_permission("sess_lactate", "Bash")
    assert p.chain == ("sess_lactate",)
    qtbot.waitUntil(lambda: len(recorder.named("permissionRequested")) == 1, timeout=WAIT_MS)  # root == node: once
    assert fake_core.pending_permissions("sess_lactate") == [p]
    assert fake_core.answer_permission(p.request_id, allow=False) is True
    assert fake_core.answer_permission(p.request_id, allow=True) is False
    qtbot.waitUntil(lambda: bool(recorder.named("permissionResolved")), timeout=WAIT_MS)
    assert recorder.named("permissionResolved")[0][0].status == "denied"
    with pytest.raises(c.CoreError):
        fake_core.grant_access_contract("sess_lactate", "not/absolute")
    got = fake_core.grant_access_contract("sess_lactate", str(tmp_path / "b"))
    fake_core.grant_access_contract("sess_lactate", str(tmp_path / "a"), write=True)
    assert [x.path for x in fake_core.list_access_contracts("sess_lactate")] == sorted(
        [str(tmp_path / "a"), got.path], key=str.lower
    )
    assert fake_core.list_access_contracts("sess_lactate", scope="project") == []
    assert fake_core.revoke_access_contract("sess_lactate", got.path) is True
    assert fake_core.revoke_access_contract("sess_lactate", got.path) is False


def test_wire_maps_live_and_parked_rows() -> None:
    from scigent.platforms.qt.core.wire import permission_prompt

    assert permission_prompt("s", {}) is None
    row = {
        "request_id": "q", "session_id": "kid", "tool_name": "Bash", "chain": ["root", "kid"],
        "raised_at": 5.0, "deadline_at": 3605.0, "routed_to": "user", "status": "parked", "user_only": False,
    }  # fmt: skip
    p = permission_prompt("root", row)
    assert p is not None and p.status == "parked" and not p.answerable and p.conversation_id == "root"
    assert p.scopes == ("once",)  # a stored row carries no scopes
    live = permission_prompt("root", {**row, "status": "pending", "scopes": ["once", "node", "subtree"]})
    assert live.answerable and live.scopes == c.PERMISSION_SCOPES


def test_real_core_contracts_are_user_grants_over_the_resolver(monkeypatch, tmp_path: Path) -> None:
    from scigent.permissions.access import AccessResolver
    from scigent.permissions.state import PermissionState
    from scigent.platforms.qt.core.real_core import RealCore

    state = PermissionState.memory()
    parents = {"kid": "root"}
    resolver = AccessResolver(
        state,
        ancestors=lambda sid: [parents[sid]] if sid in parents else [],
        active_dir_of=lambda sid: str(tmp_path / "root_active") if sid == "root" else None,
    )
    monkeypatch.setattr(RealCore, "_access_resolver", staticmethod(lambda: resolver))
    core = RealCore()
    granted = core.grant_access_contract("root", str(tmp_path / "shared"), write=True)
    assert granted.write and granted.path == os.path.normpath(str(tmp_path / "shared"))
    assert state.contracts("session", "root")[0].granted_by == "user"
    assert [x.path for x in core.list_access_contracts("root")] == [granted.path]
    with pytest.raises(c.CoreError):
        core.grant_access_contract("root", "relative")
    with pytest.raises(c.CoreError):  # Q2: a child may not be granted beyond its parent's reach
        core.grant_access_contract("kid", str(tmp_path / "elsewhere"))
    assert core.revoke_access_contract("root", granted.path) is True
    assert core.list_access_contracts("root") == []


def test_real_core_project_contracts_go_through_the_host(monkeypatch) -> None:
    from scigent.platforms.qt.core.real_core import RealCore

    calls: list[tuple] = []
    rows = {"list_project_contracts": {"data": [{"path": "/d", "write": True, "granted_at": 2.0}]},
            "grant_project_contract": {"path": "/d", "write": False, "granted_at": 3.0},
            "revoke_project_contract": {"revoked": True}}  # fmt: skip

    def call_host(name: str, *args, **kwargs):
        calls.append((name, args, kwargs))
        return rows[name]

    core = RealCore()
    monkeypatch.setattr(core, "_call_host", call_host)
    (listed,) = core.list_access_contracts("7", scope="project")
    assert (listed.owner, listed.path, listed.write, listed.scope) == ("7", "/d", True, "project")
    assert core.grant_access_contract("7", "/d", scope="project").scope == "project"
    assert core.revoke_access_contract("7", "/d", scope="project") is True
    assert [(n, a) for n, a, _kw in calls] == [
        ("list_project_contracts", (7,)), ("grant_project_contract", (7, "/d")), ("revoke_project_contract", (7, "/d"))
    ]  # fmt: skip


def test_real_core_pending_permissions_maps_broker_rows(monkeypatch) -> None:
    import scigent.permissions.broker as broker_mod
    from scigent.platforms.qt.core.real_core import RealCore

    class FakeBroker:
        def pending_for(self, sid: str):
            return [{"request_id": "z", "session_id": "kid", "chain": ["root", "kid"], "status": "parked"}]

    monkeypatch.setattr(broker_mod, "broker", lambda: FakeBroker())
    rows = RealCore().pending_permissions("root")
    assert [(p.request_id, p.conversation_id, p.status) for p in rows] == [("z", "root", "parked")]

    def boom():
        raise RuntimeError("store down")

    monkeypatch.setattr(broker_mod, "broker", boom)
    assert RealCore().pending_permissions("root") == []


# ------------------------------------------------------------------------------------------ window


@pytest.fixture
def window(qtbot, hub, fake_core, tmp_path: Path) -> Iterator:
    from scigent.platforms.qt import panels as panel_registry
    from scigent.platforms.qt.shell.main_window import MainWindow

    panel_registry._reset_for_tests()
    import scigent.platforms.qt.delegation.panels as dpanels
    import scigent.platforms.qt.workspace.panels as wpanels

    dpanels.register()
    wpanels.register()
    settings = QSettings(str(tmp_path / "perm.ini"), QSettings.Format.IniFormat)
    w = MainWindow(fake_core, hub, settings=settings, use_tray=False, notification_sink=lambda _t: None)
    w.show()
    qtbot.waitUntil(lambda: w.rail.loaded and bool(hub.active_session_id), timeout=WAIT_MS)
    yield w
    w._close_confirmed = True
    w.close()
    w.deleteLater()
    QApplication.processEvents()


def test_window_hosts_cards_above_the_composer_badges_and_the_settings_section(qtbot, hub, fake_core, window) -> None:
    ui = window.permission_ui
    view = window.chat.view
    layout = view._bottom_layout
    assert layout.indexOf(ui.cards) == layout.indexOf(view.status_line) - 1
    assert ui.badges is not None
    assert window.access_contracts.parent() is not None
    assert window.settings_pane.isAncestorOf(window.access_contracts)
    hub.set_active_session("sess_fanout")
    panel = window.panels["subagents"]
    qtbot.waitUntil(
        lambda: panel.model.root_session == "sess_fanout" and bool(panel.model.children_list()), timeout=WAIT_MS
    )
    child = _deep_child(fake_core)
    prompt = fake_core.raise_permission(child.id, "Bash", {"command": "pytest"})
    qtbot.waitUntil(lambda: prompt.request_id in ui.cards.cards, timeout=WAIT_MS)
    qtbot.waitUntil(lambda: panel.model.permission_badge(child.id) == "Permission", timeout=WAIT_MS)
    card = ui.cards.cards[prompt.request_id]
    assert child.title in card.asker.text()  # named from the Subagents model, not by id
    card.deny_button.click()
    qtbot.waitUntil(lambda: panel.model.permission_badge(child.id) is None and not ui.cards.cards, timeout=WAIT_MS)


def test_a_core_read_never_undoes_newer_live_events(qapp) -> None:
    t = PermissionTracker(None, None, clock=Clock())
    t.add(_prompt("old"))
    since = t._seq  # a read starts here
    t.add(_prompt("new"))  # arrives live while the read is in flight
    t.drop("old")  # answered while the read is in flight
    t.replace_subtree("root", [_prompt("old")], since=since)  # the stale read still lists "old"
    assert [p.request_id for p in t.prompts()] == ["new"]

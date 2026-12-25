"""Code-dev plan I8, UI side: the composer's active-dir chip and the "New code session..." flow.

Offscreen, FakeCore only (no database, no model calls). The folder chooser is injected, so no dialog
ever opens.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from scigent.platforms.qt import contracts as c
from scigent.platforms.qt.chat import active_dir_chip as chip_mod
from scigent.platforms.qt.chat.active_dir_chip import ActiveDirChip, new_code_session
from scigent.platforms.qt.contracts import CODE_PERSONA


@pytest.fixture
def code_session(fake_core, tmp_path: Path) -> c.SessionSummary:
    return fake_core.create_session(persona=CODE_PERSONA, active_dir=str(tmp_path))


def _picker(answer: str | None, seen: list[tuple[str, str]]):
    def pick(_parent, title: str, start: str) -> str | None:
        seen.append((title, start))
        return answer

    return pick


def test_new_code_session_with_a_picked_folder(fake_core, qtbot, tmp_path: Path, recorder) -> None:
    seen: list[tuple[str, str]] = []
    made: list[c.SessionSummary] = []
    assert new_code_session(fake_core, None, pick_dir=_picker(str(tmp_path), seen), on_created=made.append)
    qtbot.waitUntil(lambda: bool(made), timeout=5000)
    summary = made[0]
    assert summary.agent_id == CODE_PERSONA and summary.active_dir == str(tmp_path) == summary.write_root
    assert seen[0][0] == chip_mod.NEW_CODE_SESSION_TITLE
    assert ("create_session", (None, CODE_PERSONA, str(tmp_path))) in fake_core.calls
    # cancelled chooser: nothing is created
    assert not new_code_session(fake_core, None, pick_dir=_picker(None, []))


def test_code_session_needs_a_real_folder(fake_core, tmp_path: Path) -> None:
    with pytest.raises(c.CoreError):
        fake_core.create_session(persona=CODE_PERSONA)
    with pytest.raises(c.CoreError):
        fake_core.create_session(persona=CODE_PERSONA, active_dir=str(tmp_path / "nope"))
    with pytest.raises(c.CoreError):
        fake_core.create_session(active_dir=str(tmp_path))  # the host persona has no directory


def test_chip_shows_only_for_code_sessions(fake_core, make_chat, qtbot, code_session) -> None:
    view = make_chat(fake_core, "sess_lactate")
    chip = view.active_dir_chip
    QApplication.processEvents()
    assert chip.status is None and chip.isHidden()
    view.hub.set_active_session(code_session.id)
    qtbot.waitUntil(lambda: chip.status is not None, timeout=5000)
    assert chip.isVisible() and chip.text() == Path(code_session.active_dir or "").name
    assert chip.state == "flushed" and code_session.active_dir in chip.toolTip()
    # docked in the composer's action row, left of the profile label
    assert chip.parentWidget() is view.controls.parentWidget()


def test_buffer_dot_cycles(fake_core, make_chat, qtbot, code_session, shot) -> None:
    view = make_chat(fake_core, code_session.id)
    chip = view.active_dir_chip
    qtbot.waitUntil(lambda: chip.status is not None, timeout=5000)
    fake_core.set_code_buffer(code_session.id, pending_regions=3, pending_bytes=200)
    qtbot.waitUntil(lambda: chip.state == "pending", timeout=5000)
    assert "3 pending" in chip.toolTip()
    shot(view.composer, "active_dir_chip_pending")
    fake_core.set_code_buffer(code_session.id, last_flush_ts=1.0)
    qtbot.waitUntil(lambda: chip.state == "flushed", timeout=5000)
    fake_core.set_code_buffer(code_session.id, failed_regions=1)
    qtbot.waitUntil(lambda: chip.state == "failed", timeout=5000)
    assert "1 failed" in chip.toolTip()
    # another session's update never reaches this chip
    other = fake_core.create_session(persona=CODE_PERSONA, active_dir=code_session.active_dir)
    fake_core.set_code_buffer(other.id, pending_regions=9)
    QApplication.processEvents()
    assert chip.state == "failed"


def test_dot_colours_differ_per_state() -> None:
    names = {chip_mod.dot_color(s).name() for s in ("flushed", "pending", "failed", "missing")}
    assert len(names) == 4


def test_change_folder_through_the_picker(fake_core, make_chat, qtbot, code_session, tmp_path: Path) -> None:
    view = make_chat(fake_core, code_session.id)
    chip = view.active_dir_chip
    qtbot.waitUntil(lambda: chip.status is not None, timeout=5000)
    target = tmp_path / "sub"
    target.mkdir()
    seen: list[tuple[str, str]] = []
    chip.pick_dir = _picker(str(target), seen)
    with qtbot.waitSignal(chip.changed, timeout=5000):
        chip.choose_active_dir()
    assert seen == [(chip_mod.PICK_FOLDER_TITLE, code_session.active_dir)]
    qtbot.waitUntil(lambda: chip.status is not None and chip.status.active_dir == str(target), timeout=5000)
    assert chip.text() == "sub"

    chip.pick_dir = _picker(str(target), [])
    with qtbot.waitSignal(chip.changed, timeout=5000):
        chip.choose_write_root()
    qtbot.waitUntil(lambda: chip.status is not None and chip.status.write_root == str(target), timeout=5000)


def test_refused_change_is_reported(fake_core, make_chat, qtbot, code_session, tmp_path: Path) -> None:
    view = make_chat(fake_core, code_session.id)
    chip = view.active_dir_chip
    qtbot.waitUntil(lambda: chip.status is not None, timeout=5000)
    chip.pick_dir = _picker(str(tmp_path / "missing"), [])
    with qtbot.waitSignal(chip.failed, timeout=5000) as blocker:
        chip.choose_active_dir()
    assert "does not exist" in blocker.args[1]
    # cancelled chooser: no call at all
    chip.pick_dir = _picker(None, [])
    before = len(fake_core.calls)
    chip.choose_active_dir()
    assert not any(name == "set_active_dir" for name, _ in fake_core.calls[before:])


def test_missing_folder_turns_the_dot_amber(fake_core, make_chat, qtbot, tmp_path: Path) -> None:
    folder = tmp_path / "proj"
    folder.mkdir()
    session = fake_core.create_session(persona=CODE_PERSONA, active_dir=str(folder))
    os.rmdir(folder)
    view = make_chat(fake_core, session.id)
    chip = view.active_dir_chip
    qtbot.waitUntil(lambda: chip.status is not None, timeout=5000)
    assert chip.state == "missing"


def test_children_of_a_code_session_carry_the_directory(fake_core, code_session) -> None:
    child = fake_core._new_child(code_session.id, code_session.id, "task", "analyst", fanout_id=None, depth=1)
    assert child.active_dir == code_session.active_dir and child.active_dir_label == "."


def test_chip_alone_follows_set_session(fake_core, hub, qtbot, code_session) -> None:
    chip = ActiveDirChip(fake_core, hub)
    qtbot.addWidget(chip)
    chip.set_session(code_session.id)
    qtbot.waitUntil(lambda: chip.status is not None, timeout=5000)
    chip.set_session("")
    assert chip.status is None and chip.isHidden()

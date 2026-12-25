"""The "Export Share…" action: one shared handler behind the Session menu, the rail menu and the
ledger toolbar.

The save dialog is monkeypatched (a native dialog would block); everything else is real: the export
runs on a worker, the dialog opens with the export's own file name, the file is written as UTF-8 on a
worker, and the outcome is a toast (``MainWindow.show_status``; the window has no status bar).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from PySide6.QtWidgets import QFileDialog, QStatusBar, QToolButton, QWidget

from scigent.platforms.qt import share_export
from scigent.platforms.qt.contracts import CoreError
from scigent.platforms.qt.panels import PanelSpec
from scigent.platforms.qt.shell.session_rail import SessionRail
from scigent.platforms.qt.workers import wait_for_pool
from scigent.platforms.qt.workspace.ledger import LedgerPanel

SPECS = [PanelSpec("ledger", "Ledger", lambda core, hub: LedgerPanel(core, hub))]


class Dialog:
    """Stand-in for ``QFileDialog.getSaveFileName``: records the call, answers ``answer``."""

    def __init__(self, answer: str) -> None:
        self.answer = answer
        self.calls: list[tuple[Any, ...]] = []

    def __call__(self, parent: Any, title: str, suggested: str, filt: str) -> tuple[str, str]:
        self.calls.append((parent, title, suggested, filt))
        return self.answer, filt


@pytest.fixture
def dialog(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Dialog:
    d = Dialog(str(tmp_path / "out" / "shared.html"))
    (tmp_path / "out").mkdir()
    monkeypatch.setattr(QFileDialog, "getSaveFileName", d)
    monkeypatch.setattr(share_export, "_last_dir", str(tmp_path))
    return d


def _status(window: Any) -> str:
    return window.last_status_message


def _record_toasts(window: Any) -> list[tuple[str, str, str]]:
    toasts: list[tuple[str, str, str]] = []
    window.chat.show_message = lambda title, body, level="info": toasts.append((title, body, level))
    return toasts


def test_session_menu_export_writes_the_file_and_reports_the_path(
    qtbot, hub, fake_core, make_window, dialog: Dialog, tmp_path: Path
) -> None:
    w = make_window(fake_core, panel_specs=SPECS)
    toasts = _record_toasts(w)
    texts = [a.text() for a in w.menu_actions("Session")]
    assert texts.index("&Export Share…") == texts.index(w.act_archive.text()) + 1
    qtbot.waitUntil(lambda: bool(hub.active_session_id), timeout=5000)
    assert w.act_export_share.isEnabled() == w.act_rename.isEnabled() == w.act_archive.isEnabled() is True

    sid = hub.active_session_id
    w.act_export_share.trigger()
    target = Path(dialog.answer)
    qtbot.waitUntil(lambda: _status(w) == f"Export Share: Exported to {target}", timeout=5000)
    assert toasts == [("Export Share", f"Exported to {target}", "info")]  # "Exporting…" is not toasted
    assert w.findChild(QStatusBar) is None  # the window never grows a status bar back
    (parent, title, suggested, filt) = dialog.calls[0]
    expected = fake_core.export_share(sid)
    assert parent is w and title == "Export Share" and filt == "HTML files (*.html)"
    assert Path(suggested) == tmp_path / expected.filename  # the export's real name, suggested AFTER it ran
    assert target.read_bytes() == expected.html.encode("utf-8")
    assert ("export_share", (sid, False)) in fake_core.calls  # include_tool_results is never exposed


def test_cancelled_dialog_writes_nothing(qtbot, hub, fake_core, make_window, dialog: Dialog) -> None:
    dialog.answer = ""
    w = make_window(fake_core, panel_specs=SPECS)
    qtbot.waitUntil(lambda: bool(hub.active_session_id), timeout=5000)
    w.export_share_for(hub.active_session_id)
    qtbot.waitUntil(lambda: bool(dialog.calls), timeout=5000)
    wait_for_pool(5000)
    assert not Path(dialog.calls[0][2]).exists() and not any(Path(dialog.calls[0][2]).parent.glob("*.html"))
    assert "Exported" not in _status(w)


def test_export_error_shows_the_core_message_and_skips_the_dialog(
    qtbot, hub, fake_core, make_window, dialog: Dialog, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_sid: str, *, include_tool_results: bool = False) -> Any:  # noqa: ARG001
        raise CoreError("A turn is writing to this session; try again in a moment.")

    monkeypatch.setattr(fake_core, "export_share", refuse)
    w = make_window(fake_core, panel_specs=SPECS)
    qtbot.waitUntil(lambda: bool(hub.active_session_id), timeout=5000)
    toasts = _record_toasts(w)
    w.act_export_share.trigger()
    qtbot.waitUntil(lambda: "try again in a moment" in _status(w), timeout=5000)
    assert dialog.calls == [] and any("try again in a moment" in body for _t, body, _l in toasts)


def test_unknown_session_shows_a_friendly_message_not_the_raw_id(qtbot, fake_core, dialog: Dialog) -> None:
    seen: list[str] = []
    parent = QWidget()
    qtbot.addWidget(parent)
    share_export.export_share_for(fake_core, "ghost-session", parent, notify=lambda text, _ms: seen.append(text))
    qtbot.waitUntil(lambda: share_export.NOT_FOUND_TEXT in seen, timeout=5000)
    assert not any("ghost-session" in text for text in seen) and dialog.calls == []


def test_write_into_a_missing_folder_reports_a_readable_error(
    qtbot, hub, fake_core, make_window, dialog: Dialog, tmp_path: Path
) -> None:
    dialog.answer = str(tmp_path / "no_such_dir" / "x.html")
    w = make_window(fake_core, panel_specs=SPECS)
    qtbot.waitUntil(lambda: bool(hub.active_session_id), timeout=5000)
    w.act_export_share.trigger()
    qtbot.waitUntil(lambda: "Could not write " in _status(w), timeout=5000)
    assert "x.html" in _status(w) and "Errno" not in _status(w)


def test_a_typed_name_without_suffix_asks_before_replacing_an_existing_file(
    qtbot, hub, fake_core, make_window, dialog: Dialog, monkeypatch: pytest.MonkeyPatch
) -> None:
    existing = Path(dialog.answer)  # .../out/shared.html
    existing.write_text("PRECIOUS", encoding="utf-8")
    dialog.answer = str(existing.with_suffix(""))  # the user typed "shared"
    asked: list[str] = []
    monkeypatch.setattr(share_export, "_confirm_overwrite", lambda _parent, path: asked.append(path) or False)
    w = make_window(fake_core, panel_specs=SPECS)
    qtbot.waitUntil(lambda: bool(hub.active_session_id), timeout=5000)
    w.act_export_share.trigger()
    qtbot.waitUntil(lambda: bool(asked), timeout=5000)
    wait_for_pool(5000)
    assert asked == [str(existing)] and existing.read_text(encoding="utf-8") == "PRECIOUS"


def test_export_is_disabled_without_an_active_session(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core, panel_specs=SPECS)
    hub.set_active_session("")
    assert not w.act_export_share.isEnabled() and not w.act_archive.isEnabled()


def test_rail_context_menu_exports_that_session(qtbot, hub, fake_core, dialog: Dialog) -> None:
    rail = SessionRail(fake_core, hub)
    qtbot.addWidget(rail)
    rail.refresh()
    qtbot.waitUntil(lambda: rail.loaded, timeout=5000)
    menu = rail.build_context_menu("sess_fanout")
    next(a for a in menu.actions() if a.text() == "Export Share…").trigger()
    qtbot.waitUntil(lambda: Path(dialog.answer).exists(), timeout=5000)
    assert Path(dialog.answer).read_text(encoding="utf-8") == fake_core.export_share("sess_fanout").html
    assert dialog.calls[0][0] is rail
    menu.deleteLater()


def test_ledger_toolbar_export_runs_the_shared_handler(qtbot, hub, fake_core, dialog: Dialog) -> None:
    hub.set_active_session("sess_question")  # the ledger-v2 demo session (a closed unit to collapse)
    panel = LedgerPanel(fake_core, hub)
    qtbot.addWidget(panel)
    panel.show()
    button = panel.findChild(QToolButton, "ledgerExportShare")
    assert button is panel.export_button and button.text() == "Export…"
    button.click()
    qtbot.waitUntil(lambda: Path(dialog.answer).exists(), timeout=5000)
    html = Path(dialog.answer).read_text(encoding="utf-8")
    assert html == fake_core.export_share("sess_question").html
    assert "<details>" in html and "<script" not in html.lower()
    assert "(1 met · 1 unmet · 1 open)" in html  # the closed unit, collapsed with its tally


def test_one_handler_backs_every_entry_point() -> None:
    """Shared, not copied: every entry point imports the one ``export_share_for``."""
    import inspect

    from scigent.platforms.qt.shell import main_window, session_rail
    from scigent.platforms.qt.workspace import ledger

    for module in (main_window, session_rail, ledger):
        assert module.export_share_for is share_export.export_share_for, module.__name__
        assert "getSaveFileName" not in inspect.getsource(module), module.__name__

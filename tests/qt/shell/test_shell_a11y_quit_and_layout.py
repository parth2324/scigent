"""Accessibility names, focus visibility, quit paths, contrast and drawer sizing of the v2 shell."""

from __future__ import annotations

import re

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QAbstractButton, QApplication, QMessageBox, QPushButton, QStyleFactory

from scigent.platforms.qt import contracts as c
from scigent.platforms.qt.app import create_application, request_quit
from scigent.platforms.qt.delegation.model import ActivitySummary
from scigent.platforms.qt.delegation.status_line import DelegationStatusLine, summary_text
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.shell.main_window import CHAT_MIN_WIDTH, DRAWER_MAX_SHARE


def _wait_loaded(qtbot, window, hub) -> None:
    qtbot.waitUntil(lambda: window.rail.loaded and bool(hub.active_session_id), timeout=5000)


def _contrast(a: QColor, b: QColor) -> float:
    def lum(col: QColor) -> float:
        out = []
        for v in (col.redF(), col.greenF(), col.blueF()):
            out.append(v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4)
        return 0.2126 * out[0] + 0.7152 * out[1] + 0.0722 * out[2]

    la, lb = lum(a), lum(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


# ------------------------------------------------------------------------------ accessibility
def test_glyph_only_buttons_have_accessible_names(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core, real_chat=True)
    w.resize(1280, 800)
    w.show()
    _wait_loaded(qtbot, w, hub)
    w.open_drawer("subagents")
    w.open_bottom("usage")
    w.set_rail_visible(False)  # the expand stub's button becomes visible
    QApplication.processEvents()
    glyph_only = re.compile(r"^[^\w\s]{1,2}$")
    offenders = [
        f"{b.objectName() or type(b).__name__}:{b.text()!r}"
        for b in w.findChildren(QAbstractButton)
        if b.isVisible() and glyph_only.match(b.text().strip()) and not b.accessibleName()
    ]
    assert offenders == []


def test_status_line_and_rail_show_keyboard_focus(qtbot, hub, fake_core, make_window) -> None:
    line = DelegationStatusLine()
    qtbot.addWidget(line)
    line.set_summary(ActivitySummary(running=2, done=1, worst="running"))
    line.resize(line.sizeHint())
    line.show()
    line.activateWindow()
    qtbot.waitActive(line)
    qtbot.waitUntil(line.hasFocus, timeout=2000)  # the activation focus-in has been delivered
    line.clearFocus()  # activation focused it (not a keyboard focus: no ring)
    QApplication.processEvents()
    assert not line.shows_focus
    plain = line.grab().toImage()
    line.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(lambda: line.shows_focus, timeout=2000)
    focused = line.grab().toImage()
    assert focused != plain  # the focus ring is visible
    assert line.accessibleDescription() == "Opens the Subagents tab"

    # the session rail: its current row shows an accent ring while the list has keyboard focus
    w = make_window(fake_core)
    w.resize(1100, 700)
    w.show()
    w.activateWindow()
    qtbot.waitActive(w)
    _wait_loaded(qtbot, w, hub)
    view = w.rail.view
    w.chat.setFocus()
    QApplication.processEvents()
    unfocused = view.viewport().grab().toImage()
    view.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(view.hasFocus, timeout=2000)
    view.viewport().repaint()
    assert view.viewport().grab().toImage() != unfocused


def test_needs_you_leads_the_one_line_status() -> None:
    s = ActivitySummary(running=2, done=1, worst="needs_you", needs_you=1)
    assert summary_text(s) == "1 needs you · 2 running · 1 done"
    assert s.total == 4
    assert summary_text(ActivitySummary(running=3, worst="running")) == "3 running"


# ------------------------------------------------------------------------------ contrast
def test_primary_button_is_readable_under_fusion(qtbot) -> None:
    for dark in (False, True):
        button = QPushButton("Send")
        qtbot.addWidget(button)
        # setStyle does not take ownership: a temporary style is freed by Python and the next repolish
        # (chrome.set_variant) touches a dangling QStyle. The button owns it instead.
        fusion = QStyleFactory.create("Fusion")
        fusion.setParent(button)
        button.setStyle(fusion)
        theme.style_primary_button(button, dark=dark)
        button.resize(90, 30)
        button.show()
        QApplication.processEvents()
        img: QImage = button.grab().toImage()
        # sample the fill next to the label (left quarter, vertical centre): flat accent, not a gradient
        fill = img.pixelColor(QPoint(8, img.height() // 2))
        on = QColor(theme.palette(dark).on_accent)
        assert _contrast(fill, on) >= 4.5, (dark, fill.name())


def test_status_text_colours_meet_text_contrast() -> None:
    for dark in (False, True):
        t = theme.palette(dark)
        for role in theme.STATUS_TEXT_COLORS:
            fg = theme.status_text_color(role, dark=dark)
            for bg in (t.surface, t.window_base):
                assert _contrast(fg, QColor(bg)) >= 4.5, (dark, role, bg)


# ------------------------------------------------------------------------------ quit paths
def test_close_prompts_when_only_subagents_are_running(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core)
    w.show()
    _wait_loaded(qtbot, w, hub)
    child = c.ChildSummary(id="kid", parent_id="sess_x", root_id="sess_x", title="Fit", status="running")
    w._on_child("sess_x", child)  # noqa: SLF001 - the host turn already ended; the child keeps working
    assert not w.running_session_ids()
    w.close()
    qtbot.waitUntil(lambda: w.close_prompt is not None, timeout=2000)
    box = w.close_prompt
    assert isinstance(box, QMessageBox) and "1 subagent is still running" in box.text()
    assert w.isVisible()


def test_request_quit_bypasses_the_prompt(qtbot, hub, fake_core, make_window, monkeypatch) -> None:
    w = make_window(fake_core)
    w.show()
    _wait_loaded(qtbot, w, hub)
    w._on_child("sess_x", c.ChildSummary(id="kid", parent_id="sess_x", root_id="sess_x", title="Fit"))  # noqa: SLF001
    quits: list[int] = []
    monkeypatch.setattr(QApplication.instance(), "quit", lambda: quits.append(1))
    request_quit(w)  # what SIGTERM / logout / --stop do
    assert quits == [1] and w._close_confirmed  # noqa: SLF001
    w.close()
    assert w.close_prompt is None and not w.isVisible()


def test_create_application_hooks_the_scheme_once(qapp) -> None:
    from PySide6.QtGui import QGuiApplication

    hints = QGuiApplication.styleHints()
    create_application()
    before = hints.receivers("2colorSchemeChanged(Qt::ColorScheme)")
    for _ in range(3):
        create_application()
    assert hints.receivers("2colorSchemeChanged(Qt::ColorScheme)") == before


# ------------------------------------------------------------------------------ layout
def test_first_drawer_open_leaves_the_composer_room(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core, real_chat=True)
    w.resize(1280, 800)
    w.show()
    _wait_loaded(qtbot, w, hub)
    w.open_drawer("files")
    QApplication.processEvents()
    total = sum(w.chat_split.sizes())
    drawer = w.chat_split.sizes()[1]
    # at most the share (or the drawer's own minimum width, which the splitter enforces) ...
    assert drawer <= max(int(total * DRAWER_MAX_SHARE), w.drawer.minimumSizeHint().width()) + 2
    # ... and the chat column keeps its room (it used to drop to ~240-280 px at 1280 px)
    assert w.chat_split.sizes()[0] >= CHAT_MIN_WIDTH
    from scigent.platforms.qt.chat.composer import Composer

    composer = w.findChild(Composer)
    assert composer is not None and composer.edit.placeholderText() == "Message Scigent…"


def test_hidden_workspace_panels_defer_their_reload(qtbot, hub, fake_core, make_window) -> None:
    w = make_window(fake_core)
    w.show()
    _wait_loaded(qtbot, w, hub)
    files = w.panels["files"]
    assert not files.isVisible()
    calls_before = sum(1 for name, _ in fake_core.calls if name == "list_files")
    w.rail.select_relative(1)  # switch session while the drawer is closed
    QApplication.processEvents()
    qtbot.wait(300)
    assert sum(1 for name, _ in fake_core.calls if name == "list_files") == calls_before
    w.open_drawer("files")  # shown: it catches up
    qtbot.waitUntil(lambda: sum(1 for n, _ in fake_core.calls if n == "list_files") > calls_before, timeout=3000)


# -------------------------------------------------------------------- native frame persistence
def test_native_window_restores_geometry_and_maximised_state(qtbot, hub, fake_core, make_window) -> None:
    """The native title bar is back: saved geometry and the maximised state come back on relaunch."""
    w = make_window(fake_core)
    assert not w.windowFlags() & Qt.WindowType.FramelessWindowHint
    w.resize(640, 480)  # inside the offscreen screen (restoreGeometry clamps to it)
    w.show()
    qtbot.waitExposed(w)
    normal = w.size()
    w.save_layout()
    w2 = make_window(fake_core)
    w2.show()
    qtbot.waitExposed(w2)
    assert w2.size() == normal and not w2.isMaximized()

    w2.showMaximized()
    qtbot.waitUntil(w2.isMaximized, timeout=3000)
    w2.save_layout()
    w3 = make_window(fake_core)
    assert w3.isMaximized() or bool(w3.windowState() & Qt.WindowState.WindowMaximized)
    w3.show()
    qtbot.waitUntil(w3.isMaximized, timeout=3000)

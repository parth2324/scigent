"""Throttling wave T3: the autonomy-mode control and the usage banner (FakeCore, offscreen, no model calls).

Mode control: the composer's action button is the ONE autonomy-mode control (no separate mode button):
its glyph shows the mode and a long press opens the 4-mode picker (a menu, not a slider); a choice goes
through ``set_throttle_mode`` and the button and the core agree; a core error reverts it.

Usage banner: hidden below 80 %; amber at soft (80 %), red at hard (95 %), neutral when THIS session is
parked; dismissable; follows the session; the user's next message unparks (FakeCore mirrors the runner).
"""

from __future__ import annotations

import time

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication, QToolButton

from scigent.platforms.qt import chrome
from scigent.platforms.qt import contracts as c
from scigent.platforms.qt.chat.action_button import LONG_PRESS_MS
from scigent.platforms.qt.chat.throttle_picker import ThrottlePicker
from scigent.platforms.qt.chat.usage_banner import UsageBanner, banner_color, banner_text
from scigent.platforms.qt.rendering.theme import status_color, warn_color

SID = "sess_blank"


def _plan(util: float, *, window: str = "five_hour", resets_in: float = 3_600) -> c.PlanUsage:
    now = time.time()
    return c.PlanUsage(
        windows=(
            c.PlanUsageWindow(window, "5-hour", util, resets_at=now + resets_in),
            c.PlanUsageWindow("seven_day", "Weekly", 0.10, resets_at=now + 86_400 * 3),
        ),
        observed_at=now,
    )


# ============================================================================== contract / FakeCore


def test_usage_limit_state_banner_priority() -> None:
    assert c.UsageLimitState().banner == "none"
    assert c.UsageLimitState(level="soft").banner == "soft"
    assert c.UsageLimitState(level="hard").banner == "hard"
    assert c.UsageLimitState(level="hard", parked="paused_quota").banner == "parked"
    assert c.UsageLimitState(level="ok", parked="paused_memory").banner == "parked"
    assert c.UsageLimitState(parked="active").banner == "none"  # not a park status
    assert "usage_state" in c.FACADE_METHODS


def test_fake_core_usage_state_follows_plan_usage_and_parks(fake_core) -> None:
    assert fake_core.usage_state(SID).banner == "none"  # the demo plan is at 42 %
    fake_core.set_plan_usage(_plan(0.80))
    st = fake_core.usage_state(SID)
    assert (st.level, st.window, st.utilization) == ("soft", "five_hour", 0.80)
    fake_core.set_plan_usage(_plan(0.95))
    assert fake_core.usage_state(SID).level == "hard"
    fake_core.set_plan_usage(None)
    assert fake_core.usage_state(SID) == c.UsageLimitState()
    fake_core.set_session_parked(SID, "paused_quota")
    assert fake_core.usage_state(SID).banner == "parked"
    assert fake_core.usage_state("sess_lactate").banner == "none"  # parked is per session
    with pytest.raises(ValueError):
        fake_core.set_session_parked(SID, "stopped")
    assert fake_core.usage_state("nope") == c.UsageLimitState()  # never raises


# ============================================================================== mode control


def _chat(make_chat, core):
    chat = make_chat(core, SID)
    QApplication.processEvents()
    return chat


def test_the_action_button_is_the_only_mode_control(fake_core, make_chat, qtbot) -> None:
    """No separate mode button: the action button's glyph shows the mode and its picker sets it."""
    chat = _chat(make_chat, fake_core)
    assert not hasattr(chat.composer, "mode_icon")
    assert not chat.findChildren(QToolButton, "modeIcon")
    with pytest.raises(ImportError):
        __import__("scigent.platforms.qt.chat.mode_icon")
    button = chat.composer.action_button
    picker = button.open_picker()
    assert chat.findChildren(ThrottlePicker) == [picker]
    picker.hide()


def test_long_press_opens_the_picker_and_a_choice_is_stored(fake_core, make_chat, qtbot) -> None:
    chat = _chat(make_chat, fake_core)
    button = chat.composer.action_button
    qtbot.waitUntil(lambda: button.mode == int(c.DEFAULT_THROTTLE_MODE), timeout=2000)
    qtbot.mousePress(button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: button.picker is not None and button.picker.isVisible(), timeout=LONG_PRESS_MS + 2000)
    picker = button.picker
    assert picker is not None and picker.armed
    qtbot.mouseRelease(button, Qt.MouseButton.LeftButton)
    assert picker.current == int(c.DEFAULT_THROTTLE_MODE)
    assert [int(m) for m in picker.modes] == [0, 1, 2, 3]  # a 4-item menu, not a slider
    # the picker never covers the text being typed
    edit_rect = chat.composer.edit.rect().translated(chat.composer.edit.mapToGlobal(QPoint(0, 0)))
    assert not picker.geometry().intersects(edit_rect)
    picker.choose(int(c.ThrottleMode.STEP_BY_STEP))
    qtbot.waitUntil(lambda: fake_core.get_throttle_mode(SID) is c.ThrottleMode.STEP_BY_STEP, timeout=2000)
    assert button.mode == 0
    assert button.glyph_name == chrome.throttle_glyph_name(0)
    assert "Step-by-step" in button.accessibleName()


def test_button_follows_the_session_mode(fake_core, make_chat, qtbot, hub) -> None:
    fake_core.set_throttle_mode("sess_lactate", c.ThrottleMode.PLAN_FIRST)
    chat = _chat(make_chat, fake_core)
    button = chat.composer.action_button
    hub.set_active_session("sess_lactate")
    qtbot.waitUntil(lambda: button.mode == int(c.ThrottleMode.PLAN_FIRST), timeout=2000)
    hub.set_active_session(SID)
    qtbot.waitUntil(lambda: button.mode == int(c.DEFAULT_THROTTLE_MODE), timeout=2000)


def test_a_core_error_reverts_the_mode(fake_core, make_chat, qtbot, monkeypatch) -> None:
    chat = _chat(make_chat, fake_core)
    button = chat.composer.action_button
    qtbot.waitUntil(lambda: button.mode == int(c.DEFAULT_THROTTLE_MODE), timeout=2000)

    def boom(_sid, _mode):
        raise c.CoreError("store is read-only")

    monkeypatch.setattr(fake_core, "set_throttle_mode", boom)
    button.modeChosen.emit(0)
    qtbot.waitUntil(lambda: chat.composer.error_label.isVisible(), timeout=2000)
    assert button.mode == int(c.DEFAULT_THROTTLE_MODE)


# ============================================================================== usage banner


def test_banner_text_and_roles() -> None:
    now = 1_000_000.0
    soft = c.UsageLimitState(level="soft", utilization=0.83, window="five_hour", resets_at=now + 600)
    assert banner_text(soft, now=now).startswith("Usage is at 83% of your 5-hour limit.")
    assert "New subagents wait" in banner_text(soft, now=now) and "Resets at" in banner_text(soft, now=now)
    hard = c.UsageLimitState(level="hard", utilization=0.97, window="seven_day")
    assert banner_text(hard, now=now).startswith("Usage is at 97% of your weekly limit.")
    assert "paused and saved" in banner_text(hard, now=now)
    assert banner_text(c.UsageLimitState(level="hard"), now=now).startswith("Your usage limit is reached.")
    parked = c.UsageLimitState(level="hard", parked="paused_quota", resets_at=now + 60)
    assert "send a message to continue" in banner_text(parked, now=now)
    assert "free memory" in banner_text(c.UsageLimitState(parked="paused_memory"), now=now)
    assert banner_text(c.UsageLimitState(), now=now) == ""
    assert banner_color("soft") == warn_color()  # amber
    assert banner_color("hard") == status_color("failed")  # red
    assert banner_color("parked") == status_color("stopped")  # calm neutral


def test_banner_hidden_below_soft_and_shown_at_soft_and_hard(fake_core, make_chat, qtbot) -> None:
    chat = _chat(make_chat, fake_core)
    banner = chat.usage_banner
    assert isinstance(banner, UsageBanner)
    qtbot.wait(50)
    assert not banner.isVisible()
    fake_core.set_plan_usage(_plan(0.81))
    banner.refresh()
    qtbot.waitUntil(lambda: banner.isVisible() and banner.kind == "soft", timeout=2000)
    assert "81%" in banner.label.text()
    # it sits above the status line and the composer
    assert banner.mapTo(chat, QPoint(0, 0)).y() < chat.composer.mapTo(chat, QPoint(0, 0)).y()
    fake_core.set_plan_usage(_plan(0.96))
    banner.refresh()
    qtbot.waitUntil(lambda: banner.kind == "hard", timeout=2000)
    assert banner.isVisible() and "96%" in banner.label.text()
    fake_core.set_plan_usage(_plan(0.30))
    banner.refresh()
    qtbot.waitUntil(lambda: not banner.isVisible(), timeout=2000)


def test_banner_dismiss_holds_until_the_kind_changes(fake_core, make_chat, qtbot, hub) -> None:
    fake_core.set_plan_usage(_plan(0.85))
    chat = _chat(make_chat, fake_core)
    banner = chat.usage_banner
    qtbot.waitUntil(lambda: banner.isVisible(), timeout=2000)
    qtbot.mouseClick(banner.close_button, Qt.MouseButton.LeftButton)
    assert not banner.isVisible()
    banner.refresh()
    qtbot.wait(100)
    assert not banner.isVisible()  # still soft: stays dismissed
    hub.set_active_session("sess_lactate")
    qtbot.wait(100)
    assert not banner.isVisible()  # soft is global: dismissed for every session
    fake_core.set_plan_usage(_plan(0.97))
    banner.refresh()
    qtbot.waitUntil(lambda: banner.isVisible() and banner.kind == "hard", timeout=2000)


def test_parked_banner_is_per_session_and_a_message_unparks(fake_core, make_chat, qtbot, hub) -> None:
    fake_core.set_session_parked(SID, "paused_quota")
    chat = _chat(make_chat, fake_core)
    banner = chat.usage_banner
    qtbot.waitUntil(lambda: banner.isVisible() and banner.kind == "parked", timeout=2000)
    assert "send a message to continue" in banner.label.text()
    hub.set_active_session("sess_lactate")
    qtbot.waitUntil(lambda: not banner.isVisible(), timeout=2000)
    hub.set_active_session(SID)
    qtbot.waitUntil(lambda: banner.kind == "parked" and banner.isVisible(), timeout=2000)
    assert fake_core.send_message(SID, "carry on").accepted
    banner.refresh()
    qtbot.waitUntil(lambda: not banner.isVisible(), timeout=2000)


def test_banner_refreshes_on_this_sessions_upsert(fake_core, make_chat, qtbot, hub) -> None:
    chat = _chat(make_chat, fake_core)
    banner = chat.usage_banner
    qtbot.wait(50)
    assert not banner.isVisible()
    fake_core.set_session_parked(SID, "paused_memory")
    hub.sessionUpserted.emit(c.SessionSummary(id=SID, title="x"))
    qtbot.waitUntil(lambda: banner.isVisible() and banner.kind == "parked", timeout=2000)
    assert "free memory" in banner.label.text()


def test_banner_never_shows_without_a_session(fake_core, qtbot, hub) -> None:
    fake_core.set_plan_usage(_plan(0.99))
    banner = UsageBanner(fake_core, hub)
    qtbot.addWidget(banner)
    banner.show()
    banner.set_session(None)
    qtbot.wait(50)
    assert not banner.isVisible()
    assert not banner.timer.isActive()

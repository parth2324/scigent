"""The composer's context ring (``chat/context_ring.py``) and ``CoreFacade.context_fill``."""

from __future__ import annotations

import dataclasses

from PySide6.QtGui import QColor

from scigent.platforms.qt.chat.context_ring import RING_STROKE, UNKNOWN_TOOLTIP, ContextRing, fill_level, tooltip_text
from scigent.platforms.qt.contracts import ContextFill, TurnStatus
from scigent.platforms.qt.rendering.theme import SHAPE, muted_color, palette, status_color, warn_color

SID = "sess_lactate"


def test_fill_levels_and_tooltip() -> None:
    assert fill_level(None) == "unknown"
    assert fill_level(ContextFill(10, 0)) == "unknown"
    assert fill_level(ContextFill(41_000, 200_000)) == "ok"
    assert fill_level(ContextFill(160_000, 200_000)) == "warn"
    assert fill_level(ContextFill(190_000, 200_000)) == "full"
    assert fill_level(ContextFill(300_000, 200_000)) == "full"
    assert ContextFill(300_000, 200_000).fraction == 1.0
    assert tooltip_text(ContextFill(41_000, 200_000)) == "Context: 41k / 200k tokens (21%)"
    assert tooltip_text(ContextFill(250_000, 1_000_000)) == "Context: 250k / 1M tokens (25%)"
    assert tooltip_text(None) == UNKNOWN_TOOLTIP


def test_ring_colours_and_accessibility(qtbot) -> None:
    ring = ContextRing()
    qtbot.addWidget(ring)
    assert ring.accessibleName() == "Context window usage"
    assert ring.toolTip() == UNKNOWN_TOOLTIP
    ring.set_fill(ContextFill(41_000, 200_000))
    assert ring.arc_color() == muted_color()  # calm at rest: a neutral arc, no accent mark
    assert ring.arc_color() != palette().color("accent")
    ring.set_fill(ContextFill(159_000, 200_000))  # just under 80 %: still neutral
    assert ring.arc_color() == muted_color()
    ring.set_fill(ContextFill(170_000, 200_000))
    assert ring.arc_color() == warn_color()  # the dedicated amber, not "needs you" (azure in champagne)
    ring.set_fill(ContextFill(195_000, 200_000))
    assert ring.arc_color() == status_color("failed")
    assert "98%" in ring.accessibleDescription()
    ring.show()
    ring.grab()  # paints without error in every state
    ring.set_fill(None)
    ring.grab()


def test_fake_core_context_fill(fake_core) -> None:
    assert fake_core.context_fill(SID) == ContextFill(41_000, 200_000)
    assert fake_core.context_fill("nope") is None
    fake_core.set_context_fill(SID, None)
    assert fake_core.context_fill(SID) is None


def test_ring_follows_session_and_turn_end(fake_core, make_chat, qtbot) -> None:
    chat = make_chat(fake_core, SID)
    ring = chat.context_ring
    assert ring.parent() is not chat.controls  # its own accessory: it must not hide with the profile label
    qtbot.waitUntil(lambda: ring.fill == ContextFill(41_000, 200_000), timeout=3000)
    assert ring.isVisible()
    assert ring.toolTip() == "Context: 41k / 200k tokens (21%)"
    fake_core.set_context_fill(SID, ContextFill(192_000, 200_000))
    chat.hub.turnStateChanged.emit(TurnStatus(SID, "idle"))
    qtbot.waitUntil(lambda: ring.level == "full", timeout=3000)
    fake_core.set_context_fill(SID, None)
    chat.hub.turnStateChanged.emit(TurnStatus("other", "idle"))  # another session: ignored
    qtbot.wait(50)
    assert ring.level == "full"
    ring.set_session(None)
    assert ring.fill is None and not ring.isVisible()


def test_ring_shows_when_runtime_controls_are_not_editable(fake_core, make_chat, qtbot, monkeypatch) -> None:
    """The default claude_code backend: no editable controls (the profile label hides), the ring still shows."""
    original = fake_core.get_runtime_controls
    monkeypatch.setattr(
        fake_core, "get_runtime_controls", lambda sid: dataclasses.replace(original(sid), editable=False)
    )
    chat = make_chat(fake_core, SID)
    qtbot.waitUntil(lambda: chat.controls.controls is not None, timeout=3000)
    assert not chat.controls.isVisible()
    ring = chat.context_ring
    qtbot.waitUntil(lambda: ring.fill == ContextFill(41_000, 200_000), timeout=3000)
    assert ring.isVisible() and ring.width() > 0
    assert chat.composer.isAncestorOf(ring)  # docked in the composer's action row


def test_ring_refreshes_after_a_runtime_controls_change(fake_core, make_chat, qtbot) -> None:
    chat = make_chat(fake_core, SID)
    ring = chat.context_ring
    qtbot.waitUntil(lambda: chat.controls.controls is not None and ring.fill is not None, timeout=3000)
    fake_core.set_context_fill(SID, ContextFill(41_000, 1_000_000))  # e.g. a model with a bigger window
    chat.controls.changed.emit(chat.controls.controls)
    qtbot.waitUntil(lambda: ring.fill == ContextFill(41_000, 1_000_000), timeout=3000)
    # the profile label's accessible description mirrors the value (the ring itself takes no focus)
    assert chat.controls.button.accessibleDescription() == "Context: 41k / 1M tokens (4%)"


def _close(a: QColor, b: QColor, tol: int = 40) -> bool:
    return abs(a.red() - b.red()) + abs(a.green() - b.green()) + abs(a.blue() - b.blue()) <= tol


def test_ring_is_a_track_with_a_progress_arc_not_a_pie(qtbot) -> None:
    """A faint circular track with an arc stroked along it, clockwise from 12 o'clock: at 50 % the right
    side of the ring carries the arc colour, the left side only the faint track; the centre stays empty
    (no filled wedge); unknown = the track only."""
    ring = ContextRing()
    qtbot.addWidget(ring)
    ring.show()
    cx, cy = ring.width() // 2, ring.height() // 2
    r = round((SHAPE.glyph - RING_STROKE) / 2)  # on the stroke path
    ring.set_fill(ContextFill(100_000, 200_000))
    img = ring.grab().toImage()
    arc = ring.arc_color()
    assert _close(img.pixelColor(cx + r, cy), arc)  # 3 o'clock: on the arc
    left = img.pixelColor(cx - r, cy)  # 9 o'clock: the faint track, not the arc
    assert 0 < left.alpha() < 120
    assert img.pixelColor(cx + 3, cy + 1).alpha() < 40  # inside the ring: no pie wedge
    assert img.pixelColor(cx, cy).alpha() < 40
    ring.set_fill(ContextFill(20_000, 200_000))  # low fill: a short arc near the top-right of the ring
    img = ring.grab().toImage()
    near_top_right = [img.pixelColor(x, y) for x in range(cx + 1, cx + 4) for y in range(cy - r - 1, cy - r + 2)]
    assert any(_close(c, ring.arc_color()) for c in near_top_right)  # just clockwise of 12 o'clock
    assert img.pixelColor(cx + r, cy).alpha() < 120  # 3 o'clock not reached at 10 %
    ring.set_fill(None)
    img = ring.grab().toImage()
    assert img.pixelColor(cx, cy).alpha() < 40  # nothing inside the ring when unknown
    assert 0 < img.pixelColor(cx, cy - r).alpha() < 120  # only the faint track at 12 o'clock

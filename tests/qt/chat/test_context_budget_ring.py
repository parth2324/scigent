"""The context ring fills against the effective context budget, not the raw window
(DECISIONS 2026-12-24, "Context window vs budget"), and ``RealCore.context_fill`` reports both."""

from __future__ import annotations

from types import SimpleNamespace

from scigent.platforms.qt.chat.context_ring import ContextRing, fill_level, tooltip_text
from scigent.platforms.qt.contracts import ContextFill
from scigent.platforms.qt.core import real_core
from scigent.platforms.qt.rendering.theme import muted_color, warn_color


def test_fill_is_used_over_budget_capped_by_window() -> None:
    fill = ContextFill(200_000, 1_000_000, 400_000)
    assert fill.limit == 400_000 and fill.fraction == 0.5
    assert ContextFill(100_000, 200_000, 400_000).limit == 200_000  # a budget never exceeds the window
    assert ContextFill(100_000, 200_000).limit == 200_000  # no budget reported: the window
    assert fill_level(ContextFill(340_000, 1_000_000, 400_000)) == "warn"  # 85 % of the budget
    assert fill_level(ContextFill(390_000, 1_000_000, 400_000)) == "full"
    assert fill_level(ContextFill(340_000, 1_000_000)) == "ok"  # the same use is calm against the window


def test_tooltip_names_budget_and_real_window() -> None:
    assert tooltip_text(ContextFill(100_000, 1_000_000, 400_000)) == (
        "Context: 100k / 400k budget (25%) · model window 1M"
    )
    assert tooltip_text(ContextFill(50_000, 200_000, 400_000)) == (
        "Context: 50k / 200k budget (25%) · model window 200k"
    )
    assert tooltip_text(ContextFill(41_000, 200_000)) == "Context: 41k / 200k tokens (21%)"


def test_ring_colour_tracks_the_budget(qtbot) -> None:
    ring = ContextRing()
    qtbot.addWidget(ring)
    ring.set_fill(ContextFill(340_000, 1_000_000, 400_000))
    assert ring.arc_color() == warn_color()
    assert "model window 1M" in ring.toolTip()
    ring.set_fill(ContextFill(100_000, 1_000_000, 400_000))
    assert ring.arc_color() == muted_color()
    ring.show()
    ring.grab()


def test_fake_core_seeded_sessions_report_a_budget(fake_core) -> None:
    other = next(s.id for s in fake_core.list_sessions() if s.id != "sess_lactate")
    fill = fake_core.context_fill(other)
    assert fill is not None and fill.budget == 400_000 and fill.window == 1_000_000


class _Config(SimpleNamespace):
    worker_model = "default-model"

    def context_budget(self, window: int) -> int:
        """Cap a 400k budget at the window."""
        return min(400_000, window) if window > 0 else 400_000


def test_real_core_window_and_budget_use_the_config_contract(monkeypatch) -> None:
    windows = {"some-model": 200_000, "default-model": 1_000_000}
    calls: list[str] = []

    def window_for(model: str, config: object) -> int:
        calls.append(model)
        return windows[model]

    monkeypatch.setattr("scigent.model.runtime_controls.context_window_tokens_for_model", window_for)
    cfg = _Config()
    assert real_core._context_window_and_budget(cfg, "some-model") == (200_000, 200_000)  # never above the window
    assert real_core._context_window_and_budget(cfg, None) == (1_000_000, 400_000)  # the worker's default model
    assert calls == ["some-model", "default-model"]


def test_real_core_budget_matches_the_real_config(monkeypatch) -> None:
    from scigent.config import ScigentConfig

    monkeypatch.delenv("SCIGENT_CONTEXT_BUDGET_TOKENS", raising=False)
    cfg = ScigentConfig(context_budget_tokens=300_000, enable_1m_context=True)
    assert real_core._context_window_and_budget(cfg, None) == (1_000_000, 300_000)
    small = ScigentConfig(context_budget_tokens=600_000, enable_1m_context=False)
    assert real_core._context_window_and_budget(small, None) == (200_000, 200_000)


def test_real_core_context_fill_carries_budget(monkeypatch) -> None:
    core = real_core.RealCore.__new__(real_core.RealCore)
    core.config = _Config()
    monkeypatch.setattr("scigent.model.runtime_controls.context_window_tokens_for_model", lambda model, config: 1_000_000)
    monkeypatch.setattr(real_core.RealCore, "_session_host_model", lambda self, sid: None)
    monkeypatch.setattr(real_core.RealCore, "_state_db", lambda self: object())
    monkeypatch.setattr(real_core, "_last_prompt_tokens", lambda db, sid: 120_000)
    assert core.context_fill("s1") == ContextFill(120_000, 1_000_000, 400_000)
    monkeypatch.setattr(real_core, "_last_prompt_tokens", lambda db, sid: None)
    assert core.context_fill("s1") is None

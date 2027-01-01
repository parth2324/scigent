"""Settings "Context budget" (DECISIONS 2026-12-24, "Context window vs budget").

The pane stores the budget in QSettings like the depth / RAM policy; :func:`policy_config_overrides`
turns it into ``ScigentConfig.context_budget_tokens`` at core start (``app.policy_config``), so the
enforcing code (compression, built from ``ScigentConfig.from_env()``) sees it. The row shows the
budget capped by the model's real window.
"""

from __future__ import annotations

import pytest
from PySide6.QtCore import QSettings

from scigent.platforms.qt import app as qt_app
from scigent.platforms.qt.shell import bottom_drawer
from scigent.platforms.qt.shell.bottom_drawer import (
    CONTEXT_BUDGET_KEY,
    CONTEXT_BUDGET_PRESETS,
    MAX_DELEGATION_DEPTH_KEY,
    SettingsPane,
    policy_config_overrides,
)


@pytest.fixture(autouse=True)
def _isolated_process_overrides(monkeypatch) -> None:
    import scigent.config as config_mod

    monkeypatch.setattr(config_mod, "_PROCESS_OVERRIDES", {})


@pytest.fixture
def store(tmp_path) -> QSettings:
    return QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)


@pytest.fixture
def window(monkeypatch) -> dict[str, int]:
    """Pin the model window the cap hint reads (no provider lookup)."""
    windows = {"default": 200_000}
    monkeypatch.setattr(bottom_drawer, "_model_window", lambda model: windows.get(model or "default", 1_000_000))
    return windows


@pytest.fixture
def pane(qtbot, store, window) -> SettingsPane:
    widget = SettingsPane(store)
    qtbot.addWidget(widget)
    return widget


def _choose(pane: SettingsPane, value: object) -> None:
    combo = pane.budget_combo
    combo.setCurrentIndex(combo.findData(value))
    combo.activated.emit(combo.currentIndex())


def test_row_sits_with_the_run_policy_and_defaults_to_core(pane, store) -> None:
    form = pane.layout().itemAt(0).layout()
    labels = [form.itemAt(r, form.ItemRole.LabelRole) for r in range(form.rowCount())]
    texts = [w.widget().text() for w in labels if w is not None and w.widget() is not None]
    assert texts.index("Context budget") == texts.index("Max delegation depth") + 1
    data = [pane.budget_combo.itemData(i) for i in range(pane.budget_combo.count())]
    assert data == [0, *CONTEXT_BUDGET_PRESETS, "custom"]
    assert pane.budget_combo.currentIndex() == 0 and pane.budget_combo.currentText() == "Core default (400k)"
    assert pane.context_budget() == 0 and not pane.budget_spin.isEnabled()
    assert "context_budget_tokens" not in policy_config_overrides(store, environ={})


def test_presets_and_custom_persist_and_reload(qtbot, pane, store) -> None:
    _choose(pane, 600_000)
    assert int(store.value(CONTEXT_BUDGET_KEY)) == 600_000
    _choose(pane, "custom")
    assert pane.budget_spin.isEnabled()
    pane.budget_spin.setValue(350)
    assert int(store.value(CONTEXT_BUDGET_KEY)) == 350_000 and pane.context_budget() == 350_000
    again = SettingsPane(store)
    qtbot.addWidget(again)
    assert again.budget_combo.currentData() == "custom" and again.budget_spin.value() == 350
    _choose(again, 1_000_000)
    third = SettingsPane(store)
    qtbot.addWidget(third)
    assert third.budget_combo.currentData() == 1_000_000 and not third.budget_spin.isEnabled()
    _choose(third, 0)
    assert not store.value(CONTEXT_BUDGET_KEY)


def test_custom_spin_does_not_store_while_a_preset_is_chosen(pane, store) -> None:
    _choose(pane, 200_000)
    pane.budget_spin.setValue(700)
    assert int(store.value(CONTEXT_BUDGET_KEY)) == 200_000


def test_cap_hint_follows_the_model_window(pane, window) -> None:
    _choose(pane, 400_000)
    assert pane.budget_effective.text() == "capped at 200k: the model window is 200k"
    _choose(pane, 200_000)
    assert pane.budget_effective.text() == "of a 200k model window"
    window["default"] = 1_000_000
    _choose(pane, 600_000)
    assert pane.budget_effective.text() == "of a 1M model window"
    model = pane.model_combo.itemData(1)  # a default model for new sessions with a smaller window
    window[model] = 200_000
    pane.model_combo.setCurrentIndex(1)
    pane.model_combo.activated.emit(1)
    assert pane.budget_effective.text().startswith("capped at 200k")


def test_bad_stored_values_are_ignored(store) -> None:
    for bad in ("lots", "-5", str(10_000_000), "10"):
        store.setValue(CONTEXT_BUDGET_KEY, bad)
        assert "context_budget_tokens" not in policy_config_overrides(store, environ={})


def test_environment_budget_wins_over_the_stored_choice(store) -> None:
    store.setValue(CONTEXT_BUDGET_KEY, 400_000)
    store.setValue(MAX_DELEGATION_DEPTH_KEY, 2)
    env = {"SCIGENT_CONTEXT_BUDGET_TOKENS": "300000"}
    assert policy_config_overrides(store, environ=env) == {"max_delegation_depth": 2}


def test_budget_reaches_the_enforcing_config(store, monkeypatch) -> None:
    from scigent.config import ScigentConfig

    monkeypatch.delenv("SCIGENT_CONTEXT_BUDGET_TOKENS", raising=False)
    store.setValue(CONTEXT_BUDGET_KEY, 600_000)
    assert policy_config_overrides(store, environ={}) == {"context_budget_tokens": 600_000}
    cfg = qt_app.policy_config(store)
    assert cfg is not None and cfg.context_budget_tokens == 600_000
    env_cfg = ScigentConfig.from_env()  # what the enforcing paths build
    assert env_cfg.context_budget_tokens == 600_000
    from scigent.model.runtime_controls import context_window_tokens_for_model

    window = context_window_tokens_for_model(env_cfg.worker_model, env_cfg)
    assert env_cfg.context_budget(window) == min(600_000, window)


def test_core_default_label_reads_the_environment(qtbot, store, window, monkeypatch) -> None:
    monkeypatch.setenv("SCIGENT_CONTEXT_BUDGET_TOKENS", "250000")
    widget = SettingsPane(store)
    qtbot.addWidget(widget)
    assert widget.budget_combo.itemText(0) == "Core default (250k)"

"""Settings run policy (throttling plan T3): RAM fan-out policy + reserve, max delegation depth.

The pane stores the choice in QSettings; :func:`policy_config_overrides` turns it into ScigentConfig
fields at core start (``app.policy_config``), with explicit environment variables winning.
"""

from __future__ import annotations

import pytest
from PySide6.QtCore import QSettings

from scigent.platforms.qt import app as qt_app
from scigent.platforms.qt.shell.bottom_drawer import (
    FANOUT_POLICY_KEY,
    FANOUT_RESERVE_GB_KEY,
    MAX_DELEGATION_DEPTH_KEY,
    SettingsPane,
    policy_config_overrides,
)
from scigent.runtime.ram_governor import DEFAULT_RESERVE_GB


@pytest.fixture
def store(tmp_path) -> QSettings:
    return QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)


@pytest.fixture
def pane(qtbot, store) -> SettingsPane:
    widget = SettingsPane(store)
    qtbot.addWidget(widget)
    return widget


def _choose(pane: SettingsPane, policy: str) -> None:
    combo = pane.policy_combo
    combo.setCurrentIndex(combo.findData(policy))
    combo.activated.emit(combo.currentIndex())


def test_defaults_mean_no_overrides(pane, store) -> None:
    assert pane.fanout_policy() == "" and pane.policy_combo.currentText() == "Core default"
    assert [pane.policy_combo.itemData(i) for i in range(pane.policy_combo.count())] == ["", "high", "custom", "none"]
    assert not pane.reserve_spin.isEnabled()  # only Custom uses the reserve
    assert pane.reserve_spin.value() == DEFAULT_RESERVE_GB
    assert pane.depth_spin.value() == 0 and pane.depth_spin.text().startswith("Core default")
    assert policy_config_overrides(store, environ={}) == {}


def test_custom_policy_with_reserve_and_depth_persist_and_reload(qtbot, pane, store) -> None:
    _choose(pane, "custom")
    assert pane.reserve_spin.isEnabled()
    pane.reserve_spin.setValue(3.5)
    pane.depth_spin.setValue(5)
    assert store.value(FANOUT_POLICY_KEY) == "custom"
    assert float(store.value(FANOUT_RESERVE_GB_KEY)) == 3.5
    assert int(store.value(MAX_DELEGATION_DEPTH_KEY)) == 5
    assert policy_config_overrides(store, environ={}) == {
        "fanout_policy": "custom",
        "fanout_reserve_gb": 3.5,
        "max_delegation_depth": 5,
    }
    again = SettingsPane(store)  # a new window reads the stored choice back
    qtbot.addWidget(again)
    assert again.fanout_policy() == "custom" and again.reserve_spin.value() == 3.5
    assert again.depth_spin.value() == 5 and again.reserve_spin.isEnabled()


def test_high_and_none_skip_the_reserve_and_depth_zero_clears(pane, store) -> None:
    pane.reserve_spin.setValue(4.0)
    _choose(pane, "high")
    assert not pane.reserve_spin.isEnabled()
    assert policy_config_overrides(store, environ={}) == {"fanout_policy": "high"}
    _choose(pane, "none")
    pane.depth_spin.setValue(2)
    assert policy_config_overrides(store, environ={}) == {"fanout_policy": "none", "max_delegation_depth": 2}
    pane.depth_spin.setValue(0)
    _choose(pane, "")
    assert policy_config_overrides(store, environ={}) == {}


def test_environment_wins_and_bad_stored_values_are_ignored(store) -> None:
    store.setValue(FANOUT_POLICY_KEY, "custom")
    store.setValue(FANOUT_RESERVE_GB_KEY, "6")
    store.setValue(MAX_DELEGATION_DEPTH_KEY, 4)
    assert policy_config_overrides(store, environ={"SCIGENT_FANOUT_POLICY": "high"}) == {"max_delegation_depth": 4}
    assert policy_config_overrides(store, environ={"SCIGENT_FANOUT_RESERVE_GB": "1"}) == {
        "fanout_policy": "custom",
        "max_delegation_depth": 4,
    }
    store.setValue(FANOUT_POLICY_KEY, "turbo")
    store.setValue(MAX_DELEGATION_DEPTH_KEY, "-1")
    assert policy_config_overrides(store, environ={}) == {}
    store.setValue(FANOUT_POLICY_KEY, "custom")
    store.setValue(FANOUT_RESERVE_GB_KEY, "lots")
    assert policy_config_overrides(store, environ={}) == {"fanout_policy": "custom"}


@pytest.fixture(autouse=True)
def _isolated_process_overrides(monkeypatch) -> None:
    import scigent.config as config_mod

    monkeypatch.setattr(config_mod, "_PROCESS_OVERRIDES", {})


def test_app_builds_the_core_config_from_the_policy(store, monkeypatch) -> None:
    for name in ("SCIGENT_FANOUT_POLICY", "SCIGENT_FANOUT_RESERVE_GB", "SCIGENT_CAPACITY_MANAGER"):
        monkeypatch.delenv(name, raising=False)
    assert qt_app.policy_config(store) is None  # nothing chosen: the core reads its own defaults
    store.setValue(FANOUT_POLICY_KEY, "custom")
    store.setValue(FANOUT_RESERVE_GB_KEY, "3")
    store.setValue(MAX_DELEGATION_DEPTH_KEY, 6)
    cfg = qt_app.policy_config(store)
    assert cfg is not None
    assert (cfg.fanout_policy, cfg.fanout_reserve_gb, cfg.max_delegation_depth) == ("custom", 3.0, 6)
    assert cfg.capacity_manager is True  # a policy turns the capacity manager on


def test_app_drops_a_policy_the_config_rejects(store, monkeypatch) -> None:
    monkeypatch.setattr(
        "scigent.platforms.qt.shell.bottom_drawer.policy_config_overrides",
        lambda *_a, **_k: {"max_delegation_depth": 0},
    )
    assert qt_app.policy_config(store) is None


def test_policy_reaches_the_enforcing_paths(store, monkeypatch) -> None:
    """Finding 26: the paths that enforce the policy build ``ScigentConfig.from_env()``; they must see
    the Settings depth / fan-out policy, not the env-only defaults."""
    from scigent.config import ScigentConfig
    from scigent.delegation import depth

    for name in ("SCIGENT_FANOUT_POLICY", "SCIGENT_FANOUT_RESERVE_GB", "SCIGENT_CAPACITY_MANAGER"):
        monkeypatch.delenv(name, raising=False)
    assert ScigentConfig.from_env().max_delegation_depth == 3
    store.setValue(FANOUT_POLICY_KEY, "none")
    store.setValue(MAX_DELEGATION_DEPTH_KEY, 1)
    assert qt_app.policy_config(store) is not None
    env_cfg = ScigentConfig.from_env()
    assert (env_cfg.max_delegation_depth, env_cfg.fanout_policy) == (1, "none")
    # delegate_task's depth refusal (spawn) and the CLI spawn-depth env (fanout) read this config.
    assert depth.depth_refusal(1, env_cfg) is not None
    assert depth.cli_spawn_depth_env(env_cfg, 0) == {depth.CLI_SPAWN_DEPTH_ENV: "1"}


def test_rejected_policy_leaves_process_overrides_untouched(store, monkeypatch) -> None:
    from scigent.config import ScigentConfig

    monkeypatch.setattr(
        "scigent.platforms.qt.shell.bottom_drawer.policy_config_overrides",
        lambda *_a, **_k: {"max_delegation_depth": 0},
    )
    assert qt_app.policy_config(store) is None
    assert ScigentConfig.from_env().max_delegation_depth == 3

"""Config knobs for persistent sessions / capacity / fan-out: defaults, env readers, reject-never-clamp."""

from __future__ import annotations

import os

import pytest
from pydantic import ValidationError

from scigent.config import ScigentConfig

_KNOB_ENVS = [
    "SCIGENT_PERSISTENT_SESSIONS",
    "SCIGENT_FANOUT_POLICY",
    "SCIGENT_SESSION_FORK",
    "SCIGENT_SESSION_RESUME_AFTER_RESTART",
    "SCIGENT_MAX_LIVE_SESSIONS",
    "SCIGENT_MAX_FANOUT_PROCESSES",
    "SCIGENT_MAX_CHILDREN_PER_FANOUT",
    "SCIGENT_CLI_MEMORY_BUDGET_MB",
    "SCIGENT_SESSION_IDLE_TTL_S",
    "SCIGENT_SESSION_RECYCLE_TURNS",
    "SCIGENT_SESSION_RECYCLE_MB",
    "SCIGENT_TURN_STALL_S",
    "SCIGENT_CHILD_STALL_S",
    "SCIGENT_HOST_LOOP_SHARDS",
    "SCIGENT_MAX_RESIDENT_AGENTS",
    "SCIGENT_CAPACITY_ADMISSION_WAIT_S",
    "SCIGENT_FANOUT_QUEUE_PER_SESSION",
    "SCIGENT_FANOUT_QUEUE_GLOBAL",
]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    for name in _KNOB_ENVS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SCIGENT_HOME", str(tmp_path))


def test_defaults() -> None:
    cfg = ScigentConfig.from_env()
    assert cfg.persistent_sessions is True
    assert cfg.fanout_policy == "custom" and cfg.fanout_reserve_gb == 2.0
    assert cfg.session_fork is False and cfg.session_resume_after_restart is False
    for derived in (
        cfg.max_live_sessions,
        cfg.max_fanout_processes,
        cfg.max_children_per_fanout,
        cfg.cli_memory_budget_mb,
        cfg.session_idle_ttl_s,
    ):
        assert derived is None
    assert (cfg.session_recycle_turns, cfg.session_recycle_mb) == (150, 200)
    assert (cfg.turn_stall_s, cfg.child_stall_s) == (300, 900)
    assert (cfg.host_loop_shards, cfg.max_resident_agents, cfg.capacity_admission_wait_s) == (1, 64, 120)
    assert (cfg.fanout_queue_per_session, cfg.fanout_queue_global) == (4, 16)


def test_env_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCIGENT_PERSISTENT_SESSIONS", "0")
    monkeypatch.setenv("SCIGENT_FANOUT_POLICY", " High ")
    monkeypatch.setenv("SCIGENT_MAX_CHILDREN_PER_FANOUT", "12")
    monkeypatch.setenv("SCIGENT_SESSION_IDLE_TTL_S", "60")
    monkeypatch.setenv("SCIGENT_CLI_MEMORY_BUDGET_MB", "")  # blank = unset
    cfg = ScigentConfig.from_env()
    assert cfg.persistent_sessions is False and cfg.fanout_policy == "high"
    assert cfg.max_children_per_fanout == 12
    assert cfg.session_idle_ttl_s == 60
    assert cfg.cli_memory_budget_mb is None


@pytest.mark.parametrize(
    ("env", "value"),
    [
        ("SCIGENT_FANOUT_POLICY", "laptop"),
        ("SCIGENT_MAX_LIVE_SESSIONS", "0"),
        ("SCIGENT_MAX_CHILDREN_PER_FANOUT", "13"),
        ("SCIGENT_MAX_FANOUT_PROCESSES", "-1"),
        ("SCIGENT_CLI_MEMORY_BUDGET_MB", "0"),
        ("SCIGENT_SESSION_RECYCLE_TURNS", "0"),
        ("SCIGENT_HOST_LOOP_SHARDS", "0"),
        ("SCIGENT_FANOUT_QUEUE_PER_SESSION", "20"),
        ("SCIGENT_CAPACITY_ADMISSION_WAIT_S", "0"),
    ],
)
def test_invalid_values_raise(monkeypatch: pytest.MonkeyPatch, env: str, value: str) -> None:
    monkeypatch.setenv(env, value)
    with pytest.raises((ValueError, ValidationError)):
        ScigentConfig.from_env()


@pytest.mark.parametrize(
    ("env", "value", "field"),
    [
        ("SCIGENT_PERSISTENT_SESSIONS", "ture", "persistent_sessions"),
        ("SCIGENT_MAX_LIVE_SESSIONS", "four", "max_live_sessions"),
        ("SCIGENT_SESSION_RECYCLE_MB", "1.5", "session_recycle_mb"),
    ],
)
def test_unreadable_values_fall_back_to_the_default(
    monkeypatch: pytest.MonkeyPatch, env: str, value: str, field: str
) -> None:
    monkeypatch.delenv(env, raising=False)
    default = getattr(ScigentConfig.from_env(), field)
    monkeypatch.setenv(env, value)
    assert getattr(ScigentConfig.from_env(), field) == default


def test_programmatic_invalid_raises() -> None:
    with pytest.raises(ValidationError):
        ScigentConfig(max_children_per_fanout=0)
    with pytest.raises(ValidationError):
        ScigentConfig(fanout_policy="sometimes")
    with pytest.raises(ValidationError):
        ScigentConfig(fanout_reserve_gb=-5)


def test_env_untouched_by_reading() -> None:
    before = dict(os.environ)
    ScigentConfig.from_env()
    assert dict(os.environ) == before

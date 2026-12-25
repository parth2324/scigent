"""RealCore.usage_state (throttling wave T3): the governor's fresh level + this session's parked status.

No host, no database writes, no model calls: the governor reads an injected sample source and the
session row comes from a stub state DB.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="Qt UI tests need PySide6 (the `qt` extra)")

from scigent.platforms.qt import contracts as c  # noqa: E402
from scigent.platforms.qt.core.real_core import RealCore  # noqa: E402
from scigent.runtime import park, usage_governor  # noqa: E402


@pytest.fixture
def governor(monkeypatch: pytest.MonkeyPatch):
    box: dict[str, Any] = {"sample": None}
    gov = usage_governor.UsageGovernor(sample_source=lambda: box["sample"], error_source=lambda: None)
    monkeypatch.setattr(usage_governor, "get_governor", lambda: gov)
    return box


def _sample(util: float, *, status: str = "allowed") -> dict[str, Any]:
    now = time.time()
    return {
        "observed_at": now,
        "windows": {
            "five_hour": {"utilization": util, "resets_at": now + 1800, "status": status},
            "seven_day": {"utilization": 0.1, "resets_at": now + 86_400, "status": "allowed"},
        },
    }


class _StateDB:
    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self.rows = rows

    def get_session(self, sid: str) -> dict[str, Any] | None:
        return self.rows.get(sid)


def _core(monkeypatch: pytest.MonkeyPatch, rows: dict[str, dict[str, Any]], owned: set[str]) -> RealCore:
    core = RealCore()

    def require_owned(sid: str) -> None:
        if sid not in owned:
            raise c.SessionNotFound(sid)

    monkeypatch.setattr(core, "_require_owned", require_owned)
    monkeypatch.setattr(core, "_state_db", lambda: _StateDB(rows))
    return core


def test_parked_statuses_match_the_park_module() -> None:
    assert frozenset(park.PARK_STATUSES) == c.PARKED_STATUSES


def test_levels_follow_the_governor(governor, monkeypatch: pytest.MonkeyPatch) -> None:
    core = _core(monkeypatch, {"s": {"status": "active"}}, {"s"})
    assert core.usage_state("s") == c.UsageLimitState()  # no sample yet
    governor["sample"] = _sample(0.5)
    st = core.usage_state("s")
    assert (st.level, st.window, st.utilization, st.parked) == ("ok", "five_hour", 0.5, None)
    governor["sample"] = _sample(0.82)
    st = core.usage_state("s")
    assert st.level == "soft" and st.banner == "soft" and st.resets_at is not None
    governor["sample"] = _sample(0.96)
    assert core.usage_state("s").banner == "hard"
    governor["sample"] = _sample(0.2, status="rejected")
    assert core.usage_state("s").level == "hard"


def test_parked_status_is_read_for_owned_sessions_only(governor, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = {"mine": {"status": "paused_quota"}, "theirs": {"status": "paused_memory"}, "live": {"status": "active"}}
    core = _core(monkeypatch, rows, {"mine", "live"})
    governor["sample"] = _sample(0.97)
    assert core.usage_state("mine").banner == "parked"
    assert core.usage_state("mine").parked == "paused_quota"
    assert core.usage_state("live").parked is None
    foreign = core.usage_state("theirs")
    assert foreign.parked is None and foreign.level == "hard"  # global level still reported
    assert core.usage_state("").parked is None


def test_usage_state_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken():
        raise RuntimeError("no governor")

    monkeypatch.setattr(usage_governor, "get_governor", broken)
    core = RealCore()  # never started: ownership check fails, swallowed
    assert core.usage_state("anything") == c.UsageLimitState()

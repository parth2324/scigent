"""Doctor rows: system_profile and auth_mode."""

from __future__ import annotations

import pytest

from scigent import onboarding
from scigent.config import ScigentConfig
from scigent.runtime import capacity


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SCIGENT_HOME", str(tmp_path))
    monkeypatch.delenv("SCIGENT_CAPACITY_MANAGER", raising=False)


def _fake_probe(avail_gb: float):
    def probe(disk_paths=()) -> capacity.SystemSample:
        return capacity.SystemSample(total_mb=16 * 1024, avail_mb=avail_gb * 1024, cores_logical=8, platform="test")

    return probe


def test_system_profile_row_off(home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(capacity, "probe_system", _fake_probe(8))
    row = onboarding._check_system_profile(ScigentConfig())
    assert row.name == "system_profile" and row.ok
    assert "capacity manager off" in row.detail and "16.0 GB" in row.detail
    assert "fanout_mode=legacy" in row.detail


def test_system_profile_row_on(home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(capacity, "probe_system", _fake_probe(8))
    row = onboarding._check_system_profile(ScigentConfig(capacity_manager=True))
    assert row.ok and "CLI budget 4065 MB" in row.detail and "pressure green" in row.detail


def test_system_profile_row_red_is_not_ok(home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(capacity, "probe_system", _fake_probe(1))
    row = onboarding._check_system_profile(ScigentConfig(capacity_manager=True))
    assert not row.ok and "pressure red" in row.detail
    assert onboarding._check_system_profile(ScigentConfig()).ok  # off: informational only


def test_system_profile_row_probe_failure(home, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(disk_paths=()):
        raise OSError("no probe")

    monkeypatch.setattr(capacity, "probe_system", boom)
    row = onboarding._check_system_profile(ScigentConfig())
    assert not row.ok and "probe failed" in row.detail


def test_auth_mode_row(monkeypatch: pytest.MonkeyPatch) -> None:
    row = onboarding._check_auth_mode()
    assert row.name == "auth_mode" and row.ok

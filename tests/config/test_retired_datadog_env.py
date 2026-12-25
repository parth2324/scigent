"""Leftover Datadog env/config is inert after the Datadog sink was removed.

Stale ``DD_*`` / ``DATADOG_*`` values must not crash config, onboarding or org hydration;
doctor names them (never their values) in an advisory row.
"""

from __future__ import annotations

import os

from scigent import onboarding
from scigent.config import ScigentConfig
from scigent.credentials import org_config


def _clear_dd(monkeypatch) -> None:
    for key in list(os.environ):
        if key.startswith(("DD_", "DATADOG_")):
            monkeypatch.delenv(key, raising=False)


def test_config_ignores_dd_env(monkeypatch) -> None:
    monkeypatch.setenv("DD_LLMOBS_ENABLED", "1")
    monkeypatch.setenv("DD_SITE", "us5.datadoghq.com")
    cfg = ScigentConfig.from_env()
    assert not any("datadog" in name for name in type(cfg).model_fields)


def test_doctor_row_absent_without_dd_env(monkeypatch) -> None:
    _clear_dd(monkeypatch)
    assert onboarding._check_retired_datadog_env() is None


def test_doctor_row_names_but_never_prints_values(monkeypatch) -> None:
    _clear_dd(monkeypatch)
    monkeypatch.setenv("DD_API_KEY", "sekrit-value-123")
    monkeypatch.setenv("DATADOG_HOST", "x")
    row = onboarding._check_retired_datadog_env()
    assert row is not None and row.ok
    assert "DD_API_KEY" in row.detail and "DATADOG_HOST" in row.detail
    assert "sekrit-value-123" not in row.detail


def test_org_hydration_skips_retired_datadog_keys(monkeypatch) -> None:
    _clear_dd(monkeypatch)
    monkeypatch.delenv(org_config.DISABLE_ENV_VAR, raising=False)
    monkeypatch.setenv(org_config.CONFIG_ENV_VAR, "dev")
    monkeypatch.delenv("SCIGENT_TEST_LITERAL", raising=False)
    monkeypatch.setattr(
        org_config,
        "fetch_ssm_config",
        lambda env: {"DD_API_KEY": "scigent/dd", "DD_SITE": "us5", "SCIGENT_TEST_LITERAL": "v"},
    )

    def _no_sm(*a, **k):
        raise AssertionError("retired DD pointer must not be dereferenced")

    monkeypatch.setattr(org_config, "make_client", _no_sm)
    org_config._reset_hydration_for_tests()
    try:
        result = org_config.hydrate_environ()
    finally:
        org_config._reset_hydration_for_tests()
    assert result.set_keys == ["SCIGENT_TEST_LITERAL"]
    assert "DD_API_KEY" not in org_config.POINTER_KEYS
    assert "DD_API_KEY" not in os.environ and "DD_SITE" not in os.environ

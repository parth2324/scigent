"""Owner decisions 2026-12-24: the ``contract`` role's model-floor exemption, and opt-in API keys.

* The Sonnet floor has exactly one exemption, ``_FLOOR_EXEMPT_ROLES = {"contract": "contract_model"}``;
  every other role knob still rejects a Haiku tier.
* A metered model-API key whose provider is opted into via ``role_providers`` is no longer retired
  locally: ``<SCIGENT_HOME>/.env`` may keep it (never a walked-up CWD ``.env``), doctor reports it as in
  use (never the value), and ``scigent init --env`` keeps it. Keys of providers not opted in stay retired.

Mocks only: every path is under ``tmp_path``, no AWS / network / model call.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from scigent import config as config_module
from scigent import onboarding
from scigent.config import ScigentConfig
from scigent.credentials import org_config
from scigent.model import router as router_module
from scigent.model.providers import registry
from scigent.model.providers.anthropic import AnthropicProvider
from scigent.model.providers.deepseek import DeepSeekProvider
from scigent.model.providers.grok import GrokProvider
from scigent.model.router import ModelRouter

SENTINEL = "sk-ant-test-not-a-real-key"
HOME_SENTINEL = "sk-ant-test-home-not-real"


@pytest.fixture(autouse=True)
def _reset_active_worker() -> Iterator[None]:
    yield
    registry.set_active_worker_provider(registry.DEFAULT_PROVIDER)


# ---------- model floor: the one exemption ----------


def test_floor_exemption_is_exactly_the_contract_role() -> None:
    assert config_module._FLOOR_EXEMPT_ROLES == {"contract": "contract_model"}
    assert not set(config_module._FLOOR_EXEMPT_ROLES.values()) & set(config_module._MODEL_FLOOR_KNOBS)


def test_contract_model_defaults_to_the_haiku_alias_and_may_stay_below_the_floor() -> None:
    cfg = ScigentConfig()
    assert cfg.contract_model == "haiku"
    assert ScigentConfig(contract_model="claude-haiku-4-5").contract_model == "claude-haiku-4-5"


def test_no_other_model_knob_can_go_below_the_floor() -> None:
    exempt = set(config_module._FLOOR_EXEMPT_ROLES.values())
    model_knobs = {f for f in ScigentConfig.model_fields if f.endswith("_model")}
    # Every model knob is either floored or the documented exemption — a new knob cannot slip through.
    assert model_knobs == set(config_module._MODEL_FLOOR_KNOBS) | exempt
    for knob in config_module._MODEL_FLOOR_KNOBS:
        for below in ("haiku", "claude-haiku-4-5"):
            with pytest.raises(ValueError, match="model floor"):
                ScigentConfig(**{knob: below})


def test_every_router_role_is_floored_except_the_exempt_one() -> None:
    fields = router_module._ROLE_MODEL_FIELDS
    for role, knob in config_module._FLOOR_EXEMPT_ROLES.items():
        assert fields[role] == knob
    for role, knob in fields.items():
        if role not in config_module._FLOOR_EXEMPT_ROLES:
            assert knob in config_module._MODEL_FLOOR_KNOBS, role


def test_router_serves_contract_on_haiku_and_every_other_role_at_or_above_sonnet() -> None:
    router = ModelRouter(ScigentConfig(telemetry_enabled=False, enable_1m_context=False))
    provider, model = router.resolve("contract")
    assert provider.name == registry.DEFAULT_PROVIDER and model == "haiku"
    for role in router_module._ROLE_MODEL_FIELDS:
        if role != "contract":
            assert "haiku" not in router.resolve(role)[1], role


def test_contract_is_an_opt_in_text_role_and_the_worker_gate_holds() -> None:
    # Decision 1: the worker gate is ProviderCapabilities.text_roles_only.
    for provider in (AnthropicProvider(api_key="k"), GrokProvider(api_key="k"), DeepSeekProvider(api_key="k")):
        assert provider.capabilities.text_roles_only
        assert registry.role_refusal("worker", provider) is not None
        assert registry.role_refusal("contract", provider) is None
    with pytest.raises(ValueError, match="worker"):
        ScigentConfig(role_providers={"worker": "anthropic"})


# ---------- opt-in keys: the helpers ----------


def test_every_retired_key_maps_to_the_provider_that_reads_it() -> None:
    assert org_config.RETIRED_MODEL_API_KEYS == frozenset(org_config.MODEL_API_KEY_PROVIDERS)
    assert AnthropicProvider()._key_env == "ANTHROPIC_API_KEY"
    readers = {"grok": GrokProvider.default_key_env, "deepseek": DeepSeekProvider.default_key_env}
    for key, provider in org_config.MODEL_API_KEY_PROVIDERS.items():
        assert provider in registry._FACTORIES
        if provider in readers:
            assert readers[provider] == key


def test_opt_in_un_retires_only_the_selected_providers_key() -> None:
    role_providers = {"synth": "anthropic", "contract": "anthropic", "reviewer": "openai"}
    assert org_config.opted_in_model_api_keys(role_providers) == {"ANTHROPIC_API_KEY": ("contract", "synth")}
    assert org_config.retired_model_api_keys(role_providers) == {"XAI_API_KEY", "SCIGENT_DEEPSEEK_API_KEY"}
    assert org_config.retired_model_api_keys({}) == org_config.RETIRED_MODEL_API_KEYS


# ---------- env loading: home .env only ----------


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """Snapshot/restore ``os.environ``; the trusted home root lives under tmp. Yields the home dir."""
    saved = dict(os.environ)
    for key in (*org_config.RETIRED_MODEL_API_KEYS, "SCIGENT_ROLE_PROVIDERS", "SCIGENT_HOME", "SCIGENT_LAUNCHER_OWNED"):
        os.environ.pop(key, None)
    os.environ["SCIGENT_DISABLE_ORG_HYDRATION"] = "1"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "userhome"))
    home = tmp_path / "userhome" / ".scigent_v2"
    os.environ["SCIGENT_HOME"] = str(home)
    try:
        yield home
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _write_env(path: Path, values: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    return path


def test_opted_in_key_loads_from_the_home_env(clean_env: Path) -> None:
    _write_env(clean_env / ".env", {"SCIGENT_ROLE_PROVIDERS": "synth=anthropic", "ANTHROPIC_API_KEY": HOME_SENTINEL})
    onboarding.maybe_autoload_env()
    assert os.environ["ANTHROPIC_API_KEY"] == HOME_SENTINEL
    assert ScigentConfig().role_providers == {"synth": "anthropic"}


def test_opted_in_key_from_a_walked_up_env_is_replaced_by_the_home_value(
    clean_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write_env(clean_env / ".env", {"SCIGENT_ROLE_PROVIDERS": "synth=anthropic", "ANTHROPIC_API_KEY": HOME_SENTINEL})
    _write_env(tmp_path / "cwd" / ".env", {"ANTHROPIC_API_KEY": SENTINEL})
    monkeypatch.chdir(tmp_path / "cwd")
    onboarding.maybe_autoload_env()
    assert os.environ["ANTHROPIC_API_KEY"] == HOME_SENTINEL
    assert SENTINEL not in caplog.text and HOME_SENTINEL not in caplog.text


def test_opted_in_key_only_in_a_walked_up_env_is_not_loaded(
    clean_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env(clean_env / ".env", {"SCIGENT_ROLE_PROVIDERS": "synth=anthropic"})
    _write_env(tmp_path / "cwd" / ".env", {"ANTHROPIC_API_KEY": SENTINEL})
    monkeypatch.chdir(tmp_path / "cwd")
    onboarding.maybe_autoload_env()
    assert "ANTHROPIC_API_KEY" not in os.environ


def test_a_shell_key_is_never_dropped(clean_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    os.environ["SCIGENT_ROLE_PROVIDERS"] = "synth=anthropic"
    os.environ["ANTHROPIC_API_KEY"] = HOME_SENTINEL  # stands in for a shell export
    _write_env(tmp_path / "cwd" / ".env", {"ANTHROPIC_API_KEY": SENTINEL})
    monkeypatch.chdir(tmp_path / "cwd")
    onboarding.maybe_autoload_env()
    assert os.environ["ANTHROPIC_API_KEY"] == HOME_SENTINEL


def test_a_walked_up_env_cannot_opt_a_role_in(clean_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert onboarding.walkup_env_key_denied("SCIGENT_ROLE_PROVIDERS", "synth=anthropic")
    assert not onboarding.env_file_key_denied("SCIGENT_ROLE_PROVIDERS")  # the home .env may
    _write_env(tmp_path / "cwd" / ".env", {"SCIGENT_ROLE_PROVIDERS": "synth=anthropic", "ANTHROPIC_API_KEY": SENTINEL})
    monkeypatch.chdir(tmp_path / "cwd")
    onboarding.maybe_autoload_env()
    assert "SCIGENT_ROLE_PROVIDERS" not in os.environ
    # Not opted in: today's (inert) behaviour for a walked-up model key is unchanged.
    assert os.environ["ANTHROPIC_API_KEY"] == SENTINEL


# ---------- doctor ----------


def test_doctor_reports_an_opted_in_key_as_in_use_without_its_value(clean_env: Path) -> None:
    _write_env(clean_env / ".env", {"XAI_API_KEY": "xai-test-not-real"})
    os.environ["ANTHROPIC_API_KEY"] = HOME_SENTINEL
    os.environ["XAI_API_KEY"] = "xai-test-not-real"
    cfg = ScigentConfig(role_providers={"synth": "anthropic", "contract": "anthropic"})
    check = onboarding._check_model_api_keys(cfg)
    assert check is not None and check.ok
    assert "ANTHROPIC_API_KEY in use for role(s) contract, synth" in check.detail
    assert f"{len(HOME_SENTINEL)} chars" in check.detail
    assert "not used by SCIGENT" in check.detail and "XAI_API_KEY" in check.detail
    assert HOME_SENTINEL not in check.detail and "xai-test-not-real" not in check.detail


def test_doctor_flags_an_opted_in_provider_without_its_key(clean_env: Path) -> None:
    check = onboarding._check_model_api_keys(ScigentConfig(role_providers={"reviewer": "grok"}))
    assert check is not None and not check.ok
    assert "XAI_API_KEY not set" in check.detail and "reviewer" in check.detail


def test_doctor_reads_the_opt_in_from_the_home_env_file(clean_env: Path) -> None:
    _write_env(clean_env / ".env", {"SCIGENT_ROLE_PROVIDERS": "synth=anthropic", "ANTHROPIC_API_KEY": HOME_SENTINEL})
    os.environ["ANTHROPIC_API_KEY"] = HOME_SENTINEL
    check = onboarding._check_model_api_keys(ScigentConfig())
    assert check is not None and "in use for role(s) synth" in check.detail


def test_doctor_is_silent_when_no_model_key_is_involved(clean_env: Path) -> None:
    assert onboarding._check_model_api_keys(ScigentConfig()) is None


# ---------- init --env ----------


def test_init_env_keeps_an_opted_in_key_and_strips_the_rest(clean_env: Path) -> None:
    cfg = ScigentConfig(role_providers={"synth": "anthropic"})
    existing = {"ANTHROPIC_API_KEY": HOME_SENTINEL, "XAI_API_KEY": "xai-test-not-real", "SCIGENT_DB_NAME": "x"}
    assert onboarding._init_env_mode(cfg, existing, env="dev", non_interactive=True, postgres=False) == 0
    written = onboarding.load_env_file(cfg)
    assert written["ANTHROPIC_API_KEY"] == HOME_SENTINEL
    assert "XAI_API_KEY" not in written


def test_init_env_strips_every_model_key_without_an_opt_in(clean_env: Path) -> None:
    cfg = ScigentConfig(role_providers={})
    existing = {"ANTHROPIC_API_KEY": HOME_SENTINEL, "SCIGENT_DEEPSEEK_API_KEY": "ds-test-not-real"}
    onboarding._init_env_mode(cfg, existing, env="dev", non_interactive=True, postgres=False)
    written = onboarding.load_env_file(cfg)
    assert not written.keys() & org_config.RETIRED_MODEL_API_KEYS

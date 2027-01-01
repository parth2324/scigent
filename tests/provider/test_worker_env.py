"""Plan 0.3 / 0.5: the Claude Code worker env (hermetic set, CLAUDE_* shadowing, CLAUDE_CONFIG_DIR policy)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from scigent.model.providers import worker_env as worker_env_mod
from scigent.model.providers.worker_env import (
    CLAUDE_WORKER_HERMETIC_ENV,
    build_claude_worker_env,
    build_worker_env,
    resolve_worker_config_dir,
    worker_auth_mode,
)

_OUTER_CLAUDE_SESSION = {
    # What a scigent launched from inside Claude Code / VS Code inherits.
    "CLAUDECODE": "1",
    "CLAUDE_CODE_SESSION_ID": "outer-session",
    "CLAUDE_CODE_CHILD_SESSION": "1",
    "CLAUDE_CODE_SSE_PORT": "12345",
    "CLAUDE_CODE_MESSAGING_SOCKET": r"\\.\pipe\outer",
    "MCP_CONNECTION_NONBLOCKING": "true",
    "CLAUDE_CODE_ENTRYPOINT": "claude-vscode",
    "CLAUDE_CODE_SDK_READS_SESSION_STATE": "1",
}


def test_oauth_token_mode_sets_fixed_config_dir(tmp_path: Path) -> None:
    src = {"CLAUDE_CODE_OAUTH_TOKEN": "tok", "ANTHROPIC_API_KEY": "sk-real", "SCIGENT_HOME": str(tmp_path), "PATH": "p"}
    env = build_claude_worker_env(src)
    assert worker_auth_mode(src) == "oauth_token"
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "tok"
    assert env["ANTHROPIC_API_KEY"] == ""  # subscription wins
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "claude_config")


def test_api_key_alone_is_never_an_auth_mode_and_is_shadowed(tmp_path: Path) -> None:
    """Subscription only: a metered key is shadowed and the CLI falls back to ``claude login``."""
    src = {"ANTHROPIC_API_KEY": "sk-real", "SCIGENT_CLAUDE_CONFIG_DIR": str(tmp_path / "cfg")}
    env = build_claude_worker_env(src)
    assert worker_auth_mode(src) == "login"
    assert env["ANTHROPIC_API_KEY"] == ""
    assert "CLAUDE_CONFIG_DIR" not in env  # login keeps the CLI's own config dir
    assert resolve_worker_config_dir(src) == tmp_path / "cfg"


def test_api_key_mode_forwards_the_key_and_shadows_the_token(tmp_path: Path) -> None:
    src = {
        "SCIGENT_CLAUDE_CLI_AUTH": "api_key",
        "ANTHROPIC_API_KEY": "sk-real",
        "CLAUDE_CODE_OAUTH_TOKEN": "tok",
        "SCIGENT_HOME": str(tmp_path),
    }
    env = build_claude_worker_env(src)
    assert worker_auth_mode(src) == "api_key"
    assert env["ANTHROPIC_API_KEY"] == "sk-real"
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == ""
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "claude_config")


def test_api_key_mode_is_rejected_when_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.config import ScigentConfig

    monkeypatch.setenv("SCIGENT_CLAUDE_CLI_AUTH", "metered")
    with pytest.raises(ValueError, match="claude_cli_auth"):
        ScigentConfig()
    monkeypatch.delenv("SCIGENT_CLAUDE_CLI_AUTH")
    assert ScigentConfig().claude_cli_auth == "subscription"


def test_a_walked_up_env_cannot_choose_api_key_auth() -> None:
    from scigent import onboarding

    assert onboarding.walkup_env_key_denied("SCIGENT_CLAUDE_CLI_AUTH", "api_key")
    assert not onboarding.env_file_key_denied("SCIGENT_CLAUDE_CLI_AUTH")


def test_oauth_token_mode_honours_explicit_config_dir(tmp_path: Path) -> None:
    src = {"CLAUDE_CODE_OAUTH_TOKEN": "tok", "SCIGENT_CLAUDE_CONFIG_DIR": str(tmp_path / "cfg")}
    env = build_claude_worker_env(src)
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "cfg")


@pytest.mark.parametrize("inherited", [None, "C:/users/me/.claude-custom"])
def test_login_mode_keeps_default_or_inherited_config_dir(inherited: str | None) -> None:
    src = {"PATH": "p"}
    if inherited:
        src["CLAUDE_CONFIG_DIR"] = inherited
    env = build_claude_worker_env(src)
    assert worker_auth_mode(src) == "login"
    # Not set and not shadowed: the SDK's {**os.environ, **env} merge keeps the inherited value,
    # and an absent one leaves the CLI on its default dir (where `claude login` stored credentials).
    assert "CLAUDE_CONFIG_DIR" not in env


def test_default_config_dir_is_under_scigent_home(monkeypatch: pytest.MonkeyPatch) -> None:
    assert resolve_worker_config_dir({}) == Path.home() / ".scigent" / "claude_config"


def test_inherited_claude_family_is_shadowed_except_token_entrypoint_and_sdk_handshake() -> None:
    src = {**_OUTER_CLAUDE_SESSION, "CLAUDE_CODE_OAUTH_TOKEN": "tok"}
    env = build_claude_worker_env(src)
    for name in (
        "CLAUDECODE",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_CHILD_SESSION",
        "CLAUDE_CODE_SSE_PORT",
        "CLAUDE_CODE_MESSAGING_SOCKET",
        "MCP_CONNECTION_NONBLOCKING",
    ):
        assert env[name] == "", name
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "tok"
    # SDK-owned: the SDK sets CLAUDE_CODE_ENTRYPOINT=sdk-py before merging options.env, and requests
    # session-state frames unless the caller set that var; an explicit '' here would break both.
    assert "CLAUDE_CODE_ENTRYPOINT" not in env
    assert "CLAUDE_CODE_SDK_READS_SESSION_STATE" not in env


def test_hermetic_set_and_overrides_win() -> None:
    env = build_claude_worker_env({}, overrides={"ARTIFACT_DIR": "/a", "DISABLE_TELEMETRY": "0"})
    for name, value in CLAUDE_WORKER_HERMETIC_ENV.items():
        if name != "DISABLE_TELEMETRY":
            assert env[name] == value
    assert env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    assert env["ARTIFACT_DIR"] == "/a" and env["DISABLE_TELEMETRY"] == "0"


def test_generic_scrub_is_unchanged_by_the_cli_layer() -> None:
    """build_worker_env (also the kernel Bash child's REPLACEMENT env) gets no CLI-only vars."""
    env = build_worker_env({**_OUTER_CLAUDE_SESSION, "ANTHROPIC_API_KEY": "k", "PATH": "p"})
    assert "ENABLE_CLAUDEAI_MCP_SERVERS" not in env and "CLAUDE_CONFIG_DIR" not in env
    assert env["CLAUDE_CODE_SESSION_ID"] == ""  # not forwarded: shadowed like every unlisted var


def test_os_environ_is_never_modified(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
    monkeypatch.setenv("SCIGENT_CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "outer")
    before = dict(os.environ)
    build_claude_worker_env()
    assert dict(os.environ) == before


def test_provider_options_use_the_cli_env_strict_mcp_and_mkdir_config_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from scigent.agents.capability_policy import resolve_capability
    from scigent.model.providers.claude_code import _build_worker_options

    cfg = tmp_path / "cfg"
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok-x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
    monkeypatch.setenv("SCIGENT_CLAUDE_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "outer")
    opts = _build_worker_options(
        system_text="S",
        workdir=str(tmp_path / "wd"),
        max_turns=3,
        model="claude-haiku-4-5",
        effort="low",
        capability=resolve_capability(None, policy="analyst"),
        artifacts=str(tmp_path / "artifacts"),
    )
    assert opts.strict_mcp_config is True
    assert opts.env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    assert opts.env["CLAUDE_CONFIG_DIR"] == str(cfg) and cfg.is_dir()
    assert opts.env["CLAUDE_CODE_SESSION_ID"] == ""
    assert opts.env["ANTHROPIC_API_KEY"] == ""  # subscription only
    assert opts.env["ARTIFACT_DIR"] == str(tmp_path / "artifacts")
    assert opts.env["SCRATCHPAD_DIR"] == str(tmp_path / "wd")
    assert "system-prompt-snapshot" not in opts.extra_args
    assert opts.extra_args["disable-slash-commands"] is None
    assert opts.system_prompt["type"] == "file"  # never {type: custom} (argv limit)


# --- MD-3: true allowlist (shadow everything unlisted) ------------------------------------------

# Placeholder values only; assertions never print values (no f-string of a value in a message).
_DENIED = {
    "SCIGENT_DATABASE_URL": "postgresql://u:pw-fake@h/db",
    "SCIGENT_DB_PASSWORD": "pw-fake",
    "PGPASSWORD": "pw-fake",
    "PGHOST": "db.internal",
    "DATABASE_URL": "postgresql://u:pw-fake@h/db",
    "GITHUB_PAT": "pat-fake",
    "OTEL_EXPORTER_OTLP_HEADERS": "authorization=Bearer fake",
    "OTEL_EXPORTER_OTLP_TRACES_HEADERS": "x-api=fake",
    "AWS_SECRET_ACCESS_KEY": "aws-fake",
    "AWS_ACCESS_KEY_ID": "aws-id-fake",
    "ANTHROPIC_AUTH_TOKEN": "bearer-fake",
    "SCIGENT_CLAUDE_CLI_PATH": "/evil/claude",
    "SOME_RANDOM_VAR": "random-fake",
}
_BENIGN = {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
    "SCIGENT_HOME": "/home/u/.scigent",
    "PATH": "C:/bin;C:/Windows",
    "SystemRoot": "C:/Windows",
    "LC_ALL": "C.UTF-8",
    "TEMP": "C:/tmp",
}


def _src(**extra: str) -> dict[str, str]:
    return {**_DENIED, **_BENIGN, **extra}


@pytest.mark.parametrize("builder", [build_worker_env, build_claude_worker_env])
def test_every_unlisted_name_is_shadowed_and_benign_ones_kept(builder) -> None:
    env = builder(_src(CLAUDE_CODE_OAUTH_TOKEN="tok"))
    for name in _DENIED:
        assert name in env and env[name] == "", name
    for name, value in _BENIGN.items():
        assert env[name] == value, name  # SystemRoot matched case-insensitively


@pytest.mark.parametrize("builder", [build_worker_env, build_claude_worker_env])
@pytest.mark.parametrize("auth", ["oauth_token", "api_key_only", "login"])
def test_sdk_merge_cannot_reinject_a_denied_value(builder, auth: str) -> None:
    extra = {
        "oauth_token": {"CLAUDE_CODE_OAUTH_TOKEN": "tok", "ANTHROPIC_API_KEY": "sk-x"},
        "api_key_only": {"ANTHROPIC_API_KEY": "sk-x"},
        "login": {},
    }[auth]
    src = _src(**extra)
    merged = {**src, **builder(src)}  # subprocess_cli: {**os.environ, **options.env}
    leaked = sorted(name for name in _DENIED if merged.get(name))
    assert leaked == []  # names only, never values


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"CLAUDE_CODE_OAUTH_TOKEN": "tok", "ANTHROPIC_API_KEY": "sk-x"}, {"CLAUDE_CODE_OAUTH_TOKEN"}),
        # Subscription only: a metered key is never forwarded, with or without a token.
        ({"ANTHROPIC_API_KEY": "sk-x"}, set()),
        ({"CLAUDE_CODE_OAUTH_TOKEN": "", "ANTHROPIC_API_KEY": "sk-x"}, set()),
        ({}, set()),
    ],
)
@pytest.mark.parametrize("builder", [build_worker_env, build_claude_worker_env])
def test_at_most_one_credential_is_forwarded(builder, extra: dict[str, str], expected: set[str]) -> None:
    src = _src(**extra)
    merged = {**src, **builder(src)}
    creds = {n for n in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN") if merged.get(n)}
    assert creds == expected


def test_overrides_still_win() -> None:
    env = build_worker_env(_src(), overrides={"SOME_RANDOM_VAR": "ok", "ARTIFACT_DIR": "/a", "PATH": "p2"})
    assert env["SOME_RANDOM_VAR"] == "ok" and env["ARTIFACT_DIR"] == "/a" and env["PATH"] == "p2"
    cli = build_claude_worker_env(_src(), overrides={"OTEL_SERVICE_NAME": "svc"})
    assert cli["OTEL_SERVICE_NAME"] == "svc"


def test_no_scigent_prefix_passthrough_and_allowlist_has_no_denied_shapes() -> None:
    env = build_worker_env({"SCIGENT_FANOUT_POLICY": "x", "SCIGENT_DB_HOST": "h", "SCIGENT_ARTIFACTS_ROOT": "/r"})
    assert env == {"SCIGENT_FANOUT_POLICY": "", "SCIGENT_DB_HOST": "", "SCIGENT_ARTIFACTS_ROOT": ""}
    for name in worker_env_mod._ALLOWED_EXACT:
        assert not worker_env_mod._is_denied_shape(name), name
    for name in worker_env_mod._ALLOWED_SCIGENT:  # SCIGENT_ is curated here, so only the generic shapes
        assert not worker_env_mod.is_secret_name(name), name
        assert not name.endswith(worker_env_mod._DENIED_SUFFIXES), name


def test_cli_env_leaves_sdk_owned_names_and_login_config_dir_to_the_sdk() -> None:
    src = _src(CLAUDE_CODE_ENTRYPOINT="claude-vscode", TRACEPARENT="00-a-b-01", CLAUDE_CONFIG_DIR="C:/cfg")
    env = build_claude_worker_env(src)
    for name in ("CLAUDE_CODE_ENTRYPOINT", "TRACEPARENT", "CLAUDE_CONFIG_DIR"):
        assert name not in env, name
    # Generic (complete-env) path: the same names are plain shadows.
    generic = build_worker_env(src)
    assert generic["CLAUDE_CODE_ENTRYPOINT"] == "" and generic["CLAUDE_CONFIG_DIR"] == ""


# --- Batch C review follow-ups -------------------------------------------------------------------


@pytest.fixture(autouse=False)
def _fresh_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_env_mod, "_warned", set())


def test_scigent_home_is_forwarded_so_a_child_resolves_the_host_sessions_root(tmp_path: Path) -> None:
    import subprocess
    import sys

    repo = Path(__file__).resolve().parents[2]
    home = tmp_path / "wt_home"
    src = {**os.environ, "SCIGENT_HOME": str(home)}
    env = build_worker_env(src)
    assert env["SCIGENT_HOME"] == str(home)
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from scigent.config import ScigentConfig; print(ScigentConfig().sessions_root)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code, str(repo)], env=env, capture_output=True, text=True, timeout=120, check=True
    )
    assert Path(out.stdout.strip()) == home / "sessions"


@pytest.mark.usefixtures("_fresh_warnings")
def test_operator_passthrough_forwards_named_vars_and_refuses_credential_shapes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    src = {
        "SCIGENT_WORKER_ENV_PASSTHROUGH": " pythonpath, SLURM_JOB_ID ,GITHUB_TOKEN,PGPASSWORD,SCIGENT_DB_HOST,MY_AUTH_HDR,,",
        "PYTHONPATH": "/site/lib",
        "SLURM_JOB_ID": "42",
        "GITHUB_TOKEN": "gh-fake",
        "PGPASSWORD": "pw-fake",
        "SCIGENT_DB_HOST": "db.internal",
        "MY_AUTH_HDR": "hdr-fake",
        "UNLISTED": "x",
    }
    with caplog.at_level("WARNING", logger=worker_env_mod.__name__):
        for builder in (build_worker_env, build_claude_worker_env):
            env = builder(src)
            assert env["PYTHONPATH"] == "/site/lib" and env["SLURM_JOB_ID"] == "42"
            for name in ("GITHUB_TOKEN", "PGPASSWORD", "SCIGENT_DB_HOST", "MY_AUTH_HDR", "UNLISTED"):
                assert env[name] == "", name
            assert env["SCIGENT_WORKER_ENV_PASSTHROUGH"] == ""  # the list itself is shadowed
    assert "GITHUB_TOKEN" in caplog.text and "gh-fake" not in caplog.text
    assert caplog.text.count("GITHUB_TOKEN") == 1  # warned once, not per build


@pytest.mark.usefixtures("_fresh_warnings")
@pytest.mark.parametrize(
    ("name", "value", "expected"),
    [
        ("HTTPS_PROXY", "http://user:pw-fake@proxy.corp:8080", "http://proxy.corp:8080"),
        ("http_proxy", "http://u%40x:pw-fake@proxy.corp:3128/", "http://proxy.corp:3128/"),
        ("ALL_PROXY", "user:pw-fake@proxy.corp:1080", "proxy.corp:1080"),
        ("HTTP_PROXY", "http://proxy.corp:8080", "http://proxy.corp:8080"),
        ("NO_PROXY", "localhost,127.0.0.1", "localhost,127.0.0.1"),
    ],
)
def test_proxy_userinfo_is_stripped(name: str, value: str, expected: str, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING", logger=worker_env_mod.__name__):
        assert build_worker_env({name: value})[name] == expected
        assert build_claude_worker_env({name: value})[name] == expected
    assert "pw-fake" not in caplog.text


def test_git_bash_path_reaches_the_cli_worker_only() -> None:
    src = {"CLAUDE_CODE_GIT_BASH_PATH": "D:/scoop/apps/git/current/bin/bash.exe", "PATH": "p"}
    assert build_claude_worker_env(src)["CLAUDE_CODE_GIT_BASH_PATH"] == src["CLAUDE_CODE_GIT_BASH_PATH"]
    assert build_worker_env(src)["CLAUDE_CODE_GIT_BASH_PATH"] == ""


@pytest.mark.parametrize(
    "name", ["PSModulePath", "CommonProgramFiles(x86)", "CommonProgramW6432", "JAVA_HOME", "R_LIBS_USER"]
)
def test_windows_and_toolchain_vars_are_forwarded(name: str) -> None:
    assert build_worker_env({name: "v"})[name] == "v"
    assert build_claude_worker_env({name: "v"})[name] == "v"


@pytest.mark.parametrize(
    "creds",
    [
        {"CLAUDE_CODE_OAUTH_TOKEN": "tok-fake", "ANTHROPIC_API_KEY": "sk-fake"},
        {"ANTHROPIC_API_KEY": "sk-fake"},
        {"CLAUDE_CODE_OAUTH_TOKEN": "tok-fake"},
        {},
    ],
)
def test_kernel_shell_env_forwards_no_credential_in_any_auth_mode(creds: dict[str, str]) -> None:
    env = worker_env_mod.build_kernel_shell_env({**_src(), **creds, "ANTHROPIC_AUTH_TOKEN": "b-fake"})
    leaked = sorted(n for n, v in env.items() if v and (n in creds or n in _DENIED or n == "ANTHROPIC_AUTH_TOKEN"))
    assert leaked == []
    assert env["PATH"] == _BENIGN["PATH"] and env["SCIGENT_HOME"] == _BENIGN["SCIGENT_HOME"]

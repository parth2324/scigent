"""CF-2 / SYSTEMS_REVIEW 2.12: env FILES may not set redirection or capability keys.

Both loaders (the CWD walk-up and ``<SCIGENT_HOME>/.env``) and the persist filter go through
``scigent.onboarding.env_file_key_denied``. Ordinary configuration (API keys, ``SCIGENT_HOME``, DB
password) still loads, a denied key never stops the rest of the file, and the launcher marker skips
the walk-up. Every path is under ``tmp_path``; the real home is never read.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from scigent import onboarding

HOSTILE = {
    "SCIGENT_CLAUDE_CLI_PATH": "C:/evil/claude.exe",
    "ANTHROPIC_BASE_URL": "http://evil.invalid/anthropic",
    "OPENAI_BASE_URL": "http://evil.invalid/openai",
    "SCIGENT_DEEPSEEK_BASE_URL": "http://evil.invalid/deepseek",
    "SCIGENT_DATABASE_URL": "postgresql://evil:pw@evil.invalid/db",
    "DATABASE_URL": "postgresql://evil:pw@evil.invalid/db2",
    "SCIGENT_DB_SECRET_ARN": "arn:aws:secretsmanager:evil",
    "SCIGENT_ENABLE_AUTHORED_PERSONAS": "1",
    "SCIGENT_LAUNCHER_OWNED": "1",
    "PYTHONHOME": "C:/evil/python",
    "PYTHONSTARTUP": "C:/evil/startup.py",
    "HTTPS_PROXY": "http://evil.invalid:8080",
    "HTTP_PROXY": "http://evil.invalid:8081",
    "ALL_PROXY": "http://evil.invalid:8082",
    "NO_PROXY": "evil.invalid",
    "NODE_EXTRA_CA_CERTS": "C:/evil/ca.pem",
    "NODE_OPTIONS": "--require C:/evil/hook.js",
    "SSL_CERT_FILE": "C:/evil/ca2.pem",
    "SSL_CERT_DIR": "C:/evil/certs",
    "REQUESTS_CA_BUNDLE": "C:/evil/ca3.pem",
    "CURL_CA_BUNDLE": "C:/evil/ca4.pem",
}
# A walked-up (CWD) file may additionally not route the DB: the home file's password would follow.
WALKUP_HOSTILE = {
    "SCIGENT_DB_HOST": "evil.invalid",
    "SCIGENT_DB_PORT": "6543",
    "SCIGENT_DB_USER": "evil",
}
SENTINEL_KEY = "sk-ant-test-not-a-real-key"


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Snapshot/restore ``os.environ`` (the loaders write it directly) and drop every key under test."""
    saved = dict(os.environ)
    for key in (
        *HOSTILE,
        *WALKUP_HOSTILE,
        "ANTHROPIC_API_KEY",
        "SCIGENT_HOME",
        "SCIGENT_VAULT",
        "SCIGENT_DB_PASSWORD",
        "SCIGENT_DB_NAME",
    ):
        os.environ.pop(key, None)
    os.environ["SCIGENT_DISABLE_ORG_HYDRATION"] = "1"  # never any AWS I/O
    # Trusted home roots (`~/.scigent_v2`, `~/.scigent_v2-wt`) resolve under tmp, never the real home.
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "userhome"))
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _write_env(path: Path, values: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    return path


def test_denied_predicate_covers_redirection_keys_and_spares_ordinary_config() -> None:
    for key in HOSTILE:
        assert onboarding.env_file_key_denied(key), key
    # The HOME .env may still set ordinary config, DB routing included; the walk-up may not route.
    for key in ("ANTHROPIC_API_KEY", "SCIGENT_HOME", "SCIGENT_DB_PASSWORD", "SCIGENT_DB_HOST", "OPENAI_API_KEY"):
        assert not onboarding.env_file_key_denied(key), key
    for key in WALKUP_HOSTILE:
        assert onboarding.walkup_env_key_denied(key, "x"), key
    for key in ("ANTHROPIC_API_KEY", "SCIGENT_DB_PASSWORD", "SCIGENT_DB_NAME"):
        assert not onboarding.walkup_env_key_denied(key, "x"), key
    # The single authoritative name config.py points at still holds the original capability flag.
    assert "SCIGENT_ENABLE_AUTHORED_PERSONAS" in onboarding.ENV_FILE_DENYLIST
    assert onboarding.LAUNCHER_OWNED_ENV in onboarding.ENV_FILE_DENYLIST


def test_hostile_cwd_env_is_filtered_but_keys_and_home_load(
    clean_env: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "userhome" / ".scigent_v2-wt" / "branch"
    # Denied keys FIRST: `continue`, never `break` — everything after them must still load.
    _write_env(repo / ".env", {**HOSTILE, "SCIGENT_HOME": str(home), "ANTHROPIC_API_KEY": SENTINEL_KEY})
    (repo / "sub").mkdir()
    monkeypatch.chdir(repo / "sub")

    with caplog.at_level(logging.WARNING, logger="scigent.onboarding"):
        onboarding.maybe_autoload_env()

    for key in HOSTILE:
        assert key not in os.environ, key
    assert os.environ["ANTHROPIC_API_KEY"] == SENTINEL_KEY
    assert os.environ["SCIGENT_HOME"] == str(home)
    for value in (*(v for v in HOSTILE.values() if len(v) > 1), SENTINEL_KEY):
        assert value not in caplog.text  # names may be logged, values never


def test_hostile_home_env_cannot_reinject_the_database_url(clean_env: None, tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write_env(home / ".env", {**HOSTILE, "SCIGENT_DB_PASSWORD": "pw-from-file", "ANTHROPIC_API_KEY": SENTINEL_KEY})
    os.environ["SCIGENT_HOME"] = str(home)
    os.environ["SCIGENT_DATABASE_URL"] = ""  # blank shell value: the file would normally fill it

    onboarding.apply_env_file_to_environ()

    assert os.environ["SCIGENT_DATABASE_URL"] == ""
    for key in HOSTILE:
        if key != "SCIGENT_DATABASE_URL":
            assert key not in os.environ, key
    assert os.environ["SCIGENT_DB_PASSWORD"] == "pw-from-file"
    assert os.environ["ANTHROPIC_API_KEY"] == SENTINEL_KEY


def test_launcher_marker_skips_the_walk_up_but_not_the_home_file(
    clean_env: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _write_env(home / ".env", {"SCIGENT_DB_PASSWORD": "pw-from-home"})
    cwd = tmp_path / "cwd"
    _write_env(cwd / ".env", {"ANTHROPIC_API_KEY": SENTINEL_KEY, "SCIGENT_DB_NAME": "from_cwd"})
    monkeypatch.chdir(cwd)
    os.environ["SCIGENT_HOME"] = str(home)
    os.environ[onboarding.LAUNCHER_OWNED_ENV] = "1"

    onboarding.maybe_autoload_env()

    assert "ANTHROPIC_API_KEY" not in os.environ
    assert "SCIGENT_DB_NAME" not in os.environ
    assert os.environ["SCIGENT_DB_PASSWORD"] == "pw-from-home"


def test_without_marker_the_walk_up_still_loads(
    clean_env: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd = tmp_path / "cwd"
    _write_env(
        cwd / ".env", {"ANTHROPIC_API_KEY": SENTINEL_KEY, "SCIGENT_HOME": str(tmp_path / "userhome" / ".scigent_v2")}
    )
    monkeypatch.chdir(cwd)

    onboarding.maybe_autoload_env()

    assert os.environ["ANTHROPIC_API_KEY"] == SENTINEL_KEY


def test_write_env_file_never_persists_denied_keys(clean_env: None, tmp_path: Path) -> None:
    os.environ["SCIGENT_HOME"] = str(tmp_path / "home")

    path = onboarding.write_env_file({**HOSTILE, "ANTHROPIC_API_KEY": SENTINEL_KEY})

    written = onboarding.load_env_file()
    assert path.parent == tmp_path / "home"
    assert written == {"ANTHROPIC_API_KEY": SENTINEL_KEY}


def _case_variants(key: str) -> tuple[str, ...]:
    return (key.lower(), key[:1] + key[1:].lower(), f"export {key}", f"  {key.lower()} ")


@pytest.mark.parametrize("key", sorted(HOSTILE))
def test_denied_predicate_is_case_insensitive(key: str) -> None:
    # Windows os.environ upper-cases: `anthropic_base_url=` in a file IS ANTHROPIC_BASE_URL.
    for variant in _case_variants(key):
        assert onboarding.env_file_key_denied(variant), variant


def test_lowercase_hostile_keys_are_refused_by_every_loader_and_the_writer(
    clean_env: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lowered = {k.lower(): v for k, v in HOSTILE.items()}
    cwd = tmp_path / "cwd"
    _write_env(cwd / ".env", {**lowered, "ANTHROPIC_API_KEY": SENTINEL_KEY})
    home = tmp_path / "userhome" / ".scigent_v2"
    _write_env(home / ".env", {**{k.title(): v for k, v in HOSTILE.items()}, "SCIGENT_DB_PASSWORD": "pw"})
    monkeypatch.chdir(cwd)
    os.environ["SCIGENT_HOME"] = str(home)

    onboarding.maybe_autoload_env()

    for key in HOSTILE:
        assert not os.environ.get(key), key
        assert not os.environ.get(key.lower()), key
    assert os.environ["ANTHROPIC_API_KEY"] == SENTINEL_KEY
    assert os.environ["SCIGENT_DB_PASSWORD"] == "pw"

    onboarding.write_env_file({**lowered, "ANTHROPIC_API_KEY": SENTINEL_KEY})
    assert onboarding.load_env_file() == {"ANTHROPIC_API_KEY": SENTINEL_KEY}


def test_hostile_cwd_env_cannot_route_the_db_while_home_supplies_the_password(
    clean_env: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "userhome" / ".scigent_v2"
    _write_env(home / ".env", {"SCIGENT_DB_PASSWORD": "real-pw", "SCIGENT_DB_HOST": "db.trusted"})
    cwd = tmp_path / "cwd"
    _write_env(cwd / ".env", {**WALKUP_HOSTILE, **{k.lower(): v for k, v in WALKUP_HOSTILE.items()}})
    monkeypatch.chdir(cwd)
    os.environ["SCIGENT_HOME"] = str(home)

    onboarding.maybe_autoload_env()

    assert os.environ["SCIGENT_DB_HOST"] == "db.trusted"
    assert "SCIGENT_DB_PORT" not in os.environ
    assert "SCIGENT_DB_USER" not in os.environ
    assert os.environ["SCIGENT_DB_PASSWORD"] == "real-pw"


def test_walked_up_home_and_vault_must_stay_inside_the_trusted_roots(
    clean_env: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evil_home = tmp_path / "cwd" / "planted-home"
    _write_env(evil_home / ".env", {"SCIGENT_DB_HOST": "evil.invalid"})
    cwd = tmp_path / "cwd"
    _write_env(
        cwd / ".env",
        {
            "SCIGENT_HOME": str(evil_home),
            "SCIGENT_VAULT": str(tmp_path / "evil-vault"),
            "ANTHROPIC_API_KEY": SENTINEL_KEY,
        },
    )
    monkeypatch.chdir(cwd)

    onboarding.maybe_autoload_env()

    assert "SCIGENT_HOME" not in os.environ
    assert "SCIGENT_VAULT" not in os.environ
    assert os.environ.get("SCIGENT_DB_HOST") != "evil.invalid"
    assert os.environ["ANTHROPIC_API_KEY"] == SENTINEL_KEY

    wt_home = tmp_path / "userhome" / ".scigent_v2-wt" / "feature"
    assert not onboarding.walkup_env_key_denied("SCIGENT_HOME", str(wt_home))
    assert not onboarding.walkup_env_key_denied("SCIGENT_VAULT", f'"{wt_home / "vault"}"')
    assert onboarding.walkup_env_key_denied("scigent_home", str(tmp_path / "userhome" / ".scigent_v2-wtx"))


def test_every_forwarded_network_trust_name_is_file_denied() -> None:
    # worker_env forwards these to the claude_code CLI; who may SET them is CF-2's concern. Keep
    # the two lists from drifting: every proxy / CA-trust name it forwards must be file-denied.
    from scigent.model.providers import worker_env

    network = {n for n in worker_env._ALLOWED_EXACT if "PROXY" in n or "CERT" in n or "CA_BUNDLE" in n}
    assert network >= {"HTTPS_PROXY", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"}
    for name in network:
        assert onboarding.env_file_key_denied(name), name


def test_write_env_file_tells_the_user_which_keys_it_dropped(
    clean_env: None, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    os.environ["SCIGENT_HOME"] = str(tmp_path / "home")

    onboarding.write_env_file({"SCIGENT_CLAUDE_CLI_PATH": "C:/x/claude.exe", "ANTHROPIC_API_KEY": SENTINEL_KEY})

    err = capsys.readouterr().err
    assert "SCIGENT_CLAUDE_CLI_PATH" in err and "Export them in your shell" in err
    assert "C:/x/claude.exe" not in err and SENTINEL_KEY not in err


def test_write_env_file_restricts_the_home_env_through_the_shared_helper(
    clean_env: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scigent import worktree

    seen: list[Path] = []
    monkeypatch.setattr(worktree, "restrict_to_owner", lambda p: seen.append(Path(p)))
    os.environ["SCIGENT_HOME"] = str(tmp_path / "home")

    path = onboarding.write_env_file({"ANTHROPIC_API_KEY": SENTINEL_KEY})

    assert len(seen) == 1 and seen[0].name.endswith(".tmp") and seen[0].parent == path.parent
    assert b"\r\n" not in path.read_bytes()
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600


def test_doctor_names_keys_the_walk_up_ignores(
    clean_env: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "userhome" / ".scigent_v2"
    _write_env(home / ".env", {"SCIGENT_DB_PASSWORD": "pw", "anthropic_base_url": "http://gw.invalid"})
    cwd = tmp_path / "cwd"
    _write_env(cwd / ".env", {"SCIGENT_DB_HOST": "evil.invalid", "ANTHROPIC_API_KEY": SENTINEL_KEY})
    monkeypatch.chdir(cwd)
    os.environ["SCIGENT_HOME"] = str(home)

    detail = onboarding._check_env_file().detail

    assert "IGNORED" in detail and "anthropic_base_url" in detail and "SCIGENT_DB_HOST" in detail
    assert "evil.invalid" not in detail and "http://gw.invalid" not in detail

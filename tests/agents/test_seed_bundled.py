"""Seeding the home copy of the bundled personas: unmodified copies follow the bundle, edited ones are kept and logged."""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

import pytest

from scigent.agents import registry as reg
from scigent.config import ScigentConfig

BUNDLED = Path(reg.__file__).parent / "_bundled"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[ScigentConfig, Path, Path]:
    pkg, home = tmp_path / "pkg", tmp_path / "home"
    (pkg / "prompts").mkdir(parents=True)
    monkeypatch.setenv("SCIGENT_HOME", str(home))
    monkeypatch.setattr(ScigentConfig, "agents_package_dir", property(lambda _self: pkg))
    config = ScigentConfig.from_env()
    return config, pkg, config.agents_bundled_dir


def _ship(pkg: Path, files: dict[str, bytes], history: dict[str, list[bytes]]) -> None:
    for rel, data in files.items():
        (pkg / rel).write_bytes(data)
    shipped = {rel: sorted({_sha(v) for v in [*history.get(rel, []), files.get(rel, b"")]}) for rel in {*files, *history}}
    (pkg / reg.SHIPPED_HASHES).write_text(json.dumps(shipped), encoding="utf-8")


def test_a_copy_of_a_shipped_version_is_refreshed(world) -> None:
    config, pkg, home = world
    home.mkdir(parents=True)
    (home / "code_dev.yaml").write_bytes(b"tool_reachable: [Read, Write]\n")
    _ship(pkg, {"code_dev.yaml": b"tool_reachable: [contract_read]\n"}, {"code_dev.yaml": [b"tool_reachable: [Read, Write]\n"]})
    reg._seed_bundled(config)
    assert (home / "code_dev.yaml").read_bytes() == b"tool_reachable: [contract_read]\n"
    assert not (home / reg.SHIPPED_HASHES).exists()


def test_a_copy_of_what_was_seeded_is_refreshed(world) -> None:
    config, pkg, home = world
    _ship(pkg, {"analyst.yaml": b"v1\n"}, {})
    reg._seed_bundled(config)
    seeded = json.loads((home / reg.SEEDED_HASHES).read_text(encoding="utf-8"))
    assert seeded == {"analyst.yaml": _sha(b"v1\n")}
    (pkg / "analyst.yaml").write_bytes(b"v2\n")
    (pkg / reg.SHIPPED_HASHES).write_text(json.dumps({"analyst.yaml": [_sha(b"v2\n")]}), encoding="utf-8")
    reg._seed_bundled(config)
    assert (home / "analyst.yaml").read_bytes() == b"v2\n"


def test_an_edited_copy_is_kept_and_named(world, caplog: pytest.LogCaptureFixture) -> None:
    config, pkg, home = world
    _ship(pkg, {"analyst.yaml": b"v1\n"}, {})
    reg._seed_bundled(config)
    (home / "analyst.yaml").write_bytes(b"mine\n")
    (pkg / "analyst.yaml").write_bytes(b"v2\n")
    with caplog.at_level(logging.WARNING, logger=reg.__name__):
        reg._seed_bundled(config)
    assert (home / "analyst.yaml").read_bytes() == b"mine\n"
    assert any("analyst.yaml" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)


def test_a_retired_unmodified_file_is_removed_and_an_edited_one_kept(world) -> None:
    config, pkg, home = world
    (home / "prompts").mkdir(parents=True)
    (home / "scout.yaml").write_bytes(b"old\n")
    (home / "prompts" / "scout.system_prompt.md").write_bytes(b"edited\n")
    _ship(pkg, {"analyst.yaml": b"v1\n"}, {"scout.yaml": [b"old\n"], "prompts/scout.system_prompt.md": [b"old\n"]})
    reg._seed_bundled(config)
    assert not (home / "scout.yaml").exists()
    assert (home / "prompts" / "scout.system_prompt.md").read_bytes() == b"edited\n"


def test_the_current_bundle_is_recorded_as_shipped() -> None:
    shipped = json.loads((BUNDLED / reg.SHIPPED_HASHES).read_text(encoding="utf-8"))
    missing = [
        p.relative_to(BUNDLED).as_posix()
        for p in sorted(BUNDLED.rglob("*"))
        if p.is_file()
        and "__pycache__" not in p.parts
        and p.name != reg.SHIPPED_HASHES
        and _sha(p.read_bytes()) not in shipped.get(p.relative_to(BUNDLED).as_posix(), ())
    ]
    assert not missing, f"refresh {reg.SHIPPED_HASHES} for {missing}"

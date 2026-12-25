"""The committed Qt runtime icon/brand subset is a byte copy of branding/ (docs/UI_PHASE_B.md §2.8)."""

from __future__ import annotations

import hashlib
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TOOL = REPO / "branding" / "tools" / "sync_runtime_resources.py"
RESOURCES = REPO / "scigent" / "platforms" / "qt" / "shell" / "resources"
BRANDING = REPO / "branding"

ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256, 512)
TEMPLATE_SIZES = (16, 18, 22, 32, 36, 44, 64)


def _tool():
    spec = importlib.util.spec_from_file_location("sync_runtime_resources", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_check_passes_on_the_committed_tree():
    res = subprocess.run([sys.executable, str(TOOL), "--check"], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr


def test_layout_matches_the_pinned_section():
    expected = {f"icons/scigent-{n}.png" for n in ICON_SIZES}
    expected |= {f"icons/template/scigent-{n}Template.png" for n in TEMPLATE_SIZES}
    expected |= {f"brand/scigent-{k}.svg" for k in ("mark", "wordmark", "logo")}
    expected |= {"SOURCES.sha256"}
    actual = {
        p.relative_to(RESOURCES).as_posix()
        for p in RESOURCES.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    }
    assert actual == expected
    for n in ICON_SIZES:
        assert (RESOURCES / f"icons/scigent-{n}.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_brand_svgs_keep_current_color_and_tile_svgs_have_none():
    for k in ("mark", "wordmark", "logo"):
        assert "currentColor" in (RESOURCES / "brand" / f"scigent-{k}.svg").read_text(encoding="utf-8")
    for svg in sorted((BRANDING / "icons" / "svg").glob("scigent-tile*.svg")):
        assert "currentColor" not in svg.read_text(encoding="utf-8"), svg.name  # the .ico/.icns sources
    assert "currentColor" not in (BRANDING / "icons/hicolor/scalable/apps/scigent.svg").read_text(encoding="utf-8")


def test_manifest_lists_every_copy_with_its_source():
    lines = (RESOURCES / "SOURCES.sha256").read_text(encoding="utf-8").splitlines()
    assert len(lines) == len(ICON_SIZES) + len(TEMPLATE_SIZES) + 3
    for line in lines:
        digest, dst, src = line.split("  ")
        assert src.startswith("<- branding/")
        src = src.removeprefix("<- ")
        assert hashlib.sha256((RESOURCES / dst).read_bytes()).hexdigest() == digest
        assert (REPO / src).read_bytes() == (RESOURCES / dst).read_bytes()


def test_check_detects_drift_stale_manifest_and_extras(tmp_path):
    mod = _tool()
    res = tmp_path / "resources"
    assert mod.sync(res, BRANDING) == len(ICON_SIZES) + len(TEMPLATE_SIZES) + 3
    assert mod.check(res, BRANDING) == []

    (res / "icons" / "scigent-16.png").write_bytes(b"not a png")
    assert any(p.startswith("drift icons/scigent-16.png") for p in mod.check(res, BRANDING))
    mod.sync(res, BRANDING)

    with (res / "SOURCES.sha256").open("a", encoding="utf-8", newline="\n") as f:
        f.write("junk\n")
    assert mod.check(res, BRANDING) == ["stale SOURCES.sha256"]
    mod.sync(res, BRANDING)

    (res / "scigent.png").write_bytes(b"old layout")
    assert mod.check(res, BRANDING) == ["unexpected scigent.png"]
    mod.sync(res, BRANDING)  # removes files of an older layout
    assert not (res / "scigent.png").exists() and mod.check(res, BRANDING) == []

    (res / "brand" / "scigent-logo.svg").unlink()
    assert mod.check(res, BRANDING) == ["missing brand/scigent-logo.svg"]


def test_check_exit_code_on_drift(tmp_path):
    """The CLI form CI runs exits non-zero on drift (copy of the tool pointed at a drifted tree)."""
    fake_repo = tmp_path / "repo"
    shutil.copytree(BRANDING / "svg", fake_repo / "branding" / "svg")
    shutil.copytree(BRANDING / "icons" / "png", fake_repo / "branding" / "icons" / "png")
    shutil.copytree(BRANDING / "icons" / "template", fake_repo / "branding" / "icons" / "template")
    (fake_repo / "branding" / "tools").mkdir()
    shutil.copy2(TOOL, fake_repo / "branding" / "tools" / TOOL.name)
    tool = fake_repo / "branding" / "tools" / TOOL.name
    assert subprocess.run([sys.executable, str(tool)], capture_output=True, timeout=60).returncode == 0
    assert subprocess.run([sys.executable, str(tool), "--check"], capture_output=True, timeout=60).returncode == 0
    (fake_repo / "branding" / "svg" / "scigent-mark.svg").write_text("<svg/>", encoding="utf-8")
    res = subprocess.run([sys.executable, str(tool), "--check"], capture_output=True, text=True, timeout=60)
    assert res.returncode == 1 and "drift brand/scigent-mark.svg" in res.stderr

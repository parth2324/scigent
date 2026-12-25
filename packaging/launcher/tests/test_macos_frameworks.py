"""``packaging/macos/normalize_qt_frameworks.py``: flattened wheel frameworks -> canonical, signable layout."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX symlinks (macOS/Linux CI)")

_SCRIPT = Path(__file__).resolve().parents[2] / "macos" / "normalize_qt_frameworks.py"


def _module():
    spec = importlib.util.spec_from_file_location("normalize_qt_frameworks", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _flattened(root: Path) -> Path:
    """What the PySide6 wheel unpacks: Versions/A, a Versions/Current COPY, top-level duplicates."""
    fw = root / "PySide6" / "Qt" / "lib" / "QtCore.framework"
    for base in (fw / "Versions" / "A", fw / "Versions" / "Current", fw):
        (base / "Resources").mkdir(parents=True)
        (base / "Resources" / "Info.plist").write_text("plist")
        (base / "QtCore").write_bytes(b"\xcf\xfa\xed\xfe binary")
    return fw


def test_flattened_framework_becomes_canonical(tmp_path):
    mod = _module()
    fw = _flattened(tmp_path)
    assert mod.normalize_framework(fw) is True
    assert os.readlink(fw / "Versions" / "Current") == "A"
    assert os.readlink(fw / "QtCore") == "Versions/Current/QtCore"
    assert os.readlink(fw / "Resources") == "Versions/Current/Resources"
    assert (fw / "QtCore").read_bytes().endswith(b"binary")  # resolves to the one real copy
    real_files = [
        Path(d, f).relative_to(fw).as_posix()
        for d, _dirs, files in os.walk(fw)  # does not descend into symlinked directories
        for f in files
        if not Path(d, f).is_symlink()
    ]
    assert sorted(real_files) == ["Versions/A/QtCore", "Versions/A/Resources/Info.plist"]  # no duplicates left
    assert mod.normalize_framework(fw) is False  # idempotent


def test_top_level_only_entries_move_into_versions_a(tmp_path):
    mod = _module()
    fw = tmp_path / "Lonely.framework"
    fw.mkdir()
    (fw / "Lonely").write_bytes(b"bin")
    assert mod.normalize_framework(fw)
    assert (fw / "Versions" / "A" / "Lonely").is_file() and not (fw / "Versions" / "A" / "Lonely").is_symlink()
    assert os.readlink(fw / "Lonely") == "Versions/Current/Lonely"


def test_frameworks_are_ordered_by_depth(tmp_path):
    mod = _module()
    outer = tmp_path / "a_very_long_directory_name_to_break_length_sorting" / "Outer.framework"
    inner = tmp_path / "x" / "Outer2.framework" / "Versions" / "A" / "Frameworks" / "Inner.framework"
    outer.mkdir(parents=True)
    inner.mkdir(parents=True)
    order = mod.frameworks(tmp_path)
    assert order.index(inner) < order.index(inner.parents[3])  # nested before its parent

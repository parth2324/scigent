"""The workspace pins: directory identity, the access contract and the acting owner keep their shapes."""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path

import pytest

from scigent.workspace.access import AccessContract
from scigent.workspace.active_dir import ActiveDir, dir_key, realpath
from scigent.workspace.interfaces import Owner


@pytest.mark.parametrize("cls", [ActiveDir, AccessContract, Owner])
def test_pins_are_frozen(cls: type) -> None:
    assert cls.__dataclass_params__.frozen  # type: ignore[attr-defined]


def test_pinned_field_orders() -> None:
    names = lambda c: [f.name for f in dataclasses.fields(c)]  # noqa: E731
    assert names(ActiveDir) == ["logical", "real", "key"]
    assert names(Owner) == ["session_id", "agent_id", "born_at"]


def test_dir_key_normalises(tmp_path: Path) -> None:
    sub = tmp_path / "Pkg"
    sub.mkdir()
    k = dir_key(sub)
    assert k == os.path.normcase(os.path.realpath(str(sub)))
    assert dir_key(str(sub / ".." / "Pkg")) == k
    assert dir_key(str(sub) + os.sep) == k
    if os.name == "nt":
        assert dir_key(str(sub).upper()) == k
    assert dir_key(tmp_path / "missing") == os.path.normcase(os.path.realpath(str(tmp_path / "missing")))


def test_realpath_matches_the_stdlib(tmp_path: Path) -> None:
    (tmp_path / "Sub").mkdir()
    (tmp_path / "Sub" / "f.txt").write_text("x", encoding="utf-8")
    for p in (tmp_path / "sub" / "F.TXT", tmp_path / "Sub" / "new.txt", tmp_path / "gone" / "x" / "y", tmp_path):
        assert realpath(str(p)) == os.path.realpath(str(p)), p


def test_owner_fair_key() -> None:
    assert Owner("s1", None, 1.0).fair_key == "s1/-"
    assert Owner("s1", "a7", 1.0).fair_key == "s1/a7"

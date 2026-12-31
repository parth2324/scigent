"""Loading and saving a session's board file."""

from __future__ import annotations

import json
from pathlib import Path

from scigent.artifacts import artifacts_dir
from scigent.whiteboard.model import Board
from scigent.whiteboard.store import board_path, load_board, save_board


def test_board_path_is_inside_the_artifacts_folder(tmp_path: Path) -> None:
    assert board_path(artifacts_dir(tmp_path)) == tmp_path / "artifacts" / "whiteboard" / "board.json"


def test_missing_file_gives_a_new_board(tmp_path: Path) -> None:
    b = load_board(board_path(tmp_path))
    assert b.strokes == [] and b.seq == 0


def test_round_trip_leaves_no_temp_file(tmp_path: Path) -> None:
    path = board_path(tmp_path)
    b = Board.new(now=10)
    b.add_stroke([(0.0, 0.0), (10.0, 10.0)], 4, now=11)
    b.pushed_seq = 1
    save_board(path, b)
    assert load_board(path) == b
    assert [p.name for p in path.parent.iterdir()] == ["board.json"]
    data = json.loads(path.read_bytes().decode("utf-8"))
    assert data["version"] == 1 and data["pushed_seq"] == 1


def test_corrupt_file_is_moved_aside(tmp_path: Path) -> None:
    path = board_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"{not json")
    b = load_board(path)
    assert b.strokes == []
    assert not path.exists()
    aside = [p.name for p in path.parent.iterdir()]
    assert len(aside) == 1 and aside[0].startswith("board.corrupt-") and aside[0].endswith(".json")


def test_wrong_version_is_moved_aside(tmp_path: Path) -> None:
    path = board_path(tmp_path)
    path.parent.mkdir(parents=True)
    data = Board.new().to_dict()
    data["version"] = 2
    path.write_bytes(json.dumps(data).encode("utf-8"))
    assert load_board(path).seq == 0 and not path.exists()

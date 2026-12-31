"""Atomic loading and saving of a session's ``board.json``."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

from scigent.whiteboard.model import Board

BOARD_DIR = "whiteboard"
BOARD_FILE = "board.json"

_log = logging.getLogger(__name__)


def board_path(artifact_dir: Path) -> Path:
    """The board file inside a session's artifact folder."""
    return Path(artifact_dir) / BOARD_DIR / BOARD_FILE


def load_board(path: Path) -> Board:
    """The saved board, or a new one when the file is missing or unreadable (which is moved aside)."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return Board.new()
    try:
        return Board.from_dict(json.loads(raw.decode("utf-8")))
    except (ValueError, UnicodeDecodeError) as exc:
        aside = path.with_name(f"board.corrupt-{int(time.time())}.json")
        _log.warning("whiteboard file %s is invalid (%s); moved to %s", path, exc, aside.name)
        try:
            os.replace(path, aside)
        except OSError as move_exc:
            _log.warning("could not move %s aside: %s", path, move_exc)
        return Board.new()


def save_board(path: Path, board: Board) -> None:
    """Write the board to ``path`` atomically through a temporary file in the same folder."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    data = json.dumps(board.to_dict(), separators=(",", ":")).encode("utf-8")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

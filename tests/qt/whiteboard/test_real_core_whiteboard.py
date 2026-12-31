"""RealCore's whiteboard methods: the board file in the session's artifacts folder and the session feed."""

from __future__ import annotations

import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from qt.core.test_real_core import core, env  # noqa: F401
from scigent.platforms.qt import contracts as c
from scigent.state.sessions import ensure_session_home
from scigent.whiteboard import feed
from scigent.whiteboard.model import Board

SID = "sess_a"


@pytest.fixture(autouse=True)
def _clean_feed() -> Iterator[None]:
    feed.forget(SID)
    yield
    feed.forget(SID)


def test_load_save_and_reload(core: Any, env: SimpleNamespace) -> None:  # noqa: F811
    board = core.load_whiteboard(SID)
    assert not board.strokes and feed.current(SID) is None
    board.add_stroke([(10, 10), (60, 40)], 1.0)
    board.pushed_seq = board.seq
    core.save_whiteboard(SID, board)
    path = ensure_session_home(SID, config=env.cfg) / "artifacts" / "whiteboard" / "board.json"
    assert json.loads(path.read_bytes().decode("utf-8"))["version"] == 1
    loaded = core.load_whiteboard(SID)
    assert loaded.to_dict() == board.to_dict() and not loaded.changed()
    primed = feed.current(SID)
    assert primed is not None and primed.snapshot.stroke_count == 1 and feed.take(SID) is None


def test_push_offers_a_snapshot_without_a_turn(core: Any) -> None:  # noqa: F811
    board = Board.new()
    board.add_stroke([(10, 10), (60, 40)], 1.0)
    core.push_whiteboard(SID, board)
    view = feed.take(SID)
    assert view is not None and view.snapshot.png and [e.kind for e in view.events] == ["add"]
    assert core.turn_status(SID).state == "idle"


def test_unknown_session_is_refused(core: Any) -> None:  # noqa: F811
    with pytest.raises(c.SessionNotFound):
        core.load_whiteboard("nope")
    with pytest.raises(c.SessionNotFound):
        core.push_whiteboard("nope", Board.new())

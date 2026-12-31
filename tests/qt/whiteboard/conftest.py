"""Whiteboard Qt fixtures: a shown canvas on an empty board."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from scigent.platforms.qt.whiteboard.canvas import BoardCanvas
from scigent.whiteboard.model import Board


@pytest.fixture
def canvas(qtbot) -> Iterator[BoardCanvas]:
    """A shown 400 x 300 canvas on an empty board, at origin (0, 0) and zoom 1."""
    widget = BoardCanvas()
    qtbot.addWidget(widget)
    widget.resize(400, 300)
    widget.show()
    qtbot.waitExposed(widget)
    widget.set_board(Board.new(now=0.0))
    yield widget

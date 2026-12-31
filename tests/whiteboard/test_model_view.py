"""The model-facing view: event lines, the filled template and the content blocks."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from scigent.whiteboard import model_view, render
from scigent.whiteboard.model import Board, Event
from scigent.whiteboard.model_view import View, format_event, format_view, view_blocks


@pytest.mark.parametrize(("event", "line"), [
    (Event(1, 3.2, "add", ("s1",), colour="black", width="medium", box=(118.0, 78.5, 202.0, 162.0)),
     "t=3.2 add s1 black medium box=(118,79)-(202,162)"),
    (Event(2, 12.0, "move", ("s1", "s3"), dx=0.0, dy=-60.0), "t=12.0 move s1,s3 dx=0 dy=-60"),
    (Event(3, 15.0, "delete", ("s2",)), "t=15.0 delete s2"),
    (Event(4, 30.0, "clear"), "t=30.0 clear"),
    (Event(6, 32.0, "restore", ("s1", "s2"), box=(0.0, -2.5, 40.0, 12.0)), "t=32.0 restore s1,s2 box=(0,-2)-(40,12)"),
    (Event(5, 31.0, "pen", colour="red", width="thin"), None),
])
def test_format_event(event: Event, line: str | None) -> None:
    assert format_event(event) == line


def _view(board: Board, since: int = 0) -> View:
    snap = render.snapshot(board, since_seq=since)
    return View(snap, tuple(e for e in snap.events if e.kind != "pen"))


def test_format_view_fills_the_template() -> None:
    b = Board.new(now=0)
    b.add_stroke([(0.0, 0.0), (100.0, 0.0)], 4, now=1)
    b.move(["s1"], 0, 10, now=2)
    text = format_view(_view(b))
    template = (Path(model_view.__file__).with_name("view.md")).read_text(encoding="utf-8").strip()
    head, tail = template.split("$layout")
    assert text.startswith(head) and text.endswith(tail.split("$events")[1])
    assert "$" not in text
    assert "strokes=1 image=" in text and "board_x=-2..102" in text and "units_per_px=" in text
    assert "t=1.0 add s1 black medium box=(-2,-2)-(102,2)\nt=2.0 move s1 dx=0 dy=10" in text


def test_empty_view_says_none_and_has_no_image() -> None:
    b = Board.new(now=0)
    b.set_pen(colour="red", now=1)
    blocks = view_blocks(_view(b))
    assert len(blocks) == 1 and blocks[0]["type"] == "text"
    assert "strokes=0\n" in blocks[0]["text"] and "\nnone\n" in blocks[0]["text"]


def test_view_blocks_put_text_then_image() -> None:
    b = Board.new(now=0)
    b.add_stroke([(0.0, 0.0), (10.0, 10.0)], 4)
    view = _view(b)
    text, image = view_blocks(view)
    assert text == {"type": "text", "text": format_view(view)}
    assert image["type"] == "image" and image["source"]["media_type"] == "image/png"
    assert base64.b64decode(image["source"]["data"]) == view.snapshot.png


def test_format_view_counts_omitted_events() -> None:
    b = Board.new(now=0)
    b.add_stroke([(0.0, 0.0), (10.0, 10.0)], 4)
    snap = render.snapshot(b, since_seq=0)
    assert "older events not listed: 0)" in format_view(View(snap, snap.events))
    assert "older events not listed: 12)" in format_view(View(snap, snap.events, 12))


def test_undo_shows_in_the_view_as_delete_and_restore() -> None:
    b = Board.new(now=0)
    b.add_stroke([(0.0, 0.0), (100.0, 0.0)], 4, now=1)
    taken = [(0, b.strokes[0])]
    b.delete(["s1"], now=2)
    b.restore(taken, now=3)
    text = format_view(_view(b))
    assert "t=2.0 delete s1\nt=3.0 restore s1 box=(-2,-2)-(102,2)" in text
    assert "restore" in (Path(model_view.__file__).with_name("view.md")).read_text(encoding="utf-8")

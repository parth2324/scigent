"""Rendering the whole board into a small PNG snapshot for the model."""
from __future__ import annotations

import io
import math
import statistics
from dataclasses import dataclass

from PIL import Image, ImageDraw

from scigent.whiteboard.model import COLOURS, Board, Box, Event, Point

MAX_SIDE = 768
PADDING_PX = 12
SUPERSAMPLE = 4
OBJECT_PX = 40
DETAIL_PX = 64
DETAIL_MAX_STROKES = 20
MAX_SCALE = 2.0
INK_PX = {"thin": 1.5, "medium": 2.0, "thick": 3.0}


@dataclass(frozen=True, slots=True)
class Snapshot:
    """A rendered picture of the board with its placement and the events since a given seq."""

    png: bytes
    width: int
    height: int
    origin: Point
    scale: float
    seq: int
    stroke_count: int
    bounds: Box | None
    events: tuple[Event, ...]


def target_scale(board: Board) -> float:
    """Image pixels per board unit so a typical stroke is about ``OBJECT_PX`` or ``DETAIL_PX`` wide and the board fits."""
    box = board.bounds()
    if box is None:
        return 1.0
    sizes = [max(b[2] - b[0], b[3] - b[1]) for b in (s.bounds() for s in board.strokes)]
    median = max(1.0, statistics.median(sizes))
    px = DETAIL_PX if len(board.strokes) <= DETAIL_MAX_STROKES else OBJECT_PX
    longer = max(box[2] - box[0], box[3] - box[1])
    return min(px / median, (MAX_SIDE - 2 * PADDING_PX) / longer, MAX_SCALE)


def render_png(board: Board, *, origin: Point, scale: float, size: tuple[int, int]) -> bytes:
    """Draw the strokes at ``SUPERSAMPLE`` times ``size`` and downscale them with Lanczos to a PNG."""
    k = scale * SUPERSAMPLE
    image = Image.new("RGB", (size[0] * SUPERSAMPLE, size[1] * SUPERSAMPLE), "white")
    draw = ImageDraw.Draw(image)
    for stroke in board.strokes:
        pts = [((x - origin[0]) * k, (y - origin[1]) * k) for x, y in stroke.placed_points()]
        ink = COLOURS[stroke.colour]
        width = round(INK_PX[stroke.width] * SUPERSAMPLE)
        if len(pts) > 1:
            draw.line(pts, fill=ink, width=width, joint="curve")
        r = width / 2
        for x, y in {pts[0], pts[-1]}:
            draw.ellipse((x - r, y - r, x + r, y + r), fill=ink)
    out = io.BytesIO()
    image.resize(size, Image.Resampling.LANCZOS).save(out, format="PNG", optimize=True)
    return out.getvalue()


def snapshot(board: Board, since_seq: int) -> Snapshot:
    """The whole board shrunk into one picture, with the events after ``since_seq``."""
    events = tuple(board.events_after(since_seq))
    box = board.bounds()
    if box is None:
        return Snapshot(b"", 0, 0, (0.0, 0.0), 1.0, board.seq, 0, None, events)
    scale = target_scale(board)
    width = math.ceil(round((box[2] - box[0]) * scale, 6)) + 2 * PADDING_PX
    height = math.ceil(round((box[3] - box[1]) * scale, 6)) + 2 * PADDING_PX
    origin = (box[0] - PADDING_PX / scale, box[1] - PADDING_PX / scale)
    png = render_png(board, origin=origin, scale=scale, size=(width, height))
    return Snapshot(png, width, height, origin, scale, board.seq, len(board.strokes), box, events)

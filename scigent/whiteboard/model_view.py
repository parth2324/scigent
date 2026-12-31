"""What the model is given about the whiteboard: one text block and the picture."""
from __future__ import annotations

import base64
import functools
import math
from dataclasses import dataclass
from pathlib import Path
from string import Template
from typing import TYPE_CHECKING, Any

from scigent.whiteboard.model import Event

if TYPE_CHECKING:
    from scigent.whiteboard.render import Snapshot

RECENT_EVENTS = 40


@dataclass(frozen=True, slots=True)
class View:
    """A snapshot together with the events shown alongside it and how many older ones were left out."""

    snapshot: Snapshot
    events: tuple[Event, ...]
    omitted: int = 0


def _n(value: float) -> int:
    """The value rounded half up to a whole number."""
    return math.floor(value + 0.5)


@functools.cache
def _template() -> Template:
    """The model-facing wording, read once from ``view.md``."""
    return Template(Path(__file__).with_name("view.md").read_text(encoding="utf-8").strip())


def format_event(event: Event) -> str | None:
    """One log line for the event, or None for a pen change."""
    head = f"t={event.t:.1f} {event.kind}"
    ids = ",".join(event.ids)
    x0, y0, x1, y1 = event.box or (0.0, 0.0, 0.0, 0.0)
    box = f"box=({_n(x0)},{_n(y0)})-({_n(x1)},{_n(y1)})"
    if event.kind == "add":
        return f"{head} {ids} {event.colour} {event.width} {box}"
    if event.kind == "restore":
        return f"{head} {ids} {box}"
    if event.kind == "move":
        return f"{head} {ids} dx={_n(event.dx)} dy={_n(event.dy)}"
    if event.kind == "delete":
        return f"{head} {ids}"
    if event.kind == "clear":
        return head
    return None


def _layout(snapshot: Snapshot) -> str:
    """The one-line description of the picture's size and placement on the board."""
    if snapshot.bounds is None:
        return f"strokes={snapshot.stroke_count}"
    x0, y0, x1, y1 = snapshot.bounds
    return (
        f"strokes={snapshot.stroke_count} image={snapshot.width}x{snapshot.height} "
        f"board_x={_n(x0)}..{_n(x1)} board_y={_n(y0)}..{_n(y1)} units_per_px={1 / snapshot.scale:.2f}"
    )


def format_view(view: View) -> str:
    """The whiteboard text block for the model."""
    lines = [line for line in map(format_event, view.events) if line is not None]
    return _template().substitute(
        layout=_layout(view.snapshot), omitted=view.omitted, events="\n".join(lines) or "none"
    )


def view_blocks(view: View) -> list[dict[str, Any]]:
    """The content blocks for the model: the text, then the picture when the board has strokes."""
    blocks: list[dict[str, Any]] = [{"type": "text", "text": format_view(view)}]
    if view.snapshot.png:
        data = base64.b64encode(view.snapshot.png).decode("ascii")
        blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}})
    return blocks

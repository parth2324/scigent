"""The whiteboard data model: strokes, the event log and their JSON form."""
from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from scigent.whiteboard.simplify import simplify

Point = tuple[float, float]
Box = tuple[float, float, float, float]

SCHEMA_VERSION = 1
EVENT_KEEP = 2000
COLOURS: dict[str, str] = {
    "black": "#1F2328",
    "red": "#D1242F",
    "blue": "#0969DA",
    "green": "#1A7F37",
    "orange": "#E16F24",
    "purple": "#8250DF",
}
WIDTHS: dict[str, float] = {"thin": 2.0, "medium": 4.0, "thick": 8.0}
EVENT_KINDS = ("add", "move", "delete", "clear", "restore", "pen")


def _r(value: float) -> float:
    """The value as a float rounded to 0.1."""
    return round(float(value), 1)


def _point(value: Any) -> Point:
    """A point parsed from a two-number sequence."""
    x, y = value
    return (float(x), float(y))


def _union(boxes: Sequence[Box]) -> Box | None:
    """The smallest box holding every box, or None for no boxes."""
    if not boxes:
        return None
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


@dataclass(slots=True)
class Stroke:
    """One finished stroke with its simplified hull and accumulated move offset."""

    id: str
    points: list[Point]
    colour: str
    width: str
    created: float
    hull: list[Point]
    closed: bool
    dx: float = 0.0
    dy: float = 0.0

    def placed_points(self) -> list[Point]:
        """The drawn points shifted by the move offset."""
        return [(x + self.dx, y + self.dy) for x, y in self.points]

    def placed_hull(self) -> list[Point]:
        """The simplified polyline shifted by the move offset."""
        return [(x + self.dx, y + self.dy) for x, y in self.hull]

    def bounds(self) -> Box:
        """The box around the placed points, grown by half the stroke width."""
        pts = self.placed_points()
        half = WIDTHS[self.width] / 2
        return (
            min(p[0] for p in pts) - half,
            min(p[1] for p in pts) - half,
            max(p[0] for p in pts) + half,
            max(p[1] for p in pts) + half,
        )

    def to_dict(self) -> dict[str, Any]:
        """The stroke in its JSON form."""
        return {
            "id": self.id,
            "colour": self.colour,
            "width": self.width,
            "created": _r(self.created),
            "dx": _r(self.dx),
            "dy": _r(self.dy),
            "closed": self.closed,
            "points": [[_r(x), _r(y)] for x, y in self.points],
            "hull": [[_r(x), _r(y)] for x, y in self.hull],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Stroke:
        """A stroke parsed from its JSON form."""
        stroke = cls(
            id=str(data["id"]),
            points=[_point(p) for p in data["points"]],
            colour=str(data["colour"]),
            width=str(data["width"]),
            created=float(data["created"]),
            hull=[_point(p) for p in data["hull"]],
            closed=bool(data["closed"]),
            dx=float(data.get("dx", 0.0)),
            dy=float(data.get("dy", 0.0)),
        )
        if stroke.colour not in COLOURS or stroke.width not in WIDTHS or not stroke.points:
            raise ValueError(f"bad stroke {stroke.id!r}")
        return stroke


@dataclass(frozen=True, slots=True)
class Event:
    """One entry of the board's append-only event log."""

    seq: int
    t: float
    kind: str
    ids: tuple[str, ...] = ()
    dx: float = 0.0
    dy: float = 0.0
    colour: str = ""
    width: str = ""
    box: Box | None = None

    def to_dict(self) -> dict[str, Any]:
        """The event in its JSON form, without keys that hold defaults."""
        out: dict[str, Any] = {"seq": self.seq, "t": _r(self.t), "kind": self.kind}
        if self.ids:
            out["ids"] = list(self.ids)
        if self.kind == "move":
            out["dx"] = _r(self.dx)
            out["dy"] = _r(self.dy)
        if self.colour:
            out["colour"] = self.colour
        if self.width:
            out["width"] = self.width
        if self.box is not None:
            out["box"] = [_r(v) for v in self.box]
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Event:
        """An event parsed from its JSON form."""
        kind = str(data["kind"])
        if kind not in EVENT_KINDS:
            raise ValueError(f"bad event kind {kind!r}")
        box = data.get("box")
        if box is not None:
            x0, y0, x1, y1 = box
            box = (float(x0), float(y0), float(x1), float(y1))
        return cls(
            seq=int(data["seq"]),
            t=float(data["t"]),
            kind=kind,
            ids=tuple(str(i) for i in data.get("ids", ())),
            dx=float(data.get("dx", 0.0)),
            dy=float(data.get("dy", 0.0)),
            colour=str(data.get("colour", "")),
            width=str(data.get("width", "")),
            box=box,
        )


@dataclass(slots=True)
class Board:
    """An infinite whiteboard: strokes in z-order, the event log and the pen."""

    created_at: float
    strokes: list[Stroke] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    next_id: int = 1
    seq: int = 0
    pushed_seq: int = 0
    pen_colour: str = "black"
    pen_width: str = "medium"

    @classmethod
    def new(cls, now: float | None = None) -> Board:
        """An empty board created at ``now``."""
        return cls(created_at=time.time() if now is None else float(now))

    def _t(self, now: float | None) -> float:
        """Seconds since the board was created, rounded to 0.1."""
        return round((time.time() if now is None else now) - self.created_at, 1)

    def _record(self, kind: str, t: float, **fields: Any) -> None:
        """Append one event with the next sequence number."""
        self.seq += 1
        self.events.append(Event(seq=self.seq, t=t, kind=kind, **fields))
        del self.events[:-EVENT_KEEP]

    def _existing(self, ids: Sequence[str]) -> tuple[str, ...]:
        """The given ids that name strokes on the board, in order and without repeats."""
        present = {s.id for s in self.strokes}
        return tuple(dict.fromkeys(i for i in ids if i in present))

    def add_stroke(self, points: Sequence[Point], tol: float, *, now: float | None = None) -> Stroke | None:
        """Add a stroke drawn with the current pen and return it, or None for no points."""
        pts = [_point(p) for p in points]
        if not pts:
            return None
        result = simplify(pts, tol)
        t = self._t(now)
        stroke = Stroke(
            id=f"s{self.next_id}",
            points=pts,
            colour=self.pen_colour,
            width=self.pen_width,
            created=t,
            hull=list(result.vertices),
            closed=result.closed,
        )
        self.next_id += 1
        self.strokes.append(stroke)
        self._record("add", t, ids=(stroke.id,), colour=stroke.colour, width=stroke.width, box=stroke.bounds())
        return stroke

    def move(self, ids: Sequence[str], dx: float, dy: float, *, now: float | None = None) -> None:
        """Move the named strokes by ``dx, dy`` as one event."""
        found = self._existing(ids)
        if not found or (dx == 0 and dy == 0):
            return
        for stroke in self.strokes:
            if stroke.id in found:
                stroke.dx += dx
                stroke.dy += dy
        self._record("move", self._t(now), ids=found, dx=float(dx), dy=float(dy))

    def delete(self, ids: Sequence[str], *, now: float | None = None) -> None:
        """Remove the named strokes as one event."""
        found = self._existing(ids)
        if not found:
            return
        self.strokes = [s for s in self.strokes if s.id not in found]
        self._record("delete", self._t(now), ids=found)

    def clear(self, *, now: float | None = None) -> None:
        """Remove every stroke as one event."""
        if not self.strokes:
            return
        self.strokes = []
        self._record("clear", self._t(now))

    def restore(self, placed: Sequence[tuple[int, Stroke]], *, now: float | None = None) -> None:
        """Put removed strokes back at their z positions, keeping their ids, as one event."""
        present = {s.id for s in self.strokes}
        back = sorted(((i, s) for i, s in placed if s.id not in present), key=lambda item: item[0])
        if not back:
            return
        for index, stroke in back:
            self.strokes.insert(index, stroke)
        box = _union([s.bounds() for _, s in back])
        self._record("restore", self._t(now), ids=tuple(s.id for _, s in back), box=box)

    def set_pen(self, colour: str | None = None, width: str | None = None, *, now: float | None = None) -> None:
        """Change the pen colour or width, recording an event only on a real change."""
        if colour is not None and colour not in COLOURS:
            raise ValueError(f"unknown colour {colour!r}")
        if width is not None and width not in WIDTHS:
            raise ValueError(f"unknown width {width!r}")
        new_colour = self.pen_colour if colour is None else colour
        new_width = self.pen_width if width is None else width
        if (new_colour, new_width) == (self.pen_colour, self.pen_width):
            return
        self.pen_colour, self.pen_width = new_colour, new_width
        self._record("pen", self._t(now), colour=new_colour, width=new_width)

    def stroke(self, stroke_id: str) -> Stroke | None:
        """The stroke with this id, or None."""
        return next((s for s in self.strokes if s.id == stroke_id), None)

    def bounds(self) -> Box | None:
        """The union of every stroke's bounds, or None for an empty board."""
        return _union([s.bounds() for s in self.strokes])

    def events_after(self, seq: int) -> list[Event]:
        """The events with a sequence number above ``seq``."""
        return [e for e in self.events if e.seq > seq]

    def changed(self) -> bool:
        """Whether the board has events other than pen changes that the UI has not pushed yet."""
        return any(e.kind != "pen" for e in self.events_after(self.pushed_seq))

    def copy(self) -> Board:
        """A deep copy of the board."""
        return Board.from_dict(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        """The board in its JSON form, keeping the newest ``EVENT_KEEP`` events."""
        return {
            "version": SCHEMA_VERSION,
            "created_at": float(self.created_at),
            "next_id": self.next_id,
            "seq": self.seq,
            "pushed_seq": self.pushed_seq,
            "pen": {"colour": self.pen_colour, "width": self.pen_width},
            "strokes": [s.to_dict() for s in self.strokes],
            "events": [e.to_dict() for e in self.events[-EVENT_KEEP:]],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Board:
        """A board parsed from its JSON form, raising ValueError on a bad version or shape."""
        try:
            if data["version"] != SCHEMA_VERSION:
                raise ValueError(f"unsupported whiteboard version {data['version']!r}")
            pen = data["pen"]
            board = cls(
                created_at=float(data["created_at"]),
                strokes=[Stroke.from_dict(s) for s in data["strokes"]],
                events=[Event.from_dict(e) for e in data["events"]],
                next_id=int(data["next_id"]),
                seq=int(data["seq"]),
                pushed_seq=int(data["pushed_seq"]),
                pen_colour=str(pen["colour"]),
                pen_width=str(pen["width"]),
            )
        except (KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f"bad whiteboard data: {exc!r}") from exc
        if board.pen_colour not in COLOURS or board.pen_width not in WIDTHS:
            raise ValueError("bad whiteboard pen")
        return board

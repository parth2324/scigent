"""The whiteboard data model: ids, events, no-ops, geometry and the JSON form."""

from __future__ import annotations

import pytest

from scigent.whiteboard.model import EVENT_KEEP, WIDTHS, Board, Event

LINE = [(0.0, 0.0), (50.0, 0.0), (100.0, 0.0)]


def _board() -> Board:
    return Board.new(now=1000.0)


def test_ids_are_never_reused_after_delete_or_clear() -> None:
    b = _board()
    s1 = b.add_stroke(LINE, 4, now=1001)
    b.delete([s1.id], now=1002)
    s2 = b.add_stroke(LINE, 4, now=1003)
    b.clear(now=1004)
    s3 = b.add_stroke(LINE, 4, now=1005)
    assert (s1.id, s2.id, s3.id) == ("s1", "s2", "s3")
    assert b.next_id == 4


def test_each_change_records_one_event_with_seq_t_and_box() -> None:
    b = _board()
    s = b.add_stroke(LINE, 4, now=1003.24)
    b.add_stroke([(10.0, 10.0)], 4, now=1004)
    b.move(["s1", "s2"], 0, -60, now=1012)
    b.delete(["s2"], now=1015)
    b.set_pen(colour="red", width="thin", now=1020)
    b.clear(now=1030)
    kinds = [(e.seq, e.t, e.kind) for e in b.events]
    assert kinds == [(1, 3.2, "add"), (2, 4.0, "add"), (3, 12.0, "move"), (4, 15.0, "delete"), (5, 20.0, "pen"),
                     (6, 30.0, "clear")]
    add = b.events[0]
    assert add.ids == ("s1",) and add.colour == "black" and add.width == "medium"
    assert add.box == (-2.0, -2.0, 102.0, 2.0)
    assert s.bounds() == (-2.0, -62.0, 102.0, -58.0)
    assert b.events[2].ids == ("s1", "s2") and (b.events[2].dx, b.events[2].dy) == (0.0, -60.0)
    assert b.events[4].colour == "red" and b.events[4].width == "thin"
    assert b.seq == 6 and b.strokes == []


def test_no_ops_record_nothing() -> None:
    b = _board()
    assert b.add_stroke([], 4) is None
    b.clear()
    b.set_pen(colour="black", width="medium")
    b.add_stroke(LINE, 4, now=1001)
    b.move(["s1"], 0, 0)
    b.move(["nope"], 5, 5)
    b.delete(["nope"])
    assert [e.kind for e in b.events] == ["add"] and b.seq == 1


def test_unknown_pen_names_raise() -> None:
    with pytest.raises(ValueError):
        _board().set_pen(colour="pink")
    with pytest.raises(ValueError):
        _board().set_pen(width="huge")


def test_new_strokes_take_the_pen_and_go_on_top() -> None:
    b = _board()
    b.add_stroke(LINE, 4)
    b.set_pen(colour="blue", width="thick")
    s = b.add_stroke(LINE, 4)
    assert b.strokes[-1] is s and (s.colour, s.width) == ("blue", "thick")


def test_placed_geometry_and_bounds() -> None:
    b = _board()
    s = b.add_stroke(LINE, 4)
    b.move(["s1"], 10, 20)
    b.move(["s1"], 1, 1)
    assert s.points == LINE
    assert s.placed_points()[0] == (11.0, 21.0)
    assert s.placed_hull() == [(11.0, 21.0), (111.0, 21.0)]
    half = WIDTHS["medium"] / 2
    assert s.bounds() == (11.0 - half, 21.0 - half, 111.0 + half, 21.0 + half)
    b.add_stroke([(-50.0, 300.0)], 4)
    assert b.bounds() == (-52.0, 19.0, 113.0, 302.0)
    assert Board.new().bounds() is None


def test_one_point_stroke_is_a_dot() -> None:
    s = _board().add_stroke([(5.0, 6.0)], 4)
    assert s.hull == [(5.0, 6.0)] and not s.closed


def test_changed_follows_pushed_seq() -> None:
    b = _board()
    assert not b.changed()
    b.add_stroke(LINE, 4)
    assert b.changed()
    b.pushed_seq = b.seq
    assert not b.changed()


def test_copy_is_independent() -> None:
    b = _board()
    b.add_stroke(LINE, 4)
    c = b.copy()
    assert c == b
    c.move(["s1"], 5, 5)
    c.add_stroke(LINE, 4)
    assert b.strokes[0].dx == 0.0 and len(b.strokes) == 1 and b.seq == 1


def test_round_trip_matches_the_schema() -> None:
    b = _board()
    b.add_stroke([(120.04, 80.5), (121.0, 82.0)], 4, now=1003.2)
    b.move(["s1"], 0, -60, now=1012)
    b.set_pen(colour="red", width="thin", now=1020)
    b.pushed_seq = 2
    d = b.to_dict()
    assert d["version"] == 1 and d["pen"] == {"colour": "red", "width": "thin"}
    assert d["strokes"][0]["points"][0] == [120.0, 80.5]
    assert d["events"][1] == {"seq": 2, "t": 12.0, "kind": "move", "ids": ["s1"], "dx": 0.0, "dy": -60.0}
    assert d["events"][2] == {"seq": 3, "t": 20.0, "kind": "pen", "colour": "red", "width": "thin"}
    again = Board.from_dict(d)
    assert again.to_dict() == d
    assert again.pushed_seq == 2 and again.pen_colour == "red"


def test_missing_optional_event_keys_take_defaults() -> None:
    d = _board().to_dict()
    d["events"] = [{"seq": 1, "t": 1.0, "kind": "clear"}]
    d["seq"] = 1
    assert Board.from_dict(d).events == [Event(seq=1, t=1.0, kind="clear")]


def test_only_the_newest_events_are_written() -> None:
    b = _board()
    b.add_stroke(LINE, 4)
    for i in range(EVENT_KEEP + 5):
        b.move(["s1"], 1, 0, now=1000 + i)
    events = b.to_dict()["events"]
    assert len(events) == EVENT_KEEP and events[-1]["seq"] == b.seq


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(version=2),
    lambda d: d.pop("strokes"),
    lambda d: d["strokes"][0].pop("points"),
    lambda d: d["events"].append({"seq": 9, "t": 0, "kind": "paint"}),
    lambda d: d["strokes"][0].update(colour="pink"),
])
def test_bad_data_raises_value_error(mutate) -> None:
    b = _board()
    b.add_stroke(LINE, 4)
    d = b.to_dict()
    mutate(d)
    with pytest.raises(ValueError):
        Board.from_dict(d)


def test_a_pen_change_alone_is_not_a_change() -> None:
    b = _board()
    b.set_pen(colour="red", width="thick")
    assert b.seq == 1 and not b.changed()
    b.add_stroke(LINE, 4)
    assert b.changed()


def test_the_event_log_is_trimmed_in_memory(monkeypatch) -> None:
    from scigent.whiteboard import model

    monkeypatch.setattr(model, "EVENT_KEEP", 5)
    b = _board()
    b.add_stroke(LINE, 4)
    for _ in range(9):
        b.move(["s1"], 1, 0)
    assert [e.seq for e in b.events] == [6, 7, 8, 9, 10]


def test_restore_puts_strokes_back_at_their_z_positions_as_one_event() -> None:
    b = _board()
    for i in range(3):
        b.add_stroke([(x, y + 10 * i) for x, y in LINE], 4, now=1001)
    taken = [(0, b.strokes[0]), (2, b.strokes[2])]
    b.delete(["s1", "s3"], now=1002)
    b.restore(taken, now=1003)
    assert [s.id for s in b.strokes] == ["s1", "s2", "s3"]
    event = b.events[-1]
    assert (event.kind, event.t, event.ids) == ("restore", 3.0, ("s1", "s3"))
    assert event.box == (-2.0, -2.0, 102.0, 22.0)
    b.restore(taken, now=1004)
    assert b.events[-1] is event and len(b.strokes) == 3


def test_restore_event_round_trips_json_and_old_files_still_load() -> None:
    event = Event(seq=7, t=9.0, kind="restore", ids=("s1", "s2"), box=(0.0, 1.0, 2.0, 3.0))
    data = event.to_dict()
    assert data == {"seq": 7, "t": 9.0, "kind": "restore", "ids": ["s1", "s2"], "box": [0.0, 1.0, 2.0, 3.0]}
    assert Event.from_dict(data) == event
    b = _board()
    b.add_stroke(LINE, 4, now=1001)
    old = b.to_dict()
    assert Board.from_dict(old).events == b.events

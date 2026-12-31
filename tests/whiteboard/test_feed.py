"""The per-session snapshot feed read by the model seams."""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterator

import pytest

from scigent.whiteboard import feed, render
from scigent.whiteboard.model import Board
from scigent.whiteboard.model_view import RECENT_EVENTS


@pytest.fixture
def sid() -> Iterator[str]:
    session_id = f"wb-{uuid.uuid4()}"
    yield session_id
    feed.forget(session_id)


def _board() -> Board:
    b = Board.new(now=0)
    b.add_stroke([(0.0, 0.0), (10.0, 0.0)], 4, now=1)
    return b


def test_offer_then_take_once(sid: str) -> None:
    b = _board()
    snap = render.snapshot(b, since_seq=0)
    feed.offer(sid, snap)
    view = feed.take(sid)
    assert view is not None and view.snapshot is snap and [e.seq for e in view.events] == [1]
    assert feed.take(sid) is None


def test_two_offers_merge_events_and_the_latest_picture_wins(sid: str) -> None:
    b = _board()
    feed.offer(sid, render.snapshot(b, since_seq=0))
    b.move(["s1"], 5, 0, now=2)
    b.set_pen(colour="red", now=3)
    second = render.snapshot(b, since_seq=0)
    feed.offer(sid, second)
    view = feed.take(sid)
    assert view.snapshot is second and [e.seq for e in view.events] == [1, 2]


def test_offer_without_events_is_still_pending(sid: str) -> None:
    b = _board()
    feed.offer(sid, render.snapshot(b, since_seq=b.seq))
    view = feed.take(sid)
    assert view is not None and view.events == ()


def test_prime_sets_nothing_pending_and_keeps_an_existing_picture(sid: str) -> None:
    b = _board()
    first = render.snapshot(b, since_seq=0)
    feed.prime(sid, first)
    assert feed.take(sid) is None
    assert feed.current(sid).snapshot is first and [e.seq for e in feed.current(sid).events] == [1]
    feed.prime(sid, render.snapshot(_board(), since_seq=0))
    assert feed.current(sid).snapshot is first


def test_current_keeps_the_last_recent_events(sid: str) -> None:
    b = _board()
    for i in range(RECENT_EVENTS + 10):
        b.move(["s1"], 1, 0, now=2 + i)
    feed.offer(sid, render.snapshot(b, since_seq=0))
    events = feed.current(sid).events
    assert len(events) == RECENT_EVENTS and events[-1].seq == b.seq
    assert feed.current(sid) is not None


def test_blocks_for_send(sid: str) -> None:
    assert feed.blocks_for_send(sid, resend=True) is None
    assert feed.blocks_for_send(sid, resend=False) is None
    b = _board()
    feed.offer(sid, render.snapshot(b, since_seq=0))
    blocks = feed.blocks_for_send(sid, resend=True)
    assert [x["type"] for x in blocks] == ["text", "image"]
    assert feed.take(sid) is None
    assert feed.blocks_for_send(sid, resend=False) is None
    assert feed.blocks_for_send(sid, resend=True) is not None


def test_sessions_are_isolated(sid: str) -> None:
    other = f"{sid}-other"
    feed.offer(sid, render.snapshot(_board(), since_seq=0))
    assert feed.take(other) is None and feed.current(other) is None
    assert feed.take(sid) is not None


def test_concurrent_offers_and_takes(sid: str) -> None:
    b = _board()
    snaps = []
    for i in range(80):
        b.move(["s1"], 1, 0, now=2 + i)
        snaps.append(render.snapshot(b, since_seq=b.seq - 1))
    seen: list[int] = []
    lock = threading.Lock()

    def work(part: list) -> None:
        for snap in part:
            feed.offer(sid, snap)
            view = feed.take(sid)
            if view is not None:
                with lock:
                    seen.extend(e.seq for e in view.events)

    threads = [threading.Thread(target=work, args=(snaps[i::8],)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    rest = feed.take(sid)
    seen.extend(e.seq for e in (rest.events if rest else ()))
    assert sorted(seen) == list(range(2, 82))


def _moves(b: Board, n: int) -> None:
    for i in range(n):
        b.move(["s1"], 1, 0, now=2 + i)


def test_a_stale_offer_keeps_the_newer_picture_and_adds_its_events_to_a_pending_view(sid: str) -> None:
    b = _board()
    old = render.snapshot(b, since_seq=0)
    _moves(b, 2)
    new = render.snapshot(b, since_seq=1)
    feed.offer(sid, new)
    feed.offer(sid, old)
    view = feed.take(sid)
    assert view.snapshot is new and [e.seq for e in view.events] == [1, 2, 3]
    assert feed.current(sid).snapshot is new and [e.seq for e in feed.current(sid).events] == [1, 2, 3]


def test_a_late_stale_offer_brings_back_only_its_events_with_the_newer_picture(sid: str) -> None:
    b = _board()
    old = render.snapshot(b, since_seq=0)
    _moves(b, 1)
    new = render.snapshot(b, since_seq=1)
    feed.offer(sid, new)
    assert [e.seq for e in feed.take(sid).events] == [2]
    feed.offer(sid, old)
    view = feed.take(sid)
    assert view.snapshot is new and [e.seq for e in view.events] == [1]
    assert [e.seq for e in feed.current(sid).events] == [1, 2]
    feed.offer(sid, render.snapshot(Board.new(now=0), since_seq=0))
    assert feed.take(sid) is None and feed.current(sid).snapshot is new


def test_unseen_events_are_capped_and_the_cut_is_counted(sid: str) -> None:
    b = _board()
    for _ in range(3):
        _moves(b, RECENT_EVENTS)
        feed.offer(sid, render.snapshot(b, since_seq=0))
    view = feed.take(sid)
    assert len(view.events) == RECENT_EVENTS and view.events[-1].seq == b.seq
    assert view.omitted == b.seq - RECENT_EVENTS
    assert feed.current(sid).omitted == b.seq - RECENT_EVENTS
    _moves(b, 1)
    feed.offer(sid, render.snapshot(b, since_seq=b.seq - 1))
    assert feed.take(sid).omitted == 0

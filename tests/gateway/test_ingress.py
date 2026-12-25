"""``SessionIngressCoordinator`` dedupe window (GW-2).

Dedupe is an in-flight guard, not a history check: an identical text is a duplicate only while a
live record (reserved/fresh/queued/folded) or a still-consumable durable row exists. A retry after a
failed, cancelled or close-swept turn, and a short reply repeated after its predecessor was answered,
must each run a fresh turn.
"""

from __future__ import annotations

from collections import deque
from typing import Any

from scigent.gateway.ingress import SessionIngressCoordinator


class _Durable:
    """Stands in for ``StateDB.unresolved_human_inputs``: user rows after the newest answer."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self._next_id = 100

    def persist(self, text: str) -> int:
        self._next_id += 1
        self.rows.insert(0, {"id": self._next_id, "ingress_text": text, "content": text})
        return self._next_id

    def answer(self) -> None:
        self.rows.clear()

    def __call__(self) -> list[dict[str, Any]]:
        return list(self.rows)


def _coordinator() -> tuple[SessionIngressCoordinator, _Durable]:
    durable = _Durable()
    return SessionIngressCoordinator(durable), durable


def _run_fresh_turn(coord: SessionIngressCoordinator, durable: _Durable, text: str) -> int:
    """Admit as a fresh turn, then fold and persist it the way the kernel does."""
    assert coord.admit(text, consumer_exists=False, queue=None).disposition == "fresh"
    coord.claim_fresh(text)
    item_id = durable.persist(text)
    coord.capture_durable(text, item_id)
    return item_id


def test_duplicate_while_the_original_is_in_flight() -> None:
    coord, durable = _coordinator()
    item_id = _run_fresh_turn(coord, durable, "summarise the paper")

    queue: deque[str] = deque()
    again = coord.admit("summarise the paper", consumer_exists=True, queue=queue)

    assert again.disposition == "duplicate"
    assert again.duplicate_of_item_id == item_id
    assert not queue


def test_duplicate_while_queued_behind_a_running_turn() -> None:
    coord, _ = _coordinator()
    queue: deque[str] = deque()
    assert coord.admit("next step", consumer_exists=True, queue=queue).disposition == "queued"
    assert coord.admit("next step", consumer_exists=True, queue=queue).disposition == "duplicate"
    assert list(queue) == ["next step"]


def test_retry_after_a_failed_turn_runs_fresh() -> None:
    coord, durable = _coordinator()
    _run_fresh_turn(coord, durable, "run the analysis")
    # The turn failed: the user row is durable but no assistant answer follows it.
    assert coord.settle_and_publish(success=False, publish_terminal=lambda: None) is True
    assert durable.rows, "the failed turn's user row stays unanswered in the transcript"

    retry = coord.admit("run the analysis", consumer_exists=False, queue=None)
    assert retry.disposition == "fresh"


def test_retry_after_a_failed_turn_while_another_turn_runs_is_not_swallowed() -> None:
    coord, durable = _coordinator()
    _run_fresh_turn(coord, durable, "run the analysis")
    coord.settle_and_publish(success=False, publish_terminal=lambda: None)
    # Another consumer (a wake, say) is now live; no admission ran since the failure, so only the
    # failed settle itself can have retired the original's durable row.
    queue: deque[str] = deque()
    retry = coord.admit("run the analysis", consumer_exists=True, queue=queue)

    assert retry.disposition == "queued"
    assert list(queue) == ["run the analysis"]


def test_stale_unanswered_row_with_no_consumer_runs_fresh() -> None:
    """Restart shape: a durable unanswered row the process holds no record for, nobody consuming."""
    coord, durable = _coordinator()
    durable.persist("hello again")
    assert coord.admit("hello again", consumer_exists=False, queue=None).disposition == "fresh"


def test_retry_after_a_close_swept_message_runs_fresh() -> None:
    coord, durable = _coordinator()
    queue: deque[str] = deque()
    coord.bind_queue(queue)
    assert coord.admit("queued then closed", consumer_exists=True, queue=queue).disposition == "queued"
    swept = coord.claim_close(queue)
    coord.settle_close({text: durable.persist(text) for text in swept})

    queue2: deque[str] = deque()
    retry = coord.admit("queued then closed", consumer_exists=True, queue=queue2)
    assert retry.disposition == "queued"


def test_durable_row_with_a_live_consumer_and_no_record_is_a_duplicate() -> None:
    """A consumer outside admission (no record) whose row is persisted still dedupes the same text."""
    coord, durable = _coordinator()
    item_id = durable.persist("from another rail")
    queue: deque[str] = deque()

    dup = coord.admit("from another rail", consumer_exists=True, queue=queue)

    assert dup.disposition == "duplicate"
    assert dup.duplicate_of_item_id == item_id


def test_short_reply_repeated_after_the_previous_one_was_answered_runs_fresh() -> None:
    coord, durable = _coordinator()
    _run_fresh_turn(coord, durable, "yes")
    durable.answer()  # terminal assistant row lands
    assert coord.settle_and_publish(success=True, publish_terminal=lambda: None) is True

    assert coord.admit("yes", consumer_exists=False, queue=None).disposition == "fresh"


def test_failed_settle_leaves_no_active_ingress() -> None:
    coord, durable = _coordinator()
    _run_fresh_turn(coord, durable, "x")
    published: list[bool] = []
    assert coord.settle_and_publish(success=False, publish_terminal=lambda: published.append(True)) is True
    assert published == [True]
    assert coord.has_active() is False


def test_failed_settle_without_capture_durable_still_retires_the_row() -> None:
    """The best-effort start-of-turn ack failed, so ``capture_durable`` never ran; the end-of-turn
    persist wrote the row anyway. A retry while another consumer is live must not be swallowed."""
    coord, durable = _coordinator()
    assert coord.admit("rerun it", consumer_exists=False, queue=None).disposition == "fresh"
    coord.claim_fresh("rerun it")
    coord.settle_and_publish(success=False, publish_terminal=lambda: None)
    durable.persist("rerun it")  # written after the settle, id never captured

    queue: deque[str] = deque()
    retry = coord.admit("rerun it", consumer_exists=True, queue=queue)
    assert retry.disposition == "queued"
    assert list(queue) == ["rerun it"]


def test_retry_row_does_not_inherit_the_dead_text_mark() -> None:
    coord, durable = _coordinator()
    assert coord.admit("again", consumer_exists=False, queue=None).disposition == "fresh"
    coord.claim_fresh("again")
    coord.settle_and_publish(success=False, publish_terminal=lambda: None)
    durable.persist("again")

    retry_id = _run_fresh_turn(coord, durable, "again")
    dup = coord.admit("again", consumer_exists=True, queue=deque())
    assert dup.disposition == "duplicate"
    assert dup.duplicate_of_item_id == retry_id


def test_rows_from_before_a_restart_are_dead_even_with_a_live_consumer() -> None:
    """Restart: a failed turn's row predates this coordinator. A wake is live when the user retries."""
    durable = _Durable()
    durable.persist("from last run")
    coord = SessionIngressCoordinator(durable)

    queue: deque[str] = deque()
    retry = coord.admit("from last run", consumer_exists=True, queue=queue)
    assert retry.disposition == "queued"
    assert list(queue) == ["from last run"]


def test_seed_lookup_failure_falls_back_to_the_first_admission() -> None:
    durable = _Durable()
    durable.persist("old")
    calls = {"n": 0}

    def flaky() -> list[dict[str, Any]]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db blip")
        return durable()

    coord = SessionIngressCoordinator(flaky)
    assert coord.admit("old", consumer_exists=True, queue=deque()).disposition == "queued"


def test_release_fresh_drops_only_an_unclaimed_fresh_reservation() -> None:
    coord, _ = _coordinator()
    assert coord.admit("abandoned", consumer_exists=False, queue=None).disposition == "fresh"
    assert coord.has_active() is True
    assert coord.release_fresh("abandoned") is True
    assert coord.has_active() is False
    assert coord.admit("abandoned", consumer_exists=False, queue=None).disposition == "fresh"
    coord.claim_fresh("abandoned")
    assert coord.release_fresh("abandoned") is False, "a folded (running) input is not released"

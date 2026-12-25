"""GW-1: an input admitted as ``queued`` just after its consumer settled must still be run.

``post_event`` snapshots ``consumer_exists`` on the loop, then admits off the loop. The running turn
(or the turn-end drain) can settle inside that gap, so the admission queues behind a consumer that no
longer exists. These tests force that ordering and assert the host spawns exactly one drain that runs
the queued input, and that it never starts a second consumer while a real one is live.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from collections import deque
from collections.abc import Iterator
from typing import Any

import pytest

from scigent.config import ScigentConfig
from scigent.gateway.ingress import MessageAdmission

SID = "a1b2c3d4"


class _FakeStateDB:
    def get_session_owner(self, session_id: str, default: str | None = None) -> str | None:
        return "local" if session_id == SID else default

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        return {"id": session_id, "spawn_kind": None, "status": "active", "title": "t"}


class _RacingGateway:
    """A turn is running at snapshot time and settles during the off-loop admit."""

    def __init__(self, *, settle_during_admit: bool) -> None:
        self.running = True
        self.settle_during_admit = settle_during_admit
        self.queue: deque[str] = deque()
        self._lock = threading.Lock()

    def session_owner(self, session_id: str) -> str | None:
        return "local" if session_id == SID else None

    def is_running(self, session_id: str) -> bool:
        return self.running

    def admit_message(self, session_id: str, text: str, *, consumer_exists: bool) -> MessageAdmission:
        assert consumer_exists, "the snapshot must have seen a consumer for this race to exist"
        if self.settle_during_admit:
            self.running = False  # the turn settles between the snapshot and the admit
        with self._lock:
            self.queue.append(text)
        return MessageAdmission("queued")

    def seed_session_title(self, session_id: str, title: str) -> None:
        pass

    def has_pending(self, session_id: str) -> bool:
        return bool(self.queue)

    def pop_pending_seed(self, session_id: str) -> str | None:
        with self._lock:
            return self.queue.popleft() if self.queue else None


@pytest.fixture
def fake_db(monkeypatch: pytest.MonkeyPatch) -> _FakeStateDB:
    import scigent.session_host.host  # noqa: F401 — load the package so every submodule can be patched
    import scigent.state.db as db_mod

    fake = _FakeStateDB()
    monkeypatch.setattr(db_mod, "get_state_db", lambda *_a, **_k: fake)
    for name, module in list(sys.modules.items()):
        if name.startswith("scigent.session_host") and hasattr(module, "get_state_db"):
            monkeypatch.setattr(module, "get_state_db", lambda *_a, **_k: fake)
    return fake


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Replace the real turn with a recorder; the drain loop itself stays real."""
    from scigent.session_host import host as host_mod

    seeds: list[str] = []

    async def _fake_run_one(self: Any, turn_text: str, **_kw: Any) -> None:
        seeds.append(turn_text)
        await asyncio.sleep(0)

    monkeypatch.setattr(host_mod._TurnRunner, "run_one", _fake_run_one)
    yield seeds


def _host(gateway: _RacingGateway) -> Any:
    from scigent.session_host import NullFramePublisher, SessionHost

    return SessionHost(gateway, ScigentConfig(), NullFramePublisher(), caller="local")  # type: ignore[arg-type]


async def _settle(host: Any) -> None:
    for _ in range(50):
        await asyncio.sleep(0)
        tasks = [t for t in host._drain_tasks.values() if not t.done()]
        if not tasks:
            return
        await asyncio.gather(*tasks)


async def test_queued_admission_after_the_turn_settled_is_drained(fake_db: Any, ran: list[str]) -> None:
    from scigent.session_host.contract import EventRequest

    gateway = _RacingGateway(settle_during_admit=True)
    host = _host(gateway)

    reply = await host.post_event(SID, EventRequest(type="message", content="typed as it ended"))
    await _settle(host)

    assert reply == {"queued": True}
    assert ran == ["typed as it ended"]
    assert not gateway.queue
    assert SID not in host._drain_tasks


async def test_queued_admission_after_the_drain_exited_is_drained(fake_db: Any, ran: list[str]) -> None:
    """A drain that already returned on an empty queue, whose done-callback has not yet retired it."""
    from scigent.session_host.contract import EventRequest

    gateway = _RacingGateway(settle_during_admit=False)
    gateway.running = False
    host = _host(gateway)
    finished = asyncio.ensure_future(asyncio.sleep(0))
    await finished
    host._drain_tasks[SID] = finished  # consumer_exists snapshot sees a (finished) drain

    reply = await host.post_event(SID, EventRequest(type="message", content="typed as the drain ended"))
    await _settle(host)

    assert reply == {"queued": True}
    assert ran == ["typed as the drain ended"]
    assert not gateway.queue


async def test_no_second_consumer_while_the_turn_still_runs(fake_db: Any, ran: list[str]) -> None:
    from scigent.session_host.contract import EventRequest

    gateway = _RacingGateway(settle_during_admit=False)
    host = _host(gateway)

    reply = await host.post_event(SID, EventRequest(type="message", content="folded by the running turn"))
    await _settle(host)

    assert reply == {"queued": True}
    assert ran == [], "the live turn owns the queue; no drain may race it"
    assert list(gateway.queue) == ["folded by the running turn"]
    assert SID not in host._drain_tasks


async def test_no_second_drain_while_a_live_drain_is_registered(fake_db: Any, ran: list[str]) -> None:
    from scigent.session_host.contract import EventRequest

    gateway = _RacingGateway(settle_during_admit=False)
    gateway.running = False
    host = _host(gateway)
    gate = asyncio.Event()
    live = asyncio.ensure_future(gate.wait())
    host._drain_tasks[SID] = live

    await host.post_event(SID, EventRequest(type="message", content="picked up by the live drain"))
    await asyncio.sleep(0)

    assert host._drain_tasks[SID] is live
    assert ran == []
    gate.set()
    await live


class _BlockingGateway(_RacingGateway):
    """The admit thread blocks until released, so the test can cancel ``post_event`` mid-admit."""

    def __init__(self, *, disposition: str, settle_during_admit: bool = True) -> None:
        super().__init__(settle_during_admit=settle_during_admit)
        self.disposition = disposition
        self.entered = threading.Event()
        self.release = threading.Event()
        self.released_texts: list[str] = []
        self.admitted = threading.Event()

    def admit_message(self, session_id: str, text: str, *, consumer_exists: bool) -> MessageAdmission:
        self.entered.set()
        assert self.release.wait(10)
        try:
            if self.disposition == "fresh":
                return MessageAdmission("fresh")
            return super().admit_message(session_id, text, consumer_exists=consumer_exists)
        finally:
            self.admitted.set()

    def release_admission(self, session_id: str, text: str) -> bool:
        self.released_texts.append(text)
        return True


async def _cancel_mid_admit(host: Any, gateway: _BlockingGateway, text: str) -> None:
    from scigent.session_host.contract import EventRequest

    task = asyncio.ensure_future(host.post_event(SID, EventRequest(type="message", content=text)))
    assert await asyncio.to_thread(gateway.entered.wait, 10)
    task.cancel()
    await asyncio.sleep(0.05)
    gateway.release.set()  # the admit thread finishes and queues the text; then the await raises
    with pytest.raises(asyncio.CancelledError):
        await task
    # Whichever order the cancel and the admit thread finished in, the hand-off lands on the loop.
    assert await asyncio.to_thread(gateway.admitted.wait, 10)
    for _ in range(100):
        if gateway.released_texts or SID in host._drain_tasks or not gateway.queue:
            break
        await asyncio.sleep(0.01)


async def test_cancelled_mid_admit_queued_input_is_still_drained(fake_db: Any, ran: list[str]) -> None:
    gateway = _BlockingGateway(disposition="queued")
    host = _host(gateway)

    await _cancel_mid_admit(host, gateway, "typed as the client went away")
    await _settle(host)

    assert ran == ["typed as the client went away"]
    assert not gateway.queue


async def test_cancelled_mid_admit_fresh_reservation_is_released(fake_db: Any, ran: list[str]) -> None:
    gateway = _BlockingGateway(disposition="fresh")
    gateway.running = False
    host = _host(gateway)

    await _cancel_mid_admit(host, gateway, "never handed to a turn")

    assert gateway.released_texts == ["never handed to a turn"]
    assert ran == [], "a cancelled post_event does not start the turn"

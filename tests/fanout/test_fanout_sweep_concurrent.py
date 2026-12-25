"""``FanoutSession.sweep`` runs once; a sweep that overlaps an in-flight one on the same loop waits for
its ids instead of returning the still-empty list (the race the elastic pool's timing exposed)."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

from fanout.test_fanout_unit import _session
from fanout_bridge.bridge_support import FakeStore


def test_overlapping_sweep_waits_for_the_first(wp_manager: Any) -> None:
    store, published = FakeStore(), []
    s = _session(wp_manager, n=3, store=store, published=published)
    release = threading.Event()
    real_sweep = s.bridge.sweep

    def slow_sweep(reason: str) -> list[str]:
        assert release.wait(10)
        return real_sweep(reason)

    s.bridge.sweep = slow_sweep  # type: ignore[method-assign]

    async def both() -> tuple[list[str], list[str]]:
        first = asyncio.ensure_future(s.sweep("fanout_process_lost"))
        await asyncio.sleep(0.05)  # the first sweep is now parked in the executor
        second = asyncio.ensure_future(s.sweep("fanout_stopped"))
        await asyncio.sleep(0.05)
        assert not second.done()  # it waits for the first instead of returning []
        release.set()
        return await first, await second

    first, second = wp_manager.fanout_loop.call(both(), 10)
    assert sorted(first) == ["child-b0", "child-b1", "child-b2"] and first == second
    assert s.closed.is_set()


def test_a_sweep_after_the_first_returns_its_ids(wp_manager: Any) -> None:
    s = _session(wp_manager, n=2, store=FakeStore(), published=[])
    first = wp_manager.fanout_loop.call(s.sweep("fanout_stopped"), 10)
    again = wp_manager.fanout_loop.call(s.sweep("fanout_process_lost"), 10)
    assert again == first and s.exit_reason == "fanout_stopped"

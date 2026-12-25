"""MD-1: the host's GRACEFUL Stop (``gateway.interrupt(force=False)``) reaches a one-shot claude_code turn.

On the default path (no persistent live-process manager) one model call is the whole multi-tool CLI
run, so the latched interrupt flag alone is read only after every tool round. The graceful door routes
through ``inflight.soft_stop_inflight`` — after the flag latch — and never hard-aborts or arms.

``ScigentGateway.interrupt`` runs unbound on a stub: no gateway construction, no kernel, no model call.
"""

from __future__ import annotations

import types
from typing import Any

import pytest

from scigent.gateway.runner import ScigentGateway
from scigent.model import inflight


@pytest.fixture(autouse=True)
def _clean_inflight() -> Any:
    inflight.reset_for_tests()
    yield
    inflight.reset_for_tests()


class _Agent:
    def __init__(self, backend: str, order: list[str]) -> None:
        self._worker_backend = backend
        self._order = order

    def interrupt(self) -> None:
        self._order.append("flag")


def _gateway(agent: _Agent, *, live_interrupted: bool = False) -> Any:
    return types.SimpleNamespace(
        _agents={"host-1": agent},
        is_running=lambda sid: True,
        _interrupt_live_session=lambda sid: live_interrupted,
        _soft_stop_host_inflight=ScigentGateway._soft_stop_host_inflight,
    )


def _register(order: list[str]) -> tuple[object, list[str]]:
    closes: list[str] = []
    token = inflight.register_stream(
        "host-1", lambda: closes.append("hard"), soft_closer=lambda: (closes.append("soft"), order.append("soft"))
    )
    return token, closes


def test_graceful_stop_soft_stops_the_one_shot_turn_after_the_flag() -> None:
    order: list[str] = []
    token, closes = _register(order)

    ScigentGateway.interrupt(_gateway(_Agent("claude_code", order)), "host-1")

    assert order == ["flag", "soft"], "the kernel flag must be latched before the turn is ended"
    assert closes == ["soft"]
    assert inflight.stream_soft_stopped(token) and not inflight.stream_aborted(token)
    inflight.unregister_stream("host-1", token)
    assert inflight.disarm("host-1") is False, "a graceful stop must not arm the next turn"


@pytest.mark.parametrize(("backend", "live"), [("claude_code", True), ("api", False)])
def test_graceful_stop_leaves_live_sessions_and_api_streams_alone(backend: str, live: bool) -> None:
    order: list[str] = []
    closes: list[str] = []
    # A persistent live session drains via the manager; an api stream registers no soft closer.
    token = inflight.register_stream("host-1", lambda: closes.append("hard"))

    ScigentGateway.interrupt(_gateway(_Agent(backend, order), live_interrupted=live), "host-1")

    assert closes == []
    assert not inflight.stream_soft_stopped(token) and not inflight.stream_aborted(token)
    inflight.unregister_stream("host-1", token)

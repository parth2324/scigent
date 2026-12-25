"""Plan §5 steer in the kernel and the gateway entry: write into the running worker call through the
router contract, record it once the call returns, else fall back to the QUEUE rail with "degraded".

Agents and gateways are attribute shells (``__new__``); routers are doubles. No model call.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any

from scigent.gateway.runner import ScigentGateway
from scigent.kernel.agent import ScigentAgent, WorkerContract


class _Router:
    def __init__(self, accept: bool = True, delay: float = 0.0) -> None:
        self.accept, self.delay = accept, delay
        self.calls: list[tuple[str, str]] = []

    def steer(self, session_id: str, text: str) -> bool:
        self.calls.append((session_id, text))
        if self.delay:
            time.sleep(self.delay)
        return self.accept


def _agent(router: Any, *, owns_tool_loop: bool = True) -> Any:
    agent = ScigentAgent.__new__(ScigentAgent)
    agent.router = router
    agent.session_id = "S1"
    agent._pending_queue = deque()
    agent._worker_contract = WorkerContract(owns_tool_loop=owns_tool_loop)
    agent._ingress_coordinator = None
    agent._turn_id = 0
    rows: list[dict[str, Any]] = []
    agent._append_message = rows.append
    agent._persist_and_ack = lambda: 7
    agent._bind_ledger_anchor = lambda _id: None
    agent.rows = rows
    return agent


def test_delivered_into_the_running_call_and_recorded_after_it() -> None:
    router = _Router(accept=True)
    agent = _agent(router)
    agent._open_steer_window()
    assert agent.steer("use plan B") == "delivered"
    assert router.calls == [("S1", "use plan B")]
    assert not agent._pending_queue  # never also queued (no duplicate delivery)
    delivered = agent._close_steer_window()
    assert delivered == ["use plan B"]
    agent._record_delivered_steers(delivered)
    assert [(r["role"], r["content"]) for r in agent.rows] == [("user", "use plan B")]
    assert agent._close_steer_window() == []  # taken exactly once


def test_no_running_call_degrades_to_the_queue_on_a_loop_owning_provider() -> None:
    router = _Router(accept=True)
    agent = _agent(router, owns_tool_loop=True)
    assert agent.steer("later please") == "degraded"
    assert router.calls == []  # the window is shut: no write is attempted
    assert list(agent._pending_queue) == ["later please"]


def test_kernel_driven_loop_queues_for_the_next_loop_head() -> None:
    agent = _agent(_Router(accept=False), owns_tool_loop=False)
    agent._open_steer_window()
    assert agent.steer("next step") == "queued"
    assert list(agent._pending_queue) == ["next step"]


def test_refused_write_and_blank_text_fall_back_to_the_queue() -> None:
    router = _Router(accept=False)
    agent = _agent(router)
    agent._open_steer_window()
    assert agent.steer("refused") == "degraded"
    assert agent.steer("  ") == "degraded"
    assert router.calls == [("S1", "refused")]  # blank text is never written into a call
    assert list(agent._pending_queue) == ["refused", "  "]
    assert agent._close_steer_window() == []


def test_headless_wake_keeps_the_window_shut() -> None:
    router = _Router(accept=True)
    agent = _agent(router)
    agent._open_steer_window(False)  # fold_busy_messages=False
    assert agent.steer("for the user's turn") == "degraded"
    assert router.calls == []


def test_window_close_waits_for_an_in_flight_steer_write() -> None:
    router = _Router(accept=True, delay=0.3)
    agent = _agent(router)
    agent._open_steer_window()
    outcome: dict[str, str] = {}
    t = threading.Thread(target=lambda: outcome.setdefault("o", agent.steer("racing")))
    t.start()
    while not router.calls:
        time.sleep(0.005)
    # The worker call returns while the write is in flight: the close must still see the steer.
    assert agent._close_steer_window() == ["racing"]
    t.join(5)
    assert outcome["o"] == "delivered"


def test_router_without_steer_falls_back() -> None:
    agent = _agent(object())
    agent._open_steer_window()
    assert agent.steer("x") == "degraded"


def test_gateway_submit_steer_returns_the_outcome() -> None:
    agent = _agent(_Router(accept=True))
    agent._open_steer_window()
    gw = ScigentGateway.__new__(ScigentGateway)
    gw._agents = {"S1": agent}
    assert gw.submit("S1", "go left", mode="steer") == "delivered"
    agent._close_steer_window()
    assert gw.submit("S1", "go right", mode="steer") == "degraded"
    assert gw.has_pending("S1") is True  # the degraded steer is covered by the queue rail
    assert gw.submit("nobody", "x", mode="steer") is None

"""Plan §5 steer on a persistent ``LiveSession``: the reader accepts ONE result answering two prompts.

A fake CLI behind the ``ClaudeSDKClient`` surface (``query`` / ``receive_messages`` / ``interrupt``)
echoes prompt uuids the way CLI 2.1.354 does (S11/S7). A steer written mid-turn is answered either by
one result whose ``user_message_uuids`` lists both prompts, or by a second result of its own; either
way the turn returns once, with nothing left over, and the NEXT turn reads its own answer (no lag).
No CLI process, no model call.
"""

from __future__ import annotations

import asyncio
import os
import time
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("claude_agent_sdk")

from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock  # noqa: E402

from scigent.model.providers import worker_process as wp  # noqa: E402


def _assistant(text: str, umu: str | None) -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=text)], model="m", parent_tool_use_id=None, user_message_uuid=umu)


def _result(text: str, uuids: list[str]) -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="sdk-live-1",
        result=text,
        user_message_uuids=list(uuids),
        user_message_uuid=uuids[0] if uuids else None,
    )


class FakeCLI:
    """A prompt gets an echoing assistant message; a steer is answered per ``mode``."""

    def __init__(self, mode: str = "merged") -> None:
        self.mode = mode
        self.out: asyncio.Queue[Any] = asyncio.Queue()
        self.prompts: list[tuple[str, str]] = []
        self.steers: list[tuple[str, str]] = []
        self.busy = False
        self.interrupts = 0

    async def query(self, stream: Any) -> None:
        async for msg in stream:
            uid, text = msg["uuid"], msg["message"]["content"]
            if not self.busy:
                self.busy = True
                self.prompts.append((uid, text))
                self.out.put_nowait(_assistant(f"on {text}", uid))
                if self.mode == "auto":
                    self.out.put_nowait(_result(f"answer {text}", [uid]))
                    self.busy = False
                continue
            self.steers.append((uid, text))
            prompt_uid = self.prompts[-1][0]
            if self.mode == "merged":
                self.out.put_nowait(_result("course changed", [prompt_uid, uid]))
            else:
                self.out.put_nowait(_result("first answer", [prompt_uid]))
                self.out.put_nowait(_assistant("steer seen", uid))
                self.out.put_nowait(_result("steer answer", [uid]))
            self.busy = False

    async def receive_messages(self) -> Any:
        while True:
            yield await self.out.get()

    async def interrupt(self) -> None:
        self.interrupts += 1
        if self.busy:
            self.busy = False
            self.out.put_nowait(_result("stopped", [self.prompts[-1][0]]))

    async def disconnect(self) -> None:
        return None


@pytest.fixture
def live() -> Any:
    lt = wp.LoopThread("steer-unit")
    session = wp.LiveSession(
        "steer-k",
        SimpleNamespace(model=None, resume=None, session_id=None),
        "fp",
        lt,
        wp.WorkerProcessConfig(sweep_interval_s=None, turn_stall_s=10.0, interrupt_grace_s=5.0),
    )
    session.pid = os.getpid()  # psutil sees a live process; the fake client has no transport
    yield session
    lt.stop()


def _attach(live: Any, mode: str) -> FakeCLI:
    async def _make() -> FakeCLI:
        return FakeCLI(mode)

    cli = live.lt.call(_make())
    live.client = cli
    return cli


def _start_turn(live: Any, prompt: str) -> Any:
    return live.lt.submit(live.turn(prompt, wp.TurnBinding()))


def _wait(pred: Any, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def _steer(live: Any, text: str) -> bool:
    return bool(live.lt.call(live.steer(text), 5))


@pytest.mark.parametrize("mode", ["merged", "separate"])
def test_steered_turn_returns_once_and_the_next_turn_does_not_lag(live: Any, mode: str) -> None:
    cli = _attach(live, mode)
    fut = _start_turn(live, "task one")
    _wait(lambda: live.uuid_echo and live._steer_turn is not None)
    assert _steer(live, "use plan B") is True
    turn = fut.result(10)
    assert [t for _u, t in cli.steers] == ["use plan B"]
    assert turn.steers == 1 and not turn.interrupted
    assert cli.out.empty(), "a result was left for the next turn"
    if mode == "merged":
        assert turn.result.result == "course changed"
        assert turn.text == "on task one"
    else:
        assert turn.result.result == "steer answer"
        assert turn.text == "on task one steer seen"  # both segments belong to this turn
    # The next turn reads ITS answer, not a leftover of the steer.
    cli.mode = "auto"
    nxt = _start_turn(live, "task two").result(10)
    assert nxt.result.result == "answer task two"
    assert nxt.steers == 0 and live.unsolicited_turns == 0


def test_steer_is_refused_between_turns_and_after_the_final_result(live: Any) -> None:
    cli = _attach(live, "auto")
    assert _steer(live, "too early") is False  # no turn reading
    _start_turn(live, "quick").result(10)
    assert _steer(live, "too late") is False
    assert cli.steers == [] and live._steer_turn is None


def test_steer_is_refused_on_a_stopped_turn_and_blank_text(live: Any) -> None:
    cli = _attach(live, "merged")
    fut = _start_turn(live, "long job")
    _wait(lambda: live.uuid_echo and live._steer_turn is not None)
    assert _steer(live, "   ") is False
    assert live.lt.call(live.interrupt(), 5) is True
    assert _steer(live, "after stop") is False
    turn = fut.result(10)
    assert turn.interrupted and cli.steers == []


def test_a_stop_never_waits_for_an_unanswered_steer() -> None:
    rs = wp.SteerTurn("p")
    rs.add_steer("s")
    first = SimpleNamespace(user_message_uuids=["p"], user_message_uuid="p")
    assert rs.settle(first) is False and not rs.closed
    assert rs.settle(first, force=True) is True and rs.closed and rs.final is first


def test_steer_turn_uuid_bookkeeping() -> None:
    rs = wp.SteerTurn("p")
    rs.add_steer("s1")
    rs.add_steer("s2")
    rs.drop_steer("s2")  # a failed write is forgotten
    assert rs.uuids == {"p", "s1"} and rs.outstanding() == ["s1"]
    assert rs.settle(SimpleNamespace(user_message_uuids=["p", "s1"], user_message_uuid="p")) is True
    # A CLI that echoes nothing (wave-1 reading): a uuid-less result answers everything written.
    legacy = wp.SteerTurn("p")
    legacy.add_steer("s")
    assert legacy.settle(SimpleNamespace(user_message_uuids=None, user_message_uuid=None)) is True


def test_manager_steer_unknown_session_is_false() -> None:
    mgr = wp.WorkerProcessManager(wp.WorkerProcessConfig(sweep_interval_s=None))
    try:
        assert mgr.steer("nobody", "hi") is False
    finally:
        mgr.close()


class SlowWriteCLI(FakeCLI):
    """A steer write that stalls past the manager's timeout before (and after) its bytes land."""

    def __init__(self, mode: str = "separate", stall_s: float = 0.4) -> None:
        super().__init__(mode)
        self.stall_s = stall_s

    async def query(self, stream: Any) -> None:
        if self.busy:
            await asyncio.sleep(self.stall_s)
        await super().query(stream)


def test_manager_never_drops_a_steer_whose_write_started(live: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding 24: a write slower than the manager's timeout keeps its uuid and reports accepted, so the
    steer's answer stays in THIS turn (no lag) and the caller does not deliver the text again."""

    async def _make() -> SlowWriteCLI:
        return SlowWriteCLI("separate")

    cli = live.lt.call(_make())
    live.client = cli
    mgr = wp.WorkerProcessManager(wp.WorkerProcessConfig(sweep_interval_s=None))
    try:
        monkeypatch.setattr(mgr, "get", lambda key: live)
        fut = _start_turn(live, "task one")
        _wait(lambda: live.uuid_echo and live._steer_turn is not None)
        assert mgr.steer("steer-k", "use plan B", timeout=0.05) is True
        turn = fut.result(10)
        assert [t for _u, t in cli.steers] == ["use plan B"]
        assert turn.steers == 1 and turn.result.result == "steer answer"
        assert cli.out.empty(), "the steer's answer was left for the next turn"
        cli.mode = "auto"
        assert _start_turn(live, "task two").result(10).result.result == "answer task two"
    finally:
        mgr.close()


def test_an_abandoned_steer_writes_nothing(live: Any) -> None:
    cli = _attach(live, "merged")
    fut = _start_turn(live, "task one")
    _wait(lambda: live.uuid_echo and live._steer_turn is not None)
    gate = wp.SteerGate()
    assert gate.abandon() is True  # the waiter gave up before the coroutine ran
    assert bool(live.lt.call(live.steer("late", gate=gate), 5)) is False
    assert cli.steers == [] and live._steer_turn.outstanding() == []
    started = wp.SteerGate()
    assert started.begin_write() is True and started.abandon() is False  # a started write is kept
    live.lt.call(live.interrupt(), 5)
    fut.result(10)

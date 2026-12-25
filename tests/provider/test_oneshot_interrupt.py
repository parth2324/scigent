"""MD-1: a stop / deadline reaches a ONE-SHOT claude_code turn (the default, non-persistent path).

``ClaudeCodeProvider.send`` registers an ``inflight`` closer around ``WorkerSession.run``; the closer
schedules ``client.interrupt()`` on the turn's own event loop, the provider raises ``StreamAborted``,
and the gate denies every tool call once the turn is aborted. The SDK client is a fake: no CLI, no
model call.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest

from scigent.model import inflight
from scigent.model.providers import claude_code as cc

pytest.importorskip("claude_agent_sdk")


@pytest.fixture(autouse=True)
def _clean_inflight() -> Any:
    inflight.reset_for_tests()
    yield
    inflight.reset_for_tests()


class _FakeClient:
    """``receive_response`` blocks until ``interrupt()``; records the loop/thread each ran on."""

    instances: list[_FakeClient] = []

    def __init__(self, options: Any = None) -> None:
        self.options = options
        self.queries: list[str] = []
        self.query_sent = threading.Event()
        self.interrupt_loops: list[asyncio.AbstractEventLoop] = []
        self.query_loop: asyncio.AbstractEventLoop | None = None
        self._interrupted: asyncio.Event | None = None
        _FakeClient.instances.append(self)

    async def __aenter__(self) -> _FakeClient:
        self._interrupted = asyncio.Event()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def query(self, prompt: str) -> None:
        self.query_loop = asyncio.get_running_loop()
        self.queries.append(prompt)
        self.query_sent.set()

    async def interrupt(self) -> None:
        self.interrupt_loops.append(asyncio.get_running_loop())
        assert self._interrupted is not None
        self._interrupted.set()

    async def receive_response(self) -> Any:
        assert self._interrupted is not None
        await asyncio.wait_for(self._interrupted.wait(), timeout=10)
        return
        yield  # pragma: no cover — makes this an async generator


@pytest.fixture
def fake_sdk(monkeypatch: pytest.MonkeyPatch) -> type[_FakeClient]:
    _FakeClient.instances = []
    monkeypatch.setattr(cc, "ClaudeSDKClient", _FakeClient)
    return _FakeClient


def _send(tmp_path: Path, session_id: str) -> Any:
    from scigent.agents.capability_policy import resolve_capability

    provider = cc.ClaudeCodeProvider(max_turns=2)
    return provider.send(
        model="claude-haiku-4-5",
        system="sys",
        messages=[{"role": "user", "content": "hello"}],
        extra={
            "cwd": str(tmp_path),
            "capability": resolve_capability(None, policy="inspector"),
            "effort": "low",
            "authoritative_session_id": session_id,
        },
    )


def test_abort_from_another_thread_interrupts_on_capture_loop_and_raises(
    fake_sdk: type[_FakeClient], tmp_path: Path
) -> None:
    outcome: dict[str, Any] = {}

    def _run() -> None:
        try:
            outcome["response"] = _send(tmp_path, "sess-md1")
        except BaseException as exc:  # noqa: BLE001 — recorded for the assertion
            outcome["exc"] = exc

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    for _ in range(200):
        if fake_sdk.instances and fake_sdk.instances[0].query_sent.is_set():
            break
        threading.Event().wait(0.025)
    client = fake_sdk.instances[0]
    assert client.query_sent.is_set()

    assert inflight.abort_inflight("sess-md1") is True
    worker.join(timeout=5)

    assert not worker.is_alive(), "send did not return after the abort"
    assert isinstance(outcome.get("exc"), inflight.StreamAborted)
    assert client.interrupt_loops == [client.query_loop], "interrupt must run on the turn's own loop"
    # The registration is gone once send returns.
    assert inflight.abort_inflight("sess-md1") is False


def test_abort_armed_before_send_sends_no_query(fake_sdk: type[_FakeClient], tmp_path: Path) -> None:
    assert inflight.abort_inflight("sess-armed") is False  # nothing live: armed for the next registration

    with pytest.raises(inflight.StreamAborted):
        _send(tmp_path, "sess-armed")

    assert fake_sdk.instances, "the client was never constructed"
    assert fake_sdk.instances[0].queries == []


def test_run_failure_after_abort_is_reported_as_stop(
    fake_sdk: type[_FakeClient], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _run_raises(self: Any, *a: Any, **k: Any) -> Any:
        inflight.abort_inflight("sess-raise")
        raise RuntimeError("CLI exited")

    monkeypatch.setattr(cc.WorkerSession, "run", _run_raises)
    with pytest.raises(inflight.StreamAborted):
        _send(tmp_path, "sess-raise")


def test_gate_denies_every_tool_once_aborted() -> None:
    from claude_agent_sdk import PermissionResultAllow

    calls: list[str] = []

    async def _allow(tool_name: str, tool_input: Any, context: Any) -> Any:
        calls.append(tool_name)
        return PermissionResultAllow()

    ws = cc.WorkerSession(options=None, tool_specs=[], can_use_tool=_allow, authoritative_session_id="sess-gate")
    ws._abort_token = inflight.register_stream("sess-gate", lambda: None)
    gate = ws._gate_recording_denials(_allow)
    assert gate is not None
    ctx = type("Ctx", (), {"tool_use_id": "tu-1"})()

    before = asyncio.run(gate("Bash", {"command": "ls"}, ctx))
    assert type(before).__name__ == "PermissionResultAllow"

    inflight.abort_inflight("sess-gate")
    after = asyncio.run(gate("Bash", {"command": "ls"}, type("Ctx", (), {"tool_use_id": "tu-2"})()))

    assert type(after).__name__ == "PermissionResultDeny"
    assert after.interrupt is True
    assert calls == ["Bash"], "the wrapped gate must not be consulted after the abort"
    assert "tu-2" in ws._denied_tool_use_ids


def _start_send(tmp_path: Path, session_id: str) -> tuple[threading.Thread, dict[str, Any]]:
    outcome: dict[str, Any] = {}

    def _run() -> None:
        try:
            outcome["response"] = _send(tmp_path, session_id)
        except BaseException as exc:  # noqa: BLE001 — recorded for the assertion
            outcome["exc"] = exc

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    return worker, outcome


def test_abort_during_connect_window_sends_no_query(
    fake_sdk: type[_FakeClient], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The stop lands while the CLI is still connecting: the closer finds no client (a no-op), and the
    # post-connect check must still see the aborted flag and send nothing.
    connecting = threading.Event()
    release_connect = threading.Event()
    original_enter = _FakeClient.__aenter__

    async def _slow_enter(self: _FakeClient) -> _FakeClient:
        connecting.set()
        await asyncio.get_running_loop().run_in_executor(None, release_connect.wait, 10)
        return await original_enter(self)

    monkeypatch.setattr(_FakeClient, "__aenter__", _slow_enter)
    worker, outcome = _start_send(tmp_path, "sess-connect")
    assert connecting.wait(10)

    assert inflight.abort_inflight("sess-connect") is True  # live registration, closer is a no-op
    release_connect.set()
    worker.join(timeout=10)

    assert not worker.is_alive()
    assert isinstance(outcome.get("exc"), inflight.StreamAborted)
    client = fake_sdk.instances[0]
    assert client.queries == []
    assert client.interrupt_loops == []


def test_graceful_soft_stop_interrupts_and_returns_normally(fake_sdk: type[_FakeClient], tmp_path: Path) -> None:
    # MD-1: the host's graceful Stop. The CLI is interrupted on its own loop, but the call RETURNS (no
    # StreamAborted) so the kernel can exit `interrupted_by_user` with the partial turn persisted.
    worker, outcome = _start_send(tmp_path, "sess-soft")
    for _ in range(400):
        if fake_sdk.instances and fake_sdk.instances[0].query_sent.is_set():
            break
        threading.Event().wait(0.025)
    client = fake_sdk.instances[0]
    assert client.query_sent.is_set()

    assert inflight.soft_stop_inflight("sess-soft") is True
    worker.join(timeout=10)

    assert not worker.is_alive()
    assert "exc" not in outcome, outcome.get("exc")
    assert outcome.get("response") is not None
    assert client.interrupt_loops == [client.query_loop]
    assert inflight.soft_stop_inflight("sess-soft") is False  # unregistered; and soft stops never arm
    assert inflight.disarm("sess-soft") is False


def test_soft_stop_makes_the_gate_deny() -> None:
    from claude_agent_sdk import PermissionResultAllow

    async def _allow(tool_name: str, tool_input: Any, context: Any) -> Any:
        return PermissionResultAllow()

    ws = cc.WorkerSession(options=None, tool_specs=[], can_use_tool=_allow, authoritative_session_id="sess-sg")
    closer_calls: list[int] = []
    ws._abort_token = inflight.register_stream("sess-sg", lambda: None, soft_closer=lambda: closer_calls.append(1))
    gate = ws._gate_recording_denials(_allow)
    assert gate is not None

    assert inflight.soft_stop_inflight("sess-sg") is True
    assert inflight.soft_stop_inflight("sess-sg") is False  # at most once per registration
    denied = asyncio.run(gate("Bash", {"command": "ls"}, type("Ctx", (), {"tool_use_id": "tu-9"})()))

    assert type(denied).__name__ == "PermissionResultDeny"
    assert closer_calls == [1]
    assert not inflight.stream_aborted(ws._abort_token), "a soft stop is not a hard abort"


def test_abort_after_the_stream_finished_keeps_the_finished_turn(
    fake_sdk: type[_FakeClient], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The turn delivered its terminal result; a stop that lands before unregister must not discard it.
    async def _done_at_once(self: _FakeClient) -> Any:
        return
        yield  # pragma: no cover

    async def _exit_after_abort(self: _FakeClient, *exc: Any) -> None:
        inflight.abort_inflight("sess-late")

    monkeypatch.setattr(_FakeClient, "receive_response", _done_at_once)
    monkeypatch.setattr(_FakeClient, "__aexit__", _exit_after_abort)

    response = _send(tmp_path, "sess-late")

    assert response is not None
    assert fake_sdk.instances[0].interrupt_loops == [], "nothing to interrupt on a finished turn"


def test_non_arming_abort_and_soft_stop_skip_api_streams() -> None:
    # arm=False closes only live streams; a soft stop never touches a stream without a soft closer.
    assert inflight.abort_inflight("sess-noarm", arm=False) is False
    assert inflight.disarm("sess-noarm") is False

    closed: list[int] = []
    token = inflight.register_stream("sess-api", lambda: closed.append(1))
    assert inflight.soft_stop_inflight("sess-api") is False
    assert closed == [] and not inflight.stream_soft_stopped(token)
    inflight.unregister_stream("sess-api", token)

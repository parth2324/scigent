"""Plan §5 steer on the DEFAULT (one-shot) claude_code path, through the provider contract.

A steer is a uuid-stamped ``client.query()`` written into the running CLI turn. The fake client
plays the CLI: it echoes prompt uuids, and on a steer either answers both prompts with ONE result
(``user_message_uuids`` lists both, spike S7) or answers the steer with a second result. The send
must return one response covering both and leave nothing unread (no lag into the next turn). No CLI,
no model call.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("claude_agent_sdk")

from claude_agent_sdk import AssistantMessage, PermissionResultAllow, ResultMessage, TextBlock  # noqa: E402

from scigent.model import inflight  # noqa: E402
from scigent.model.providers import claude_code as cc  # noqa: E402

SID = "sess-steer"


@pytest.fixture(autouse=True)
def _clean() -> Any:
    inflight.reset_for_tests()
    yield
    inflight.reset_for_tests()
    with cc._STEER_LOCK:
        cc._STEER_PORTS.clear()


def _assistant(text: str, umu: str | None) -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=text)], model="m", parent_tool_use_id=None, user_message_uuid=umu)


def _result(text: str, uuids: list[str], *, cost: float, out_tokens: int) -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="sdk-steer-1",
        total_cost_usd=cost,
        usage={"input_tokens": 10, "output_tokens": out_tokens},
        result=text,
        user_message_uuids=list(uuids),
        user_message_uuid=uuids[0] if uuids else None,
    )


class _FakeCLI:
    """A scripted CLI behind the ``ClaudeSDKClient`` surface the one-shot ``WorkerSession`` uses."""

    instances: list[_FakeCLI] = []
    mode = "merged"  # "merged" | "separate" | "no_echo"

    def __init__(self, options: Any = None) -> None:
        self.prompt_uuid = "cli-prompt-uuid"
        self.steers: list[tuple[str, str]] = []
        self.echo_consumed = threading.Event()
        self.out: asyncio.Queue[Any] | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        _FakeCLI.instances.append(self)

    async def __aenter__(self) -> _FakeCLI:
        self.out = asyncio.Queue()
        self.loop = asyncio.get_running_loop()
        return self

    def finish(self, text: str = "done") -> None:
        """From the test thread: end the running turn with a uuid-less result."""
        assert self.loop is not None and self.out is not None
        self.loop.call_soon_threadsafe(self.out.put_nowait, _result(text, [], cost=0.0, out_tokens=1))

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def interrupt(self) -> None:
        return None

    async def query(self, prompt: Any) -> None:
        assert self.out is not None
        if isinstance(prompt, str):
            umu = None if self.mode == "no_echo" else self.prompt_uuid
            self.out.put_nowait(_assistant("working on it", umu))
            return
        async for msg in prompt:  # a steer: one uuid-stamped user message
            self.steers.append((msg["uuid"], msg["message"]["content"]))
            if self.mode == "merged":
                self.out.put_nowait(_result("changed course", [self.prompt_uuid, msg["uuid"]], cost=0.02, out_tokens=5))
            else:
                self.out.put_nowait(_result("first answer", [self.prompt_uuid], cost=0.01, out_tokens=3))
                self.out.put_nowait(_assistant("steer seen", msg["uuid"]))
                self.out.put_nowait(_result("steer answer", [msg["uuid"]], cost=0.03, out_tokens=4))

    async def receive_response(self) -> Any:
        assert self.out is not None
        while True:
            m = await asyncio.wait_for(self.out.get(), timeout=10)
            yield m
            if isinstance(m, AssistantMessage) and not self.echo_consumed.is_set():
                self.echo_consumed.set()
            if isinstance(m, ResultMessage):
                return


@pytest.fixture
def fake_cli(monkeypatch: pytest.MonkeyPatch) -> type[_FakeCLI]:
    _FakeCLI.instances = []
    monkeypatch.setattr(cc, "ClaudeSDKClient", _FakeCLI)
    return _FakeCLI


async def _gate(tool_name: str, tool_input: dict[str, Any], context: Any) -> Any:
    return PermissionResultAllow()


def _send(tmp_path: Path, provider: cc.ClaudeCodeProvider, *, governed: bool = True) -> Any:
    from scigent.agents.capability_policy import resolve_capability

    extra: dict[str, Any] = {
        "cwd": str(tmp_path),
        "capability": resolve_capability(None, policy="inspector"),
        "effort": "low",
        "authoritative_session_id": SID,
    }
    if governed:
        extra["can_use_tool"] = _gate
    return provider.send(
        model="claude-haiku-4-5", system="sys", messages=[{"role": "user", "content": "go"}], extra=extra
    )


def _wait_for_echo(fake: type[_FakeCLI]) -> _FakeCLI:
    for _ in range(400):
        if fake.instances and fake.instances[-1].echo_consumed.is_set():
            break
        threading.Event().wait(0.01)
    assert fake.instances and fake.instances[-1].echo_consumed.is_set(), "the turn never started"
    return fake.instances[-1]


def _run_and_steer(tmp_path: Path, fake: type[_FakeCLI], text: str = "use plan B") -> tuple[Any, bool]:
    provider = cc.ClaudeCodeProvider(max_turns=2)
    outcome: dict[str, Any] = {}

    def _run() -> None:
        try:
            outcome["response"] = _send(tmp_path, provider)
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
            outcome["exc"] = exc

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    _wait_for_echo(fake)
    accepted = provider.steer(SID, text, timeout=5)
    worker.join(timeout=10)
    assert not worker.is_alive(), "send did not return"
    assert "exc" not in outcome, outcome.get("exc")
    return outcome["response"], accepted


def test_one_result_answering_both_prompts_ends_the_turn(fake_cli: type[_FakeCLI], tmp_path: Path) -> None:
    fake_cli.mode = "merged"
    response, accepted = _run_and_steer(tmp_path, fake_cli)
    assert accepted is True
    cli = fake_cli.instances[0]
    assert [t for _u, t in cli.steers] == ["use plan B"]
    assert response.text == "changed course"
    assert cli.out is not None and cli.out.empty()


def test_a_separately_answered_steer_is_read_in_the_same_turn(fake_cli: type[_FakeCLI], tmp_path: Path) -> None:
    fake_cli.mode = "separate"
    response, accepted = _run_and_steer(tmp_path, fake_cli)
    assert accepted is True
    cli = fake_cli.instances[0]
    # Both results belong to this turn: nothing is left for the next one (no lag).
    assert cli.out is not None and cli.out.empty()
    assert response.text == "first answer\n\nsteer answer"
    assert response.usage.output_tokens == 7  # per-result usage adds up across the two results


def test_steer_is_refused_before_the_cli_echoes_a_prompt_uuid(fake_cli: type[_FakeCLI], tmp_path: Path) -> None:
    fake_cli.mode = "no_echo"
    provider = cc.ClaudeCodeProvider(max_turns=2)
    worker = threading.Thread(target=lambda: _send(tmp_path, provider), daemon=True)
    worker.start()
    cli = _wait_for_echo(fake_cli)
    try:
        assert provider.steer(SID, "use plan B", timeout=5) is False
        assert cli.steers == []
    finally:
        cli.finish()
        worker.join(timeout=10)
    assert not worker.is_alive()


def test_no_turn_running_and_ungoverned_sends_are_not_steerable(
    fake_cli: type[_FakeCLI], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = cc.ClaudeCodeProvider(max_turns=2)
    assert provider.steer(SID, "anything") is False
    # A text-only / side send (no gate) never registers a port, so it can't capture a steer.
    registered: list[str] = []
    real = cc._register_steer_port
    monkeypatch.setattr(cc, "_register_steer_port", lambda sid, port: registered.append(sid) or real(sid, port))
    fake_cli.mode = "merged"
    finisher = threading.Thread(target=lambda: _wait_for_echo(fake_cli).finish(), daemon=True)
    finisher.start()
    _send(tmp_path, provider, governed=False)
    finisher.join(timeout=10)
    assert registered == []
    assert cc._steer_port_for(SID) is None


def test_port_is_unregistered_after_the_turn(fake_cli: type[_FakeCLI], tmp_path: Path) -> None:
    fake_cli.mode = "merged"
    _run_and_steer(tmp_path, fake_cli)
    assert cc._steer_port_for(SID) is None
    assert cc.ClaudeCodeProvider().steer(SID, "late") is False


def test_router_routes_steer_through_the_provider_contract() -> None:
    from scigent.model.providers.base import ProviderCapabilities
    from scigent.model.router import ModelRouter

    calls: list[tuple[str, str]] = []

    class _P:
        capabilities = ProviderCapabilities(supports_mid_turn_steer=True)

        def steer(self, session_id: str, text: str, *, timeout: float = 2.0) -> bool:
            calls.append((session_id, text))
            return True

    class _NoSteer(_P):
        capabilities = ProviderCapabilities()

    class _Boom(_P):
        def steer(self, session_id: str, text: str, *, timeout: float = 2.0) -> bool:
            raise RuntimeError("boom")

    router = ModelRouter.__new__(ModelRouter)
    for provider, want in ((_P(), True), (_NoSteer(), False), (_Boom(), False)):
        router.resolve = lambda role, p=provider: (p, "m")  # type: ignore[method-assign]
        assert router.steer("s1", "hi") is want
    assert calls == [("s1", "hi")]  # a provider without the capability is never asked
    assert cc.ClaudeCodeProvider.capabilities.supports_mid_turn_steer is True

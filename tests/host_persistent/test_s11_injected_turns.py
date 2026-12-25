"""S11 (WAVE2 §1 / §6.4) against the real CLI 2.1.337 and the mock Messages API.

When a background subagent finishes while the host is idle, the CLI starts a main-thread turn of its
own (``ResultMessage.origin.kind == "task-notification"``, no ``user_message_uuid``). A live host
must never take that turn's result as the answer to its next prompt: every live prompt is sent with
a ``uuid`` and the reader ends only at the result that lists it. The injected turn's tools are
refused (deny_all_tools), its text is dropped, and its result goes to ``on_unsolicited_result``.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest
from claude_agent_sdk import AgentDefinition, ResultMessage
from support.mock_messages_api import MockMessagesAPI, MockRequest, agent_calls, text

from scigent.model.providers import worker_process as wp

pytestmark = pytest.mark.cli

KEY = "host-s11"


class _Router:
    """A minimal Q-11 agent router: allows the dispatch, counts live background tasks."""

    def __init__(self) -> None:
        self.live = 0
        self.notified: list[str] = []

    async def pre_tool_use(self, hook_input: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        if hook_input.get("tool_name") == "Agent" and not hook_input.get("agent_id"):
            self.live += 1
        return {}

    async def can_use_tool(self, tool_name: str, tool_input: dict[str, Any], context: Any) -> Any:
        from claude_agent_sdk import PermissionResultAllow

        return PermissionResultAllow()

    async def hook(self, event: str, hook_input: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
        return {}

    def on_message(self, message: Any) -> None:
        if type(message).__name__ == "TaskNotificationMessage":
            self.notified.append(message.task_id)
            self.live = max(0, self.live - 1)

    def resolve_dispatch(self, tool_use_id: str | None, tool_name: str | None = None) -> Any:
        return None

    def live_count(self) -> int:
        return self.live


def _host_reply(r: MockRequest) -> Any:
    if "ECHO-" in r.last_text:
        return text("ECHO " + r.last_text.strip().splitlines()[-1][:40])
    if r.tool_results:
        return text("LAUNCHED")
    return text("WAKE REPLY")  # the CLI's own task-notification turn


@pytest.fixture
def manager(claude_cli: str) -> Iterator[wp.WorkerProcessManager]:
    mgr = wp.WorkerProcessManager(wp.WorkerProcessConfig(sweep_interval_s=None))
    try:
        yield mgr
    finally:
        mgr.close()


def test_cli_wake_turn_never_answers_the_next_prompt(
    mock_api: MockMessagesAPI, make_sdk_options: Any, manager: wp.WorkerProcessManager
) -> None:
    mock_api.on(text("SUB DONE", chunks=4, delay=0.3), system="SUBMARK", label="sub")
    mock_api.on(
        agent_calls(["do it"], subagent_type="worker", run_in_background=True),
        system="HOSTMARK",
        text="DELEGATE",
        label="dispatch",
    )
    mock_api.on(_host_reply, system="HOSTMARK", label="host")
    opts = make_sdk_options(
        tools=["Agent", "Read"],
        agents={"worker": AgentDefinition(description="worker", prompt="SUBMARK worker", tools=["Read"])},
    )
    router = _Router()
    unsolicited: list[Any] = []
    manager.on_unsolicited_result = lambda key, m: unsolicited.append((key, m))

    r1 = manager.run_turn(KEY, opts, "DELEGATE now", configure=lambda live: live.attach_agent_router(router))
    assert r1.text == "LAUNCHED" and router.live == 1
    live = manager.get(KEY)
    pid = live.pid

    # The child finishes while the host is idle; the CLI then runs its own wake turn.
    mock_api.wait_for(
        lambda log: any(r.label == "host" and not r.tool_results and "ECHO-" not in r.last_text for r in log),
        timeout=60,
    )
    time.sleep(0.5)
    assert router.notified and router.live == 0

    r2 = manager.run_turn(KEY, opts, "ECHO-second")
    r3 = manager.run_turn(KEY, opts, "ECHO-third")
    assert r2.text == "ECHO ECHO-second"  # not "WAKE REPLY": the wake turn's result was not ours
    assert r3.text == "ECHO ECHO-third"
    assert r2.pid == r3.pid == pid and live.spawns == 1
    assert isinstance(r2.result, ResultMessage) and live.prompt_uuid in (
        r3.result.user_message_uuids or [r3.result.user_message_uuid]
    )
    assert live.unsolicited_turns == 1
    deadline = time.monotonic() + 5
    while not unsolicited and time.monotonic() < deadline:
        time.sleep(0.05)
    assert len(unsolicited) == 1 and unsolicited[0][0] == KEY
    wake = unsolicited[0][1]
    assert wake.result == "WAKE REPLY" and (wake.origin or {}).get("kind") == "task-notification"

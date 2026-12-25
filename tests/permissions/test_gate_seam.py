"""The gates integration seam: ``ask`` only on ``GateDecision``; the broker waits inside ``can_use_tool``;
the universal PreToolUse never allows. No model, no CLI."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

from scigent.kernel import gates
from scigent.kernel.gates import GateDecision, build_can_use_tool
from scigent.permissions import pre_tool_use
from scigent.permissions.broker import BrokerPorts, GateBinding, PermissionBroker, PermissionOutcome
from scigent.permissions.state import PermissionState


class FakeBinding:
    def __init__(self, verdict: str, outcome: PermissionOutcome | None = None) -> None:
        self._verdict = verdict
        self._outcome = outcome
        self.resolved: list[tuple[str, dict[str, Any]]] = []

    def verdict(self, tool_name: str, args: dict[str, Any]) -> str:
        return self._verdict

    def denial(self, tool_name: str) -> str:
        return f"mode says no to {tool_name}"

    async def resolve(self, tool_name: str, args: dict[str, Any], ctx: Any = None) -> PermissionOutcome:
        self.resolved.append((tool_name, dict(args)))
        assert self._outcome is not None
        return self._outcome


@pytest.fixture
def gate_allows(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def _decide(self, tool_name, args, **_kw):  # noqa: ANN001
        calls.append(tool_name)
        if tool_name == "Forbidden":
            return GateDecision(False, "gate says no", "layer0:deny")
        return GateDecision(True, "", "layer0:allow")

    monkeypatch.setattr(gates.ToolGate, "decide", _decide)
    return calls


def _cb(binding: Any) -> Any:
    return build_can_use_tool(consequential=set(), reviewer_enabled=False, permission_broker=binding)


async def test_gate_deny_is_final_and_never_asks(gate_allows) -> None:
    binding = FakeBinding("ask", PermissionOutcome(True))
    res = await _cb(binding)("Forbidden", {}, None)
    assert isinstance(res, PermissionResultDeny) and res.message == "gate says no"
    assert binding.resolved == []


async def test_allow_verdict_keeps_the_gate_answer(gate_allows) -> None:
    binding = FakeBinding("allow")
    res = await _cb(binding)("Write", {"file_path": "x"}, None)
    assert isinstance(res, PermissionResultAllow) and res.updated_input is None and binding.resolved == []


async def test_mode_deny_is_final(gate_allows) -> None:
    res = await _cb(FakeBinding("deny"))("Agent", {}, None)
    assert isinstance(res, PermissionResultDeny) and res.message == "mode says no to Agent"


async def test_ask_waits_on_the_broker_and_maps_its_answer(gate_allows) -> None:
    binding = FakeBinding("ask", PermissionOutcome(True, updated_input={"file_path": "edited"}, scope="node"))
    res = await _cb(binding)("Write", {"file_path": "x"}, None)
    assert isinstance(res, PermissionResultAllow)
    assert res.updated_input == {"file_path": "edited"}
    # Review finding 3: an "always" answer never sends the CLI an allow rule (it would skip this gate).
    assert res.updated_permissions is None
    assert binding.resolved == [("Write", {"file_path": "x"})]

    deny = FakeBinding("ask", PermissionOutcome(False, "stopped", interrupt=True))
    res = await _cb(deny)("Write", {}, None)
    assert isinstance(res, PermissionResultDeny) and res.message == "stopped" and res.interrupt


async def test_no_broker_is_byte_identical(gate_allows) -> None:
    res = await build_can_use_tool(consequential=set(), reviewer_enabled=False)("Write", {}, None)
    assert isinstance(res, PermissionResultAllow) and res.updated_input is None and res.updated_permissions is None


async def test_real_binding_end_to_end_through_the_callback(gate_allows) -> None:
    frames: list[tuple[str, str, dict[str, Any]]] = []
    b = PermissionBroker(
        PermissionState.memory(),
        BrokerPorts(ancestors=lambda s: [s], mode_of=lambda _s: 0, publish=lambda s, e, d: frames.append((s, e, d))),
    )
    cb = _cb(GateBinding(b, "root"))
    task = asyncio.create_task(cb("Edit", {"file_path": "a"}, SimpleNamespace(tool_use_id="t1", agent_id=None)))
    for _ in range(200):
        if frames:
            break
        await asyncio.sleep(0.005)
    rid = frames[0][2]["request_id"]
    assert b.answer_user(rid, allow=True)
    assert isinstance(await task, PermissionResultAllow)
    # Read stays auto-allowed at mode 0
    assert isinstance(await cb("Read", {"file_path": "a"}, None), PermissionResultAllow)


# ---------------------------------------------------------------------------------- universal hook


def test_never_allow_strips_allow_and_ask() -> None:
    allow = {
        "hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow", "updatedInput": {"a": 1}}
    }
    ask = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask"}}
    deny = pre_tool_use.deny_output("no")
    assert pre_tool_use.never_allow(allow) == {}
    assert pre_tool_use.never_allow(ask) == {}
    assert pre_tool_use.never_allow(deny) == deny
    assert pre_tool_use.never_allow("junk") == {}


async def test_universal_hook_denies_secret_reads_and_runs_registered_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env").write_text("X=1\n", encoding="utf-8")
    monkeypatch.setenv("SCIGENT_HOME", str(home))
    out = await pre_tool_use.universal_pre_tool_use(
        {"tool_name": "Read", "tool_input": {"file_path": str(home / ".env")}, "cwd": str(tmp_path)}, "t", None
    )
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    ok = await pre_tool_use.universal_pre_tool_use({"tool_name": "Bash", "tool_input": {"command": "ls"}}, "t", None)
    assert ok == {}
    pre_tool_use.register_check("no_bash", lambda name, _i, _c: "bash off" if name == "Bash" else None)
    try:
        out = await pre_tool_use.universal_pre_tool_use({"tool_name": "Bash", "tool_input": {}}, "t", None)
        assert out == pre_tool_use.deny_output("bash off")
    finally:
        pre_tool_use.unregister_check("no_bash")


def test_worker_options_use_the_universal_hook() -> None:
    from scigent.model.providers import claude_code

    hooks = claude_code._secret_read_hooks()  # noqa: SLF001
    (matcher,) = hooks["PreToolUse"]
    assert matcher.matcher is None and matcher.on_failure == "block"
    assert matcher.hooks == [pre_tool_use.universal_pre_tool_use]

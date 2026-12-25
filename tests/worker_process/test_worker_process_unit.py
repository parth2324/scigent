"""worker_process without a CLI: kill switch, fingerprint, binding generations, callback queue."""

from __future__ import annotations

import asyncio
import contextvars
import threading

import pytest
from claude_agent_sdk import AssistantMessage, PermissionResultDeny, ToolPermissionContext, ToolUseBlock

from scigent.model.providers import worker_process as wp


def test_kill_switch_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(wp.PERSISTENT_SESSIONS_ENV, raising=False)
    assert wp.persistent_sessions_enabled() is False
    for on in ("1", "true", "YES", " on "):
        monkeypatch.setenv(wp.PERSISTENT_SESSIONS_ENV, on)
        assert wp.persistent_sessions_enabled() is True
    for off in ("0", "", "false", "no"):
        monkeypatch.setenv(wp.PERSISTENT_SESSIONS_ENV, off)
        assert wp.persistent_sessions_enabled() is False


def test_null_capacity_satisfies_protocol() -> None:
    cap = wp.NullCapacity()
    assert isinstance(cap, wp.CapacitySemaphore)
    cap.acquire(420)
    cap.release(420)


def _opts(**kw):
    from claude_agent_sdk import ClaudeAgentOptions

    base = dict(cwd="C:/w", tools=["Read"], system_prompt="SP", model="claude-haiku-4-5", env={"K": "secret"})
    base.update(kw)
    return ClaudeAgentOptions(**base)


def test_fingerprint_excludes_model_and_callables_but_tracks_shape() -> None:
    fp = wp.options_fingerprint(_opts())
    assert fp == wp.options_fingerprint(_opts())
    assert fp == wp.options_fingerprint(_opts(model="claude-sonnet-4-5"))
    assert fp == wp.options_fingerprint(_opts(can_use_tool=lambda *a: None, resume="abc"))
    assert fp != wp.options_fingerprint(_opts(tools=["Read", "Glob"]))
    assert fp != wp.options_fingerprint(_opts(system_prompt="SP2"))
    assert fp != wp.options_fingerprint(_opts(cwd="C:/other"))
    assert fp != wp.options_fingerprint(_opts(env={"K": "rotated"}))
    assert fp != wp.options_fingerprint(_opts(), extra=["mcp__scigent__x"])
    assert "secret" not in repr(wp.options_fingerprint(_opts()))


def _live(**cfg) -> wp.LiveSession:
    lt = wp.LoopThread("unit")
    return wp.LiveSession("s1", _opts(), "fp", lt, wp.WorkerProcessConfig(**cfg))


def _assistant(*ids: str) -> AssistantMessage:
    return AssistantMessage(content=[ToolUseBlock(id=i, name="Write", input={}) for i in ids], model="m")


def test_stale_generation_and_unknown_ids_are_denied() -> None:
    live = _live(tool_id_wait_s=0.2)
    try:
        b1, b2 = wp.TurnBinding(gate=lambda *a: "ALLOW1"), wp.TurnBinding(gate=lambda *a: "ALLOW2")

        async def scenario() -> list[object]:
            out: list[object] = []
            live._install(b1)
            await live._register_tool_ids(_assistant("t1"))
            out.append(await live.resolve_binding("t1"))
            b1.closed = True
            live._install(b2)  # next turn: t1 is now a stale generation
            await live._register_tool_ids(_assistant("t2"))
            out.append(await live.resolve_binding("t1"))
            out.append(await live.resolve_binding("t2"))
            out.append(await live.resolve_binding("never-seen"))
            out.append(await live._can_use_tool("Write", {}, ToolPermissionContext(tool_use_id="t1")))
            out.append(await live._can_use_tool("Write", {}, ToolPermissionContext(tool_use_id="t2")))
            out.append(await live._hook_pre_tool_use({"tool_name": "Write"}, "t1", {"signal": None}))
            b2.interrupted = True  # after an interrupt even the current turn's ids fail closed
            out.append(await live.resolve_binding("t2"))
            return out

        r = live.lt.call(scenario(), 10)
        assert r[0] is b1 and b1.gen == 1
        assert r[1] is None and r[2] is b2 and b2.gen == 2 and r[3] is None
        assert isinstance(r[4], PermissionResultDeny)
        assert r[5] == "ALLOW2"  # sync gate ran via the executor (no caller is draining)
        assert r[6]["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert r[7] is None
    finally:
        live.lt.stop()


def test_late_registration_is_waited_for() -> None:
    """A control request may overtake the stream message carrying its tool_use block."""
    live = _live(tool_id_wait_s=5)
    try:
        b = wp.TurnBinding()

        async def scenario() -> object:
            live._install(b)
            waiter = asyncio.create_task(live.resolve_binding("late"))
            await asyncio.sleep(0.2)
            await live._register_tool_ids(_assistant("late"))
            return await waiter

        assert live.lt.call(scenario(), 10) is b
    finally:
        live.lt.stop()


def test_sync_callbacks_run_on_draining_caller_thread_with_its_context() -> None:
    var: contextvars.ContextVar[str] = contextvars.ContextVar("var", default="unset")
    var.set("turn-2")
    live = _live()
    seen: list[tuple[str, int]] = []
    binding = wp.TurnBinding(gate=lambda name, inp, ctx: seen.append((var.get(), threading.get_ident())) or "ok")
    binding.ctx = contextvars.copy_context()
    binding._start_draining()
    try:
        fut = live.lt.submit(live._call_bound(binding, binding.gate, "Write", {}, None))
        while not fut.done():
            binding.drain()
        assert fut.result() == "ok"
        assert seen == [("turn-2", threading.get_ident())]
    finally:
        binding._stop_draining()
        live.lt.stop()

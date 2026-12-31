"""The ``batch`` tool (DECISIONS 2026-12-24 "Ordered and mixed tool batches").

Fakes only: fake tool callables served through the real MCP tool server builder, decided through the
real ``WorkerSession.decide_as_direct`` over a real ``build_can_use_tool`` gate (and a real permission
broker for the autonomy-mode cases). No model call, no CLI.
"""

from __future__ import annotations

import contextvars
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.kernel.gates import GateDecision, build_can_use_tool
from scigent.model.providers.claude_code import WorkerSession
from scigent.permissions.broker import BrokerPorts, GateBinding, PermissionBroker
from scigent.permissions.state import PermissionState
from scigent.tools import batch as B
from scigent.tools import mcp_server as ms
from scigent.tools.dispatch_binding import DispatchContext
from scigent.tools.registry import get_tools_registry

# -- fixtures ------------------------------------------------------------------------------------------


def _spec(name: str, fn: Any, *, fs_effect: str = "none") -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        description=f"{name} probe",
        input_schema={"type": "object", "additionalProperties": True},
        func=fn,
        max_result_size_chars=None,
        volatile=True,
        fs_effect=fs_effect,
    )


def _batch_spec() -> Any:
    spec = get_tools_registry().resolve(B.BATCH_TOOL_NAME)
    assert spec is not None
    return spec


def _tools(specs: list[Any], **kw: Any) -> dict[str, Any]:
    built = ms.tools_to_sdk_tools([*specs, _batch_spec()], **kw)
    return {t.name: t for t in built}


def _worker(can_use_tool: Any = None, captured: list | None = None) -> WorkerSession:
    def capture(name: str, args: dict, text: str, *, effective_ok: bool) -> bool:
        if captured is not None:
            captured.append((name, text, effective_ok))
        return False

    return WorkerSession(
        options=SimpleNamespace(), tool_specs=[], can_use_tool=can_use_tool, on_tool_result_capture=capture
    )


def _body(out: dict[str, Any]) -> dict[str, Any]:
    return json.loads(out["content"][0]["text"])


def _recorder(log: list[str], name: str, result: Any = None) -> Any:
    def fn(**kw: Any) -> Any:
        log.append(name)
        return result if result is not None else {"ok": True, "tool": name, "args": kw}

    return fn


def _gate(**kw: Any) -> Any:
    return build_can_use_tool(consequential=set(), reviewer_enabled=False, **kw)


# -- schema / validation -----------------------------------------------------------------------------


def test_manifest_threads_a_volatile_spec_with_the_batch_schema() -> None:
    spec = _batch_spec()
    assert spec.volatile is True and spec.fs_effect == "none" and spec.compute_class == "local"
    assert spec.input_schema == B.INPUT_SCHEMA
    assert B.batch() == {"ok": False, "error": B.UNAVAILABLE_TEXT}  # the non-MCP seam refuses


def _permits_all(name: str) -> str | None:
    return None if name in {"a", "b"} else "is not one of your scigent tools that can run in a batch"


@pytest.mark.parametrize(
    "args, fragment",
    [
        ({"steps": []}, "non-empty"),
        ({"steps": [{"tool": "batch", "args": {}}]}, "cannot contain another batch"),
        ({"steps": [{"parallel": [{"parallel": [{"tool": "a"}]}]}]}, "cannot be nested"),
        ({"steps": [{"tool": "a"}, {"tool": "Read", "args": {"file_path": "x"}}]}, "'Read'"),
        ({"steps": [{"tool": "nope"}]}, "'nope'"),
        ({"steps": [{"tool": "a"}], "on_error": "retry"}, "on_error"),
        ({"steps": [{"tool": "a", "argz": {}}]}, "unknown keys"),
    ],
)
def test_parse_rejects_the_whole_batch(args: dict, fragment: str) -> None:
    with pytest.raises(B.BatchError) as exc:
        B.parse_batch(args, permits=_permits_all)
    assert fragment in str(exc.value) and "no step was run" in str(exc.value)


def test_parse_caps_calls_at_32_including_group_members() -> None:
    ok = {"steps": [{"parallel": [{"tool": "a"}] * 16}, {"parallel": [{"tool": "b"}] * 16}]}
    assert B.parse_batch(ok, permits=_permits_all).n_calls == 32
    with pytest.raises(B.BatchError, match="at most 32"):
        B.parse_batch({"steps": [*ok["steps"], {"tool": "a"}]}, permits=_permits_all)


async def test_unknown_tool_rejects_the_batch_before_anything_runs() -> None:
    log: list[str] = []
    tools = _tools([_spec("a", _recorder(log, "a"))], decide_tool=_worker().decide_as_direct)
    out = await tools["batch"].handler({"steps": [{"tool": "a"}, {"tool": "Bash", "args": {"command": "ls"}}]})
    assert out["is_error"] is True and log == []
    assert "'Bash'" in _body(out)["error"]


async def test_mcp_prefixed_names_are_accepted() -> None:
    log: list[str] = []
    tools = _tools([_spec("a", _recorder(log, "a"))], decide_tool=_worker().decide_as_direct)
    out = await tools["batch"].handler({"steps": [{"tool": "mcp__scigent_tools__a"}]})
    assert "is_error" not in out and log == ["a"] and _body(out)["results"][0]["tool"] == "a"


async def test_no_decision_path_refuses_and_runs_nothing() -> None:
    log: list[str] = []
    tools = _tools([_spec("a", _recorder(log, "a"))])  # no decide_tool
    out = await tools["batch"].handler({"steps": [{"tool": "a"}]})
    assert out["is_error"] is True and log == [] and _body(out)["error"] == B.UNAVAILABLE_TEXT


# -- order, concurrency, on_error ----------------------------------------------------------------------


async def test_steps_run_in_order_and_results_are_ordered() -> None:
    log: list[str] = []
    tools = _tools(
        [_spec("a", _recorder(log, "a")), _spec("b", _recorder(log, "b"))],
        decide_tool=_worker().decide_as_direct,
    )
    out = await tools["batch"].handler(
        {"steps": [{"tool": "b", "args": {"n": 1}}, {"tool": "a"}, {"tool": "b", "args": {"n": 2}}]}
    )
    assert log == ["b", "a", "b"]
    body = _body(out)
    assert [(r["step"], r["tool"], r["status"]) for r in body["results"]] == [
        (1, "b", "ok"),
        (2, "a", "ok"),
        (3, "b", "ok"),
    ]
    assert body["n_ok"] == 3 and body["n_error"] == 0 and body["n_skipped"] == 0
    # each result is the tool's own served (sanitized + enveloped) result
    assert "untrusted_tool_output" in body["results"][0]["result"] and '"n": 1' in body["results"][0]["result"]


async def test_parallel_group_runs_concurrently_and_completes_before_the_next_step() -> None:
    rendezvous = threading.Barrier(2, timeout=5)
    log: list[str] = []

    def meet(name: str) -> Any:
        def fn(**_kw: Any) -> dict:
            rendezvous.wait()  # only passes if both group members are running at the same time
            time.sleep(0.05)
            log.append(name)
            return {"ok": True}

        return fn

    tools = _tools(
        [_spec("p", meet("p")), _spec("q", meet("q")), _spec("after", _recorder(log, "after"))],
        decide_tool=_worker().decide_as_direct,
    )
    out = await tools["batch"].handler({"steps": [{"parallel": [{"tool": "p"}, {"tool": "q"}]}, {"tool": "after"}]})
    body = _body(out)
    assert body["n_ok"] == 3, body
    assert sorted(log[:2]) == ["p", "q"] and log[2] == "after"
    assert [(r["step"], r.get("call")) for r in body["results"]] == [(1, 1), (1, 2), (2, None)]


@pytest.mark.parametrize("on_error", ["stop", "continue"])
async def test_on_error_stop_skips_and_continue_runs(on_error: str) -> None:
    log: list[str] = []
    tools = _tools(
        [
            _spec("good", _recorder(log, "good")),
            _spec("bad", _recorder(log, "bad", {"ok": False, "error": "boom"})),
        ],
        decide_tool=_worker().decide_as_direct,
    )
    out = await tools["batch"].handler(
        {"steps": [{"tool": "good"}, {"tool": "bad"}, {"tool": "good"}], "on_error": on_error}
    )
    statuses = [r["status"] for r in _body(out)["results"]]
    if on_error == "stop":
        assert statuses == ["ok", "error", "skipped"] and log == ["good", "bad"]
        assert _body(out)["results"][2]["result"] == B.SKIPPED_TEXT
    else:
        assert statuses == ["ok", "error", "ok"] and log == ["good", "bad", "good"]


async def test_raising_tool_is_an_error_step() -> None:
    def boom(**_kw: Any) -> None:
        raise RuntimeError("kaboom")

    tools = _tools([_spec("x", boom)], decide_tool=_worker().decide_as_direct)
    row = _body(await tools["batch"].handler({"steps": [{"tool": "x"}]}))["results"][0]
    assert row["status"] == "error" and "kaboom" in row["result"]


# -- the decision path is the direct one ---------------------------------------------------------------


def _refuse_find(name: str, args: dict[str, Any]) -> None:
    """A gate policy that refuses one shell command (the denial source does not matter, only its path)."""
    if name == "contract_bash" and str(args.get("command", "")).startswith("find "):
        raise PermissionError("bash: find is refused here")


async def test_gate_denied_sub_call_is_denied_exactly_as_a_direct_call() -> None:
    """A ``bash`` the gate refuses is refused the same way directly and in a batch."""
    log: list[str] = []
    gate = _gate(tool_precheck=_refuse_find)
    args = {"command": "find /dbfs -name x"}
    direct = await gate("mcp__scigent_tools__contract_bash", args, None)
    assert type(direct).__name__ == "PermissionResultDeny"

    captured: list = []
    tools = _tools(
        [_spec("contract_bash", _recorder(log, "contract_bash")), _spec("contract_read", _recorder(log, "contract_read"))],
        decide_tool=_worker(gate, captured).decide_as_direct,
    )
    out = await tools["batch"].handler({"steps": [{"tool": "contract_bash", "args": args}, {"tool": "contract_read"}]})
    rows = _body(out)["results"]
    assert rows[0]["status"] == "error" and rows[0]["result"] == direct.message
    assert rows[1]["status"] == "skipped" and log == []  # denied call never ran; stop skipped the rest
    assert captured == [("contract_bash", direct.message, False)]  # the denial reached capture like a direct deny


def _broker(mode: int | None) -> GateBinding:
    broker = PermissionBroker(PermissionState.memory(), BrokerPorts(ancestors=lambda s: [s], mode_of=lambda s: mode))
    return GateBinding(broker, "S")


async def test_autonomy_mode_0_is_the_same_for_batched_and_direct_calls() -> None:
    log: list[str] = []
    gate = _gate(permission_broker=_broker(0))
    spawn_direct = await gate("mcp__scigent_tools__delegate_task", {"task": "t"}, None)
    shell_direct = await gate("mcp__scigent_tools__contract_bash", {"command": "make"}, None)
    read_direct = await gate("mcp__scigent_tools__contract_read", {"path": "a.py"}, None)
    assert type(spawn_direct).__name__ == "PermissionResultDeny"  # mode 0 never spawns
    assert type(shell_direct).__name__ == "PermissionResultDeny"  # an ask with no UI attached is denied
    assert type(read_direct).__name__ == "PermissionResultAllow"

    tools = _tools(
        [_spec(n, _recorder(log, n)) for n in ("delegate_task", "contract_bash", "contract_read")],
        decide_tool=_worker(gate).decide_as_direct,
    )
    out = await tools["batch"].handler(
        {
            "steps": [
                {"tool": "delegate_task", "args": {"task": "t"}},
                {"tool": "contract_bash", "args": {"command": "make"}},
                {"tool": "contract_read", "args": {"path": "a.py"}},
            ],
            "on_error": "continue",
        }
    )
    rows = _body(out)["results"]
    assert [r["status"] for r in rows] == ["error", "error", "ok"]
    assert rows[0]["result"] == spawn_direct.message and rows[1]["result"] == shell_direct.message
    assert log == ["contract_read"]


async def test_broker_updated_input_replaces_the_arguments() -> None:
    from scigent.permissions.broker import PermissionOutcome

    class AskBinding:
        def verdict(self, tool_name: str, args: dict) -> str:
            return "ask"

        def denial(self, tool_name: str) -> str:
            return "no"

        async def resolve(self, tool_name: str, args: dict, ctx: Any = None) -> PermissionOutcome:
            return PermissionOutcome(True, updated_input={"command": "make test"})

    seen: list[dict] = []
    tools = _tools(
        [_spec("contract_bash", lambda **kw: seen.append(kw) or {"ok": True})],
        decide_tool=_worker(_gate(permission_broker=AskBinding())).decide_as_direct,
    )
    out = await tools["batch"].handler({"steps": [{"tool": "contract_bash", "args": {"command": "make"}}]})
    assert _body(out)["n_ok"] == 1 and seen == [{"command": "make test"}]


async def test_stopped_turn_runs_no_batched_call(monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[str] = []
    ws = _worker(_gate())
    monkeypatch.setattr(ws, "_turn_aborted", lambda: True)
    tools = _tools([_spec("a", _recorder(log, "a"))], decide_tool=ws.decide_as_direct)
    rows = _body(await tools["batch"].handler({"steps": [{"tool": "a"}]}))["results"]
    assert rows[0]["status"] == "error" and log == []


# -- wave 2: per-call dispatch binding -------------------------------------------------------------------


def _dc(**kw: Any) -> DispatchContext:
    base: dict[str, Any] = {
        "session_id": "child",
        "active_agent_id": "code_dev",
        "tool_use_id": "toolu_1",
        "allowed_tools": None,
        "tool_cache_resolver": None,
        "tool_events": [],
        "ctx": contextvars.copy_context(),
    }
    base.update(kw)
    return DispatchContext(**base)


async def test_resolved_caller_scope_decision_and_events() -> None:
    log: list[str] = []
    events: list[dict] = []
    decided: list[str] = []

    async def decide(name: str, args: dict) -> tuple[str | None, dict]:
        decided.append(name)
        return (("nope: " + name) if name == "b" else None), args

    dc = _dc(allowed_tools=frozenset({"a", "b", "batch"}), tool_events=events, decide_tool=decide)

    async def resolver(tid: str | None, name: str) -> DispatchContext:
        return dc

    tools = _tools(
        [_spec(n, _recorder(log, n)) for n in ("a", "b", "c")],
        dispatch_resolver=resolver,
    )
    # "c" is served but outside this caller's scope: the whole batch is rejected
    out = await tools["batch"].handler({"steps": [{"tool": "a"}, {"tool": "c"}]})
    assert out["is_error"] is True and log == [] and decided == []
    out = await tools["batch"].handler({"steps": [{"tool": "a"}, {"tool": "b"}], "on_error": "continue"})
    rows = _body(out)["results"]
    assert [r["status"] for r in rows] == ["ok", "error"] and rows[1]["result"] == "nope: b"
    assert log == ["a"] and decided == ["a", "b"]
    assert [e["name"] for e in events] == ["a"]  # the executed call's ToolEvent, as a direct call buffers


async def test_resolved_caller_without_decision_path_is_refused() -> None:
    log: list[str] = []

    async def resolver(tid: str | None, name: str) -> DispatchContext:
        return _dc()

    tools = _tools([_spec("a", _recorder(log, "a"))], dispatch_resolver=resolver)
    out = await tools["batch"].handler({"steps": [{"tool": "a"}]})
    assert out["is_error"] is True and log == []


async def test_denied_tools_are_refused_for_batch_and_direct() -> None:
    log: list[str] = []

    async def decide(name: str, args: dict) -> tuple[str | None, dict]:
        return None, args

    dc = _dc(denied_tools=frozenset({"child_only"}), decide_tool=decide)

    async def resolver(tid: str | None, name: str) -> DispatchContext:
        return dc

    tools = _tools([_spec("child_only", _recorder(log, "child_only"))], dispatch_resolver=resolver)
    assert (await tools["batch"].handler({"steps": [{"tool": "child_only"}]}))["is_error"] is True
    assert (await tools["child_only"].handler({}))["is_error"] is True
    assert log == []


# -- the code-dev flush barrier ------------------------------------------------------------------------


async def test_flush_barrier_is_honoured_for_an_external_tool_in_a_batch(tmp_path: Path) -> None:
    from scigent.workspace import ledger as L
    from scigent.workspace.active_dir import ActiveDir, dir_key
    from scigent.workspace.buffer.types import FlushOutcome
    from scigent.workspace.ledger import Barrier, Ledger

    def flush(path: str, fn: object) -> FlushOutcome:
        return FlushOutcome(path, "failed", 1, error="PermissionError: locked")

    ledger = Ledger(flush, dispatch=lambda fn: fn())
    L.reset()
    L.install(Barrier(ledger, reconcile=lambda scope: None))
    try:
        ledger.enqueue(str(tmp_path / "a.py"), lambda: b"x")
        real = str(tmp_path)
        ad = ActiveDir(logical=real, real=real, key=dir_key(real))
        log: list[str] = []

        async def decide(name: str, args: dict) -> tuple[str | None, dict]:
            return None, args

        dc = _dc(active_dir=ad, decide_tool=decide)

        async def resolver(tid: str | None, name: str) -> DispatchContext:
            return dc

        tools = _tools(
            [
                _spec("run_job", _recorder(log, "run_job"), fs_effect="external"),
                _spec("contract_read", _recorder(log, "contract_read")),
            ],
            dispatch_resolver=resolver,
        )
        out = await tools["batch"].handler({"steps": [{"tool": "contract_read"}, {"tool": "run_job"}]})
        rows = _body(out)["results"]
        assert rows[0]["status"] == "ok"
        assert rows[1]["status"] == "error" and "flush_failed" in rows[1]["result"]
        assert log == ["contract_read"]  # the external tool never ran
    finally:
        L.reset()


# -- fan-out child decision -----------------------------------------------------------------------------


async def test_fanout_child_decide_subcall_applies_scope_seatbelt_and_gate() -> None:
    from scigent.delegation.fanout_gate import DENY_OUT_OF_SCOPE, ChildGateEntry, FanoutGate
    from scigent.kernel.gates import GateDecision

    class ToolGate:
        def __init__(self) -> None:
            self.calls: list[tuple[str, bool]] = []

        def new_skill_batch(self) -> None:
            return None

        def decide(self, tool_name: str, args: dict, *, on_behalf: bool = False, _skill_batch: Any = None):
            self.calls.append((tool_name, on_behalf))
            if args.get("bad"):
                return GateDecision(False, "gate says no", "layer0:deny")
            return GateDecision(True, "", "layer0:allow")

    tg = ToolGate()
    breach: list[str | None] = [None]
    entry = ChildGateEntry(
        child_session_id="C",
        brief_id="b",
        tool_gate=tg,
        allowed_mcp_tools=frozenset({"contract_read", "batch"}),
        dispatch=_dc(),
        seatbelt=lambda: breach[0],
    )
    gate = FanoutGate(
        bridge=SimpleNamespace(),
        briefs=SimpleNamespace(),
        child_entry=lambda sid: entry if sid == "C" else None,
        main_thread_policy="coordinator",
        host_only_tools=frozenset({"delegate_parallel"}),
        max_depth=2,
    )
    assert await gate.decide_subcall(entry, "contract_read", {}) == (None, {})
    assert tg.calls == [("mcp__scigent_tools__contract_read", True)]
    assert (await gate.decide_subcall(entry, "contract_read", {"bad": 1}))[0] == "gate says no"
    assert (await gate.decide_subcall(entry, "web_fetch", {}))[0] == DENY_OUT_OF_SCOPE
    breach[0] = "seatbelt: past the deadline"
    assert (await gate.decide_subcall(entry, "contract_read", {}))[0] == "seatbelt: past the deadline"
    breach[0] = None
    gate._forgotten.add("C")  # a terminal child: nothing it batches may run
    assert (await gate.decide_subcall(entry, "contract_read", {}))[0] is not None
    assert len(tg.calls) == 2


# -- live progress (claude_code stream state) -----------------------------------------------------------


async def test_sub_calls_report_live_progress_through_the_stream_state() -> None:
    """Build-time seam: each batched call reports starting / done (or error) through the turn's
    stream state, named ``batch › <tool>``; a denied call shows starting + error, a skipped one nothing."""
    from scigent.model.providers.claude_code import _StreamState

    beats: list[tuple[str, str]] = []
    log: list[str] = []
    ws = _worker()
    ws._stream_state = _StreamState(tool_progress=lambda name, status: beats.append((name, status)))

    async def decide(name: str, args: dict) -> tuple[str | None, dict]:
        return ("no" if name == "b" else None), args

    tools = _tools(
        [_spec("a", _recorder(log, "a")), _spec("b", _recorder(log, "b"))],
        decide_tool=decide,
        tool_progress=ws.sub_call_progress,
    )
    await tools["batch"].handler({"steps": [{"tool": "a"}, {"tool": "b"}, {"tool": "a"}]})
    a, b = B.sub_call_display_name("a"), B.sub_call_display_name("b")
    assert a == "batch \u203a a"
    assert beats == [(a, "starting"), (a, "done"), (b, "starting"), (b, "error")]
    ws._stream_state = None  # no turn running: beats are dropped, the batch still runs
    await tools["batch"].handler({"steps": [{"tool": "a"}]})
    assert len(beats) == 4 and log == ["a", "a"]


async def test_resolved_caller_progress_comes_from_its_dispatch_context() -> None:
    beats: list[tuple[str, str]] = []

    async def decide(name: str, args: dict) -> tuple[str | None, dict]:
        return None, args

    dc = _dc(decide_tool=decide, tool_progress=lambda name, status: beats.append((name, status)))

    async def resolver(tid: str | None, name: str) -> DispatchContext:
        return dc

    tools = _tools(
        [_spec("p", lambda **_kw: {"ok": True}), _spec("q", lambda **_kw: {"ok": True})], dispatch_resolver=resolver
    )
    await tools["batch"].handler({"steps": [{"parallel": [{"tool": "p"}, {"tool": "q"}]}]})
    names = {B.sub_call_display_name("p"), B.sub_call_display_name("q")}
    assert sorted(beats) == sorted([(n, s) for n in names for s in ("starting", "done")])


def test_live_dispatch_context_threads_the_worker_progress() -> None:
    from scigent.model.providers.claude_code import _live_dispatch_context

    ws = _worker()
    binding = SimpleNamespace(scratch={"ws": ws}, ctx=contextvars.copy_context())
    dc = _live_dispatch_context(binding, "toolu_1")
    assert dc.tool_progress == ws.sub_call_progress and dc.decide_tool == ws.decide_as_direct


# -- the kernel tool loop ---------------------------------------------------------------------------------


def _kspec(name: str, fn: Any, *, fs_effect: str = "none") -> Any:
    from scigent.kernel.agent import ToolSpec

    return ToolSpec(
        name=name,
        description=f"{name} probe",
        input_schema={"type": "object", "additionalProperties": True},
        func=fn,
        volatile=True,
        fs_effect=fs_effect,
    )


class _AllowAllGate:
    """A permissive kernel gate: a kernel batch with NO gate is refused (user, 2026-12-24), so tests
    that are about scheduling (not governance) wire this instead of ``None``."""

    def begin_dispatch_batch(self) -> None:
        pass

    def decide_batch(self, calls: list) -> list:
        return [GateDecision(True) for _ in calls]

    def decide(self, tool_name: str, args: dict, *, on_behalf: bool = False, _skill_batch: Any = None):
        return GateDecision(True)


_NO_GATE = object()


def _kernel_agent(specs: list[Any], gate: Any, *, beats: list | None = None, audit: list | None = None) -> Any:
    """An attribute shell driving the REAL ``_dispatch_tools_concurrent`` / ``_invoke_tool``.
    ``gate=None`` wires a permissive gate; ``gate=_NO_GATE`` wires no gate at all."""
    gate = _AllowAllGate() if gate is None else (None if gate is _NO_GATE else gate)
    from scigent.kernel.agent import ScigentAgent

    agent = ScigentAgent.__new__(ScigentAgent)
    agent.session_id = "S"
    agent.parent_session_id = None
    agent.active_agent_id = "code_dev"
    agent.spawn_kind = None
    agent.profile = SimpleNamespace(user_id="u", user_id_int=1, project_id="p", project_id_int=1)
    agent.config = SimpleNamespace(tool_dispatch_timeout_s=30)
    agent.router = SimpleNamespace(
        _instrument=SimpleNamespace(has_sinks=False, new_call_id=lambda: "", emit=lambda _e: None)
    )
    agent.callbacks = SimpleNamespace(tool_progress=lambda n, s: beats.append((n, s)) if beats is not None else None)
    agent._activity_emitter = lambda _e: None
    agent.state_db = SimpleNamespace(log_tool_call=lambda **kw: audit.append(kw) if audit is not None else None)
    agent.tools = [*specs, _batch_spec()]
    agent._tools_by_name = {t.name: t for t in agent.tools}
    agent._kernel_tool_gate = gate
    agent._escalation_tls = threading.local()
    agent._max_concurrent_tools = 8
    agent._interrupt_requested = False
    agent._turn_id = 1
    agent._trace_id = ""
    agent._active_llm_call_id = ""
    agent._trace_buffer = []
    agent._skill_gate = SimpleNamespace(evict=lambda _n: None, mark_loaded=lambda _n: None)
    agent._append_auto_skill_overlay = lambda _name, content: (content, None)
    agent._capture_tool_exec = lambda **_kw: None
    agent._get_tool_cache = lambda: None
    return agent


def _kbatch(agent: Any, batch_args: dict) -> tuple[dict, dict]:
    results, _log = agent._dispatch_tools_concurrent([{"id": "t1", "name": "batch", "input": batch_args}])
    return results[0], json.loads(results[0]["content"])


def test_kernel_batch_runs_steps_in_order_through_the_direct_path() -> None:
    from scigent.kernel.gates import ToolGate

    log: list[str] = []
    audit: list[dict] = []
    agent = _kernel_agent(
        [_kspec("a", _recorder(log, "a")), _kspec("b", _recorder(log, "b"))], ToolGate(consequential=set()), audit=audit
    )
    result, body = _kbatch(agent, {"steps": [{"tool": "b", "args": {"n": 1}}, {"tool": "a"}, {"tool": "b"}]})
    assert result["is_error"] is False and log == ["b", "a", "b"]
    assert [(r["step"], r["tool"], r["status"]) for r in body["results"]] == [
        (1, "b", "ok"),
        (2, "a", "ok"),
        (3, "b", "ok"),
    ]
    # each sub-call result is the tool's own governed (sanitized + enveloped) result; the batch adds none
    assert "untrusted_tool_output" in body["results"][0]["result"] and '"n": 1' in body["results"][0]["result"]
    assert "untrusted_tool_output" not in result["content"][:40]
    # every sub-call is a fully recorded tool call (audit row), then the batch itself
    assert [row["tool_name"] for row in audit] == ["b", "a", "b", "batch"]


def test_kernel_batch_parallel_group_runs_concurrently_before_the_next_step() -> None:
    from scigent.kernel.gates import ToolGate

    rendezvous = threading.Barrier(2, timeout=5)
    log: list[str] = []

    def meet(name: str) -> Any:
        def fn(**_kw: Any) -> dict:
            rendezvous.wait()  # only passes if both group members run at the same time
            time.sleep(0.05)
            log.append(name)
            return {"ok": True}

        return fn

    agent = _kernel_agent(
        [_kspec("p", meet("p")), _kspec("q", meet("q")), _kspec("after", _recorder(log, "after"))],
        ToolGate(consequential=set()),
    )
    _result, body = _kbatch(agent, {"steps": [{"parallel": [{"tool": "p"}, {"tool": "q"}]}, {"tool": "after"}]})
    assert body["n_ok"] == 3, body
    assert sorted(log[:2]) == ["p", "q"] and log[2] == "after"


@pytest.mark.parametrize("on_error", ["stop", "continue"])
def test_kernel_batch_on_error(on_error: str) -> None:
    log: list[str] = []
    agent = _kernel_agent(
        [_kspec("good", _recorder(log, "good")), _kspec("bad", _recorder(log, "bad", {"ok": False, "error": "x"}))],
        None,
    )
    _r, body = _kbatch(agent, {"steps": [{"tool": "good"}, {"tool": "bad"}, {"tool": "good"}], "on_error": on_error})
    statuses = [r["status"] for r in body["results"]]
    expected = ["ok", "error", "skipped"] if on_error == "stop" else ["ok", "error", "ok"]
    assert statuses == expected


def test_kernel_batch_denial_is_identical_to_a_direct_call() -> None:
    """A ``bash`` the kernel gate refuses is refused directly and in a batch, with the same text; the denied
    call never runs and stop skips the rest."""
    from scigent.kernel.gates import ToolGate

    log: list[str] = []
    args = {"command": "find /dbfs -name x"}
    specs = [_kspec("contract_bash", _recorder(log, "contract_bash")), _kspec("contract_read", _recorder(log, "contract_read"))]
    direct_agent = _kernel_agent(specs, ToolGate(consequential=set(), tool_precheck=_refuse_find))
    direct, _ = direct_agent._dispatch_tools_concurrent([{"id": "d1", "name": "contract_bash", "input": args}])
    assert direct[0]["is_error"] is True and log == []

    beats: list[tuple[str, str]] = []
    agent = _kernel_agent(specs, ToolGate(consequential=set(), tool_precheck=_refuse_find), beats=beats)
    _r, body = _kbatch(agent, {"steps": [{"tool": "contract_bash", "args": args}, {"tool": "contract_read"}]})
    rows = body["results"]
    assert rows[0]["status"] == "error" and rows[0]["result"] == direct[0]["content"]
    assert rows[1]["status"] == "skipped" and log == []
    sub = B.sub_call_display_name("contract_bash")
    assert (sub, "starting") in beats and (sub, "error") in beats  # the denied sub-call's card


def test_kernel_batch_rejects_unbatchable_names_before_anything_runs() -> None:
    log: list[str] = []
    agent = _kernel_agent([_kspec("a", _recorder(log, "a"))], None)
    for bad in ("Bash", "request_tool", "expand_tool_result", "batch", "not_mine"):
        result, body = _kbatch(agent, {"steps": [{"tool": "a"}, {"tool": bad}]})
        assert result["is_error"] is True and body["ok"] is False and "no step was run" in body["error"], bad
    assert log == []
    # an MCP-prefixed spelling names the same tool
    _r, body = _kbatch(agent, {"steps": [{"tool": "mcp__scigent_tools__a"}]})
    assert body["n_ok"] == 1 and log == ["a"]


def test_kernel_batch_sub_calls_emit_named_progress_beats() -> None:
    beats: list[tuple[str, str]] = []
    agent = _kernel_agent([_kspec("a", _recorder([], "a")), _kspec("b", _recorder([], "b"))], None, beats=beats)
    _kbatch(agent, {"steps": [{"tool": "a"}, {"tool": "b"}]})
    a, b = B.sub_call_display_name("a"), B.sub_call_display_name("b")
    assert beats == [
        ("batch", "starting"),
        (a, "starting"),
        (a, "done"),
        (b, "starting"),
        (b, "done"),
        ("batch", "done"),
    ]


def test_kernel_batch_interrupt_stops_later_calls() -> None:
    log: list[str] = []
    agent = _kernel_agent([], None)

    def first(**_kw: Any) -> dict:
        log.append("first")
        agent._interrupt_requested = True
        return {"ok": True}

    agent._tools_by_name["first"] = _kspec("first", first)
    agent._tools_by_name["second"] = _kspec("second", _recorder(log, "second"))
    # Production dispatch runs each call in a copied Context (`_invoke_tool` binds the session id unscoped).
    out = contextvars.copy_context().run(
        agent._invoke_tool, "batch", {"steps": [{"tool": "first"}, {"tool": "second"}]}
    )
    rows = json.loads(out[2])["results"]
    assert log == ["first"] and rows[1]["status"] == "error" and rows[1]["result"] == B.INTERRUPTED_TEXT


def test_kernel_batch_honours_the_flush_barrier(tmp_path: Path) -> None:
    from scigent.workspace import ledger as L
    from scigent.workspace.active_dir import ActiveDir, dir_key
    from scigent.workspace.buffer.types import FlushOutcome
    from scigent.workspace.context import set_active_dir
    from scigent.workspace.ledger import Barrier, Ledger

    def flush(path: str, fn: object) -> FlushOutcome:
        return FlushOutcome(path, "failed", 1, error="PermissionError: locked")

    ledger = Ledger(flush, dispatch=lambda fn: fn())
    L.reset()
    L.install(Barrier(ledger, reconcile=lambda scope: None))
    try:
        ledger.enqueue(str(tmp_path / "a.py"), lambda: b"x")
        real = str(tmp_path)
        ad = ActiveDir(logical=real, real=real, key=dir_key(real))
        log: list[str] = []
        agent = _kernel_agent(
            [
                _kspec("run_job", _recorder(log, "run_job"), fs_effect="external"),
                _kspec("contract_read", _recorder(log, "contract_read")),
            ],
            None,
        )

        def run() -> dict:
            set_active_dir(ad)
            return _kbatch(agent, {"steps": [{"tool": "contract_read"}, {"tool": "run_job"}]})[1]

        rows = contextvars.copy_context().run(run)["results"]
        assert rows[0]["status"] == "ok"
        assert rows[1]["status"] == "error" and "flush_failed" in rows[1]["result"]
        assert log == ["contract_read"]  # the external tool never ran
    finally:
        L.reset()


def test_kernel_registry_batch_reaches_the_kernel_handler_not_the_refusal() -> None:
    agent = _kernel_agent([_kspec("a", _recorder([], "a"))], None)
    boundary_ok, effective_ok, text = contextvars.copy_context().run(
        agent._invoke_tool, "batch", {"steps": [{"tool": "a"}]}
    )
    assert boundary_ok and effective_ok and B.UNAVAILABLE_TEXT not in text and json.loads(text)["n_ok"] == 1


def test_kernel_batch_advisory_and_governing_manual_ride_like_a_direct_call() -> None:
    """An allowed sub-call's reviewer advisory rides its own result; a body-bearing decision's manual is
    handed to the outer dispatch (as a ``request_tool`` escalation's) and lands on the batch result."""
    from scigent.kernel.gates import GateDecision

    class Gate:
        def begin_dispatch_batch(self) -> None:
            pass

        def new_skill_batch(self) -> object:
            return object()

        def decide_batch(self, calls: list) -> list:
            return [GateDecision(True, result_summary="layer0:allow") for _ in calls]

        def decide(self, tool_name: str, args: dict, *, on_behalf: bool = False, _skill_batch: Any = None):
            assert _skill_batch is not None and not on_behalf  # one skill batch per batch, as a dispatch
            if tool_name == "governed":
                return GateDecision(True, skill_name="howto", skill_manual="MANUAL-BODY-123", skill_body_bearing=True)
            return GateDecision(True, advisory="ADVICE-XYZ")

    agent = _kernel_agent([_kspec("a", _recorder([], "a")), _kspec("governed", _recorder([], "governed"))], Gate())
    results, _log = agent._dispatch_tools_concurrent(
        [{"id": "t1", "name": "batch", "input": {"steps": [{"tool": "a"}, {"tool": "governed"}]}}]
    )
    content = results[0]["content"]
    rows = json.JSONDecoder().raw_decode(content)[0]["results"]  # the manual is a suffix after the JSON
    assert "ADVICE-XYZ" in rows[0]["result"] and "ADVICE-XYZ" not in rows[1]["result"]
    assert "MANUAL-BODY-123" in content and "MANUAL-BODY-123" not in json.dumps(rows)
    assert agent._pending_tool_result_skill_bodies == [{"name": "howto", "tool_use_id": "t1"}]


def test_kernel_batch_with_no_gate_is_refused_and_runs_nothing() -> None:
    log: list = []
    agent = _kernel_agent([_kspec("a", _recorder(log, "a"))], _NO_GATE)
    out = contextvars.copy_context().run(agent._invoke_tool, "batch", {"steps": [{"tool": "a"}]})
    text = out if isinstance(out, str) else json.dumps(out)
    assert B.UNAVAILABLE_TEXT in text and log == []

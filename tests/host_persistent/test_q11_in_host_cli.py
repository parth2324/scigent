"""Q-11 end to end (WAVE2_INTERFACES.md §6): a single background ``delegate_task`` runs as a Claude
Code background subagent inside the HOST's own live process, against the real CLI 2.1.337 and the
mock Messages API (no real model calls; every CLI is killed by the ``manager`` fixture).

Real code under test: the provider's live path with the Q-11 host options (A), ``delegate_task``
through the tool entry → ``route_single_delegate`` → mint → ``InHostDelegates`` (D, B), the host
PreToolUse(Agent) rewrite by ``FanoutGate(main_thread_policy="host")`` (C), the LiveSession agent
router + between-turn reader (A), the bridge's exactly-once finalize → ``CHILD_FINISHED`` (the
host's wake rail) and the ``SessionUpdatesFanoutSink`` → ``updates_hub`` frames (D).
Doubled: Postgres (``spawn_support.FakeDB``), kernel child construction and its definition
compilation (``_fake_parts``), and the host agent definitions (a registered factory).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import threading
import time
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fanout.fanout_support import turn_text, turn_tool_results
from spawn_fanout.spawn_support import Harness
from spawn_fanout.test_spawn_fanout import _fake_parts
from support.host_persistent import HOST_KEY, Spec
from support.mock_messages_api import MockMessagesAPI, MockRequest, Reply, text, tool_result_text, tool_use

import scigent.model.providers.claude_code as cc
from scigent.config import ScigentConfig
from scigent.delegation import fanout
from scigent.delegation.agent_defs import AgentDefinitionSpec, agent_type_name
from scigent.model.providers import worker_process as wp

pytestmark = pytest.mark.cli

WORKER_TYPE = agent_type_name("")  # scigent-delegated_worker (the ad-hoc persona)
SUBTYPE_RE = re.compile(r"(scigent-[a-z0-9_-]+)")
BRIEF_RE = re.compile(r"(BRIEF:[A-Za-z0-9]+)")


class _AllowGate:
    """The child ``ToolGate`` stand-in: its cheap PreToolUse layers allow (and are recorded)."""

    def __init__(self) -> None:
        self.cheap: list[str] = []

    def cheap_decide(self, tool: str, tool_input: dict[str, Any]) -> Any:
        self.cheap.append(tool)
        return types.SimpleNamespace(allow=True, message="")


GATES: list[_AllowGate] = []


def _parts_with_gate(**kw: Any) -> Any:
    definition, dispatch, entry, builtin = _fake_parts(**kw)
    gate = _AllowGate()
    GATES.append(gate)
    return definition, dispatch, dataclasses.replace(entry, tool_gate=gate), builtin


class _Q11:
    """Shared wiring: flags on, FakeDB spawn harness, host definitions, a supervisor on the test's
    manager, a hub subscriber on its own loop, and the CHILD_FINISHED recorder."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, manager: wp.WorkerProcessManager, tmp_path: Path) -> None:
        from scigent.delegation import updates_hub as hub
        from scigent.delegation.child_events import CHILD_FINISHED

        monkeypatch.setenv("SCIGENT_FANOUT_SINGLE", "1")
        monkeypatch.setenv("SCIGENT_PERSISTENT_SESSIONS", "1")
        self.h = Harness(monkeypatch, host=HOST_KEY)
        self.h.db.insert_child(HOST_KEY, "", "")  # the host row (owner lookups); never a delegate CAS target
        self.h.db.rows[HOST_KEY]["spawn_kind"] = "host"
        monkeypatch.setattr(self.h.spawn, "_fanout_child_parts", _parts_with_gate)
        monkeypatch.setattr(
            "scigent.delegation.agent_defs.render_child_runtime_block",
            lambda *, child_session_id, persona, config=None, role="delegate": f"L10 session_id={child_session_id}",
        )
        definition = AgentDefinitionSpec(
            name=WORKER_TYPE,
            description="scigent ad-hoc delegate",
            prompt="WORKERMARK in-host delegated child.",
            tools=("Read",),
            structural_digest="digest-worker",
            extra={"persona": "delegated_worker"},
        )
        monkeypatch.setattr(cc, "_HOST_AGENTS_FACTORY", lambda sid: {WORKER_TYPE: definition})
        monkeypatch.setattr(cc, "_IN_HOST_CACHE", type(cc._IN_HOST_CACHE)())
        timers = fanout.FanoutTimers(dispatch_s=120.0, tick_s=0.2, stop_confirm_s=15.0)
        self.sup = fanout.FanoutSupervisor(
            config=ScigentConfig(), manager=manager, capacity=None, timers=timers, session_kwargs={"store": self.h.db}
        )
        monkeypatch.setattr(fanout, "_SUPERVISOR", self.sup)
        monkeypatch.setattr(fanout, "get_fanout_supervisor", lambda: self.sup)
        manager.add_release_listener(lambda key, reason: fanout.on_host_released(key, reason=reason))

        self.finished: list[Any] = []
        self._topic = CHILD_FINISHED
        CHILD_FINISHED.subscribe(self.finished.append)

        self.hub = hub
        hub.reset_for_tests()
        self.frames: list[dict[str, Any]] = []
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="q11-hub", daemon=True)
        self._thread.start()
        self._drain = asyncio.run_coroutine_threadsafe(self._consume(), self._loop)

        self.release_worker = threading.Event()
        self.data_file = tmp_path / "artifacts" / "data.txt"
        self.data_file.parent.mkdir(exist_ok=True)
        self.data_file.write_text("DATA-SENTINEL-42\n", encoding="utf-8")

    async def _consume(self) -> None:
        q = self.hub.subscribe("local")
        while True:
            self.frames.append(await q.get())

    def close(self) -> None:
        self.release_worker.set()
        self._topic.unsubscribe(self.finished.append)
        self._drain.cancel()
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)
        self.hub.reset_for_tests()
        self.sup.shutdown()

    def delegate_spec(self) -> Spec:
        def delegate_task(args: dict[str, Any]) -> str:
            return json.dumps(self.h.tools.delegate_task(task_brief=str(args.get("task_brief", "")), background=True))

        return Spec(
            name="delegate_task",
            description="delegate a task",
            input_schema={"type": "object", "properties": {"task_brief": {"type": "string"}}},
            func=delegate_task,
        )

    def child_ids(self) -> list[str]:
        return [c.session_id for c in self.h.constructed]

    def cas_winners(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for sid, _status, _reason, won in self.h.db.cas_calls:
            out[sid] = out.get(sid, 0) + int(won)
        return out

    def wait(self, predicate: Any, timeout: float = 90.0, what: str = "condition") -> None:
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out waiting for {what}")
            time.sleep(0.1)


@pytest.fixture
def q11(monkeypatch: pytest.MonkeyPatch, manager: wp.WorkerProcessManager, tmp_path: Path) -> Iterator[_Q11]:
    env = _Q11(monkeypatch, manager, tmp_path)
    try:
        yield env
    finally:
        env.close()


def _script(mock_api: MockMessagesAPI, q: _Q11, *, follow_directive: bool = True) -> None:
    def is_worker(r: MockRequest) -> bool:
        return "WORKERMARK" in r.system_text

    def host(r: MockRequest) -> Reply:
        results = turn_tool_results(r)
        said = turn_text(r)
        if results:
            body = tool_result_text(results[-1])
            if "dispatch_directive" in body:
                if not follow_directive:
                    return text("IGNORED THE DIRECTIVE")
                subtype, tag = SUBTYPE_RE.search(body), BRIEF_RE.search(body)
                assert subtype and tag, body
                return tool_use(
                    ("Agent", {"subagent_type": subtype.group(1), "description": "q11", "prompt": tag.group(1)})
                )
            return text("LAUNCHED")
        if "ECHO-" in said:
            return text("ECHO " + said.strip().splitlines()[-1][:40])
        if "DELEGATE" in said:
            return tool_use(("mcp__scigent_tools__delegate_task", {"task_brief": "CHILD-TASK read data.txt"}))
        return text("WAKE REPLY")  # the CLI's own task-notification turn (S11)

    def worker(r: MockRequest) -> Reply:
        if not turn_tool_results(r):
            return tool_use(("Read", {"file_path": str(q.data_file)}))
        q.release_worker.wait(60)
        found = re.search(r"DATA-SENTINEL-\d+", tool_result_text(turn_tool_results(r)[-1]))
        return text("RESULT " + (found.group(0) if found else "missing"))

    mock_api.on(worker, match=is_worker, label="worker")
    mock_api.on(host, system="HOSTMARK", label="host")


def test_q11_background_child_outlives_the_host_turn_and_finishes_once(
    q11: _Q11, live_send: Any, manager: wp.WorkerProcessManager, mock_api: MockMessagesAPI
) -> None:
    from scigent.delegation.child_events import CHILD_FINISHED

    _script(mock_api, q11)
    spec = q11.delegate_spec()
    r1 = live_send("DELEGATE now", tool_specs=[spec])
    assert r1.text == "LAUNCHED", r1.text
    live = manager.get(HOST_KEY)
    pid = live.pid
    assert WORKER_TYPE in (live.options.agents or {}) and "Agent" in live.options.tools

    # The host turn has ended; the child is still running in the host's own process.
    (child_id,) = q11.child_ids()
    fanout.run_turn_epilogue(HOST_KEY)  # the runner's epilogue: the brief was claimed, so no fallback
    assert q11.h.legacy_launches == []
    ih = q11.sup.in_host(HOST_KEY)
    assert ih is not None and live.agent_router is ih and ih.live_count() == 1
    assert q11.h.db.rows[child_id]["status"] == "active" and not q11.finished
    rt = q11.h.db.runtime(child_id)
    assert rt["mode"] == "in_host" and rt["fanout_id"] == f"host:{HOST_KEY}"
    # The dispatched subagent got the FULL brief (L10 block + brief), never the BRIEF: tag.
    worker_reqs = mock_api.wait_for(lambda log: any(r.label == "worker" for r in log), timeout=60)
    first = next(r for r in worker_reqs if r.label == "worker")
    assert f"L10 session_id={child_id}" in first.all_text and "CHILD-TASK" in first.all_text
    assert "BRIEF:" not in first.all_text

    # Progress between host turns: the Read beat reaches the multiplexed session-updates channel.
    q11.wait(lambda: any(f.get("child_session_id") == child_id for f in q11.frames), what="hub frames")
    assert all(f["type"] == "child_event" and f["host_session_id"] == HOST_KEY for f in q11.frames)
    assert "started" in [s for s in q11.h.db.runtime_history[child_id] if s]
    # The child's call went through ITS gate (router → FanoutGate); a lifecycle frame can reach the hub
    # before the Read's PreToolUse decision, so wait for the decision rather than assume the order.
    q11.wait(lambda: GATES[-1].cheap == ["Read"], timeout=30, what="the child's Read through its gate")

    q11.release_worker.set()
    q11.wait(lambda: q11.finished, what="CHILD_FINISHED")
    CHILD_FINISHED.join(timeout=5)
    q11.wait(lambda: ih.live_count() == 0, what="in-host child terminal")
    time.sleep(1.0)  # any late duplicate terminal would land here

    assert q11.h.db.rows[child_id]["status"] == "completed", q11.h.db.rows[child_id]
    assert q11.cas_winners() == {child_id: 1}  # exactly once
    (event,) = q11.finished  # the host's wake rail: one event
    assert event.child_session_id == child_id and event.parent_session_id == HOST_KEY and event.ok
    # One narrated delivery: the CLI's own task notification already gave the host model the result,
    # so the scigent wake is a status line only (no payload to deliver a second time).
    assert event.result_text == "" and "DATA-SENTINEL-42" not in event.summary
    native = mock_api.wait_for(
        lambda log: any(r.label == "host" and "DATA-SENTINEL-42" in r.all_text for r in log), timeout=30
    )
    assert sum(1 for r in native if r.label == "host" and "DATA-SENTINEL-42" in r.all_text) >= 1
    terminal = [f for f in q11.frames if f["child_session_id"] == child_id][-1]
    assert terminal["event"]["child_session_id"] == child_id

    # The host's next turn answers ITS prompt on the same process (the CLI's wake turn is not ours).
    r2 = live_send("ECHO-after", tool_specs=[spec], resume=r1.raw["session_id"])
    assert r2.text == "ECHO ECHO-after" and manager.get(HOST_KEY).pid == pid
    assert q11.h.legacy_launches == [] and len(q11.finished) == 1


def test_q11_stop_finalizes_the_in_host_child_once(
    q11: _Q11, live_send: Any, manager: wp.WorkerProcessManager, mock_api: MockMessagesAPI
) -> None:
    _script(mock_api, q11)
    r1 = live_send("DELEGATE now", tool_specs=[q11.delegate_spec()])
    assert r1.text == "LAUNCHED", r1.text
    (child_id,) = q11.child_ids()
    # Wait until the worker is parked inside its second request (bound and running).
    mock_api.wait_for(lambda log: sum(r.label == "worker" for r in log) >= 2, timeout=60)
    assert q11.sup.owns_child(child_id)

    assert q11.sup.stop_child(child_id, "fanout_stopped")
    ih = q11.sup.in_host(HOST_KEY)
    q11.wait(lambda: ih.live_count() == 0, what="stopped child terminal")
    q11.wait(lambda: q11.finished, what="CHILD_FINISHED after stop")
    q11.release_worker.set()
    time.sleep(1.5)

    row = q11.h.db.rows[child_id]
    assert row["status"] != "active" and q11.cas_winners() == {child_id: 1}, (row, q11.h.db.cas_calls)
    assert len(q11.finished) == 1 and not q11.finished[0].ok
    assert not q11.sup.owns_child(child_id) and q11.h.legacy_launches == []
    assert manager.get(HOST_KEY).alive()  # stopping a child never touches the host process


def test_q11_host_killed_while_idle_sweeps_its_in_host_child_promptly(
    q11: _Q11, live_send: Any, manager: wp.WorkerProcessManager, mock_api: MockMessagesAPI
) -> None:
    """The host CLI dies BETWEEN turns with a live in-host child: the between-turn reader's lost
    path finalizes the child ``interrupted`` / ``fanout_process_lost`` at once (not after
    ``stall_s``) and releases the host process."""
    import psutil

    _script(mock_api, q11)
    r1 = live_send("DELEGATE now", tool_specs=[q11.delegate_spec()])
    assert r1.text == "LAUNCHED", r1.text
    (child_id,) = q11.child_ids()
    mock_api.wait_for(lambda log: sum(r.label == "worker" for r in log) >= 2, timeout=60)
    live = manager.get(HOST_KEY)
    psutil.Process(live.pid).kill()
    q11.wait(lambda: q11.h.db.rows[child_id]["status"] != "active", timeout=20, what="lost-path sweep")
    q11.release_worker.set()
    row = q11.h.db.rows[child_id]
    assert (row["status"], row["exit_reason"]) == ("interrupted", "fanout_process_lost"), row
    assert q11.cas_winners() == {child_id: 1}
    q11.wait(lambda: not live.connected, timeout=10, what="host torn down")


def test_q11_ignored_directive_falls_back_to_the_legacy_rail_once(
    q11: _Q11, live_send: Any, manager: wp.WorkerProcessManager, mock_api: MockMessagesAPI
) -> None:
    _script(mock_api, q11, follow_directive=False)
    r1 = live_send("DELEGATE now", tool_specs=[q11.delegate_spec()])
    assert r1.text == "IGNORED THE DIRECTIVE"
    (child_id,) = q11.child_ids()
    fanout.run_turn_epilogue(HOST_KEY)
    fanout.run_turn_epilogue(HOST_KEY)  # idempotent
    (launch,) = q11.h.legacy_launches
    assert launch["prebuilt_child"] is q11.h.constructed[0]  # the SAME pre-minted row
    assert q11.h.db.runtime(child_id)["fanout_state"] is None
    assert q11.sup.in_host(HOST_KEY).live_count() == 0
    assert not any(r.label == "worker" for r in mock_api.requests())


def test_flags_off_host_has_no_agents_and_delegates_on_the_legacy_rail(
    monkeypatch: pytest.MonkeyPatch, live_send: Any, manager: wp.WorkerProcessManager, mock_api: MockMessagesAPI
) -> None:
    for name in ("SCIGENT_FANOUT_SINGLE", "SCIGENT_PERSISTENT_SESSIONS"):
        monkeypatch.delenv(name, raising=False)
    h = Harness(monkeypatch, host=HOST_KEY)
    monkeypatch.setattr(h.spawn, "route_single_delegate", lambda **k: pytest.fail("Q-11 routed with flags off"))
    spawned: list[dict[str, Any]] = []
    monkeypatch.setattr(
        h.spawn, "_spawn_background_child", lambda **k: spawned.append(k) or {"ok": True, "status": "running"}
    )
    monkeypatch.setattr(cc, "_HOST_AGENTS_FACTORY", lambda sid: pytest.fail("host agents built with flags off"))
    monkeypatch.setattr(fanout, "_SUPERVISOR", None)

    def delegate_task(args: dict[str, Any]) -> str:
        return json.dumps(h.tools.delegate_task(task_brief=str(args.get("task_brief", "")), background=True))

    spec = Spec(
        name="delegate_task",
        description="delegate a task",
        input_schema={"type": "object", "properties": {"task_brief": {"type": "string"}}},
        func=delegate_task,
    )

    def host(r: MockRequest) -> Reply:
        if turn_tool_results(r):
            return text("LEGACY HANDLE")
        return tool_use(("mcp__scigent_tools__delegate_task", {"task_brief": "x"}))

    mock_api.on(host, system="HOSTMARK")
    r1 = live_send("DELEGATE now", tool_specs=[spec])
    assert r1.text == "LEGACY HANDLE" and len(spawned) == 1
    live = manager.get(HOST_KEY)
    assert not getattr(live.options, "agents", None) and "Agent" not in (live.options.tools or [])
    assert live.agent_router is None and live.host_builtins is None and live.host_denied_mcp is None
    assert fanout.current_fanout_supervisor() is None

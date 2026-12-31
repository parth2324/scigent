"""DV6: the ``bash`` MCP tool (plan 03 3.4/3.6; owner decision Q9).

Most tests drive :func:`contract_bash_async` with a fake backend and a fake runner (no shell, no model). The
barrier tests use the real :class:`~scigent.workspace.ledger.Ledger`/``Barrier``. One end-to-end
test runs a real shell through a real :class:`DaemonRegistry` and is skipped when no shell exists.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import threading
import time
from pathlib import Path

import pytest
from support.workspace_views import fixed_view, stub_authority

from scigent.artifacts import artifacts_dir, scratchpad_dir
from scigent.permissions.state import PermissionState
from scigent.tools.workspace import bash_tool as bt
from scigent.workspace import ledger as led
from scigent.workspace import step_mode
from scigent.workspace.access import AccessResolver
from scigent.workspace.active_dir import make_active_dir
from scigent.workspace.authority import AccessView
from scigent.workspace.context import bind_active_dir
from scigent.workspace.daemons import bash_pool
from scigent.workspace.daemons.bash_shell import ShellResult
from scigent.workspace.daemons.settings import DaemonSettings
from scigent.workspace.daemons.shell_discovery import discover_shell
from scigent.workspace.interfaces import CONTRACT_BASH, BarrierOutcome, DaemonRequest, DaemonResult

SID = "sess_bash1"
SPEC = discover_shell()
needs_shell = pytest.mark.skipif(SPEC is None, reason="no bash shell on this machine")


# ---------------------------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------------------------


class FakeBackend:
    def __init__(self, view: AccessView | None, spill: str | None = None) -> None:
        self.view = view
        self.spill = spill

    def access_view(self, session_id: str) -> AccessView | None:
        return self.view if session_id == SID else None

    def spill_dir(self, session_id: str) -> str | None:
        return self.spill


class FakeRunner:
    def __init__(self, result: ShellResult | DaemonResult | None = None, *, delay: float = 0.0) -> None:
        self.result = result if result is not None else ShellResult("ok", 0, "hi\n", duration_ms=7)
        self.delay = delay
        self.calls: list[tuple[object, DaemonRequest, float]] = []

    async def run(self, active_dir, req: DaemonRequest) -> DaemonResult:
        self.calls.append((active_dir, req, time.monotonic()))
        if self.delay:
            await asyncio.sleep(self.delay)
        if isinstance(self.result, DaemonResult):
            return self.result
        return DaemonResult(ok=True, value=self.result, detail={"queued_ms": 0})


class Recorder:
    def __init__(self) -> None:
        self.after: list[str | None] = []
        self.fences: list[dict] = []

    def after_op(self, scope: str | None) -> None:
        self.after.append(scope)

    def fence_with(self, outcome: BarrierOutcome):
        async def fence(tool_name: str, **kw) -> BarrierOutcome:
            self.fences.append({"tool": tool_name, **kw})
            return outcome

        return fence


OK = BarrierOutcome(waited_ms=0, flushed=0)


@pytest.fixture(autouse=True)
def _clean_seams(monkeypatch: pytest.MonkeyPatch):
    stub_authority(monkeypatch)
    bt.reset()
    led.reset()
    yield
    bt.reset()
    led.reset()


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for sub in ("repo/src/pkg", "other"):
        (tmp_path / sub).mkdir(parents=True)
    return tmp_path


def _L(p: Path) -> str:
    return make_active_dir(str(p)).logical


def _view(root: Path, cur: Path | None = None) -> AccessView:
    return fixed_view(SID, _L(root), cur=_L(cur or root))


def _run(command: str, backend, runner, *, fence=None, rec: Recorder | None = None, **kw) -> str:
    rec = rec or Recorder()
    return asyncio.run(
        bt.contract_bash_async(
            command,
            session_id=SID,
            backend=backend,
            runner=runner,
            fence=fence or rec.fence_with(OK),
            after_external_op=rec.after_op,
            **kw,
        )
    )


# ---------------------------------------------------------------------------------------------
# Manifest and schema
# ---------------------------------------------------------------------------------------------


def test_manifest_loads_and_points_at_the_tool() -> None:
    from scigent.tools.format import ToolManifest
    from scigent.tools.inventory import family_for

    path = Path(bt.__file__).resolve().parents[1] / "_bundled" / "workspace" / "contract_bash.yaml"
    assert b"\r\n" not in path.read_bytes()
    m = ToolManifest.from_yaml_file(path)
    assert m.name == CONTRACT_BASH
    assert m.impl == "scigent.tools.workspace.bash_tool:contract_bash"
    assert m.volatile is True and m.compute_class == "local"
    assert m.model_example_count == 0  # example outputs stay authoring-only
    family_for(m.category)
    module, _, attr = m.impl.partition(":")
    assert getattr(importlib.import_module(module), attr) is bt.contract_bash


def test_input_schema() -> None:
    schema = bt.contract_bash.input_schema
    assert schema["required"] == ["command"]
    assert set(schema["properties"]) == {"command", "timeout_ms", "description", "cwd", "env", "allow_stale"}
    assert schema["properties"]["env"]["type"][0] == "object"


# ---------------------------------------------------------------------------------------------
# Seams and argument checks
# ---------------------------------------------------------------------------------------------


def test_unwired_tool_refuses_without_running() -> None:
    assert bt.is_stubbed()
    out = bt.contract_bash({"command": "echo hi"})
    assert isinstance(out, str) and out.startswith("error: workspace_unavailable")


def test_unknown_session_refuses(tree: Path) -> None:
    runner = FakeRunner()
    out = asyncio.run(bt.contract_bash_async("echo", session_id="other", backend=FakeBackend(_view(tree)), runner=runner))
    assert out.startswith("error: workspace_unavailable") and runner.calls == []


@pytest.mark.parametrize(
    ("command", "kw", "needle"),
    [
        ("", {}, "command is empty"),
        ("   ", {}, "command is empty"),
        ("echo\x00x", {}, "NUL"),
        ("echo", {"env": {"1BAD": "x"}}, "invalid environment variable name"),
        ("echo", {"env": {"__scg_x": "x"}}, "reserved"),
        ("echo", {"env": "A=1"}, "env must be an object"),
        ("echo", {"cwd": "missing_dir"}, "no such directory"),
    ],
)
def test_bad_arguments_never_run(tree: Path, command: str, kw: dict, needle: str) -> None:
    runner, rec = FakeRunner(), Recorder()
    out = _run(command, FakeBackend(_view(tree / "repo")), runner, rec=rec, **kw)
    assert out.startswith("error: invalid_path") and needle in out
    assert runner.calls == [] and rec.after == [] and rec.fences == []


def test_deleted_active_dir(tree: Path) -> None:
    gone = tree / "repo" / "src" / "pkg"
    view = _view(tree / "repo", gone)
    gone.rmdir()
    out = _run("echo", FakeBackend(view), FakeRunner())
    assert out.startswith("error: active_dir_missing")


@pytest.mark.parametrize(("given", "expect_s"), [(None, 120.0), (5, 0.005), (0, 0.001), (10**9, 600.0), (2500, 2.5)])
def test_timeout_is_clamped(tree: Path, given, expect_s: float) -> None:
    runner = FakeRunner()
    kw = {} if given is None else {"timeout_ms": given}
    _run("echo", FakeBackend(_view(tree)), runner, **kw)
    assert runner.calls[0][1].payload.call.timeout_s == pytest.approx(expect_s)


# ---------------------------------------------------------------------------------------------
# Routing, cwd, env, settings
# ---------------------------------------------------------------------------------------------


def test_request_routes_by_active_dir_and_carries_the_call(tree: Path) -> None:
    repo = tree / "repo"
    runner = FakeRunner()
    settings = DaemonSettings(bash_output_chars=1234)
    _run(
        "ls",
        FakeBackend(_view(tree, repo), spill=str(tree / "spill")),
        runner,
        cwd="..",
        env={"A": "1"},
        settings=settings,
    )
    active, req, _ = runner.calls[0]
    assert active.logical == _L(repo)  # routed by the active dir, never the cwd
    assert req.op == bash_pool.BASH_OP and req.caller.session_id == SID
    call = req.payload.call
    assert call.cwd == _L(tree) and call.env == {"A": "1"} and call.output_chars == 1234
    assert call.spill_path and Path(call.spill_path).parent == tree / "spill" and call.spill_path.endswith(".log")
    assert isinstance(req.payload.cancel, threading.Event) and not req.payload.cancel.is_set()


def test_bound_context_var_wins_over_view(tree: Path) -> None:
    runner = FakeRunner()
    with bind_active_dir(make_active_dir(str(tree / "repo" / "src"))):
        _run("ls", FakeBackend(_view(tree / "repo")), runner)
    assert runner.calls[0][1].payload.call.cwd == _L(tree / "repo" / "src")


def test_without_an_active_dir_bash_runs_in_the_scratchpad_with_artifact_dir_set(tree: Path) -> None:
    home = tree / "home"
    pad = scratchpad_dir(home)
    pad.mkdir(parents=True)
    res = AccessResolver(
        PermissionState(None),
        ancestors=lambda _sid: [],
        active_dir_of=lambda _sid: None,
        scratchpad_of=lambda _sid: str(pad),
        artifacts_of=lambda _sid: str(artifacts_dir(home)),
    )
    view = AccessView(SID, res.base_dir(SID), res)
    runner = FakeRunner()
    _run("ls", FakeBackend(view), runner)
    call = runner.calls[0][1].payload.call
    assert call.cwd == _L(pad) and call.env == {"SCRATCHPAD_DIR": str(pad), "ARTIFACT_DIR": str(artifacts_dir(home))}


def test_reconcile_runs_after_the_command(tree: Path) -> None:
    rec = Recorder()
    _run("echo", FakeBackend(_view(tree)), FakeRunner(), rec=rec)
    assert rec.after == [None]  # unknown scope: re-stat every resident file
    assert rec.fences == [{"tool": CONTRACT_BASH, "timeout_s": DaemonSettings().barrier_timeout_s, "session_id": SID}]


def test_devd_failure_is_reported_and_no_reconcile(tree: Path) -> None:
    rec = Recorder()
    out = _run("echo", FakeBackend(_view(tree)), FakeRunner(DaemonResult(ok=False, code="DEVD_UNAVAILABLE")), rec=rec)
    assert out.startswith("error: devd_unavailable") and rec.after == []


def test_cancel_sets_the_job_cancel_and_reconciles(tree: Path) -> None:
    runner, rec = FakeRunner(delay=10), Recorder()

    async def main() -> None:
        task = asyncio.ensure_future(
            bt.contract_bash_async(
                "sleep 99",
                session_id=SID,
                backend=FakeBackend(_view(tree)),
                runner=runner,
                fence=rec.fence_with(OK),
                after_external_op=rec.after_op,
            )
        )
        while not runner.calls:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert runner.calls[0][1].payload.cancel.is_set()
    assert rec.after == [None]


# ---------------------------------------------------------------------------------------------
# Authority
# ---------------------------------------------------------------------------------------------


def test_cwd_outside_scope_asks_and_stub_broker_denies(tree: Path) -> None:
    runner, rec = FakeRunner(), Recorder()
    out = _run("ls", FakeBackend(_view(tree / "repo")), runner, rec=rec, cwd=str(tree / "other"))
    assert out.startswith("error: access_contract_required")
    assert runner.calls == [] and rec.fences == []  # denied before waiting on flushes


def test_cwd_outside_scope_runs_when_user_approves(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub_authority(monkeypatch, allow=True)
    runner = FakeRunner()
    out = _run("ls", FakeBackend(_view(tree / "repo")), runner, cwd="../other")
    assert out.startswith("<exit=0") and runner.calls[0][1].payload.call.cwd == _L(tree / "other")


def test_command_policy_denial(tree: Path) -> None:
    runner = FakeRunner()
    out = _run("rm -rf /", FakeBackend(_view(tree)), runner)
    assert out.startswith("error: command_denied") and runner.calls == []


def test_mode_zero_read_only_runs_mutating_asks(tree: Path, monkeypatch) -> None:
    monkeypatch.setattr(step_mode, "mode_of", lambda sid: 0)
    runner = FakeRunner()
    assert _run("ls -la", FakeBackend(_view(tree)), runner).startswith("<exit=0")
    out = _run("touch x", FakeBackend(_view(tree)), runner)
    assert out.startswith("error: command_denied") and "step-by-step" in out and len(runner.calls) == 1


# ---------------------------------------------------------------------------------------------
# Barrier (owner decision Q9) with the real ledger
# ---------------------------------------------------------------------------------------------


def _failing_ledger() -> led.Ledger:
    from scigent.workspace.buffer.types import FlushOutcome

    return led.Ledger(lambda path, fn: FlushOutcome(path, "failed", 0, error="FLUSH_FAILED: PermissionError"))


def _settle(ledger: led.Ledger) -> None:
    deadline = time.monotonic() + 5
    while ledger.outstanding() and time.monotonic() < deadline:
        time.sleep(0.01)


def test_flush_failed_refuses_with_the_pinned_text(tree: Path) -> None:
    ledger = _failing_ledger()
    path = str(tree / "repo" / "a.py")
    ledger.enqueue(path, None)
    _settle(ledger)
    barrier = led.Barrier(ledger, reconcile=lambda s: None)
    runner, rec = FakeRunner(), Recorder()
    out = _run("pytest -q", FakeBackend(_view(tree)), runner, rec=rec, fence=barrier.fence)
    assert out == (
        f"error: flush_failed \u2014 buffered edits to {path} are NOT on disk (FLUSH_FAILED: PermissionError); "
        "no command was run. Fix the cause (e.g. the file is locked), or pass allow_stale=true to run against "
        "disk as it is."
    )
    assert runner.calls == [] and rec.after == []
    ledger.close()


def test_allow_stale_runs_and_says_so(tree: Path) -> None:
    ledger = _failing_ledger()
    path = str(tree / "repo" / "a.py")
    ledger.enqueue(path, None)
    _settle(ledger)
    barrier = led.Barrier(ledger, reconcile=lambda s: None)
    runner = FakeRunner()
    out = _run("pytest -q", FakeBackend(_view(tree)), runner, fence=barrier.fence, allow_stale=True)
    header = out.splitlines()[0]
    assert header.startswith("<exit=0, ms=7") and f"stale: {path}" in header
    assert len(runner.calls) == 1
    ledger.close()


def test_barrier_timeout_refuses_even_with_allow_stale(tree: Path) -> None:
    timed_out = BarrierOutcome(waited_ms=30000, flushed=0, timed_out=True, pending=("/r/a.py", "/r/b.py"))
    runner, rec = FakeRunner(), Recorder()
    out = _run("pytest", FakeBackend(_view(tree)), runner, rec=rec, fence=rec.fence_with(timed_out), allow_stale=True)
    assert out == (
        "error: barrier_timeout \u2014 waited 30 s for 2 pending flushes (/r/a.py, /r/b.py); no command was run. "
        "Retry, or check the writer status."
    )
    assert runner.calls == []


def test_barrier_timeout_uses_the_configured_budget(tree: Path) -> None:
    timed_out = BarrierOutcome(waited_ms=2000, flushed=0, timed_out=True, pending=("/r/a.py",))
    rec = Recorder()
    out = _run(
        "x",
        FakeBackend(_view(tree)),
        FakeRunner(),
        rec=rec,
        fence=rec.fence_with(timed_out),
        settings=DaemonSettings(barrier_timeout_s=2.0),
    )
    assert "waited 2 s for 1 pending flush (" in out and rec.fences[0]["timeout_s"] == 2.0


def test_command_starts_only_after_pending_flushes_and_header_reports_the_wait(tree: Path) -> None:
    from scigent.workspace.buffer.types import FlushOutcome

    flushed_at: list[float] = []

    def slow_flush(path, fn):
        time.sleep(0.15)
        flushed_at.append(time.monotonic())
        return FlushOutcome(path, "ok", 1)

    ledger = led.Ledger(slow_flush)
    barrier = led.Barrier(ledger, reconcile=lambda s: None)
    ledger.enqueue(str(tree / "a.py"), None)
    ledger.enqueue(str(tree / "b.py"), None)
    runner = FakeRunner()
    out = _run("pytest", FakeBackend(_view(tree)), runner, fence=barrier.fence)
    assert len(flushed_at) == 2 and runner.calls[0][2] >= max(flushed_at)
    header = out.splitlines()[0]
    assert "waited_ms=" in header and header.endswith("(2 flushes)>")
    ledger.close()


def test_installed_barrier_is_the_default_fence(tree: Path) -> None:
    timed_out = BarrierOutcome(waited_ms=1, flushed=0, timed_out=True, pending=("/r/a.py",))

    class FakeBarrier:
        async def fence(self, tool_name, **kw):
            return timed_out

    led.install(FakeBarrier())  # type: ignore[arg-type]
    out = asyncio.run(
        bt.contract_bash_async(
            "x", session_id=SID, backend=FakeBackend(_view(tree)), runner=FakeRunner(), after_external_op=lambda s: None
        )
    )
    assert out.startswith("error: barrier_timeout")


# ---------------------------------------------------------------------------------------------
# Result formatting
# ---------------------------------------------------------------------------------------------


def _fmt(res: ShellResult, **kw) -> str:
    return bt.format_result(res, start_cwd=kw.pop("start_cwd", os.getcwd()), timeout_s=kw.pop("timeout_s", 120.0), **kw)


def test_plain_header() -> None:
    assert _fmt(ShellResult("ok", 3, "boom\n", duration_ms=12)) == "<exit=3, ms=12>\nboom\n"


def test_small_waits_are_invisible_and_large_ones_reported() -> None:
    res = ShellResult("ok", 0, "", duration_ms=1)
    assert _fmt(res, queued_ms=49, barrier=BarrierOutcome(waited_ms=49, flushed=1)).splitlines()[0] == "<exit=0, ms=1>"
    head = _fmt(res, queued_ms=80, barrier=BarrierOutcome(waited_ms=120, flushed=1)).splitlines()[0]
    assert head == "<exit=0, ms=1, queued_ms=80, waited_ms=120 (1 flush)>"


def test_truncated_with_and_without_spill() -> None:
    res = ShellResult("ok", 0, "head...tail", truncated=True, spill_path="/a/b.log", duration_ms=5)
    assert _fmt(res).splitlines()[0] == "<exit=0, ms=5, truncated: full output at /a/b.log>"
    res = ShellResult("ok", 0, "head...tail", truncated=True, duration_ms=5)
    assert _fmt(res).splitlines()[0] == "<exit=0, ms=5, truncated>"


def test_timeout_interrupt_and_respawn_notes() -> None:
    out = _fmt(ShellResult("timeout", 124, "partial", duration_ms=2000), timeout_s=2.0)
    assert out.splitlines()[:2] == [
        "<exit=124, ms=2000>",
        "[timed out after 2 s; the command was killed and the shell restarted]",
    ]
    out = _fmt(ShellResult("interrupted", 130, "", duration_ms=10, detail="respawn failed: nope"))
    assert out.splitlines()[1:3] == [
        "[interrupted; the command was killed and the shell restarted]",
        "[the shell could not be restarted: nope]",
    ]


def test_cwd_reset_note(tmp_path: Path) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    out = _fmt(ShellResult("ok", 0, "", final_cwd=str(sub)), start_cwd=str(tmp_path))
    assert out.splitlines()[1] == f"[cwd was reset to {tmp_path}]"
    assert "cwd was reset" not in _fmt(ShellResult("ok", 0, "", final_cwd=str(tmp_path)), start_cwd=str(tmp_path))


def test_shell_errors() -> None:
    assert _fmt(ShellResult("shell_died", None, "", detail="segv")).startswith("error: shell_died")
    assert "not retried" in _fmt(ShellResult("shell_died", None, ""))
    assert _fmt(ShellResult("unavailable", None, "", detail="no bash")).startswith("error: shell_unavailable")
    assert _fmt(ShellResult("bad_cwd", None, "", detail="gone")).startswith("error: invalid_path")


def test_handler_rejects_bad_payload_and_skips_cancelled_job() -> None:
    from scigent.workspace.interfaces import Owner

    owner = Owner(SID, None, 0.0)
    assert bash_pool.bash_handler(DaemonRequest(owner, bash_pool.BASH_OP, payload="x")).ok is False
    job = bash_pool.BashJob(call=None, cancel=threading.Event(), submitted=time.monotonic())  # type: ignore[arg-type]
    job.cancel.set()
    res = bash_pool.bash_handler(DaemonRequest(owner, bash_pool.BASH_OP, payload=job))
    assert res.ok is False and res.detail["reason"] == "cancelled"


# ---------------------------------------------------------------------------------------------
# End to end: a real shell through a real registry
# ---------------------------------------------------------------------------------------------


@needs_shell
def test_end_to_end_through_the_registry(tree: Path) -> None:
    from scigent.workspace.daemons.registry import DaemonRegistry

    repo = tree / "repo"
    spill = tree / "artifacts" / SID / "bash"
    reg = DaemonRegistry(DaemonSettings(), resources={"bash": bash_pool.bash_resources()}, autotick=False)
    try:
        runner = bt.RegistryRunner(reg)
        backend = FakeBackend(_view(repo), spill=str(spill))
        settings = DaemonSettings(bash_output_chars=1000)

        async def main() -> list[str]:
            kw = {
                "session_id": SID,
                "backend": backend,
                "runner": runner,
                "settings": settings,
                "fence": Recorder().fence_with(OK),
                "after_external_op": lambda s: None,
            }
            return [
                await bt.contract_bash_async("echo hello-$DV6_X; exit 3", env={"DV6_X": "env"}, **kw),
                await bt.contract_bash_async("cd src && pwd >/dev/null", **kw),
                await bt.contract_bash_async("ls", cwd="src", **kw),
                await bt.contract_bash_async("printf 'x%.0s' $(seq 1 5000)", **kw),
            ]

        echo, cd, ls, big = asyncio.run(main())
        assert echo.splitlines()[0].startswith("<exit=3, ms=") and "hello-env" in echo
        assert cd.splitlines()[1] == f"[cwd was reset to {_L(repo)}]"
        assert ls.splitlines()[0].startswith("<exit=0") and "pkg" in ls
        head = big.splitlines()[0]
        assert "truncated: full output at " in head
        log_path = head.split("truncated: full output at ", 1)[1].rstrip(">")
        assert Path(log_path).parent == spill and Path(log_path).read_text(encoding="utf-8") == "x" * 5000
        assert reg.group_for(make_active_dir(str(repo))).workers("bash") >= 1  # pooled, reused shells
    finally:
        reg.close(timeout_s=5)

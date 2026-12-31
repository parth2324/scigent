"""Item I4: the ``fs_effect`` manifest field, its allowlist, and the code-dev flush barrier on both
execution seams (``mcp_server.execute_and_stub`` / the MCP handler, and the kernel's ``_invoke_tool``).

Fake runtime only: a real :class:`~scigent.workspace.ledger.Ledger` whose flushes are run by a
test-controlled dispatcher, installed as the process barrier. No model call, no daemon.
"""

from __future__ import annotations

import contextvars
import inspect
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.code_dev import interfaces as ifc
from scigent.tools import mcp_server as ms
from scigent.tools.dispatch_binding import DispatchContext
from scigent.tools.format import ToolManifest
from scigent.workspace import access
from scigent.workspace import interfaces as workspace_interfaces
from scigent.workspace import ledger as L
from scigent.workspace.active_dir import ActiveDir, dir_key
from scigent.workspace.buffer.types import FlushOutcome
from scigent.workspace.context import active_dir_or_none, bind_active_dir
from scigent.workspace.interfaces import Owner
from scigent.workspace.ledger import Barrier, Ledger

BUNDLED = Path(__file__).resolve().parents[2] / "scigent" / "tools" / "_bundled"

#: Manifests that touch disk outside the code-dev buffer. Grow it only with a review: every entry makes a
#: code-dev session wait for its pending buffered edits before the tool runs (plan 06 3.5).
EXTERNAL_ALLOWLIST: frozenset[str] = frozenset()

#: Impl modules that spawn processes but were reviewed as NOT ``external``, with the reason.
REVIEWED_NOT_EXTERNAL: dict[str, str] = {}

_PROCESS_MARKERS = ("subprocess", "Popen", "os.system")


def _manifests() -> list[ToolManifest]:
    return [ToolManifest.from_yaml_file(p) for p in sorted(BUNDLED.rglob("*.yaml"))]


# -- the manifest field ------------------------------------------------------------------------------


def test_fs_effect_defaults_to_none_and_rejects_unknown_values() -> None:
    base = {"name": "t", "category": "c", "semantic_description": "d", "impl": "m:f"}
    assert ToolManifest(**base).fs_effect == "none"
    for value in ("none", "buffered", "external"):
        assert ToolManifest(**base, fs_effect=value).fs_effect == value
    with pytest.raises(ValueError):
        ToolManifest(**base, fs_effect="disk")


def test_registry_threads_fs_effect_onto_the_tool_spec() -> None:
    from scigent.tools.registry import get_tools_registry

    base = {"name": "probe", "category": "meta", "semantic_description": "d"}
    manifest = ToolManifest(**base, impl="scigent.tools.session_memory:update_memory", fs_effect="external")
    spec = get_tools_registry().to_tool_spec(manifest)
    assert spec.fs_effect == "external"
    assert "fs_effect" not in spec.to_anthropic_tool()  # kernel-side metadata only


# -- the structural allowlist --------------------------------------------------------------------------


def test_external_manifests_are_exactly_the_allowlist() -> None:
    external = {m.name for m in _manifests() if m.fs_effect == "external"}
    assert external == EXTERNAL_ALLOWLIST


def test_process_spawning_impls_declare_external_or_are_reviewed() -> None:
    root = BUNDLED.parents[2]
    missing: list[str] = []
    for m in _manifests():
        module = m.impl.partition(":")[0]
        if module in REVIEWED_NOT_EXTERNAL or module.startswith("scigent.code_dev."):
            continue
        path = root / Path(*module.split("."))
        src_path = path.with_suffix(".py") if path.with_suffix(".py").is_file() else path / "__init__.py"
        if not src_path.is_file():
            continue
        src = src_path.read_text(encoding="utf-8")
        if any(marker in src for marker in _PROCESS_MARKERS) and m.fs_effect != "external":
            missing.append(m.name)
    assert missing == [], f"these tools spawn processes but do not declare fs_effect: external: {missing}"


def test_code_dev_tools_never_declare_external() -> None:
    """Code-dev tools go through the buffer, and ``bash`` fences inside its own impl (with
    ``allow_stale``); declaring ``external`` would fence twice and drop that escape hatch."""
    code_dev = [m for m in _manifests() if m.name in workspace_interfaces.WORKSPACE_TOOLS | ifc.GRAPH_TOOLS]
    wsi = workspace_interfaces
    assert {m.name for m in code_dev} >= {wsi.CONTRACT_BASH, wsi.CONTRACT_EDIT, wsi.CONTRACT_READ}
    assert [m.name for m in code_dev if m.fs_effect == "external"] == []


# -- fake runtime --------------------------------------------------------------------------------------


class _ThreadDispatch:
    """Runs each flush job on its own thread after ``delay_s`` (a slow writer)."""

    def __init__(self, delay_s: float) -> None:
        self.delay_s = delay_s
        self.threads: list[threading.Thread] = []

    def __call__(self, fn: Callable[[], None]) -> None:
        def run() -> None:
            time.sleep(self.delay_s)
            fn()

        t = threading.Thread(target=run, daemon=True)
        self.threads.append(t)
        t.start()


class _Runtime:
    def __init__(self, outcome: str = "ok", delay_s: float = 0.15) -> None:
        self.flushed_at: list[float] = []
        self.reconciled: list[tuple[float, str | None]] = []

        def flush(path: str, fn: object) -> FlushOutcome:
            self.flushed_at.append(time.monotonic())
            if outcome == "ok":
                return FlushOutcome(path, "ok", 1)
            return FlushOutcome(path, "failed", 1, error="PermissionError: locked")

        self.dispatch = _ThreadDispatch(delay_s)
        self.ledger = Ledger(flush, dispatch=self.dispatch)
        self.barrier = Barrier(
            self.ledger,
            reconcile=lambda scope: self.reconciled.append((time.monotonic(), scope)),
        )

    def pending_edit(self, path: str) -> int:
        return self.ledger.enqueue(path, lambda: b"x").seq


@pytest.fixture(autouse=True)
def _clean_slot():
    L.reset()
    yield
    L.reset()


@pytest.fixture
def ad(tmp_path: Path) -> ActiveDir:
    real = str(tmp_path)
    return ActiveDir(logical=real, real=real, key=dir_key(real))


def _install(rt: _Runtime) -> None:
    L.install(rt.barrier)


def _stub(fn: Callable[..., Any], *, fs_effect: str = "external", cache: Any = None, sid: str | None = "S") -> tuple:
    return ms.execute_and_stub(fn, {}, "probe_external", cache, True, session_id=sid, fs_effect=fs_effect)


# -- execute_and_stub barrier branch -----------------------------------------------------------------


def test_external_tool_starts_only_after_pending_flushes(tmp_path: Path, ad: ActiveDir) -> None:
    rt = _Runtime(delay_s=0.15)
    _install(rt)
    seq = rt.pending_edit(str(tmp_path / "a.py"))
    started: list[float] = []

    def tool(**_kw: Any) -> dict[str, Any]:
        started.append(time.monotonic())
        assert rt.ledger.resolved_through() >= seq  # read-your-writes: the edit is on disk
        return {"ok": True}

    with bind_active_dir(ad):
        text, _served, _key, _f, _t, ok = _stub(tool)
    assert ok is True and json.loads(text) == {"ok": True}
    assert rt.flushed_at and started and rt.flushed_at[0] <= started[0]  # flush, then the tool
    assert [scope for _ts, scope in rt.reconciled] == [None]  # buffer re-stats after the external op
    assert rt.reconciled[0][0] >= started[0]


def test_failed_flush_refuses_and_nothing_runs(tmp_path: Path, ad: ActiveDir) -> None:
    rt = _Runtime(outcome="failed", delay_s=0.0)
    _install(rt)
    rt.pending_edit(str(tmp_path / "a.py"))
    ran: list[int] = []
    put: list[Any] = []
    cache = SimpleNamespace(put=lambda *a, **k: put.append(a))
    invoked: list[Any] = []
    with bind_active_dir(ad):
        text, served, key, _f, _t, ok = ms.execute_and_stub(
            lambda **_kw: ran.append(1),
            {},
            "probe_external",
            cache,
            False,
            session_id="S",
            on_invocation=lambda *a: invoked.append(a),
            on_result_capture=lambda *a, **k: invoked.append(a),
            fs_effect="external",
        )
    payload = json.loads(text)
    assert ran == [] and put == [] and invoked == [] and key == "" and ok is False and served == text
    assert payload["ok"] is False and payload["error"].startswith("error: flush_failed")
    assert "the probe_external call was not run" in payload["error"]
    assert "allow_stale" not in payload["error"]  # only bash offers the escape hatch
    assert rt.reconciled == []  # nothing ran, nothing to re-stat


def test_barrier_timeout_refuses(tmp_path: Path, ad: ActiveDir, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace_interfaces, "BARRIER_TIMEOUT_TOOL_S", 0.05)
    rt = _Runtime(delay_s=2.0)
    _install(rt)
    rt.pending_edit(str(tmp_path / "slow.py"))
    ran: list[int] = []
    with bind_active_dir(ad):
        text, *_rest, ok = _stub(lambda **_kw: ran.append(1))
    assert ran == [] and ok is False
    assert json.loads(text)["error"].startswith("error: barrier_timeout")


def _row_active_dir(monkeypatch: pytest.MonkeyPatch, active_dir_of: Any) -> None:
    monkeypatch.setattr(access, "resolver", lambda b=None: SimpleNamespace(active_dir=active_dir_of))


def test_non_code_session_is_never_fenced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _Runtime(delay_s=5.0)
    _install(rt)
    rt.pending_edit(str(tmp_path / "a.py"))
    _row_active_dir(monkeypatch, lambda sid: None)  # no active dir on the row
    t0 = time.monotonic()
    text, *_rest, ok = _stub(lambda **_kw: {"ok": True})
    assert ok is True and time.monotonic() - t0 < 1.0
    assert rt.ledger.outstanding() == 1 and rt.reconciled == []


def test_session_row_active_dir_engages_the_barrier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _Runtime(outcome="failed", delay_s=0.0)
    _install(rt)
    rt.pending_edit(str(tmp_path / "a.py"))
    seen: list[str] = []
    _row_active_dir(monkeypatch, lambda sid: seen.append(sid) or str(tmp_path))
    text, *_rest, ok = _stub(lambda **_kw: {"ok": True}, sid="code-S")
    assert seen == ["code-S"] and ok is False and "flush_failed" in text


@pytest.mark.parametrize("effect", ["none", "buffered"])
def test_other_effects_and_no_barrier_run_unfenced(tmp_path: Path, ad: ActiveDir, effect: str) -> None:
    rt = _Runtime(outcome="failed", delay_s=0.0)
    _install(rt)
    rt.pending_edit(str(tmp_path / "a.py"))
    with bind_active_dir(ad):
        assert _stub(lambda **_kw: {"ok": True}, fs_effect=effect)[-1] is True
    L.reset()  # code-dev never used in this process
    with bind_active_dir(ad):
        assert _stub(lambda **_kw: {"ok": True})[-1] is True


def test_execute_and_stub_signature_is_additive() -> None:
    p = inspect.signature(ms.execute_and_stub).parameters["fs_effect"]
    assert p.default == "none"


def test_runs_from_a_thread_with_a_running_loop(tmp_path: Path, ad: ActiveDir) -> None:
    """An unexpected caller on an event-loop thread still fences (helper thread), never raises."""
    import asyncio

    rt = _Runtime(delay_s=0.05)
    _install(rt)
    rt.pending_edit(str(tmp_path / "a.py"))

    async def main() -> bool:
        with bind_active_dir(ad):
            return _stub(lambda **_kw: {"ok": True})[-1]

    assert asyncio.run(main()) is True
    assert rt.ledger.outstanding() == 0


# -- the MCP handler and the dispatch binding --------------------------------------------------------


def _spec(fn: Any, fs_effect: str = "external") -> SimpleNamespace:
    return SimpleNamespace(
        name="probe_external",
        description="probe",
        input_schema={"type": "object", "properties": {}},
        func=fn,
        max_result_size_chars=None,
        volatile=True,
        fs_effect=fs_effect,
    )


def _dc(sid: str, active_dir: ActiveDir | None) -> DispatchContext:
    return DispatchContext(
        session_id=sid,
        active_agent_id="code_dev",
        tool_use_id=None,
        allowed_tools=None,
        tool_cache_resolver=None,
        tool_events=[],
        ctx=contextvars.copy_context(),
        active_dir=active_dir,
    )


async def test_handler_binds_the_callers_active_dir(ad: ActiveDir) -> None:
    seen: list[ActiveDir | None] = []

    def probe(**_kw: Any) -> dict[str, Any]:
        seen.append(active_dir_or_none())
        return {"ok": True}

    async def resolver(tid: str | None, name: str) -> DispatchContext:
        return _dc("child", ad)

    tool = ms._make_sdk_tool(_spec(probe, "none"), dispatch_resolver=resolver)
    out = await tool.handler({})
    assert "is_error" not in out and seen == [ad]
    assert active_dir_or_none() is None  # never leaks into the server task


async def test_handler_refuses_external_tool_on_failed_flush(tmp_path: Path, ad: ActiveDir) -> None:
    rt = _Runtime(outcome="failed", delay_s=0.0)
    _install(rt)
    rt.pending_edit(str(tmp_path / "a.py"))
    ran: list[int] = []

    async def resolver(tid: str | None, name: str) -> DispatchContext:
        return _dc("child", ad)

    events: list[dict[str, Any]] = []
    tool = ms._make_sdk_tool(_spec(lambda **_kw: ran.append(1)), tool_events=events, dispatch_resolver=resolver)
    out = await tool.handler({})
    assert ran == [] and out["is_error"] is True and "flush_failed" in out["content"][0]["text"]


async def test_handler_without_active_dir_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = _Runtime(outcome="failed", delay_s=0.0)
    _install(rt)
    rt.pending_edit(str(tmp_path / "a.py"))
    _row_active_dir(monkeypatch, lambda sid: None)
    tool = ms._make_sdk_tool(_spec(lambda **_kw: {"ok": True}), authoritative_session_id="plain")
    out = await tool.handler({})
    assert "is_error" not in out


def test_dispatch_context_owner_and_defaults(ad: ActiveDir) -> None:
    dc = _dc("S", None)
    assert dc.active_dir is None and dc.owner == Owner("S", None, 0.0)
    dc2 = DispatchContext(
        session_id="C",
        active_agent_id="code_dev",
        tool_use_id="toolu_1",
        allowed_tools=None,
        tool_cache_resolver=None,
        tool_events=None,
        active_dir=ad,
        subagent_id="agent-7",
        born_at=12.5,
    )
    assert dc2.owner == Owner("C", "agent-7", 12.5) and dc2.active_dir == ad


# -- the kernel seam ---------------------------------------------------------------------------------


def test_kernel_invoke_tool_runs_spec_func_inside_the_barrier() -> None:
    """Provider-agnostic: the kernel-driven tool loop fences ``external`` tools like the MCP seam."""
    from scigent.kernel.agent import ScigentAgent, ToolSpec

    assert ToolSpec.model_fields["fs_effect"].default == "none"
    src = inspect.getsource(ScigentAgent._invoke_tool)
    barrier_at = src.index('external_fs_barrier(name, getattr(spec, "fs_effect", "none"), self.session_id)')
    call_at = src.index("spec.func(**args)")
    assert barrier_at < call_at
    assert src.count("spec.func(") == 2  # the one call site (args / **args forms), inside the barrier

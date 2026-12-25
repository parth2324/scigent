"""K0: the pinned code-dev contracts import cleanly, keep their shapes and are structurally satisfiable."""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import inspect
import os
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest

from scigent.code_dev import interfaces as I
from scigent.code_dev import x4_adapters as X

REPO = Path(__file__).resolve().parents[2]
PKG = REPO / "scigent" / "code_dev"


def test_package_imports_cleanly_in_a_fresh_interpreter() -> None:
    code = (
        "import sys; import scigent.code_dev, scigent.code_dev.interfaces, scigent.code_dev.events, "
        "scigent.code_dev.x4_adapters; "
        "bad = [m for m in ('scigent.kernel', 'scigent.delegation', 'scigent.gateway', 'scigent.state', "
        "'scigent.platforms') if m in sys.modules]; print(bad)"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    out = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, timeout=60, env=env)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]", "code_dev contracts must not pull in core packages"


def test_interfaces_is_stdlib_only() -> None:
    tree = ast.parse((PKG / "interfaces.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module and not node.module.startswith("scigent"), node.module
        elif isinstance(node, ast.Import):
            assert not any(a.name.startswith("scigent") for a in node.names)


def test_init_imports_nothing() -> None:
    tree = ast.parse((PKG / "__init__.py").read_text(encoding="utf-8"))
    assert not [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]


# ---- tool names: match the canonical surface of plan 3.6 -------------------------------------

PLAN_3_6_TOOLS = {
    "change_directory",
    "code_read",
    "code_search",
    "list_dir",
    "code_write_file",
    "code_create",
    "code_open",
    "code_rel",
    "code_find",
    "code_edit",
    "code_replace",
    "code_insert",
    "code_delete",
    "bash",
}


def test_tool_names_match_plan_3_6() -> None:
    assert I.CODE_DEV_TOOLS == PLAN_3_6_TOOLS
    groups = [
        I.WORKSPACE_TOOLS,
        I.FILE_READ_TOOLS,
        I.FILE_WRITE_TOOLS,
        I.GRAPH_READ_TOOLS,
        I.GRAPH_EDIT_TOOLS,
        I.SHELL_TOOLS,
    ]
    assert sum(len(g) for g in groups) == len(PLAN_3_6_TOOLS), "tool groups must partition the surface"
    assert not (I.READ_TOOLS & I.WRITE_TOOLS)
    assert I.GRAPH_READ_TOOLS == {"code_open", "code_rel", "code_find"}
    assert I.GRAPH_EDIT_TOOLS == {"code_edit", "code_replace", "code_insert", "code_delete"}


def test_tool_name_constants_are_all_grouped() -> None:
    upper = {k: v for k, v in vars(I).items() if k.isupper() and isinstance(v, str) and v in PLAN_3_6_TOOLS}
    assert set(upper.values()) == PLAN_3_6_TOOLS


# ---- error codes -------------------------------------------------------------------------------

PLAN_02_3_14_CODES = {
    "SYNTAX",
    "NOT_FOUND",
    "AMBIGUOUS",
    "ANCHOR_CONFLICT",
    "STALE",
    "BUSY",
    "NEEDS_LOCK",
    "RENAMED",
    "LOST_TO_EXTERNAL",
    "FILE_GONE",
    "UNBUFFERABLE",
    "FLUSH_FAILED",
    "TIMEOUT",
}


def test_buffer_error_codes_match_plan_02() -> None:
    assert I.BUFFER_ERROR_CODES == PLAN_02_3_14_CODES


def test_error_codes_are_self_named_and_complete() -> None:
    for code in I.ERROR_CODES:
        assert code.isupper() and getattr(I, code) == code
    for required in (
        "BARRIER_TIMEOUT",
        "SHELL_DIED",
        "ACCESS_CONTRACT_REQUIRED",
        "OUTSIDE_PARENT_SCOPE",
        "STEP_MODE_NO_CHILDREN",
        "PROTECTED_PATH",
        "BROKER_DENIED",
    ):
        assert required in I.ERROR_CODES


# ---- dataclasses -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cls",
    [
        I.ActiveDir,
        I.AccessContract,
        I.Owner,
        I.FlushTicket,
        I.FlushFailure,
        I.BarrierOutcome,
        I.BufferStatus,
        I.ShutdownReport,
        I.DevRequest,
        I.DevResult,
        X.BrokerRequest,
        X.BrokerAnswer,
    ],
)
def test_contract_values_are_frozen(cls: type) -> None:
    params = getattr(cls, "__dataclass_params__")
    assert params.frozen


def test_pinned_field_orders() -> None:
    names = lambda c: [f.name for f in dataclasses.fields(c)]  # noqa: E731
    assert names(I.ActiveDir) == ["logical", "real", "key"]
    assert names(I.Owner) == ["session_id", "agent_id", "born_at"]
    assert names(I.FlushTicket) == ["seq"]
    assert names(I.BufferStatus) == ["root", "pending_regions", "pending_bytes", "failed_regions", "last_flush_ts"]
    assert names(I.BarrierOutcome) == ["waited_ms", "flushed", "failed", "timed_out", "pending"]


def test_dir_key_normalises(tmp_path: Path) -> None:
    sub = tmp_path / "Pkg"
    sub.mkdir()
    k = I.dir_key(sub)
    assert k == os.path.normcase(os.path.realpath(str(sub)))
    assert I.dir_key(str(sub / ".." / "Pkg")) == k
    assert I.dir_key(str(sub) + os.sep) == k
    if os.name == "nt":
        assert I.dir_key(str(sub).upper()) == k
    assert I.dir_key(tmp_path / "missing") == os.path.normcase(os.path.realpath(str(tmp_path / "missing")))


def test_barrier_outcome_ok_and_code() -> None:
    assert I.BarrierOutcome(waited_ms=0, flushed=0).ok
    assert I.BarrierOutcome(waited_ms=0, flushed=0).code is None
    t = I.BarrierOutcome(waited_ms=25000, flushed=1, timed_out=True, pending=("a.py",))
    assert not t.ok and t.code == I.BARRIER_TIMEOUT
    f = I.BarrierOutcome(waited_ms=3, flushed=0, failed=(I.FlushFailure("a.py", 4, I.FLUSH_FAILED),))
    assert not f.ok and f.code == I.FLUSH_FAILED


def test_owner_fair_key() -> None:
    assert I.Owner("s1", None, 1.0).fair_key == "s1/-"
    assert I.Owner("s1", "a7", 1.0).fair_key == "s1/a7"


def test_barrier_timeouts_match_hook_timeout() -> None:
    assert I.BARRIER_TIMEOUT_HOOK_S == 25.0
    assert I.BARRIER_TIMEOUT_TOOL_S == 30.0
    src = (REPO / "scigent" / "delegation" / "fanout_gate.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    consts = [
        n.value.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "PRE_TOOL_USE_HOOK_TIMEOUT_S" for t in n.targets)
        and isinstance(n.value, ast.Constant)
    ]
    assert consts == [I.PRE_TOOL_USE_HOOK_TIMEOUT_S]


def test_null_metrics_sink_conforms() -> None:
    assert isinstance(I.NULL_METRICS, I.RuntimeMetricsSink)
    I.NULL_METRICS.ack("k", "apply", 1.0)
    I.NULL_METRICS.barrier_wait("s", 0.0, True)


# ---- Protocols: fakes satisfy them, signatures pinned (pyright stand-in) ------------------------


class FakeRuntime:
    def attach(self, session_id: str, active_dir: I.ActiveDir) -> I.DirKey:
        return active_dir.key

    def move(self, session_id: str, new_dir: I.ActiveDir) -> I.DirKey:
        return new_dir.key

    def detach(self, session_id: str) -> None:
        return None

    async def barrier(self, session_id: str, *, timeout_s: float) -> I.BarrierOutcome:
        return I.BarrierOutcome(waited_ms=0, flushed=0)

    async def flush_session(self, session_id: str, *, timeout_s: float) -> I.BarrierOutcome:
        return I.BarrierOutcome(waited_ms=0, flushed=0)

    def status(self, session_id: str) -> I.BufferStatus | None:
        return None

    def subscribe(self, cb: I.StatusCallback) -> I.Unsubscribe:
        return lambda: None

    def shutdown(self, *, flush_timeout_s: float) -> I.ShutdownReport:
        return I.ShutdownReport(0, 0, 0)


class FakeLedger:
    def __init__(self) -> None:
        self._seq = 0

    def enqueue(self, path: str, snapshot_fn: I.SnapshotFn) -> I.FlushTicket:
        self._seq += 1
        return I.FlushTicket(self._seq)

    def last_seq(self) -> int:
        return self._seq

    def resolved_through(self) -> int:
        return self._seq

    async def wait_resolved(self, target: int, timeout_s: float) -> I.BarrierOutcome:
        return I.BarrierOutcome(waited_ms=0, flushed=target)


class FakeRegistry:
    def attach(self, active_dir: I.ActiveDir, holder: I.Owner) -> I.DirKey:
        return active_dir.key

    def detach(self, active_dir: I.ActiveDir, holder: I.Owner) -> None:
        return None

    async def submit(self, kind: I.DaemonKind, active_dir: I.ActiveDir, req: I.DevRequest) -> I.DevResult:
        return I.DevResult(ok=True, value=req.op)

    def group_for(self, active_dir: I.ActiveDir) -> I.DaemonGroupView | None:
        return None

    def gauges(self) -> dict[str, object]:
        return {}

    def register_handler(self, kind: I.DaemonKind, op: str, fn: I.DevHandler) -> None:
        return None


class FakeBarrier:
    async def fence(self, tool_name: str, *, timeout_s: float) -> I.BarrierOutcome:
        return I.BarrierOutcome(waited_ms=0, flushed=0)

    async def pre_tool_use_fence(self, hook_input):  # type: ignore[no-untyped-def]
        return None

    def after_external_op(self, scope_hint: str | None) -> None:
        return None

    def pause_flush(self, scope: I.DirKey):  # type: ignore[no-untyped-def]
        return nullcontext()


PAIRS = [
    (I.CodeDevRuntime, FakeRuntime),
    (I.FlushLedger, FakeLedger),
    (I.DaemonRegistry, FakeRegistry),
    (I.BarrierPort, FakeBarrier),
    (I.RuntimeMetricsSink, I.NullMetricsSink),
]


def _members(proto: type) -> list[str]:
    return [n for n, v in vars(proto).items() if not n.startswith("_") and (callable(v) or isinstance(v, property))]


@pytest.mark.parametrize(("proto", "impl"), PAIRS)
def test_fakes_satisfy_protocols(proto: type, impl: type) -> None:
    obj = impl()
    assert isinstance(obj, proto)
    for name in _members(proto):
        want = inspect.signature(getattr(proto, name))
        got = inspect.signature(getattr(impl, name))
        assert list(want.parameters) == list(got.parameters), f"{proto.__name__}.{name}"
        for p_want, p_got in zip(want.parameters.values(), got.parameters.values()):
            assert p_want.kind == p_got.kind, f"{proto.__name__}.{name}({p_want.name})"
        assert inspect.iscoroutinefunction(getattr(proto, name)) == inspect.iscoroutinefunction(getattr(impl, name))


def test_runtime_protocol_member_set() -> None:
    assert set(_members(I.CodeDevRuntime)) == {
        "attach",
        "move",
        "detach",
        "barrier",
        "flush_session",
        "status",
        "subscribe",
        "shutdown",
    }
    assert set(_members(I.DaemonRegistry)) == {
        "attach",
        "detach",
        "submit",
        "group_for",
        "gauges",
        "register_handler",
    }
    assert set(_members(I.FlushLedger)) == {"enqueue", "last_seq", "resolved_through", "wait_resolved"}


def test_async_fakes_run() -> None:
    async def go() -> None:
        ad = I.ActiveDir("/r", "/r", "/r")
        assert (await FakeRuntime().barrier("s", timeout_s=1.0)).ok
        res = await FakeRegistry().submit("reader", ad, I.DevRequest(caller=I.Owner("s", None, 0.0), op="read"))
        assert res.ok and res.value == "read"

    asyncio.run(go())


# ---- x4 adapters: stubs deny / None / no contracts; install/reset ---------------------------


@pytest.fixture(autouse=True)
def _reset_adapters():
    X.reset()
    yield
    X.reset()


def _req(cat: str = "write_outside") -> X.BrokerRequest:
    return X.BrokerRequest(session_id="s1", category=cat, tool_name="code_write_file", path="/x")  # type: ignore[arg-type]


def test_stub_broker_denies() -> None:
    ans = asyncio.run(X.broker_ask(_req()))
    assert not ans.allowed and ans.code == I.BROKER_DENIED and ans.reason


def test_stub_mode_and_contracts() -> None:
    assert X.get_mode("s1") is None
    assert X.get_access_contracts("s1") == ()
    assert X.is_stubbed() == {"broker": True, "mode": True, "contracts": True}


def test_install_and_reset() -> None:
    async def allow(req: X.BrokerRequest) -> X.BrokerAnswer:
        return X.BrokerAnswer(allowed=True)

    c = I.AccessContract(logical="/data", key=I.dir_key("/data"), write=False, granted_at=1.0)
    X.install(broker=allow, mode=lambda sid: 0, contracts=lambda sid: (c,))
    assert asyncio.run(X.broker_ask(_req())).allowed
    assert X.get_mode("s1") == 0
    assert X.get_access_contracts("s1") == (c,)
    assert X.is_stubbed() == {"broker": False, "mode": False, "contracts": False}
    X.reset()
    assert X.get_mode("s1") is None


def test_adapters_fail_closed() -> None:
    async def boom(req: X.BrokerRequest) -> X.BrokerAnswer:
        raise RuntimeError("down")

    async def junk(req: X.BrokerRequest):  # type: ignore[no-untyped-def]
        return True

    def raise_(sid: str):  # type: ignore[no-untyped-def]
        raise RuntimeError("down")

    X.install(broker=boom, mode=raise_, contracts=raise_)
    ans = asyncio.run(X.broker_ask(_req()))
    assert not ans.allowed and ans.code == I.BROKER_DENIED
    assert X.get_mode("s1") is None
    assert X.get_access_contracts("s1") == ()
    X.install(broker=junk)
    assert not asyncio.run(X.broker_ask(_req())).allowed


@pytest.mark.parametrize("bad", [-1, 4, True, "1", 2.0])
def test_mode_out_of_range_reads_none(bad: object) -> None:
    X.install(mode=lambda sid: bad)  # type: ignore[arg-type,return-value]
    assert X.get_mode("s1") is None


def test_broker_categories() -> None:
    assert set(X.BROKER_CATEGORIES) == {"spawn", "write_outside", "access_outside", "shell", "code_read", "code_write"}

"""The pinned workspace contracts keep their shapes and are structurally satisfiable."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
from contextlib import nullcontext
from pathlib import Path

import pytest

from scigent.workspace import errors as E
from scigent.workspace import interfaces as I
from scigent.workspace.active_dir import ActiveDir, DirKey
from scigent.workspace.interfaces import Owner

REPO = Path(__file__).resolve().parents[2]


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
    assert E.BUFFER_ERROR_CODES == PLAN_02_3_14_CODES


# ---- dataclasses -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cls",
    [
        I.FlushTicket,
        I.FlushFailure,
        I.BarrierOutcome,
        I.BufferStatus,
        I.ShutdownReport,
        I.DaemonRequest,
        I.DaemonResult,
    ],
)
def test_contract_values_are_frozen(cls: type) -> None:
    params = getattr(cls, "__dataclass_params__")
    assert params.frozen


def test_pinned_field_orders() -> None:
    names = lambda c: [f.name for f in dataclasses.fields(c)]  # noqa: E731
    assert names(I.FlushTicket) == ["seq"]
    assert names(I.BufferStatus) == ["root", "pending_regions", "pending_bytes", "failed_regions", "last_flush_ts"]
    assert names(I.BarrierOutcome) == ["waited_ms", "flushed", "failed", "timed_out", "pending"]


def test_barrier_outcome_ok_and_code() -> None:
    assert I.BarrierOutcome(waited_ms=0, flushed=0).ok
    assert I.BarrierOutcome(waited_ms=0, flushed=0).code is None
    t = I.BarrierOutcome(waited_ms=25000, flushed=1, timed_out=True, pending=("a.py",))
    assert not t.ok and t.code == E.BARRIER_TIMEOUT
    f = I.BarrierOutcome(waited_ms=3, flushed=0, failed=(I.FlushFailure("a.py", 4, E.FLUSH_FAILED),))
    assert not f.ok and f.code == E.FLUSH_FAILED


def test_barrier_tool_timeout() -> None:
    assert I.BARRIER_TIMEOUT_TOOL_S == 30.0


def test_null_metrics_sink_conforms() -> None:
    assert isinstance(I.NULL_METRICS, I.RuntimeMetricsSink)
    I.NULL_METRICS.ack("k", "apply", 1.0)
    I.NULL_METRICS.barrier_wait("s", 0.0, True)


# ---- Protocols: fakes satisfy them, signatures pinned (pyright stand-in) ------------------------


class FakeRuntime:
    def attach(self, session_id: str, active_dir: ActiveDir) -> DirKey:
        return active_dir.key

    def move(self, session_id: str, new_dir: ActiveDir) -> DirKey:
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
    def attach(self, active_dir: ActiveDir, holder: Owner) -> DirKey:
        return active_dir.key

    def detach(self, active_dir: ActiveDir, holder: Owner) -> None:
        return None

    async def submit(self, kind: I.DaemonKind, active_dir: ActiveDir, req: I.DaemonRequest) -> I.DaemonResult:
        return I.DaemonResult(ok=True, value=req.op)

    def group_for(self, active_dir: ActiveDir) -> I.DaemonGroupView | None:
        return None

    def gauges(self) -> dict[str, object]:
        return {}

    def register_handler(self, kind: I.DaemonKind, op: str, fn: I.DaemonHandler) -> None:
        return None


class FakeBarrier:
    async def fence(self, tool_name: str, *, timeout_s: float) -> I.BarrierOutcome:
        return I.BarrierOutcome(waited_ms=0, flushed=0)

    def after_external_op(self, scope_hint: str | None) -> None:
        return None

    def pause_flush(self, scope: DirKey):  # type: ignore[no-untyped-def]
        return nullcontext()


PAIRS = [
    (I.WorkspaceRuntime, FakeRuntime),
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
    assert set(_members(I.WorkspaceRuntime)) == {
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
        ad = ActiveDir("/r", "/r", "/r")
        assert (await FakeRuntime().barrier("s", timeout_s=1.0)).ok
        res = await FakeRegistry().submit("reader", ad, I.DaemonRequest(caller=Owner("s", None, 0.0), op="read"))
        assert res.ok and res.value == "read"

    asyncio.run(go())

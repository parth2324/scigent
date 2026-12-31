"""WorkspaceBackend seams: the per-write flush ack (Q7), the turn-end lease release (Q6) and write-through."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from scigent.workspace import backend as backend_mod
from scigent.workspace import changes, integration
from scigent.workspace.backend import WorkspaceBackend
from scigent.workspace.buffer.registry import Registry
from scigent.workspace.buffer.types import BufferLimits, Edit, FlushOutcome, TextAnchor, region_id
from scigent.workspace.interfaces import Owner

SID = "s-old"
OTHER = "s-young"
OLD = Owner(SID, None, 1.0)
YOUNG = Owner(OTHER, None, 2.0)


@pytest.fixture
def reg() -> Registry:
    r = Registry(BufferLimits(lock_wait_s=0.1, flush_retry_s=3600))
    yield r
    r.close(drain_s=2.0)


@pytest.fixture
def backend(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> WorkspaceBackend:
    owners = {SID: OLD, OTHER: YOUNG}
    rt = SimpleNamespace(
        buffer_registry=reg,
        owner_of=owners.get,
        attached=lambda sid: object(),  # already attached: no integration call
    )
    monkeypatch.setattr(WorkspaceBackend, "_runtime", staticmethod(lambda: rt))
    return WorkspaceBackend()


def _wait(pred, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.005)
    return pred()


def _py(tmp_path: Path, name: str) -> str:
    p = tmp_path / name
    p.write_bytes(b"def f():\n    return 1\n")
    return str(p)


def test_write_ack_ignores_another_files_sticky_failure(
    reg: Registry, backend: WorkspaceBackend, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review #9: x.py's flush fails (locked) and stays a sticky failure; a later write to y.py
    # that does reach disk must be acked as flushed, not "NOT yet on disk".
    x, y = _py(tmp_path, "x.py"), _py(tmp_path, "y.py")
    real = reg.flush_side.flush_file

    def flaky(path: str) -> FlushOutcome:
        if path == x:
            return FlushOutcome(path, "failed", 0, error="PermissionError: locked")
        return real(path)

    monkeypatch.setattr(reg.flush_side, "flush_file", flaky)
    rx = reg.apply(Edit(region_id(x, "f"), TextAnchor("return 1"), "return 2"), OLD)
    assert _wait(lambda: bool(reg.ledger.failures()))
    ry = reg.apply(Edit(region_id(y, "f"), TextAnchor("return 1"), "return 3"), OLD)
    ack_y = asyncio.run(backend.await_flush(ry.flush_ticket, timeout_s=5))
    assert ack_y.ok and ack_y.failed == ()
    assert b"return 3" in Path(y).read_bytes()
    ack_x = asyncio.run(backend.await_flush(rx.flush_ticket, timeout_s=5))
    assert not ack_x.ok and ack_x.failed[0].path == x  # its own failure is still reported


def test_end_turn_releases_the_sessions_sticky_leases(
    reg: Registry, backend: WorkspaceBackend, tmp_path: Path
) -> None:
    py = _py(tmp_path, "m.py")
    rid = region_id(py, "f")
    reg.open(py)
    assert reg.hold([rid], OLD).ok
    assert not reg.hold([rid], YOUNG).ok  # younger: refused at once while OLD holds it
    backend.end_turn(SID)
    assert reg.hold([rid], YOUNG).ok


def test_lifecycle_end_turn_reaches_the_installed_backend(
    reg: Registry, backend: WorkspaceBackend, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    py = _py(tmp_path, "m.py")
    rid = region_id(py, "f")
    reg.open(py)
    integration.end_turn(SID)  # nothing installed: a no-op, never raises
    monkeypatch.setattr(backend_mod, "_installed", backend)
    assert reg.hold([rid], OLD).ok
    integration.end_turn(SID)
    assert reg.hold([rid], YOUNG).ok


def test_a_new_turn_drops_the_previous_turns_leases(
    reg: Registry, backend: WorkspaceBackend, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A turn end nobody reported is observed at the session's next tool call.
    turn = {"id": "t1"}
    monkeypatch.setattr(backend_mod, "_turn_id", lambda sid: turn["id"])
    py = _py(tmp_path, "m.py")
    rid = region_id(py, "f")
    reg.open(py)
    assert backend.owner(SID) == OLD
    assert reg.hold([rid], OLD).ok
    assert backend.owner(SID) == OLD  # same turn: the lease stays
    assert not reg.hold([rid], YOUNG).ok
    turn["id"] = "t2"
    backend.owner(SID)  # first call of the next turn
    assert reg.hold([rid], YOUNG).ok


def test_end_turn_never_raises_without_a_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> object:
        raise RuntimeError("no runtime")

    monkeypatch.setattr(WorkspaceBackend, "_runtime", staticmethod(boom))
    WorkspaceBackend().end_turn(SID)  # no runtime, no fallback owner: a quiet no-op


def test_write_through_publishes_the_written_file(
    reg: Registry, backend: WorkspaceBackend, tmp_path: Path
) -> None:
    seen: list[changes.FileChange] = []
    unsubscribe = changes.subscribe(seen.append)
    try:
        target = str(tmp_path / "data.bin")
        out = asyncio.run(backend.write_through(target, b"\x00\x01"))
    finally:
        unsubscribe()
    assert out.status == "ok" and Path(target).read_bytes() == b"\x00\x01"
    assert seen == [changes.FileChange("written", target)]

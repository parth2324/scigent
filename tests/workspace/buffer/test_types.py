"""BUF0: pinned buffer types and error codes match plan 02 section 3.14 with the plan 3.0 id grammar."""

from __future__ import annotations

import dataclasses
import typing
from contextlib import nullcontext

import pytest

from scigent.workspace import errors
from scigent.workspace import interfaces as ifc
from scigent.workspace.buffer import types as t
from scigent.workspace.interfaces import Owner

POSIX = "/repo/pkg/mod.py"
WIN = "C:\\Repo\\pkg\\mod.py"

# --------------------------------------------------------------------------------------------
# Id grammar (plan 3.0: `::` separator, reserved @global / @shell, `#k` for k >= 2)
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "segments, expected",
    [
        (("@global",), "/repo/pkg/mod.py::@global"),
        (("f",), "/repo/pkg/mod.py::f"),
        (("C",), "/repo/pkg/mod.py::C"),
        (("C", "@shell"), "/repo/pkg/mod.py::C::@shell"),
        (("C", "m"), "/repo/pkg/mod.py::C::m"),
        (("C", "prop#2"), "/repo/pkg/mod.py::C::prop#2"),
        (("C", "Inner", "m"), "/repo/pkg/mod.py::C::Inner::m"),
        (("C", "Inner", "@shell"), "/repo/pkg/mod.py::C::Inner::@shell"),
        (("f#3",), "/repo/pkg/mod.py::f#3"),
    ],
)
def test_region_id_round_trip(segments, expected):
    rid = t.region_id(POSIX, *segments)
    assert rid == expected
    parts = t.parse_region_id(rid)
    assert parts.render() == rid
    assert t.format_region_id(parts) == rid
    assert t.is_region_id(rid)


def test_windows_path_uses_forward_slashes():
    rid = t.region_id(WIN, "C", "m")
    assert rid == "C:/Repo/pkg/mod.py::C::m"
    parts = t.parse_region_id(rid)
    assert parts.path == "C:/Repo/pkg/mod.py"
    assert [s.name for s in parts.segments] == ["C", "m"]
    # Backslash input parses to the same id.
    assert t.parse_region_id(WIN + "::C::m").render() == rid


def test_parts_properties():
    g = t.parse_region_id(t.region_id(POSIX, "@global"))
    assert g.is_global and not g.is_shell and g.container is None and g.qualname == ""
    sh = t.parse_region_id(t.region_id(POSIX, "C", "Inner", "@shell"))
    assert sh.is_shell and sh.qualname == "C.Inner"
    assert sh.container.render() == t.region_id(POSIX, "C", "Inner")
    m = t.parse_region_id(t.region_id(POSIX, "C", "prop#2"))
    assert m.segments[-1] == t.Segment("prop", 2)
    assert m.qualname == "C.prop"
    assert m.container.render() == t.region_id(POSIX, "C")
    assert t.parse_region_id(t.region_id(POSIX, "f")).container is None


@pytest.mark.parametrize(
    "bad",
    [
        "/repo/mod.py",  # no separator
        "rel/mod.py::f",  # not absolute
        "/repo/mod.py::",  # empty segment
        "/repo/mod.py::C::::m",  # empty middle segment
        "/repo/mod.py::f#1",  # first occurrence has no suffix
        "/repo/mod.py::f#0",
        "/repo/mod.py::f#02",
        "/repo/mod.py::f#x",
        "/repo/mod.py::f#",
        "/repo/mod.py::@shell",  # shell needs a class
        "/repo/mod.py::C::@shell::m",  # shell must be last
        "/repo/mod.py::@global::f",  # global must be alone
        "/repo/mod.py::C::@global",
        "/repo/mod.py::@other",  # unknown reserved segment
        "/repo/mod.py::@global#2",
        "/repo/mod.py:: f",  # padded name
        "/repo/mod.py::<GLOBAL>",  # plan 02's pre-reconciliation spelling is not accepted
        "/repo/mod.py::a/b",  # no path characters in names
        "/repo/mod.py::a:b",
        "/repo/mod.py::C:::m",
    ],
)
def test_parse_rejects(bad):
    assert not t.is_region_id(bad)
    with pytest.raises(ValueError):
        t.parse_region_id(bad)


def test_region_id_builder_rejects_bad_structure():
    with pytest.raises(ValueError):
        t.region_id(POSIX)
    with pytest.raises(ValueError):
        t.region_id("relative.py", "f")
    with pytest.raises(ValueError):
        t.region_id(POSIX, "@shell")
    with pytest.raises(ValueError):
        t.Segment("@global", 2)


# --------------------------------------------------------------------------------------------
# Error codes (02 3.14), single authored home in interfaces (K0)
# --------------------------------------------------------------------------------------------

PLAN_CODES = {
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


def test_error_codes_match_plan_and_workspace_errors():
    codes = {c.value for c in t.BufferErrorCode} - {"OK"}
    assert codes == PLAN_CODES
    assert codes == set(errors.BUFFER_ERROR_CODES)
    for c in t.BufferErrorCode:
        assert c.name == c.value
        if c is not t.BufferErrorCode.OK:
            assert getattr(errors, c.name) == c.value
    assert set(t.REQUIRED_DETAIL) == set(t.BufferErrorCode)


def test_write_result_detail_contract():
    ok = t.WriteResult(ok=True, code=t.BufferErrorCode.OK, file_version=3)
    assert ok.flush_ticket is None and ok.changed == ()
    busy = t.WriteResult.fail("BUSY", holders=(), held_since=1.0, idle_for=0.5)
    assert not busy.ok and busy.code is t.BufferErrorCode.BUSY
    with pytest.raises(ValueError):
        t.WriteResult.fail("BUSY", holders=())  # missing held_since / idle_for
    with pytest.raises(ValueError):
        t.WriteResult.fail("OK")
    with pytest.raises(ValueError):
        t.WriteResult(ok=True, code=t.BufferErrorCode.STALE, detail={"current_text": ""})
    with pytest.raises(ValueError):
        t.WriteResult.fail("NOPE")
    ticketed = t.WriteResult(ok=True, code=t.BufferErrorCode.OK, flush_ticket=ifc.FlushTicket(seq=7))
    assert ticketed.flush_ticket.seq == 7


def test_ref_error_carries_code():
    err = t.BufferRefError("RENAMED", "gone", new_id=t.region_id(POSIX, "g"))
    assert isinstance(err, LookupError)
    assert err.code is t.BufferErrorCode.RENAMED and err.detail["new_id"].endswith("::g")
    with pytest.raises(ValueError):
        t.BufferRefError("RENAMED")


# --------------------------------------------------------------------------------------------
# Locks, limits, anchors, ops
# --------------------------------------------------------------------------------------------


def test_lock_matrix_matches_plan():
    expected = {
        ("IS", "IS"): True, ("IS", "IX"): True, ("IS", "S"): True, ("IS", "X"): False,
        ("IX", "IS"): True, ("IX", "IX"): True, ("IX", "S"): False, ("IX", "X"): False,
        ("S", "IS"): True, ("S", "IX"): False, ("S", "S"): True, ("S", "X"): False,
        ("X", "IS"): False, ("X", "IX"): False, ("X", "S"): False, ("X", "X"): False,
    }  # fmt: skip
    for (held, req), ok in expected.items():
        assert t.compatible(held, req) is ok, (held, req)
        assert t.compatible(req, held) is ok  # the matrix is symmetric
    assert set(typing.get_args(t.LeaseMode)) == set(t.LOCK_COMPAT)


def test_limits_defaults():
    lim = t.BufferLimits()
    assert lim.idle_release_s == 20.0  # owner decision Q6
    assert lim.lock_wait_s == 15.0
    assert lim.edit_log_ring == 256 and lim.max_file_bytes == 4 * 1024 * 1024
    assert lim.max_file_lines == 50_000 and lim.fsync is False


def test_anchor_validation():
    t.TextAnchor("x = 1")
    t.TextAnchor("x", occurrence=2)
    with pytest.raises(ValueError):
        t.TextAnchor("")
    with pytest.raises(ValueError):
        t.TextAnchor("x", occurrence=0)
    t.LineAnchor((2, 2), at_version=1)
    for bad in [(0, 1), (3, 2)]:
        with pytest.raises(ValueError):
            t.LineAnchor(bad, at_version=1)
        with pytest.raises(ValueError):
            t.FileLineAnchor(POSIX, bad, file_version=1)


def test_position_parse_render():
    ref = t.region_id(POSIX, "C", "m")
    for raw in ["start", "end", f"before:{ref}", f"after:{ref}"]:
        assert t.Position.parse(raw).render() == raw
    assert t.Position.parse(f"after:{ref}").ref == ref
    for bad in ["middle", "before:", "after", "start:x"]:
        with pytest.raises(ValueError):
            t.Position.parse(bad)
    with pytest.raises(ValueError):
        t.Position("before")
    with pytest.raises(ValueError):
        t.Position("start", ref)


def test_write_ops_cover_plan_table():
    ops = typing.get_args(t.WriteOp)
    names = {op.__name__ for op in ops}
    assert names == {
        "Edit", "ReplaceRegion", "InsertRegion", "DeleteRegion", "RenameRegion", "MoveRegion",
        "EditGlobal", "EditShell", "WriteFile", "CreateFile",
    }  # fmt: skip
    for op in ops:
        assert dataclasses.is_dataclass(op) and op.__dataclass_params__.frozen
    anchors = {a.__name__ for a in typing.get_args(t.Anchor)}
    assert anchors == {"TextAnchor", "LineAnchor", "FileLineAnchor", "Position"}


# --------------------------------------------------------------------------------------------
# Views, flush, events
# --------------------------------------------------------------------------------------------


def _snapshot() -> t.FileSnapshot:
    g = t.RegionView(t.region_id(POSIX, "@global"), 1, "global", None, 1, 1, 2, "import os\n")
    f = t.RegionView(t.region_id(POSIX, "f"), 2, "function", None, 4, 4, 5, "def f():\n    pass\n")
    return t.FileSnapshot(POSIX, 5, 4, (g, f), "import os\n\n\ndef f():\n    pass\n")


def test_snapshot_shape():
    snap = _snapshot()
    assert snap.text() == snap.content and snap.dirty
    assert snap.region(t.region_id(POSIX, "f")).uid == 2
    assert snap.region(t.region_id(POSIX, "g")) is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        snap.file_version = 6  # type: ignore[misc]
    fields = [f.name for f in dataclasses.fields(t.RegionView)]
    assert fields == ["id", "uid", "kind", "parent", "version", "start_line", "end_line", "text"]
    assert set(typing.get_args(t.RegionKind)) >= {"global", "shell", "function", "class"}


def test_flush_and_reconcile_shapes():
    fp = t.DiskFingerprint(mtime_ns=1, size=2, file_id=3, digest="ab")
    assert fp == (1, 2, 3, "ab") and fp.digest == "ab"
    t.FlushOutcome(POSIX, "ok", 3, fingerprint=fp)
    with pytest.raises(ValueError):
        t.FlushOutcome(POSIX, "failed", 3)
    owner = Owner("s1", None, 1.0)
    lost = t.LostEdit(t.region_id(POSIX, "f"), owner, "def f(): ...")
    rep = t.ReconcileReport(POSIX, "merged", (lost.region,), (lost,))
    assert rep.lost[0].owner is owner
    ev = t.ChangeEvent(
        POSIX,
        6,
        (t.RegionChange(t.region_id(POSIX, "g"), 2, "renamed", None, old_id=t.region_id(POSIX, "f")),),
        "op",
    )
    assert ev.changed[0].old_id.endswith("::f")


def test_flush_ticket_is_the_interfaces_ticket():
    assert t.FlushTicket is ifc.FlushTicket


# --------------------------------------------------------------------------------------------
# Protocols and the singleton slot
# --------------------------------------------------------------------------------------------

REGISTRY_METHODS = {
    "open", "snapshot", "resolve", "apply", "write_batch", "claim", "release", "release_owner",
    "notify_external", "sweep_external", "pause_flush", "subscribe",
    "flush_file", "disk_fingerprint", "on_flush_result", "reconcile_external",
}  # fmt: skip


class _FakeRegistry:
    def open(self, path):
        return t.Unbufferable(path, "binary")

    def snapshot(self, path):
        return _snapshot()

    def resolve(self, ref):
        raise t.BufferRefError("NOT_FOUND")

    def apply(self, op, owner):
        return t.WriteResult(ok=True, code=t.BufferErrorCode.OK)

    def write_batch(self, ops, owner):
        return t.WriteResult(ok=True, code=t.BufferErrorCode.OK)

    def claim(self, ids, owner, mode="X", ttl_s=None):
        return t.LeaseResult(ok=True, code=t.BufferErrorCode.OK, granted=tuple(ids))

    def hold(self, ids, owner, mode="X"):
        return t.LeaseResult(ok=True, code=t.BufferErrorCode.OK, granted=tuple(ids))

    def holds(self, rid, owner):
        return False

    def release(self, ids, owner):
        return None

    def release_owner(self, owner):
        return None

    def notify_external(self, paths):
        return None

    def sweep_external(self, scope):
        return []

    def pause_flush(self, scope):
        return nullcontext()

    def subscribe(self, cb):
        return lambda: None

    def flush_file(self, path):
        return t.FlushOutcome(path, "skipped", 0)

    def disk_fingerprint(self, path):
        return None

    def on_flush_result(self, path, seq, outcome):
        return None

    def reconcile_external(self, paths):
        return []


def test_registry_protocol_surface():
    members = {n for n in dir(t.BufferRegistry) if not n.startswith("_")}
    assert REGISTRY_METHODS <= members
    assert "barrier" not in members  # the barrier is the devd ledger's fence (plan 3.0)
    assert isinstance(_FakeRegistry(), t.BufferRegistry)
    assert isinstance(_FakeRegistry(), t.BufferFlushSide)
    assert not isinstance(object(), t.BufferRegistry)


def test_registry_slot():
    prev = t.set_registry(None)
    try:
        with pytest.raises(LookupError):
            t.get_registry()
        fake = _FakeRegistry()
        assert t.set_registry(fake) is None
        assert t.get_registry() is fake
    finally:
        t.set_registry(prev)


def test_package_reexports():
    from scigent.workspace import buffer

    for name in buffer.__all__:
        assert getattr(buffer, name) is getattr(t, name)
    for name in t.__all__:
        assert hasattr(t, name), name

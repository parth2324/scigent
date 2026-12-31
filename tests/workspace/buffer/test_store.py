"""BUF6: the region-buffer store (plan 02 sections 3.2-3.6, 3.9 seams).

Ops and their byte locality, anchors through the store, validation and the "not worse" rule,
structural escalation and lease conflicts, rename/move/delete/insert, ``write_file`` diffing,
``write_batch`` atomicity, creation, Markdown and unbufferable files, and the flush / reconcile
seams BUF7 consumes.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from scigent.workspace.buffer import anchors
from scigent.workspace.buffer.flush import Flusher, FlushSource
from scigent.workspace.buffer.reconcile import Reconciler, ReconcileTarget
from scigent.workspace.buffer.store import BufferStore, FileBuffer
from scigent.workspace.buffer.types import (
    BufferErrorCode,
    BufferLimits,
    BufferRefError,
    ChangeEvent,
    CreateFile,
    DeleteRegion,
    Edit,
    EditGlobal,
    EditShell,
    FileLineAnchor,
    InsertRegion,
    LineAnchor,
    MoveRegion,
    Position,
    RenameRegion,
    ReplaceRegion,
    TextAnchor,
    Unbufferable,
    WriteFile,
    region_id,
)
from scigent.workspace.interfaces import FlushTicket, Owner

A = Owner("a", None, 1.0)  # older
B = Owner("b", None, 2.0)  # younger
OK = BufferErrorCode.OK

SRC = (
    '"""Module doc."""\n'
    "import os\n"
    "\n"
    "\n"
    "def f():\n"
    "    return 1\n"
    "\n"
    "\n"
    "def g():\n"
    "    return 2\n"
    "\n"
    "\n"
    "class C:\n"
    '    """Doc."""\n'
    "\n"
    "    x = 1\n"
    "\n"
    "    def m(self):\n"
    "        return 'm'\n"
    "\n"
    "    def n(self):\n"
    "        return 'n'\n"
)


def write(tmp: Path, name: str, data: str | bytes) -> str:
    p = tmp / name
    if isinstance(data, str):
        p.write_bytes(data.encode("utf-8"))
    else:
        p.write_bytes(data)
    return str(p)


@pytest.fixture
def store() -> BufferStore:
    return BufferStore(BufferLimits(lock_wait_s=0.2))


@pytest.fixture
def py(tmp_path: Path) -> str:
    return write(tmp_path, "m.py", SRC)


def R(path: str, *segs: str) -> str:
    return region_id(path, *segs)


def data(store: BufferStore, path: str) -> bytes:
    buf = store.open(path)
    assert isinstance(buf, FileBuffer)
    return buf.flush_payload().data


def text(store: BufferStore, path: str) -> str:
    return store.snapshot(path).text()


# --------------------------------------------------------------------------------------------
# Load, snapshot, R1
# --------------------------------------------------------------------------------------------


def test_snapshot_regions_and_views(store: BufferStore, py: str) -> None:
    snap = store.snapshot(py)
    by = {r.id.split("::", 1)[1]: r for r in snap.regions}
    assert list(by) == ["@global", "f", "g", "C", "C::@shell", "C::m", "C::n"]
    assert by["C::m"].text == "def m(self):\n    return 'm'"  # dedented by the method prefix
    assert by["C::m"].parent == R(py, "C") and by["f"].parent == R(py, "@global")
    assert by["C"].kind == "class" and by["C"].text == "" and (by["C"].start_line, by["C"].end_line) == (13, 22)
    assert (by["f"].start_line, by["f"].end_line) == (5, 6)
    assert all(r.version == 1 for r in snap.regions)
    assert len({r.uid for r in snap.regions}) == len(snap.regions)
    assert snap.text() == SRC and not snap.dirty and not snap.unparsed
    assert store.resolve(R(py, "C.m")).id == R(py, "C", "m")  # dotted qualname form
    with pytest.raises(BufferRefError) as ei:
        store.resolve(R(py, "nope"))
    assert ei.value.code is BufferErrorCode.NOT_FOUND


TRICKY = (
    b"\xef\xbb\xbf# lead\r\n"
    b"def f():  \r\n"
    b'    s = """\r\n'
    b"  under-indented\r\n"
    b'    """\r\n'
    b"    return s\r\n"
    b"\r\n"
    b"class C:\n"
    b"\tdef m(self):\r"  # tab-indented class, CR-only line ending
    b"\t\tx = (1,\r\n"
    b"  2)\r\n"  # hanging continuation below the region indent
    b"\t\treturn x\x0c"  # form feed as trailing whitespace, no final EOL
)


def test_round_trip_and_edit_locality_on_tricky_bytes(store: BufferStore, tmp_path: Path) -> None:
    p = write(tmp_path, "t.py", TRICKY)
    assert data(store, p) == TRICKY
    res = store.apply(Edit(R(p, "C", "m"), TextAnchor("return x"), "return x + 1"), A)
    assert res.ok, res
    out = data(store, p)
    assert out == TRICKY.replace(b"return x\x0c", b"return x + 1\x0c")  # only the edited bytes moved
    assert store.resolve(R(p, "C", "m")).text == "def m(self):\n\tx = (1,\n  2)\n\treturn x + 1"
    # Untouched string interior, mixed EOLs, BOM and trailing whitespace survive another edit.
    res = store.apply(Edit(R(p, "f"), TextAnchor("return s"), "return s * 2"), A)
    assert res.ok, res
    assert data(store, p) == out.replace(b"    return s\r\n", b"    return s * 2\r\n")


def test_new_lines_get_prefix_dominant_eol_and_string_interiors_stay_raw(store: BufferStore, tmp_path: Path) -> None:
    p = write(tmp_path, "c.py", SRC.replace("\n", "\r\n"))
    res = store.apply(Edit(R(p, "C", "m"), TextAnchor("return 'm'"), 'doc = """\nraw line\n"""\n    return doc'), A)
    assert res.ok, res
    got = data(store, p).decode()
    assert '        doc = """\r\nraw line\r\n"""\r\n        return doc\r\n' in got
    assert store.resolve(R(p, "C", "m")).text == 'def m(self):\n    doc = """\nraw line\n"""\n    return doc'


def test_text_anchor_errors(store: BufferStore, py: str) -> None:
    r = store.apply(Edit(R(py, "f"), TextAnchor("absent"), "x"), A)
    assert r.code is BufferErrorCode.NOT_FOUND
    r = store.apply(Edit(R(py, "C", "@shell"), TextAnchor("return"), "x"), A)
    assert r.code is BufferErrorCode.NOT_FOUND  # method text is not the shell's
    r = store.apply(Edit(R(py, "@global"), TextAnchor("o"), "x"), A)
    assert r.code is BufferErrorCode.AMBIGUOUS and r.detail["count"] >= 2
    r = store.apply(Edit(R(py, "C"), TextAnchor("x"), "y"), A)
    assert r.code is BufferErrorCode.NOT_FOUND and r.detail["reason"] == "class_has_no_text"
    assert text(store, py) == SRC


def test_edit_shell_and_global(store: BufferStore, py: str) -> None:
    assert store.apply(EditShell(R(py, "C"), TextAnchor("x = 1"), "x = 10"), A).ok
    assert store.apply(EditGlobal(py, TextAnchor("import os"), "import os\nimport sys"), A).ok
    t = text(store, py)
    assert "    x = 10\n" in t and "import os\nimport sys\n\n\ndef f" in t


def test_no_op_edit_keeps_versions_and_takes_no_ticket(py: str) -> None:
    calls: list[tuple[str, int]] = []
    store = BufferStore(on_commit=lambda p, v: calls.append((p, v)) or FlushTicket(len(calls)))
    r = store.apply(Edit(R(py, "f"), TextAnchor("return 1"), "return 1"), A)
    assert r.ok and r.changed == () and r.flush_ticket is None and r.file_version == 1 and calls == []
    r = store.apply(Edit(R(py, "f"), TextAnchor("return 1"), "return 5"), A)
    assert r.flush_ticket == FlushTicket(1) and calls == [(store.get(py).path, 2)]  # type: ignore[union-attr]


# --------------------------------------------------------------------------------------------
# Anchors through the store
# --------------------------------------------------------------------------------------------


def test_line_anchor_rebase_and_conflict(store: BufferStore, py: str) -> None:
    v = store.resolve(R(py, "C", "m"))
    lines = anchors.text_lines(v.text)
    exp = anchors.expect_of(lines, 2, 2)
    assert store.apply(Edit(R(py, "C", "m"), TextAnchor("def m(self):"), "def m(self):\n    # note"), A).ok
    r = store.apply(Edit(R(py, "C", "m"), LineAnchor((2, 2), v.version, exp), "    return 'M'"), A)
    assert r.ok, r  # rebased past the inserted comment
    assert "        # note\n        return 'M'\n" in text(store, py)
    v2 = store.resolve(R(py, "C", "m"))
    assert store.apply(Edit(R(py, "C", "m"), TextAnchor("return 'M'"), "return 'Q'"), A).ok
    r = store.apply(Edit(R(py, "C", "m"), LineAnchor((3, 3), v2.version), "    return 0"), A)
    assert r.code is BufferErrorCode.ANCHOR_CONFLICT and "splice" in r.detail
    # Edits in other regions never move a region-relative anchor.
    v3 = store.resolve(R(py, "C", "n"))
    assert store.apply(Edit(R(py, "f"), TextAnchor("return 1"), "a = 1\n    return a"), A).ok
    assert store.apply(Edit(R(py, "C", "n"), LineAnchor((2, 2), v3.version), "    return 'N'"), A).ok


def test_file_line_anchor_through_other_region_growth(store: BufferStore, py: str) -> None:
    snap = store.snapshot(py)
    g_line = snap.region(R(py, "g")).start_line + 1  # type: ignore[union-attr]
    assert store.apply(Edit(R(py, "f"), TextAnchor("return 1"), "a = 1\n    b = 2\n    return a"), A).ok
    anchor = FileLineAnchor(py, (g_line, g_line), snap.file_version)
    r = store.apply(Edit(R(py, "g"), anchor, "    return 22"), A)
    assert r.ok, r
    assert "def g():\n    return 22\n" in text(store, py)
    r = store.apply(Edit(R(py, "f"), FileLineAnchor(py, (1, 1), snap.file_version), "x"), A)
    assert r.code is BufferErrorCode.NOT_FOUND and r.detail["reason"] == "anchor_in_other_region"


# --------------------------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------------------------


def test_syntax_rejected_unless_allow_invalid(store: BufferStore, py: str) -> None:
    r = store.apply(Edit(R(py, "f"), TextAnchor("return 1"), "return ("), A)
    assert r.code is BufferErrorCode.SYNTAX and r.detail["line"] >= 5 and text(store, py) == SRC
    r = store.apply(Edit(R(py, "f"), TextAnchor("return 1"), "return (", allow_invalid=True), A)
    assert r.ok and store.snapshot(py).unparsed
    # The broken unit may be edited further (not worse); a valid fix clears the flag.
    assert store.apply(Edit(R(py, "f"), TextAnchor("return ("), "return (2"), A).ok
    assert store.apply(Edit(R(py, "f"), TextAnchor("return (2"), "return (2)"), A).ok
    assert not store.snapshot(py).unparsed
    # A valid unit can still not be broken while another one is broken.
    assert store.apply(Edit(R(py, "f"), TextAnchor("return (2)"), "return (", allow_invalid=True), A).ok
    r = store.apply(Edit(R(py, "g"), TextAnchor("return 2"), "return ]"), A)
    assert r.code is BufferErrorCode.SYNTAX


def test_file_broken_on_disk_stays_editable(store: BufferStore, tmp_path: Path) -> None:
    p = write(tmp_path, "b.py", "def f():\n    return (\n\n\ndef g():\n    return 1\n")
    assert store.snapshot(p).unparsed
    assert store.apply(Edit(R(p, "g"), TextAnchor("return 1"), "return 2"), A).ok


def test_unencodable_text_is_refused(store: BufferStore, tmp_path: Path) -> None:
    p = write(tmp_path, "l.py", "# -*- coding: latin-1 -*-\ndef f():\n    return 'e'\n".encode("latin-1"))
    r = store.apply(Edit(R(p, "f"), TextAnchor("'e'"), "'\u4e2d'"), A)
    assert r.code is BufferErrorCode.SYNTAX and r.detail["reason"] == "encoding"
    assert store.apply(Edit(R(p, "f"), TextAnchor("'e'"), "'\xe9'"), A).ok
    assert data(store, p).endswith(b"return '\xe9'\n")


# --------------------------------------------------------------------------------------------
# Leases and escalation
# --------------------------------------------------------------------------------------------


def test_sticky_lease_busy_then_release_owner(store: BufferStore, py: str) -> None:
    assert store.apply(Edit(R(py, "f"), TextAnchor("return 1"), "return 10"), A).ok
    r = store.apply(Edit(R(py, "f"), TextAnchor("return 10"), "return 11"), B)
    assert r.code is BufferErrorCode.BUSY and r.detail["holders"][0]["session_id"] == "a"
    assert store.apply(Edit(R(py, "g"), TextAnchor("return 2"), "return 20"), B).ok  # disjoint
    store.release_owner(A)
    assert store.apply(Edit(R(py, "f"), TextAnchor("return 10"), "return 11"), B).ok


def test_older_requester_waits_then_times_out(store: BufferStore, py: str) -> None:
    assert store.claim([R(py, "f")], B).ok
    r = store.apply(Edit(R(py, "f"), TextAnchor("return 1"), "return 10"), A)
    assert r.code is BufferErrorCode.BUSY and r.detail["reason"] == "timeout"


def test_structural_edit_needs_shell_lock(store: BufferStore, py: str) -> None:
    assert store.claim([R(py, "@global")], B).ok
    split = "return 1\n\n\ndef f2():\n    return 3"
    r = store.apply(Edit(R(py, "f"), TextAnchor("return 1"), split), A)
    assert r.code is BufferErrorCode.NEEDS_LOCK and r.detail["shell"] == R(py, "@global")
    assert text(store, py) == SRC  # nothing changed, and no partial lease is used
    store.release([R(py, "@global")], B)
    r = store.apply(Edit(R(py, "f"), TextAnchor("return 1"), split), A)
    assert r.ok and R(py, "f2") in r.changed
    assert [x.id.split("::", 1)[1] for x in store.snapshot(py).regions][:4] == ["@global", "f", "f2", "g"]


def test_insert_method_vs_sibling_and_shell_leases(store: BufferStore, py: str) -> None:
    assert store.apply(Edit(R(py, "C", "m"), TextAnchor("'m'"), "'mm'"), B).ok  # B holds C::m
    r = store.apply(InsertRegion(R(py, "C"), Position("after", R(py, "C", "n")), "def o(self):\n    return 'o'"), A)
    assert r.ok, r  # membership is the shell's, not the sibling's
    assert "    def n(self):\n        return 'n'\n\n    def o(self):\n        return 'o'\n" in text(store, py)
    assert store.claim([R(py, "C", "@shell")], Owner("c", None, 3.0)).code is BufferErrorCode.BUSY


def test_two_owners_edit_two_methods_of_one_class(store: BufferStore, py: str) -> None:
    assert store.apply(Edit(R(py, "C", "m"), TextAnchor("'m'"), "'A'"), A).ok
    assert store.apply(Edit(R(py, "C", "n"), TextAnchor("'n'"), "'B'"), B).ok
    t = text(store, py)
    assert "return 'A'" in t and "return 'B'" in t


# --------------------------------------------------------------------------------------------
# Structural ops
# --------------------------------------------------------------------------------------------


def test_rename_keeps_uid_creates_tombstone_and_rekeys_lease(store: BufferStore, py: str) -> None:
    uid = store.resolve(R(py, "g")).uid
    r = store.apply(RenameRegion(R(py, "g"), "h"), A)
    assert r.ok and r.changed == (R(py, "h"),)
    assert store.resolve(R(py, "h")).uid == uid and store.resolve(R(py, "g")).id == R(py, "h")
    r = store.apply(Edit(R(py, "g"), TextAnchor("return 2"), "return 3"), A)
    assert r.code is BufferErrorCode.RENAMED and r.detail["new_id"] == R(py, "h")
    assert [h.node for h in store.locks.holders(R(py, "h"))] == [R(py, "h")]
    assert "def h():\n    return 2\n" in text(store, py)
    assert store.apply(RenameRegion(R(py, "h"), "class"), A).code is BufferErrorCode.NOT_FOUND


def test_move_reprefixes_only_and_keeps_uid(store: BufferStore, py: str) -> None:
    uid = store.resolve(R(py, "g")).uid
    r = store.apply(MoveRegion(R(py, "g"), R(py, "C"), Position("end")), A)
    assert r.ok, r
    assert store.resolve(R(py, "C", "g")).uid == uid
    t = text(store, py)
    assert "def g" not in t.split("class C")[0]
    assert t.endswith("        return 'n'\n\n    def g():\n        return 2\n")
    r = store.apply(MoveRegion(R(py, "C", "g"), R(py, "@global"), Position("before", R(py, "C"))), A)
    assert r.ok, r
    assert text(store, py) == SRC  # moved back: byte-identical
    assert store.apply(MoveRegion(R(py, "C"), R(py, "C"), Position("end")), A).code is BufferErrorCode.NOT_FOUND


def test_delete_collapses_separators(store: BufferStore, py: str) -> None:
    r = store.apply(DeleteRegion(R(py, "g")), A)
    assert r.ok and R(py, "g") in r.changed
    assert "    return 1\n\n\nclass C:" in text(store, py)
    assert store.apply(DeleteRegion(R(py, "C", "n")), A).ok
    assert text(store, py).endswith("        return 'm'\n")
    assert store.apply(DeleteRegion(R(py, "@global")), A).code is BufferErrorCode.NOT_FOUND


def test_insert_positions(store: BufferStore, py: str) -> None:
    assert store.apply(InsertRegion(R(py, "@global"), Position("start"), "def a():\n    pass"), A).ok
    assert store.apply(InsertRegion(R(py, "@global"), Position("end"), "def z():\n    pass\n"), A).ok
    assert store.apply(InsertRegion(R(py, "C"), Position("start"), "def first(self):\n    pass"), A).ok
    t = text(store, py)
    assert "import os\n\n\ndef a():\n    pass\n\n\ndef f():" in t
    assert t.endswith("        return 'n'\n\n\ndef z():\n    pass\n")
    assert "    x = 1\n\n    def first(self):\n        pass\n\n    def m(self):" in t
    r = store.apply(InsertRegion(R(py, "@global"), Position("before", R(py, "C", "m")), "def q():\n    pass"), A)
    assert r.code is BufferErrorCode.NOT_FOUND and r.detail["reason"] == "ref_not_in_container"


def test_replace_region_base_version_and_class(store: BufferStore, py: str) -> None:
    v = store.resolve(R(py, "f")).version
    assert store.apply(ReplaceRegion(R(py, "f"), "def f():\n    return 'new'\n", v), A).ok
    r = store.apply(ReplaceRegion(R(py, "f"), "def f():\n    return 0\n", v), A)
    assert r.code is BufferErrorCode.STALE and "return 'new'" in r.detail["current_text"]
    cls = "class C:\n    def m(self):\n        return 1\n"
    r = store.apply(ReplaceRegion(R(py, "C"), cls), A)
    assert r.ok and R(py, "C", "n") in r.changed
    assert text(store, py).endswith("\n\n" + cls)


# --------------------------------------------------------------------------------------------
# write_file, create, batch
# --------------------------------------------------------------------------------------------


def test_write_file_touches_only_changed_regions(store: BufferStore, tmp_path: Path) -> None:
    p = write(tmp_path, "w.py", SRC.replace("\n", "\r\n"))
    assert store.apply(Edit(R(p, "g"), TextAnchor("return 2"), "return 2"), B).ok  # no-op: no lease
    assert store.claim([R(p, "g")], B).ok
    before = store.snapshot(p)
    r = store.apply(WriteFile(p, SRC.replace("return 1", "return 100")), A)  # LF text on a CRLF file
    assert r.ok and r.changed == (R(p, "f"),), r
    after = store.snapshot(p)
    assert data(store, p) == SRC.replace("return 1", "return 100").replace("\n", "\r\n").encode()
    for rv in after.regions:
        if rv.id != R(p, "f"):
            assert rv.version == before.region(rv.id).version  # type: ignore[union-attr]
    r = store.apply(WriteFile(p, SRC.replace("return 2", "return 200")), A)  # g is leased by B
    assert r.code is BufferErrorCode.BUSY


def test_write_file_base_versions_stale_and_force(store: BufferStore, py: str) -> None:
    v = store.resolve(R(py, "f")).version
    assert store.apply(Edit(R(py, "f"), TextAnchor("return 1"), "return 9"), B).ok
    store.release_owner(B)
    r = store.apply(WriteFile(py, SRC.replace("return 1", "return 7"), {R(py, "f"): v}), A)
    assert r.code is BufferErrorCode.STALE and "return 9" in r.detail["current_text"]
    r = store.apply(WriteFile(py, SRC.replace("return 1", "return 7"), {R(py, "f"): v}, force=True), A)
    assert r.ok and "return 7" in text(store, py)


def test_create_and_write_file_creation(store: BufferStore, tmp_path: Path) -> None:
    p = str(tmp_path / "new.py")
    assert isinstance(store.open(p), Unbufferable)
    r = store.apply(CreateFile(p, "def f():\n    return 1\n"), A)
    assert r.ok and r.file_version == 2
    buf = store.get(p)
    assert buf is not None and buf.flush_payload().is_new and buf.dirty
    r = store.apply(CreateFile(p, "x = 1\n"), A)
    assert r.code is BufferErrorCode.STALE and r.detail["reason"] == "exists"
    q = str(tmp_path / "q.py")
    assert store.apply(WriteFile(q, ""), A).ok and store.snapshot(q).text() == ""
    assert (
        store.apply(Edit(R(str(tmp_path / "none.py"), "f"), TextAnchor("x"), "y"), A).code is BufferErrorCode.FILE_GONE
    )


def test_write_batch_all_or_nothing_across_files(tmp_path: Path) -> None:
    events: list[ChangeEvent] = []
    seq = iter(range(1, 100))
    store = BufferStore(on_commit=lambda p, v: FlushTicket(next(seq)), on_event=events.append)
    p1 = write(tmp_path, "a.py", SRC)
    p2 = write(tmp_path, "b.py", SRC)
    bad = [
        Edit(R(p1, "f"), TextAnchor("return 1"), "return 10"),
        Edit(R(p2, "f"), TextAnchor("absent"), "x"),
    ]
    r = store.write_batch(bad, A)
    assert r.code is BufferErrorCode.NOT_FOUND and r.detail["op_index"] == 1
    assert text(store, p1) == SRC and text(store, p2) == SRC and events == []
    good = [
        Edit(R(p1, "f"), TextAnchor("return 1"), "return 10"),
        Edit(R(p1, "f"), TextAnchor("return 10"), "return 11"),  # sees the earlier op
        Edit(R(p2, "g"), TextAnchor("return 2"), "return 20"),
    ]
    r = store.write_batch(good, A)
    assert r.ok and set(r.changed) == {R(p1, "f"), R(p2, "g")}
    assert r.flush_ticket == FlushTicket(2)  # the newest ticket covers both files
    assert "return 11" in text(store, p1) and "return 20" in text(store, p2)
    assert store.get(p1).file_version == 3 and r.detail["files"][store.get(p2).path] == 2  # type: ignore[union-attr]
    assert [e.cause for e in events] == ["op", "op"] and events[0].changed[0].change == "modified"


# --------------------------------------------------------------------------------------------
# Other kinds of files
# --------------------------------------------------------------------------------------------


def test_markdown_sections_and_structural_file_lock(store: BufferStore, tmp_path: Path) -> None:
    p = write(tmp_path, "d.md", "# Title\n\nintro\n\n## Part\n\nbody\n")
    ids = [r.id.split("::", 1)[1] for r in store.snapshot(p).regions]
    assert ids == ["@global", "title", "title::part"]
    assert store.apply(Edit(R(p, "title", "part"), TextAnchor("body"), "body 2"), A).ok
    r = store.apply(Edit(R(p, "title"), TextAnchor("intro"), "intro\n\n## New"), B)
    assert r.code is BufferErrorCode.NEEDS_LOCK  # adding a heading takes the FILE node
    store.release_owner(A)
    assert store.apply(Edit(R(p, "title"), TextAnchor("intro"), "intro\n\n## New"), B).ok
    assert "title::new" in [r.id.split("::", 1)[1] for r in store.snapshot(p).regions]


def test_unbufferable_and_missing(store: BufferStore, tmp_path: Path) -> None:
    b = write(tmp_path, "x.bin", b"\x00\x01")
    n = write(tmp_path, "n.ipynb", "{}")
    z = write(tmp_path, "z.txt", b"a\x00b")
    assert isinstance(store.open(b), Unbufferable) and store.open(n).reason == "notebook"  # type: ignore[union-attr]
    r = store.apply(EditGlobal(z, TextAnchor("a"), "b"), A)
    assert r.code is BufferErrorCode.UNBUFFERABLE and r.detail["reason"] == "binary"
    with pytest.raises(BufferRefError) as ei:
        store.snapshot(str(tmp_path / "missing.py"))
    assert ei.value.code is BufferErrorCode.FILE_GONE
    with pytest.raises(ValueError):
        store.open("relative.py")


# --------------------------------------------------------------------------------------------
# Flush and reconcile seams (BUF7 integration)
# --------------------------------------------------------------------------------------------


def test_flush_source_seam(store: BufferStore, py: str) -> None:
    buf = store.get(py) or store.open(py)
    assert isinstance(buf, FileBuffer) and isinstance(buf, FlushSource) and isinstance(buf, ReconcileTarget)
    flusher = Flusher(store.get)
    assert store.apply(Edit(R(py, "f"), TextAnchor("return 1"), "return 5"), A).ok
    assert buf.dirty
    out = flusher.flush_file(py)
    assert out.status == "ok" and not buf.dirty
    assert Path(py).read_bytes() == data(store, py)
    assert flusher.flush_file(py).status == "skipped"
    p = str(Path(py).with_name("created.py"))
    assert store.apply(CreateFile(p, "x = 1\n"), A).ok
    assert flusher.flush_file(p).status == "ok" and Path(p).read_bytes() == b"x = 1\n"


def test_reconcile_reload_merge_and_drop(store: BufferStore, py: str) -> None:
    store.open(py)
    rec = Reconciler(store.get, store.resident)
    uid_g = store.resolve(R(py, "g")).uid
    v_g = store.resolve(R(py, "g")).version
    Path(py).write_bytes(SRC.replace("return 1", "return 'disk'").encode())
    [rep] = rec.reconcile_external([py])
    assert rep.action == "reloaded" and rep.changed == (R(py, "f"),)
    assert store.resolve(R(py, "g")).uid == uid_g and store.resolve(R(py, "g")).version == v_g
    assert "return 'disk'" in text(store, py) and not store.get(py).dirty  # type: ignore[union-attr]
    # Dirty both-sides conflict: disk wins and the writer hears about it on its next result.
    assert store.apply(Edit(R(py, "g"), TextAnchor("return 2"), "return 'ours'"), A).ok
    assert store.apply(Edit(R(py, "C", "m"), TextAnchor("'m'"), "'kept'"), A).ok
    disk = SRC.replace("return 1", "return 'disk'").replace("return 2", "return 'theirs'")
    Path(py).write_bytes(disk.encode())
    [rep] = rec.reconcile_external([py])
    assert rep.action == "merged" and rep.lost and rep.lost[0].owner == A
    t = text(store, py)
    assert "return 'theirs'" in t and "'kept'" in t and store.get(py).dirty  # type: ignore[union-attr]
    r = store.apply(Edit(R(py, "f"), TextAnchor("'disk'"), "'d2'"), A)
    assert r.ok and r.detail["lost_to_external"][0]["region"] == R(py, "g")
    assert "lost_to_external" not in store.apply(Edit(R(py, "f"), TextAnchor("'d2'"), "'d3'"), A).detail
    # Deletion: the buffer is dropped and leaseholders are told on their next result.
    os.remove(py)
    [rep] = rec.reconcile_external([py])
    assert rep.action == "gone" and store.get(py) is None
    r = store.apply(EditGlobal(str(Path(py).with_name("other.py")), TextAnchor("x"), "y"), A)
    assert r.code is BufferErrorCode.FILE_GONE and r.detail["file_gone"][0]["path"] == os.path.abspath(py)


def test_discard_if_idle_and_transparent_reload(store: BufferStore, py: str) -> None:
    assert store.apply(Edit(R(py, "f"), TextAnchor("return 1"), "return 5"), A).ok
    assert not store.discard_if_idle(py)  # dirty and leased
    Flusher(store.get).flush_file(py)
    store.release_owner(A)
    assert store.discard_if_idle(py) and store.get(py) is None
    assert store.apply(Edit(R(py, "f"), TextAnchor("return 5"), "return 6"), A).ok  # reloads from disk


# --------------------------------------------------------------------------------------------
# Incremental re-cut equals a full cut
# --------------------------------------------------------------------------------------------

_EDITS = (
    ("return", "x = (1,\n  2)\nreturn"),  # hanging continuation
    ("return", "# inner comment\nreturn"),
    ("return", 's = """\ndoc\n"""\nreturn'),  # string interior
    ("return", "if x:\n    def inner():\n        pass\nreturn"),  # nested def stays inside
    ("def ", "@decorator\ndef "),
    ("def ", "# leading comment\ndef "),
    ("return", "return\n\n\ndef split():\n    pass\n"),  # structural: new top-level def
    ("return", "return (\n"),  # unbalanced: refused unless allow_invalid
)


def test_incremental_recut_matches_full_segmentation(tmp_path: Path) -> None:
    import random

    from scigent.workspace.buffer import store as store_mod

    rng = random.Random(7)
    store = BufferStore()
    p = write(tmp_path, "r.py", SRC)
    for k in range(120):
        snap = store.snapshot(p)
        targets = [r for r in snap.regions if r.kind in ("function", "shell", "global") and r.text]
        rv = rng.choice(targets)
        old, new = rng.choice(_EDITS)
        if old not in rv.text:
            continue
        occ = rv.text.count(old)
        op = Edit(rv.id, TextAnchor(old, rng.randint(1, occ)), new, allow_invalid=rng.random() < 0.2)
        store.apply(op, A)
        buf = store.get(p)
        assert buf is not None
        st = buf.state
        full = store_mod._segment(p, st.text)
        got = [(n.key, n.kind, n.spans, n.prefix, n.extent, n.header, n.parent, n.children) for n in st.tree.nodes]
        exp = [(n.key, n.kind, n.spans, n.prefix, n.extent, n.header, n.parent, n.children) for n in full.nodes]
        assert got == exp, (k, op)
        assert set(st.uids) == {n.key for n in st.tree.nodes}
    assert data(store, p) == text(store, p).encode()

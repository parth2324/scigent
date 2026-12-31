"""BUF7: external-modification reconciliation and the three-way region merge (plan 02 3.9, Q8
disk wins), plus the FlushSide facade (conflict -> reconcile -> re-flush; pause_flush sweep)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from scigent.workspace.buffer import flush as fl
from scigent.workspace.buffer import textcodec
from scigent.workspace.buffer.flush import Flusher, FlushPayload, RetryPolicy, disk_fingerprint
from scigent.workspace.buffer.reconcile import (
    FlushSide,
    Reconciler,
    ReconcileState,
    ReconcileTarget,
    changed_regions,
    is_under,
    region_texts,
    three_way_merge,
)
from scigent.workspace.buffer.types import BufferFlushSide, DiskFingerprint, LostEdit, region_id
from scigent.workspace.interfaces import Owner

BASE = """\
import os


def f():
    return 1


def g():
    return 2


class C:
    x = 1

    def m(self):
        return 'm'
"""


def _sub(text: str, old: str, new: str) -> str:
    assert old in text
    return text.replace(old, new, 1)


def P(tmp: str = "/repo/m.py") -> str:
    return tmp


def rid(*segs: str, path: str = "/repo/m.py"):
    return region_id(path, *segs)


# --------------------------------------------------------------------------------------------
# three_way_merge
# --------------------------------------------------------------------------------------------


def test_trivial_sides() -> None:
    ours = _sub(BASE, "return 1", "return 10")
    theirs = _sub(BASE, "return 2", "return 20")
    assert three_way_merge(P(), BASE, BASE, theirs).text == theirs
    assert three_way_merge(P(), BASE, ours, BASE).text == ours
    same = three_way_merge(P(), BASE, ours, ours)
    assert same.text == ours and same.lost == {}


def test_disjoint_regions_both_kept() -> None:
    ours = _sub(BASE, "return 1", "return 10\n    # more")
    theirs = _sub(_sub(BASE, "return 2", "return 20"), "return 'm'", "return 'M'")
    m = three_way_merge(P(), BASE, ours, theirs)
    assert not m.fallback and m.lost == {}
    assert m.text == _sub(theirs, "return 1", "return 10\n    # more")
    assert m.took_ours == (rid("f"),)


def test_both_sides_same_region_disk_wins() -> None:
    ours = _sub(_sub(BASE, "return 1", "return 'ours'"), "return 2", "return 22")
    theirs = _sub(BASE, "return 1", "return 'theirs'")
    m = three_way_merge(P(), BASE, ours, theirs)
    assert "return 'theirs'" in m.text and "return 22" in m.text and "return 'ours'" not in m.text
    assert list(m.lost) == [rid("f")]
    assert "return 'ours'" in m.lost[rid("f")]


def test_method_and_shell_regions() -> None:
    ours = _sub(BASE, "    x = 1", "    x = 100")  # class shell (chunked)
    theirs = _sub(BASE, "return 'm'", "return 'theirs'")
    m = three_way_merge(P(), BASE, ours, theirs)
    assert not m.fallback and m.lost == {}
    assert "x = 100" in m.text and "return 'theirs'" in m.text
    assert m.took_ours == (rid("C", "@shell"),)


def test_global_chunk_edit_merges() -> None:
    ours = _sub(BASE, "import os", "import os\nimport sys")
    theirs = _sub(BASE, "return 2", "return 20")
    m = three_way_merge(P(), BASE, ours, theirs)
    assert not m.fallback and m.text == _sub(theirs, "import os", "import os\nimport sys")


def test_structural_change_on_our_side_falls_back_to_disk() -> None:
    added = BASE + "\n\ndef h():\n    return 3\n"
    theirs = _sub(BASE, "return 1", "return 'theirs'")
    m = three_way_merge(P(), BASE, added, theirs)
    assert m.fallback and m.text == theirs
    assert rid("h") in m.lost and "def h()" in m.lost[rid("h")]
    deleted = _sub(BASE, "def g():\n    return 2\n\n\n", "")
    m2 = three_way_merge(P(), BASE, deleted, theirs)
    assert m2.fallback and m2.text == theirs and m2.lost.get(rid("g")) == ""


def test_structural_change_on_their_side_keeps_our_leaf_edit() -> None:
    ours = _sub(BASE, "return 2", "return 'ours'")
    theirs = "# header\n" + BASE + "\n\ndef h():\n    return 3\n"
    m = three_way_merge(P(), BASE, ours, theirs)
    assert not m.fallback and m.lost == {}
    assert m.text == _sub(theirs, "return 2", "return 'ours'")


def test_crlf_and_last_region_without_final_eol() -> None:
    base = "a = 1\r\n\r\n\r\ndef f():\r\n    return 1"
    ours = "a = 1\r\n\r\n\r\ndef f():\r\n    return 'ours'"
    theirs = "a = 2\r\n\r\n\r\ndef f():\r\n    return 1"
    m = three_way_merge(P(), base, ours, theirs)
    assert m.text == "a = 2\r\n\r\n\r\ndef f():\r\n    return 'ours'"


def test_markdown_sections() -> None:
    base = "# T\n\nintro\n\n## A\n\na text\n\n## B\n\nb text\n"
    ours = base.replace("a text", "a ours")
    theirs = base.replace("b text", "b theirs")
    m = three_way_merge("/repo/doc.md", base, ours, theirs)
    assert m.text == base.replace("a text", "a ours").replace("b text", "b theirs") and not m.fallback
    both = three_way_merge("/repo/doc.md", base, ours, base.replace("a text", "a theirs"))
    assert "a theirs" in both.text and len(both.lost) == 1


def test_whole_file_kind_conflict() -> None:
    m = three_way_merge("/repo/c.toml", "a = 1\n", "a = 2\n", "a = 3\n")
    assert m.text == "a = 3\n" and list(m.lost) == [region_id("/repo/c.toml", "@global")]


def test_region_helpers() -> None:
    texts = region_texts(P(), BASE)
    assert {"@global", "f", "g", "C::@shell", "C::m"} <= set(texts)
    assert "".join(texts.values()) != ""
    assert changed_regions(P(), BASE, _sub(BASE, "return 'm'", "return 1")) == (rid("C", "m"),)
    assert changed_regions(P(), BASE, BASE) == ()


def test_merge_never_raises_on_garbage() -> None:
    m = three_way_merge(P(), "def (:\n", "def (:\n  x\n", "\x00 weird \r")
    assert m.text == "\x00 weird \r"


# --------------------------------------------------------------------------------------------
# Reconciler over a fake store target
# --------------------------------------------------------------------------------------------

OWNER = Owner("s1", None, 1.0)


class FakeFile:
    """A store stand-in implementing both FlushSource and ReconcileTarget."""

    def __init__(self, path: Path) -> None:
        self.path = str(path)
        data = path.read_bytes()
        self.decoded = textcodec.decode_bytes(data, python=self.path.endswith(".py"))
        self.text = self.base = self.decoded.text
        self.file_version = self.flushed_version = 0
        self.disk_stamp: DiskFingerprint | None = disk_fingerprint(self.path)
        self.lost: tuple[LostEdit, ...] = ()
        self.dropped: tuple[str, str] | None = None
        self.calls: list[str] = []
        self.refuse_next = 0

    # store side
    def edit(self, text: str) -> None:
        self.text = text
        self.file_version += 1

    # ReconcileTarget
    def reconcile_state(self) -> ReconcileState:
        return ReconcileState(
            self.path, self.file_version, self.file_version != self.flushed_version, self.base, self.text,
            self.disk_stamp,
        )  # fmt: skip

    def last_writer(self, rid):
        return OWNER

    def _gate(self, name: str, expect_version: int) -> bool:
        self.calls.append(name)
        if self.refuse_next:
            self.refuse_next -= 1
            self.file_version += 1  # the buffer moved under us
            return False
        return expect_version == self.file_version

    def apply_stamp(self, *, expect_version, fingerprint) -> bool:
        if not self._gate("stamp", expect_version):
            return False
        self.disk_stamp = fingerprint
        return True

    def apply_reload(self, *, expect_version, decoded, fingerprint, changed) -> bool:
        if not self._gate("reload", expect_version):
            return False
        self.text = self.base = decoded.text
        self.disk_stamp = fingerprint
        self.file_version += 1
        self.flushed_version = self.file_version
        return True

    def apply_merge(self, *, expect_version, merged_text, decoded, fingerprint, lost, changed) -> bool:
        if not self._gate("merge", expect_version):
            return False
        self.base, self.text, self.disk_stamp, self.lost = decoded.text, merged_text, fingerprint, lost
        self.flushed_version = self.file_version  # disk is the new base
        if merged_text != decoded.text:
            self.file_version += 1  # needs a flush
        return True

    def drop(self, *, reason, detail) -> None:
        self.dropped = (reason, detail)

    # FlushSource
    def flush_payload(self) -> FlushPayload:
        return FlushPayload(self.file_version, self.flushed_version, self.text.encode(), self.text, self.disk_stamp)

    def mark_flushed(self, file_version, fingerprint, text) -> None:
        self.flushed_version = max(self.flushed_version, file_version)
        self.disk_stamp, self.base = fingerprint, text

    def mark_flush_failed(self, file_version, error) -> None:
        self.calls.append("flush_failed")


def _rewrite(p: Path, data: bytes) -> None:
    """Write ``data`` and move the mtime forward: a same-size rewrite inside the filesystem's
    timestamp granularity would otherwise leave the stat stamp unchanged (undetectable by design)."""
    before = os.stat(p).st_mtime_ns
    p.write_bytes(data)
    os.utime(p, ns=(before + 2_000_000_000,) * 2)


def _setup(tmp_path: Path, name: str = "m.py", text: str = BASE) -> tuple[Path, FakeFile, Reconciler]:
    p = tmp_path / name
    p.write_bytes(text.encode())
    ff = FakeFile(p)
    rec = Reconciler(lambda q: ff if fl.path_key(q) == fl.path_key(ff.path) else None, lambda: [ff.path])
    return p, ff, rec


def test_fake_implements_protocol(tmp_path: Path) -> None:
    _, ff, _ = _setup(tmp_path)
    assert isinstance(ff, ReconcileTarget) and isinstance(ff, fl.FlushSource)


def test_unchanged_needs_no_read_and_touch_adopts_stamp(tmp_path: Path) -> None:
    p, ff, rec = _setup(tmp_path)
    assert rec.reconcile_external([str(p)]) == [] and ff.calls == []
    st = os.stat(p)
    os.utime(p, ns=(st.st_mtime_ns + 7_000_000_000,) * 2)
    assert rec.reconcile_external(None) == [] and ff.calls == ["stamp"]
    assert ff.disk_stamp == disk_fingerprint(str(p))


def test_clean_buffer_reloads(tmp_path: Path) -> None:
    p, ff, rec = _setup(tmp_path)
    p.write_bytes(_sub(BASE, "return 2", "return 'disk'").encode())
    [rep] = rec.reconcile_external([str(p)])
    assert rep.action == "reloaded" and rep.changed == (region_id(str(p), "g"),)
    assert ff.text == p.read_text() and ff.disk_stamp == disk_fingerprint(str(p))


def test_dirty_buffer_merges_and_reports_lost(tmp_path: Path) -> None:
    p, ff, rec = _setup(tmp_path)
    ff.edit(_sub(_sub(BASE, "return 1", "return 'ours'"), "return 'm'", "return 'ours m'"))
    p.write_bytes(_sub(BASE, "return 1", "return 'disk'").encode())
    [rep] = rec.reconcile_external([str(p)])
    assert rep.action == "merged"
    f_id = region_id(str(p), "f")
    assert [(lost.region, lost.owner) for lost in rep.lost] == [(f_id, OWNER)]
    assert "return 'ours'" in rep.lost[0].our_text
    assert "return 'disk'" in ff.text and "return 'ours m'" in ff.text
    assert f_id in rep.changed and ff.lost == rep.lost


def test_gone_and_unbufferable(tmp_path: Path) -> None:
    p, ff, rec = _setup(tmp_path)
    p.unlink()
    assert [r.action for r in rec.reconcile_external([str(p)])] == ["gone"]
    assert ff.dropped == ("gone", "deleted on disk")
    p2, ff2, rec2 = _setup(tmp_path, "n.py")
    p2.write_bytes(b"\x00\x01binary")
    assert [r.action for r in rec2.reconcile_external([str(p2)])] == ["unbufferable"]
    assert ff2.dropped is not None and ff2.dropped[0] == "unbufferable"


def test_retries_when_buffer_moves(tmp_path: Path) -> None:
    p, ff, rec = _setup(tmp_path)
    p.write_bytes(b"x = 1\n")
    ff.refuse_next = 1
    [rep] = rec.reconcile_external([str(p)])
    assert rep.action in ("reloaded", "merged") and len(ff.calls) == 2
    ff.refuse_next = 99
    _rewrite(p, b"x = 2\n")
    assert rec.reconcile_external([str(p)]) == []  # deferred after bounded attempts


def test_sweep_scope_and_throttled_check(tmp_path: Path) -> None:
    p, ff, _ = _setup(tmp_path)
    now = [100.0]
    rec = Reconciler(lambda q: ff, lambda: [ff.path], clock=lambda: now[0])
    _rewrite(p, b"y = 1\n")
    assert rec.sweep(str(tmp_path / "elsewhere")) == []
    assert [r.action for r in rec.sweep(str(tmp_path))] == ["reloaded"]
    _rewrite(p, b"y = 2\n")
    assert rec.check(str(p)) is not None  # first check
    _rewrite(p, b"y = 3\n")
    assert rec.check(str(p)) is None  # throttled
    rec.notify([str(p)])
    assert rec.check(str(p)) is not None  # forced by notify_external
    now[0] += 1.0
    assert rec.check(str(p)) is None  # nothing changed since


def test_is_under(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    assert is_under(str(tmp_path / "pkg" / "a.py"), str(tmp_path))
    assert is_under(str(tmp_path), str(tmp_path))
    assert not is_under(str(tmp_path) + "x", str(tmp_path))


# --------------------------------------------------------------------------------------------
# FlushSide: conflict -> reconcile -> re-flush; pause_flush sweeps
# --------------------------------------------------------------------------------------------


def _side(ff: FakeFile, rec: Reconciler) -> FlushSide:
    key = fl.path_key(ff.path)
    flusher = Flusher(lambda q: ff if fl.path_key(q) == key else None, retry=RetryPolicy((0.001,)))
    return FlushSide(flusher, rec)


def test_conflict_reconciles_then_flushes_both_changes(tmp_path: Path) -> None:
    p, ff, rec = _setup(tmp_path)
    side = _side(ff, rec)
    assert isinstance(side, BufferFlushSide)
    ff.edit(_sub(BASE, "return 1", "return 'ours'"))
    p.write_bytes(_sub(BASE, "return 2", "return 'disk'").encode())  # races the flush
    out = side.flush_file(str(p))
    assert out.status == "conflict"
    side.on_flush_result(str(p), 1, out)  # the ledger's resolution triggers reconciliation
    assert ff.calls == ["merge"] and ff.lost == ()
    out2 = side.flush_file(str(p))
    assert out2.status == "ok"
    disk = p.read_text()
    assert "return 'ours'" in disk and "return 'disk'" in disk
    assert side.disk_fingerprint(str(p)) == disk_fingerprint(str(p))


def test_pause_flush_sweeps_after(tmp_path: Path) -> None:
    p, ff, rec = _setup(tmp_path)
    side = _side(ff, rec)
    with side.pause_flush(str(tmp_path)):
        p.write_bytes(b"rewritten = True\n")  # e.g. git checkout under exclusive=True
    assert ff.text == "rewritten = True\n" and ff.calls == ["reload"]


@pytest.mark.parametrize("name", ["m.py", "doc.md", "c.toml"])
def test_round_trip_reload_is_byte_exact(tmp_path: Path, name: str) -> None:
    text = {"m.py": BASE, "doc.md": "# A\n\nx\n", "c.toml": "a = 1\r\n"}[name]
    p, ff, rec = _setup(tmp_path, name, text)
    new = text + "\n# appended\n" if name != "c.toml" else "a = 2\r\n"
    _rewrite(p, new.encode())
    rec.reconcile_external(None)
    assert ff.text == new

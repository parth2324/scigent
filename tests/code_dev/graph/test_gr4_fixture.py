"""GR4: the ``mini_repo`` fixture covers what plan 04 section 7 needs, and the fakes behave.

Coverage: re-exports (a three-hop chain), star import with ``__all__``, MRO through in-repo
bases, property setter ``#2``, a syntax-error file, a CRLF file, non-UTF-8 files (decodable with a
cookie, undecodable without). The fixture's own validity checks use ``ast`` and a real import:
that is test-side only (runtime cutting is parser-free).
"""

from __future__ import annotations

import ast
import sys
import threading
from pathlib import Path

import pytest

from scigent.code_dev.graph.model import TextSource
from scigent.workspace.buffer import segment_py
from scigent.workspace.buffer.types import (
    BufferErrorCode,
    DeleteRegion,
    Edit,
    FileSnapshot,
    ReplaceRegion,
    TextAnchor,
    Unbufferable,
)
from scigent.workspace.interfaces import Owner

A = Owner("s1", None, 1.0)
B = Owner("s1", "agent-b", 2.0)


def _p(root: Path, rel: str) -> str:
    return str((root / rel).resolve()).replace("\\", "/")


def _snap(src, root: Path, rel: str) -> FileSnapshot:
    s = src.snapshot(_p(root, rel))
    assert isinstance(s, FileSnapshot), s
    return s


def _ids(snap: FileSnapshot) -> list[str]:
    return [r.id.partition("::")[2] for r in snap.regions]


# --------------------------------------------------------------------------------------------
# Fixture coverage
# --------------------------------------------------------------------------------------------


def test_every_file_snapshots_and_only_undecodable_is_unbufferable(text_source, mini_repo_path):
    assert isinstance(text_source, TextSource)
    unbuf = {}
    for path in text_source.paths():
        s = text_source.snapshot(path)
        if isinstance(s, Unbufferable):
            unbuf[path.rsplit("/", 1)[1]] = s.reason
        else:
            assert s.regions and s.regions[0].id.endswith("::@global")
    assert unbuf == {"undecodable.py": "undecodable"}


def test_python_partition_tiles_every_line_once(text_source):
    for path in text_source.paths():
        s = text_source.snapshot(path)
        if isinstance(s, FileSnapshot) and path.endswith(".py"):
            tree = segment_py.segment(s.content)
            assert tree.text() == s.content
            assert -1 not in tree.line_owner


def _import_froms(root: Path, rel: str) -> dict[str, tuple[int, str, str]]:
    """``{bound name: (level, module, original name)}`` for every ``from x import y`` in a file."""
    tree = ast.parse((root / rel).read_bytes())
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for a in node.names:
                out[a.asname or a.name] = (node.level, node.module or "", a.name)
    return out


def test_reexport_chain_reaches_the_class(mini_repo_path):
    hops = ["minipkg/__init__.py"]
    rel, name = "minipkg/__init__.py", "Engine"
    while True:
        froms = _import_froms(mini_repo_path, rel)
        if name not in froms:
            break
        level, module, name = froms[name]
        base = Path(rel).parent
        for _ in range(level - 1):
            base = base.parent
        target = base.joinpath(*module.split(".")) if module else base
        rel = (target / "__init__.py").as_posix() if (mini_repo_path / target).is_dir() else f"{target.as_posix()}.py"
        hops.append(rel)
    assert hops == ["minipkg/__init__.py", "minipkg/api.py", "minipkg/core/__init__.py", "minipkg/core/engine.py"]
    classes = [n.name for n in ast.parse((mini_repo_path / rel).read_bytes()).body if isinstance(n, ast.ClassDef)]
    assert "Engine" in classes
    # the absolute import from outside the package enters the same chain
    assert _import_froms(mini_repo_path, "scripts/tool.py")["Engine"] == (0, "minipkg", "Engine")
    # parent-relative import (level 2) from the end of the chain
    assert _import_froms(mini_repo_path, "minipkg/core/engine.py")["slugify"] == (2, "helpers", "slugify")


def test_star_import_with_dunder_all(mini_repo_path):
    tree = ast.parse((mini_repo_path / "minipkg/helpers.py").read_bytes())
    all_ = next(
        ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign) and n.targets[0].id == "__all__"
    )
    defined = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    assert set(all_) == {"Timer", "slugify", "traced"} and "_private" in defined - set(all_)
    for rel in ("minipkg/consumer.py", "minipkg/__init__.py"):
        assert _import_froms(mini_repo_path, rel)["*"] == (1, "helpers", "*")


@pytest.fixture
def imported_minipkg(mini_repo_path, monkeypatch):
    monkeypatch.syspath_prepend(str(mini_repo_path))
    yield __import__("minipkg")
    for mod in [m for m in sys.modules if m == "minipkg" or m.startswith("minipkg.")]:
        del sys.modules[mod]


def test_mro_through_in_repo_bases(imported_minipkg):
    m = imported_minipkg.models
    assert [c.__name__ for c in m.Leaf.__mro__] == ["Leaf", "Derived", "Mixin", "Base", "object"]
    assert m.Leaf("x").describe() == "leaf+mixin+base:x"
    assert m.Registry.__mro__[1].__module__ == "collections"  # external base
    d = m.Derived("n")
    d.value = 5
    assert d.value == 5 and imported_minipkg.Engine.__module__ == "minipkg.core.engine"


def test_property_setter_is_ordinal_2(text_source, mini_repo_path):
    s = _snap(text_source, mini_repo_path, "minipkg/models.py")
    assert {"Derived::value", "Derived::value#2", "Derived::Meta::@shell"} <= set(_ids(s))
    setter = next(r for r in s.regions if r.id.endswith("::Derived::value#2"))
    assert setter.kind == "function" and setter.text.startswith("@value.setter\ndef value(self, new: int)")


def test_syntax_error_file_still_cuts(text_source, mini_repo_path):
    with pytest.raises(SyntaxError):
        ast.parse((mini_repo_path / "minipkg/broken.py").read_bytes())
    s = _snap(text_source, mini_repo_path, "minipkg/broken.py")
    assert s.unparsed
    assert _ids(s) == ["@global", "fine_before", "broken", "fine_after"]


def test_crlf_file_is_byte_exact(text_source, mini_repo_path):
    raw = (mini_repo_path / "minipkg/crlf_mod.py").read_bytes()
    assert raw.count(b"\r\n") == raw.count(b"\n") > 10
    s = _snap(text_source, mini_repo_path, "minipkg/crlf_mod.py")
    assert s.content.encode("ascii") == raw
    assert _ids(s) == ["@global", "Window", "Window::@shell", "Window::push", "Window::total", "make_window"]
    assert all("\r" not in r.text for r in s.regions)


def test_non_utf8_files(text_source, mini_repo_path):
    raw = (mini_repo_path / "minipkg/legacy_latin1.py").read_bytes()
    with pytest.raises(UnicodeDecodeError):
        raw.decode("utf-8")
    s = _snap(text_source, mini_repo_path, "minipkg/legacy_latin1.py")
    assert s.encoding == "iso8859-1" and 'GREETING = "café"' in s.content
    assert _ids(s) == ["@global", "greet"]
    u = text_source.snapshot(_p(mini_repo_path, "minipkg/undecodable.py"))
    assert isinstance(u, Unbufferable) and u.reason == "undecodable"


def test_markdown_sections_ignore_fenced_headings(text_source, mini_repo_path):
    s = _snap(text_source, mini_repo_path, "README.md")
    assert _ids(s) == ["@global", "layout", "layout::re-exports", "layout::encodings"]


def test_fixture_bytes_are_protected_from_eol_normalisation(mini_repo_path):
    attrs = (mini_repo_path.parent / ".gitattributes").read_text(encoding="utf-8")
    assert "mini_repo/** -text" in attrs.splitlines()


# --------------------------------------------------------------------------------------------
# FakeTextSource / DiskTextSource
# --------------------------------------------------------------------------------------------


def test_snapshot_is_cached_per_version(text_source, mini_repo_path):
    path = _p(mini_repo_path, "minipkg/api.py")
    v = text_source.version(path)
    assert text_source.snapshot(path) is text_source.snapshot(path)
    assert text_source.set_text(path, "X = 1\n") == v + 1
    assert text_source.snapshot(path).content == "X = 1\n"
    assert text_source.version("/nope.py") is None
    assert text_source.snapshot("/nope.py") == Unbufferable("/nope.py", "missing")
    assert ("version", path) in text_source.calls


def test_builds_are_identical_across_runs_and_orders(make_text_source):
    a, b = make_text_source(), make_text_source()
    order_a = a.paths()
    order_b = b.paths(seed=7)
    assert order_a != order_b and sorted(order_b) == order_a
    snaps_b = {p: b.snapshot(p) for p in order_b}
    assert {p: a.snapshot(p) for p in order_a} == snaps_b


def test_disk_source_sees_changes_behind_its_back(disk_source, mini_repo):
    path = _p(mini_repo, "minipkg/api.py")
    v1 = disk_source.version(path)
    assert disk_source.version(path) == v1
    Path(path).write_text("Y = 2\n", encoding="utf-8")
    assert disk_source.version(path) == v1 + 1
    assert _ids(disk_source.snapshot(path)) == ["@global"]
    Path(path).unlink()
    assert disk_source.version(path) is None


# --------------------------------------------------------------------------------------------
# FakeBuffer
# --------------------------------------------------------------------------------------------


@pytest.fixture
def models(fake_buffer, mini_repo_path):
    return fake_buffer, _p(mini_repo_path, "minipkg/models.py")


def test_two_writers_on_two_methods_of_one_file(models):
    buf, path = models
    ida, idb = f"{path}::Base::describe", f"{path}::Derived::__init__"
    assert buf.claim([ida], A).ok and buf.claim([idb], B).ok
    ra = buf.apply(Edit(ida, TextAnchor('"base:'), '"BASE:'), A)
    rb = buf.apply(Edit(idb, TextAnchor("self._value = value"), "self._value = value * 2"), B)
    assert ra.ok and rb.ok and ra.changed == (ida,) and rb.changed == (idb,)
    text = buf.snapshot(path).content
    assert 'return f"BASE:{self.name}"' in text and "        self._value = value * 2\n" in text
    assert buf.snapshot(path).dirty


def test_locks_conflict_along_the_containment_tree(models):
    buf, path = models
    method, cls = f"{path}::Derived::value", f"{path}::Derived"
    assert buf.claim([method], A).ok
    busy = buf.claim([cls], B)
    assert not busy.ok and busy.code is BufferErrorCode.BUSY and busy.holders[0].node == method
    blocked = buf.apply(ReplaceRegion(method, "def value(self):\n    return 0"), B)
    assert blocked.code is BufferErrorCode.BUSY
    assert buf.claim([f"{path}::Base::describe"], B).ok  # unrelated region is free
    buf.release_owner(A)
    assert buf.claim([cls], B).ok


def test_stale_base_version_is_refused_with_current_text(models):
    buf, path = models
    rid = f"{path}::Leaf::describe"
    view = buf.resolve(rid)
    assert buf.apply(ReplaceRegion(rid, view.text.replace("leaf+", "LEAF+"), base_version=view.version), A).ok
    stale = buf.apply(ReplaceRegion(rid, "def describe(self):\n    return ''", base_version=view.version), A)
    assert stale.code is BufferErrorCode.STALE and "LEAF+" in stale.detail["current_text"]


def test_edit_anchor_outcomes(models):
    buf, path = models
    rid = f"{path}::Derived::__init__"
    assert buf.apply(Edit(rid, TextAnchor("no such text"), "x"), A).code is BufferErrorCode.NOT_FOUND
    amb = buf.apply(Edit(rid, TextAnchor("value"), "v"), A)
    assert amb.code is BufferErrorCode.AMBIGUOUS and amb.detail["count"] == 3
    assert buf.apply(Edit(rid, TextAnchor("value", occurrence=3), "v"), A).ok
    assert "self._value = v\n" in buf.snapshot(path).content


def test_syntax_check_and_allow_invalid(models):
    buf, path = models
    rid = f"{path}::Base::__init__"
    bad = "def __init__(self, name:\n    pass"
    res = buf.apply(ReplaceRegion(rid, bad), A)
    assert res.code is BufferErrorCode.SYNTAX and res.detail["line"] >= 1
    assert buf.apply(ReplaceRegion(rid, bad, allow_invalid=True), A).ok
    assert buf.snapshot(path).unparsed


def test_change_events_and_region_versions(models):
    buf, path = models
    events = []
    unsub = buf.subscribe(events.append)
    rid, sibling = f"{path}::Mixin::describe", f"{path}::Base::describe"
    before = buf.resolve(sibling).version
    res = buf.apply(ReplaceRegion(rid, "def describe(self) -> str:\n    return 'm'\n\ndef extra(self):\n    pass"), A)
    assert res.ok and res.region_versions[rid] == 2 and buf.resolve(sibling).version == before
    (ev,) = events
    kinds = {c.id.partition("::")[2]: c.change for c in ev.changed}
    assert ev.cause == "op" and kinds["Mixin::describe"] == "modified" and kinds["Mixin::extra"] == "added"
    buf.apply(DeleteRegion(f"{path}::Mixin::extra"), A)
    assert {c.id: c.change for c in events[-1].changed}[f"{path}::Mixin::extra"] == "removed"
    assert f"{path}::Mixin::extra" not in {r.id for r in buf.snapshot(path).regions}
    unsub()
    buf.apply(Edit(rid, TextAnchor("'m'"), "'n'"), A)
    assert len(events) == 2 and [o for o, _ in buf.ops] == [A, A, A]


def test_resolve_by_qualname_and_misses(models):
    buf, path = models
    assert buf.resolve(f"{path}::Derived.make").id == f"{path}::Derived::make"
    with pytest.raises(LookupError):
        buf.resolve(f"{path}::Nope")


def test_writes_keep_crlf_and_encoding(fake_buffer, mini_repo_path):
    crlf = _p(mini_repo_path, "minipkg/crlf_mod.py")
    assert fake_buffer.apply(ReplaceRegion(f"{crlf}::make_window", "def make_window():\n    return None"), A).ok
    raw = fake_buffer.bytes_of(crlf)
    assert raw.endswith(b"def make_window():\r\n    return None\r\n") and raw.count(b"\n") == raw.count(b"\r\n")
    lat = _p(mini_repo_path, "minipkg/legacy_latin1.py")
    assert fake_buffer.apply(Edit(f"{lat}::greet", TextAnchor("\u00a7"), "\u00e9\u00e9"), A).ok
    assert fake_buffer.bytes_of(lat).endswith('{name} éé"\n'.encode("latin-1"))
    assert fake_buffer.snapshot(lat).encoding == "iso8859-1"
    fake_buffer.mark_flushed()
    assert not fake_buffer.snapshot(lat).dirty


def test_concurrent_writers_on_disjoint_methods(models):
    buf, path = models
    targets = ["Base::__init__", "Base::describe", "Mixin::describe", "Leaf::describe"]
    errors = []

    def work(i: int, rel: str) -> None:
        owner = Owner("s1", f"a{i}", float(i))
        for n in range(10):
            text = f"def {rel.split('::')[1]}(self, *a):\n    return {i * 100 + n}"
            if not buf.apply(ReplaceRegion(f"{path}::{rel}", text), owner).ok:
                errors.append((rel, n))

    threads = [threading.Thread(target=work, args=(i, r)) for i, r in enumerate(targets)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    content = buf.snapshot(path).content
    for i in range(len(targets)):
        assert f"return {i * 100 + 9}\n" in content

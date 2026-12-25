"""GR0: id grammar round trips (``..``, ``//``, absolute, ``file:line``, Windows case) and model pins."""

from __future__ import annotations

import dataclasses
import itertools

import pytest

from scigent.code_dev.buffer.types import FileSnapshot, RegionId, RegionView, Unbufferable, parse_region_id
from scigent.code_dev.graph import ids
from scigent.code_dev.graph.ids import IdError, IdKind
from scigent.code_dev.graph.model import (
    Edge,
    FileRecord,
    GraphSnapshot,
    Kind,
    Node,
    RegionRef,
    Rel,
    TextSource,
    content_gen,
)

W_ROOT = "C:\\Users\\dev\\repo"
W_PKG = "C:\\Users\\dev\\repo\\pkg"
P_ROOT = "/home/dev/repo"
P_PKG = "/home/dev/repo/pkg"


def wcanon(raw: str, active: str = W_PKG, root: str = W_ROOT) -> str:
    return ids.to_canonical(raw, active, root, windows=True)


def pcanon(raw: str, active: str = P_PKG, root: str = P_ROOT) -> str:
    return ids.to_canonical(raw, active, root, windows=False)


# ---------------------------------------------------------------------------------------------
# Canonical parse / format
# ---------------------------------------------------------------------------------------------

CANONICAL = [
    ("./", IdKind.DIR),
    ("pkg/", IdKind.DIR),
    ("pkg/sub/", IdKind.DIR),
    ("pkg/m.py", IdKind.FILE),
    ("pkg/m.py::@global", IdKind.GLOBAL),
    ("pkg/m.py::f", IdKind.SYMBOL),
    ("pkg/m.py::C", IdKind.SYMBOL),
    ("pkg/m.py::C::@shell", IdKind.SHELL),
    ("pkg/m.py::C::m", IdKind.SYMBOL),
    ("pkg/m.py::C::prop#2", IdKind.SYMBOL),
    ("pkg/m.py::C::Inner::m#3", IdKind.SYMBOL),
    ("pkg/m.py::C::m/inner", IdKind.NESTED),
    ("pkg/m.py::f/inner#2/deeper", IdKind.NESTED),
    ("pkg/m.py::@global/f", IdKind.NESTED),
    ("pkg/m.py::C::@shell/g", IdKind.NESTED),
    ("C:/elsewhere/x.py::f", IdKind.SYMBOL),
    ("C:/elsewhere/", IdKind.DIR),
    ("C:/", IdKind.DIR),
    ("/", IdKind.DIR),
    ("/opt/x.py", IdKind.FILE),
    ("\\\\srv/share/x.py", IdKind.FILE),
    ("ext:numpy.linalg", IdKind.EXTERNAL),
]


@pytest.mark.parametrize(("canon", "kind"), CANONICAL)
def test_parse_format_round_trip(canon: str, kind: IdKind) -> None:
    node = ids.parse(canon)
    assert str(node) == canon
    assert node.kind is kind
    assert ids.parse(str(node)) == node


@pytest.mark.parametrize(
    "bad",
    [
        "",
        " pkg/m.py",
        "pkg//m.py",
        "./pkg/m.py",
        "pkg/../m.py",
        "/pkg/../m.py",
        "c:/lower/drive.py",
        "pkg\\m.py",
        "pkg/m.py::",
        "pkg/m.py::C::::m",
        "pkg/m.py::f#1",
        "pkg/m.py::f#02",
        "pkg/m.py::f#x",
        "pkg/m.py::@global::f",
        "pkg/m.py::C::@shell::m",
        "pkg/m.py::@shell",
        "pkg/m.py::@weird",
        "pkg/m.py::f/@global",
        "pkg/m.py::f/",
        "pkg/::f",
        "ext:",
        "ext:has space",
        "pkg/m.py::f\nx",
    ],
)
def test_parse_rejects_non_canonical(bad: str) -> None:
    with pytest.raises(IdError):
        ids.parse(bad)


def test_is_region_id_is_syntactic() -> None:
    regions = {"pkg/m.py::@global", "pkg/m.py::f", "pkg/m.py::C::@shell", "pkg/m.py::C::m#2"}
    others = {"pkg/m.py", "pkg/", "./", "ext:os", "pkg/m.py::f/inner", "pkg/m.py::@global/f", "not an id::"}
    assert all(ids.is_region_id(r) for r in regions)
    assert not any(ids.is_region_id(o) for o in others)


def test_lexical_parents_and_names() -> None:
    chain = []
    node: ids.NodeId | None = ids.parse("pkg/sub/m.py::C::m/inner")
    while node is not None:
        chain.append(str(node))
        node = node.parent
    assert chain == [
        "pkg/sub/m.py::C::m/inner",
        "pkg/sub/m.py::C::m",
        "pkg/sub/m.py::C",
        "pkg/sub/m.py",
        "pkg/sub/",
        "pkg/",
        "./",
    ]
    assert str(ids.parse("C:/a/b.py").parent) == "C:/a/"
    assert ids.parse("C:/").parent is None
    assert ids.parse("ext:os").parent is None
    assert ids.parse("pkg/m.py::C::prop#2").name == "prop"
    assert ids.parse("pkg/m.py").name == "m.py"
    assert str(ids.parse("pkg/m.py::C::m/inner").region_node) == "pkg/m.py::C::m"
    assert ids.parse("pkg/m.py::C::m").file_id == "pkg/m.py"
    assert ids.parse("pkg/").file_id is None


# ---------------------------------------------------------------------------------------------
# Input -> canonical (Windows)
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "canon"),
    [
        ("m.py", "pkg/m.py"),
        ("m.py::C::m", "pkg/m.py::C::m"),
        ("./m.py::f", "pkg/m.py::f"),
        ("m.py::f#1", "pkg/m.py::f"),  # #1 accepted on input, dropped
        ("m.py::C::prop#2", "pkg/m.py::C::prop#2"),
        ("sub\\n.py::f", "pkg/sub/n.py::f"),  # Windows separators in a relative id
        ("../util/io.py::read", "util/io.py::read"),
        ("sub/../../util/io.py", "util/io.py"),
        (".", "pkg/"),
        ("..", "./"),
        ("../", "./"),
        ("sub/", "pkg/sub/"),
        ("sub\\", "pkg/sub/"),
        ("//", "./"),
        ("//a/b.py::@global", "a/b.py::@global"),
        ("//pkg/m.py", "pkg/m.py"),
        ("//a//b.py", "a/b.py"),  # interior doubled slash normalized
        ("C:\\Users\\dev\\repo\\x.py::f", "x.py::f"),
        ("C:/Users/dev/repo/pkg/m.py:: C", None),  # whitespace inside a segment is refused below
        ("\\\\?\\C:\\Users\\dev\\repo\\x.py", "x.py"),
        ("/Users/dev/repo/k.py", "k.py"),  # rooted without a drive takes the root's drive
        ("../../outside.py", "C:/Users/dev/outside.py"),  # beyond the root: stays absolute
        ("../../..", "C:/Users/"),
        ("../../../../../..", "C:/"),  # '..' stops at the drive, like Linux '/..'
        ("D:\\data\\y.py::f", "D:/data/y.py::f"),
        ("\\\\srv\\share\\q.py", "\\\\srv/share/q.py"),
        ("\\\\?\\UNC\\srv\\share\\q.py", "\\\\srv/share/q.py"),
        ("  m.py  ", "pkg/m.py"),
        ("ext:numpy.linalg", "ext:numpy.linalg"),
        ("m.py::C::m/inner", "pkg/m.py::C::m/inner"),
    ],
)
def test_to_canonical_windows(raw: str, canon: str | None) -> None:
    if canon is None:
        with pytest.raises(IdError):
            wcanon(raw)
        return
    assert wcanon(raw) == canon
    assert ids.parse(canon)  # always canonical


@pytest.mark.parametrize(
    "bad",
    ["", "   ", "::f", "m.py::", "sub/::f", "C:rel.py", "m.py::@nope", "m.py::f::@global", "m.py:12", "pkg\x00"],
)
def test_to_canonical_rejects(bad: str) -> None:
    with pytest.raises(IdError):
        wcanon(bad)


def test_windows_case_insensitive_paths() -> None:
    # A differently-cased spelling of the root still lands inside it; the tail keeps its spelling.
    assert wcanon("c:\\users\\DEV\\Repo\\Pkg\\M.py::Agent::run") == "Pkg/M.py::Agent::run"
    assert wcanon("M.py", active="c:\\USERS\\dev\\repo\\pkg") == "pkg/M.py"
    assert ids.same_id("Pkg/M.py::Agent::run", "pkg/m.py::Agent::run", windows=True)
    assert not ids.same_id("pkg/m.py::Agent::run", "pkg/m.py::agent::run", windows=True)  # symbols keep case
    assert not ids.same_id("Pkg/M.py", "pkg/m.py", windows=False)
    assert ids.id_key("C:/X/Y.py::F", windows=True) == "c:/x/y.py::F"
    assert ids.id_key("ext:NumPy", windows=True) == "ext:NumPy"
    assert ids.render("Pkg/M.py::f", "c:\\users\\dev\\REPO\\pkg", W_ROOT, windows=True) == "M.py::f"


def test_file_line_only_through_with_line() -> None:
    assert ids.to_canonical_with_line("m.py:123", W_PKG, W_ROOT, windows=True) == ("pkg/m.py", 123)
    assert ids.to_canonical_with_line("m.py:12:7", W_PKG, W_ROOT, windows=True) == ("pkg/m.py", 12)
    assert ids.to_canonical_with_line("C:\\Users\\dev\\repo\\a.py:9", W_PKG, W_ROOT, windows=True) == ("a.py", 9)
    assert ids.to_canonical_with_line("../a.py:9", W_PKG, W_ROOT, windows=True) == ("a.py", 9)
    assert ids.to_canonical_with_line("/home/dev/repo/a.py:4", P_PKG, P_ROOT, windows=False) == ("a.py", 4)
    assert ids.to_canonical_with_line("m.py::f", W_PKG, W_ROOT, windows=True) == ("pkg/m.py::f", None)
    with pytest.raises(IdError):
        ids.to_canonical_with_line("m.py:0", W_PKG, W_ROOT, windows=True)
    with pytest.raises(IdError):
        ids.to_canonical_with_line("sub/:3", W_PKG, W_ROOT, windows=True)
    with pytest.raises(IdError, match="code_open"):
        ids.to_canonical("m.py:5", W_PKG, W_ROOT, windows=True)


# ---------------------------------------------------------------------------------------------
# Input -> canonical (POSIX)
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "canon"),
    [
        ("m.py::f", "pkg/m.py::f"),
        ("../util/io.py::read", "util/io.py::read"),
        ("//", "./"),
        ("//a/b.py", "a/b.py"),
        ("/home/dev/repo/x.py::C::m", "x.py::C::m"),
        ("/etc/hosts", "/etc/hosts"),
        ("../../../../..", "/"),
        ("..", "./"),
        ("weird\\name.py", "pkg/weird\\name.py"),  # backslash is an ordinary character on POSIX
    ],
)
def test_to_canonical_posix(raw: str, canon: str) -> None:
    got = pcanon(raw)
    assert got == canon
    if "\\" not in canon:
        assert ids.parse(got)


def test_posix_is_case_sensitive() -> None:
    assert pcanon("/home/dev/REPO/x.py") == "/home/dev/REPO/x.py"  # not under the root on POSIX


# ---------------------------------------------------------------------------------------------
# Render and the round trip
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("canon", "active", "rendered"),
    [
        ("pkg/m.py::C::m", W_PKG, "m.py::C::m"),
        ("util/io.py::read", W_PKG, "../util/io.py::read"),
        ("./", W_PKG, "../"),
        ("pkg/", W_PKG, "./"),
        ("pkg/sub/", W_PKG, "sub/"),
        ("x.py", W_ROOT, "x.py"),
        ("pkg/m.py::f/inner", W_ROOT, "pkg/m.py::f/inner"),
        ("C:/Users/dev/outside.py", W_PKG, "../../outside.py"),
        ("D:/data/y.py::f", W_PKG, "D:/data/y.py::f"),  # other drive renders absolute
        ("\\\\srv/share/q.py", W_PKG, "\\\\srv/share/q.py"),
        ("ext:os.path", W_PKG, "ext:os.path"),
    ],
)
def test_render_windows(canon: str, active: str, rendered: str) -> None:
    assert ids.render(canon, active, W_ROOT, windows=True) == rendered
    assert wcanon(rendered, active=active) == canon


ACTIVE_DIRS_W = [W_ROOT, W_PKG, W_PKG + "\\deep\\er", "C:\\Users\\dev", "C:\\Users\\other\\x", "D:\\elsewhere"]
ACTIVE_DIRS_P = [P_ROOT, P_PKG, P_PKG + "/deep/er", "/home/dev", "/tmp/x", "/"]
SAMPLE_CANON = [c for c, _ in CANONICAL if not c.startswith("\\\\") and c not in ("/", "/opt/x.py")]


@pytest.mark.parametrize(("canon", "active"), list(itertools.product(SAMPLE_CANON, ACTIVE_DIRS_W)))
def test_render_round_trip_windows(canon: str, active: str) -> None:
    rendered = ids.render(canon, active, W_ROOT, windows=True)
    assert ids.to_canonical(rendered, active, W_ROOT, windows=True) == canon


POSIX_CANON = [c for c in SAMPLE_CANON if not c.startswith("C:")] + ["/opt/x.py", "/"]


@pytest.mark.parametrize(("canon", "active"), list(itertools.product(POSIX_CANON, ACTIVE_DIRS_P)))
def test_render_round_trip_posix(canon: str, active: str) -> None:
    rendered = ids.render(canon, active, P_ROOT, windows=False)
    assert ids.to_canonical(rendered, active, P_ROOT, windows=False) == canon


def test_two_agents_two_spellings_one_canonical() -> None:
    canon = "pkg/m.py::Agent::run"
    at_root = ids.render(canon, W_ROOT, W_ROOT, windows=True)
    at_pkg = ids.render(canon, W_PKG, W_ROOT, windows=True)
    assert (at_root, at_pkg) == ("pkg/m.py::Agent::run", "m.py::Agent::run")
    assert wcanon(at_root, active=W_ROOT) == wcanon(at_pkg, active=W_PKG) == canon
    assert wcanon("//" + at_root, active=W_PKG + "\\deep") == canon


def test_outside_root_flag() -> None:
    assert ids.is_outside_root(wcanon("../../outside.py"))
    assert not ids.is_outside_root(wcanon("m.py"))


# ---------------------------------------------------------------------------------------------
# Buffer region ids (absolute form)
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("canon", "rid"),
    [
        ("pkg/m.py::@global", "C:/Users/dev/repo/pkg/m.py::@global"),
        ("pkg/m.py::C::@shell", "C:/Users/dev/repo/pkg/m.py::C::@shell"),
        ("pkg/m.py::C::prop#2", "C:/Users/dev/repo/pkg/m.py::C::prop#2"),
        ("D:/data/y.py::f", "D:/data/y.py::f"),
    ],
)
def test_region_id_round_trip(canon: str, rid: str) -> None:
    assert ids.to_region_id(canon, W_ROOT, windows=True) == rid
    assert parse_region_id(rid).path  # the buffer accepts it
    assert ids.from_region_id(rid, W_ROOT, windows=True) == canon


def test_region_id_nested_maps_to_holding_region_and_posix() -> None:
    assert ids.to_region_id("pkg/m.py::C::m/inner", W_ROOT, windows=True) == "C:/Users/dev/repo/pkg/m.py::C::m"
    assert ids.to_region_id("pkg/m.py::f", P_ROOT, windows=False) == "/home/dev/repo/pkg/m.py::f"
    assert ids.from_region_id("/home/dev/repo/pkg/m.py::f", P_ROOT, windows=False) == "pkg/m.py::f"
    assert ids.from_region_id("c:\\users\\dev\\repo\\M.py::f", W_ROOT, windows=True) == "M.py::f"
    for not_region in ("pkg/m.py", "pkg/", "ext:os"):
        with pytest.raises(IdError):
            ids.to_region_id(not_region, W_ROOT, windows=True)
    with pytest.raises(IdError):
        ids.from_region_id("C:/r/m.py", W_ROOT, windows=True)
    with pytest.raises(IdError):
        ids.from_region_id("C:/Users/dev/repo/README.md::Install / Setup", W_ROOT, windows=True)


# ---------------------------------------------------------------------------------------------
# Model pins
# ---------------------------------------------------------------------------------------------


def test_model_is_immutable_and_deterministic() -> None:
    node = Node("pkg/m.py::f", Kind.FUNCTION, "f", "pkg/m.py::f", (3, 9), "def f()", "", frozenset(), content_gen("x"))
    with pytest.raises(dataclasses.FrozenInstanceError):
        node.name = "g"  # type: ignore[misc]
    assert len(content_gen("def f(): pass")) == 8
    assert content_gen("a") == content_gen("a") != content_gen("b")
    assert content_gen("\udcff")  # lone surrogates (surrogateescape-decoded text) do not raise
    assert {r.value for r in Rel} == {"contains", "imports"}  # Q12: no call/inherit/use edges
    assert Kind.NESTED == "nested" and Kind.SHELL == "shell"


def test_snapshot_lookups() -> None:
    f = Node("pkg/m.py::f", Kind.FUNCTION, "f", "pkg/m.py::f")
    g = Node("pkg/m.py::g", Kind.FUNCTION, "g", "pkg/m.py::g")
    inner = Node("pkg/m.py::f/inner", Kind.NESTED, "inner", "pkg/m.py::f")
    holds_f = Edge("pkg/m.py", "pkg/m.py::f", Rel.CONTAINS)
    holds_inner = Edge("pkg/m.py::f", "pkg/m.py::f/inner", Rel.CONTAINS)
    rec = FileRecord("pkg/m.py", 7, (f, g, inner), (holds_f, holds_inner))
    snap = GraphSnapshot(root="C:/Users/dev/repo", files={"pkg/m.py": rec}, nodes={n.id: n for n in rec.nodes})
    assert snap.node("pkg/m.py::g") is g and snap.file("pkg/m.py") is rec
    assert rec.node("pkg/m.py::f/inner") is inner and rec.node("nope") is None
    assert snap.out_edges("pkg/m.py::f") == (holds_inner,)
    assert snap.out_edges("pkg/m.py::f", Rel.CONTAINS) == (holds_inner,)
    assert snap.out_edges("pkg/m.py::f", Rel.IMPORTS) == ()
    assert snap.out_edges("missing") == ()
    assert not snap.is_partial and GraphSnapshot(root="r", partial=(3, 10)).is_partial
    ref = RegionRef(
        "pkg/m.py::f/inner",
        "pkg/m.py",
        ids.to_region_id("pkg/m.py::f/inner", W_ROOT, windows=True),
        (10, 42),
        content_gen("def inner(): ..."),
    )
    assert ref.region_id.endswith("pkg/m.py::f")


def test_text_source_protocol() -> None:
    class DiskLike:
        def snapshot(self, path: str) -> FileSnapshot | Unbufferable:
            view = RegionView(
                id=RegionId(f"{path}::@global"),
                uid=1,
                kind="global",
                parent=None,
                version=1,
                start_line=1,
                end_line=1,
                text="x = 1",
            )
            return FileSnapshot(path=path, file_version=1, flushed_version=1, regions=(view,), content="x = 1\n")

        def version(self, path: str) -> int | None:
            return 1

    src = DiskLike()
    assert isinstance(src, TextSource)
    assert isinstance(src.snapshot("C:/r/a.py"), FileSnapshot)
    assert not isinstance(object(), TextSource)

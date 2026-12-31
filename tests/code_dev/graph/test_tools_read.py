"""GR7: the graph read tools ``code_open`` / ``code_rel`` / ``code_find`` (plan 04 3.7, section 7 item 7).

Golden outputs over the GR4 ``mini_repo`` (``golden/tools_read.txt``; regenerate with
``SCIGENT_UPDATE_GOLDEN=1`` and review the diff), byte-identical answers across shuffled builds,
buffered-state visibility, caps and paging, no-match / renamed messages, ``scope:`` headers,
detached files, the tool layer (seams, argument checks, authority, hidden hits) and the manifests.
No model calls; fakes only.
"""

from __future__ import annotations

import importlib
import os
from pathlib import Path

import pytest
from support.workspace_views import fixed_view, stub_authority

from scigent.code_dev.graph.render import Caps
from scigent.code_dev.graph.service import GraphService
from scigent.code_dev.interfaces import GRAPH_READ_TOOLS
from scigent.tools.code_dev import tools_read
from scigent.tools.code_dev.tools_read import INVALID_ARGUMENT, GraphReader
from scigent.tools.workspace.file_tools import WORKSPACE_UNAVAILABLE
from scigent.workspace.authority import AccessView
from scigent.workspace.buffer.ids import IdError
from scigent.workspace.errors import ACCESS_CONTRACT_REQUIRED, INVALID_PATH

GOLDEN = Path(__file__).parent / "golden" / "tools_read.txt"
SID = "sess_graph1"

OPEN_CASES: list[tuple] = [
    (".",),
    ("..",),
    ("core",),
    ("models.py",),
    ("models.py", "body", 12),
    ("models.py", "signature"),
    ("models.py::@global",),
    ("models.py::Derived",),
    ("models.py::Derived", "outline"),
    ("models.py::Derived", "signature"),
    ("models.py::Derived", "auto", 5),
    ("models.py::Derived::@shell",),
    ("models.py::Derived::value#2",),
    ("models.py::Derived::Meta::@shell/label",),
    ("models.py:41",),
    ("models.py:2",),
    ("//minipkg/helpers.py::slugify",),
    ("../README.md",),
    ("../README.md::layout::encodings",),
    ("crlf_mod.py::Window::push",),
    ("broken.py",),
    ("undecodable.py",),
    ("legacy_latin1.py::greet",),
    ("ext:json",),
    ("models.py::Derivd",),
    ("nowhere.py",),
]
REL_CASES: list[tuple] = [
    ("models.py::Derived", "children", 1),
    ("models.py::Derived", "children", 2),
    ("models.py::Derived::value", "parent", 1),
    ("models.py::Derived::value", "parent", 3),
    ("models.py::Derived::value", "siblings", 1),
    ("core/", "children", 1),
    ("..", "children", 2),
    ("__init__.py", "imports", 1),
    ("__init__.py", "imports", 2),
    ("models.py::Base", "imports", 1),
    ("helpers.py", "importers", 1),
    ("helpers.py", "importers", 2),
    ("ext:json", "importers", 1),
    ("ext:json", "children", 1),
    ("models.py::Nope", "parent", 1),
]
FIND_CASES: list[tuple] = [
    ("describe", "any"),
    ("Derived::value", "any"),
    ("models.value", "any"),
    ("derived", "any"),
    ("engine", "any"),
    ("engine", "file"),
    ("core/engine.py", "any"),
    ("value", "method"),
    ("run", "any"),
    ("label", "function"),
    ("nope", "any"),
]


def _root(p: Path) -> str:
    return str(p.resolve()).replace("\\", "/")


def _service(src, root: str, seed: int | None = None) -> GraphService:
    return GraphService(root, src, lister=lambda: src.paths(seed), stat=lambda p: None)


def _reader(src, root: str, *, seed: int | None = None, sub: str = "/minipkg", **kw) -> GraphReader:
    return GraphReader(_service(src, root, seed), src, root + sub, **kw)


def _transcript(r: GraphReader) -> str:
    out: list[str] = []
    for case in OPEN_CASES:
        out += [f"### code_open {case!r}", r.open(*case)]
    for case in REL_CASES:
        out += [f"### code_rel {case!r}", r.rel(*case)]
    for case in FIND_CASES:
        out += [f"### code_find {case!r}", r.find(*case)]
    return "\n".join(out) + "\n"


@pytest.fixture(autouse=True)
def _clean_seams(monkeypatch: pytest.MonkeyPatch):
    stub_authority(monkeypatch)
    tools_read.reset()
    yield
    tools_read.reset()


# --------------------------------------------------------------------------------------------
# Golden outputs and determinism
# --------------------------------------------------------------------------------------------


def test_golden_outputs(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    got = _transcript(_reader(make_text_source(root), root))
    if os.environ.get("SCIGENT_UPDATE_GOLDEN") == "1":
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_bytes(got.encode("utf-8"))
    assert GOLDEN.read_bytes().decode("utf-8") == got


def test_deterministic_across_shuffled_builds(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    base = _transcript(_reader(make_text_source(root), root))
    for seed in (1, 7, 42):
        assert _transcript(_reader(make_text_source(root), root, seed=seed)) == base
    assert _transcript(_reader(make_text_source(root), root)) == base  # a fresh second build


def test_every_answer_carries_a_scope_header(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    r = _reader(make_text_source(root), root)
    for case in [c for c in OPEN_CASES if c[0] not in ("ext:json", "models.py::Derivd", "nowhere.py")]:
        assert "scope: graph root .." in r.open(*case).splitlines()[0], case
    for case in REL_CASES[:-1]:
        assert "scope: graph root .." in r.rel(*case).splitlines()[0], case
    assert "scope: graph root .." in r.find("describe").splitlines()[0]


def test_ids_render_relative_to_the_active_directory(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    at_root = _reader(make_text_source(root), root, sub="")
    text = at_root.open("minipkg/models.py::Base::describe")
    assert text.startswith("minipkg/models.py::Base::describe   method   L10-L11")
    assert "scope: graph root ." in text.splitlines()[0]
    deep = _reader(make_text_source(root), root, sub="/minipkg/core")
    assert deep.open("../models.py::Base::describe").startswith("../models.py::Base::describe   method")
    assert "scope: graph root ../.." in deep.find("slugify")


# --------------------------------------------------------------------------------------------
# code_open details
# --------------------------------------------------------------------------------------------


def test_body_is_exact_text_with_file_line_numbers(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    src = make_text_source(root)
    r = _reader(src, root)
    lines = r.open("models.py::Derived::value#2").splitlines()
    assert lines[2:] == [
        "  30 |     @value.setter",
        "  31 |     def value(self, new: int) -> None:",
        "  32 |         self._value = new",
    ]
    # chunked @global: its own lines only, numbered as in the file
    numbers = [int(x.split("|")[0]) for x in r.open("models.py::@global").splitlines()[1:]]
    assert numbers == [1, 2, 3, 4, 5, 12, 13, 17, 18, 43, 44, 48, 49]


def test_buffered_edits_are_visible_and_marked(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    src = make_text_source(root)
    r = _reader(src, root)
    r.graph.build()
    path = root + "/minipkg/models.py"
    text = src.bytes_of(path).decode("utf-8").replace('return "meta"', 'return "META, buffered"')
    src.set_text(path, text, flushed=False)
    got = r.open("models.py::Derived::Meta::@shell/label")
    assert "(buffered, unflushed)" in got.splitlines()[0]
    assert 'return "META, buffered"' in got
    src.mark_flushed(path)
    assert "(buffered, unflushed)" not in r.open("models.py::Derived::Meta::@shell/label")


def test_renamed_id_says_so_and_opens_the_new_one(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    src = make_text_source(root)
    r = _reader(src, root)
    r.graph.build()
    path = root + "/minipkg/models.py"
    src.set_text(path, src.bytes_of(path).decode("utf-8").replace("def register(", "def enroll("))
    got = r.open("models.py::Registry::register")
    assert got.splitlines()[0].startswith("id models.py::Registry::register was renamed to models.py::Registry::enroll")
    assert "models.py::Registry::enroll   method" in got.splitlines()[1]


def test_line_address_and_absolute_and_root_spellings(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    r = _reader(make_text_source(root), root)
    assert r.open("models.py:27").startswith("models.py::Derived::value   method")
    assert r.open("models.py:27:5").startswith("models.py::Derived::value   method")  # grep's :col
    absolute = r.open(root + "/minipkg/models.py::Base")
    assert absolute == r.open("models.py::Base") == r.open("//minipkg/models.py::Base")
    assert r.open("models.py:999").startswith("no node with id models.py:999")


@pytest.mark.skipif(os.name != "nt", reason="NTFS case-insensitivity")
def test_windows_path_part_is_case_insensitive(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    r = _reader(make_text_source(root), root)
    assert r.open("MODELS.PY::Base") == r.open("models.py::Base")
    assert r.open("CORE") == r.open("core/")
    assert "no node with id models.py::base" in r.open("models.py::base")  # symbols keep case


def test_body_cap_lists_children(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    r = _reader(make_text_source(root), root)
    lines = r.open("models.py::Derived", "auto", 3).splitlines()
    assert lines[2:5] == [
        "  19 | class Derived(Mixin, Base):",
        '  20 |     """MRO: Derived, Mixin, Base, object."""',
        "  21 | ",
    ]
    assert lines[5] == "… 21 more lines; open a child id or pass max_lines"
    assert lines[6] == "children:" and "  models.py::Derived::value#2" in lines


def test_directory_tree_pages(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    src = make_text_source(root)
    r = _reader(src, root, caps=Caps(page_entries=5))
    first = r.open(".")
    assert first.splitlines()[-1].startswith("+") and "(page=1)" in first.splitlines()[-1]
    assert r.open(".", "auto", 400, 1) != first
    assert r.open(".", "auto", 400, 99).splitlines()[-1].startswith("page 99 is past the end")


def test_detached_file_outside_the_root(make_text_source, mini_repo_path, tmp_path):
    root = _root(mini_repo_path)
    outside = _root(tmp_path) + "/elsewhere.py"
    src = make_text_source(root)
    src.set_bytes(outside, b"import os\n\n\ndef lonely(x):\n    return x\n")
    r = _reader(src, root)
    got = r.open(outside + "::lonely")
    assert got.splitlines()[0].endswith("scope: this file only; outside graph root ..")
    assert "   5 |     return x" in got
    assert "scope: this file only" in r.rel(outside, "children")
    assert "(none)" in r.rel(outside, "imports")
    assert r.open(_root(tmp_path) + "/missing.py").startswith("no node with id")


def test_reader_rejects_bad_ids_and_enums(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    r = _reader(make_text_source(root), root)
    with pytest.raises(IdError):
        r.open("models.py::")
    with pytest.raises(IdError):
        r.rel("models.py:12", "parent")  # path:line is code_open only
    with pytest.raises(ValueError):
        r.rel("models.py", "callers")  # Q12: no call edges
    with pytest.raises(ValueError):
        r.find("x", "module")


# --------------------------------------------------------------------------------------------
# code_find ranking
# --------------------------------------------------------------------------------------------


def test_find_tiers_and_distance_order(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    src = make_text_source(root)
    path = root + "/minipkg/core/engine.py"
    src.set_text(
        path, src.bytes_of(path).decode("utf-8") + "\n\ndef Describe():\n    pass\n\n\ndef describe_all():\n    pass\n"
    )
    r = _reader(src, root, sub="/minipkg/core")
    ids_ = [ln.split()[0] for ln in r.find("describe").splitlines()[1:]]
    # tier 1 exact (nearer dir first, then id), tier 3 case-insensitive, tier 4 subtoken
    assert ids_ == [
        "../models.py::Base::describe",
        "../models.py::Leaf::describe",
        "../models.py::Mixin::describe",
        "engine.py::Describe",
        "engine.py::describe_all",
    ]


def test_find_pages(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    r = _reader(make_text_source(root), root, caps=Caps(find_results=2))
    first = r.find("describe")
    assert first.splitlines()[-1] == "+1 more (page=1)"
    assert len(r.find("describe", "any", 1).splitlines()) == 2


# --------------------------------------------------------------------------------------------
# The tool layer
# --------------------------------------------------------------------------------------------


class FakeBackend:
    def __init__(self, view: AccessView | None, graph: GraphService | None, src) -> None:
        self.view, self.g, self.src = view, graph, src

    def access_view(self, session_id: str) -> AccessView | None:
        return self.view if session_id == SID else None

    def graph(self, session_id: str) -> GraphService | None:
        return self.g

    def source(self, session_id: str):
        return self.src


def OPEN(*a):  # the registered callables take one args dict (wrap_tool convention)
    return tools_read.code_open(dict(zip(("id", "view", "max_lines", "page"), a, strict=False)))


def REL(*a):
    return tools_read.code_rel(dict(zip(("id", "rel", "depth", "page"), a, strict=False)))


def FIND(*a):
    return tools_read.code_find(dict(zip(("name", "kind", "page"), a, strict=False)))


def _wire(src, root: str, scope_root: str, active: str | None = None) -> GraphService:
    g = _service(src, root)
    act = os.path.normpath(active or scope_root)
    view = fixed_view(SID, scope_root, cur=act)
    tools_read.install(backend=FakeBackend(view, g, src), session_id=lambda: SID)
    return g


def test_tools_refuse_when_unwired():
    assert tools_read.is_stubbed()
    for got in (OPEN("x.py"), REL("x.py", "parent"), FIND("x")):
        assert got["ok"] is False and got["error"] == WORKSPACE_UNAVAILABLE


def test_tools_answer_like_the_reader(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    src = make_text_source(root)
    _wire(src, root, root + "/minipkg")
    r = _reader(src, root)
    assert OPEN("models.py::Derived::value#2") == r.open("models.py::Derived::value#2")
    assert OPEN("models.py:27") == r.open("models.py:27")
    assert REL("models.py::Derived", "children", 2) == r.rel("models.py::Derived", "children", 2)
    assert FIND("engine", "file") == r.find("engine", "file")


def test_tools_check_arguments(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    _wire(make_text_source(root), root, root)
    assert OPEN("x.py", "full")["error"] == INVALID_ARGUMENT
    assert OPEN("x.py", "auto", 0)["error"] == INVALID_ARGUMENT
    assert REL("x.py", "callers")["error"] == INVALID_ARGUMENT
    assert REL("x.py", "parent", 4)["error"] == INVALID_ARGUMENT
    assert FIND("  ")["error"] == INVALID_ARGUMENT
    bad = OPEN("models.py::")
    assert bad["error"] == INVALID_PATH and "not a usable id" in bad["hint"]
    assert REL("minipkg/models.py:3", "parent")["error"] == INVALID_PATH


def test_tools_authorize_the_target_and_hide_unreadable_hits(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    src = make_text_source(root)
    _wire(src, root, root + "/minipkg")  # graph root is the repo; the session owns minipkg/ only
    denied = OPEN("../README.md")
    assert denied["ok"] is False and denied["error"] == ACCESS_CONTRACT_REQUIRED
    assert REL("../scripts/tool.py", "imports")["error"] == ACCESS_CONTRACT_REQUIRED
    got = REL("helpers.py", "importers", 2)
    assert "scripts/tool.py" not in got and got.splitlines()[-1] == "+1 result hidden: outside your access scope"
    assert "README.md" not in FIND("layout")
    assert REL("ext:json", "importers").startswith("importers of ext:json")  # no file to judge


# --------------------------------------------------------------------------------------------
# Manifests
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(GRAPH_READ_TOOLS))
def test_manifest_loads_volatile_capped(name: str) -> None:
    import yaml

    from scigent.tools.format import ToolManifest
    from scigent.tools.inventory import family_for

    path = Path(tools_read.__file__).resolve().parents[1] / "_bundled" / "code_dev" / f"{name}.yaml"
    raw = path.read_bytes()
    assert b"\r\n" not in raw
    m = ToolManifest.from_yaml_file(path)
    assert m.name == name and m.impl == f"scigent.tools.code_dev.tools_read:{name}"
    assert m.volatile is True and m.compute_class == "local"
    assert m.max_result_size_chars is not None and m.max_result_size_chars <= 24_000
    assert yaml.safe_load(raw)["fs_effect"] == "none"
    family_for(m.category)
    module, _, attr = m.impl.partition(":")
    fn = getattr(importlib.import_module(module), attr)
    props = fn.input_schema["properties"]
    assert set(props) <= {"id", "view", "max_lines", "page", "rel", "depth", "name", "kind"}
    for key, allowed in (("view", tools_read.VIEWS), ("rel", tools_read.RELS), ("kind", tools_read.FIND_KINDS)):
        if key in props:
            assert tuple(props[key]["enum"]) == allowed
    assert "callers" not in str(props)  # Q12


def test_render_caps_stay_below_the_manifest_backstop() -> None:
    assert Caps().max_chars < 24_000

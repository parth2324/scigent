"""GR5: import resolution (plan 04 section 3.4, shrunk to imports only by owner decision Q12).

One test per import rule I1-I7 (the module docstring of ``graph/resolve.py``), re-export chains
(hop counts, the cap, cycles), star imports, the IMPORTS edges and the importers index on the
``mini_repo`` fixture, determinism across work orders, file-line mapping, and the dependency sets
the service uses for incremental invalidation. No call edges and no MRO: Q12 removed them.
"""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from scigent.code_dev.graph.model import Rel
from scigent.code_dev.graph.resolve import (
    MAX_HOPS,
    ModuleMap,
    Resolver,
    Target,
    affected_files,
    file_facts,
    importers_index,
    region_lines,
    resolve_all,
    source_roots_from_pyproject,
    stems_for_file,
)
from scigent.workspace.buffer.types import FileSnapshot

REPO = Path(__file__).resolve().parents[3]


def _root(p: Path) -> str:
    return str(p.resolve()).replace("\\", "/")


def _facts(src, root: str) -> dict:
    out = {}
    for path in src.paths():
        if path.startswith(root + "/"):
            out[path[len(root) + 1 :]] = file_facts(src.snapshot(path), root)
    return out


@pytest.fixture
def mini(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    facts = _facts(make_text_source(root), root)
    mm = ModuleMap.build(facts)
    return mm, facts, resolve_all(mm, facts)


@pytest.fixture
def repo(make_text_source, tmp_path):
    """``repo({"rel/path.py": "source"}, pyproject=None)`` -> (modmap, facts, resolutions, resolver)."""

    def make(files: dict[str, str], pyproject: str | None = None):
        root = _root(tmp_path / "r")
        src = make_text_source(files={f"{root}/{k}": v.encode() for k, v in files.items()})
        facts = _facts(src, root)
        mm = ModuleMap.build(facts, pyproject)
        return mm, facts, resolve_all(mm, facts), Resolver(mm, facts.get)

    return make


def _names(res, file_id: str) -> dict[str, Target]:
    return {n: t for rec in res[file_id].imports for n, _, t in rec.names}


# --------------------------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------------------------


def test_i1_plain_import_targets_full_module_and_binds_top_package(repo):
    _, _, res, r = repo(
        {
            "a/__init__.py": "",
            "a/b/__init__.py": "",
            "a/b/c.py": "X = 1\n",
            "m.py": "import a.b.c\nimport a.b.c as abc\n",
        }
    )
    recs = res["m.py"].imports
    assert [x.target.id for x in recs] == ["a/b/c.py", "a/b/c.py"]
    assert res["m.py"].bindings["a"] == Target("a/__init__.py", "module")
    assert res["m.py"].bindings["abc"] == Target("a/b/c.py", "module")
    assert r.resolve_expr("m.py", "a.b.c.X") == Target("a/b/c.py::@global", "variable", "X")
    assert [e.dst for e in res["m.py"].edges] == ["a/b/c.py"]
    assert res["m.py"].edges[0].lines == (1, 2)


def test_i2_lookup_order_package_py_stub_namespace(repo):
    mm, _, res, _ = repo(
        {
            "both.py": "",
            "both/__init__.py": "",
            "mod.py": "",
            "mod.pyi": "",
            "stubonly.pyi": "",
            "ns/sub.py": "",
            "plain.py": "",
            "m.py": "import both, mod, stubonly, ns, ns.sub, plain.child\n",
        }
    )
    ids = [x.target.id for x in res["m.py"].imports]
    assert ids == ["both/__init__.py", "mod.py", "stubonly.pyi", "ns/", "ns/sub.py", "ext:plain.child"]
    assert mm.module_at("nothing") is None


def test_i2_source_roots_src_layout_and_pyproject(repo):
    mm, _, res, _ = repo(
        {
            "src/pkg/__init__.py": "",
            "lib/other/__init__.py": "",
            "app.py": "import pkg\nimport other\n",
        },
        pyproject='[tool.setuptools.packages.find]\nwhere = ["lib"]\n',
    )
    assert mm.source_roots == ("", "src", "lib")
    assert [x.target.id for x in res["app.py"].imports] == ["src/pkg/__init__.py", "lib/other/__init__.py"]
    assert mm.module_name("src/pkg/__init__.py") == "pkg"
    assert mm.module_name("app.py") == "app"


def test_i3_relative_imports_by_path_and_beyond_root(repo):
    _, _, res, _ = repo(
        {
            "p/__init__.py": "",
            "p/q/__init__.py": "from .. import util\nfrom ....x import y\n",
            "p/q/leaf.py": "from . import sib\nfrom .sib import S\nfrom ..util import U\n",
            "p/q/sib.py": "class S: pass\n",
            "p/util.py": "U = 1\n",
        }
    )
    init = res["p/q/__init__.py"].imports
    assert init[0].target.id == "p/__init__.py"
    assert init[0].names[0][2] == Target("p/util.py", "module")
    assert init[1].target.detail == "beyond_root" and not init[1].target.resolved
    leaf = _names(res, "p/q/leaf.py")
    assert leaf["sib"] == Target("p/q/sib.py", "module")
    assert leaf["S"] == Target("p/q/sib.py::S", "class")
    assert leaf["U"] == Target("p/util.py::@global", "variable", "U")


def test_i4_re_export_chain_hops_submodule_and_missing(mini):
    _, _, res = mini
    tool = _names(res, "scripts/tool.py")
    engine = tool["Engine"]
    assert engine.id == "minipkg/core/engine.py::Engine" and engine.kind == "class"
    assert engine.via == ("minipkg/__init__.py", "minipkg/api.py", "minipkg/core/__init__.py")
    assert engine.hops == 3
    assert tool["slugify"] == Target("minipkg/helpers.py::slugify", "function", via=("minipkg/__init__.py",))
    # a package __init__ importing its own submodule goes straight to the submodule
    assert _names(res, "minipkg/__init__.py")["models"] == Target("minipkg/models.py", "module")


def test_i4_missing_name_and_unparsed_module(repo):
    _, _, res, _ = repo(
        {"a.py": "X = 1\n", "b.py": "from a import X, nope\n", "pkg/__init__.py": "", "c.py": "from pkg import ghost\n"}
    )
    b = _names(res, "b.py")
    assert b["X"].resolved and b["nope"] == Target("a.py", "unresolved", "nope", (), "missing_name")
    assert _names(res, "c.py")["ghost"].detail == "missing_name"
    assert res["b.py"].unresolved == 1


def test_i5_star_with_all_without_all_and_dynamic(repo):
    _, _, res, r = repo(
        {
            "lit.py": "__all__ = ['A']\nA = 1\nB = 2\n",
            "pub.py": "A = 1\n_hidden = 2\ndef f(): pass\n",
            "dyn.py": "__all__ = make()\nA = 1\n",
            "use.py": "from lit import *\nfrom pub import *\n",
            "use_dyn.py": "from dyn import *\n",
            "reexp.py": "from use_dyn import A\n",
        }
    )
    stars = [x.star for x in res["use.py"].imports]
    assert stars == [("A",), ("A", "f")]
    # later star wins for A (pub), both visible
    assert res["use.py"].bindings["A"] == Target("pub.py::@global", "variable", "A")
    assert res["use.py"].bindings["f"].id == "pub.py::f"
    assert "B" not in res["use.py"].bindings and "_hidden" not in res["use.py"].bindings
    assert res["use_dyn.py"].imports[0].star is None
    assert _names(res, "reexp.py")["A"].detail == "star_unknown"
    assert r.exports("lit.py") == ("A",)


def test_i6_external_modules_and_names(mini):
    _, _, res = mini
    eng = res["minipkg/core/engine.py"]
    assert {e.dst for e in eng.edges if e.dst.startswith("ext:")} == {"ext:json", "ext:os.path"}
    assert eng.bindings["osp"] == Target("ext:os.path", "external")
    assert res["minipkg/models.py"].bindings["OrderedDict"] == Target("ext:collections", "external", "OrderedDict")


def test_i7_precedence(repo):
    _, _, res, _ = repo(
        {
            "x.py": "def f(): pass\nclass K: pass\n",
            "m.py": (
                "from x import *\n"
                "from x import f\n"
                "from x import K as f2\n"
                "f2 = 3\n"
                "try:\n    from x import K as g\nexcept ImportError:\n    def g(): pass\n"
                "from x import f as h\nfrom x import K as h\n"
                "def f(): pass\n"
                "def f(): return 2\n"
            ),
        }
    )
    b = res["m.py"].bindings
    assert b["f"] == Target("m.py::f#2", "function")  # region def beats import; later #k wins
    assert b["f2"] == Target("x.py::K", "class")  # explicit import beats assignment
    assert b["g"] == Target("x.py::K", "class")  # import beats a conditional def in @global
    assert b["h"] == Target("x.py::K", "class")  # later import line wins
    assert b["K"] == Target("x.py::K", "class")  # star fills what nothing else binds


# --------------------------------------------------------------------------------------------
# Chains: cap and cycles
# --------------------------------------------------------------------------------------------


def _chain(n: int) -> dict[str, str]:
    files = {"m0.py": "def target(): pass\n"}
    for i in range(1, n + 1):
        files[f"m{i}.py"] = f"from m{i - 1} import target\n"
    files["use.py"] = f"from m{n} import target\n"
    return files


def test_chain_cap_at_max_hops(repo):
    _, _, res, _ = repo(_chain(MAX_HOPS))
    ok = _names(res, "use.py")["target"]
    assert ok.id == "m0.py::target" and ok.hops == MAX_HOPS
    _, _, res, _ = repo(_chain(MAX_HOPS + 1))
    deep = _names(res, "use.py")["target"]
    assert deep.detail == "too_deep" and deep.id == "m0.py::target" and not deep.resolved


def test_cycles_are_unresolved_and_order_independent(repo):
    files = {
        "a.py": "from b import x\nfrom b import *\n",
        "b.py": "from a import x\nfrom a import *\n",
        "c.py": "from a import x\n",
    }
    mm, facts, res, _ = repo(files)
    assert _names(res, "c.py")["x"].detail == "cycle"
    for seed in range(5):
        order = sorted(facts)
        random.Random(seed).shuffle(order)
        assert resolve_all(mm, facts, order) == res
    # one resolver, different query orders, same answers
    r1, r2 = Resolver(mm, facts.get), Resolver(mm, facts.get)
    first = [r1.resolve_file(f) for f in ("a.py", "b.py", "c.py")]
    second = [r2.resolve_file(f) for f in ("c.py", "b.py", "a.py")][::-1]
    assert first == second


# --------------------------------------------------------------------------------------------
# Scopes, records, lines
# --------------------------------------------------------------------------------------------


def test_local_and_class_imports_make_records_and_edges_not_bindings(repo):
    _, _, res, _ = repo(
        {
            "dep.py": "",
            "m.py": "class C:\n    import dep as d\n\n    def go(self):\n        from dep import thing\n",
        }
    )
    m = res["m.py"]
    assert sorted(x.scope for x in m.imports) == ["class", "local"]
    assert [x.line for x in m.imports] == [2, 5]
    assert "d" not in m.bindings and "thing" not in m.bindings
    assert [(e.dst, e.lines) for e in m.edges] == [("dep.py", (2, 5))]


def test_mini_repo_edges_golden(mini):
    _, _, res = mini
    edges = {f: [(e.dst, e.lines) for e in r.edges] for f, r in res.items() if r.edges}
    assert edges == {
        "minipkg/__init__.py": [("minipkg/api.py", (4,)), ("minipkg/helpers.py", (5,)), ("minipkg/models.py", (3, 6))],
        "minipkg/api.py": [("minipkg/core/__init__.py", (3,))],
        "minipkg/consumer.py": [
            ("minipkg/__init__.py", (5,)),
            ("minipkg/core/engine.py", (3,)),
            ("minipkg/helpers.py", (6,)),
            ("minipkg/models.py", (5,)),
        ],
        "minipkg/core/__init__.py": [("minipkg/core/engine.py", (1,))],
        "minipkg/core/engine.py": [("ext:json", (3,)), ("ext:os.path", (4,)), ("minipkg/helpers.py", (6,))],
        "minipkg/helpers.py": [("ext:functools", (3, 12)), ("ext:re", (4,)), ("ext:time", (5,))],
        "minipkg/models.py": [("ext:collections", (3,))],
        "scripts/tool.py": [("ext:sys", (3,)), ("minipkg/__init__.py", (6,)), ("minipkg/models.py", (5,))],
    }
    assert all(e.rel == Rel.IMPORTS and e.conf == "exact" for r in res.values() for e in r.edges)
    idx = importers_index(res)
    assert idx["minipkg/helpers.py"] == ("minipkg/__init__.py", "minipkg/consumer.py", "minipkg/core/engine.py")
    assert idx["minipkg/models.py"] == ("minipkg/__init__.py", "minipkg/consumer.py", "scripts/tool.py")
    # undecodable and syntax-error files resolve to nothing and never raise
    assert res["minipkg/undecodable.py"].imports == () and res["minipkg/broken.py"].edges == ()


def test_mini_repo_deterministic_across_orders(mini):
    mm, facts, res = mini
    order = sorted(facts)
    random.Random(7).shuffle(order)
    assert resolve_all(mm, facts, order) == res
    assert list(res) == sorted(res)


def test_region_lines_map_every_region_text_line(text_source):
    checked = 0
    for path in text_source.paths():
        snap = text_source.snapshot(path)
        if not isinstance(snap, FileSnapshot) or not path.endswith(".py"):
            continue
        file_lines = snap.content.splitlines()
        for r in snap.regions:
            if r.kind == "class":
                continue
            lines = region_lines(snap)[r.id]
            assert lines is not None, r.id
            for text, n in zip(r.text.split("\n"), lines, strict=True):
                assert file_lines[n - 1].strip() == text.strip()
                checked += 1
    assert checked > 100


def test_resolve_expr(mini, make_text_source):
    mm, facts, _ = mini
    r = Resolver(mm, facts.get)
    assert r.resolve_expr("minipkg/consumer.py", "models.Leaf") == Target(
        "minipkg/models.py::Leaf", "class", via=("minipkg/__init__.py",)
    )
    assert r.resolve_expr("minipkg/consumer.py", "eng.run_engine").id == "minipkg/core/engine.py::run_engine"
    assert r.resolve_expr("minipkg/models.py", "Derived.Meta") == Target("minipkg/models.py::Derived::Meta", "class")
    assert r.resolve_expr("minipkg/models.py", "Derived.make").kind == "function"
    assert r.resolve_expr("minipkg/models.py", "object") == Target("ext:builtins", "external", "object")
    assert r.resolve_expr("minipkg/models.py", "Base.nope.x").detail == "attribute"
    assert r.resolve_expr("minipkg/core/engine.py", "osp.basename") == Target("ext:os.path", "external", "basename")
    assert r.lookup("scripts/tool.py", "Engine").hops == 3


# --------------------------------------------------------------------------------------------
# Incremental support
# --------------------------------------------------------------------------------------------


def test_deps_and_invalidation_match_fresh_build(make_text_source, mini_repo):
    root = _root(mini_repo)
    src = make_text_source(mini_repo)
    facts = _facts(src, root)
    mm = ModuleMap.build(facts)
    resolver = Resolver(mm, facts.get)
    before = {f: resolver.resolve_file(f) for f in sorted(facts)}
    assert "minipkg/core/engine.py" in before["scripts/tool.py"].deps
    assert "minipkg/api.py" in before["scripts/tool.py"].deps

    engine = f"{root}/minipkg/core/engine.py"
    text = src.snapshot(engine).content.replace("class Engine:", "class Motor:")
    src.set_text(engine, text)
    facts["minipkg/core/engine.py"] = file_facts(src.snapshot(engine), root)
    hit = affected_files(before, changed=["minipkg/core/engine.py"])
    assert {"scripts/tool.py", "minipkg/__init__.py", "minipkg/api.py", "minipkg/core/__init__.py"} <= set(hit)
    assert "minipkg/models.py" not in hit

    resolver.invalidate(["minipkg/core/engine.py"])
    after = {f: resolver.resolve_file(f) for f in sorted(facts)}
    assert after == resolve_all(mm, facts)
    assert _names(after, "scripts/tool.py")["Engine"].detail == "missing_name"


def test_added_file_hits_recorded_probes(repo, make_text_source, tmp_path):
    files = {"pkg/__init__.py": "", "use.py": "import pkg.extra\nfrom pkg import late\n"}
    mm, facts, res, _ = repo(files)
    assert res["use.py"].imports[0].target.id == "ext:pkg.extra"
    assert stems_for_file("pkg/extra.py") == ("pkg/extra", "pkg")
    assert affected_files(res, added_or_removed=["pkg/extra.py"]) == ("use.py",)
    assert affected_files(res, added_or_removed=["pkg/late/__init__.py"]) == ("use.py",)
    assert affected_files(res, added_or_removed=["other.py"]) == ()

    mm2, _, res2, _ = repo({**files, "pkg/extra.py": "", "pkg/late.py": ""})
    assert res2["use.py"].imports[0].target.id == "pkg/extra.py"
    assert _names(res2, "use.py")["late"] == Target("pkg/late.py", "module")


def test_pyproject_roots_parsing():
    assert source_roots_from_pyproject(None) == ()
    assert source_roots_from_pyproject("not [toml") == ()
    assert source_roots_from_pyproject('[tool.setuptools.package-dir]\n"" = "src"\n') == ("src",)
    assert source_roots_from_pyproject('[tool.hatch.build.targets.wheel]\npackages = ["src/foo"]\n') == ("src",)
    assert source_roots_from_pyproject('[tool.poetry]\npackages = [{include = "x", from = "lib"}]\n') == ("lib",)
    assert source_roots_from_pyproject('[tool.setuptools.packages.find]\nwhere = ["../escape"]\n') == ()


def test_real_package_resolves_its_own_absolute_imports(make_text_source):
    """A focused slice of this repo: every ``scigent.code_dev`` import inside it resolves."""
    root = _root(REPO)
    base = REPO / "scigent" / "code_dev"
    files = {_root(p): p.read_bytes() for p in sorted(base.rglob("*.py")) if "__pycache__" not in p.parts}
    for p in (REPO / "scigent" / "__init__.py",):
        files[_root(p)] = p.read_bytes()
    facts = _facts(make_text_source(files=files), root)
    res = resolve_all(ModuleMap.build(facts), facts)
    bad = [
        (f, rec.module, n, t.detail)
        for f, r in res.items()
        for rec in r.imports
        if rec.module.startswith("scigent.code_dev")
        for n, _, t in rec.names
        if not t.resolved
    ]
    assert bad == []
    assert importers_index(res)["scigent/code_dev/graph/model.py"]

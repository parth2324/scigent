"""GR6: incremental graph maintenance (plan 04 sections 3.5, 3.9; plan section 6 row GR6).

Acceptance: 200 seeded edits applied incrementally give exactly the graph a from-scratch build of
the same text gives; generation self-heal after a missed change event. Also: the build is
independent of enumeration order, body edits re-resolve only their own file, the alias table,
sweep, lazy/partial build, detached files, resolve/innermost and the failure flags.

Q12 scope: containment, names and imports only; there are no call edges to check.
"""

from __future__ import annotations

import random
import re
import threading
from pathlib import Path

import pytest

from scigent.code_dev.graph.model import Kind, Rel
from scigent.code_dev.graph.resolve import Resolver
from scigent.code_dev.graph.service import GraphService, subtokens
from scigent.workspace.buffer.ids import GraphRefError, content_gen
from scigent.workspace.buffer.types import (
    ChangeEvent,
    DeleteRegion,
    Edit,
    RegionChange,
    ReplaceRegion,
    TextAnchor,
    region_id,
)
from scigent.workspace.interfaces import Owner

A = Owner("s1", None, 1.0)


def _root(p: Path) -> str:
    return str(p.resolve()).replace("\\", "/")


def _no_stat(_path: str) -> None:
    return None


def _service(src, root: str, **kw) -> GraphService:
    kw.setdefault("lister", src.paths)
    kw.setdefault("stat", _no_stat)
    return GraphService(root, src, **kw)


def _digest(snap) -> tuple:
    """Everything a from-scratch build must reproduce (not generation, partial or aliases)."""
    return (
        dict(snap.files),
        dict(snap.nodes),
        dict(snap.importers),
        dict(snap.defs_by_name),
        dict(snap.dir_children),
        dict(snap.folded),
    )


def _assert_same(inc, fresh, label: str = "") -> None:
    a, b = _digest(inc), _digest(fresh)
    names = ("files", "nodes", "importers", "defs_by_name", "dir_children", "folded")
    for name, x, y in zip(names, a, b, strict=True):
        if x != y:
            keys = sorted(set(x) ^ set(y)) or sorted(k for k in x if x[k] != y.get(k))
            pytest.fail(f"{label}: incremental {name} differ from scratch at {keys[:5]}")


@pytest.fixture
def mini(make_text_source, mini_repo_path):
    root = _root(mini_repo_path)
    src = make_text_source(root)
    return root, src


# --------------------------------------------------------------------------------------------
# Seeded random edits
# --------------------------------------------------------------------------------------------

_DEF_RE = re.compile(r"^([ \t]*)(?:async[ \t]+)?def[ \t]+(\w+)\(", re.M)
_TOP_DEF_RE = re.compile(r"^def[ \t]+\w+\(.*?(?=^\S|\Z)", re.M | re.S)


class Editor:
    """Random source edits on a FakeTextSource: body edits, renames, new and deleted defs,
    nested defs, syntax breaks and fixes, import changes, added and removed files, Markdown."""

    def __init__(self, src, root: str, seed: int) -> None:
        self.src, self.root, self.rng = src, root, random.Random(seed)
        self.k = 0
        self.added: list[str] = []

    def _py(self) -> list[str]:
        return [p for p in self.src.paths() if p.endswith(".py") and self._text(p) is not None]

    def _text(self, path: str) -> str | None:
        return self.src._text_or_none(path)

    def step(self) -> tuple[str, list[str]]:
        """Apply one edit; returns (op name, touched paths)."""
        self.k += 1
        ops = [
            "body",
            "body",
            "rename",
            "add_def",
            "delete_def",
            "nested",
            "break",
            "fix",
            "import",
            "add_file",
            "remove_file",
            "md",
            "flush",
        ]
        while True:
            op = self.rng.choice(ops)
            touched = getattr(self, f"op_{op}")()
            if touched is not None:
                return op, touched

    def _pick_def(self):
        for _ in range(8):
            path = self.rng.choice(self._py())
            text = self._text(path)
            defs = list(_DEF_RE.finditer(text))
            if defs:
                return path, text, self.rng.choice(defs)
        return None

    def op_body(self):
        hit = self._pick_def()
        if hit is None:
            return None
        path, text, m = hit
        eol = text.find("\n", m.end())
        eol = len(text) if eol < 0 else eol
        ins = f"\n{m.group(1)}    _v{self.k} = {self.k}"
        self.src.set_text(path, text[:eol] + ins + text[eol:], flushed=False)
        return [path]

    def op_rename(self):
        hit = self._pick_def()
        if hit is None:
            return None
        path, text, m = hit
        a, b = m.span(2)
        self.src.set_text(path, text[:a] + f"{m.group(2)}_r{self.k}" + text[b:], flushed=False)
        return [path]

    def op_add_def(self):
        path = self.rng.choice(self._py())
        text = self._text(path)
        add = f"\n\ndef added_{self.k}(x):\n    return x + {self.k}\n"
        self.src.set_text(path, text.rstrip("\n") + add, flushed=False)
        return [path]

    def op_delete_def(self):
        path = self.rng.choice(self._py())
        text = self._text(path)
        blocks = list(_TOP_DEF_RE.finditer(text))
        if not blocks:
            return None
        m = self.rng.choice(blocks)
        self.src.set_text(path, text[: m.start()] + text[m.end() :], flushed=False)
        return [path]

    def op_nested(self):
        hit = self._pick_def()
        if hit is None:
            return None
        path, text, m = hit
        eol = text.find("\n", m.end())
        eol = len(text) if eol < 0 else eol
        ind = m.group(1) + "    "
        ins = f"\n{ind}def inner_{self.k}():\n{ind}    return {self.k}"
        self.src.set_text(path, text[:eol] + ins + text[eol:], flushed=False)
        return [path]

    def op_break(self):
        path = self.rng.choice(self._py())
        text = self._text(path)
        self.src.set_text(path, text.rstrip("\n") + f"\n\ndef broken_{self.k}(:\n    pass\n", flushed=False)
        return [path]

    def op_fix(self):
        for path in self._py():
            text = self._text(path)
            fixed = re.sub(r"\n\ndef broken_\d+\(:\n    pass\n", "\n", text)
            if fixed != text:
                self.src.set_text(path, fixed, flushed=False)
                return [path]
        return None

    def op_import(self):
        pkg = [p for p in self._py() if "/minipkg/" in p]
        path = self.rng.choice(pkg)
        line = self.rng.choice(
            [
                "import json\n",
                "from . import helpers\n",
                f"from .models import Base as B{self.k}\n",
                "from .core import engine\n",
                "from .missing_mod import nothing\n",
                "from .api import *\n",
            ]
        )
        self.src.set_text(path, line + self._text(path), flushed=False)
        return [path]

    def op_add_file(self):
        if self.rng.random() < 0.3:
            path = f"{self.root}/minipkg/sub_{self.k}/__init__.py"
            body = f"from ..helpers import slugify\n\n\ndef s{self.k}():\n    return slugify('x')\n"
        else:
            path = f"{self.root}/minipkg/gen_{self.k}.py"
            body = f"from .models import Base\nfrom . import helpers\n\n\nclass G{self.k}(Base):\n    def m(self):\n        return {self.k}\n"
        self.src.set_bytes(path, body.encode())
        self.added.append(path)
        if self.rng.random() < 0.5:  # and make an existing module import it
            target = f"{self.root}/minipkg/consumer.py"
            mod = path.rsplit("/", 2)[-2] if path.endswith("__init__.py") else path.rsplit("/", 1)[-1][:-3]
            self.src.set_text(target, f"from . import {mod}\n" + self._text(target), flushed=False)
            return [path, target]
        return [path]

    def op_remove_file(self):
        pool = [p for p in self.added if p in self.src.paths()] or [f"{self.root}/minipkg/api.py"]
        path = self.rng.choice(pool)
        if path not in self.src.paths():
            return None
        self.src.delete(path)
        return [path]

    def op_md(self):
        path = f"{self.root}/README.md"
        self.src.set_text(path, self._text(path) + f"\n## Added {self.k}\n\ntext {self.k}\n", flushed=False)
        return [path]

    def op_flush(self):
        path = self.rng.choice(self._py())
        self.src.mark_flushed(path)
        return [path]


def _deliver(g: GraphService, src, paths: list[str], how: str) -> None:
    if how == "refresh":
        g.refresh(paths)
    elif how == "event":
        for p in paths:
            g.on_change(ChangeEvent(p, src.version(p) or 0, (), "op"))
    elif how == "sweep":
        assert not g.sweep(force=True).skipped
    else:  # missed event, healed by a read naming the files
        g.snapshot(heal=[g.file_id(p) for p in paths])


def test_200_seeded_edits_incremental_equals_from_scratch(mini):
    root, src = mini
    g = _service(src, root)
    g.build()
    ed = Editor(src, root, seed=20261224)
    rng = random.Random(7)
    seen: set[str] = set()
    for i in range(200):
        op, paths = ed.step()
        seen.add(op)
        how = rng.choice(["refresh", "refresh", "event", "sweep", "heal"])
        if op in ("add_file", "remove_file") and how == "heal":
            how = "sweep"  # self-heal is for known files; adds/removes need enumeration
        _deliver(g, src, paths, how)
        fresh = _service(src, root).build()
        _assert_same(g.snapshot(), fresh, f"edit {i} ({op} via {how})")
    assert {"body", "rename", "add_def", "delete_def", "break", "fix", "add_file", "remove_file"} <= seen


def test_batched_edits_then_one_refresh(mini):
    root, src = mini
    g = _service(src, root)
    g.build()
    ed = Editor(src, root, seed=99)
    for _ in range(10):
        touched: list[str] = []
        for _ in range(4):
            touched += ed.step()[1]
        g.refresh(touched)
        _assert_same(g.snapshot(), _service(src, root).build(), "batch")


def test_fake_buffer_ops_through_subscription(make_fake_buffer, mini_repo_path):
    root = _root(mini_repo_path)
    buf = make_fake_buffer(root)
    g = _service(buf, root)
    g.build()
    buf.subscribe(g.on_change)
    models = f"{root}/minipkg/models.py"
    gen_before = g.snapshot().nodes["minipkg/models.py::Base::describe"].gen
    r = buf.apply(
        Edit(region_id(models, "Base", "describe"), TextAnchor("return"), "x = 1\n    return"),
        A,
    )
    assert r.ok
    snap = g.snapshot()
    assert snap.nodes["minipkg/models.py::Base::describe"].gen != gen_before
    _assert_same(snap, _service(buf, root).build(), "edit")
    view = buf.resolve(region_id(models, "Leaf", "describe"))
    assert buf.apply(ReplaceRegion(view.id, view.text.replace("describe", "explain", 1)), A).ok
    snap = g.snapshot()
    assert "minipkg/models.py::Leaf::explain" in snap.nodes
    assert "minipkg/models.py::Leaf::describe" not in snap.nodes
    assert snap.aliases["minipkg/models.py::Leaf::describe"] == "minipkg/models.py::Leaf::explain"
    _assert_same(snap, _service(buf, root).build(), "rename")
    assert buf.apply(DeleteRegion(region_id(models, "Registry", "register")), A).ok
    _assert_same(g.snapshot(), _service(buf, root).build(), "delete")


# --------------------------------------------------------------------------------------------
# Build
# --------------------------------------------------------------------------------------------


def test_build_independent_of_enumeration_order(mini):
    root, src = mini
    base = _digest(_service(src, root).build())
    for seed in (1, 2, 3):
        order = src.paths(seed=seed)
        assert _digest(_service(src, root, lister=lambda o=order: o).build()) == base


def test_build_shape_on_mini_repo(mini):
    root, src = mini
    snap = _service(src, root).build()
    assert not hasattr(snap, "callers")  # Q12: no call edges, so no caller index
    assert snap.partial is None
    assert snap.dir_children["./"] == ("minipkg/", "scripts/", "README.md")
    assert snap.children("minipkg/models.py::Derived") == (
        "minipkg/models.py::Derived::@shell",
        "minipkg/models.py::Derived::__init__",
        "minipkg/models.py::Derived::value",
        "minipkg/models.py::Derived::value#2",
        "minipkg/models.py::Derived::make",
        "minipkg/models.py::Derived::Meta",
    )
    assert snap.parent("minipkg/models.py::Derived::value#2") == "minipkg/models.py::Derived"
    assert snap.parent("minipkg/models.py::Base") == "minipkg/models.py"
    assert snap.parent("minipkg/models.py") == "minipkg/"
    assert snap.parent("minipkg/") == "./"
    assert snap.parent("./") is None
    assert snap.children("minipkg/helpers.py::traced") == ("minipkg/helpers.py::traced/wrapper",)
    kinds = {n.id: n.kind for n in snap.nodes.values()}
    assert kinds["minipkg/models.py::Derived::value#2"] is Kind.METHOD
    assert kinds["minipkg/models.py::Derived::Meta"] is Kind.CLASS
    assert kinds["minipkg/helpers.py::slugify"] is Kind.FUNCTION
    assert kinds["minipkg/helpers.py::traced/wrapper"] is Kind.NESTED
    assert kinds["minipkg/"] is Kind.DIR
    assert "section" in snap.nodes["README.md::layout"].flags
    assert {e.rel for r in snap.files.values() for e in r.out_edges} == {Rel.CONTAINS, Rel.IMPORTS}
    assert snap.imported_by("minipkg/helpers.py") == (
        "minipkg/__init__.py",
        "minipkg/consumer.py",
        "minipkg/core/engine.py",
    )
    assert [e.dst for e in snap.imports("minipkg/core/engine.py")] == [
        "ext:json",
        "ext:os.path",
        "minipkg/helpers.py",
    ]
    assert snap.files["minipkg/undecodable.py"].flags == {"unparsed", "unparsed:undecodable"}
    assert "syntax_error" in snap.files["minipkg/broken.py"].flags
    derived = snap.nodes["minipkg/models.py::Derived"]
    assert derived.sig.startswith("class Derived")


def test_name_lookup_exact_and_subtoken(mini):
    root, src = mini
    snap = _service(src, root).build()
    assert snap.lookup("describe") == (
        "minipkg/models.py::Base::describe",
        "minipkg/models.py::Leaf::describe",
        "minipkg/models.py::Mixin::describe",
    )
    assert snap.lookup("engine") == ()
    hits = snap.lookup("engine", subtoken=True)
    assert "minipkg/core/engine.py::run_engine" in hits and "minipkg/core/engine.py::Engine" in hits
    assert subtokens("_run_child_session") == ("run", "child", "session")
    assert subtokens("HTTPServerError") == ("http", "server", "error")


def test_lazy_build_and_events_before_it(mini):
    root, src = mini
    calls = []
    g = _service(src, root, lister=lambda: calls.append(1) or src.paths())
    g.on_change(ChangeEvent(f"{root}/minipkg/api.py", 1, (), "op"))  # not built: ignored
    assert g.sweep().skipped and not calls and not g.built
    g.snapshot()
    assert calls == [1] and g.built


def test_concurrent_first_calls_share_one_build(mini):
    root, src = mini
    calls = []
    g = _service(src, root, lister=lambda: calls.append(1) or src.paths())
    out = []
    threads = [threading.Thread(target=lambda: out.append(g.snapshot(wait_s=None))) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert calls == [1]
    assert len({id(s) for s in out}) == 1 and not out[0].is_partial


class _GatedSource:
    """Delegates to a FakeTextSource; snapshots block until ``gate`` is set."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.gate = threading.Event()

    def snapshot(self, path):
        assert self.gate.wait(10)
        return self.inner.snapshot(path)

    def version(self, path):
        return self.inner.version(path)


def test_partial_snapshot_while_building_then_events_applied(mini):
    root, src = mini
    gated = _GatedSource(src)
    g = GraphService(root, gated, lister=src.paths, stat=_no_stat)
    snap = g.snapshot(wait_s=0.05)
    assert snap.is_partial and snap.partial == (0, len(src.paths()))
    api = f"{root}/minipkg/api.py"
    src.set_text(api, src._text_or_none(api) + "\n\ndef late():\n    return 1\n", flushed=False)
    g.refresh([api])  # arrives during the build: queued
    gated.gate.set()
    full = g.build()
    assert not full.is_partial
    assert "minipkg/api.py::late" in full.nodes
    _assert_same(full, _service(src, root).build(), "pending")


# --------------------------------------------------------------------------------------------
# Targeted invalidation
# --------------------------------------------------------------------------------------------


def _spy_resolves(g: GraphService, monkeypatch) -> list[str]:
    seen: list[str] = []
    real = Resolver.resolve_file

    def spy(self, file_id):
        seen.append(file_id)
        return real(self, file_id)

    monkeypatch.setattr(Resolver, "resolve_file", spy)
    return seen


def test_body_edit_reresolves_only_its_file(mini, monkeypatch):
    root, src = mini
    g = _service(src, root)
    g.build()
    seen = _spy_resolves(g, monkeypatch)
    helpers = f"{root}/minipkg/helpers.py"
    text = src._text_or_none(helpers)
    src.set_text(helpers, text.replace("    return _SLUG.sub(", "    x = 1\n    return _SLUG.sub(", 1), flushed=False)
    g.refresh([helpers])
    assert seen == ["minipkg/helpers.py"]


def test_interface_edit_reresolves_dependents(mini, monkeypatch):
    root, src = mini
    g = _service(src, root)
    g.build()
    seen = _spy_resolves(g, monkeypatch)
    helpers = f"{root}/minipkg/helpers.py"
    src.set_text(helpers, src._text_or_none(helpers).replace("def slugify(", "def slugify2(", 1), flushed=False)
    g.refresh([helpers])
    assert "minipkg/helpers.py" in seen and "minipkg/consumer.py" in seen
    assert len(seen) < len(g.snapshot().files)
    _assert_same(g.snapshot(), _service(src, root).build(), "iface")


def test_added_file_resolves_a_missing_import(mini):
    root, src = mini
    g = _service(src, root)
    g.build()
    consumer = f"{root}/minipkg/consumer.py"
    src.set_text(consumer, "from . import extra\n" + src._text_or_none(consumer), flushed=False)
    g.refresh([consumer])
    assert "minipkg/extra.py" not in g.snapshot().imported_by("minipkg/extra.py")
    extra = f"{root}/minipkg/extra.py"
    src.set_bytes(extra, b"def x():\n    return 1\n")
    g.refresh([extra])
    snap = g.snapshot()
    assert snap.imported_by("minipkg/extra.py") == ("minipkg/consumer.py",)
    assert "minipkg/extra.py" in snap.dir_children["minipkg/"]
    src.delete(extra)
    g.refresh([extra])
    snap = g.snapshot()
    assert "minipkg/extra.py" not in snap.files and "minipkg/extra.py" not in snap.dir_children["minipkg/"]
    _assert_same(snap, _service(src, root).build(), "remove")


def test_pyproject_change_rebuilds_module_map(make_text_source, tmp_path):
    root = _root(tmp_path / "r")
    files = {
        f"{root}/lib/pkg/__init__.py": b"",
        f"{root}/lib/pkg/mod.py": b"def f():\n    return 1\n",
        f"{root}/app.py": b"from pkg import mod\n",
        f"{root}/pyproject.toml": b"[project]\nname = 'x'\n",
    }
    src = make_text_source(files=files)
    g = _service(src, root)
    assert g.build().imported_by("lib/pkg/mod.py") == ()
    src.set_text(f"{root}/pyproject.toml", "[tool.setuptools.packages.find]\nwhere = ['lib']\n", flushed=False)
    g.refresh([f"{root}/pyproject.toml"])
    assert g.snapshot().imported_by("lib/pkg/mod.py") == ("app.py",)
    _assert_same(g.snapshot(), _service(src, root).build(), "pyproject")


# --------------------------------------------------------------------------------------------
# Aliases
# --------------------------------------------------------------------------------------------


def test_rename_alias_and_resolve_follows_it(mini):
    root, src = mini
    g = _service(src, root)
    g.build()
    helpers = f"{root}/minipkg/helpers.py"
    src.set_text(helpers, src._text_or_none(helpers).replace("def slugify(", "def make_slug(", 1), flushed=False)
    g.refresh([helpers])
    snap = g.snapshot()
    assert snap.follow_alias("minipkg/helpers.py::slugify") == "minipkg/helpers.py::make_slug"
    ref = g.resolve("minipkg/helpers.py::slugify")
    assert ref.node_id == "minipkg/helpers.py::make_slug"
    src.set_text(helpers, src._text_or_none(helpers).replace("def make_slug(", "def slugify(", 1), flushed=False)
    g.refresh([helpers])
    snap = g.snapshot()
    assert "minipkg/helpers.py::slugify" not in snap.aliases  # live again
    assert snap.follow_alias("minipkg/helpers.py::make_slug") == "minipkg/helpers.py::slugify"


def test_ordinal_renumbering_alias(mini):
    root, src = mini
    g = _service(src, root)
    snap = g.build()
    second = snap.nodes["minipkg/models.py::Derived::value#2"]
    models = f"{root}/minipkg/models.py"
    text = src._text_or_none(models)
    first = snap.nodes["minipkg/models.py::Derived::value"]
    lines = text.splitlines(keepends=True)
    del lines[first.span[0] - 2 : first.span[1]]  # the @property line plus the first value()
    src.set_text(models, "".join(lines), flushed=False)
    g.refresh([models])
    snap = g.snapshot()
    assert "minipkg/models.py::Derived::value#2" not in snap.nodes
    assert snap.nodes["minipkg/models.py::Derived::value"].gen == second.gen
    assert snap.follow_alias("minipkg/models.py::Derived::value#2") == "minipkg/models.py::Derived::value"


def test_buffer_rename_change_is_authoritative(mini):
    root, src = mini
    g = _service(src, root)
    g.build()
    helpers = f"{root}/minipkg/helpers.py"
    src.set_text(helpers, src._text_or_none(helpers).replace("def _private(", "def hidden(", 1), flushed=False)
    old, new = region_id(helpers, "_private"), region_id(helpers, "hidden")
    g.on_change(ChangeEvent(helpers, src.version(helpers), (RegionChange(new, 9, "renamed", None, old),), "op"))
    assert g.snapshot().aliases["minipkg/helpers.py::_private"] == "minipkg/helpers.py::hidden"


def test_alias_table_is_bounded(mini):
    root, src = mini
    g = _service(src, root, alias_cap=3)
    g.build()
    helpers = f"{root}/minipkg/helpers.py"
    for k in range(6):
        text = src._text_or_none(helpers)
        name = "slugify" if k == 0 else f"slug{k - 1}"
        src.set_text(helpers, text.replace(f"def {name}(", f"def slug{k}(", 1), flushed=False)
        g.refresh([helpers])
    aliases = g.snapshot().aliases
    assert len(aliases) == 3
    assert "minipkg/helpers.py::slug2" in aliases and "minipkg/helpers.py::slugify" not in aliases


# --------------------------------------------------------------------------------------------
# Self-heal and sweep
# --------------------------------------------------------------------------------------------


def test_generation_self_heal_on_resolve_innermost_and_snapshot(mini):
    root, src = mini
    g = _service(src, root)
    g.build()
    helpers = f"{root}/minipkg/helpers.py"
    before = g.resolve("minipkg/helpers.py::slugify").gen
    src.set_text(helpers, src._text_or_none(helpers).replace("def slugify(", "def slugify(\n", 1), flushed=False)
    # no change event: the read heals
    after = g.resolve("minipkg/helpers.py::slugify")
    assert after.gen != before
    assert g.snapshot().files["minipkg/helpers.py"].buffer_gen == src.version(helpers)
    src.set_text(helpers, "\n\n" + src._text_or_none(helpers), flushed=False)
    assert g.snapshot().files["minipkg/helpers.py"].buffer_gen != src.version(helpers)  # no heal asked
    line = g.snapshot(heal=["minipkg/helpers.py"]).nodes["minipkg/helpers.py::slugify"].span[0]
    assert g.innermost("minipkg/helpers.py", line + 1) == "minipkg/helpers.py::slugify"
    src.set_text(helpers, "\n" + src._text_or_none(helpers), flushed=False)
    assert g.innermost("minipkg/helpers.py", line + 2) == "minipkg/helpers.py::slugify"  # healed again


def test_sweep_detects_adds_removes_and_changes(mini):
    root, src = mini
    seen_external: list[list[str]] = []
    g = _service(src, root, on_external=seen_external.append, sweep_debounce_s=60.0, clock=lambda: 100.0)
    g.build()
    src.set_bytes(f"{root}/minipkg/new.py", b"import os\n")
    src.delete(f"{root}/minipkg/api.py")
    tool = f"{root}/scripts/tool.py"
    src.set_text(tool, src._text_or_none(tool) + "\nX = 1\n")
    rep = g.sweep()
    assert rep.added == ("minipkg/new.py",) and rep.removed == ("minipkg/api.py",)
    assert rep.changed == ("scripts/tool.py",)
    assert sorted(seen_external[0]) == sorted([f"{root}/minipkg/new.py", tool, f"{root}/minipkg/api.py"])
    assert g.sweep().skipped  # debounced
    assert not g.sweep(force=True).changed
    _assert_same(g.snapshot(), _service(src, root).build(), "sweep")


def test_sweep_disk_stamp_change_without_text_change(mini, monkeypatch):
    root, src = mini
    stamps = {}
    g = _service(src, root, stat=lambda p: stamps.get(p))
    g.build()
    seen = _spy_resolves(g, monkeypatch)
    api = f"{root}/minipkg/api.py"
    stamps[api] = (5, 10)
    rep = g.sweep(force=True)
    assert rep.changed == ("minipkg/api.py",)
    assert g.snapshot().files["minipkg/api.py"].stamp == (5, 10)
    assert seen == []  # same text: no re-resolution
    assert not g.sweep(force=True).changed


def test_too_large_file_is_unparsed_without_reading(mini):
    root, src = mini
    big = f"{root}/minipkg/api.py"
    g = _service(src, root, stat=lambda p: (1, 10_000) if p == big else None, max_file_bytes=1000)
    rec = g.build().files["minipkg/api.py"]
    assert rec.flags == {"unparsed", "unparsed:too_large"}
    assert ("snapshot", big) not in src.calls


# --------------------------------------------------------------------------------------------
# resolve / innermost / detached / failures
# --------------------------------------------------------------------------------------------


def test_resolve_regions_nested_and_errors(mini):
    root, src = mini
    g = _service(src, root)
    snap = g.build()
    ref = g.resolve("minipkg/models.py::Derived::value#2")
    assert ref.region_id == region_id(f"{root}/minipkg/models.py", "Derived", "value#2")
    assert ref.slice is None and ref.file_id == "minipkg/models.py"
    nested = g.resolve("minipkg/helpers.py::traced/wrapper")
    assert nested.region_id == region_id(f"{root}/minipkg/helpers.py", "traced")
    view = src.snapshot(f"{root}/minipkg/helpers.py").region(nested.region_id)
    a, b = nested.slice
    assert "def wrapper(" in view.text[a:b]
    assert nested.gen == content_gen(view.text[a:b]) == snap.nodes[nested.node_id].gen
    shell = g.resolve("minipkg/models.py::Derived::@shell")
    assert shell.region_id.endswith("::Derived::@shell")
    for bad, reason in [
        ("minipkg/", "not_region"),
        ("minipkg/models.py", "not_region"),
        ("ext:json", "not_region"),
        ("minipkg/models.py::Nope", "not_found"),
        ("minipkg/models.py::a::", "bad_id"),
    ]:
        with pytest.raises(GraphRefError) as exc:
            g.resolve(bad)
        assert exc.value.reason == reason


def test_innermost(mini):
    root, src = mini
    g = _service(src, root)
    snap = g.build()
    m = snap.nodes["minipkg/models.py::Derived::make"]
    assert g.innermost("minipkg/models.py", m.span[0] + 1) == m.id
    assert g.innermost("minipkg/models.py", 1) == "minipkg/models.py::@global"
    shell_line = snap.nodes["minipkg/models.py::Derived::@shell"].span[0]
    assert g.innermost("minipkg/models.py", shell_line) == "minipkg/models.py::Derived::@shell"
    w = snap.nodes["minipkg/helpers.py::traced/wrapper"]
    assert g.innermost("minipkg/helpers.py", w.span[0] + 1) == w.id
    assert g.innermost("minipkg/models.py", 10_000) is None
    assert g.innermost("minipkg/nope.py", 1) is None


def test_detached_file_outside_root(make_text_source, tmp_path):
    root = _root(tmp_path / "r")
    outside = _root(tmp_path / "other") + "/lib.py"
    src = make_text_source(files={f"{root}/a.py": b"x = 1\n", outside: b"def f():\n    return 1\n"})
    g = _service(src, root, lister=lambda: [f"{root}/a.py"])
    snap = g.build()
    assert outside not in snap.files
    rec = g.detached(outside)
    assert rec.file_id == outside
    assert all("detached" in n.flags for n in rec.nodes[1:]) and "detached" in rec.flags
    assert g.detached(outside) is rec  # cached
    ref = g.resolve(f"{outside}::f")
    assert ref.region_id == region_id(outside, "f")
    src.set_text(outside, "def f():\n    return 2\n")
    assert g.resolve(f"{outside}::f").gen != ref.gen
    assert g.innermost(outside, 2) == f"{outside}::f"


def test_windows_case_insensitive_ids(mini):
    root, src = mini
    g = _service(src, root, windows=True)
    g.build()
    ref = g.resolve("MINIPKG/Models.py::Base")
    assert ref.node_id == "minipkg/models.py::Base"
    with pytest.raises(GraphRefError):
        g.resolve("minipkg/models.py::base")  # symbol names keep case


def test_resolver_failure_is_isolated(mini, monkeypatch):
    root, src = mini
    real = Resolver.resolve_file

    def boom(self, file_id):
        if file_id == "minipkg/consumer.py":
            raise RuntimeError("boom")
        return real(self, file_id)

    monkeypatch.setattr(Resolver, "resolve_file", boom)
    snap = _service(src, root).build()
    rec = snap.files["minipkg/consumer.py"]
    assert "resolve_error" in rec.flags
    assert not [e for e in rec.out_edges if e.rel is Rel.IMPORTS]
    assert "minipkg/consumer.py::build" in snap.nodes  # defs kept
    assert snap.imported_by("minipkg/helpers.py")  # other files unaffected


def test_broken_source_does_not_break_the_graph(mini):
    root, src = mini

    class Flaky:
        def snapshot(self, path):
            if path.endswith("api.py"):
                raise OSError("disk on fire")
            return src.snapshot(path)

        def version(self, path):
            return src.version(path)

    snap = GraphService(root, Flaky(), lister=src.paths, stat=_no_stat).build()
    assert snap.files["minipkg/api.py"].flags == {"unparsed", "unparsed:error"}
    assert "minipkg/models.py::Base" in snap.nodes


def test_local_file_facts_match_resolve_file_facts(mini):
    """The service's cached-id ``_file_facts`` must equal GR5's ``file_facts`` exactly."""
    from scigent.code_dev.graph.resolve import file_facts

    root, src = mini
    g = _service(src, root)
    g.build()
    for fid, part in g._parts.items():
        assert part.ff == file_facts(src.snapshot(part.path), root), fid

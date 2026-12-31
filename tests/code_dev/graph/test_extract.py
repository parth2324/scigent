"""GR2: per-region facts (defs, imports, bases, bindings), parser-free (owner option A, Q12).

Unit cases pin each fact kind; an oracle test checks a focused slice of the repo against ``ast``
(imports, defs, bases) and ``symtable`` (function-scope names). ``ast``/``symtable`` are test-only
oracles; the extractor itself uses neither.

Bindings: module and class scopes record every bound name (the resolver's namespace); function
scopes record only params, imports, nested def/class names and ``global``/``nonlocal`` (Q12: no
tool needs body-local assignments, and skipping them keeps function regions cheap).
"""

from __future__ import annotations

import ast
import dataclasses
import random
import symtable
from pathlib import Path

import pytest

from scigent.code_dev.graph import extract as ex
from scigent.code_dev.graph.extract import (
    DefFact,
    ImportFact,
    RegionFacts,
    ScopeFacts,
    extract,
    extract_region,
    extract_snapshot,
)
from scigent.workspace.buffer.segment_py import segment
from scigent.workspace.buffer.types import FileSnapshot, RegionId, RegionView, Segment, region_id

REPO = Path(__file__).resolve().parents[3]


def seg(*names: str) -> tuple[Segment, ...]:
    out = []
    for n in names:
        name, _, k = n.partition("#")
        out.append(Segment(name, int(k) if k else 1))
    return tuple(out)


FUNC = '''\
# leading comment
@functools.cache
@other.setter
async def run(self, prompt: str, *args, k: int = 1, **kw) -> "Result":
    """Run it.

    More detail."""
    import os.path as osp, json
    from ..x import (a as b,
                     c,)
    global G
    x, (y, *z) = foo()
    self.attr = 1
    d[i] = 2
    n += 1
    ann: int
    for i, j in pairs: pass
    with open(p) as fh, lock:
        pass
    try:
        pass
    except ValueError as exc:
        pass
    if (m := re.match(r"x", s)):
        f = lambda q=1: q
    squares = [v * v for v in range(3)]
    def inner(a):
        nonlocal x
        class Local(Base, metaclass=M): pass
        def deeper(): return f"{a['k']}"
    if X:
        def inner(b): ...
    return x
'''


@pytest.fixture(scope="module")
def func_facts() -> RegionFacts:
    return extract(FUNC, "function")


# --------------------------------------------------------------------------------------------
# defs
# --------------------------------------------------------------------------------------------


def test_owner_header(func_facts: RegionFacts) -> None:
    o = func_facts.owner
    assert o is not None and o.path == () and o.name == "run" and o.kind == "function"
    assert o.sig == 'async def run(self, prompt: str, *args, k: int = 1, **kw) -> "Result"'
    assert o.doc1 == "Run it."
    assert o.decorators == ("functools.cache", "other.setter")
    assert {"async", "decorated", "property"} <= o.flags
    assert o.span == (2, FUNC.count("\n")) and FUNC[o.slice[0] :].startswith("@functools.cache")
    assert FUNC[o.slice[0] : o.slice[1]].endswith("return x")
    assert func_facts.flags == frozenset()


def test_nested_paths_and_ordinals(func_facts: RegionFacts) -> None:
    got = [(d.nested, d.kind) for d in func_facts.defs]
    assert got == [
        ("inner", "function"),
        ("inner/Local", "class"),
        ("inner/deeper", "function"),
        ("inner#2", "function"),
    ]
    by = {d.nested: d for d in func_facts.defs}
    assert by["inner#2"].flags == frozenset({"conditional"}) and "conditional" not in by["inner"].flags
    assert by["inner/Local"].bases == ("Base",) and by["inner/Local"].keywords == (("metaclass", "M"),)
    assert func_facts.bases == ((seg("inner", "Local"), "Base"),)
    inner = by["inner"]
    assert FUNC[inner.slice[0] : inner.slice[1]].strip().startswith("def inner(a):")
    assert FUNC[inner.slice[0] : inner.slice[1]].endswith("""return f"{a['k']}\"""")
    assert func_facts.def_at("inner/deeper") is by["inner/deeper"] and func_facts.def_at("") is func_facts.owner
    assert func_facts.def_at("nope") is None


def test_shell_region_owner_bases_and_methods() -> None:
    text = (
        "@dataclass(frozen=True)\n"
        "class Inner(pkg.Base, Generic[T], *mixins, metaclass=ABCMeta, **kw):\n"
        "    '''Doc line.'''\n"
        "    x: int = 0\n"
        "    @property\n"
        "    def v(self): return 1\n"
        "    @v.setter\n"
        "    def v(self, val): ...\n"
        "    @staticmethod\n"
        "    def s(): ...\n"
    )
    f = extract(text, "shell")
    assert f.owner is not None and f.owner.name == "Inner" and f.owner.kind == "class"
    assert f.owner.bases == ("pkg.Base", "Generic[T]", "*mixins")
    assert f.owner.keywords == (("metaclass", "ABCMeta"),)
    assert f.owner.doc1 == "Doc line." and f.owner.decorators == ("dataclass(frozen=True)",)
    assert f.owner.sig.startswith("class Inner(pkg.Base, Generic[T]")
    assert [(d.nested, sorted(d.flags)) for d in f.defs] == [
        ("v", ["decorated", "property"]),
        ("v#2", ["decorated", "property"]),
        ("s", ["decorated", "staticmethod"]),
    ]
    scope = f.scope()
    assert scope is not None and scope.kind == "class" and scope.bound == ("s", "v", "x")


def test_global_region_conditional_defs_and_type_checking() -> None:
    text = (
        "import sys\n"
        "if sys.version_info >= (3, 12):\n"
        "    def f(): ...\n"
        "else:\n"
        "    def f(): ...\n"
        "if TYPE_CHECKING:\n"
        "    class Hint: ...\n"
    )
    f = extract(text)
    assert f.owner is None
    assert [(d.nested, sorted(d.flags)) for d in f.defs] == [
        ("f", ["conditional"]),
        ("f#2", ["conditional"]),
        ("Hint", ["conditional", "type_checking"]),
    ]
    assert f.scope().bound == ("Hint", "f", "sys")


def test_long_signature_truncated_and_multiline_header() -> None:
    args = ", ".join(f"arg{i}: int = {i}" for i in range(30))
    f = extract(f"def big(\n    {args},\n) -> None:\n    pass\n", "function")
    assert f.owner is not None and len(f.owner.sig) == ex.SIG_MAX and f.owner.sig.endswith("...")
    f2 = extract("def g(\n    a,  # comment\n    b,\n):\n    return a\n", "function")
    assert f2.owner is not None and f2.owner.sig == "def g(a, b,)" and f2.owner.span == (1, 5)


# --------------------------------------------------------------------------------------------
# imports
# --------------------------------------------------------------------------------------------


def test_imports_in_function(func_facts: RegionFacts) -> None:
    assert func_facts.imports == (
        ImportFact("os.path", 0, (), "osp", 8, (), frozenset({"local"})),
        ImportFact("json", 0, (), None, 8, (), frozenset({"local"})),
        ImportFact("x", 2, (("a", "b"), ("c", None)), None, 9, (), frozenset({"local"})),
    )
    assert [i.bound_names for i in func_facts.imports] == [("osp",), ("json",), ("b", "c")]


def test_import_forms_in_global_region() -> None:
    text = (
        "from __future__ import annotations\n"
        "import a.b.c\n"
        "from . import *\n"
        "from ... import sib\n"
        "from .pkg.mod import thing as other\n"
        "try:\n"
        "    import ujson as json\n"
        "except ImportError:\n"
        "    json = None\n"
        "if TYPE_CHECKING:\n"
        "    from t import T\n"
        "def f():\n"
        "    import late\n"
    )
    f = extract(text)
    rows = [(i.module, i.level, i.names, i.alias, i.line, i.scope, sorted(i.flags)) for i in f.imports]
    assert rows == [
        ("__future__", 0, (("annotations", None),), None, 1, (), []),
        ("a.b.c", 0, (), None, 2, (), []),
        ("", 1, (), None, 3, (), ["star"]),
        ("", 3, (("sib", None),), None, 4, (), []),
        ("pkg.mod", 1, (("thing", "other"),), None, 5, (), []),
        ("ujson", 0, (), "json", 7, (), ["conditional"]),
        ("t", 0, (("T", None),), None, 11, (), ["conditional", "type_checking"]),
        ("late", 0, (), None, 13, seg("f"), ["local"]),
    ]
    assert f.imports[1].bound_names == ("a",) and f.imports[2].bound_names == ()
    assert f.imports[2].is_from and not f.imports[1].is_from
    assert f.scope().bound == ("T", "a", "annotations", "f", "json", "other", "sib")
    assert f.scope(seg("f")).bound == ("late",)


def test_all_literal_forms() -> None:
    f = extract('__all__ = ["a", \'b\']\n__all__ += ("c",)\n__all__.extend(["d"])\n__all__.append("e")\n')
    assert f.all_names == ("a", "b", "c", "d", "e") and "dynamic_all" not in f.flags
    g = extract("__all__ = [n for n in dir()]\n")
    assert g.all_names is None and "dynamic_all" in g.flags
    assert extract("x = 1\n").all_names is None
    # __all__ inside a function is not the module's
    assert extract("def f():\n    __all__ = ['x']\n", "function").all_names is None


# --------------------------------------------------------------------------------------------
# bindings
# --------------------------------------------------------------------------------------------


def test_function_bindings(func_facts: RegionFacts) -> None:
    top = func_facts.scope()
    assert top is not None and top.kind == "function"
    assert top.params == ("self", "prompt", "args", "k", "kw")
    assert top.globals == ("G",) and top.nonlocals == ()
    # params, imports and nested def names; body assignments / targets are not recorded
    assert top.bound == tuple(sorted({"self", "prompt", "args", "k", "kw", "osp", "json", "b", "c", "inner"}))
    assert not {"x", "y", "z", "n", "ann", "i", "j", "fh", "exc", "m", "f", "squares", "G"} & set(top.bound)
    inner = func_facts.scope(seg("inner"))
    assert inner is not None and inner.params == ("a",) and inner.nonlocals == ("x",)
    assert inner.bound == ("Local", "a", "deeper")
    assert top.shadows({"json", "x", "unrelated"}) == ("json",)
    assert func_facts.scope(seg("inner", "Local")).shadows({"x"}) == ()


def test_global_declaration_removes_local() -> None:
    f = extract("def f():\n    global counter\n    import counter\n    tmp = 2\n", "function")
    assert f.scope().bound == () and f.scope().globals == ("counter",)


def test_inline_bodies_and_semicolons() -> None:
    f = extract("def f(a): b = 1; import c\n", "function")
    assert f.scope().bound == ("a", "c") and [i.module for i in f.imports] == ["c"]
    h = extract("def f(a):\n    b = 1; import c\n    if a: import d\n", "function")
    assert [i.module for i in h.imports] == ["c", "d"]
    g = extract("if x: y = 1; z = 2\nelse: w = 3\nwhile go: q = 1\n")
    assert g.scope().bound == ("q", "w", "y", "z")
    k = extract("class K:\n    for i in r: pass\n    with o as (p, q): pass\n    v = 1; w: int\n", "shell")
    assert k.scope().bound == ("i", "p", "q", "v", "w")


def test_strings_and_comments_hide_code() -> None:
    text = (
        'DOC = """\n'
        "def fake():\n"
        "    import nothing\n"
        '"""\n'
        "# def commented(): import hidden\n"
        "s = 'class Nope: pass'\n"
        "t = f\"{'import x'}\"\n"
    )
    f = extract(text)
    assert f.defs == () and f.imports == () and f.scope().bound == ("DOC", "s", "t")
    assert f.flags == frozenset()


# --------------------------------------------------------------------------------------------
# robustness
# --------------------------------------------------------------------------------------------


def test_unclosed_bracket_recovers_next_def() -> None:
    text = "x = foo(\n    1,\ndef after(a):\n    import ok\n"
    f = extract(text)
    assert "syntax_error" in f.flags
    assert [d.nested for d in f.defs] == ["after"]
    assert [i.module for i in f.imports] == ["ok"]


def test_unterminated_string_flags_but_keeps_earlier_facts() -> None:
    f = extract('import a\nx = """never closed\ndef hidden(): ...\n')
    assert "syntax_error" in f.flags and [i.module for i in f.imports] == ["a"] and f.defs == ()


def test_function_region_without_header() -> None:
    f = extract("    pass\n", "function")
    assert f.owner is None and "no_header" in f.flags
    assert "syntax_error" in extract("def (x):\n    pass\n", "function").flags


def test_line_endings_and_indented_input_agree() -> None:
    lf = extract(FUNC, "function")
    crlf = extract(FUNC.replace("\n", "\r\n"), "function")
    cr = extract(FUNC.replace("\n", "\r"), "function")
    for other in (crlf, cr):
        assert other.owner.span == lf.owner.span
        assert [(d.nested, d.span) for d in other.defs] == [(d.nested, d.span) for d in lf.defs]
        assert other.imports == lf.imports and other.scopes == lf.scopes
    indented = extract("".join("    " + ln if ln.strip() else ln for ln in FUNC.splitlines(True)), "function")
    assert [d.nested for d in indented.defs] == [d.nested for d in lf.defs]
    assert indented.scopes == lf.scopes and indented.imports == lf.imports


def test_never_raises_on_mangled_source() -> None:
    rng = random.Random(20261224)
    base = FUNC + (REPO / "scigent" / "workspace" / "buffer" / "ids.py").read_text(encoding="utf-8")
    alphabet = "()[]{}'\"\\#:=\n\t @"
    for _ in range(150):
        chars = list(base[: rng.randrange(1, len(base))])
        for _ in range(rng.randrange(1, 12)):
            pos = rng.randrange(len(chars) + 1)
            if rng.random() < 0.5 and chars:
                del chars[min(pos, len(chars) - 1)]
            else:
                chars.insert(pos, rng.choice(alphabet))
        text = "".join(chars)
        for kind in ("global", "function", "shell"):
            f = extract(text, kind)  # type: ignore[arg-type]
            assert isinstance(f, RegionFacts) and f.lines >= 0
            for d in f.defs:
                assert 0 <= d.slice[0] <= d.slice[1] <= len(text) and 1 <= d.span[0] <= d.span[1]


def test_deterministic_and_value_equal(func_facts: RegionFacts) -> None:
    again = extract(FUNC, "function")
    assert again == func_facts and again.gen == func_facts.gen
    assert func_facts.lines == FUNC.count("\n")


def test_q12_scope_no_call_or_load_facts() -> None:
    fields = {f.name for f in dataclasses.fields(RegionFacts)}
    assert not {"calls", "call_sites", "loads", "uses"} & fields
    for cls in (DefFact, ImportFact, ScopeFacts):
        assert not {"calls", "loads"} & {f.name for f in dataclasses.fields(cls)}


def test_parser_free() -> None:
    src = Path(ex.__file__).read_text(encoding="utf-8")
    assert "import ast" not in src and "import tokenize" not in src and "tree_sitter" not in src


# --------------------------------------------------------------------------------------------
# buffer entry points
# --------------------------------------------------------------------------------------------


def _snapshot(path: str, text: str) -> FileSnapshot:
    tree = segment(text)
    views = []
    for uid, r in enumerate(tree.regions):
        rid = region_id(path, *r.key)
        lines = list(r.owned_lines()) or [0]
        views.append(RegionView(rid, uid, r.kind, None, 1, lines[0] + 1, lines[-1] + 1, tree.region_text(r)))
    return FileSnapshot(path, 1, 1, tuple(views), text)


def test_extract_snapshot_over_segmenter_regions() -> None:
    text = (
        "import os\n\n"
        "class C(Base):\n"
        "    attr = 1\n\n"
        "    def m(self, a):\n"
        "        def helper(): ...\n"
        "        return a\n\n"
        "def top(x):\n"
        "    from . import y\n"
    )
    facts = extract_snapshot(_snapshot("/r/pkg/m.py", text))
    assert list(facts) == [
        RegionId("/r/pkg/m.py::@global"),
        RegionId("/r/pkg/m.py::C"),
        RegionId("/r/pkg/m.py::C::@shell"),
        RegionId("/r/pkg/m.py::C::m"),
        RegionId("/r/pkg/m.py::top"),
    ]
    g, cls, shell, meth, top = facts.values()
    assert [i.module for i in g.imports] == ["os"] and g.scope().bound == ("os",)
    assert cls == ex.empty_facts("class") and cls.owner is None
    assert shell.owner.name == "C" and shell.owner.bases == ("Base",) and shell.scope().bound == ("attr",)
    assert meth.owner.name == "m" and [d.nested for d in meth.defs] == ["helper"]
    assert meth.scope().params == ("self", "a")
    assert top.imports[0].level == 1 and top.scope().bound == ("x", "y")


def test_non_python_and_markdown_give_empty_facts() -> None:
    view = RegionView(RegionId("/r/a.md::intro"), 0, "section", None, 1, 1, 2, "# Intro\nimport x\n")
    assert extract_region(view) == ex.empty_facts("section", view.text)
    snap = FileSnapshot(
        "/r/notes.txt",
        1,
        1,
        (RegionView(RegionId("/r/notes.txt::@global"), 0, "global", None, 1, 1, 1, "import x\n"),),
        "import x\n",
    )
    assert extract_snapshot(snap)[RegionId("/r/notes.txt::@global")].imports == ()
    assert ex.is_python_path("/r/X.PYI") and not ex.is_python_path("/r/x.js")


# --------------------------------------------------------------------------------------------
# oracle: a focused slice of the repo against ast (imports, defs, bases) and symtable (locals)
# --------------------------------------------------------------------------------------------

ORACLE_DIRS = ("scigent/code_dev", "scigent/workspace", "scigent/tool_cache")


def _oracle_files() -> list[Path]:
    out: list[Path] = []
    for d in ORACLE_DIRS:
        out += sorted((REPO / d).rglob("*.py"))
    return out


@pytest.mark.parametrize("path", _oracle_files(), ids=lambda p: p.relative_to(REPO).as_posix())
def test_oracle_matches_ast_and_symtable(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    mod = ast.parse(text)
    tree = segment(text)
    imports: set[tuple] = set()
    defs: set[str] = set()
    bases: dict[str, tuple[str, ...]] = {}
    locals_: dict[str, set[str]] = {}
    for r in tree.regions:
        if r.kind == "class":
            continue
        f = extract(tree.region_text(r), r.kind)
        assert "syntax_error" not in f.flags, r.key
        for i in f.imports:
            imports.add((i.module, i.level, i.names or "*") if i.is_from else (i.module, i.alias))
        names = [s.name for s in r.key if not s.name.startswith("@")]
        if f.owner is not None:
            assert f.owner.name == names[-1]
            defs.add(".".join(names))
            if r.kind == "shell" and len(r.key) == 2 and r.key[0].ordinal == 1:
                bases[names[-1]] = f.owner.bases
            if r.kind == "function" and len(r.key) == 1 and r.key[0].ordinal == 1:
                locals_[r.name] = set(f.scope().bound)
                assert f.scope().params == tuple(f.scope().params) and set(f.scope().params) <= locals_[r.name]
        for d in f.defs:
            defs.add(".".join([*names, *(s.name for s in d.path)]))

    want_imports: set[tuple] = set()
    for n in ast.walk(mod):
        if isinstance(n, ast.Import):
            want_imports |= {(a.name, a.asname) for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            star = n.names[0].name == "*"
            want_imports.add((n.module or "", n.level, "*" if star else tuple((a.name, a.asname) for a in n.names)))
    assert imports == want_imports

    want_defs: set[str] = set()

    def walk(node: ast.AST, prefix: list[str]) -> None:
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                want_defs.add(".".join([*prefix, ch.name]))
                walk(ch, [*prefix, ch.name])
            else:
                walk(ch, prefix)

    walk(mod, [])
    assert defs == want_defs

    for c in mod.body:
        if isinstance(c, ast.ClassDef) and c.name in bases:
            assert bases[c.name] == tuple(ast.unparse(b) for b in c.bases), c.name

    tables = {}
    for t in symtable.symtable(text, str(path), "exec").get_children():
        tables.setdefault(t.get_name(), t)
    for fn in mod.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.name not in locals_:
            continue
        tab = tables[fn.name]
        syms = tab.get_symbols()
        # Function scopes record params, imports and nested def/class names (not body assignments).
        nested = {
            c.name
            for c in ast.walk(fn)
            if c is not fn and isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        want = {
            s.get_name()
            for s in syms
            if (s.is_parameter() or s.is_imported() or (s.is_namespace() and s.get_name() in nested))
            and s.is_local()
            and not s.is_declared_global()
        }
        assert locals_[fn.name] == want, fn.name


def test_def_extent_covers_multiline_value_of_last_statement() -> None:
    text = "def f():\n    x = {\n        'a': 1,\n    }\n"
    f = extract(text, "function")
    assert f.owner is not None and f.owner.span == (1, 4) and text[: f.owner.slice[1]].endswith("}")


# --------------------------------------------------------------------------------------------
# fast paths: tokenless headers and the function-body early stop
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", _oracle_files()[:40], ids=lambda p: p.relative_to(REPO).as_posix())
def test_fast_header_matches_token_header(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    masked = ex._mask(text)[0]
    seen = 0
    for start, end, _ in ex._logical_lines(masked, [False]):
        if not masked.startswith(("def", "class", "async"), start):
            continue
        fast = ex._header_fast(masked, start, end)
        if fast is None:
            continue
        toks = ex._tokens(text, masked, start, end)
        kw = toks[1].text if toks[0].text == "async" else toks[0].text
        assert fast == ex._header_from_tokens(toks, kw), text[start:end]
        seen += 1
    assert seen or "def " not in text


def test_function_early_stop_keeps_extent_doc_and_flags() -> None:
    plain = 'def f(a, *, b=2) -> int:\n    r"""Raw doc."""\n    x = [\n        1,\n    ]\n    return x  # tail\n'
    f = extract(plain, "function")
    assert f.owner is not None and f.owner.doc1 == "Raw doc." and f.owner.span == (1, 6)
    assert plain[: f.owner.slice[1]].endswith("return x") and f.flags == frozenset()
    assert f.scope().params == ("a", "b") and f.defs == () and f.imports == ()
    assert "syntax_error" in extract("def f():\n    x = 'open\n    return 1\n", "function").flags
    assert "syntax_error" in extract("def f():\n    x = g(\n    return 1\n", "function").flags
    # an import after ";" or an inline-body ":" defeats the early stop
    g = extract("def f(a):\n    b = 1; import c\n    if a: from d import e\n", "function")
    assert [(i.module, i.names) for i in g.imports] == [("c", ()), ("d", (("e", None),))]


def test_header_with_strings_comments_and_continuations() -> None:
    text = 'async def h(a: "A",  # note\n    sep=", ", \\\n    *rest) -> "R":\n    pass\n'
    f = extract(text, "function")
    assert f.owner is not None and f.owner.sig == 'async def h(a: "A", sep=", ", *rest) -> "R"'
    assert f.scope().params == ("a", "sep", "rest") and "async" in f.owner.flags
    c = extract("class K(\n    A,  # first\n    B[int], metaclass = M,\n):\n    x = 1\n", "shell")
    assert c.owner is not None and c.owner.bases == ("A", "B[int]") and c.owner.keywords == (("metaclass", "M"),)
    assert c.owner.sig == "class K(A, B[int], metaclass = M,)"

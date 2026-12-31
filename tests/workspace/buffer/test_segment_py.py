"""BUF2: Python region segmenter goldens (plan 02 section 3.1; owner decisions Q13, Q15 depth 1)."""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

import pytest

from scigent.workspace.buffer import segment_py as sp
from scigent.workspace.buffer.types import parse_region_id

REPO = Path(__file__).resolve().parents[3]


def _seg(src: str) -> sp.RegionTree:
    return sp.segment(textwrap.dedent(src).lstrip("\n"))


def _ids(tree: sp.RegionTree) -> list[str]:
    return ["::".join(s.render() for s in r.key) for r in tree.regions]


def _owned(tree: sp.RegionTree, key: str) -> list[str]:
    region = tree.get(key.split("::"))
    assert region is not None, key
    return [tree.lines[i] for i in region.owned_lines()]


def _assert_partition(tree: sp.RegionTree) -> None:
    """Every physical line is owned by exactly one text-bearing region; class nodes own none."""
    seen: dict[int, tuple] = {}
    for r in tree.regions:
        if r.kind == "class":
            assert r.spans == ()
        for i in r.owned_lines():
            assert i not in seen, (i, seen.get(i), r.key)
            seen[i] = r.key
    assert sorted(seen) == list(range(len(tree.lines)))
    assert all(tree.regions[idx].key == seen[i] for i, idx in enumerate(tree.line_owner))
    assert sum(len(tree.region_text(r)) for r in tree.regions) == len(tree.text())


# --------------------------------------------------------------------------------------------
# Line splitting
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, lines, eols",
    [
        ("", (), ()),
        ("\n", ("",), ("\n",)),
        ("a", ("a",), ("",)),
        ("a\r\nb\rc\nd", ("a", "b", "c", "d"), ("\r\n", "\r", "\n", "")),
        ("a\r\r\nb\n", ("a", "", "b"), ("\r", "\r\n", "\n")),
        ("x\x0cy\u2028z\x85w\x0b\n", ("x\x0cy\u2028z\x85w\x0b",), ("\n",)),
    ],
)
def test_split_physical_lines_only_on_cr_lf(text: str, lines: tuple, eols: tuple) -> None:
    got_lines, got_eols = sp.split_physical_lines(text)
    assert (got_lines, got_eols) == (lines, eols)
    assert "".join(a + b for a, b in zip(got_lines, got_eols, strict=True)) == text


# --------------------------------------------------------------------------------------------
# Goldens
# --------------------------------------------------------------------------------------------


def test_decorators_belong_to_region_and_async_defs() -> None:
    tree = _seg(
        """
        import functools

        @functools.cache
        @other(
            arg=1,
        )
        async def fetch(x):
            return await x

        async def plain():
            pass
        """
    )
    assert _ids(tree) == ["@global", "fetch", "plain"]
    assert _owned(tree, "fetch")[0] == "@functools.cache"
    fetch = tree.get(["fetch"])
    assert fetch is not None and fetch.header == 6 and fetch.extent == (2, 8)
    assert _owned(tree, "@global") == ["import functools", "", ""]
    assert tree.get(["plain"]).kind == "function"  # type: ignore[union-attr]
    _assert_partition(tree)


def test_leading_comments_attach_only_when_adjacent_and_same_indent() -> None:
    tree = _seg(
        """
        # separated by a blank: module text

        # attached 1
        # attached 2
        @dec
        def f():
            pass

        class C:
            # attached to m
            def m(self):
                pass
        # lower indent: parent (module) text
            # same indent but after a dedent comment: attached to n
            def n(self):
                pass
        """
    )
    assert _owned(tree, "f")[:3] == ["# attached 1", "# attached 2", "@dec"]
    assert _owned(tree, "@global")[:2] == ["# separated by a blank: module text", ""]
    assert _owned(tree, "C::m")[0] == "    # attached to m"
    # The col-0 comment sits inside the class's suite (a comment never ends a suite), and its
    # indent differs from the methods', so it stays in the class shell.
    assert "# lower indent: parent (module) text" in _owned(tree, "C::@shell")
    assert _owned(tree, "C::n")[0] == "    # same indent but after a dedent comment: attached to n"
    _assert_partition(tree)


def test_trailing_comments_deeper_only_and_blank_lines_never_owned_at_ends() -> None:
    tree = _seg(
        """
        def f():
            x = 1
            # trailing, deeper: f

                # still deeper after a blank: f


        # at def indent: module
        def g():
            return 2
        # module again
        """
    )
    assert _owned(tree, "f") == [
        "def f():",
        "    x = 1",
        "    # trailing, deeper: f",
        "",
        "        # still deeper after a blank: f",
    ]
    f = tree.get(["f"])
    assert f is not None and f.code_end == 2 and f.extent == (0, 5)
    assert _owned(tree, "g") == ["# at def indent: module", "def g():", "    return 2"]
    assert _owned(tree, "@global") == ["", "", "# module again"]
    _assert_partition(tree)


def test_ordinals_for_property_setter_overloads_and_redefinitions() -> None:
    tree = _seg(
        """
        from typing import overload

        @overload
        def h(x: int) -> int: ...
        @overload
        def h(x: str) -> str: ...
        def h(x): return x

        class C:
            @property
            def v(self): return 1
            @v.setter
            def v(self, val): pass
            def v(self): pass

        class h:
            pass
        """
    )
    assert _ids(tree) == [
        "@global",
        "h",
        "h#2",
        "h#3",
        "C",
        "C::@shell",
        "C::v",
        "C::v#2",
        "C::v#3",
        "h#4",
        "h#4::@shell",
    ]
    _assert_partition(tree)


def test_nested_classes_cut_at_depth_one() -> None:
    tree = _seg(
        """
        class Outer:
            x = 1

            class Inner:
                def m(self):
                    pass

                class Deeper:
                    def d(self):
                        pass

            def after(self):
                pass
        """
    )
    assert _ids(tree) == [
        "@global",
        "Outer",
        "Outer::@shell",
        "Outer::Inner",
        "Outer::Inner::@shell",
        "Outer::after",
    ]
    inner_shell = _owned(tree, "Outer::Inner::@shell")
    assert inner_shell[0] == "    class Inner:" and "            def d(self):" in inner_shell
    assert tree.signature(tuple(tree.get(["Outer"]).key)) == (  # type: ignore[union-attr]
        ("class", "Inner"),
        ("function", "after"),
    )
    assert tree.children_of(tree.get(["Outer", "Inner"]).key) == ()  # type: ignore[union-attr]
    assert sp.MAX_REGION_DEPTH == 1
    _assert_partition(tree)


def test_conditional_defs_stay_in_parent_text() -> None:
    tree = _seg(
        """
        import sys
        from typing import TYPE_CHECKING

        if TYPE_CHECKING:
            def typed(): ...
        try:
            from fast import impl
        except ImportError:
            def impl(): pass

        class C:
            if sys.platform == "win32":
                def plat(self): pass
            else:
                def plat(self): pass

            def real(self): pass

        if __name__ == "__main__":
            main()
        """
    )
    assert _ids(tree) == ["@global", "C", "C::@shell", "C::real"]
    assert "    def typed(): ..." in _owned(tree, "@global")
    assert "        def plat(self): pass" in _owned(tree, "C::@shell")
    assert 'if __name__ == "__main__":' in _owned(tree, "@global")
    _assert_partition(tree)


def test_inner_functions_and_lambdas_are_not_regions() -> None:
    tree = _seg(
        """
        def outer():
            def inner():
                class Local:
                    def lm(self): pass
                return Local
            k = lambda: 0
            return inner, k
        """
    )
    assert _ids(tree) == ["@global", "outer"]
    assert len(_owned(tree, "outer")) == 7
    _assert_partition(tree)


def test_strings_and_continuations_never_cut_regions() -> None:
    src = (
        "def f(a,  # it's a comment with an apostrophe\n"
        "      b=')'):\n"
        '    doc = """\n'
        "def fake():\n"
        "class Fake:\n"
        '"""\n'
        "    x = (1,\n"
        "2)\n"
        "# col-0 comment inside the body\n"
        "    return f'''{a}\n"
        "{b}'''\n"
        "y = 1\n"
    )
    tree = sp.segment(src)
    assert _ids(tree) == ["@global", "f"]
    f = tree.get(["f"])
    assert f is not None and f.extent == (0, 11) and f.code_end == 11
    assert _owned(tree, "@global") == ["y = 1"]
    assert sp.string_interior_lines(src) == frozenset({3, 4, 5, 10})
    _assert_partition(tree)


def test_class_shell_holds_header_docstring_and_statements() -> None:
    tree = _seg(
        '''
        @dataclass
        class C(Base, metaclass=M):
            """Doc."""

            a: int = 0

            def m(self):
                pass

            b = 2
        class One: pass
        '''
    )
    assert _owned(tree, "C::@shell") == [
        "@dataclass",
        "class C(Base, metaclass=M):",
        '    """Doc."""',
        "",
        "    a: int = 0",
        "",
        "",
        "    b = 2",
    ]
    c = tree.get(["C"])
    assert c is not None and c.prefix == "" and c.extent == (0, 10)
    assert c.children[0][-1].name == "@shell"
    assert _owned(tree, "One::@shell") == ["class One: pass"]
    assert tree.get(["C", "m"]).prefix == "    "  # type: ignore[union-attr]
    _assert_partition(tree)


def test_crlf_cr_tabs_and_form_feed_sources() -> None:
    src = "import os\r\n\r\ndef f():\r\n\treturn 1\r\n\x0c\r\nclass C:\r\tdef m(self):\r\t\tpass\r"
    tree = sp.segment(src)
    assert _ids(tree) == ["@global", "f", "C", "C::@shell", "C::m"]
    assert tree.text() == src
    assert tree.get(["C", "m"]).prefix == "\t"  # type: ignore[union-attr]
    _assert_partition(tree)


def test_unparsable_source_still_segments() -> None:
    broken = (
        "def ok():\n    return 1\n\ndef bad(:\n    pass\n\nclass K:\n    def m(self):\n        x = '''unterminated\n"
    )
    tree = sp.segment(broken)
    assert not tree.parsed
    assert [i for i in _ids(tree) if i != "@global"][:2] == ["ok", "bad"]
    assert tree.text() == broken
    _assert_partition(tree)
    dedent_err = "class A:\n        def m(self): pass\n    def n(self): pass\n"
    t2 = sp.segment(dedent_err)
    assert t2.text() == dedent_err
    _assert_partition(t2)


def test_empty_and_no_final_newline() -> None:
    assert _ids(sp.segment("")) == ["@global"]
    assert sp.segment("").global_region.spans == ()
    t = sp.segment("def f(): pass")
    assert _ids(t) == ["@global", "f"] and t.eols == ("",)
    _assert_partition(t)


def test_region_ids_use_the_buffer_grammar() -> None:
    tree = _seg(
        """
        class C:
            def m(self): pass
            def m(self): pass
        """
    )
    ids = tree.region_ids("C:\\repo\\pkg\\mod.py")
    assert list(ids) == [
        "C:/repo/pkg/mod.py::@global",
        "C:/repo/pkg/mod.py::C",
        "C:/repo/pkg/mod.py::C::@shell",
        "C:/repo/pkg/mod.py::C::m",
        "C:/repo/pkg/mod.py::C::m#2",
    ]
    for rid, region in ids.items():
        assert parse_region_id(rid).segments == region.key
    assert tree.get(["C", "m#2"]) is ids["C:/repo/pkg/mod.py::C::m#2"]
    assert tree.get(["C", "m"]).parent == tree.get(["C"]).key  # type: ignore[union-attr]
    assert tree.get(["C"]).parent == tree.global_region.key  # type: ignore[union-attr]


# --------------------------------------------------------------------------------------------
# Validation and structural diff
# --------------------------------------------------------------------------------------------


def test_validate() -> None:
    seg = sp.PythonSegmenter()
    assert seg.validate("def f():\n    return 1\n") is None
    err = seg.validate("x = 1\ndef f(:\n")
    assert err is not None and err.line == 2 and err.detail().keys() == {"line", "msg"}
    assert seg.validate("a\x00b") is not None
    assert ".py" in seg.extensions and isinstance(seg.segment("x = 1\n"), sp.RegionTree)


@pytest.mark.parametrize(
    "src, line, msg",
    [
        ("x = (\n", 1, "never closed"),
        ("x = 'abc\n", 1, "unterminated string"),
        ("x = '''abc\n", 1, "unterminated triple-quoted"),
        ("x = )\n", 1, "unmatched"),
        ("x = (]\n", 1, "does not match"),
        ("if x\n    y\n", 1, "expected ':'"),
        ("def f():\nreturn 1\n", 2, "expected an indented block"),
        ("class C:\n    # only a comment\n", 2, "expected an indented block"),
        ("x = 1\n    y = 2\n", 2, "unexpected indent"),
        ("if a:\n        b\n    c\n", 3, "unindent does not match"),
        ("a \\\n", 1, "line continuation"),
    ],
)
def test_validate_structural_problems(src: str, line: int, msg: str) -> None:
    err = sp.validate(src)
    assert err is not None and err.line == line and msg in err.msg, err


@pytest.mark.parametrize(
    "src",
    [
        "for x in y: pass\n",
        "s = f'{a[\"k\"]}' + f\"{x:>{w}}\" + rb'\\'' + f'''{\n  b\n}'''\n",
        "match = re.match(p, s)\nmatch x:\n    case 1:\n        pass\n",
        "try:\n    pass\nexcept* E:\n    pass\n",
        "x = 1 \\\n  + 2\nif (a and\nb):\n    pass\n",
    ],
)
def test_validate_accepts_valid_structure(src: str) -> None:
    assert sp.validate(src) is None


def test_module_is_parser_free() -> None:
    source = Path(sp.__file__).read_text(encoding="utf-8")
    for banned in ("import ast", "import tokenize", "from ast", "from tokenize", "tree_sitter"):
        assert banned not in source, banned


def test_failed_sanity_check_or_error_gives_whole_file_region(monkeypatch: pytest.MonkeyPatch) -> None:
    src = "import os\n\ndef f():\n    return 1\n"

    def boom(*_args: object, **_kw: object) -> list:
        raise RuntimeError("cutter bug")

    monkeypatch.setattr(sp, "_cut_block", boom)
    tree = sp.segment(src)
    assert _ids(tree) == ["@global"] and tree.text() == src and not tree.parsed
    _assert_partition(tree)


def test_fstring_nested_quotes_and_form_feed_do_not_derail_cuts() -> None:
    src = 'def f():\n    return f"{"a"}" + f"{d["k"]:{w}}"\n\x0cdef g():\n    pass\n'
    tree = sp.segment(src)
    assert _ids(tree) == ["@global", "f", "g"] and tree.parsed
    _assert_partition(tree)


def test_diff_structure_added_removed_renamed_kept() -> None:
    old = _seg(
        """
        def a(): pass
        def b(): pass
        class C:
            def m(self): pass
            def n(self): pass
        """
    )
    same = sp.diff_structure(old, old)
    assert not same.structural and len(same.kept) == 5

    new = _seg(
        """
        def a(): pass
        def b2(): pass
        class C:
            def m(self): pass
            def extra(self): pass
            def n(self): pass
        """
    )
    d = sp.diff_structure(old, new)

    def render(keys: tuple) -> list[str]:
        return ["::".join(s.render() for s in k) for k in keys]

    assert [(render((o,))[0], render((n,))[0]) for o, n in d.renamed] == [("b", "b2")]
    assert render(d.added) == ["C::extra"]
    assert render(d.removed) == []
    assert d.structural
    back = sp.diff_structure(new, old)
    assert render(back.removed) == ["C::extra"] and len(back.renamed) == 1

    # Two removed / one added in one container is not a rename.
    two = _seg(
        """
        def a(): pass
        def q(): pass
        class C:
            def m(self): pass
            def n(self): pass
        """
    )
    d2 = sp.diff_structure(two, _seg("def a(): pass\ndef z(): pass\ndef y(): pass\n"))
    assert d2.renamed == () and render(d2.added) == ["z", "y"]
    assert render(d2.removed) == ["q", "C", "C::m", "C::n"]


# --------------------------------------------------------------------------------------------
# Cross-check against ``ast`` over this repository's sources
# --------------------------------------------------------------------------------------------


def _ast_cuts(text: str) -> list[tuple[str, int, int, int]]:
    """(qualname, first decorator/header line, header line, end line), 0-based / exclusive end."""
    out: list[tuple[str, int, int, int]] = []
    defs = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)

    def add(node: ast.AST, prefix: str) -> None:
        assert isinstance(node, defs)
        start = min([d.lineno for d in node.decorator_list] + [node.lineno]) - 1
        out.append((prefix + node.name, start, node.lineno - 1, node.end_lineno or 0))

    for node in ast.parse(text).body:
        if isinstance(node, defs):
            add(node, "")
            if isinstance(node, ast.ClassDef):
                for child in node.body:
                    if isinstance(child, defs):
                        add(child, node.name + ".")
    return out


def _seg_cuts(tree: sp.RegionTree) -> list[tuple[str, int, int, int]]:
    out = []
    for r in tree.regions:
        if r.kind in ("function", "class"):
            assert r.extent is not None and r.header is not None and r.code_end is not None
            first = r.extent[0]
            while tree.lines[first].lstrip().startswith("#"):  # skip owned leading comments
                first += 1
            out.append((r.qualname, first, r.header, r.code_end))
    return out


@pytest.mark.filterwarnings("ignore::SyntaxWarning")
def test_cuts_agree_with_ast_across_repo_sources() -> None:
    # A deterministic third of the package plus all code_dev sources (keeps the run short).
    every = sorted((REPO / "scigent").rglob("*.py"))
    files = sorted(set(every[::3]) | set((REPO / "scigent" / "code_dev").rglob("*.py")))
    assert len(files) > 50
    checked = 0
    for path in files:
        text = path.read_text(encoding="utf-8")
        tree = sp.segment(text)
        assert tree.text() == text, path
        _assert_partition(tree)
        expected = _ast_cuts(text)
        # ast reports qualnames without ordinals, so compare order-preserving lists.
        assert _seg_cuts(tree) == expected, path
        assert tree.parsed, path
        checked += 1
    assert checked == len(files)

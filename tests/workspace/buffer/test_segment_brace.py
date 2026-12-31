"""BUF3: the parser-free brace-depth cutter (``segment_brace``).

Golden outlines per language family (tricky strings, comments, raw strings, templates,
preprocessor lines), naming rules, fallbacks, the extension map, store integration, and a seeded
byte-exact round-trip property over random token soup.

Golden rows are ``(region id, kind, spans)``; for a ``class`` lock node the third item is its
extent (it owns no lines itself).
"""

from __future__ import annotations

import random
import re
from pathlib import Path

import pytest

from scigent.workspace.buffer import segment_brace as sb
from scigent.workspace.buffer import segment_text as st
from scigent.workspace.buffer.types import region_id

GOLDEN = {
    "js": (
        "/r/app.tsx",
        """#!/usr/bin/env node
import { a } from "./a"; // {
/* block { */
@Component({ selector: "x" })
export default class Widget<T> extends Base {
  #count = 0;
  static {
    init();
  }
  constructor(private readonly svc: Svc) {
    super("}");
  }

  /** doc */
  get label(): string {
    return `n=${ this.items.map((i) => `${i}}`).join("{") }`;
  }
  handle = async (e) => {
    const re = /[}{]/g, d = a / b / c;
  };
  [Symbol.iterator]() {}
}

export function top(x) {
  if (x) { return '{'; }
}
const arrow = (a: number): Promise<void> => {
  return a;
};
export const obj = {
  k: 1,
};
interface Shape {
  area(): number;
}
describe("suite", () => {
  it("works", () => {});
});
(function () {
  run();
})();
""",
        [
            ("@global", "global", ((0, 2), (22, 23), (29, 32))),
            ("Widget", "class", (2, 22)),
            ("Widget::@shell", "shell", ((2, 9), (12, 13), (21, 22))),
            ("Widget::constructor", "function", ((9, 12),)),
            ("Widget::label", "function", ((13, 17),)),
            ("Widget::handle", "function", ((17, 20),)),
            ("Widget::[Symbol.iterator]", "function", ((20, 21),)),
            ("top", "function", ((23, 26),)),
            ("arrow", "function", ((26, 29),)),
            ("Shape", "class", (32, 35)),
            ("Shape::@shell", "shell", ((32, 35),)),
            ("~anon", "function", ((35, 38),)),
            ("~anon#2", "function", ((38, 41),)),
        ],
    ),
    "c": (
        "/r/w.cpp",
        """#include <vector>
#define BEGIN {
#ifdef __cplusplus
extern "C" {
#endif
int c_api(void) { return '}'; }
#ifdef __cplusplus
}
#endif

namespace app::core {

template <typename T>
class Box final : public Base<T> {
public:
  Box(T v) : v_{v}, n_(1) {
  }
  // getter
  T get() const noexcept {
    return v_;
  }
  bool operator==(const Box& o) const { return v_ == o.v_; }
private:
  T v_;
};

static int
helper(int a,
       int b)
{
  const char* s = R"raw(}{)raw";
  return 1'000 + a;
}

struct Point { int x, y; };
Point origin = { 0, 0 };

}  // namespace app::core

int Box<int>::count(void) {
  for (int i = 0; i < 3; i++) {
  }
  return 0;
}
""",
        [
            ("@global", "global", ((0, 5), (6, 12), (25, 26), (33, 34), (35, 39))),
            ("c_api", "function", ((5, 6),)),
            ("Box", "class", (12, 25)),
            ("Box::@shell", "shell", ((12, 15), (22, 25))),
            ("Box::Box", "function", ((15, 17),)),
            ("Box::get", "function", ((17, 21),)),
            ("Box::operator==", "function", ((21, 22),)),
            ("helper", "function", ((26, 33),)),
            ("Point", "class", (34, 35)),
            ("Point::@shell", "shell", ((34, 35),)),
            ("Box.count", "function", ((39, 44),)),
        ],
    ),
    "java": (
        "/r/Svc.java",
        '''package a.b;

import java.util.List;

/** Service. */
@Service
public final class Svc<T> extends Base implements Api {
    private static final String S = "}";
    private final char c = '{';

    static {
        load();
    }

    public Svc(int x) {
        super(x);
    }

    @Override
    public <R> List<R> map(Function<T, R> f)
            throws IOException {
        String block = """
            { not a brace }
            """;
        return null;
    }

    enum Mode { A, B }

    interface Cb {
        void call();
    }
}

record Pair(int a, int b) {
    Pair {
        check(a);
    }
}
''',
        [
            ("@global", "global", ((0, 4), (33, 34))),
            ("Svc", "class", (4, 33)),
            ("Svc::@shell", "shell", ((4, 14), (17, 18), (26, 27), (28, 29), (32, 33))),
            ("Svc::Svc", "function", ((14, 17),)),
            ("Svc::map", "function", ((18, 26),)),
            ("Svc::Mode", "class", (27, 28)),
            ("Svc::Mode::@shell", "shell", ((27, 28),)),
            ("Svc::Cb", "class", (29, 32)),
            ("Svc::Cb::@shell", "shell", ((29, 32),)),
            ("Pair", "class", (34, 39)),
            ("Pair::@shell", "shell", ((34, 35), (38, 39))),
            ("Pair::Pair", "function", ((35, 38),)),
        ],
    ),
    "csharp": (
        "/r/Repo.cs",
        '''using System;

namespace Shop.Data
{
    #region models
    [Serializable]
    public partial class Repo<T> : IRepo where T : new()
    {
        private string v = @"C:\\{dir}";
        private string r = $"""{"{"}""";

        public int Count { get; private set; }

        public string this[int i]
        {
            get { return $"{i}"; }
        }

        public async Task<T> FindAsync(int id)
        {
            return await db.Find(id);
        }
    }
    #endregion

    public record Item(int Id);

    public enum Kind { A, B }
}
''',
        [
            ("@global", "global", ((0, 5), (23, 27), (28, 29))),
            ("Repo", "class", (5, 23)),
            ("Repo::@shell", "shell", ((5, 11), (12, 13), (17, 18), (22, 23))),
            ("Repo::Count", "function", ((11, 12),)),
            ("Repo::this", "function", ((13, 17),)),
            ("Repo::FindAsync", "function", ((18, 22),)),
            ("Kind", "class", (27, 28)),
            ("Kind::@shell", "shell", ((27, 28),)),
        ],
    ),
    "go": (
        "/r/srv.go",
        """package srv

import (
	"fmt"
)

// Server serves.
type Server struct {
	name string // {
}

type Store interface {
	Get(k string) (string, error)
}

func (s *Server) Run(addr string,
	opts ...Opt) error {
	q := `}{`
	r := '{'
	go func() {
	}()
	return nil
}

func (g Gen[T]) Next() T {
	var zero T
	return zero
}

func New() *Server {
	return &Server{name: "{"}
}

var defaults = map[string]int{
	"a": 1,
}
""",
        [
            ("@global", "global", ((0, 6), (10, 11), (14, 15), (23, 24), (28, 29), (32, 36))),
            ("Server", "class", (6, 10)),
            ("Server::@shell", "shell", ((6, 10),)),
            ("Store", "class", (11, 14)),
            ("Store::@shell", "shell", ((11, 14),)),
            ("Server.Run", "function", ((15, 23),)),
            ("Gen.Next", "function", ((24, 28),)),
            ("New", "function", ((29, 32),)),
        ],
    ),
    "rust": (
        "/r/lib.rs",
        """#![allow(dead_code)]
use std::{fmt, io};

/// A point.
#[derive(Debug, Clone)]
pub struct Point<'a> {
    name: &'a str,
}

impl<'a> fmt::Display for Point<'a> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let c = '}';
        let s = r#"{"#;
        write!(f, "{}", self.name)
    }
}

impl<T> Stack<T>
where
    T: Clone,
{
    pub fn push(&mut self, t: T) { /* { /* nested } */ */ }
}

pub(crate) async fn run<'b>(x: &'b str) -> &'b str {
    let b = b'{';
    x
}

macro_rules! square {
    ($x:expr) => { $x * $x };
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn works() {}
}
""",
        [
            ("@global", "global", ((0, 3), (8, 9), (16, 17), (23, 24), (28, 29), (32, 33))),
            ("Point", "class", (3, 8)),
            ("Point::@shell", "shell", ((3, 8),)),
            ("impl fmt.Display for Point", "class", (9, 16)),
            ("impl fmt.Display for Point::@shell", "shell", ((9, 10), (15, 16))),
            ("impl fmt.Display for Point::fmt", "function", ((10, 15),)),
            ("impl Stack", "class", (17, 23)),
            ("impl Stack::@shell", "shell", ((17, 21), (22, 23))),
            ("impl Stack::push", "function", ((21, 22),)),
            ("run", "function", ((24, 28),)),
            ("square", "function", ((29, 32),)),
            ("tests", "class", (33, 39)),
            ("tests::@shell", "shell", ((33, 36), (38, 39))),
            ("tests::works", "function", ((36, 38),)),
        ],
    ),
    "kotlin": (
        "/r/App.kt",
        '''package app

/* outer /* inner { */ } */
data class User(val name: String) : Entity() {
    val greeting: String
        get() {
            return "hi ${name.let { "{" }}"
        }

    fun greet(): String {
        val raw = """ { ${name} """
        return raw
    }

    companion object {
        fun create() = User("}")
    }
}

fun <T> List<T>.second(): T {
    return this[1]
}

object Registry {
    init {
        println('{')
    }
}

fun main() = runBlocking {
    launch { }
}
''',
        [
            ("@global", "global", ((0, 2), (18, 19), (22, 23), (28, 29))),
            ("User", "class", (2, 18)),
            ("User::@shell", "shell", ((2, 4), (8, 9), (13, 14), (17, 18))),
            ("User::greeting", "function", ((4, 8),)),
            ("User::greet", "function", ((9, 13),)),
            ("User::Companion", "class", (14, 17)),
            ("User::Companion::@shell", "shell", ((14, 17),)),
            ("List.second", "function", ((19, 22),)),
            ("Registry", "class", (23, 28)),
            ("Registry::@shell", "shell", ((23, 24), (27, 28))),
            ("Registry::init", "function", ((24, 27),)),
            ("main", "function", ((29, 32),)),
        ],
    ),
    "swift": (
        "/r/View.swift",
        '''import SwiftUI

/* a /* nested { */ */
@MainActor
final class Model: ObservableObject {
    @Published var items: [String] = []

    init() {
        let s = #"}"#
    }

    var count: Int {
        items.count
    }

    func add(_ x: String) {
        items.append("\\(x){")
    }
}

extension Model: Equatable {
    static func == (a: Model, b: Model) -> Bool { true }
}

struct ContentView: View {
    var body: some View {
        Text("""
        { multi }
        """)
    }
}

func top() {
    guard true else { return }
}
''',
        [
            ("@global", "global", ((0, 2), (19, 20), (23, 24), (31, 32))),
            ("Model", "class", (2, 19)),
            ("Model::@shell", "shell", ((2, 7), (10, 11), (14, 15), (18, 19))),
            ("Model::init", "function", ((7, 10),)),
            ("Model::count", "function", ((11, 14),)),
            ("Model::add", "function", ((15, 18),)),
            ("extension Model", "class", (20, 23)),
            ("extension Model::@shell", "shell", ((20, 21), (22, 23))),
            ("extension Model::==", "function", ((21, 22),)),
            ("ContentView", "class", (24, 31)),
            ("ContentView::@shell", "shell", ((24, 25), (30, 31))),
            ("ContentView::body", "function", ((25, 30),)),
            ("top", "function", ((32, 35),)),
        ],
    ),
    "php": (
        "/r/Ctl.php",
        """<?php
namespace App\\Http;

use Foo\\Bar;

# a hash comment {
#[Route("/x")]
final class Ctl extends Base
{
    private string $s = '}';

    public function index(): string
    {
        $h = <<<EOT
        { heredoc }
        EOT;
        return "{$h}";
    }

    abstract protected function make();
}

function helper($a) {
    return array_map(function ($x) { return $x; }, $a);
}

$cb = function () {
    return 1;
};
""",
        [
            ("@global", "global", ((0, 5), (21, 22), (25, 26))),
            ("Ctl", "class", (5, 21)),
            ("Ctl::@shell", "shell", ((5, 11), (18, 21))),
            ("Ctl::index", "function", ((11, 18),)),
            ("helper", "function", ((22, 25),)),
            ("cb", "function", ((26, 29),)),
        ],
    ),
}

_EOL = re.compile(r"\r\n|\r|\n")


def _phys(text: str) -> list[str]:
    """Physical lines WITH their EOLs (split on \\r\\n, \\r, \\n only)."""
    out: list[str] = []
    pos = 0
    for m in _EOL.finditer(text):
        out.append(text[pos : m.end()])
        pos = m.end()
    if pos < len(text):
        out.append(text[pos:])
    return out


def _rid(node: st.RegionNode) -> str:
    return "::".join(s.render() for s in node.segments)


def outline(tree: st.RegionTree) -> list[tuple[str, str, object]]:
    return [(_rid(r), r.kind, r.extent if r.kind == "class" else r.spans) for r in tree.regions]


def check_tiling(tree: st.RegionTree, text: str) -> None:
    """Every physical line is owned by exactly one text-bearing region; reassembling the regions'
    lines in line order gives back ``text`` byte for byte; class extents cover their subtree."""
    lines = _phys(text)
    assert tree.line_count == len(lines)
    owner: dict[int, str] = {}
    for r in tree.regions:
        if r.kind == "class":
            assert not r.spans and r.extent is not None
            continue
        for a, b in r.spans:
            assert 0 <= a < b <= len(lines), (r, a, b)
            for i in range(a, b):
                assert i not in owner, f"line {i} owned by {owner[i]} and {_rid(r)}"
                owner[i] = _rid(r)
    assert sorted(owner) == list(range(len(lines)))
    assert "".join(lines[i] for i in sorted(owner)) == text
    by_prefix: dict[tuple, list[tuple[int, int]]] = {}
    for r in tree.regions:
        if r.kind != "class":
            for k in range(1, len(r.segments)):
                by_prefix.setdefault(r.segments[:k], []).extend(r.spans)
    for r in tree.regions:
        if r.kind == "class":
            got = by_prefix.get(r.segments, [])
            assert got and min(a for a, _ in got) == r.extent[0] and max(b for _, b in got) == r.extent[1]
    ids = [region_id("/abs/f", *r.segments) for r in tree.regions]  # every id is grammatical
    assert len(set(ids)) == len(ids)


# --------------------------------------------------------------------------------------------
# Golden outlines per family
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("family", sorted(GOLDEN))
def test_golden_outline(family: str) -> None:
    path, text, want = GOLDEN[family]
    seg = st.segmenter_for(path)
    assert seg.name == f"brace-{family}"
    tree = seg.segment(text)
    assert not tree.unparsed
    assert outline(tree) == want
    check_tiling(tree, text)


@pytest.mark.parametrize("family", sorted(GOLDEN))
@pytest.mark.parametrize("eol", ["\r\n", "\r"])
def test_golden_outline_other_eols(family: str, eol: str) -> None:
    path, text, want = GOLDEN[family]
    other = text.replace("\n", eol)
    tree = st.segmenter_for(path).segment(other)
    assert outline(tree) == want
    check_tiling(tree, other)


@pytest.mark.parametrize("family", sorted(GOLDEN))
def test_no_final_newline_and_mask_shape(family: str) -> None:
    path, text, want = GOLDEN[family]
    trimmed = text.rstrip("\n")
    tree = st.segmenter_for(path).segment(trimmed)
    assert outline(tree) == want
    check_tiling(tree, trimmed)
    masked = sb.mask(text, family)
    assert len(masked) == len(text)
    assert [m.start() for m in _EOL.finditer(masked)] == [m.start() for m in _EOL.finditer(text)]


# --------------------------------------------------------------------------------------------
# Lexer: braces inside literals and comments are not code
# --------------------------------------------------------------------------------------------

_TRICKY = [
    ("js", 'const a = "}"; const b = \'{\'; const c = `${ {x: "}"}.x } }`;\n'),
    ("js", "const r = /[{]/g; const d = x / 2 / y; // }\n"),
    ("js", "const t = `a ${ `b ${ c } }` } {`;\n"),
    ("c", "char c = '{'; const char* s = \"}\"; int n = 1'000'000; /* { */\n"),
    ("c", 'auto r = R"tag({ )" })tag"; auto u = u8R"(})";\n'),
    ("c", "#define OPEN {\n#define CLOSE }\n"),
    ("java", 'String s = """\n  { "nested" }\n  """; char c = \'}\';\n'),
    ("csharp", 'var a = @"C:\\{"" }"; var b = $"""{"{"}"""; var c = $"{x}}";\n'),
    ("csharp", "#if DEBUG {\n#endif\n"),
    ("go", "var a = `{\n}}`; var r = '{'\n"),
    ("rust", 'let a = r##"}"#{"##; let c = \'{\'; let l: &\'a str = "}"; /* { /* } */ { */\n'),
    ("kotlin", 'val s = "${ m["}"] }"; val t = """ ${ "{" } { """; /* a /* { */ } */\n'),
    ("swift", 'let s = "\\(d["}"]!) {"; let r = #"}"#; let m = """\n{\n"""\n'),
    ("php", "$a = '}'; $b = \"{\"; # {\n$h = <<<EOT\n{ }}\nEOT;\n"),
]


@pytest.mark.parametrize(("family", "src"), _TRICKY)
def test_literal_braces_are_masked(family: str, src: str) -> None:
    masked = sb.mask(src, family)
    assert "{" not in masked and "}" not in masked, masked
    assert len(masked) == len(src)
    assert sb.brace_balance_error(src, family) is None


def test_js_template_expression_braces_stay_balanced() -> None:
    src = "function f() {\n  return `${ {a: 1}.a }`;\n}\nfunction g() {}\n"
    assert [x[0] for x in outline(sb.segment(src, "js"))] == ["@global", "f", "g"]


# --------------------------------------------------------------------------------------------
# Names
# --------------------------------------------------------------------------------------------

_NAMES = [
    ("rust", "impl<T: Clone> From<Vec<T>> for Wrapper<T> where T: Default {\n}\n", "impl From for Wrapper"),
    ("rust", "impl Foo {\n}\n", "impl Foo"),
    ("rust", "unsafe impl Send for Ptr {}\n", "impl Send for Ptr"),
    ("go", "func (r *Repo[T]) Save(x T) error {\n}\n", "Repo.Save"),
    ("go", "func (Repo) Name() string {\n}\n", "Repo.Name"),
    ("c", "std::vector<int> ns::Foo<T>::items(int n) const {\n}\n", "ns.Foo.items"),
    ("c", "Foo::~Foo() {\n}\n", "Foo.~Foo"),
    ("c", "unsigned long long\nfib(int n)\n{\n}\n", "fib"),
    ("java", "class A {\n  public static <T> List<T> of(T... xs) {\n  }\n}\n", "A::of"),
    ("csharp", "class A {\n  public T Get<T>(int id) where T : class {\n  }\n}\n", "A::Get"),
    ("kotlin", "fun <T> MutableList<T>.swap(i: Int, j: Int) {\n}\n", "MutableList.swap"),
    ("kotlin", "suspend fun load(): Int {\n}\n", "load"),
    ("swift", "public extension Array where Element: Equatable {\n}\n", "extension Array"),
    ("swift", "struct S {\n  subscript(i: Int) -> Int {\n  }\n}\n", "S::subscript"),
    ("js", "export async function* stream() {\n}\n", "stream"),
    ("js", "Foo.prototype.bar = function () {\n};\n", "Foo.bar"),
    ("js", "export const h: Handler = async (ev) => {\n};\n", "h"),
    ("php", "class A {\n  public static function &make(): self {\n  }\n}\n", "A::make"),
]


@pytest.mark.parametrize(("family", "src", "want"), _NAMES)
def test_header_names(family: str, src: str, want: str) -> None:
    tree = sb.segment(src, family)
    ids = [_rid(r) for r in tree.regions]
    assert want in ids, ids
    check_tiling(tree, src)


def test_anonymous_regions_are_positional_within_scope() -> None:
    src = (
        "describe('a', () => {\n});\n"
        "export default function () {\n}\n"
        "(function () {\n})();\n"
        "export default class {\n  m() {}\n  n() {\n  }\n}\n"
    )
    tree = sb.segment(src, "js")
    assert [_rid(r) for r in tree.regions] == [
        "@global", "~anon", "~anon#2", "~anon#3", "~anon#4", "~anon#4::@shell", "~anon#4::m", "~anon#4::n",
    ]  # fmt: skip
    check_tiling(tree, src)


def test_duplicate_names_get_ordinals_and_forbidden_chars_are_replaced() -> None:
    src = "class P {\n  get x() {\n  }\n  set x(v) {\n  }\n}\nclass Q {\n  bool operator<(const Q& o) const {\n  }\n}\n"
    assert [_rid(r) for r in sb.segment(src, "js").regions][:5] == ["@global", "P", "P::@shell", "P::x", "P::x#2"]
    cpp = "struct Q {\n  bool operator<(const Q& o) const {\n  }\n};\n"
    assert "Q::operator_" in [_rid(r) for r in sb.segment(cpp, "c").regions]


def test_control_flow_and_initializers_stay_in_parent_text() -> None:
    src = (
        "if (x) {\n  y();\n} else {\n  z();\n}\nconst cfg = {\n  a: 1,\n};\nfor (const k of ks) {\n}\n{\n  bare();\n}\n"
    )
    tree = sb.segment(src, "js")
    assert outline(tree) == [("@global", "global", ((0, 13),))]
    go = 'func f() {\n}\nvar m = map[string]int{\n\t"a": 1,\n}\n'
    assert [_rid(r) for r in sb.segment(go, "go").regions] == ["@global", "f"]


def test_namespaces_are_transparent_and_rust_mod_is_a_container() -> None:
    cs = "namespace A.B {\n  class C {\n    void M() {\n    }\n  }\n  namespace D {\n    class E {}\n  }\n}\n"
    tree = sb.segment(cs, "csharp")
    assert outline(tree) == [
        ("@global", "global", ((0, 1), (5, 6), (7, 9))),
        ("C", "class", (1, 5)),
        ("C::@shell", "shell", ((1, 2), (4, 5))),
        ("C::M", "function", ((2, 4),)),
        ("E", "class", (6, 7)),
        ("E::@shell", "shell", ((6, 7),)),
    ]
    one_line = "namespace D { class E {\n} }\n"  # E shares the namespace's opening line
    assert outline(sb.segment(one_line, "csharp")) == [("@global", "global", ((0, 2),))]
    ts = "declare module 'x' {\n  export function f(): void {\n  }\n}\n"
    assert [_rid(r) for r in sb.segment(ts, "js").regions] == ["@global", "f"]
    rs = "mod m {\n    fn a() {\n    }\n}\n"
    assert [_rid(r) for r in sb.segment(rs, "rust").regions] == ["@global", "m", "m::@shell", "m::a"]


def test_depth_is_capped_at_one_inside_containers() -> None:
    src = "class A {\n  class B {\n    void f() {\n    }\n  }\n  void g() {\n  }\n}\n"
    tree = sb.segment(src, "java")
    assert outline(tree) == [
        ("@global", "global", ()),
        ("A", "class", (0, 8)),
        ("A::@shell", "shell", ((0, 1), (7, 8))),
        ("A::B", "class", (1, 5)),
        ("A::B::@shell", "shell", ((1, 5),)),
        ("A::g", "function", ((5, 7),)),
    ]


def test_leading_comments_attach_and_blank_lines_break_them() -> None:
    src = "// about f\n/** doc */\nfunction f() {\n}\n\n// loose\n\nfunction g() {\n}\n"
    tree = sb.segment(src, "js")
    assert outline(tree) == [
        ("@global", "global", ((4, 7),)),
        ("f", "function", ((0, 4),)),
        ("g", "function", ((7, 9),)),
    ]


def test_cpp_initializer_list_with_brace_init_is_one_region() -> None:
    src = "Foo::Foo()\n    : a_{1}\n    , b_{2}\n{\n    run();\n}\nvoid g() {}\n"
    tree = sb.segment(src, "c")
    assert outline(tree) == [
        ("@global", "global", ()),
        ("Foo.Foo", "function", ((0, 6),)),
        ("g", "function", ((6, 7),)),
    ]


def test_access_labels_stay_in_the_shell() -> None:
    src = "class C {\npublic:\n  void f() {\n  }\nprivate:\n  int x;\n};\n"
    tree = sb.segment(src, "c")
    assert outline(tree)[2:] == [("C::@shell", "shell", ((0, 2), (4, 7))), ("C::f", "function", ((2, 4),))]


# --------------------------------------------------------------------------------------------
# Fallbacks
# --------------------------------------------------------------------------------------------

_BROKEN = [
    ("js", "function f() {\n  if (x) {\n}\n"),
    ("js", "}\nfunction f() {}\n"),
    ("c", "/* never closed {\nint f() {}\n"),
    ("js", "const t = `abc ${ x\n"),
    ("rust", 'let s = r#"open\n'),
    ("kotlin", "/* /* */\nfun f() {}\n"),
]


@pytest.mark.parametrize(("family", "src"), _BROKEN)
def test_failed_sanity_gives_one_whole_file_region(family: str, src: str) -> None:
    tree = sb.segment(src, family)
    assert tree.unparsed
    assert outline(tree) == [("@global", "global", ((0, st.count_lines(src)),))]
    assert sb.BraceSegmenter(family).validate(src) is not None


def test_empty_and_trivial_inputs() -> None:
    for fam in sb.BRACE_FAMILIES:
        assert outline(sb.segment("", fam)) == [("@global", "global", ())]
        assert outline(sb.segment("\n\n", fam)) == [("@global", "global", ((0, 2),))]
        assert sb.BraceSegmenter(fam).validate("int x;\n") is None


def test_internal_error_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: object, **k: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(sb, "classify_header", boom)
    tree = sb.segment("function f() {\n}\n", "js")
    assert tree.unparsed and outline(tree) == [("@global", "global", ((0, 2),))]


# --------------------------------------------------------------------------------------------
# Extension map
# --------------------------------------------------------------------------------------------


@pytest.fixture
def _fresh_registry():
    st._reset_registry_for_tests()
    yield
    st._reset_registry_for_tests()


@pytest.mark.usefixtures("_fresh_registry")
def test_extension_map_routes_every_family() -> None:
    names = st.registered_suffixes()
    for fam, exts in sb.BRACE_FAMILIES.items():
        for e in exts:
            assert names[e] == f"brace-{fam}"
            assert st.segmenter_for(f"/r/x{e.upper()}").name == f"brace-{fam}"
    assert names[".md"] == "markdown" and ".json" not in names
    assert st.segmenter_for("/r/a.json", validate=True).name == "json"


@pytest.mark.usefixtures("_fresh_registry")
def test_explicit_registration_wins_over_builtins() -> None:
    other = st.WholeFileSegmenter("mine")
    st.register_segmenter([".ts"], other, replace=True)
    assert st.segmenter_for("/r/a.ts") is other
    with pytest.raises(ValueError):
        st.register_segmenter([".rs"], st.WholeFileSegmenter("x"))  # built-in present: needs replace


# --------------------------------------------------------------------------------------------
# Store integration (normalized text-path tree with class lock nodes)
# --------------------------------------------------------------------------------------------

_TS = "export class Box {\n  a() {\n    return 1;\n  }\n\n  b() {\n    return 2;\n  }\n}\n\nfunction top() {\n}\n"


def test_store_edits_two_methods_and_inserts_inside_the_class(tmp_path: Path) -> None:
    from scigent.workspace.buffer.store import BufferStore
    from scigent.workspace.buffer.types import BufferLimits, Edit, InsertRegion, Position, TextAnchor
    from scigent.workspace.interfaces import Owner

    a, b = Owner("a", None, 1.0), Owner("b", None, 2.0)
    p = tmp_path / "m.ts"
    p.write_bytes(_TS.encode())
    path = str(p)
    store = BufferStore(BufferLimits(lock_wait_s=0.2))
    ids = [r.id.split("::", 1)[1] for r in store.snapshot(path).regions]
    assert ids == ["@global", "Box", "Box::@shell", "Box::a", "Box::b", "top"]
    assert store.apply(Edit(region_id(path, "Box", "a"), TextAnchor("return 1"), "return 10"), a).ok
    assert store.apply(Edit(region_id(path, "Box", "b"), TextAnchor("return 2"), "return 20"), b).ok
    store.release_owner(a)
    store.release_owner(b)
    r = store.apply(InsertRegion(region_id(path, "Box"), Position("end"), "  c() {\n    return 3;\n  }"), a)
    assert r.ok, r
    text = store.snapshot(path).text()
    assert "return 10" in text and "return 20" in text
    assert text.index("c() {") < text.index("}\n\nfunction top")  # inside the class body
    ids = [r.id.split("::", 1)[1] for r in store.snapshot(path).regions]
    assert ids == ["@global", "Box", "Box::@shell", "Box::a", "Box::b", "Box::c", "top"]


# --------------------------------------------------------------------------------------------
# Round-trip property: random token soup, every family, every EOL
# --------------------------------------------------------------------------------------------

_SOUP = [
    "{", "}", "{", "}", "(", ")", ";", " ", "  ", "\t", "\n", "\n", "\r\n", "\r", "x", "f()", "1'0", "a/b",
    "/", "//c", "/*", "*/", "/* {} */", '"', "'", "`", "${", "#", "#[a]", "@d", "r#\"", "\"#", 'R"(', ')"',
    '"""', "<<<E\n", "\nE;", "\\", "\\(", "$", "@\"", "class C ", "struct S ", "fn f() ", "func (r T) m() ",
    "function g() ", "fun h() ", "impl X for Y ", "namespace N ", "if (x) ", "=> ", "= ", "public void m() ",
    "type T struct ", "#define X {", "<?php\n", "\u00e9", "\x00",
]  # fmt: skip


@pytest.mark.parametrize("family", sorted(sb.BRACE_FAMILIES))
def test_roundtrip_property_random_soup(family: str) -> None:
    rng = random.Random(f"brace-{family}")
    for _ in range(250):
        text = "".join(rng.choice(_SOUP) for _ in range(rng.randint(0, 60)))
        tree = sb.segment(text, family)  # never raises
        check_tiling(tree, text)


@pytest.mark.parametrize("family", sorted(GOLDEN))
def test_roundtrip_property_mutated_fixtures(family: str) -> None:
    """Delete / duplicate random lines and characters of a real fixture: still a byte-exact tiling."""
    _, text, _ = GOLDEN[family]
    rng = random.Random(f"mut-{family}")
    for _ in range(60):
        chars = list(text)
        for _ in range(rng.randint(1, 4)):
            i = rng.randrange(len(chars))
            if rng.random() < 0.5:
                del chars[i]
            else:
                chars.insert(i, rng.choice("{}\"'`/*\n\r#"))
        mutated = "".join(chars)
        check_tiling(sb.segment(mutated, family), mutated)

"""BUF1: invariant R1 (plan 02 section 3.2) over a corpus.

``encode(materialize(load(b))) == b`` for every bufferable ``b``, where load = decode, split, compute
string interiors and trim each region with its prefix. The region partition here is a stand-in for
the segmenter (BUF2): top-level defs/classes and methods one level inside classes, by ``ast`` line
spans (owner decision Q15: depth 1). R1 must hold for ANY partition and prefix, so every file is
also checked with adversarial prefixes.

Corpus: (a) every ``.py``/``.pyi``/``.md`` in this repository, (b) CPython's ``Lib/`` if present
(a deterministic sample by default; set ``SCIGENT_R1_FULL=1`` for every file), (c) generated edge
cases (section 6 of plan 02) and seeded random files.
"""

from __future__ import annotations

import ast
import codecs
import os
import random
import subprocess
import sysconfig
import warnings
from pathlib import Path

import pytest

from scigent.workspace.buffer import textcodec as tc

REPO = Path(__file__).resolve().parents[3]
FULL = os.environ.get("SCIGENT_R1_FULL") == "1"
LIB_SAMPLE = 150  # files from CPython Lib/ in the default run
_PY = (".py", ".pyi")
_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "build", "dist", "__pycache__", ".mypy_cache"}

# --------------------------------------------------------------------------------------------
# Stand-in segmentation and the R1 check
# --------------------------------------------------------------------------------------------


def _depth1_prefixes(contents: list[str], text: str) -> list[str]:
    """Per-line region prefix: "" for @global; the def/class line's indent for regions; methods
    inside classes take their own indent (the class shell keeps the class indent)."""
    prefixes = [""] * len(contents)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return prefixes

    def span(node: ast.stmt) -> range:
        decos = getattr(node, "decorator_list", None) or []
        start = min([d.lineno for d in decos] + [node.lineno])
        return range(start - 1, min(node.end_lineno or node.lineno, len(contents)))

    def mark(node: ast.stmt) -> None:
        rows = span(node)
        if rows.start >= len(contents):
            return
        p = tc.leading_ws(contents[node.lineno - 1]) if node.lineno - 1 < len(contents) else ""
        for i in rows:
            prefixes[i] = p

    defs = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    for node in tree.body:
        if isinstance(node, defs):
            mark(node)
            if isinstance(node, ast.ClassDef):
                for child in node.body:
                    if isinstance(child, defs):
                        mark(child)
    return prefixes


def _chunks(prefixes: list[str]) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []
    start = 0
    for i in range(1, len(prefixes) + 1):
        if i == len(prefixes) or prefixes[i] != prefixes[start]:
            out.append((start, i, prefixes[start]))
            start = i
    return out


def _materialize(decoded: tc.DecodedFile, prefixes: list[str], interior: frozenset[int]) -> bytes:
    contents = list(decoded.lines)
    restored: list[str] = []
    for a, b, p in _chunks(prefixes):
        stored = tc.trim_lines(contents[a:b], p, interior, start=a)
        restored.extend(tc.restore_lines(stored, p))
    return decoded.encode(restored, decoded.eol.eols(len(restored)))


def r1_failures(data: bytes, *, python: bool, seed: int = 0) -> list[str]:
    """Return the R1 checks that failed for ``data`` ([] = pass, also for unbufferable input)."""
    try:
        decoded = tc.decode_bytes(data, python=python)
    except tc.UnbufferableText:
        return []
    contents = list(decoded.lines)
    interior = tc.string_interior_lines(contents) if python else frozenset()
    fails: list[str] = []
    if decoded.encode() != data:
        fails.append("codec")
    plans: dict[str, list[str]] = {
        "global": [""] * len(contents),
        "depth1": _depth1_prefixes(contents, decoded.text) if python else [""] * len(contents),
    }
    rng = random.Random(seed)
    pool = sorted({tc.leading_ws(c) for c in contents} | {"", "\t", "  ", "        "})
    random_plan: list[str] = []
    while len(random_plan) < len(contents):
        random_plan.extend([rng.choice(pool)] * rng.randint(1, 12))
    plans["random"] = random_plan[: len(contents)]
    for name, prefixes in plans.items():
        if _materialize(decoded, prefixes, interior) != data:
            fails.append(name)
    return fails


# --------------------------------------------------------------------------------------------
# (a) repository corpus
# --------------------------------------------------------------------------------------------


def _walk(root: Path, suffixes: tuple[str, ...], skip: set[str]) -> list[Path]:
    out: list[Path] = []
    for here, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in skip)
        out.extend(Path(here) / n for n in names if n.endswith(suffixes))
    return sorted(out)


def _repo_files() -> list[Path]:
    try:
        out = subprocess.run(
            ["git", "ls-files", "-co", "--exclude-standard", "*.py", "*.pyi", "*.md"],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        ).stdout
        files = [REPO / line for line in out.splitlines() if line]
    except (OSError, subprocess.SubprocessError):
        files = _walk(REPO, (*_PY, ".md"), _SKIP_DIRS)
    return sorted(p for p in files if p.is_file())


def _check_files(files: list[Path]) -> tuple[int, list[str]]:
    checked = 0
    bad: list[str] = []
    for p in files:
        try:
            data = p.read_bytes()
        except OSError:
            continue
        checked += 1
        fails = r1_failures(data, python=p.suffix in _PY, seed=checked)
        if fails:
            bad.append(f"{p}: {fails}")
    return checked, bad


def test_r1_repository_corpus():
    files = _repo_files()
    assert len(files) > 50, "repository corpus unexpectedly small"
    checked, bad = _check_files(files)
    assert checked > 50
    assert not bad, "R1 failed:\n" + "\n".join(bad[:20])


# --------------------------------------------------------------------------------------------
# (b) CPython Lib/
# --------------------------------------------------------------------------------------------


def _stdlib_files() -> list[Path]:
    lib = Path(sysconfig.get_paths()["stdlib"])
    if not lib.is_dir():
        return []
    files = _walk(lib, _PY, {"site-packages", "__pycache__"})
    if FULL or len(files) <= LIB_SAMPLE:
        return files
    # Deterministic sample, always including the test-suite files that exercise odd encodings.
    odd = [p for p in files if "encoding" in p.name or "bad" in p.name or "coding" in p.name]
    rest = random.Random(1729).sample(files, LIB_SAMPLE)
    return sorted(set(odd[:30]) | set(rest))


def test_r1_cpython_lib():
    files = _stdlib_files()
    if not files:
        pytest.skip("CPython Lib/ not present")
    checked, bad = _check_files(files)
    assert checked
    assert not bad, "R1 failed:\n" + "\n".join(bad[:20])


# --------------------------------------------------------------------------------------------
# (c) generated edge cases
# --------------------------------------------------------------------------------------------

_BASE = (
    '"""Module doc."""\n'
    "import os\n"
    "\n"
    "\n"
    "@decorator(\n"
    "    arg=1,\n"
    ")\n"
    "def top(a,\n"
    "  b):  \n"
    '    s = """\n'
    "under-indented   \n"
    "  trailing inside string\t\n"
    '"""\n'
    "    t = f'''{a}\n"
    "  {b!r:>{10}}\n"
    "'''\n"
    "    return s  # comment  \n"
    "\n"
    "class C:\n"
    "    x = 1\n"
    "\n"
    "    @property\n"
    "    def p(self):\n"
    "        return self.x\n"
    "\n"
    "    @p.setter\n"
    "    def p(self, v):\n"
    "        self.x = v\n"
    "\n"
    "    class Inner:\n"
    "        def m(self):\n"
    "            pass\n"
    "\n"
    "if __name__ == '__main__':\n"
    "    top(1, 2)\n"
)


def _with_eol(text: str, eol: str) -> str:
    return text.replace("\n", eol)


GENERATED: dict[str, tuple[bytes, bool]] = {
    "lf": (_BASE.encode(), True),
    "crlf": (_with_eol(_BASE, "\r\n").encode(), True),
    "cr": (_with_eol(_BASE, "\r").encode(), True),
    "mixed_eol": (
        "".join(line + ("\r\n", "\n", "\r")[i % 3] for i, line in enumerate(_BASE.split("\n")[:-1])).encode(),
        True,
    ),
    "bom": (codecs.BOM_UTF8 + _BASE.encode(), True),
    "bom_crlf": (codecs.BOM_UTF8 + _with_eol(_BASE, "\r\n").encode(), True),
    "cp1252_cookie": (("# -*- coding: cp1252 -*-\n" + _BASE + "e = '€ œ ÿ'\n").encode("cp1252"), True),
    "latin1_cookie_crlf": (_with_eol("# vim: set fileencoding=latin-1 :\nx = 'ÿ'\n", "\r\n").encode("latin-1"), True),
    "tabs": (b"class T:\n\tdef m(self):\n\t\tif x:\n\t\t\treturn 1\n\t\treturn 2\n", True),
    "mixed_tab_space": (b"class T:\n \tdef m(self):\n \t    return 1\n\t def n(self):\n\t \tpass\n", True),
    "trailing_ws": (b"x = 1   \ny = 'a  '  \nz = '''\n  q  \n'''\t\n", True),
    "under_indented_triple": (
        b'class A:\n    def m(self):\n        return """\nzero\n  two\n    four\n"""\n',
        True,
    ),
    "fstring_multiline": (b'def f(x):\n    return f"""\n{x}\n  {x +\n1}\n"""\n', True),
    "formfeed": (b"import os\n\x0c\ndef f():\n    pass\n\x0c\nclass C:\n\x0c    def m(self): pass\n", True),
    "u2028_in_string": ('def f():\n    s = "a\u2028b"\n    t = """x\u2029\n  y\x85"""\n'.encode(), True),
    "no_final_newline": (b"def f():\n    return 1", True),
    "no_final_newline_crlf": (b"x = 1\r\ny = 2", True),
    "only_newlines": (b"\n\r\n\r", True),
    "empty": (b"", True),
    "syntax_error": (b"def f(:\n    pass\n  s = '''\nunterminated\n", True),
    "lower_indent_continuation": (b"class C:\n    def m(self):\n        x = [\n1,\n  2]\n        return x\n", True),
    "comments_around_defs": (
        b"# banner\n\n# lead\n@d\ndef f():\n    pass\n    # trail deeper\n# trail same\n",
        True,
    ),
    "md_crlf": (_with_eol("# Title\n\nText  \n\n## Sub\n\n```py\n    code\n```\n", "\r\n").encode(), False),
    "md_bom_no_final": (codecs.BOM_UTF8 + b"Setext\n======\n\npara", False),
    "utf16_le_text": (codecs.BOM_UTF16_LE + "a = 1\r\nb = 'ü'\n".encode("utf-16-le"), False),
    "utf16_be_text": (codecs.BOM_UTF16_BE + "a = 1\rb\n".encode("utf-16-be"), False),
    "utf32_le_text": (codecs.BOM_UTF32_LE + "x\ny\r\n".encode("utf-32-le"), False),
    "toml_like": (b'[tool]\nname = "x"   \n\n[tool.sub]\n\tkey = 1\n', False),
}


@pytest.mark.parametrize("name", sorted(GENERATED))
def test_r1_generated_edge_cases(name):
    data, python = GENERATED[name]
    # Every generated case except the deliberately broken ones must be bufferable.
    tc.decode_bytes(data, python=python)
    assert r1_failures(data, python=python) == []


def test_generated_cases_exercise_the_codec():
    """The edge cases really hit the paths they are named for."""
    d = tc.decode_bytes(GENERATED["mixed_eol"][0], python=True)
    assert d.eol.exceptions
    assert tc.decode_bytes(GENERATED["cp1252_cookie"][0], python=True).encoding == "cp1252"
    assert tc.decode_bytes(GENERATED["bom"][0], python=True).bom == codecs.BOM_UTF8
    assert tc.decode_bytes(GENERATED["no_final_newline"][0], python=True).eol.final_eol is False
    assert tc.decode_bytes(GENERATED["utf16_le_text"][0], python=False).encoding == "utf-16-le"
    under = tc.decode_bytes(GENERATED["under_indented_triple"][0], python=True)
    assert tc.string_interior_lines(list(under.lines)) == frozenset({3, 4, 5, 6})
    prefixes = _depth1_prefixes(list(under.lines), under.text)
    assert prefixes[1] == "    "  # method region prefix
    stored = tc.trim_lines(list(under.lines)[1:], "    ", tc.string_interior_lines(list(under.lines)), start=1)
    assert [x.raw for x in stored] == [False, False, True, True, True, True]


_FRAGMENTS = [
    "def f():",
    "    return 1",
    "class K:",
    "    def m(self):",
    "        pass",
    '    s = """',
    "text inside",
    '"""',
    "x = 'é'",
    "# comment",
    "",
    "   ",
    "\t\tvalue = [",
    "1, 2]",
    "\x0c",
    "y = '\u2028'",
    "  trailing  ",
    "@dec",
    "z = f'''{1}",
    "'''",
]


@pytest.mark.parametrize("seed", range(40))
def test_r1_random_files(seed):
    rng = random.Random(seed)
    n = rng.randint(0, 40)
    lines = [rng.choice(_FRAGMENTS) for _ in range(n)]
    eols = [rng.choice(["\n", "\r\n", "\r"]) for _ in range(n)]
    if n and rng.random() < 0.3:
        eols[-1] = ""
    text = tc.assemble(lines, eols)
    bom = codecs.BOM_UTF8 if rng.random() < 0.2 else b""
    data = bom + text.encode()
    for python in (True, False):
        assert r1_failures(data, python=python, seed=seed) == [], (seed, python, data)

"""Static pre-run check for model-written Python scripts (research POC).

Parses a script (and the local modules it imports) without running it and returns a report:

* **findings**: rule violations. ``refuse`` blocks the run (including any file operation whose
  path can't be determined before the run); ``ask`` needs the user's approval (a determined path
  outside the session's reach); ``info`` is informational.
* **imports**: every import, classified as stdlib / local / third-party.
* **file_ops**: every recognised file operation with its kind (read / write / delete), every
  path it can touch (``<dir>/**`` = anything under a fixed folder), and whether all of them are
  inside the reach.
* **pins**: sha256 of every analysed file, so the launcher can refuse to run anything that
  changed after the check.

The rules implement the "allowed subset" in README.md: no dunder attributes or dunder bare names
(short allow-lists aside), no namespace-returning built-ins, no exec/eval/compile, literal-only
getattr/setattr/delattr, no star imports, and refuse-lists for standard-library modules and
members that load native code, start processes, load code or introspect frames.

Paths are evaluated statically and flow-insensitively: every assignment of a name contributes
its possible values (also inside functions), function parameters take the values of every call
site, a local function call takes the values of its returns, loops over literal lists and over
``glob``/``rglob``/``iterdir``/``os.listdir``/``os.scandir``/``os.walk`` of a fixed folder bind
"something under that folder", ``range``/``enumerate`` counters are numbers (safe inside a file
name), and ``sys.argv[i]`` is the real argument when the command line is known.

Usage::

    python static_check.py [--read DIR]... [--write DIR]... [--cwd DIR] [--allow-network] [--json]
                           script.py [script args...]

Exit codes: 0 ok, 1 needs approval, 2 refused, 3 could not analyse.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

# --------------------------------------------------------------------------------------------
# Rule tables
# --------------------------------------------------------------------------------------------

#: Dunder bare names a script may use (``if __name__ == "__main__":``, module metadata).
ALLOWED_DUNDER_NAMES = frozenset(
    {"__name__", "__file__", "__doc__", "__all__", "__version__", "__author__", "__slots__"}
)
#: Dunder attributes a script may use (``super().__init__()``, ``cls.__name__``).
ALLOWED_DUNDER_ATTRS = frozenset(
    {"__init__", "__name__", "__qualname__", "__doc__", "__version__", "__enter__", "__exit__", "__post_init__"}
)
#: Non-dunder attributes that reach frames, code objects or globals.
FRAME_ATTRS = frozenset(
    {
        "f_globals", "f_locals", "f_builtins", "f_back", "f_code", "tb_frame", "tb_next",
        "gi_frame", "gi_code", "cr_frame", "cr_code", "ag_frame", "ag_code",
        "co_code", "co_consts", "func_globals", "func_code", "im_func",
    }
)
#: Built-ins refused anywhere they appear (called, aliased or passed).
REFUSED_BUILTINS = frozenset({"exec", "eval", "compile", "breakpoint", "globals", "locals", "vars", "__import__"})
#: Built-ins allowed only when called directly with a literal attribute name.
LITERAL_NAME_BUILTINS = frozenset({"getattr", "setattr", "delattr"})

#: Modules refused outright (a dotted entry also covers its submodules).
REFUSED_MODULES = {
    # native code
    "ctypes": "loads native libraries",
    "_ctypes": "loads native libraries",
    "cffi": "loads native libraries",
    "_winapi": "raw Windows API (CreateFile, CreateProcess)",
    "msvcrt": "raw C runtime access",
    "winreg": "Windows registry",
    "_winreg": "Windows registry",
    "fcntl": "raw file descriptor control",
    "resource": "process resource limits",
    "mmap": "memory-mapped files",
    # processes
    "subprocess": "starts processes",
    "_posixsubprocess": "starts processes",
    "multiprocessing": "starts processes",
    "concurrent.futures.process": "starts processes",
    "pty": "starts processes",
    "webbrowser": "starts processes",
    "concurrent.interpreters": "sub-interpreters",
    "_interpreters": "sub-interpreters",
    "_xxsubinterpreters": "sub-interpreters",
    # code loading and introspection
    "marshal": "loads code objects",
    "pickle": "unpickling can call any function",
    "_pickle": "unpickling can call any function",
    "shelve": "pickle-backed",
    "dill": "pickle-backed",
    "cloudpickle": "pickle-backed",
    "copyreg": "pickle internals",
    "gc": "reaches arbitrary objects",
    "inspect": "reaches frames and globals",
    "importlib": "dynamic imports and custom loaders",
    "imp": "dynamic imports",
    "zipimport": "custom importer",
    "runpy": "runs other code",
    "code": "interactive interpreter",
    "codeop": "compiles code",
    "pydoc": "imports and runs code",
    "types": "builds functions and code objects",
    "builtins": "reaches exec/eval/__import__",
    # building, installing
    "ensurepip": "installs packages",
    "venv": "creates environments",
    "distutils": "builds native code",
    "setuptools": "builds native code",
    "pip": "installs packages",
    "pyximport": "compiles native code",
    # signals and debugging
    "signal": "signal handlers",
    "faulthandler": "low-level crash hooks",
    "sys.monitoring": "execution hooks",
    # common third-party native loaders
    "numpy.ctypeslib": "loads native libraries",
    "win32api": "raw Windows API",
    "clr": "loads .NET assemblies",
    "jpype": "loads a JVM",
}

#: Modules refused unless the session allows network access.
NETWORK_MODULES = {
    m: "network access"
    for m in (
        "socket", "_socket", "ssl", "http", "urllib.request", "ftplib", "smtplib", "poplib", "imaplib",
        "telnetlib", "xmlrpc", "socketserver", "asyncio.subprocess", "requests", "httpx", "aiohttp", "urllib3",
    )
}

#: Members refused inside otherwise-allowed modules.
REFUSED_MEMBERS = {
    "os": {
        "system", "popen", "startfile", "add_dll_directory", "kill", "killpg", "putenv", "unsetenv",
        "fork", "forkpty", "execl", "execle", "execlp", "execlpe", "execv", "execve", "execvp", "execvpe",
        "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe",
        "posix_spawn", "posix_spawnp", "plock", "setuid", "setgid",
    },
    "sys": {
        "modules", "_getframe", "_current_frames", "meta_path", "path_hooks", "path_importer_cache",
        "settrace", "setprofile", "addaudithook", "remote_exec", "breakpointhook", "monitoring",
    },
    "platform": {"popen", "_syscmd_file", "_syscmd_ver"},
}

#: Members whose *write* rebinds global state (``sys.path = ...``, ``os.environ[...] = ...``).
REFUSED_WRITES = {"sys": {"path", "stdout", "stderr"}, "os": {"environ"}}


# --------------------------------------------------------------------------------------------
# File operations the pre-run summary recognises: callee -> (kind, path arg index, path kwarg names)
# --------------------------------------------------------------------------------------------

_P = ("path", "file", "fname", "filepath_or_buffer", "path_or_buf", "io", "excel_writer", "src", "dst")

FUNCTION_OPS: dict[str, tuple[tuple[str, int, tuple[str, ...]], ...]] = {
    "open": (("open", 0, ("file",)),),
    "io.open": (("open", 0, ("file",)),),
    "gzip.open": (("open", 0, ("filename",)),),
    "bz2.open": (("open", 0, ("filename",)),),
    "lzma.open": (("open", 0, ("filename",)),),
    "os.remove": (("delete", 0, _P),),
    "os.unlink": (("delete", 0, _P),),
    "os.rmdir": (("delete", 0, _P),),
    "os.removedirs": (("delete", 0, _P),),
    "os.truncate": (("write", 0, _P),),
    "os.chmod": (("write", 0, _P),),
    "os.mkdir": (("write", 0, _P),),
    "os.makedirs": (("write", 0, ("name",) + _P),),
    "os.listdir": (("read", 0, _P),),
    "os.scandir": (("read", 0, _P),),
    "os.walk": (("read", 0, ("top",)),),
    "os.rename": (("delete", 0, ("src",)), ("write", 1, ("dst",))),
    "os.replace": (("delete", 0, ("src",)), ("write", 1, ("dst",))),
    "os.open": (("write", 0, _P),),
    "shutil.rmtree": (("delete", 0, _P),),
    "shutil.copy": (("read", 0, ("src",)), ("write", 1, ("dst",))),
    "shutil.copy2": (("read", 0, ("src",)), ("write", 1, ("dst",))),
    "shutil.copyfile": (("read", 0, ("src",)), ("write", 1, ("dst",))),
    "shutil.copytree": (("read", 0, ("src",)), ("write", 1, ("dst",))),
    "shutil.move": (("delete", 0, ("src",)), ("write", 1, ("dst",))),
    "glob.glob": (("read", 0, ("pathname",)),),
    "glob.iglob": (("read", 0, ("pathname",)),),
    "sqlite3.connect": (("write", 0, ("database",)),),
    "numpy.load": (("read", 0, ("file",)),),
    "numpy.loadtxt": (("read", 0, ("fname",)),),
    "numpy.genfromtxt": (("read", 0, ("fname",)),),
    "numpy.fromfile": (("read", 0, ("file",)),),
    "numpy.save": (("write", 0, ("file",)),),
    "numpy.savez": (("write", 0, ("file",)),),
    "numpy.savez_compressed": (("write", 0, ("file",)),),
    "numpy.savetxt": (("write", 0, ("fname",)),),
    "numpy.memmap": (("write", 0, ("filename",)),),
    "matplotlib.pyplot.savefig": (("write", 0, ("fname",)),),
}
for _reader in ("csv", "excel", "parquet", "json", "table", "pickle", "hdf", "feather", "orc", "stata", "sas", "spss", "fwf", "xml"):
    FUNCTION_OPS[f"pandas.read_{_reader}"] = (("read", 0, _P),)

#: Methods recognised on any receiver (``df.to_csv(...)``, ``fig.savefig(...)``).
METHOD_OPS: dict[str, tuple[str, int, tuple[str, ...]]] = {
    "savefig": ("write", 0, ("fname",)),
    "tofile": ("write", 0, ("fid", "file")),
}
for _writer in ("csv", "excel", "parquet", "json", "pickle", "hdf", "feather", "orc", "stata", "html", "latex", "markdown", "xml"):
    METHOD_OPS[f"to_{_writer}"] = ("write", 0, _P)

#: Methods on a ``Path(...)`` receiver: name -> kind (``target`` = second path in the first arg).
PATH_METHODS = {
    "read_text": "read", "read_bytes": "read", "iterdir": "read", "glob": "read", "rglob": "read",
    "write_text": "write", "write_bytes": "write", "touch": "write", "mkdir": "write", "chmod": "write",
    "unlink": "delete", "rmdir": "delete", "rename": "move", "replace": "move", "open": "open",
}
PATH_CONSTRUCTORS = frozenset({"pathlib.Path", "pathlib.PurePath", "pathlib.WindowsPath", "pathlib.PosixPath"})



# --------------------------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------------------------


@dataclass
class Finding:
    """One rule result at a source location."""

    severity: str  # refuse | ask | info
    rule: str
    file: str
    line: int
    message: str


@dataclass
class FileOp:
    """One recognised file operation and every path it can touch."""

    kind: str  # read | write | delete
    file: str
    line: int
    call: str
    paths: list[str]  # absolute; "<dir>/**" = anything under <dir>; empty = not determinable
    in_reach: bool | None


@dataclass
class Report:
    """The result of a pre-run check."""

    verdict: str = "ok"  # ok | needs_approval | refused
    findings: list[Finding] = field(default_factory=list)
    imports: dict[str, list[str]] = field(default_factory=lambda: {"stdlib": [], "local": [], "third_party": []})
    file_ops: list[FileOp] = field(default_factory=list)
    pins: dict[str, str] = field(default_factory=dict)

    def finish(self) -> Report:
        """Derive the verdict and sort/dedupe the lists."""
        sev = {f.severity for f in self.findings}
        self.verdict = "refused" if "refuse" in sev else "needs_approval" if "ask" in sev else "ok"
        for k in self.imports:
            self.imports[k] = sorted(set(self.imports[k]))
        return self


# --------------------------------------------------------------------------------------------
# Reach
# --------------------------------------------------------------------------------------------


def _norm(p: str) -> str:
    return os.path.normcase(os.path.realpath(p))


@dataclass(frozen=True)
class Reach:
    """Folders (or files) the session may read, and the subset it may write."""

    read: tuple[str, ...] = ()
    write: tuple[str, ...] = ()

    @staticmethod
    def _within(path: str, roots: tuple[str, ...]) -> bool:
        p = _norm(path)
        return any(p == r or p.startswith(r.rstrip(os.sep) + os.sep) for r in roots)

    def allows(self, path: str, kind: str) -> bool:
        """Whether ``kind`` access to ``path`` (or anything under it) is inside the reach."""
        roots = self.write if kind in ("write", "delete") else self.read + self.write
        return self._within(path, tuple(_norm(r) for r in roots))


# --------------------------------------------------------------------------------------------
# Static values
#
# A value is a frozenset of the things an expression can evaluate to, or None when it can't be
# determined. An empty set means the code never runs with any value (e.g. an uncalled function).
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Sub:
    """Any path strictly under ``root``."""

    root: str


@dataclass(frozen=True)
class Seq:
    """An iterable whose elements are any of ``items``."""

    items: frozenset


@dataclass(frozen=True)
class Tup:
    """A tuple whose element ``i`` is any of ``items[i]`` (``None`` = undeterminable)."""

    items: tuple


@dataclass(frozen=True)
class Entry:
    """An ``os.DirEntry`` for something strictly under ``root``."""

    root: str


class _Atom:
    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return self.name


COMP = _Atom("COMP")  # one path component of unknown text: never empty, ".", ".." or containing a separator
NUM = _Atom("NUM")  # a number
HANDLE = _Atom("HANDLE")  # an open file object or in-memory buffer, not a path

Value = "frozenset | None"
MAX_VALUES = 64


def _has_sep(s: str) -> bool:
    return "/" in s or "\\" in s


def _has_dotdot(s: str) -> bool:
    return ".." in Path(s).parts


def _is_abs(s: str) -> bool:
    return os.path.isabs(s) or (len(s) > 1 and s[1] == ":")


def _union(*vals):
    out: set = set()
    for v in vals:
        if v is None:
            return None
        out |= v
    return frozenset(out) if len(out) <= MAX_VALUES else None


def _product(a, b, fn):
    if a is None or b is None:
        return None
    out = set()
    for x in a:
        for y in b:
            r = fn(x, y)
            if r is None:
                return None
            out.add(r)
    return frozenset(out) if len(out) <= MAX_VALUES else None


def _map(v, fn):
    if v is None:
        return None
    out = set()
    for x in v:
        r = fn(x)
        if r is None:
            return None
        out.add(r)
    return frozenset(out)


def _concat(x, y):
    """``x + y`` on strings (``+`` or an f-string)."""
    unknown = (COMP, NUM)
    if isinstance(x, str) and isinstance(y, str):
        return x + y
    if x in unknown and y in unknown:
        return COMP
    if x in unknown and isinstance(y, str):
        return COMP if not _has_sep(y) else None
    if isinstance(x, str) and y in unknown:
        if not _has_sep(x):
            return COMP
        head = x.rstrip("/\\") if x.endswith(("/", "\\")) else os.path.dirname(x)
        return Sub(head or os.sep)
    if isinstance(x, Sub) and (y in unknown or (isinstance(y, str) and not _has_sep(y))):
        return x
    return None


def _join(x, y):
    """``x / y`` or ``os.path.join(x, y)``."""
    if isinstance(y, str):
        if _is_abs(y):
            return y
        if isinstance(x, str):
            return os.path.normpath(os.path.join(x, y)) if _has_dotdot(y) else os.path.join(x, y)
        if isinstance(x, Sub) and not _has_dotdot(y):
            return x
        return None
    if y in (COMP, NUM):
        if isinstance(x, str):
            return Sub(x)
        return x if isinstance(x, Sub) else None
    if isinstance(y, Sub):
        if _is_abs(y.root):
            return y
        if isinstance(x, str):
            return Sub(os.path.join(x, y.root))
        return x if isinstance(x, Sub) else None
    return None


def _glob_root(pattern: str) -> str:
    """The fixed folder a glob pattern can only match under."""
    parts = Path(pattern).parts
    fixed = []
    for p in parts:
        if any(c in p for c in "*?["):
            break
        fixed.append(p)
    return os.path.join(*fixed) if fixed else "."


# --------------------------------------------------------------------------------------------
# Scopes and bindings
# --------------------------------------------------------------------------------------------


class _Scope:
    def __init__(self, node: ast.AST, parent: _Scope | None, kind: str) -> None:
        self.node = node
        self.parent = parent
        self.kind = kind  # module | function | class | lambda
        self.bind: dict[str, list[tuple]] = {}

    def add(self, name: str, binding: tuple) -> None:
        self.bind.setdefault(name, []).append(binding)


class _ScopeBuilder(ast.NodeVisitor):
    """Collects every binding of every name, per scope (flow-insensitive)."""

    def __init__(self, tree: ast.Module) -> None:
        self.module = _Scope(tree, None, "module")
        self.cur = self.module
        self.scope_of: dict[int, _Scope] = {}
        self.calls: list[ast.Call] = []
        self.callees: set[int] = set()
        self.loads: dict[str, list[ast.Name]] = {}
        self.returns: dict[ast.AST, list[ast.expr]] = {}
        self._func: list[ast.AST] = []
        self.visit(tree)

    def visit(self, node: ast.AST):
        self.scope_of[id(node)] = self.cur
        return super().visit(node)

    def _bind_target(self, target: ast.expr, make) -> None:
        def walk(t: ast.expr, path):
            if isinstance(t, ast.Name):
                self.cur.add(t.id, make(path) if path is not None else ("unknown",))
            elif isinstance(t, (ast.Tuple, ast.List)):
                for i, e in enumerate(t.elts):
                    starred = isinstance(e, ast.Starred)
                    walk(e.value if starred else e, None if starred or path is None else path + (i,))
            elif isinstance(t, ast.Starred):
                walk(t.value, None)

        walk(target, ())

    def visit_Assign(self, node: ast.Assign) -> None:
        for t in node.targets:
            self._bind_target(t, lambda p: ("pick", node.value, p, False))
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            self._bind_target(node.target, lambda p: ("pick", node.value, p, False))
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self._bind_target(node.target, lambda p: ("unknown",))
        self.generic_visit(node)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self.cur.add(node.target.id, ("pick", node.value, (), False))
        self.generic_visit(node)

    def visit_For(self, node: ast.For) -> None:
        self._bind_target(node.target, lambda p: ("pick", node.iter, p, True))
        self.generic_visit(node)

    visit_AsyncFor = visit_For

    def visit_comprehension(self, node: ast.comprehension) -> None:
        self._bind_target(node.target, lambda p: ("pick", node.iter, p, True))
        self.generic_visit(node)

    def visit_withitem(self, node: ast.withitem) -> None:
        if node.optional_vars is not None:
            self._bind_target(node.optional_vars, lambda p: ("pick", node.context_expr, p, False))
        self.generic_visit(node)

    def _function(self, node, kind: str) -> None:
        method = self.cur.kind == "class"
        if not isinstance(node, ast.Lambda):
            self.cur.add(node.name, ("def", node))
            for d in node.decorator_list:
                self.visit(d)
        for d in [*node.args.defaults, *[d for d in node.args.kw_defaults if d is not None]]:
            self.visit(d)
        outer = self.cur
        self.cur = _Scope(node, outer, kind)
        a = node.args
        for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs]:
            self.cur.add(arg.arg, ("unknown",) if method or kind == "lambda" else ("param", node, arg.arg))
        for arg in (a.vararg, a.kwarg):
            if arg is not None:
                self.cur.add(arg.arg, ("unknown",))
        self._func.append(node)
        self.returns.setdefault(node, [])
        body = node.body if isinstance(node.body, list) else [node.body]
        for stmt in body:
            self.visit(stmt)
        if isinstance(node, ast.Lambda):
            self.returns[node].append(node.body)
        self._func.pop()
        self.cur = outer

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._function(node, "function")

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._function(node, "lambda")

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.cur.add(node.name, ("unknown",))
        for d in [*node.decorator_list, *node.bases, *[k.value for k in node.keywords]]:
            self.visit(d)
        outer = self.cur
        self.cur = _Scope(node, outer, "class")
        for stmt in node.body:
            self.visit(stmt)
        self.cur = outer

    def visit_Return(self, node: ast.Return) -> None:
        if self._func and node.value is not None:
            self.returns[self._func[-1]].append(node.value)
        self.generic_visit(node)

    def visit_Global(self, node: ast.Global) -> None:
        for n in node.names:
            self.cur.add(n, ("unknown",))
            self.module.add(n, ("unknown",))

    visit_Nonlocal = visit_Global

    def visit_Import(self, node: ast.Import) -> None:
        for a in node.names:
            self.cur.add(a.asname or a.name.split(".")[0], ("unknown",))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for a in node.names:
            if a.name != "*":
                self.cur.add(a.asname or a.name, ("unknown",))

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name:
            self.cur.add(node.name, ("unknown",))
        self.generic_visit(node)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.name:
            self.cur.add(node.name, ("unknown",))
        self.generic_visit(node)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        if node.name:
            self.cur.add(node.name, ("unknown",))

    def visit_Call(self, node: ast.Call) -> None:
        self.calls.append(node)
        self.callees.add(id(node.func))
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self.loads.setdefault(node.id, []).append(node)


def _lookup(name: str, scope: _Scope) -> tuple[_Scope, list[tuple]] | None:
    """The scope ``name`` resolves to from ``scope`` (class bodies are skipped from inner scopes)."""
    s: _Scope | None = scope
    first = True
    while s is not None:
        if name in s.bind and (first or s.kind != "class"):
            return s, s.bind[name]
        first = False
        s = s.parent
    return None


# --------------------------------------------------------------------------------------------
# Evaluator
# --------------------------------------------------------------------------------------------

_SEQ_WRAPPERS = frozenset({"sorted", "list", "tuple", "set", "frozenset", "reversed"})
_HANDLE_CALLS = frozenset({"open", "io.open", "io.StringIO", "io.BytesIO", "gzip.open", "bz2.open", "lzma.open"})


class _Evaluator:
    """Statically evaluates expressions to the set of values (paths) they can take."""

    def __init__(self, mc: _ModuleChecker, scopes: _ScopeBuilder) -> None:
        self.mc = mc
        self.s = scopes
        self._active: set[tuple] = set()

    def value(self, node: ast.expr):
        """The possible values of ``node`` (``None`` = undeterminable)."""
        return self.ev(node, self.s.scope_of.get(id(node), self.s.module))

    # -- core --------------------------------------------------------------------------------
    def ev(self, node: ast.expr | None, scope: _Scope):
        if node is None:
            return None
        key = ("ev", id(node))
        if key in self._active:
            return None  # recursion
        self._active.add(key)
        try:
            return self._ev(node, scope)
        finally:
            self._active.discard(key)

    def _ev(self, node: ast.expr, scope: _Scope):
        if isinstance(node, ast.Constant):
            if isinstance(node.value, str):
                return frozenset({node.value})
            if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
                return frozenset({NUM})
            return None
        if isinstance(node, ast.Name):
            return self.name(node.id, scope)
        if isinstance(node, ast.JoinedStr):
            acc = frozenset({""})
            for part in node.values:
                v = self.ev(part.value, scope) if isinstance(part, ast.FormattedValue) else self.ev(part, scope)
                v = _map(v, lambda e: e if isinstance(e, str) or e in (COMP, NUM) else (e if isinstance(e, Sub) else None))
                acc = _product(acc, v, _concat)
            return acc
        if isinstance(node, ast.BinOp):
            left, right = self.ev(node.left, scope), self.ev(node.right, scope)
            if isinstance(node.op, ast.Add):
                return _product(left, right, _concat)
            if isinstance(node.op, ast.Div):
                return _product(left, right, _join)
            if left is not None and right is not None and left <= {NUM} and right <= {NUM}:
                return frozenset({NUM})
            return None
        if isinstance(node, ast.IfExp):
            return _union(self.ev(node.body, scope), self.ev(node.orelse, scope))
        if isinstance(node, ast.NamedExpr):
            return self.ev(node.value, scope)
        if isinstance(node, ast.Tuple):
            return frozenset({Tup(tuple(self.ev(e, scope) for e in node.elts))})
        if isinstance(node, (ast.List, ast.Set)):
            items = self.iter_elems(node, scope)
            return None if items is None else frozenset({Seq(items)})
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            items = self.ev(node.elt, scope)
            return None if items is None else frozenset({Seq(items)})
        if isinstance(node, ast.Subscript):
            return self._subscript(node, scope)
        if isinstance(node, ast.Attribute):
            return self._attribute(node, scope)
        if isinstance(node, ast.Call):
            return self._call(node, scope)
        return None

    def name(self, ident: str, scope: _Scope):
        if ident == "__file__":
            return frozenset({str(self.mc.path)})
        hit = _lookup(ident, scope)
        if hit is None:
            return None
        _, bindings = hit
        return _union(*(self.binding(b) for b in bindings)) if bindings else None

    def binding(self, b: tuple):
        kind = b[0]
        if kind == "pick":
            _, src, path, from_iter = b
            sc = self.s.scope_of.get(id(src), self.s.module)
            v = self.iter_elems(src, sc) if from_iter else self.ev(src, sc)
            for i in path:
                v = self._index(v, i)
            return v
        if kind == "param":
            return self.param(b[1], b[2])
        return None

    @staticmethod
    def _index(v, i: int):
        if v is None:
            return None
        out = set()
        for e in v:
            if isinstance(e, Tup) and i < len(e.items) and e.items[i] is not None:
                out |= e.items[i]
            else:
                return None
        return frozenset(out)

    # -- parameters and returns ------------------------------------------------------------
    def _def_of(self, func: ast.expr, scope: _Scope) -> ast.AST | None:
        if not isinstance(func, ast.Name):
            return None
        hit = _lookup(func.id, scope)
        if hit is None:
            return None
        defs = [b[1] for b in hit[1] if b[0] == "def"]
        return defs[0] if len(defs) == 1 and len(hit[1]) == 1 else None

    def param(self, fn: ast.AST, name: str):
        key = ("param", id(fn), name)
        if key in self._active:
            return None
        self._active.add(key)
        try:
            # The function must only ever be called, never passed around.
            for load in self.s.loads.get(fn.name, []):
                if id(load) not in self.s.callees and self._def_of(load, self.s.scope_of[id(load)]) is fn:
                    return None
            a = fn.args
            positional = [x.arg for x in [*a.posonlyargs, *a.args]]
            defaults = dict(zip(positional[len(positional) - len(a.defaults):], a.defaults))
            defaults.update({x.arg: d for x, d in zip(a.kwonlyargs, a.kw_defaults) if d is not None})
            values = []
            for call in self.s.calls:
                sc = self.s.scope_of[id(call)]
                if self._def_of(call.func, sc) is not fn:
                    continue
                if any(isinstance(x, ast.Starred) for x in call.args) or any(k.arg is None for k in call.keywords):
                    return None
                arg = None
                if name in positional and positional.index(name) < len(call.args):
                    arg = call.args[positional.index(name)]
                else:
                    arg = next((k.value for k in call.keywords if k.arg == name), None)
                if arg is not None:
                    values.append(self.ev(arg, sc))
                elif name in defaults:
                    d = defaults[name]
                    values.append(self.ev(d, self.s.scope_of[id(d)]))
                else:
                    return None
            return _union(*values) if values else frozenset()
        finally:
            self._active.discard(key)

    def returns(self, fn: ast.AST):
        rets = self.s.returns.get(fn, [])
        if not rets:
            return None
        return _union(*(self.ev(r, self.s.scope_of[id(r)]) for r in rets))

    # -- iteration ---------------------------------------------------------------------------
    def iter_elems(self, node: ast.expr, scope: _Scope):
        """The possible elements of iterating ``node``."""
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            if any(isinstance(e, ast.Starred) for e in node.elts):
                return None
            return _union(*(self.ev(e, scope) for e in node.elts)) if node.elts else frozenset()
        if isinstance(node, ast.Dict):
            return _union(*(self.ev(k, scope) for k in node.keys if k is not None)) if node.keys else frozenset()
        if isinstance(node, ast.Call):
            callee = self.mc.dotted(node.func)
            args = node.args
            if callee in _SEQ_WRAPPERS and len(args) == 1:
                return self.iter_elems(args[0], scope)
            if callee == "range":
                return frozenset({NUM})
            if callee == "enumerate" and args:
                inner = self.iter_elems(args[0], scope)
                return None if inner is None else frozenset({Tup((frozenset({NUM}), inner))})
            if callee == "zip" and args:
                return frozenset({Tup(tuple(self.iter_elems(a, scope) for a in args))})
            if callee in ("glob.glob", "glob.iglob") and args:
                pat = self.ev(args[0], scope)
                return _map(pat, lambda p: Sub(_glob_root(p)) if isinstance(p, str) else None)
            if callee == "os.listdir":
                return frozenset({COMP}) if not args or self.ev(args[0], scope) is not None else None
            if callee == "os.scandir":
                root = self.ev(args[0], scope) if args else frozenset({"."})
                return _map(root, lambda r: Entry(r) if isinstance(r, str) else (Entry(r.root) if isinstance(r, Sub) else None))
            if callee == "os.walk" and args:
                root = self.ev(args[0], scope)
                if root is None or not all(isinstance(r, (str, Sub)) for r in root):
                    return None
                dirs = _union(root, frozenset(Sub(r) if isinstance(r, str) else r for r in root))
                names = frozenset({Seq(frozenset({COMP}))})
                return frozenset({Tup((dirs, names, names))})
            if isinstance(node.func, ast.Attribute) and node.func.attr in ("glob", "rglob", "iterdir") and callee is None:
                base = self.ev(node.func.value, scope)
                return _map(base, lambda b: Sub(b) if isinstance(b, str) else (b if isinstance(b, Sub) else None))
            if isinstance(node.func, ast.Attribute) and node.func.attr in ("items", "keys", "values") and isinstance(node.func.value, ast.Dict):
                d = node.func.value
                keys = _union(*(self.ev(k, scope) for k in d.keys if k is not None))
                vals = _union(*(self.ev(v, scope) for v in d.values))
                return {"keys": keys, "values": vals}.get(node.func.attr, frozenset({Tup((keys, vals))}))
        v = self.ev(node, scope)
        if v is None:
            return None
        out = set()
        for e in v:
            if isinstance(e, Seq):
                out |= e.items
            elif isinstance(e, Tup) and all(x is not None for x in e.items):
                for x in e.items:
                    out |= x
            else:
                return None
        return frozenset(out)

    # -- subscripts, attributes, calls --------------------------------------------------------
    def _subscript(self, node: ast.Subscript, scope: _Scope):
        if self.mc.dotted(node.value) == "sys.argv":
            idx = node.slice
            if isinstance(idx, ast.Constant) and isinstance(idx.value, int) and 0 <= idx.value < len(self.mc.c.argv):
                return frozenset({self.mc.c.argv[idx.value]})
            return None
        base = self.ev(node.value, scope)
        if base is None:
            return None
        idx = node.slice
        out = set()
        for e in base:
            if isinstance(e, Seq) and not isinstance(idx, ast.Slice):
                out |= e.items
            elif isinstance(e, Seq):
                out.add(e)
            elif isinstance(e, Tup) and isinstance(idx, ast.Constant) and isinstance(idx.value, int) and -len(e.items) <= idx.value < len(e.items):
                item = e.items[idx.value]
                if item is None:
                    return None
                out |= item
            else:
                return None
        return frozenset(out)

    def _attribute(self, node: ast.Attribute, scope: _Scope):
        dotted = self.mc.dotted(node)
        if dotted in ("os.sep", "os.path.sep"):
            return frozenset({os.sep})
        if dotted is not None:
            return None
        base = self.ev(node.value, scope)
        attr = node.attr

        def one(e):
            if attr == "parent":
                if isinstance(e, str):
                    return str(Path(e).parent)
                return e if isinstance(e, Sub) else None  # parent of something strictly under r is under-or-at r
            if attr in ("name", "stem", "suffix"):
                if isinstance(e, str):
                    return getattr(Path(e), attr)
                return COMP if isinstance(e, (Sub, Entry)) or e is COMP else None
            if attr == "path" and isinstance(e, Entry):
                return Sub(e.root)
            return None

        out = _map(base, one)
        if out is not None and attr == "parent":
            # Sub(r).parent can also be r itself.
            out = frozenset(out | {e.root for e in base if isinstance(e, Sub)})
        return out

    def _call(self, node: ast.Call, scope: _Scope):
        callee = self.mc.dotted(node.func)
        args = node.args
        if any(isinstance(a, ast.Starred) for a in args):
            return None
        if callee in PATH_CONSTRUCTORS or callee == "os.path.join":
            if not args:
                return frozenset({"."})
            acc = self.ev(args[0], scope)
            for a in args[1:]:
                acc = _product(acc, self.ev(a, scope), _join)
            return acc
        if callee in ("os.path.abspath", "os.path.realpath", "os.path.normpath", "os.fspath", "str") and len(args) == 1:
            return self.ev(args[0], scope)
        if callee == "os.path.dirname" and len(args) == 1:
            base = self.ev(args[0], scope)
            out = _map(base, lambda e: (os.path.dirname(e) or ".") if isinstance(e, str) else (e if isinstance(e, Sub) else None))
            return None if out is None else frozenset(out | {e.root for e in base if isinstance(e, Sub)})
        if callee == "os.path.basename" and len(args) == 1:
            return _map(self.ev(args[0], scope), lambda e: os.path.basename(e) if isinstance(e, str) else (COMP if isinstance(e, Sub) or e is COMP else None))
        if callee == "os.path.expanduser" and len(args) == 1:
            return _map(self.ev(args[0], scope), lambda e: os.path.expanduser(e) if isinstance(e, str) else None)
        if callee in ("os.getcwd", "pathlib.Path.cwd"):
            return frozenset({self.mc.c.cwd})
        if callee == "pathlib.Path.home":
            return frozenset({os.path.expanduser("~")})
        if callee in _HANDLE_CALLS or callee in ("tempfile.TemporaryFile", "tempfile.NamedTemporaryFile", "tempfile.SpooledTemporaryFile"):
            return frozenset({HANDLE})
        if callee in _SEQ_WRAPPERS and len(args) == 1:
            items = self.iter_elems(args[0], scope)
            return None if items is None else frozenset({Seq(items)})
        if callee in ("len", "int", "round", "abs", "hash"):
            return frozenset({NUM})
        if callee is None and isinstance(node.func, ast.Attribute):
            return self._method(node, scope)
        fn = self._def_of(node.func, scope)
        if fn is not None:
            return self.returns(fn)
        return None

    def _method(self, node: ast.Call, scope: _Scope):
        attr = node.func.attr
        if attr in ("glob", "rglob", "iterdir"):
            items = self.iter_elems(node, scope)
            return None if items is None else frozenset({Seq(items)})
        if attr == "open":
            return frozenset({HANDLE})
        base = self.ev(node.func.value, scope)
        if attr in ("resolve", "absolute", "expanduser", "as_posix") and not node.args:
            return _map(base, lambda e: os.path.expanduser(e) if isinstance(e, str) else (e if isinstance(e, Sub) else None))
        if attr == "joinpath":
            acc = base
            for a in node.args:
                acc = _product(acc, self.ev(a, scope), _join)
            return acc
        if attr in ("with_suffix", "with_name") and len(node.args) == 1:
            arg = self.ev(node.args[0], scope)

            def swap(e, s):
                if isinstance(e, str) and isinstance(s, str):
                    return str(getattr(Path(e), attr)(s))
                if isinstance(e, Sub) and attr == "with_suffix" and (s in (COMP, NUM) or (isinstance(s, str) and not _has_sep(s))):
                    return e
                return None

            return _product(base, arg, swap)
        return None


# --------------------------------------------------------------------------------------------
# Checker
# --------------------------------------------------------------------------------------------


def _is_dunder(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


def _matches(dotted: str, table: dict[str, str]) -> str | None:
    """The reason ``dotted`` (or any dotted prefix of it) is in ``table``."""
    parts = dotted.split(".")
    for i in range(len(parts), 0, -1):
        hit = table.get(".".join(parts[:i]))
        if hit is not None:
            return hit
    return None


#: Bare names that :meth:`_ModuleChecker.dotted` resolves without an import.
_BUILTIN_CALLEES = frozenset({"open", "str", "sorted", "list", "tuple", "set", "frozenset", "reversed",
                              "range", "enumerate", "zip", "len", "int", "round", "abs", "hash"})
#: File operations whose path argument defaults to the working directory.
_DEFAULT_CWD_OPS = frozenset({"os.listdir", "os.scandir", "os.walk"})


class _ModuleChecker(ast.NodeVisitor):
    """Checks one source file and records findings, imports and file operations."""

    def __init__(self, checker: Checker, path: Path, tree: ast.Module) -> None:
        self.c = checker
        self.path = path
        self.file = str(path)
        self.aliases: dict[str, str] = {}
        for node in ast.walk(tree):  # aliases are flow-insensitive, like the bindings
            if isinstance(node, ast.Import):
                for a in node.names:
                    self.aliases[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
            elif isinstance(node, ast.ImportFrom):
                for a in node.names:
                    if a.name != "*":
                        full = f"{node.module}.{a.name}" if node.module else a.name
                        self.aliases[a.asname or a.name] = full if node.level == 0 else f"<local>.{full}"
        self.ev = _Evaluator(self, _ScopeBuilder(tree))

    # -- helpers -------------------------------------------------------------------------------
    def _add(self, severity: str, rule: str, node: ast.AST, message: str) -> None:
        self.c.report.findings.append(Finding(severity, rule, self.file, getattr(node, "lineno", 0), message))

    def dotted(self, node: ast.expr) -> str | None:
        """``os.path.join`` -> ``"os.path.join"`` through import aliases; ``None`` if not rooted in one."""
        if isinstance(node, ast.Name):
            if node.id in self.aliases:
                return self.aliases[node.id]
            return node.id if node.id in _BUILTIN_CALLEES and _lookup(node.id, self.ev.s.module) is None else None
        if isinstance(node, ast.Attribute):
            base = self.dotted(node.value)
            return f"{base}.{node.attr}" if base else None
        return None

    def _arg(self, call: ast.Call, index: int, names: tuple[str, ...]) -> ast.expr | None:
        if index < len(call.args) and not any(isinstance(a, ast.Starred) for a in call.args[: index + 1]):
            return call.args[index]
        for kw in call.keywords:
            if kw.arg in names:
                return kw.value
        return None

    def _record_op(self, kind: str, call: ast.Call, callee: str, path_node: ast.expr | None) -> None:
        if path_node is None:
            if callee not in _DEFAULT_CWD_OPS:
                return  # e.g. df.to_csv() with no path returns a string
            value = frozenset({"."})
        else:
            value = self.ev.value(path_node)
        if value is not None:
            value = frozenset(e for e in value if e is not HANDLE)
            if not value:
                return  # a file object (already checked where it was opened), or code that never runs
        targets: list[tuple[str, bool]] = []
        for e in value or ():
            if isinstance(e, str):
                targets.append((os.path.abspath(os.path.join(self.c.cwd, e)), False))
            elif isinstance(e, Sub):
                targets.append((os.path.abspath(os.path.join(self.c.cwd, e.root)), True))
            else:
                targets = []
                break
        if not targets:
            self.c.report.file_ops.append(FileOp(kind, self.file, call.lineno, callee, [], None))
            self._add("refuse", "dynamic-path", call,
                      f"{callee}: the path can't be determined before the run; build it from literals, __file__, "
                      "a fixed folder, a loop over a literal list, or a listing of a fixed folder")
            return
        shown = sorted({p + (os.sep + "**" if sub else "") for p, sub in targets})
        outside = sorted({s for (p, _), s in zip(targets, [p + (os.sep + "**" if sub else "") for p, sub in targets])
                          if not self.c.reach.allows(p, kind)})
        self.c.report.file_ops.append(FileOp(kind, self.file, call.lineno, callee, shown, not outside))
        if outside:
            self._add("ask", "outside-reach", call, f"{callee}: {kind} {', '.join(outside)} is outside the session's reach")

    # -- imports -------------------------------------------------------------------------------
    def _check_module(self, dotted: str, node: ast.AST) -> None:
        reason = _matches(dotted, REFUSED_MODULES)
        if reason:
            self._add("refuse", "refused-module", node, f"import {dotted}: {reason}")
            return
        if not self.c.allow_network:
            reason = _matches(dotted, NETWORK_MODULES)
            if reason:
                self._add("refuse", "network-module", node, f"import {dotted}: {reason} (session has no network)")
                return
        self._check_member(dotted, node)

    def _check_member(self, dotted: str, node: ast.AST) -> None:
        parts = dotted.split(".")
        for i in range(1, len(parts)):
            members = REFUSED_MEMBERS.get(".".join(parts[:i]))
            if members and parts[i] in members:
                self._add("refuse", "refused-member", node, f"{'.'.join(parts[: i + 1])} is not allowed")
                return

    def _classify(self, top: str, node: ast.AST, level: int = 0, module: str | None = None) -> None:
        local = self.c.find_local(self.path, top if level == 0 else module, level)
        if local is not None:
            self.c.report.imports["local"].append(str(local))
            self.c.queue(local)
        elif level:
            self._add("refuse", "unresolved-relative-import", node, f"relative import {'.' * level}{module or ''} not found")
        elif top in sys.stdlib_module_names:
            self.c.report.imports["stdlib"].append(top)
        else:
            self.c.report.imports["third_party"].append(top)
            self._add("info", "third-party", node, f"import {top}: third-party; classified against the venv at launch")

    def visit_Import(self, node: ast.Import) -> None:
        for a in node.names:
            self._check_module(a.name, node)
            self._classify(a.name.split(".")[0], node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        if node.level == 0:
            self._check_module(mod, node)
            self._classify(mod.split(".")[0], node)
        else:
            self._classify("", node, node.level, mod)
        for a in node.names:
            if a.name == "*":
                self._add("refuse", "star-import", node, f"from {'.' * node.level}{mod} import *: names must be explicit")
                continue
            if node.level == 0:
                self._check_module(f"{mod}.{a.name}" if mod else a.name, node)
            if _is_dunder(a.name):
                self._add("refuse", "dunder-import", node, f"import of {a.name} is not allowed")
        self.generic_visit(node)

    # -- names and attributes ---------------------------------------------------------------
    def visit_Name(self, node: ast.Name) -> None:
        if node.id in REFUSED_BUILTINS and node.id not in self.aliases:
            self._add("refuse", "refused-builtin", node, f"{node.id} is not allowed")
        elif _is_dunder(node.id) and node.id not in ALLOWED_DUNDER_NAMES:
            self._add("refuse", "dunder-name", node, f"{node.id} is not allowed")
        elif node.id in LITERAL_NAME_BUILTINS and node.id not in self.aliases and not getattr(node, "_direct_call", False):
            self._add("refuse", "aliased-reflection", node, f"{node.id} may only be called directly with a literal name")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if _is_dunder(node.attr) and node.attr not in ALLOWED_DUNDER_ATTRS:
            self._add("refuse", "dunder-attribute", node, f".{node.attr} is not allowed")
        elif node.attr in FRAME_ATTRS:
            self._add("refuse", "frame-attribute", node, f".{node.attr} reaches frames or globals")
        dotted = self.dotted(node)
        if dotted and not dotted.startswith("<local>"):
            reason = _matches(dotted, REFUSED_MODULES)
            if reason:
                self._add("refuse", "refused-module", node, f"{dotted}: {reason}")
            else:
                self._check_member(dotted, node)
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                base, _, attr = dotted.rpartition(".")
                if attr in REFUSED_WRITES.get(base, ()):
                    self._add("refuse", "global-rebind", node, f"assigning {dotted} is not allowed")
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        key = node.slice
        if isinstance(key, ast.Constant) and isinstance(key.value, str) and _is_dunder(key.value):
            self._add("refuse", "dunder-key", node, f"[{key.value!r}] is not allowed")
        dotted = self.dotted(node.value)
        if dotted and isinstance(node.ctx, (ast.Store, ast.Del)):
            base, _, attr = dotted.rpartition(".")
            if attr in REFUSED_WRITES.get(base, ()):
                self._add("refuse", "global-rebind", node, f"writing {dotted}[...] is not allowed")
        self.generic_visit(node)

    # -- calls ----------------------------------------------------------------------------------
    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Name) and func.id in LITERAL_NAME_BUILTINS and func.id not in self.aliases:
            func._direct_call = True  # type: ignore[attr-defined]
            name_arg = node.args[1] if len(node.args) > 1 else None
            if not (isinstance(name_arg, ast.Constant) and isinstance(name_arg.value, str)):
                self._add("refuse", "dynamic-attribute", node, f"{func.id} needs a literal attribute name")
            elif _is_dunder(name_arg.value) and name_arg.value not in ALLOWED_DUNDER_ATTRS:
                self._add("refuse", "dunder-attribute", node, f"{func.id}(..., {name_arg.value!r}) is not allowed")
        callee = self.dotted(func)
        if callee in FUNCTION_OPS:
            for kind, idx, names in FUNCTION_OPS[callee]:
                if kind == "open":
                    kind = self._open_kind(node)
                self._record_op(kind, node, callee, self._arg(node, idx, names))
        elif isinstance(func, ast.Attribute) and callee is None:
            if func.attr in PATH_METHODS and self._looks_like_path(func.value):
                self._path_method(node, func)
            elif func.attr in METHOD_OPS:
                kind, idx, names = METHOD_OPS[func.attr]
                self._record_op(kind, node, f".{func.attr}", self._arg(node, idx, names))
        self.generic_visit(node)

    def _looks_like_path(self, node: ast.expr, seen: frozenset = frozenset()) -> bool:
        """Whether ``node`` is a ``pathlib`` object, so ``.unlink()`` is ``Path.unlink`` and not ``str.replace``.

        Decided by how the value is produced (constructors, ``/``, path methods, loop variables over
        ``glob``/``iterdir``, parameters whose every argument is a path), never by its value.
        """
        if id(node) in seen:
            return False
        seen = seen | {id(node)}
        scope = self.ev.s.scope_of.get(id(node), self.ev.s.module)
        if isinstance(node, ast.Call):
            callee = self.dotted(node.func)
            if callee in PATH_CONSTRUCTORS or callee in ("pathlib.Path.cwd", "pathlib.Path.home"):
                return True
            if isinstance(node.func, ast.Attribute) and node.func.attr in (
                    "resolve", "absolute", "expanduser", "joinpath", "with_suffix", "with_name"):
                return self._looks_like_path(node.func.value, seen)
            fn = self.ev._def_of(node.func, scope)
            rets = self.ev.s.returns.get(fn, []) if fn is not None else []
            return bool(rets) and all(self._looks_like_path(r, seen) for r in rets)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return self._looks_like_path(node.left, seen)
        if isinstance(node, ast.IfExp):
            return self._looks_like_path(node.body, seen) and self._looks_like_path(node.orelse, seen)
        if isinstance(node, ast.NamedExpr):
            return self._looks_like_path(node.value, seen)
        if isinstance(node, ast.Attribute):
            return node.attr == "parent" and self._looks_like_path(node.value, seen)
        if isinstance(node, ast.Subscript):
            return self._yields_paths(node.value, seen)
        if isinstance(node, ast.Name):
            hit = _lookup(node.id, scope)
            if hit is None or not hit[1]:
                return False
            return all(self._binding_is_path(b, seen) for b in hit[1])
        return False

    def _binding_is_path(self, b: tuple, seen: frozenset) -> bool:
        if b[0] == "pick":
            _, src, path, from_iter = b
            if path:
                return False
            return self._yields_paths(src, seen) if from_iter else self._looks_like_path(src, seen)
        if b[0] == "param":
            fn, name = b[1], b[2]
            a = fn.args
            positional = [x.arg for x in [*a.posonlyargs, *a.args]]
            args = []
            for call in self.ev.s.calls:
                if self.ev._def_of(call.func, self.ev.s.scope_of[id(call)]) is not fn:
                    continue
                if name in positional and positional.index(name) < len(call.args):
                    args.append(call.args[positional.index(name)])
                else:
                    kw = next((k.value for k in call.keywords if k.arg == name), None)
                    if kw is None:
                        return False
                    args.append(kw)
            return bool(args) and all(self._looks_like_path(x, seen) for x in args)
        return False

    def _yields_paths(self, node: ast.expr, seen: frozenset) -> bool:
        """Whether iterating ``node`` yields ``pathlib`` objects."""
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in ("glob", "rglob", "iterdir"):
                return self._looks_like_path(node.func.value, seen)
            if self.dotted(node.func) in _SEQ_WRAPPERS and node.args:
                return self._yields_paths(node.args[0], seen)
            return False
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return bool(node.elts) and all(self._looks_like_path(e, seen) for e in node.elts)
        if isinstance(node, (ast.ListComp, ast.GeneratorExp, ast.SetComp)):
            return self._looks_like_path(node.elt, seen)
        if isinstance(node, ast.Name):
            hit = _lookup(node.id, self.ev.s.scope_of.get(id(node), self.ev.s.module))
            return bool(hit and hit[1]) and all(
                b[0] == "pick" and not b[2] and not b[3] and self._yields_paths(b[1], seen) for b in hit[1])
        return False

    def _open_kind(self, call: ast.Call, mode_index: int = 1) -> str:
        mode = self._arg(call, mode_index, ("mode",))
        if mode is None:
            return "read"
        if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
            return "write" if any(c in mode.value for c in "wax+") else "read"
        return "write"  # unknown mode: assume the worst

    def _path_method(self, call: ast.Call, func: ast.Attribute) -> None:
        kind = PATH_METHODS[func.attr]
        name = f"Path.{func.attr}"
        if kind == "open":
            self._record_op(self._open_kind(call, 0), call, name, func.value)
        elif kind == "move":
            self._record_op("delete", call, name, func.value)
            self._record_op("write", call, name, self._arg(call, 0, ("target",)))
        else:
            self._record_op(kind, call, name, func.value)


class Checker:
    """Checks a script and every local module it imports."""

    def __init__(self, *, reach: Reach, cwd: str, allow_network: bool = False, argv: tuple[str, ...] = ()) -> None:
        self.reach = reach
        self.cwd = cwd
        self.allow_network = allow_network
        self.argv = argv
        self.report = Report()
        self._seen: set[Path] = set()
        self._todo: list[Path] = []
        self._root: Path | None = None

    def find_local(self, importer: Path, module: str | None, level: int) -> Path | None:
        """The file a local import resolves to (script folder for absolute, package for relative)."""
        base = importer.parent if level else (self._root or importer.parent)
        for _ in range(max(level - 1, 0)):
            base = base.parent
        rel = Path(*module.split(".")) if module else Path()
        for cand in (base / rel.with_suffix(".py") if module else None, base / rel / "__init__.py"):
            if cand is not None and cand.is_file():
                return cand.resolve()
        return None

    def queue(self, path: Path) -> None:
        if path not in self._seen:
            self._seen.add(path)
            self._todo.append(path)

    def run(self, script: Path) -> Report:
        script = script.resolve()
        self._root = script.parent
        self.queue(script)
        while self._todo:
            path = self._todo.pop(0)
            data = path.read_bytes()
            self.report.pins[str(path)] = hashlib.sha256(data).hexdigest()
            try:
                tree = ast.parse(data, filename=str(path))
            except SyntaxError as exc:
                self.report.findings.append(Finding("refuse", "syntax-error", str(path), exc.lineno or 0, str(exc.msg)))
                continue
            _ModuleChecker(self, path, tree).visit(tree)
        return self.report.finish()


def check(script: str | os.PathLike[str], *, read: tuple[str, ...] = (), write: tuple[str, ...] = (),
          cwd: str | None = None, allow_network: bool = False, argv: tuple[str, ...] = ()) -> Report:
    """Check ``script`` and its local imports against the rules and the reach.

    ``argv`` is the script's real command line (``sys.argv``) when known, so ``sys.argv[1]`` resolves.
    """
    path = Path(script)
    return Checker(reach=Reach(tuple(read), tuple(write)), cwd=cwd or str(path.resolve().parent),
                   allow_network=allow_network, argv=tuple(argv) or (str(path),)).run(path)


# --------------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------------

_EXIT = {"ok": 0, "needs_approval": 1, "refused": 2}


def _print(report: Report) -> None:
    print(f"verdict: {report.verdict}")
    for sev in ("refuse", "ask", "info"):
        items = [f for f in report.findings if f.severity == sev]
        if items:
            print(f"\n{sev} ({len(items)}):")
            for f in items:
                print(f"  {Path(f.file).name}:{f.line}  [{f.rule}] {f.message}")
    if report.file_ops:
        print("\nfile operations:")
        for op in report.file_ops:
            mark = "" if op.in_reach is None else ("  in reach" if op.in_reach else "  OUTSIDE reach")
            where = " | ".join(op.paths) or "<not determinable>"
            print(f"  {Path(op.file).name}:{op.line}  {op.kind:<6} {where}  ({op.call}){mark}")
    print("\nimports:", json.dumps(report.imports))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("script")
    ap.add_argument("script_args", nargs=argparse.REMAINDER, help="the script's own arguments (resolve sys.argv[i])")
    ap.add_argument("--read", action="append", default=[], help="folder or file the session may read")
    ap.add_argument("--write", action="append", default=[], help="folder or file the session may write")
    ap.add_argument("--cwd", help="working directory relative paths resolve against (default: script folder)")
    ap.add_argument("--allow-network", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        report = check(args.script, read=tuple(args.read), write=tuple(args.write), cwd=args.cwd,
                       allow_network=args.allow_network, argv=(args.script, *args.script_args))
    except OSError as exc:
        print(f"cannot analyse: {exc}", file=sys.stderr)
        return 3
    if args.json:
        print(json.dumps(asdict(report), indent=2, default=str))
    else:
        _print(report)
    return _EXIT[report.verdict]


if __name__ == "__main__":
    sys.exit(main())

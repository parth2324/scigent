"""Deterministic pre-run static lint for authored analysis script sources.

WHY THIS EXISTS
---------------
A real cluster run died with ``AttributeError: 'numpy.ndarray' object has no attribute
'values'`` — a runtime defect in a submitted analysis script that nothing caught before we
paid for compute. The Layer-2 LLM reviewer sees the body (SOFT-2911 slice 3 made it
body-aware) but catches this class unreliably and *asymmetrically*: a miss reads as a
correctness pass, so the failure mode is silent. Rather than widen the reviewer's remit, the
mechanically-checkable subset is decided here — deterministically, before submission — in
exactly the shape SOFT-2911's raw-loader guard already established: refuse before staging,
upload, state recording, or compute; return the existing structured-error dict; run on
``dry_run=True`` too, because dry-run is the cheap feedback loop the authoring model needs.

Deliberately NOT a type checker. No pyright/mypy, no subprocess, no new dependency — a
bounded ``ast`` walk over source bytes we already hold in memory. This is the same
"decidable subset" philosophy as ``_raw_loader_import_violation``: catch the part that is
soundly decidable, refuse it hard, and leave everything else to the reviewer.

THE RULES
---------
1. ``call_signature_mismatch``       — a keyword a resolvable callee's signature rejects, a
   required argument with no value, or too many positionals. Raises ``TypeError``.
2. ``attribute_type_mismatch``       — an attribute that cannot exist on a statically known
   ndarray/DataFrame. Raises ``AttributeError``. This is the motivating defect's class.
3. ``chained_assignment_lost_write`` — ``df[mask]["col"] = v``, where the write lands on a
   throwaway copy. Raises NOTHING: pandas emits a ``SettingWithCopyWarning`` to stderr that an
   unattended cluster run never surfaces, so the job reports success with silently wrong data.
   The only rule here whose defect is invisible at runtime, which is precisely why a
   deterministic pre-submit refusal is the right owner for it.
4. ``missing_required_param``        — ``params["x"]`` where the submitted ``params`` carries no
   ``"x"``. Raises ``KeyError``. The only rule that is not a property of the source alone: it
   compares the source against the ARGS of the call being decided, both of which the gate already
   holds. Added because a params/body mismatch was the single most recurrent finding across five
   live evaluation runs. Its ceiling is sharp and deliberate — a key that IS supplied but is
   unusable (``cell_lines="1"`` against ``for line in cell_lines``) is not decidable here, which
   is why :func:`param_usage_facts` exists beside it to hand the reviewer the key-by-key
   cross-reference instead.

THE HARD CONSTRAINT
-------------------
Every rule here REFUSES a submit, so every rule must be zero-false-positive *by construction*,
not by hope. The standard is absolute and was set by the user in these words: *"i want false
positives to straight up not exist at all okay?"* A missed bug is acceptable; a false refusal
is not. Each rule below therefore fires only from an unambiguous binding, and every one of the
many "can't prove it" exits returns ``None`` rather than a finding. **Uncertainty is not a
finding.** Where a shape is decidable-in-principle but needed inference we could not make
airtight, it was dropped, not weakened — see the excluded-cases list on
:func:`_copy_producing_selection` for what that costs and why it is the right trade.

The evidence, not just the argument: every rule is swept against the real submitted scripts
harvested from real analysis runs with their recorded outcomes — 161 for rules 1-3, 162 for
rule 4. Most of those runs SUCCEEDED, so any finding on one of them would be a proven false
positive: the code demonstrably worked. The sweep is clean, and it is the sharpest instrument
available because those scripts are written by the same authoring model this lint will meet in
production. Rule 4 is swept in the direction that can actually convict it — each body is handed
the params it itself requires, and must stay SILENT on all 162; it does.

WHAT RULE 2 DOES NOT REACH (read this before trusting it)
---------------------------------------------------------
The motivating defect above is NOT reachable by this lint, and nothing here should be read
as claiming otherwise. The real chain was::

    main():564       res, alpha = fit_nb(y, D.values, off)   # an ndarray passed as X
    fit_nb():353     res = sm.GLM(y, X, ...).fit()           # returns res
    contrast():359   est = float(cvec @ res.params.values)   # AttributeError here

Three hops across two function boundaries, and the decisive fact is a *library semantic*:
statsmodels' ``GLMResults.params`` is a pandas ``Series`` when ``exog`` was a labeled
DataFrame and a bare ``ndarray`` when it was not — ``D.values`` stripped the labels. Reaching
that needs interprocedural inference through an untyped third-party library, which cannot be
done at the confidence bar a REFUSING check requires. :func:`_attribute_type_findings` is
scoped to a single scope and an unambiguous local binding on purpose. It catches the direct,
local shape (``arr = df.values`` … ``arr.loc[...]`` in the same scope) and nothing wider.
The interprocedural class is the LLM reviewer's half of the split: this module owns what is
mechanically certain, the rubric owns what needs inference.

ONE FUNCTION HERE DECIDES NOTHING
---------------------------------
:func:`param_usage_facts` is advisory, not refusing, and is the deliberate other half of rule 4.
The mechanically certain part of the params/body mismatch class refuses at Layer 1b; the part
that needs a reader — a key present but the wrong shape, a key supplied that nothing consumes —
is rendered into the Layer-2 reviewer packet as a key-by-key cross-reference and judged there.
Neither claims the other's ground, and the advisory half never contributes to a refusal.

NEVER RAISES INTO THE SUBMIT PATH
---------------------------------
A bug in this analysis must degrade to "no finding", never take down a submit and never be
relabelled as a refusal. The two public entry points catch ``Exception`` and return ``None``
after logging. That is the OPPOSITE of the fail-closed contract on the raw-loader guard
(SOFT-2911 F2, submit.py:270) — deliberately so, and the distinction is the one that comment
draws: an *unparseable* source is a refusal because the security guard cannot vouch for it,
whereas a crash inside *our own* correctness lint is our defect, not the script's, and must
never be dressed up as evidence against the script.
"""

from __future__ import annotations

import ast
import functools
import json
import logging
import pathlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Error codes. Append-only in spirit and named to read correctly in a `tool_audit` row years
# from now, alongside the existing vocabulary (`unparseable_script`,
# `raw_loader_import_blocked`, `data_discovery_blocked`, `source_inspection_unavailable`).
CALL_SIGNATURE_MISMATCH = "call_signature_mismatch"
ATTRIBUTE_TYPE_MISMATCH = "attribute_type_mismatch"
CHAINED_ASSIGNMENT_LOST_WRITE = "chained_assignment_lost_write"
MISSING_REQUIRED_PARAM = "missing_required_param"

# Only callees under this package prefix get a signature resolved from the SCIGENT source tree.
# Scoped to the tool surface a submitted script is *documented* to call (the `@bio_tool` bodies) rather
# than all of `scigent.*`: those are the modules whose call surface the authoring model is shown in
# the skill/rubric, so a mismatch against them is a mismatch against what the model was told.
_RESOLVABLE_CALLEE_PACKAGE = "scigent.bio_tools."

# The `scigent` package directory — this file is `scigent/bio_tools/code/static_lint.py`. Resolved from
# `__file__` rather than by importing `scigent`, so nothing is imported (and no module-level side
# effect is triggered) to answer a signature question.
_SCIGENT_PACKAGE_ROOT = pathlib.Path(__file__).resolve().parents[2]

# Decorators that provably do not change how a call BINDS its arguments, so the undecorated
# `def` signature is still the one a caller must satisfy:
#   * `bio_tool()`   — handled specially below (it DOES change the call convention; see
#                      `_Signature.bio_tool_wrapped`), listed here so it doesn't disqualify.
#   * `contextmanager` — `functools.wraps`'d, forwards `*args, **kwargs` verbatim.
#   * `lru_cache` / `cache` — same, forwards verbatim.
# ANY other decorator (or a decorator we cannot name statically) disqualifies the function
# from signature checking entirely: an unknown wrapper may accept an argument set the inner
# `def` does not, which would make a "unknown keyword" finding a false positive.
_TRANSPARENT_DECORATORS = frozenset(
    {
        "contextmanager",
        "contextlib.contextmanager",
        "functools.lru_cache",
        "functools.cache",
        "lru_cache",
        "cache",
    }
)
_BIO_TOOL_DECORATORS = frozenset({"bio_tool", "scigent.bio_tools.bio_tool", "scigent.bio_tools.wrap.bio_tool"})

# `@bio_tool`'s wrapper is `wrapper(args: dict | None = None, **kw)` and calls `func(**payload)`
# where `payload = dict(args or {}, **kw)`. A script calling a wrapped tool by keyword therefore
# still has to satisfy the INNER signature — a stray keyword raises `TypeError` inside `func(**payload)`
# — but `args` itself is a legitimate keyword at the wrapper level (the documented dict convention).
_BIO_TOOL_WRAPPER_KEYWORD = "args"

# --- Rule 2's type lattice -------------------------------------------------------------------
# Exactly two inferred types, both named by their real runtime identity so the error message can
# quote it. Anything else is `None` = unknown = silent.
_NDARRAY = "numpy.ndarray"
_DATAFRAME = "pandas.DataFrame"

# numpy factories whose return type is `numpy.ndarray` unconditionally — no keyword, no input
# type, and no dispatch protocol can make them return anything else.
#
# Deliberately EXCLUDED, each for a concrete reason a reviewer can check:
#   * every ufunc (`np.log2`, `np.exp`, ...) — `np.log2(series)` returns a pandas Series, not an
#     ndarray. Ufuncs dispatch on `__array_ufunc__`; they are type-PRESERVING, not type-fixing.
#   * `np.asanyarray` — passes ndarray SUBCLASSES through unchanged.
#   * `np.where` (1-arg form returns a tuple), `np.unique(return_counts=True)` (tuple),
#     `np.linspace(retstep=True)` (tuple) — a keyword flips the return shape.
#   * `np.median`/`np.mean`/... — return a scalar for the default `axis=None`.
_NUMPY_ARRAY_FACTORIES = frozenset(
    {
        "numpy.arange",
        "numpy.array",
        "numpy.asarray",
        "numpy.ascontiguousarray",
        "numpy.column_stack",
        "numpy.concatenate",
        "numpy.empty",
        "numpy.empty_like",
        "numpy.eye",
        "numpy.full",
        "numpy.full_like",
        "numpy.hstack",
        "numpy.identity",
        "numpy.ones",
        "numpy.ones_like",
        "numpy.stack",
        "numpy.vstack",
        "numpy.zeros",
        "numpy.zeros_like",
    }
)
# `subok=True` lets `np.array`/`np.*_like` return an ndarray SUBCLASS; `like=` hands the return
# type to another library's `__array_function__` (a cupy/dask array, not an ndarray). Either
# keyword present anywhere in the call → the inference is abandoned, not weakened.
_NUMPY_RETURN_TYPE_ESCAPE_KEYWORDS = frozenset({"subok", "like"})

# Methods that return `numpy.ndarray` on every implementation we know of — pandas
# (DataFrame/Series/Index), polars, pyarrow, xarray, dask, cudf all agree, and scipy.sparse's
# `.toarray()` is densify-to-ndarray by definition. Guarded by `_shadows_conversion_method`:
# if the submitted source itself defines a function or method with this name, the receiver could
# be the script's own object and the inference is abandoned.
_TO_NDARRAY_METHODS = frozenset({"to_numpy", "toarray"})

# pandas factories whose return type is `pandas.DataFrame` unconditionally.
# `read_json`/`read_excel` are excluded (`typ="series"`, `sheet_name=None` → not a DataFrame);
# `pd.concat` is excluded (returns a Series when concatenating Series).
_PANDAS_FRAME_FACTORIES = frozenset(
    {
        "pandas.DataFrame",
        "pandas.crosstab",
        "pandas.get_dummies",
        "pandas.merge",
        "pandas.pivot_table",
        "pandas.read_csv",
        "pandas.read_parquet",
    }
)
# `chunksize=`/`iterator=` turn a `read_*` into a lazy TextFileReader rather than a frame.
_PANDAS_RETURN_TYPE_ESCAPE_KEYWORDS = frozenset({"chunksize", "iterator"})

# Attributes that exist on pandas objects and NOT on `numpy.ndarray`. Curated by hand, then
# intersected at check time with the live `numpy.ndarray` (see `_pandas_only_attributes`) so the
# set is self-correcting across numpy versions rather than a frozen assumption.
_PANDAS_ONLY_ATTRIBUTE_CANDIDATES = frozenset(
    {
        "agg",
        "aggregate",
        "applymap",
        "apply",
        "assign",
        "at",
        "columns",
        "describe",
        "diff",
        "drop_duplicates",
        "dropna",
        "dtypes",
        "fillna",
        "groupby",
        "head",
        "iat",
        "idxmax",
        "idxmin",
        "iloc",
        "index",
        "info",
        "isna",
        "isnull",
        "iterrows",
        "itertuples",
        "join",
        "loc",
        "melt",
        "merge",
        "nlargest",
        "notna",
        "notnull",
        "nsmallest",
        "nunique",
        "pivot",
        "pivot_table",
        "query",
        "rename",
        "reset_index",
        "rolling",
        "sample",
        "select_dtypes",
        "set_index",
        "shift",
        "sort_index",
        "sort_values",
        "tail",
        "to_csv",
        "to_dict",
        "to_frame",
        "to_parquet",
        "unique",
        "value_counts",
        "values",
    }
)
# The mirror: attributes that exist on `numpy.ndarray` and NOT on `pandas.DataFrame`. Same
# live-intersection treatment. Note this is DataFrame-specific — several of these (`tolist`,
# `argsort`) DO exist on a pandas Series, which is why rule 2 only ever infers `DataFrame`,
# never a bare "pandas object".
_NDARRAY_ONLY_ATTRIBUTE_CANDIDATES = frozenset(
    {
        "argpartition",
        "argsort",
        "byteswap",
        "flat",
        "flatten",
        "itemsize",
        "nbytes",
        "nonzero",
        "ravel",
        "reshape",
        "setflags",
        "strides",
        "tobytes",
        "tolist",
        "trace",
    }
)

# Names whose presence anywhere in the submitted source makes every static binding claim
# unsound: they can rebind a name (or install an attribute) invisibly to an AST walk. One
# occurrence disables rule 2 for the whole source — a blunt instrument, and the right one,
# because the alternative is reasoning about which name a `globals()` write could touch.
_DYNAMIC_NAMESPACE_CALLS = frozenset({"eval", "exec", "globals", "locals", "setattr", "vars"})

# Module scope. Notebook code cells share ONE namespace, so every cell's top level maps to this
# same key and a name bound in cell 3 is correctly seen as bound for a use in cell 7.
_MODULE_SCOPE = 0

# --- Rule 3's copy-producing-selection vocabulary ---------------------------------------------
# Accessors that write THROUGH an object rather than rebinding a name, so `df[mask].loc[r, c] = v`
# mutates the temporary just as surely as `df[mask][c] = v` does. Included because this shape is
# the more insidious of the two: it wears the `.loc` idiom that is the actual fix.
_WRITE_THROUGH_ACCESSORS = frozenset({"at", "iat", "iloc", "loc"})

# Methods on a pandas object that return a BOOLEAN Series unconditionally — no argument, dtype or
# option can make them return anything else. Used only to prove that a first subscript is a row
# mask. Deliberately excluded: `.str.contains(...)` (returns object dtype with NaN when the column
# has nulls, which pandas then refuses to mask with) and `.eq`/`.ne`/`.gt` (fine, but always
# written as operators in practice — an unused branch is an untested branch).
_BOOLEAN_SERIES_METHODS = frozenset({"between", "duplicated", "isin", "isna", "isnull", "notna", "notnull"})

# Bound on the recursion that proves a named mask is boolean, so a pathological/self-referential
# chain of mask definitions cannot spin. Depth 8 is far past anything real; exceeding it is
# treated as "not proven" (silent), never as a finding.
_MAX_MASK_RESOLUTION_DEPTH = 8

# --- Rule 4's params vocabulary ----------------------------------------------------------------
# A submitted script receives its caller-supplied ``params`` as ONE JSON string: the Jobs task
# spec is built as ``parameters=[json.dumps({**params, "ARTIFACT_DIR": ...})]``
# (the script runner's task builder), so the only documented ingress is
# ``json.loads(sys.argv[1])``. Both halves of rule 4's comparison — the submitted dict and the
# reading source — are therefore in this module's hand at lint time.
_PARAMS_INGRESS_LOADER = "json.loads"
_PARAMS_INGRESS_ARGV = "sys.argv"

# Keys the SUBMIT PATH injects, which a caller is forbidden to supply
# (the submit path refuses a call that carries either, and the task builder writes both
# LAST so the injected value wins). A body reading one of these is reading something that IS
# there at runtime and is NOT in the caller's ``params`` — the exact shape that would make a
# naive comparison produce a false refusal.
#   * ``SCIGENT_DATA_ARTIFACTS_JSON`` — reserved; a caller may not supply it.
#   * ``ARTIFACT_DIR``            — always injected by ``_build_task``.
RESERVED_PARAM_KEYS = frozenset({"SCIGENT_DATA_ARTIFACTS_JSON", "ARTIFACT_DIR"})

# Mapping methods that cannot mutate the receiver, so seeing one does not disturb the "the dict
# the body reads is exactly the dict the call supplied" premise. Everything NOT on this list —
# ``setdefault``, ``update``, ``pop``, ``popitem``, ``clear``, or any name we do not recognise —
# abandons rule 4 for the whole source rather than being reasoned about.
_READ_ONLY_MAPPING_METHODS = frozenset({"copy", "get", "items", "keys", "values"})

# Calls that can divert control PAST a later statement without failing the run, which is what
# makes an unconditional-looking read conditional after all (``if not params.get("go"):
# sys.exit(0)`` — a job that SUCCEEDS having never reached the read below). Resolved through the
# import table, so ``from sys import exit as bail`` is still recognised.
_CONTROL_TRANSFER_CALLS = frozenset({"dbutils.notebook.exit", "exit", "os._exit", "os.abort", "quit", "sys.exit"})

# How a key is read. Only ``subscript`` can raise; the other three are recorded for the reviewer
# cross-reference (:func:`param_usage_facts`) and, for ``get``/``membership``, to SILENCE the same
# key everywhere else — a key the body also reads defensively is a key its author already treated
# as optional.
_PARAM_READ_SUBSCRIPT = "subscript"
_PARAM_READ_GET = "get"
_PARAM_READ_MEMBERSHIP = "membership"
_PARAM_READ_WIDGET = "widget"

# Bounds on what rule 4 renders. The message names the keys the call DID supply so the fix is
# obvious from the tool result alone (a typo — ``cell_line`` for ``cell_lines`` — is visible at a
# glance), but those keys are model-supplied strings and must not be able to inflate an audit row.
_MAX_SUPPLIED_KEYS_IN_MESSAGE = 8
_MAX_PARAM_KEY_CHARS = 60

# Bound on the advisory fact set handed to the reviewer packet. Independent of the caps in
# ``gates.py``, which bound the RENDERED block; this one bounds the extraction.
_MAX_PARAM_FACT_READS = 60


# ---------------------------------------------------------------------------------------------
# Findings
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Finding:
    """One refusable defect, with everything needed to sort and render it."""

    error: str
    unit_index: int
    label: str
    lineno: int
    col_offset: int
    message: str

    @property
    def sort_key(self) -> tuple[int, int, int, str]:
        return (self.unit_index, self.lineno, self.col_offset, self.error)

    def render(self) -> str:
        """``code cell 3 line 12: ...`` for a notebook, ``line 12: ...`` for a script."""
        where = f"{self.label} line {self.lineno}" if self.label else f"line {self.lineno}"
        return f"{where}: {self.message}"


# ---------------------------------------------------------------------------------------------
# Signature model
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Signature:
    """What a resolved callee will accept, derived from its ``def`` and nothing else."""

    qualname: str
    origin: str
    posonly: tuple[str, ...]
    positional: tuple[str, ...]
    kwonly: tuple[str, ...]
    required: frozenset[str]
    has_vararg: bool
    has_kwarg: bool
    bio_tool_wrapped: bool

    @property
    def max_positional(self) -> int | None:
        """``None`` when ``*args`` swallows any overflow."""
        return None if self.has_vararg else len(self.posonly) + len(self.positional)

    @property
    def keyword_addressable(self) -> frozenset[str]:
        """Parameters a caller may name. Positional-only params are excluded by language rule."""
        return frozenset(self.positional) | frozenset(self.kwonly)


def _signature_from_arguments(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    qualname: str,
    origin: str,
    bio_tool_wrapped: bool,
) -> _Signature:
    """Lift an ``ast.arguments`` into :class:`_Signature`.

    Defaults bind to the TAIL of ``posonlyargs + args`` (Python's rule), and ``kw_defaults``
    is positionally aligned with ``kwonlyargs`` with ``None`` marking "no default", so a
    required keyword-only parameter is exactly a ``None`` slot.
    """
    arguments = node.args
    posonly = tuple(a.arg for a in arguments.posonlyargs)
    positional = tuple(a.arg for a in arguments.args)
    kwonly = tuple(a.arg for a in arguments.kwonlyargs)

    ordered = posonly + positional
    default_count = len(arguments.defaults)
    required = set(ordered[: len(ordered) - default_count] if default_count else ordered)
    required.update(name for name, default in zip(kwonly, arguments.kw_defaults) if default is None)

    return _Signature(
        qualname=qualname,
        origin=origin,
        posonly=posonly,
        positional=positional,
        kwonly=kwonly,
        required=frozenset(required),
        has_vararg=arguments.vararg is not None,
        has_kwarg=arguments.kwarg is not None,
        bio_tool_wrapped=bio_tool_wrapped,
    )


def _decorator_name(node: ast.expr) -> str | None:
    """Dotted name of a decorator, unwrapping the call form (``@bio_tool()`` → ``bio_tool``)."""
    target = node.func if isinstance(node, ast.Call) else node
    parts: list[str] = []
    while isinstance(target, ast.Attribute):
        parts.append(target.attr)
        target = target.value
    if not isinstance(target, ast.Name):
        return None
    parts.append(target.id)
    return ".".join(reversed(parts))


def _classify_decorators(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool | None:
    """``True``/``False`` = resolvable, ``@bio_tool``-wrapped or not. ``None`` = do not trust.

    A decorator we cannot name statically, or one outside the two allowlists above, means the
    callable a script actually invokes is not the ``def`` we are reading — so no finding can be
    justified from that ``def``.
    """
    bio_tool_wrapped = False
    for decorator in node.decorator_list:
        name = _decorator_name(decorator)
        if name in _BIO_TOOL_DECORATORS:
            bio_tool_wrapped = True
            continue
        if name in _TRANSPARENT_DECORATORS:
            continue
        return None
    return bio_tool_wrapped


@functools.lru_cache(maxsize=64)
def _module_signatures(module: str) -> dict[str, _Signature]:
    """Top-level function signatures for a ``scigent.bio_tools.*`` module, by AST — never imported.

    Parsing the file rather than importing it keeps this check free of import side effects, of
    the cost of pulling in pandas/scanpy, and of any chance that answering a signature
    question mutates process state. Cached because these files are read-only for the lifetime of
    the process.

    A name defined more than once at module level (a conditional ``def``, a later rebinding) is
    dropped: we cannot say which definition wins.

    DISCLOSED SKEW. The signature read here is the SUBMIT HOST's scigent source; the cluster
    imports scigent from its own image, which can in principle lag. That is not a hole in the
    zero-false-positive argument for the direction that matters: the authoring model writes the
    script against the skill/rubric text generated from *this* tree, so a call that contradicts
    *this* tree contradicts the very surface the model was shown. The residual risk — a script
    hand-written against an older image — is why the scope is pinned to
    :data:`_RESOLVABLE_CALLEE_PACKAGE` (the small, documented, slow-moving tool/primitive
    surface) rather than all of ``scigent.*``.
    """
    relative = module[len("scigent.") :].split(".")
    path = _SCIGENT_PACKAGE_ROOT.joinpath(*relative).with_suffix(".py")
    try:
        # `resolve()` + containment check: `module` is derived from an import statement in an
        # untrusted script, so a crafted dotted name must not be able to walk out of the package.
        resolved = path.resolve()
        resolved.relative_to(_SCIGENT_PACKAGE_ROOT)
        tree = ast.parse(resolved.read_text(encoding="utf-8"))
    except (OSError, ValueError, SyntaxError, UnicodeDecodeError):
        return {}

    signatures: dict[str, _Signature] = {}
    seen_names: set[str] = set()
    for statement in tree.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name = statement.name
            if name in seen_names:
                signatures.pop(name, None)
                continue
            seen_names.add(name)
            bio_tool_wrapped = _classify_decorators(statement)
            if bio_tool_wrapped is None:
                continue
            signatures[name] = _signature_from_arguments(
                statement,
                qualname=f"{module}.{name}",
                origin=f"{module} (line {statement.lineno})",
                bio_tool_wrapped=bio_tool_wrapped,
            )
        elif isinstance(statement, (ast.ClassDef, ast.Assign, ast.AnnAssign, ast.Import, ast.ImportFrom)):
            # Any other module-level binding of the same name shadows the `def` we read.
            for bound in _statement_bound_names(statement):
                if bound in seen_names:
                    signatures.pop(bound, None)
                seen_names.add(bound)
    return signatures


def _statement_bound_names(statement: ast.stmt) -> Iterator[str]:
    """Names a simple module-level statement binds (best effort, used only to invalidate)."""
    if isinstance(statement, ast.ClassDef):
        yield statement.name
    elif isinstance(statement, ast.Assign):
        for target in statement.targets:
            if isinstance(target, ast.Name):
                yield target.id
    elif isinstance(statement, ast.AnnAssign):
        if isinstance(statement.target, ast.Name):
            yield statement.target.id
    elif isinstance(statement, ast.Import):
        for alias in statement.names:
            yield alias.asname or alias.name.split(".")[0]
    elif isinstance(statement, ast.ImportFrom):
        for alias in statement.names:
            yield alias.asname or alias.name


# ---------------------------------------------------------------------------------------------
# Binding census
# ---------------------------------------------------------------------------------------------


@dataclass
class _AttributeUse:
    unit_index: int
    label: str
    scope: int
    name: str
    attr: str
    lineno: int
    col_offset: int


@dataclass
class _CallSite:
    unit_index: int
    label: str
    node: ast.Call


@dataclass
class _ChainedTarget:
    """An assignment target shaped ``base[selection][...]`` / ``base[selection].loc[...]``."""

    unit_index: int
    label: str
    scope: int
    base: str
    selection: ast.expr
    rendered: str
    lineno: int
    col_offset: int


class _Census:
    """Every name-binding site, call site, and attribute read in the submitted source.

    One census spans ALL units (a script is one unit; a notebook is one unit per code cell)
    because notebook cells share a namespace — and because cells execute in arbitrary order, a
    name bound in two different cells must be treated as ambiguous exactly as two bindings in
    one file would be.
    """

    def __init__(self) -> None:
        self.binding_counts: dict[str, int] = {}
        self.assign_sites: dict[str, tuple[int, ast.Assign, int]] = {}
        self.import_aliases: dict[str, str] = {}
        self.local_functions: dict[str, _Signature] = {}
        self.attribute_uses: list[_AttributeUse] = []
        self.call_sites: list[_CallSite] = []
        self.chained_targets: list[_ChainedTarget] = []
        self.declared_dynamic: set[str] = set()
        self.defined_callable_names: set[str] = set()
        self.star_import = False
        self.dynamic_namespace = False

    def bind(self, name: str) -> None:
        self.binding_counts[name] = self.binding_counts.get(name, 0) + 1

    def uniquely_bound(self, name: str) -> bool:
        return self.binding_counts.get(name, 0) == 1 and name not in self.declared_dynamic


class _CensusWalker:
    """Recursive AST walk that records the census for one unit.

    Written by hand rather than as an ``ast.NodeVisitor`` because the two facts every decision
    below depends on — which SCOPE a node sits in, and whether it sits inside a ``try`` — are
    context that a generic visitor does not carry.
    """

    def __init__(self, census: _Census, unit_index: int, label: str) -> None:
        self.census = census
        self.unit_index = unit_index
        self.label = label

    def walk(self, node: ast.AST, scope: int, in_try: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._walk_function(node, scope, in_try)
            return
        if isinstance(node, ast.Lambda):
            for arg in _all_arg_names(node.args):
                self.census.bind(arg)
            for child in ast.iter_child_nodes(node):
                self.walk(child, id(node), in_try)
            return
        if isinstance(node, ast.ClassDef):
            self.census.bind(node.name)
            for child in ast.iter_child_nodes(node):
                self.walk(child, id(node), in_try)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            for generator in node.generators:
                self._bind_target(generator.target)
            for child in ast.iter_child_nodes(node):
                self.walk(child, id(node), in_try)
            return
        if isinstance(node, (ast.Try, ast.TryStar)):
            # Everything under a `try` is excluded from BOTH rules. A script may legitimately
            # duck-type (`try: v = x.values / except AttributeError: v = x`) or probe a call
            # signature under `except TypeError`; refusing that would be a false positive on
            # deliberately defensive code.
            for child in ast.iter_child_nodes(node):
                self.walk(child, scope, True)
            return
        if isinstance(node, ast.ExceptHandler):
            if node.name:
                self.census.bind(node.name)
            for child in ast.iter_child_nodes(node):
                self.walk(child, scope, True)
            return
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            self.census.declared_dynamic.update(node.names)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    self.census.declared_dynamic.add(target.id)
        elif isinstance(node, ast.Import):
            self._record_import(node)
        elif isinstance(node, ast.ImportFrom):
            self._record_import_from(node)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                self._bind_target(target)
                self._record_chained_target(target, scope, in_try)
            self._record_assign(node, scope)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            self._bind_target(node.target)
            self._record_chained_target(node.target, scope, in_try)
        elif isinstance(node, ast.NamedExpr):
            self._bind_target(node.target)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            self._bind_target(node.target)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    self._bind_target(item.optional_vars)
        elif isinstance(node, ast.Call):
            self._record_call(node, in_try)
        elif isinstance(node, ast.Attribute):
            self._record_attribute(node, scope, in_try)

        for child in ast.iter_child_nodes(node):
            self.walk(child, scope, in_try)

    # -- helpers ------------------------------------------------------------------------------

    def _walk_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef, scope: int, in_try: bool) -> None:
        self.census.bind(node.name)
        self.census.defined_callable_names.add(node.name)
        if scope == _MODULE_SCOPE:
            bio_tool_wrapped = _classify_decorators(node)
            if bio_tool_wrapped is not None:
                self.census.local_functions[node.name] = _signature_from_arguments(
                    node,
                    qualname=node.name,
                    origin=f"defined in this source at line {node.lineno}",
                    bio_tool_wrapped=bio_tool_wrapped,
                )
        # Decorators, defaults and annotations evaluate in the ENCLOSING scope; the body and the
        # parameters live in the function's own scope.
        for expr in (*node.decorator_list, *node.args.defaults, *[d for d in node.args.kw_defaults if d]):
            self.walk(expr, scope, in_try)
        inner = id(node)
        for arg in _all_arg_names(node.args):
            self.census.bind(arg)
        for statement in node.body:
            self.walk(statement, inner, in_try)

    def _record_import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.asname:
                self.census.bind(alias.asname)
                self.census.import_aliases[alias.asname] = alias.name
            else:
                head = alias.name.split(".")[0]
                self.census.bind(head)
                self.census.import_aliases[head] = head

    def _record_import_from(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        for alias in node.names:
            if alias.name == "*":
                # A star import can bind ANY name, so no binding count in this source is
                # trustworthy afterwards. Disables both rules for the whole source.
                self.census.star_import = True
                continue
            local = alias.asname or alias.name
            self.census.bind(local)
            if module and node.level == 0:
                self.census.import_aliases[local] = f"{module}.{alias.name}"

    def _record_assign(self, node: ast.Assign, scope: int) -> None:
        if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            return
        name = node.targets[0].id
        # Two assignments to the same name → ambiguous. Recording the second overwrites the
        # first, but `binding_counts` already rules the name out, so the entry is never read.
        self.census.assign_sites[name] = (scope, node, node.lineno)

    def _record_call(self, node: ast.Call, in_try: bool) -> None:
        # The dynamic-namespace flag is recorded UNCONDITIONALLY, `try` or not: an `exec()`
        # inside a `try` rebinds names just as thoroughly as one outside it, and this flag is
        # what disables rule 2 for the whole source.
        callee = node.func
        if isinstance(callee, ast.Name) and callee.id in _DYNAMIC_NAMESPACE_CALLS:
            self.census.dynamic_namespace = True
        if in_try:
            return
        self.census.call_sites.append(_CallSite(self.unit_index, self.label, node))

    def _record_attribute(self, node: ast.Attribute, scope: int, in_try: bool) -> None:
        if in_try or not isinstance(node.ctx, ast.Load):
            return
        value = node.value
        if not isinstance(value, ast.Name) or not isinstance(value.ctx, ast.Load):
            return
        self.census.attribute_uses.append(
            _AttributeUse(
                unit_index=self.unit_index,
                label=self.label,
                scope=scope,
                name=value.id,
                attr=node.attr,
                lineno=node.lineno,
                col_offset=node.col_offset,
            )
        )

    def _record_chained_target(self, target: ast.AST, scope: int, in_try: bool) -> None:
        """Record a two-step write target ``base[selection]...``; typing is decided later.

        Recognises only the two shapes in which the OUTER write lands on the object the inner
        subscript produced:

        * ``base[selection][key] = v``          — a second subscript
        * ``base[selection].loc[key] = v``      — a write-through accessor (also ``iloc``/``at``/``iat``)

        Nothing is proven here — not that ``base`` is a DataFrame, not that ``selection`` copies.
        This only narrows the AST shape so the two real gates run on a handful of nodes.
        """
        if in_try or not isinstance(target, ast.Subscript):
            return
        inner = target.value
        if (
            isinstance(inner, ast.Attribute)
            and inner.attr in _WRITE_THROUGH_ACCESSORS
            and isinstance(inner.value, ast.Subscript)
        ):
            inner = inner.value
        if not isinstance(inner, ast.Subscript) or not isinstance(inner.value, ast.Name):
            return
        self.census.chained_targets.append(
            _ChainedTarget(
                unit_index=self.unit_index,
                label=self.label,
                scope=scope,
                base=inner.value.id,
                selection=inner.slice,
                rendered=ast.unparse(target),
                lineno=target.lineno,
                col_offset=target.col_offset,
            )
        )

    def _bind_target(self, target: ast.AST) -> None:
        if isinstance(target, ast.Name):
            self.census.bind(target.id)
        elif isinstance(target, ast.Starred):
            self._bind_target(target.value)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self._bind_target(element)
        elif isinstance(target, ast.Subscript):
            # `d[k] = v` mutates rather than rebinds, but it can make the container's contents
            # unknowable; the base name is already bound elsewhere so nothing more is needed.
            return


def _all_arg_names(arguments: ast.arguments) -> Iterator[str]:
    for arg in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs):
        yield arg.arg
    if arguments.vararg is not None:
        yield arguments.vararg.arg
    if arguments.kwarg is not None:
        yield arguments.kwarg.arg


def _canonical_name(expr: ast.AST, aliases: dict[str, str]) -> str | None:
    """Resolve a dotted expression through the import table (``np.zeros`` → ``numpy.zeros``)."""
    if isinstance(expr, ast.Name):
        return aliases.get(expr.id, expr.id)
    if isinstance(expr, ast.Attribute):
        base = _canonical_name(expr.value, aliases)
        return f"{base}.{expr.attr}" if base else None
    return None


def _canonical_inference_name(expr: ast.AST, census: _Census) -> str | None:
    """Resolve an inference factory only through one unambiguous import binding.

    The root local name must still denote the import recorded in ``import_aliases``. A
    parameter, assignment, or local definition with the same name makes that unknowable; a
    never-imported name merely resembling a real package is not evidence about its identity.
    """
    root = expr
    while isinstance(root, ast.Attribute):
        root = root.value
    if not isinstance(root, ast.Name) or not census.uniquely_bound(root.id) or root.id not in census.import_aliases:
        return None
    return _canonical_name(expr, census.import_aliases)


# ---------------------------------------------------------------------------------------------
# Rule 1 — call signature mismatch
# ---------------------------------------------------------------------------------------------


def _resolve_signature(callee: ast.expr, census: _Census) -> _Signature | None:
    """Resolve a call target to a signature we are entitled to enforce, else ``None``.

    Two — and only two — resolvable shapes, both of which pin the callee to a single
    unambiguous ``def``:

    1. A bare ``ast.Name`` bound EXACTLY ONCE in the submitted source, either by a module-level
       ``def`` in that source or by ``from scigent.bio_tools.… import f``.
    2. ``alias.member`` where ``alias`` was bound exactly once by ``import scigent.bio_tools.… as
       alias``.

    Anything else — a name bound twice, a name that is also a parameter somewhere, a method call
    on a value, a callee reached through a dict/attribute chain — is unresolvable and silent.
    """
    if isinstance(callee, ast.Name):
        name = callee.id
        if not census.uniquely_bound(name):
            return None
        local = census.local_functions.get(name)
        if local is not None:
            return local
        target = census.import_aliases.get(name)
        if target is None or not target.startswith(_RESOLVABLE_CALLEE_PACKAGE):
            return None
        module, _, member = target.rpartition(".")
        return _module_signatures(module).get(member)

    if isinstance(callee, ast.Attribute):
        base = callee.value
        if not isinstance(base, ast.Name) or not census.uniquely_bound(base.id):
            return None
        module = census.import_aliases.get(base.id)
        if module is None or not module.startswith(_RESOLVABLE_CALLEE_PACKAGE):
            return None
        return _module_signatures(module).get(callee.attr)

    return None


def _call_signature_message(node: ast.Call, signature: _Signature) -> str | None:
    """Describe how this call violates ``signature``, or ``None`` if it binds cleanly.

    Every "can't tell" exit returns ``None``. In particular a call carrying ``*args`` or
    ``**kwargs`` unpacking is skipped outright: the argument set is a runtime value.
    """
    if any(isinstance(arg, ast.Starred) for arg in node.args):
        return None
    if any(keyword.arg is None for keyword in node.keywords):
        return None

    supplied_keywords = [keyword.arg for keyword in node.keywords if keyword.arg is not None]

    if signature.bio_tool_wrapped:
        # The effective callable is `wrapper(args=None, **kw)`, which forwards
        # `dict(args or {}, **kw)` into `func(**payload)`. Reasoning about the call therefore
        # only holds when EVERY argument is a keyword and none of them is the wrapper's own
        # `args` dict — otherwise the payload's keys are a runtime value.
        if node.args or _BIO_TOOL_WRAPPER_KEYWORD in supplied_keywords:
            return None
        if signature.posonly:
            # A positional-only parameter can never be satisfied through `func(**payload)`, so
            # such a function is simply not callable this way; say nothing rather than emit a
            # finding whose fix does not exist.
            return None
        accepted = signature.keyword_addressable
        if not signature.has_kwarg:
            for keyword in supplied_keywords:
                if keyword not in accepted:
                    return (
                        f"`{signature.qualname}(...)` does not accept keyword `{keyword}` "
                        f"({_render_accepted(signature)}; {signature.origin})"
                    )
        missing = sorted(signature.required - set(supplied_keywords))
        if missing:
            return (
                f"`{signature.qualname}(...)` is missing required argument(s) "
                f"{', '.join(repr(name) for name in missing)} ({signature.origin})"
            )
        return None

    positional_count = len(node.args)
    max_positional = signature.max_positional
    if max_positional is not None and positional_count > max_positional:
        return (
            f"`{signature.qualname}(...)` takes at most {max_positional} positional argument(s) "
            f"but {positional_count} were given ({signature.origin})"
        )

    ordered = signature.posonly + signature.positional
    bound_positionally = set(ordered[:positional_count])

    if not signature.has_kwarg:
        accepted = signature.keyword_addressable
        for keyword in supplied_keywords:
            if keyword not in accepted:
                return (
                    f"`{signature.qualname}(...)` does not accept keyword `{keyword}` "
                    f"({_render_accepted(signature)}; {signature.origin})"
                )
    for keyword in supplied_keywords:
        if keyword in bound_positionally:
            return (
                f"`{signature.qualname}(...)` got multiple values for argument `{keyword}` "
                f"— it is already bound by position ({signature.origin})"
            )

    missing = sorted(signature.required - bound_positionally - set(supplied_keywords))
    if missing:
        return (
            f"`{signature.qualname}(...)` is missing required argument(s) "
            f"{', '.join(repr(name) for name in missing)} ({signature.origin})"
        )
    return None


def _render_accepted(signature: _Signature) -> str:
    accepted = sorted(signature.keyword_addressable)
    if not accepted:
        return "it accepts no keyword arguments"
    return "accepted keywords: " + ", ".join(accepted)


def _call_signature_findings(census: _Census) -> list[_Finding]:
    """Rule 1 findings, in source order."""
    findings: list[_Finding] = []
    for site in census.call_sites:
        signature = _resolve_signature(site.node.func, census)
        if signature is None:
            continue
        message = _call_signature_message(site.node, signature)
        if message is None:
            continue
        findings.append(
            _Finding(
                error=CALL_SIGNATURE_MISMATCH,
                unit_index=site.unit_index,
                label=site.label,
                lineno=site.node.lineno,
                col_offset=site.node.col_offset,
                message=message,
            )
        )
    return findings


# ---------------------------------------------------------------------------------------------
# Rule 2 — attribute access impossible on the inferred type
# ---------------------------------------------------------------------------------------------


@functools.lru_cache(maxsize=1)
def _pandas_only_attributes() -> frozenset[str]:
    """Curated pandas-only names, intersected with the LIVE ``numpy.ndarray`` when importable.

    The intersection is what makes this self-correcting: if a future numpy grows one of these
    attributes, the corresponding finding disappears on its own rather than becoming a false
    refusal. When numpy is not importable (a host without the optional scientific stack) the
    curated set stands alone — it was verified by hand against numpy 2.x.
    """
    try:
        import numpy
    except Exception:  # noqa: BLE001 — a missing/broken numpy must not disable the lint
        return _PANDAS_ONLY_ATTRIBUTE_CANDIDATES
    return frozenset(a for a in _PANDAS_ONLY_ATTRIBUTE_CANDIDATES if not hasattr(numpy.ndarray, a))


@functools.lru_cache(maxsize=1)
def _ndarray_only_attributes() -> frozenset[str]:
    """Mirror of :func:`_pandas_only_attributes`, intersected with the live ``pandas.DataFrame``."""
    try:
        import pandas
    except Exception:  # noqa: BLE001
        return _NDARRAY_ONLY_ATTRIBUTE_CANDIDATES
    return frozenset(a for a in _NDARRAY_ONLY_ATTRIBUTE_CANDIDATES if not hasattr(pandas.DataFrame, a))


def _infer_call_type(node: ast.Call, census: _Census) -> str | None:
    """Infer ``_NDARRAY`` / ``_DATAFRAME`` for a call expression, or ``None`` for "unknown".

    The only three inference sources, each chosen because its return type is fixed by the
    library's own contract rather than by the argument that was passed in. A named factory is
    trusted only when its root is a uniquely bound import alias; a stale or lookalike package
    name is unknown.
    """
    keywords = {keyword.arg for keyword in node.keywords if keyword.arg is not None}
    canonical = _canonical_inference_name(node.func, census)

    if canonical in _NUMPY_ARRAY_FACTORIES:
        if keywords & _NUMPY_RETURN_TYPE_ESCAPE_KEYWORDS:
            return None
        return _NDARRAY
    if canonical in _PANDAS_FRAME_FACTORIES:
        if keywords & _PANDAS_RETURN_TYPE_ESCAPE_KEYWORDS:
            return None
        return _DATAFRAME
    if (
        isinstance(node.func, ast.Attribute)
        and node.func.attr in _TO_NDARRAY_METHODS
        and not (census.defined_callable_names & _TO_NDARRAY_METHODS)
    ):
        # `<anything>.to_numpy()` / `.toarray()`. Universally ndarray-returning across pandas,
        # polars, pyarrow, xarray, dask, cudf and scipy.sparse — unless the submitted source
        # defines its own callable by that name, in which case the receiver could be the
        # script's own object and the inference is abandoned.
        return _NDARRAY
    return None


def _infer_assignment_type(node: ast.Assign, census: _Census) -> tuple[str, str] | None:
    """``(inferred_type, human_source)`` for a single-target assignment, or ``None``."""
    if not isinstance(node.value, ast.Call):
        return None
    inferred = _infer_call_type(node.value, census)
    if inferred is None:
        return None
    return inferred, _render_call_source(node.value, census)


def _render_call_source(node: ast.Call, census: _Census) -> str:
    canonical = _canonical_name(node.func, census.import_aliases)
    if canonical is not None:
        return f"{canonical}(...)"
    if isinstance(node.func, ast.Attribute):
        return f".{node.func.attr}(...)"
    return "a call"


def _attribute_type_findings(census: _Census) -> list[_Finding]:
    """Rule 2 findings.

    Fires ONLY when every one of these holds — the conjunction is the zero-false-positive
    argument, and dropping any single clause would break it:

    * The submitted source contains no ``from x import *`` and no ``eval``/``exec``/
      ``globals``/``locals``/``vars``/``setattr`` call. Either can rebind a name or install an
      attribute invisibly to this walk.
    * The name is bound EXACTLY ONCE across the whole source (all scopes, all notebook cells,
      counting assignments, ``for``/``with``/``except`` targets, comprehension targets,
      parameters, imports, ``def``/``class``, and walrus). One binding means no branch, no loop
      rebinding, no shadowing parameter, and no cell-execution-order ambiguity.
    * It is never declared ``global``/``nonlocal`` and never ``del``-ed.
    * That single binding is an ``ast.Assign`` with exactly one ``ast.Name`` target whose value
      is a call from :func:`_infer_call_type`'s fixed-return-type set; a named factory's root is
      itself bound exactly once by an import.
    * The attribute read is in the SAME scope as the binding — so it reads that binding and not
      a same-named global or enclosing-scope value.
    * Neither the binding nor the read is inside a ``try`` (duck-typing is legitimate).
    * The attribute is a ``Load`` on a ``Name`` receiver, and is absent from the live runtime
      class (see :func:`_pandas_only_attributes`).

    Given all of that, the flagged expression raises ``AttributeError`` on every execution that
    reaches it. There is no input, no branch and no library version under which it succeeds.
    """
    if census.star_import or census.dynamic_namespace:
        return []

    pandas_only = _pandas_only_attributes()
    ndarray_only = _ndarray_only_attributes()
    inferred_cache: dict[str, tuple[int, str, str] | None] = {}
    findings: list[_Finding] = []

    for use in census.attribute_uses:
        if use.attr not in pandas_only and use.attr not in ndarray_only:
            continue
        if use.name not in inferred_cache:
            inferred_cache[use.name] = _infer_binding(use.name, census)
        binding = inferred_cache[use.name]
        if binding is None:
            continue
        scope, inferred, source = binding
        if scope != use.scope:
            continue
        if inferred == _NDARRAY and use.attr in pandas_only:
            message = (
                f"`{use.name}.{use.attr}` cannot exist — `{use.name}` holds a {_NDARRAY} "
                f"(bound from {source}), and ndarray has no `.{use.attr}`. This raises "
                f"AttributeError at runtime; keep the pandas object, or wrap with "
                f"pandas.DataFrame({use.name})."
            )
        elif inferred == _DATAFRAME and use.attr in ndarray_only:
            message = (
                f"`{use.name}.{use.attr}` cannot exist — `{use.name}` holds a {_DATAFRAME} "
                f"(bound from {source}), and DataFrame has no `.{use.attr}`. This raises "
                f"AttributeError at runtime; call `{use.name}.to_numpy().{use.attr}` if you "
                f"want the array operation."
            )
        else:
            continue
        findings.append(
            _Finding(
                error=ATTRIBUTE_TYPE_MISMATCH,
                unit_index=use.unit_index,
                label=use.label,
                lineno=use.lineno,
                col_offset=use.col_offset,
                message=message,
            )
        )
    return findings


def _infer_binding(name: str, census: _Census) -> tuple[int, str, str] | None:
    """``(scope, inferred_type, human_source)`` for an unambiguously-typed name, else ``None``."""
    if not census.uniquely_bound(name):
        return None
    site = census.assign_sites.get(name)
    if site is None:
        return None
    scope, node, _lineno = site
    inferred = _infer_assignment_type(node, census)
    if inferred is None:
        return None
    return scope, inferred[0], inferred[1]


# ---------------------------------------------------------------------------------------------
# Rule 3 — pandas chained assignment whose write is definitively lost
# ---------------------------------------------------------------------------------------------


def _series_rooted_at(expr: ast.AST, base: str) -> bool:
    """True when ``expr`` is ``base`` itself reached only through column/element/method access.

    ``df``, ``df.x``, ``df["x"]``, ``df["x"].abs()``, ``df.x.str.lower()`` → True.
    ``len(df)``, ``other.x``, ``np.log(df.x)`` → False.

    This is what upgrades "a comparison" into "a boolean Series". A ``Compare`` whose operand is
    a pandas column yields an elementwise boolean Series; a ``Compare`` between two scalars
    yields a plain ``bool``, and ``df[True]`` is a ``KeyError``, not a lost write. Requiring the
    root to be the base keeps the finding's CLAIM true, not merely its refusal.
    """
    while True:
        if isinstance(expr, ast.Name):
            return expr.id == base
        if isinstance(expr, ast.Attribute):
            expr = expr.value
        elif isinstance(expr, ast.Subscript):
            expr = expr.value
        elif isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
            expr = expr.func.value
        else:
            return False


def _is_boolean_mask(expr: ast.AST, base: str, census: _Census, scope: int, depth: int = 0) -> bool:
    """True only when ``expr`` PROVABLY evaluates to a boolean Series derived from ``base``.

    Four proven forms, plus indirection through a name bound exactly once:

    * ``df.x > 1`` / ``1 < df.x``      — a comparison with a column-rooted operand
    * ``~mask``                         — bitwise NOT of a proven mask
    * ``mask_a & mask_b``               — bitwise AND/OR/XOR of two proven masks (both must be
                                          proven; one proven operand does not make the result
                                          boolean if the other is an integer Series)
    * ``df.x.isin([...])`` etc.         — a method whose return dtype is boolean by contract
    * ``mask`` where ``mask`` is bound exactly once, in this same scope, to any of the above
    """
    if depth > _MAX_MASK_RESOLUTION_DEPTH:
        return False
    if isinstance(expr, ast.Compare):
        return _series_rooted_at(expr.left, base) or any(_series_rooted_at(c, base) for c in expr.comparators)
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Invert):
        return _is_boolean_mask(expr.operand, base, census, scope, depth + 1)
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.BitAnd, ast.BitOr, ast.BitXor)):
        return _is_boolean_mask(expr.left, base, census, scope, depth + 1) and _is_boolean_mask(
            expr.right, base, census, scope, depth + 1
        )
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
        return expr.func.attr in _BOOLEAN_SERIES_METHODS and _series_rooted_at(expr.func.value, base)
    if isinstance(expr, ast.Name):
        # An indirect mask. Reuses rule 2's unique-binding discipline verbatim: bound exactly
        # once anywhere in the source, and bound in the SAME scope as the write.
        if not census.uniquely_bound(expr.id):
            return False
        site = census.assign_sites.get(expr.id)
        if site is None or site[0] != scope:
            return False
        return _is_boolean_mask(site[1].value, base, census, scope, depth + 1)
    return False


def _copy_producing_selection(target: _ChainedTarget, census: _Census) -> str | None:
    """Why ``target``'s first subscript is DEFINITIVELY a copy, or ``None`` if not provable.

    Only two selections qualify, both verified against pandas 2.3.3 under BOTH
    ``copy_on_write`` settings (the write is lost either way, so no pandas option and no
    upcoming-default change can rescue the statement):

    * a list literal — ``df[["a", "b"]]`` is fancy column selection, always a fresh frame;
    * a boolean mask — ``df[df.x > 1]`` is row selection, always a fresh frame.

    Everything else is silent, and each exclusion is a case that provably WORKS or is merely
    undefined — never a case we simply did not get to:

    * ``df["a"]["b"] = v`` (a plain label) is the GREY case and is excluded on purpose. Measured
      on the production stack (pandas 2.3.3, ``copy_on_write=False``): the write PROPAGATES —
      ``df["c"][1] = 99`` really does update the frame. With ``copy_on_write=True`` it is lost.
      Version- and option-dependent, therefore not provably wrong, therefore not refusable.
      Corroborated from an unexpected direction: sweeping 19,179 third-party files, the ONLY
      chained write whose base cleared the known-DataFrame gate was ``Y["g"]["c"] = np.nan`` in
      ``pandas/tests/frame/test_block_internals.py:341`` — pandas' own chained-assignment test,
      wrapped in ``tm.raises_chained_assignment_error()`` because whether it raises depends on
      the very option above. The one real instance of this shape in the wild is exactly the case
      that must not be refused, and this gate excludes it.
    * ``arr[0][1] = v`` on numpy is CORRECT — a basic-index slice is a view.
    * ``d["a"]["b"] = v`` on a dict of dicts is CORRECT and is by far the most common shape in
      real submitted scripts — all 13 chained targets in the 161-script production corpus are
      dict-of-dicts (``report["methods"][...]``, ``induced[line][g]``). Across the repo and
      site-packages together, 1,574 chained shapes were recorded and the known-DataFrame gate
      alone rejected 1,573 of them, which is the measurement behind gating on that lattice
      rather than on the selection's shape alone.
    * ``df[0:5]["col"] = v`` — a positional slice may be a view; undefined, so excluded.
    * ``df.loc[mask, "col"] = v`` — the correct form; its outer base is an Attribute, so it never
      matches the recorded shape in the first place.
    """
    if isinstance(target.selection, ast.List):
        return "a list of labels, which pandas always resolves by fancy indexing into a new frame"
    if _is_boolean_mask(target.selection, target.base, census, target.scope):
        return "a boolean mask, which pandas always resolves by row selection into a new frame"
    return None


def _chained_assignment_findings(census: _Census) -> list[_Finding]:
    """Rule 3 findings — a pandas chained assignment whose write cannot reach the frame.

    Fires ONLY when every clause holds. The conjunction is the proof; drop any one and the
    zero-false-positive claim fails:

    * The source has no ``import *`` and no ``eval``/``exec``/``globals``/``locals``/``vars``/
      ``setattr`` — rule 2's global bails, for the same reason: they make every binding claim
      unsound.
    * The write target is ``base[selection][key]`` or ``base[selection].<loc|iloc|at|iat>[key]``
      — the outer write lands on whatever the inner subscript returned.
    * ``base`` is a KNOWN ``pandas.DataFrame`` by rule 2's existing lattice: bound exactly once
      across the whole source, from a uniquely bound import factory whose return type is fixed by contract
      (``pd.DataFrame(...)``, ``pd.read_csv(...)``, ...), never reassigned, never a parameter,
      never ``global``/``nonlocal``/``del``-ed, and bound in the SAME scope as the write. This
      single clause is what excludes dict-of-dicts and numpy outright, independently of the
      selection test.
    * ``selection`` is provably copy-producing (:func:`_copy_producing_selection`).
    * Neither the binding nor the write is inside a ``try``.

    Given all of that, the object being mutated is a temporary with no other reference: it is
    discarded at the end of the statement and ``base`` is unchanged, on every execution that
    reaches the line, under every pandas option. Pandas reports this only as a
    ``SettingWithCopyWarning`` on stderr — which an unattended cluster run never surfaces — so
    the run completes "successfully" with silently wrong data. That silence is exactly why this
    belongs in a deterministic pre-submit refusal rather than in a reviewer's judgement.
    """
    if census.star_import or census.dynamic_namespace:
        return []

    findings: list[_Finding] = []
    for target in census.chained_targets:
        binding = _infer_binding(target.base, census)
        if binding is None:
            continue
        scope, inferred, source = binding
        if inferred != _DATAFRAME or scope != target.scope:
            continue
        reason = _copy_producing_selection(target, census)
        if reason is None:
            continue
        findings.append(
            _Finding(
                error=CHAINED_ASSIGNMENT_LOST_WRITE,
                unit_index=target.unit_index,
                label=target.label,
                lineno=target.lineno,
                col_offset=target.col_offset,
                message=(
                    f"`{target.rendered} = ...` writes into a temporary and the write is lost — "
                    f"`{target.base}` holds a {_DATAFRAME} (bound from {source}) and is indexed by "
                    f"{reason}, so the assignment updates a throwaway copy and `{target.base}` is "
                    f"left unchanged. pandas reports this only as a SettingWithCopyWarning on "
                    f"stderr, which an unattended run never surfaces, so the job would succeed "
                    f"with wrong data. Use a single indexer: "
                    f"`{target.base}.loc[<row selection>, <column>] = ...`."
                ),
            )
        )
    return findings


# ---------------------------------------------------------------------------------------------
# Rule 4 — a params key the body reads by bare subscript and the call does not supply
# ---------------------------------------------------------------------------------------------
#
# WHY THIS RULE. Across five live evaluation runs a params/body mismatch was the single most
# recurrent finding: the body needs a key the call does not carry. The decidable core of that
# class is exactly one shape — ``params["x"]`` where the submitted ``params`` has no ``"x"`` —
# which is a ``KeyError`` on every execution that reaches the line. Unlike rules 1-3, this rule
# is not a property of the source alone: it is a comparison between the source and the ARGS of
# the very call being decided, and both are already in the gate's hand.
#
# WHAT IT DELIBERATELY CANNOT REACH, so nobody mistakes silence for a pass: a key that IS
# supplied but is unusable — the motivating case is ``cell_lines="1"`` against a body doing
# ``for line in cell_lines``, which iterates one character and produces a confidently wrong
# answer. Nothing static can call that wrong. That case belongs to the reviewer, which is why
# :func:`param_usage_facts` exists alongside this rule and feeds the packet's cross-reference.
#
# SCOPED TO THE ``python_file`` ARM. ``params`` is only reachable as a dict through
# ``json.loads(sys.argv[1])``, which is the ``spark_python_task`` convention; a notebook receives
# the same keys as WIDGETS (``dbutils.widgets.get("x")``), which is a call, not a subscript, and
# has entirely different absent-key semantics. The notebook entry point therefore never passes
# ``params`` and this rule never runs there — which also closes, rather than inherits, the
# ``%%``-magic blind spot documented on :func:`_notebook_units`: a cell this module skips could
# bind or mutate the holder invisibly, and an invisible mutation is precisely what would turn a
# proof into a false refusal.


@dataclass(frozen=True)
class _ParamRead:
    """One place the body consults a params key, and how."""

    key: str
    kind: str
    detail: str
    lineno: int
    col_offset: int
    certain: bool
    in_try: bool


@dataclass
class _ParamUsage:
    """Everything rule 4 and the reviewer cross-reference know about the body's params use."""

    holders: tuple[str, ...] = ()
    binding: str = ""
    binding_lineno: int = 0
    reads: list[_ParamRead] = field(default_factory=list)
    # First use of the holder this walk cannot account for (passed to a function, mutated,
    # rebound, ...). Set means: the dict the body reads is not provably the dict the call
    # supplied, so rule 4 says nothing at all. The cross-reference still renders, flagged
    # incomplete — it is advisory and a partial map beats no map.
    opaque_use: str | None = None
    # A read or membership test whose key is not a string literal (``params[name]``). The key
    # could be anything, including one we are about to call missing, so rule 4 stands down.
    dynamic_key: bool = False


def _is_params_ingress(expr: ast.AST, census: _Census) -> bool:
    """True for ``json.loads(sys.argv[N])`` — the one documented params ingress.

    Resolved only through unique import bindings, so ``import json as j`` / ``from json import
    loads`` are recognised while a later rebind of ``j`` or ``loads`` stands the rule down.
    """
    if not isinstance(expr, ast.Call) or not expr.args:
        return False
    if _canonical_inference_name(expr.func, census) != _PARAMS_INGRESS_LOADER:
        return False
    argument = expr.args[0]
    return (
        isinstance(argument, ast.Subscript)
        and _canonical_inference_name(argument.value, census) == _PARAMS_INGRESS_ARGV
    )


def _is_empty_dict(expr: ast.AST) -> bool:
    """``{}`` — the fallback half of ``json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}``."""
    return isinstance(expr, ast.Dict) and not expr.keys


def _is_params_expression(expr: ast.AST, census: _Census) -> bool:
    """True when ``expr`` PROVABLY evaluates to the submitted params dict, or to ``{}``.

    ``{}`` is admitted as an alternative because it is only ever reachable as the guard branch of
    ``json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}`` — 55 of the 162 real scripts are
    written that way — and it does not weaken the claim in either direction: an empty dict has no
    keys either, so a bare subscript on it raises ``KeyError`` exactly as it does on a submitted
    dict missing that key. Any OTHER fallback (``os.environ``, a call, a populated literal) is not
    provable and makes the whole binding unusable.
    """
    if _is_params_ingress(expr, census):
        return True
    if isinstance(expr, ast.IfExp):
        branches = (expr.body, expr.orelse)
        if not any(_is_params_ingress(branch, census) for branch in branches):
            return False
        return all(_is_params_ingress(branch, census) or _is_empty_dict(branch) for branch in branches)
    return False


def _params_producer_names(tree: ast.Module, census: _Census) -> frozenset[str]:
    """Module-level functions that return the params dict and nothing else — ``P = _params()``.

    The binding is routinely INDIRECT: a real submitted script wraps the parse in a helper with
    its own ``try``/``except`` and a ``{}`` fallback, and a direct-assignment scan sees nothing.
    Admitted only when the function is TOTAL and unambiguous, because each of these is a way the
    holder could hold something else:

    * bound exactly once in the source, takes no parameters, and no decorator (a decorator may
      return an entirely different callable);
    * every ``return`` in its body — nested functions excluded, they return to somewhere else —
      carries a provable params expression or the same ``{}`` fallback
      :func:`_is_params_expression` admits, and at least one is a real ingress (a helper that
      only ever returns ``{}`` is not a params producer, it is a stub);
    * the body's LAST statement is a ``return``, so no execution path falls off the end and
      hands the holder ``None`` (on which a subscript raises ``TypeError``, not ``KeyError`` —
      a finding whose stated cause would be wrong even though the line does fail).
    """
    producers: set[str] = set()
    for statement in tree.body:
        if not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if statement.decorator_list or list(_all_arg_names(statement.args)):
            continue
        if not census.uniquely_bound(statement.name):
            continue
        if not statement.body or not isinstance(statement.body[-1], ast.Return):
            continue
        returns = list(_returns_of(statement))
        if not returns or any(
            node.value is None or not (_is_params_expression(node.value, census) or _is_empty_dict(node.value))
            for node in returns
        ):
            continue
        if not any(_is_params_expression(node.value, census) for node in returns if node.value is not None):
            continue
        if any(_may_divert(child, census) for child in statement.body):
            # It could `sys.exit(0)` instead of returning, which would make the whole module
            # body below the binding conditional after all. A producer that can do that is not
            # one calling it can be exempted from :func:`_may_transfer_control`.
            continue
        producers.add(statement.name)
    return frozenset(producers)


def _returns_of(node: ast.FunctionDef | ast.AsyncFunctionDef) -> Iterator[ast.Return]:
    """Every ``return`` that belongs to ``node`` itself, skipping nested function bodies."""
    stack: list[ast.AST] = list(ast.iter_child_nodes(node))
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        if isinstance(current, ast.Return):
            yield current
        stack.extend(ast.iter_child_nodes(current))


def _params_holders(tree: ast.Module, census: _Census) -> tuple[tuple[str, ...], str, int, frozenset[str]]:
    """Names that PROVABLY hold the submitted params dict, plus how the first one was bound.

    DERIVED, never guessed. Whatever the script calls its params dict it had to obtain it from
    the one documented ingress, and the binding site names it — one real script uses ``P``,
    another ``cfg``, another ``PARAMS``. A static holder list is exactly how this goes wrong:
    the name is invisible to the list, every key it requires is invisible to the walk, and a
    self-check sharing the list's assumption certifies the script complete while seeing nothing
    in it.

    Each name must additionally be bound EXACTLY ONCE across the whole source (rule 2's census
    discipline verbatim), which is what rules out ``params = json.loads(...)`` followed by any
    later rebinding, an augmented assignment, a ``del``, or a ``global`` declaration.
    """
    producers = _params_producer_names(tree, census)
    holders: list[str] = []
    binding = ""
    binding_lineno = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name) or not census.uniquely_bound(target.id):
            continue
        value = node.value
        if _is_params_expression(value, census):
            rendered = "json.loads(sys.argv[...])"
        elif (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id in producers
            and not value.args
            and not value.keywords
        ):
            rendered = f"{value.func.id}()"
        else:
            continue
        holders.append(target.id)
        if not binding:
            binding = rendered
            binding_lineno = node.lineno
    return tuple(holders), binding, binding_lineno, producers


def _may_transfer_control(statement: ast.stmt, census: _Census, exempt: frozenset[str] = frozenset()) -> bool:
    """True when ``statement`` could divert control past everything after it in its block.

    This is what keeps "the read sits at the top level of the module body" from being a lie.
    ``if not params.get("go"): sys.exit(0)`` returns exit status 0 — a job that SUCCEEDS having
    never reached the read below it — so a refusal naming that read would be a false positive on
    a script that works. Anything that returns, raises, breaks, continues, loops forever, calls
    a recognised bare-name or import-resolved dotted exit primitive, calls a function DEFINED IN
    THIS SOURCE (whose body we decline to reason about interprocedurally), or calls an assignment-
    bound bare name whose callable identity is not established by an import ends certainty for the
    rest of the block. More opaque callees — assignment-bound attributes, ``getattr(...)``
    results, and subscripted callables — are an accepted boundary: treating all of them as
    diverting would also end certainty at ordinary calls such as ``logger.info(...)`` and gut the
    rule's recall.

    A ``def``/``class`` statement is NOT a transfer: defining a function does not run its body.
    Its decorators do run, so they are scanned; its body is not.

    ``exempt`` names the params PRODUCER functions of :func:`_params_producer_names`, whose
    bodies were separately proven incapable of diverting (no exit primitive, no unbounded loop,
    no onward local call). Without that exemption the holder's own binding statement
    (``P = _params()`` — the INDIRECT shape a real submitted script uses) would end certainty one
    line above every read of it, and the rule could never fire on an indirectly-bound holder.
    """
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return any(_may_divert(d, census, exempt, transfers=True) for d in statement.decorator_list)
    return _may_divert(statement, census, exempt, transfers=True)


def _may_divert(
    node: ast.AST,
    census: _Census,
    exempt: frozenset[str] = frozenset(),
    *,
    transfers: bool = False,
) -> bool:
    """Scan ``node`` (its own function bodies excluded) for a control diversion.

    ``transfers=False`` asks only about diversions that leave the run SUCCESSFUL or spinning —
    an exit primitive, an unbounded loop, or an onward call to a locally defined function whose
    body we decline to reason about. That is the question :func:`_params_producer_names` needs.
    ``transfers=True`` adds the block-level transfers (``return``/``raise``/``break``/
    ``continue``), which is the question a statement's successors need.
    """
    stack: list[ast.AST] = [node]
    while stack:
        current = stack.pop()
        if current is not node and isinstance(
            current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
        ):
            continue
        if isinstance(current, ast.While):
            return True
        if transfers and isinstance(current, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
            return True
        if isinstance(current, ast.Call):
            if _canonical_name(current.func, census.import_aliases) in _CONTROL_TRANSFER_CALLS:
                return True
            if isinstance(current.func, ast.Name):
                name = current.func.id
                if name in exempt:
                    pass
                elif name in census.defined_callable_names:
                    return True
                elif census.binding_counts.get(name, 0) and _canonical_inference_name(current.func, census) is None:
                    # Assignment-bound callables are opaque. In particular, ``bail = sys.exit``
                    # followed by ``bail(0)`` may end a successful run before a later read.
                    return True
        stack.extend(ast.iter_child_nodes(current))
    return False


class _ParamWalker:
    """Records every consultation of a params holder, with its certainty and ``try`` context.

    Hand-written for the same reason :class:`_CensusWalker` is: the two facts rule 4 turns on —
    whether a read is DEFINITELY executed, and whether it sits under a ``try`` — are context a
    generic visitor does not carry. It additionally tracks which holder ``Name`` nodes it has
    ACCOUNTED FOR: a holder name reached in any other way (passed to a function, mutated,
    formatted, tested for truth) sets :attr:`_ParamUsage.opaque_use` and stands the rule down for
    the whole source. The allowlist is deliberately small; every widening is a new proof
    obligation, and silence costs nothing but a missed finding.
    """

    def __init__(
        self,
        census: _Census,
        usage: _ParamUsage,
        holders: frozenset[str],
        producers: frozenset[str] = frozenset(),
    ) -> None:
        self.census = census
        self.usage = usage
        self.holders = holders
        self.producers = producers
        self._accounted: set[int] = set()

    def run(self, tree: ast.Module) -> None:
        self._walk_body(tree.body, True, False)

    # -- context-sensitive dispatch -----------------------------------------------------------

    def _walk_body(self, statements: Sequence[ast.stmt], certain: bool, in_try: bool) -> None:
        """Walk a block, ending certainty at the first statement that could divert control."""
        live = certain
        for statement in statements:
            self.walk(statement, live, in_try)
            if live and _may_transfer_control(statement, self.census, self.producers):
                live = False

    def walk(self, node: ast.AST, certain: bool, in_try: bool) -> None:
        if isinstance(node, ast.Name):
            self._check_bare_name(node)
            return
        if isinstance(node, ast.Subscript):
            self._record_subscript(node, certain, in_try)
        elif isinstance(node, ast.Call):
            self._record_call(node, certain, in_try)
        elif isinstance(node, ast.Compare):
            self._record_compare(node, certain, in_try)

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            # Decorators, defaults and annotations evaluate NOW; the body does not.
            for expr in (*node.decorator_list, *_signature_expressions(node)):
                self.walk(expr, certain, in_try)
            self._walk_body(node.body, False, in_try)
            return
        if isinstance(node, ast.Lambda):
            self.walk(node.body, False, in_try)
            return
        if isinstance(node, ast.Assert):
            self.walk(node.test, certain, in_try)
            if node.msg is not None:
                self.walk(node.msg, False, in_try)
            return
        if isinstance(node, ast.If):
            self.walk(node.test, certain, in_try)
            self._walk_body(node.body, False, in_try)
            self._walk_body(node.orelse, False, in_try)
            return
        if isinstance(node, (ast.For, ast.AsyncFor)):
            # The iterable is evaluated; the body may run zero times.
            self.walk(node.iter, certain, in_try)
            self._walk_body(node.body, False, in_try)
            self._walk_body(node.orelse, False, in_try)
            return
        if isinstance(node, ast.While):
            self.walk(node.test, False, in_try)
            self._walk_body(node.body, False, in_try)
            self._walk_body(node.orelse, False, in_try)
            return
        if isinstance(node, (ast.Try, ast.TryStar)):
            # Everything under a `try` is excluded, exactly as it is for rules 1-3: a script may
            # legitimately probe an optional key under `except KeyError`, and refusing that is a
            # false positive on deliberately defensive code.
            for child in ast.iter_child_nodes(node):
                self.walk(child, False, True)
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            # ``with A, B`` is nested ``with A: with B``: A cannot suppress an exception raised
            # while evaluating itself, but B and every later item evaluate inside A's scope.
            for index, item in enumerate(node.items):
                self.walk(item.context_expr, certain and index == 0, in_try)
            # Any context manager may suppress an exception raised before or by a read in its
            # body, so nothing in the body is guaranteed to execute or escape as a failure.
            self._walk_body(node.body, False, in_try)
            return
        if isinstance(node, ast.Match):
            self.walk(node.subject, certain, in_try)
            for case in node.cases:
                self._walk_body(case.body, False, in_try)
            return
        if isinstance(node, ast.IfExp):
            self.walk(node.test, certain, in_try)
            self.walk(node.body, False, in_try)
            self.walk(node.orelse, False, in_try)
            return
        if isinstance(node, ast.BoolOp):
            # `params.get("a") or params["b"]` — only the first operand is always evaluated.
            for index, value in enumerate(node.values):
                self.walk(value, certain and index == 0, in_try)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            for index, generator in enumerate(node.generators):
                self.walk(generator.iter, certain and index == 0, in_try)
                for condition in generator.ifs:
                    self.walk(condition, False, in_try)
            for element in _comprehension_elements(node):
                self.walk(element, False, in_try)
            return

        for child in ast.iter_child_nodes(node):
            self.walk(child, certain, in_try)

    # -- recognisers --------------------------------------------------------------------------

    def _check_bare_name(self, node: ast.Name) -> None:
        """A holder name reached in no recognised way — stand the rule down for the source."""
        if node.id not in self.holders or id(node) in self._accounted:
            return
        if isinstance(node.ctx, ast.Store):
            # The single binding site itself; `uniquely_bound` already proved there is only one.
            return
        self._note_opaque(node, "in a form this walk does not model")

    def _record_subscript(self, node: ast.Subscript, certain: bool, in_try: bool) -> None:
        base = node.value
        if not isinstance(base, ast.Name) or base.id not in self.holders:
            return
        self._accounted.add(id(base))
        if not isinstance(node.ctx, ast.Load):
            # `params["x"] = ...` / `del params["x"]` — the dict the body reads is no longer the
            # dict the call supplied.
            self._note_opaque(node, "mutated by subscript assignment or deletion")
            return
        key = node.slice
        if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
            self.usage.dynamic_key = True
            return
        self._add(key.value, _PARAM_READ_SUBSCRIPT, "bare subscript", node, certain, in_try)

    def _record_call(self, node: ast.Call, certain: bool, in_try: bool) -> None:
        if _canonical_name(node.func, self.census.import_aliases) == "dbutils.widgets.get" and node.args:
            widget = node.args[0]
            if isinstance(widget, ast.Constant) and isinstance(widget.value, str):
                self._add(widget.value, _PARAM_READ_WIDGET, "dbutils.widgets.get", node, certain, in_try)
            return
        callee = node.func
        if not isinstance(callee, ast.Attribute) or not isinstance(callee.value, ast.Name):
            return
        if callee.value.id not in self.holders:
            return
        if callee.attr not in _READ_ONLY_MAPPING_METHODS:
            # `.setdefault(...)`, `.update(...)`, `.pop(...)`, or a name we do not recognise.
            self._note_opaque(node, f"mutated or consumed by `.{callee.attr}(...)`")
            return
        self._accounted.add(id(callee.value))
        if callee.attr != "get" or not node.args:
            return
        key = node.args[0]
        if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
            self.usage.dynamic_key = True
            return
        if len(node.args) > 1 or node.keywords:
            detail = f".get with default {_render_default(node)}"
        else:
            detail = ".get (no default — yields None)"
        self._add(key.value, _PARAM_READ_GET, detail, node, certain, in_try)

    def _record_compare(self, node: ast.Compare, certain: bool, in_try: bool) -> None:
        for operator, comparator in zip(node.ops, node.comparators):
            if not isinstance(operator, (ast.In, ast.NotIn)):
                continue
            if not isinstance(comparator, ast.Name) or comparator.id not in self.holders:
                continue
            self._accounted.add(id(comparator))
            key = node.left
            if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                # `if name in params:` — the guarded key is a runtime value and could be any of
                # the ones we are about to call missing.
                self.usage.dynamic_key = True
                continue
            self._add(key.value, _PARAM_READ_MEMBERSHIP, "membership guard", node, certain, in_try)

    # -- bookkeeping --------------------------------------------------------------------------

    def _add(self, key: str, kind: str, detail: str, node: ast.AST, certain: bool, in_try: bool) -> None:
        self.usage.reads.append(
            _ParamRead(
                key=key,
                kind=kind,
                detail=detail,
                lineno=getattr(node, "lineno", 0),
                col_offset=getattr(node, "col_offset", 0),
                certain=certain,
                in_try=in_try,
            )
        )

    def _note_opaque(self, node: ast.AST, why: str) -> None:
        if self.usage.opaque_use is None:
            self.usage.opaque_use = f"line {getattr(node, 'lineno', 0)}: {why}"


def _signature_expressions(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> Iterator[ast.expr]:
    """Expressions of a ``def``/``class`` header that evaluate at definition time."""
    if isinstance(node, ast.ClassDef):
        yield from node.bases
        yield from (keyword.value for keyword in node.keywords)
        return
    yield from node.args.defaults
    yield from (default for default in node.args.kw_defaults if default is not None)


def _comprehension_elements(node: ast.AST) -> Iterator[ast.expr]:
    if isinstance(node, ast.DictComp):
        yield node.key
        yield node.value
    elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        yield node.elt


def _render_default(node: ast.Call) -> str:
    """A bounded rendering of ``params.get("k", <default>)``'s default, for the reviewer."""
    if len(node.args) > 1:
        try:
            return ast.unparse(node.args[1])[:_MAX_PARAM_KEY_CHARS]
        except Exception:  # noqa: BLE001 — a rendering failure must not disturb the analysis
            return "?"
    return "?"


def _analyze_param_usage(tree: ast.Module, census: _Census) -> _ParamUsage:
    """Derive the holder(s) and record every params consultation. Pure; never raises."""
    holders, binding, binding_lineno, producers = _params_holders(tree, census)
    usage = _ParamUsage(holders=holders, binding=binding, binding_lineno=binding_lineno)
    # Run even with NO holder: ``dbutils.widgets.get("k")`` is a params read that does not go
    # through a dict at all, and the reviewer cross-reference wants it. Rule 4 gates on
    # ``usage.holders`` separately and stays silent either way.
    _ParamWalker(census, usage, frozenset(holders), producers).run(tree)
    return usage


def _missing_param_findings(tree: ast.Module, census: _Census, params: dict[str, Any]) -> list[_Finding]:
    """Rule 4 findings.

    Fires ONLY when every one of these holds. The conjunction IS the zero-false-positive
    argument; drop any single clause and a script that works could be refused:

    * The call supplies ``params`` and it is a ``dict`` — otherwise there is nothing to compare
      against, and absence is never evidence (the caller passes ``None`` for the notebook arm,
      which turns this rule off entirely).
    * The source has no ``from x import *`` and no ``eval``/``exec``/``globals``/``locals``/
      ``vars``/``setattr`` — rules 2 and 3's global bail, for the same reason: either can rebind
      the holder or install keys invisibly to this walk.
    * The holder name is DERIVED from the source's own binding to ``json.loads(sys.argv[...])``
      (directly, through the ``… if len(sys.argv) > 1 else {}`` guard, or through a total
      module-level producer function), and is bound exactly once across the whole source.
    * Every appearance of that name is one this walk models — a ``Load`` subscript, a read-only
      mapping method, or a membership test. One unmodelled appearance (passed to a function,
      ``.update``d, subscript-assigned, ``del``eted) stands the rule down for the entire source.
    * No read or membership test uses a non-literal key anywhere; a computed key could be the
      very one we are about to call missing.
    * The read is a BARE SUBSCRIPT with a string-literal key, is not inside a ``try`` (redundant
      with the certainty clause below as written — the walk marks a ``try`` body uncertain too —
      and kept anyway, because the two answer different questions and a future change to one must
      not silently repeal the other), and sits
      where it is DEFINITELY EXECUTED: module top level, with no preceding statement that could
      return, raise, break, continue, loop forever, call a recognised bare-name or import-resolved
      dotted exit primitive, call a function defined in this source, or call an opaque assignment-
      bound bare name — and not inside a conditional expression, a short-circuit operand, a
      comprehension, a lambda, a later context-manager item, a context-manager body, or an assert
      message.
      Assignment-bound attributes, ``getattr(...)`` results, and subscripted callables remain an
      accepted opaque-callee boundary: blanket-diverting on them would also silence ordinary
      ``logger.info(...)`` calls and remove useful recall.
    * The same key is NOT also read via ``.get`` or guarded by ``"k" in params`` anywhere in the
      source: an author who reads a key defensively once has declared it optional.
    * The key is not one the SUBMIT PATH injects (:data:`RESERVED_PARAM_KEYS`) — those are
      present at runtime and forbidden in the caller's ``params``, so comparing them against the
      call is comparing against the wrong dict.

    Within the enumerated callee forms the control-flow walk models, the flagged expression raises
    ``KeyError`` on every execution of this script under these arguments. The accepted opaque-
    callee boundary above means that completeness claim does not extend to every Python call form.
    Inside the modeled boundary there is no branch that skips the read, no fallback that supplies
    it, and no mutation between the parse and the read that could put the key there.
    """
    if census.star_import or census.dynamic_namespace:
        return []
    if not _imports_params_ingress(census):
        # Cheap pre-check, not a shortcut with a different answer: the only recognised ingress is
        # ``json.loads(sys.argv[...])``, and BOTH names resolve through the import table, so a
        # source that imports neither cannot bind a holder. Keeps the rule's cost at zero for the
        # overwhelming majority of Python files (it roughly doubles the lint's runtime otherwise,
        # from 0.45ms to 0.90ms median, which is free at the gate but not free in a sweep).
        return []
    usage = _analyze_param_usage(tree, census)
    if not usage.holders or usage.opaque_use is not None or usage.dynamic_key:
        return []

    defensive = {read.key for read in usage.reads if read.kind in (_PARAM_READ_GET, _PARAM_READ_MEMBERSHIP)}
    findings: list[_Finding] = []
    for read in usage.reads:
        if read.kind != _PARAM_READ_SUBSCRIPT or not read.certain or read.in_try:
            continue
        if read.key in RESERVED_PARAM_KEYS or read.key in defensive or read.key in params:
            continue
        findings.append(
            _Finding(
                error=MISSING_REQUIRED_PARAM,
                unit_index=0,
                label="",
                lineno=read.lineno,
                col_offset=read.col_offset,
                message=(
                    f"`{usage.holders[0]}[{read.key!r}]` raises KeyError — this call's `params` "
                    f"does not supply {read.key!r} ({_render_supplied(params)}). The body binds "
                    f"`{usage.holders[0]}` from {usage.binding} at line {usage.binding_lineno} and "
                    f"reads {read.key!r} by bare subscript on a line that executes unconditionally, "
                    f"so every run fails here. Add {read.key!r} to params, or read it as "
                    f"`{usage.holders[0]}.get({read.key!r}, <default>)` if it is optional."
                ),
            )
        )
    return findings


def _imports_params_ingress(census: _Census) -> bool:
    """Does the source import both halves of ``json.loads(sys.argv[...])``?

    Suppression only, and in the safe direction: a source that reaches ``json.loads``/``sys.argv``
    without importing them raises ``NameError`` long before any params read, so declining to
    analyse it can only cost a finding that the run would never reach.
    """
    targets = set(census.import_aliases.values())
    has_sys = any(target == "sys" or target.startswith("sys.") for target in targets)
    has_json = any(target == "json" or target.startswith("json.") for target in targets)
    return has_sys and has_json


def _render_supplied(params: dict[str, Any]) -> str:
    """``params supplies: 'a', 'b'`` — bounded, keys only, never values."""
    keys = [str(key)[:_MAX_PARAM_KEY_CHARS] for key in list(params)[:_MAX_SUPPLIED_KEYS_IN_MESSAGE]]
    if not keys:
        return "the call supplies no params at all"
    more = "" if len(params) <= _MAX_SUPPLIED_KEYS_IN_MESSAGE else f", and {len(params) - len(keys)} more"
    return "it supplies: " + ", ".join(repr(key) for key in keys) + more


# ---------------------------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------------------------


def _analyze(units: Sequence[tuple[str, str]], params: dict[str, Any] | None = None) -> _Finding | None:
    """Run every rule over ``(label, source)`` units sharing one namespace; earliest finding wins.

    A unit whose source does not parse is SKIPPED, not refused: by the time this runs, the
    caller's SOFT-2911 raw-loader guard has already refused every unparseable source with
    ``unparseable_script``. Re-deciding that here could only disagree with it.

    ``params`` is the dict the CALL supplies, and is the one input that is not the source. Rules
    1-3 are properties of the source alone and ignore it; rule 4 is a comparison and runs only
    when it is present. It is passed for a single-unit script and never for a notebook — see the
    scoping note above :class:`_ParamRead`.
    """
    census = _Census()
    parsed: list[ast.Module] = []
    for index, (label, source) in enumerate(units):
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            continue
        parsed.append(tree)
        _CensusWalker(census, index, label).walk(tree, _MODULE_SCOPE, False)

    findings = (
        _call_signature_findings(census) + _attribute_type_findings(census) + _chained_assignment_findings(census)
    )
    if params is not None and len(parsed) == 1:
        findings += _missing_param_findings(parsed[0], census, params)
    if not findings:
        return None
    return min(findings, key=lambda finding: finding.sort_key)


def static_defect_violation(source: str, params: dict[str, Any] | None = None) -> tuple[str, str] | None:
    """Lint one submitted ``python_file`` source against the ``params`` the call supplies.

    Returns ``(error_code, detail)`` for the earliest refusable defect, or ``None`` when the
    source is clean OR when this analysis could not run. ``error_code`` is one of
    :data:`CALL_SIGNATURE_MISMATCH`, :data:`ATTRIBUTE_TYPE_MISMATCH`,
    :data:`CHAINED_ASSIGNMENT_LOST_WRITE` or :data:`MISSING_REQUIRED_PARAM`.

    ``params`` defaults to ``None``, which turns rule 4 off — the correct behaviour for a caller
    that does not know what the call supplies, since "no params" and "params I could not see" are
    indistinguishable from here and neither may produce a refusal. A caller that DOES hold the
    argument dict passes it (``{}`` included: an empty dict is a real, comparable answer).
    A non-dict is treated as absent for the same reason.

    Never raises. A crash in here is OUR defect, not the script's, and must not be dressed up
    as a refusal — contrast :func:`scigent.bio_tools.code.data_discovery._data_discovery_violation`, whose
    unparseable case is deliberately fail-CLOSED because a security guard that cannot read a
    script must not vouch for it. This is a correctness lint, not a security guard: its
    fail-open direction is the correct one.
    """
    try:
        finding = _analyze([("", source)], params if isinstance(params, dict) else None)
    except Exception:  # noqa: BLE001 — degrade to "no finding"; never take down a submit
        logger.exception("static_lint: script analysis failed; treating as no finding")
        return None
    return (finding.error, finding.render()) if finding is not None else None


def static_defect_violation_in_notebook(notebook_source: str) -> tuple[str, str] | None:
    """Lint a submitted ``.ipynb`` per code cell, sharing ONE namespace across cells.

    Uses per-cell
    granularity — a whole notebook is JSON, not Python, so it is never handed to a module-level
    parse — but with one difference that matters: the binding census spans every cell. Notebook
    cells share a namespace AND execute in arbitrary order, so a name assigned in two different
    cells is exactly as ambiguous as two assignments in one file, and rule 2 stays silent on it.

    Cells opening with a ``%%`` cell magic are skipped (the body may not be Python at all) and
    line magics are blanked, matching the established policy. A cell that does not parse is
    skipped, not refused — the raw-loader guard already refused those.

    Never raises. Malformed notebook JSON yields ``None`` QUIETLY (it is not an anomaly here —
    the caller's raw-loader guard already refused it with ``unparseable_script`` before we ran);
    any other failure is logged, because that one would be our own defect.
    """
    try:
        units = list(_notebook_units(notebook_source))
    except json.JSONDecodeError:
        return None
    except Exception:  # noqa: BLE001 — degrade to "no finding"; never take down a submit
        logger.exception("static_lint: notebook cell extraction failed; treating as no finding")
        return None
    if not units:
        return None
    try:
        finding = _analyze(units)
    except Exception:  # noqa: BLE001 — degrade to "no finding"; never take down a submit
        logger.exception("static_lint: notebook analysis failed; treating as no finding")
        return None
    return (finding.error, finding.render()) if finding is not None else None


def _notebook_units(notebook_source: str) -> Iterator[tuple[str, str]]:
    """Yield ``("code cell <i>", python_source)`` for each scannable code cell.

    A third notebook walk alongside ``_raw_loader_import_violation_in_notebook`` and
    ``_data_discovery_violation_in_notebook`` rather than a shared one, because those two
    already disagree with each other on purpose: the raw-loader walk SKIPS every ``%%`` cell,
    the discovery walk REFUSES an unrecognized one and scans ``%%bash``/``%%sh`` bodies as
    shell, and both are fail-closed on a malformation this lint must stay silent about.
    Unifying three different error contracts into one helper would mean giving this correctness
    lint a say in two security refusals it has no business deciding.

    **LIVE CROSS-GUARD DEPENDENCY — read before widening any cell-magic allowlist.** Skipping a
    ``%%`` cell wholesale means a binding made inside one is INVISIBLE to this walk. Rule 2's
    safety rests on "bound exactly once across the entire source", so an invisible second binding
    can make a name look uniquely bound when it is not. At the submit seam,
    ``submit._data_discovery_violation_in_notebook`` runs first and refuses every cell magic
    except ``%%bash``/``%%sh``; neither admitted shell cell can bind a Python name. At the Layer
    1b gate seam that discovery predicate does NOT run first. The dependency there is instead
    outcome-based: submit will refuse the same non-shell-magic notebook anyway, so no submission
    that could succeed is falsely blocked by this lint. The safety of succeedable submissions is
    therefore not self-contained here. If submit ever admits a magic that executes Python
    (``%%time``, ``%%capture``, ``%%python``), either scan its body here too or make an
    unscannable cell abandon inference for the whole notebook.
    """
    notebook = json.loads(notebook_source)
    if not isinstance(notebook, dict):
        return
    cells = notebook.get("cells", [])
    if not isinstance(cells, list):
        return
    for index, cell in enumerate(cells):
        if not isinstance(cell, dict) or cell.get("cell_type") != "code":
            continue
        raw = cell.get("source", "")
        source = "".join(raw) if isinstance(raw, list) else raw
        if not isinstance(source, str):
            continue
        lines = source.splitlines()
        first = next((line.strip() for line in lines if line.strip()), "")
        if first.startswith("%%"):
            continue
        yield (f"code cell {index}", "\n".join("" if line.lstrip().startswith(("%", "!")) else line for line in lines))


def param_usage_facts(source: str, *, label: str = "") -> dict[str, Any] | None:
    """Bounded, ADVISORY description of how a submitted body consults its params — never refuses.

    The other public functions in this module decide a refusal. This one decides nothing: it
    hands the Layer-2 reviewer packet the key-by-key correspondence it would otherwise have to
    reconstruct by eye from a 16K-char body, and every judgement stays with the reviewer. The
    split is deliberate — the mechanically certain half of the params/body mismatch class is
    rule 4's, and the half that needs a reader (a key that IS supplied but is the wrong shape,
    ``cell_lines="1"`` against ``for line in cell_lines``) is the reviewer's.

    Returns ``None`` when the source does not parse or the analysis fails; the caller renders an
    absence marker rather than an empty table, because "no reads found" and "could not look" must
    not read the same way. Never raises.

    The dict is JSON-safe and bounded: at most :data:`_MAX_PARAM_FACT_READS` reads, each rendering
    bounded by :data:`_MAX_PARAM_KEY_CHARS`. It carries NO caller-supplied values — only what the
    body does — so the caller can cross-reference it against the args without duplicating them.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    except Exception:  # noqa: BLE001 — advisory only; degrade to "could not look"
        logger.exception("static_lint: params fact extraction failed")
        return None
    try:
        census = _Census()
        _CensusWalker(census, 0, label).walk(tree, _MODULE_SCOPE, False)
        return _render_param_facts(_analyze_param_usage(tree, census), census)
    except Exception:  # noqa: BLE001 — advisory only; degrade to "could not look"
        logger.exception("static_lint: params fact extraction failed")
        return None


def param_usage_facts_in_notebook(notebook_source: str) -> dict[str, Any] | None:
    """:func:`param_usage_facts` for a submitted ``.ipynb``, over its concatenated code cells.

    Advisory only, so the cell-magic blind spot that bars rule 4 from notebooks is not
    disqualifying here — a summary that misses a ``%%``-cell read is still a better map than
    none, and nothing is refused on it. The cells are joined and parsed as ONE module because
    they share a namespace; a cell that does not parse takes the whole summary down to ``None``,
    which the caller renders as "could not look".
    """
    try:
        units = list(_notebook_units(notebook_source))
    except Exception:  # noqa: BLE001 — advisory only
        return None
    if not units:
        return None
    return param_usage_facts("\n".join(source for _label, source in units))


def _render_param_facts(usage: _ParamUsage, census: _Census) -> dict[str, Any]:
    """Flatten a :class:`_ParamUsage` into the bounded, JSON-safe advisory dict."""
    seen: set[tuple[str, str, str]] = set()
    reads: list[dict[str, Any]] = []
    for read in sorted(usage.reads, key=lambda item: (item.lineno, item.col_offset)):
        signature = (read.key, read.kind, read.detail)
        if signature in seen:
            continue
        seen.add(signature)
        if len(reads) >= _MAX_PARAM_FACT_READS:
            break
        reads.append(
            {
                "key": read.key[:_MAX_PARAM_KEY_CHARS],
                "how": read.detail[:_MAX_PARAM_KEY_CHARS],
                "line": read.lineno,
                "raises_if_absent": read.kind == _PARAM_READ_SUBSCRIPT and not read.in_try,
                "unconditional": read.certain and not read.in_try,
            }
        )
    incomplete: list[str] = []
    if usage.opaque_use is not None:
        incomplete.append(usage.opaque_use)
    if usage.dynamic_key:
        incomplete.append("a key computed at runtime is read, so this list is not the whole set")
    if census.star_import:
        incomplete.append("a star import can bind names this walk cannot see")
    if census.dynamic_namespace:
        incomplete.append("eval/exec/globals/locals/setattr can rebind names this walk cannot see")
    if len(usage.reads) > len(reads):
        incomplete.append(f"showing {len(reads)} of {len(usage.reads)} recorded reads")
    return {
        "holder": usage.holders[0] if usage.holders else None,
        "holder_binding": f"{usage.binding} at line {usage.binding_lineno}" if usage.binding else None,
        "reads": reads,
        "complete": not incomplete,
        "caveats": incomplete[:4],
    }


def static_lint_block_result(path: str, error: str, detail: str) -> dict[str, Any]:
    """Structured refusal for a static-lint finding — the shape of the SOFT-2911 guards.

    Names the file, the line and what is wrong, so the authoring model can fix the script from
    the tool result alone without a cluster round-trip.
    """
    issue = f"{path} {detail}"
    return {
        "ok": False,
        "error": error,
        "detail": (
            f"{issue} — refused before staging, upload or compute. This is a deterministic "
            f"pre-submit check on the decidable subset, not a full type check: fix the named "
            f"defect and resubmit."
        ),
        "issues": [issue],
    }

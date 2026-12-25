"""Static data-discovery guard for driver-local authored scripts.

A bounded AST interpreter that refuses a script which discovers data paths under the
protected ``/dbfs`` FUSE root (recursive walks/globs, ``find`` shell-outs, direct raw readers)
instead of consuming declared ``data_artifacts`` through the injected
``SCIGENT_DATA_ARTIFACTS_JSON`` descriptor. Called by
:mod:`scigent.bio_tools.code.script_preflight` as part of its fail-closed checker set.
"""

from __future__ import annotations

import ast
import json
import posixpath
import re
import shlex
from collections.abc import Mapping
from typing import Any

_RESERVED_ARTIFACT_PARAM = "SCIGENT_DATA_ARTIFACTS_JSON"


_PENDING_ARTIFACT_ROOT = "/__scigent_pending_artifact__"


_DUCKDB_PARQUET_TARGET_RE = re.compile(
    r"\bread_parquet\s*\(\s*(['\"])(?P<target>.*?)\1",
    re.IGNORECASE | re.DOTALL,
)
_DIRECT_RAW_READERS = frozenset(
    {
        "polars.scan_parquet",
        "polars.read_parquet",
        "polars.scan_csv",
        "polars.read_csv",
        "polars.read_ndjson",
        "pandas.read_parquet",
        "pandas.read_csv",
        "pandas.read_json",
        "pyarrow.parquet.read_table",
        "pyarrow.parquet.ParquetDataset",
        "pyarrow.dataset.dataset",
        "pyarrow.csv.read_csv",
        "pyarrow.json.read_json",
        "duckdb.read_parquet",
        "duckdb.from_parquet",
        "spark.read.parquet",
        "spark.read.csv",
        "spark.read.json",
    }
)


def _normalized_posix_path(path: str) -> str:
    """Normalize path text without probing it, collapsing POSIX's special ``//`` prefix."""
    normalized = posixpath.normpath(path)
    if path.startswith("/"):
        normalized = "/" + normalized.lstrip("/")
    return normalized


#: The protected FUSE data root. ``/Volumes`` is deliberately NOT protected: on macOS it is where
#: ordinary disks are mounted. Kept in step with ``scigent.kernel.fuse_scope.MOUNT_ROOTS``.
_PROTECTED_DATA_ROOT = "/dbfs"


def _is_volume_path_text(path: str) -> bool:
    """Return whether lexical POSIX normalization places ``path`` under the protected data root."""
    normalized = _normalized_posix_path(path)
    return normalized == _PROTECTED_DATA_ROOT or normalized.startswith(_PROTECTED_DATA_ROOT + "/")


_UNKNOWN = object()


class _Possible:
    """Union of static values a name may hold after a branch or loop."""

    __slots__ = ("values",)

    def __init__(self, values: tuple[Any, ...]) -> None:
        self.values = values

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Possible) and self.values == other.values


def _command_candidates(command: Any) -> tuple[Any, ...]:
    if isinstance(command, _Possible):
        return command.values
    return (command,)


_SHELL_FIND_CALLS = {
    "os.system",
    "subprocess.run",
    "subprocess.call",
    "subprocess.check_call",
    "subprocess.check_output",
    "subprocess.Popen",
}
_SHELL_VARIABLE_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
_SHELL_ASSIGNMENT_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


class _StaticPathValue:
    def __init__(self, value: Any) -> None:
        self.value = value

    def __str__(self) -> str:
        return str(self.value)


def _flatten_static_strings(value: Any) -> list[str] | None:
    if isinstance(value, _Possible):
        flattened: list[str] = []
        for item in value.values:
            nested = _flatten_static_strings(item)
            if nested is None:
                return None
            flattened.extend(nested)
        return flattened
    if isinstance(value, _StaticPathValue):
        value = value.value
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, set)):
        flattened: list[str] = []
        for item in value:
            nested = _flatten_static_strings(item)
            if nested is None:
                return None
            flattened.extend(nested)
        return flattened
    return None


def _recursive_target_violation(primitive: str, value: Any) -> str | None:
    targets = _flatten_static_strings(value)
    if targets is None:
        return f"{primitive} has an unresolved recursive target that cannot be proven outside /dbfs"
    for target in targets:
        normalized = _normalized_posix_path(target)
        if _is_volume_path_text(normalized):
            return f"{primitive} recursively discovers protected path {normalized}"
    return None


class _StaticDiscoveryScanner:
    """Bounded AST interpreter for the preflight gate's deliberately small constant subset."""

    def __init__(
        self,
        params: Mapping[str, Any],
        resolved_data_artifacts: Mapping[str, Mapping[str, object]] | None = None,
    ) -> None:
        self.params = dict(params)
        self.resolved_data_artifacts = dict(resolved_data_artifacts) if resolved_data_artifacts is not None else None
        self._declarations_pending = bool(self.resolved_data_artifacts) and all(
            str(descriptor.get("path", "")).startswith(_PENDING_ARTIFACT_ROOT)
            for descriptor in self.resolved_data_artifacts.values()
        )
        self.imports: dict[str, str] = {}
        self.functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        self.violation: str | None = None
        self._active_functions: set[str] = set()

    def canonical_name(self, expr: ast.AST) -> str | None:
        if isinstance(expr, ast.Name):
            return self.imports.get(expr.id, expr.id)
        if isinstance(expr, ast.Attribute):
            base = self.canonical_name(expr.value)
            return f"{base}.{expr.attr}" if base else None
        return None

    def _is_python_params_ingress(self, expr: ast.AST) -> bool:
        if not isinstance(expr, ast.Call) or self.canonical_name(expr.func) != "json.loads" or not expr.args:
            return False
        arg = expr.args[0]
        return isinstance(arg, ast.Subscript) and self.canonical_name(arg.value) == "sys.argv"

    def value(self, expr: ast.AST, env: Mapping[str, Any]) -> Any:
        if isinstance(expr, ast.Constant):
            return expr.value
        if isinstance(expr, ast.Name):
            return env.get(expr.id, _UNKNOWN)
        if isinstance(expr, (ast.List, ast.Tuple)):
            values = [self.value(item, env) for item in expr.elts]
            if isinstance(expr, ast.List):
                return values
            return tuple(values)
        if isinstance(expr, ast.Set):
            values = [self.value(item, env) for item in expr.elts]
            if any(value is _UNKNOWN for value in values):
                return _UNKNOWN
            return set(values)
        if isinstance(expr, ast.Dict):
            keys = [self.value(key, env) for key in expr.keys]
            values = [self.value(value, env) for value in expr.values]
            if any(item is _UNKNOWN for item in (*keys, *values)):
                return _UNKNOWN
            try:
                return dict(zip(keys, values))
            except TypeError:
                return _UNKNOWN
        if isinstance(expr, ast.JoinedStr):
            parts: list[str] = []
            for item in expr.values:
                if isinstance(item, ast.Constant) and isinstance(item.value, str):
                    parts.append(item.value)
                    continue
                if isinstance(item, ast.FormattedValue):
                    value = self.value(item.value, env)
                    if value is _UNKNOWN:
                        return _UNKNOWN
                    if isinstance(value, _StaticPathValue):
                        value = value.value
                        if value is _UNKNOWN:
                            return _UNKNOWN
                    parts.append(str(value))
                    continue
                return _UNKNOWN
            return "".join(parts)
        if isinstance(expr, ast.BinOp):
            left = self.value(expr.left, env)
            right = self.value(expr.right, env)
            if left is _UNKNOWN or right is _UNKNOWN:
                return _UNKNOWN
            if isinstance(expr.op, ast.Add):
                try:
                    return left + right
                except TypeError:
                    return _UNKNOWN
            if isinstance(expr.op, ast.Div) and isinstance(left, _StaticPathValue):
                joined = (
                    posixpath.join(left.value, right)
                    if isinstance(left.value, str) and isinstance(right, str)
                    else _UNKNOWN
                )
                return _StaticPathValue(joined)
            return _UNKNOWN
        if isinstance(expr, ast.Subscript):
            container = self.value(expr.value, env)
            key = self.value(expr.slice, env)
            if container is _UNKNOWN or key is _UNKNOWN:
                return _UNKNOWN
            try:
                return container[key]
            except (KeyError, IndexError, TypeError):
                return _UNKNOWN
        if not isinstance(expr, ast.Call):
            return _UNKNOWN
        if self._is_python_params_ingress(expr):
            return dict(self.params)
        call_name = self.canonical_name(expr.func)
        if call_name == "dbutils.widgets.get" and expr.args:
            key = self.value(expr.args[0], env)
            return self.params.get(key, _UNKNOWN) if isinstance(key, str) else _UNKNOWN
        if isinstance(expr.func, ast.Attribute) and expr.func.attr == "get":
            container = self.value(expr.func.value, env)
            key = self.value(expr.args[0], env) if expr.args else _UNKNOWN
            default = self.value(expr.args[1], env) if len(expr.args) > 1 else None
            if isinstance(container, Mapping) and key is not _UNKNOWN:
                return container.get(key, default)
        args = [self.value(arg, env) for arg in expr.args]
        if call_name == "json.loads" and len(args) == 1 and isinstance(args[0], str):
            try:
                return json.loads(args[0])
            except json.JSONDecodeError:
                return _UNKNOWN
        if call_name in {"pathlib.Path", "pathlib.PurePath", "pathlib.PurePosixPath"}:
            return _StaticPathValue(args[0] if len(args) == 1 else _UNKNOWN)
        if call_name == "str" and len(args) == 1 and args[0] is not _UNKNOWN:
            value = args[0].value if isinstance(args[0], _StaticPathValue) else args[0]
            return str(value) if value is not _UNKNOWN else _UNKNOWN
        if call_name in {"os.path.join", "posixpath.join"} and args and all(isinstance(arg, str) for arg in args):
            return posixpath.join(*args)
        return _UNKNOWN

    def _bind_target(self, target: ast.AST, value: Any, env: dict[str, Any]) -> None:
        if isinstance(target, ast.Name):
            env[target.id] = value
        elif isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (tuple, list)):
            if len(target.elts) == len(value):
                for child, item in zip(target.elts, value):
                    self._bind_target(child, item, env)
        elif isinstance(target, ast.Subscript):
            self._invalidate_assignment_target(target, env)

    def _invalidate_assignment_target(self, target: ast.AST, env: dict[str, Any]) -> None:
        if isinstance(target, ast.Name):
            env[target.id] = _UNKNOWN
            return
        if isinstance(target, (ast.Tuple, ast.List)):
            for child in target.elts:
                self._invalidate_assignment_target(child, env)
            return
        if isinstance(target, ast.Subscript):
            container = target.value
            while isinstance(container, (ast.Attribute, ast.Subscript)):
                container = container.value
            if isinstance(container, ast.Name):
                env[container.id] = _UNKNOWN

    @staticmethod
    def _same_static_value(left: Any, right: Any) -> bool:
        if left is right:
            return True
        try:
            return bool(left == right)
        except (TypeError, ValueError):
            return False

    def _merge_changed_binding(self, left: Any, right: Any) -> Any:
        if self._same_static_value(left, right):
            return left
        if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
            seq_type = list if isinstance(left, list) or isinstance(right, list) else tuple
            shorter, longer = (left, right) if len(left) <= len(right) else (right, left)
            if all(self._same_static_value(shorter[index], longer[index]) for index in range(len(shorter))):
                return seq_type(longer)
            merged = []
            for index in range(max(len(left), len(right))):
                left_item = left[index] if index < len(left) else _UNKNOWN
                right_item = right[index] if index < len(right) else _UNKNOWN
                merged.append(self._merge_changed_binding(left_item, right_item))
            return seq_type(merged)
        left_values = left.values if isinstance(left, _Possible) else (left,)
        right_values = right.values if isinstance(right, _Possible) else (right,)
        combined: list[Any] = []
        for item in (*left_values, *right_values):
            if item is _UNKNOWN:
                return _UNKNOWN
            if not any(self._same_static_value(item, existing) for existing in combined):
                combined.append(item)
        if len(combined) == 1:
            return combined[0]
        if all(isinstance(item, str) for item in combined):
            return _Possible(tuple(combined))
        return _UNKNOWN

    def _invalidate_changed_bindings(
        self,
        env: dict[str, Any],
        baseline: Mapping[str, Any],
        child_envs: list[Mapping[str, Any]],
    ) -> None:
        changed_names: set[str] = set()
        for child_env in child_envs:
            for name, value in child_env.items():
                if name not in baseline or not self._same_static_value(baseline[name], value):
                    changed_names.add(name)
        for name in changed_names:
            merged = baseline[name] if name in baseline else _UNKNOWN
            for child_env in child_envs:
                if name in child_env:
                    merged = self._merge_changed_binding(merged, child_env[name])
            env[name] = merged

    def _shell_argument_value(self, expr: ast.AST, env: Mapping[str, Any]) -> Any:
        if not isinstance(expr, ast.JoinedStr):
            return self.value(expr, env)
        parts: list[str] = []
        for item in expr.values:
            if isinstance(item, ast.Constant) and isinstance(item.value, str):
                parts.append(item.value)
            elif isinstance(item, ast.FormattedValue):
                value = self.value(item.value, env)
                if isinstance(value, _StaticPathValue):
                    value = value.value
                parts.append("$SCIGENT_UNRESOLVED" if value is _UNKNOWN else str(value))
            else:
                return _UNKNOWN
        return "".join(parts)

    def _shell_command_value(self, expr: ast.AST, env: Mapping[str, Any]) -> Any:
        if isinstance(expr, (ast.List, ast.Tuple)):
            values = [self._shell_argument_value(item, env) for item in expr.elts]
            return values if isinstance(expr, ast.List) else tuple(values)
        return self._shell_argument_value(expr, env)

    def _path_method_violation(self, call: ast.Call, env: Mapping[str, Any]) -> str | None:
        if not isinstance(call.func, ast.Attribute):
            return None
        method = call.func.attr
        if method not in {"glob", "rglob", "walk"}:
            return None
        root = self.value(call.func.value, env)
        if not isinstance(root, _StaticPathValue):
            return None
        root_value = root.value
        if method == "walk":
            return _recursive_target_violation("Path.walk", root_value)
        pattern = self.value(call.args[0], env) if call.args else _UNKNOWN
        if method == "glob":
            patterns = _flatten_static_strings(pattern)
            if patterns is not None and not any("**" in item for item in patterns):
                return None
            if patterns is None:
                return _recursive_target_violation("Path.glob", root_value)
        if isinstance(root_value, str) and isinstance(pattern, str):
            target = posixpath.join(root_value, pattern)
        else:
            target = _UNKNOWN
        return _recursive_target_violation(f"Path.{method}", target)

    def _glob_violation(self, call: ast.Call, env: Mapping[str, Any], call_name: str) -> str | None:
        if call_name not in {"glob.glob", "glob.iglob"}:
            return None
        target = self.value(call.args[0], env) if call.args else _UNKNOWN
        targets = _flatten_static_strings(target)
        recursive_keyword = next((kw for kw in call.keywords if kw.arg == "recursive"), None)
        recursive_value = self.value(recursive_keyword.value, env) if recursive_keyword is not None else False
        if isinstance(recursive_value, bool | int):
            recursive = bool(recursive_value)
        else:
            recursive = recursive_value is not False
        recursive = recursive or (targets is not None and any("**" in item for item in targets))
        if not recursive:
            return None
        root_keyword = next((kw for kw in call.keywords if kw.arg == "root_dir"), None)
        if root_keyword is not None:
            roots = _flatten_static_strings(self.value(root_keyword.value, env))
            if targets is None or roots is None:
                target = _UNKNOWN
            else:
                target = [
                    pattern if posixpath.isabs(pattern) else posixpath.join(root, pattern)
                    for root in roots
                    for pattern in targets
                ]
        return _recursive_target_violation(call_name, target)

    def _shell_violation(self, call: ast.Call, env: Mapping[str, Any], call_name: str) -> str | None:
        if call_name not in _SHELL_FIND_CALLS:
            return None
        command_expr = (
            call.args[0]
            if call.args
            else next(
                (kw.value for kw in call.keywords if kw.arg in {"args", "command"}),
                None,
            )
        )
        command = self._shell_command_value(command_expr, env) if command_expr is not None else _UNKNOWN
        for candidate in _command_candidates(command):
            if candidate is _UNKNOWN:
                continue
            violation = _shell_command_violation(candidate, primitive=call_name)
            if violation is not None:
                return violation
        return None

    @staticmethod
    def _call_target_expr(call: ast.Call) -> ast.AST | None:
        if call.args:
            return call.args[0]
        return next(
            (keyword.value for keyword in call.keywords if keyword.arg in {"path", "path_or_buf", "source"}),
            None,
        )

    def _raw_reader_target(
        self,
        call: ast.Call,
        env: Mapping[str, Any],
        call_name: str,
    ) -> tuple[str, Any] | None:
        if call_name in _DIRECT_RAW_READERS:
            target_expr = self._call_target_expr(call)
            return (
                call_name,
                self.value(target_expr, env) if target_expr is not None else _UNKNOWN,
            )

        # spark.read.format("parquet"|"csv"|"json").load(target)
        if isinstance(call.func, ast.Attribute) and call.func.attr == "load":
            format_call = call.func.value
            if isinstance(format_call, ast.Call):
                format_name = self.canonical_name(format_call.func)
                data_format = self.value(format_call.args[0], env) if format_call.args else _UNKNOWN
                if format_name == "spark.read.format" and data_format in {"parquet", "csv", "json"}:
                    target_expr = self._call_target_expr(call)
                    return (
                        "spark.read.format.load",
                        self.value(target_expr, env) if target_expr is not None else _UNKNOWN,
                    )

        # DuckDB SQL readers are in-scope only for a statically-known SQL string
        # containing a statically recoverable read_parquet('...') target.
        method = call.func.attr if isinstance(call.func, ast.Attribute) else ""
        if method in {"sql", "query", "execute"}:
            # DuckDB's documented parameter name for these entrypoints is `query`, so accept it
            # here in addition to the positional form. It stays branch-scoped: `query` is NOT a
            # target keyword for the direct readers, whose first argument is a path.
            sql_expr = self._call_target_expr(call)
            if sql_expr is None:
                sql_expr = next((keyword.value for keyword in call.keywords if keyword.arg == "query"), None)
            sql = self.value(sql_expr, env) if sql_expr is not None else _UNKNOWN
            if isinstance(sql, str):
                # Every recoverable target, not just the first: a benign leading /tmp target must
                # not mask a declared-store or /dbfs target later in the same statement.
                targets = [match.group("target") for match in _DUCKDB_PARQUET_TARGET_RE.finditer(sql)]
                if targets:
                    return f"duckdb.{method}", targets
        return None

    @staticmethod
    def _target_matches_root(target: str, root: str) -> bool:
        target_normalized = _normalized_posix_path(target)
        root_normalized = _normalized_posix_path(root).rstrip("/")
        if target_normalized == root_normalized:
            return True
        if target_normalized.startswith(root_normalized + "/"):
            return True
        suffix = target_normalized.removeprefix(root_normalized)
        return target_normalized.startswith(root_normalized) and bool(suffix) and suffix[0] in "*?["

    def _matched_artifact(self, target: str) -> tuple[str, Mapping[str, object]] | None:
        if self.resolved_data_artifacts is None:
            return None
        candidates = sorted(
            self.resolved_data_artifacts.items(),
            key=lambda item: len(str(item[1].get("path", ""))),
            reverse=True,
        )
        for alias, descriptor in candidates:
            root = descriptor.get("path")
            if isinstance(root, str) and self._target_matches_root(target, root):
                return alias, descriptor
        return None

    def _raw_reader_violation(self, reader: str, target: Any) -> str | None:
        targets = _flatten_static_strings(target)
        if targets is None:
            return f"{reader} has an unresolved reader target"
        for item in targets:
            matched = self._matched_artifact(item)
            if matched is not None:
                alias, descriptor = matched
                access_contract = descriptor.get("access_contract")
                reason = descriptor.get("raw_io_reason")
                if (
                    isinstance(access_contract, Mapping)
                    and access_contract.get("never_full_scan") is True
                    and not (isinstance(reason, str) and reason.strip())
                ):
                    entrypoint = access_contract.get("canonical_query_entrypoint")
                    identity = ":".join(str(descriptor.get(key, "?")) for key in ("catalog", "dataset", "name"))
                    identity = f"{identity}@{descriptor.get('version', '?')}"
                    return (
                        f"{reader} raw read of alias {alias!r} ({identity}) is blocked; "
                        f"call {entrypoint} with selective intent"
                    )
                continue
            if self._declarations_pending:
                continue
            if _is_volume_path_text(item):
                return f"{reader} undeclared /dbfs read: declare the store; its contract names the entrypoint"
        return None

    def _scan_local_call(self, call: ast.Call, env: Mapping[str, Any], depth: int) -> None:
        name = self.canonical_name(call.func)
        function = self.functions.get(name or "")
        if function is None or name in self._active_functions:
            return
        if depth >= 8:
            return
        bound: dict[str, Any] = dict(env)
        positional = [self.value(arg, env) for arg in call.args]
        for parameter, value in zip(function.args.args, positional):
            bound[parameter.arg] = value
        keyword_values = {kw.arg: self.value(kw.value, env) for kw in call.keywords if kw.arg is not None}
        for parameter in function.args.args[len(positional) :]:
            if parameter.arg in keyword_values:
                bound[parameter.arg] = keyword_values[parameter.arg]
        self._active_functions.add(name)
        try:
            self.scan_statements(function.body, bound, depth + 1)
        finally:
            self._active_functions.remove(name)

    def scan_expr(self, expr: ast.AST, env: dict[str, Any], depth: int) -> None:
        if self.violation is not None:
            return
        if isinstance(expr, ast.Call):
            self.scan_expr(expr.func, env, depth)
            if self.violation is not None:
                return
            for child in (*expr.args, *(kw.value for kw in expr.keywords)):
                self.scan_expr(child, env, depth)
                if self.violation is not None:
                    return
            call_name = self.canonical_name(expr.func) or ""
            raw_reader = self._raw_reader_target(expr, env, call_name)
            self.violation = (
                (self._raw_reader_violation(*raw_reader) if raw_reader is not None else None)
                or self._glob_violation(expr, env, call_name)
                or self._path_method_violation(expr, env)
                or (
                    _recursive_target_violation("os.walk", self.value(expr.args[0], env) if expr.args else _UNKNOWN)
                    if call_name == "os.walk"
                    else None
                )
                or self._shell_violation(expr, env, call_name)
            )
            if self.violation is None:
                self._scan_local_call(expr, env, depth)
            return
        for child in ast.iter_child_nodes(expr):
            self.scan_expr(child, env, depth)
            if self.violation is not None:
                return

    def _record_import(self, node: ast.Import | ast.ImportFrom) -> None:
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                self.imports[bound] = alias.name if alias.asname else bound
            return
        module = node.module or ""
        for alias in node.names:
            bound = alias.asname or alias.name
            self.imports[bound] = f"{module}.{alias.name}" if module else alias.name

    def scan_statements(self, statements: list[ast.stmt], env: dict[str, Any], depth: int = 0) -> None:
        for statement in statements:
            if self.violation is not None:
                return
            if isinstance(statement, (ast.Import, ast.ImportFrom)):
                self._record_import(statement)
            elif isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.functions[statement.name] = statement
            elif isinstance(statement, ast.Assign):
                self.scan_expr(statement.value, env, depth)
                value = self.value(statement.value, env)
                for target in statement.targets:
                    self._bind_target(target, value, env)
            elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
                self.scan_expr(statement.value, env, depth)
                self._bind_target(statement.target, self.value(statement.value, env), env)
            elif isinstance(statement, ast.AugAssign):
                self.scan_expr(statement.target, env, depth)
                self.scan_expr(statement.value, env, depth)
                self._invalidate_assignment_target(statement.target, env)
            elif isinstance(statement, (ast.For, ast.AsyncFor)):
                self.scan_expr(statement.iter, env, depth)
                iterable = self.value(statement.iter, env)
                values = iterable if isinstance(iterable, (list, tuple, set)) else [_UNKNOWN]
                baseline = dict(env)
                child_envs: list[dict[str, Any]] = []
                for value in values:
                    child_env = dict(baseline)
                    self._bind_target(statement.target, value, child_env)
                    self.scan_statements(statement.body, child_env, depth)
                    if self.violation is not None:
                        return
                    child_envs.append(child_env)
                orelse_env = dict(baseline)
                self.scan_statements(statement.orelse, orelse_env, depth)
                child_envs.append(orelse_env)
                self._invalidate_changed_bindings(env, baseline, child_envs)
                for value in values:
                    widened_env = dict(env)
                    self._bind_target(statement.target, value, widened_env)
                    self.scan_statements(statement.body, widened_env, depth)
                    if self.violation is not None:
                        return
            elif isinstance(statement, ast.If):
                self.scan_expr(statement.test, env, depth)
                baseline = dict(env)
                body_env = dict(baseline)
                orelse_env = dict(baseline)
                self.scan_statements(statement.body, body_env, depth)
                self.scan_statements(statement.orelse, orelse_env, depth)
                self._invalidate_changed_bindings(env, baseline, [body_env, orelse_env])
            elif isinstance(statement, (ast.With, ast.AsyncWith)):
                for item in statement.items:
                    self.scan_expr(item.context_expr, env, depth)
                baseline = dict(env)
                body_env = dict(baseline)
                for item in statement.items:
                    if item.optional_vars is not None:
                        self._bind_target(item.optional_vars, _UNKNOWN, body_env)
                self.scan_statements(statement.body, body_env, depth)
                self._invalidate_changed_bindings(env, baseline, [body_env])
            elif isinstance(statement, ast.Try):
                baseline = dict(env)
                child_envs = []
                body_env = dict(baseline)
                self.scan_statements(statement.body, body_env, depth)
                child_envs.append(body_env)
                for handler in statement.handlers:
                    handler_env = dict(baseline)
                    if handler.name is not None:
                        handler_env[handler.name] = _UNKNOWN
                    self.scan_statements(handler.body, handler_env, depth)
                    child_envs.append(handler_env)
                orelse_env = dict(baseline)
                self.scan_statements(statement.orelse, orelse_env, depth)
                child_envs.append(orelse_env)
                final_env = dict(baseline)
                self.scan_statements(statement.finalbody, final_env, depth)
                child_envs.append(final_env)
                self._invalidate_changed_bindings(env, baseline, child_envs)
            elif isinstance(statement, ast.While):
                self.scan_expr(statement.test, env, depth)
                baseline = dict(env)
                body_env = dict(baseline)
                orelse_env = dict(baseline)
                self.scan_statements(statement.body, body_env, depth)
                self.scan_statements(statement.orelse, orelse_env, depth)
                self._invalidate_changed_bindings(env, baseline, [body_env, orelse_env])
                self.scan_statements(statement.body, dict(env), depth)
            elif isinstance(statement, ast.Match):
                for child in ast.iter_child_nodes(statement):
                    if isinstance(child, ast.expr):
                        self.scan_expr(child, env, depth)
                    elif isinstance(child, ast.stmt):
                        self.scan_statements([child], dict(env), depth)
            else:
                for child in ast.iter_child_nodes(statement):
                    if isinstance(child, ast.expr):
                        self.scan_expr(child, env, depth)
                    elif isinstance(child, ast.stmt):
                        self.scan_statements([child], env, depth)


def _data_discovery_violation(
    source: str,
    params: Mapping[str, Any],
    *,
    resolved_data_artifacts: Mapping[str, Mapping[str, object]] | None = None,
) -> str | None:
    """Return a pure static /dbfs discovery violation, or ``None`` for an allowed source."""
    tree = ast.parse(source)
    scan_params = dict(params)
    if resolved_data_artifacts is not None:
        scan_params[_RESERVED_ARTIFACT_PARAM] = json.dumps(resolved_data_artifacts, sort_keys=True)
    scanner = _StaticDiscoveryScanner(scan_params, resolved_data_artifacts)
    scanner.scan_statements(tree.body, {})
    return scanner.violation


def _find_tokens(command: Any) -> list[Any] | None:
    if isinstance(command, str):
        try:
            return shlex.split(command)
        except ValueError:
            return None
    if isinstance(command, (list, tuple)):
        return list(command)
    return None


def _shell_command_violation(command: Any, *, primitive: str) -> str | None:
    tokens = _find_tokens(command)
    if not tokens:
        return None
    if not isinstance(tokens[0], str):
        return None
    executable = posixpath.basename(tokens[0])
    if executable != "find":
        return None
    unresolved = False
    for token in tokens[1:]:
        if token is _UNKNOWN or not isinstance(token, str):
            unresolved = True
            continue
        if "$" in token:
            unresolved = True
            continue
        normalized = _normalized_posix_path(token)
        if _is_volume_path_text(normalized):
            return f"{primitive} launches find against protected path {normalized}"
    if unresolved:
        return f"{primitive} launches find with an unresolved target that cannot be proven outside /dbfs"
    return None


def _expand_shell_variables(value: str, variables: Mapping[str, str]) -> tuple[str, bool]:
    unresolved = False

    def replace(match: re.Match[str]) -> str:
        nonlocal unresolved
        name = match.group(1) or match.group(2)
        if name not in variables:
            unresolved = True
            return match.group(0)
        return variables[name]

    return _SHELL_VARIABLE_RE.sub(replace, value), unresolved


def _shell_source_violation(source: str, *, primitive: str) -> str | None:
    variables: dict[str, str] = {}
    for raw_line in source.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        assignment = _SHELL_ASSIGNMENT_RE.fullmatch(line)
        if assignment is not None:
            expanded, unresolved = _expand_shell_variables(assignment.group(2), variables)
            if unresolved:
                variables.pop(assignment.group(1), None)
                continue
            try:
                pieces = shlex.split(expanded)
            except ValueError:
                variables.pop(assignment.group(1), None)
                continue
            if len(pieces) == 1:
                variables[assignment.group(1)] = pieces[0]
            continue
        expanded, _ = _expand_shell_variables(line, variables)
        violation = _shell_command_violation(expanded, primitive=primitive)
        if violation is not None:
            return violation
    return None

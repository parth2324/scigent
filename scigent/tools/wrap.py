"""``@wrap_tool`` decorator + Pydantic schema derivation.

A uniform wrapper that derives ``input_schema`` from the function signature (for
the kernel's tool advertisement) and normalizes the call convention. ALL other
tool metadata (name, category, description, compute_class, capability flags)
lives in the TOOL.yaml manifest — the single source of truth (SOFT-1256).
"""

from __future__ import annotations

import functools
import inspect
import types
import typing
from collections.abc import Callable
from typing import Any

_PRIMITIVE_TYPE_MAP: dict[type, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    dict: "object",
    list: "array",
}


def _annotation_to_schema(ann: Any) -> dict[str, Any]:
    """Convert a Python type annotation to a JSON Schema fragment.

    Handles:
      - primitives via `_PRIMITIVE_TYPE_MAP`
      - ``Optional[T]`` / ``T | None`` → nullable form ``{"type": [..., "null"]}``
      - ``Union[A, B, ...]`` with no None → ``{"anyOf": [...]}``
      - ``Literal[v1, v2, ...]`` → ``{"type": <inferred>, "enum": [v1, v2, ...]}``
        (``type`` is omitted when literal values mix Python types)
      - Pydantic ``BaseModel`` subclasses → ``model.model_json_schema()`` verbatim

    Unknown types fall back to ``{"type": "string"}``.
    """
    origin = typing.get_origin(ann)
    if origin is typing.Literal:
        values = list(typing.get_args(ann))
        value_types = {type(v) for v in values}
        if len(value_types) == 1:
            (sole,) = value_types
            json_type = _PRIMITIVE_TYPE_MAP.get(sole)
            if json_type is not None:
                return {"type": json_type, "enum": values}
        return {"enum": values}
    if origin is typing.Union or origin is types.UnionType:
        args = typing.get_args(ann)
        non_none = [a for a in args if a is not type(None)]
        has_none = len(non_none) < len(args)
        if has_none and len(non_none) == 1:
            inner = _annotation_to_schema(non_none[0])
            inner_type = inner.get("type")
            if isinstance(inner_type, str):
                return {**inner, "type": [inner_type, "null"]}
            return inner
        branches = [_annotation_to_schema(a) for a in non_none]
        if has_none:
            branches.append({"type": "null"})
        return {"anyOf": branches}
    try:
        from pydantic import BaseModel

        if isinstance(ann, type) and issubclass(ann, BaseModel):
            return ann.model_json_schema()
    except ImportError:  # pragma: no cover — pydantic is a hard dep here
        pass
    if ann in _PRIMITIVE_TYPE_MAP:
        return {"type": _PRIMITIVE_TYPE_MAP[ann]}
    # Parameterized generic (dict[str, Any], list[T], ...) — the identity check above
    # fails because e.g. ``dict[str, Any]`` is a GenericAlias, not ``dict``. Match by
    # origin so ``dict[K, V] → "object"`` and ``list[T] → "array"``. Without this a
    # callable with a ``dict`` param falls through to ``"string"`` and every model that
    # follows the schema passes a JSON-encoded string; the runtime validator then
    # rejects it (bug: a ``dict`` ``params`` argument rejected as ``"got str"``).
    if origin in _PRIMITIVE_TYPE_MAP:
        return {"type": _PRIMITIVE_TYPE_MAP[origin]}
    return {"type": "string"}


def _function_to_schema(func: Callable[..., Any]) -> dict[str, Any]:
    """Derive a JSON Schema from a function's signature.

    Each parameter's annotation is converted via `_annotation_to_schema`; the
    result is merged with a ``description`` slot. Defaults mark a parameter
    optional (omitted from ``required``).
    """
    sig = inspect.signature(func)
    try:
        hints = typing.get_type_hints(func)
    except Exception:  # noqa: BLE001
        hints = {}
    properties: dict[str, Any] = {}
    required: list[str] = []
    for name, param in sig.parameters.items():
        if name in {"self", "cls"} or param.kind in {inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD}:
            continue
        ann = hints.get(name) or (param.annotation if param.annotation is not inspect.Parameter.empty else str)
        frag = _annotation_to_schema(ann)
        properties[name] = {**frag, "description": ""}
        if param.default is inspect.Parameter.empty:
            required.append(name)
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


_MAX_ERROR_CHARS = 500


def _error_envelope(tool: str, exc: Exception) -> dict[str, Any]:
    """Structured failure for the ``@wrap_tool`` never-raise contract (SOFT-2100).

    Uses ``str(exc)`` (never ``repr``) so we don't splash arbitrary library
    internals into the model's context, and caps the length. Kept boundary-safe:
    the kernel records this as a BOUNDARY success (``ToolPostSpan.success`` /
    ``tool_audit.success`` / JSONL stay boundary-based) and the SOFT-1795 output guard
    scans it — while payload-``ok`` telemetry (the model's ``is_error`` + the LT2-1
    ``tool_exec`` trace) reflects this ``{ok:false}`` as of SOFT-2123.
    """
    detail = str(exc) or exc.__class__.__name__
    return {
        "ok": False,
        "error": f"{exc.__class__.__name__}: {detail}"[:_MAX_ERROR_CHARS],
        "tool": tool,
    }


def payload_ok(result: Any) -> bool:
    """Reader-side of the ``@wrap_tool`` ``{ok}`` contract (SOFT-2123): payload-level success.

    A dict result's ``ok`` coerced to a real ``bool``; ``True`` for a non-dict/string result
    (telemetry-opaque — a self-encoded JSON string result carries its ``ok`` invisibly,
    and no consumer inspects a raw string result) or a dict lacking ``ok``. This is the single source of
    truth both tool seams derive payload success through — the kernel seam (``ScigentAgent._invoke_tool``)
    and the MCP worker seam (``mcp_server._handler``) — so their telemetry stays symmetric by
    construction rather than by a hand-synced copy. Lives here beside ``_error_envelope`` /
    ``wrap_tool``'s success-normalize (``{**result, "ok": "error" not in result}``) — the writer side of
    the same contract — and ``wrap`` is a dependency-free leaf, so both seams import it without a cycle.
    """
    return bool(result.get("ok", True)) if isinstance(result, dict) else True


def prepare_tool_args(
    args: dict[str, Any],
    *,
    inject_project_context: bool,
    cache_content_key: bool,
    project: tuple[int, str] | None,
) -> dict[str, Any]:
    """Apply the kernel-supplied argument injections for one tool call (SOFT-2139), BEFORE any cache lookup.

    The one implementation both tool seams use (the kernel ``ScigentAgent._invoke_tool`` and the MCP
    worker seam ``mcp_server._handler``), so the cache GET and PUT key on the same args on either seam.

    * ``inject_project_context``: adds ``project_id`` (int) and ``project_name`` (str) from ``project``.
      The fields are hidden from the tool's input schema. ``project`` is ``(project_id_int, project_name)``
      of the calling session; a ``None`` project raises ``LookupError`` (the caller refuses the call — a
      tool must never run against a guessed partition).
    * ``cache_content_key``: folds a content hash of ``args["path"]`` into ``content_key`` so identical bytes
      hit the cache and an in-place edit misses, and canonicalizes ``sections`` (list order must not fork
      the key). Never raises: a fingerprint failure leaves the args as they were.
    """
    if inject_project_context:
        if project is None:
            raise LookupError("the calling session's project could not be resolved")
        args = {**args, "project_id": project[0], "project_name": project[1]}
    if cache_content_key and isinstance(args.get("path"), str):
        try:
            from scigent.tools.documents._common import library_key, normalize_sections

            args = {**args, "content_key": library_key(args["path"])}
            if "sections" in args:
                args = {**args, "sections": normalize_sections(args["sections"])}
        except Exception:  # noqa: BLE001 — a fingerprint failure must never break a tool call
            pass
    return args


def wrap_tool() -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorate a function so the registry can register it as a tool.

    The decorated function receives a single ``args`` dict by default. If the
    function declares ``**kwargs`` then the kernel unpacks ``args`` into kwargs.

    The decorator's only job is to derive ``input_schema`` from the signature and
    normalize the call convention. It accepts NO metadata kwargs: name, category,
    semantic_description, compute_class, and capability flags all live in the
    TOOL.yaml manifest (``ToolManifest``), the single source of truth (SOFT-1256).
    ``ToolsRegistry`` reads them from the manifest and enumerates/scores tools
    *without importing* the module, so they cannot live on the callable.
    """

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        schema = _function_to_schema(func)
        tool_name = getattr(func, "__name__", "tool")

        @functools.wraps(func)
        def wrapper(args: dict[str, Any] | None = None, **kw: Any) -> Any:
            # The @wrap_tool result contract (SOFT-2100):
            #  - NEVER raises out of the tool: any Exception (including a
            #    malformed/positional `args` that breaks payload construction, or
            #    an arg-binding TypeError) becomes a structured {ok: false} dict.
            #    Scoped to Exception — BaseException (cancellation/interrupt)
            #    propagates by design.
            #  - SUCCESS-NORMALIZE: a dict lacking an explicit `ok` gets one
            #    (false iff it carries a singular `error` key); dicts that already
            #    declare `ok` are untouched; non-dict returns (str/JSON-str) pass
            #    through as success-by-construction.
            try:
                payload = dict(args or {}, **kw)
                result = func(**payload)
                # Normalize INSIDE the try so the never-raise guarantee is absolute —
                # even a pathological mapping that raises during unpack/`in` becomes {ok:false}.
                if isinstance(result, dict) and "ok" not in result:
                    result = {**result, "ok": "error" not in result}
            except Exception as exc:  # noqa: BLE001 — never-raise contract (SOFT-2100)
                return _error_envelope(tool_name, exc)
            return result

        wrapper.input_schema = schema  # type: ignore[attr-defined]
        return wrapper

    return decorator

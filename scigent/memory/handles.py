"""Canonical model-visible handles for durable memory rows."""

from __future__ import annotations

import re
from typing import Any, Literal

MemoryNamespace = Literal["p", "u"]

_NAMESPACES = frozenset({"p", "u"})
_AMBIGUOUS_HANDLE_RE = re.compile(r"#?([1-9]\d*)")
_LEGACY_NAMESPACED_HANDLE_RE = re.compile(r"([pu])([1-9]\d*)")
_CANONICAL_HANDLE_RE = re.compile(r"\[([pu])([1-9]\d*)\]")


def format_memory_handle(namespace: MemoryNamespace, row_id: int) -> str:
    """Return the canonical model-visible handle for one memory row.

    Parameters
    ----------
    namespace
        ``"p"`` for project memory or ``"u"`` for user preferences.
    row_id
        Positive database row identifier.

    Returns
    -------
    str
        A canonical bracketed handle such as ``"[p17]"`` or ``"[u9]"``.

    Raises
    ------
    ValueError
        If the namespace is unknown or the row identifier is not a positive integer.
    """
    if namespace not in _NAMESPACES:
        raise ValueError(f"unknown memory namespace {namespace!r}")
    if isinstance(row_id, bool) or not isinstance(row_id, int) or row_id <= 0:
        raise ValueError("memory row id must be a positive integer")
    return f"[{namespace}{row_id}]"


def parse_memory_handle(
    raw: Any,
    *,
    expected_namespace: MemoryNamespace | None = None,
) -> int | None:
    """Parse a memory handle within an optional caller-known namespace.

    Canonical bracketed handles and legacy unbracketed namespace handles are
    accepted only when their explicit namespace matches ``expected_namespace``.
    Integers, bare decimal strings, and ``#N`` remain scope-ambiguous compatibility
    inputs because their caller already selects the project or user action path.

    Parameters
    ----------
    raw
        Candidate integer or string handle.
    expected_namespace
        Namespace selected by the action path, when known.

    Returns
    -------
    int or None
        The positive row identifier, or ``None`` for invalid, malformed, negative,
        or namespace-mismatched input.
    """
    if expected_namespace is not None and expected_namespace not in _NAMESPACES:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if not isinstance(raw, str):
        return None

    candidate = raw.strip()
    ambiguous = _AMBIGUOUS_HANDLE_RE.fullmatch(candidate)
    if ambiguous is not None:
        return int(ambiguous.group(1))

    explicit = _CANONICAL_HANDLE_RE.fullmatch(candidate) or _LEGACY_NAMESPACED_HANDLE_RE.fullmatch(candidate)
    if explicit is None:
        return None
    namespace, row_id = explicit.groups()
    if expected_namespace is not None and namespace != expected_namespace:
        return None
    return int(row_id)

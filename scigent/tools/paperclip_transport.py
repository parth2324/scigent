"""Argv-only read transport and result classification for PaperClip."""

from __future__ import annotations

import re
import shlex
from builtins import BaseExceptionGroup
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from threading import Lock
from time import monotonic
from typing import Any, Literal

import anyio
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.types import CallToolResult, TextContent

from scigent.config import ScigentConfig
from scigent.credentials.resolve import resolve_paperclip_key

__all__ = ["PclResult", "classify", "execute_paperclip", "render_command"]

PAPERCLIP_MCP_URL = "https://paperclip.gxl.ai/mcp"

READ_ONLY_VERBS = frozenset(
    {
        "search",
        "lookup",
        "cat",
        "head",
        "tail",
        "ls",
        "grep",
        "scan",
        "sql",
        "map",
        "reduce",
        "results",
        "ask-image",
    }
)

PAPERCLIP_SOURCES = frozenset(
    {
        "pmc",
        "biorxiv",
        "medrxiv",
        "arxiv",
        "abstracts",
        "fda",
        "fda/jp",
        "fda/eu",
        "trials",
        "trials/us",
        "trials/eu",
        "trials/jp",
        "trials/cn",
        "proteins",
        "uniprot",
    }
)
# Paper sources expose the `documents` table; `trials*` route to the ClinicalTrials.gov (AACT)
# `ctgov.*` schema instead (SOFT-3194). The trials sub-sources alias to one backend, like biorxiv/medrxiv.
PAPERCLIP_SQL_SOURCES = frozenset(
    {"all", "arxiv", "biorxiv", "medrxiv", "pmc", "trials", "trials/us", "trials/eu", "trials/jp", "trials/cn"}
)

# The paper-id segment stays tight; later segments (section dirs/files) allow any character except the
# path separator and control chars — real section titles carry ':', '(', '%', '&', '+', en-dashes,
# curly quotes, non-ASCII, etc. (SOFT-3370), and the service serves all of those raw. Safety comes from
# render_command's control-char ban + shlex round-trip + the separate '..' traversal check below, not a
# narrow class. A literal '/' inside a title is the one exception: PaperClip's vsh cannot serve such a
# file under ANY addressing (SOFT-3382). ls returns the raw name, so a read path over-runs the flat
# /papers/<id>/<dir>/<file> depth (or an agent may send it %2F-encoded); _validate_path detects either
# and refuses with guidance toward content.lines rather than a cryptic server error or a silent stub.
PAPER_PATH_RE = re.compile(r"^/papers/[A-Za-z0-9._-]+(?:/[^/\x00-\x1f]+)*$")
RESULT_ID_RE = re.compile(r"^[sm]_[0-9a-f]+$")
SINCE_RE = re.compile(r"^(?:[1-9][0-9]{0,3}[dmy]|[0-9]{4}-[0-9]{2}-[0-9]{2})$")
SQL_PREFIX_RE = re.compile(r"^\s*(?:SELECT|WITH)\b", re.IGNORECASE)
_SQL_WRITE_KEYWORDS = frozenset(
    {
        "DELETE",
        "INSERT",
        "INTO",
        "MERGE",
        "UPDATE",
    }
)
_SQL_TOKEN_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_$]*\b")
_SQL_DOLLAR_QUOTE_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")

_LOOKUP_FIELDS = frozenset({"doi", "pmc", "pmid", "author", "title", "journal", "year", "keywords"})
# The manifest advertises the natural spellings; accept them and normalise to the canonical field the
# server expects, so the model is not trapped one character off its own tool description (SOFT-3371).
_LOOKUP_FIELD_ALIASES = {"pmcid": "pmc", "keyword": "keywords"}
_REDUCE_STRATEGIES = frozenset({"summarize", "table", "themes"})
_ASK_IMAGE_FUNCTIONS = frozenset({"describe", "extract-data"})
_FORBIDDEN_TOKEN_CHARS = ("\n", "\r", "\0")
_EXIT_RE = re.compile(r"^\[exit (?P<code>[0-9]+)\]\s*$")
_FOOTERLESS_ERROR_RE = re.compile(r"^\[error\](?:\s|$)", re.IGNORECASE)
_FAILURE_ENVELOPE_HEADER_RE = re.compile(
    r"^(?:ERR:|\[error\](?:\s|$)|command failed(?:\s|$))",
    re.IGNORECASE,
)
_ELAPSED_RE = re.compile(r"^\[(?P<elapsed>[0-9]+(?:\.[0-9]+)?(?:ms|s))(?:, saved to [sm]_[0-9a-f]+)?\]$")
_RESULT_ID_PATTERNS = (
    re.compile(r"^Found\b[^\n]*\[(?P<result_id>s_[0-9a-f]+)\]\s*$", re.MULTILINE),
    re.compile(r"^Results ID:\s*(?P<result_id>m_[0-9a-f]+)\s*$", re.IGNORECASE | re.MULTILINE),
    re.compile(
        r"^(?:→\s*)?Saved as (?P<result_id>[sm]_[0-9a-f]+)\b[^\n]*$",
        re.IGNORECASE | re.MULTILINE,
    ),
    re.compile(
        r"^\[[0-9]+(?:\.[0-9]+)?(?:ms|s), saved to (?P<result_id>[sm]_[0-9a-f]+)\]$",
        re.MULTILINE,
    ),
)
_RETRYABLE_TRANSPORT_ERRORS = (
    TimeoutError,
    ConnectionError,
    httpx.TimeoutException,
    httpx.TransportError,
    anyio.EndOfStream,
    anyio.BrokenResourceError,
)
_TIMEOUT_TRANSPORT_ERRORS = (TimeoutError, httpx.TimeoutException)
# Endpoint-level breaker: all sources share one MCP endpoint, so opening it denies every source.
# Require several CONSECUTIVE failures (any success resets the count) so one flaky source or a lone
# blip cannot black out all literature retrieval; a genuinely unresponsive endpoint still trips it.
_BREAKER_THRESHOLD = 3
_BREAKER_COOLDOWN_S = 60.0
_BREAKER_LEASE_GRACE_S = 5.0

_TransportFailureKind = Literal["timeout", "transport"]


@dataclass(frozen=True, slots=True)
class PclResult:
    ok: bool
    result_id: str | None
    output: str
    exit_code: int | None
    is_error: bool
    elapsed: str | None
    next_cursor: int | None


@dataclass(frozen=True, slots=True)
class _BreakerPermit:
    endpoint: str
    generation: int
    probe_id: int | None


@dataclass(frozen=True, slots=True)
class _BreakerDecision:
    permit: _BreakerPermit | None
    retry_after_s: float


@dataclass(slots=True)
class _EndpointBreakerState:
    generation: int = 0
    consecutive_failures: int = 0
    open_until: float | None = None
    probe_id: int | None = None
    probe_lease_until: float | None = None


class _PaperClipBreakerState:
    def __init__(self, *, clock: Callable[[], float] = monotonic) -> None:
        self._clock = clock
        self._lock = Lock()
        self._endpoints: dict[str, _EndpointBreakerState] = {}
        self._next_probe_id = 1

    def admit(self, endpoint: str, *, lease_s: float) -> _BreakerDecision:
        now = self._clock()
        with self._lock:
            state = self._endpoints.setdefault(endpoint, _EndpointBreakerState())
            if state.open_until is None:
                return _BreakerDecision(
                    permit=_BreakerPermit(endpoint=endpoint, generation=state.generation, probe_id=None),
                    retry_after_s=0.0,
                )

            if now < state.open_until:
                return _BreakerDecision(permit=None, retry_after_s=state.open_until - now)

            if state.probe_id is not None:
                if state.probe_lease_until is not None and now < state.probe_lease_until:
                    return _BreakerDecision(permit=None, retry_after_s=state.probe_lease_until - now)
                state.probe_id = None
                state.probe_lease_until = None

            probe_id = self._next_probe_id
            self._next_probe_id += 1
            state.probe_id = probe_id
            state.probe_lease_until = now + lease_s + _BREAKER_LEASE_GRACE_S
            return _BreakerDecision(
                permit=_BreakerPermit(endpoint=endpoint, generation=state.generation, probe_id=probe_id),
                retry_after_s=0.0,
            )

    def record_failure(self, permit: _BreakerPermit) -> None:
        now = self._clock()
        with self._lock:
            state = self._endpoints.get(permit.endpoint)
            if state is None or state.generation != permit.generation:
                return
            if permit.probe_id is not None and state.probe_id != permit.probe_id:
                return

            state.consecutive_failures += 1
            if state.consecutive_failures < _BREAKER_THRESHOLD:
                return
            state.generation += 1
            state.open_until = now + _BREAKER_COOLDOWN_S
            state.probe_id = None
            state.probe_lease_until = None

    def record_success(self, permit: _BreakerPermit) -> None:
        with self._lock:
            state = self._endpoints.get(permit.endpoint)
            if state is None or state.generation != permit.generation:
                return
            if permit.probe_id is not None:
                if state.probe_id != permit.probe_id:
                    return
                state.generation += 1
                state.open_until = None
                state.probe_id = None
                state.probe_lease_until = None
            state.consecutive_failures = 0

    def abandon(self, permit: _BreakerPermit) -> None:
        with self._lock:
            state = self._endpoints.get(permit.endpoint)
            if (
                state is None
                or state.generation != permit.generation
                or permit.probe_id is None
                or state.probe_id != permit.probe_id
            ):
                return
            state.probe_id = None
            state.probe_lease_until = None


_BREAKER_STATE = _PaperClipBreakerState()


def _require_length(value: str, *, name: str, minimum: int, maximum: int) -> None:
    if not minimum <= len(value) <= maximum:
        raise ValueError(f"{name} must contain {minimum}–{maximum} characters")


def _parse_int(value: str, *, name: str, minimum: int, maximum: int) -> int:
    if not value.isascii() or not value.isdigit():
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
    parsed = int(value)
    if not minimum <= parsed <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return parsed


# A file lives at /papers/<id>/<file> (e.g. content.lines) or /papers/<id>/<dir>/<file> (sections,
# figures, supplements — all flat). Split on '/', the leading '' included, that is at most 5 parts; a
# '/' inside a section title over-runs it (SOFT-3382).
_MAX_PATH_PARTS = 5


def _slash_section_guidance(path: str) -> str:
    """Actionable refusal for a section whose title contains '/'.

    PaperClip lists such files but its vsh splits every path on '/' and cannot serve them under any
    addressing — a raw '/' over-runs the flat /papers/<id>/<dir>/<file> depth, and a %2F path resolves to
    an empty stub (SOFT-3382). Point the caller at the full text, which does hold the section.
    """
    segments = path.split("/")
    paper_id = segments[2] if len(segments) > 2 else "<id>"
    # The title is everything below /papers/<id>/<dir>/ — rejoin its internal '/' (raw or %2F-encoded).
    title = "/".join(segments[4:]).replace("%2F", "/").replace("%2f", "/")
    if title.endswith(".lines"):
        title = title[: -len(".lines")]
    return (
        f"section title contains '/', which PaperClip cannot serve as a section file (server bug "
        f"SOFT-3382). Read /papers/{paper_id}/content.lines and locate the '{title}' heading (e.g. grep it)."
    )


def _validate_path(path: str) -> None:
    _require_length(path, name="path", minimum=1, maximum=1024)
    if PAPER_PATH_RE.fullmatch(path) is None:
        if not path.startswith("/papers/"):
            raise ValueError("path must be an absolute /papers/<id>/... path")
        control = next(((i, ch) for i, ch in enumerate(path) if ord(ch) < 0x20), None)
        if control is not None:
            raise ValueError(f"path contains a control character (0x{ord(control[1]):02x}) at position {control[0]}")
        raise ValueError(
            "path must be a /papers/<id>/... path with non-empty segments; a '/' inside a section title "
            "cannot be addressed — read /papers/<id>/content.lines and locate the heading instead"
        )
    if any(segment in {".", ".."} for segment in path.split("/")):
        raise ValueError("path traversal segments are not allowed")
    if len(path.split("/")) > _MAX_PATH_PARTS or "%2F" in path or "%2f" in path:
        raise ValueError(_slash_section_guidance(path))


def _validate_result_id(result_id: str, *, prefix: str | None = None) -> None:
    if RESULT_ID_RE.fullmatch(result_id) is None:
        raise ValueError("result id must match s_<hex> or m_<hex>")
    if prefix is not None and not result_id.startswith(prefix):
        raise ValueError(f"result id must start with {prefix}")


def _validate_sources(value: str, *, single: bool = False) -> None:
    sources = value.split(",")
    maximum = 1 if single else 16
    if not 1 <= len(sources) <= maximum or any(not source for source in sources):
        raise ValueError(f"sources must contain between 1 and {maximum} entries")
    if len(sources) != len(set(sources)):
        raise ValueError("sources must not contain duplicates")
    invalid = set(sources) - PAPERCLIP_SOURCES
    if invalid:
        raise ValueError(f"unsupported PaperClip source: {sorted(invalid)[0]}")


def _search_query_index(argv: Sequence[str]) -> int:
    candidates = (1, 0) if argv and argv[0] == "-e" else (0,)
    for query_index in candidates:
        options_index = query_index + 1
        if options_index + 3 < len(argv) and argv[options_index] == "-n" and argv[options_index + 2] == "-s":
            return query_index
    raise ValueError("search requires QUERY -n LIMIT -s SOURCES in that order")


def _validate_search(argv: Sequence[str]) -> None:
    position = _search_query_index(argv)
    _require_length(argv[position], name="search query", minimum=1, maximum=4096)
    position += 1
    _parse_int(argv[position + 1], name="search limit", minimum=1, maximum=1000)
    _validate_sources(argv[position + 3])
    position += 4

    optional_flags = (
        ("--since", "since"),
        ("--author", "author"),
        ("--journal", "journal"),
        ("--year", "year"),
    )
    for flag, name in optional_flags:
        if position < len(argv) and argv[position] == flag:
            if position + 1 >= len(argv):
                raise ValueError(f"{flag} requires a value")
            value = argv[position + 1]
            if name == "since":
                if SINCE_RE.fullmatch(value) is None:
                    raise ValueError("since must be an ISO date or a relative d/m/y duration")
                if "-" in value:
                    try:
                        date.fromisoformat(value)
                    except ValueError as exc:
                        raise ValueError("since must contain a valid ISO date") from exc
            elif name == "year":
                _parse_int(value, name="year", minimum=1800, maximum=2100)
            else:
                _require_length(value, name=name, minimum=1, maximum=512)
                if value.startswith("-"):
                    raise ValueError(f"{name} must not start with '-' because it is an option value")
            position += 2
    if position != len(argv):
        raise ValueError("search contains an unsupported flag or token order")


def _validate_lookup(argv: Sequence[str]) -> None:
    if len(argv) != 4 or argv[2] != "-n":
        raise ValueError("lookup requires FIELD VALUE -n LIMIT")
    if argv[0] not in _LOOKUP_FIELDS and argv[0] not in _LOOKUP_FIELD_ALIASES:
        legal = ", ".join(sorted(_LOOKUP_FIELDS))
        aliases = ", ".join(f"{alias}→{canonical}" for alias, canonical in sorted(_LOOKUP_FIELD_ALIASES.items()))
        raise ValueError(f"lookup field must be one of: {legal} (aliases: {aliases})")
    _require_length(argv[1], name="lookup value", minimum=1, maximum=2048)
    _parse_int(argv[3], name="lookup limit", minimum=1, maximum=1000)


def _validate_file_command(argv: Sequence[str]) -> None:
    if len(argv) != 1:
        raise ValueError("file command requires exactly one path")
    _validate_path(argv[0])


def _validate_sized_file_command(argv: Sequence[str]) -> None:
    if len(argv) != 3 or argv[0] != "-n":
        raise ValueError("head/tail requires -n LINES PATH")
    _parse_int(argv[1], name="lines", minimum=1, maximum=100000)
    _validate_path(argv[2])


def _grep_value_index(argv: Sequence[str]) -> int:
    for prefix in (("-i", "-E"), ("-i",), ("-E",), ()):
        if tuple(argv[: len(prefix)]) == prefix and len(argv) - len(prefix) == 2:
            return len(prefix)
    raise ValueError("grep requires optional -i then -E flags, PATTERN, and PATH")


def _validate_grep(argv: Sequence[str]) -> None:
    position = _grep_value_index(argv)
    _require_length(argv[position], name="grep pattern", minimum=1, maximum=2048)
    _validate_path(argv[position + 1])


def _validate_scan(argv: Sequence[str]) -> None:
    if not 2 <= len(argv) <= 17:
        raise ValueError("scan requires a path and between 1 and 16 patterns")
    _validate_path(argv[0])
    for pattern in argv[1:]:
        _require_length(pattern, name="scan pattern", minimum=1, maximum=1024)


def _validate_map(argv: Sequence[str]) -> None:
    if len(argv) != 3 or argv[0] != "--from":
        raise ValueError("map requires --from RESULT_ID QUESTION")
    _validate_result_id(argv[1], prefix="s_")
    _require_length(argv[2], name="map question", minimum=1, maximum=8192)


def _validate_reduce(argv: Sequence[str]) -> None:
    if len(argv) not in {3, 5} or argv[0] != "--from":
        raise ValueError("reduce requires --from MAP_ID [--strategy STRATEGY] QUESTION")
    _validate_result_id(argv[1], prefix="m_")
    question_index = 2
    if len(argv) == 5:
        if argv[2] != "--strategy" or argv[3] not in _REDUCE_STRATEGIES:
            raise ValueError("reduce strategy must be summarize, table, or themes")
        question_index = 4
    _require_length(argv[question_index], name="reduce question", minimum=1, maximum=8192)


def _validate_results(argv: Sequence[str]) -> None:
    if any(token.startswith("-") for token in argv):
        raise ValueError("results options are not allowed")
    if len(argv) != 1:
        raise ValueError("results requires exactly one result id")
    _validate_result_id(argv[0])


def _sql_executable_text(query: str) -> str:
    """Mask SQL strings, quoted identifiers, and comments before keyword checks."""
    masked = list(query)
    length = len(query)
    position = 0

    def mask(start: int, end: int) -> None:
        masked[start:end] = " " * (end - start)

    while position < length:
        if query.startswith("--", position):
            end = query.find("\n", position + 2)
            end = length if end == -1 else end
            mask(position, end)
            position = end
            continue

        if query.startswith("/*", position):
            depth = 1
            end = position + 2
            while end < length and depth:
                if query.startswith("/*", end):
                    depth += 1
                    end += 2
                elif query.startswith("*/", end):
                    depth -= 1
                    end += 2
                else:
                    end += 1
            mask(position, end)
            position = end
            continue

        if query[position] == "$":
            delimiter_match = _SQL_DOLLAR_QUOTE_RE.match(query, position)
            if delimiter_match is not None:
                delimiter = delimiter_match.group(0)
                end = query.find(delimiter, delimiter_match.end())
                end = length if end == -1 else end + len(delimiter)
                mask(position, end)
                position = end
                continue

        if query[position] == "'":
            escape_string = (
                position > 0
                and query[position - 1] in {"e", "E"}
                and (position == 1 or not (query[position - 2].isalnum() or query[position - 2] == "_"))
            )
            end = position + 1
            while end < length:
                if escape_string and query[end] == "\\":
                    end = min(end + 2, length)
                elif query[end] == "'":
                    if end + 1 < length and query[end + 1] == "'":
                        end += 2
                    else:
                        end += 1
                        break
                else:
                    end += 1
            mask(position, end)
            position = end
            continue

        if query[position] == '"':
            end = position + 1
            while end < length:
                if query[end] == '"':
                    if end + 1 < length and query[end + 1] == '"':
                        end += 2
                    else:
                        end += 1
                        break
                else:
                    end += 1
            mask(position, end)
            position = end
            continue

        position += 1

    return "".join(masked)


def _is_row_lock_update(tokens: Sequence[str], position: int) -> bool:
    return position >= 1 and tokens[position - 1] == "FOR"


def _sql_write_keyword(query: str) -> str | None:
    tokens = [match.group(0).upper() for match in _SQL_TOKEN_RE.finditer(_sql_executable_text(query))]
    for position, token in enumerate(tokens):
        if token not in _SQL_WRITE_KEYWORDS:
            continue
        previous = tokens[position - 1] if position else None
        following = tokens[position + 1] if position + 1 < len(tokens) else None
        if token == "UPDATE" and _is_row_lock_update(tokens, position):
            continue
        if token == "MERGE" and following != "INTO":
            continue
        if token == "INTO" and previous in {"INSERT", "MERGE"}:
            continue
        return token
    return None


def _validate_sql(argv: Sequence[str]) -> None:
    if len(argv) not in {1, 3}:
        raise ValueError("sql requires QUERY [--source SOURCE]")
    query = argv[0]
    _require_length(query, name="SQL query", minimum=1, maximum=20000)
    if SQL_PREFIX_RE.match(query) is None:
        raise ValueError("SQL query must start with SELECT or WITH")
    if ";" in query:
        raise ValueError("SQL query must contain no semicolon after normalization")
    write_keyword = _sql_write_keyword(query)
    if write_keyword is not None:
        raise ValueError(f"SQL query contains write keyword {write_keyword!r}")
    if len(argv) == 3:
        if argv[1] != "--source":
            raise ValueError("sql source must use --source SOURCE")
        if argv[2] not in PAPERCLIP_SQL_SOURCES:
            raise ValueError(f"unsupported PaperClip SQL source: {argv[2]}")


def _validate_ask_image(argv: Sequence[str]) -> None:
    if not 1 <= len(argv) <= 4:
        raise ValueError("ask-image requires PATH [--fn FN] [QUESTION]")
    _validate_path(argv[0])
    position = 1
    if position < len(argv) and argv[position] == "--fn":
        if position + 1 >= len(argv) or argv[position + 1] not in _ASK_IMAGE_FUNCTIONS:
            raise ValueError("ask-image fn must be describe or extract-data")
        position += 2
    if position < len(argv):
        _require_length(argv[position], name="image question", minimum=1, maximum=4096)
        position += 1
    if position != len(argv):
        raise ValueError("ask-image contains an unsupported flag or token order")


def _validate_grammar(verb: str, argv: Sequence[str]) -> None:
    validators = {
        "search": _validate_search,
        "lookup": _validate_lookup,
        "cat": _validate_file_command,
        "head": _validate_sized_file_command,
        "tail": _validate_sized_file_command,
        "ls": _validate_file_command,
        "grep": _validate_grep,
        "scan": _validate_scan,
        "sql": _validate_sql,
        "map": _validate_map,
        "reduce": _validate_reduce,
        "results": _validate_results,
        "ask-image": _validate_ask_image,
    }
    validators[verb](argv)


def _server_argv(verb: str, argv: tuple[str, ...]) -> tuple[str, ...]:
    """Put free positional values after ``--`` so they cannot become options."""
    if verb == "search":
        query_index = _search_query_index(argv)
        exact = argv[:query_index]
        query = argv[query_index]
        options = argv[query_index + 1 :]
        return (*exact, *options, "--", query)
    if verb == "lookup":
        field, value, _limit_flag, limit = argv
        field = _LOOKUP_FIELD_ALIASES.get(field, field)  # normalise pmcid→pmc, keyword→keywords (SOFT-3371)
        return ("-n", limit, "--", field, value)
    if verb in {"cat", "ls"}:
        return ("--", argv[0])
    if verb in {"head", "tail"}:
        return (*argv[:2], "--", argv[2])
    if verb == "grep":
        first_value = _grep_value_index(argv)
        return (*argv[:first_value], "--", *argv[first_value:])
    if verb == "scan":
        return ("--", *argv)
    if verb == "map":
        return (*argv[:2], "--", argv[2])
    if verb == "reduce":
        return (*argv[:-1], "--", argv[-1])
    if verb == "sql":
        return (*argv[1:], "--", argv[0])
    if verb == "ask-image":
        path = argv[0]
        if len(argv) >= 3 and argv[1] == "--fn":
            return (*argv[1:3], "--", path, *argv[3:])
        return ("--", path, *argv[1:])
    if verb == "results":
        return ("--", argv[0])
    return argv


def render_command(verb: str, argv: Sequence[str]) -> str:
    """Validate a read-only verb plus argv tokens and render the generic MCP command."""
    if not isinstance(verb, str):
        raise TypeError("PaperClip verb must be a string")
    if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence):
        raise TypeError("PaperClip argv must be a sequence of string tokens")
    stable_argv = tuple(argv)
    if any(not isinstance(token, str) for token in stable_argv):
        raise TypeError("PaperClip argv must contain only strings")
    tokens = [verb, *stable_argv]
    for token in tokens:
        if any(character in token for character in _FORBIDDEN_TOKEN_CHARS):
            raise ValueError("PaperClip tokens must not contain newline, carriage return, or NUL control characters")
    if verb not in READ_ONLY_VERBS:
        raise ValueError(f"PaperClip verb {verb!r} is outside the frozen read-only allowlist")
    _validate_grammar(verb, stable_argv)
    tokens = [verb, *_server_argv(verb, stable_argv)]
    rendered = shlex.join(tokens)
    if shlex.split(rendered) != tokens:
        raise AssertionError("PaperClip command did not round-trip to the exact argv tokens")
    return rendered


def _extract_result_id(output: str) -> str | None:
    for pattern in _RESULT_ID_PATTERNS:
        match = pattern.search(output)
        if match is not None:
            result_id = match.group("result_id")
            if RESULT_ID_RE.fullmatch(result_id) is not None:
                return result_id
    return None


def _trailing_exit_code(nonempty_lines: Sequence[str]) -> int | None:
    position = len(nonempty_lines) - 1
    if position >= 0 and _ELAPSED_RE.fullmatch(nonempty_lines[position]) is not None:
        position -= 1
    if position >= 0 and nonempty_lines[position].startswith("Try:"):
        position -= 1
    if position >= 0:
        match = _EXIT_RE.fullmatch(nonempty_lines[position])
        if match is not None:
            return int(match.group("code"))

    if nonempty_lines and _FAILURE_ENVELOPE_HEADER_RE.match(nonempty_lines[0]) is not None:
        envelope_codes = [
            int(match.group("code")) for line in nonempty_lines[1:] if (match := _EXIT_RE.fullmatch(line)) is not None
        ]
        if len(envelope_codes) == 1:
            return envelope_codes[0]
    return None


def _is_footerless_error_envelope(nonempty_lines: Sequence[str]) -> bool:
    return bool(nonempty_lines and _FOOTERLESS_ERROR_RE.match(nonempty_lines[0]))


def classify(mcp_result: CallToolResult) -> PclResult:
    """Classify the one generic MCP result without rewriting its text output."""
    output = "\n".join(block.text for block in mcp_result.content if isinstance(block, TextContent))
    nonempty_lines = [line for line in output.splitlines() if line.strip()]

    footer_code = _trailing_exit_code(nonempty_lines)
    footerless_error = _is_footerless_error_envelope(nonempty_lines)
    is_error = bool(mcp_result.isError)
    ok = not (is_error or footerless_error or (footer_code is not None and footer_code != 0))
    exit_code = footer_code if footer_code is not None else (0 if ok else None)

    elapsed = None
    if nonempty_lines:
        elapsed_match = _ELAPSED_RE.fullmatch(nonempty_lines[-1])
        if elapsed_match is not None:
            elapsed = elapsed_match.group("elapsed")

    next_cursor = None
    structured = mcp_result.structuredContent
    if isinstance(structured, dict):
        candidate = structured.get("next_cursor")
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            next_cursor = candidate

    return PclResult(
        ok=ok,
        result_id=_extract_result_id(output),
        output=output,
        exit_code=exit_code,
        is_error=is_error,
        elapsed=elapsed,
        next_cursor=next_cursor,
    )


def _to_payload(result: PclResult) -> dict[str, Any]:
    first_nonempty_line = next((line.strip() for line in result.output.splitlines() if line.strip()), None)
    return {
        "ok": result.ok,
        "error": None if result.ok else (first_nonempty_line or "PaperClip command failed."),
        "result_id": result.result_id,
        "exit_code": result.exit_code,
        "is_error": not result.ok,
        "elapsed": result.elapsed,
        "next_cursor": result.next_cursor,
        "output": result.output,
        "raw_output": result.output,
    }


def _open_transport(api_key: str, timeout_s: float) -> Any:
    return streamablehttp_client(
        PAPERCLIP_MCP_URL,
        headers={"X-API-Key": api_key},
        timeout=timeout_s,
        sse_read_timeout=timeout_s,
    )


async def _execute_attempt(verb: str, argv: Sequence[str], api_key: str, timeout_s: float) -> CallToolResult:
    rendered = render_command(verb, argv)
    async with _open_transport(api_key, timeout_s) as (read_stream, write_stream, _get_session_id):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            return await session.call_tool("paperclip", {"command": rendered})


def _exception_leaves(exc: BaseException) -> Iterator[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        for nested in exc.exceptions:
            yield from _exception_leaves(nested)
        return
    yield exc


def _classify_transport_exception(exc: BaseException) -> _TransportFailureKind | None:
    leaves = tuple(_exception_leaves(exc))
    if not leaves or any(not isinstance(leaf, _RETRYABLE_TRANSPORT_ERRORS) for leaf in leaves):
        return None
    if any(isinstance(leaf, _TIMEOUT_TRANSPORT_ERRORS) for leaf in leaves):
        return "timeout"
    return "transport"


async def _execute_with_deadline(
    verb: str,
    argv: Sequence[str],
    api_key: str,
    total_timeout_s: float,
) -> tuple[CallToolResult | None, Exception | None, _TransportFailureKind | None]:
    try:
        with anyio.fail_after(total_timeout_s) as deadline_scope:
            for attempt in range(2):
                remaining_s = max(0.0, deadline_scope.deadline - anyio.current_time())
                try:
                    return await _execute_attempt(verb, argv, api_key, float(remaining_s)), None, None
                except Exception as exc:
                    kind = _classify_transport_exception(exc)
                    if kind is None:
                        raise
                    if kind == "timeout" or attempt == 1:
                        return None, exc, kind
    except Exception as exc:
        kind = _classify_transport_exception(exc)
        if kind is None:
            raise
        return None, exc, kind
    raise AssertionError("unreachable PaperClip retry state")


def _format_transport_error(
    kind: _TransportFailureKind,
    *,
    verb: str,
    elapsed_s: float,
    endpoint: str,
) -> str:
    if kind == "timeout":
        return f"paperclip_timeout: PaperClip {verb} timed out after {elapsed_s:.3f}s at {endpoint}"
    return f"paperclip_transport_error: PaperClip {verb} transport failed after {elapsed_s:.3f}s at {endpoint}"


_TIMEOUT_GUIDANCE = (
    "The index is slow, not empty — narrow the query/pattern or use a cheaper surface "
    "(grep/section read); do not report this as absence of literature or fall back to metadata silently."
)
_CIRCUIT_OPEN_GUIDANCE = (
    "PaperClip is temporarily unavailable (the endpoint is degraded), not empty — wait for the cooldown "
    "and retry rather than rewriting the query; do not report this as absence of literature or fall back "
    "to metadata silently."
)
_TRANSPORT_ERROR_GUIDANCE = (
    "The connection to PaperClip failed (a transport error, not an empty index) — retry; if it persists "
    "the endpoint may be unreachable. Do not report this as absence of literature or fall back to metadata "
    "silently."
)


def _failure_payload(error_line: str, *, elapsed_s: float, guidance: str) -> dict[str, Any]:
    # `guidance` is required, not defaulted: each failure mode must state its own advice so a new
    # caller cannot silently inherit the wrong one (the circuit-open/timeout mix-up this fix removes).
    return _to_payload(
        PclResult(
            ok=False,
            result_id=None,
            output=f"{error_line}\n{guidance}",
            exit_code=None,
            is_error=True,
            elapsed=f"{elapsed_s:.3f}s",
            next_cursor=None,
        )
    )


def _transport_failure_payload(
    exc: Exception,
    kind: _TransportFailureKind,
    *,
    verb: str,
    elapsed_s: float,
) -> dict[str, Any]:
    error_line = _format_transport_error(kind, verb=verb, elapsed_s=elapsed_s, endpoint=PAPERCLIP_MCP_URL)
    guidance = _TIMEOUT_GUIDANCE if kind == "timeout" else _TRANSPORT_ERROR_GUIDANCE
    return _failure_payload(error_line, elapsed_s=elapsed_s, guidance=guidance)


def _circuit_open_payload(*, elapsed_s: float, retry_after_s: float) -> dict[str, Any]:
    error_line = (
        f"paperclip_circuit_open: PaperClip endpoint {PAPERCLIP_MCP_URL} circuit is open; retry in {retry_after_s:.3f}s"
    )
    return _failure_payload(error_line, elapsed_s=elapsed_s, guidance=_CIRCUIT_OPEN_GUIDANCE)


def execute_paperclip(
    verb: str,
    argv: Sequence[str],
    *,
    config: ScigentConfig | None = None,
) -> dict[str, Any]:
    """Validate and execute one read-only PaperClip argv request."""
    render_command(verb, argv)
    cfg = config or ScigentConfig.from_env()
    api_key = resolve_paperclip_key(config=cfg)
    stable_argv = tuple(argv)
    started = monotonic()
    decision = _BREAKER_STATE.admit(PAPERCLIP_MCP_URL, lease_s=float(cfg.paperclip_timeout_s))
    if decision.permit is None:
        return _circuit_open_payload(elapsed_s=monotonic() - started, retry_after_s=decision.retry_after_s)

    permit = decision.permit
    recorded = False
    try:
        mcp_result, exc, kind = anyio.run(
            _execute_with_deadline,
            verb,
            stable_argv,
            api_key,
            float(cfg.paperclip_timeout_s),
        )
        if exc is not None and kind is not None:
            _BREAKER_STATE.record_failure(permit)
            recorded = True
            elapsed_s = monotonic() - started
            return _transport_failure_payload(exc, kind, verb=verb, elapsed_s=elapsed_s)

        if mcp_result is None:
            raise AssertionError("PaperClip execution returned neither a result nor a recognized failure")
        _BREAKER_STATE.record_success(permit)
        recorded = True
        return _to_payload(classify(mcp_result))
    finally:
        if not recorded:
            _BREAKER_STATE.abandon(permit)

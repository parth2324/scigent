"""Shared record types for scigent-loc (Track L), pinned in BN0.

Every other ``bench.scigent_loc`` module codes against these: task generators emit :class:`Task`,
``arms.py`` emits :class:`ArmSpec`, the runner emits :class:`RunRecord`, and the CLI's
``--json-schema`` file comes from :func:`answer_json_schema`. Records round-trip losslessly through
``model_dump(mode="json")`` / ``model_validate`` and through the JSONL helpers below; sets are
serialized sorted so files are byte-stable.

Design: docs/plans/code_dev/05_benchmark.md sections 3.2 (tasks), 3.4 (arms), 3.5 (answer
contract), 3.7 (run records). Owner decision Q19: no Graphify arm, so there is no arm ``B``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator, model_validator

from bench.common import jsonl

SCHEMA_VERSION = 1

TaskKind = Literal["mined", "mutation", "structural"]
AnswerKind = Literal["ranked", "set"]
ArmName = Literal["A", "C", "S", "Cx"]
RunStatus = Literal["ok", "timeout", "format_fail", "invalid", "contaminated", "max_turns"]

#: Question types named in the plan (3.2). ``Task.qtype`` is validated against this set so a
#: generator typo cannot silently create a new stratum.
KNOWN_QTYPES = frozenset(
    {"issue", "def", "callers", "callees", "importers", "revdeps2", "env_readers", "subclasses", "path"}
)

#: Maximum answer length per answer kind (3.5): 10 ranked locations, 30 for set questions.
MAX_ITEMS: dict[str, int] = {"ranked": 10, "set": 30}

#: Built-in tools denied in every arm (3.4). Arms differ only in their MCP servers.
ALWAYS_DISALLOWED = ("Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch", "Task", "Agent", "TodoWrite")

_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
_RUN_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _check_rel_path(path: str) -> str:
    """Gold and answer paths are repo-relative POSIX: no drive, no leading ``/``, no ``..``."""
    if not path or "\\" in path or path.startswith("/") or _DRIVE_RE.match(path):
        raise ValueError(f"not a repo-relative POSIX path: {path!r}")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"path has an empty, '.' or '..' component: {path!r}")
    return path


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Gold(_Model):
    """Gold locations. ``symbols`` are ``"pkg/mod.py::Class.method"``; each symbol's file is in ``files``."""

    files: frozenset[str] = frozenset()
    symbols: frozenset[str] = frozenset()

    @field_validator("files")
    @classmethod
    def _files_relative(cls, value: frozenset[str]) -> frozenset[str]:
        for path in value:
            _check_rel_path(path)
        return value

    @field_validator("symbols")
    @classmethod
    def _symbols_shape(cls, value: frozenset[str]) -> frozenset[str]:
        for symbol in value:
            path, sep, qualname = symbol.partition("::")
            if not sep or not qualname or "::" in qualname:
                raise ValueError(f"gold symbol must be 'path::qualname': {symbol!r}")
            _check_rel_path(path)
        return value

    @model_validator(mode="after")
    def _symbol_files_listed(self) -> Gold:
        missing = sorted({s.partition("::")[0] for s in self.symbols} - self.files)
        if missing:
            raise ValueError(f"gold symbols reference files not in gold.files: {missing}")
        return self

    @field_serializer("files", "symbols")
    def _sorted(self, value: frozenset[str]) -> list[str]:
        return sorted(value)

    @property
    def is_empty(self) -> bool:
        return not self.files and not self.symbols

    def covers(self, other: Gold) -> bool:
        """True if every file and symbol of ``other`` is also gold here."""
        return other.files <= self.files and other.symbols <= self.symbols


class Task(_Model):
    """One frozen localisation question (3.2)."""

    task_id: str
    kind: TaskKind
    qtype: str
    hops: int = Field(ge=0, le=3)
    repo_sha: str
    prompt: str = Field(min_length=1)
    answer_kind: AnswerKind
    max_items: int = Field(default=0, ge=0)
    gold: Gold
    gold_broad: Gold | None = None
    cluster: str = Field(min_length=1)
    difficulty_tags: tuple[str, ...] = ()

    @field_validator("repo_sha")
    @classmethod
    def _sha(cls, value: str) -> str:
        if not _SHA_RE.match(value):
            raise ValueError(f"repo_sha must be lowercase hex (7-64 chars): {value!r}")
        return value

    @field_validator("qtype")
    @classmethod
    def _qtype(cls, value: str) -> str:
        if value not in KNOWN_QTYPES:
            raise ValueError(f"unknown qtype {value!r}; known: {sorted(KNOWN_QTYPES)}")
        return value

    @model_validator(mode="before")
    @classmethod
    def _default_max_items(cls, data: Any) -> Any:
        if isinstance(data, dict) and not data.get("max_items") and data.get("answer_kind") in MAX_ITEMS:
            data = {**data, "max_items": MAX_ITEMS[data["answer_kind"]]}
        return data

    @model_validator(mode="after")
    def _consistent(self) -> Task:
        if not self.task_id.startswith(f"{self.kind}-") or not _NAME_RE.match(self.task_id):
            raise ValueError(f"task_id must be '{self.kind}-...' and path-safe: {self.task_id!r}")
        if not 1 <= self.max_items <= MAX_ITEMS[self.answer_kind]:
            raise ValueError(f"max_items {self.max_items} outside 1..{MAX_ITEMS[self.answer_kind]}")
        if self.gold.is_empty:
            raise ValueError("gold is empty (generators drop such tasks)")
        if self.gold_broad is not None:
            if self.kind != "mined":
                raise ValueError("gold_broad is only defined for mined tasks")
            if not self.gold_broad.covers(self.gold):
                raise ValueError("gold_broad must include every curated gold item")
        return self


class Location(_Model):
    """One answer item; the order of ``Answer.locations`` is the ranking."""

    path: str
    symbol: str | None
    confidence: float = Field(ge=0.0, le=1.0)


class Answer(_Model):
    """The agent's structured output (the ``result`` frame's ``structured_output``)."""

    locations: tuple[Location, ...]
    complete: bool


def answer_json_schema(answer_kind: AnswerKind, max_items: int | None = None) -> dict[str, Any]:
    """The ``--json-schema`` document for one answer kind (3.5), exactly the plan's shape."""
    limit = MAX_ITEMS[answer_kind] if max_items is None else max_items
    if not 1 <= limit <= MAX_ITEMS[answer_kind]:
        raise ValueError(f"max_items {limit} outside 1..{MAX_ITEMS[answer_kind]}")
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "locations": {
                "type": "array",
                "maxItems": limit,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "path": {"type": "string"},
                        "symbol": {"type": ["string", "null"]},
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    },
                    "required": ["path", "symbol", "confidence"],
                },
            },
            "complete": {"type": "boolean"},
        },
        "required": ["locations", "complete"],
    }


def write_answer_schema(path: Path, answer_kind: AnswerKind, max_items: int | None = None) -> Path:
    """Write the answer schema as LF-terminated JSON (the file passed to ``--json-schema``)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(answer_json_schema(answer_kind, max_items), indent=2, sort_keys=True) + "\n"
    path.write_bytes(text.encode("utf-8"))
    return path


def parse_answer(structured_output: Any, task: Task) -> Answer:
    """Validate ``structured_output`` against the task's contract; raises ``ValueError`` on failure.

    The runner scores a failure as an empty answer with status ``format_fail``.
    """
    answer = Answer.model_validate(structured_output)
    if len(answer.locations) > task.max_items:
        raise ValueError(f"{len(answer.locations)} locations exceed max_items={task.max_items}")
    return answer


class ArmSpec(_Model):
    """One arm's CLI tool surface (3.4). Everything else is identical across arms."""

    arm: ArmName
    tools: tuple[str, ...]
    allowed: tuple[str, ...]
    disallowed: tuple[str, ...]
    mcp_servers: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _invariants(self) -> ArmSpec:
        denied = set(ALWAYS_DISALLOWED)
        leaked = sorted(denied & (set(self.tools) | set(self.allowed)))
        if leaked:
            raise ValueError(f"arm {self.arm} enables always-disallowed tools: {leaked}")
        missing = sorted(denied - set(self.disallowed))
        if missing:
            raise ValueError(f"arm {self.arm} does not disallow: {missing}")
        for name in self.mcp_servers:
            if not _NAME_RE.match(name):
                raise ValueError(f"MCP server name not CLI-safe: {name!r}")
        if self.arm == "A" and self.mcp_servers:
            raise ValueError("arm A has no MCP servers")
        if self.arm != "A" and not self.mcp_servers:
            raise ValueError(f"arm {self.arm} needs its MCP server")
        if self.arm == "Cx" and {"Grep", "Glob"} & set(self.tools):
            raise ValueError("arm Cx removes Grep and Glob")
        return self

    def mcp_config(self) -> dict[str, Any]:
        """The ``--mcp-config`` document (``{"mcpServers": {...}}``)."""
        return {"mcpServers": {name: dict(cfg) for name, cfg in self.mcp_servers.items()}}


class TokenUsage(_Model):
    """The four token classes from the ``result`` frame (3.7)."""

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cache_read_input_tokens: int = Field(default=0, ge=0)
    cache_creation_input_tokens: int = Field(default=0, ge=0)

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens + self.cache_read_input_tokens + self.cache_creation_input_tokens


class UsageSample(_Model):
    """Plan-window utilisation (0..1) observed in one run's ``rate_limit_event``; feeds the usage guard."""

    five_hour: float | None = Field(default=None, ge=0.0)
    seven_day: float | None = Field(default=None, ge=0.0)
    five_hour_resets_at: float | None = None
    seven_day_resets_at: float | None = None


class RunRecord(_Model):
    """One scored run: a line of ``runs.jsonl`` (3.6, 3.7). Usage-limit aborts are never recorded."""

    schema_version: int = SCHEMA_VERSION
    run_id: str
    bench_version: str
    task_id: str
    arm: ArmName
    rep: int = Field(ge=0)
    model: str = Field(min_length=1)
    effort: str = Field(min_length=1)
    status: RunStatus
    started_at: str
    wall_ms: float = Field(ge=0.0)
    cli_version: str | None = None
    answer: Answer | None = None
    accuracy: dict[str, float] = Field(default_factory=dict)
    tool_calls: dict[str, int] = Field(default_factory=dict)
    tool_errors: int = Field(default=0, ge=0)
    files_read: tuple[str, ...] = ()
    result_bytes: int = Field(default=0, ge=0)
    first_gold_touch_step: int | None = Field(default=None, ge=0)
    tokens: TokenUsage = TokenUsage()
    num_turns: int = Field(default=0, ge=0)
    duration_ms: float | None = Field(default=None, ge=0.0)
    duration_api_ms: float | None = Field(default=None, ge=0.0)
    model_usage: dict[str, dict[str, Any]] = Field(default_factory=dict)
    api_equiv_usd: float | None = Field(default=None, ge=0.0)  # proxy, labelled "not billed" in reports
    usage: UsageSample | None = None
    init_fingerprint: str | None = None
    contaminated: bool = False
    error: str | None = None

    @field_validator("run_id")
    @classmethod
    def _run_id(cls, value: str) -> str:
        if not _RUN_ID_RE.match(value):
            raise ValueError(f"run_id must be 16 lowercase hex chars: {value!r}")
        return value

    @model_validator(mode="after")
    def _status_consistent(self) -> RunRecord:
        if self.status == "contaminated" and not self.contaminated:
            raise ValueError("status 'contaminated' requires contaminated=True")
        if self.status == "ok" and self.answer is None:
            raise ValueError("status 'ok' requires a parsed answer")
        return self


def bench_version_for(tasks: Sequence[Task], generator_versions: Mapping[str, str], repo_sha: str) -> str:
    """Hash of (tasks incl. gold, generator versions, repo SHA): 16 hex chars, order-independent in tasks."""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "repo_sha": repo_sha,
        "generators": dict(sorted(generator_versions.items())),
        "tasks": sorted((t.model_dump(mode="json") for t in tasks), key=lambda d: d["task_id"]),
    }
    return hashlib.sha256(jsonl.dumps(payload).encode("utf-8")).hexdigest()[:16]


def dump_records(path: Path, records: Iterable[BaseModel]) -> None:
    """Write records atomically as JSONL (tasks, schedules)."""
    jsonl.write_atomic(path, (r.model_dump(mode="json") for r in records))


def append_run(path: Path, record: RunRecord) -> None:
    """Append one run durably (fsync) to ``runs.jsonl``."""
    jsonl.append(path, record.model_dump(mode="json"))


def load_tasks(path: Path) -> list[Task]:
    return [Task.model_validate(obj) for obj in jsonl.read(path, tolerate_torn_tail=False)]


def load_runs(path: Path) -> list[RunRecord]:
    """Read ``runs.jsonl``; a torn final line (crash mid-append) is ignored."""
    return [RunRecord.model_validate(obj) for obj in jsonl.read(path)]

"""bench.scigent_loc.schema: round trips and invariants of the pinned record types."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from bench.common import jsonl
from bench.scigent_loc import schema
from bench.scigent_loc.schema import (
    ALWAYS_DISALLOWED,
    Answer,
    ArmSpec,
    Gold,
    Location,
    RunRecord,
    TokenUsage,
    UsageSample,
)

BUILTINS = ("Read", "Grep", "Glob", "Bash")


def _arm(arm: str = "A", **kw) -> ArmSpec:
    fields = {
        "arm": arm,
        "tools": BUILTINS,
        "allowed": BUILTINS,
        "disallowed": ALWAYS_DISALLOWED,
        "mcp_servers": {} if arm == "A" else {"scigent_graph": {"command": "python", "args": ["-m", "x"]}},
    }
    fields.update(kw)
    return ArmSpec(**fields)


def _run(**kw) -> RunRecord:
    fields = {
        "run_id": "0123456789abcdef",
        "bench_version": "fedcba9876543210",
        "task_id": "structural-0123abcd-1",
        "arm": "C",
        "rep": 0,
        "model": "sonnet",
        "effort": "medium",
        "status": "ok",
        "started_at": "2026-12-24T10:00:00.000Z",
        "wall_ms": 1234.5,
        "cli_version": "2.1.354",
        "answer": Answer(
            locations=(
                Location(path="pkg/a.py", symbol="A.go", confidence=0.9),
                Location(path="pkg/b.py", symbol=None, confidence=0.2),
            ),
            complete=True,
        ),
        "accuracy": {"recall": 0.5, "f1": 0.6},
        "tool_calls": {"Grep": 2, "mcp__scigent_graph__code_open": 1},
        "files_read": ("pkg/a.py",),
        "result_bytes": 4096,
        "first_gold_touch_step": 1,
        "tokens": TokenUsage(
            input_tokens=10, output_tokens=20, cache_read_input_tokens=300, cache_creation_input_tokens=40
        ),
        "num_turns": 3,
        "duration_ms": 1000.0,
        "model_usage": {"claude-sonnet": {"inputTokens": 10}},
        "usage": UsageSample(five_hour=0.31, seven_day=0.12, five_hour_resets_at=1.8e9),
        "init_fingerprint": "ab" * 32,
    }
    fields.update(kw)
    return RunRecord(**fields)


def _json_round_trip(model):
    text = json.dumps(model.model_dump(mode="json"))
    again = type(model).model_validate(json.loads(text))
    assert again == model
    assert json.dumps(again.model_dump(mode="json")) == text  # byte-stable re-serialization
    return again


# -- round trips -------------------------------------------------------------------------------


def test_task_round_trip(make_task) -> None:
    task = make_task()
    assert task.max_items == 30  # defaulted from answer_kind=set
    dumped = task.model_dump(mode="json")
    assert dumped["gold"]["files"] == ["pkg/a.py", "pkg/b.py"]  # sets serialize sorted
    _json_round_trip(task)


def test_mined_task_with_broad_gold_round_trip(make_task) -> None:
    gold = Gold(files={"pkg/a.py"}, symbols={"pkg/a.py::f"})
    broad = Gold(files={"pkg/a.py", "tests/test_a.py"}, symbols={"pkg/a.py::f"})
    task = make_task(
        task_id="mined-deadbeef-0",
        kind="mined",
        qtype="issue",
        hops=0,
        answer_kind="ranked",
        gold=gold,
        gold_broad=broad,
    )
    assert task.max_items == 10
    _json_round_trip(task)


def test_arm_and_run_round_trip() -> None:
    for arm in ("A", "C", "S"):
        _json_round_trip(_arm(arm))
    _json_round_trip(_arm("Cx", tools=("Read", "Bash"), allowed=("Read", "Bash")))
    rec = _json_round_trip(_run())
    assert rec.tokens.total == 370


def test_minimal_failure_run_round_trip() -> None:
    rec = _run(status="format_fail", answer=None, accuracy={}, usage=None, tokens=TokenUsage())
    _json_round_trip(rec)


def test_jsonl_files_round_trip(tmp_path: Path, make_task) -> None:
    tasks = [
        make_task(),
        make_task(task_id="structural-0123abcd-2", qtype="def", hops=0, answer_kind="ranked", max_items=5),
    ]
    tf = tmp_path / "tasks.jsonl"
    schema.dump_records(tf, tasks)
    assert schema.load_tasks(tf) == tasks

    rf = tmp_path / "runs.jsonl"
    runs = [_run(), _run(run_id="1" * 16, status="timeout", answer=None)]
    for r in runs:
        schema.append_run(rf, r)
    with open(rf, "ab") as fh:
        fh.write(b'{"run_id": "torn')  # crash mid-append
    assert schema.load_runs(rf) == runs


# -- answer contract ---------------------------------------------------------------------------


def test_answer_schema_matches_plan_shape() -> None:
    ranked = schema.answer_json_schema("ranked")
    assert ranked["properties"]["locations"]["maxItems"] == 10
    assert schema.answer_json_schema("set")["properties"]["locations"]["maxItems"] == 30
    assert schema.answer_json_schema("ranked", 3)["properties"]["locations"]["maxItems"] == 3
    item = ranked["properties"]["locations"]["items"]
    assert item["required"] == ["path", "symbol", "confidence"]
    assert ranked["additionalProperties"] is False and item["additionalProperties"] is False
    assert ranked["required"] == ["locations", "complete"]
    with pytest.raises(ValueError):
        schema.answer_json_schema("ranked", 11)


def test_answer_model_agrees_with_json_schema() -> None:
    jsonschema = pytest.importorskip("jsonschema")
    doc = schema.answer_json_schema("ranked", 2)
    good = {"locations": [{"path": "a.py", "symbol": None, "confidence": 0.5}], "complete": False}
    jsonschema.validate(good, doc)
    Answer.model_validate(good)
    for bad in (
        {"locations": [{"path": "a.py", "symbol": None}], "complete": False},  # missing confidence
        {"locations": [{"path": "a.py", "symbol": None, "confidence": 2}], "complete": False},
        {"locations": [], "complete": False, "extra": 1},
        {"locations": [{"path": "a.py", "symbol": None, "confidence": 0.1, "x": 1}], "complete": True},
    ):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(bad, doc)
        with pytest.raises(ValidationError):
            Answer.model_validate(bad)


def test_write_answer_schema_lf(tmp_path: Path) -> None:
    out = schema.write_answer_schema(tmp_path / "s" / "ranked.json", "ranked")
    raw = out.read_bytes()
    assert b"\r\n" not in raw and raw.endswith(b"\n")
    assert json.loads(raw) == schema.answer_json_schema("ranked")


def test_parse_answer_enforces_task_max_items(make_task) -> None:
    task = make_task(answer_kind="ranked", qtype="def", hops=0, max_items=1)
    loc = {"path": "a.py", "symbol": None, "confidence": 0.1}
    assert schema.parse_answer({"locations": [loc], "complete": True}, task).complete
    with pytest.raises(ValueError):
        schema.parse_answer({"locations": [loc, loc], "complete": True}, task)
    with pytest.raises(ValueError):
        schema.parse_answer(None, task)


# -- invariants --------------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/abs.py", "C:/x.py", "a\\b.py", "../up.py", "a//b.py", "./a.py", ""])
def test_gold_paths_must_be_repo_relative_posix(path: str) -> None:
    with pytest.raises(ValidationError):
        Gold(files={path})


def test_gold_symbol_shape_and_file_listed() -> None:
    with pytest.raises(ValidationError):
        Gold(files={"a.py"}, symbols={"a.py:f"})
    with pytest.raises(ValidationError):
        Gold(files={"a.py"}, symbols={"b.py::f"})  # symbol's file not in files
    assert Gold(files={"a.py"}, symbols={"a.py::C.m"}).covers(Gold(files={"a.py"}))


@pytest.mark.parametrize(
    "overrides",
    [
        {"task_id": "mutation-0123abcd-1"},  # id prefix must match kind
        {"task_id": "structural-x/../y"},
        {"qtype": "callerz"},
        {"hops": 4},
        {"repo_sha": "XYZ"},
        {"prompt": ""},
        {"max_items": 31},
        {"answer_kind": "ranked", "max_items": 11},
        {"gold": Gold()},
        {"gold_broad": Gold(files={"pkg/a.py", "pkg/b.py"})},  # broad gold is mined-only
        {"unknown_field": 1},
    ],
)
def test_task_invariants(make_task, overrides: dict) -> None:
    with pytest.raises(ValidationError):
        make_task(**overrides)


def test_broad_gold_must_cover_curated(make_task) -> None:
    with pytest.raises(ValidationError):
        make_task(
            task_id="mined-deadbeef-0",
            kind="mined",
            qtype="issue",
            gold=Gold(files={"pkg/a.py"}),
            gold_broad=Gold(files={"tests/t.py"}),
        )


def test_records_are_frozen(make_task) -> None:
    task = make_task()
    with pytest.raises(ValidationError):
        task.prompt = "changed"


@pytest.mark.parametrize(
    "kw",
    [
        {"arm": "B"},  # Q19: no Graphify arm
        {"tools": BUILTINS + ("Write",)},
        {"allowed": BUILTINS + ("WebFetch",)},
        {"disallowed": ("Write",)},
        {"mcp_servers": {"g": {}}},  # arm A has no MCP
        {"arm": "C", "mcp_servers": {}},
        {"arm": "C", "mcp_servers": {"bad name": {}}},
        {"arm": "Cx", "mcp_servers": {"g": {}}},  # Cx keeps Grep/Glob -> refused
    ],
)
def test_arm_invariants(kw: dict) -> None:
    with pytest.raises(ValidationError):
        _arm(**kw)


def test_arm_mcp_config() -> None:
    assert _arm("A").mcp_config() == {"mcpServers": {}}
    assert list(_arm("S").mcp_config()["mcpServers"]) == ["scigent_graph"]


@pytest.mark.parametrize(
    "kw",
    [
        {"run_id": "XYZ"},
        {"run_id": "0" * 17},
        {"status": "aborted"},  # usage-limit aborts are never recorded
        {"status": "contaminated"},  # needs contaminated=True
        {"answer": None},  # status ok without an answer
        {"rep": -1},
        {"tokens": {"input_tokens": -1}},
    ],
)
def test_run_invariants(kw: dict) -> None:
    with pytest.raises(ValidationError):
        _run(**kw)


def test_bench_version_stable_and_sensitive(make_task) -> None:
    t1 = make_task()
    t2 = make_task(task_id="structural-0123abcd-2", qtype="def", hops=0, answer_kind="ranked")
    gens = {"structural": "1", "gold_static": "1"}
    v = schema.bench_version_for([t1, t2], gens, "abc1234")
    assert len(v) == 16 and v == schema.bench_version_for([t2, t1], dict(reversed(gens.items())), "abc1234")
    assert v != schema.bench_version_for([t1, t2], gens, "abc1235")
    assert v != schema.bench_version_for([t1, t2], {**gens, "structural": "2"}, "abc1234")
    t1b = make_task(gold=Gold(files={"pkg/a.py"}))
    assert v != schema.bench_version_for([t1b, t2], gens, "abc1234")
    jsonl.dumps({"v": v})  # usable as a path component and a JSON value

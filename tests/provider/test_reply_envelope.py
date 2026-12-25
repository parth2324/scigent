"""Ledger v2: the reply-envelope schema has one authored home and a never-raising validator."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scigent.model import reply_envelope as re_mod
from scigent.model.reply_envelope import (
    REPLY_KINDS,
    SCHEMA_PATH,
    ReplyEnvelope,
    output_format,
    parse_envelope,
    reply_schema,
)

REPO = Path(__file__).resolve().parents[2]


def test_schema_key_order_and_enum() -> None:
    raw = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert list(raw["properties"]) == ["kind", "msg", "info"]
    assert raw["required"] == ["kind", "msg", "info"]
    assert raw["additionalProperties"] is False
    assert tuple(raw["properties"]["kind"]["enum"]) == REPLY_KINDS
    assert REPLY_KINDS == ("criteria", "result", "sub_result", "update", "issue", "question")


def test_reply_schema_is_a_deep_copy() -> None:
    a = reply_schema()
    a["properties"]["kind"]["enum"].append("bogus")
    assert "bogus" not in reply_schema()["properties"]["kind"]["enum"]
    assert list(reply_schema()["properties"]) == ["kind", "msg", "info"]


def test_output_format_wraps_the_schema() -> None:
    assert output_format() == {"type": "json_schema", "schema": reply_schema()}
    custom = {"type": "object"}
    assert output_format(custom) == {"type": "json_schema", "schema": custom}


def test_descriptions_have_one_authored_home() -> None:
    """No other source file restates any schema description (CLAUDE.md single-home rule)."""
    raw = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    needles = [prop["description"][:60] for prop in raw["properties"].values()]
    offenders: list[str] = []
    for root in ("scigent", "tests"):
        for path in (REPO / root).rglob("*"):
            if path.suffix not in {".py", ".md", ".json", ".yaml", ".yml", ".txt"} or not path.is_file():
                continue
            if path.resolve() == SCHEMA_PATH.resolve() or "__pycache__" in path.parts:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            offenders += [f"{path}: {n!r}" for n in needles if n in text]
    assert offenders == []


@pytest.mark.parametrize(
    ("obj", "expected"),
    [
        ({"kind": "result", "msg": "done", "info": []}, ReplyEnvelope("result", "done", ())),
        (
            {"kind": "criteria", "msg": "m", "info": ["  a ", "", "b", "   "]},
            ReplyEnvelope("criteria", "m", ("a", "b")),
        ),
        ('{"kind": "question", "msg": "why?", "info": []}', ReplyEnvelope("question", "why?", ())),
        (b'{"kind": "update", "msg": "", "info": []}', ReplyEnvelope("update", "", ())),
        ({"kind": "issue", "msg": "x"}, ReplyEnvelope("issue", "x", ())),
        ({"kind": "sub_result", "msg": "  keep  ", "info": None}, ReplyEnvelope("sub_result", "  keep  ", ())),
    ],
)
def test_parse_envelope_accepts(obj: object, expected: ReplyEnvelope) -> None:
    assert parse_envelope(obj) == expected


@pytest.mark.parametrize(
    "obj",
    [
        None,
        42,
        [],
        "not json",
        "[1, 2]",
        {"kind": "bogus", "msg": "m", "info": []},
        {"kind": 1, "msg": "m", "info": []},
        {"msg": "m", "info": []},
        {"kind": "result", "info": []},
        {"kind": "result", "msg": 3, "info": []},
        {"kind": "result", "msg": "m", "info": "a.py"},
        {"kind": "result", "msg": "m", "info": ["a", 2]},
        {"kind": "result", "msg": "m", "info": {"a": 1}},
    ],
)
def test_parse_envelope_rejects(obj: object) -> None:
    assert parse_envelope(obj) is None


def test_parse_envelope_never_raises_on_hostile_objects() -> None:
    class Boom(dict):
        def get(self, *a: object, **k: object) -> object:
            raise RuntimeError("boom")

    assert parse_envelope(Boom()) is None


def test_as_dict_is_in_schema_order() -> None:
    env = ReplyEnvelope("result", "m", ("a.py",))
    d = env.as_dict()
    assert list(d) == ["kind", "msg", "info"] and d["info"] == ["a.py"]
    assert parse_envelope(d) == env


def test_module_reads_the_bundled_asset() -> None:
    assert SCHEMA_PATH.name == "reply_envelope.schema.json"
    assert SCHEMA_PATH.parent.name == "prompts"
    assert re_mod._load_schema() is re_mod._load_schema()  # cached

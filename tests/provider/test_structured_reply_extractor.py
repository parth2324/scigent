"""Ledger v2: the incremental scanner that streams the envelope's ``msg`` out of partial JSON."""

from __future__ import annotations

import json

import pytest

from scigent.model.providers.structured_reply import STRUCTURED_OUTPUT_TOOL, MsgFieldExtractor


def _run(chunks: list[str]) -> tuple[str, MsgFieldExtractor]:
    ex = MsgFieldExtractor()
    out = "".join(ex.feed(c) for c in chunks)
    assert out == ex.emitted
    return out, ex


def test_tool_name_constant() -> None:
    assert STRUCTURED_OUTPUT_TOOL == "StructuredOutput"


REFERENCE_MSG = 'Line 1\nSaid "hi" \\ path/to \t caf\u00e9 \U0001f600 end'
REFERENCE = json.dumps(
    {"kind": "result", "info": ["a{b]", 'q"uo}te', ["nested", {"msg": "NOT ME"}]], "msg": REFERENCE_MSG},
    ensure_ascii=True,
)


def test_whole_document_in_one_chunk() -> None:
    out, ex = _run([REFERENCE])
    assert out == REFERENCE_MSG and ex.started and ex.done


@pytest.mark.parametrize("split", range(len(REFERENCE) + 1))
def test_every_split_point_reproduces_msg(split: int) -> None:
    out, ex = _run([REFERENCE[:split], REFERENCE[split:]])
    assert out == REFERENCE_MSG and ex.done


def test_one_char_at_a_time() -> None:
    out, ex = _run(list(REFERENCE))
    assert out == REFERENCE_MSG and ex.done


def test_three_way_splits_through_escapes() -> None:
    doc = '{"kind":"result","msg":"a\\u00e9\\ud83d\\ude00\\n\\"z","info":[]}'
    expected = 'a\u00e9\U0001f600\n"z'
    for i in range(len(doc)):
        for j in range(i, len(doc)):
            out, _ = _run([doc[:i], doc[i:j], doc[j:]])
            assert out == expected, (i, j)


@pytest.mark.parametrize(
    ("escaped", "decoded"),
    [
        ("\\n", "\n"),
        ('\\"', '"'),
        ("\\\\", "\\"),
        ("\\/", "/"),
        ("\\t", "\t"),
        ("\\b\\f\\r", "\b\f\r"),
        ("\\u00e9", "\u00e9"),
        ("\\u00E9", "\u00e9"),
        ("\\ud83d\\ude00", "\U0001f600"),
    ],
)
def test_escapes(escaped: str, decoded: str) -> None:
    out, ex = _run([f'{{"msg":"x{escaped}y"}}'])
    assert out == f"x{decoded}y" and ex.done


def test_streams_before_close() -> None:
    ex = MsgFieldExtractor()
    assert ex.feed('{"kind":"update","msg":"Hel') == "Hel"
    assert ex.started and not ex.done
    assert ex.feed("lo wor") == "lo wor"
    assert ex.feed('ld","info":[]}') == "ld"
    assert ex.done
    assert ex.feed('more "junk"') == ""


def test_backslash_at_chunk_end_stays_pending() -> None:
    ex = MsgFieldExtractor()
    assert ex.feed('{"msg":"a\\') == "a"
    assert ex.feed('"b"}') == '"b'
    assert ex.done


def test_surrogate_pair_split_mid_escape() -> None:
    ex = MsgFieldExtractor()
    out = ex.feed('{"msg":"\\ud8')
    out += ex.feed("3d\\u")
    assert out == ""  # the high surrogate is held for its low half
    out += ex.feed("de0")
    out += ex.feed('0!"}')
    assert out == "\U0001f600!"


@pytest.mark.parametrize(
    ("escaped", "decoded"),
    [
        ("\\ud83d", "\ufffd"),  # lone high surrogate before the closing quote
        ("\\ud83dX", "\ufffdX"),  # high surrogate followed by a plain char
        ("\\ude00", "\ufffd"),  # lone low surrogate
        ("\\ud83d\\n", "\ufffd\n"),  # high surrogate followed by a simple escape
        ("\\ud83d\\u0041", "\ufffdA"),  # high surrogate followed by a non-low \\u
        ("\\ud83d\\ud83d\\ude00", "\ufffd\U0001f600"),  # two highs, then a low
        ("\\u12G4", "\ufffdG4"),  # invalid hex
        ("\\q", "\ufffd"),  # unknown simple escape
    ],
)
def test_malformed_escapes_decode_to_replacement(escaped: str, decoded: str) -> None:
    out, ex = _run([f'{{"msg":"{escaped}"}}'])
    assert out == decoded and ex.done


def test_msg_after_info_with_brackets_and_quotes() -> None:
    doc = '{"kind":"result","info":["x]}", "y\\"{[", ["z"]],"msg":"ok"}'
    out, ex = _run([doc])
    assert out == "ok" and ex.done


def test_nested_msg_keys_are_ignored() -> None:
    doc = '{"info":[{"msg":"no"}],"other":{"msg":"nope","deep":{"msg":"never"}},"msg":"yes"}'
    out, _ = _run([doc])
    assert out == "yes"


def test_msg_as_a_value_is_not_a_key() -> None:
    doc = '{"kind":"msg","info":["msg"],"msg":"real"}'
    out, _ = _run([doc])
    assert out == "real"


def test_escaped_key_spelling_matches() -> None:
    out, _ = _run(['{"m\\u0073g":"decoded key"}'])
    assert out == "decoded key"


@pytest.mark.parametrize(
    "doc",
    [
        '{"msg": 42, "info": []}',
        '{"msg": null}',
        '{"msg": ["a"]}',
        '{"msg": {"msg": "inner"}}',
        '{"msgx":"no"}',
    ],
)
def test_non_string_msg_produces_nothing(doc: str) -> None:
    out, ex = _run([doc])
    assert out == "" and not ex.started


def test_literals_before_msg_are_skipped() -> None:
    out, _ = _run(['{"a": true, "b": -1.5e3 , "c": null,"msg":"after"}'])
    assert out == "after"


def test_truncated_input_keeps_partial_output() -> None:
    out, ex = _run(['{"kind":"result","msg":"partial te'])
    assert out == "partial te" and ex.started and not ex.done


@pytest.mark.parametrize(
    "doc",
    ["", "garbage", "[1,2]", '{"msg"', '{"msg" "x"}', '{,"msg":"x"}', "}}}{{{", '{"a":]"msg":"x"}', "\x00\uffff"],
)
def test_malformed_input_never_raises(doc: str) -> None:
    ex = MsgFieldExtractor()
    for ch in doc:
        ex.feed(ch)
    ex.feed(doc)
    assert not ex.done or ex.emitted == ""


def test_leading_whitespace_and_spacing() -> None:
    out, _ = _run(['  \n{ "kind" : "result" ,\n "msg" :\t "spaced" }'])
    assert out == "spaced"


def test_feed_empty_chunk() -> None:
    ex = MsgFieldExtractor()
    assert ex.feed("") == ""
    assert not ex.started

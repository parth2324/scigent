"""Live extraction of the reply ``msg`` from a streamed ``StructuredOutput`` call.

The Claude Code CLI implements ``--json-schema`` for the main agent loop as a
forced tool call named ``StructuredOutput`` whose ``input`` is the reply
envelope. With partial messages on, its input arrives as ``input_json_delta``
chunks of raw JSON text. :class:`MsgFieldExtractor` scans that text
incrementally and returns the decoded characters of the top-level ``"msg"``
string value as soon as they arrive, so the reply can stream to the UI.

The scanner is character-driven and keeps all of its state across chunks:
escapes, ``\\uXXXX`` escapes and surrogate pairs may be split anywhere.
Malformed input never raises; the extractor just stops producing output.
"""

from __future__ import annotations

import re

__all__ = ["STRUCTURED_OUTPUT_TOOL", "MsgFieldExtractor"]

# The CLI's tool name for schema-constrained output: provider-owned vocabulary.
STRUCTURED_OUTPUT_TOOL = "StructuredOutput"

_REPLACEMENT = "\ufffd"
_SIMPLE_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}
_HEX = frozenset("0123456789abcdefABCDEF")
_WS = frozenset(" \t\r\n")
_SPECIAL = re.compile(r'["\\]')


class _StringDecoder:
    """Decode the body of one JSON string, one character at a time.

    ``feed(ch)`` returns ``(decoded, closed)``. The opening quote is consumed by
    the caller; the closing quote sets ``closed``.
    """

    __slots__ = ("_esc", "_hex", "_high", "_in_u")

    def __init__(self) -> None:
        self._esc = False  # just saw a backslash
        self._in_u = False  # collecting \\u hex digits
        self._hex = ""
        self._high: int | None = None  # pending high surrogate

    @property
    def idle(self) -> bool:
        """True when no escape or surrogate is pending (plain chars may be bulk-copied)."""
        return not self._esc and not self._in_u and self._high is None

    def _flush_high(self) -> str:
        if self._high is None:
            return ""
        self._high = None
        return _REPLACEMENT

    def _codepoint(self, cp: int) -> str:
        if 0xD800 <= cp <= 0xDBFF:
            out = self._flush_high()
            self._high = cp
            return out
        if 0xDC00 <= cp <= 0xDFFF:
            if self._high is None:
                return _REPLACEMENT
            high = self._high
            self._high = None
            return chr(0x10000 + ((high - 0xD800) << 10) + (cp - 0xDC00))
        return self._flush_high() + chr(cp)

    def feed(self, ch: str) -> tuple[str, bool]:
        if self._in_u:
            if ch in _HEX:
                self._hex += ch
                if len(self._hex) < 4:
                    return "", False
                cp = int(self._hex, 16)
                self._in_u = False
                self._hex = ""
                return self._codepoint(cp), False
            # Invalid hex digit: the escape decodes to U+FFFD, then the char is
            # processed normally.
            self._in_u = False
            self._hex = ""
            out = self._flush_high() + _REPLACEMENT
            more, closed = self.feed(ch)
            return out + more, closed
        if self._esc:
            self._esc = False
            if ch == "u":
                self._in_u = True
                self._hex = ""
                return "", False
            out = self._flush_high()
            return out + _SIMPLE_ESCAPES.get(ch, _REPLACEMENT), False
        if ch == "\\":
            self._esc = True
            return "", False
        out = self._flush_high()
        if ch == '"':
            return out, True
        return out + ch, False


# Scanner states.
_START = 0  # before the top-level "{"
_OBJ_KEY = 1  # depth 1: expecting a key or "}"
_KEY = 2  # decoding a key string
_OBJ_COLON = 3  # expecting ":"
_OBJ_VALUE = 4  # expecting a value
_SKIP_STR = 5  # skipping a top-level string value
_NESTED = 6  # skipping a nested object/array value
_LITERAL = 7  # skipping a number / true / false / null
_OBJ_AFTER = 8  # after a value: expecting "," or "}"
_MSG = 9  # decoding the msg value
_STOPPED = 10  # done, end of object, or malformed: ignore everything


class MsgFieldExtractor:
    """Incremental scanner over the JSON text of one StructuredOutput tool input."""

    __slots__ = (
        "_decoder",
        "_done",
        "_emitted",
        "_key",
        "_nested_esc",
        "_nested_in_str",
        "_stack",
        "_started",
        "_state",
    )

    def __init__(self) -> None:
        self._state = _START
        self._stack: list[str] = []
        self._decoder = _StringDecoder()
        self._key: list[str] = []
        self._nested_in_str = False
        self._nested_esc = False
        self._started = False
        self._done = False
        self._emitted: list[str] = []

    @property
    def started(self) -> bool:
        """True once the opening quote of the top-level ``msg`` value was seen."""
        return self._started

    @property
    def done(self) -> bool:
        """True once the closing quote of the ``msg`` value was seen."""
        return self._done

    @property
    def emitted(self) -> str:
        """Everything decoded from ``msg`` so far."""
        return "".join(self._emitted)

    def feed(self, chunk: str) -> str:
        """Consume ``chunk``; return the newly decoded characters of ``msg``."""
        if not chunk or self._state == _STOPPED:
            return ""
        try:
            out = self._scan(chunk)
        except Exception:  # noqa: BLE001 - never raise on malformed input
            self._state = _STOPPED
            return ""
        if out:
            self._emitted.append(out)
        return out

    def _scan(self, chunk: str) -> str:
        out: list[str] = []
        i = 0
        n = len(chunk)
        while i < n:
            state = self._state
            if state == _STOPPED:
                break
            if state == _MSG and self._decoder.idle:
                # Fast path: bulk-copy plain characters up to the next quote or backslash.
                m = _SPECIAL.search(chunk, i)
                j = m.start() if m else n
                if j > i:
                    out.append(chunk[i:j])
                    i = j
                    continue
            ch = chunk[i]
            i += 1
            if state == _MSG:
                text, closed = self._decoder.feed(ch)
                if text:
                    out.append(text)
                if closed:
                    self._done = True
                    self._state = _STOPPED
            elif state == _START:
                if ch == "{":
                    self._stack.append("{")
                    self._state = _OBJ_KEY
                elif ch not in _WS:
                    self._state = _STOPPED
            elif state == _OBJ_KEY:
                if ch == '"':
                    self._decoder = _StringDecoder()
                    self._key = []
                    self._state = _KEY
                elif ch == "}":
                    self._state = _STOPPED
                elif ch not in _WS:
                    self._state = _STOPPED
            elif state == _KEY:
                text, closed = self._decoder.feed(ch)
                if text:
                    self._key.append(text)
                if closed:
                    self._state = _OBJ_COLON
            elif state == _OBJ_COLON:
                if ch == ":":
                    self._state = _OBJ_VALUE
                elif ch not in _WS:
                    self._state = _STOPPED
            elif state == _OBJ_VALUE:
                if ch in _WS:
                    continue
                if ch == '"':
                    if "".join(self._key) == "msg":
                        self._decoder = _StringDecoder()
                        self._started = True
                        self._state = _MSG
                    else:
                        self._nested_esc = False
                        self._state = _SKIP_STR
                elif ch in "{[":
                    self._stack.append(ch)
                    self._nested_in_str = False
                    self._nested_esc = False
                    self._state = _NESTED
                elif ch in ",}]:":
                    self._state = _STOPPED
                else:
                    self._state = _LITERAL
            elif state == _SKIP_STR:
                if self._nested_esc:
                    self._nested_esc = False
                elif ch == "\\":
                    self._nested_esc = True
                elif ch == '"':
                    self._state = _OBJ_AFTER
            elif state == _NESTED:
                self._scan_nested(ch)
            elif state == _LITERAL:
                if ch == ",":
                    self._state = _OBJ_KEY
                elif ch == "}":
                    self._state = _STOPPED
                elif ch in _WS:
                    self._state = _OBJ_AFTER
                elif ch in '{["':
                    self._state = _STOPPED
            elif state == _OBJ_AFTER:
                if ch == ",":
                    self._state = _OBJ_KEY
                elif ch == "}" or ch not in _WS:
                    self._state = _STOPPED
        return "".join(out)

    def _scan_nested(self, ch: str) -> None:
        if self._nested_in_str:
            if self._nested_esc:
                self._nested_esc = False
            elif ch == "\\":
                self._nested_esc = True
            elif ch == '"':
                self._nested_in_str = False
            return
        if ch == '"':
            self._nested_in_str = True
        elif ch in "{[":
            self._stack.append(ch)
        elif ch in "}]":
            opener = "{" if ch == "}" else "["
            if not self._stack or self._stack[-1] != opener:
                self._state = _STOPPED
                return
            self._stack.pop()
            if len(self._stack) == 1:
                self._state = _OBJ_AFTER

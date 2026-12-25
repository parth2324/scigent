"""A threaded, scriptable mock of the Anthropic Messages API for hermetic tests.

Tests NEVER make real model calls. Point a client (the Claude Code CLI via ``sdk_env``, or the
``anthropic`` SDK) at ``MockMessagesAPI.base_url`` and script its replies with responders.

Served endpoints:

* ``POST /v1/messages`` -- streaming SSE when the body has ``"stream": true``, else a JSON message.
* ``POST /v1/messages/count_tokens`` -- ``{"input_tokens": N}``.
* any other ``POST`` -- ``{}``; any ``GET`` -- 404.

Every request is appended to ``MockMessagesAPI.log`` as a :class:`MockRequest` (full JSON body,
headers, timing, and the responder ``label`` that answered it).

Responders are tried in registration order; the first whose filters all match answers. Filters:

* ``system`` -- substring of the flattened system prompt (use a marker such as ``"HOSTMARK"``);
* ``text`` -- substring of the newest message's text blocks (the latest user turn);
* ``tool_result`` -- ``True``/``False``: the newest message does / does not carry a tool_result;
* ``match`` -- arbitrary ``Callable[[MockRequest], bool]``.

``reply`` is a :class:`Reply` or a ``Callable[[MockRequest], Reply]``. ``times=N`` retires the
responder after N uses. Unmatched requests get ``default_reply`` (a short ``"MOCK_OK"`` text).
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

__all__ = [
    "MockMessagesAPI",
    "MockRequest",
    "Reply",
    "Responder",
    "agent_calls",
    "error",
    "text",
    "tool_use",
]


# --------------------------------------------------------------------------------------------
# Replies
# --------------------------------------------------------------------------------------------


@dataclass
class Reply:
    """One assistant message the mock will emit.

    ``blocks`` holds ``{"type": "text", "text": ...}`` and
    ``{"type": "tool_use", "name": ..., "input": {...}}`` dicts (ids are filled in per request).
    A text block is streamed as ``chunks`` deltas with ``delay`` seconds after each, so a slow
    stream is ``text("x", chunks=30, delay=0.2)``. ``status`` != 200 sends an API error instead.
    """

    blocks: list[dict[str, Any]] = field(default_factory=list)
    stop_reason: str | None = None
    chunks: int = 1
    delay: float = 0.0
    status: int = 200
    error_type: str = "api_error"
    error_message: str = "mock error"
    usage: dict[str, int] | None = None

    def resolved_stop_reason(self) -> str:
        if self.stop_reason:
            return self.stop_reason
        return "tool_use" if any(b["type"] == "tool_use" for b in self.blocks) else "end_turn"


def text(body: str = "MOCK_OK", *, chunks: int = 1, delay: float = 0.0) -> Reply:
    """A plain text reply; ``chunks``/``delay`` make it a slow stream."""
    return Reply(blocks=[{"type": "text", "text": body}], chunks=chunks, delay=delay)


def tool_use(*calls: tuple[str, dict[str, Any]], preamble: str | None = None) -> Reply:
    """One assistant message carrying one or more (parallel) ``tool_use`` blocks."""
    blocks: list[dict[str, Any]] = [{"type": "text", "text": preamble}] if preamble else []
    blocks += [{"type": "tool_use", "name": name, "input": dict(inp)} for name, inp in calls]
    return Reply(blocks=blocks)


def agent_calls(
    prompts: Iterable[str],
    *,
    subagent_type: str | None = None,
    run_in_background: bool | None = None,
    tool_name: str = "Agent",
) -> Reply:
    """Parallel ``Agent`` tool calls, one per prompt (the CLI's subagent fan-out)."""
    calls = []
    for k, prompt in enumerate(prompts):
        inp: dict[str, Any] = {"description": f"task {k}", "prompt": prompt}
        if subagent_type is not None:
            inp["subagent_type"] = subagent_type
        if run_in_background is not None:
            inp["run_in_background"] = run_in_background
        calls.append((tool_name, inp))
    return tool_use(*calls)


def error(status: int = 500, error_type: str = "api_error", message: str = "mock error") -> Reply:
    """An HTTP error response in the Messages API error envelope (e.g. 529 overloaded_error)."""
    return Reply(status=status, error_type=error_type, error_message=message)


# --------------------------------------------------------------------------------------------
# Requests
# --------------------------------------------------------------------------------------------


def _blocks(message: dict[str, Any]) -> list[dict[str, Any]]:
    content = message.get("content", "")
    return content if isinstance(content, list) else [{"type": "text", "text": content}]


@dataclass
class MockRequest:
    """One request the mock received. ``label`` names the responder that answered it."""

    index: int
    path: str
    headers: dict[str, str]
    body: dict[str, Any]
    t0: float
    t1: float | None = None
    label: str | None = None

    @property
    def is_messages(self) -> bool:
        return self.path.split("?")[0].rstrip("/") == "/v1/messages"

    @property
    def is_count_tokens(self) -> bool:
        return "count_tokens" in self.path

    @property
    def stream(self) -> bool:
        return bool(self.body.get("stream"))

    @property
    def system_text(self) -> str:
        system = self.body.get("system", "")
        if isinstance(system, str):
            return system
        return "\n".join(b.get("text", "") for b in system if isinstance(b, dict))

    @property
    def messages(self) -> list[dict[str, Any]]:
        return list(self.body.get("messages") or [])

    @property
    def turn_messages(self) -> list[dict[str, Any]]:
        """The conversation without ``role: "system"`` entries. CLI 2.1.337 appends system-role
        reminders (``<total_tokens>``, the environment block) after tool results and user prompts,
        so the newest *turn* message is the newest non-system one."""
        return [m for m in self.messages if m.get("role") != "system"]

    @property
    def last_blocks(self) -> list[dict[str, Any]]:
        """Blocks of the newest non-system message (system-role reminders are skipped)."""
        msgs = self.turn_messages
        return _blocks(msgs[-1]) if msgs else []

    @property
    def last_text(self) -> str:
        """Text of the newest non-system message's text blocks (the latest user turn)."""
        return "\n".join(b.get("text", "") for b in self.last_blocks if b.get("type") == "text")

    @property
    def tool_results(self) -> list[dict[str, Any]]:
        """``tool_result`` blocks in the newest non-system message."""
        return [b for b in self.last_blocks if b.get("type") == "tool_result"]

    @property
    def has_tool_result(self) -> bool:
        return bool(self.tool_results)

    @property
    def all_text(self) -> str:
        """Every text block across the whole conversation, joined (for history assertions)."""
        out = []
        for m in self.messages:
            for b in _blocks(m):
                if b.get("type") == "text":
                    out.append(b.get("text", ""))
        return "\n".join(out)

    @property
    def tool_names(self) -> list[str]:
        return [t.get("name", "") for t in self.body.get("tools") or []]


def tool_result_text(block: dict[str, Any]) -> str:
    """Flatten a tool_result block's content to a string."""
    content = block.get("content", "")
    if isinstance(content, str):
        return content
    return "\n".join(c.get("text", "") for c in content if isinstance(c, dict))


# --------------------------------------------------------------------------------------------
# Responders + server
# --------------------------------------------------------------------------------------------


@dataclass
class Responder:
    reply: Reply | Callable[[MockRequest], Reply]
    system: str | None = None
    text: str | None = None
    tool_result: bool | None = None
    match: Callable[[MockRequest], bool] | None = None
    times: int | None = None
    label: str | None = None
    used: int = 0

    def matches(self, req: MockRequest) -> bool:
        if self.times is not None and self.used >= self.times:
            return False
        if self.system is not None and self.system not in req.system_text:
            return False
        if self.text is not None and self.text not in req.last_text:
            return False
        if self.tool_result is not None and self.tool_result != req.has_tool_result:
            return False
        return self.match is None or bool(self.match(req))

    def build(self, req: MockRequest) -> Reply:
        return self.reply(req) if callable(self.reply) else self.reply


class MockMessagesAPI:
    """Threaded mock server. Use as a context manager, or ``start()``/``stop()``."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self._host, self._port = host, port
        self._lock = threading.Lock()
        self._responders: list[Responder] = []
        self._counter = 0
        self._ids = 0
        self.log: list[MockRequest] = []
        self.default_reply: Reply = text("MOCK_OK")
        self.count_tokens_value = 100
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- lifecycle -----------------------------------------------------------------------------

    def start(self) -> MockMessagesAPI:
        handler = _make_handler(self)
        self._server = ThreadingHTTPServer((self._host, self._port), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="mock-messages-api", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(5)
            self._thread = None

    def __enter__(self) -> MockMessagesAPI:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    @property
    def port(self) -> int:
        assert self._server is not None, "mock not started"
        return self._server.server_address[1]

    @property
    def base_url(self) -> str:
        return f"http://{self._host}:{self.port}"

    # -- scripting -----------------------------------------------------------------------------

    def on(
        self,
        reply: Reply | Callable[[MockRequest], Reply],
        *,
        system: str | None = None,
        text: str | None = None,
        tool_result: bool | None = None,
        match: Callable[[MockRequest], bool] | None = None,
        times: int | None = None,
        label: str | None = None,
    ) -> Responder:
        """Register a responder (appended; earlier registrations win)."""
        r = Responder(reply, system, text, tool_result, match, times, label)
        with self._lock:
            self._responders.append(r)
        return r

    def set_responders(self, responders: Iterable[Responder]) -> None:
        with self._lock:
            self._responders = list(responders)

    def clear_responders(self) -> None:
        self.set_responders([])

    # -- inspection ----------------------------------------------------------------------------

    def requests(self, *, label: str | None = None, messages_only: bool = True) -> list[MockRequest]:
        with self._lock:
            reqs = list(self.log)
        if messages_only:
            reqs = [r for r in reqs if r.is_messages]
        if label is not None:
            reqs = [r for r in reqs if r.label == label]
        return reqs

    def wait_for(self, predicate: Callable[[list[MockRequest]], bool], timeout: float = 30.0) -> list[MockRequest]:
        """Poll the log until ``predicate(log)`` is truthy; raise TimeoutError otherwise."""
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                snapshot = list(self.log)
            if predicate(snapshot):
                return snapshot
            if time.monotonic() > deadline:
                raise TimeoutError(f"mock: condition not met after {timeout}s ({len(snapshot)} requests)")
            time.sleep(0.05)

    # -- internals -----------------------------------------------------------------------------

    def _record(self, path: str, headers: dict[str, str], body: dict[str, Any]) -> MockRequest:
        with self._lock:
            self._counter += 1
            req = MockRequest(self._counter, path, headers, body, time.time())
            self.log.append(req)
        return req

    def _choose(self, req: MockRequest) -> Reply:
        with self._lock:
            for r in self._responders:
                if r.matches(req):
                    r.used += 1
                    req.label = r.label or f"responder{self._responders.index(r)}"
                    chosen: Responder | None = r
                    break
            else:
                chosen = None
                req.label = "default"
        return chosen.build(req) if chosen is not None else self.default_reply

    def _next_id(self, prefix: str) -> str:
        with self._lock:
            self._ids += 1
            return f"{prefix}_mock{self._ids:06d}"


def _make_handler(api: MockMessagesAPI) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        # HTTP/1.0: each response closes the connection, so SSE needs no content-length/chunking.
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:  # noqa: N802
            self.send_response(404)
            self.end_headers()

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:  # noqa: N802
            raw = self.rfile.read(int(self.headers.get("content-length") or 0))
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                body = {"_raw": raw.decode("utf-8", "replace")}
            req = api._record(self.path, {k.lower(): v for k, v in self.headers.items()}, body)
            try:
                if req.is_count_tokens:
                    req.label = "count_tokens"
                    self._json(200, {"input_tokens": api.count_tokens_value})
                elif not req.is_messages:
                    req.label = "other"
                    self._json(200, {})
                else:
                    self._messages(req, api._choose(req))
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass  # client went away mid-stream (e.g. an interrupt) -- not a mock failure
            finally:
                req.t1 = time.time()

        def _messages(self, req: MockRequest, reply: Reply) -> None:
            if reply.status != 200:
                self._json(
                    reply.status,
                    {"type": "error", "error": {"type": reply.error_type, "message": reply.error_message}},
                )
                return
            msg_id = api._next_id("msg")
            model = req.body.get("model", "claude-mock")
            blocks = []
            for b in reply.blocks:
                if b["type"] == "tool_use":
                    blocks.append({"type": "tool_use", "id": api._next_id("toolu"), "name": b["name"], "input": b["input"]})
                else:
                    blocks.append(dict(b))
            usage = {"input_tokens": 50, "output_tokens": 10, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
            usage.update(reply.usage or {})
            stop = reply.resolved_stop_reason()
            if not req.stream:
                self._json(
                    200,
                    {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "model": model,
                        "content": blocks,
                        "stop_reason": stop,
                        "stop_sequence": None,
                        "usage": usage,
                    },
                )
                return
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("cache-control", "no-cache")
            self.end_headers()

            def ev(kind: str, data: dict[str, Any]) -> None:
                data = {"type": kind, **data}
                self.wfile.write(f"event: {kind}\ndata: {json.dumps(data)}\n\n".encode())
                self.wfile.flush()

            start_usage = dict(usage, output_tokens=1)
            ev(
                "message_start",
                {
                    "message": {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "model": model,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": start_usage,
                    }
                },
            )
            for i, b in enumerate(blocks):
                if b["type"] == "tool_use":
                    ev("content_block_start", {"index": i, "content_block": {**b, "input": {}}})
                    ev(
                        "content_block_delta",
                        {"index": i, "delta": {"type": "input_json_delta", "partial_json": json.dumps(b["input"])}},
                    )
                else:
                    ev("content_block_start", {"index": i, "content_block": {"type": "text", "text": ""}})
                    for piece in _split(b.get("text", ""), max(1, reply.chunks)):
                        ev("content_block_delta", {"index": i, "delta": {"type": "text_delta", "text": piece}})
                        if reply.delay:
                            time.sleep(reply.delay)
                ev("content_block_stop", {"index": i})
            ev(
                "message_delta",
                {"delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": usage["output_tokens"]}},
            )
            ev("message_stop", {})

    return Handler


def _split(s: str, n: int) -> list[str]:
    """Split ``s`` into ``n`` non-empty-ish pieces (a short string repeats empty tails as "")."""
    if n <= 1:
        return [s]
    size = max(1, -(-len(s) // n))
    pieces = [s[i : i + size] for i in range(0, len(s), size)] or [""]
    return pieces + [""] * (n - len(pieces))

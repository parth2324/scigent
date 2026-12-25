"""S1 adapter + the ``mcp_server`` ``dispatch_resolver`` seam (flags-off byte identity, fail closed)."""

from __future__ import annotations

import contextvars
import importlib.metadata
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.bio_tools import dispatch_binding as db
from scigent.bio_tools import mcp_server as ms
from scigent.bio_tools.dispatch_binding import DispatchContext, current_tool_use_id
from scigent.delegation import fanout_gate as fg
from scigent.kernel.session_context import get_active_session_id

MARK: contextvars.ContextVar[str] = contextvars.ContextVar("dispatch_binding_test_mark", default="")
SCIGENT = Path(__file__).resolve().parents[2] / "scigent"


# -- the mcp 1.x adapter (structural) ---------------------------------------------------------------


def test_adapter_is_pinned_to_the_installed_mcp_major() -> None:
    """S1: ``request_ctx`` is mcp 1.x lowlevel API; a major bump must revisit the adapter."""
    major = int(importlib.metadata.version("mcp").split(".")[0])
    assert major == db.MCP_MAJOR_VERSION, "mcp major changed: re-validate dispatch_binding.current_tool_use_id (S1)"
    from mcp.server.lowlevel.server import request_ctx

    assert isinstance(request_ctx, contextvars.ContextVar)


def test_current_tool_use_id_reads_the_request_meta() -> None:
    from mcp.server.lowlevel.server import request_ctx
    from mcp.types import RequestParams

    assert current_tool_use_id() is None  # outside any MCP request
    meta = RequestParams.Meta.model_validate({"progressToken": 2, db.TOOL_USE_ID_META_KEY: "toolu_X"})
    token = request_ctx.set(SimpleNamespace(meta=meta))
    try:
        assert current_tool_use_id() == "toolu_X"
    finally:
        request_ctx.reset(token)
    token = request_ctx.set(SimpleNamespace(meta=None))
    try:
        assert current_tool_use_id() is None
    finally:
        request_ctx.reset(token)


def test_model_facing_refusals_have_one_home() -> None:
    """CLAUDE.md: each model-facing rule string is authored once (the gate's deny reasons, the MCP refusal)."""
    texts = [getattr(fg, n) for n in fg.__all__ if n.startswith("DENY_")] + [db.UNBOUND_TOOL_CALL_REFUSAL]
    corpus = [
        (p, p.read_text(encoding="utf-8")) for p in SCIGENT.rglob("*") if p.suffix in {".py", ".md"} and p.is_file()
    ]
    for text in texts:
        homes = [p.name for p, body in corpus if text in body]
        assert len(homes) == 1, (text, homes)


# -- mcp_server seam ------------------------------------------------------------------------------------


def _spec(name: str = "probe", fn: Any = None) -> SimpleNamespace:
    def probe(**kw: Any) -> dict[str, Any]:
        return {"ok": True, "sid": get_active_session_id(), "mark": MARK.get(), "args": kw}

    return SimpleNamespace(
        name=name,
        description="probe tool",
        input_schema={"type": "object", "properties": {}},
        func=fn or probe,
        max_result_size_chars=None,
        volatile=True,
    )


def _dc(sid: str, events: list | None = None, **kw: Any) -> DispatchContext:
    ctx = contextvars.copy_context()
    ctx.run(MARK.set, f"mark-{sid}")
    return DispatchContext(
        session_id=sid,
        active_agent_id="persona",
        tool_use_id=None,
        allowed_tools=kw.pop("allowed_tools", None),
        tool_cache_resolver=None,
        tool_events=events,
        ctx=ctx,
        **kw,
    )


def _payload(result: dict[str, Any]) -> dict[str, Any]:
    text = result["content"][0]["text"]
    body = text[text.index("{") : text.rindex("}") + 1]
    return json.loads(body)


def test_flags_off_signatures_are_additive_keyword_defaults() -> None:
    for fn in (
        ms._make_sdk_tool,
        ms.bio_tools_to_sdk_tools,
        ms.build_bio_mcp_server,
        ms.make_meta_tools,
        ms._make_expand_tool,
        ms._make_request_tool,
    ):
        p = inspect.signature(fn).parameters["dispatch_resolver"]
        assert p.default is None and p.kind in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD)
    tool = ms._make_sdk_tool(_spec())
    assert inspect.signature(tool.handler).parameters["_resolver"].default is None


async def test_flags_off_handler_uses_the_build_time_capture() -> None:
    events: list = []
    tool = ms._make_sdk_tool(_spec(), authoritative_session_id="host-sid", active_agent_id="host", tool_events=events)
    out = await tool.handler({"q": 1})
    assert _payload(out)["sid"] == "host-sid" and "is_error" not in out
    assert [e["name"] for e in events] == ["probe"]


async def test_resolver_binds_each_call_to_its_caller() -> None:
    events = {"c1": [], "c2": []}
    calls: list[tuple[str | None, str]] = []

    async def resolver(tid: str | None, name: str) -> DispatchContext | None:
        calls.append((tid, name))
        return _dc(MARK_BY_CALL.pop(0), events[ORDER.pop(0)])

    MARK_BY_CALL, ORDER = ["c1", "c2"], ["c1", "c2"]
    tool = ms._make_sdk_tool(
        _spec(), authoritative_session_id="STALE-BUILD-TIME", tool_events=[], dispatch_resolver=resolver
    )
    first, second = await tool.handler({"q": 1}), await tool.handler({"q": 2})
    assert (_payload(first)["sid"], _payload(first)["mark"]) == ("c1", "mark-c1")
    assert (_payload(second)["sid"], _payload(second)["mark"]) == ("c2", "mark-c2")
    assert [len(events["c1"]), len(events["c2"])] == [1, 1]
    assert calls == [(None, "probe"), (None, "probe")]  # T comes from the MCP request meta (none here)


@pytest.mark.parametrize("mode", ["none", "raises", "not_allowed"])
async def test_unresolved_calls_are_refused_and_nothing_runs(mode: str) -> None:
    ran: list[int] = []

    async def resolver(tid: str | None, name: str) -> DispatchContext | None:
        if mode == "raises":
            raise RuntimeError("resolver down")
        if mode == "not_allowed":
            return _dc("c1", allowed_tools=frozenset({"other"}))
        return None

    tool = ms._make_sdk_tool(_spec(fn=lambda **kw: ran.append(1) or "ran"), dispatch_resolver=resolver)
    out = await tool.handler({})
    assert out["is_error"] is True and db.UNBOUND_TOOL_CALL_REFUSAL in out["content"][0]["text"]
    assert ran == []


async def test_meta_tools_and_expand_resolve_per_call() -> None:
    async def resolver(tid: str | None, name: str) -> DispatchContext | None:
        if name == "find_tools":
            return _dc("c1", registry_lookup=lambda q: [SimpleNamespace(name=f"hit-{MARK.get()}", description="d")])
        if name == "request_tool":

            async def on_behalf(n: str, a: dict) -> str:
                return f"ran {n} as {MARK.get()}"

            return _dc("c2", run_tool_on_behalf=on_behalf)
        return _dc("c3", on_expand=lambda keys: f"expanded {keys} as {MARK.get()}")

    find, req = ms.make_meta_tools(None, None, dispatch_resolver=resolver)
    expand = ms._make_expand_tool(None, None, dispatch_resolver=resolver)
    assert "hit-mark-c1" in (await find.handler({"task": "x"}))["content"][0]["text"]
    assert (await req.handler({"name": "t", "args": {}}))["content"][0]["text"] == "ran t as mark-c2"
    assert "as mark-c3" in (await expand.handler({"keys": ["k"]}))["content"][0]["text"]

    async def deny(tid: str | None, name: str) -> None:
        return None

    find, req = ms.make_meta_tools(lambda q: [], lambda n, a: "x", dispatch_resolver=deny)
    for t, args in (
        (find, {"task": "x"}),
        (req, {"name": "t"}),
        (ms._make_expand_tool(lambda k: "x", dispatch_resolver=deny), {"keys": []}),
    ):
        assert (await t.handler(args))["is_error"] is True


async def test_flags_off_meta_tools_unchanged() -> None:
    find, req = ms.make_meta_tools(
        lambda q: [SimpleNamespace(name="t1", description="first\nsecond")], lambda n, a: f"ran {n}"
    )
    assert (await find.handler({"task": "x"}))["content"][0]["text"] == "- t1: first"
    assert (await req.handler({"name": "t1"}))["content"][0]["text"] == "ran t1"
    expand = ms._make_expand_tool(lambda keys: "body", None)
    assert "body" in (await expand.handler({"keys": ["k"]}))["content"][0]["text"]

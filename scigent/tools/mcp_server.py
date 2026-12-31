"""In-process MCP server that exposes SCIGENT's tools to a worker provider that owns its tool loop.

Background (the bug this closes): the ``worker`` role runs inside a Claude Code
SDK subprocess (``scigent/model/providers/claude_code.py``). The kernel advertises
its selected tools via the ``tools=`` payload, but Claude Code resolves
tools inside its own process — the Anthropic-format ``tools=`` schemas the
kernel sends to other providers never reach it. The provider's ``allowed_tools``
already whitelists ``mcp__scigent_tools__*``, but the server backing that namespace
was a stub (``_build_mcp_servers`` returned ``{}``), so the worker launched with
only its built-in tools (Bash/Read/Grep/...). Asking it to run an analysis
produced the honest "the analysis toolset isn't wired in" refusal.

This module builds that missing server. The SDK supports **in-process** MCP
servers via ``create_sdk_mcp_server`` + ``@tool`` (``McpSdkServerConfig`` with
``type="sdk"``), so we don't need a separate subprocess module — the wrap_tool
callables run in the same Python process and reach the kernel-resolved
``ToolSpec.func`` directly.

Naming: each tool surfaces to the worker as ``mcp__scigent_tools__<tool_name>`` (the
SDK prefixes ``mcp__<server>__``), which is exactly the glob ``claude_code.py``
allowlists.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import inspect
import json
import logging
import re
from collections.abc import Iterator
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

from scigent.kernel.content_guard import unwrap_envelope_body
from scigent.kernel.session_context import active_session_scope  # authoritative dispatch-boundary bind (SOFT-2148)
from scigent.kernel.suspension import BriefRuntimeContext, brief_runtime_bound, current_brief_context
from scigent.model.providers.base import _EXPAND_TOOL_NAME, make_tool_event
from scigent.tools.wrap import payload_ok as _payload_ok  # single source of the {ok} read (SOFT-2123)
from scigent.tools.wrap import prepare_tool_args
from scigent.whiteboard import feed as board_feed

if TYPE_CHECKING:
    from claude_agent_sdk import McpSdkServerConfig, SdkMcpTool

    from scigent.kernel.agent import ToolSpec

SERVER_NAME = "scigent_tools"

# SOFT-2136 (M2/M3), X1: this module is the MCP worker seam — the tool transport for a worker provider
# that owns its tool loop. Tools executing HERE bypass ``ScigentAgent._invoke_tool`` (the kernel seam), so
# the two capabilities the kernel seam provides are re-implemented here from the SAME shared pieces:
#   * ``image_result`` — an image tool's content blocks (D10, SOFT-2164) are bounded with the kernel's
#     ``compression.bound_image_blocks_adaptive`` and returned as MCP image content, never ``json.dumps``-ed
#     into a text literal (which would ship megabytes of base64 as text). See ``_mcp_image_content``.
#   * ``inject_project_context`` — ``project_id`` / ``project_name`` come from the dispatch-bound session
#     (``_session_project``) through ``wrap.prepare_tool_args``, the same injection the kernel seam applies
#     from its profile. An unbound or unknown session refuses the call rather than guessing a partition.

logger = logging.getLogger(__name__)


def _session_project(session_id: str | None) -> tuple[int, str] | None:
    """``(project_id_int, project_name)`` of the dispatch-bound session, or ``None`` when unknown.

    The kernel seam injects its own ``profile.project_id_int`` / ``profile.project_id``; a profile is built
    from exactly this pair (``sessions.project_id`` and ``StateDB.get_session_identity``), so both seams
    inject the same partition for the same session."""
    if not session_id:
        return None
    from scigent.state.db import get_state_db

    db = get_state_db()
    row = db.get_session(session_id)
    identity = db.get_session_identity(session_id)
    if row is None or identity is None or row.get("project_id") is None:
        return None
    return int(row["project_id"]), str(identity["project_id"])


def _project_context_refusal(name: str) -> dict[str, Any]:
    """The MCP result for an ``inject_project_context`` tool whose session project cannot be resolved."""
    body = json.dumps(
        {
            "ok": False,
            "error": (
                f"{name}: the calling session's project could not be resolved, so the tool was not run. "
                "Retry in a session that is bound to a project."
            ),
        }
    )
    return {"content": [{"type": "text", "text": body}], "is_error": True}


def _mcp_image_content(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map passthrough content blocks (Anthropic-shaped image/text blocks) onto MCP tool-result content.

    An image block ``{"type": "image", "source": {"type": "base64", "media_type", "data"}}`` becomes
    ``{"type": "image", "data", "mimeType"}``; a text block passes through as ``{"type": "text", "text"}``."""
    content: list[dict[str, Any]] = []
    for block in blocks:
        if block.get("type") == "image":
            source = block["source"]
            content.append({"type": "image", "data": source["data"], "mimeType": source["media_type"]})
        else:
            content.append({"type": "text", "text": str(block.get("text", ""))})
    return content


def _attach_board_view(result: dict[str, Any], session_id: str | None) -> dict[str, Any]:
    """Append the session's not-yet-seen whiteboard view (text, then image) to an MCP tool result."""
    blocks = board_feed.blocks_for_send(session_id, resend=False) if session_id else None
    if blocks is None:
        return result
    return {**result, "content": [*result.get("content", []), *_mcp_image_content(blocks)]}


def _attach_worker_advisory(result: dict[str, Any]) -> dict[str, Any]:
    """Append the reviewer advisory parked for the calling tool_use id (H5, X1) to a successful result.

    The permission gate (``gates.build_can_use_tool``) parks an advisory-only ALLOW's text by tool_use id
    because the permission verdict has no worker-facing text field. An error result drops it, matching the
    kernel seam (the advice is about a call that ran)."""
    from scigent.kernel.gates import append_reviewer_advisory, take_worker_advisory
    from scigent.tools.dispatch_binding import current_tool_use_id

    advisory = take_worker_advisory(current_tool_use_id())
    if not advisory or result.get("is_error"):
        return result
    content = list(result.get("content") or [])
    for index in range(len(content) - 1, -1, -1):
        if content[index].get("type") == "text":
            content[index] = {**content[index], "text": append_reviewer_advisory(content[index]["text"], advisory)}
            break
    else:
        content.append({"type": "text", "text": append_reviewer_advisory("", advisory).lstrip()})
    return {**result, "content": content}


def _image_summary(blocks: list[dict[str, Any]]) -> str:
    """The text recorded for an image result on the tool event / capture (never the base64 payload)."""
    images = sum(1 for b in blocks if b.get("type") == "image")
    return f"[{images} image block(s), {len(blocks) - images} text block(s)]"


# An ``ERROR:`` / ``Error:`` prose marker at the START OF ANY LINE (case-insensitive, whitespace-tolerant,
# MULTILINE). Several non-volatile tools catch-and-return a prose error STRING rather than the
# ``{"ok": false}`` contract envelope; a transient one of those would otherwise be cached and re-served for
# the whole TTL (the poison class this gate exists to block):
#   * ``update_memory`` → ``"Error: failed to write session memory: <exc>"`` (leading marker).
# The multiline anchor is defense-in-depth: it also catches a stdout-first shape whose ``ERROR:`` marker
# sits MID-STRING, and any future tool that emits an ``ERROR:``/``Error:`` line.
# The ``(?m)`` line anchor matches only at the FIRST non-whitespace content OF A LINE (``^\s*error:``), NOT
# any occurrence of "error" mid-line, so a legitimate result whose lines merely *mention* "error" (or
# "ok:false") is NOT misclassified — only a result with a line that OPENS with the marker is an error.
_LEADING_ERROR_RE = re.compile(r"^[^\S\n]*error:", re.IGNORECASE | re.MULTILINE)

# ``process_document`` (D1–D9) follows the same never-raise contract but signals a WHOLE-FILE
# failure with a ``⟨error: <path> – <reason>⟩`` marker (U+27E8/U+27E9) as its body — it never
# raises and never emits an ``{ok:false}`` dict (it returns a bare string), so neither reader above
# catches it. Left uncaught, a transient conversion failure (Docling crash, unreadable source,
# cache-write fault) would be cached and re-served for the whole TTL (Aiden, D9 review). A whole-file
# failure returns ``<file-header>\n⟨error: …⟩`` — the marker OPENS the line right after the header —
# so anchor on ``⟨error:`` at the START OF A LINE (MULTILINE). This intentionally does NOT match a
# marker that appears MID-LINE / inside prose, so a SUCCESSFUL conversion that merely embeds a
# per-page ``… ⟨error: page 3 …⟩ …`` marker inside a larger body is still cacheable — only a result
# whose line OPENS with the marker (the whole-file-failed shape) is treated as a poison error.
_DOC_ERROR_MARKER_RE = re.compile(r"^⟨error:", re.MULTILINE)


def _func_takes_kwargs(func: Any) -> bool:
    """Does ``func`` accept ``**kwargs``?

    Mirrors ``scigent.kernel.agent.callable_takes_kwargs`` so the MCP shim calls a
    tool exactly the way the kernel's ``_invoke_tool`` does — ``func(**args)``
    for ``@wrap_tool``-wrapped callables (which declare ``**kw``), ``func(args)``
    for plain single-dict callables.
    """
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return False
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def _invoke_raw(
    func: Any,
    args: dict[str, Any],
    session_id: str | None = None,
    active_agent_id: str | None = None,
) -> Any:
    """Run a wrap_tool callable and return its RAW result (dict/str/...), pre-stringify.

    The claude_code seam needs the raw result to derive payload-level ``ok`` (SOFT-2123) BEFORE it
    is serialized/enveloped; ``_invoke_sync`` wraps this for the string-only callers.

    When ``session_id`` is not None, the call runs inside ``active_session_scope(session_id)``
    (SOFT-2148) — an authoritative, token-reset-per-call bind of the active-session ContextVar at the
    MCP dispatch boundary. Session-scoped guards (``web_fetch`` provenance) then read THIS turn's
    session regardless of the SDK handler
    task's context lineage. ``None`` leaves the ambient ContextVar untouched — the helper/legacy
    default that preserves pre-SOFT-2148 behavior for direct (non-provider) callers.

    ``active_agent_id`` is the equivalent dispatch-bound persona authority. It is copied into
    ``BriefRuntimeContext`` from this explicit channel only; an absent value becomes ``""`` and
    fails the host-session predicate instead of inheriting ambient host authority.
    """
    scope: Any = nullcontext() if session_id is None else active_session_scope(session_id)
    # SOFT-2567: worker tools on this seam bypass ``ScigentAgent._invoke_tool`` entirely — so the
    # runtime context the kernel seam publishes never reaches here. Without this bind a tool reading
    # the context would see either nothing or a stale binding from an earlier kernel dispatch.
    # Override the agent identity from this seam's explicit transport. Preserve the ambient lineage
    # fields: substituting a placeholder for ``spawn_kind`` would erase a
    # cold-woken delegate's depth-zero denial signal.
    _ambient = current_brief_context()
    with (
        scope,
        brief_runtime_bound(
            BriefRuntimeContext(
                active_agent_id=active_agent_id or "",
                turn_id=_ambient.turn_id if _ambient is not None else 0,
                spawn_kind=_ambient.spawn_kind if _ambient is not None else None,
                # SOFT-2569: inherited, and TRUE when there is no ambient context — the same
                # fail-closed direction the spawn_kind note above argues for. No ambient binding
                # means this seam cannot establish that a human is present, and "cannot establish"
                # must refuse rather than assume.
                headless=_ambient.headless if _ambient is not None else True,
                user_message_authorized=(
                    getattr(_ambient, "user_message_authorized", False) if _ambient is not None else False
                ),
            )
        ),
    ):
        return func(**args) if _func_takes_kwargs(func) else func(args)


def _invoke_sync(
    func: Any,
    args: dict[str, Any],
    session_id: str | None = None,
    active_agent_id: str | None = None,
) -> str:
    """Run a wrap_tool callable and normalize its result to a string (forwards ``session_id`` to _invoke_raw).

    SOFT-2635 (Half 2): this seam is architecturally symmetric with the kernel seam's
    ``_invoke_tool`` (see the module docstring / SOFT-2136), so it shares that seam's
    same-shaped defect — a dict result with a non-finite float serialized to bare
    ``NaN``/``Infinity`` (invalid JSON) via ``default=str``'s ``allow_nan=True`` default.
    Reuses the kernel's ``_scrub_non_finite_floats`` + ``allow_nan=False`` dead-man switch
    unchanged rather than re-deriving the same fix on this seam."""
    from scigent.kernel.agent import _scrub_non_finite_floats  # local: agent imports mcp_server -> avoid circular

    result = _invoke_raw(func, args, session_id, active_agent_id)
    if isinstance(result, str):
        return result
    return json.dumps(_scrub_non_finite_floats(result), default=str, allow_nan=False)


def is_error_payload(text: str) -> bool:
    """Is ``text`` a wrap_tool failure result — a ``{"ok": false}`` envelope, a leading-``ERROR:`` prose string,
    OR a ``process_document`` ``⟨error: …⟩`` whole-file failure marker?

    tools follow a never-raise contract: a transient failure comes back as a non-raising RESULT
    rather than an exception. Such a result must NOT be cached (it would be re-served for the whole TTL,
    k4 BLOCKER). Two shapes count as an error here:

    * a JSON object whose ``ok`` is exactly ``False`` (the ``{"ok": false, ...}`` contract envelope), and
    * a plain string with a line that OPENS with an ``ERROR:`` / ``Error:`` marker (case-insensitive,
      MULTILINE ``^[^\\S\\n]*error:``). Several non-volatile tools skip the ``{ok}`` contract and
      catch-and-return a prose error string — ``update_memory`` → ``"Error: failed to write session
      memory: <exc>"`` (leading) — so a transient one of those would otherwise be
      cached and re-served for the whole TTL (PR #323 review, Aiden). The anchor matches the START OF A
      LINE, NOT any occurrence of "error" mid-line, so a legitimate result whose lines merely *mention*
      "error" (or "ok:false") is NOT misclassified. The multiline anchor is defense-in-depth for any
      stdout-first tool whose ``ERROR:`` line sits mid-string.

    Returns False on ANY json error / non-dict value that also lacks an ``ERROR:`` line (a normal
    result → cacheable).

    NB this is the CACHE-POISON gate, a DIFFERENT concern from the model ``is_error`` signal
    (SOFT-2123, ``wrap.payload_ok``): a self-encoded JSON *string* ``{"ok": false}`` re-parses to a
    failing dict HERE (so it stays out of the cache), yet ``payload_ok`` treats a string result as
    opaque-True (so it is NOT flagged is_error). The two readers intentionally disagree for that case.
    """
    if isinstance(text, str) and _LEADING_ERROR_RE.search(text):  # prose-error string (ERROR:/Error: line)
        return True
    if isinstance(text, str) and _DOC_ERROR_MARKER_RE.search(text):  # process_document ⟨error: …⟩ whole-file failure
        return True
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):  # not JSON / not a string → normal result, cache it
        return False
    return isinstance(parsed, dict) and parsed.get("ok") is False


# --------------------------------------------------------------------------------------------
# Code-dev flush barrier for ``fs_effect: external`` tools (plan 06 3.5, item I4)
# --------------------------------------------------------------------------------------------

FS_EFFECT_EXTERNAL = "external"


def _session_has_active_dir(session_id: str | None) -> bool:
    """Does the caller work in an active directory (one bound for this call, or one on its row)?"""
    from scigent.workspace.context import active_dir_or_none

    if active_dir_or_none() is not None:
        return True
    if not session_id:
        return False
    try:
        from scigent.workspace import access

        return access.resolver().active_dir(session_id) is not None
    except Exception:  # noqa: BLE001 - an unreadable row has no active dir; never break a tool call
        logger.warning("active directory lookup failed for %r", session_id, exc_info=True)
        return False


def _run_coro_blocking(coro: Any) -> Any:
    """Run ``coro`` to completion from synchronous code (the worker thread both seams execute on).

    ``Ledger.wait_resolved`` works from any event loop, so a private loop is fine; if this thread is
    already running a loop (an unexpected caller), the coroutine runs on a short-lived helper thread."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="workspace-barrier") as pool:
        return pool.submit(asyncio.run, coro).result()


def _barrier_refusal_payload(refusal: str) -> dict[str, Any]:
    return {"ok": False, "error": refusal}


@contextlib.contextmanager
def external_fs_barrier(name: str, fs_effect: str | None, session_id: str | None) -> Iterator[dict[str, Any] | None]:
    """Fence a tool that touches disk outside the workspace buffer (``fs_effect: external``).

    Yields ``None`` when the tool may run, else the ``{"ok": false, "error": ...}`` payload to return
    INSTEAD of running it (a failed flush or the barrier timeout; the text is
    ``workspace.ledger.render_refusal``'s, its one authored home). The fence engages only when a barrier
    is installed and the calling session has an active dir; a fenced tool is followed by
    ``after_external_op`` (the buffer re-stats its resident files, which the tool may have changed). Either
    way the workspace change feed hears of the op. Used by both execution seams: :func:`execute_and_stub` and the
    kernel's ``ScigentAgent._invoke_tool``."""
    if fs_effect != FS_EFFECT_EXTERNAL:
        yield None
        return
    from scigent.workspace import changes
    from scigent.workspace import ledger as _ledger

    barrier = _ledger.get_barrier()
    if barrier is None or not _session_has_active_dir(session_id):
        try:
            yield None
        finally:
            changes.external(None)  # nothing to fence or reconcile, but the change feed still hears of the op
        return
    from scigent.workspace.interfaces import BARRIER_TIMEOUT_TOOL_S

    budget = BARRIER_TIMEOUT_TOOL_S
    outcome = _run_coro_blocking(barrier.fence(name, timeout_s=budget, session_id=session_id or ""))
    refusal = _ledger.render_refusal(outcome, tool_name=name, allow_stale=False, timeout_s=budget)
    if refusal is not None:
        yield _barrier_refusal_payload(refusal)
        return
    try:
        yield None
    finally:
        barrier.after_external_op(None)  # never raises


def execute_and_stub(
    func: Any,
    args: dict[str, Any],
    name: str,
    cache: Any,
    volatile: bool,
    max_chars: int | None = None,
    on_guard: Any = None,
    session_id: str | None = None,
    active_agent_id: str | None = None,
    state_db: Any = None,
    on_invocation: Any = None,
    on_result_capture: Any = None,
    fs_effect: str = "none",
) -> tuple[str, str, str, tuple, bool, bool]:
    """Execute a tool, SANITIZE + cache its result, and render the worker-facing served view — the shared
    worker-seam tail used by BOTH worker execution paths: the scigent_tools MCP handler (via
    :func:`_run_and_process`) and the claude_code ``request_tool`` execute-on-behalf path
    (``WorkerSession._run_tool_on_behalf``).

    Returns ``(raw_text, served, key, findings, truncated, payload_ok)``. ``served`` is the TOP STUB once a
    stub tree is built (stub-live, SOFT-1717), else the sanitized text (uncacheable/volatile/put-faulted).
    ``key`` is the entry's cache key (``entry.key`` — the put already computed it, so the caller reuses it for
    the ToolEvent instead of a redundant ``key_for`` re-hash) or ``""`` when uncacheable/put-faulted.
    ``raw_text`` is the SANITIZED text (see below — this seam always sanitizes), which the caller records 1:1
    on the ToolEvent. ``findings`` (tuple) / ``truncated`` (bool) are the Stage-1 ingest guard attributes the
    caller re-attaches via :func:`~scigent.kernel.content_guard.envelope` at serve (Stage 2, envelope-ONLY, no
    re-scan). ``payload_ok`` (SOFT-2123) is ``wrap.payload_ok`` read on the RAW result BEFORE stringify — a
    dict result's ``ok``, opaque-True for a string/no-ok result — so the caller flags ``is_error`` identically
    to the kernel seam. Runs on ONE worker thread (k4 finding #1) so the O(result-size) sanitize + stub build
    never blocks the SDK loop. Raises if the tool raises.

    ``session_id`` (SOFT-2148): bound around the raw call via ``active_session_scope`` (inside
    :func:`_invoke_raw`) so session-scoped guards read THIS turn's session at the dispatch boundary; ``None``
    leaves the ambient ContextVar untouched (direct/legacy callers).

    **Two-stage content guard (F8 / d3).** Stage 1 (sanitize@ingest) runs HERE, ONCE, on EVERY result —
    cacheable, volatile/uncacheable, OR an ``{ok:false}`` envelope. This is the worker MCP execution boundary
    and it ALWAYS serves the real model, so ``sanitize(text, max_chars=max_chars)`` (strip invisibles/ANSI +
    NFKC-fold + remove injection spans + cap) runs unconditionally; the caller's serve is envelope-ONLY (Stage
    2), so if this seam didn't sanitize, raw external text would reach the model. Cacheability only gates the
    ``cache.put`` (whether to STORE), never whether to sanitize. The cached bytes are the sanitized bytes (no
    embedded envelope tags → k8 reconstruction stays byte-exact against the *sanitized* result), so the served
    top stub + every k8 drill inherit the owning tool's cap + sanitization by construction. ``.findings`` /
    ``.truncated`` are handed back for the serve envelope. Respects the no-cap sentinel: ``max_chars <= 0``
    disables the cap and ``None`` (unset) also disables it (the caller passes the resolved value).

    A result whose payload is a wrap_tool ``{"ok": false}`` failure envelope is still SANITIZED here but is NOT
    cached (k4 BLOCKER): the never-raise contract turns a transient failure into a non-raising result, and
    caching it would re-serve the failure for the whole TTL. Cacheability is decided on the RAW result BEFORE
    sanitize so injection-strip can't corrupt the JSON parse.

    ``fs_effect`` (the manifest's, item I4): ``"external"`` runs :func:`external_fs_barrier` first.
    When the barrier refuses, the tool is NOT run (no invocation / capture hooks) and its ``{ok:false}``
    payload comes back uncached with ``payload_ok`` False."""
    with external_fs_barrier(name, fs_effect, session_id) as refusal:
        if refusal is not None:
            text = json.dumps(refusal)
            return text, text, "", (), False, False
        return _execute_and_stub_unfenced(
            func,
            args,
            name,
            cache,
            volatile,
            max_chars=max_chars,
            on_guard=on_guard,
            session_id=session_id,
            active_agent_id=active_agent_id,
            on_invocation=on_invocation,
            on_result_capture=on_result_capture,
        )


def _execute_and_stub_unfenced(
    func: Any,
    args: dict[str, Any],
    name: str,
    cache: Any,
    volatile: bool,
    *,
    max_chars: int | None,
    on_guard: Any,
    session_id: str | None,
    active_agent_id: str | None,
    on_invocation: Any,
    on_result_capture: Any,
) -> tuple[str, str, str, tuple, bool, bool]:
    """:func:`execute_and_stub` past the workspace barrier (same contract)."""
    # SOFT-2148: bind the authoritative session id around the raw call at this dispatch boundary (None →
    # ambient ContextVar untouched). SOFT-2123: keep the RAW result so payload-level ok is derived (via the
    # single shared reader wrap.payload_ok) BEFORE stringify — symmetric with the kernel seam's _invoke_tool.
    try:
        if on_invocation is not None:
            on_invocation(name, args)
        raw = _invoke_raw(func, args, session_id, active_agent_id)
    except Exception:
        # A claimed stored read that raises still needs a terminal capture
        # signal; otherwise the worker can continue into another model pass
        # with an unresolved in-flight reservation.
        if on_result_capture is not None:
            try:
                on_result_capture(name, args, "", effective_ok=False)
            except Exception:  # noqa: BLE001 — preserve the original tool/claim failure
                logger.warning("failure capture hook raised for tool %r", name, exc_info=True)
        raise
    payload_ok = _payload_ok(raw)
    if isinstance(raw, str):
        text = raw
    else:
        # SOFT-2635 (Half 2): scrub non-finite floats to None on a COPY BEFORE serializing —
        # same fix as the kernel seam's _invoke_tool (agent.py), reused unchanged; see _invoke_sync
        # above for why this seam carries the identical defect. Must run before json.dumps and
        # before the cacheability/sanitize work below, since ``raw`` itself is read again (for
        # payload_ok, already captured) but ``text`` — this scrubbed string — is what gets cached
        # and served, so a MISS and every later HIT stay byte-identical valid JSON.
        from scigent.kernel.agent import _scrub_non_finite_floats  # local: agent imports mcp_server -> avoid circular

        text = json.dumps(_scrub_non_finite_floats(raw), default=str, allow_nan=False)
    # k4 BLOCKER: decide cacheability on the RAW (stringified) result BEFORE sanitize (so injection-strip
    # can't corrupt the JSON parse) — don't cache a wrap_tool ``{"ok": false}`` failure envelope (never-raise
    # contract → a transient failure is a non-raising result; caching it would re-serve it for the whole TTL).
    # ``is_error_payload`` also catches a STRING-encoded {ok:false} (it re-parses), so a self-encoded failure
    # stays out of the cache even though ``payload_ok`` reports it opaque-True — the two readers, one gate.
    _is_err = is_error_payload(text)
    # Stage 1 (sanitize@ingest): ALWAYS scrub + NFKC-fold + strip injection spans + cap to ``max_chars`` ONCE
    # here. This is the worker MCP execution boundary and it ALWAYS serves the real model, so EVERY result —
    # cacheable, volatile/uncacheable, or an {ok:false} envelope — is sanitized exactly once; the caller's
    # serve is envelope-ONLY (Stage 2, no re-sanitize). Cacheability below only gates whether we STORE it, not
    # whether we sanitize. ``max_chars <= 0`` / None disables the cap.
    from scigent.kernel.content_guard import sanitize
    from scigent.tool_cache.spill import spill_result

    _g = sanitize(
        text,
        max_chars=max_chars if max_chars is not None else 0,
        spill=lambda full: spill_result(session_id, name, full),
    )
    # d3 audit hook (SOFT-1308): fire ONCE here, at the sanitize (guard) operation, with the real
    # GuardResult (``original_len`` = pre-sanitize raw length, ``findings`` = annotated injections). This is
    # the single guard op per tool execution; a later cache HIT re-serves pre-sanitized bytes (no new guard
    # op → no audit). Best-effort: a raising hook must never fail the tool call (mirrors the pre-refactor
    # handler behavior + the on_guard-failure test).
    if on_guard is not None:
        try:
            on_guard(source=name, result=_g)
        except Exception:  # noqa: BLE001 — audit is best-effort; never fail a tool result on a hook error
            logger.warning("on_guard hook raised for tool %r", name, exc_info=True)
    _pre_cap_len = _g.original_len  # the RAW pre-sanitize length (this seam caps inside sanitize)
    text = _g.cleaned  # sanitized bytes: cached (when cacheable) + handed back + recorded on the event
    # Authority capture is deliberately before cache.put/stub rendering.  A
    # captured stored result is the complete sanitized source output, never a
    # cache key or a collapsed model-facing view.
    if on_result_capture is not None:
        on_result_capture(name, args, text, effective_ok=payload_ok and not _is_err)
    # D10 (SOFT-2164) Part A: the sanitize@ingest cap is LOSSY and fires silently. Log it when it actually
    # truncated (``_g.truncated``, gated on an active cap). This mirrors the kernel seam's INTENT (surface how
    # much was lost) but reports the pre-SANITIZE raw length, whereas the kernel seam — which caps AFTER
    # sanitize — logs the post-sanitize length; the two figures can differ when sanitize stripped a span.
    if _g.truncated and max_chars and max_chars > 0:
        logger.warning("tool result for %r exceeded cap: %d > %d chars", name, _pre_cap_len, max_chars)
    served = text  # default served view: the sanitized text (uncacheable / volatile / put-fault → key stays "")
    key = ""
    findings: tuple = _g.findings
    truncated = _g.truncated
    if cache is not None and not _is_err:
        entry = None
        try:
            entry = cache.put(name, args, text, volatile=volatile, guard_findings=findings, guard_truncated=truncated)
        except Exception:  # noqa: BLE001 — a cache fault must never break a tool call
            logger.warning("tool-cache put failed for tool %r", name, exc_info=True)
        if entry is not None:
            from scigent.tool_cache import serve_view

            served = serve_view(cache, entry, session_id or "")
            key = entry.key  # the put's own key — no re-hash for the caller's ToolEvent
    return text, served, key, findings, truncated, payload_ok


async def _resolve_dispatch(dispatch_resolver: Any, name: str) -> Any:
    """Wave 2 (S1): resolve THIS ``tools/call``'s caller through ``dispatch_resolver``.

    Reads the calling tool_use id from the MCP request meta (``dispatch_binding.current_tool_use_id``)
    and returns the caller's ``DispatchContext`` — or ``None`` (refuse, execute nothing) when the
    resolver does not know the call, raises, or the context does not list ``name`` in its
    ``allowed_tools``. Fail closed: there is no fallback to any build-time capture."""
    from scigent.tools.dispatch_binding import current_tool_use_id

    try:
        dc = await dispatch_resolver(current_tool_use_id(), name)
    except Exception:  # noqa: BLE001 — a resolver fault is an unbound call (deny), never a crash
        logger.warning("dispatch resolver raised for tool %r; refusing the call", name, exc_info=True)
        return None
    if dc is None:
        return None
    if not _dc_permits(dc, name):
        return None
    return dc


def _dc_permits(dc: Any, name: str) -> bool:
    """The caller-scope check of one call (``DispatchContext.permits``), shared by a direct call and a
    batched call so the two cannot drift."""
    permits = getattr(dc, "permits", None)
    if callable(permits):
        return bool(permits(name))
    return dc.allowed_tools is None or name in dc.allowed_tools


def _bound_handler_kwargs(dc: Any) -> dict[str, Any]:
    """The per-call values a resolved caller binds into a registry tool handler (wave 2). One home:
    the direct call's re-entry and every batched call pass exactly these."""
    return {
        "_cache": None,
        "_cache_resolver": dc.tool_cache_resolver,
        "_events": dc.tool_events,
        "_sid": dc.session_id,
        "_active_agent_id": dc.active_agent_id,
        "_cache_bypass": dc.tool_cache_bypass,
        "_on_invocation": dc.on_tool_invocation,
        "_on_result_capture": dc.on_tool_result_capture,
        "_resolver": None,
    }


async def _run_in_dispatch_context(dc: Any, coro: Any) -> Any:
    """Run ``coro`` in a copy of the caller's Context (its per-child ContextVars are visible to the
    handler and to every ``asyncio.to_thread`` hop it makes). No ctx → the handler task's own.

    Workspace (I4): a resolved ``dc.active_dir`` is bound as the workspace active-dir ContextVar inside
    that context, so the caller's tools see ITS directory (never a sibling's) without a row lookup."""
    active_dir = getattr(dc, "active_dir", None)
    if dc.ctx is None and active_dir is None:
        return await coro
    context = dc.ctx.copy() if dc.ctx is not None else contextvars.copy_context()
    if active_dir is not None:
        from scigent.workspace.context import set_active_dir

        context.run(set_active_dir, active_dir)
    return await asyncio.get_running_loop().create_task(coro, context=context)


def _make_sdk_tool(
    spec: ToolSpec,
    on_guard: Any = None,
    authoritative_session_id: str | None = None,
    active_agent_id: str | None = None,
    tool_cache: Any = None,
    tool_cache_resolver: Any = None,
    tool_events: Any = None,
    on_invocation: Any = None,
    on_result_capture: Any = None,
    tool_cache_bypass: Any = None,
    *,
    dispatch_resolver: Any = None,
) -> SdkMcpTool[Any]:
    """Adapt one kernel ``ToolSpec`` into an SDK ``@tool``.

    **Per-call dispatch binding (wave 2, S1).** ``dispatch_resolver`` (``dispatch_binding.
    DispatchResolver``; default ``None``) replaces the build-time capture below with a per-call
    resolution: every call resolves its caller's ``DispatchContext`` and re-enters this handler with
    ``dc.session_id`` / ``dc.active_agent_id`` / ``dc.tool_cache_resolver`` / ``dc.tool_events`` /
    ``dc.tool_cache_bypass`` / ``dc.on_tool_invocation`` / ``dc.on_tool_result_capture`` as its
    bound values, inside a copy of ``dc.ctx``. An unresolved call is refused before anything runs.
    ``None`` keeps the wave-1 closure capture exactly.

    The handler must be async (SDK contract). tools are sync and may do
    blocking I/O (web fetches, stored reads), so we offload to a worker
    thread via ``asyncio.to_thread`` to avoid stalling the SDK's event loop.
    ``func``, ``name``, the per-tool cap, ``on_guard``, ``tool_cache``, ``tool_events``,
    and the ``volatile`` flag are bound as default args so the closure captures
    *this* spec's values rather than a free variable.

    **Authoritative session binding (SOFT-2148).** ``authoritative_session_id`` is bound
    as the ``_sid`` default arg and threaded into :func:`execute_and_stub` (the handler's dispatch call),
    which runs the tool inside ``active_session_scope(_sid)`` (token-reset per call) when it is not None —
    so a session-scoped guard (``web_fetch`` provenance)
    reads THIS turn's session at the dispatch boundary, independent of the SDK handler task's
    context lineage. ``None`` leaves the ambient ContextVar untouched (direct/legacy callers).
    ⚠ INVARIANT: this is a **build-time-per-send** capture — it is authoritative today ONLY
    because ``ClaudeCodeProvider.send`` builds a fresh ``WorkerSession`` and rebuilds this
    server + handler on every send (every turn). If SOFT-1184 introduces a persistent
    cross-turn loop / live-client resume, it MUST rebuild the server per turn OR re-thread the
    sid per dispatch, or the closure-captured ``_sid`` pins to turn 1 and this guarantee
    silently regresses.

    **Tool-result cache + event buffering (k4, SOFT-1721).** ``tool_cache`` (optional; a
    :class:`~scigent.tool_cache.cache.ProjectToolCache` or None) makes the worker seam cache-aware:
    on a non-volatile, non-``expand_tool_result`` call the handler first does a cache ``get`` on the
    partition-scoped key and, on a HIT, serves the session-aware view via ``serve_view`` — either the root
    stub with inline ``<hash>`` holes or, when this session's drill history warrants it, the bounded whole
    result — and SKIPS execution. The worker drills holes via ``expand_tool_result``. On a MISS it executes,
    then ``put``s the SANITIZED result (``volatile=spec.volatile``). ``tool_events`` (optional;
    a shared mutable list) receives one :func:`~scigent.model.providers.base.make_tool_event` per call in
    execution order — the kernel can't otherwise see worker-run tools (the SDK runs them in its own
    loop), so this buffer is how they reach ``ProviderResponse.tool_events``. Both default ``None``
    (cache disabled / no buffer), so pre-k4 call sites are unchanged. The SANITIZED result is cached (Stage 1
    sanitize@ingest, so a later k8 expansion reconstructs byte-exact against the sanitized bytes); the ToolEvent
    records EXACTLY the served text we return to the worker (``result``, 1:1) plus ``raw_len`` — the raw never
    rides the event, it lives only in the cache. Each event also carries ``cache_active`` (C4#1) — True iff the
    cache was actually consulted for this call (non-volatile AND non-internal AND a partition cache present); the
    drain uses it to emit ``cache_hit=None`` (not False) for a tool the cache never touched (volatile /
    uncacheable). A result whose payload is a ``{"ok": false}`` failure envelope is NOT cached (never-raise
    contract → don't re-serve a transient failure for the whole TTL; see :func:`execute_and_stub`).

    **Output hygiene (d3, SOFT-1308) — two-stage guard.** The SUCCESS result is untrusted external text
    (PubMed/web/clinical blobs) that lands verbatim in the worker's prompt, so it passes the content guard in
    TWO stages. Stage 1 (sanitize@ingest) runs ONCE inside :func:`execute_and_stub` on the cached branch —
    invisibles/ANSI stripped, NFKC-folded, injection spans removed, size-capped to ``spec.max_result_size_chars``
    (or the module default) — so the cache stores plain sanitized text. Stage 2 (envelope@serve) runs at EVERY
    worker serve (hit stub, miss stub, drill): it ONLY wraps the ``<untrusted_tool_output>`` treat-as-data
    envelope (re-attaching the ingest-time ``findings`` / ``truncated`` guard attrs), with NO re-sanitize / no
    re-cap. The cap is bound per-tool like ``func``/``name``. ``on_guard`` (optional, default ``None``) is fired
    once per served result for audit; its kernel-side consumer rides the router callback channel (like
    ``can_use_tool``, which the provider receives without importing the kernel) and is a follow-up slice. The
    ERROR branch and the meta-tools (``find_tools``/``request_tool``) are SCIGENT/kernel-authored, not untrusted,
    and are deliberately NOT enveloped. NOTE (SOFT-2123): a ``@wrap_tool`` in-body failure returns ``{ok:false}``
    via the SUCCESS branch (never-raise) — it is sanitized+enveloped like any success and NOT cached (k4
    BLOCKER), and the handler flags it ``is_error`` from ``execute_and_stub``'s ``payload_ok`` (read on the RAW
    result, symmetric with the kernel seam's ``_invoke_tool``).

    NOTE: tools invoked through this server run inside Claude Code's own loop,
    so they don't pass through the kernel's ``_invoke_tool``. Governance is now
    applied instead via the provider's ``can_use_tool`` gate (built kernel-side,
    threaded through the router): **consequential** worker calls (the
    ``CONSEQUENTIAL`` set) are soul-gated + get a ``tool_audit`` row, while
    read-only calls are logged-not-gated. Cost stays attributed on the kernel's
    per-call ``log_cost`` path (per-tool USD isn't available at gate time). This
    transport still runs the handlers in-process — that part is unchanged.
    """
    from claude_agent_sdk import tool

    from scigent.kernel.content_guard import DEFAULT_MAX_RESULT_SIZE_CHARS, envelope
    from scigent.skills.index import consult_skill_for
    from scigent.tool_cache import serve_view

    def _run_and_process(
        func,
        args,
        name,
        max_chars,
        cache,
        volatile,
        session_id,
        agent_id,
        data_class=None,
        invocation_cb=on_invocation,
        capture_cb=on_result_capture,
        fs_effect="none",
    ):
        """The MCP handler's off-thread tail = the shared :func:`execute_and_stub` (execute + sanitize@ingest +
        cache-put + render the served TOP STUB) PLUS this handler's Stage-2 envelope (d3). Runs on ONE worker
        thread (k4 #1) so the O(result-size) sanitize + stub build never block the SDK loop. Returns
        ``(raw_text, served_enveloped, key, payload_ok)`` — ``payload_ok`` (SOFT-2123) is read on the RAW result
        so the handler flags ``is_error`` symmetric with the kernel seam. Raises if the tool raises (the caller
        buffers an is_error event + surfaces the failure)."""
        text, served, key, findings, truncated, payload_ok = execute_and_stub(
            func,
            args,
            name,
            cache,
            volatile,
            max_chars=max_chars,
            on_guard=on_guard,
            session_id=session_id,
            active_agent_id=agent_id,
            on_invocation=invocation_cb,
            on_result_capture=capture_cb,
            fs_effect=fs_effect,
        )
        # Stage 2 (envelope@serve): the served view is ALREADY sanitized+capped at ingest by execute_and_stub
        # (Stage 1), so we ONLY wrap the untrusted-data envelope here — NO re-scan/re-cap. The ingest-time guard
        # attrs (findings/truncated) are carried forward and re-attached as envelope attributes.
        # HP-6 (SOFT-2227): the provenance advisory needs EFFECTIVE success — a soft {ok:false} is
        # still enveloped (untrusted text) but must never advertise a playbook for a failure.
        enveloped = envelope(
            served,
            source=name,
            findings=findings,
            truncated=truncated,
            # ``payload_ok`` alone is not enough: a STRING-encoded {"ok": false} reads opaque-True,
            # so pair it with is_error_payload — the same two-reader gate the cache put uses.
            consult_skill=(consult_skill_for(data_class) if (payload_ok and not is_error_payload(text)) else None),
        )
        return text, enveloped, key, payload_ok

    def _run_image_tool(func, args, name, session_id, agent_id, invocation_cb, capture_cb):
        """Off-thread body of an ``image_result`` call: execute, then bound the image blocks (kernel helper).

        Returns ``(blocks, raw)``: ``blocks`` is the bounded passthrough list, or ``None`` when the tool
        returned no image (a failure envelope or plain data), in which case ``raw`` takes the text tail."""
        from scigent.kernel import compression
        from scigent.kernel.agent import _image_blocks_from_result  # local: agent imports mcp_server

        try:
            if invocation_cb is not None:
                invocation_cb(name, args)
            raw = _invoke_raw(func, args, session_id, agent_id)
        except Exception:
            if capture_cb is not None:
                try:
                    capture_cb(name, args, "", effective_ok=False)
                except Exception:  # noqa: BLE001 — preserve the original tool failure
                    logger.warning("failure capture hook raised for tool %r", name, exc_info=True)
            raise
        blocks = _image_blocks_from_result(raw)
        if blocks is None:
            return None, raw
        bounded = compression.bound_image_blocks_adaptive(blocks)
        if capture_cb is not None:
            capture_cb(name, args, _image_summary(bounded), effective_ok=True)
        return bounded, raw

    async def _serve_image_tool(
        func, args, name, max_chars, session_id, agent_id, events, invocation_cb, capture_cb
    ) -> dict[str, Any]:
        """Serve one ``image_result`` call as MCP image content (D10 on the MCP seam, X1)."""
        try:
            blocks, raw = await asyncio.to_thread(
                _run_image_tool, func, args, name, session_id, agent_id, invocation_cb, capture_cb
            )
            if blocks is None:
                # No image: the ordinary text tail (sanitize + envelope), without re-executing the tool.
                text, served_text, _key, ok = await asyncio.to_thread(
                    _run_and_process,
                    lambda *_a, **_k: raw,
                    args,
                    name,
                    max_chars,
                    None,
                    True,
                    session_id,
                    agent_id,
                    None,
                    None,
                    capture_cb,
                )
        except Exception as exc:  # noqa: BLE001 — surface tool failure to the worker, don't crash the server
            if events is not None:
                events.append(
                    make_tool_event(name=name, args=args, result=f"Tool {name} failed: {exc!r}", is_error=True)
                )
            return {"content": [{"type": "text", "text": f"Tool {name} failed: {exc!r}"}], "is_error": True}
        if blocks is None:
            if events is not None:
                events.append(
                    make_tool_event(name=name, args=args, result=served_text, raw_len=len(text), is_error=not ok)
                )
            out: dict[str, Any] = {"content": [{"type": "text", "text": served_text}]}
            if not ok:
                out["is_error"] = True
            return out
        summary = _image_summary(blocks)
        if events is not None:
            events.append(make_tool_event(name=name, args=args, result=summary))
        return {"content": _mcp_image_content(blocks)}

    # We pass the FULL derived ``input_schema`` to the worker UNSANITIZED — and
    # that is deliberate. ``@wrap_tool`` derivation can emit nullable type arrays
    # (``{"type": ["integer", "null"]}``), ``anyOf`` with a ``"null"`` branch,
    # typeless enums, and ``$defs``/``$ref`` (nested ``BaseModel``s). The strict
    # *direct* Anthropic/OpenAI ``tools=`` API rejects some of these — which is
    # why ``_sanitize_anthropic_schema`` / ``_sanitize_openai_schema`` exist. But
    # the worker reaches its tools through THIS in-process MCP path, which
    # tolerates full JSON Schema (verified live 2026-06-10). Sanitizing here
    # would only FLATTEN the schema (e.g. drop the nullable signal) and throw
    # away the fidelity the derivation adds, for no benefit. Do NOT sanitize this path.
    # (The ``@tool`` registration is applied at the end of this function so the per-call dispatch
    # branch can re-enter the raw handler with the resolved caller's values.)
    async def _handler(
        args: dict[str, Any],
        _func: Any = spec.func,
        _name: str = spec.name,
        # Explicit None-check (NOT ``or``): a manifest may set 0 to DISABLE the cap
        # (content_guard treats max_chars<=0 as no-cap); ``or`` would collapse 0 → default.
        # None means "unset" → the module default (== ScigentConfig.max_result_size_chars today,
        # pinned by a test; threading the runtime config/env value here is a deferred slice).
        _max_chars: int = (
            spec.max_result_size_chars if spec.max_result_size_chars is not None else DEFAULT_MAX_RESULT_SIZE_CHARS
        ),
        _cache: Any = tool_cache,
        _cache_resolver: Any = tool_cache_resolver,
        _events: Any = tool_events,
        _volatile: bool = getattr(spec, "volatile", False) or getattr(spec, "image_result", False),
        _sid: str | None = authoritative_session_id,  # SOFT-2148: dispatch-boundary session bind
        _active_agent_id: str | None = active_agent_id,
        # HP-6 (SOFT-2227): this closure binds SCALARS, never ``spec`` itself, so the provenance key
        # must be captured here explicitly. We carry the KEY (not a resolved skill name) and resolve
        # it at serve time, so a skills-index reload reaches every seam at once.
        _data_class: str | None = getattr(spec, "data_class", None),
        # M2/M3 (SOFT-2136), X1: the kernel-seam capabilities this seam re-implements, bound as SCALARS
        # like every other field above so the closure still never captures ``spec``.
        _image_result: bool = getattr(spec, "image_result", False),
        _needs_project_ctx: bool = getattr(spec, "inject_project_context", False),
        _cache_content_key: bool = getattr(spec, "cache_content_key", False),
        _fs_effect: str = getattr(spec, "fs_effect", "none"),  # I4: workspace flush barrier for "external"
        _cache_bypass: Any = tool_cache_bypass,
        _on_invocation: Any = on_invocation,
        _on_result_capture: Any = on_result_capture,
        _resolver: Any = dispatch_resolver,
    ) -> dict[str, Any]:
        if _resolver is not None:
            # Wave 2 (S1): bind THIS call to its caller, then re-enter with the caller's values (no
            # resolver on re-entry) inside the caller's Context. Unresolved → refuse, run nothing.
            from scigent.tools.dispatch_binding import refusal_result

            dc = await _resolve_dispatch(_resolver, _name)
            if dc is None:
                return refusal_result(_name)
            return _attach_board_view(
                await _run_in_dispatch_context(dc, _handler(args, **_bound_handler_kwargs(dc))), dc.session_id
            )
        call_args = args or {}
        # SOFT-2139, X1: the kernel-supplied argument injections, applied BEFORE the cache lookup so the
        # GET and the PUT key on the same args — one implementation shared with the kernel seam.
        if _needs_project_ctx or _cache_content_key:
            project = await asyncio.to_thread(_session_project, _sid) if _needs_project_ctx else None
            try:
                call_args = prepare_tool_args(
                    call_args,
                    inject_project_context=_needs_project_ctx,
                    cache_content_key=_cache_content_key,
                    project=project,
                )
            except LookupError:
                return _project_context_refusal(_name)
        if _image_result:
            # D10 (SOFT-2164): image tools are volatile (never cached) and bypass sanitize / stub / envelope,
            # exactly as on the kernel seam; a non-image return falls through to the ordinary text tail.
            return await _serve_image_tool(
                _func, call_args, _name, _max_chars, _sid, _active_agent_id, _events, _on_invocation, _on_result_capture
            )
        # k4 (review): re-resolve the live cache per invocation when a resolver was threaded — a mid-turn
        # registry eviction of this partition would otherwise leave the handler writing into an orphaned
        # instance while the kernel resolves the new one. Falls back to the pinned handle (tests / simple
        # callers). None → cache disabled.
        _cache = _cache_resolver() if _cache_resolver is not None else _cache
        # k4: expand_tool_result is the internal drill wire (k8) — never cached (buffered internal=True)
        # and NOT sent through the on_guard audit hook. Folded into the main path via these two flags
        # (not a duplicated branch); today it isn't registered on this server (forward-looking guard).
        internal = _name == _EXPAND_TOOL_NAME
        # Cache is consulted only for non-volatile, non-internal tools when a partition cache is present.
        cache_active = (
            _cache is not None
            and not _volatile
            and not internal
            and not (_cache_bypass is not None and _cache_bypass(_name, call_args))
        )
        key = ""  # the cache key; sourced from hit.key (hit) or execute_and_stub's return (miss) — no re-hash
        if cache_active:
            try:
                hit = _cache.get(_name, call_args)  # get self-computes the key; a hit carries it as hit.key
            except Exception:  # noqa: BLE001 — a cache fault must never break a tool call; fall through to execute
                logger.warning("tool-cache get failed for tool %r", _name, exc_info=True)
                hit = None
            if hit is not None:
                # HIT: skip execution and serve the TOP STUB (stub-live, SOFT-1717) — the worker drills
                # <hash> holes via expand_tool_result; the full SANITIZED result stays in the cache (rebuilt on
                # demand). The cached bytes were sanitized ONCE at ingest (Stage 1), so this serve is Stage-2
                # envelope-ONLY — re-attach the entry's stored guard attrs, NO re-sanitize. Envelope OFF the loop
                # for symmetry (it's cheap/pure, but keeps the render OFF the loop for a large stub).
                # 4b: wrap render+envelope so a fault on a HIT is handled like the MISS path's try/except —
                # buffered as an is_error event + surfaced as an error result, not propagated out of the handler.
                try:
                    served_text = await asyncio.to_thread(
                        lambda: envelope(
                            serve_view(_cache, hit, _sid or ""),
                            source=_name,
                            findings=hit.guard_findings,
                            truncated=hit.guard_truncated,
                            # HP-6: a cache entry is by construction an effective success (the put
                            # gate never stores an {ok:false}), so the data_class alone gates here.
                            consult_skill=consult_skill_for(_data_class),
                        )
                    )
                except Exception as exc:  # noqa: BLE001 — a HIT serve fault must not crash the server; surface it
                    if _events is not None:
                        _events.append(
                            make_tool_event(
                                name=_name,
                                args=call_args,
                                result=f"Tool {_name} failed: {exc!r}",  # 1:1 the returned error text
                                key=hit.key,
                                is_error=True,
                                cache_active=cache_active,
                                internal=internal,
                            )
                        )
                    return {
                        "content": [{"type": "text", "text": f"Tool {_name} failed: {exc!r}"}],
                        "is_error": True,
                    }
                # NB: NO on_guard on a HIT — the d3 audit fires once at the sanitize (guard) operation in
                # execute_and_stub (the MISS that first cached this result). A hit re-serves already-sanitized
                # bytes (no new guard op), so re-firing here would double-count the audit for the same content.
                if _events is not None:
                    # The event records EXACTLY what we returned (1:1) — the enveloped served stub. The full
                    # sanitized result stays only in the cache (drillable via expand); ``raw_len`` from the entry
                    # is the cheap size handle obs1 needs for the tokens_saved metric. No raw reconstruction here.
                    _events.append(
                        make_tool_event(
                            name=_name,
                            args=call_args,
                            result=served_text,
                            key=hit.key,  # the entry already holds the key — no re-hash
                            raw_len=getattr(hit, "raw_len", 0),
                            cache_hit=True,
                            cache_active=cache_active,  # C4#1: cache was consulted (this is a hit)
                        )
                    )
                return {"content": [{"type": "text", "text": served_text}]}

        # MISS: execute + sanitize@ingest + cache-put + Stage-2 envelope on ONE worker thread (k4 #1) so all the
        # O(result-size) work is off the SDK event loop, at the same single thread hop execution already used.
        # The SANITIZED output is cached (Stage 1) so a later k8 expansion reconstructs byte-exact.
        try:
            # SOFT-2148: thread the dispatch-boundary session id (_sid) into the raw call; SOFT-2123: capture
            # payload_ok so a soft {ok:false} is flagged is_error on the success return (symmetric with the kernel seam).
            text, served_text, key, payload_ok = await asyncio.to_thread(
                _run_and_process,
                _func,
                call_args,
                _name,
                _max_chars,
                _cache if cache_active else None,
                _volatile,
                _sid,
                _active_agent_id,
                _data_class,  # HP-6 (SOFT-2227): provenance key for the serve-time advisory
                _on_invocation,
                _on_result_capture,
                _fs_effect,
            )
        except Exception as exc:  # noqa: BLE001 — surface tool failure to the worker, don't crash the server
            # The error text is SCIGENT-authored, not untrusted tool output — intentionally NOT enveloped.
            if _events is not None:
                _events.append(
                    make_tool_event(
                        name=_name,
                        args=call_args,
                        result=f"Tool {_name} failed: {exc!r}",  # 1:1 the returned error text
                        key=key,
                        is_error=True,
                        cache_active=cache_active,  # C4#1: True iff the cache was consulted for this call
                        internal=internal,
                    )
                )
            return {
                "content": [{"type": "text", "text": f"Tool {_name} failed: {exc!r}"}],
                "is_error": True,
            }
        # NB: the d3 on_guard audit already fired inside execute_and_stub (at the sanitize op, with the real
        # GuardResult); event buffering runs on the loop (O(1)) — the O(n) work already ran off-loop.
        if _events is not None:
            # MISS: the event records what we returned (the enveloped served stub, or the raw for a volatile
            # tool); raw_len is the just-put sanitized length (unused while cache_hit=False, but kept accurate).
            _events.append(
                make_tool_event(
                    name=_name,
                    args=call_args,
                    result=served_text,
                    key=key,
                    raw_len=len(text),
                    cache_hit=False,
                    cache_active=cache_active,  # C4#1: True iff the cache was consulted (miss → drain emits cache_hit)
                    internal=internal,
                    # SOFT-2286: carry payload failure onto the BUFFERED event too. The live
                    # response below sets is_error, but make_tool_event defaults it to False, so
                    # a structured refusal (e.g. an out-of-scope load_skill) was persisted and
                    # telemetried as a SUCCESSFUL call — the exact dishonesty the {ok:false}
                    # return shape exists to remove.
                    is_error=not payload_ok,
                )
            )
        # SOFT-2123: a soft {ok:false} payload surfaces to the worker as is_error (symmetric with the kernel
        # seam) — a boundary-success (the wrapper never raised) whose PAYLOAD reports failure. The Stage-2
        # envelope is preserved; a payload-ok success stays byte-identical (NO is_error key added). A cache HIT
        # never reaches here — an {ok:false} is never cached — so a served stub is always payload-ok.
        out: dict[str, Any] = {"content": [{"type": "text", "text": served_text}]}
        if not payload_ok:
            out["is_error"] = True
        return out

    @functools.wraps(_handler)
    async def _served(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        # H5 (X1): a reviewer advisory the permission gate parked for THIS call rides its result.
        if dispatch_resolver is None:
            return _attach_board_view(_attach_worker_advisory(await _handler(args, **kwargs)), authoritative_session_id)
        return _attach_worker_advisory(await _handler(args, **kwargs))

    # The raw handler (pre-advisory) is the execution half of a direct call; ``batch`` runs its calls
    # through it (see :func:`execute_registry_call`), never a copy of it.
    _served.scigent_registry_handler = _handler  # type: ignore[attr-defined]
    return tool(spec.name, spec.description, spec.input_schema)(_served)


# --------------------------------------------------------------------------------------------
# Decide + execute one registry call as if called directly (``batch``, DECISIONS 2026-12-24)
# --------------------------------------------------------------------------------------------

#: ``(bare_tool_name, args) -> (deny_reason_or_None, effective_args)``: the caller's permission decision.
DecideTool = Any

_MCP_TOOL_PREFIX = f"mcp__{SERVER_NAME}__"


def _bare_tool_name(name: str) -> str:
    return name[len(_MCP_TOOL_PREFIX) :] if name.startswith(_MCP_TOOL_PREFIX) else name


async def decide_registry_call(
    decide: DecideTool, name: str, args: dict[str, Any]
) -> tuple[str | None, dict[str, Any]]:
    """The DECISION half of a direct call of registry tool ``name``: ``decide`` is the caller's own
    permission path (``WorkerSession.decide_as_direct``: the gate + permission broker + autonomy mode
    the CLI's ``can_use_tool`` consults for a direct call; ``FanoutGate.decide_subcall`` for a fan-out
    child: scope, seatbelt and the child's ``ToolGate``). Fails closed: no path bound, or a raising
    one, is a denial."""
    from scigent.tools.batch import UNAVAILABLE_TEXT

    if decide is None:
        return UNAVAILABLE_TEXT, args
    try:
        reason, effective = await decide(name, dict(args))
    except Exception as exc:  # noqa: BLE001 — a decision fault denies (fail closed)
        logger.warning("batched call decision raised for tool %r; denied", name, exc_info=True)
        return f"{name}: the permission check failed ({exc!r}); the call was not run", args
    return reason, dict(effective if effective is not None else args)


async def execute_registry_call(handler: Any, args: dict[str, Any], bound: dict[str, Any]) -> dict[str, Any]:
    """The EXECUTION half of a direct call: the tool's own MCP handler (project injection, image
    bounding, cache get/put, the workspace flush barrier for ``fs_effect: external``, sanitize +
    envelope, ToolEvent buffering for cost/audit), with the caller's bound values (``bound`` is
    :func:`_bound_handler_kwargs` of the resolved caller, or empty on a build-time server). A direct
    call reaches the same function through its SDK tool."""
    return await handler(args, **bound)


async def run_registry_call(
    name: str, args: dict[str, Any], *, handler: Any, decide: DecideTool, bound: dict[str, Any]
) -> dict[str, Any]:
    """Decide + execute one registry tool call exactly as a direct call: :func:`decide_registry_call`
    then :func:`execute_registry_call`. A denial comes back as an ``is_error`` MCP result and the tool
    does not run."""
    reason, effective = await decide_registry_call(decide, name, args)
    if reason is not None:
        return {"content": [{"type": "text", "text": reason}], "is_error": True}
    return await execute_registry_call(handler, effective, bound)


def _outcome_from_mcp(result: dict[str, Any]) -> Any:
    from scigent.tools.batch import outcome_from_content

    return outcome_from_content(not result.get("is_error"), list(result.get("content") or []))


def _make_batch_tool(
    spec: ToolSpec,
    handlers: dict[str, Any],
    *,
    decide_tool: DecideTool = None,
    dispatch_resolver: Any = None,
    tool_progress: Any = None,
) -> SdkMcpTool[Any]:
    """The ``batch`` SDK tool over this server's registry tool ``handlers`` (bare name -> raw handler).

    Every call is validated up front (registry tools of this server that the caller may run; no nested
    batch; at most 32 calls), then decided and executed through :func:`run_registry_call`'s two halves
    in batch order. ``dispatch_resolver`` (wave 2) resolves the caller once for the batch: its
    ``DispatchContext.decide_tool`` decides each call, :meth:`DispatchContext.permits` scopes it and
    :func:`_bound_handler_kwargs` binds it, all inside the caller's Context. ``None`` = the build-time
    ``decide_tool`` and handler defaults.

    ``tool_progress`` (build time) or ``DispatchContext.tool_progress`` (wave 2) gets a live
    ``(display_name, status)`` beat per batched call (``batch.run_batch``), so the UI shows each one
    starting and finishing like a direct call."""
    from claude_agent_sdk import tool

    from scigent.tools import batch as batch_mod

    async def _run(
        args: dict[str, Any], decide: DecideTool, bound: dict[str, Any], dc: Any, progress: Any
    ) -> dict[str, Any]:
        if decide is None:
            body = json.dumps({"ok": False, "error": batch_mod.UNAVAILABLE_TEXT})
            return {"content": [{"type": "text", "text": body}], "is_error": True}

        def _permits(name: str) -> str | None:
            if name not in handlers or (dc is not None and not _dc_permits(dc, name)):
                return batch_mod.NOT_BATCHABLE_TEXT
            return None

        async def _decide(call: Any) -> tuple[str | None, dict[str, Any]]:
            return await decide_registry_call(decide, call.tool, call.args)

        async def _execute(call: Any, call_args: dict[str, Any]) -> Any:
            return _outcome_from_mcp(await execute_registry_call(handlers[call.tool], call_args, bound))

        outcome = await batch_mod.execute_batch(
            args, permits=_permits, decide=_decide, execute=_execute, normalize=_bare_tool_name, progress=progress
        )
        if outcome.error is not None:
            return {"content": [{"type": "text", "text": outcome.text}], "is_error": True}
        return {"content": [{"type": "text", "text": outcome.text}, *outcome.extra_content]}

    async def _handler(
        args: dict[str, Any],
        _decide: DecideTool = decide_tool,
        _resolver: Any = dispatch_resolver,
        _progress: Any = tool_progress,
    ):
        if _resolver is not None:
            from scigent.tools.dispatch_binding import refusal_result

            dc = await _resolve_dispatch(_resolver, spec.name)
            if dc is None:
                return refusal_result(spec.name)
            return await _run_in_dispatch_context(
                dc,
                _run(
                    args or {},
                    getattr(dc, "decide_tool", None),
                    _bound_handler_kwargs(dc),
                    dc,
                    getattr(dc, "tool_progress", None),
                ),
            )
        return await _run(args or {}, _decide, {}, None, _progress)

    return tool(spec.name, spec.description, spec.input_schema)(_handler)


def _make_request_tool(on_request: Any, *, dispatch_resolver: Any = None) -> SdkMcpTool[Any]:
    """Build the request_tool SDK meta-tool: dispatch (name, args) to on_request (execute-on-behalf).

    ``dispatch_resolver`` (wave 2): resolve the caller per call and dispatch to its
    ``DispatchContext.run_tool_on_behalf`` inside its Context instead (unresolved or unwired →
    refuse). ``None`` = the wave-1 build-time ``on_request``."""
    from claude_agent_sdk import tool

    async def request_tool(
        args: dict[str, Any], _on_request: Any = on_request, _resolver: Any = dispatch_resolver
    ) -> dict[str, Any]:
        if _resolver is not None:
            from scigent.tools.dispatch_binding import refusal_result

            dc = await _resolve_dispatch(_resolver, "request_tool")
            if dc is None or dc.run_tool_on_behalf is None:
                return refusal_result("request_tool")
            return await _run_in_dispatch_context(dc, request_tool(args, dc.run_tool_on_behalf, None))
        name = args.get("name", "")
        call_args = args.get("args") or {}
        try:
            status = _on_request(name, call_args)
            if inspect.isawaitable(status):
                status = await status
        except Exception as exc:  # noqa: BLE001
            return {
                "content": [{"type": "text", "text": f"request_tool {name} failed: {exc!r}"}],
                "is_error": True,
            }
        msg = status if isinstance(status, str) else f"ran {name}"
        out: dict[str, Any] = {"content": [{"type": "text", "text": msg}]}
        payload = unwrap_envelope_body(msg)
        try:
            parsed = json.loads(payload if payload is not None else msg)
        except Exception:  # noqa: BLE001 — meta-tool signaling is best-effort for arbitrary tool bytes
            parsed = None
        if isinstance(parsed, dict) and parsed.get("ok") is False:
            out["is_error"] = True
        return out

    return tool(
        "request_tool",
        "Run a SCIGENT tool (found via find_tools) on your behalf for this session: give its "
        "name and arguments; the kernel gates + executes it and returns the result.",
        {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "args": {"type": "object", "additionalProperties": True},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    )(request_tool)


#: Characters of a tool's description that survive into its find_tools discovery preview.
#: Every manifest owes a self-contained summary inside this budget — SOFT-3177 pins that
#: convention corpus-wide in ``tests/test_tool_description_lead.py``, which imports THIS
#: constant so the guard tracks the cap rather than restating it.
FIND_TOOLS_PREVIEW_CHARS = 160


def format_find_tools_result(specs: list[ToolSpec]) -> str:
    """Render a find_tools match list: ``"- {name}: {first-line-of-description}"`` per spec.

    Shared by BOTH meta-tool transports — the MCP ``find_tools`` (make_meta_tools) and the
    kernel-loop ``find_tools`` ToolSpec (make_meta_tool_specs) — so discovery output is
    byte-identical across seams. Reads ``ToolSpec.description`` (the registry has already
    folded the manifest's semantic_description into it), first line, capped at
    ``FIND_TOOLS_PREVIEW_CHARS``. Structured modes, when present, are appended after that
    complete description lead and do not consume its character budget.
    """
    lines = []
    for spec in specs:
        desc = getattr(spec, "description", None) or ""
        first = (desc.splitlines() or [""])[0][:FIND_TOOLS_PREVIEW_CHARS]
        modes = getattr(spec, "advertised_modes", ())
        mode_segment = f" · modes: {', '.join(modes)}" if modes else ""
        lines.append(f"- {spec.name}: {first}{mode_segment}")
    return "\n".join(lines) or "(no matching tools)"


def _make_expand_tool(on_expand: Any, tool_events: Any = None, *, dispatch_resolver: Any = None) -> SdkMcpTool[Any]:
    """Build the expand_tool_result SDK hot wire (k8, SOFT-1725): open ONE level of one-or-more stubbed tool results.

    Strictly internal — dispatched straight to the kernel's ``on_expand(keys)`` callback, never the
    registry. Unlike ``request_tool`` (execute-on-behalf via the gate) this reveals only data the worker
    already had, so it carries no manifest/registry entry and is allowlisted past the gate by the provider.

    ``tool_events`` (optional; the shared per-send buffer): each drill appends one ``internal=True``
    ToolEvent carrying the revealed text as ``result``, so the kernel's ``drain_worker_events`` reconstructs
    the drill's obs1 span (a ToolPre/ToolPost pair with ``tokens_revealed``) post-return under the worker
    LLM span — the same uniform path every other worker tool takes. ``internal`` only shapes that obs span
    (tokens_revealed instead of a cache_hit); it does NOT gate transcript recording — like every buffered
    ToolEvent the drill IS replayed into the k6 recorded transcript by ``_synthesize_worker_tool_messages``
    (an a/u pair), so the expand exchange persists on this seam exactly as it does on the kernel seam.

    ``dispatch_resolver`` (wave 2): resolve the caller per call and use its ``DispatchContext.on_expand``
    / ``tool_events`` inside its Context (unresolved or unwired → refuse). ``None`` = wave-1 capture.
    """
    from claude_agent_sdk import tool

    from scigent.kernel.content_guard import envelope
    from scigent.tool_cache import DESCRIPTION, INPUT_SCHEMA, TOOL_NAME

    async def _handler(
        args: dict[str, Any],
        _on_expand: Any = on_expand,
        _events: Any = tool_events,
        _resolver: Any = dispatch_resolver,
    ) -> dict[str, Any]:
        if _resolver is not None:
            from scigent.tools.dispatch_binding import refusal_result

            dc = await _resolve_dispatch(_resolver, TOOL_NAME)
            if dc is None or dc.on_expand is None:
                return refusal_result(TOOL_NAME)
            return await _run_in_dispatch_context(dc, _handler(args, dc.on_expand, dc.tool_events, None))
        keys = [str(k) for k in (args or {}).get("keys") or []]
        try:
            text = await asyncio.to_thread(_on_expand, keys)  # on_expand may hit the DB — off the loop
            # d3 (SOFT-1308) / two-stage guard: the drilled bytes come STRAIGHT from the sanitized cache — the
            # elided middle was SANITIZED once at ingest (Stage 1, execute_and_stub), so it's already stripped +
            # size-bounded by the owning tool's cap. This serve is therefore Stage-2 envelope-ONLY: wrap the
            # untrusted-data envelope with NO re-sanitize / NO re-cap (a high-cap tool's legit drill must not be
            # re-cut at the DEFAULT cap). ``findings`` are advisory here (the per-key blocks are joined by
            # on_expand and the entry's ingest findings aren't threaded through the drill), so pass ``()``.
            enveloped = envelope(text, source=TOOL_NAME)
            if _events is not None:
                # internal=True: shapes the obs1 span (tokens_revealed) via drain. It does NOT gate transcript
                # recording — the drill is replayed into the k6 transcript as an a/u pair, same as on the kernel seam.
                _events.append(make_tool_event(name=TOOL_NAME, args=args or {}, result=enveloped, internal=True))
            return {"content": [{"type": "text", "text": enveloped}]}
        except Exception as exc:  # noqa: BLE001 — contain; the wire must never crash the worker loop
            if _events is not None:
                _events.append(
                    make_tool_event(
                        name=TOOL_NAME,
                        args=args or {},
                        result=f"expand_tool_result failed: {exc!r}",
                        internal=True,
                        is_error=True,
                    )
                )
            return {
                "content": [{"type": "text", "text": f"expand_tool_result failed: {exc!r}"}],
                "is_error": True,
            }

    return tool(TOOL_NAME, DESCRIPTION, INPUT_SCHEMA)(_handler)


def make_meta_tools(
    lookup: Any, on_request: Any, *, dispatch_resolver: Any = None
) -> tuple[SdkMcpTool[Any], SdkMcpTool[Any]]:
    """Build the (find_tools, request_tool) meta-tools.

    ``lookup(query)`` -> iterable of ``ToolSpec`` objects with ``.name`` + ``.description``
    (the kernel passes its combined ``registry_lookup``: exact-name ``resolve`` first, semantic
    ``retrieve`` fallback; returns ``list[ToolSpec]``). NOTE: it is
    ``ToolSpec.description``, NOT ``.semantic_description`` — the manifest's
    semantic_description has already been folded into ``ToolSpec.description`` by the
    registry. ``on_request(name, args)`` runs the named tool on the worker's behalf for
    this session (execute-on-behalf); returns a short status/result string or bool.

    ``dispatch_resolver`` (wave 2): both meta-tools resolve the caller per call and use its
    ``DispatchContext.registry_lookup`` / ``run_tool_on_behalf`` (unresolved or unwired → refuse);
    ``lookup`` / ``on_request`` are then unused. ``None`` = the wave-1 build-time callbacks.
    """
    from claude_agent_sdk import tool

    async def find_tools(
        args: dict[str, Any], _lookup: Any = lookup, _resolver: Any = dispatch_resolver
    ) -> dict[str, Any]:
        if _resolver is not None:
            from scigent.tools.dispatch_binding import refusal_result

            dc = await _resolve_dispatch(_resolver, "find_tools")
            if dc is None or dc.registry_lookup is None:
                return refusal_result("find_tools")
            return await _run_in_dispatch_context(dc, find_tools(args, dc.registry_lookup, None))
        body = format_find_tools_result(list(_lookup(args.get("task", ""))))
        return {"content": [{"type": "text", "text": body}]}

    find_tool = tool(
        "find_tools",
        "Search SCIGENT's tool registry for tools matching a task description.",
        {
            "type": "object",
            "properties": {"task": {"type": "string"}},
            "required": ["task"],
            "additionalProperties": False,
        },
    )(find_tools)
    request_tool = _make_request_tool(on_request, dispatch_resolver=dispatch_resolver)
    return find_tool, request_tool


def make_meta_tool_specs(lookup: Any, on_request: Any) -> tuple[ToolSpec, ToolSpec]:
    """Kernel-loop twin of :func:`make_meta_tools`: wrap the SAME ``(lookup, on_request)``
    callbacks as plain kernel :class:`ToolSpec`s (dispatched via the flat ``tools=`` array +
    ``_invoke_tool``) instead of MCP ``SdkMcpTool``s. ``find_tools`` shares
    :func:`format_find_tools_result` with the MCP path; ``request_tool`` delegates to
    ``on_request`` (the kernel's execute-on-behalf) and does NOT catch — a raise
    (resolve-fail / gate-deny / exec-fail) propagates so ``_invoke_tool`` surfaces
    ``is_error`` to the model, mirroring the MCP handler's ``is_error=True``.
    """
    from scigent.kernel.agent import ToolSpec  # local: agent imports mcp_server -> avoid circular

    def _find(**kw: Any) -> str:
        return format_find_tools_result(list(lookup(kw.get("task", ""))))

    def _request(**kw: Any) -> str:
        return on_request(kw.get("name", ""), kw.get("args") or {})

    find_spec = ToolSpec(
        name="find_tools",
        description="Search SCIGENT's tool registry for tools matching a task description.",
        input_schema={
            "type": "object",
            "properties": {"task": {"type": "string"}},
            "required": ["task"],
            "additionalProperties": False,
        },
        func=_find,
        # CACHEABLE, deliberately (SOFT-2360 + SOFT-2368). find_tools renders a TOOL-NAME LISTING,
        # so a body primed by a `developer` session must never reach a `user` one. That separation
        # is the CACHE KEY's job, not this flag's: `key_for` folds `authority.canonical()` —
        # role, entitlements, persona_id, manifest_digest — plus `exposure_policy_digest()` into
        # the digest, so the two sessions address different rows and a HIT can only ever replay a
        # body to an identical authority. find_tools does NOT delegate (unlike request_tool below),
        # so there is no inner-tool payload to launder under this outer identity.
        #
        # Keeping it cacheable is load-bearing for the TEST suite, not just for dedup:
        # tests/redteam/test_d9_cache_authority.py uses find_tools as its one genuinely cacheable
        # probe, so `volatile=True` here would make its cross-authority assertions VACUOUS (they
        # would pass with the authority key deleted) and break its dedup positive control. The
        # tripwire in tests/test_tool_cache_authority_tripwire.py pins this by construction.
    )
    request_spec = ToolSpec(
        name="request_tool",
        description=(
            "Run a SCIGENT tool (found via find_tools) on your behalf for this session: give its "
            "name and arguments; the kernel gates + executes it and returns the result."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "args": {"type": "object", "additionalProperties": True},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        func=_request,
        # UNCACHEABLE — a DELEGATING spec must never be cached, whatever the cache key carries.
        # SOFT-2286 established this; SOFT-2368 confirmed it independently from the mechanism side and
        # added the second reason below. Both are load-bearing, so both are recorded.
        #
        # `request_tool` is a COMPOSITE: its result is whatever inner tool it ran, stored under the OUTER
        # identity ("request_tool" + args), inheriting NONE of the inner tool's cache policy.
        #
        #   1. ESCALATION BYPASS (SOFT-2286). An outer HIT skips `_run_tool_on_behalf` wholesale, and
        #      with it the fresh `tool_reachable`-scoped registry lookup and the gate decision that
        #      authorize the escalation at all — which is exactly how a `["*"]`-reachable persona
        #      (e.g. scigent_host) reaches `load_skill`. Marking only `load_skill` volatile would leave that path
        #      replayable.
        #   2. SESSION LAUNDERING (SOFT-2368). Folding the caller's authority into the cache key fixes the
        #      role/persona axis but cannot fix this one. `web_fetch` ships `volatile: true` AND authorizes
        #      per SESSION (`_is_seen(get_active_session_id(), url)`), so `request_tool(web_fetch, url)`
        #      would store session A's fetched body under a cacheable outer key and replay it to session B
        #      at the same role+persona. Session is deliberately NOT a key component — including it would
        #      destroy all cross-session dedup — so the key cannot separate those callers and only
        #      uncacheability can.
        #
        # The composition layer of tests/test_tool_cache_authority_tripwire.py enforces the general rule
        # (a tool that resolves and runs OTHER tools is uncacheable). `request_tool` reaches its inner tool
        # through an INJECTED CALLBACK rather than a registry call, so a source scan cannot see it; that
        # tripwire pins the callback composites by construction instead.
        volatile=True,
    )
    return find_spec, request_spec


def tools_to_sdk_tools(
    specs: list[ToolSpec],
    on_guard: Any = None,
    authoritative_session_id: str | None = None,
    active_agent_id: str | None = None,
    tool_cache: Any = None,
    tool_cache_resolver: Any = None,
    tool_events: Any = None,
    on_invocation: Any = None,
    on_result_capture: Any = None,
    tool_cache_bypass: Any = None,
    *,
    dispatch_resolver: Any = None,
    decide_tool: DecideTool = None,
    tool_progress: Any = None,
) -> list[SdkMcpTool[Any]]:
    """Convert kernel ToolSpecs into SDK tools (exposed for testing/introspection).

    ``on_guard`` (optional) is forwarded to each tool's content_guard hook; default
    ``None`` keeps the pre-d3 call sites unchanged (the guard still runs, just with no
    audit callback). ``authoritative_session_id`` (SOFT-2148) is forwarded to each handler,
    bound per call via ``active_session_scope`` (``None`` = ambient/legacy). ``tool_cache`` +
    ``tool_events`` (k4, SOFT-1721; both optional/None) are forwarded to every tool so the worker
    seam is cache-aware and buffers a ToolEvent per call — the SAME ``tool_events`` list is passed
    to each tool so all handlers append to one shared, execution-ordered buffer. ``tool_cache_resolver``
    (optional) supersedes ``tool_cache`` at each handler invocation so the worker re-resolves the live
    cache per call. ``dispatch_resolver`` (wave 2) is forwarded to every handler (see
    :func:`_make_sdk_tool`); ``None`` keeps the build-time capture.

    A spec named ``batch`` (DECISIONS 2026-12-24) is served by :func:`_make_batch_tool` over the OTHER
    tools' handlers built here; ``decide_tool`` is its build-time permission path (wave 2 takes the
    caller's ``DispatchContext.decide_tool`` instead). Without one, ``batch`` refuses and runs nothing.
    ``tool_progress`` is its build-time live-progress callback for batched calls (wave 2 takes
    ``DispatchContext.tool_progress``).
    """
    from scigent.tools.batch import BATCH_TOOL_NAME

    built = [
        _make_sdk_tool(
            s,
            on_guard=on_guard,
            authoritative_session_id=authoritative_session_id,
            active_agent_id=active_agent_id,
            tool_cache=tool_cache,
            tool_cache_resolver=tool_cache_resolver,
            tool_events=tool_events,
            on_invocation=on_invocation,
            on_result_capture=on_result_capture,
            tool_cache_bypass=tool_cache_bypass,
            dispatch_resolver=dispatch_resolver,
        )
        for s in specs
        if s.name != BATCH_TOOL_NAME
    ]
    batch_spec = next((s for s in specs if s.name == BATCH_TOOL_NAME), None)
    if batch_spec is None:
        return built
    handlers = {t.name: t.handler.scigent_registry_handler for t in built}
    batch_tool = _make_batch_tool(
        batch_spec, handlers, decide_tool=decide_tool, dispatch_resolver=dispatch_resolver, tool_progress=tool_progress
    )
    return [*built, batch_tool]


def build_mcp_server(
    specs: list[ToolSpec],
    *,
    server_name: str = SERVER_NAME,
    extra_tools: list[SdkMcpTool[Any]] | None = None,
    on_guard: Any = None,
    authoritative_session_id: str | None = None,
    active_agent_id: str | None = None,
    tool_cache: Any = None,
    tool_cache_resolver: Any = None,
    tool_events: Any = None,
    on_invocation: Any = None,
    on_result_capture: Any = None,
    tool_cache_bypass: Any = None,
    dispatch_resolver: Any = None,
    decide_tool: DecideTool = None,
    tool_progress: Any = None,
) -> McpSdkServerConfig:
    """Build the in-process ``scigent_tools`` MCP server from the kernel's tool selection.

    Returns an ``McpSdkServerConfig`` to drop into ``ClaudeAgentOptions.mcp_servers``.
    Tools surface to the worker as ``mcp__{server_name}__{spec.name}``.

    ``extra_tools`` (e.g. the ``find_tools``/``request_tool`` meta-tools built by
    ``make_meta_tools``) are appended to the wrap_tool set. Default ``None`` keeps
    the pre-4b behaviour (tools only). ``on_guard`` (optional) is forwarded to the
    wrap_tool content_guard hook (d3); meta-tools are not guarded. ``authoritative_session_id``
    (SOFT-2148) is forwarded to the wrap_tool handlers; the meta-tools (``find_tools``/``request_tool``)
    instead bind the sid via ``WorkerSession._run_tool_on_behalf``. ``tool_cache`` + ``tool_events``
    (k4, SOFT-1721; both optional/None) are forwarded to the wrap_tool handlers so the worker seam caches
    results + buffers a ToolEvent per call; the meta-tools (find_tools/request_tool) do not participate —
    request_tool executes on-behalf via ``WorkerSession._run_tool_on_behalf``, which caches/buffers there.

    ``dispatch_resolver`` (wave 2, ``dispatch_binding.DispatchResolver``; default ``None``): one server
    serves several callers (a persistent host's turns, a fan-out process's children); every wrap_tool
    call resolves its caller's ``DispatchContext`` per call and is refused when unresolved. Build the
    ``extra_tools`` meta-tools with the same resolver (``make_meta_tools(..., dispatch_resolver=)``,
    ``_make_expand_tool(..., dispatch_resolver=)``). ``None`` is byte-identical to wave 1.

    ``decide_tool`` / ``tool_progress``: the build-time permission path ``batch`` decides each call
    with and its live-progress callback (see :func:`tools_to_sdk_tools`).
    """
    from claude_agent_sdk import create_sdk_mcp_server

    tools = tools_to_sdk_tools(
        specs,
        on_guard=on_guard,
        authoritative_session_id=authoritative_session_id,
        active_agent_id=active_agent_id,
        tool_cache=tool_cache,
        tool_cache_resolver=tool_cache_resolver,
        tool_events=tool_events,
        on_invocation=on_invocation,
        on_result_capture=on_result_capture,
        tool_cache_bypass=tool_cache_bypass,
        dispatch_resolver=dispatch_resolver,
        decide_tool=decide_tool,
        tool_progress=tool_progress,
    ) + list(extra_tools or [])
    return create_sdk_mcp_server(name=server_name, tools=tools)

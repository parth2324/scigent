"""Web search & fetch via Tavily — read-only by construction.

Ported from peeks' first-party tavily_mcp.py: a thin urllib wrapper over the Tavily REST
API (search + extract). No SDK/npm dependency. The key travels in the Authorization: Bearer
header (never a URL/query string). ``web_fetch`` is restricted to a URL a prior ``web_search``
surfaced **in the same session**, so a page can't steer the agent into fetching an arbitrary
endpoint (Tavily fetches server-side, so a network allowlist alone wouldn't bound the
destination — this provenance guard does), and — since the daemon multiplexes many
sessions/users in one process (SOFT-2107) — one session cannot fetch a URL another only
surfaced.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections import OrderedDict
from typing import Any, Literal

from scigent.bio_tools.wrap import bio_tool
from scigent.credentials.resolve import CredentialNotFound, resolve_tavily_key
from scigent.kernel.session_context import get_active_session_id
from scigent.kernel.suspension import current_brief_context

_SEARCH_URL = "https://api.tavily.com/search"
_EXTRACT_URL = "https://api.tavily.com/extract"

# Per-session provenance guard (SOFT-2107). ``web_search`` records the URLs it surfaces under the
# CURRENT session id; ``web_fetch`` only extracts a URL recorded under the SAME session. The session
# id comes from the active-session ContextVar (``scigent.kernel.session_context``), which is set once
# per turn and reaches tool threads on both worker backends. FAIL CLOSED on an empty session id:
# ``web_search`` records nothing and ``web_fetch`` refuses, so a path that never established a
# session can't silently share a global bucket (which is exactly the cross-session hole this fixes).
#
# The store is a two-level LRU: session_id -> ordered set of URLs (an ``OrderedDict`` used as an
# insertion/``move_to_end``-ordered set; the value is always ``None``). Both levels are bounded and
# drop-oldest: a session is moved to the warm end each time it records a URL (so a live conversation
# is never evicted out from under itself by unrelated traffic), and a re-surfaced URL is moved to the
# warm end too. All access is guarded by ``_seen_lock`` because the store is a process-global mutated
# from parallel tool-dispatch threads and concurrent daemon sessions — the old bare ``set.add`` was
# effectively atomic, but the compound ``OrderedDict`` LRU operations are not.
_MAX_SESSIONS = 512
_MAX_URLS_PER_SESSION = 512
_seen_lock = threading.Lock()
_seen_urls_by_session: OrderedDict[str, OrderedDict[str, None]] = OrderedDict()


def _reset_seen_urls_for_tests() -> None:
    """Clear the per-session provenance store (test hatch; mirrors the singleton-reset convention)."""
    with _seen_lock:
        _seen_urls_by_session.clear()


def _record_seen(session_id: str, url: str) -> None:
    """Record ``url`` as fetchable within ``session_id``.

    No-op on an empty ``session_id`` or ``url`` — an unset session must not populate a shared
    bucket (fail closed). LRU-touches the session so an active conversation stays warm.
    """
    if not session_id or not url:
        return
    with _seen_lock:
        bucket = _seen_urls_by_session.get(session_id)
        if bucket is None:
            bucket = OrderedDict()
            _seen_urls_by_session[session_id] = bucket
        _seen_urls_by_session.move_to_end(session_id)  # LRU: the active session is never the eviction victim
        bucket[url] = None
        bucket.move_to_end(url)
        while len(bucket) > _MAX_URLS_PER_SESSION:
            bucket.popitem(last=False)
        while len(_seen_urls_by_session) > _MAX_SESSIONS:
            _seen_urls_by_session.popitem(last=False)


def _is_seen(session_id: str, url: str) -> bool:
    """Was ``url`` surfaced by a ``web_search`` in ``session_id``? Empty id → ``False`` (fail closed)."""
    if not session_id:
        return False
    with _seen_lock:
        bucket = _seen_urls_by_session.get(session_id)
        if bucket is None or url not in bucket:
            return False
        # LRU: a successful fetch re-warms the SESSION (not the URL within it) so a read-heavy
        # conversation isn't evicted out from under itself by unrelated recording traffic
        # (SOFT-2107 review F3). URL order stays record-order — within-session URL eviction is
        # insertion-based, which the URL-cap tests rely on.
        _seen_urls_by_session.move_to_end(session_id)
        return True


def _post(url: str, payload: dict[str, Any]) -> dict:
    """POST a JSON body with the Bearer key. Read-only by construction (search/extract only)."""
    try:
        key = resolve_tavily_key()
    except CredentialNotFound as exc:
        return {"error": str(exc)}
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return {"error": f"Tavily HTTP {exc.code}: {exc.read().decode()[:200]}"}
    except Exception as exc:  # noqa: BLE001 — network / parse
        return {"error": f"Tavily request failed: {exc}"}
    if not isinstance(data, dict):
        # A non-object body (e.g. a bare JSON list) would otherwise blow up the callers' .get().
        return {"error": f"Tavily returned a non-object response ({type(data).__name__})."}
    return data


@bio_tool()
def web_search(
    query: str,
    max_results: int = 5,
    search_depth: Literal["basic", "advanced"] = "basic",
    time_range: Literal["day", "week", "month", "year"] | None = None,
) -> dict:
    """Search the web; return {answer, results:[{title,url,content}]}.

    Advanced search is restricted to a dispatch bound to the analyst persona (deep web pass); callers may
    request less authority with basic search but cannot promote themselves through tool arguments.
    """
    if not isinstance(query, str) or not query.strip():
        return {"error": "query must be a non-empty string."}
    # Validate max_results as a genuine integer: reject bool (True/False are ints in Python) and
    # non-integral / non-finite floats (1.9, inf, nan) rather than silently truncating them; a clean
    # int-valued str ("3") or float (3.0) is still accepted. (SOFT-2107 review F2.)
    if isinstance(max_results, bool) or (isinstance(max_results, float) and not max_results.is_integer()):
        return {"error": "max_results must be an integer."}
    try:
        n_results = int(max_results)
    except (TypeError, ValueError, OverflowError):
        return {"error": "max_results must be an integer."}
    if search_depth not in ("basic", "advanced"):
        return {"error": "search_depth must be one of: basic, advanced."}
    if time_range not in (None, "day", "week", "month", "year"):
        return {"error": "time_range must be one of: day, week, month, year, or omitted."}
    if search_depth == "advanced":
        context = current_brief_context()
        if context is None or context.active_agent_id != "analyst":
            return {"error": "search_depth='advanced' is restricted to the analyst persona."}

    payload = {
        "query": query,
        "max_results": max(1, min(n_results, 20)),
        "search_depth": search_depth,
        "include_answer": True,
    }
    if time_range is not None:
        payload["time_range"] = time_range
    data = _post(_SEARCH_URL, payload)
    if "error" in data:
        return data
    raw = data.get("results")
    raw = raw if isinstance(raw, list) else []
    results = [
        {"title": r.get("title"), "url": r.get("url"), "content": r.get("content")} for r in raw if isinstance(r, dict)
    ]
    session_id = get_active_session_id()
    for r in results:
        # Only a non-empty STRING URL is recorded: a malformed Tavily result (e.g. a list-typed url)
        # is skipped rather than raising mid-loop, which would leave an earlier valid URL authorized
        # under a search that then reports {ok:false} (SOFT-2107 review F1).
        if isinstance(r["url"], str) and r["url"]:
            _record_seen(session_id, r["url"])
    return {"answer": data.get("answer"), "results": results}


@bio_tool()
def web_fetch(url: str, **kwargs) -> dict:
    """Extract one page's text. Restricted to a prior web_search result URL (this session)."""
    if not isinstance(url, str) or not url.strip():
        return {"error": "url must be a non-empty string."}
    if not _is_seen(get_active_session_id(), url):
        return {
            "error": (
                "web_fetch only reads a URL returned by a prior web_search this session "
                "(arbitrary-URL fetch is disabled). Run web_search first, then fetch a result."
            )
        }
    data = _post(_EXTRACT_URL, {"urls": [url]})
    if "error" in data:
        return data
    results = data.get("results") or []
    if not results or not isinstance(results, list) or not isinstance(results[0], dict):
        return {"error": f"No content extracted for {url}.", "failed": data.get("failed_results")}
    return {"url": results[0].get("url", url), "content": results[0].get("raw_content", "")}

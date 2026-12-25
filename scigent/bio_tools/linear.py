"""In-chat Linear ticket filing (SOFT-2861): one GraphQL ``issueCreate`` per call.

The model supplies ONLY prose (``title``/``body``/``kind``). The destination — team, project,
label ids — is pinned server-side on ``ScigentConfig`` (there is no tool argument, brief key, or
delegation parameter that reaches it), and the reporter is resolved from the active session
server-side. A caller that tries to set a destination is REFUSED, not ignored: silently dropping
``team_id=…`` would let the model believe it filed somewhere it did not.

Transport follows ``scigent.bio_tools.web``: one stdlib ``urllib`` POST, no SDK. Two deliberate
differences, each called out at its site:

- **No retries.** The shared ``request_json`` helper defaults to ``retries=2``, which is correct
  for reads and wrong for a non-idempotent ``issueCreate`` — a response lost after the server
  committed would file the ticket twice (spec D9).
- **Raw ``Authorization`` header, not ``Bearer``.** Linear personal API keys are sent bare; only
  OAuth access tokens take the prefix. This is the single most likely silent 401 in this change.

Every failure return in this module is a bare ``{"error": ...}`` — ``@bio_tool`` (``wrap.py``) is
what adds ``ok: False`` before the model sees it. The manifest and the ``report_issue`` skill
describe that POST-normalization ``{ok, ...}`` shape, which is the contract the model actually
gets, not this module's own return values (FIX-10).
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any

from scigent.bio_tools.wrap import bio_tool
from scigent.config import ScigentConfig
from scigent.credentials.resolve import CredentialNotFound, resolve_linear_key
from scigent.kernel.session_context import get_active_session_id
from scigent.state.db import get_state_db

_GRAPHQL_URL = "https://api.linear.app/graphql"
_MAX_TITLE_CHARS = 200
_MAX_BODY_CHARS = 4000
_KINDS = ("bug", "feature")
# FIX-6 (fix round 1), hardened R2-2 (fix round 2): the footer is the ONLY authentic attribution
# channel (the Linear creator is the shared bot key), so `reporter`/`session_id` are neutralized
# before they land in `_footer()`. Two DIFFERENT treatments, deliberately not one:
# - Control/line-break/bidi characters are STRIPPED (ASCII C0, DEL, plus U+0085 NEL, U+2028 LINE
#   SEPARATOR, U+2029 PARAGRAPH SEPARATOR, and the bidi marks/overrides/isolates) — a Unicode-aware
#   renderer treats these as line breaks or direction changes, and none has a legitimate role in an
#   identity string, so deleting them is lossless.
# - Markdown/HTML-active punctuation is ESCAPED (backslash-prefixed), not deleted: R2-2 found FIX-6
#   silently corrupting a legitimate `jane_doe@tahoebio.ai` into `janedoe@tahoebio.ai` by stripping
#   the underscore. CommonMark backslash-escapes every character in this set, so the escaped form
#   still renders as one plain attribution line while the original character survives the round trip.
_CONTROL_CHARS_RE = re.compile("[\x00-\x1f\x7f  ‎‏؜‪-‮⁦-⁩]")
_MARKDOWN_ESCAPE_RE = re.compile(r"[`*_\[\]\\<>]")
_ISSUE_CREATE = (
    "mutation FileIssue($input: IssueCreateInput!) { "
    "issueCreate(input: $input) { success issue { id identifier url title } } }"
)


def _post_graphql(query: str, variables: dict[str, Any], *, key: str) -> dict:
    """POST one GraphQL operation to Linear. The ONLY egress site — tests patch here.

    Raw ``Authorization`` key (spec D9 — see module docstring), 20 s timeout, no retries.
    Transport-level failures normalize to ``{"error": …}``; a GraphQL-level ``errors[]`` body is
    a valid response and is returned for the caller to map.
    """
    req = urllib.request.Request(
        _GRAPHQL_URL,
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Content-Type": "application/json", "Authorization": key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode()[:200]
        except Exception:  # noqa: BLE001 — non-UTF-8/unreadable body must not escape this handler
            detail = "<error body unreadable>"
        if 500 <= exc.code < 600:
            # A 5xx can follow a proxy/upstream fault AFTER Linear already committed the write
            # (FIX-2b) — same ambiguous, do-not-retry discipline as amendment A7 below, not the
            # definitive "not filed" wording that only holds for 4xx.
            return {
                "error": (
                    f"Linear HTTP {exc.code}: {detail}. The ticket may have been filed anyway — "
                    "do NOT retry this call; check the Tarabot Feedback project in Linear first."
                )
            }
        # 4xx: a definitive server response — the ticket was NOT filed. Safe to retry after fixing
        # the cause, so no may-have-been-filed caveat here.
        return {"error": f"Linear HTTP {exc.code}: {detail}"}
    except Exception as exc:  # noqa: BLE001 — timeout / reset / parse: AMBIGUOUS outcome
        # Amendment A7: the request may have reached Linear and committed before the response
        # was lost, so a blind retry can double-file. Say so.
        return {
            "error": (
                f"Linear request failed: {exc}. The ticket may have been filed anyway — "
                "do NOT retry this call; check the Tarabot Feedback project in Linear first."
            )
        }
    if not isinstance(data, dict):
        return {"error": f"Linear returned a non-object response ({type(data).__name__})."}
    return data


def _label_id_for(kind: str, cfg: ScigentConfig) -> str:
    """Map ``kind`` to its pinned label id. ``kind`` is validated against ``_KINDS`` before this
    is called, so there is no branch where a label id is absent at egress time (spec D3)."""
    return {"bug": cfg.linear_label_id_bug, "feature": cfg.linear_label_id_feature}[kind]


def _reporter(session_id: str) -> str | None:
    """Resolve the session owner's identity string (``users.name``) — the authed OIDC email under
    web auth, or the ``"local"`` sentinel when auth is off. ``None`` when the session id has no
    row. Tests patch here; ``get_profile()`` is deliberately NOT used (process-global — in the
    multi-session daemon it would attribute one user's report to whoever booted the process)."""
    return get_state_db().get_session_owner(session_id)


def _neutralize_footer_value(value: str) -> str:
    """Strip control/line-break/bidi characters and escape markdown-active punctuation so a
    hostile reporter name or session id cannot inject a fake attribution line or break out of the
    footer's italic/code-span wrapping, while a legitimate character (an email's ``_``) survives
    the round trip (FIX-6, hardened R2-2)."""
    stripped = _CONTROL_CHARS_RE.sub("", value)
    return _MARKDOWN_ESCAPE_RE.sub(lambda m: "\\" + m.group(0), stripped)


def _footer(reporter: str, session_id: str) -> str:
    safe_reporter = _neutralize_footer_value(reporter)
    safe_session_id = _neutralize_footer_value(session_id)
    return f"\n\n---\n_Filed from SCIGENT chat · reporter: {safe_reporter} · session: `{safe_session_id}`_"


@bio_tool()
def linear_file_issue(title: str, body: str, kind: str = "bug", **kwargs: Any) -> dict:
    """File a bug report or feature request about SCIGENT into Linear (Tarabot Feedback project).

    The destination (team, project, label) is fixed in server config — you cannot choose it and
    must not try. ``title`` ≤ 200 chars, ``body`` ≤ 4000 chars; write your own summary, never a
    pasted transcript. The reporter and session id are appended by the tool, not by you.
    """
    # Every refusal below precedes any network call — steps 1-6 are the entire fail-closed
    # surface and none of them can reach ``_post_graphql``.
    if kwargs:
        return {
            "error": (
                "linear_file_issue takes only title/body/kind. The destination (team, project, "
                "label) is pinned in server config and cannot be set by a caller. Rejected: "
                f"{sorted(kwargs)}"
            )
        }
    if kind not in _KINDS:
        return {"error": f"kind must be one of {list(_KINDS)}; got {kind!r}."}
    title = title.strip()
    if not title:
        return {"error": "title is empty after stripping."}
    if len(title) > _MAX_TITLE_CHARS:
        return {
            "error": (
                f"title is {len(title)} characters after stripping; the cap is {_MAX_TITLE_CHARS}. "
                "Summarize harder — a truncated title still files a misleading ticket."
            )
        }
    body = body.strip()
    if not body:
        return {"error": "body is empty after stripping."}
    if len(body) > _MAX_BODY_CHARS:
        return {
            "error": (
                f"body is {len(body)} characters after stripping; the cap is {_MAX_BODY_CHARS}. "
                "Summarize — the bound exists because the body goes verbatim to Linear."
            )
        }
    session_id = get_active_session_id()
    if not session_id:
        # An empty id means the value was never set on this path (session_context.py:22-24).
        return {"error": "cannot attribute this report to a session; refusing to file anonymously."}
    reporter = _reporter(session_id)
    if reporter is None:
        return {"error": "cannot attribute this report to a session owner; refusing to file anonymously."}
    try:
        key = resolve_linear_key()
    except CredentialNotFound as exc:
        return {"error": str(exc)}
    cfg = ScigentConfig.from_env()
    variables = {
        "input": {
            "title": title,
            "description": body + _footer(reporter, session_id),
            "teamId": cfg.linear_team_id,
            "projectId": cfg.linear_project_id,
            "labelIds": [_label_id_for(kind, cfg)],
        }
    }
    data = _post_graphql(_ISSUE_CREATE, variables, key=key)
    if "error" in data:
        return {"error": data["error"]}
    errors = data.get("errors")
    if errors:
        first = errors[0] if isinstance(errors, list) and errors else errors
        message = first.get("message", first) if isinstance(first, dict) else first
        return {"error": f"Linear issueCreate failed: {message}"}
    payload = (data.get("data") or {}).get("issueCreate") or {}
    if not payload.get("success"):
        return {"error": "Linear issueCreate returned success=false without an error message."}
    issue = payload.get("issue") or {}
    identifier = (issue.get("identifier") or "").strip()
    url = (issue.get("url") or "").strip()
    if not identifier or not url:
        # FIX-1 (fix round 1): success=true with no usable issue reference is a false success —
        # Linear may have committed the write, but there is nothing to verify or hand the user.
        # A7 ambiguous-outcome wording: say the ticket may exist, do not report it as filed.
        return {
            "error": (
                "Linear reported success but returned no usable ticket reference "
                "(missing identifier/url). The ticket may exist — check the Tarabot Feedback "
                "project in Linear before retrying; do NOT file it again blindly."
            )
        }
    # A11: no `project` key — the mutation does not request one and config holds only an id;
    # the skill's own text owns the user-facing project name.
    return {
        "ok": True,
        "identifier": identifier,
        "url": url,
        "title": issue.get("title"),
        "kind": kind,
    }

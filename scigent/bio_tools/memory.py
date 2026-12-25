"""Agent-callable memory tool over the scoped facts store (spec §3).

A single ``memory(action, ...)`` bio_tool: add / supersede / retract / confirm / pin / unpin /
search / list. Thin layer — validation, ``fact_id`` resolution, and dispatch to
StateDB (e2) / ``search_memory`` (the reranker). Returns JSON strings, the skill_manage
convention. Partition comes from the active LocalProfile; the DB from the singleton.

THE PREF DOOR (scope="user"): the memory tool is the SOLE explicit door for standing user
preferences. The LLM sees the active prefs in USER.md as ``[u<id>] content (age)``, so when
it records a pref it can flag how the new pref relates to the ones already there by copying
the complete handle.

WRITE FLOW (SOFT-2090 [u6], simplified in u4): a user-scoped pref write calls
``reconcile_user_prefs`` synchronously (validate + apply_pref_ops → DB). The ack is
immediate. The writer's own next turn (which re-assembles the system prompt from the DB)
will see the pref; within the same turn the transcript already contains the user's stated
preference, so the model can act on it immediately.

Find-then-act contract (project facts): the agent discovers a fact's ``[p<id>]`` handle
either from a ``search`` result or from a ``<memory-context>`` block injected on the turn,
then copies it verbatim into ``id``. ``search`` is token-FTS — lexical overlap, order-independent, no
stemming or semantics — so a fact remembered by gist is re-findable as long as the query
reuses some of its actual words; ``fact_id`` then makes the edit exact. (No substring locator:
a short fragment is non-unique once facts accumulate, and it can't resolve a reworded recall
the way token overlap can.)
"""

from __future__ import annotations

import json
import logging
from typing import Any, Literal

from scigent.bio_tools.wrap import bio_tool
from scigent.kernel.content_guard import guard_memory_content
from scigent.kernel.session_context import get_active_session_id
from scigent.memory.handles import MemoryNamespace, format_memory_handle, parse_memory_handle
from scigent.memory.retrieval import search_memory
from scigent.profile import get_profile
from scigent.state.db import NonCitableProjectMemorySource, NonCitableStateUnavailable, get_state_db
from scigent.state.pref_ops import normalize_category

logger = logging.getLogger(__name__)


def _err(msg: str) -> str:
    return json.dumps({"ok": False, "error": msg})


def _project_memory_refusal(exc: NonCitableProjectMemorySource) -> str:
    return json.dumps(
        {
            "ok": False,
            "error": "unrecorded_source",
            "stored": False,
            "child_session_ids": list(exc.child_session_ids),
            "hint": "Project-memory write withheld: its delegated source is not incorporated and is non-citable.",
        }
    )


def _project_memory_state_unavailable() -> str:
    return json.dumps(
        {
            "ok": False,
            "error": "unrecorded_source_state_unavailable",
            "stored": False,
            "hint": "Project-memory write withheld because delegated source state could not be verified.",
        }
    )


def _parse_source_child_session_ids(value: Any) -> tuple[list[str], str | None]:
    if value is None:
        return [], None
    if not isinstance(value, list) or not value:
        return [], _err("source_child_session_ids must be a non-empty list of unique session ids when supplied")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        return [], _err("source_child_session_ids must contain only non-empty strings")
    normalized = [item.strip() for item in value]
    if len(set(normalized)) != len(normalized):
        return [], _err("source_child_session_ids must contain unique session ids")
    return normalized, None


# Per-action result caps for the shared ``k`` field: ``search`` wants a tight top-k,
# ``list`` wants browse breadth. ``k`` is nullable so an unset call takes the action's
# own default rather than a single shared one.
_SEARCH_DEFAULT_K = 5
_LIST_DEFAULT_K = 50


def _resolve_k(k: int | None, default: int) -> tuple[int | None, str | None]:
    """Resolve the result cap. ``None`` → the action's default; a negative ``k`` →
    a structured ``{ok:false}`` error string (never a raise, never an opaque
    Postgres ``LIMIT must not be negative`` — SOFT-2105). ``k == 0`` is a valid
    ``LIMIT 0`` no-op and passes through unchanged. Returns ``(k, None)`` or
    ``(None, error_json)``.
    """
    if k is None:
        return default, None
    if k < 0:
        return None, _err("k must be a non-negative integer")
    return k, None


def _project_fact(row: dict) -> dict:
    """Whitelisted project-memory projection — keeps internal columns out of model context.
    ``pinned`` appears only on a pinned fact."""
    fact = {
        "content": f"{format_memory_handle('p', row['id'])} {row['content']}",
        "category": row.get("category"),
        "scope": row.get("scope"),
    }
    if row.get("pinned"):
        fact["pinned"] = True
    return fact


def _project_pref(row: dict) -> dict:
    """Whitelisted user-pref projection for list action."""
    return {
        "content": f"{format_memory_handle('u', row['id'])} {row['content']}",
        "category": row.get("category"),
        "scope": "user",
    }


def _apply_pref_ops(ops: list[dict], *, user_id: int, source_project_id: int) -> dict:
    """Persist ``ops`` synchronously via ``reconcile_user_prefs`` (validate + apply_pref_ops → DB).
    Returns the result dict (counts + id lists). Fully fail-open — never raises; returns empty result
    on failure."""
    db = get_state_db()

    try:
        from scigent.kernel.bg_review import reconcile_user_prefs  # noqa: PLC0415 — deferred, avoids import cycle

        return reconcile_user_prefs(
            state_db=db,
            user_id=user_id,
            ops=ops,
            source_project_id=source_project_id,
        )
    except Exception:  # noqa: BLE001 — reconcile is already fail-open; belt-and-suspenders
        logger.warning("pref persist failed (user_id=%s, %d ops)", user_id, len(ops), exc_info=True)
        return {}


def _id(raw: Any, *, expected_namespace: MemoryNamespace) -> int | None:
    """Resolve one model-supplied handle within the action path's known namespace."""
    return parse_memory_handle(raw, expected_namespace=expected_namespace)


def _coerce_relations(relations: Any) -> tuple[list[dict], str | None]:
    """Normalize the LLM's ``relations`` arg to the locked op shape
    ``[{"verb": "supersede"|"contradict"|"confirm", "handle": <int>}, ...]``.

    ``relations`` may arrive as a JSON string (tool-call args are often stringified) or a list.
    Returns ``(clean_relations, None)`` or ``([], error_json)``. Each relation must carry a known
    verb plus an ``id`` or ``handle`` that resolves to a positive user-preference row id,
    including canonical ``[uN]`` and legacy ``uN`` strings. Cleaned relations store that integer
    under ``handle``. A malformed relation is a guided error, not a silent drop — the whole point
    of the door is that the LLM's stated linkage is honored."""
    if relations is None or relations == "":
        return [], None
    if isinstance(relations, str):
        try:
            relations = json.loads(relations)
        except (json.JSONDecodeError, ValueError):
            return [], _err("relations must be a list of {verb, id} objects (or a JSON string of one)")
    if not isinstance(relations, list):
        return [], _err("relations must be a list of {verb, id} objects")
    clean: list[dict] = []
    for rel in relations:
        if not isinstance(rel, dict):
            return [], _err("each relation must be a {verb, id} object")
        verb = rel.get("verb")
        if verb not in ("supersede", "contradict", "confirm"):
            return [], _err("relation verb must be one of 'supersede', 'contradict', 'confirm'")
        handle = _id(rel.get("id") or rel.get("handle"), expected_namespace="u")
        if handle is None:
            return [], _err("relation id must be an existing preference's complete [uN] handle from USER.md")
        clean.append({"verb": verb, "handle": handle})
    return clean, None


def _load_fact(
    db: Any, row_id: int | None, *, user_id_int: int, project_id_int: int, owned: bool
) -> tuple[dict | None, str | None]:
    """Fetch a project fact by id, enforcing the visibility boundary (and ownership if ``owned``).
    Returns ``(fact, None)`` or ``(None, error_json)``."""
    if row_id is None:
        return None, _err("id is required (copy a [pN] handle from search or memory context)")
    handle = format_memory_handle("p", row_id)
    fact = db.get_visible_project_memory(row_id, user_id_int=user_id_int, project_id_int=project_id_int)
    if fact is None:
        return None, _err(f"no fact {handle} visible in this project")
    if owned and fact.get("user_id") != user_id_int:
        return None, _err(f"fact {handle} belongs to another user — you can only edit your own facts")
    return fact, None


@bio_tool()
def memory(
    action: Literal["add", "supersede", "retract", "confirm", "pin", "unpin", "search", "list"],
    content: str = "",
    query: str = "",
    id: int | str | None = None,
    relations: Any = None,
    # scope determines storage site: 'project' = project facts store, 'user' = user_prefs.
    # 'global' (cross-user) is removed under single-user infra — the app write-guard
    # (_FACT_SCOPES) rejects it. Re-enable when multi-user partitions land (SOFT-1327).
    scope: Literal["project", "user"] = "project",
    category: str = "general",
    k: int | None = None,
    source_child_session_ids: list[str] | None = None,
) -> str:
    """Dispatch a memory action. Returns a JSON result string.

    STANDING PREFERENCES (scope="user") — the SOLE explicit door for how the user wants you to work.
    Record ANY durable preference — tone, style, format, language, workflow, what to avoid — the moment
    it is stated, even casually and without "remember this". Durable facts about the user, corrections,
    and frustrations are directives too. Act in the turn it is stated, not at session end. You see the
    active prefs in USER.md as ``[u<id>] content (age)``.

    With ``scope="user"``, ``action="retract"`` / ``action="confirm"`` act on ONE existing pref
    by copying its complete ``[u<id>]`` handle from USER.md: ``retract`` forgets it; ``confirm``
    reinforces it. Both take ``id`` and return ``{"routed": "user_prefs", "accepted": true}``.
    ``confirm`` has no project analog; remove a project fact with ``action="retract"``,
    ``scope="project"``, and its copied ``[p<id>]`` handle.

    A user-scoped write calls ``reconcile_user_prefs`` synchronously; the DB write completes before
    the tool returns. The user's stated preference is already in the transcript for this session; the
    next sys-prompt assembly (which re-reads prefs from DB) will see the new pref.

    PROJECT FACTS (scope="project") — record proactively whenever you learn a decision,
    convention, constraint, env detail, or domain fact about the project that will matter
    again, even without being asked. Mutable task or lifecycle state belongs to its
    authoritative subsystem, not project memory. Returns a ``[p<id>]`` handle on add.
    """
    profile = get_profile()
    db = get_state_db()
    user_id_int, project_id_int = profile.user_id_int, profile.project_id_int

    # ---- retract: scope='user' → user pref; scope='project' → project fact ----
    if action == "retract":
        if scope == "user":
            h = _id(id, expected_namespace="u")
            if h is None:
                return _err("retract id with scope='user' needs a complete [uN] handle copied from USER.md")
            op = {"verb": "retract", "handle": h}
            result = _apply_pref_ops([op], user_id=user_id_int, source_project_id=project_id_int)
            resp: dict[str, Any] = {"ok": True, "routed": "user_prefs", "action": "retract", "accepted": True}
            if result.get("retracted_ids"):
                resp["retracted"] = result["retracted_ids"]
            return json.dumps(resp)
        row_id = _id(id, expected_namespace="p")
        if row_id is None:
            return _err("retract needs an id")
        fact, err = _load_fact(db, row_id, user_id_int=user_id_int, project_id_int=project_id_int, owned=True)
        if err is not None:
            return err
        if not db.remove_project_memory(fact["id"]):
            return _err(f"fact {format_memory_handle('p', fact['id'])} no longer exists")
        return json.dumps({"ok": True, "id": format_memory_handle("p", fact["id"]), "action": "retract"})

    # ---- pin / unpin: project facts only (standing for the L5 prompt layer) ----
    if action in ("pin", "unpin"):
        if scope != "project":
            return _err(f"{action} applies to project facts only (scope='project')")
        fact, err = _load_fact(
            db,
            _id(id, expected_namespace="p"),
            user_id_int=user_id_int,
            project_id_int=project_id_int,
            owned=True,
        )
        if err is not None:
            return err
        pinned = action == "pin"
        if not db.set_project_memory_pinned(fact["id"], pinned=pinned):
            return _err(f"fact {format_memory_handle('p', fact['id'])} no longer exists")
        return json.dumps({"ok": True, "id": format_memory_handle("p", fact["id"]), "action": action, "pinned": pinned})

    # ---- confirm: user prefs only (no project analog) ----
    if action == "confirm":
        h = _id(id, expected_namespace="u")
        if h is None:
            return _err("confirm id needs a complete [uN] handle copied from USER.md")
        op = {"verb": "confirm", "handle": h}
        result = _apply_pref_ops([op], user_id=user_id_int, source_project_id=project_id_int)
        resp: dict[str, Any] = {"ok": True, "routed": "user_prefs", "action": "confirm", "accepted": True}
        if result.get("confirmed_ids"):
            resp["confirmed"] = result["confirmed_ids"]
        return json.dumps(resp)

    if action == "add":
        if not content.strip():
            return _err("content is required for action 'add'")
        try:
            _guard = guard_memory_content(content)
            if not _guard.cleaned.strip():
                # Containment, not refusal (locked decision d): the content was entirely an
                # injection/secret payload. Report a contained no-op (ok:true), not an error.
                return json.dumps(
                    {
                        "ok": True,
                        "stored": False,
                        "note": "content was entirely flagged as unsafe and neutralized "
                        f"({', '.join(f.finding_id for f in _guard.findings)}); nothing was stored",
                    }
                )
            if scope == "user":
                # A user-scoped add is a personal PREFERENCE. Synchronous DB write via
                # reconcile_user_prefs (validate + apply_pref_ops → DB); the op carries content +
                # category + the LLM's stated linkage BY HANDLE; reconcile owns dedup/apply.
                rels, rel_err = _coerce_relations(relations)
                if rel_err is not None:
                    return rel_err
                # category is the user_prefs taxonomy, a different axis than the project/global
                # `category`; coerce the caller's category to a valid category (mislabeled/blank/
                # cased → "preference") via the SINGLE shared policy source so the op the
                # registry/reconcile sees matches what AddOp/u4/the DB would produce.
                category = normalize_category(category)
                op: dict[str, Any] = {"verb": "add", "content": _guard.cleaned, "category": category}
                if rels:
                    op["relations"] = rels
                result = _apply_pref_ops([op], user_id=user_id_int, source_project_id=project_id_int)
                resp = {"ok": True, "routed": "user_prefs", "accepted": True}
                if result.get("added_ids"):
                    resp["added"] = result["added_ids"]
                if result.get("retracted_ids"):
                    resp["retracted"] = result["retracted_ids"]
                if result.get("confirmed_ids"):
                    resp["confirmed"] = result["confirmed_ids"]
                return json.dumps(resp)
            sources, source_err = _parse_source_child_session_ids(source_child_session_ids)
            if source_err is not None:
                return source_err
            caller_session_id = get_active_session_id()
            if not caller_session_id:
                return _project_memory_state_unavailable()
            new_id, created = db.get_or_create_project_memory_admitted(
                content=_guard.cleaned,
                caller_session_id=caller_session_id,
                source_child_session_ids=sources,
                user_id_int=user_id_int,
                project_id_int=project_id_int,
                scope=scope,
                category=category,
            )
        except NonCitableProjectMemorySource as exc:
            return _project_memory_refusal(exc)
        except NonCitableStateUnavailable:
            return _project_memory_state_unavailable()
        except ValueError as exc:
            return _err(str(exc))
        return json.dumps({"ok": True, "id": format_memory_handle("p", new_id), "deduped": not created})

    if action == "search":
        if not query.strip():
            return _err("query is required for action 'search'")
        k_eff, err = _resolve_k(k, _SEARCH_DEFAULT_K)
        if err is not None:
            return err
        hits = search_memory(query, user_id_int=user_id_int, project_id_int=project_id_int, k=k_eff)
        results = [{**_project_fact(h), "score": round(float(h.get("score", 0.0)), 4)} for h in hits]
        return json.dumps({"ok": True, "count": len(results), "results": results})

    if action == "list":
        if scope not in ("project", "user"):
            return _err("scope is required for action 'list': 'project' or 'user'")
        k_eff, err = _resolve_k(k, _LIST_DEFAULT_K)
        if err is not None:
            return err
        if scope == "user":
            rows = db.list_user_prefs(user_id=user_id_int)
            results = [_project_pref(r) for r in (rows[:k_eff] if k_eff is not None else rows)]
            return json.dumps({"ok": True, "count": len(results), "results": results})
        facts = db.list_project_memory(user_id_int=user_id_int, project_id_int=project_id_int, limit=k_eff)
        results = [_project_fact(f) for f in facts]
        return json.dumps({"ok": True, "count": len(results), "results": results})

    if action == "supersede":
        if not content.strip():
            return _err("content is required for action 'supersede'")
        if scope == "user":
            h = _id(id, expected_namespace="u")
            if h is None:
                return _err("supersede id with scope='user' needs a complete [uN] handle copied from USER.md")
            rels, rel_err = _coerce_relations([{"verb": "supersede", "handle": h}])
            if rel_err is not None:
                return rel_err
            category = normalize_category(category)
            try:
                _guard = guard_memory_content(content)
                if not _guard.cleaned.strip():
                    return json.dumps(
                        {
                            "ok": True,
                            "stored": False,
                            "note": "content was entirely flagged as unsafe and neutralized; nothing was stored",
                        }
                    )
            except ValueError as exc:
                return _err(str(exc))
            op: dict[str, Any] = {"verb": "add", "content": _guard.cleaned, "category": category, "relations": rels}
            result = _apply_pref_ops([op], user_id=user_id_int, source_project_id=project_id_int)
            resp: dict[str, Any] = {"ok": True, "routed": "user_prefs", "accepted": True}
            if result.get("added_ids"):
                resp["added"] = result["added_ids"]
            if result.get("retracted_ids"):
                resp["retracted"] = result["retracted_ids"]
            return json.dumps(resp)
        fact, err = _load_fact(
            db,
            _id(id, expected_namespace="p"),
            user_id_int=user_id_int,
            project_id_int=project_id_int,
            owned=True,
        )
        if err is not None:
            return err
        try:
            sources, source_err = _parse_source_child_session_ids(source_child_session_ids)
            if source_err is not None:
                return source_err
            _guard = guard_memory_content(content)
            if not _guard.cleaned.strip():
                return json.dumps(
                    {
                        "ok": True,
                        "stored": False,
                        "action": "supersede",
                        "id": format_memory_handle("p", fact["id"]),
                        "note": "replacement content was entirely flagged as unsafe and neutralized "
                        f"({', '.join(f.finding_id for f in _guard.findings)}); fact left unchanged",
                    }
                )
            caller_session_id = get_active_session_id()
            if not caller_session_id:
                return _project_memory_state_unavailable()
            updated = db.update_project_memory_admitted(
                fact["id"],
                caller_session_id=caller_session_id,
                source_child_session_ids=sources,
                content=_guard.cleaned,
            )
        except NonCitableProjectMemorySource as exc:
            return _project_memory_refusal(exc)
        except NonCitableStateUnavailable:
            return _project_memory_state_unavailable()
        except ValueError as exc:
            return _err(str(exc))
        if not updated:
            return _err(f"fact {format_memory_handle('p', fact['id'])} no longer exists")
        return json.dumps({"ok": True, "id": format_memory_handle("p", fact["id"]), "action": "supersede"})

    return _err(f"unknown action {action!r} (expected add/supersede/retract/confirm/pin/unpin/search/list)")


memory.input_schema["properties"]["id"]["description"] = (  # type: ignore[attr-defined]
    "Copy a complete [pN] project-memory or [uN] user-preference handle verbatim from model-visible context."
)
memory.input_schema["properties"]["source_child_session_ids"]["description"] = (  # type: ignore[attr-defined]
    "For project add/supersede, list every delegated child whose incorporated Result grounds the write. "
    "When a NON-CITABLE overlay is active, omitting this field is refused by the server."
)

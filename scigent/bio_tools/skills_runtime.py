"""Runtime tools for skill loading.

When the kernel's system prompt advertises a skill by name + description, the
LLM can call ``load_skill`` to pull the full body. This is the Plan 03 Task 3.4
"invoke" surface in MVP form — no verification, no step parsing, just "give me
the markdown so I can follow it".
"""

from __future__ import annotations

import json
import logging
from typing import Any

from scigent.bio_tools.wrap import bio_tool
from scigent.config import ScigentConfig
from scigent.profile import get_profile
from scigent.profile.role import resolve_role
from scigent.reasoning.skill_load_sink import emit_skill_load
from scigent.skills.index import get_skills_index
from scigent.skills.manage import archive_skill, create_skill, patch_skill, promote_skill
from scigent.skills.scope_sink import current_skill_scope

logger = logging.getLogger(__name__)


def _partition() -> tuple[str, str]:
    """The ``(user_id, project_id)`` these tools read and write (SOFT-3175).

    Every function in this module is a bare ``@bio_tool`` with no session context of its own, so
    the partition is ambient by necessity — the same necessity that makes ``current_skill_scope``
    a ContextVar. ``get_profile()`` returns the profile the kernel published for THIS tool dispatch
    (``set_active_profile`` in ``_invoke_tool``), falling back to the process default outside one.
    This is the identical seam ``bio_tools/memory.py`` and ``bio_tools/search_findings.py`` use,
    and for the identical reason (SOFT-2993): in a gateway the process default belongs to no
    session, so a tool that ignores the binding writes every session's work into project 1.

    Before SOFT-3175 these tools passed NOTHING, taking ``manage``'s ``local``/``default``
    defaults — so ``skill_manage(scope="project")`` filed the skill, and its ``skill_usage`` row,
    into a project the session was not in, where its own project's curator could never see it.
    """
    profile = get_profile()
    return profile.user_id, profile.project_id


def _refusal(available: list[str]) -> dict[str, Any]:
    """The single refusal payload for an out-of-scope OR unknown skill name (SOFT-2286).

    Deliberately **name-independent**: the caller already knows which name it asked for
    (tool results pair by ``tool_use_id``), and letting the payload vary by name would turn
    the refusal path into a roster oracle — ask, then learn from the wording whether the
    name exists. A denied-but-existing name and one that never existed are byte-identical
    here.

    ``available`` carries only names THIS session may load, never the global roster, so a
    refusal cannot disclose a ``DEVELOPER_ONLY`` name (the role escape) or another persona's
    surface. For an empty-scope persona it is exactly ``[]``.

    A **mapping**, not a prose string and not a JSON string: ``wrap.payload_ok`` treats any
    *string* result as success-by-construction — so the old leading-``Error:`` prose recorded
    a refusal as a SUCCESSFUL tool call in ``is_error`` and the LT2-1 ``tool_exec`` trace —
    and it treats a self-encoded JSON string identically. Only a real mapping carrying
    ``ok: False`` reads as a payload failure. ``@bio_tool`` leaves an explicit ``ok``
    untouched.
    """
    return {
        "ok": False,
        "error": "Unknown or out-of-scope skill. This session may load only the skills listed in `available`.",
        "available": sorted(available),
    }


@bio_tool()
def load_skill(name: str) -> str | dict[str, Any]:
    """Return the body of skill ``name``, or a structured refusal.

    **Authorization (SOFT-2286).** Resolution goes through the session's
    :class:`~scigent.skills.scope.SkillScope`, published on a ContextVar by the enclosing turn:
    role exposure (a ``user`` never reads a ``DEVELOPER_ONLY`` skill) then persona
    ``skill_scope``. This tool is a bare ``@bio_tool`` with no session context of its own and
    is reached from four places — api dispatch, the MCP server across its ``to_thread`` hop,
    ``request_tool`` escalation (which re-resolves the spec from the REGISTRY, not the
    kernel's ``_tools_by_name``), and the tool-result cache — so the binding is ambient by
    necessity. See ``scigent/skills/scope_sink.py``.

    **An unpublished context is DENIED**, not passed through — the deliberate inverse of the
    sibling telemetry sink's fail-open posture, because absence of published authority is not
    permission. A direct call outside any kernel turn therefore reads nothing.

    SOFT-1917 / LT2-2: reports its outcome to the per-turn skill-load sink
    (``emit_skill_load``) so the kernel can append a ``skill_load`` reasoning trace —
    STRUCTURALLY (``ok`` reflects whether the body actually loaded), never inferred from the
    return value. A refusal reports ``ok=False`` with no root, so a denied load is never
    attributed as a successful one.

    Return shapes:

    * **success** — the skill body ``str`` verbatim (deterministic);
    * **refusal** (out-of-scope or unknown) — the ``{ok: false, error, available}`` mapping
      from :func:`_refusal`;
    * **transient read failure** — a leading-``Error:`` prose ``str``, kept in that shape
      deliberately. The k4 cache-poison gate (``mcp_server.is_error_payload``) keys on
      ``^\\s*error:`` to keep a transient body-read fault OUT of the tool-result cache so it
      is not re-served for the whole TTL (epic k / SOFT-1721). A fault is not an
      authorization outcome, and the two want different shapes.
    """
    scope = current_skill_scope()
    user_id, project_id = _partition()
    idx = get_skills_index(ScigentConfig.from_env(), user_id=user_id, project_id=project_id)
    if scope is None:
        # No authority published → refuse and enumerate nothing. Logged at warning because a
        # PRODUCTION path reaching here means a publish point was missed, which is a wiring
        # bug — distinct from a persona being legitimately denied (silent, expected).
        logger.warning("load_skill: no skill scope published; refusing %r (fail-closed)", name)
        emit_skill_load(name=name, root=None, ok=False)
        return _refusal([])
    entry = scope.resolve(name, index=idx)
    if entry is None:
        emit_skill_load(name=name, root=None, ok=False)
        return _refusal(scope.names(index=idx))
    try:
        # load_body_for(entry) reads THIS resolved entry's body — not load_body(name), which re-resolves
        # by precedence and could return a different same-named root's body while we emit entry.root
        # (a stale-root TOCTOU if the index reloads mid-call; cross-review diff F1).
        body = idx.load_body_for(entry)
    except Exception as exc:  # noqa: BLE001
        emit_skill_load(name=name, root=entry.root, ok=False)
        return f"Error: Failed to load skill {name!r}: {exc!r}"
    emit_skill_load(name=name, root=entry.root, ok=True)
    return body


@bio_tool()
def skill_manage(
    action: str,
    name: str,
    body: str = "",
    description: str = "",
    slash: str = "",
    scope: str = "project",
    status: str = "active",
    absorbed_into: str = "",
) -> str:
    """Author or curate a skill. Returns a JSON result string."""
    config = ScigentConfig.from_env()
    role = resolve_role(config)
    user_id, project_id = _partition()
    if action == "create":
        result = create_skill(
            name,
            body,
            description=description,
            slash=slash,
            scope=scope,
            status=status,
            role=role,
            config=config,
            user_id=user_id,
            project_id=project_id,
        )
    elif action == "patch":
        # patch replaces the BODY only; manage.patch_skill preserves frontmatter verbatim. The schema still
        # advertises description/slash/status, so reject a patch that sets a NON-DEFAULT frontmatter field rather
        # than silently dropping it (an LLM would read the no-op as success). Compare against the exact defaults
        # ("", "", "active") rather than truthiness: @bio_tool does no runtime type-coercion, so a falsy non-default
        # like description=None/0/[] would slip past a truthiness test and still mutate the body (Codex diff F1).
        # An explicit default-equivalent arg (e.g. status="active" on a draft) is indistinguishable from omission and
        # is NOT caught — a sentinel rework would ripple into create's contract, out of scope (SOFT-2104). To activate
        # a draft use skill_promote — NOT delete+recreate (archive flips the usage row to 'archived', create won't reset).
        if description != "" or slash != "" or status != "active":
            result = {
                "ok": False,
                "error": (
                    "patch edits the skill BODY only; description/slash/status are preserved from the existing "
                    "frontmatter and cannot be changed via patch. To activate a draft, use skill_promote."
                ),
            }
        else:
            result = patch_skill(
                name, body, scope=scope, role=role, config=config, user_id=user_id, project_id=project_id
            )
    elif action == "delete":
        # `absorbed_into` is the curator's consolidate-vs-prune DECLARATION. It travels as a
        # tool ARG (captured verbatim in tool_audit.args even when a dry-run gate denies the
        # call) — never as the authoritative return (the worker path discards tool results).
        # We echo it for host-path readability; tool_audit.args is the source of truth.
        result = archive_skill(name, scope=scope, config=config, user_id=user_id, project_id=project_id)
        if isinstance(result, dict) and result.get("ok"):
            result["absorbed_into"] = absorbed_into
    elif action in ("edit", "write_file"):
        result = {
            "ok": False,
            "error": f"action {action!r} not yet supported (patch/delete landed in f2b; edit/write_file deferred)",
        }
    else:
        result = {"ok": False, "error": f"unknown action {action!r} (expected create/patch/delete)"}
    return json.dumps(result)


@bio_tool()
def skill_promote(name: str, scope: str = "project") -> str:
    """Promote a draft skill to active. Returns a JSON result string."""
    config = ScigentConfig.from_env()
    user_id, project_id = _partition()
    return json.dumps(
        promote_skill(
            name, scope=scope, role=resolve_role(config), config=config, user_id=user_id, project_id=project_id
        )
    )

"""MemorySnapshot — frozen, prompt-cache-friendly memory bundle for a turn.

The kernel calls ``build_snapshot(persona=...)`` at session start and after
compression boundaries. The returned snapshot is immutable; mid-session memory
writes do NOT mutate it. This is the load-bearing invariant that lets the prompt
cache stay warm across turns.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import BaseModel, ConfigDict

from scigent.config import ScigentConfig
from scigent.memory.handles import format_memory_handle

if TYPE_CHECKING:
    from scigent.state.db import StateDB

logger = logging.getLogger(__name__)


class MemorySnapshot(BaseModel):
    """Immutable memory bundle.

    Fields hold the rendered text for each layer. The kernel injects them into
    the system prompt at fixed offsets (see ``_build_system_prompt``); their
    stability is what keeps the Anthropic prompt cache hot.
    """

    # ``extra="ignore"``: a serialized snapshot from before the L8 project-context layer was dropped
    # still carries that field's key; it loads and the key is discarded.
    model_config = ConfigDict(frozen=True, extra="ignore")

    reference_cards: str
    project_memory: str
    findings_digest: str

    def to_dict(self) -> dict[str, str]:
        return {
            "reference_cards": self.reference_cards,
            "project_memory": self.project_memory,
            "findings_digest": self.findings_digest,
        }


def _reference_card_owners(body: str) -> tuple[frozenset[str] | None, str | None]:
    """Return validated owners from a card's YAML frontmatter, or an invalid reason."""
    if not body.startswith("---\n"):
        return None, "missing YAML frontmatter"
    try:
        raw_frontmatter, _card_body = body[4:].split("\n---\n", maxsplit=1)
    except ValueError:
        return None, "missing closing YAML frontmatter delimiter"

    try:
        metadata = yaml.safe_load(raw_frontmatter)
    except yaml.YAMLError as exc:
        return None, f"malformed YAML frontmatter: {exc}"
    if not isinstance(metadata, dict):
        return None, "YAML frontmatter must be a mapping"
    if "always_load" in metadata:
        return None, "obsolete always_load field is forbidden"

    owners = metadata.get("owners")
    if not isinstance(owners, list) or not owners:
        return None, "owners must be a non-empty list"
    if any(not isinstance(owner, str) or not owner.strip() for owner in owners):
        return None, "owners must contain only non-empty strings"
    if "*" in owners:
        return None, "wildcard owner is forbidden"
    if len(owners) != len(set(owners)):
        return None, "owners must be unique"
    return frozenset(owners), None


def _read_reference_cards(directory: Path, *, persona: str) -> str:
    """Concatenate the persona's owned reference-card files, sorted by filename.

    Robust to non-card ``*.md`` files that tooling may drop into the cards dir:
    a ``CLAUDE.md`` (agent instructions injected by the harness, not a reference
    card) is skipped by name, and any entry that fails to read — e.g. a dangling
    symlink — is skipped and logged rather than aborting snapshot assembly.
    Without this a single stray/broken ``*.md`` crashes every session at startup
    (SOFT-1762).
    """
    if not directory.exists():
        return ""
    cards: list[str] = []
    for path in sorted(directory.glob("*.md")):
        if path.name == "CLAUDE.md":
            continue  # agent-instructions file injected by tooling, not a reference card
        try:
            body = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            logger.warning("reference cards: skipping unreadable %s: %s", path, exc)
            continue
        owners, invalid_reason = _reference_card_owners(body)
        if owners is None:
            logger.warning("reference cards: skipping invalid %s: %s", path, invalid_reason)
            continue
        if persona not in owners:
            continue
        cards.append(f"<!-- {path.name} -->\n{body}")
    return "\n\n".join(cards)


#: The L5 budget: facts are rendered in standing order until the next line would pass it.
PROJECT_MEMORY_BUDGET_TOKENS = 2000
#: How many facts L5 reads at most before budgeting (a 2k-token block holds far fewer).
_PROJECT_MEMORY_FETCH_LIMIT = 500


def render_project_memory(rows: list[dict[str, Any]], *, budget_tokens: int = PROJECT_MEMORY_BUDGET_TOKENS) -> str:
    """Render project facts into the L5 block: one ``- [pN] content`` line per fact, `` (pinned)``
    appended to a pinned one.

    ``rows`` arrive in selection order (``StateDB.list_project_memory_by_standing``: pinned, then
    reinforced, then recent). Lines are taken in that order while the block's token estimate
    (``scigent.kernel.compression.estimate_tokens``, the repo estimator) stays within
    ``budget_tokens``; the first line that would pass it ends the block, so a lower-standing fact
    never displaces a higher one. No rows → ``""`` so the L5 placeholder renders.
    """
    from scigent.kernel.compression import estimate_tokens  # lazy: keeps the kernel off snapshot import

    lines: list[str] = []
    for r in rows:
        fid, content = r.get("id"), r.get("content") or ""
        if fid is None or not content:
            continue
        line = f"- {format_memory_handle('p', int(fid))} {content}{' (pinned)' if r.get('pinned') else ''}"
        if estimate_tokens([{"content": "\n".join([*lines, line])}]) > budget_tokens:
            break
        lines.append(line)
    return "\n".join(lines)


def _render_findings_digest(rows: list[dict[str, Any]], *, cap: int = 4000, body_chars: int = 200) -> str:
    """Render recent findings into a compact, token-bounded L3 digest.

    One line per finding: ``- (conf) **title** — body[:body_chars] [entities]``.
    Empty rows → ``""`` so the L3 placeholder still renders. The row count is already
    capped upstream by ``findings_digest_limit``; ``cap`` is a total-length backstop.

    Both ``cap`` and ``body_chars`` are deliberately generous (SOFT-1312): the digest
    is frozen into the cached system prefix at session start, so its *size* costs a
    little always-loaded budget but does NOT affect prompt-cache warmth — the bytes are
    byte-identical across every turn of the session. Only mutating it mid-session (which
    nothing does) or making it nondeterministic would break the cache.
    """
    if not rows:
        return ""
    lines: list[str] = []
    for r in rows:
        conf = r.get("confidence")
        prefix = f"({conf:.2f}) " if conf is not None else ""
        body = " ".join((r.get("body") or "").split())
        if len(body) > body_chars:
            body = body[:body_chars].rstrip() + "…"
        ents = [
            f"{label}: {r[col]}"
            for label, col in (("drug", "entity_drug"), ("gene", "entity_gene"), ("cell", "entity_cell_line"))
            if r.get(col)
        ]
        tag = f" [{' · '.join(ents)}]" if ents else ""
        lines.append(f"- {prefix}**{(r.get('title') or '').strip()}** — {body}{tag}")
    text = "\n".join(lines)
    return text[:cap] if len(text) > cap else text


def build_snapshot(
    *,
    persona: str,
    config: ScigentConfig | None = None,
    user_id: str = "local",
    project_id: str = "default",
    state_db: StateDB | None = None,
) -> MemorySnapshot:
    cfg = config or ScigentConfig.from_env()
    reference_cards = _read_reference_cards(cfg.reference_cards_dir, persona=persona)
    # L5: the project's memory facts (the memory tool, scope='project') by standing, read once at
    # snapshot-build time so the frozen-snapshot / prompt-cache invariant holds. (L4 user prefs are
    # DB-canonical, surfaced via the in-proc pref registry projection in _build_system_prompt — not
    # read here.) Degrades to "" like the digest below.
    project_memory = ""
    try:
        from scigent import resolve_ids
        from scigent.state.db import get_state_db

        db = state_db or get_state_db(cfg)
        user_id_int, project_id_int = resolve_ids(user_id, project_id, state_db=db)
        if user_id_int is not None and project_id_int is not None:
            project_memory = render_project_memory(
                db.list_project_memory_by_standing(
                    user_id_int=user_id_int, project_id_int=project_id_int, limit=_PROJECT_MEMORY_FETCH_LIMIT
                )
            )
    except Exception:  # noqa: BLE001 — no/locked DB → empty L5, placeholder renders
        logger.debug("L5 project memory unavailable", exc_info=True)
        project_memory = ""
    # L3 findings_digest (SOFT-1204): agent-written discoveries (bg_review), surfaced
    # so each session resumes with what prior sessions on this project found. Read once
    # here (frozen-snapshot invariant); degrade to "" if the DB is absent/unreadable so
    # DB-less callers/tests are unaffected.
    findings_digest = ""
    try:
        from scigent import resolve_ids
        from scigent.state.db import get_state_db

        db = state_db or get_state_db(cfg)
        # BOTH halves of the partition, not just the project: ``recent_user_findings`` scopes on
        # the pair so a finding misfiled into this project by another user's writer (SOFT-2993)
        # cannot ride into the always-loaded prompt. An unresolved partition (either id ``None``
        # — the names exist only once a session has been initialised) leaves the digest empty,
        # which is what the old ``project_id = NULL`` comparison produced anyway; making it an
        # explicit branch keeps the reader's contract "an int, always" rather than fail-closed-
        # by-accident on a NULL compare.
        user_id_int, project_id_int = resolve_ids(user_id, project_id, state_db=db)
        if user_id_int is not None and project_id_int is not None:
            findings_digest = _render_findings_digest(
                db.recent_user_findings(
                    project_id_int,
                    user_id_int=user_id_int,
                    min_confidence=cfg.findings_digest_min_confidence,
                    days=cfg.findings_digest_days,
                    limit=cfg.findings_digest_limit,
                ),
                cap=cfg.findings_digest_char_cap,
            )
    except Exception:  # noqa: BLE001 — no/locked DB → empty digest, prompt unchanged
        findings_digest = ""
    return MemorySnapshot(
        reference_cards=reference_cards,
        project_memory=project_memory,
        findings_digest=findings_digest,
    )

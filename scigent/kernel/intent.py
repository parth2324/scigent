"""Deterministic intent dispatcher: slash, ``--yolo``, then chat."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict

IntentLabel = Literal["chat", "hypothesis", "brainstorm", "campaign", "command"]


class ResolvedIntent(BaseModel):
    model_config = ConfigDict(frozen=True)
    label: IntentLabel
    skill: str | None = None
    agent: str | None = None
    command: str | None = None
    args: str | None = None
    yolo: bool = False


# SOFT-2848 — two verified defects lived in the old pattern
# ``r"^\s*/([a-zA-Z_][a-zA-Z0-9_]*)\s*(.*)$"``:
#
#   1. MULTI-LINE ARGS (silent skill loss). Without ``re.DOTALL`` the ``.`` in ``(.*)``
#      stops at the first newline and ``$`` anchors at that line end, so the whole match
#      FAILED for "/brainstorm <pasted protocol>". The turn then fell through to Stage 3
#      and came back ``chat``: no skill body injected, and the literal "/brainstorm ..."
#      handed to the model as prose — with nothing said to the user. Research skills are
#      exactly the ones invoked with a pasted block (a protocol, a stack trace, a gene
#      list), so this was the common case, not the edge. Fixed with ``re.DOTALL``.
#      ``re.MULTILINE`` is deliberately NOT set: ``^`` must stay anchored at STRING start
#      so a slash beginning some later line of a pasted block cannot hijack the turn as a
#      command. The leading ``^\s*`` (plus dispatch's own ``.strip()``) still absorbs a
#      leading newline, and the ``\s*`` separator already matched ``\n``, so "/name\n\nbody"
#      is name + body.
#   2. HYPHENATED / DOTTED NAMES (uninvokable skills). Skill names and ``slash`` tokens are
#      UNVALIDATED at index time (scigent/skills/index.py) and user/project skill roots are
#      DIRECTORY-named, where kebab-case is the convention — so "/review-pr 123" indexed
#      fine, appeared in ``slash_tokens``, and resolved to unknown command "review" with
#      args "-pr 123". The name class now admits ``-`` and ``.`` as INTERNAL separators
#      only: first char stays ``[a-zA-Z_]``, and each separator must be followed by at
#      least one name character. That is what keeps a trailing hyphen ("/foo-"), a double
#      hyphen ("/foo--bar", i.e. a flag) and a bare "/-x" out of the name and in the args
#      where they belong. The group is greedy over the whole token, so a registered name
#      that is a PREFIX of another ("review" vs "review-pr") can never steal the longer
#      invocation — resolution looks up the one whole token.
SLASH_PATTERN = re.compile(
    r"^\s*/([a-zA-Z_][a-zA-Z0-9_]*(?:[-.][a-zA-Z0-9_]+)*)\s*(.*)$",
    re.DOTALL,
)
# Standalone ``--yolo`` token (case-insensitive): start|whitespace before,
# whitespace|end after — never matches substrings ("--yolofoo") or mid-word
# ("foo--yolo"). The leading whitespace is consumed on substitution so stripping
# a mid-string flag does not leave a double space.
YOLO_FLAG_RE = re.compile(r"(?:^|\s+)--yolo(?=\s|$)", re.IGNORECASE)


def strip_yolo(text: str) -> tuple[str, bool]:
    """Remove every standalone ``--yolo`` token from ``text``.

    Returns ``(cleaned_text, present)`` where ``present`` is ``True`` iff at least
    one standalone ``--yolo`` token was found. Exported so SOFT-1164 strips the
    free-text chat prompt with the SAME rule the dispatcher uses (one source of
    truth for the flag syntax).
    """
    present = bool(YOLO_FLAG_RE.search(text))
    cleaned = YOLO_FLAG_RE.sub("", text).strip() if present else text
    return cleaned, present


def dispatch(
    text: str,
    *,
    known_agents: set[str] | None = None,
    known_skills: set[str] | None = None,
) -> ResolvedIntent:
    """Resolve user input to an intent label + optional skill/agent/command.

    Stage 1: ``/<name> [args]`` — agent or skill or built-in command.
    Stage 2: strip a leading/embedded/trailing ``--yolo`` execution modifier and
        record it on ``ResolvedIntent.yolo`` (order-independent with Stage 1).
    Stage 3: every other free-text message is ordinary ``chat``.
    """
    known_agents = known_agents or set()
    known_skills = known_skills or set()

    # Stage 2 — strip the mode flag first so it never pollutes the Stage-1 parse.
    text, yolo = strip_yolo(text.strip())

    # Stage 1 — slash parse.
    m = SLASH_PATTERN.match(text)
    if m:
        name, args = m.group(1), m.group(2).strip()
        if name in known_agents:
            return ResolvedIntent(label="command", agent=name, args=args, yolo=yolo)
        if name in known_skills:
            return ResolvedIntent(label="command", skill=name, args=args, yolo=yolo)
        return ResolvedIntent(label="command", command=name, args=args, yolo=yolo)

    return ResolvedIntent(label="chat", yolo=yolo)

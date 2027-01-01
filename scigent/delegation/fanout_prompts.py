"""Fan-out coordinator prompt loader and brief formatting (plan §3.2.4 / §3.2.7, wave-2 workstream B).

This module is the ONE loader of every model-facing text the fan-out path authors:

=================================  ===============================================================
Asset (authored home)              Composed into (seam)
=================================  ===============================================================
``prompts/fanout_coordinator.md``  B's system prompt (fresh) / B's first ``query()`` (fork)
``prompts/fanout_delegation_stub.md``  the stub ``tool_result`` for A's cut ``delegate_parallel``
                                   tool_use in a ``delegation``-mode fork (``sessions.fork``
                                   ``stub_overrides``)
``prompts/fanout_dispatch.md``     each follow-up / re-ask ``query()`` to the coordinator
``prompts/host_single_dispatch.md``  Q-11: the line ``delegate_task`` returns to the HOST model
                                   asking it to call ``Agent`` with ``BRIEF:<id>``
``prompts/relay_message.md``       the request to pass a user message to a running child with
                                   ``SendMessage`` (the host's user message or B's ``query()``)
=================================  ===============================================================

Asset format: an asset is split into named sections by lines of the form
``<!-- section: <name> -->``; text before the first section marker (the asset's own header comment)
is not model-facing. ``{{name}}`` placeholders are filled here; an unfilled placeholder raises.

Rules (CLAUDE.md): no other module may contain these texts; the structural test
``tests/fanout/test_fanout_prompt_homes.py`` greps for duplicates with zero allowlist rows. The child
system prompt is NOT here (``agent_defs`` / ``kernel.prompt_assembly``), and the child brief prefix
is NOT here (``agent_defs.compose_child_brief``). The fork stub marker is NOT here either:
it is ``sessions.fork.STUB_MARKER`` and is prefixed by :func:`render_delegation_stub`.

Every asset is required: a missing file raises (no inline default), because a coordinator without
its instructions would do the work itself.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

__all__ = [
    "BRIEF_TAG_PREFIX",
    "COORDINATOR_PROMPT_FILE",
    "DELEGATION_STUB_FILE",
    "DISPATCH_PROMPT_FILE",
    "HOST_SINGLE_DISPATCH_FILE",
    "PROMPTS_DIR",
    "RELAY_PROMPT_FILE",
    "CoordinatorBriefRow",
    "brief_tag",
    "load_fanout_asset",
    "load_fanout_sections",
    "render_coordinator_start_query",
    "render_coordinator_system_prompt",
    "render_delegation_stub",
    "render_dispatch_query",
    "render_host_single_directive",
    "render_reask_query",
    "render_relay_request",
]

#: Directory of the fan-out prompt assets (packaged: hatch includes ``scigent/**/*``).
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
COORDINATOR_PROMPT_FILE = PROMPTS_DIR / "fanout_coordinator.md"
DELEGATION_STUB_FILE = PROMPTS_DIR / "fanout_delegation_stub.md"
DISPATCH_PROMPT_FILE = PROMPTS_DIR / "fanout_dispatch.md"
HOST_SINGLE_DISPATCH_FILE = PROMPTS_DIR / "host_single_dispatch.md"
RELAY_PROMPT_FILE = PROMPTS_DIR / "relay_message.md"

#: The tag the coordinator puts in ``Agent.prompt``. MUST match ``fanout_bridge.BRIEF_TAG_RE``
#: (structural test). The PreToolUse(Agent) rewrite replaces the whole prompt with the stored brief,
#: so the tag never reaches a child.
BRIEF_TAG_PREFIX = "BRIEF:"

_SECTION_RE = re.compile(r"^<!--\s*section:\s*([A-Za-z0-9_]+)\s*-->\s*$", re.MULTILINE)
_PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z0-9_]+)\}\}")
_DESCRIPTION_MAX = 60


@dataclass(frozen=True)
class CoordinatorBriefRow:
    """One row the coordinator is told to dispatch: ``Agent(subagent_type, prompt="BRIEF:<id>")``."""

    brief_id: str
    subagent_type: str  # an ``agent_defs.agent_type_name(...)`` registered in B's ``agents=``
    description: str  # short (<= 60 chars) label; becomes the Task description / panel title


def brief_tag(brief_id: str) -> str:
    """``"BRIEF:<brief_id>"`` — the only spelling of the tag (shared with the bridge regex)."""
    return f"{BRIEF_TAG_PREFIX}{brief_id}"


def load_fanout_asset(path: Path) -> str:
    """Read one required asset (stripped). Raises ``FileNotFoundError`` when missing."""
    return _read(str(path)).strip()


@functools.lru_cache(maxsize=16)
def _read(path: str) -> str:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"required fan-out prompt asset missing: {p}")
    return p.read_text(encoding="utf-8")


def load_fanout_sections(path: Path) -> dict[str, str]:
    """The asset's named sections (each stripped). Raises when the file or every section is missing."""
    text = _read(str(path))
    marks = list(_SECTION_RE.finditer(text))
    if not marks:
        raise ValueError(f"fan-out prompt asset {path} has no sections")
    out: dict[str, str] = {}
    for k, m in enumerate(marks):
        end = marks[k + 1].start() if k + 1 < len(marks) else len(text)
        out[m.group(1)] = text[m.end() : end].strip()
    return out


def _section(path: Path, name: str) -> str:
    sections = load_fanout_sections(path)
    if name not in sections:
        raise KeyError(f"fan-out prompt asset {path.name} has no section {name!r}")
    return sections[name]


def _fill(template: str, values: Mapping[str, str]) -> str:
    def sub(m: re.Match[str]) -> str:
        key = m.group(1)
        if key not in values:
            raise KeyError(f"no value for prompt placeholder {{{{{key}}}}}")
        return values[key]

    return _PLACEHOLDER_RE.sub(sub, template)


def _clean_description(text: str) -> str:
    line = " ".join(str(text).replace('"', "'").split())
    return line if len(line) <= _DESCRIPTION_MAX else line[: _DESCRIPTION_MAX - 1] + "…"


def _render_rows(rows: Sequence[CoordinatorBriefRow]) -> str:
    template = _section(COORDINATOR_PROMPT_FILE, "row")
    return "\n".join(
        _fill(
            template,
            {
                "subagent_type": r.subagent_type,
                "description": _clean_description(r.description),
                "tag": brief_tag(r.brief_id),
            },
        )
        for r in rows
    )


def render_coordinator_system_prompt(rows: Sequence[CoordinatorBriefRow], *, mode: Literal["fresh", "fork"]) -> str:
    """Fresh mode: the complete system prompt of B (coordinator instructions + the brief rows).

    Fork mode returns the same instructions but is sent as B's FIRST ``query()`` text (B's system
    prompt is A's, inherited through ``--resume``), so the caller passes ``mode`` to select framing.
    Output is byte-stable for equal inputs (row order preserved as given).
    """
    if mode not in ("fresh", "fork"):
        raise ValueError(f"unknown coordinator mode {mode!r}")
    if not rows:
        raise ValueError("a coordinator needs at least one brief row")
    preamble = _section(COORDINATOR_PROMPT_FILE, f"{mode}_preamble")
    body = _fill(
        _section(COORDINATOR_PROMPT_FILE, "instructions"),
        {"count": str(len(rows)), "rows": _render_rows(rows)},
    )
    return f"{preamble}\n\n{body}"


def render_coordinator_start_query() -> str:
    """Fresh mode: the first ``query()`` that starts the dispatch turn (the rows are in the system
    prompt)."""
    return _section(COORDINATOR_PROMPT_FILE, "start")


def render_dispatch_query(rows: Sequence[CoordinatorBriefRow]) -> str:
    """A follow-up dispatch ``query()`` (queued briefs whose slot freed, plan §3.2.5)."""
    if not rows:
        raise ValueError("a dispatch query needs at least one brief row")
    return _fill(_section(DISPATCH_PROMPT_FILE, "dispatch"), {"count": str(len(rows)), "rows": _render_rows(rows)})


def render_reask_query(missing: Sequence[CoordinatorBriefRow]) -> str:
    """The single re-ask after ``dispatch_s`` with no matching ``Agent`` call (plan §3.2.9)."""
    if not missing:
        raise ValueError("a re-ask needs at least one brief row")
    return _fill(_section(DISPATCH_PROMPT_FILE, "reask"), {"count": str(len(missing)), "rows": _render_rows(missing)})


def render_delegation_stub(*, host_session_id: str, fanout_id: str, brief_ids: Sequence[str]) -> str:
    """Stub ``tool_result`` body for A's cut ``delegate_parallel`` call in B's forked transcript.

    Passed to ``sessions.fork.fork_cli_session("delegation", ..., stub_overrides={P_A: <this>})``.
    Starts with ``sessions.fork.STUB_MARKER`` (structural test) and names the coordinator role.
    """
    from scigent.sessions.fork import STUB_MARKER

    body = _fill(
        _section(DELEGATION_STUB_FILE, "stub"),
        {"host_session_id": host_session_id, "fanout_id": fanout_id, "brief_ids": ", ".join(brief_ids)},
    )
    return f"{STUB_MARKER} {body}"


def render_host_single_directive(*, brief_id: str, subagent_type: str) -> str:
    """Q-11: the directive appended to a host-routed background ``delegate_task`` result.

    Tells the HOST model to call ``Agent(subagent_type=<subagent_type>, prompt="BRIEF:<brief_id>")``
    now. The host PreToolUse(Agent) gate rewrites the call (full brief, ``run_in_background: true``).
    """
    return _fill(
        _section(HOST_SINGLE_DISPATCH_FILE, "directive"),
        {"subagent_type": subagent_type, "tag": brief_tag(brief_id)},
    )


def render_relay_request(*, agent_id: str, message: str) -> str:
    """The request asking a parent model to pass ``message`` unchanged to its running child ``agent_id``."""
    return _fill(_section(RELAY_PROMPT_FILE, "relay"), {"agent_id": agent_id, "message": message})

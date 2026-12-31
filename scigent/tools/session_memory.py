"""Session memory: the structured ``memory.md`` in a session's scratchpad and its ``update_memory`` tool."""

from __future__ import annotations

from pathlib import Path

from scigent.tools.wrap import wrap_tool


def _unavailable(tool: str, reason: str) -> dict:
    """The ``{ok: false}`` envelope for a refused ``update_memory`` call."""
    return {"ok": False, "error": f"[{tool}] {reason}", "summary": f"[{tool}] {reason}"}


_MEMORY_TEMPLATE = """\
# Research Session Memory

## Research Goal
[Not yet defined]

## Active Hypothesis
[No hypothesis yet]

## Verified Facts
[No verified facts yet]

## Key Decisions
[No decisions recorded yet]

## Experiment History
[No experiments run yet]

## Conversation Insights
[No conversation insights yet]
"""

_MEMORY_SECTIONS = [
    "Research Goal",
    "Active Hypothesis",
    "Verified Facts",
    "Key Decisions",
    "Experiment History",
    "Conversation Insights",
]


def _parse_memory(text: str) -> tuple[str, dict[str, str]]:
    """Parse a memory.md into ``(preamble, {section: content})``.

    The six known ``## <section>`` headers are located IN CANONICAL ORDER, each at
    or after the previous one's line. Any ``## …`` line that is not the next
    expected header — including a line that equals a *later* section's header
    recorded inside an earlier section's body — is kept as ordinary content, so a
    multi-line entry never splits or duplicates a section. A section whose header is
    absent is treated as empty.
    """
    lines = text.split("\n")
    positions: dict[str, int] = {}
    cursor = 0
    for name in _MEMORY_SECTIONS:
        header = f"## {name}"
        for i in range(cursor, len(lines)):
            if lines[i].strip() == header:
                positions[name] = i
                cursor = i + 1
                break
    if not positions:
        return text.strip(), {}
    ordered = sorted(positions.items(), key=lambda kv: kv[1])
    preamble = "\n".join(lines[: ordered[0][1]]).strip()
    sections: dict[str, str] = {}
    for j, (name, idx) in enumerate(ordered):
        end = ordered[j + 1][1] if j + 1 < len(ordered) else len(lines)
        sections[name] = "\n".join(lines[idx + 1 : end]).strip()
    return preamble, sections


def _serialize_memory(preamble: str, sections: dict[str, str]) -> str:
    """Render ``(preamble, sections)`` back to memory.md — always all six sections, in order."""
    parts = [preamble.strip() or "# Research Session Memory"]
    for name in _MEMORY_SECTIONS:
        content = sections.get(name, "").strip() or _SECTION_PLACEHOLDERS[name]
        parts.append(f"## {name}\n{content}")
    return "\n\n".join(parts) + "\n"


# Placeholder text per section, derived from the template (single source of truth).
_SECTION_PLACEHOLDERS: dict[str, str] = _parse_memory(_MEMORY_TEMPLATE)[1]


class SessionMemory:
    """Persistent structured memory for a SCIGENT interactive session.

    Backed by an in-memory ``(preamble, {section: content})`` model parsed from and
    serialized to ``<folder>/memory.md``. Section content is stored verbatim;
    a fresh instance is read from disk on every tool call.
    """

    def __init__(self, folder: str) -> None:
        if not folder or not str(folder).strip():
            raise ValueError("folder is required and must be a non-empty directory path")
        self._path = Path(folder) / "memory.md"
        existed = self._path.exists()
        source = self._path.read_text() if existed else _MEMORY_TEMPLATE
        self._preamble, self._sections = _parse_memory(source)
        if not existed:
            self.save()

    def read(self) -> str:
        return _serialize_memory(self._preamble, self._sections)

    def get_section(self, section: str) -> str:
        return self._sections.get(section, "")

    def save(self) -> None:
        # No swallow: a failed write must surface to the caller, never report success.
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(self.read())

    def update_section(self, section: str, content: str) -> None:
        self._sections[section] = content.strip()

    def append_to_section(self, section: str, line: str) -> None:
        existing = self._sections.get(section, "").strip()
        if existing == _SECTION_PLACEHOLDERS.get(section, ""):
            existing = ""  # clear only the template placeholder, never real content
        self._sections[section] = f"{existing}\n{line}".strip() if existing else line.strip()


def _update_memory_tool(
    section: str,
    content: str,
    mode: str = "append",
) -> str | dict:
    """``str`` on success, ``_unavailable(...)`` dict on any precondition/write
    failure (SOFT-2592 Finding 1: these three branches were bare failure strings,
    invisible to ``wrap.payload_ok`` (any non-dict is success) -- a telemetry
    defect, since a caller reads a real failure as ``ok: True``. CORRECTED per a
    round-2 adversarial review: NOT a cache-poisoning defect -- all three carried
    an ``Error:``-prefixed line, which ``mcp_server.is_error_payload`` already
    caught (it explicitly names ``update_memory`` in its own docstring), so none
    of the three was ever cached as a false success. Mitigation, not absolution:
    the telemetry misreport is still the exact defect class this epic's other nine
    PRs converted."""
    if section not in _MEMORY_SECTIONS:
        return _unavailable("update_memory", f"Unknown section '{section}'. Valid: {_MEMORY_SECTIONS}")
    from scigent.kernel.session_context import get_active_session_id
    from scigent.workspace.access import resolver

    session_id = get_active_session_id()
    scratchpad = resolver().scratchpad(session_id) if session_id else None
    if not scratchpad:
        return _unavailable("update_memory", "no session scratchpad to hold memory.md")
    try:
        mem = SessionMemory(scratchpad)
        if mode == "replace":
            mem.update_section(section, content)
        else:
            mem.append_to_section(section, content)
        mem.save()
    except OSError as exc:
        return _unavailable("update_memory", f"failed to write session memory: {exc}")
    return f"Memory updated: {section} ({mode})"


@wrap_tool()
def update_memory(section: str, content: str, mode: str = "append") -> str | dict:
    """Update a section of the memory.md file in the session's scratchpad."""
    return _update_memory_tool(
        section=section,
        content=content,
        mode=mode,
    )

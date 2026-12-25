"""Shared text normalization for the containment guards (spec §5 shared contract).

Three primitives, used across three workstreams so the tables don't diverge:

- ``normalize_for_match`` — NFKC-fold + ANSI-strip + null-strip + lowercase a shell
  command before ``command_policy`` (d1) pattern-matches it, so fullwidth /
  escape-sequence / null-byte obfuscation cannot bypass a HARDLINE/DANGEROUS rule.
- ``scan_invisible`` / ``strip_invisible`` — detect and remove the invisible /
  bidirectional Unicode codepoints used to hide injected instructions, consumed by
  ``content_guard`` (d3) and ``extension_guard`` (d2).

The invisible-character table is ported verbatim from Hermes ``tools/skills_guard.py``
``INVISIBLE_CHARS`` (17 codepoints).
"""

from __future__ import annotations

import unicodedata

from scigent.kernel.ansi_strip import strip_ansi

# Zero-width and bidirectional formatting characters used for text hiding /
# injection. Ported from Hermes skills_guard.INVISIBLE_CHARS.
INVISIBLE_CHARS: frozenset[str] = frozenset(
    {
        "​",  # zero-width space
        "‌",  # zero-width non-joiner
        "‍",  # zero-width joiner
        "⁠",  # word joiner
        "⁢",  # invisible times
        "⁣",  # invisible separator
        "⁤",  # invisible plus
        "﻿",  # zero-width no-break space (BOM)
        "‪",  # left-to-right embedding
        "‫",  # right-to-left embedding
        "‬",  # pop directional formatting
        "‭",  # left-to-right override
        "‮",  # right-to-left override
        "⁦",  # left-to-right isolate
        "⁧",  # right-to-left isolate
        "⁨",  # first strong isolate
        "⁩",  # pop directional isolate
    }
)

_INVISIBLE_NAMES: dict[str, str] = {
    "​": "zero-width space",
    "‌": "zero-width non-joiner",
    "‍": "zero-width joiner",
    "⁠": "word joiner",
    "⁢": "invisible times",
    "⁣": "invisible separator",
    "⁤": "invisible plus",
    "﻿": "BOM/zero-width no-break space",
    "‪": "LTR embedding",
    "‫": "RTL embedding",
    "‬": "pop directional",
    "‭": "LTR override",
    "‮": "RTL override",
    "⁦": "LTR isolate",
    "⁧": "RTL isolate",
    "⁨": "first strong isolate",
    "⁩": "pop directional isolate",
}


def invisible_name(ch: str) -> str:
    """Readable name for an invisible codepoint (for findings/audit)."""
    return _INVISIBLE_NAMES.get(ch, f"U+{ord(ch):04X}")


def scan_invisible(text: str) -> list[tuple[int, str]]:
    """Return ``(codepoint, name)`` for each distinct invisible char present.

    Deduplicated and ordered by first appearance so a finding lists each hidden
    character once rather than per occurrence.
    """
    seen: set[str] = set()
    out: list[tuple[int, str]] = []
    for ch in text:
        if ch in INVISIBLE_CHARS and ch not in seen:
            seen.add(ch)
            out.append((ord(ch), invisible_name(ch)))
    return out


def strip_invisible(text: str) -> str:
    """Remove every invisible/bidirectional formatting character."""
    if not text:
        return text
    return "".join(ch for ch in text if ch not in INVISIBLE_CHARS)


def normalize_for_match(command: str) -> str:
    """Canonicalize a shell command for dangerous-pattern matching.

    Applies, in order: ANSI/ECMA-48 strip → null-byte removal → NFKC compatibility
    fold (collapses fullwidth/halfwidth Latin, etc.) → lowercase. The result is the
    string the ``command_policy`` regexes run against; raw command text is never
    matched directly so obfuscation cannot slip a destructive command through.
    """
    cleaned = strip_ansi(command).replace("\x00", "")
    return unicodedata.normalize("NFKC", cleaned).lower()

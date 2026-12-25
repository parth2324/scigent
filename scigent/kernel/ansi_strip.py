"""ANSI / ECMA-48 escape-sequence stripping (ported from Hermes ``tools/ansi_strip.py``).

The command policy normalizes a shell command before pattern-matching so a worker
cannot smuggle a destructive command past the regexes with embedded escape
sequences (e.g. ``r\\x1b[0mm -rf /``). This is a vendored copy — no Hermes import.
"""

from __future__ import annotations

import re

# CSI, OSC, DCS/SOS/PM/APC, single-char ESC, and 8-bit C1 controls. Mirrors the
# donor's full ECMA-48 coverage rather than the common "\x1b\[...m" subset.
_ANSI_ESCAPE_RE = re.compile(
    r"""
    (?:
        \x1b \[ [0-?]* [ -/]* [@-~]          # CSI ... cmd
      | \x1b \] .*? (?:\x07 | \x1b\\)         # OSC ... BEL or ST
      | \x1b [P^_] .*? \x1b\\                  # DCS/PM/APC ... ST
      | \x1b [@-Z\\-_]                         # 7-bit single-char ESC
      | [\x80-\x9f]                            # 8-bit C1 controls
    )
    """,
    re.VERBOSE | re.DOTALL,
)

# Fast-path guard: only run the substitution when an ESC or C1 byte is present.
_HAS_ESCAPE = re.compile(r"[\x1b\x80-\x9f]")


def strip_ansi(text: str) -> str:
    """Remove ANSI/ECMA-48 escape sequences.

    Returns the input object unchanged (identity) when it contains no escape or
    C1 control bytes, so the common clean-string case allocates nothing.
    """
    if not text or not _HAS_ESCAPE.search(text):
        return text
    return _ANSI_ESCAPE_RE.sub("", text)

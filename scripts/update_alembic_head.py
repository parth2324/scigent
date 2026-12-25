#!/usr/bin/env python3
"""Update ``alembic/HEAD`` after a revision file is written.

Called by ``alembic.ini``'s ``post_write_hook`` on every ``alembic revision``
invocation. Rewrites the file with a documented header + the new head
revision ID on the last non-blank line. The header is idempotent — regenerated
byte-identical on every write — so no ambient state carries between runs.

Why is the file self-documenting? A future reader running ``cat alembic/HEAD``
should learn what this file exists for without opening the README.

Fail-loud on parse error: a silently-empty HEAD file would defeat the
concurrent-migration conflict-detection contract this file exists to enforce.

SOFT-1338 PR3 — see ``alembic/README`` for the developer-facing mechanism.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_REVISION_RE = re.compile(r"^revision:\s*str\s*=\s*['\"]([a-f0-9]+)['\"]", re.MULTILINE)

_HEADER = """# alembic/HEAD — the current Alembic head revision ID (last non-blank line).
#
# Auto-updated by scripts/update_alembic_head.py via alembic.ini's
# post_write_hook after every `uv run alembic revision`. Do NOT edit by hand;
# regenerate by running alembic.
#
# Why is this committed under version control?
# Alembic revisions form a linked list — each new revision has a parent
# (down_revision). Two developers concurrently creating a migration from the
# same parent both modify this file to different values; git's own merge-
# conflict detection then blocks the second PR's merge until its author
# rebases their revision (edits down_revision to point at the first-merged
# head, re-runs `uv run alembic revision` to regenerate this file).
#
# See alembic/README.
#
# Parsers: skip lines starting with '#' and blank lines; the remaining
# single line is the revision ID.
"""


def parse_head(path: Path) -> str:
    """Return the revision ID from an alembic/HEAD file.

    Skips comment lines (starting with ``#``) and blank lines. Expects exactly
    one remaining line containing the 12-char hex revision ID.
    """
    lines = [ln.strip() for ln in path.read_text().splitlines()]
    body = [ln for ln in lines if ln and not ln.startswith("#")]
    if len(body) != 1:
        raise ValueError(f"expected exactly one revision ID line in {path}, got: {body!r}")
    return body[0]


def main() -> None:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: update_alembic_head.py <path-to-revision-file>\n")
        sys.exit(2)
    revision_file = Path(sys.argv[1])
    text = revision_file.read_text()
    match = _REVISION_RE.search(text)
    if not match:
        sys.stderr.write(f"could not parse revision ID from {revision_file}\n")
        sys.exit(1)
    head_file = revision_file.parent.parent / "HEAD"
    head_file.write_text(f"{_HEADER}\n{match.group(1)}\n")


if __name__ == "__main__":
    main()

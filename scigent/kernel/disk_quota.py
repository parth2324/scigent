"""Disk-quota backstop — bound a directory's size (d7.B, SOFT-1361).

A runaway or prompt-injected session writes its outputs into the per-session artifact dir
(the worker ``cwd``s there). ``check_disk_quota`` is the governor's disk backstop: it bounds that
dir's total size and returns the shared :class:`~scigent.kernel.policy_types.Decision` — ``deny``
at or over the cap (stop-with-message), ``ALLOW`` under it. ``quota_mb <= 0`` disables it and a missing
root is a no-op ``ALLOW`` (nothing written yet). It is a *soft* backstop: the governor consults it
at the kernel loop head, so it stops the *next* iteration rather than an individual write — which
also avoids re-walking a growing tree on every ``Write``.

``dir_size_bytes`` **skips symlinks** (both linked files and linked dirs): it never counts a
symlink's target and never descends into a symlinked subdir, so the walk can't be tricked into
double-counting or following a link out of the root (or into a cycle).
"""

from __future__ import annotations

import os
from pathlib import Path

from scigent.kernel.policy_types import ALLOW, Decision, deny

_MB = 1024 * 1024


def dir_size_bytes(root: Path, *, cap_bytes: int | None = None) -> int:
    """Total bytes of regular files under ``root``, skipping symlinks.

    If ``cap_bytes`` is given, the walk short-circuits once the running total reaches it (the
    return value is then ``>= cap_bytes`` but not necessarily the exact total) — so an
    already-over-quota tree is cheap to detect.
    """
    total = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        # Prune symlinked subdirs so os.walk never descends into them (cycle/escape safety).
        dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
        for name in filenames:
            fp = os.path.join(dirpath, name)
            if os.path.islink(fp):
                continue  # don't count the symlink's target
            try:
                total += os.path.getsize(fp)
            except OSError:
                continue  # a file removed mid-walk / unreadable — skip, never crash the gate
        if cap_bytes is not None and total >= cap_bytes:
            return total
    return total


def check_disk_quota(root: Path, quota_mb: int) -> Decision:
    """Bound ``root``'s size at ``quota_mb`` megabytes. ``quota_mb <= 0`` disables; a missing
    ``root`` is a no-op ALLOW. ``deny`` (stop-with-message) once size is at/over the cap."""
    if quota_mb <= 0:
        return ALLOW
    if not root.exists():
        return ALLOW
    cap = quota_mb * _MB
    used = dir_size_bytes(root, cap_bytes=cap)
    if used >= cap:
        return deny(
            f"Disk quota exceeded for {root}: {used / _MB:.1f} MB used ≥ {quota_mb} MB cap "
            f"(max_artifact_dir_mb). Stopping this session — clear old artifacts or raise the cap."
        )
    return ALLOW

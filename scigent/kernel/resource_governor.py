"""Resource governance — the artifact-directory disk backstop (d7, SOFT-1361).

The ``ResourceGovernor`` is the single object the kernel consults to decide whether to KEEP
GOING or STOP-WITH-MESSAGE. Every check returns the shared :class:`~scigent.kernel.policy_types.Decision`
— a quota breach is ``deny(reason)``, never ``escalate``. The governor checks the session artifact
directory once per kernel iteration and stops the next iteration after the configured disk quota is
reached. Worker turns and delegation retain their separate iteration, depth, concurrency, and
wall-clock bounds.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from scigent.kernel.disk_quota import check_disk_quota
from scigent.kernel.policy_types import ALLOW, Decision

if TYPE_CHECKING:
    from pathlib import Path

    from scigent.config import ScigentConfig


@dataclass(frozen=True, slots=True)
class ResourceGovernor:
    """Disk backstop built once per session alongside the write policy."""

    config: ScigentConfig
    artifact_dir: Path | None = None

    def check(self) -> Decision:
        """Run the disk backstop once per kernel iteration."""
        return self.check_disk_quota()

    def check_disk_quota(self) -> Decision:
        """Bound the artifact dir at ``config.max_artifact_dir_mb``.

        ``ALLOW`` when no artifact dir is set or the quota is disabled.
        """
        if self.artifact_dir is None:
            return ALLOW
        return check_disk_quota(self.artifact_dir, self.config.max_artifact_dir_mb)

"""Code-dev wiring into a starting gateway: the code graph and the graph tools.

The general workspace lifecycle (attach, turn end, flush before park, detach, shutdown) and the session's
reach and authority are :mod:`scigent.workspace`. A session is a code session when its persona's
``capability_profile`` is :data:`CODE_DEV_PROFILE`; such a persona needs a directory at creation.
"""

from __future__ import annotations

import logging
from typing import Any, Final

__all__ = ["CODE_DEV_PROFILE", "install", "is_code_dev_manifest"]

log = logging.getLogger(__name__)

CODE_DEV_PROFILE: Final = "code_dev"


def is_code_dev_manifest(manifest: object) -> bool:
    """Whether a persona manifest is a code-dev persona (needs an active directory)."""
    return getattr(manifest, "capability_profile", None) == CODE_DEV_PROFILE


def install(*, config: Any = None) -> None:
    """Wire the code layer into a starting gateway, after :func:`scigent.workspace.integration.install`; never raises."""
    try:
        from scigent.code_dev import assembly

        assembly.install_graph(config)
    except Exception:  # noqa: BLE001 - a failed wiring leaves the graph tools unwired (they refuse)
        log.exception("code-dev: startup wiring failed; the graph tools stay unwired")

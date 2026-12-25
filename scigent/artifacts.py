"""Central ARTIFACT_DIR resolution (SOFT-2643, SOFT-2918).

One helper for the local surfaces (session workdir, run_python sandbox, local script runner).
Layout:
``<root>/<user or 'local'>/<ancestor>/…/<parent>/<session or 'unscoped'>[/<run>-<uid>]``.

The session segment is expanded into its full delegation chain (SOFT-2918) so a child session's
artifacts nest under the parent's directory — otherwise a parent's artifact view sits at
``<root>/<user>/<parent>/`` while the delegate writes to a sibling ``<root>/<user>/<child>/``
that the parent never sees. Top-level (no-parent) sessions produce the same single-segment leaf
as before.

Root: :attr:`ScigentConfig.artifacts_root` (env ``SCIGENT_ARTIFACTS_ROOT``, default
``<scigent_home>/TARASessions``) — anchors ALL surfaces.

Env feeds the config field via default_factory; this module reads config, never env. The bare
``ARTIFACT_DIR`` name is reserved for the RESOLVED LEAF (sandbox namespace var) — config picks the
ROOT, ``ARTIFACT_DIR`` is always the leaf.
"""

from __future__ import annotations

import uuid
from pathlib import Path

from scigent.config import ScigentConfig


def resolve_artifact_dir(
    *,
    user: str = "",
    session_id: str = "",
    run_name: str | None = None,
    config: ScigentConfig | None = None,
) -> Path:
    """Return ``<root>/<user or 'local'>/<ancestor>/…/<self or 'unscoped'>[/<run_name>-<uid>]``.

    Root: ``artifacts_root``.
    User: auto-looked-up via :meth:`StateDB.get_session_owner` when ``user`` is omitted and
    ``session_id`` is given; pass ``user`` explicitly to skip that lookup. Session segment:
    expanded into the full delegation chain via :meth:`StateDB.session_ancestors` (SOFT-2918) so
    delegates nest under their parent. Top-level sessions and unknown session ids produce a
    single ``<session_id>`` segment — no behavior change for the non-delegate case. ``run_name``,
    if set, appends a fresh 8-hex uid so resubmits under the same name don't collide.
    """
    cfg = config or ScigentConfig.from_env()
    if session_id:
        from scigent.state.db import get_state_db

        db = get_state_db(cfg)
        if not user:
            user = db.get_session_owner(session_id, default="") or ""
        chain = list(reversed(list(db.session_ancestors(session_id))))
    else:
        chain = ["unscoped"]
    leaf = cfg.artifacts_root / (user or "local")
    for segment in chain:
        leaf = leaf / segment
    if run_name:
        leaf = leaf / f"{run_name}-{uuid.uuid4().hex[:8]}"
    return leaf

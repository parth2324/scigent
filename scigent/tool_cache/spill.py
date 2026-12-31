"""Whole copies of capped tool results, kept for a while in the session scratchpad's ``tmp`` folder."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path

logger = logging.getLogger(__name__)

TMP_DIR = "tmp"


def spill_result(session_id: str | None, tool: str, text: str) -> str | None:
    """Save ``text`` under the session scratchpad's ``tmp`` folder and return its path, or None when it cannot."""
    if not session_id:
        return None
    try:
        from scigent.config import ScigentConfig
        from scigent.workspace.access import resolver

        pad = resolver().scratchpad(session_id)
        if not pad:
            return None
        folder = Path(pad) / TMP_DIR
        folder.mkdir(parents=True, exist_ok=True)
        data = _pageable(text).encode("utf-8")
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", tool) or "tool"
        path = folder / f"{name}-{hashlib.sha256(data).hexdigest()[:12]}.txt"
        if not path.exists():
            part = path.with_suffix(".part")
            part.write_bytes(data)
            os.replace(part, path)
        _prune(folder, ScigentConfig.from_env().tool_cache_ttl_seconds, keep=path)
        return str(path)
    except Exception:  # noqa: BLE001
        logger.warning("could not save the full result of %r for session %s", tool, session_id, exc_info=True)
        return None


def _pageable(text: str) -> str:
    """``text`` with JSON laid out one value per line, so a line-paged reader can walk it."""
    try:
        return json.dumps(json.loads(text), indent=1, ensure_ascii=False)
    except (ValueError, RecursionError):
        return text


def _prune(folder: Path, ttl_seconds: int, *, keep: Path) -> None:
    """Delete saved results older than ``ttl_seconds``, never ``keep``."""
    cutoff = time.time() - ttl_seconds
    for old in folder.iterdir():
        try:
            if old != keep and old.is_file() and old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            continue

"""f7 PR3 — per-project curator scheduler dotfile (SOFT-1325).

A tiny, dependency-free state machine over a per-project JSON dotfile
``project_dir(project_id)/.f7_curator_state``. It records the wall-clock cadence
of the no-daemon curator consolidation pass: when it last ran, how many times,
whether it is paused, and where the last report landed.

No daemon, no cron (decision #9): the post-turn ticker (``agent.py:_spawn_bg_review``)
asks ``should_run_now`` once per completed turn; eligibility is purely a wall-clock
interval (``config.curator_interval_days``) with a first-run-defer so a brand-new
project doesn't fire on turn one. Writes are atomic (mkstemp + fsync + os.replace)
and every read tolerates a missing/corrupt file by returning the default — the
scheduler must never raise into the host turn.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scigent.config import ScigentConfig

logger = logging.getLogger(__name__)

_STATE_FILENAME = ".f7_curator_state"
_DEFAULT_STATE: dict = {"last_run_at": None, "run_count": 0, "paused": False, "last_report_path": None}


def _state_path(config: ScigentConfig, project_id: str) -> Path:
    return config.project_dir(project_id) / _STATE_FILENAME


def _parse(value: str | None) -> datetime | None:
    """Parse an ISO timestamp defensively; tz-naive is treated as UTC."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def load_state(*, config: ScigentConfig, project_id: str) -> dict:
    """Return the project's scheduler state, or a fresh default on missing/corrupt file.

    Always returns a dict carrying every default key (so callers can read keys without
    ``.get`` guards); unknown keys in the file are dropped to keep the schema stable.
    """
    path = _state_path(config, project_id)
    state = dict(_DEFAULT_STATE)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k in _DEFAULT_STATE:
                if k in raw:
                    state[k] = raw[k]
    except (FileNotFoundError, ValueError, OSError):
        # Missing or corrupt -> default. The scheduler is best-effort; never raise.
        pass
    return state


def _write_state(*, config: ScigentConfig, project_id: str, state: dict) -> None:
    """Atomically persist the state dict (mkstemp in the target dir + fsync + os.replace)."""
    path = _state_path(config, project_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({k: state.get(k, _DEFAULT_STATE[k]) for k in _DEFAULT_STATE}, indent=2)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".f7_curator_state.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError:
        logger.debug("curator schedule write failed for project %s", project_id, exc_info=True)
        try:
            os.unlink(tmp)
        except OSError:
            pass


def should_run_now(*, config: ScigentConfig, project_id: str, now: datetime | None = None) -> bool:
    """Eligibility for an automatic (trigger) consolidation pass.

    Rules: ``paused`` -> False; no ``last_run_at`` yet -> SEED it to ``now`` and return
    False (first-run-defer: never fire on a project's first turn); else eligible when
    ``now - last_run_at >= curator_interval_days``. Manual ``scigent skills curator run``
    bypasses this entirely (it does not call this function).
    """
    now = now or datetime.now(timezone.utc)
    state = load_state(config=config, project_id=project_id)
    if state.get("paused"):
        return False
    last = _parse(state.get("last_run_at"))
    if last is None:
        # First-run-defer (also reseeds a corrupt/missing timestamp). Not a run -> no bump.
        state["last_run_at"] = now.isoformat()
        _write_state(config=config, project_id=project_id, state=state)
        return False
    interval = timedelta(days=max(0, int(config.curator_interval_days)))
    return (now - last) >= interval


def mark_run_started(*, config: ScigentConfig, project_id: str, now: datetime | None = None) -> None:
    """Bump ``last_run_at`` to ``now`` and increment ``run_count`` (called at pass START)."""
    now = now or datetime.now(timezone.utc)
    state = load_state(config=config, project_id=project_id)
    state["last_run_at"] = now.isoformat()
    state["run_count"] = int(state.get("run_count") or 0) + 1
    _write_state(config=config, project_id=project_id, state=state)


def set_paused(*, config: ScigentConfig, project_id: str, paused: bool) -> None:
    state = load_state(config=config, project_id=project_id)
    state["paused"] = bool(paused)
    _write_state(config=config, project_id=project_id, state=state)


def set_last_report_path(*, config: ScigentConfig, project_id: str, path: str) -> None:
    state = load_state(config=config, project_id=project_id)
    state["last_report_path"] = str(path)
    _write_state(config=config, project_id=project_id, state=state)


def next_eligible_at(*, config: ScigentConfig, project_id: str) -> datetime | None:
    """When the next automatic pass becomes eligible (for `status`), or None if never run."""
    last = _parse(load_state(config=config, project_id=project_id).get("last_run_at"))
    if last is None:
        return None
    return last + timedelta(days=max(0, int(config.curator_interval_days)))

"""Autonomy modes 0-3 (``scigent_throttling_plan.md`` §C, owner decisions 2026-12-24 X4 / Q5).

Four modes: 0 step-by-step, 1 plan first, 2 checkpoints, 3 autonomous. This module is the one home of

* the **persisted mode store** - a small JSON file in the per-user settings directory, OUTSIDE
  ``SCIGENT_HOME`` (the mode is privilege-bearing; the agent can write inside its home, so a settings
  file there would repeat the ``.env`` mistake). A directory that resolves inside ``SCIGENT_HOME`` is
  refused: reads see nothing, writes raise :class:`AutonomyStoreError`;
* **inheritance** - a delegated child inherits its parent's mode at any depth and can only narrow it
  (a lower number is more restrictive): the effective mode is the minimum over the explicit modes on
  the delegation chain, with the global default standing in for a root that has no explicit choice;
* the **per-turn unit** - :func:`turn_overlay` renders the effective mode's text from the single
  authored prompt file ``scigent/prompts/autonomy_modes.md`` (CLAUDE.md: one authored home);
* the **delegation rule** - :func:`spawn_refusal`: mode 0 allows no children at all (Q5).

"Configured" matters: with no explicit mode anywhere on a session's chain and no explicit global
default, nothing is injected (today's behaviour, byte for byte). Once a mode is chosen - mode 3
included - its text rides every turn, so a session switched from 0 back to 3 is told so.

Provider-free and Qt-free: it must not import ``scigent.platforms``, the kernel or a provider. The
delegation chain is supplied by the caller (``ancestors``), or read lazily from the state DB, and only
when the store holds a configured mode at all.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Final

logger = logging.getLogger(__name__)

STEP_BY_STEP: Final = 0
PLAN_FIRST: Final = 1
CHECKPOINTS: Final = 2
AUTONOMOUS: Final = 3
AUTONOMY_MODES: Final[tuple[int, ...]] = (STEP_BY_STEP, PLAN_FIRST, CHECKPOINTS, AUTONOMOUS)
#: The mode of a session nothing was configured for (today's behaviour).
DEFAULT_MODE: Final = AUTONOMOUS
#: Modes whose text tells the model how to ask (they stop for an answer).
_ASKING_MODES: Final = frozenset({STEP_BY_STEP, PLAN_FIRST, CHECKPOINTS})

#: The store file name inside the settings directory.
STORE_FILE: Final = "autonomy.json"
_STORE_VERSION: Final = 1
#: How far up a delegation chain inheritance walks (a backstop over ``max_delegation_depth``).
MAX_CHAIN_HOPS: Final = 32

#: The one authored home of the model-facing mode texts.
UNIT_FILE: Final = Path(__file__).resolve().parents[1] / "prompts" / "autonomy_modes.md"
_SECTION_RE: Final = re.compile(r"^<!-- section: ([a-z0-9-]+) -->[ \t]*$", re.MULTILINE)
_PLACEHOLDER_RE: Final = re.compile(r"\{\{([a-z_]+)\}\}")

#: ``ancestors(session_id)`` -> the delegation chain at and above ``session_id``, nearest first
#: (``session_id`` itself first).
AncestorsFn = Callable[[str], Iterable[str]]


class AutonomyStoreError(RuntimeError):
    """The mode store cannot be written (refused location, or an I/O failure)."""


def coerce_mode(value: Any) -> int:
    """``value`` as a mode 0..3. Raises ``ValueError`` for anything else (bools and strings included)."""
    if isinstance(value, bool) or not isinstance(value, int) or int(value) not in AUTONOMY_MODES:
        raise ValueError(f"autonomy mode must be one of {AUTONOMY_MODES}, got {value!r}")
    return int(value)


def _valid(value: Any) -> int | None:
    try:
        return coerce_mode(value)
    except ValueError:
        return None


# ---------------------------------------------------------------------------------- settings dir


def _scigent_home() -> Path:
    return Path(os.environ.get("SCIGENT_HOME") or Path.home() / ".scigent_v2")


def settings_dir() -> Path:
    """The per-user settings directory (the launcher's config dir), never inside ``SCIGENT_HOME``.

    Same locations as ``scigent_launcher.paths.user_dirs().config``: the launcher's own
    ``SCIGENT_LAUNCHER_DATA_DIR`` override puts it at ``<dir>/config``; otherwise
    ``%APPDATA%/Scigent`` (Windows), ``~/Library/Application Support/Scigent/config`` (macOS) or
    ``$XDG_CONFIG_HOME/scigent`` (elsewhere). There is deliberately no scigent-level env override: an
    agent able to write ``SCIGENT_HOME/.env`` must not be able to point the store at a file it owns.
    """
    override = os.environ.get("SCIGENT_LAUNCHER_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser() / "config"
    home = Path.home()
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming") / "Scigent"
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Scigent" / "config"
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else home / ".config"
    return base / "scigent"


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return False
    return True


# ---------------------------------------------------------------------------------------- store


class ModeStore:
    """The persisted modes: ``{"version": 1, "default": <mode>?, "sessions": {<id>: <mode>}}``.

    Reads are cached on the file's ``(mtime_ns, size)`` so a per-turn read costs one ``stat``; another
    process's write (the desktop UI sets, the session host reads) is picked up on the next read.
    Writes replace the file atomically. Invalid entries read as absent; a corrupt file reads as empty
    (logged). ``refused`` stores (inside ``SCIGENT_HOME``) read as empty and never write.
    """

    def __init__(self, path: Path, *, scigent_home: Path | None = None) -> None:
        self.path = Path(path)
        home = scigent_home if scigent_home is not None else _scigent_home()
        self.refused = _inside(self.path.parent, home)
        if self.refused:
            logger.warning("autonomy: refusing a mode store inside SCIGENT_HOME (%s)", self.path)
        self._lock = threading.Lock()
        self._stamp: tuple[int, int] | None = None
        self._data: dict[str, Any] = {}

    # -- reads ---------------------------------------------------------------------------------------

    def _load_locked(self) -> dict[str, Any]:
        if self.refused:
            return {}
        try:
            st = self.path.stat()
        except FileNotFoundError:
            self._stamp, self._data = None, {}
            return self._data
        except OSError:
            logger.warning("autonomy: cannot stat %s", self.path, exc_info=True)
            return self._data
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp == self._stamp:
            return self._data
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("autonomy: unreadable mode store %s; reading it as empty", self.path, exc_info=True)
            raw = {}
        self._stamp, self._data = stamp, self._normalize(raw)
        return self._data

    @staticmethod
    def _normalize(raw: Any) -> dict[str, Any]:
        if not isinstance(raw, Mapping):
            return {}
        out: dict[str, Any] = {}
        default = _valid(raw.get("default"))
        if default is not None:
            out["default"] = default
        sessions = raw.get("sessions")
        if isinstance(sessions, Mapping):
            clean = {str(k): v for k, v in sessions.items() if isinstance(k, str) and k and _valid(v) is not None}
            if clean:
                out["sessions"] = clean
        return out

    def snapshot(self) -> dict[str, Any]:
        """A copy of the normalized contents (``default`` / ``sessions`` present only when set)."""
        with self._lock:
            data = self._load_locked()
            return {**data, **({"sessions": dict(data["sessions"])} if "sessions" in data else {})}

    def is_configured(self) -> bool:
        """True when any mode is stored (a session's or the default)."""
        with self._lock:
            return bool(self._load_locked())

    def explicit(self, session_id: str) -> int | None:
        """The mode chosen for ``session_id`` itself, or ``None``."""
        with self._lock:
            return self._load_locked().get("sessions", {}).get(session_id)

    def default(self) -> int | None:
        """The explicitly chosen global default, or ``None`` (then :data:`DEFAULT_MODE` applies)."""
        with self._lock:
            return self._load_locked().get("default")

    # -- writes --------------------------------------------------------------------------------------

    def set_session(self, session_id: str, mode: int | None) -> None:
        """Choose ``mode`` for ``session_id`` (``None`` clears it, so the session inherits again)."""
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id must be a non-empty string")
        value = None if mode is None else coerce_mode(mode)
        with self._lock:
            data = dict(self._load_locked())
            sessions = dict(data.get("sessions", {}))
            if value is None:
                sessions.pop(session_id, None)
            else:
                sessions[session_id] = value
            data["sessions"] = sessions
            self._write_locked(data)

    def set_default(self, mode: int | None) -> None:
        """Choose the global default (``None`` clears it back to :data:`DEFAULT_MODE`, unconfigured)."""
        value = None if mode is None else coerce_mode(mode)
        with self._lock:
            data = dict(self._load_locked())
            if value is None:
                data.pop("default", None)
            else:
                data["default"] = value
            self._write_locked(data)

    def _write_locked(self, data: dict[str, Any]) -> None:
        if self.refused:
            raise AutonomyStoreError(f"refusing to write the autonomy mode store inside SCIGENT_HOME: {self.path}")
        doc: dict[str, Any] = {"version": _STORE_VERSION}
        if "default" in data:
            doc["default"] = data["default"]
        doc["sessions"] = dict(sorted(data.get("sessions", {}).items()))
        payload = json.dumps(doc, indent=1, sort_keys=True) + "\n"
        tmp: str | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".autonomy-", suffix=".tmp", dir=self.path.parent)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
            os.replace(tmp, self.path)
            tmp = None
        except OSError as exc:
            raise AutonomyStoreError(f"cannot write the autonomy mode store {self.path}: {exc}") from exc
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        self._stamp = None  # re-read (and re-stamp) on the next access
        self._data = self._normalize(doc)


_STORE_LOCK = threading.Lock()
_store: ModeStore | None = None


def store() -> ModeStore:
    """The process mode store (created lazily at :func:`settings_dir`)."""
    global _store
    with _STORE_LOCK:
        if _store is None:
            _store = ModeStore(settings_dir() / STORE_FILE)
        return _store


def install_store(new: ModeStore | None) -> None:
    """Use ``new`` as the process store (tests; ``None`` re-resolves lazily on the next use)."""
    global _store
    with _STORE_LOCK:
        _store = new


# ---------------------------------------------------------------------------------- inheritance


def state_db_ancestors(session_id: str) -> Iterable[str]:
    """The DELEGATION chain at and above ``session_id`` from the process state DB (``delegate`` edges
    only: a fork or detach is an independent session and does not inherit)."""
    from scigent.state.db import get_state_db

    return get_state_db().session_ancestors(session_id, max_depth=MAX_CHAIN_HOPS, spawn_kind="delegate")


@dataclass(frozen=True, slots=True)
class ModeResolution:
    """The effective mode of a session: ``mode`` 0..3; ``configured`` is False when nothing on the chain
    (nor the default) was chosen; ``source`` names the session whose explicit choice won, ``"default"``
    for the global default, ``None`` when unconfigured."""

    mode: int
    configured: bool
    source: str | None


def _chain(session_id: str, ancestors: AncestorsFn | None) -> list[str]:
    fn = ancestors if ancestors is not None else state_db_ancestors
    chain: list[str] = [session_id]
    try:
        for sid in fn(session_id):
            if sid == session_id and len(chain) == 1:
                continue  # the chain is reflexive: its first item is the session itself
            if not isinstance(sid, str) or not sid or sid in chain:
                break  # malformed or cyclic lineage: stop at what is known
            chain.append(sid)
            if len(chain) > MAX_CHAIN_HOPS:
                break
    except Exception:  # noqa: BLE001 - an unreadable lineage reads as a root session, never a crash
        logger.warning("autonomy: delegation chain of %s unavailable; treating it as a root", session_id, exc_info=True)
    return chain


def resolve(
    session_id: str, *, ancestors: AncestorsFn | None = None, mode_store: ModeStore | None = None
) -> ModeResolution:
    """The effective mode of ``session_id`` (any depth): the minimum of the explicit modes on its
    delegation chain, the global default standing in for a root without an explicit mode."""
    st = mode_store if mode_store is not None else store()
    data = st.snapshot()
    if not data:
        return ModeResolution(DEFAULT_MODE, False, None)  # nothing configured: no chain walk, no DB
    sessions: Mapping[str, int] = data.get("sessions", {})
    chain = _chain(session_id, ancestors)
    candidates: list[tuple[int, str]] = [(sessions[sid], sid) for sid in chain if sid in sessions]
    if chain[-1] not in sessions and "default" in data:
        candidates.append((data["default"], "default"))
    if not candidates:
        return ModeResolution(DEFAULT_MODE, False, None)
    mode, source = min(candidates, key=lambda c: c[0])
    return ModeResolution(mode, True, source)


def effective_mode(session_id: str, *, ancestors: AncestorsFn | None = None) -> int:
    """The effective mode 0..3 of ``session_id`` (:data:`DEFAULT_MODE` when nothing is configured)."""
    return resolve(session_id, ancestors=ancestors).mode


# ------------------------------------------------------------------------------- model-facing text


@lru_cache(maxsize=1)
def _sections() -> dict[str, str]:
    text = UNIT_FILE.read_text(encoding="utf-8")
    marks = list(_SECTION_RE.finditer(text))
    if not marks:
        raise ValueError(f"autonomy unit {UNIT_FILE} has no sections")
    out: dict[str, str] = {}
    for k, m in enumerate(marks):
        end = marks[k + 1].start() if k + 1 < len(marks) else len(text)
        out[m.group(1)] = text[m.end() : end].strip()
    return out


def unit_section(name: str) -> str:
    """One named section of the autonomy unit (stripped). ``KeyError`` when absent."""
    sections = _sections()
    if name not in sections:
        raise KeyError(f"{UNIT_FILE.name} has no section {name!r}")
    return sections[name]


def _fill(template: str, values: Mapping[str, str]) -> str:
    def sub(m: re.Match[str]) -> str:
        if m.group(1) not in values:
            raise KeyError(f"no value for autonomy placeholder {{{{{m.group(1)}}}}}")
        return values[m.group(1)]

    return _PLACEHOLDER_RE.sub(sub, template)


def mode_text(mode: int) -> str:
    """The full per-turn unit for ``mode`` (frame + mode body, + the asking line for modes 0-2)."""
    value = coerce_mode(mode)
    body = unit_section(f"mode-{value}")
    if value in _ASKING_MODES:
        body = f"{body}\n{unit_section('asking')}"
    return _fill(unit_section("frame"), {"level": str(value), "body": body})


def turn_overlay(session_id: str, *, ancestors: AncestorsFn | None = None) -> str:
    """The text injected into this turn of ``session_id``: its effective mode's unit, or ``""`` when no
    mode is configured on its chain (nothing injected, today's behaviour)."""
    res = resolve(session_id, ancestors=ancestors)
    return mode_text(res.mode) if res.configured else ""


def spawn_refusal(session_id: str, *, ancestors: AncestorsFn | None = None) -> dict[str, Any] | None:
    """The delegation tools' refusal when ``session_id`` may not spawn children (mode 0, Q5), else
    ``None``. A failing lookup allows (the depth and capacity gates still apply)."""
    try:
        res = resolve(session_id, ancestors=ancestors)
    except Exception:  # noqa: BLE001 - a broken store must not wedge delegation; logged
        logger.warning("autonomy: mode lookup failed for %s", session_id, exc_info=True)
        return None
    if res.mode != STEP_BY_STEP:
        return None
    return {
        "ok": False,
        "error": "autonomy_mode_forbids_delegation",
        "autonomy_mode": STEP_BY_STEP,
        "hint": unit_section("spawn-refused"),
    }

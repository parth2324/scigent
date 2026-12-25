"""The per-turn active-directory line (plan 01 3.5, item WS3).

The CLI reads the system prompt once per process, so a code-dev session's CURRENT directory reaches
the model as a per-turn context line (``TurnBinding.additional_context`` on the live path, the
``extra["additional_context"]`` equivalent on the one-shot path; wired by Wave 5 item I6, later the
throttling T1 contributor registry). This module only renders the line; it is the one authored home
of its wording.

:func:`active_dir_turn_lines` returns ``[]`` for every session that is not a code-dev session, so the
contributor is a no-op for the science personas and for rows that predate the ``active_dir`` column.

Shape (a single line; the parenthesised notes appear only when they apply)::

    Active directory: /abs/repo/src (inside parent's ./src; write root: /abs/repo; buffer: 3 pending, 1 failed)
    Active directory: /abs/gone (missing: call change_directory)
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from typing import Any

from scigent.code_dev.interfaces import ActiveDir, BufferStatus
from scigent.code_dev.workspace.active_dir import display, is_within, make_active_dir

__all__ = [
    "ACTIVE_DIRECTORY_UNIT",
    "CODE_DEV_PERSONAS",
    "TURN_LINE_PREFIX",
    "PersonaPredicate",
    "active_dir_turn_lines",
    "is_code_persona",
]

TURN_LINE_PREFIX = "Active directory: "
ACTIVE_DIRECTORY_UNIT = "active_directory"
"""The prompt unit (``AgentManifest.prompt_units``, item I1/I2) whose presence marks a code persona."""

CODE_DEV_PERSONAS: frozenset[str] = frozenset({"code_dev"})
"""Persona names treated as code-dev before ``prompt_units`` lands (bench arms use ``code_dev_*``)."""

PersonaPredicate = Callable[["str | None"], bool]

_FIELD_PERSONA = "active_agent_id"
_FIELD_ACTIVE_DIR = "active_dir"
_FIELD_WRITE_ROOT = "write_root"


def _field(obj: object, name: str) -> Any:
    """``obj[name]`` for a mapping, ``obj.name`` for an ORM row or dataclass; ``None`` if absent."""
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def _by_name(agent_id: str) -> bool:
    return agent_id in CODE_DEV_PERSONAS or any(agent_id.startswith(f"{p}_") for p in CODE_DEV_PERSONAS)


def is_code_persona(agent_id: str | None) -> bool:
    """Whether ``agent_id`` runs the code-dev machinery: its manifest lists the ``active_directory``
    prompt unit, or (before that field exists) its name is ``code_dev`` / ``code_dev_*``. Never
    raises: a registry failure falls back to the name rule."""
    if not isinstance(agent_id, str) or not agent_id:
        return False
    if _by_name(agent_id):
        return True
    try:
        from scigent.agents.registry import get_agents_registry

        manifest = get_agents_registry().get(agent_id)
    except Exception:  # noqa: BLE001 - a registry fault must not break a turn; the name rule decides
        return False
    units = getattr(manifest, "prompt_units", None)
    return isinstance(units, (list, tuple, frozenset, set)) and ACTIVE_DIRECTORY_UNIT in units


def _as_active_dir(value: object) -> ActiveDir | None:
    if isinstance(value, ActiveDir):
        return value
    if isinstance(value, os.PathLike):
        value = os.fspath(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return make_active_dir(value)
    except ValueError:
        return None


def _parent_dir(parent: object) -> ActiveDir | None:
    if parent is None or isinstance(parent, (str, os.PathLike, ActiveDir)):
        return _as_active_dir(parent)
    return _as_active_dir(_field(parent, _FIELD_ACTIVE_DIR))


def active_dir_turn_lines(
    session_row: Mapping[str, Any] | object,
    *,
    parent: Mapping[str, Any] | object | str | ActiveDir | None = None,
    buffer: BufferStatus | None = None,
    is_code: PersonaPredicate | None = None,
    is_dir: Callable[[str], bool] | None = os.path.isdir,
) -> list[str]:
    """The turn-context lines for ``session_row`` (a ``sessions`` row as a mapping or ORM object).

    ``[]`` unless the row's persona is a code persona AND it has a usable ``active_dir``. Otherwise
    one line: the logical path, then optional notes:

    - ``inside parent's ./sub`` when ``parent`` (the parent's row, or its directory) is given and the
      session sits strictly below it;
    - ``write root: <path>`` when the row's ``write_root`` differs from the active directory (a ``cd``
      never moves the write root, so the model sees where pre-approved writes stop);
    - ``buffer: N pending[, M failed]`` from ``buffer`` when anything is pending or failed;
    - ``missing: call change_directory`` when ``is_dir`` says the directory is gone (pass
      ``is_dir=None`` to skip the probe).

    Never raises on bad row data."""
    persona = _field(session_row, _FIELD_PERSONA)
    if not (is_code or is_code_persona)(persona if isinstance(persona, str) else None):
        return []
    cur = _as_active_dir(_field(session_row, _FIELD_ACTIVE_DIR))
    if cur is None:
        return []

    notes: list[str] = []
    if is_dir is not None:
        try:
            missing = not is_dir(cur.real)
        except OSError:
            missing = True
        if missing:
            notes.append("missing: call change_directory")
    par = _parent_dir(parent)
    if par is not None and par.key != cur.key and is_within(cur.key, par.key):
        notes.append(f"inside parent's {display(cur, relative_to=par)}")
    root = _as_active_dir(_field(session_row, _FIELD_WRITE_ROOT))
    if root is not None and root.key != cur.key:
        notes.append(f"write root: {root.logical}")
    if buffer is not None and (buffer.pending_regions > 0 or buffer.failed_regions > 0):
        text = f"buffer: {max(buffer.pending_regions, 0)} pending"
        if buffer.failed_regions > 0:
            text += f", {buffer.failed_regions} failed"
        notes.append(text)

    line = TURN_LINE_PREFIX + cur.logical
    if notes:
        line += f" ({'; '.join(notes)})"
    return [line]

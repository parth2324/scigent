"""Bundled prompt assets + a small loader.

Prompt text that an operator might want to tune — agent identities, the reviewer
rubric, programmatic-check reminders — lives in markdown files alongside this
module rather than inline in code, so it can be edited and reviewed without a
code diff. ``load_prompt`` reads one of those files with an optional inline
fallback, mirroring the on-disk pattern in ``scigent.kernel.gates._load_base_rubric``.

Callers that assemble the system prompt (e.g. ``ScigentAgent._build_system_prompt``)
must pass an explicit ``default`` for assets that may degrade to inline text. The
required ``_specialist_contract.md`` and ``delegate_worker.system_prompt.md`` assets
are deliberate exceptions: their callers pass no ``default`` and fail loud.
"""

from __future__ import annotations

from pathlib import Path

_PROMPTS_DIR = Path(__file__).resolve().parent


def load_prompt(name: str, *, default: str | None = None) -> str:
    """Return the text of a bundled prompt asset.

    Parameters
    ----------
    name:
        File name relative to the prompts directory, e.g.
        ``"scigent_host.system_prompt.md"``.
    default:
        Inline text returned (stripped) when the asset is absent. When ``None``
        and the file is missing, raise ``FileNotFoundError`` — pass an explicit
        ``default`` for any layer that must never hard-fail prompt assembly.

    Returns
    -------
    str
        The asset's contents stripped of surrounding whitespace, or the stripped
        ``default`` when the asset is absent.

    Raises
    ------
    FileNotFoundError
        If the asset is missing and no ``default`` was provided.
    """
    path = _PROMPTS_DIR / name
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    if default is not None:
        return default.strip()
    raise FileNotFoundError(f"Prompt asset missing: {path}")

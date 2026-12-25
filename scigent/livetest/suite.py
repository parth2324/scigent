"""Suite models + loaders for the live-test harness (SOFT-1761).

A ``Suite`` is a named, ordered list of ``Case`` prompts run against real SCIGENT
in one ``mode`` (``chat`` = one multi-turn pty session; ``ask`` = one subprocess
per case; ``gateway`` = one multi-turn IN-PROCESS session with no pty, driving
``ScigentGateway.run_turn`` directly — the only mode usable from a non-interactive
process such as an agent session or CI, SOFT-2724). Optional ``Expect`` hints are
*aids for the invoking Claude session*, never autonomous verdicts (the harness
captures and presents; Claude judges).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal, get_args

import yaml
from pydantic import BaseModel, Field


class Expect(BaseModel):
    """Optional, lightweight accuracy hints for a case (never a verdict).

    Attributes
    ----------
    contains
        Substrings expected somewhere in the answer text.
    regex
        Regex patterns expected to match the answer text.
    tool_fired
        Tool names expected in the case's ``tool_audit`` rows.
    skill_loaded
        Skill names expected to have loaded for the case (SOFT-1922 / LT3-2). An advisory
        right-skill hint, evaluated against the case's ``skill_load`` traces — never a verdict.
    table_header
        Exact ordered cells expected in a Markdown table header. Compared as a parsed cell list
        rather than a substring, so missing, extra, or reordered columns fail.
    dataset
        Dataset the answer should be grounded in (advisory label).
    """

    contains: list[str] = Field(default_factory=list)
    regex: list[str] = Field(default_factory=list)
    tool_fired: list[str] = Field(default_factory=list)
    skill_loaded: list[str] = Field(default_factory=list)
    table_header: list[str] | None = None
    dataset: str | None = None


class Case(BaseModel):
    """A single prompt sent to SCIGENT, with optional expectation hints."""

    id: str
    prompt: str
    expect: Expect | None = None


class Suite(BaseModel):
    """A named, ordered collection of cases run in one mode.

    Attributes
    ----------
    persona
        Optional agent persona to run the suite AS (SOFT-1919 / LT2-4). ``None`` ⇒ the
        default ``scigent_host``. Validated against the agents registry by :func:`load_suite`
        (not in the pydantic model — an unknown name must fail loudly at load/CLI, and the
        registry is a heavier dependency than the model layer should carry).
    """

    name: str
    mode: Literal["chat", "ask", "gateway"] = "chat"
    per_turn_timeout_s: int = 180
    persona: str | None = None
    cases: list[Case]


#: The legal ``Suite.mode`` values, DERIVED from the annotation above — never hand-maintained.
#: ``scigent/cli.py`` validates ``--mode`` against this tuple; a second hardcoded list there would drift
#: silently the moment a mode is added to one and not the other (SOFT-2724).
SUITE_MODES: tuple[str, ...] = get_args(Suite.model_fields["mode"].annotation)

#: Does a mode run every case on ONE session? ``report.py`` needs this to decide whether per-case
#: telemetry must be scoped by turn range: on a shared session an unscoped read shows each case the
#: union of the whole suite's tools, skills and children — a well-formed and entirely wrong report.
#:
#: TOTAL by construction, not a lookup with a default. A new mode added to the Literal without an
#: entry here raises ``KeyError`` at report time and fails ``test_every_mode_declares_session_sharing``
#: immediately — whereas a ``mode in {...}`` membership test would silently classify it as unshared,
#: which is precisely the cross-contamination direction.
MODE_SHARES_SESSION: dict[str, bool] = {
    "chat": True,  # one pty session for every case
    "ask": False,  # one subprocess, and one session, per case
    "gateway": True,  # one in-process session for every case
}


def load_suite(path: str | Path) -> Suite:
    """Load a ``Suite`` from a YAML file.

    Parameters
    ----------
    path
        Path to a YAML file matching the ``Suite`` schema.

    Returns
    -------
    Suite
        The validated suite, with the ``$cwd`` token in every case prompt replaced by the
        absolute working directory the harness was invoked from (see below).

    Raises
    ------
    ValueError
        If the suite names a ``persona`` that is not a registered agent.

    Notes
    -----
    A prompt may reference ``$cwd`` to hand the agent an ABSOLUTE path anchored at the
    harness cwd (repo root, where ``scigent livetest`` runs) — e.g. ``$cwd/livetest/fixtures/d``.
    This is substituted once, at load. It exists because since SOFT-2139 no persona is given a
    read working directory — a relative Read/Glob/Grep path is rejected outright — so any SOURCE
    file must be named as an absolute path; ``$cwd`` lets a suite express that absolute source path
    portably instead of hardcoding a machine-specific one.
    """
    # Lazy import: keep the suite model layer free of the agents/registry dependency chain at import time.
    from scigent.agents.registry import validate_persona

    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    suite = Suite.model_validate(data)
    validate_persona(suite.persona)
    cwd = os.getcwd()
    # $library resolves to the durable library root: <artifacts_root>/library. Reads via
    # ScigentConfig so behavior tracks the same cascade documented in scigent/bio_tools/documents/_common.py.
    from scigent.config import ScigentConfig

    library_root = str(ScigentConfig.from_env().artifacts_root / "library")
    for case in suite.cases:
        case.prompt = case.prompt.replace("$library", library_root).replace("$cwd", cwd)
    return suite


def suite_from_prompts(
    prompts: list[str],
    *,
    mode: str = "chat",
    name: str = "adhoc",
    per_turn_timeout_s: int = 180,
    persona: str | None = None,
) -> Suite:
    """Build an ad-hoc ``Suite`` from bare prompts, auto-assigning ids ``q1..qN``.

    Parameters
    ----------
    prompts
        The prompt strings, in order.
    mode
        ``"chat"`` (default), ``"ask"``, or ``"gateway"`` — see :data:`SUITE_MODES`.
    name
        Suite name (default ``"adhoc"``).
    per_turn_timeout_s
        Per-turn wall-clock timeout in seconds.
    persona
        Optional persona to run the suite as (default ``None`` ⇒ ``scigent_host``).

    Returns
    -------
    Suite
        A suite with one ``Case`` per prompt and no ``Expect`` hints.
    """
    cases = [Case(id=f"q{i}", prompt=p) for i, p in enumerate(prompts, start=1)]
    return Suite(name=name, mode=mode, per_turn_timeout_s=per_turn_timeout_s, persona=persona, cases=cases)

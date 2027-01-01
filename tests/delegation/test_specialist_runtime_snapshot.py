"""X1: a delegate's launch-time runtime pin is taken on every provider, relative to the worker provider.

``spawn._specialist_runtime_snapshot`` used to run only under the pay-per-token ``api`` backend and
hard-coded a DeepSeek route for the search personas. It now runs unconditionally and authors no model
id: the root's explicit selection wins, an untouched root uses the persona's tier hint when the worker
provider serves it, else the provider-resolved default.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any

from scigent.config import ScigentConfig
from scigent.delegation import spawn
from scigent.model.runtime_controls import default_initial_runtime_controls, worker_models


class _RuntimeDB:
    def __init__(self, row: dict[str, Any]) -> None:
        self.row = row
        self.asked: list[str] = []

    def get_runtime_control_host(self, session_id: str) -> dict[str, Any]:
        self.asked.append(session_id)
        return self.row


def _snapshot(row: dict[str, Any], persona_model: str) -> Any:
    db = _RuntimeDB(row)
    route = spawn._specialist_runtime_snapshot(
        config=ScigentConfig(),
        parent_session_id="root",
        child_manifest=SimpleNamespace(model=persona_model),
        runtime_db=db,
    )
    assert db.asked == ["root"]
    return route


def test_untouched_root_uses_the_persona_tier_hint_the_provider_serves() -> None:
    models = worker_models()
    persona = models[-1]
    route = _snapshot({}, persona)
    assert route.model == persona
    seeded = default_initial_runtime_controls(ScigentConfig())
    seeded_row = {"specialist_model_override": seeded["specialist_model"]}
    assert _snapshot(seeded_row, persona).model == persona


def test_an_unserved_persona_pin_falls_back_to_the_provider_default() -> None:
    route = _snapshot({}, "gpt-5.6-sol")
    assert route.model in worker_models()
    assert _snapshot({}, "").model == route.model


def test_an_explicit_root_selection_wins_over_the_persona() -> None:
    models = worker_models()
    seeded = default_initial_runtime_controls(ScigentConfig())["specialist_model"]
    chosen = next((m for m in models if m != seeded), None)
    if chosen is None:  # a single-model provider has nothing to choose
        return
    row = {"specialist_model_override": chosen, "specialist_effort_override": "low"}
    route = _snapshot(row, seeded)
    assert (route.model, route.effort) == (chosen, "low")


def test_the_snapshot_authors_no_model_id_and_has_no_backend_gate() -> None:
    from scigent.delegation.child_spec import ChildSpec

    source = inspect.getsource(spawn._specialist_runtime_snapshot) + inspect.getsource(ChildSpec)
    for literal in ("deepseek", "grok", "claude-", "worker_backend"):
        assert literal not in source
    assert not hasattr(spawn, "_SEARCH_PERSONA_RUNTIME_IDS")

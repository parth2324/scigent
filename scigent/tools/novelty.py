"""The ``assess_novelty`` tool over the novelty engine (``scigent.novelty``)."""

from __future__ import annotations

from scigent.novelty.orchestrator import assess_novelty as _assess_novelty
from scigent.tools.wrap import wrap_tool


@wrap_tool()
def assess_novelty(hypothesis: str, context: str = "", **kwargs) -> dict:
    """Context tool entry point for the novelty engine.

    Delegates to the orchestrator (which lazily builds config/registry/router
    defaults) and returns a JSON-serializable dict. Programmatic callers that
    want the typed model import ``scigent.novelty.orchestrator.assess_novelty``
    directly.

    Keeps ``**kwargs`` so the kernel uses its keyword-dispatch path. ``@wrap_tool``
    derives ``input_schema`` from this signature (``hypothesis`` is required,
    ``context`` optional) and enforces the ``{ok}``/never-raise contract
    (SOFT-2100): the empty-hypothesis ``ValueError`` below surfaces to the model
    as ``{ok: false}`` rather than raising out of the tool.
    """
    hyp = str(hypothesis or "").strip()
    if not hyp:
        raise ValueError("assess_novelty requires a non-empty 'hypothesis'.")
    return _assess_novelty(hyp, context=str(context or "")).model_dump()

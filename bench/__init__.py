"""Scigent benchmarks (outside the wheel; see docs/plans/code_dev/05_benchmark.md).

``bench.scigent_loc`` is Track L (model in the loop, subscription-only ``claude -p`` runs);
``bench.runtime`` is Track R (code-dev runtime, no model calls). ``bench.common`` holds the
small helpers both share. Nothing under ``scigent/`` imports this package.
"""

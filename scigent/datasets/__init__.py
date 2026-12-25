"""Dataset catalog — a thin, git-versioned bundled catalog SCIGENT consults to resolve datasets.

See SOFT-2061 (E-REG.1). "Add a dataset = add a git row" under ``_bundled/``.
"""

from __future__ import annotations

from scigent.datasets.catalog import (
    DatasetCatalog,
    get_dataset_catalog,
    is_reachable,
    reset_dataset_catalog_for_tests,
    resolve_manifest_uri,
)
from scigent.datasets.format import Dataset, DatasetEntry, DatasetVersion

__all__ = [
    "Dataset",
    "DatasetCatalog",
    "DatasetEntry",
    "DatasetVersion",
    "get_dataset_catalog",
    "is_reachable",
    "reset_dataset_catalog_for_tests",
    "resolve_manifest_uri",
]

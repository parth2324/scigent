"""The bundled dataset catalog loader (SOFT-2061 / E-REG.1).

One global, git-versioned catalog under ``scigent/datasets/_bundled`` mapping ``(name, version)`` →
``manifest_uri`` + ``format``. SCIGENT consults it to resolve any dataset's manifest — "add a dataset
= add a git row". This is deliberately *additive*: no per-project allowlist and no in-process
tenant isolation. Availability is reachability under the caller's identity; data restriction is
the storage layer's job (see SOFT-2061).

Mirrors the *structure* of :mod:`scigent.tools.registry` (a bundled loader + pydantic model + a
module singleton with a test-reset hatch) but **not** its scoping (no user/project/quarantine
lanes). This is a leaf module: it imports only stdlib + pydantic, never ``scigent.bio_tools``.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

import yaml

from scigent.datasets.format import Dataset, DatasetEntry

logger = logging.getLogger(__name__)

#: The ``scigent/`` package root — the anchor for package-root-relative ``manifest_uri`` values.
SCIGENT_ROOT = Path(__file__).resolve().parents[1]
#: The bundled catalog directory shipped with the package.
_BUNDLED_DIR = Path(__file__).resolve().parent / "_bundled"


def resolve_manifest_uri(uri: str) -> Path:
    """Resolve a catalog ``manifest_uri`` to a concrete filesystem path.

    An absolute path (e.g. ``/mnt/data/...``) is used as-is; a relative path (e.g. an
    in-repo bundled manifest) is resolved against :data:`SCIGENT_ROOT`. Remote schemes are
    rejected at the model layer on the catalog load path (see
    :class:`~scigent.datasets.format.DatasetVersion`), so catalogued URIs never carry one.
    """
    path = Path(uri)
    return path if path.is_absolute() else SCIGENT_ROOT / path


def is_reachable(uri: str) -> bool:
    """Whether the manifest at ``uri`` is present/resolvable, never raising.

    This is the MVP reachability gate: a point-in-time "the manifest file resolves and exists"
    check — *not* a UC-grant readability check (existence ≠ readable under the caller's identity).
    True per-caller readability rides the identity/isolation track (see SOFT-2061). Any
    ``OSError`` (e.g. an unmounted Volume) resolves to ``False``.
    """
    try:
        return resolve_manifest_uri(uri).is_file()
    except OSError:
        return False


class DatasetCatalog:
    """Loads the bundled dataset catalog and resolves ``(name, version)`` → :class:`DatasetEntry`.

    Built once at construction and immutable thereafter (no runtime reload) — so reads need no
    locking. If a ``reload()`` is ever added, revisit that assumption.
    """

    def __init__(self, bundled_dir: Path | None = None) -> None:
        self._datasets: dict[str, Dataset] = {}
        self._load(bundled_dir or _BUNDLED_DIR)

    def _load(self, bundled_dir: Path) -> None:
        for path in sorted(bundled_dir.glob("*.yaml")):
            try:
                dataset = Dataset.from_yaml_file(path)
            except (ValueError, OSError, TypeError, yaml.YAMLError) as exc:
                # from_yaml_file wraps parse/validation errors as ValueError; OSError (missing/
                # unreadable file) is the only one it lets through, so the set stays broad as a
                # belt-and-braces net. Skip+log keeps one bad file from nuking the catalog on
                # E-REG.2's hot path; the CI count-completeness test fails on any skip.
                logger.warning("dataset catalog: skipping unparseable entry %s: %s", path, exc)
                continue
            if dataset.name in self._datasets:
                logger.warning("dataset catalog: duplicate dataset name %r in %s; skipping", dataset.name, path)
                continue
            self._datasets[dataset.name] = dataset

    def _entry(self, dataset: Dataset, version: str) -> DatasetEntry | None:
        for v in dataset.versions:
            if v.version == version:
                return DatasetEntry.from_version(dataset, v)
        return None

    def get(self, name: str, version: str | None = None) -> DatasetEntry | None:
        """Resolve a dataset. Bare name → the default version; unknown name/version → ``None``."""
        dataset = self._datasets.get(name)
        if dataset is None:
            return None
        # `is None`, not truthiness: an explicit empty-string version must miss (→ None),
        # not silently fall back to the default.
        target = dataset.default_version if version is None else version
        return self._entry(dataset, target)

    def list_all(self) -> list[DatasetEntry]:
        """Every ``(name, version)`` row, ordered by name then declared version order."""
        rows: list[DatasetEntry] = []
        for name in sorted(self._datasets):
            dataset = self._datasets[name]
            rows.extend(DatasetEntry.from_version(dataset, v) for v in dataset.versions)
        return rows


_CATALOG: DatasetCatalog | None = None
_LOCK = threading.Lock()


def get_dataset_catalog() -> DatasetCatalog:
    """Return the process-wide dataset catalog singleton (built on first use, thread-safe)."""
    global _CATALOG
    # Read into a local so a concurrent reset_dataset_catalog_for_tests() between the guard and
    # the return can't make this return None (the return type is non-Optional).
    cat = _CATALOG
    if cat is None:
        with _LOCK:
            if _CATALOG is None:
                _CATALOG = DatasetCatalog()
            cat = _CATALOG
    return cat


def reset_dataset_catalog_for_tests() -> None:
    """Drop the singleton so the next :func:`get_dataset_catalog` rebuilds it (test hatch)."""
    global _CATALOG
    with _LOCK:
        _CATALOG = None

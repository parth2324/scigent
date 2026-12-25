"""Dataset catalog schema — Pydantic models for the bundled ``scigent/datasets/_bundled`` catalog.

Mirrors the shape of ``scigent/tools/format.py`` (``ToolManifest``): a per-file record model
(:class:`Dataset`) parsed from YAML, plus a flattened resolved view (:class:`DatasetEntry`)
returned by the loader. See SOFT-2061 (E-REG.1).
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

# A leading URI scheme like ``s3:``, ``dbfs:``, ``file:`` — matches with or without ``//``.
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:")


class DatasetVersion(BaseModel):
    """One ``(version)`` row of a dataset: where its manifest lives and its canonical format.

    ``format`` names the **canonical artifact's** format label (e.g. ``tiledb-soma`` for a cell
    dataset whose canonical artifact is a SOMA store, ``parquet-relations`` for a pooled relational
    store). It is descriptive and advisory: no ``scigent/`` code branches on it today, and it is **not** a
    claim about any ``artifacts[].format`` in the manifest it points at (a dataset catalogued
    ``tiledb-soma`` may inventory ``duckdb`` and ``h5ad+gzip`` artifacts too).

    It is also **not a filesystem-shape discriminator**, and must not be used as one — two
    ``"parquet"`` artifacts in one manifest may be a *directory* and a *single file* respectively.
    Callers needing a shape gate ask for it explicitly via
    ``resolve_artifact(..., require="file"|"dir")``. SOFT-2422.
    """

    version: str
    manifest_uri: str
    format: str

    @field_validator("manifest_uri")
    @classmethod
    def _validate_manifest_uri(cls, value: str) -> str:
        """Reject remote schemes and parent-traversal so a catalogued URI resolves loudly.

        The MVP resolves an absolute filesystem path or a path relative to the ``scigent/`` package
        root. Two things must fail at load rather than silently mis-resolving later:

        - **Remote schemes** (``s3://``, single-slash ``dbfs:/``, …) — out of scope until the
          ``index.json`` convergence (E-REG.2+); accepting one would resolve to a bogus local
          ``Path``. The value is stripped first so a leading-whitespace typo (``" s3://…"``)
          can't slip past the anchored regex and is stored normalized.
        - **``..`` segments** — a relative ``../../etc/passwd`` would otherwise escape the package
          root (and a ``../../mnt/…`` would defeat the doctor "never stat an external mount" guard,
          which keys off ``is_absolute``). Since every catalogued URI is validated here, the
          resolver downstream only ever sees a contained path.
        """
        value = value.strip()  # normalize (and don't let a whitespace prefix hide a scheme)
        if _SCHEME_RE.match(value):
            raise ValueError(
                f"manifest_uri {value!r}: remote URI schemes are not supported in the MVP "
                "(use an absolute path or a path relative to the scigent/ package root)"
            )
        if ".." in Path(value).parts:
            raise ValueError(f"manifest_uri {value!r}: '..' path segments are not allowed")
        return value


class Dataset(BaseModel):
    """A catalogued dataset: a name, its versions, and the pointer to the default one.

    Version strings are not mechanically sortable (``v0`` vs ``v1_gold_release``), so ``latest``
    is an explicit :attr:`default_version` pointer, never inferred.
    """

    name: str
    default_version: str
    versions: list[DatasetVersion] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_versions(self) -> Dataset:
        seen = [v.version for v in self.versions]
        if len(seen) != len(set(seen)):
            raise ValueError(f"dataset {self.name!r}: duplicate version strings in {seen}")
        if self.default_version not in seen:
            raise ValueError(f"dataset {self.name!r}: default_version {self.default_version!r} not in versions {seen}")
        return self

    @classmethod
    def from_yaml_file(cls, path: Path) -> Dataset:
        """Parse a bundled catalog YAML file, wrapping parse/validation errors as ``ValueError``.

        ``yaml.safe_load`` is inside the ``try`` so a malformed file raises ``ValueError``, not a
        bare ``yaml.YAMLError`` (which is not a ``ValueError`` subclass) — honoring the contract
        callers rely on. I/O errors (missing file) propagate as ``OSError``, unwrapped.
        """
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            return cls(**raw)  # ValidationError is a ValueError subclass
        except (TypeError, ValueError, yaml.YAMLError) as exc:
            raise ValueError(f"Invalid dataset catalog entry {path}: {exc}") from exc


class DatasetEntry(BaseModel):
    """A resolved ``(name, version)`` row — what :meth:`DatasetCatalog.get`/``list_all`` return."""

    name: str
    version: str
    manifest_uri: str
    format: str
    default_version: str

    @classmethod
    def from_version(cls, dataset: Dataset, version: DatasetVersion) -> DatasetEntry:
        """Flatten a ``(Dataset, DatasetVersion)`` pair into a resolved entry (single source of the mapping)."""
        return cls(
            name=dataset.name,
            version=version.version,
            manifest_uri=version.manifest_uri,
            format=version.format,
            default_version=dataset.default_version,
        )

    @property
    def is_default(self) -> bool:
        """True when this entry is the dataset's default (``latest``) version."""
        return self.version == self.default_version

    @property
    def is_local(self) -> bool:
        """True when the manifest is bundled in-repo (a package-root-relative uri), not on a Volume."""
        return not Path(self.manifest_uri).is_absolute()

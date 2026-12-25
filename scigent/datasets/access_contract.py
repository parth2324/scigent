"""Strict, git-versioned access contracts for catalogued analytical stores.

Release manifests remain authoritative for physical paths and layouts.  This
registry owns only code-coupled access behavior: the importable query entrypoint,
selective parameter surface, physical keys, and raw-full-scan policy.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator, model_validator

CatalogName = Literal["release", "external"]
ParameterKind = Literal["column", "expression", "lookup"]

_ENTRYPOINT_RE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*$")
_REGISTRY_PATH = Path(__file__).resolve().parent / "_bundled_access" / "access_contracts.yaml"


class AccessParameter(BaseModel):
    """One public query parameter and how the canonical reader applies it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: ParameterKind
    column: str | None = None

    @model_validator(mode="after")
    def _validate_column_shape(self) -> AccessParameter:
        if self.kind == "column":
            if self.column is None or not self.column.strip():
                raise ValueError("column-kind parameters require a nonblank column")
        elif self.column is not None:
            raise ValueError(f"{self.kind}-kind parameters must omit column")
        return self


class SizeAdmissionContract(BaseModel):
    """Discoverable estimate mode on a declared canonical store entrypoint."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    estimate_mode_parameter: Literal["read_mode"]
    estimate_mode_value: Literal["estimate"]
    caller_budget_parameter: Literal["max_in_memory_bytes"]


class AccessContract(BaseModel):
    """Code-coupled selective access policy for one versioned store."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    partition_keys: tuple[str, ...]
    cluster_keys: tuple[str, ...]
    index_keys: tuple[str, ...]
    pushdown_columns: tuple[str, ...]
    filter_parameters: Mapping[str, AccessParameter]
    canonical_query_entrypoint: str
    never_full_scan: bool
    size_admission: SizeAdmissionContract | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )

    @field_validator("partition_keys", "cluster_keys", "index_keys", "pushdown_columns")
    @classmethod
    def _validate_names(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not name.strip() for name in value):
            raise ValueError("key and column names must be nonblank")
        if len(set(value)) != len(value):
            raise ValueError("key and column names must not contain duplicates")
        return value

    @field_validator("filter_parameters")
    @classmethod
    def _validate_parameter_names(cls, value: Mapping[str, AccessParameter]) -> Mapping[str, AccessParameter]:
        if any(not name.strip() for name in value):
            raise ValueError("filter parameter names must be nonblank")
        return value

    @field_validator("canonical_query_entrypoint")
    @classmethod
    def _validate_entrypoint(cls, value: str) -> str:
        if not _ENTRYPOINT_RE.fullmatch(value):
            raise ValueError("canonical_query_entrypoint must be a Python module:function")
        return value

    @model_validator(mode="after")
    def _validate_contract(self) -> AccessContract:
        if self.never_full_scan and not self.filter_parameters:
            raise ValueError("never_full_scan contracts require a selective parameter")
        for name, parameter in self.filter_parameters.items():
            if parameter.kind == "column" and parameter.column not in self.pushdown_columns:
                raise ValueError(f"column parameter {name!r} maps outside pushdown_columns: {parameter.column!r}")
        object.__setattr__(self, "filter_parameters", MappingProxyType(dict(self.filter_parameters)))
        return self

    @field_serializer("filter_parameters")
    def _serialize_filter_parameters(self, value: Mapping[str, AccessParameter]) -> dict[str, AccessParameter]:
        return dict(value)


class StoreAccessDeclaration(BaseModel):
    """One catalog identity whose listed versions share an access contract."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    catalog: CatalogName
    dataset: str
    artifact: str
    versions: tuple[str, ...]
    access_contract: AccessContract

    @field_validator("dataset", "artifact")
    @classmethod
    def _validate_identity_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("store identity names must be nonblank")
        return value

    @field_validator("versions")
    @classmethod
    def _validate_versions(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or any(not version.strip() for version in value):
            raise ValueError("versions must contain nonblank values")
        if len(set(value)) != len(value):
            raise ValueError("versions must not contain duplicates")
        return value


class AccessContractRegistry(BaseModel):
    """Versioned registry document with no overlapping store identities."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1]
    stores: tuple[StoreAccessDeclaration, ...] = ()

    @model_validator(mode="after")
    def _reject_overlapping_versions(self) -> AccessContractRegistry:
        seen: set[tuple[str, str, str, str]] = set()
        for item in self.stores:
            for version in item.versions:
                identity = (item.catalog, item.dataset, item.artifact, version)
                if identity in seen:
                    raise ValueError(f"duplicate or overlapping store version: {identity!r}")
                seen.add(identity)
        return self


class _UniqueKeyLoader(yaml.SafeLoader):
    """YAML loader that refuses duplicate mapping keys instead of overwriting them."""


def _construct_unique_mapping(loader: _UniqueKeyLoader, node, deep: bool = False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def _load_registry(path: Path = _REGISTRY_PATH) -> AccessContractRegistry:
    raw = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)
    return AccessContractRegistry.model_validate(raw)


@lru_cache(maxsize=1)
def _registry() -> tuple[
    tuple[StoreAccessDeclaration, ...],
    Mapping[tuple[str, str, str, str], AccessContract],
]:
    document = _load_registry()
    by_identity: dict[tuple[str, str, str, str], AccessContract] = {}
    for item in document.stores:
        for version in item.versions:
            by_identity[(item.catalog, item.dataset, item.artifact, version)] = item.access_contract
    return document.stores, MappingProxyType(by_identity)


def access_contract_declarations() -> tuple[StoreAccessDeclaration, ...]:
    """Return the frozen declaration inventory in source order."""
    return _registry()[0]


def advertised_modes_for_entrypoint(
    canonical_query_entrypoint: str,
    input_parameters: Collection[str],
    *,
    declarations: Iterable[StoreAccessDeclaration] | None = None,
) -> tuple[str, ...]:
    """Project structured size-admission modes accepted by one callable schema."""

    tokens: set[str] = set()
    source = access_contract_declarations() if declarations is None else declarations
    for declaration in source:
        contract = declaration.access_contract
        admission = contract.size_admission
        if (
            contract.canonical_query_entrypoint == canonical_query_entrypoint
            and admission is not None
            and admission.estimate_mode_parameter in input_parameters
        ):
            tokens.add(f"{admission.estimate_mode_parameter}={admission.estimate_mode_value}")
    return tuple(sorted(tokens))


def get_access_contract(*, catalog: CatalogName, dataset: str, artifact: str, version: str) -> AccessContract | None:
    """Look up one exact resolved catalog identity without touching its data path."""
    return _registry()[1].get((catalog, dataset, artifact, version))

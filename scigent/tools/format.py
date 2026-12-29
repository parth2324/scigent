"""TOOL.yaml schema — Pydantic model matching ``level1_tools_registry.md``."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from scigent.discovery_metadata import DiscoveryStatus

_MAX_MODEL_EXAMPLE_INPUT_WIRE_CHARS = 1_280
_ADVERTISED_MODE_RE = re.compile(r"^[A-Za-z_]\w*=[A-Za-z0-9]+(?:[_.-][A-Za-z0-9]+)*$")
_ENTRYPOINT_RE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*$")


def wire_escaped_json_chars(canonical: str) -> int:
    """Return the characters a canonical JSON string adds inside an outer JSON string."""

    return len(json.dumps(canonical)) - 2


class ToolExample(BaseModel):
    input: dict[str, Any]
    output: str | dict[str, Any]
    context: str | None = None


class ToolManifest(BaseModel):
    name: str
    discovery_status: DiscoveryStatus | None = None
    advertised_modes: tuple[str, ...] = ()
    # When a model-facing adapter deliberately differs from a store's trusted Python API,
    # derive structured access modes from that canonical entrypoint while executing ``impl``.
    access_contract_entrypoint: str | None = None
    qualified_name: str | None = None
    category: str
    tags: list[str] = Field(default_factory=list)
    semantic_description: str
    used_for: list[str] = Field(default_factory=list)
    not_used_for: list[str] = Field(default_factory=list)
    examples: list[ToolExample] = Field(default_factory=list)
    # Inputs are model-facing only by explicit opt-in. Outputs/context remain authoring-only.
    model_example_count: int = Field(default=0, ge=0, le=2)
    latency_ms: int | None = None
    compute_class: str = "local"  # local | external_write (any non-local value arms the Layer-2 reviewer)
    # Per-tool cap on untrusted result size (chars), enforced at the MCP boundary by
    # content_guard (d3, SOFT-1308). None → fall back to ScigentConfig.max_result_size_chars.
    # Append-only: existing TOOL.yaml omit it and use the config default.
    max_result_size_chars: int | None = None
    # Result must BYPASS the tool-result cache (volatile / time-sensitive / mutating
    # tool). epic k / SOFT-1718. Append-only — existing manifests omit it and default
    # to False (cacheable).
    volatile: bool = False
    # Tool may return an image content-block list instead of a plain string. When True the
    # tool-result cache is bypassed (neither lookup nor put) — a cached string error cannot
    # poison a later image-returning call, and image blocks are never stored as text. D10
    # (SOFT-2164). Append-only: existing manifests omit it and default to False.
    image_result: bool = False
    # How the impl touches the filesystem (code-dev plan 06 3.5, item I4):
    #   none      no file access the code-dev buffer could disagree with (the default);
    #   buffered  reads/writes go through the code-dev region buffer (code-dev file and graph tools);
    #   external  touches disk directly (e.g. runs a script): ``execute_and_stub`` and the kernel seam
    #             wait for pending buffered flushes first when the calling session has an active dir.
    # Append-only: existing manifests omit it. ``tests/tools/test_fs_effect_allowlist.py`` pins which
    # manifests declare ``external``.
    fs_effect: Literal["none", "buffered", "external"] = "none"
    # Structured PROVENANCE key naming the class of data this tool's results carry
    # (HP-6 / SOFT-2227), e.g. ``nci60_gi50``. The PRODUCER declares it here; the serve
    # layer maps it to the covering skill (skill frontmatter ``covers:``) and renders a
    # compact "consult that playbook before interpreting" advisory. Set it ONLY on a tool
    # whose every interpretation-bearing success carries the foot-gun value — a tool with
    # non-interpretation success modes needs the per-RESULT channel (SOFT-2274) instead.
    # Append-only: existing manifests omit it and get no hint.
    data_class: str | None = None
    # Optional INLINE reviewer guidance for the Layer-2 entry gate (SOFT-2514 redesign). When this
    # non-local tool arms the reviewer, the gate assembles: the single neutral base rubric
    # (reviewer.entry.system_prompt.md, tool-agnostic axes) PLUS this string as the tool-specific guidance block.
    # When None, the gate falls back to an auto-built "curated slice" of the tool's own structured
    # fields (semantic_description / requires_credentials / compute_class / volatile). Prose, not a
    # filename — no per-tool prompt file. Append-only: existing manifests omit it and get the slice.
    review_guidance: str | None = None
    # When true, the kernel injects ``project_id`` (int) and ``project_name`` (str)
    # from the active session profile into the args dict before calling the tool.
    # Tools that declare this MUST NOT expose project_id/project_name in their
    # input_schema — those fields are kernel-resolved, not LLM-supplied.
    inject_project_context: bool = False
    # When true, the kernel injects ``content_key`` (a content hash of the ``path`` arg) into the
    # args before the cache lookup so the k-cache key is content-addressed (SOFT-2139). The tool
    # MUST accept ``content_key`` and MUST NOT expose it in its input_schema.
    cache_content_key: bool = False
    requires_credentials: list[str] = Field(default_factory=list)
    # Opt-in advertisement gate for credentials that must exist before the tool can work.
    # Append-only: existing manifests omit it and preserve metadata-only credential semantics.
    scope_gate_credentials: bool = False
    #: Optional Python packages this tool cannot run without — the OPT-IN-EXTRA gate (SOFT-2334).
    #:
    #: Import-resilience in the registry only drops a tool whose ``impl`` MODULE fails to import. That
    #: cannot see an optional dependency the impl deliberately defers into function bodies: such a
    #: module loads fine without the extra, the tool gets advertised, and the failure
    #: only lands at CALL time. Declaring the package here lets the registry drop the tool from the
    #: advertised set instead, so an agent is never offered something it cannot run.
    #:
    #: Checked with ``importlib.util.find_spec`` — presence, not a successful import: probing by import
    #: would execute heavy optional trees on every session
    #: assembly. A package that is INSTALLED but broken therefore still passes this gate and fails at
    #: call time inside the tool.
    requires_packages: list[str] = Field(default_factory=list)
    always_available: bool = False
    version: str = "1.0.0"
    deprecated_since: str | None = None
    mcp_server: Literal["core", "analysis", "deep", "infra"] | None = None
    # Python import path for the implementation — kept here to keep the registry
    # self-contained. Format: ``module.path:callable_name``.
    impl: str

    @field_validator("advertised_modes")
    @classmethod
    def _validate_advertised_modes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        seen_parameters: set[str] = set()
        for token in value:
            parameter = token.partition("=")[0]
            if not _ADVERTISED_MODE_RE.fullmatch(token):
                raise ValueError("advertised_modes entries must use parameter=value tokens")
            if parameter in seen_parameters:
                raise ValueError(f"advertised_modes repeats parameter {parameter!r}")
            seen_parameters.add(parameter)
        return value

    @field_validator("access_contract_entrypoint")
    @classmethod
    def _validate_access_contract_entrypoint(cls, value: str | None) -> str | None:
        if value is not None and not _ENTRYPOINT_RE.fullmatch(value):
            raise ValueError("access_contract_entrypoint must be a Python module:function")
        return value

    @model_validator(mode="after")
    def _validate_model_examples(self) -> ToolManifest:
        if self.discovery_status is not None and self.discovery_status.state not in {"blocked", "held"}:
            raise ValueError("tool discovery_status may declare only blocked or held states")
        if self.discovery_status is not None and self.discovery_status.label is None:
            DiscoveryStatus(
                state=self.discovery_status.state,
                label=self.name,
                reason_code=self.discovery_status.reason_code,
            )
        if self.model_example_count > len(self.examples):
            raise ValueError(
                "model_example_count exceeds the number of available examples "
                f"({self.model_example_count} requested, {len(self.examples)} available)"
            )
        wire_chars = 0
        for index, example in enumerate(self.examples[: self.model_example_count], start=1):
            try:
                rendered = json.dumps(
                    example.input,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                    allow_nan=False,
                )
            except (TypeError, ValueError) as exc:
                raise ValueError(f"model example input {index} must be JSON-serializable: {exc}") from exc
            wire_chars += wire_escaped_json_chars(rendered)
        if wire_chars > _MAX_MODEL_EXAMPLE_INPUT_WIRE_CHARS:
            raise ValueError(
                "selected model example inputs exceed the 1,280 wire-escaped-character cap "
                f"({wire_chars} wire-escaped characters)"
            )
        return self

    @classmethod
    def from_yaml_file(cls, path: Path) -> ToolManifest:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        try:
            return cls(**raw)
        except ValidationError as exc:
            raise ValueError(f"Invalid manifest {path}: {exc}") from exc

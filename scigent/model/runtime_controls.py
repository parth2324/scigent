"""Session-local worker routing and shared runtime-control resolution.

The database stores nullable user selections.  This module is the only place
that turns those nulls into the model/effort used by the kernel and reported by
the host API.

The vocabulary (which models and efforts exist) is not authored here: it comes
from the worker provider through the provider contract
(:meth:`~scigent.model.providers.base.ProviderClient.list_models` /
:meth:`~scigent.model.providers.base.ProviderClient.list_efforts`), so a
different provider brings its own models without touching this module.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast

from scigent.model.providers import registry
from scigent.model.providers.base import ProviderClient, wire_bare_model

if TYPE_CHECKING:
    from scigent.config import ScigentConfig

logger = logging.getLogger(__name__)

UiEffort = Literal["low", "medium", "high", "xhigh"]
HostEffort = UiEffort
SpecialistEffort = UiEffort
# A user-facing model id. Which ids are valid is the worker provider's ``list_models()``.
StoredRuntimeModel = str
# A registered provider name (see :mod:`scigent.model.providers.registry`).
RuntimeProvider = str

# The provider-neutral UI effort scale. A provider that understands fewer levels narrows it
# (see :func:`ui_efforts`); ``xhigh`` is the top of the UI scale whatever the provider calls it.
HOST_EFFORTS = frozenset({"low", "medium", "high", "xhigh"})
SPECIALIST_EFFORTS = HOST_EFFORTS
_UI_EFFORTS = HOST_EFFORTS
_UI_EFFORT_ORDER: tuple[UiEffort, ...] = ("low", "medium", "high", "xhigh")


class RuntimeControlError(ValueError):
    """A stored or request-local runtime control is malformed."""


def _provider(config: ScigentConfig | None = None) -> ProviderClient:
    return registry.worker_provider(config)


def worker_models(config: ScigentConfig | None = None) -> tuple[str, ...]:
    """The models a user may pick, from the worker provider (strongest first)."""
    return tuple(_provider(config).list_models())


def ui_efforts(config: ScigentConfig | None = None) -> tuple[UiEffort, ...]:
    """The UI efforts the worker provider supports, lowest first (empty: no effort knob)."""
    supported = set(_provider(config).list_efforts())
    return tuple(e for e in _UI_EFFORT_ORDER if e in supported)


def __getattr__(name: str) -> Any:
    # ``STORED_MODELS`` is derived from the active worker provider on each read, never authored here.
    if name == "STORED_MODELS":
        return frozenset(worker_models())
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class RuntimeControlsUpdate(TypedDict, total=False):
    host_effort: HostEffort
    specialist_effort: SpecialistEffort
    host_model: StoredRuntimeModel
    specialist_model: StoredRuntimeModel


class RuntimeControlsInitial(TypedDict):
    """The complete non-null routing selection written with a fresh root."""

    host_effort: HostEffort
    specialist_effort: SpecialistEffort
    host_model: StoredRuntimeModel
    specialist_model: StoredRuntimeModel


@dataclass(frozen=True)
class RuntimeControlsStored:
    host_effort: HostEffort | None = None
    specialist_effort: SpecialistEffort | None = None
    host_model: StoredRuntimeModel | None = None
    specialist_model: StoredRuntimeModel | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RuntimeControlsEffective:
    host_effort: UiEffort
    specialist_effort: UiEffort
    host_model: str
    specialist_model: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WorkerRuntimeRoute:
    """The immutable provider-neutral route frozen for one worker turn.

    Shape-checked here (a non-empty model id, a UI effort). Whether the worker provider can serve
    the model is decided by the router at send time, against the provider that will serve it.
    """

    model: str
    effort: UiEffort

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not wire_bare_model(self.model):
            raise RuntimeControlError(f"worker_runtime.model must be a non-empty model id; got {self.model!r}")
        _parse_ui_effort(self.effort, field="worker_runtime.effort")


def _parse_ui_effort(value: object, *, field: str) -> UiEffort:
    if not isinstance(value, str) or value not in _UI_EFFORTS:
        raise RuntimeControlError(f"{field} must be one of {sorted(_UI_EFFORTS)!r}; got {value!r}")
    return cast(UiEffort, value)


def _parse_host_effort(value: object, *, field: str) -> HostEffort:
    return cast(HostEffort, _parse_ui_effort(value, field=field))


def _parse_specialist_effort(value: object, *, field: str) -> SpecialistEffort:
    if not isinstance(value, str) or value not in SPECIALIST_EFFORTS:
        raise RuntimeControlError(f"{field} must be one of {sorted(SPECIALIST_EFFORTS)!r}; got {value!r}")
    return cast(SpecialistEffort, value)


def _parse_stored_model(value: object, *, field: str) -> StoredRuntimeModel:
    models = worker_models()
    if not isinstance(value, str) or value not in models:
        raise RuntimeControlError(f"{field} must be one of {sorted(models)!r}; got {value!r}")
    return value


def _parse_worker_pin_model(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not _provider().accepts_model(value):
        raise RuntimeControlError(f"{field} must be a model the worker provider serves; got {value!r}")
    return value


def _nullable(value: object, parser, *, field: str):
    return None if value is None else parser(value, field=field)


def _stored_model_or_none(value: object, *, field: str) -> StoredRuntimeModel | None:
    """Decode a persisted model override; one the worker provider can no longer serve reads as unset.

    A malformed value (not a string) still fails closed. A well-formed id the provider cannot serve
    (a row written for a provider that has since been removed) falls back to the default rather than
    wedging the session; it is logged so the drift is visible. An id the provider still serves but no
    longer lists (a pin from before its picker vocabulary changed) is kept.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise RuntimeControlError(f"{field} must be a model id; got {value!r}")
    if not _provider().accepts_model(value):
        logger.warning(
            "runtime controls: stored %s %r is not offered by the worker provider; using the default", field, value
        )
        return None
    return value


def runtime_controls_stored_from_row(row: Mapping[str, Any]) -> RuntimeControlsStored:
    """Decode the persisted root controls from a session row."""

    return RuntimeControlsStored(
        host_effort=_nullable(row.get("host_effort_override"), _parse_host_effort, field="host_effort_override"),
        specialist_effort=_nullable(
            row.get("specialist_effort_override"),
            _parse_specialist_effort,
            field="specialist_effort_override",
        ),
        host_model=_stored_model_or_none(row.get("host_model_override"), field="host_model_override"),
        specialist_model=_stored_model_or_none(
            row.get("specialist_model_override"),
            field="specialist_model_override",
        ),
    )


def validate_runtime_controls_update(update: Mapping[str, object]) -> RuntimeControlsUpdate:
    """Validate a non-empty partial update before any database write."""

    parsers = {
        "host_effort": _parse_host_effort,
        "specialist_effort": _parse_specialist_effort,
        "host_model": _parse_stored_model,
        "specialist_model": _parse_stored_model,
    }
    if not update:
        raise RuntimeControlError("at least one runtime control is required")
    unknown = set(update) - set(parsers)
    if unknown:
        raise RuntimeControlError(f"unknown runtime controls: {sorted(unknown)!r}")

    validated: RuntimeControlsUpdate = {}
    for key, value in update.items():
        if value is None:
            raise RuntimeControlError(f"{key} may not be null")
        validated[key] = parsers[key](value, field=key)  # type: ignore[literal-required]
    return validated


def default_initial_runtime_controls(config: ScigentConfig) -> RuntimeControlsInitial:
    """Return the complete implicit runtime selection for a new root."""

    efforts = ui_efforts(config)
    effort: UiEffort = efforts[-1] if efforts else "high"
    model = _provider(config).default_model()
    return RuntimeControlsInitial(
        host_effort=effort,
        specialist_effort=effort,
        host_model=model,
        specialist_model=model,
    )


def validate_initial_runtime_controls(initial: Mapping[str, object]) -> RuntimeControlsInitial:
    """Validate the complete create-only selection before any session write."""

    required = {"host_effort", "specialist_effort", "host_model", "specialist_model"}
    missing = required - set(initial)
    if missing:
        raise RuntimeControlError(f"missing initial runtime controls: {sorted(missing)!r}")
    canonical = {key: value for key, value in initial.items() if key in required}
    validated = validate_runtime_controls_update(canonical)
    return cast(RuntimeControlsInitial, validated)


def provider_for_model(model: str, config: ScigentConfig | None = None) -> RuntimeProvider:
    """The registered provider that serves ``model`` for the worker role.

    Raises :class:`RuntimeControlError` when the worker provider cannot serve it.
    """

    provider = _provider(config)
    if not isinstance(model, str) or not provider.accepts_model(model):
        raise RuntimeControlError(f"unsupported worker runtime model: {model!r}")
    return provider.name


def _default_model(config: ScigentConfig) -> str:
    provider = _provider(config)
    configured = getattr(config, "worker_model", None)
    if isinstance(configured, str) and configured in provider.list_models():
        return configured
    return provider.default_model()


def _default_ui_effort(model: str, config: ScigentConfig) -> UiEffort:
    raw = (getattr(config, "role_effort", None) or {}).get("worker", "high")
    # Some wire vocabularies call the top level ``max``; the session/API vocabulary calls it ``xhigh``.
    return _parse_ui_effort("xhigh" if raw == "max" else raw, field="configured worker effort")


def resolve_runtime_controls(
    stored: RuntimeControlsStored,
    config: ScigentConfig,
) -> RuntimeControlsEffective:
    """Resolve nullable controls using the worker provider's defaults."""

    host_model = stored.host_model or _default_model(config)
    specialist_model = stored.specialist_model or _default_model(config)
    host_effort = stored.host_effort or _default_ui_effort(host_model, config)
    specialist_effort = stored.specialist_effort or _default_ui_effort(specialist_model, config)
    return RuntimeControlsEffective(
        host_effort=host_effort,
        specialist_effort=specialist_effort,
        host_model=host_model,
        specialist_model=specialist_model,
    )


def worker_runtime_from_pins(row: Mapping[str, Any]) -> WorkerRuntimeRoute | None:
    """Strictly restore a delegated child's immutable launch-time route.

    A pair of nulls is the additive-migration sentinel for a delegate that
    predates runtime pins. A partial pair or malformed non-null value fails
    closed, as does a model the worker provider cannot serve.
    """

    model = row.get("worker_model_pin")
    effort = row.get("worker_effort_pin")
    if model is None and effort is None:
        return None
    if model is None or effort is None:
        raise RuntimeControlError("delegate session has an incomplete worker runtime launch pin pair")
    return WorkerRuntimeRoute(
        model=_parse_worker_pin_model(model, field="worker_model_pin"),
        effort=_parse_ui_effort(effort, field="worker_effort_pin"),
    )


def pinnable_worker_runtime(route: WorkerRuntimeRoute, config: ScigentConfig | None = None) -> WorkerRuntimeRoute:
    """Return a validated effective route for durable launch-time capture.

    Internal pins preserve the full resolver output, including process defaults
    outside the narrower PATCH vocabulary, but never a model the worker provider
    cannot serve. Null pin pairs are reserved for delegates that predate the
    runtime-control columns.
    """

    if not _provider(config).accepts_model(route.model):
        raise RuntimeControlError(f"worker provider cannot serve pinned model {route.model!r}")
    return route


def context_window_tokens_for_model(model: str, config: ScigentConfig) -> int:
    """Return the context window for the effective runtime model, from the worker provider."""

    provider = _provider(config)
    return provider.context_window(provider.wire_model(model))


def wire_effort(effort: UiEffort, config: ScigentConfig | None = None) -> str:
    """Map the provider-neutral UI effort to the worker provider's request vocabulary."""

    parsed = _parse_ui_effort(effort, field="worker runtime effort")
    return _provider(config).wire_effort(parsed)

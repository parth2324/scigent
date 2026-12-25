"""Provider registry: the one place that maps a provider name to its :class:`ProviderClient`.

The router builds its providers from here, and vocabulary questions asked without a router
(stored runtime-control validation, the model picker) ask the same registry. Features never import
a concrete provider module; they go through the router or this registry.

Which provider serves the worker is configuration (``config.worker_provider``). The default below
is the only place the shipped provider's name appears outside its own module.

The metered API providers (``anthropic``, ``openai``, ``grok``, ``deepseek``) are registered too, but
they are OPT-IN ONLY: never a default, reached only by a text role the user names in
``config.role_providers``, and only while their key / endpoint is present. Each declares
``ProviderCapabilities.text_roles_only``, so :func:`role_refusal` refuses it as the worker.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import TYPE_CHECKING

from scigent.model.providers.base import ProviderClient

if TYPE_CHECKING:
    from scigent.config import ScigentConfig

#: The provider used when configuration names none.
DEFAULT_PROVIDER = "claude_code"

ProviderFactory = Callable[["ScigentConfig | None"], ProviderClient]


def _claude_code_factory(config: ScigentConfig | None) -> ProviderClient:
    from scigent.model.providers.claude_code import ClaudeCodeProvider

    return ClaudeCodeProvider(enable_1m_context=bool(getattr(config, "enable_1m_context", False)))


def _anthropic_factory(config: ScigentConfig | None) -> ProviderClient:
    from scigent.model.providers.anthropic import AnthropicProvider

    return AnthropicProvider(
        key_env=getattr(config, "anthropic_key_env", None) or "ANTHROPIC_API_KEY",
        enable_1m_context=bool(getattr(config, "enable_1m_context", False)),
    )


def _openai_factory(config: ScigentConfig | None) -> ProviderClient:
    from scigent.model.providers.openai import OpenAIProvider

    return OpenAIProvider(key_env=getattr(config, "openai_key_env", None))


def _grok_factory(config: ScigentConfig | None) -> ProviderClient:
    from scigent.model.providers.grok import GrokProvider

    return GrokProvider(key_env=getattr(config, "xai_key_env", None))


def _deepseek_factory(config: ScigentConfig | None) -> ProviderClient:
    from scigent.model.providers.deepseek import DeepSeekProvider

    return DeepSeekProvider()


_FACTORIES: dict[str, ProviderFactory] = {
    DEFAULT_PROVIDER: _claude_code_factory,
    # Opt-in metered API providers (text roles only; see the module docstring).
    "anthropic": _anthropic_factory,
    "openai": _openai_factory,
    "grok": _grok_factory,
    "deepseek": _deepseek_factory,
}
_lock = threading.Lock()
# The worker provider name of the most recently constructed router: what config-less validation
# (a stored row decoded without a config at hand) checks against.
_active_worker_provider: str | None = None


class UnknownProviderError(ValueError):
    """A configured provider name has no registered factory."""


class ProviderRoleError(ValueError):
    """A provider was configured for a role its capabilities do not allow (e.g. a text-only worker)."""


def role_refusal(role: str, provider: ProviderClient) -> str | None:
    """Why ``provider`` may not serve ``role``, or ``None`` when it may.

    The one rule: a provider that declares ``text_roles_only`` (it has no tool loop of its own)
    never serves the ``worker`` role. Read from the provider's capabilities, never its name.
    """
    caps = getattr(provider, "capabilities", None)
    if role == "worker" and getattr(caps, "text_roles_only", False):
        name = getattr(provider, "name", "?")
        return (
            f"provider {name!r} serves text roles only and cannot be the worker "
            f"(it does not own a tool loop); set SCIGENT_WORKER_PROVIDER / worker_provider to a "
            f"worker-capable provider such as {DEFAULT_PROVIDER!r}, and select {name!r} per text role "
            f"in role_providers instead"
        )
    return None


def register_provider(name: str, factory: ProviderFactory) -> None:
    """Register (or replace) the factory for provider ``name``."""
    if not name or not isinstance(name, str):
        raise ValueError("provider name must be a non-empty string")
    with _lock:
        _FACTORIES[name] = factory


def unregister_provider(name: str) -> None:
    """Remove a registered provider (tests). The default provider cannot be removed."""
    if name == DEFAULT_PROVIDER:
        raise ValueError("the default provider cannot be unregistered")
    with _lock:
        _FACTORIES.pop(name, None)


def provider_names() -> tuple[str, ...]:
    """Registered provider names, sorted."""
    with _lock:
        return tuple(sorted(_FACTORIES))


def create_provider(name: str, config: ScigentConfig | None = None) -> ProviderClient:
    """Build a fresh provider instance for ``name``."""
    with _lock:
        factory = _FACTORIES.get(name)
    if factory is None:
        raise UnknownProviderError(f"unknown model provider {name!r}; registered: {list(provider_names())}")
    return factory(config)


def configured_worker_provider(config: ScigentConfig | None) -> str:
    """The provider name serving the worker role for ``config``.

    Reads ``config.worker_provider`` when the config declares it. Without a config, the provider
    of the most recently constructed router, else :data:`DEFAULT_PROVIDER`.
    """
    if config is not None:
        name = getattr(config, "worker_provider", None)
        return name if isinstance(name, str) and name.strip() else DEFAULT_PROVIDER
    return _active_worker_provider or DEFAULT_PROVIDER


def set_active_worker_provider(name: str) -> None:
    """Record the worker provider of the router this process just built."""
    global _active_worker_provider
    _active_worker_provider = name


def worker_provider(config: ScigentConfig | None = None) -> ProviderClient:
    """A provider instance for the configured worker provider (vocabulary questions only)."""
    return create_provider(configured_worker_provider(config), config)

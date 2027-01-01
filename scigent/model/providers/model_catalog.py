"""The model lists the providers report about themselves, cached once per process."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from collections.abc import Callable, Iterable, Mapping
from typing import Any, TypeVar

from scigent.model.providers.base import wire_bare_model

logger = logging.getLogger(__name__)

T = TypeVar("T")

STATIC_CLI_ALIASES: dict[str, str] = {"opus": "claude-opus-5", "sonnet": "claude-sonnet-5", "haiku": "claude-haiku-4-5"}

_lock = threading.Lock()
_cli_models: tuple[dict[str, Any], ...] = ()
_listed: dict[str, tuple[str, ...]] = {}
_VERSION_TAIL = re.compile(r"-\d+$")


def capture_server_info(info: object) -> None:
    """Store the model list of a Claude Code CLI ``get_server_info()`` reply when it carries one."""
    global _cli_models
    models = info.get("models") if isinstance(info, Mapping) else None
    if not isinstance(models, list):
        return
    entries = tuple(
        dict(m) for m in models if isinstance(m, Mapping) and isinstance(m.get("value"), str) and m["value"]
    )
    if entries:
        with _lock:
            _cli_models = entries


async def capture_from_client(client: Any) -> None:
    """Capture the model list a connected CLI client already received, never failing the caller."""
    try:
        capture_server_info(await client.get_server_info())
    except Exception:  # noqa: BLE001
        logger.debug("model_catalog: no server info from %r", type(client).__name__, exc_info=True)


def cli_models() -> tuple[dict[str, Any], ...]:
    """The CLI's model entries from the last capture, empty before any CLI connected."""
    return _cli_models


def cli_model_values() -> tuple[str, ...]:
    """The selectable ``value`` of every captured CLI model entry."""
    return tuple(m["value"] for m in _cli_models)


def cli_model_entry(model: str) -> dict[str, Any] | None:
    """The captured CLI entry whose ``value`` is ``model`` (suffix ignored)."""
    bare = wire_bare_model(model)
    return next((m for m in _cli_models if m["value"] == bare), None)


def resolve_model(model: str) -> str:
    """The concrete model id behind ``model``: the live CLI catalog first, then the static aliases."""
    bare = wire_bare_model(model)
    entry = cli_model_entry(bare)
    resolved = entry.get("resolvedModel") if entry else None
    if isinstance(resolved, str) and resolved:
        return wire_bare_model(resolved)
    return STATIC_CLI_ALIASES.get(bare.lower(), bare)


def family_lookup(table: Mapping[str, T], model: str) -> T | None:
    """``table[model]``, else the entry of the nearest version family (``claude-opus-5-6`` -> ``claude-opus-5``)."""
    key = model
    while True:
        if key in table:
            return table[key]
        shorter = _VERSION_TAIL.sub("", key)
        if shorter == key:
            return None
        key = shorter


def refresh_cli_catalog(options: Any = None) -> tuple[dict[str, Any], ...]:
    """Connect a throwaway CLI client without sending a query and capture its model list."""
    asyncio.run(_refresh(options))
    return cli_models()


async def _refresh(options: Any) -> None:
    """Connect, capture and disconnect one CLI client."""
    from claude_agent_sdk import ClaudeSDKClient

    client = ClaudeSDKClient(options if options is not None else _probe_options())
    try:
        await client.connect()
        await capture_from_client(client)
    finally:
        await client.disconnect()


def _probe_options() -> Any:
    """Minimal worker-environment options for a catalog probe."""
    from claude_agent_sdk import ClaudeAgentOptions

    from scigent.config import resolve_claude_cli_path
    from scigent.model.providers.worker_env import build_claude_worker_env

    return ClaudeAgentOptions(
        cli_path=resolve_claude_cli_path(),
        env=build_claude_worker_env(),
        setting_sources=[],
        plugins=[],
        strict_mcp_config=True,
        tools=[],
    )


def listed_models(key: str, fetch: Callable[[], Iterable[str]] | None = None) -> tuple[str, ...]:
    """The model ids an API provider lists under ``key``, fetched once per process when ``fetch`` is given."""
    if key in _listed or fetch is None:
        return _listed.get(key, ())
    try:
        ids = tuple(str(m) for m in fetch())
    except Exception:  # noqa: BLE001
        logger.debug("model_catalog: listing models for %s failed", key, exc_info=True)
        ids = ()
    with _lock:
        _listed[key] = ids
    return ids


def reset() -> None:
    """Forget every captured and listed model."""
    global _cli_models
    with _lock:
        _cli_models = ()
        _listed.clear()

"""The structured reply envelope: loader, vocabulary and validation.

Every root-session assistant turn can be constrained to a small JSON schema
(``kind``, ``msg``, ``info``). The schema, including every model-facing
description, has exactly one authored home:
``scigent/prompts/reply_envelope.schema.json``. This module only loads it,
derives the ``kind`` vocabulary from its enum, and validates envelopes returned
by a provider. It lives in the model layer so the providers, the router and the
kernel can all import it without cycles.

Wire keys:

- ``extra["reply_schema"]`` (a dict, from :func:`reply_schema`): the kernel asks
  the provider for an envelope on this send.
- ``ProviderResponse.reply_envelopes`` / ``ModelResponse.reply_envelopes``: the
  validated envelopes as :meth:`ReplyEnvelope.as_dict`, in order.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

__all__ = [
    "REPLY_KINDS",
    "SCHEMA_PATH",
    "ReplyEnvelope",
    "output_format",
    "parse_envelope",
    "reply_schema",
]

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "prompts" / "reply_envelope.schema.json"


@lru_cache(maxsize=1)
def _load_schema() -> dict[str, Any]:
    data = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, dict):  # pragma: no cover - authored asset is a dict
        raise ValueError(f"reply envelope schema is not an object: {SCHEMA_PATH}")
    return data


def reply_schema() -> dict[str, Any]:
    """Return a deep copy of the reply-envelope JSON schema (cached load)."""
    return copy.deepcopy(_load_schema())


def output_format(schema: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return the SDK ``output_format`` wrapper for ``schema`` (default: the envelope)."""
    return {
        "type": "json_schema",
        "schema": copy.deepcopy(schema) if schema is not None else reply_schema(),
    }


REPLY_KINDS: tuple[str, ...] = tuple(_load_schema()["properties"]["kind"]["enum"])


@dataclass(frozen=True, slots=True)
class ReplyEnvelope:
    """One validated reply envelope."""

    kind: str
    msg: str
    info: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        """Return ``{"kind", "msg", "info"}`` in schema order (``info`` as a list)."""
        return {"kind": self.kind, "msg": self.msg, "info": list(self.info)}


def parse_envelope(obj: Any) -> ReplyEnvelope | None:
    """Validate ``obj`` (a dict or a JSON string) as a reply envelope.

    ``kind`` must be in :data:`REPLY_KINDS`, ``msg`` a string and ``info`` a list
    of strings (a non-string item makes the envelope invalid). ``info`` items are
    trimmed and empty ones dropped; nothing else is altered. Any problem returns
    ``None``. Never raises.
    """
    try:
        if isinstance(obj, (str, bytes, bytearray)):
            obj = json.loads(obj)
        if not isinstance(obj, dict):
            return None
        kind = obj.get("kind")
        msg = obj.get("msg")
        info = obj.get("info", [])
        if not isinstance(kind, str) or kind not in REPLY_KINDS:
            return None
        if not isinstance(msg, str):
            return None
        if info is None:
            info = []
        if not isinstance(info, list):
            return None
        items: list[str] = []
        for item in info:
            if not isinstance(item, str):
                return None
            trimmed = item.strip()
            if trimmed:
                items.append(trimmed)
        return ReplyEnvelope(kind=kind, msg=msg, info=tuple(items))
    except Exception:  # noqa: BLE001 - parse_envelope never raises by contract
        return None

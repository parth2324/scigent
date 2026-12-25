"""Structured diagnostic events for code paths that have no LLM turn to hang telemetry on.

:class:`~scigent.telemetry.logger.TelemetryLogger` is built and owned by ``ModelRouter``, one per
router, and everything it records is shaped like an LLM or tool call. That covers the agent, and it
covers nothing else. A CLI path that runs with no router in scope has exactly one place to send a
degradation — the ``logging`` module — and SCIGENT configures no logging at all. Root sits at WARNING
with zero handlers, so a ``logger.warning`` is raw unformatted stderr and an ``exc_info=True`` is a
multi-frame traceback in the terminal the operator is watching.

This module is the other door. ``emit`` writes a structured record into the SAME JSONL stream the
router's telemetry writes to, so a degradation is queryable next to the turns around it, and the
calling code can drop its console line to DEBUG.

**It is opt-in, and that is a real limitation, not a footnote.** ``SCIGENT_TELEMETRY_ENABLE`` is off by
default, so with telemetry off ``emit`` writes nothing — and there is no SCIGENT log file to fall back
on. A caller must therefore keep a DEBUG record with the traceback alongside the event rather than
treating this as the sole diagnostic. Trading a too-loud default for a
diagnostics-free one would be the same mistake in the other direction.

Failure contract: ``emit`` NEVER raises. A telemetry sink is the last thing that should be able to
break the build it is describing, so an unwritable directory, a full disk or a serialization fault
degrades to silence (recorded once at DEBUG).
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # type-only: importing the logger module eagerly would pull it into every CLI start
    from scigent.telemetry.logger import TelemetryLogger

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_SINK: TelemetryLogger | None = None
_RESOLVED = False  # distinguishes "not looked yet" from "looked, telemetry is off" (both give _SINK=None)


def _sink(cfg: Any | None = None) -> TelemetryLogger | None:
    """The process-wide event sink, built once, or ``None`` when telemetry is off.

    A process singleton rather than a per-call logger because ``TelemetryLogger`` opens a
    timestamped file per instance: one per event would litter a build with hundreds of near-empty
    traces and lose the ordering between them. Cheap and safe to call on a hot path — after the
    first call this is a lock plus a dict-free attribute read."""
    global _SINK, _RESOLVED
    with _LOCK:
        if _RESOLVED:
            return _SINK
        _RESOLVED = True
        try:
            from scigent.config import ScigentConfig
            from scigent.telemetry.logger import TelemetryLogger

            resolved = cfg or ScigentConfig.from_env()
            if not getattr(resolved, "telemetry_enabled", False):
                _SINK = None
            else:
                _SINK = TelemetryLogger(resolved.telemetry_log_path, verbose=resolved.telemetry_verbose)
        except Exception:  # noqa: BLE001 — see the module docstring: telemetry never breaks its caller
            logger.debug("telemetry events: sink unavailable; events will be dropped", exc_info=True)
            _SINK = None
        return _SINK


def emit(event: str, *, cfg: Any | None = None, **fields: Any) -> None:
    """Write one structured ``event`` record, or do nothing if telemetry is off. Never raises.

    ``fields`` are merged into the record as-is, so keep them small and non-sensitive: this stream
    is the same one the router writes turns into, and unlike the LLM bodies there is no redaction
    pass over these. Pass identifiers and counts, not payloads."""
    sink = _sink(cfg)
    if sink is None:
        return
    try:
        sink._append({"event": event, "ts": datetime.now(timezone.utc).isoformat(), **fields})
        sink.flush()  # a build can die outright; an unflushed diagnostic explaining why is no diagnostic
    except Exception:  # noqa: BLE001
        logger.debug("telemetry events: could not record %r", event, exc_info=True)


def reset_for_tests() -> None:
    """Drop the memoized sink so a test can point telemetry at a fresh tmp dir."""
    global _SINK, _RESOLVED
    with _LOCK:
        _SINK = None
        _RESOLVED = False

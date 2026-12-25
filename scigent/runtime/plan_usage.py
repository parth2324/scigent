"""Plan usage store: the last subscription rate-limit windows the Claude Code CLI reported.

The CLI emits one ``rate_limit_event`` per process (plus one on every status change; spike S9). The SDK
surfaces it as ``claude_agent_sdk.types.RateLimitEvent`` whose parsed ``RateLimitInfo.utilization`` is
always ``None``: the numbers live only in ``rate_limit_info.raw["unifiedWindows"][window]``. This module
parses that raw mapping and keeps the latest sample process-wide, so every provider stream (persistent
workers are threads in the app process) feeds one store the desktop core can read cheaply.

Qt-free and provider-free: it must not import ``scigent.platforms``, the kernel or the providers.
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any, Final

logger = logging.getLogger(__name__)

#: The windows read from ``raw["unifiedWindows"]``, in display order.
WINDOW_KEYS: Final[tuple[str, ...]] = ("five_hour", "seven_day")

_lock = threading.Lock()
_latest: dict[str, Any] | None = None
#: The last limit error seen on any stream (the B.1 backstop when no warning arrived first).
_limit_error: dict[str, Any] | None = None
#: Called (outside the lock, on the recording thread) after every stored sample or limit error.
_listeners: list[Callable[[], None]] = []

#: Text of a provider error that means "the subscription limit is hit" (plan B.1 backstop). Matched
#: only on text the provider already flagged as an ERROR, never on ordinary assistant output.
#: Deliberately NOT matched: a bare "rate limit" / "rate_limit_error" / "429" / "too many requests".
#: Those are transient request-rate (concurrency) throttles that clear in seconds; treating them as
#: the subscription cap would park every tree and refuse new work for hours.
_LIMIT_ERROR_RE: Final[re.Pattern[str]] = re.compile(
    r"hit your [\w\s'-]*limit|usage limit|spend limit|limit (reached|exceeded)|overage[\w\s]*rejected",
    re.IGNORECASE,
)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def parse_rate_limit_raw(raw: Mapping[str, Any]) -> dict[str, dict[str, Any]] | None:
    """``{"five_hour": {"utilization", "resets_at", "status"}, ...}`` from a rate-limit ``raw`` mapping.

    Windows without a numeric ``utilization`` are skipped; ``None`` when no window parses.
    """
    if not isinstance(raw, Mapping):
        return None
    windows = raw.get("unifiedWindows")
    if not isinstance(windows, Mapping):
        return None
    out: dict[str, dict[str, Any]] = {}
    for key in WINDOW_KEYS:
        window = windows.get(key)
        if not isinstance(window, Mapping):
            continue
        utilization = _number(window.get("utilization"))
        if utilization is None:
            continue
        status = window.get("status")
        out[key] = {
            "utilization": utilization,
            "resets_at": _number(window.get("resetsAt")),
            "status": status if isinstance(status, str) and status else "allowed",
        }
    return out or None


def _raw_of(msg: Any) -> Mapping[str, Any] | None:
    """The raw rate-limit mapping of an SDK ``RateLimitEvent`` or a wire frame dict (duck-typed)."""
    if isinstance(msg, Mapping):
        info = msg.get("rate_limit_info", msg)
    else:
        info = getattr(msg, "rate_limit_info", None)
    if isinstance(info, Mapping):
        return info
    raw = getattr(info, "raw", None)
    return raw if isinstance(raw, Mapping) else None


def parse_at_limit(raw: Mapping[str, Any]) -> bool:
    """Whether any ``usageScopes.*.*.at_limit`` is true (S9: it can be true while status reads allowed)."""
    scopes = raw.get("usageScopes") if isinstance(raw, Mapping) else None
    if not isinstance(scopes, Mapping):
        return False
    for group in scopes.values():
        if not isinstance(group, Mapping):
            continue
        for scope in group.values():
            if isinstance(scope, Mapping) and scope.get("at_limit") is True:
                return True
    return False


def _notify() -> None:
    for fn in list(_listeners):
        try:
            fn()
        except Exception:  # noqa: BLE001 - a listener must never break the recording stream
            logger.debug("plan_usage: listener raised", exc_info=True)


def record_event(msg: Any) -> None:
    """Store the windows of one rate-limit event. Thread-safe; never raises (a bad frame is ignored).

    The newest sample wins process-wide (every CLI process shares one subscription, plan B.1)."""
    global _latest  # noqa: PLW0603 - the process-wide store
    try:
        raw = _raw_of(msg)
        windows = parse_rate_limit_raw(raw) if raw is not None else None
        if windows is None:
            return
        sample = {"windows": windows, "observed_at": time.time(), "at_limit": parse_at_limit(raw)}
        with _lock:
            _latest = sample
    except Exception:  # noqa: BLE001 - usage display is best effort; never break a stream
        logger.debug("plan_usage: rate-limit event ignored", exc_info=True)
        return
    _notify()


def looks_like_limit_error(text: Any) -> bool:
    """Whether an ERROR text reads as a subscription limit ("You've hit your ... limit", a 429, ...)."""
    return isinstance(text, str) and bool(_LIMIT_ERROR_RE.search(text))


def record_limit_error(text: Any) -> bool:
    """Record a provider error as the hard-limit backstop when it reads as a limit error.

    Call only with text the provider already classified as an error. Returns whether it was
    recorded. Only a short, single-line excerpt is kept (never the full payload). Never raises."""
    global _limit_error  # noqa: PLW0603 - the process-wide store
    try:
        if not looks_like_limit_error(text):
            return False
        excerpt = " ".join(str(text).split())[:160]
        with _lock:
            _limit_error = {"message": excerpt, "observed_at": time.time()}
    except Exception:  # noqa: BLE001
        logger.debug("plan_usage: limit error ignored", exc_info=True)
        return False
    _notify()
    return True


def latest() -> dict[str, Any] | None:
    """The last sample, ``{"windows": {key: {...}}, "observed_at": float, "at_limit": bool}``, or ``None``."""
    with _lock:
        if _latest is None:
            return None
        return {
            "windows": {k: dict(v) for k, v in _latest["windows"].items()},
            "observed_at": _latest["observed_at"],
            "at_limit": bool(_latest.get("at_limit", False)),
        }


def latest_limit_error() -> dict[str, Any] | None:
    """The last recorded limit error, ``{"message": str, "observed_at": float}``, or ``None``."""
    with _lock:
        return dict(_limit_error) if _limit_error is not None else None


def add_listener(fn: Callable[[], None]) -> None:
    """Register ``fn()`` to run after every stored sample / limit error (idempotent per callable)."""
    with _lock:
        if fn not in _listeners:
            _listeners.append(fn)


def remove_listener(fn: Callable[[], None]) -> None:
    with _lock:
        if fn in _listeners:
            _listeners.remove(fn)


def reset_for_tests() -> None:
    global _latest, _limit_error  # noqa: PLW0603
    with _lock:
        _latest = None
        _limit_error = None
        _listeners.clear()

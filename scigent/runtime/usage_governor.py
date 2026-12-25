"""Usage-limit governor (throttling plan layer B): plan usage -> ok / soft / hard -> actions.

Input is the process-wide plan-usage store (:mod:`scigent.runtime.plan_usage`): the newest rate-limit
sample across every model process (they share one subscription) plus the limit-error backstop. The
governor uses whichever window has the higher utilisation.

| level | trigger                                                     | action (once per entry)                  |
|-------|-------------------------------------------------------------|------------------------------------------|
| ok    | below 80%                                                   | none; leaving soft/hard notifies "reset" |
| soft  | >= 80%, or a window reports ``allowed_warning``             | stop admitting new fan-out/children;     |
|       |                                                             | steer every running session to wind down |
| hard  | >= 95%, a window ``rejected``, ``at_limit``, or a limit error| park everything (:mod:`scigent.runtime.park`) |

A window whose ``resets_at`` has passed no longer counts, so the level drops on its own when the
window resets; that only re-opens admission and notifies. **Nothing auto-resumes** a parked session.

Provider-neutral (X1): it reads only the generic store and acts only through :class:`UsageActions`
(default :class:`GatewayUsageActions`). Actions run on one worker thread, never on the stream thread
that recorded the sample. Qt-free.
"""

from __future__ import annotations

import concurrent.futures
import enum
import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

from scigent.runtime import plan_usage

logger = logging.getLogger(__name__)

#: Owner decisions (DECISIONS_2026-12-24, throttling): soft 80%, hard 95%. Utilisation is a fraction.
SOFT_THRESHOLD: Final = 0.80
HARD_THRESHOLD: Final = 0.95
#: How often the governor re-evaluates on its own (window resets happen without any new event).
TICK_S: Final = 30.0
#: The longest a limit error alone holds HARD. Past it the backstop clears even with no newer sample and
#: no known window reset (persistent CLI processes may never emit another rate-limit event); a real cap
#: re-latches on the next failing call.
LIMIT_ERROR_HOLD_S: Final = 15 * 60.0
#: The wind-down steer text: one authored home, a bundled prompt asset.
WIND_DOWN_PROMPT: Final = "usage_wind_down.md"


class UsageLevel(enum.IntEnum):
    OK = 0
    SOFT = 1
    HARD = 2

    @property
    def label(self) -> str:
        return self.name.lower()


@dataclass(frozen=True)
class UsageState:
    """One classification of the plan-usage store. Pure data."""

    level: UsageLevel
    #: ``no_sample`` | ``utilization`` | ``status_warning`` | ``status_rejected`` | ``at_limit`` | ``limit_error``
    reason: str
    utilization: float | None = None
    window: str | None = None
    resets_at: float | None = None
    observed_at: float | None = None
    windows: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "level": self.level.label,
            "reason": self.reason,
            "utilization": self.utilization,
            "window": self.window,
            "resets_at": self.resets_at,
            "observed_at": self.observed_at,
        }


def _live_windows(sample: Mapping[str, Any] | None, now: float) -> dict[str, Mapping[str, Any]]:
    windows = (sample or {}).get("windows") or {}
    out: dict[str, Mapping[str, Any]] = {}
    for key, w in windows.items():
        if not isinstance(w, Mapping):
            continue
        resets = w.get("resets_at")
        if isinstance(resets, (int, float)) and resets <= now:
            continue  # the window has reset since this sample: its number no longer applies
        out[key] = w
    return out


def _limit_error_active(sample: Mapping[str, Any] | None, error: Mapping[str, Any] | None, now: float) -> bool:
    if not error:
        return False
    at = float(error.get("observed_at") or 0.0)
    if now - at >= LIMIT_ERROR_HOLD_S:
        return False  # time-bounded: a stale error alone never latches HARD for hours
    if sample and float(sample.get("observed_at") or 0.0) > at:
        return False  # a newer sample supersedes the error
    future = [
        float(w["resets_at"])
        for w in ((sample or {}).get("windows") or {}).values()
        if isinstance(w, Mapping) and isinstance(w.get("resets_at"), (int, float)) and float(w["resets_at"]) > at
    ]
    return not (future and now >= min(future))  # the soonest known reset after the error clears it


def classify(
    sample: Mapping[str, Any] | None,
    limit_error: Mapping[str, Any] | None = None,
    *,
    now: float | None = None,
    soft: float = SOFT_THRESHOLD,
    hard: float = HARD_THRESHOLD,
) -> UsageState:
    """Pure: the usage level for a ``plan_usage.latest()`` sample and ``latest_limit_error()``."""
    now = time.time() if now is None else float(now)
    live = _live_windows(sample, now)
    observed = float(sample["observed_at"]) if sample and sample.get("observed_at") is not None else None
    util, window, resets = None, None, None
    for key, w in live.items():
        u = w.get("utilization")
        if isinstance(u, (int, float)) and (util is None or u > util):
            util, window, resets = float(u), key, w.get("resets_at")
    statuses = {key: str(w.get("status") or "allowed") for key, w in live.items()}

    def state(level: UsageLevel, reason: str, *, win: str | None = window, rs: Any = resets) -> UsageState:
        return UsageState(level, reason, util, win, rs if isinstance(rs, (int, float)) else None, observed, live)

    rejected = [k for k, s in statuses.items() if s == "rejected"]
    if rejected:
        return state(UsageLevel.HARD, "status_rejected", win=rejected[0], rs=live[rejected[0]].get("resets_at"))
    if util is not None and util >= hard:
        return state(UsageLevel.HARD, "utilization")
    if live and sample and sample.get("at_limit"):
        return state(UsageLevel.HARD, "at_limit")
    if _limit_error_active(sample, limit_error, now):
        return state(UsageLevel.HARD, "limit_error")
    if util is not None and util >= soft:
        return state(UsageLevel.SOFT, "utilization")
    warned = [k for k, s in statuses.items() if s == "allowed_warning"]
    if warned:
        return state(UsageLevel.SOFT, "status_warning", win=warned[0], rs=live[warned[0]].get("resets_at"))
    return state(UsageLevel.OK, "utilization" if util is not None else "no_sample")


# -- actions ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class UsageEvent:
    """A level transition, for banners and logs. ``kind``: ``soft`` | ``hard`` | ``reset``."""

    kind: str
    state: UsageState
    at: float
    #: The action's outcome summary (steered count, park report), filled when the action ran.
    detail: Mapping[str, Any] = field(default_factory=dict)


class UsageActions(Protocol):
    def wind_down(self, message: str) -> int:
        """Steer every running session (any depth) with ``message``; return how many were steered."""
        ...

    def park_all(self, *, resume_after: float | None) -> Any:
        """Park every running session tree bottom-up (``park.park_tree`` with reason ``quota``)."""
        ...


def wind_down_message() -> str:
    from scigent.prompts import load_prompt

    return load_prompt(WIND_DOWN_PROMPT)


def _inline_executor() -> Any:
    class _Inline:
        def submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
            fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
            try:
                fut.set_result(fn(*args, **kwargs))
            except BaseException as exc:  # noqa: BLE001
                fut.set_exception(exc)
            return fut

        def shutdown(self, wait: bool = True) -> None:
            return None

    return _Inline()


class UsageGovernor:
    """Holds the acted-on level and fires each action once per entry into a level."""

    def __init__(
        self,
        actions: UsageActions | None = None,
        *,
        clock: Callable[[], float] = time.time,
        executor: Any = None,
        sample_source: Callable[[], Mapping[str, Any] | None] = plan_usage.latest,
        error_source: Callable[[], Mapping[str, Any] | None] = plan_usage.latest_limit_error,
    ) -> None:
        self._actions = actions
        self._clock = clock
        self._executor = executor
        self._sample_source = sample_source
        self._error_source = error_source
        self._lock = threading.Lock()
        self._level = UsageLevel.OK
        self._state = classify(None, None, now=clock())
        self._events: list[UsageEvent] = []
        self._listeners: list[Callable[[UsageEvent], None]] = []
        self._ticker: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()

    # -- reads (cheap; safe from any thread) --------------------------------------------------------

    def current(self) -> UsageState:
        """A fresh classification (no side effects, no actions)."""
        return classify(self._sample_source(), self._error_source(), now=self._clock())

    @property
    def level(self) -> UsageLevel:
        """The level the governor has ACTED on (latched by :meth:`evaluate`)."""
        with self._lock:
            return self._level

    def admits_new_work(self) -> bool:
        """False at soft and hard: new fan-out / children queue instead of starting (plan B.2).

        Reads a fresh classification, so a window that has reset re-opens admission immediately."""
        return self.current().level == UsageLevel.OK

    def snapshot(self) -> dict[str, Any]:
        """For banners: the acted level, the fresh state, and the last transition."""
        state = self.current()
        with self._lock:
            last = self._events[-1] if self._events else None
            acted = self._level
        return {
            "acted_level": acted.label,
            **state.as_dict(),
            "last_event": None if last is None else {"kind": last.kind, "at": last.at, **dict(last.detail)},
        }

    def events(self) -> list[UsageEvent]:
        with self._lock:
            return list(self._events)

    # -- wiring -------------------------------------------------------------------------------------

    def bind(self, actions: UsageActions | None) -> None:
        with self._lock:
            self._actions = actions

    def subscribe(self, fn: Callable[[UsageEvent], None]) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(fn)

        def _unsubscribe() -> None:
            with self._lock:
                if fn in self._listeners:
                    self._listeners.remove(fn)

        return _unsubscribe

    def start(self) -> None:
        """Listen to the store and tick every :data:`TICK_S` (window resets arrive without events)."""
        plan_usage.add_listener(self.poke)
        if self._executor is None:
            self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="usage-governor")
        if self._ticker is None or not self._ticker.is_alive():
            self._stop.clear()
            self._ticker = threading.Thread(target=self._tick_loop, name="usage-governor-tick", daemon=True)
            self._ticker.start()
        self.poke()

    def stop(self) -> None:
        plan_usage.remove_listener(self.poke)
        self._stop.set()
        self._wake.set()
        if self._ticker is not None:
            self._ticker.join(2)
            self._ticker = None
        ex, self._executor = self._executor, None
        if ex is not None:
            ex.shutdown(wait=False)

    def poke(self) -> None:
        """The store's listener: re-evaluate soon (never blocks the recording thread)."""
        if self._ticker is not None and self._ticker.is_alive():
            self._wake.set()
        else:
            self.evaluate()

    def _tick_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.evaluate()
            except Exception:  # noqa: BLE001
                logger.exception("usage governor: evaluate failed")
            self._wake.wait(TICK_S)
            self._wake.clear()

    # -- the state machine --------------------------------------------------------------------------

    def evaluate(self) -> UsageState:
        """Classify, latch the level, and dispatch the action for an upward transition (once per
        entry). Downward transitions only notify (``reset`` when back to ok). Returns the state."""
        state = self.current()
        with self._lock:
            prev = self._level
            self._level = state.level
            self._state = state
            actions = self._actions
        if state.level == prev:
            return state
        if state.level > prev:
            kind = state.level.label
            logger.warning(
                "usage governor: %s -> %s (%s, %s=%s)", prev.label, kind, state.reason, state.window, state.utilization
            )
            self._dispatch(kind, state, actions)
        elif state.level == UsageLevel.OK:
            logger.info("usage governor: %s -> ok (reset); parked work waits for the user", prev.label)
            self._emit(UsageEvent("reset", state, self._clock()))
        return state

    def _dispatch(self, kind: str, state: UsageState, actions: UsageActions | None) -> None:
        def run() -> None:
            detail: dict[str, Any] = {}
            try:
                if actions is None:
                    detail["skipped"] = "no actions bound"
                elif kind == "soft":
                    detail["steered"] = int(actions.wind_down(wind_down_message()))
                else:
                    report = actions.park_all(resume_after=state.resets_at)
                    parked = getattr(report, "parked", None)
                    detail["parked"] = len(parked) if parked is not None else 0
            except Exception as exc:  # noqa: BLE001
                logger.exception("usage governor: %s action failed", kind)
                detail["error"] = f"{type(exc).__name__}: {exc}"
            self._emit(UsageEvent(kind, state, self._clock(), detail))

        executor = self._executor or _inline_executor()
        try:
            executor.submit(run)
        except RuntimeError:  # executor shut down
            _inline_executor().submit(run)

    def _emit(self, event: UsageEvent) -> None:
        with self._lock:
            self._events.append(event)
            del self._events[:-32]
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(event)
            except Exception:  # noqa: BLE001
                logger.debug("usage governor: listener raised", exc_info=True)


# -- default actions over the live process ---------------------------------------------------------


class GatewayUsageActions:
    """:class:`UsageActions` over the gateway: steer = the kernel's single-slot steer on every running
    host turn and live delegated child; park = :func:`scigent.runtime.park.park_tree` over every
    session this process serves, bottom-up, skipping idle sessions."""

    def __init__(self, gateway: Any, state_db: Any, *, grace_s: float | None = None) -> None:
        self._gateway = gateway
        self._state_db = state_db
        self._grace_s = grace_s

    def _served(self) -> list[str]:
        ids: list[str] = []
        fn = getattr(self._gateway, "served_session_ids", None)
        if callable(fn):
            ids.extend(fn())
        try:
            from scigent.delegation import stop_registry

            ids.extend(stop_registry.live_session_ids())
        except Exception:  # noqa: BLE001
            pass
        return list(dict.fromkeys(i for i in ids if isinstance(i, str) and i))

    def wind_down(self, message: str) -> int:
        from scigent.delegation import stop_registry

        count = 0
        for sid in self._served():
            try:
                agent = stop_registry.live_agent(sid)
                if agent is not None:
                    agent.steer(message)
                    count += 1
                elif self._gateway.is_running(sid):
                    self._gateway.submit(sid, message, mode="steer")
                    count += 1
            except Exception:  # noqa: BLE001 - one session's steer must not stop the rest
                logger.warning("usage governor: steer failed for %s", sid, exc_info=True)
        return count

    def park_all(self, *, resume_after: float | None) -> Any:
        from scigent.runtime import park

        return park.park_tree(
            self._state_db,
            self._served(),
            reason="quota",
            ports=park.GatewayParkPorts(self._gateway),
            resume_after=resume_after,
            grace_s=park.DEFAULT_GRACE_S if self._grace_s is None else self._grace_s,
            skip_idle=True,
        )


# -- process-wide singleton --------------------------------------------------------------------------

_governor_lock = threading.Lock()
_governor: UsageGovernor | None = None


def get_governor() -> UsageGovernor:
    global _governor  # noqa: PLW0603
    with _governor_lock:
        if _governor is None:
            _governor = UsageGovernor()
        return _governor


def admits_new_work() -> bool:
    """Module-level admission check for fan-out / child launch sites. Never raises (fails open)."""
    try:
        return get_governor().admits_new_work()
    except Exception:  # noqa: BLE001
        logger.debug("usage governor: admission check failed; admitting", exc_info=True)
        return True


def install(gateway: Any, state_db: Any = None) -> UsageGovernor:
    """Bind the default actions to this process's gateway and start the governor (idempotent).

    ``state_db`` defaults to the gateway's own store, else the process store."""
    if state_db is None:
        state_db = getattr(gateway, "_state_db", None)
    if state_db is None:
        from scigent.state.db import get_state_db

        state_db = get_state_db()
    gov = get_governor()
    gov.bind(GatewayUsageActions(gateway, state_db))
    gov.start()
    return gov


def uninstall() -> None:
    with _governor_lock:
        gov = _governor
    if gov is not None:
        gov.stop()
        gov.bind(None)


def reset_for_tests() -> None:
    global _governor  # noqa: PLW0603
    with _governor_lock:
        gov, _governor = _governor, None
    if gov is not None:
        gov.stop()

"""Usage governor (throttling plan layer B): classify, latch, act once per entry, never auto-resume."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.runtime import plan_usage, usage_governor
from scigent.runtime.usage_governor import UsageGovernor, UsageLevel, classify

NOW = 1_800_000_000.0


def _sample(five: float | None = None, seven: float | None = None, *, at: float = NOW - 10, **kw: Any) -> dict:
    windows: dict[str, dict[str, Any]] = {}
    for key, util in (("five_hour", five), ("seven_day", seven)):
        if util is not None:
            windows[key] = {
                "utilization": util,
                "resets_at": kw.get(f"{key}_resets", NOW + 3600),
                "status": kw.get(f"{key}_status", "allowed"),
            }
    return {"windows": windows, "observed_at": at, "at_limit": kw.get("at_limit", False)}


@pytest.fixture(autouse=True)
def _clean() -> Any:
    plan_usage.reset_for_tests()
    usage_governor.reset_for_tests()
    yield
    plan_usage.reset_for_tests()
    usage_governor.reset_for_tests()


# -- classify (pure) -------------------------------------------------------------------------------


def test_no_sample_is_ok() -> None:
    state = classify(None, None, now=NOW)
    assert state.level is UsageLevel.OK and state.reason == "no_sample"


@pytest.mark.parametrize(
    ("five", "seven", "level", "window"),
    [
        (0.29, 0.46, UsageLevel.OK, "seven_day"),  # the S9 fixture numbers
        (0.79, 0.10, UsageLevel.OK, "five_hour"),
        (0.80, 0.10, UsageLevel.SOFT, "five_hour"),
        (0.10, 0.94, UsageLevel.SOFT, "seven_day"),
        (0.95, 0.10, UsageLevel.HARD, "five_hour"),
        (0.50, 1.20, UsageLevel.HARD, "seven_day"),
    ],
)
def test_thresholds_use_the_higher_window(five: float, seven: float, level: UsageLevel, window: str) -> None:
    state = classify(_sample(five, seven), None, now=NOW)
    assert state.level is level and state.window == window
    assert state.utilization == max(five, seven)


def test_status_rejected_and_at_limit_are_hard_and_warning_is_soft() -> None:
    rejected = classify(_sample(0.3, 0.2, seven_day_status="rejected", seven_day_resets=NOW + 99), None, now=NOW)
    assert rejected.level is UsageLevel.HARD and rejected.reason == "status_rejected"
    assert rejected.window == "seven_day" and rejected.resets_at == NOW + 99
    assert classify(_sample(0.3, at_limit=True), None, now=NOW).reason == "at_limit"
    warned = classify(_sample(0.3, five_hour_status="allowed_warning"), None, now=NOW)
    assert warned.level is UsageLevel.SOFT and warned.reason == "status_warning"


def test_a_window_whose_reset_passed_no_longer_counts() -> None:
    sample = _sample(0.99, 0.30, five_hour_resets=NOW - 1)
    state = classify(sample, None, now=NOW)
    assert state.level is UsageLevel.OK and state.window == "seven_day"
    # an at_limit flag on a sample whose every window reset is stale as well
    assert classify(_sample(0.99, at_limit=True, five_hour_resets=NOW - 1), None, now=NOW).level is UsageLevel.OK


def test_limit_error_backstop_is_hard_until_superseded_or_reset() -> None:
    error = {"message": "You've hit your limit", "observed_at": NOW - 5}
    assert classify(None, error, now=NOW).reason == "limit_error"
    assert classify(_sample(0.2, at=NOW - 50), error, now=NOW).level is UsageLevel.HARD
    # a NEWER sample supersedes the error
    assert classify(_sample(0.2, at=NOW - 1), error, now=NOW).level is UsageLevel.OK
    # the soonest known reset after the error clears it
    old = _sample(0.2, 0.3, at=NOW - 50, five_hour_resets=NOW + 10, seven_day_resets=NOW + 900)
    assert classify(old, error, now=NOW + 11).level is UsageLevel.OK


def test_limit_error_backstop_is_time_bounded() -> None:
    """Finding 22: with no sample (or no newer sample and a far reset) the latch still clears."""
    hold = usage_governor.LIMIT_ERROR_HOLD_S
    error = {"message": "usage limit reached", "observed_at": NOW}
    assert classify(None, error, now=NOW + hold - 1).reason == "limit_error"
    assert classify(None, error, now=NOW + hold).level is UsageLevel.OK
    far = _sample(0.2, at=NOW - 50, five_hour_resets=NOW + 5 * 3600)
    assert classify(far, error, now=NOW + hold - 1).level is UsageLevel.HARD
    assert classify(far, error, now=NOW + hold).level is UsageLevel.OK


def test_a_transient_429_never_latches_hard() -> None:
    assert plan_usage.record_limit_error("API Error: 429 rate_limit_error: too many requests") is False
    assert classify(plan_usage.latest(), plan_usage.latest_limit_error(), now=NOW).level is UsageLevel.OK


# -- plan_usage additions ----------------------------------------------------------------------------


def test_at_limit_is_parsed_from_usage_scopes() -> None:
    raw = {
        "unifiedWindows": {"five_hour": {"utilization": 0.5, "resetsAt": NOW + 10, "status": "allowed"}},
        "usageScopes": {"others": {"x": {"utilization": 1, "at_limit": True}}},
    }
    plan_usage.record_event({"rate_limit_info": raw})
    assert plan_usage.latest()["at_limit"] is True  # type: ignore[index]
    raw["usageScopes"] = {"others": {"x": {"at_limit": False}}}
    plan_usage.record_event({"rate_limit_info": raw})
    assert plan_usage.latest()["at_limit"] is False  # type: ignore[index]


@pytest.mark.parametrize(
    ("text", "hit"),
    [
        ("You've hit your org's monthly spend limit", True),
        ("Claude usage limit reached. Your limit will reset at 5pm", True),
        ("API Error: 429 Too Many Requests", False),  # transient throttles are not the subscription cap
        ("API Error: 429 {'type': 'rate_limit_error', 'message': 'rate limited'}", False),
        ("rate_limit_error: rate limited", False),
        ("5-hour limit reached - resets 3pm", True),
        ("overage status rejected", True),
        ("Tool failed: file not found", False),
        ("", False),
        (None, False),
    ],
)
def test_limit_error_recognition(text: Any, hit: bool) -> None:
    assert plan_usage.record_limit_error(text) is hit
    assert (plan_usage.latest_limit_error() is not None) is hit


def test_limit_error_keeps_only_a_short_one_line_excerpt() -> None:
    plan_usage.record_limit_error("usage limit\n" + "x" * 1000)
    err = plan_usage.latest_limit_error()
    assert err is not None and "\n" not in err["message"] and len(err["message"]) <= 160


def test_listeners_fire_after_samples_and_errors_and_never_break_recording() -> None:
    calls: list[int] = []
    plan_usage.add_listener(lambda: calls.append(1))
    plan_usage.add_listener(lambda: 1 / 0)  # a broken listener is swallowed
    plan_usage.record_event({"unifiedWindows": {"five_hour": {"utilization": 0.1}}})
    plan_usage.record_limit_error("usage limit")
    plan_usage.record_event({"unifiedWindows": "junk"})  # not stored -> no notify
    assert calls == [1, 1]
    assert plan_usage.latest()["windows"]["five_hour"]["utilization"] == 0.1  # type: ignore[index]


def test_provider_records_a_limit_error_from_an_error_result() -> None:
    from scigent.model.providers.claude_code import WorkerSession, _StreamState

    class ResultMessage:  # the SDK class name the provider dispatches on
        session_id = "sdk-1"
        result = "You've hit your org's monthly spend limit"
        is_error = True
        usage = None
        total_cost_usd = None
        model_usage = None
        terminal_reason = None

    session = WorkerSession.__new__(WorkerSession)
    asyncio.run(session._handle_stream_message(ResultMessage(), _StreamState()))  # noqa: SLF001
    assert plan_usage.latest_limit_error() is not None

    plan_usage.reset_for_tests()
    ok = ResultMessage()
    ok.is_error = False  # type: ignore[misc]
    ok.result = "We discussed the usage limit of the API."  # type: ignore[misc]
    asyncio.run(session._handle_stream_message(ok, _StreamState()))  # noqa: SLF001
    assert plan_usage.latest_limit_error() is None  # ordinary output never trips the backstop


# -- the governor state machine ----------------------------------------------------------------------


class FakeActions:
    def __init__(self) -> None:
        self.wind_downs: list[str] = []
        self.parks: list[float | None] = []

    def wind_down(self, message: str) -> int:
        self.wind_downs.append(message)
        return 3

    def park_all(self, *, resume_after: float | None) -> Any:
        self.parks.append(resume_after)
        return SimpleNamespace(parked=("a", "b"))


class Feed:
    def __init__(self) -> None:
        self.sample: dict | None = None
        self.error: dict | None = None
        self.now = NOW


def _gov(feed: Feed, actions: FakeActions) -> UsageGovernor:
    return UsageGovernor(
        actions,
        clock=lambda: feed.now,
        executor=usage_governor._inline_executor(),  # noqa: SLF001
        sample_source=lambda: feed.sample,
        error_source=lambda: feed.error,
    )


def test_soft_steers_once_hard_parks_once_and_reset_resumes_nothing() -> None:
    feed, actions = Feed(), FakeActions()
    gov = _gov(feed, actions)
    seen: list[str] = []
    gov.subscribe(lambda e: seen.append(e.kind))

    feed.sample = _sample(0.5)
    gov.evaluate()
    assert gov.level is UsageLevel.OK and gov.admits_new_work()

    feed.sample = _sample(0.85)
    gov.evaluate()
    gov.evaluate()  # still soft: no second steer
    assert gov.level is UsageLevel.SOFT and not gov.admits_new_work()
    assert actions.wind_downs == [usage_governor.wind_down_message()]

    feed.sample = _sample(0.97, five_hour_resets=NOW + 1234)
    gov.evaluate()
    gov.evaluate()
    assert gov.level is UsageLevel.HARD and actions.parks == [NOW + 1234]

    feed.sample = _sample(0.88)  # hard -> soft: no new steer, admission stays shut
    gov.evaluate()
    assert len(actions.wind_downs) == 1 and not gov.admits_new_work()

    feed.sample = _sample(0.10)
    gov.evaluate()
    assert gov.level is UsageLevel.OK and gov.admits_new_work()
    assert len(actions.wind_downs) == 1 and len(actions.parks) == 1  # nothing re-ran, nothing resumed
    assert seen == ["soft", "hard", "reset"]
    hard_event = [e for e in gov.events() if e.kind == "hard"][0]
    assert hard_event.detail == {"parked": 2}
    assert gov.snapshot()["last_event"]["kind"] == "reset"


def test_ok_straight_to_hard_parks_without_steering() -> None:
    feed, actions = Feed(), FakeActions()
    gov = _gov(feed, actions)
    feed.error = {"message": "usage limit", "observed_at": NOW}
    gov.evaluate()
    assert gov.level is UsageLevel.HARD and actions.parks == [None] and actions.wind_downs == []


def test_window_reset_reopens_admission_without_a_new_event() -> None:
    feed, actions = Feed(), FakeActions()
    gov = _gov(feed, actions)
    feed.sample = _sample(0.97, five_hour_resets=NOW + 60)
    gov.evaluate()
    assert not gov.admits_new_work()
    feed.now = NOW + 61  # the window reset; no event arrived
    assert gov.admits_new_work()
    gov.evaluate()  # the tick notices and notifies "reset"
    assert gov.events()[-1].kind == "reset" and len(actions.parks) == 1


def test_action_failure_is_reported_not_raised() -> None:
    feed = Feed()

    class Boom(FakeActions):
        def wind_down(self, message: str) -> int:
            raise RuntimeError("no gateway")

    gov = _gov(feed, Boom())
    feed.sample = _sample(0.9)
    gov.evaluate()
    assert gov.events()[-1].detail["error"].startswith("RuntimeError")


def test_unbound_governor_latches_and_reports_skipped() -> None:
    feed = Feed()
    gov = UsageGovernor(
        None,
        clock=lambda: feed.now,
        executor=usage_governor._inline_executor(),  # noqa: SLF001
        sample_source=lambda: feed.sample,
        error_source=lambda: feed.error,
    )
    feed.sample = _sample(0.99)
    gov.evaluate()
    assert gov.level is UsageLevel.HARD and gov.events()[-1].detail == {"skipped": "no actions bound"}


def test_store_listener_drives_the_governor() -> None:
    actions = FakeActions()
    gov = UsageGovernor(actions, executor=usage_governor._inline_executor())  # noqa: SLF001
    plan_usage.add_listener(gov.poke)  # no ticker thread: poke evaluates inline
    plan_usage.record_event({"unifiedWindows": {"five_hour": {"utilization": 0.85, "status": "allowed"}}})
    assert actions.wind_downs and gov.level is UsageLevel.SOFT


def test_start_and_stop_run_the_ticker_thread() -> None:
    actions = FakeActions()
    gov = UsageGovernor(actions)
    gov.start()
    try:
        plan_usage.record_limit_error("usage limit reached")
        for _ in range(200):
            if actions.parks:
                break
            import time

            time.sleep(0.01)
        assert actions.parks == [None]
    finally:
        gov.stop()
    assert gov._ticker is None  # noqa: SLF001


def test_module_admission_fails_open_and_follows_the_store() -> None:
    assert usage_governor.admits_new_work() is True
    plan_usage.record_event({"unifiedWindows": {"five_hour": {"utilization": 0.81}}})
    assert usage_governor.admits_new_work() is False


def test_wind_down_text_has_one_authored_home() -> None:
    import scigent.prompts as prompts

    asset = Path(prompts.__file__).parent / usage_governor.WIND_DOWN_PROMPT
    text = usage_governor.wind_down_message()
    assert text and text == asset.read_text(encoding="utf-8").strip()
    first_line = text.splitlines()[0]
    src = Path(usage_governor.__file__).read_text(encoding="utf-8")
    assert first_line not in src


# -- default actions over a fake gateway --------------------------------------------------------------


class FakeGateway:
    def __init__(self, running: set[str], served: list[str]) -> None:
        self.running = running
        self.served = served
        self.submitted: list[tuple[str, str, str]] = []

    def served_session_ids(self) -> list[str]:
        return list(self.served)

    def is_running(self, sid: str) -> bool:
        return sid in self.running

    def submit(self, sid: str, text: str, *, mode: str = "queue") -> None:
        self.submitted.append((sid, text, mode))


def test_gateway_actions_steer_running_hosts_and_live_children() -> None:
    import threading

    from scigent.delegation import stop_registry

    class Agent:
        def __init__(self) -> None:
            self.steers: list[str] = []

        def steer(self, text: str) -> None:
            self.steers.append(text)

    stop_registry.reset_for_tests()
    child = Agent()
    stop_registry.register("child-1", threading.Event())
    stop_registry.bind_agent("child-1", child)
    try:
        gw = FakeGateway(running={"root-1"}, served=["root-1", "idle-1"])
        actions = usage_governor.GatewayUsageActions(gw, state_db=None)
        assert actions.wind_down("wind down") == 2
        assert gw.submitted == [("root-1", "wind down", "steer")]
        assert child.steers == ["wind down"]
    finally:
        stop_registry.reset_for_tests()


def test_fanout_admission_queues_while_the_governor_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.delegation.fanout import FanoutSupervisor

    sup = FanoutSupervisor.__new__(FanoutSupervisor)
    sup._live = {}  # noqa: SLF001
    sup.capacity = None
    monkeypatch.setattr(sup, "_max_processes", lambda: 4)
    assert sup._can_start_locked() is True  # noqa: SLF001
    monkeypatch.setattr(usage_governor, "admits_new_work", lambda: False)
    assert sup._can_start_locked() is False  # noqa: SLF001

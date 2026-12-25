"""Plan usage store (UI_SHELL_D §3.3): parse the CLI's rate_limit_event raw windows (spike S9 shape)."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.runtime import plan_usage

#: The redacted S9 fixture (scigent_spikes.md, S9 "Fixture").
S9_FRAME: dict[str, Any] = {
    "type": "rate_limit_event",
    "rate_limit_info": {
        "status": "allowed",
        "resetsAt": 1797975600,
        "rateLimitType": "five_hour",
        "overageStatus": "rejected",
        "overageDisabledReason": "org_level_disabled_until",
        "isUsingOverage": False,
        "unifiedWindows": {
            "five_hour": {"utilization": 0.29, "resetsAt": 1797975600, "status": "allowed"},
            "seven_day": {"utilization": 0.46, "resetsAt": 1798059600, "status": "allowed"},
        },
        "usageScopes": {"others": {"<scope-id-redacted>": {"utilization": 0, "resets_at": 1798059600}}},
    },
    "uuid": "a7376bce-ca3d-4083-a04f-ad2bbc55a65f",
    "session_id": "bd3ae089-da58-4588-a7b6-5fbdab6a2cc1",
}


class RateLimitEvent:  # the SDK class name the provider dispatches on
    def __init__(self, raw: Any) -> None:
        # the SDK's parsed RateLimitInfo: top-level utilization is always None (S9); only raw has numbers
        self.rate_limit_info = SimpleNamespace(utilization=None, status="allowed", raw=raw)


@pytest.fixture(autouse=True)
def _clean_store():
    plan_usage.reset_for_tests()
    yield
    plan_usage.reset_for_tests()


def test_parser_reads_the_s9_unified_windows() -> None:
    parsed = plan_usage.parse_rate_limit_raw(S9_FRAME["rate_limit_info"])
    assert parsed == {
        "five_hour": {"utilization": 0.29, "resets_at": 1797975600.0, "status": "allowed"},
        "seven_day": {"utilization": 0.46, "resets_at": 1798059600.0, "status": "allowed"},
    }


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"status": "allowed", "utilization": 0.5},  # no unifiedWindows
        {"unifiedWindows": None},
        {"unifiedWindows": {"five_hour": {"utilization": "high"}, "seven_day": "x"}},
        {"unifiedWindows": {"other": {"utilization": 0.1}}},
    ],
)
def test_parser_returns_none_without_a_parsable_window(raw: dict[str, Any]) -> None:
    assert plan_usage.parse_rate_limit_raw(raw) is None


def test_parser_keeps_a_partial_window_and_defaults() -> None:
    parsed = plan_usage.parse_rate_limit_raw({"unifiedWindows": {"seven_day": {"utilization": 1.2}}})
    assert parsed == {"seven_day": {"utilization": 1.2, "resets_at": None, "status": "allowed"}}


def test_record_event_stores_the_latest_sample_from_the_sdk_event() -> None:
    assert plan_usage.latest() is None
    plan_usage.record_event(RateLimitEvent(S9_FRAME["rate_limit_info"]))
    sample = plan_usage.latest()
    assert sample is not None and sample["observed_at"] > 0
    assert sample["windows"]["five_hour"]["utilization"] == 0.29
    assert sample["windows"]["seven_day"]["resets_at"] == 1798059600.0
    sample["windows"]["five_hour"]["utilization"] = 9.9  # a copy: callers cannot corrupt the store
    assert plan_usage.latest()["windows"]["five_hour"]["utilization"] == 0.29  # type: ignore[index]


def test_record_event_accepts_the_wire_frame_dict() -> None:
    plan_usage.record_event(S9_FRAME)
    assert plan_usage.latest()["windows"]["seven_day"]["utilization"] == 0.46  # type: ignore[index]


@pytest.mark.parametrize(
    "msg",
    [None, 42, "x", object(), SimpleNamespace(), RateLimitEvent(None), RateLimitEvent({"unifiedWindows": 3})],
)
def test_record_event_never_raises_and_keeps_the_last_good_sample(msg: Any) -> None:
    plan_usage.record_event(RateLimitEvent(S9_FRAME["rate_limit_info"]))
    plan_usage.record_event(msg)
    assert plan_usage.latest()["windows"]["five_hour"]["utilization"] == 0.29  # type: ignore[index]


def test_record_event_never_raises_on_a_hostile_object() -> None:
    class Hostile:
        @property
        def rate_limit_info(self) -> Any:
            raise RuntimeError("boom")

    plan_usage.record_event(Hostile())
    assert plan_usage.latest() is None


def test_record_event_is_thread_safe() -> None:
    def feed(u: float) -> None:
        for _ in range(200):
            plan_usage.record_event({"unifiedWindows": {"five_hour": {"utilization": u}}})

    threads = [threading.Thread(target=feed, args=(i / 10,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert plan_usage.latest()["windows"]["five_hour"]["utilization"] in {0.0, 0.1, 0.2, 0.3}  # type: ignore[index]


def test_provider_stream_reader_records_rate_limit_events() -> None:
    from scigent.model.providers.claude_code import WorkerSession

    session = WorkerSession.__new__(WorkerSession)  # the branch needs no session state
    st = SimpleNamespace(stream_callback=None, tool_progress=None)
    asyncio.run(session._handle_stream_message(RateLimitEvent(S9_FRAME["rate_limit_info"]), st))  # noqa: SLF001
    assert plan_usage.latest()["windows"]["seven_day"]["utilization"] == 0.46  # type: ignore[index]

"""GW-2: RealCore must report a host ``deduped`` reply as NOT sent.

A dedupe means the send neither started nor queued anything. Mapping it to an accepted, queued
``SendResult`` told the composer the message was sent while no turn ever ran it. Headless: a fake host
on RealCore's own loop thread; no Qt widgets.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

pytest.importorskip("PySide6")

from scigent.platforms.qt.core.real_core import RealCore  # noqa: E402


class _DedupingHost:
    def __init__(self, reply: dict[str, Any]) -> None:
        self.reply = reply

    async def post_event(self, session_id: str, ev: Any) -> dict[str, Any]:
        return dict(self.reply)


@pytest.fixture
def core() -> Iterator[RealCore]:
    rc = RealCore(install_job=False, prime_docling=False)
    rc._loop.start()
    try:
        yield rc
    finally:
        rc._loop.stop()


def test_duplicate_unanswered_surfaces_as_not_sent(core: RealCore) -> None:
    core.host = _DedupingHost(
        {"queued": True, "deduped": True, "reason": "duplicate_unanswered", "duplicate_of_item_id": "msg_7"}
    )

    result = core.send_message("sess_a", "run it again")

    assert result.accepted is False
    assert result.queued is False
    assert result.item_id == "msg_7"
    assert result.reason == "Not sent: this exact message is still waiting for a reply."
    assert "duplicate_unanswered" not in result.reason, "no machine code in user-facing text"


def test_an_ordinary_queued_reply_is_still_accepted(core: RealCore) -> None:
    core.host = _DedupingHost({"queued": True})

    result = core.send_message("sess_a", "next")

    assert result.accepted is True

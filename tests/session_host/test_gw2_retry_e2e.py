"""GW-2 end to end through ``SessionHost.post_event``: a failed turn's exact retry runs a second turn.

The real ``SessionIngressCoordinator`` does admission and settlement behind a thin gateway (the same
wiring ``GatewayRunner.admit_message`` / ``settle_ingress`` use) over a fake transcript backing
``unresolved_human_inputs``. The turn is a stub of the kernel's side of the contract: claim the
fresh input, persist the user row, ack it (``capture_durable``) unless the best-effort ack failed,
then fail the first call and answer the second. No model, no CLI, no Postgres.
"""

from __future__ import annotations

import sys
import threading
from collections import deque
from types import SimpleNamespace
from typing import Any

import pytest

from scigent.config import ScigentConfig
from scigent.gateway.ingress import MessageAdmission, SessionIngressCoordinator

SID = "a1b2c3d4"
TEXT = "run the differential expression again"


class _Transcript:
    """User rows after the newest assistant answer (``StateDB.unresolved_human_inputs``)."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self._next = 500

    def persist(self, text: str) -> int:
        self._next += 1
        self.rows.insert(0, {"id": self._next, "ingress_text": text, "content": text})
        return self._next

    def answer(self) -> None:
        self.rows.clear()

    def __call__(self) -> list[dict[str, Any]]:
        return list(self.rows)


class _FakeStateDB:
    def get_session_owner(self, session_id: str, default: str | None = None) -> str | None:
        return "local" if session_id == SID else default

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        return {"id": session_id, "spawn_kind": None, "status": "active", "title": "t"}

    def session_visible_cost_usd_if_recorded(self, session_id: str) -> float | None:
        return None


class _Gateway:
    def __init__(self, transcript: _Transcript) -> None:
        self.transcript = transcript
        self.coordinator = SessionIngressCoordinator(transcript)
        self.queue: deque[str] = deque()  # the resident agent's pending queue
        self.lock = threading.Lock()

    def session_owner(self, session_id: str) -> str | None:
        return "local" if session_id == SID else None

    def is_running(self, session_id: str) -> bool:
        return self.lock.locked()

    def admit_message(self, session_id: str, text: str, *, consumer_exists: bool) -> MessageAdmission:
        return self.coordinator.admit(text, consumer_exists=consumer_exists, queue=self.queue)

    def release_admission(self, session_id: str, text: str) -> bool:
        return self.coordinator.release_fresh(text)

    def seed_session_title(self, session_id: str, title: str) -> None:
        pass

    def settle_ingress(self, session_id: str, *, success: bool, publish_terminal: Any) -> bool:
        return self.coordinator.settle_and_publish(success=success, publish_terminal=publish_terminal)

    def has_active_ingress(self, session_id: str) -> bool:
        return self.coordinator.has_active()

    def has_pending(self, session_id: str) -> bool:
        return bool(self.queue)

    def pop_pending_seed(self, session_id: str) -> str | None:
        return self.coordinator.pop_pending(self.queue)


@pytest.fixture
def fake_db(monkeypatch: pytest.MonkeyPatch) -> _FakeStateDB:
    import scigent.session_host.host  # noqa: F401 — load the package so every submodule can be patched
    import scigent.state.db as db_mod

    fake = _FakeStateDB()
    monkeypatch.setattr(db_mod, "get_state_db", lambda *_a, **_k: fake)
    for name, module in list(sys.modules.items()):
        if name.startswith("scigent.session_host") and hasattr(module, "get_state_db"):
            monkeypatch.setattr(module, "get_state_db", lambda *_a, **_k: fake)
    return fake


def _install_turn(monkeypatch: pytest.MonkeyPatch, gateway: _Gateway, *, ack: bool) -> list[str]:
    from scigent.session_host import host as host_mod

    turns: list[str] = []

    def run_turn_blocking(gw: _Gateway, session_id: str, text: str, *_a: Any, **_k: Any) -> Any:
        with gw.lock:
            gw.coordinator.claim_fresh(text)
            item_id = gw.transcript.persist(text)
            if ack:
                gw.coordinator.capture_durable(text, item_id)
            turns.append(text)
            if len(turns) == 1:
                raise RuntimeError("provider unavailable")
            gw.transcript.answer()
            return SimpleNamespace(
                result=SimpleNamespace(text="done", suppress_output=False),
                anchor_item_id=item_id,
                terminal_item_id=f"msg_{item_id + 1}",
                resp_group_id=None,
            )

    monkeypatch.setattr(host_mod, "run_turn_blocking", run_turn_blocking)
    return turns


def _host(gateway: _Gateway) -> Any:
    from scigent.session_host import NullFramePublisher, SessionHost

    return SessionHost(gateway, ScigentConfig(), NullFramePublisher(), caller="local")  # type: ignore[arg-type]


@pytest.mark.parametrize("ack", [True, False], ids=["acked", "ack-failed"])
async def test_retry_after_a_failed_turn_runs_a_second_turn(
    fake_db: Any, monkeypatch: pytest.MonkeyPatch, ack: bool
) -> None:
    from scigent.session_host.contract import EventRequest

    gateway = _Gateway(_Transcript())
    turns = _install_turn(monkeypatch, gateway, ack=ack)
    host = _host(gateway)

    first = await host.post_event(SID, EventRequest(type="message", content=TEXT))
    assert first == {"queued": True}
    assert gateway.transcript.rows, "the failed turn leaves its user row unanswered"
    assert gateway.coordinator.has_active() is False

    retry = await host.post_event(SID, EventRequest(type="message", content=TEXT))

    assert "deduped" not in retry
    assert turns == [TEXT, TEXT]
    assert gateway.transcript.rows == [], "the retry was answered"


@pytest.mark.parametrize("ack", [True, False], ids=["acked", "ack-failed"])
async def test_retry_while_another_consumer_runs_is_queued_not_deduped(
    fake_db: Any, monkeypatch: pytest.MonkeyPatch, ack: bool
) -> None:
    from scigent.session_host.contract import EventRequest

    gateway = _Gateway(_Transcript())
    _install_turn(monkeypatch, gateway, ack=ack)
    host = _host(gateway)
    await host.post_event(SID, EventRequest(type="message", content=TEXT))

    with gateway.lock:  # a wake now holds the session
        retry = await host.post_event(SID, EventRequest(type="message", content=TEXT))

    assert retry == {"queued": True}
    assert list(gateway.queue) == [TEXT]

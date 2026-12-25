"""``scigent.session_host.SessionHost`` — Qt's composition root after the web platform's removal
(WEB_REMOVAL.md s2.1).

Pins the lifecycle (``start`` arms the session-lifetime rails and the wake hook, ``close`` reverses
it and is idempotent), the refusal types (``HostRefused`` / ``SessionNotOwned``) and the
``NullFramePublisher`` the headless smoke runs on. No Postgres: ``get_state_db`` is faked wherever
the host package reads it, and the gateway is a fake that carries only what these paths touch.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from typing import Any

import pytest

from scigent.config import ScigentConfig
from scigent.delegation import child_streams
from scigent.delegation.child_events import CHILD_FINISHED
from scigent.gateway.events import REVIEW_ESCALATED, WAKE_FINISHED

OWNED = "a1b2c3d4"
FOREIGN = "f00dfeed"
MISSING = "deadbeef"

_RAILS = {"CHILD_FINISHED": CHILD_FINISHED, "REVIEW_ESCALATED": REVIEW_ESCALATED, "WAKE_FINISHED": WAKE_FINISHED}


class _FakeStateDB:
    """Owner + row reads only; any other read is a test failure (AttributeError), on purpose."""

    _OWNERS = {OWNED: "local", FOREIGN: "someone-else@example.org"}

    def get_session_owner(self, session_id: str, default: str | None = None) -> str | None:
        return self._OWNERS.get(session_id, default)

    def get_session_users(self, session_ids: Any) -> dict[str, str]:
        return {sid: self._OWNERS[sid] for sid in session_ids if sid in self._OWNERS}

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        if session_id not in self._OWNERS:
            return None
        return {"id": session_id, "spawn_kind": None, "status": "active", "title": "t"}


class _FakeGateway:
    def __init__(self, state_db: _FakeStateDB) -> None:
        self._state_db = state_db
        self.wake_hooks: list[object | None] = []

    def set_wake_stream_hook(self, hook: object | None) -> None:
        self.wake_hooks.append(hook)

    def session_owner(self, session_id: str) -> str | None:
        return self._state_db.get_session_owner(session_id)


@pytest.fixture
def state_db(monkeypatch: pytest.MonkeyPatch) -> _FakeStateDB:
    import scigent.session_host.host  # noqa: F401 — load the package so every submodule can be patched
    import scigent.state.db as db_mod

    fake = _FakeStateDB()
    monkeypatch.setattr(db_mod, "get_state_db", lambda *_a, **_k: fake)
    for name, module in list(sys.modules.items()):
        if name.startswith("scigent.session_host") and hasattr(module, "get_state_db"):
            monkeypatch.setattr(module, "get_state_db", lambda *_a, **_k: fake)
    return fake


@pytest.fixture
def gateway(state_db: _FakeStateDB) -> _FakeGateway:
    return _FakeGateway(state_db)


@pytest.fixture
def host(gateway: _FakeGateway) -> Iterator[Any]:
    from scigent.session_host import NullFramePublisher, SessionHost

    yield SessionHost(gateway, ScigentConfig(), NullFramePublisher(), caller="local")  # type: ignore[arg-type]


def _async_subscriber_counts() -> dict[str, int]:
    return {name: len(topic._async_subs) for name, topic in _RAILS.items()}


async def test_start_arms_the_rails_and_close_reverses_them(host: Any, gateway: _FakeGateway) -> None:
    before = _async_subscriber_counts()

    await host.start()
    try:
        after_start = _async_subscriber_counts()
        # One async subscriber per rail: notify (CHILD_FINISHED, REVIEW_ESCALATED), drain (WAKE_FINISHED).
        assert {name: after_start[name] - before[name] for name in _RAILS} == dict.fromkeys(_RAILS, 1)
        # The wake-stream hook is installed on the gateway, and the child-stream factory registered.
        assert len(gateway.wake_hooks) == 1 and gateway.wake_hooks[0] is not None
        assert child_streams._factory is not None
        assert host.loop is not None
    finally:
        await host.close()

    assert _async_subscriber_counts() == before
    assert gateway.wake_hooks[-1] is None
    assert child_streams._factory is None

    # Idempotent: a second close neither raises nor unsubscribes anything else.
    hooks_seen = len(gateway.wake_hooks)
    await host.close()
    assert _async_subscriber_counts() == before
    assert all(hook is None for hook in gateway.wake_hooks[hooks_seen:])


async def test_post_event_with_an_unknown_type_is_refused_as_invalid(host: Any) -> None:
    from scigent.session_host import HostRefused
    from scigent.session_host.contract import EventRequest

    with pytest.raises(HostRefused) as exc_info:
        await host.post_event(OWNED, EventRequest(type="compact"))
    assert exc_info.value.code == "invalid"
    assert exc_info.value.message


@pytest.mark.parametrize("session_id", [FOREIGN, MISSING])
async def test_post_event_on_an_unowned_session_is_not_owned(host: Any, session_id: str) -> None:
    from scigent.session_host import HostRefused, SessionNotOwned
    from scigent.session_host.contract import EventRequest

    with pytest.raises(SessionNotOwned) as exc_info:
        await host.post_event(session_id, EventRequest(type="message", content="hi"))
    assert isinstance(exc_info.value, HostRefused)
    assert exc_info.value.code == "not_found"


@pytest.mark.parametrize("session_id", [FOREIGN, MISSING])
def test_sync_session_reads_refuse_an_unowned_session(host: Any, session_id: str) -> None:
    from scigent.session_host import SessionNotOwned

    with pytest.raises(SessionNotOwned):
        host.list_items(session_id)
    with pytest.raises(SessionNotOwned):
        host.runtime_controls_view(session_id)


def test_null_frame_publisher_delivers_nothing() -> None:
    from scigent.session_host import NullFramePublisher

    publisher = NullFramePublisher()
    assert publisher.publish("s1", "response.output_text.delta", {"delta": "x"}) == 0
    # The rest of the FramePublisher surface is inert.
    publisher.end_inflight("s1")
    publisher.checkpoint_inflight("s1", "resp_1")
    publisher.set_flush_hook("s1", None)
    publisher.set_flush_hook("s1", lambda: True, if_current=lambda: True)


# ---- runtime controls follow the provider contract (X1) ------------------------------------------


class _NoChoiceProvider:
    """A registered worker provider that offers no model choice (no ``list_models``)."""

    name = "no_choice"

    def list_models(self) -> tuple[str, ...]:
        return ()

    def list_efforts(self) -> tuple[str, ...]:
        return ()


_HOST_ROW = {"id": OWNED, "spawn_kind": None, "active_agent_id": "scigent_host"}


def test_runtime_controls_are_editable_on_the_default_provider_without_a_backend_check() -> None:
    from scigent.model.runtime_controls import ui_efforts, worker_models
    from scigent.session_host.host import _runtime_controls_view, _runtime_controls_visible

    config = ScigentConfig()
    assert _runtime_controls_visible(_HOST_ROW, config) is True
    assert _runtime_controls_visible({**_HOST_ROW, "spawn_kind": "delegate"}, config) is False
    assert _runtime_controls_visible({**_HOST_ROW, "active_agent_id": "analyst"}, config) is False
    view = _runtime_controls_view(_HOST_ROW, config)
    assert view.models == list(worker_models(config)) and view.models
    assert view.efforts == list(ui_efforts(config))
    assert view.effective.host_model in view.models


def test_a_provider_without_a_model_choice_hides_and_refuses_runtime_controls(
    host: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scigent.model.providers import registry
    from scigent.session_host import HostRefused
    from scigent.session_host.contract import RuntimeControlsPatch
    from scigent.session_host.host import _runtime_controls_visible

    patch = RuntimeControlsPatch(host_effort="low")
    registry.register_provider("no_choice", lambda _cfg: _NoChoiceProvider())
    try:
        config = ScigentConfig(worker_provider="no_choice")
        assert _runtime_controls_visible(_HOST_ROW, config) is False
        monkeypatch.setattr(host, "config", config)
        monkeypatch.setattr(host, "_owned_row", lambda _sid: dict(_HOST_ROW))
        with pytest.raises(HostRefused) as exc_info:
            host.update_runtime_controls(OWNED, patch)
        assert exc_info.value.code == "conflict"
    finally:
        registry.unregister_provider("no_choice")


def test_runtime_controls_patch_validates_models_against_the_worker_provider() -> None:
    from pydantic import ValidationError

    from scigent.model.runtime_controls import worker_models
    from scigent.session_host.contract import RuntimeControlsPatch

    served = worker_models()[0]
    assert RuntimeControlsPatch(host_model=served).host_model == served
    for removed in ("grok-4.6", "deepseek-v4-flash-0731"):
        with pytest.raises(ValidationError):
            RuntimeControlsPatch(host_model=removed)

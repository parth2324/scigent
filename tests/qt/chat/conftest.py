"""Chat-test fixtures: a shown ChatView bound to a FakeCore (offscreen; closed after each test)."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from PySide6.QtWidgets import QApplication

from scigent.platforms.qt.chat.view import ChatView
from scigent.platforms.qt.events import EventHub
from scigent.platforms.qt.fake_core import FakeCore


@pytest.fixture
def make_chat(hub: EventHub, qtbot) -> Iterator[Callable[..., ChatView]]:
    made: list[ChatView] = []

    def make(core: FakeCore, session_id: str | None = None, *, size: tuple[int, int] = (900, 760)) -> ChatView:
        view = ChatView(core, hub)
        view.transcript.lightbox_enabled = False
        view.resize(*size)
        view.show()
        qtbot.waitExposed(view)
        made.append(view)
        if session_id is not None:
            hub.set_active_session(session_id)
            qtbot.waitUntil(lambda: not view.transcript.loading, timeout=5000)
            QApplication.processEvents()
        return view

    yield make
    for view in made:
        view.close()
        view.deleteLater()
    QApplication.processEvents()

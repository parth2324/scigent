"""Workspace-panel fixtures: a thread-checked FakeCore and a panel factory bound to the active session."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from PySide6.QtWidgets import QWidget

from scigent.platforms.qt.contracts import FACADE_METHODS
from scigent.platforms.qt.events import EventHub
from scigent.platforms.qt.fake_core import FakeCore
from scigent.platforms.qt.workers import wait_for_pool
from scigent.platforms.qt.workspace._common import wait_for_workspace_pools


class ThreadCheckedCore:
    """Wraps a core: every facade call made on the GUI (main) thread is recorded as a violation."""

    def __init__(self, inner: FakeCore) -> None:
        self._inner = inner
        self.violations: list[str] = []
        self.calls: list[tuple[str, str]] = []  # (method, thread name)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if name not in FACADE_METHODS:
            return attr

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            thread = threading.current_thread()
            self.calls.append((name, thread.name))
            if thread is threading.main_thread():
                self.violations.append(name)
            return attr(*args, **kwargs)

        wrapper.__name__ = name
        return wrapper

    @property
    def inner(self) -> FakeCore:
        return self._inner


@pytest.fixture
def core(fake_core: FakeCore) -> Iterator[ThreadCheckedCore]:
    checked = ThreadCheckedCore(fake_core)
    yield checked
    wait_for_workspace_pools(5000)
    wait_for_pool(5000)
    assert checked.violations == [], f"facade called on the GUI thread: {checked.violations}"


@pytest.fixture
def make_panel(qtbot, core: ThreadCheckedCore, hub: EventHub) -> Callable[..., QWidget]:
    """``make_panel(cls, session="sess_lactate", size=(900, 600))`` → a shown panel bound to ``session``."""

    def make(cls: type[QWidget], session: str | None = "sess_lactate", size: tuple[int, int] = (900, 600)) -> QWidget:
        if session is not None:
            hub.set_active_session(session)
        panel = cls(core, hub)
        qtbot.addWidget(panel)
        panel.resize(*size)
        panel.show()
        return panel

    return make


@pytest.fixture(autouse=True)
def _release_pdf_documents() -> Iterator[None]:
    """The rendering layer caches open pdfium documents; close them once the pdf pool is idle."""
    yield
    from scigent.platforms.qt import rendering

    wait_for_workspace_pools(5000)
    rendering.clear_pdf_cache()

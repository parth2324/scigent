"""RealCore turns workspace file writes into coalesced ``workspaceChanged(files)`` posts, mid-turn."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("PySide6.QtWidgets", reason="Qt UI tests need PySide6 (the `qt` extra)")

from scigent.platforms.qt.core import real_core as rc  # noqa: E402
from scigent.platforms.qt.core.real_core import RealCore  # noqa: E402
from scigent.workspace import changes  # noqa: E402


class _Hub:
    def __init__(self) -> None:
        self.posts: list[tuple[str, tuple[Any, ...]]] = []
        self.lock = threading.Lock()

    def post(self, name: str, *args: Any) -> None:
        with self.lock:
            self.posts.append((name, args))

    def files(self) -> list[str]:
        with self.lock:
            return [a[0] for n, a in self.posts if n == "workspaceChanged" and a[1] == "files"]


def _settle(hub: _Hub, want: int) -> list[str]:
    deadline = time.monotonic() + 5
    while len(hub.files()) < want and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.1)  # nothing more arrives after the window
    return hub.files()


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.setattr(rc, "FILES_CHANGED_COALESCE_S", 0.05)
    real = RealCore()
    hub = _Hub()
    real._hub = hub  # type: ignore[assignment]
    for sid in ("a", "b"):
        (tmp_path / sid / "sub").mkdir(parents=True)
        real._roots[sid] = tmp_path / sid
    real._subscribe_workspace_changes()
    yield real, hub, tmp_path
    unsubscribe, real._files_unsubscribe = real._files_unsubscribe, None
    unsubscribe()


def test_a_burst_of_writes_posts_once_for_the_touched_session(core: Any) -> None:
    real, hub, root = core
    workers = [
        threading.Thread(target=changes.written, args=(str(root / "a" / "sub" / f"f{i}.py"),)) for i in range(5)
    ]
    for t in workers:
        t.start()
    for t in workers:
        t.join()
    changes.written(str(root / "elsewhere.py"))  # under no session's workspace
    assert _settle(hub, 1) == ["a"]


def test_an_external_op_refreshes_every_workspace_it_may_touch(core: Any) -> None:
    real, hub, root = core
    changes.external(str(root / "b" / "sub"))
    assert _settle(hub, 1) == ["b"]
    changes.external(str(root))  # an ancestor of both workspaces
    assert sorted(_settle(hub, 3)[1:]) == ["a", "b"]
    changes.external(None)  # unknown scope: anything may have changed
    assert sorted(_settle(hub, 5)[3:]) == ["a", "b"]


def test_nothing_is_posted_after_shutdown(core: Any) -> None:
    real, hub, root = core
    real._shut_down = True
    changes.written(str(root / "a" / "x.py"))
    assert _settle(hub, 0) == []

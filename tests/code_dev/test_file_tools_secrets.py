"""TL-1 on the code-dev file read doors: ``code_read`` / ``code_search`` / ``list_dir`` consult
:mod:`scigent.kernel.secret_paths` like the native ``Read`` (review finding #4).

Fakes only: the real in-process ``BufferStore`` and a recording backend. No model calls.
"""

from __future__ import annotations

import asyncio
from collections.abc import Hashable
from pathlib import Path
from typing import Any

import pytest

from scigent.code_dev import x4_adapters
from scigent.tools.code_dev import file_tools
from scigent.code_dev.authority import AccessView, Scope
from scigent.code_dev.buffer.store import BufferStore
from scigent.code_dev.buffer.types import FlushOutcome
from scigent.tools.code_dev.file_tools import SECRET_DENIED_CODE, code_read_async, code_search_async, list_dir_async
from scigent.code_dev.interfaces import BarrierOutcome, FlushTicket, Owner
from scigent.code_dev.workspace.active_dir import make_active_dir
from scigent.kernel.secret_paths import SECRET_DENIED

SID = "sess_secret1"
SENTINEL = "sk-SENTINEL-do-not-leak"


class _Backend:
    def __init__(self, view: AccessView) -> None:
        self.view = view
        self.registry = BufferStore()

    def access_view(self, session_id: str) -> AccessView | None:
        return self.view if session_id == SID else None

    def buffer(self) -> Any:
        return self.registry

    def owner(self, session_id: str) -> Owner:
        return Owner(SID, None, 1.0)

    def turn_id(self, session_id: str) -> Hashable | None:
        return "t1"

    async def await_flush(self, ticket: FlushTicket | None, *, timeout_s: float) -> BarrierOutcome:
        return BarrierOutcome(waited_ms=0, flushed=1)

    async def write_through(self, path: str, data: bytes) -> FlushOutcome:
        Path(path).write_bytes(data)
        return FlushOutcome(path, "ok", 0)


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    home = tmp_path / "scigent_home"
    (home / "quarantine").mkdir(parents=True)
    (home / ".env").write_text(f"KEY={SENTINEL}\n", encoding="utf-8")
    (home / "quarantine" / "report.txt").write_text(f"{SENTINEL}\n", encoding="utf-8")
    monkeypatch.setenv("SCIGENT_HOME", str(home))
    monkeypatch.setenv("SCIGENT_CLAUDE_CONFIG_DIR", str(tmp_path / "claude_cfg"))
    x4_adapters.reset()
    file_tools.reset()
    yield
    x4_adapters.reset()
    file_tools.reset()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / ".env").write_text(f"API_KEY={SENTINEL}\n", encoding="utf-8")
    (root / "pkg" / ".env.local").write_text(f"API_KEY={SENTINEL}\n", encoding="utf-8")
    (root / ".env.example").write_text("API_KEY=<your key>\n", encoding="utf-8")
    (root / "pkg" / "app.py").write_text("API_KEY = 'from env'\n", encoding="utf-8")
    return root


def _backend(scope_root: Path, cur: Path | None = None) -> _Backend:
    lg = make_active_dir(str(cur or scope_root)).logical
    return _Backend(AccessView(SID, lg, Scope.over(make_active_dir(str(scope_root)).logical)))


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def _assert_denied(out: Any, tool: str, shown: str) -> None:
    assert isinstance(out, dict), out
    assert out["ok"] is False and out["error"] == SECRET_DENIED_CODE
    assert out["hint"] == SECRET_DENIED.format(what=f"{tool} of '{shown}'")  # the native Read's text
    assert out["path"] == shown
    assert SENTINEL not in repr(out)


def test_code_read_refuses_env_in_active_dir(repo: Path) -> None:
    be = _backend(repo)
    _assert_denied(run(code_read_async(".env", session_id=SID, backend=be)), "code_read", ".env")
    _assert_denied(run(code_read_async("pkg/.env.local", session_id=SID, backend=be)), "code_read", "pkg/.env.local")


def test_code_read_refuses_install_secrets_even_with_reach(repo: Path, tmp_path: Path) -> None:
    be = _backend(tmp_path, repo)  # scope covers the whole tmp tree, so authority alone would allow
    home = tmp_path / "scigent_home"
    out = run(code_read_async(str(home / ".env"), session_id=SID, backend=be))
    assert out["error"] == SECRET_DENIED_CODE and SENTINEL not in repr(out)
    q = run(code_read_async(str(home / "quarantine" / "report.txt"), session_id=SID, backend=be))
    assert q["error"] == SECRET_DENIED_CODE


def test_code_read_refuses_before_asking_the_broker(repo: Path, tmp_path: Path) -> None:
    asked: list[Any] = []

    async def broker(req: x4_adapters.BrokerRequest) -> x4_adapters.BrokerAnswer:
        asked.append(req)
        return x4_adapters.BrokerAnswer(allowed=True)

    x4_adapters.install(broker=broker)
    out = run(code_read_async(str(tmp_path / "scigent_home" / ".env"), session_id=SID, backend=_backend(repo)))
    assert out["error"] == SECRET_DENIED_CODE and asked == []


def test_code_read_template_env_still_readable(repo: Path) -> None:
    out = run(code_read_async(".env.example", session_id=SID, backend=_backend(repo)))
    assert isinstance(out, str) and "<your key>" in out


def test_code_search_skips_secret_files_silently(repo: Path) -> None:
    be = _backend(repo)
    out = run(code_search_async("API_KEY", session_id=SID, backend=be))
    assert isinstance(out, str) and SENTINEL not in out
    assert "pkg/app.py:1:" in out and ".env.example:1:" in out
    assert ".env:" not in out.replace(".env.example", "") and ".env.local" not in out
    hidden = run(code_search_async(SENTINEL, session_id=SID, backend=be))
    assert isinstance(hidden, str) and hidden.startswith("# no matches")
    globbed = run(code_search_async("KEY", glob=".env*", session_id=SID, backend=be))
    assert SENTINEL not in globbed


def test_code_search_rooted_at_secret_refused(repo: Path, tmp_path: Path) -> None:
    be = _backend(tmp_path, repo)
    _assert_denied(run(code_search_async("KEY", root=".env", session_id=SID, backend=be)), "code_search", ".env")
    home = tmp_path / "scigent_home"
    out = run(code_search_async("x", root=str(home / "quarantine"), session_id=SID, backend=be))
    assert out["error"] == SECRET_DENIED_CODE
    # A root ABOVE the install secrets is searched, with the secrets skipped per file.
    above = run(code_search_async(SENTINEL, root=str(tmp_path), session_id=SID, backend=be))
    assert isinstance(above, str) and above.startswith("# no matches")


def test_list_dir_rooted_at_secret_dir_refused(repo: Path, tmp_path: Path) -> None:
    be = _backend(tmp_path, repo)
    out = run(list_dir_async(str(tmp_path / "scigent_home" / "quarantine"), session_id=SID, backend=be))
    assert out["error"] == SECRET_DENIED_CODE

"""WS1: the ``current_active_dir()`` ContextVar."""

from __future__ import annotations

import asyncio
import threading

import pytest

from scigent.code_dev.interfaces import ActiveDir
from scigent.code_dev.workspace.context import (
    NoActiveDirError,
    active_dir_or_none,
    bind_active_dir,
    current_active_dir,
    reset_active_dir,
    set_active_dir,
)

A1 = ActiveDir("/w/a", "/w/a", "/w/a")
A2 = ActiveDir("/w/b", "/w/b", "/w/b")


def test_unbound_raises_lookup_error() -> None:
    assert active_dir_or_none() is None
    with pytest.raises(NoActiveDirError):
        current_active_dir()
    assert issubclass(NoActiveDirError, LookupError)


def test_bind_nests_and_restores() -> None:
    with bind_active_dir(A1) as bound:
        assert bound is A1 and current_active_dir() is A1
        with bind_active_dir(A2):
            assert current_active_dir() is A2
        assert current_active_dir() is A1
        with bind_active_dir(None):
            assert active_dir_or_none() is None
    assert active_dir_or_none() is None


def test_bind_restores_on_error() -> None:
    with pytest.raises(RuntimeError), bind_active_dir(A1):
        raise RuntimeError("boom")
    assert active_dir_or_none() is None


def test_set_and_reset_tokens() -> None:
    token = set_active_dir(A1)
    try:
        assert current_active_dir() is A1
    finally:
        reset_active_dir(token)
    assert active_dir_or_none() is None


def test_set_rejects_wrong_type() -> None:
    with pytest.raises(TypeError):
        set_active_dir("/w/a")  # type: ignore[arg-type]


async def test_tasks_inherit_and_stay_isolated() -> None:
    async def tool_call(ad: ActiveDir) -> ActiveDir:
        with bind_active_dir(ad):
            await asyncio.sleep(0)
            inner = asyncio.create_task(asyncio.sleep(0, result=None))
            await inner
            seen = await asyncio.create_task(_read())
            assert seen is ad
            return current_active_dir()

    async def _read() -> ActiveDir:
        await asyncio.sleep(0)
        return current_active_dir()

    got = await asyncio.gather(tool_call(A1), tool_call(A2), tool_call(A1))
    assert got == [A1, A2, A1]
    assert active_dir_or_none() is None


def test_threads_do_not_leak() -> None:
    seen: list[ActiveDir | None] = []
    with bind_active_dir(A1):
        t = threading.Thread(target=lambda: seen.append(active_dir_or_none()))
        t.start()
        t.join()
    assert seen == [None]

"""EventHub delivery guarantees and the run_async worker helper."""

from __future__ import annotations

import threading

import pytest
from PySide6.QtCore import QObject, QThread
from PySide6.QtWidgets import QApplication

from scigent.platforms.qt.contracts import CoreStatus
from scigent.platforms.qt.events import POSTABLE_SIGNALS, SIGNAL_SPECS, EventHub
from scigent.platforms.qt.workers import run_async


def test_every_documented_signal_exists(hub) -> None:
    for name in SIGNAL_SPECS:
        assert hasattr(hub, name), name
    assert "activeSessionChanged" not in POSTABLE_SIGNALS
    with pytest.raises(ValueError):
        hub.post("activeSessionChanged", "x")
    with pytest.raises(ValueError):
        hub.post("noSuchSignal")


def test_post_from_threads_is_queued_onto_gui_thread_in_order(hub, recorder, qtbot) -> None:
    threads_seen: list[bool] = []
    hub.workspaceChanged.connect(lambda *_: threads_seen.append(QThread.currentThread() is hub.thread()))

    def worker() -> None:
        for i in range(50):
            hub.post("workspaceChanged", "s", f"files{i}")

    t = threading.Thread(target=worker)
    t.start()
    t.join()
    assert recorder.events == []  # nothing delivered synchronously
    qtbot.waitUntil(lambda: len(recorder.events) == 50, timeout=3000)
    assert [a[1] for _, a in recorder.events] == [f"files{i}" for i in range(50)]
    assert all(threads_seen)


def test_deltas_coalesce_but_never_overtake_other_events(hub, recorder, qtbot) -> None:
    def worker() -> None:
        for ch in "abc":
            hub.post_delta("s", "m1", "text", ch)
        hub.post("transcriptItemUpdated", "s", "FINAL-1")
        for ch in "de":
            hub.post("transcriptDelta", "s", "m1", "text", ch)  # post() routes deltas too
        hub.post_delta("s", "m2", "thinking", "z")
        hub.post("coreStatusChanged", CoreStatus("ready"))

    t = threading.Thread(target=worker)
    t.start()
    t.join()
    qtbot.waitUntil(lambda: any(n == "coreStatusChanged" for n, _ in recorder.events), timeout=3000)
    assert recorder.events == [
        ("transcriptDelta", ("s", "m1", "text", "abc")),
        ("transcriptItemUpdated", ("s", "FINAL-1")),
        ("transcriptDelta", ("s", "m1", "text", "de")),
        ("transcriptDelta", ("s", "m2", "thinking", "z")),
        ("coreStatusChanged", (CoreStatus("ready"),)),
    ]


def test_ui_intents_are_synchronous_and_deduplicated(hub, recorder) -> None:
    hub.set_active_session("s1")
    hub.set_active_session("s1")
    hub.set_active_session(None)
    hub.request_open_file("s1", "a.py")
    hub.request_open_child("c1")
    assert recorder.events == [
        ("activeSessionChanged", ("s1",)),
        ("activeSessionChanged", ("",)),
        ("openFileRequested", ("s1", "a.py")),
        ("openChildRequested", ("c1",)),
    ]
    assert hub.active_session_id == ""


def test_run_async_delivers_result_and_error_on_gui_thread(qapp, qtbot) -> None:
    gui = QThread.currentThread()
    out: list[object] = []

    def work(x: int) -> tuple[int, bool]:
        return x * 2, QThread.currentThread() is gui

    run_async(work, 21, on_result=lambda r: out.append((r, QThread.currentThread() is gui)))
    qtbot.waitUntil(lambda: bool(out), timeout=3000)
    assert out == [((42, False), True)]

    errors: list[BaseException] = []
    run_async(lambda: 1 / 0, on_error=errors.append)
    qtbot.waitUntil(lambda: bool(errors), timeout=3000)
    assert isinstance(errors[0], ZeroDivisionError)


def test_run_async_drops_callbacks_for_destroyed_context(qapp, qtbot) -> None:
    gate = threading.Event()
    out: list[object] = []
    ctx = QObject()
    run_async(lambda: gate.wait(2) or "done", on_result=out.append, context=ctx)
    ctx.deleteLater()
    QApplication.processEvents()
    qtbot.wait(20)
    gate.set()
    qtbot.wait(200)
    assert out == []


def test_hub_thread_affinity(hub) -> None:
    assert isinstance(hub, EventHub) and hub.thread() is QApplication.instance().thread()


def test_run_async_does_not_accumulate_destroyed_connections(qtbot) -> None:
    """A long-lived context (a panel, the transcript) must not collect one connection per call."""
    ctx = QObject()
    before = ctx.receivers("2destroyed(QObject*)")
    results: list[int] = []
    for i in range(50):
        run_async(lambda i=i: i, on_result=results.append, context=ctx)
    qtbot.waitUntil(lambda: len(results) == 50, timeout=5000)
    assert ctx.receivers("2destroyed(QObject*)") == before


def test_run_async_drops_results_for_a_destroyed_context(qtbot) -> None:
    import shiboken6

    ctx = QObject()
    gate = threading.Event()
    results: list[int] = []
    run_async(lambda: gate.wait(5) and 1, on_result=results.append, context=ctx)
    shiboken6.delete(ctx)
    gate.set()
    qtbot.wait(300)
    assert results == []

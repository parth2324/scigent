"""2,000-item transcript: load time, documents built, memory, scroll-to-top and streaming cost.

Budgets are deliberately generous (CI machines vary; this host is Windows-on-ARM under load); the
measured numbers are printed and written to ``$SCIGENT_QT_SHOTS/transcript_perf.json`` so
regressions are visible even when the budget still passes.
"""

from __future__ import annotations

import json
import os
import sys
import time

from PySide6.QtWidgets import QApplication

from scigent.platforms.qt.chat.transcript import TranscriptView
from scigent.platforms.qt.contracts import (
    AssistantText,
    ImageItem,
    SystemNotice,
    Thinking,
    ToolCall,
    ToolResult,
    TranscriptItem,
    UserText,
)
from scigent.platforms.qt.fake_core import REPLY_MARKDOWN

N_ITEMS = 2000
SID = "sess_perf"


def _rss_bytes() -> int:
    try:
        import psutil  # type: ignore[import-not-found]

        return int(psutil.Process().memory_info().rss)
    except ImportError:  # pragma: no cover - fallback without psutil
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class PMC(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            pmc = PMC()
            pmc.cb = ctypes.sizeof(PMC)
            ctypes.windll.psapi.GetProcessMemoryInfo(
                ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb
            )
            return int(pmc.WorkingSetSize)
        import resource

        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024)


def make_items(n: int = N_ITEMS) -> list[TranscriptItem]:
    items: list[TranscriptItem] = []
    turn = 0
    while len(items) < n:
        turn += 1
        resp = f"resp_{turn}"
        mk = {"session_id": SID, "response_id": resp, "created_at": float(turn)}
        items.append(UserText(id=f"u{turn}", text=f"Question {turn}: compare condition {turn % 7} with control.", **mk))
        items.append(Thinking(id=f"t{turn}", text="Weighing the evidence. " * 12, duration_s=2.5, **mk))
        items.append(
            ToolCall(
                id=f"c{turn}",
                call_id=f"k{turn}",
                name="run_python",
                arguments='{"path": "a.py"}',
                status="completed",
                title="Running a.py",
                **mk,
            )
        )
        items.append(ToolResult(id=f"r{turn}", call_id=f"k{turn}", output="row,value\n" + "x,1\n" * 30, **mk))
        text = (
            REPLY_MARKDOWN.replace("![Growth curves](figures/growth_curve.png)", "")
            if turn % 3 == 0
            else (
                f"Short answer for turn {turn}: the effect is **{turn % 5}.{turn % 9}×** with `p < 0.05`.\n\n"
                "- point one\n- point two\n"
            )
        )
        items.append(AssistantText(id=f"a{turn}", text=text, **mk))
        if turn % 10 == 0:
            items.append(SystemNotice(id=f"n{turn}", text="Context compressed.", kind="compressed", **mk))
        if turn % 25 == 0:
            items.append(ImageItem(id=f"i{turn}", path="figures/missing.png", caption=f"Figure {turn}", **mk))
    return items[:n]


def _settle(view: TranscriptView, rounds: int = 6) -> None:
    for _ in range(rounds):
        QApplication.processEvents()


def test_two_thousand_item_transcript_performance(fake_core, hub, qtbot, shot) -> None:
    items = make_items()
    assert len(items) == N_ITEMS
    view = TranscriptView(fake_core, hub)
    view.resize(900, 800)
    view.show()
    qtbot.waitExposed(view)
    _settle(view)
    rss0 = _rss_bytes()

    t0 = time.perf_counter()
    view.set_items_for_test(items, session_id=SID)
    _settle(view)
    t_load = time.perf_counter() - t0
    rows = view.model_.rowCount()
    builds_after_load = view.renderer.builds
    sb = view.verticalScrollBar()
    assert sb.value() == sb.maximum() and sb.maximum() > 100_000
    rss_load = _rss_bytes()
    shot(view, "chat_perf_2000_bottom")

    # jump to the very top (forces exact layout of the first screen only)
    t0 = time.perf_counter()
    view._set_stick(False)  # noqa: SLF001 - emulate the user leaving the bottom
    sb.setValue(0)
    _settle(view)
    t_top = time.perf_counter() - t0

    # scroll through 40 viewport-heights from the top
    t0 = time.perf_counter()
    for _ in range(40):
        sb.setValue(sb.value() + view.viewport().height())
        _settle(view, 2)
    t_scroll = (time.perf_counter() - t0) / 40

    # stream a reply onto the end of the 2,000-row transcript
    view.scroll_to_latest()
    hub.post("transcriptItemAppended", SID, AssistantText(id="live", session_id=SID, streaming=True))
    _settle(view)
    words = (REPLY_MARKDOWN * 2).split(" ")
    t0 = time.perf_counter()
    n_deltas = 0
    for i in range(0, len(words), 3):
        hub.post_delta(SID, "live", "text", " ".join(words[i : i + 3]) + " ")
        n_deltas += 1
        _settle(view, 2)
    t_delta = (time.perf_counter() - t0) / n_deltas
    assert view.model_.row_for_id("live").item.text.startswith("Here is what")
    assert sb.value() == sb.maximum(), "streaming at the bottom must keep the view pinned"
    rss_end = _rss_bytes()
    shot(view, "chat_perf_2000_streamed")

    metrics = {
        "rows": rows,
        "load_s": round(t_load, 3),
        "docs_built_on_load": builds_after_load,
        "scroll_to_top_s": round(t_top, 3),
        "scroll_page_avg_ms": round(t_scroll * 1000, 1),
        "stream_delta_avg_ms": round(t_delta * 1000, 1),
        "deltas": n_deltas,
        "docs_cached_end": view.renderer.cached_documents,
        "rss_load_delta_mb": round((rss_load - rss0) / 2**20, 1),
        "rss_end_delta_mb": round((rss_end - rss0) / 2**20, 1),
        "estimates": view.delegate_.estimates,
        "corrections": view.delegate_.corrections,
    }
    print("transcript perf:", json.dumps(metrics))
    shots = os.environ.get("SCIGENT_QT_SHOTS")
    if shots:
        os.makedirs(shots, exist_ok=True)
        with open(os.path.join(shots, "transcript_perf.json"), "w", encoding="utf-8") as fh:
            json.dump(metrics, fh, indent=2)

    assert rows == N_ITEMS - sum(isinstance(i, ToolResult) for i in items)  # results fold into their calls
    assert t_load < 3.0, metrics
    assert builds_after_load < 120, metrics  # virtualised: only the visible/primed rows build documents
    assert t_top < 2.0, metrics
    assert t_scroll < 0.5, metrics
    assert t_delta < 0.25, metrics
    assert view.renderer.cached_documents <= 300, metrics  # bounded LRU
    assert (rss_end - rss0) < 250 * 2**20, metrics
    view.close()

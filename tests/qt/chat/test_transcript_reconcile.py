"""Turn-end reconcile (``transcriptReset``) and mid-turn (re)loads: no flash, no lost text, no scroll jump."""

from __future__ import annotations

from typing import Any

from PySide6.QtWidgets import QApplication

from scigent.platforms.qt import contracts as c
from scigent.platforms.qt.chat.model import TranscriptModel
from scigent.platforms.qt.chat.transcript import TranscriptView

S = "sess_r"


def _u(i: int, **kw: Any) -> c.UserText:
    return c.UserText(id=f"msg_{i}", session_id=S, text=f"question {i}", **kw)


def _a(i: int, **kw: Any) -> c.AssistantText:
    return c.AssistantText(id=f"msg_{i}", session_id=S, text=kw.pop("text", f"answer {i}"), **kw)


# ------------------------------------------------------------------------------------- model
def test_reconcile_swaps_live_rows_for_persisted_twins_and_keeps_older_rows(qapp) -> None:
    m = TranscriptModel()
    older = [_u(1), _a(2)]
    page = [_u(3), _a(4)]
    live_text = c.AssistantText(id="live_resp9_t1", session_id=S, response_id="resp9", text="Hello there.")
    live_call = c.ToolCall(
        id="live_call_c1", session_id=S, response_id="resp9", call_id="c1", name="fit", status="completed"
    )
    m.reset([*older, page[0], live_call, live_text])
    m.set_expanded("live_call_c1", True)
    kept_rows = {r.key: r for r in m.rows()}

    persisted_call = c.ToolCall(
        id="msg_5_call_0", session_id=S, response_id="turn_2", call_id="c1", name="fit", status="completed"
    )
    new_page = [*page, persisted_call, _a(6, text="Hello there.")]
    overlapped, key_map = m.reconcile(new_page)

    assert overlapped
    assert [r.key for r in m.rows()] == ["msg_1", "msg_2", "msg_3", "msg_4", "msg_5_call_0", "msg_6"]
    assert m.row_for_id("msg_1") is kept_rows["msg_1"]  # unchanged rows keep their Row (layout cache hits)
    assert m.row_for_id("msg_1").rev == kept_rows["msg_1"].rev
    assert m.row_for_id("msg_5_call_0").expanded  # the live call's expanded state moved to its twin
    assert set(key_map) == {"live_call_c1", "live_resp9_t1"}
    assert all(m.contains(v) for v in key_map.values())


def test_reconcile_keeps_the_live_rows_of_a_response_still_streaming(qapp) -> None:
    m = TranscriptModel()
    closed = c.AssistantText(id="live_r2_t1", session_id=S, response_id="r2", text="part one")
    open_call = c.ToolCall(
        id="live_call_k", session_id=S, response_id="r2", call_id="k", name="x", status="in_progress"
    )
    old_turn = c.AssistantText(id="live_r1_t1", session_id=S, response_id="r1", text="done")
    m.reset([_u(1), old_turn, _u(3), closed, open_call])
    overlapped, _ = m.reconcile([_u(1), _a(2, text="done"), _u(3)])
    assert overlapped
    assert [r.key for r in m.rows()] == ["msg_1", "msg_2", "msg_3", "live_r2_t1", "live_call_k"]


def test_reconcile_reports_a_gap_when_the_page_shares_nothing(qapp) -> None:
    m = TranscriptModel()
    m.reset([_u(1), _a(2)])
    overlapped, _ = m.reconcile([_u(90), _a(91)])
    assert not overlapped
    assert [r.key for r in m.rows()] == ["msg_1", "msg_2"]  # untouched: the caller reloads


# ------------------------------------------------------------------------------------- view
class _PagedCore:
    """A tiny CoreFacade double: pages of a growing list (``before`` cursor = item id)."""

    def __init__(self, items: list[c.TranscriptItem]) -> None:
        self.items = items
        self.calls = 0

    def load_transcript(self, session_id: str, *, before: str | None = None, limit: int = 50) -> c.TranscriptPage:
        self.calls += 1
        end = len(self.items)
        if before is not None:
            end = next(i for i, it in enumerate(self.items) if it.id == before)
        start = max(0, end - limit)
        page = tuple(self.items[start:end])
        return c.TranscriptPage(session_id, page, start > 0, page[0].id if start > 0 and page else None)

    load_child_transcript = load_transcript

    def read_file(self, *_a: Any, **_k: Any) -> Any:  # images (unused)
        raise c.CoreError("no files")


def _view(qtbot, hub, core, *, page_size: int = 10) -> TranscriptView:
    view = TranscriptView(core, hub, page_size=page_size)  # type: ignore[arg-type]
    view.lightbox_enabled = False
    view.resize(700, 400)
    view.show()
    qtbot.waitExposed(view)
    qtbot.addWidget(view)
    return view


def test_turn_end_reset_merges_in_place_keeping_older_pages_and_scroll(qtbot, hub) -> None:
    items: list[c.TranscriptItem] = []
    for i in range(0, 40, 2):
        items += [_u(i), _a(i + 1, text=f"answer {i + 1}\n\nwith a second paragraph")]
    core = _PagedCore(items)
    view = _view(qtbot, hub, core)
    view.set_session(S)
    qtbot.waitUntil(lambda: not view.loading and view.model_.rowCount() == 10, timeout=5000)
    assert view.load_older()
    qtbot.waitUntil(lambda: view.model_.rowCount() == 20, timeout=5000)
    # the user reads history: scrolled to the top, not stuck to the bottom
    sb = view.verticalScrollBar()
    view._on_scroll(0)  # noqa: SLF001 - as a user scroll would
    sb.setValue(sb.minimum() + 5)
    QApplication.processEvents()
    assert not view.stuck_to_bottom
    # a live turn streams in, then ends: the core persists it and posts transcriptReset
    hub.post(
        "transcriptItemAppended", S, c.AssistantText(id="live_rx_t1", session_id=S, response_id="rx", streaming=True)
    )
    hub.post_delta(S, "live_rx_t1", "text", "Brand new answer")
    qtbot.waitUntil(lambda: view.model_.contains("live_rx_t1"), timeout=3000)
    hub.post(
        "transcriptItemUpdated",
        S,
        c.AssistantText(id="live_rx_t1", session_id=S, response_id="rx", text="Brand new answer"),
    )
    core.items.append(_a(40, text="Brand new answer"))
    qtbot.waitUntil(lambda: not view._loading_older, timeout=5000)  # noqa: SLF001 - scrolling up may page
    QApplication.processEvents()
    n_before = view.model_.rowCount()
    assert n_before > 11  # older pages are loaded
    seen_counts: list[int] = []
    view.model_.modelReset.connect(lambda: seen_counts.append(view.model_.rowCount()))
    top_before = view.indexAt(view.viewport().rect().topLeft()).data()
    hub.post("transcriptReset", S)
    qtbot.waitUntil(lambda: view.model_.contains("msg_40") and not view.model_.contains("live_rx_t1"), timeout=5000)
    assert view.model_.rowCount() == n_before  # live row swapped 1:1; older pages kept (a reload: 10)
    assert 0 not in seen_counts  # never emptied: no flash
    assert not view.stuck_to_bottom  # not yanked to the bottom
    assert view.indexAt(view.viewport().rect().topLeft()).data() == top_before


def test_mid_turn_load_includes_live_text_and_later_deltas_apply_without_duplication(qtbot, hub) -> None:
    """The RealCore protocol: the page carries the open live item AND the core re-posts it on the hub
    (``WireTranslator.republish_live``), ordered with the deltas, so the view ends exact whichever of
    the page / the deltas arrives first."""
    live = c.AssistantText(id="live_r7_t1", session_id=S, response_id="r7", text="Hello wor", streaming=True)

    class RepostingCore(_PagedCore):
        def load_transcript(self, session_id, *, before=None, limit=50):
            page = super().load_transcript(session_id, before=before, limit=limit)
            if before is None:
                hub.post("transcriptItemUpdated", session_id, self.items[-1])  # the snapshot, on the hub
                hub.post_delta(session_id, "live_r7_t1", "text", "ld!")  # streamed after the snapshot
            return page

    core = RepostingCore([_u(1), live])
    view = _view(qtbot, hub, core)
    # a delta already contained in the snapshot, delivered around the load
    hub.post_delta(S, "live_r7_t1", "text", "wor")
    view.set_session(S)
    qtbot.waitUntil(lambda: not view.loading, timeout=5000)
    QApplication.processEvents()
    qtbot.waitUntil(lambda: view.model_.row_for_id("live_r7_t1") is not None, timeout=3000)
    qtbot.waitUntil(lambda: view.model_.row_for_id("live_r7_t1").item.text == "Hello world!", timeout=3000)
    hub.post_delta(S, "live_r7_t1", "text", " More.")
    qtbot.waitUntil(lambda: view.model_.row_for_id("live_r7_t1").item.text == "Hello world! More.", timeout=3000)


def test_fake_core_turn_end_reset_path(qtbot, hub, fake_core_factory, make_chat) -> None:
    """FakeCore(reset_on_turn_end=True) exercises the UI's reconcile path the way RealCore does."""
    core = fake_core_factory(start=False)
    core.reset_on_turn_end = True
    core.start(hub)
    view = make_chat(core, "sess_blank")
    resets: list[str] = []
    hub.transcriptReset.connect(resets.append)
    assert core.send_message("sess_blank", "hello there").accepted
    qtbot.waitUntil(lambda: resets == ["sess_blank"], timeout=10000)
    qtbot.waitUntil(lambda: not view.transcript.loading, timeout=5000)
    QApplication.processEvents()
    texts = [r.item for r in view.transcript.model_.rows() if isinstance(r.item, c.AssistantText)]
    assert texts and texts[-1].text and not texts[-1].streaming
    ids = [r.key for r in view.transcript.model_.rows()]
    assert len(ids) == len(set(ids))  # no duplicates after the merge

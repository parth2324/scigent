"""TranscriptModel: incremental append / update / delta, tool-result folding, paging prepend."""

from __future__ import annotations

from scigent.platforms.qt.chat.model import ROW_ROLE, TranscriptModel
from scigent.platforms.qt.contracts import AssistantText, Thinking, ToolCall, ToolResult, UserText


def _user(i: int, text: str = "hi") -> UserText:
    return UserText(id=f"m{i}", session_id="s", text=text)


def test_append_update_and_delta_touch_only_one_row(qapp) -> None:
    model = TranscriptModel()
    model.reset([_user(1), AssistantText(id="a1", session_id="s", text="", streaming=True)])
    changed: list[int] = []
    model.dataChanged.connect(lambda tl, br, *_: changed.extend(range(tl.row(), br.row() + 1)))
    rev0 = model.row_at(1).rev

    assert model.apply_delta("a1", "text", "Hello ")
    assert model.apply_delta("a1", "text", "world")
    assert model.row_at(1).item.text == "Hello world"
    assert model.row_at(1).rev == rev0 + 2
    assert set(changed) == {1}

    final = AssistantText(id="a1", session_id="s", text="Hello, world!", streaming=False)
    model.update(final)  # full replacement wins over accumulated deltas
    assert model.row_at(1).item == final
    assert not model.apply_delta("missing", "text", "x")


def test_thinking_delta_kind(qapp) -> None:
    model = TranscriptModel()
    model.reset([Thinking(id="t", session_id="s", streaming=True)])
    model.apply_delta("t", "thinking", "pondering")
    assert model.row_at(0).item.text == "pondering"


def test_tool_result_folds_into_call_live_and_on_reset(qapp) -> None:
    model = TranscriptModel()
    call = ToolCall(id="c", session_id="s", call_id="k1", name="read_file")
    model.append(call)
    model.append(ToolResult(id="r", session_id="s", call_id="k1", output="data"))
    assert model.rowCount() == 1
    assert model.row_at(0).result is not None and model.row_at(0).result.output == "data"
    # an update addressed to the folded result id lands on the call row
    model.update(ToolResult(id="r", session_id="s", call_id="k1", output="data v2"))
    assert model.row_at(0).result.output == "data v2"
    assert model.index_of("r") == 0

    model.reset([call, ToolResult(id="r", session_id="s", call_id="k1", output="x")])
    assert model.rowCount() == 1


def test_prepend_dedupes_and_adopts_orphan_results(qapp) -> None:
    model = TranscriptModel()
    model.reset([ToolResult(id="r", session_id="s", call_id="k1", output="out"), _user(5)])
    assert model.rowCount() == 2  # orphan result shows on its own
    added = model.prepend([_user(1), ToolCall(id="c", session_id="s", call_id="k1", name="x"), _user(5)])
    assert added == 2  # m5 deduped
    assert [model.row_at(i).key for i in range(model.rowCount())] == ["m1", "c", "m5"]
    assert model.row_at(1).result is not None
    assert model.index_of("m5") == 2


def test_append_of_known_id_becomes_update_and_expand_toggle(qapp) -> None:
    model = TranscriptModel()
    model.append(_user(1, "a"))
    model.append(_user(1, "b"))
    assert model.rowCount() == 1 and model.row_at(0).item.text == "b"
    model.append(ToolCall(id="c", session_id="s", call_id="k", name="x"))
    assert model.toggle_expanded("c") is True
    assert model.index(1, 0).data(ROW_ROLE).expanded
    assert "Tool x" in model.index(1, 0).data()

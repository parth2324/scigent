"""``@ledger:<id>`` reference resolution (``scigent.kernel.ledger_refs``, SESSION_LEDGER.md section 6).

The resolver owns token finding, dedupe, the 5-ref cap, the per-ref budget split and the
not-found/unavailable placeholders; the rendering itself is the one renderer's
(``state.session_ledger.render_ledger``), stubbed here so these tests pin the resolver alone. One
test exercises the real renderer once it is implemented.
"""

from __future__ import annotations

from typing import Any

import pytest

from scigent.kernel import ledger_refs as R
from scigent.state import session_ledger as SL
from scigent.state.session_ledger import LedgerAnchor, LedgerNode, SessionLedgerView


def _node(node_id: str, *, parent: str | None = None, title: str = "t", detail: str = "", seq: int = 1) -> LedgerNode:
    return LedgerNode(
        node_id=node_id,
        parent_id=parent,
        kind="fact",
        title=title,
        detail=detail,
        source_kind="user",
        anchor=LedgerAnchor(session_id="S1", turn_id=1, message_id=10),
        created_at="2026-12-22T00:00:00Z",
        updated_at="2026-12-22T00:00:00Z",
        seq=seq,
    )


A, B, C = "0a1b2c3d4e", "1111111111", "2222222222"


class FakeDB:
    def __init__(self, view: SessionLedgerView | None = None, exc: BaseException | None = None) -> None:
        self.view = view
        self.exc = exc
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get_ledger_view(self, sid: str, **kw: Any) -> SessionLedgerView:
        self.calls.append((sid, kw))
        if self.exc is not None:
            raise self.exc
        assert self.view is not None
        return self.view


def _view() -> SessionLedgerView:
    nodes = (
        _node(A, title="goal", seq=1),
        _node(B, parent=A, title="child", detail="x" * 500, seq=2),
        _node(C, title="other", seq=3),
    )
    return SessionLedgerView(session_id="S1", revision=3, nodes=nodes, total=3, active_total=3)


@pytest.fixture
def fake_render(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Stub renderer: records its arguments and fills its whole budget."""
    calls: list[dict[str, Any]] = []

    def _render(
        view: SessionLedgerView, *, char_budget: int, root_node_id: str | None = None, with_detail: bool = False
    ) -> str:
        calls.append({"budget": char_budget, "root": root_node_id, "detail": with_detail})
        return (f"<ledger-ref node={root_node_id}>" + "y" * 10_000)[:char_budget]

    monkeypatch.setattr(R, "render_ledger", _render)
    return calls


def test_no_token_returns_none(fake_render: list[dict[str, Any]]) -> None:
    db = FakeDB(_view())
    assert R.render_ledger_refs(db, "S1", "plain text, ledger:0a1b2c3d4e without the at") is None  # type: ignore[arg-type]
    assert R.render_ledger_refs(db, "S1", "") is None  # type: ignore[arg-type]
    assert db.calls == [] and fake_render == []


def test_find_refs_dedupes_caps_and_rejects_bad_ids() -> None:
    ids = [f"{i:010x}" for i in range(7)]
    text = " ".join(f"@ledger:{i}" for i in ids) + f" @ledger:{ids[0]}"
    assert R.find_ledger_refs(text) == ids[:5]
    assert R.find_ledger_refs(f"@ledger:{A}, again @ledger:{A}.") == [A]
    # too long / uppercase / too short are not node ids
    assert R.find_ledger_refs("@ledger:0a1b2c3d4e5 @ledger:0A1B2C3D4E @ledger:0a1b") == []


def test_resolves_node_with_subtree_and_detail(fake_render: list[dict[str, Any]]) -> None:
    db = FakeDB(_view())
    out = R.render_ledger_refs(db, "S1", f"why did we pick @ledger:{A}?")  # type: ignore[arg-type]
    assert out is not None and out.startswith(f"<ledger-ref node={A}>")
    assert fake_render == [{"budget": R.DEFAULT_REF_CHAR_BUDGET, "root": A, "detail": True}]
    assert db.calls == [("S1", {"limit": SL.MAX_LEDGER_NODES_PER_SESSION})]


def test_unknown_id_and_unknown_session_render_not_found(fake_render: list[dict[str, Any]]) -> None:
    out = R.render_ledger_refs(FakeDB(_view()), "S1", f"@ledger:{A} and @ledger:ffffffffff")  # type: ignore[arg-type]
    assert out is not None
    first, second = out.split("\n")
    assert first.startswith(f"<ledger-ref node={A}>")
    assert second == "[ledger node ffffffffff not found]"

    out = R.render_ledger_refs(FakeDB(exc=KeyError("S9")), "S9", f"@ledger:{A}")  # type: ignore[arg-type]
    assert out == f"[ledger node {A} not found]"


def test_read_failure_never_raises(fake_render: list[dict[str, Any]]) -> None:
    out = R.render_ledger_refs(FakeDB(exc=RuntimeError("db down")), "S1", f"@ledger:{A}")  # type: ignore[arg-type]
    assert out == f"[ledger node {A} unavailable]"


@pytest.mark.parametrize("budget", [4000, 1000, 120, 7])
def test_budget_is_split_and_never_exceeded(fake_render: list[dict[str, Any]], budget: int) -> None:
    out = R.render_ledger_refs(FakeDB(_view()), "S1", f"@ledger:{A} @ledger:{B} @ledger:{C}", char_budget=budget)  # type: ignore[arg-type]
    assert out is not None and len(out) <= budget
    per_ref = (budget - 2) // 3
    assert [c["budget"] for c in fake_render] == [per_ref] * 3
    assert [c["root"] for c in fake_render] == [A, B, C]


def test_budget_is_clamped_to_the_render_ceiling(fake_render: list[dict[str, Any]]) -> None:
    out = R.render_ledger_refs(FakeDB(_view()), "S1", f"@ledger:{A}", char_budget=50_000)  # type: ignore[arg-type]
    assert out is not None and len(out) == SL.MAX_LEDGER_RENDER_CHARS
    assert fake_render[0]["budget"] == SL.MAX_LEDGER_RENDER_CHARS


def test_with_the_real_renderer() -> None:
    view = _view()
    try:
        SL.render_ledger(view, char_budget=100)
    except NotImplementedError:
        pytest.skip("render_ledger not implemented yet (schema-tool workstream)")
    out = R.render_ledger_refs(FakeDB(view), "S1", f"look at @ledger:{A}", char_budget=600)  # type: ignore[arg-type]
    assert out is not None and len(out) <= 600
    assert A in out and "goal" in out
    assert C not in out  # only the referenced subtree


def test_a_group_ref_lists_its_members_with_the_real_renderer() -> None:
    group_id, m1, m2 = "3333333333", "4444444444", "5555555555"
    nodes = (
        _node(A, title="goal", seq=1),
        _node(m1, parent=A, title="first folded step", seq=2).model_copy(update={"folded_into": group_id}),
        _node(m2, parent=A, title="second folded step", seq=3).model_copy(update={"folded_into": group_id}),
        _node(group_id, parent=A, title="2 tool steps", seq=4).model_copy(
            update={"kind": "group", "source_kind": "fold"}
        ),
    )
    view = SessionLedgerView(session_id="S1", revision=4, nodes=nodes, total=4, active_total=4)
    out = R.render_ledger_refs(FakeDB(view), "S1", f"@ledger:{group_id}", char_budget=2000)  # type: ignore[arg-type]
    assert out is not None and out.index("first folded step") < out.index("second folded step")
    top = R.render_ledger_refs(FakeDB(view), "S1", f"@ledger:{A}", char_budget=2000)  # type: ignore[arg-type]
    assert top is not None and "(+2 folded)" in top and "first folded step" not in top

"""Ledger v2 end to end into the Qt widgets (offscreen; mocked SDK only).

The same flow as ``tests/kernel/test_ledger_v2_e2e.py`` (fake SDK stream -> real router + claude_code
provider -> kernel seam -> sqlite ``StateDB`` -> contract checker), with the provider's live ``msg``
chunks fed through the real ``WireTranslator`` into a ``ChatView`` over the fake core, and the store's
ledger projected (``projections.ledger_from_view``) into the real ``LedgerPanel``: the closed unit is
one card, its verdict follows the async check, and clicking it opens the drill-in subgraph.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("claude_agent_sdk")

from PySide6.QtWidgets import QApplication  # noqa: E402
from support.ledger_v2_e2e import (  # noqa: E402
    CRIT_NEXT,
    UNIT_ONE,
    ScriptedClient,
    harness,
    make_tree,
    plain_turn,
    reply_turn,
    usage_sample,
    verdict_reply,
)

from scigent.kernel import contract_checker  # noqa: E402
from scigent.platforms.qt import contracts as c  # noqa: E402
from scigent.platforms.qt.chat.view import ChatView  # noqa: E402
from scigent.platforms.qt.core import projections, wire  # noqa: E402
from scigent.platforms.qt.workers import wait_for_pool  # noqa: E402
from scigent.platforms.qt.workspace.ledger import LedgerPanel  # noqa: E402
from scigent.platforms.qt.workspace.ledger_unit_view import LedgerUnitView  # noqa: E402

SID = "sess_blank"  # a seeded, empty fake-core session; the store session shares the id


class StoreCore:
    """The facade slice the ledger widgets read, projected live from the harness's ``StateDB``."""

    def __init__(self, db: Any) -> None:
        self.db = db

    def get_ledger(self, session_id: str) -> c.Ledger:
        return projections.ledger_from_view(session_id, self.db.get_ledger_view(session_id), forkable=False)

    def get_ledger_node(self, session_id: str, node_id: str) -> c.LedgerNode | None:
        return next((n for n in self.get_ledger(session_id).nodes if n.node_id == node_id), None)


def _live_texts(chat: ChatView) -> list[str]:
    return [r.item.text for r in chat.transcript.model_.rows() if isinstance(r.item, c.AssistantText)]


def test_streamed_msg_reaches_the_chat_and_the_unit_drives_the_ledger_widgets(
    qtbot, hub, fake_core_factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = fake_core_factory()
    chat = ChatView(core, hub)
    chat.transcript.lightbox_enabled = False
    qtbot.addWidget(chat)
    chat.resize(900, 700)
    chat.show()
    hub.set_active_session(SID)
    qtbot.waitUntil(lambda: not chat.transcript.loading, timeout=5000)
    translator = wire.WireTranslator(hub)
    seen: list[str] = []

    def to_chat(chunk: str) -> None:
        # the gateway's text-delta frame, as RealCore receives it
        translator.publish(SID, wire.EVT_TEXT_DELTA, {"delta": chunk})
        if threading.current_thread() is threading.main_thread():
            QApplication.processEvents()
            texts = _live_texts(chat)
            seen.append(texts[-1] if texts else "")

    with harness(make_tree(tmp_path), monkeypatch) as h:
        # Turn 1, live: the chat shows msg growing chunk by chunk, never the JSON around it.
        translator.publish(SID, wire.EVT_RESPONSE_CREATED, {"response": {"id": "r1"}})
        first = UNIT_ONE[0]
        resp, chunks = h.turn_once(SID, reply_turn(first, tool_id="t0"), on_chunk=to_chat)
        assert resp.text == first["msg"] and len(chunks) > 1
        qtbot.waitUntil(lambda: _live_texts(chat)[-1:] == [first["msg"]], timeout=3000)
        assert seen, "the provider streams on the caller's thread"
        assert all(first["msg"].startswith(s) for s in seen) and len(set(seen)) > 1
        assert not any("{" in t or '"kind"' in t for t in _live_texts(chat))
        translator.publish(SID, wire.EVT_RESPONSE_COMPLETED, {"response": {"id": "r1"}})

        for i, env in enumerate(UNIT_ONE[1:], start=1):
            h.turn_once(SID, reply_turn(env, tool_id=f"t{i}"))
        h.usage["sample"] = usage_sample(0.85)  # soft: the check will defer
        h.governor.evaluate()
        h.turn_once(SID, reply_turn(CRIT_NEXT, tool_id="t9"))
        unit_id = next(n.node_id for n in h.view(SID).nodes if n.kind == "unit")

        # The ledger panel: the closed unit is ONE top-level card; its contract subtree is folded in.
        store = StoreCore(h.db)
        panel = LedgerPanel(store, hub)  # type: ignore[arg-type]
        qtbot.addWidget(panel)
        panel.resize(760, 560)
        panel.show()
        qtbot.waitUntil(lambda: panel.ledger is not None and unit_id in panel.view.items_by_id, timeout=5000)
        ledger = panel.ledger
        assert ledger is not None
        old_contract = ledger.unit_contract(unit_id)
        assert old_contract is not None and old_contract.node_id not in panel.visible_node_ids()
        assert panel.view.items_by_id[unit_id].is_unit
        assert panel.nodes_by_id[unit_id].verdict == "pending"

        # Deferred check (soft), then usage drops and the contract role answers: the card turns unmet.
        h.clock.t += contract_checker.BATCH_WINDOW_S
        h.checker.process_due()
        assert not [s for s in ScriptedClient.seen if s["options"].output_format is None]
        ScriptedClient.scripts.append(verdict_reply())
        h.usage["sample"] = usage_sample(0.10)
        h.governor.evaluate()
        assert h.checker.process_due() == 1
        hub.post("workspaceChanged", SID, "ledger")
        qtbot.waitUntil(lambda: panel.nodes_by_id[unit_id].verdict == "unmet", timeout=5000)
        assert panel.ledger is not None and panel.ledger.unit_tally(unit_id)[:2] == (1, 1)

        # Clicking the unit opens the drill-in pane: the same graph widget, fed the unit's subgraph.
        window = panel.open_node_window(unit_id)
        assert window is not None
        (unit_view,) = window.findChildren(LedgerUnitView)
        qtbot.waitUntil(lambda: bool(unit_view.view.items_by_id), timeout=5000)
        shown = set(unit_view.view.items_by_id)
        assert old_contract.node_id in shown
        kinds = {panel.ledger.node(nid).kind for nid in shown if panel.ledger.node(nid) is not None}
        assert {"contract", "criteria", "criterion", "result"} <= kinds and "verdict" not in kinds
        window.close()  # deletes itself on close

        # A malformed structured output falls back to plain text in the chat; the ledger is untouched.
        revision = h.db.get_ledger_revision(SID)
        translator.publish(SID, wire.EVT_RESPONSE_CREATED, {"response": {"id": "r2"}})
        resp, _ = h.turn_once(SID, plain_turn("Plain answer.", structured="garbage"), on_chunk=to_chat)
        assert resp.reply_envelopes == []
        qtbot.waitUntil(lambda: _live_texts(chat)[-1:] == ["Plain answer."], timeout=3000)
        assert h.db.get_ledger_revision(SID) == revision
    wait_for_pool(5000)

"""``export_session_share_html`` end to end over a REAL (SQLite) StateDB: real message rows, real
ledger store, real store-made folds (``apply_ledger_folds(plan_ledger_folds)``), real
``share_transcript_page`` / ``get_ledger_view`` / ``ledger_share_snapshot`` / redaction / render.

Only ``freeze_share_pin`` is replaced: it takes a Postgres advisory lock (a Postgres-backed run is an
owed follow-up, WEB_REMOVAL.md s8). The stand-in labels the tree with the export's own
``label_members`` and pins a watermark, which is all the export reads from the pin.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
import sqlalchemy as sa
from state.ledger_support import add_message, add_session, make_sqlite_state_db

from scigent.config import ScigentConfig
from scigent.share.contract import SnapshotPin
from scigent.state.session_ledger import LedgerNodeCreate, plan_ledger_folds

SID = "a1b2c3d4-0000-4000-8000-000000000001"
EVIL = (
    '<script>alert(1)</script> "><img src=x onerror=alert(2)> </details></li></ul>'
    '<style>body{display:none}</style> <iframe src="https://evil.example"> <b>bold</b>'
)


@pytest.fixture
def exported(monkeypatch: pytest.MonkeyPatch) -> Any:
    from scigent.share import export as ex
    from scigent.telemetry import identity as idm

    monkeypatch.setattr(idm, "build_identity_denylist", lambda *a, **k: idm.SecretIdentity(entries=()))
    ex._IDENTITY_CACHE.clear()

    db = make_sqlite_state_db()
    add_session(db, SID, last_turn_id=40)

    def asst(turn: int, text: str) -> int:
        return add_message(db, SID, role="assistant", turn_id=turn, text=json.dumps([{"type": "text", "text": text}]))

    mids = [add_message(db, SID, role="user", turn_id=1, text="Q1 " + EVIL), asst(1, "A1 " + EVIL)]
    for t in range(2, 30):
        mids.append(add_message(db, SID, role="user", turn_id=t, text=f"user turn {t}"))
        mids.append(asst(t, f"assistant turn {t}"))
    watermark = mids[-1]
    add_message(db, SID, role="user", turn_id=31, text="POSTCUT_USER_MSG")
    late = asst(31, "POSTCUT_ASSISTANT_MSG")

    goal = db.add_ledger_node(
        SID,
        LedgerNodeCreate(
            kind="goal", title="Goal " + EVIL, source_kind="user", anchor_turn_id=1, anchor_message_id=mids[0]
        ),
    )
    # Ledger v2: tool nodes left the graph, so the store's real fold here is an ERA fold of older
    # asks (one root per turn); a tool node is written too and must not reach the export.
    for i in range(2, 30):
        db.add_ledger_node(
            SID,
            LedgerNodeCreate(
                kind="goal",
                title=f"ask step {i}",
                status="resolved",
                source_kind="turn",
                source_ref=f"turn:{i}",
                anchor_turn_id=i,
                anchor_message_id=mids[2 * (i - 1)],
            ),
        )
    db.add_ledger_node(
        SID,
        LedgerNodeCreate(
            kind="result",
            title="HIDDEN_TOOL_NODE",
            parent_id=goal.node_id,
            source_kind="tool",
            source_ref="tool:1",
            anchor_turn_id=1,
            anchor_message_id=mids[0],
        ),
    )
    db.add_ledger_node(
        SID,
        LedgerNodeCreate(
            kind="note", title="POSTCUT_LEDGER_NODE", source_kind="user", anchor_turn_id=31, anchor_message_id=late
        ),
    )
    assert db.apply_ledger_folds(SID, plan_ledger_folds)
    assert any(n.kind == "group" for n in db.get_ledger_view(SID).nodes)

    def fake_freeze(root: str, *, user_id_int: int, frozen_at: str, label_members: Any, **_kw: Any) -> SnapshotPin:
        with db._engine.begin() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    sa.text(
                        "SELECT id, parent_session_id, title, active_agent_id, started_at, "
                        "1 AS spawn_order, NULL AS spawn_message_id FROM sessions WHERE id=:r"
                    ),
                    {"r": root},
                ).mappings()
            ]
        members = label_members(rows, root_session_id=root)
        return SnapshotPin(
            root_session_id=root, members=tuple(members), message_watermark=watermark, frozen_at=frozen_at
        )

    monkeypatch.setattr(db, "freeze_share_pin", fake_freeze)
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)

    def run(when: datetime | None = now) -> Any:
        return ex.export_session_share_html(ScigentConfig(), db, SID, caller="local", now=when)

    return run


def test_real_store_export_is_escaped_complete_folded_and_cut(exported: Any) -> None:
    result = exported()
    html = result.html
    low = html.lower()
    # Hostile message TEXT and ledger titles never become markup.
    for needle in ("<script", "<img", "<iframe", "<style>body", "<b>bold"):
        assert needle not in low, needle
    assert "&lt;script&gt;" in html
    # Every turn up to the watermark is in the transcript; nothing after it, in either section.
    for t in range(2, 30):
        assert f"user turn {t}" in html and f"assistant turn {t}" in html
    assert "POSTCUT" not in html
    # The store's real fold renders as a closed <details>, before the newest unfolded steps.
    assert "<details><summary>" in html and "folded)" in html
    section = html[html.index('class="ledger"') : html.index('class="shell"')]
    assert section.index("<details>") < section.index("ask step 29")
    assert "HIDDEN_TOOL_NODE" not in html  # ledger_graph_visible: machine nodes stay out
    # The real session id does not travel; the file name is the pseudonymous handle.
    assert SID not in html
    assert result.filename.startswith("scigent-session-") and result.filename.endswith(".html")


def test_real_store_export_is_byte_deterministic(exported: Any) -> None:
    assert exported().html == exported().html

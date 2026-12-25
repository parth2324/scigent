"""Share exports carry each ledger unit's criteria with an "auto-checked" met / unmet / unknown mark.

Verdict nodes stay out of the graph (``ledger_graph_visible``); only the share projection
(``ledger_share_snapshot`` -> ``redact_ledger_snapshot`` -> ``render_share_html``) projects their
state onto the criteria, the closed unit and the open contract. Open units show their current
state: a criterion with no verdict yet reads "unknown, not checked yet". Redaction still runs over
every exported string.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from scigent.config import ScigentConfig
from scigent.share.contract import (
    RedactedLedger,
    RedactedLedgerNode,
    RedactionPolicy,
    RedactionReport,
    ShareBlock,
    ShareMember,
    SharePayload,
    SnapshotPin,
)
from scigent.share.render import render_share_html
from scigent.share.snapshot import redact_ledger_snapshot
from scigent.state.session_ledger import (
    LedgerAnchor,
    LedgerNode,
    SessionLedgerView,
    ledger_graph_visible,
    ledger_share_snapshot,
)
from scigent.telemetry.identity import SecretIdentity

ROOT = "a1b2c3d4"
OWNER_EMAIL = "alice@example.org"
WATERMARK = 50
SECRET = "sk-ant-api03-" + "B" * 60


def _node(node_id: str, *, seq: int, message_id: int | None = 10, **kw: Any) -> LedgerNode:
    return LedgerNode(
        node_id=node_id,
        parent_id=kw.pop("parent_id", None),
        folded_into=kw.pop("folded_into", None),
        title_pinned=False,
        kind=kw.pop("kind", "goal"),
        status=kw.pop("status", "active"),
        superseded_by=kw.pop("superseded_by", None),
        title=kw.pop("title", f"title {node_id}"),
        detail=kw.pop("detail", ""),
        source_kind=kw.pop("source_kind", "envelope"),
        source_ref=kw.pop("source_ref", None),
        anchor=LedgerAnchor(session_id=ROOT, turn_id=1, message_id=message_id),
        created_at="2026-12-24T10:00:00+00:00",
        updated_at="2026-12-24T10:00:00+00:00",
        seq=seq,
    )


def _verdict(node_id: str, criterion: str, word: str, *, seq: int, pass_: str = "llm", **kw: Any) -> LedgerNode:
    return _node(
        node_id,
        seq=seq,
        kind="verdict",
        parent_id=criterion,
        title=word,
        detail=kw.pop("detail", "reason"),
        source_kind="check",
        source_ref=f"verdict:{criterion}:{pass_}",
        **kw,
    )


# Closed unit U (contract C1): criteria v1 superseded by v2; v2 holds K1 (met after an earlier
# det unmet), K2 (unmet), K3 (no verdict). Open contract C2: K4 (met), K5 (no verdict yet).
C1, V1, V2, K0, K1, K2, K3, U = (
    "c100000001",
    "a100000001",
    "a100000002",
    "e100000000",
    "e100000001",
    "e100000002",
    "e100000003",
    "f100000001",
)
C2, V3, K4, K5 = "c200000001", "a200000001", "e200000004", "e200000005"


def _view(*, late_verdict: bool = False) -> SessionLedgerView:
    nodes = [
        _node(C1, seq=1, kind="contract", title="Fit the curve", folded_into=U, status="resolved"),
        _node(V1, seq=2, kind="criteria", parent_id=C1, status="superseded", title="Acceptance criteria (v1)"),
        _node(K0, seq=3, kind="criterion", parent_id=V1, status="superseded", title="OLD CRITERION"),
        _node(V2, seq=4, kind="criteria", parent_id=C1, title="Acceptance criteria (v2)"),
        _node(K1, seq=5, kind="criterion", parent_id=V2, title="Plot saved to fig.png"),
        _node(K2, seq=6, kind="criterion", parent_id=V2, title=f"R2 above 0.9 using key {SECRET}"),
        _node(K3, seq=7, kind="criterion", parent_id=V2, title="Residuals reported"),
        _node("b100000001", seq=8, kind="result", parent_id=C1, title="Done"),
        _node(U, seq=9, kind="unit", source_kind="fold", source_ref=f"unit:{C1}", title="Fit the curve"),
        _verdict("d100000001", K1, "unmet", seq=10, pass_="det"),
        _verdict("d100000002", K1, "met", seq=11),
        _verdict("d100000003", K2, "unmet", seq=12),
        _node(C2, seq=20, message_id=30, kind="contract", title="Write the report"),
        _node(V3, seq=21, message_id=30, kind="criteria", parent_id=C2, title="Acceptance criteria (v1)"),
        _node(K4, seq=22, message_id=30, kind="criterion", parent_id=V3, title="Report has a summary"),
        _node(K5, seq=23, message_id=30, kind="criterion", parent_id=V3, title="Report cites the figure"),
        _verdict("d200000004", K4, "met", seq=24, message_id=30),
    ]
    if late_verdict:
        # Past the export's watermark: the cut excludes it, so K5 stays unchecked in the export.
        nodes.append(_verdict("d200000005", K5, "unmet", seq=25, message_id=WATERMARK + 5))
    return SessionLedgerView(session_id=ROOT, revision=4, nodes=tuple(nodes), total=len(nodes), active_total=len(nodes))


def _by_id(snapshot: Any) -> dict[str, Any]:
    return {n.node_id: n for n in snapshot.nodes}


# --- the share projection ---------------------------------------------------------------------


def test_snapshot_projects_verdict_states_without_shipping_verdict_nodes() -> None:
    snap = ledger_share_snapshot(_view(late_verdict=True), message_watermark=WATERMARK)
    nodes = _by_id(snap)
    assert not any(n.kind == "verdict" for n in snap.nodes)
    assert nodes[K1].verdict == "met"  # newest verdict wins over the earlier det unmet
    assert nodes[K2].verdict == "unmet"
    assert nodes[K3].verdict == "pending"
    assert nodes[K4].verdict == "met"
    assert nodes[K5].verdict == "pending"  # its verdict is after the cut
    assert nodes[U].verdict == "unmet"  # the closed unit's aggregate
    assert nodes[C1].verdict is None  # folded into its unit: the unit carries the mark
    assert nodes[C2].verdict == "pending"  # the open unit's current state
    assert nodes[K0].verdict is None  # superseded criterion
    for plain in (V1, V2, V3, "b100000001"):
        assert nodes[plain].verdict is None


def test_snapshot_without_a_cut_sees_every_verdict() -> None:
    nodes = _by_id(ledger_share_snapshot(_view(late_verdict=True), message_watermark=None))
    assert nodes[K5].verdict == "unmet" and nodes[C2].verdict == "unmet"


def test_graph_view_still_hides_verdicts() -> None:
    view = _view()
    verdicts = [n for n in view.nodes if n.kind == "verdict"]
    assert verdicts and not any(ledger_graph_visible(n) for n in verdicts)


# --- redaction + render -----------------------------------------------------------------------


def _payload() -> SharePayload:
    return SharePayload(
        session_id="host",
        title="Curve fit",
        created_at="2026-12-24T10:00:00Z",
        author="alice",
        blocks=(ShareBlock(role="user", kind="text", text="fit it", source_index=0),),
        redaction=RedactionReport(),
    )


def _redacted() -> tuple[RedactedLedger, RedactionReport]:
    snap = ledger_share_snapshot(_view(), message_watermark=WATERMARK)
    return redact_ledger_snapshot(
        snap,
        RedactionPolicy(path_roots=("/home/alice",), owner_email=OWNER_EMAIL, owner_display_name="alice"),
        identity=SecretIdentity(entries=()),
        members=(ShareMember(session_id=ROOT, label="host"),),
        confirm_ids=lambda ids: set(ids) & {ROOT},
        aliases={},
    )


def test_redaction_carries_the_verdict_and_still_masks_criterion_text() -> None:
    ledger, report = _redacted()
    nodes = {n.node_id: n for n in ledger.nodes}
    assert nodes[K1].verdict == "met" and nodes[K2].verdict == "unmet" and nodes[U].verdict == "unmet"
    assert SECRET not in nodes[K2].title and report.secrets_masked >= 1


def test_redacted_node_rejects_a_verdict_outside_the_vocabulary() -> None:
    with pytest.raises(ValueError):
        RedactedLedgerNode(node_id="e000000001", kind="criterion", status="active", title="t", seq=1, verdict="yes")


def _section(html: str) -> str:
    return html[html.index('class="ledger"') : html.index('class="shell"')]


def _row(section: str, title: str) -> str:
    start = section.index(title)
    return section[start : section.index("\n", start)]


def test_export_marks_each_criterion_and_unit_as_auto_checked() -> None:
    ledger, _ = _redacted()
    html = render_share_html(_payload(), ledger=ledger)
    section = _section(html)
    assert SECRET not in html
    assert "come from an automatic check, not a person&#x27;s review" in section
    assert "auto-checked: met</span>" in _row(section, "Plot saved to fig.png")
    assert "auto-checked: unmet</span>" in _row(section, "R2 above 0.9")
    assert "auto-checked: unknown, not checked yet</span>" in _row(section, "Residuals reported")
    assert "verdict-unknown" in _row(section, "Report cites the figure")
    assert "auto-checked: met</span>" in _row(section, "Report has a summary")
    # Unit row (aggregate) before its contract row, which carries no second mark.
    unit_row, contract_row = (section[i : section.index("\n", i)] for i in _all(section, "Fit the curve"))
    assert "auto-checked: unmet" in unit_row and "auto-checked" not in contract_row
    assert "auto-checked: unknown, not checked yet" in _row(section, "Write the report")
    # A superseded criterion is omitted, mark and all; criteria versions get no mark.
    assert "OLD CRITERION" not in section
    assert "auto-checked" not in _row(section, "Acceptance criteria (v2)")
    assert section.count("auto-checked:") == 7  # 5 criteria + the unit + the open contract
    assert "<script" not in html.lower()


def _all(text: str, needle: str) -> list[int]:
    out, at = [], text.find(needle)
    while at != -1:
        out.append(at)
        at = text.find(needle, at + 1)
    return out


def test_a_ledger_without_units_has_no_marks_or_legend() -> None:
    ledger = RedactedLedger(
        revision=1,
        total=1,
        nodes=(RedactedLedgerNode(node_id="g000000001", kind="goal", status="active", title="goal", seq=1),),
    )
    section = _section(render_share_html(_payload(), ledger=ledger))
    assert "auto-checked" not in section


# --- the full export path ---------------------------------------------------------------------


class _ExportDB:
    """The StateDB surface the export reads, serving the unit ledger above."""

    def get_user_id(self, name: str) -> int | None:
        return 1 if name == OWNER_EMAIL else None

    def get_session_owner(self, session_id: str, default: str | None = None) -> str | None:
        return OWNER_EMAIL if session_id == ROOT else default

    def freeze_share_pin(self, root_session_id: str, *, frozen_at: str, **_kw: Any) -> SnapshotPin:
        return SnapshotPin(
            root_session_id=ROOT,
            members=(ShareMember(session_id=ROOT, label="host"),),
            message_watermark=WATERMARK,
            frozen_at=frozen_at,
        )

    def share_transcript_page(self, pin: SnapshotPin, label: str, **_kw: Any) -> tuple[list[dict[str, Any]], bool]:
        rows = [
            {"id": 10, "turn_id": 1, "role": "user", "content": "fit it"},
            {"id": 30, "turn_id": 2, "role": "assistant", "content": json.dumps([{"type": "text", "text": "ok"}])},
        ]
        return rows, False

    def get_ledger_view(self, session_id: str, *, limit: int = 1000) -> SessionLedgerView:
        return _view(late_verdict=True)

    def existing_session_ids(self, session_ids: Any) -> set[str]:
        return set(session_ids) & {ROOT}

    def fork_lineage_owners(self, session_id: str, *, max_depth: int | None = None) -> list[str]:
        return []


def test_full_export_shows_unit_verdicts(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.share import export as export_mod
    from scigent.telemetry import identity as identity_mod

    empty = lambda *_a, **_k: SecretIdentity(entries=())  # noqa: E731
    monkeypatch.setattr(identity_mod, "build_identity_denylist", empty)
    if hasattr(export_mod, "build_identity_denylist"):
        monkeypatch.setattr(export_mod, "build_identity_denylist", empty)
    result = export_mod.export_session_share_html(ScigentConfig(), _ExportDB(), ROOT, caller=OWNER_EMAIL)
    section = _section(result.html)
    assert SECRET not in result.html
    assert "auto-checked: unmet</span>" in _row(section, "R2 above 0.9")
    assert "auto-checked: unknown, not checked yet</span>" in _row(section, "Report cites the figure")
    assert "reason" not in section  # verdict reasons are not exported

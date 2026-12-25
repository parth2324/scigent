"""Share = a static HTML export of the session + its ledger (WEB_REMOVAL.md s2.3).

The renderer and the ledger redaction are exercised directly. ``export_session_share_html`` is driven
against a fake StateDB that implements EXACTLY the methods the contract lets the export call
(``get_user_id``, ``get_session_owner``, ``freeze_share_pin``, ``share_transcript_page``,
``get_ledger_view``, ``existing_session_ids``, ``fork_lineage_owners``), so a new read the export
grows fails here rather than silently widening its DB surface. The real ``ledger_share_snapshot``
cut and the real redaction passes run.
"""

from __future__ import annotations

import fnmatch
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
from scigent.share.render import SHARE_CSP, render_share_html
from scigent.state.session_ledger import SHARE_LEDGER_MAX_NODES, LedgerAnchor, LedgerNode, SessionLedgerView

ROOT = "a1b2c3d4"  # 8-hex: the session-id shape the pseudonym pass recognises
CHILD = "c0ffee12"
OWNER_EMAIL = "alice@example.org"
WATERMARK = 50


def _node(node_id: str, *, seq: int, message_id: int | None, **kw: Any) -> LedgerNode:
    return LedgerNode(
        node_id=node_id,
        parent_id=kw.pop("parent_id", None),
        folded_into=kw.pop("folded_into", None),
        title_pinned=kw.pop("title_pinned", False),
        kind=kw.pop("kind", "goal"),
        status=kw.pop("status", "active"),
        superseded_by=kw.pop("superseded_by", None),
        title=kw.pop("title", f"title {node_id}"),
        detail=kw.pop("detail", ""),
        source_kind=kw.pop("source_kind", "user"),
        source_ref=kw.pop("source_ref", None),
        anchor=LedgerAnchor(session_id=ROOT, turn_id=1, message_id=message_id),
        created_at="2026-12-22T10:00:00+00:00",
        updated_at="2026-12-22T10:00:00+00:00",
        seq=seq,
    )


def _ledger_view() -> SessionLedgerView:
    goal = _node("0000000001", seq=1, message_id=10, title=f"Ask about {CHILD}")
    result = _node(
        "0000000002",
        seq=2,
        message_id=20,
        parent_id="0000000001",
        kind="artifact",
        title="volcano.png",
        detail=f"/home/{OWNER_EMAIL}/ws/{ROOT}/volcano.png",
        source_kind="file",
        source_ref="file:volcano.png",
    )
    # A fold group with two members under the goal: the export must render it as a <details>.
    group = _node("0000000004", seq=4, message_id=20, parent_id="0000000001", kind="group", title="2 tool steps")
    step_one = _node(
        "0000000005",
        seq=5,
        message_id=20,
        parent_id="0000000001",
        folded_into="0000000004",
        kind="result",
        title="step one",
    )
    step_two = _node(
        "0000000006",
        seq=6,
        message_id=20,
        parent_id="0000000001",
        folded_into="0000000004",
        kind="result",
        title="step two",
    )
    # Anchored AFTER the export's watermark: must not be in the export.
    late = _node("0000000003", seq=3, message_id=WATERMARK + 10, title="written after the cut")
    nodes = (goal, result, late, group, step_one, step_two)
    return SessionLedgerView(session_id=ROOT, revision=7, nodes=nodes, total=len(nodes), active_total=len(nodes))


def _pin(frozen_at: str) -> SnapshotPin:
    return SnapshotPin(
        root_session_id=ROOT,
        members=(
            ShareMember(session_id=ROOT, label="host"),
            ShareMember(session_id=CHILD, label="specialist-1", parent_label="host"),
        ),
        message_watermark=WATERMARK,
        frozen_at=frozen_at,
    )


_ROWS: dict[str, list[dict[str, Any]]] = {
    "host": [
        {"id": 10, "turn_id": 1, "role": "user", "content": "Which dose?"},
        {"id": 20, "turn_id": 1, "role": "assistant", "content": json.dumps([{"type": "text", "text": "Dose 3."}])},
    ],
    "specialist-1": [],
}


class _ExportDB:
    """Exactly the StateDB surface WEB_REMOVAL.md s2.3 lets the export read — nothing else."""

    def __init__(self, *, owner: str | None = OWNER_EMAIL, freeze_error: Exception | None = None) -> None:
        self.owner = owner
        self.freeze_error = freeze_error
        self.ledger_limit: int | None = None
        self.frozen: list[str] = []

    def get_user_id(self, name: str) -> int | None:
        return 1 if name == OWNER_EMAIL else None

    def get_session_owner(self, session_id: str, default: str | None = None) -> str | None:
        return self.owner if session_id == ROOT else default

    def freeze_share_pin(
        self, root_session_id: str, *, user_id_int: int, frozen_at: str, label_members: Any, **_kw: Any
    ) -> SnapshotPin | None:
        if self.freeze_error is not None:
            raise self.freeze_error
        assert root_session_id == ROOT and user_id_int == 1
        self.frozen.append(frozen_at)
        return _pin(frozen_at)

    def share_transcript_page(self, pin: SnapshotPin, label: str, **_kw: Any) -> tuple[list[dict[str, Any]], bool]:
        assert pin.root_session_id == ROOT
        return list(_ROWS[label]), False

    def get_ledger_view(self, session_id: str, *, limit: int = 1000) -> SessionLedgerView:
        assert session_id == ROOT
        self.ledger_limit = limit
        return _ledger_view()

    def existing_session_ids(self, session_ids: Any) -> set[str]:
        return set(session_ids) & {ROOT, CHILD}

    def fork_lineage_owners(self, session_id: str, *, max_depth: int | None = None) -> list[str]:
        return []


@pytest.fixture
def export_mod(monkeypatch: pytest.MonkeyPatch) -> Any:
    """``scigent.share.export`` with the identity denylist stubbed (it reads env + DB secrets)."""
    from scigent.share import export as export_mod
    from scigent.telemetry import identity as identity_mod

    empty = lambda *_a, **_k: identity_mod.SecretIdentity(entries=())  # noqa: E731
    monkeypatch.setattr(identity_mod, "build_identity_denylist", empty)
    if hasattr(export_mod, "build_identity_denylist"):
        monkeypatch.setattr(export_mod, "build_identity_denylist", empty)
    return export_mod


def _export(export_mod: Any, db: _ExportDB, **kw: Any) -> Any:
    kw.setdefault("caller", OWNER_EMAIL)
    return export_mod.export_session_share_html(ScigentConfig(), db, ROOT, **kw)


# --- export_session_share_html ----------------------------------------------------------------


def test_export_renders_a_static_document_cut_at_its_own_watermark(export_mod: Any) -> None:
    db = _ExportDB()
    result = _export(export_mod, db)
    html = result.html
    assert isinstance(html, str) and db.frozen  # the export froze its own pin
    assert db.ledger_limit == SHARE_LEDGER_MAX_NODES
    # Static: the CSP meta, and no script anywhere.
    assert f'content="{SHARE_CSP}"' in html
    assert "<script" not in html.lower()
    section = html[html.index('class="ledger"') : html.index('class="shell"')]
    # The fold group is a collapsible <details>, its members inside it.
    assert "<details>" in section and "step one" in section and "step two" in section
    assert section.index("<details>") < section.index("step one")
    # Pseudonymised and linked to its rendered message.
    assert '<a href="#m10">Ask about specialist-1</a>' in section
    assert "volcano.png" in section
    # The owner's address and the delegate's real id never leave.
    assert OWNER_EMAIL not in html and CHILD not in html
    # The late node is past the export's watermark.
    assert "written after the cut" not in html
    assert 'id="m10"' in html and 'id="m20"' in html
    assert fnmatch.fnmatch(result.filename, "scigent-session-*.html")
    assert ROOT not in result.filename
    assert isinstance(result.report, RedactionReport)


def test_a_busy_freeze_is_share_export_busy(export_mod: Any) -> None:
    from scigent.state.db import ShareFreezeConflict

    db = _ExportDB(freeze_error=ShareFreezeConflict("append in flight"))
    with pytest.raises(export_mod.ShareExportBusy) as exc_info:
        _export(export_mod, db)
    assert isinstance(exc_info.value, export_mod.ShareExportError)
    assert exc_info.value.user_message


def test_an_unowned_session_is_share_export_not_found(export_mod: Any) -> None:
    db = _ExportDB(owner="someone-else@example.org")
    with pytest.raises(export_mod.ShareExportNotFound) as exc_info:
        _export(export_mod, db)
    assert exc_info.value.user_message
    assert db.frozen == []  # refused before anything was frozen or read


def test_a_missing_session_is_share_export_not_found(export_mod: Any) -> None:
    db = _ExportDB(owner=None)
    with pytest.raises(export_mod.ShareExportNotFound):
        _export(export_mod, db)
    assert db.frozen == []


# --- the renderer's ledger section ------------------------------------------------------------


def _rnode(node_id: str, seq: int, **kw: Any) -> RedactedLedgerNode:
    return RedactedLedgerNode(
        node_id=node_id,
        parent_id=kw.pop("parent_id", None),
        folded_into=kw.pop("folded_into", None),
        kind=kw.pop("kind", "goal"),
        status=kw.pop("status", "active"),
        superseded_by=kw.pop("superseded_by", None),
        title=kw.pop("title", f"t{node_id}"),
        detail=kw.pop("detail", ""),
        anchor_message_id=kw.pop("anchor_message_id", None),
        seq=seq,
    )


def _payload() -> SharePayload:
    return SharePayload(
        session_id="host",
        title="Dose response",
        created_at="2026-12-22T10:00:00Z",
        author="alice",
        blocks=(
            ShareBlock(role="user", kind="text", text="ask", source_index=0),
            ShareBlock(role="assistant", kind="text", text="answer", source_index=1),
        ),
        redaction=RedactionReport(),
    )


def _ledger() -> RedactedLedger:
    goal = _rnode("g000000001", 1, title="Find the dose <script>", anchor_message_id=11)
    group = _rnode("f000000001", 2, kind="group", parent_id="g000000001", title="3 tool steps: run_python ×3")
    m1 = _rnode("r000000001", 3, kind="result", parent_id="g000000001", folded_into="f000000001", title="step one")
    m2 = _rnode(
        "r000000002",
        4,
        kind="result",
        parent_id="g000000001",
        folded_into="f000000001",
        title="step two",
        anchor_message_id=999,  # not rendered: no link
    )
    under_m1 = _rnode("n000000001", 5, kind="note", parent_id="r000000001", title="note under step one")
    old = _rnode("d000000001", 6, kind="decision", status="superseded", title="REPLACED DECISION")
    done = _rnode("q000000001", 7, kind="question", status="resolved", title="Is it monotone?", anchor_message_id=12)
    art = _rnode("a000000001", 8, kind="artifact", title="volcano", detail="figs/volcano.png\nmore")
    return RedactedLedger(revision=3, total=8, nodes=(goal, group, m1, m2, under_m1, old, done, art))


def test_export_renders_a_static_folded_ledger_tree() -> None:
    html = render_share_html(_payload(), ledger=_ledger(), message_ids=(11, 12))
    assert f'content="{SHARE_CSP}"' in html
    assert "<script" not in html  # escaped titles, no script anywhere
    assert "&lt;script&gt;" in html
    ledger_at = html.index('class="ledger"')
    assert ledger_at < html.index('class="shell"') < html.index('class="foot"')
    section = html[ledger_at : html.index('class="shell"')]
    # A fold group is a closed <details>; its members in seq order, each with its own subtree.
    assert "<details><summary>" in section and "(3 folded)" in section
    assert section.index("step one") < section.index("note under step one") < section.index("step two")
    assert section.index("<details>") < section.index("step one")
    # Anchored nodes link to their rendered message; an unrendered anchor gets no link.
    assert '<a href="#m11">Find the dose &lt;script&gt;</a>' in section
    assert '<a href="#m12">Is it monotone?</a>' in section and "(resolved)" in section
    assert "#m999" not in html
    assert 'id="m11"' in html and 'id="m12"' in html
    # Superseded nodes are omitted; an artifact node carries its path as text.
    assert "REPLACED DECISION" not in section
    assert "figs/volcano.png" in section and "<iframe" not in html


def test_a_fold_group_renders_at_its_first_members_position() -> None:
    """The store mints a group AFTER its members (and the planner keeps the newest leaves unfolded),
    so by raw seq the group would follow newer siblings. The export, like the app, places it where
    its folded work began (``state.session_ledger.fold_display_order``)."""
    goal = _rnode("g000000001", 1, title="goal")
    m1 = _rnode("r000000001", 2, kind="result", parent_id="g000000001", folded_into="f000000001", title="OLD STEP A")
    m2 = _rnode("r000000002", 3, kind="result", parent_id="g000000001", folded_into="f000000001", title="OLD STEP B")
    newer = _rnode("r000000003", 4, kind="result", parent_id="g000000001", title="NEWER STEP")
    group = _rnode("f000000001", 5, kind="group", parent_id="g000000001", title="FOLD GROUP")
    ledger = RedactedLedger(revision=1, total=5, nodes=(goal, m1, m2, newer, group))
    html = render_share_html(_payload(), ledger=ledger)
    section = html[html.index('class="ledger"') : html.index('class="shell"')]
    assert section.index("FOLD GROUP") < section.index("OLD STEP A") < section.index("NEWER STEP")


def test_export_without_a_ledger_says_so() -> None:
    html = render_share_html(_payload(), ledger=None)
    assert "This export carries no ledger." in html
    # No message ids handed in: no message anchors are dropped into the transcript.
    assert 'class="msg-anchor"' not in html


def test_redact_ledger_snapshot_runs_the_transcript_passes() -> None:
    from scigent.share.snapshot import redact_ledger_snapshot
    from scigent.state.session_ledger import ledger_share_snapshot
    from scigent.telemetry.identity import SecretIdentity

    view = _ledger_view()
    secret = "sk-ant-api03-" + "A" * 60
    goal = view.nodes[0].model_copy(update={"title": f"key {secret} for {CHILD}"})
    view = view.model_copy(update={"nodes": (goal, *view.nodes[1:])})
    snapshot = ledger_share_snapshot(view, message_watermark=WATERMARK)
    # The identity pass runs first (email -> handle), so the root is spelled as it reads afterwards.
    policy = RedactionPolicy(path_roots=("/home/alice",), owner_email=OWNER_EMAIL, owner_display_name="alice")
    aliases: dict[str, str] = {}
    redacted, report = redact_ledger_snapshot(
        snapshot,
        policy,
        identity=SecretIdentity(entries=()),
        members=_pin("2026-12-22T10:00:00Z").members,
        confirm_ids=lambda ids: set(ids) & {ROOT, CHILD},
        aliases=aliases,
    )
    assert [n.node_id for n in redacted.nodes] == [n.node_id for n in snapshot.nodes]
    title = redacted.nodes[0].title
    assert secret not in title and CHILD not in title and "specialist-1" in title
    detail = redacted.nodes[1].detail
    assert detail == "[workspace]/ws/host/volcano.png"
    assert report.secrets_masked >= 1 and report.paths_rewritten >= 1
    assert redacted.revision == snapshot.revision and redacted.total == snapshot.total

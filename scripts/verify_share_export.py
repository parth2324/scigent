#!/usr/bin/env python
"""Verify a session + ledger share export is inert as delivered bytes (SOFT-3072).

The Qt desktop app's "Export Share…" action (Session menu, session list context menu, ledger
drawer "Export…") writes ONE static ``.html`` file chosen in a save dialog. Design §1.4.5 requires
that document to keep its boundary in the RECIPIENT's browser, opened from ``file://``: there are no
response headers there, so the only policy is the inline CSP ``<meta>``, and the bytes themselves
must carry no script, no external reference and no identity the redaction pipeline should have cut.

This builds ONE export through the real pure pipeline (``build_share_snapshot`` for each member,
``ledger_share_snapshot`` + ``redact_ledger_snapshot`` for the root's ledger, ``render_share_html``)
from hostile content — script in a ledger title, script in the transcript, absolute paths, an API
key, real session ids next to innocent 8-hex tokens — and asserts on the delivered BYTES:

* the inline CSP ``<meta>`` is present and equals :data:`scigent.share.render.SHARE_CSP`;
* zero ``<script`` anywhere, and no ``src``/``href``/``url()`` that leaves the document (only
  in-page ``#`` anchors and ``data:`` images);
* every ``<details>`` (thinking, tool cards, folded ledger groups) ships shut, and the folded ledger
  group is a ``<details>``;
* every in-page link (``#m<message_id>`` from the ledger, tree rows) lands on an ``id`` that exists;
* no raw session id, home path or secret is anywhere in the bytes, while the innocent 8-hex tokens
  survive untouched, and the ledger is cut at the message watermark.

No database, no Qt, no browser. Run it by hand before shipping a change to ``scigent/share/``:

    uv run python scripts/verify_share_export.py [--out PATH]

``--out PATH`` also writes the export there, to open it in a browser by eye. Exits non-zero on any
failed assertion.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from scigent.share.contract import RedactionPolicy, ShareSource, TranscriptMessage
from scigent.share.identity_map import TreeNode, assign_labels
from scigent.share.render import SHARE_CSP, ChildSession, render_share_html
from scigent.share.snapshot import build_share_snapshot, merge_redaction_reports, redact_ledger_snapshot
from scigent.state.session_ledger import LedgerAnchor, LedgerNode, SessionLedgerView, ledger_share_snapshot
from scigent.telemetry.identity import SecretIdentity

# Real ids, in the real shape (``uuid4().hex[:8]``), next to innocents of the same shape.
HOST_ID = "a3f9c2e1"
CHILD_ID = "7b1e4d90"
OTHER_ID = "c04a88fe"  # a real session the transcript merely MENTIONS; only the oracle knows
SHORT_SHA = "deadbeef"
HEX_COLOUR = "a1b2c3d4"
SESSION_IDS = (HOST_ID, CHILD_ID, OTHER_ID)
SECRET = "sk-ant-api03-" + "Q" * 40 + "-" + "Z" * 20
HOME = str(Path.home()).replace("\\", "/")
HOSTILE_MARKUP = '<script>window.__SCIGENT_SCRIPT_RAN__ = true; document.title = "PWNED";</script>'
WATERMARK = 40


def _confirm_ids(candidates: frozenset[str]) -> set[str]:
    """Stands in for ``StateDB.existing_session_ids``: confirms the mentioned real session only."""
    return {OTHER_ID} & candidates


MEMBERS = assign_labels(
    (
        TreeNode(session_id=HOST_ID, persona="scigent_host"),
        TreeNode(session_id=CHILD_ID, parent_session_id=HOST_ID, persona="specialist", spawn_message_id=2),
    )
)


def _policy() -> RedactionPolicy:
    return RedactionPolicy(path_roots=(HOME,), owner_display_name="the author", include_tool_results=True)


def _host_messages() -> tuple[TranscriptMessage, ...]:
    return (
        TranscriptMessage(role="user", content=f"Plot the dose response {HOSTILE_MARKUP}"),
        TranscriptMessage(
            role="assistant",
            content=json.dumps(
                [
                    {"type": "thinking", "thinking": f"compare with {OTHER_ID}; commit {SHORT_SHA}"},
                    {"type": "text", "text": f"Writing {HOME}/TARASessions/{HOST_ID}/out.csv, colour #{HEX_COLOUR}."},
                    {"type": "tool_use", "id": "t1", "name": "contract_bash", "input": {"code": f"key='{SECRET}'"}},
                ]
            ),
        ),
        TranscriptMessage(
            role="user",
            content=json.dumps([{"type": "tool_result", "tool_use_id": "t1", "content": "ok " + HOSTILE_MARKUP}]),
        ),
    )


def _ledger_view() -> SessionLedgerView:
    def node(node_id: str, seq: int, message_id: int | None, **kw: object) -> LedgerNode:
        return LedgerNode(
            node_id=node_id,
            seq=seq,
            anchor=LedgerAnchor(session_id=HOST_ID, turn_id=1, message_id=message_id),
            created_at="2026-12-22T10:00:00+00:00",
            updated_at="2026-12-22T10:00:00+00:00",
            **{"status": "active", "detail": "", "source_kind": "turn", **kw},  # type: ignore[arg-type]
        )

    return SessionLedgerView(
        session_id=HOST_ID,
        revision=4,
        total=6,
        active_total=6,
        nodes=(
            node("0000000001", 1, 1, kind="goal", title=f"Dose response {HOSTILE_MARKUP}", source_kind="user"),
            node(
                "0000000002",
                2,
                None,
                kind="group",
                title="2 tool steps: contract_bash ×2",
                parent_id="0000000001",
                source_kind="fold",
            ),
            node(
                "0000000003",
                3,
                2,
                kind="result",
                title="contract_bash succeeded",
                parent_id="0000000001",
                folded_into="0000000002",
            ),
            node(
                "0000000004",
                4,
                2,
                kind="result",
                title=f"contract_bash failed {SECRET}",
                parent_id="0000000001",
                folded_into="0000000002",
            ),
            node(
                "0000000005",
                5,
                2,
                kind="artifact",
                title="out.csv",
                parent_id="0000000001",
                source_kind="file",
                detail=f"{HOME}/TARASessions/{CHILD_ID}/out.csv",
            ),
            # Past the watermark: must not appear at all.
            node("0000000006", 6, WATERMARK + 5, kind="note", title="LATE NODE", parent_id="0000000001"),
        ),
    )


def _build_export() -> str:
    identity = SecretIdentity(entries=())
    policy = _policy()
    aliases: dict[str, str] = {}

    def snap(session_id: str, title: str, messages: tuple[TranscriptMessage, ...]):
        return build_share_snapshot(
            ShareSource(session_id=session_id, title=title, created_at="2026-12-22T10:00:00Z", messages=messages),
            policy,
            identity=identity,
            members=MEMBERS,
            confirm_ids=_confirm_ids,
            aliases=aliases,
        )

    host = snap(HOST_ID, "Dose response", _host_messages())
    child = snap(CHILD_ID, "", (TranscriptMessage(role="assistant", content=f"child of {HOST_ID} done"),))
    ledger, ledger_report = redact_ledger_snapshot(
        ledger_share_snapshot(_ledger_view(), message_watermark=WATERMARK),
        policy,
        identity=identity,
        members=MEMBERS.values(),
        confirm_ids=_confirm_ids,
        aliases=aliases,
    )
    report = merge_redaction_reports(
        [(None, host.redaction), ("specialist-1", child.redaction), ("ledger", ledger_report)]
    )
    return render_share_html(
        host.model_copy(update={"redaction": report}),
        children=(ChildSession(label=MEMBERS[CHILD_ID].label, blocks=child.blocks, spawn_block=3),),
        ledger=ledger,
        message_ids=(1, 2, 3),
    )


_DETAILS_OPEN = re.compile(r"<details\b[^>]*\bopen\b", re.I)
_LINK_TARGET = re.compile(r"""\b(?:src|href|action|srcset|poster|data)\s*=\s*["']?([^"'\s>]*)""", re.I)
_CSS_URL = re.compile(r"url\(\s*['\"]?([^'\")\s]*)", re.I)
_ANCHOR_HREF = re.compile(r"""\bhref\s*=\s*["']#([^"']+)["']""", re.I)
_ID = re.compile(r"""\bid\s*=\s*["']([^"']+)["']""", re.I)
_LEDGER_LINK = re.compile(r"""\bhref\s*=\s*["']#(m\d+)["']""", re.I)


def _leaves_document(target: str) -> bool:
    """True when a reference would make the recipient's browser fetch something."""
    return not (target == "" or target.startswith("#") or target.lower().startswith("data:"))


def main(argv: list[str]) -> int:
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(f"{'PASS' if ok else 'FAIL'}  {name}{': ' + detail if detail else ''}")
        if not ok:
            failures.append(name)

    html = _build_export()

    # Identity and secrets.
    for sid in SESSION_IDS:
        check(f"raw id {sid} absent from bytes", sid not in html)
    check("innocent short sha survives", SHORT_SHA in html)
    check("innocent hex colour survives", HEX_COLOUR in html)
    check("secret absent from bytes", "Q" * 40 not in html)
    check("home path absent from bytes", HOME not in html)
    check("late ledger node cut at the watermark", "LATE NODE" not in html)

    # The boundary that travels with the file.
    csp = f'<meta http-equiv="Content-Security-Policy" content="{SHARE_CSP}">'
    check("inline CSP meta carries SHARE_CSP", csp in html)
    check("no script tag in bytes", re.search(r"<script", html, re.I) is None)
    check("no inline event handler attributes", re.search(r"<[^>]+\son[a-z]+\s*=", html, re.I) is None)
    external = [t for t in _LINK_TARGET.findall(html) + _CSS_URL.findall(html) if _leaves_document(t)]
    check("no reference leaves the document", not external, str(external[:5]))

    # Disclosures and links.
    check("folded group rendered as <details>", "<details><summary>" in html and "(2 folded)" in html)
    check("every disclosure ships shut", "<details" in html and _DETAILS_OPEN.search(html) is None)
    ids = set(_ID.findall(html))
    dangling = sorted({h for h in _ANCHOR_HREF.findall(html) if h not in ids})
    check("every in-page link lands on an existing id", not dangling, str(dangling[:5]))
    ledger_links = _LEDGER_LINK.findall(html)
    check("ledger links to message anchors exist and resolve", bool(ledger_links) and set(ledger_links) <= ids)

    if "--out" in argv:
        idx = argv.index("--out")
        if idx + 1 >= len(argv):
            print("--out needs a path")
            return 2
        out = Path(argv[idx + 1])
        out.write_text(html, encoding="utf-8")
        print(f"wrote {out}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

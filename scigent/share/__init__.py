"""Session share = a static HTML export (SOFT-3072).

A share is a self-contained ``.html`` document — the session, its delegate tree and its ledger —
written to a file the user chooses (the desktop's "Export Share…" action). There are no hosted
share links. Every module here except one is DB-free:

* :mod:`~scigent.share.contract` — the frozen types (payload, redaction policy/report, the
  ``SnapshotPin`` a freeze produces).
* :mod:`~scigent.share.snapshot` / :mod:`~scigent.share.redact` — the redaction boundary.
* :mod:`~scigent.share.identity_map` — the pseudonym labels (``host``, ``specialist-1``…).
* :mod:`~scigent.share.render` — the static renderer.
* :mod:`~scigent.share.export` — the ONE DB-aware module: it freezes the delegate tree through
  ``StateDB.freeze_share_pin``, reads each member's frozen transcript and the root's ledger, runs
  them through the boundary and renders the document.

The two entry points of the redaction/render path:

    # scigent/share/snapshot.py
    def build_share_snapshot(
        source: ShareSource,
        policy: RedactionPolicy,
        *,
        identity: _Identity | None = None,
        members: Members | None = None,          # assign_labels' output; defaults to {source: host}
        confirm_ids: ConfirmIds | None = None,   # StateDB.existing_session_ids, injected
        aliases: MutableMapping[str, str] | None = None,  # threaded across a TREE's members
    ) -> SharePayload

    # scigent/share/render.py
    def render_share_html(
        payload: SharePayload,
        *,
        children: Sequence[ChildSession] = (),
        ledger: RedactedLedger | None = None,    # redact_ledger_snapshot's output
    ) -> str

``build_share_snapshot`` is the sole chokepoint: it redacts at freeze, not at render, so a
rendering bug cannot un-redact a document. Both halves of the boundary live behind it — the
secret/identity/path passes AND the session-id pseudonym pass, in that order — so every
section of the export names a session with the same word and none ships a raw id. ``render_share_html`` turns what comes back into
one self-contained document, which must carry an inline CSP ``<meta>`` because a file opened
from ``file://`` has no response headers.

A TREE export is one ``build_share_snapshot`` call per member, sharing one ``aliases`` map, with
their reports folded by ``merge_redaction_reports`` into the single accounting the document's
footer shows. The session's ledger crosses the same boundary through ``redact_ledger_snapshot``
and its report is merged into that accounting too. An export is always exactly one ``.html`` file.
"""

from __future__ import annotations

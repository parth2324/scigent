"""Structural checks for the session-ledger schema (no Postgres here; see ledger_support.py).

Three revisions shape the table: ``5b8e1d3c7a24`` creates it, ``8a6c0e2f4b91`` (ledger_only) adds
folding, ``b7d2e4f6a8c1`` (ledger_v2_units) widens the kind / source-kind CHECKs for contract units.
"""

from __future__ import annotations

import re
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from scigent.state.models import Base, SessionLedgerNode
from scigent.state.session_ledger import LEDGER_NODE_KINDS, LEDGER_NODE_STATUSES, LEDGER_SOURCE_KINDS

REPO = Path(__file__).resolve().parents[2]
REVISION = "5b8e1d3c7a24"  # creates session_ledger_nodes
FOLD_REVISION = "8a6c0e2f4b91"  # ledger_only: folding + the new vocabularies (LEDGER_ONLY.md 1.1)
SHARES_REVISION = "d1e5a7c9b2f4"  # drop session_shares (WEB_REMOVAL.md 2.4); chains after FOLD_REVISION
SORT_REVISION = "d7e679558adf"  # manual_sort_keys (rail order); chains after SHARES_REVISION
NEUTRAL_REVISION = "c4a9e1f7b2d3"  # provider_neutral_model_checks (X1); chains after SORT_REVISION
ACTIVE_DIR_REVISION = "a3f7c2e9d4b1"  # session_active_dir (code-dev I3); chains after NEUTRAL_REVISION
UNITS_REVISION = "b7d2e4f6a8c1"  # ledger_v2_units (LEDGER_V2_PLAN.md 3.7); chains after ACTIVE_DIR_REVISION
STANDING_REVISION = "e5c1a9d3f7b2"  # project_memory_standing (L5 standing); chains after UNITS_REVISION
WRITE_ROOT_REVISION = "f2b8d4a6c0e3"  # drop_session_write_root (session reach); chains after STANDING_REVISION
HEAD_REVISION = "6a1c3e5b7d90"  # drop_local_script_runs; chains after WRITE_ROOT_REVISION


def _script() -> ScriptDirectory:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO / "alembic"))
    return ScriptDirectory.from_config(cfg)


def _migration_text(revision: str = REVISION) -> str:
    (path,) = (REPO / "alembic" / "versions").glob(f"*-{revision}_*.py")
    return path.read_text(encoding="utf-8")


def test_single_head_and_head_file() -> None:
    script = _script()
    assert script.get_heads() == [HEAD_REVISION]
    assert script.get_revision(HEAD_REVISION).down_revision == WRITE_ROOT_REVISION
    assert script.get_revision(WRITE_ROOT_REVISION).down_revision == STANDING_REVISION
    assert script.get_revision(STANDING_REVISION).down_revision == UNITS_REVISION
    assert script.get_revision(UNITS_REVISION).down_revision == ACTIVE_DIR_REVISION
    assert script.get_revision(ACTIVE_DIR_REVISION).down_revision == NEUTRAL_REVISION
    assert script.get_revision(NEUTRAL_REVISION).down_revision == SORT_REVISION
    assert script.get_revision(SORT_REVISION).down_revision == SHARES_REVISION
    assert script.get_revision(SHARES_REVISION).down_revision == FOLD_REVISION
    assert script.get_revision(FOLD_REVISION).down_revision == REVISION
    assert script.get_revision(REVISION).down_revision == "9d4e2f6a7b13"
    lines = [
        line.strip()
        for line in (REPO / "alembic" / "HEAD").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert lines == [HEAD_REVISION]


def test_old_memo_ledger_tables_are_gone_and_dropped() -> None:
    tables = set(Base.metadata.tables)
    assert "research_memo_ledger_entries" not in tables
    assert "research_memo_ledger_artifacts" not in tables
    text = _migration_text()
    assert text.index('drop_table("research_memo_ledger_artifacts")') < text.index(
        'drop_table("research_memo_ledger_entries")'
    )


def test_model_and_migration_agree() -> None:
    table = SessionLedgerNode.__table__
    text = _migration_text()
    fold_text = _migration_text(FOLD_REVISION)
    both = text + fold_text
    for column in table.columns:
        assert f'"{column.name}"' in both, column.name
    for column in ("folded_into", "title_pinned"):
        assert column in table.columns and f'"{column}"' in fold_text
    names = {c.name for c in table.constraints if c.name} | {i.name for i in table.indexes}
    for name in names:
        assert f'"{name}"' in both, name
    # The CHECK vocabularies are derived from the Python literals; the CURRENT ones (ledger v2's
    # unit kinds, the envelope/check source kinds) are spelled, frozen, by ledger_v2_units. Its
    # downgrade restores exactly the ledger_only lists.
    units_text = _migration_text(UNITS_REVISION)
    flat = units_text.replace('"\n    "', "").replace('" "', "").replace('"\n        f"', "")
    for values in (LEDGER_NODE_KINDS, LEDGER_SOURCE_KINDS):
        assert ", ".join(f"'{v}'" for v in values) in flat, values
    old_kinds = ", ".join(f"'{v}'" for v in LEDGER_NODE_KINDS[: LEDGER_NODE_KINDS.index("group") + 1])
    old_sources = ", ".join(f"'{v}'" for v in LEDGER_SOURCE_KINDS[: LEDGER_SOURCE_KINDS.index("fold") + 1])
    assert old_kinds in fold_text and old_kinds in units_text
    assert old_sources in fold_text and old_sources in units_text
    assert ", ".join(f"'{v}'" for v in LEDGER_NODE_STATUSES) in text
    assert "SET source_kind = 'turn' WHERE source_kind = 'memo'" in fold_text
    assert "group" in LEDGER_NODE_KINDS and "memo" not in LEDGER_SOURCE_KINDS
    assert "ledger_revision" in Base.metadata.tables["sessions"].columns
    assert re.search(r'add_column\(\s*"sessions",\s*sa\.Column\("ledger_revision"', text)
    parent_fk = next(
        fk for fk in table.foreign_key_constraints if fk.name == "fk_session_ledger_nodes_parent_same_session"
    )
    assert [c.name for c in parent_fk.columns] == ["session_id", "parent_id"]
    assert [e.target_fullname for e in parent_fk.elements] == [
        "session_ledger_nodes.session_id",
        "session_ledger_nodes.node_id",
    ]

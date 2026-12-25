"""Structural pins for alembic revision d1e5a7c9b2f4 (drop ``session_shares``, WEB_REMOVAL.md s2.4).

Hosted share links are gone; the static HTML export reads and writes no share row, so the table is
dropped. The revision is executed only by ``test_migration_upgrade_pg.py`` when ``SCIGENT_TEST_PG`` names a
server. These tests pin the chain, the irreversible downgrade, the upgrade's
intent, the ORM mirror and ``alembic/HEAD``. The FK-before-DROP-TABLE ordering of the whole chain,
this revision included, is replayed in ``test_ledger_only_migration.py`` (HARNESS_AUDIT ST-1).
"""

from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path

import pytest
from state.test_ledger_only_migration import _render_chain_sql, _replay_fk_dependencies

from scigent.state.models import Base

_ROOT = Path(__file__).resolve().parents[2]
_REVISION = _ROOT / "alembic" / "versions" / "2026_12_22_2000-d1e5a7c9b2f4_drop_session_shares.py"


def _load_revision():
    spec = importlib.util.spec_from_file_location("drop_session_shares_revision", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_chains_after_ledger_only() -> None:
    module = _load_revision()
    assert module.revision == "d1e5a7c9b2f4"
    assert module.down_revision == "8a6c0e2f4b91"


def test_downgrade_is_irreversible() -> None:
    with pytest.raises(NotImplementedError):
        _load_revision().downgrade()


def test_upgrade_drops_the_share_table() -> None:
    source = inspect.getsource(_load_revision().upgrade)
    assert "DROP TABLE IF EXISTS session_shares" in source


def test_every_fk_into_session_shares_is_gone_before_this_revision_drops_it() -> None:
    # Postgres refuses DROP TABLE while another table's FK references it (the ST-1 class of bug).
    # One source of truth: the rendered-chain FK replay in test_ledger_only_migration.py.
    rendered = _render_chain_sql()
    drop_at = rendered.index(("d1e5a7c9b2f4", "DROP TABLE IF EXISTS session_shares"))
    before = _replay_fk_dependencies(statement for _, statement in rendered[:drop_at])
    referencing = {fk.owner for fk in before.parsed if fk.target == "session_shares"}
    assert referencing == {"share_awakenings", "session_memo_attachments"}
    assert [fk.label() for fk in before.live if fk.target == "session_shares"] == []


def test_session_shares_is_gone_from_the_models() -> None:
    assert "session_shares" not in Base.metadata.tables


def test_revision_is_no_longer_head() -> None:
    # d7e679558adf (manual_sort_keys) chains after it; the HEAD pin lives in
    # test_manual_sort_keys_migration.py.
    head_lines = [
        line.strip()
        for line in (_ROOT / "alembic" / "HEAD").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert head_lines[-1] != "d1e5a7c9b2f4"

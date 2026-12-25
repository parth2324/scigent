"""Alembic revision b7d2e4f6a8c1 (ledger_v2_units): the session-ledger kind / source-kind CHECKs
widened for contract units and verdicts (docs/plans/LEDGER_V2_PLAN.md s3.7).

No Postgres here: the downgrade's data statements EXECUTE against sqlite on the ledger harness (the
CHECK swap is recorded instead; sqlite cannot ALTER a CHECK), the whole revision is rendered offline
for Postgres, and the real chain run lives in ``test_migration_upgrade_pg.py`` (``SCIGENT_TEST_PG``).
"""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from state.ledger_support import add_session, make_sqlite_state_db

from scigent.state.models import Base
from scigent.state.session_ledger import (
    LEDGER_NODE_KINDS,
    LEDGER_SOURCE_KINDS,
    LedgerAttachDraft,
    LedgerContractDraft,
    LedgerNodeCreate,
    LedgerUnitPlan,
    LedgerVerdictCreate,
)

_ROOT = Path(__file__).resolve().parents[2]
_REVISION_ID = "b7d2e4f6a8c1"
_REVISION = _ROOT / "alembic" / "versions" / f"2026_12_24_2100-{_REVISION_ID}_ledger_v2_units.py"
_CHECKS = ("ck_session_ledger_nodes_kind", "ck_session_ledger_nodes_source_kind")


def _load_revision():
    spec = importlib.util.spec_from_file_location("ledger_v2_units_revision", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_chains_after_session_active_dir_and_is_on_the_single_head_line() -> None:
    """Chained after session_active_dir and an ancestor of the one head (project_memory_standing
    chains after it; its test pins the head itself); ``alembic/HEAD`` names that head."""
    module = _load_revision()
    assert module.revision == _REVISION_ID and module.down_revision == "a3f7c2e9d4b1"
    cfg = Config()
    cfg.set_main_option("script_location", str(_ROOT / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1
    assert _REVISION_ID in {rev.revision for rev in script.walk_revisions(base="base", head=heads[0])}
    head_bytes = (_ROOT / "alembic" / "HEAD").read_bytes()
    assert b"\r" not in head_bytes
    lines = [line.strip() for line in head_bytes.decode().splitlines() if line.strip() and not line.startswith("#")]
    assert lines == heads


def test_frozen_checks_equal_todays_vocabularies_and_the_models() -> None:
    module = _load_revision()
    assert module._KIND_CHECK == "kind IN (" + ", ".join(f"'{v}'" for v in LEDGER_NODE_KINDS) + ")"
    assert module._SOURCE_KIND_CHECK == "source_kind IN (" + ", ".join(f"'{v}'" for v in LEDGER_SOURCE_KINDS) + ")"
    table = Base.metadata.tables["session_ledger_nodes"]
    sql = {c.name: str(c.sqltext) for c in table.constraints if isinstance(c, sa.CheckConstraint)}
    assert sql["ck_session_ledger_nodes_kind"] == module._KIND_CHECK
    assert sql["ck_session_ledger_nodes_source_kind"] == module._SOURCE_KIND_CHECK
    # the downgrade restores exactly the ledger_only (8a6c0e2f4b91) lists
    assert module._OLD_KIND_CHECK == (
        "kind IN ('goal', 'question', 'decision', 'fact', 'result', 'artifact', 'note', 'group')"
    )
    assert module._OLD_SOURCE_KIND_CHECK == "source_kind IN ('turn', 'tool', 'delegation', 'user', 'file', 'fold')"


def _render(fn) -> list[str]:
    buffer = io.StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer})
    with Operations.context(context):
        fn()
    return [s.strip() for s in buffer.getvalue().split(";") if s.strip()]


def test_postgres_render_swaps_exactly_the_two_checks() -> None:
    module = _load_revision()
    up = _render(module.upgrade)
    assert [s.split(" ADD CONSTRAINT ")[-1].split()[0] for s in up if "ADD CONSTRAINT" in s] == list(_CHECKS)
    assert [s for s in up if "DROP CONSTRAINT" in s] == [
        f"ALTER TABLE session_ledger_nodes DROP CONSTRAINT {name}" for name in _CHECKS
    ]
    assert len(up) == 4 and "'unit'" in up[1] and "'envelope'" in up[3]
    down = _render(module.downgrade)
    # detach survivors (folded_into, parent_id), delete the new rows, then restore the old CHECKs
    assert [s.split()[0] for s in down] == ["UPDATE", "UPDATE", "DELETE", "ALTER", "ALTER", "ALTER", "ALTER"]
    assert "SET folded_into = NULL" in down[0] and "SET parent_id = NULL" in down[1]
    assert "'unit'" not in down[4] and "'envelope'" not in down[6]


def _seed(db) -> dict[str, str]:
    """A closed unit (with a verdict), an open contract with an artifact under it, a legacy goal."""
    add_session(db, "s1")
    goal = db.add_ledger_node("s1", LedgerNodeCreate(kind="goal", title="legacy ask", source_kind="turn"))
    first = db.apply_ledger_unit_plan(
        "s1",
        LedgerUnitPlan(base_ref="m1:0", open_contract=LedgerContractDraft(title="first", criteria=("a",))),
    )
    assert first.opened_contract_id is not None
    db.apply_ledger_unit_plan(
        "s1",
        LedgerUnitPlan(
            base_ref="m2:0",
            attach=LedgerAttachDraft(kind="result", title="done", parent_contract_id=first.opened_contract_id),
        ),
    )
    second = db.apply_ledger_unit_plan(
        "s1",
        LedgerUnitPlan(
            base_ref="m3:0",
            close_contract_id=first.opened_contract_id,
            open_contract=LedgerContractDraft(title="second", criteria=("b",)),
        ),
    )
    assert second.opened_contract_id is not None and second.closed_unit_id is not None
    crit = db.get_ledger_unit_state("s1").criteria[0].node_id
    db.add_ledger_verdicts("s1", [LedgerVerdictCreate(criterion_id=crit, verdict="met", pass_="llm")])
    artifact = db.add_ledger_node(
        "s1",
        LedgerNodeCreate(
            kind="artifact",
            title="plot.png",
            parent_id=second.opened_contract_id,
            source_kind="file",
            source_ref="file:plot.png",
        ),
    )
    return {"goal": goal.node_id, "artifact": artifact.node_id}


def test_downgrade_deletes_new_rows_and_detaches_survivors(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_revision()
    swaps: list[tuple[str, str]] = []
    monkeypatch.setattr(module, "_replace_checks", lambda *checks: swaps.append(checks))
    db = make_sqlite_state_db()
    kept = _seed(db)
    with db._engine.begin() as conn:  # type: ignore[attr-defined]
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        rows = conn.execute(
            sa.text("SELECT node_id, kind, source_kind, parent_id, folded_into FROM session_ledger_nodes")
        )
        left = {r[0]: r[1:] for r in rows}
    assert left == {
        kept["goal"]: ("goal", "turn", None, None),
        kept["artifact"]: ("artifact", "file", None, None),  # detached, not cascade-deleted
    }
    assert swaps == [(module._OLD_KIND_CHECK, module._OLD_SOURCE_KIND_CHECK)]


def test_upgrade_records_the_new_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_revision()
    swaps: list[tuple[str, str]] = []
    monkeypatch.setattr(module, "_replace_checks", lambda *checks: swaps.append(checks))
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        module.upgrade()
    assert swaps == [(module._KIND_CHECK, module._SOURCE_KIND_CHECK)]

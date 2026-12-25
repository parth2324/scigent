"""Structural pins for alembic revision 8a6c0e2f4b91 (LEDGER_ONLY.md s1.1) and its ORM mirror.

The revision is executed only by ``test_migration_upgrade_pg.py`` when ``SCIGENT_TEST_PG`` names a
server. These tests pin the chain, the irreversible downgrade, the upgrade's
ordered intent, and that ``scigent.state.models`` / ``schema_contract`` mirror it. The whole chain
is also rendered offline as Postgres SQL and replayed through a foreign-key dependency model, so a
``DROP TABLE`` that another table's FK still references (HARNESS_AUDIT ST-1) fails here.
"""

from __future__ import annotations

import functools
import importlib.util
import inspect
import io
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

from scigent.state import schema_contract
from scigent.state.models import Base

_ROOT = Path(__file__).resolve().parents[2]
_REVISION = _ROOT / "alembic" / "versions" / "2026_12_22_1800-8a6c0e2f4b91_ledger_only.py"


def _load_revision():
    spec = importlib.util.spec_from_file_location("ledger_only_revision", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_chains_after_the_session_ledger() -> None:
    # Not head any more: d1e5a7c9b2f4 (drop session_shares) chains after it; the HEAD pin lives in
    # test_drop_session_shares_migration.py.
    module = _load_revision()
    assert module.revision == "8a6c0e2f4b91" and module.down_revision == "5b8e1d3c7a24"


def test_downgrade_is_irreversible() -> None:
    with pytest.raises(NotImplementedError):
        _load_revision().downgrade()


def test_upgrade_deletes_memo_shares_first_and_relabels_memo_ledger_rows() -> None:
    source = inspect.getsource(_load_revision().upgrade)
    delete_at = source.index("DELETE FROM session_shares WHERE kind = 'memo'")
    fk_drop_at = source.index("DROP CONSTRAINT IF EXISTS {constraint}")
    drop_at = source.index("DROP TABLE IF EXISTS")
    assert delete_at < fk_drop_at < drop_at
    assert "UPDATE session_ledger_nodes SET source_kind = 'turn' WHERE source_kind = 'memo'" in source
    assert "ledger_snapshot" in source and "folded_into" in source and "title_pinned" in source


def test_dropped_tables_are_gone_from_the_models_dependents_first() -> None:
    dropped = _load_revision()._DROPPED_TABLES
    assert not set(dropped) & set(Base.metadata.tables)
    order = list(dropped)
    assert order.index("research_memo_steps") < order.index("research_memos")
    assert order.index("session_artifact_revisions") < order.index("session_artifacts")
    assert order.index("research_brief_repair_audit") < order.index("research_briefs")


def test_models_mirror_the_column_changes() -> None:
    sessions = {c.name for c in Base.metadata.tables["sessions"].columns}
    assert not sessions & {
        "auto_mode",
        "workflow_overlay_phase",
        "governing_brief_session_id",
        "pinned_revision",
        "pinned_brief_content_sha256",
    }
    nodes = Base.metadata.tables["session_ledger_nodes"]
    assert {"folded_into", "title_pinned"} <= {c.name for c in nodes.columns}
    fks = {tuple(fk.column_keys) for fk in nodes.foreign_key_constraints}
    assert ("session_id", "folded_into") in fks
    events = {c.name for c in Base.metadata.tables["child_finished_events"].columns}
    assert not events & {"governing_brief_session_id", "pinned_revision"}


def test_schema_contract_anchors_name_ledger_only_objects() -> None:
    assert schema_contract._ANCHOR_TABLES == frozenset({"session_ledger_nodes"})
    assert schema_contract._ANCHOR_COLUMNS == frozenset(
        {
            ("session_ledger_nodes", "folded_into"),
            ("sessions", "ledger_revision"),
        }
    )
    tables = set(Base.metadata.tables)
    columns = {(t.name, c.name) for t in Base.metadata.tables.values() for c in t.columns}
    assert schema_contract._ANCHOR_TABLES <= tables and schema_contract._ANCHOR_COLUMNS <= columns


# ---- offline Postgres render + FK dependency replay (HARNESS_AUDIT ST-1) ------------------------

_STATEMENT_SPLIT = re.compile(r";\s*\n")
_CREATE_TABLE = re.compile(r"^CREATE TABLE (\w+) \(", re.S)
_INLINE_FK = re.compile(r"(?:CONSTRAINT (\w+) )?FOREIGN KEY\(([^)]*)\) REFERENCES (\w+) \(([^)]*)\)")
_ADD_FK = re.compile(
    r"^ALTER TABLE (?:IF EXISTS )?(\w+) ADD CONSTRAINT (\w+) FOREIGN KEY\(([^)]*)\) REFERENCES (\w+) \(([^)]*)\)",
    re.S,
)
_DROP_CONSTRAINT = re.compile(r"^ALTER TABLE (?:IF EXISTS )?(\w+) DROP CONSTRAINT (?:IF EXISTS )?(\w+)$")
_DROP_COLUMN = re.compile(r"^ALTER TABLE (?:IF EXISTS )?(\w+) DROP COLUMN (\w+)$")
_DROP_TABLE = re.compile(r"^DROP TABLE (?:IF EXISTS )?(\w+)$")


@dataclass(frozen=True)
class _Fk:
    owner: str
    name: str | None
    columns: frozenset[str]
    target: str
    target_columns: frozenset[str]

    def label(self) -> str:
        return f"{self.owner}.{self.name or sorted(self.columns)}"


@dataclass
class _FkReplay:
    violations: list[str] = field(default_factory=list)
    parsed: list[_Fk] = field(default_factory=list)  # every FK ever created, for coverage checks
    live: list[_Fk] = field(default_factory=list)  # FKs alive after the last replayed statement


def _columns(raw: str) -> frozenset[str]:
    return frozenset(c.strip() for c in raw.split(","))


@functools.cache
def _render_chain_sql() -> tuple[tuple[str, str], ...]:
    """Every revision's upgrade, base to head, as (revision, statement) rendered for Postgres."""
    cfg = Config()
    cfg.set_main_option("script_location", str(_ROOT / "alembic"))
    scripts = list(reversed(list(ScriptDirectory.from_config(cfg).walk_revisions("base", "heads"))))
    statements: list[tuple[str, str]] = []
    for script in scripts:
        buffer = io.StringIO()
        context = MigrationContext.configure(
            dialect_name="postgresql",
            opts={"as_sql": True, "output_buffer": buffer, "literal_binds": True},
        )
        with Operations.context(context):
            script.module.upgrade()
        for raw in _STATEMENT_SPLIT.split(buffer.getvalue()):
            statement = raw.strip()
            if statement:
                statements.append((script.revision, statement))
    return tuple(statements)


def _replay_fk_dependencies(statements: Iterable[str]) -> _FkReplay:
    """Model Postgres's FK dependency refusals (no CASCADE) over rendered statements.

    ``DROP TABLE`` records a violation for any FK from another table into it, then removes the
    table's own FKs. ``DROP COLUMN`` records a violation for any FK from another table whose
    referenced columns include it, then removes the owner's FKs over that column. ``DROP
    CONSTRAINT`` removes the named FK.
    """
    replay = _FkReplay()
    for statement in statements:
        if created := _CREATE_TABLE.match(statement):
            owner = created.group(1)
            for name, cols, target, target_cols in _INLINE_FK.findall(statement):
                fk = _Fk(owner, name or None, _columns(cols), target, _columns(target_cols))
                replay.live.append(fk)
                replay.parsed.append(fk)
        elif added := _ADD_FK.match(statement):
            owner, name, cols, target, target_cols = added.groups()
            fk = _Fk(owner, name, _columns(cols), target, _columns(target_cols))
            replay.live.append(fk)
            replay.parsed.append(fk)
        elif dropped := _DROP_CONSTRAINT.match(statement):
            owner, name = dropped.groups()
            replay.live = [fk for fk in replay.live if not (fk.owner == owner and fk.name == name)]
        elif dropped := _DROP_COLUMN.match(statement):
            owner, column = dropped.groups()
            blockers = [
                fk
                for fk in replay.live
                if fk.target == owner
                and column in fk.target_columns
                and not (fk.owner == owner and column in fk.columns)
            ]
            replay.violations.extend(f"DROP COLUMN {owner}.{column} blocked by {fk.label()}" for fk in blockers)
            replay.live = [fk for fk in replay.live if not (fk.owner == owner and column in fk.columns)]
        elif dropped := _DROP_TABLE.match(statement):
            table = dropped.group(1)
            blockers = [fk for fk in replay.live if fk.target == table and fk.owner != table]
            replay.violations.extend(f"DROP TABLE {table} blocked by {fk.label()}" for fk in blockers)
            replay.live = [fk for fk in replay.live if fk.owner != table]
    return replay


def test_rendered_chain_drops_no_table_another_tables_fk_still_references() -> None:
    statements = [statement for _, statement in _render_chain_sql()]
    replay = _replay_fk_dependencies(statements)
    assert replay.violations == []
    # Coverage: the regexes must see every rendered FK, or a format change would make this vacuous.
    assert len(replay.parsed) == sum(statement.count("FOREIGN KEY") for statement in statements)
    targets = {fk.target for fk in replay.parsed}
    assert {"research_memos", "session_shares", "session_artifact_revisions"} <= targets


def test_fk_replay_models_drop_column_against_fks_that_target_it() -> None:
    statements = [
        "CREATE TABLE parent (\n    id INTEGER NOT NULL, \n    code TEXT, \n    PRIMARY KEY (id)\n)",
        "CREATE TABLE child (\n    id INTEGER NOT NULL, \n    parent_code TEXT, \n"
        "    CONSTRAINT fk_child_parent_code FOREIGN KEY(parent_code) REFERENCES parent (code)\n)",
        "ALTER TABLE parent DROP COLUMN id",
        "ALTER TABLE parent DROP COLUMN code",
    ]
    assert _replay_fk_dependencies(statements).violations == [
        "DROP COLUMN parent.code blocked by child.fk_child_parent_code"
    ]
    # Dropping the FK first (or the owning column) clears it.
    cleared = [*statements[:2], "ALTER TABLE child DROP COLUMN parent_code", statements[3]]
    assert _replay_fk_dependencies(cleared).violations == []


def test_fk_replay_catches_the_original_st1_order() -> None:
    # Without the FK drop, the replay must reproduce the Postgres failure (the checker is not vacuous).
    statements = [
        statement
        for _, statement in _render_chain_sql()
        if "DROP CONSTRAINT IF EXISTS fk_session_artifacts_latest_revision" not in statement
    ]
    assert _replay_fk_dependencies(statements).violations == [
        "DROP TABLE session_artifact_revisions blocked by session_artifacts.fk_session_artifacts_latest_revision"
    ]


def test_rendered_ledger_only_drops_latest_revision_fk_before_the_revisions_table() -> None:
    rendered = [statement for revision, statement in _render_chain_sql() if revision == "8a6c0e2f4b91"]
    fk_drop = rendered.index(
        "ALTER TABLE IF EXISTS session_artifacts DROP CONSTRAINT IF EXISTS fk_session_artifacts_latest_revision"
    )
    table_drop = rendered.index("DROP TABLE IF EXISTS session_artifact_revisions")
    assert fk_drop < table_drop
    assert not any("CASCADE" in statement for statement in rendered if statement.startswith("DROP"))

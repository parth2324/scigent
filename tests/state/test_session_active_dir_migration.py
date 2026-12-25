"""Alembic revision a3f7c2e9d4b1 (``sessions.active_dir`` / ``sessions.write_root``, code-dev I3) and
the StateDB seams that write them: ``create_session`` inheritance and validation (the one
child-minting seam), the fork copy, and the two setters.

No Postgres here: the revision EXECUTES against sqlite (plain ``ADD COLUMN`` / ``DROP COLUMN``) and is
rendered offline for Postgres; the real chain run lives in ``test_migration_upgrade_pg.py``
(``SCIGENT_TEST_PG``). The store runs on the sqlite StateDB harness from ``ledger_support.py``.
"""

from __future__ import annotations

import importlib.util
import io
import os
import threading
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from state.ledger_support import make_sqlite_state_db

from scigent.code_dev.interfaces import INVALID_PATH, OUTSIDE_PARENT_SCOPE
from scigent.code_dev.session_dir import SessionDirectory
from scigent.state.db import SessionDirectoryError, StateDB
from scigent.state.models import Base

_ROOT = Path(__file__).resolve().parents[2]
_REVISION_ID = "a3f7c2e9d4b1"
_REVISION = _ROOT / "alembic" / "versions" / f"2026_12_24_1800-{_REVISION_ID}_session_active_dir.py"


def _load_revision():
    spec = importlib.util.spec_from_file_location("session_active_dir_revision", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---- the revision --------------------------------------------------------------------------------


def test_revision_chains_after_provider_neutral_checks_and_is_on_the_single_head_line() -> None:
    """Chained after the provider-neutral checks and an ancestor of the one head (later revisions,
    e.g. ledger v2, may chain after it); ``alembic/HEAD`` names that head."""
    module = _load_revision()
    assert module.revision == _REVISION_ID and module.down_revision == "c4a9e1f7b2d3"
    cfg = Config()
    cfg.set_main_option("script_location", str(_ROOT / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1
    assert _REVISION_ID in {rev.revision for rev in script.walk_revisions(base="base", head=heads[0])}
    head_lines = [
        line.strip()
        for line in (_ROOT / "alembic" / "HEAD").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert head_lines == heads


def _columns(conn: sa.Connection, table: str) -> dict[str, dict]:
    return {c["name"]: c for c in sa.inspect(conn).get_columns(table)}


def test_upgrade_then_downgrade_executes_and_round_trips() -> None:
    module = _load_revision()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE sessions (id VARCHAR PRIMARY KEY, user_id INTEGER, project_id INTEGER)"))
        conn.execute(sa.text("INSERT INTO sessions VALUES ('s1', 1, 1)"))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        cols = _columns(conn, "sessions")
        for name in ("active_dir", "write_root"):
            assert cols[name]["nullable"] and isinstance(cols[name]["type"], sa.Text)
        assert "lineage_depth" not in cols  # one depth source: scigent.delegation.depth
        # no backfill: an existing row is a non-code session
        assert conn.execute(sa.text("SELECT active_dir, write_root FROM sessions")).one() == (None, None)
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        cols = _columns(conn, "sessions")
        assert "active_dir" not in cols and "write_root" not in cols
        assert conn.execute(sa.text("SELECT id FROM sessions")).scalar_one() == "s1"


def test_postgres_render_is_additive_and_its_downgrade_drops_only_the_two_columns() -> None:
    module = _load_revision()

    def render(fn) -> list[str]:
        buffer = io.StringIO()
        context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer})
        with Operations.context(context):
            fn()
        return [s.strip() for s in buffer.getvalue().split(";") if s.strip()]

    assert render(module.upgrade) == [
        "ALTER TABLE sessions ADD COLUMN active_dir TEXT",
        "ALTER TABLE sessions ADD COLUMN write_root TEXT",
    ]
    assert render(module.downgrade) == [
        "ALTER TABLE sessions DROP COLUMN write_root",
        "ALTER TABLE sessions DROP COLUMN active_dir",
    ]


def test_models_mirror_the_revision_and_carry_no_depth_column() -> None:
    table = Base.metadata.tables["sessions"]
    for name in ("active_dir", "write_root"):
        col = table.columns[name]
        assert col.nullable and isinstance(col.type, sa.Text) and col.server_default is None
    assert "lineage_depth" not in table.columns


# ---- StateDB -------------------------------------------------------------------------------------


@pytest.fixture
def db() -> StateDB:
    state = make_sqlite_state_db()
    state._gateway_owner_mutex = threading.Lock()  # type: ignore[attr-defined]
    state._gateway_owner_generation = None  # type: ignore[attr-defined]
    return state


@pytest.fixture
def tree(tmp_path: Path) -> dict[str, Path]:
    paths = {
        "repo": tmp_path / "repo",
        "pkg": tmp_path / "repo" / "pkg",
        "deep": tmp_path / "repo" / "pkg" / "deep",
        "other": tmp_path / "other",
    }
    for path in paths.values():
        path.mkdir(parents=True, exist_ok=True)
    return paths


def _norm(path: Path) -> str:
    return os.path.normpath(str(path))


def _dirs(db: StateDB, sid: str) -> tuple[str | None, str | None]:
    row = db.get_session(sid)
    assert row is not None
    return row["active_dir"], row["write_root"]


def _refused(code: str, reason: str, fn, *args, **kwargs) -> SessionDirectoryError:
    with pytest.raises(SessionDirectoryError) as info:
        fn(*args, **kwargs)
    assert info.value.code == code and info.value.detail["reason"] == reason
    assert isinstance(info.value, ValueError)
    return info.value


def test_non_code_root_and_child_store_no_directories(db: StateDB) -> None:
    root = db.create_session()
    child = db.create_session(parent_session_id=root, spawn_kind="delegate")
    assert _dirs(db, root) == (None, None) and _dirs(db, child) == (None, None)


def test_root_write_root_defaults_to_the_creation_directory(db: StateDB, tree: dict[str, Path]) -> None:
    sid = db.create_session(active_agent_id="code_dev", active_dir=str(tree["repo"]) + os.sep)
    assert _dirs(db, sid) == (_norm(tree["repo"]), _norm(tree["repo"]))
    row = db.get_session(sid)
    assert row is not None and "lineage_depth" not in row


def test_root_may_take_a_user_picked_write_root(db: StateDB, tree: dict[str, Path]) -> None:
    sid = db.create_session(active_dir=str(tree["pkg"]), write_root=str(tree["repo"]))
    assert _dirs(db, sid) == (_norm(tree["pkg"]), _norm(tree["repo"]))


def test_root_refusals_write_no_row(db: StateDB, tree: dict[str, Path]) -> None:
    _refused(INVALID_PATH, "not_absolute_or_invalid", db.create_session, active_dir="relative/dir")
    _refused(INVALID_PATH, "not_a_directory", db.create_session, active_dir=str(tree["repo"] / "missing"))
    _refused(INVALID_PATH, "write_root_without_active_dir", db.create_session, write_root=str(tree["repo"]))
    with db._engine.connect() as conn:  # type: ignore[attr-defined]
        assert conn.execute(sa.text("SELECT COUNT(*) FROM sessions")).scalar_one() == 0


def test_child_inherits_both_by_default(db: StateDB, tree: dict[str, Path]) -> None:
    root = db.create_session(active_dir=str(tree["repo"]))
    db.set_session_active_dir(root, str(tree["pkg"]))  # the parent moved: children start where it IS
    child = db.create_session(parent_session_id=root, spawn_kind="delegate")
    assert _dirs(db, child) == (_norm(tree["pkg"]), _norm(tree["repo"]))
    grandchild = db.create_session(parent_session_id=child, spawn_kind="delegate")
    assert _dirs(db, grandchild) == (_norm(tree["pkg"]), _norm(tree["repo"]))


def test_child_dir_resolves_relative_to_the_parents_current_dir(db: StateDB, tree: dict[str, Path]) -> None:
    root = db.create_session(active_dir=str(tree["repo"]))
    child = db.create_session(parent_session_id=root, spawn_kind="delegate", active_dir="pkg")
    assert _dirs(db, child) == (_norm(tree["pkg"]), _norm(tree["repo"]))
    same = db.create_session(parent_session_id=root, spawn_kind="delegate", active_dir=str(tree["repo"]))
    assert _dirs(db, same)[0] == _norm(tree["repo"])


def test_child_dir_outside_the_parent_is_refused(db: StateDB, tree: dict[str, Path]) -> None:
    root = db.create_session(active_dir=str(tree["pkg"]))
    _refused(
        OUTSIDE_PARENT_SCOPE,
        "child_outside_parent",
        db.create_session,
        parent_session_id=root,
        spawn_kind="delegate",
        active_dir="..",
    )
    _refused(
        OUTSIDE_PARENT_SCOPE,
        "child_outside_parent",
        db.create_session,
        parent_session_id=root,
        spawn_kind="delegate",
        active_dir=str(tree["other"]),
    )
    _refused(
        INVALID_PATH,
        "not_a_directory",
        db.create_session,
        parent_session_id=root,
        spawn_kind="delegate",
        active_dir="nope",
    )


def test_child_write_root_only_narrows(db: StateDB, tree: dict[str, Path]) -> None:
    root = db.create_session(active_dir=str(tree["repo"]))
    child = db.create_session(parent_session_id=root, spawn_kind="delegate", write_root=str(tree["pkg"]))
    assert _dirs(db, child) == (_norm(tree["repo"]), _norm(tree["pkg"]))
    err = _refused(
        OUTSIDE_PARENT_SCOPE,
        "write_root_widens",
        db.create_session,
        parent_session_id=child,
        spawn_kind="delegate",
        write_root=str(tree["repo"]),
    )
    assert err.detail["parent"] == _norm(tree["pkg"])


def test_a_non_code_parent_cannot_grant_a_directory(db: StateDB, tree: dict[str, Path]) -> None:
    root = db.create_session()
    _refused(
        OUTSIDE_PARENT_SCOPE,
        "parent_has_no_active_dir",
        db.create_session,
        parent_session_id=root,
        spawn_kind="delegate",
        active_dir=str(tree["repo"]),
    )


def test_fork_copies_the_sources_current_dir_and_write_root(
    db: StateDB, tree: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The transcript clone takes a Postgres advisory lock; the row mint is what is under test here.
    monkeypatch.setattr(db, "_clone_join_rows_in_conn", lambda session, **kw: 0)
    monkeypatch.setattr(db, "_copy_ledger_prefix_in_conn", lambda session, **kw: 0)
    source = db.create_session(active_dir=str(tree["repo"]), write_root=str(tree["repo"]))
    db.set_session_active_dir(source, str(tree["deep"]))
    fork = db.create_fork_session(
        source,
        fork_mode="branch",
        forked_at_message_uuid=None,
        message_watermark=None,
        worker_sdk_session_id=None,
        fork_state={},
        active_agent_id="code_dev",
    )
    row = db.get_session(fork)
    assert row is not None and row["spawn_kind"] == "fork"
    assert (row["active_dir"], row["write_root"]) == (_norm(tree["deep"]), _norm(tree["repo"]))
    detach = db.create_session(parent_session_id=source, spawn_kind="detach")
    assert _dirs(db, detach) == (_norm(tree["deep"]), _norm(tree["repo"]))


def test_set_active_dir_moves_only_the_active_dir(db: StateDB, tree: dict[str, Path]) -> None:
    sid = db.create_session(active_dir=str(tree["pkg"]))
    db.set_session_active_dir(sid, str(tree["other"]))  # bounds are authority's job, not the store's
    assert _dirs(db, sid) == (_norm(tree["other"]), _norm(tree["pkg"]))
    _refused(INVALID_PATH, "not_absolute_or_invalid", db.set_session_active_dir, sid, "rel")
    plain = db.create_session()
    _refused(INVALID_PATH, "not_a_code_session", db.set_session_active_dir, plain, str(tree["repo"]))
    with pytest.raises(LookupError):
        db.set_session_active_dir("deadbeef", str(tree["repo"]))


def test_set_write_root_narrows_children_and_frees_roots(db: StateDB, tree: dict[str, Path]) -> None:
    root = db.create_session(active_dir=str(tree["pkg"]))
    db.set_session_write_root(root, str(tree["repo"]))  # the user may widen a root
    assert _dirs(db, root)[1] == _norm(tree["repo"])
    child = db.create_session(parent_session_id=root, spawn_kind="delegate")
    db.set_session_write_root(child, str(tree["deep"]))
    assert _dirs(db, child)[1] == _norm(tree["deep"])
    _refused(OUTSIDE_PARENT_SCOPE, "write_root_widens", db.set_session_write_root, child, str(tree["other"]))
    _refused(INVALID_PATH, "not_a_directory", db.set_session_write_root, child, str(tree["repo"] / "missing"))
    plain = db.create_session()
    _refused(INVALID_PATH, "not_a_code_session", db.set_session_write_root, plain, str(tree["repo"]))
    with pytest.raises(LookupError):
        db.set_session_write_root("deadbeef", str(tree["repo"]))


def test_session_directory_reads_and_persists_through_the_store(db: StateDB, tree: dict[str, Path]) -> None:
    root = db.create_session(active_dir=str(tree["repo"]))
    child = db.create_session(parent_session_id=root, spawn_kind="delegate", active_dir="pkg")
    directory = SessionDirectory(db.get_session, persist=db.set_session_active_dir, ttl_s=0.0)
    view = directory.resolve(child)
    assert view is not None
    assert view.active_dir.logical == _norm(tree["pkg"])
    assert view.write_root is not None and view.write_root.logical == _norm(tree["repo"])
    assert directory.resolve(db.create_session()) is None  # a non-code session has no view

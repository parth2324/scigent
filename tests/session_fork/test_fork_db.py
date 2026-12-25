"""DB-side fork tests WITHOUT Postgres (none is available in this dev env).

``StateDB`` fork methods run against a recording fake ``Session``; the scigent-side entry points
(``branch_session`` / ``recover_session``) run against a fake StateDB. What this cannot prove — the
SQL executing on a real Postgres, the CHECK constraints firing — is covered only by the model /
migration structure tests at the bottom; a Postgres-backed run is still owed.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from session_fork.synthetic import TranscriptBuilder

from scigent.sessions import fork as F
from scigent.state.db import StateDB

DELEGATE = "mcp__scigent_tools__delegate_parallel"


class _Result:
    def __init__(self, rows: list[dict[str, Any]] | None = None, rowcount: int = 0) -> None:
        self._rows = rows or []
        self.rowcount = rowcount

    def mappings(self) -> _Result:
        return self

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self._rows)

    def first(self) -> Any:
        return self._rows[0] if self._rows else None


class FakeSession:
    """Records ``execute`` calls; answers by the first matching SQL substring in ``answers``."""

    def __init__(self, answers: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.answers = answers or {}

    def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _Result:
        sql = str(stmt)
        self.calls.append((sql, dict(params or {})))
        for needle, rows in self.answers.items():
            if needle in sql:
                return _Result(rows)
        return _Result()


def _fake_db(session: FakeSession, monkeypatch: pytest.MonkeyPatch) -> tuple[StateDB, list[tuple[str, dict]]]:
    db = StateDB.__new__(StateDB)
    log: list[tuple[str, dict]] = []

    @contextmanager
    def _session() -> Iterator[FakeSession]:
        log.append(("txn", {}))
        yield session

    def _create(sess: Any, **kw: Any) -> str:
        assert sess is session
        log.append(("create", kw))
        return "fork0001"

    def _clone(sess: Any, **kw: Any) -> int:
        assert sess is session
        log.append(("clone", kw))
        return 3

    monkeypatch.setattr(db, "_session", _session)
    monkeypatch.setattr(db, "_create_session_in_conn", _create)
    monkeypatch.setattr(db, "_clone_join_rows_in_conn", _clone)
    return db, log


def test_create_fork_session_one_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    sess = FakeSession()
    db, log = _fake_db(sess, monkeypatch)
    state = {"v": 1, "mode": "branch", "child_stubs": []}
    fid = db.create_fork_session(
        "src1",
        fork_mode="branch",
        forked_at_message_uuid="u-1",
        message_watermark=42,
        worker_sdk_session_id="cli-fork",
        fork_state=state,
        active_agent_id="scigent_host",
    )
    assert fid == "fork0001"
    assert [k for k, _ in log] == ["txn", "create", "clone"]  # ONE transaction
    create = log[1][1]
    assert create["parent_session_id"] == "src1" and create["spawn_kind"] == "fork"
    assert create["inherit_context"] is False  # never share a context tip that may describe post-cut turns
    assert log[2][1] == {"src_session_id": "src1", "dst_session_id": "fork0001", "max_message_id": 42}
    update_sql, params = sess.calls[0]
    assert "fork_mode" in update_sql and "forked_at_message_uuid" in update_sql and "fork_state" in update_sql
    assert params["mode"] == "branch" and params["uuid"] == "u-1" and params["worker"] == "cli-fork"
    assert json.loads(params["state"]) == state
    assert "last_turn_id" in sess.calls[-1][0]


@pytest.mark.parametrize("mode", ["delegation", "context", "recovery", "bogus"])
def test_create_fork_session_refuses_non_row_modes(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    db, log = _fake_db(FakeSession(), monkeypatch)
    with pytest.raises(ValueError):
        db.create_fork_session(
            "src1",
            fork_mode=mode,
            forked_at_message_uuid=None,
            message_watermark=None,
            worker_sdk_session_id=None,
            fork_state={},
            active_agent_id="scigent_host",
        )
    assert log == []


def test_fork_state_inputs_reads_children_only(monkeypatch: pytest.MonkeyPatch) -> None:
    sess = FakeSession({"FROM sessions WHERE parent_session_id": [{"id": "c1", "status": "completed"}]})
    db, _ = _fake_db(sess, monkeypatch)
    inputs = db.fork_state_inputs("src1")
    assert isinstance(inputs, F.ComplexStateInputs)
    assert inputs.children == ({"id": "c1", "status": "completed"},)
    assert all(p == {"sid": "src1"} for _, p in sess.calls)
    assert len(sess.calls) == 1 and "spawn_kind = 'delegate'" in sess.calls[0][0]
    # LEDGER_ONLY.md: no brief/memo tables are read (they no longer exist).
    assert not any("research_" in sql for sql, _ in sess.calls)


def test_get_fork_info(monkeypatch: pytest.MonkeyPatch) -> None:
    sess = FakeSession(
        {
            "fork_mode": [
                {
                    "parent_session_id": "src1",
                    "fork_mode": "branch",
                    "forked_at_message_uuid": "u-1",
                    "fork_state": json.dumps({"v": 1}),
                }
            ]
        }
    )
    db, _ = _fake_db(sess, monkeypatch)
    assert db.get_fork_info("f1") == {
        "forked_from_session_id": "src1",
        "fork_mode": "branch",
        "forked_at_message_uuid": "u-1",
        "fork_state": {"v": 1},
    }
    assert "fork_mode IS NOT NULL" in sess.calls[0][0]  # a legacy /fork row is not a §3.0 fork
    db2, _ = _fake_db(FakeSession(), monkeypatch)
    assert db2.get_fork_info("f1") is None


def test_relink_is_compare_and_swap(monkeypatch: pytest.MonkeyPatch) -> None:
    hit = FakeSession({"UPDATE sessions SET worker_sdk_session_id": [{"id": "s1"}]})
    db, _ = _fake_db(hit, monkeypatch)
    assert db.relink_worker_session_for_recovery("s1", expected_sdk_session_id="old", new_sdk_session_id="new")
    sql, params = hit.calls[0]
    assert "worker_sdk_session_id = :expected" in sql and params == {"new": "new", "id": "s1", "expected": "old"}
    miss, _ = _fake_db(FakeSession(), monkeypatch)
    assert not miss.relink_worker_session_for_recovery("s1", expected_sdk_session_id="old", new_sdk_session_id="n")


# ------------------------------------------------------------------ scigent-side entry points (fake StateDB)


class FakeStateDB:
    def __init__(self, row: dict[str, Any] | None, inputs: F.ComplexStateInputs | None = None) -> None:
        self.row = row
        self.inputs = inputs or F.ComplexStateInputs()
        self.created: list[dict[str, Any]] = []
        self.relinks: list[tuple[str, str, str]] = []
        self.relink_ok = True
        self.fail_create = False

    def get_session(self, sid: str) -> dict[str, Any] | None:
        return self.row

    def fork_state_inputs(self, sid: str, **kw: Any) -> F.ComplexStateInputs:
        self.inputs_kw = kw
        return self.inputs

    def create_fork_session(self, source: str, **kw: Any) -> str:
        if self.fail_create:
            raise RuntimeError("db down")
        self.created.append({"source": source, **kw})
        return "fork0001"

    def relink_worker_session_for_recovery(self, sid: str, *, expected_sdk_session_id: str, new_sdk_session_id: str):
        self.relinks.append((sid, expected_sdk_session_id, new_sdk_session_id))
        return self.relink_ok


@pytest.fixture
def enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(F.FORK_PRIMITIVE_ENV, "1")


def _cli_session(cfg: Path) -> tuple[TranscriptBuilder, str]:
    t = TranscriptBuilder()
    t.user("first")
    t.assistant_text("reply")
    t.user("DELEGATE")
    cut = t.assistant_tool_uses(("toolu_d1", DELEGATE, {}))
    t.tool_result("toolu_d1", "real")
    t.write_into(cfg)
    return t, cut


def test_branch_session_is_behind_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(F.FORK_PRIMITIVE_ENV, raising=False)
    db = FakeStateDB({"id": "S1"})
    with pytest.raises(F.ForkPrimitiveDisabled):
        F.branch_session(db, "S1", message_watermark=None)  # type: ignore[arg-type]
    with pytest.raises(F.ForkPrimitiveDisabled):
        F.recover_session(db, "S1", up_to_message_id="x")  # type: ignore[arg-type]
    assert db.created == []


def test_branch_session_db_only(enabled: None) -> None:
    inputs = F.ComplexStateInputs(children=({"id": "c1", "status": "running"},))
    db = FakeStateDB({"id": "S1", "active_agent_id": "scigent_host", "worker_sdk_session_id": None}, inputs)
    assert F.branch_session(db, "S1", message_watermark=17) == "fork0001"  # type: ignore[arg-type]
    (call,) = db.created
    assert call["source"] == "S1" and call["fork_mode"] == "branch" and call["message_watermark"] == 17
    assert call["worker_sdk_session_id"] is None and call["forked_at_message_uuid"] is None
    assert call["fork_state"]["child_stubs"][0]["child_session_id"] == "c1"
    assert set(call["fork_state"]) == {"v", "mode", "source_session_id", "child_stubs"}


def test_branch_session_refuses_delegate_and_unknown(enabled: None) -> None:
    with pytest.raises(F.ForkError):
        F.branch_session(FakeStateDB({"id": "C", "spawn_kind": "delegate"}), "C", message_watermark=None)  # type: ignore[arg-type]
    with pytest.raises(F.ForkError):
        F.branch_session(FakeStateDB(None), "nope", message_watermark=None)  # type: ignore[arg-type]


def test_branch_session_with_cli_fork(enabled: None, tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    t, cut = _cli_session(cfg)
    db = FakeStateDB({"id": "S1", "active_agent_id": "scigent_host", "worker_sdk_session_id": t.session_id})
    F.branch_session(db, "S1", message_watermark=9, forked_at_message_uuid=cut, config_dir=cfg)  # type: ignore[arg-type]
    (call,) = db.created
    fork_sid = call["worker_sdk_session_id"]
    assert fork_sid and fork_sid != t.session_id and call["forked_at_message_uuid"] == cut
    assert call["fork_state"]["cli_stubbed_tool_use_ids"] == ["toolu_d1"]
    entries = F.read_chain_entries(F.locate_session_file(fork_sid, config_dir=cfg))
    F.assert_no_redispatch(entries)
    assert "S1" in entries[-1]["message"]["content"][0]["content"]


def test_branch_session_db_failure_removes_cli_fork(enabled: None, tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    t, cut = _cli_session(cfg)
    db = FakeStateDB({"id": "S1", "worker_sdk_session_id": t.session_id})
    db.fail_create = True
    with pytest.raises(RuntimeError):
        F.branch_session(db, "S1", message_watermark=None, forked_at_message_uuid=cut, config_dir=cfg)  # type: ignore[arg-type]
    assert [p.stem for p in cfg.glob("projects/*/*.jsonl")] == [t.session_id]


def test_recover_session_relinks_by_cas(enabled: None, tmp_path: Path) -> None:
    cfg = tmp_path / "cfg"
    t, cut = _cli_session(cfg)
    db = FakeStateDB({"id": "S1", "worker_sdk_session_id": t.session_id})
    cli = F.recover_session(db, "S1", up_to_message_id=cut, config_dir=cfg)  # type: ignore[arg-type]
    assert db.relinks == [("S1", t.session_id, cli.session_id)] and db.created == []
    body = F.read_chain_entries(cli.path)[-1]["message"]["content"][0]["content"]
    assert "process was lost" in body

    db.relink_ok = False
    with pytest.raises(F.ForkError):
        F.recover_session(db, "S1", up_to_message_id=cut, config_dir=cfg)  # type: ignore[arg-type]
    assert sorted(p.stem for p in cfg.glob("projects/*/*.jsonl")) == sorted([t.session_id, cli.session_id])

    with pytest.raises(F.ForkError):
        F.recover_session(FakeStateDB({"id": "S2", "worker_sdk_session_id": None}), "S2", up_to_message_id=cut)  # type: ignore[arg-type]


# ------------------------------------------------------------------ model + migration structure


def test_model_declares_fork_columns_and_checks() -> None:
    from scigent.state.models import Session_

    cols = Session_.__table__.columns
    for name in ("fork_mode", "forked_at_message_uuid", "fork_state"):
        assert cols[name].nullable
    assert "forked_from_session_id" not in cols  # the source is parent_session_id (one home per fact)
    checks = {c.name for c in Session_.__table__.constraints if isinstance(c, sa.CheckConstraint)}
    assert {"ck_sessions_fork_mode", "ck_sessions_fork_fields_need_mode"} <= checks


def test_migration_is_the_single_head_and_matches_head_file() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    root = Path(__file__).resolve().parents[2]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    rev = script.get_revision("2243ce6f1597")
    assert rev.down_revision == "3f9d2c7a1e60"
    head_file = [
        ln.strip()
        for ln in (root / "alembic" / "HEAD").read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.startswith("#")
    ]
    assert head_file[-1] in script.get_heads()
    source = Path(rev.path).read_text(encoding="utf-8")
    for name in ("fork_mode", "forked_at_message_uuid", "fork_state", "ck_sessions_fork_mode"):
        assert name in source

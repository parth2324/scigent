"""Wave-1 integration seams: cross-owner edits applied when the workstreams were joined.

No Postgres and no CLI here: DB methods run against a recording fake ``Session`` (the same
technique as ``tests/session_fork/test_fork_db.py``), and process-tree wiring uses fakes.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------------------------
# onboarding doctor row (plan 0.5 / 0.7)
# ---------------------------------------------------------------------------------------------


def test_doctor_auth_mode_reports_config_dir_writability_and_reseed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.onboarding import _check_auth_mode

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "dummy")
    target = tmp_path / "not-yet" / "claude_config"
    monkeypatch.setenv("SCIGENT_CLAUDE_CONFIG_DIR", str(target))
    row = _check_auth_mode()
    assert row.ok
    assert row.detail.startswith("oauth_token;")
    assert str(target) in row.detail and "(writable)" in row.detail
    assert "reseed once" in row.detail

    # Subscription only: an API key alone is not an auth mode (the worker never receives it).
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")
    row = _check_auth_mode()
    assert row.ok and "login" in row.detail


def test_doctor_imports_psutil() -> None:
    from scigent.onboarding import _check_dep

    assert _check_dep("psutil").ok
    src = (ROOT / "scigent/onboarding.py").read_text(encoding="utf-8")
    assert '"yaml", "psutil")' in src


# ---------------------------------------------------------------------------------------------
# config: CLI worker config dir comes from the worker_env helper
# ---------------------------------------------------------------------------------------------


def test_config_claude_worker_config_dir_uses_helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.config import ScigentConfig
    from scigent.model.providers.worker_env import resolve_worker_config_dir

    monkeypatch.setenv("SCIGENT_CLAUDE_CONFIG_DIR", str(tmp_path / "cc"))
    assert ScigentConfig().claude_worker_config_dir == resolve_worker_config_dir() == tmp_path / "cc"


# ---------------------------------------------------------------------------------------------
# sessions/fork.py: every offline fork seeds the provider ledger
# ---------------------------------------------------------------------------------------------


def test_offline_fork_registers_with_provider_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from session_fork.synthetic import TranscriptBuilder

    from scigent.model.providers import claude_code
    from scigent.sessions import fork as F

    seen: list[tuple[str, str | None]] = []
    monkeypatch.setattr(claude_code, "register_forked_sdk_session", lambda f, p: seen.append((f, p)))
    t = TranscriptBuilder()
    t.user("hi")
    a1 = t.assistant_text("hello")
    t.write_into(tmp_path / "cfg")
    out = F.offline_fork(t.session_id, up_to_message_id=a1, config_dir=tmp_path / "cfg")
    assert seen == [(out.session_id, t.session_id)]


def test_register_forked_sdk_session_seeds_ledger() -> None:
    from scigent.model.providers import claude_code

    claude_code.register_forked_sdk_session("fork-int-1", "parent-unknown")
    state = claude_code._SESSION_LEDGER.get("fork-int-1")
    assert state is not None and state.cumulative_cost_usd == 0.0


# ---------------------------------------------------------------------------------------------
# worker_process.py: TrackedTree on spawn, tree.kill / tree.close on teardown, capacity wiring
# ---------------------------------------------------------------------------------------------


class _FakeTree:
    def __init__(self) -> None:
        self.killed = 0
        self.closed = 0

    def kill(self, timeout_s: float = 5.0) -> None:
        self.killed += 1

    def close(self) -> None:
        self.closed += 1


class _FakeClient:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.disconnects = 0

    async def disconnect(self) -> None:
        self.disconnects += 1
        if self.fail:
            raise RuntimeError("dead")


def _live(monkeypatch: pytest.MonkeyPatch) -> Any:
    from scigent.model.providers import worker_process as wp

    lt = wp.LoopThread("int-test")
    live = wp.LiveSession("k", object(), "fp", lt, wp.WorkerProcessConfig(sweep_interval_s=None))
    monkeypatch.setattr(wp, "_kill_tree", lambda pid: pytest.fail("fallback sweep used despite a tracker"))
    return wp, lt, live


@pytest.mark.parametrize(
    ("kill", "fail", "want_killed", "want_closed"),
    [(False, False, 0, 1), (True, False, 1, 1), (False, True, 1, 0)],
)
def test_teardown_uses_tracked_tree(monkeypatch: pytest.MonkeyPatch, kill: bool, fail: bool, want_killed: int, want_closed: int) -> None:
    wp, lt, live = _live(monkeypatch)
    try:
        tree, client = _FakeTree(), _FakeClient(fail=fail)
        live.client, live.pid, live.tree = client, 4242, tree
        lt.call(live.teardown(kill=kill))
        assert client.disconnects == 1
        assert (tree.killed, tree.closed) == (want_killed, want_closed)
        assert live.tree is None and live.pid is None
    finally:
        lt.stop()


def test_spawn_tracks_cli_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    wp, lt, live = _live(monkeypatch)
    tracked: list[int] = []

    class _Proc:
        pid = 777

    class _Client:
        def __init__(self, opts: Any) -> None:
            self._transport = type("T", (), {"_process": _Proc()})()

        async def connect(self) -> None:
            return None

    monkeypatch.setattr(wp, "ClaudeSDKClient", _Client)
    monkeypatch.setattr(live, "_build_options", lambda: None)
    monkeypatch.setattr(wp.proc_tree, "track", lambda pid: tracked.append(pid) or _FakeTree())
    try:
        lt.call(live.spawn())
        assert tracked == [777] and isinstance(live.tree, _FakeTree)
    finally:
        lt.stop()


def test_get_manager_capacity_off_is_null(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.model.providers import worker_process as wp

    monkeypatch.delenv("SCIGENT_CAPACITY_MANAGER", raising=False)
    cfg = wp.WorkerProcessConfig(sweep_interval_s=None)
    assert wp._capacity_wiring(cfg) == (cfg, None)


def test_get_manager_capacity_on_uses_weight_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.model.providers import worker_process as wp
    from scigent.runtime import capacity

    monkeypatch.setenv("SCIGENT_CAPACITY_MANAGER", "1")
    capacity.reset_capacity_manager()
    try:
        cfg, sem = wp._capacity_wiring(None)
        mgr = capacity.get_capacity_manager()
        assert isinstance(sem, capacity.WeightCapacityAdapter)
        assert cfg is not None and cfg.host_weight_mb == mgr.host_weight_mb()
        assert cfg.idle_ttl_s == float(mgr.caps.session_idle_ttl_s)
    finally:
        capacity.reset_capacity_manager()


# ---------------------------------------------------------------------------------------------
# item 2.7: resident-agent cap and DB pool sizing
# ---------------------------------------------------------------------------------------------


def test_db_pool_size_static_when_capacity_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.config import ScigentConfig
    from scigent.state.engine import _pool_size

    monkeypatch.delenv("SCIGENT_CAPACITY_MANAGER", raising=False)
    assert _pool_size(ScigentConfig()) == 5


def test_db_pool_size_derived_when_capacity_on(monkeypatch: pytest.MonkeyPatch) -> None:
    from scigent.config import ScigentConfig
    from scigent.runtime import capacity
    from scigent.state.engine import _pool_size

    monkeypatch.setenv("SCIGENT_CAPACITY_MANAGER", "1")
    capacity.reset_capacity_manager()
    try:
        cfg = ScigentConfig()
        assert _pool_size(cfg) == capacity.get_capacity_manager(cfg).caps.db_pool_size
    finally:
        capacity.reset_capacity_manager()


def test_runner_eviction_reads_max_resident_agents() -> None:
    src = (ROOT / "scigent/gateway/runner.py").read_text(encoding="utf-8")
    assert 'len(self._agents) > getattr(self.config, "max_resident_agents", _MAX_SESSIONS)' in src
    from scigent.config import ScigentConfig
    from scigent.gateway import runner

    assert ScigentConfig().max_resident_agents == runner._MAX_SESSIONS == 64


# ---------------------------------------------------------------------------------------------
# item 2.8: launcher pins the desktop capacity profile
# ---------------------------------------------------------------------------------------------


def test_launcher_child_env_sets_desktop_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    sys.path.insert(0, str(ROOT / "packaging/launcher"))
    try:
        from scigent_launcher import core
    finally:
        sys.path.pop(0)

    layout = type("L", (), {"app_dir": tmp_path, "pg_bin": None})()  # no bundled Postgres: pg_dump on PATH
    kw = dict(scigent_home=tmp_path, pg_port=1, password="p", db_name="d")
    monkeypatch.delenv("SCIGENT_CAPACITY_PROFILE", raising=False)
    assert core.child_env(layout, **kw)["SCIGENT_CAPACITY_PROFILE"] == "desktop"
    monkeypatch.setenv("SCIGENT_CAPACITY_PROFILE", "server")
    assert core.child_env(layout, **kw)["SCIGENT_CAPACITY_PROFILE"] == "server"


# ---------------------------------------------------------------------------------------------
# state/db.py: interrupted CAS, outbox-in-CAS, merge_delegate_runtime
# ---------------------------------------------------------------------------------------------


class _Result:
    def __init__(self, rows: list[Any] | None = None, rowcount: int = 0) -> None:
        self._rows = rows or []
        self.rowcount = rowcount

    def first(self) -> Any:
        return self._rows[0] if self._rows else None


class _FakeSession:
    def __init__(self, rowcount: int = 1, select_row: Any = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.rowcount = rowcount
        self.select_row = select_row

    def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> _Result:
        sql = str(stmt)
        self.calls.append((sql, dict(params or {})))
        if sql.startswith("UPDATE sessions SET status"):
            return _Result(rowcount=self.rowcount)
        if sql.startswith("SELECT delegate_runtime"):
            return _Result([self.select_row] if self.select_row is not None else [])
        return _Result(rowcount=1)


def _db(session: _FakeSession, monkeypatch: pytest.MonkeyPatch) -> Any:
    from scigent.state.db import StateDB

    db = StateDB.__new__(StateDB)

    @contextmanager
    def _session() -> Iterator[_FakeSession]:
        yield session

    monkeypatch.setattr(db, "_session", _session)
    return db


def test_finalize_accepts_interrupted_only_from_active(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _FakeSession()
    db = _db(s, monkeypatch)
    kw = dict(status="interrupted", exit_reason="fanout_process_lost", iterations_used=None)
    assert db.finalize_deferred_delegate_outcome("c1", expected_status="active", **kw) is True
    assert s.calls[0][1]["status"] == "interrupted"
    with pytest.raises(ValueError):
        db.finalize_deferred_delegate_outcome("c1", expected_status="awaiting_late_return", **kw)


def test_finalize_outbox_written_in_cas_transaction_only_when_won(monkeypatch: pytest.MonkeyPatch) -> None:
    outbox = {"parent_session_id": "p1", "event_json": "{}", "background_task_id": "bg1"}
    kw = dict(expected_status="active", status="completed", exit_reason="done", iterations_used=2, outbox=outbox)

    won = _FakeSession(rowcount=1)
    assert _db(won, monkeypatch).finalize_deferred_delegate_outcome("c1", **kw) is True
    assert len(won.calls) == 2 and won.calls[1][0].startswith("INSERT INTO child_finished_events")
    params = won.calls[1][1]
    assert params["terminal_key"] == "c1" == params["child"] and params["parent"] == "p1" and params["task"] == "bg1"

    lost = _FakeSession(rowcount=0)
    assert _db(lost, monkeypatch).finalize_deferred_delegate_outcome("c1", **kw) is False
    assert len(lost.calls) == 1

    with pytest.raises(ValueError, match="outbox"):
        _db(_FakeSession(), monkeypatch).finalize_deferred_delegate_outcome(
            "c1", **{**kw, "outbox": {"parent_session_id": "p1"}}
        )


def test_merge_delegate_runtime_locks_and_merges(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    s = _FakeSession(select_row=('{"tool_grant": ["a"], "fanout_state": "old"}',))
    _db(s, monkeypatch).merge_delegate_runtime("c1", {"fanout_state": "running", "x": 1})
    assert "FOR UPDATE" in s.calls[0][0]
    assert json.loads(s.calls[1][1]["runtime"]) == {"tool_grant": ["a"], "fanout_state": "running", "x": 1}

    missing = _FakeSession(select_row=None)
    _db(missing, monkeypatch).merge_delegate_runtime("gone", {"a": 1})
    assert len(missing.calls) == 1


def test_terminal_key_model_matches_migration() -> None:
    from scigent.state.models import ChildFinishedEventRow

    table = ChildFinishedEventRow.__table__
    assert table.c.terminal_key.nullable
    idx = {i.name: i for i in table.indexes}["uq_child_finished_terminal_key"]
    assert idx.unique and [c.name for c in idx.columns] == ["terminal_key"]
    assert isinstance(table.c.terminal_key.type, sa.String)


# ---------------------------------------------------------------------------------------------
# cost: undated CLI ids resolve to their unique dated pricing entry
# ---------------------------------------------------------------------------------------------


def test_undated_cli_model_id_resolves_to_dated_pricing() -> None:
    from scigent.model.cost import ZERO_PRICING, get_model_pricing

    assert get_model_pricing("claude-haiku-4-5") == get_model_pricing("claude-haiku-4-5-20251001") != ZERO_PRICING
    assert get_model_pricing("claude-nope-1") is ZERO_PRICING


# ---------------------------------------------------------------------------------------------
# alembic: one head, and HEAD names it
# ---------------------------------------------------------------------------------------------


def test_alembic_single_head_matches_head_file() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    heads = ScriptDirectory.from_config(cfg).get_heads()
    lines = [ln.strip() for ln in (ROOT / "alembic/HEAD").read_text(encoding="utf-8").splitlines()]
    marker = [ln for ln in lines if ln and not ln.startswith("#")][-1]
    assert heads == [marker]

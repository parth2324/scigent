"""Alembic revision c4a9e1f7b2d3 (provider-neutral model CHECKs on ``sessions``), X1.

No Postgres here: the data UPDATEs EXECUTE against sqlite (the constraint swap is recorded instead,
sqlite cannot ALTER a CHECK), the whole revision is rendered offline for Postgres, and the real chain
run lives in ``test_migration_upgrade_pg.py`` (``SCIGENT_TEST_PG``).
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

from scigent.state.models import Base

_ROOT = Path(__file__).resolve().parents[2]
_REVISION_ID = "c4a9e1f7b2d3"
_REVISION = _ROOT / "alembic" / "versions" / f"2026_12_24_1200-{_REVISION_ID}_provider_neutral_model_checks.py"
_CHECKS = ("ck_sessions_host_model_override", "ck_sessions_specialist_model_override", "ck_sessions_worker_model_pin")


def _load_revision():
    spec = importlib.util.spec_from_file_location("provider_neutral_model_checks_revision", _REVISION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_chains_after_manual_sort_keys() -> None:
    # a3f7c2e9d4b1 (session_active_dir) chains after it; the HEAD pin lives in
    # test_session_active_dir_migration.py.
    module = _load_revision()
    assert module.revision == _REVISION_ID and module.down_revision == "d7e679558adf"
    cfg = Config()
    cfg.set_main_option("script_location", str(_ROOT / "alembic"))
    assert ScriptDirectory.from_config(cfg).get_revision("a3f7c2e9d4b1").down_revision == _REVISION_ID


_ROWS = [
    # id, host_model_override, specialist_model_override, worker_model_pin, worker_effort_pin
    ("root_grok", "grok-4.6", "deepseek-v4-flash-0731", None, None),
    ("root_claude", "claude-opus-5", "claude-sonnet-5", None, None),
    ("child_deepseek", None, None, "DeepSeek-V4-flash-0731", "xhigh"),
    ("child_claude", None, None, "claude-sonnet-5", "high"),
    ("child_new_vendor", None, None, "some-future-model", "low"),
]


def _run(module, fn_name: str, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, tuple], list[tuple]]:
    swaps: list[tuple] = []
    monkeypatch.setattr(module, "_replace_checks", lambda *checks: swaps.append(checks))
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE sessions (id VARCHAR PRIMARY KEY, host_model_override VARCHAR, "
                "specialist_model_override VARCHAR, worker_model_pin VARCHAR, worker_effort_pin VARCHAR)"
            )
        )
        for row in _ROWS:
            conn.execute(
                sa.text("INSERT INTO sessions VALUES (:a, :b, :c, :d, :e)"), dict(zip("abcde", row, strict=True))
            )
        with Operations.context(MigrationContext.configure(conn)):
            getattr(module, fn_name)()
        rows = {r[0]: tuple(r[1:]) for r in conn.execute(sa.text("SELECT * FROM sessions")).all()}
    return rows, swaps


def test_upgrade_nulls_removed_vendor_selections_and_whole_pin_pairs(monkeypatch: pytest.MonkeyPatch) -> None:
    rows, swaps = _run(_load_revision(), "upgrade", monkeypatch)
    assert rows == {
        "root_grok": (None, None, None, None),
        "root_claude": ("claude-opus-5", "claude-sonnet-5", None, None),
        "child_deepseek": (None, None, None, None),  # the pair goes together (pin_pair CHECK)
        "child_claude": (None, None, "claude-sonnet-5", "high"),
        "child_new_vendor": (None, None, "some-future-model", "low"),
    }
    (checks,) = swaps
    assert all("LENGTH(TRIM(" in check for check in checks)
    assert not any(vendor in "".join(checks) for vendor in ("grok", "deepseek", "claude", "opus", "sonnet"))


def test_downgrade_nulls_values_the_old_lists_refuse(monkeypatch: pytest.MonkeyPatch) -> None:
    rows, swaps = _run(_load_revision(), "downgrade", monkeypatch)
    assert rows["child_new_vendor"] == (None, None, None, None)
    assert rows["root_claude"] == ("claude-opus-5", "claude-sonnet-5", None, None)
    assert rows["child_claude"] == (None, None, "claude-sonnet-5", "high")
    (checks,) = swaps
    assert "'claude-opus-5'" in checks[0] and "LIKE '%sonnet%'" in checks[2]


def test_postgres_render_swaps_exactly_the_three_checks() -> None:
    module = _load_revision()

    def render(fn) -> list[str]:
        buffer = io.StringIO()
        context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer})
        with Operations.context(context):
            fn()
        return [s.strip() for s in buffer.getvalue().split(";") if s.strip()]

    for fn in (module.upgrade, module.downgrade):
        statements = render(fn)
        assert [s for s in statements if s.startswith("ALTER TABLE")] == [
            *(f"ALTER TABLE sessions DROP CONSTRAINT {name}" for name in _CHECKS),
            *(s for s in statements if s.startswith("ALTER TABLE sessions ADD CONSTRAINT")),
        ]
        assert [s.split()[5] for s in statements if "ADD CONSTRAINT" in s] == list(_CHECKS)
        assert sum(s.startswith("UPDATE sessions") for s in statements) == 3


def test_models_mirror_the_revision() -> None:
    table = Base.metadata.tables["sessions"]
    sql = {c.name: str(c.sqltext) for c in table.constraints if isinstance(c, sa.CheckConstraint)}
    assert sql["ck_sessions_host_model_override"] == (
        "host_model_override IS NULL OR LENGTH(TRIM(host_model_override)) > 0"
    )
    assert sql["ck_sessions_specialist_model_override"] == (
        "specialist_model_override IS NULL OR LENGTH(TRIM(specialist_model_override)) > 0"
    )
    assert sql["ck_sessions_worker_model_pin"] == "worker_model_pin IS NULL OR LENGTH(TRIM(worker_model_pin)) > 0"
    assert "grok" not in "".join(sql.values()) and "deepseek" not in "".join(sql.values())

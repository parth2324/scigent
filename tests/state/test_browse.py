"""scigent.state.browse: the data browser's read-only table access and its memory edits.

Runs on the sqlite StateDB harness (``state/ledger_support.py``): the read-only guard is SQLite's
``PRAGMA query_only`` there (Postgres uses a read-only transaction, same code path otherwise).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.pool import StaticPool

from scigent.state import browse
from scigent.state.db import StateDB
from scigent.state.models import Base

# Built at runtime so no scanner mistakes the test for a leak; matches the anthropic_key shape.
SECRET = "sk-ant-api03-" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2H1g0F9e8D7c6B5a4" + "-QrStUvWx"
TABLES = ("users", "projects", "project_memory", "user_prefs")


def _engine() -> sa.Engine:
    return sa.create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})


@pytest.fixture
def engine() -> Iterator[sa.Engine]:
    eng = _engine()
    meta = sa.MetaData()
    sa.Table(
        "notes",
        meta,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("body", sa.Text),
        sa.Column("payload", sa.JSON),
        sa.Column("api_key", sa.String),
        sa.Column("tokens_total", sa.Integer),
        sa.Column("blob", sa.LargeBinary),
    )
    sa.Table("empty", meta, sa.Column("k", sa.String, primary_key=True))
    sa.Table("messages", meta, sa.Column("id", sa.Integer, primary_key=True), sa.Column("content", sa.Text))
    sa.Table("alembic_version", meta, sa.Column("version_num", sa.String, primary_key=True))
    meta.create_all(eng)
    rows = [
        {"id": n, "body": f"note {n}", "payload": {"n": n}, "api_key": "plain", "tokens_total": n, "blob": b"xy"}
        for n in range(1, 451)
    ]
    rows[0]["body"] = f"token is {SECRET} ok"
    rows[1]["body"] = "done 100%_now"
    rows[2]["body"] = "done 100x_now"
    rows[3]["body"] = "done 100%znow"
    rows[4]["body"] = "back\\slash here"
    rows[5]["payload"] = {"auth": f"Bearer {SECRET}"}
    with eng.begin() as conn:
        conn.execute(meta.tables["notes"].insert(), rows)
        conn.execute(meta.tables["messages"].insert(), [{"id": 1, "content": "a private conversation"}])
    yield eng
    eng.dispose()


def _state_db() -> StateDB:
    eng = _engine()
    Base.metadata.create_all(eng, tables=[Base.metadata.tables[n] for n in TABLES])
    with eng.begin() as conn:
        conn.execute(sa.text("INSERT INTO users(id, name) VALUES (1, 'local'), (2, 'other')"))
        conn.execute(
            sa.text(
                "INSERT INTO projects(id, user_id, name, is_default) VALUES (1, 1, 'default', 1), (2, 2, 'Atlas', 1)"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO project_memory(id, user_id, project_id, scope, content, category) VALUES "
                "(1, 1, 1, 'project', 'Raw data is read-only', 'convention'), "
                "(2, 1, 2, 'project', 'Atlas uses hg38', 'domain'), "
                "(3, 2, 1, 'project', 'someone else', 'general')"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO user_prefs(id, user_id, category, content, status) VALUES "
                "(1, 1, 'constraint', 'Be concise', 'active'), (2, 1, 'preference', 'old', 'retracted')"
            )
        )
    db = StateDB.__new__(StateDB)
    db._engine = eng  # type: ignore[attr-defined]
    return db


@pytest.fixture
def state_db() -> Iterator[StateDB]:
    db = _state_db()
    yield db
    db._engine.dispose()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------------------- tables


class _SqlSpy:
    """Records every SQL statement the engine runs (the "SQL echo")."""

    def __init__(self, engine: sa.Engine) -> None:
        self.statements: list[str] = []
        sa.event.listen(engine, "before_cursor_execute", self._record)
        self._engine = engine

    def _record(self, _conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        self.statements.append(statement)

    def close(self) -> None:
        sa.event.remove(self._engine, "before_cursor_execute", self._record)

    def counts(self) -> list[str]:
        return [s for s in self.statements if "count(" in s.lower()]


@pytest.fixture
def spy(engine: sa.Engine) -> Iterator[_SqlSpy]:
    recorder = _SqlSpy(engine)
    yield recorder
    recorder.close()


def test_lists_table_names_only(engine: sa.Engine, spy: _SqlSpy, monkeypatch: pytest.MonkeyPatch) -> None:
    introspected: list[str] = []
    real_columns = browse._columns
    monkeypatch.setattr(browse, "_columns", lambda insp, t: introspected.append(t) or real_columns(insp, t))
    tables = browse.list_tables(engine)
    assert tables == [browse.TableInfo("empty"), browse.TableInfo("notes")]  # sorted names, nothing else
    assert introspected == []  # no per-table column introspection
    assert spy.counts() == []  # no count(*)
    assert not any("table_info" in s.lower() or "table_xinfo" in s.lower() for s in spy.statements)


def test_excluded_tables_are_never_listed_read_or_counted(engine: sa.Engine) -> None:
    assert {"messages", "alembic_version"} <= browse.EXCLUDED_TABLES
    assert not {t.name for t in browse.list_tables(engine)} & browse.EXCLUDED_TABLES
    for name in browse.EXCLUDED_TABLES:
        with pytest.raises(browse.BrowseError):
            browse.read_page(engine, name)
        with pytest.raises(browse.BrowseError):
            browse.count_rows(engine, name)


def test_columns_are_read_when_the_table_is_opened(engine: sa.Engine) -> None:
    page = browse.read_page(engine, "notes", limit=1)
    kinds = {c.name: c.kind for c in page.columns}
    assert kinds == {
        "id": "number",
        "body": "text",
        "payload": "json",
        "api_key": "text",
        "tokens_total": "number",
        "blob": "binary",
    }
    assert [c.name for c in page.columns if c.primary_key] == ["id"]
    empty = browse.read_page(engine, "empty")
    assert [c.name for c in empty.columns] == ["k"] and empty.rows == () and not empty.has_more


def test_pages_fetch_limit_plus_one_and_never_count(engine: sa.Engine, spy: _SqlSpy) -> None:
    first = browse.read_page(engine, "notes", offset=0, limit=200)
    assert len(first.rows) == 200 and first.has_more and first.rows[0][0] == "1"
    last = browse.read_page(engine, "notes", offset=400, limit=200)
    assert [r[0] for r in last.rows] == [str(n) for n in range(401, 451)] and not last.has_more
    exact = browse.read_page(engine, "notes", offset=250, limit=200)  # ends exactly at the last row
    assert len(exact.rows) == 200 and not exact.has_more
    capped = browse.read_page(engine, "notes", limit=10_000)
    assert capped.limit == browse.MAX_PAGE_SIZE and len(capped.rows) == 450 and not capped.has_more
    assert spy.counts() == []
    selects = [s for s in spy.statements if s.lstrip().upper().startswith("SELECT") and "notes" in s]
    assert selects and all("LIMIT" in s.upper() for s in selects)
    with pytest.raises(browse.BrowseError):
        browse.read_page(engine, "notes", offset=-1)
    with pytest.raises(browse.BrowseError):
        browse.read_page(engine, "notes", limit=0)


def test_count_rows_counts_only_when_asked(engine: sa.Engine, spy: _SqlSpy) -> None:
    assert browse.count_rows(engine, "notes") == 450
    assert len(spy.counts()) == 1
    assert browse.count_rows(engine, "notes", query="NOTE 12") == 11  # the page's search filter
    assert browse.count_rows(engine, "empty") == 0
    with pytest.raises(browse.BrowseError):
        browse.count_rows(engine, "notes; DROP TABLE notes")


def test_unknown_table_is_refused_not_interpolated(engine: sa.Engine) -> None:
    for name in ("nope", "notes; DROP TABLE notes", 'notes" --'):
        with pytest.raises(browse.BrowseError):
            browse.read_page(engine, name)
    assert browse.count_rows(engine, "notes") == 450


def test_search_escapes_like_wildcards(engine: sa.Engine) -> None:
    assert browse.escape_like("a%b_c\\d") == "a\\%b\\_c\\\\d"
    hits = browse.read_page(engine, "notes", query="100%_")
    assert [r[1] for r in hits.rows] == ["done 100%_now"]  # not 100x_now / 100%znow

    def n(query: str) -> int:
        return len(browse.read_page(engine, "notes", query=query).rows)

    assert n("back\\slash") == 1
    assert n("NOTE 12") == 11  # case-insensitive substring
    # a quote or SQL in the search is just text (bound parameter)
    assert n("' OR 1=1 --") == 0
    # JSON columns are searched; secret-named columns never are
    assert n('"n": 449') == 1
    assert n("plain") == 0


def test_planted_secret_is_redacted_everywhere(engine: sa.Engine) -> None:
    page = browse.read_page(engine, "notes", limit=10)
    flat = repr(page.rows)
    assert SECRET not in flat
    assert page.rows[0][1] == "token is [REDACTED:anthropic_key] ok"
    assert "[REDACTED:" in page.rows[5][2]  # inside the JSON column too
    assert {r[3] for r in page.rows} == {"[REDACTED:secret_column]"}  # api_key masked whole
    assert page.rows[0][4] == "1"  # tokens_total is a number, not a secret
    assert page.rows[0][5] == "<2 bytes>"
    # the search for the secret itself finds the row but never returns the value
    found = browse.read_page(engine, "notes", query=SECRET[:20])
    assert len(found.rows) == 2 and SECRET not in repr(found.rows)  # body + JSON rows


def test_json_is_pretty_printed_and_cells_capped() -> None:
    col = browse.ColumnInfo("payload", "JSON", "json")
    assert browse.display_value({"a": [1, 2]}, col) == '{\n  "a": [\n    1,\n    2\n  ]\n}'
    assert browse.display_value('{"a": 1}', browse.ColumnInfo("body", "TEXT", "text")) == '{\n  "a": 1\n}'
    assert browse.display_value(None, col) is None
    big = browse.display_value("x" * (browse.MAX_CELL_CHARS + 50), "body", kind="text")
    assert big is not None and big.endswith("(50 more characters not shown)")
    assert browse.is_secret_column("refresh_token") and browse.is_secret_column("password_hash")
    assert not browse.is_secret_column("tokens_total") and not browse.is_secret_column("input_tokens")


def test_browse_connection_refuses_writes(engine: sa.Engine) -> None:
    with browse.read_only_connection(engine) as conn, pytest.raises(sa.exc.OperationalError):
        conn.execute(sa.text("DELETE FROM notes"))
    # the guard is per-browse: the pooled connection is writable again for the app afterwards
    with engine.begin() as conn:
        conn.execute(sa.text("UPDATE notes SET body = 'x' WHERE id = 450"))
    assert browse.read_page(engine, "notes", offset=449).rows[0][1] == "x"


def test_module_has_no_generic_write_entry_point() -> None:
    public = {n for n in dir(browse) if not n.startswith("_") and callable(getattr(browse, n))}
    writers = {n for n in public if any(w in n for w in ("write", "update", "insert", "delete", "edit", "set_"))}
    assert writers == {"edit_memory", "delete_memory", "set_memory_pinned"}


# ---------------------------------------------------------------------------------------- memory


def test_list_memory_reads_prefs_then_owned_facts(state_db: StateDB) -> None:
    rows = browse.list_memory(state_db, user_id=1)
    assert [(r.scope, r.id) for r in rows] == [("user", 1), ("project", 2), ("project", 1)]
    assert rows[1].project_name == "Atlas" and rows[0].content == "Be concise"


def test_edit_project_fact_goes_through_the_memory_api(state_db: StateDB, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, Any]] = []
    real_visible, real_update = state_db.get_visible_project_memory, state_db.update_project_memory

    def visible(fact_id: int, **kw: Any) -> Any:
        calls.append(("get_visible_project_memory", (fact_id, kw)))
        return real_visible(fact_id, **kw)

    def update(fact_id: int, **kw: Any) -> bool:
        calls.append(("update_project_memory", (fact_id, kw)))
        return real_update(fact_id, **kw)

    monkeypatch.setattr(state_db, "get_visible_project_memory", visible)
    monkeypatch.setattr(state_db, "update_project_memory", update)
    browse.edit_memory(state_db, "project", 2, "Atlas uses GRCh38", user_id=1)
    assert calls == [
        ("get_visible_project_memory", (2, {"user_id_int": 1, "project_id_int": 2})),
        ("update_project_memory", (2, {"content": "Atlas uses GRCh38"})),
    ]
    assert [r.content for r in browse.list_memory(state_db) if r.id == 2 and r.scope == "project"] == [
        "Atlas uses GRCh38"
    ]


def test_project_edit_and_delete_refuse_other_users_and_missing(state_db: StateDB) -> None:
    with pytest.raises(browse.BrowseError):
        browse.edit_memory(state_db, "project", 3, "mine now", user_id=1)
    with pytest.raises(browse.BrowseError):
        browse.delete_memory(state_db, "project", 3, user_id=1)
    with pytest.raises(browse.BrowseError):
        browse.delete_memory(state_db, "project", 99, user_id=1)
    with pytest.raises(browse.BrowseError):
        browse.edit_memory(state_db, "project", 1, "   ", user_id=1)


def test_delete_project_fact_uses_remove_project_memory(state_db: StateDB, monkeypatch: pytest.MonkeyPatch) -> None:
    removed: list[int] = []
    real = state_db.remove_project_memory
    monkeypatch.setattr(state_db, "remove_project_memory", lambda fid: removed.append(fid) or real(fid))
    browse.delete_memory(state_db, "project", 1, user_id=1)
    assert removed == [1]
    assert [(r.scope, r.id) for r in browse.list_memory(state_db)] == [("user", 1), ("project", 2)]


def test_user_pref_edit_and_delete_go_through_reconcile(state_db: StateDB, monkeypatch: pytest.MonkeyPatch) -> None:
    import scigent.kernel.bg_review as bg_review

    seen: list[dict[str, Any]] = []

    def fake_reconcile(**kw: Any) -> dict[str, Any]:
        seen.append(kw)
        verb = kw["ops"][0]["verb"]
        return {"added_ids": ["[9] x"], "retracted_ids": ["[1] y"]} if verb == "add" else {"retracted_ids": ["[1]"]}

    monkeypatch.setattr(bg_review, "reconcile_user_prefs", fake_reconcile)
    browse.edit_memory(state_db, "user", 1, "Be brief", user_id=1)
    browse.delete_memory(state_db, "user", 1, user_id=1)
    assert seen[0]["ops"] == [
        {
            "verb": "add",
            "content": "Be brief",
            "category": "constraint",
            "relations": [{"verb": "supersede", "handle": 1}],
        }
    ]
    assert seen[0]["state_db"] is state_db and seen[0]["user_id"] == 1
    assert seen[1]["ops"] == [{"verb": "retract", "handle": 1}]


def test_user_pref_refusals(state_db: StateDB, monkeypatch: pytest.MonkeyPatch) -> None:
    import scigent.kernel.bg_review as bg_review

    monkeypatch.setattr(bg_review, "reconcile_user_prefs", lambda **kw: {})
    with pytest.raises(browse.BrowseError):
        browse.edit_memory(state_db, "user", 2, "retracted rows are not editable", user_id=1)
    with pytest.raises(browse.BrowseError):
        browse.delete_memory(state_db, "user", 77, user_id=1)


# ---------------------------------------------------------------------------------------- standing


def _add_facts(state_db: StateDB, rows: list[tuple[int, int, bool, int, str, str]]) -> None:
    """(id, project_id, pinned, reinforcement_count, updated_at, content) facts owned by user 1."""
    with state_db._engine.begin() as conn:  # type: ignore[attr-defined]
        conn.execute(
            sa.text(
                "INSERT INTO project_memory(id, user_id, project_id, scope, content, content_hash, category, pinned, "
                "reinforcement_count, updated_at) VALUES (:id, 1, :pid, 'project', :content, :hash, 'general', :pinned, "
                ":rc, :ts)"
            ),
            [
                {"id": i, "pid": pid, "pinned": pinned, "rc": rc, "ts": ts, "content": content, "hash": f"h{i}"}
                for i, pid, pinned, rc, ts, content in rows
            ],
        )


def test_project_facts_follow_l5_order_and_show_standing(state_db: StateDB) -> None:
    _add_facts(
        state_db,
        [
            (10, 1, False, 5, "2026-12-01", "reinforced five times"),
            (11, 1, True, 0, "2026-11-01", "an old pin"),
            (12, 1, False, 0, "2026-12-20", "fresh, never reinforced"),
            (13, 1, False, 5, "2026-12-10", "reinforced five times, newer"),
        ],
    )
    facts = [r for r in browse.list_memory(state_db, user_id=1) if r.scope == "project"]
    # project 1 holds the newest fact (13), so it comes before Atlas (project 2); within it, L5 order
    ids = [r.id for r in facts]
    assert ids[:3] == [11, 13, 10] and ids[-1] == 2 and set(ids[3:5]) == {1, 12}
    by_id = {r.id: r for r in facts}
    assert by_id[11].pinned and not by_id[10].pinned
    assert by_id[10].reinforcement_count == 5 and by_id[12].reinforcement_count == 0
    assert all(r.in_prompt for r in facts)  # a handful of short facts fits the budget
    standing = state_db.list_project_memory_by_standing(user_id_int=1, project_id_int=1)
    assert [r.id for r in facts if r.project_name == "default"] == [int(r["id"]) for r in standing]


def test_in_prompt_marks_exactly_what_the_snapshot_renders(state_db: StateDB) -> None:
    from scigent.memory.snapshot import render_project_memory

    filler = "x" * 400
    _add_facts(
        state_db,
        [(100 + n, 1, n == 0, 40 - n, f"2026-12-{(n % 28) + 1:02d}", f"fact {n} {filler}") for n in range(40)],
    )
    facts = [r for r in browse.list_memory(state_db, user_id=1) if r.project_name == "default"]
    shown = [r.id for r in facts if r.in_prompt]
    hidden = [r.id for r in facts if not r.in_prompt]
    assert shown and hidden, "40 long facts must overflow the ~2k-token L5 budget"
    assert facts[: len(shown)] == [r for r in facts if r.in_prompt]  # the budget takes a prefix
    block = render_project_memory(state_db.list_project_memory_by_standing(user_id_int=1, project_id_int=1))
    assert [int(line.split("]", 1)[0][4:]) for line in block.splitlines()] == shown
    assert facts[0].id == 100 and facts[0].pinned and facts[0].in_prompt


def test_in_prompt_uses_the_snapshot_renderer(state_db: StateDB, monkeypatch: pytest.MonkeyPatch) -> None:
    """The browser does not carry its own budget rule: it asks the snapshot's L5 renderer."""
    import scigent.memory.snapshot as snapshot

    seen: list[list[int]] = []

    def fake_render(rows: list[dict[str, Any]], **_kw: Any) -> str:
        seen.append([int(r["id"]) for r in rows])
        return "- [p1] only this one"

    monkeypatch.setattr(snapshot, "render_project_memory", fake_render)
    facts = {r.id: r for r in browse.list_memory(state_db, user_id=1) if r.scope == "project"}
    assert sorted(seen) == [[1], [2]]
    assert facts[1].in_prompt and not facts[2].in_prompt


def test_pin_goes_through_the_memory_api(state_db: StateDB, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, bool]] = []
    real = state_db.set_project_memory_pinned

    def pin(fact_id: int, *, pinned: bool) -> bool:
        calls.append((fact_id, pinned))
        return real(fact_id, pinned=pinned)

    monkeypatch.setattr(state_db, "set_project_memory_pinned", pin)
    browse.set_memory_pinned(state_db, "project", 2, True, user_id=1)
    assert [r.pinned for r in browse.list_memory(state_db) if r.scope == "project" and r.id == 2] == [True]
    browse.set_memory_pinned(state_db, "project", 2, False, user_id=1)
    assert calls == [(2, True), (2, False)]
    assert [r.pinned for r in browse.list_memory(state_db) if r.scope == "project" and r.id == 2] == [False]


def test_pin_refusals(state_db: StateDB) -> None:
    with pytest.raises(browse.BrowseError, match="not yours"):
        browse.set_memory_pinned(state_db, "project", 3, True, user_id=1)
    with pytest.raises(browse.BrowseError, match="no longer exists"):
        browse.set_memory_pinned(state_db, "project", 99, True, user_id=1)
    with pytest.raises(browse.BrowseError, match="Only project facts"):
        browse.set_memory_pinned(state_db, "user", 1, True, user_id=1)

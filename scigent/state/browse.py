"""Read-only browsing of the state DB, plus the user's own memory edits (the desktop's data browser).

Two halves with different rules (DECISIONS_2026-12-24, "Memory as sole truth, and a data browser"):

* **Tables: strictly read-only, strictly on demand.** :func:`list_tables` returns table NAMES only
  (one catalog query: no per-table column introspection, no ``count(*)``); a table's columns are read
  only when that table is opened (:func:`read_page`), and :func:`read_page` fetches ``limit + 1``
  rows to learn whether a next page exists instead of counting. :func:`count_rows` counts only when
  explicitly asked. :data:`EXCLUDED_TABLES` (the conversation transcript ``messages``, the migration
  stamp) are never listed or read. All three run on a connection put in read-only mode first (Postgres ``SET TRANSACTION READ ONLY``, SQLite ``PRAGMA query_only``) and
  always rolled back. Table and column names come only from the SQLAlchemy inspector (an unknown
  table is refused, never interpolated); the search text is a bound, LIKE-escaped parameter
  (:func:`escape_like`). Pages are bounded (:data:`MAX_PAGE_SIZE`), cells are capped
  (:data:`MAX_CELL_CHARS`), and EVERY string value passes through the secret redaction pass
  (:func:`scigent.telemetry.redact.redact_secrets`, :func:`display_value`) before it leaves here;
  a column whose NAME says it holds a secret is masked whole.
* **Memory: edit (supersede), delete (retract) and pin / unpin through the memory API only** — the
  same StateDB methods and pref-op pipeline the ``memory`` tool uses (``get_visible_project_memory`` +
  ownership, ``update_project_memory`` / ``remove_project_memory`` / ``set_project_memory_pinned``;
  ``reconcile_user_prefs`` with a supersede relation / a retract op for USER.md prefs). Never raw SQL
  writes. Project facts are listed in L5 selection order (``StateDB.list_project_memory_by_standing``)
  and marked ``in_prompt`` by the snapshot's own renderer (``scigent.memory.snapshot.render_project_memory``),
  never a copy of its budget rule.

Pure functions over an ``Engine`` / ``StateDB``: no Qt, no config import; the caller picks the thread
(the desktop runs them on a worker via ``run_async``).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine

from scigent.telemetry.redact import redact_secrets

logger = logging.getLogger(__name__)

MemoryScope = Literal["project", "user"]
ColumnKind = Literal["text", "json", "number", "bool", "time", "binary", "other"]

#: Default and upper bound of one page of rows.
DEFAULT_PAGE_SIZE = 200
MAX_PAGE_SIZE = 1000
#: Longest cell value sent to the UI (the rest is cut with a note; the DB is never touched).
MAX_CELL_CHARS = 20_000
#: Tables the data browser never lists, reads or counts (the one named set; the inspector's table
#: list is filtered through it, and a request for one is refused like an unknown table).
EXCLUDED_TABLES: frozenset[str] = frozenset({"messages", "alembic_version"})
#: Longest search text accepted.
MAX_QUERY_CHARS = 200

#: Column-name words that mean "the value is a secret": such a column is masked whole.
_SECRET_NAME_WORDS = frozenset(
    {"password", "passwd", "secret", "secrets", "apikey", "credential", "credentials", "ciphertext", "privatekey"}
)
_SECRET_NAME_SUFFIXES = ("_token", "api_key", "private_key", "access_key", "secret_key")
_SECRET_MASK = "[REDACTED:secret_column]"


class BrowseError(ValueError):
    """A refused browse request (unknown table, bad paging); the message is user-presentable."""


@dataclass(frozen=True, slots=True)
class ColumnInfo:
    name: str
    type_name: str
    kind: ColumnKind
    primary_key: bool = False


@dataclass(frozen=True, slots=True)
class TableInfo:
    name: str  # names only: columns are read when the table is opened, rows counted only on request


@dataclass(frozen=True, slots=True)
class PageResult:
    table: str
    columns: tuple[ColumnInfo, ...]
    rows: tuple[tuple[str | None, ...], ...]  # redacted display strings; None = SQL NULL
    offset: int
    limit: int
    has_more: bool  # a row exists past this page (learned from fetching ``limit + 1``; never a count)
    query: str = ""


@dataclass(frozen=True, slots=True)
class MemoryRow:
    scope: MemoryScope
    id: int
    content: str  # redacted
    category: str
    updated_at: str = ""
    project_name: str | None = None  # project facts only
    pinned: bool = False  # project facts only
    reinforcement_count: int = 0  # project facts only
    in_prompt: bool = False  # project facts only: inside its project's L5 block (the ~2k-token budget)


# ---------------------------------------------------------------------------------------- helpers


def escape_like(text: str, escape: str = "\\") -> str:
    """``text`` with the LIKE wildcards (``%``, ``_``) and the escape character itself escaped."""
    return text.replace(escape, escape * 2).replace("%", escape + "%").replace("_", escape + "_")


def is_secret_column(name: str) -> bool:
    """True when the column NAME says it stores a secret (``password``, ``api_key``, ``refresh_token``...)."""
    low = name.lower()
    words = set(re.split(r"[^a-z0-9]+", low))
    if words & _SECRET_NAME_WORDS or low == "token":
        return True
    return low.endswith(_SECRET_NAME_SUFFIXES)


def redact(text: str) -> str:
    """The secret redaction pass (never raises; a failure withholds the text rather than leak it)."""
    try:
        return redact_secrets(text).cleaned
    except Exception:  # noqa: BLE001 — fail closed
        logger.warning("data browser: redaction failed; value withheld")
        return "[REDACTED:unavailable]"


def _cap(text: str) -> str:
    if len(text) <= MAX_CELL_CHARS:
        return text
    return f"{text[:MAX_CELL_CHARS]}\n… ({len(text) - MAX_CELL_CHARS:,} more characters not shown)"


def _maybe_json_text(value: str) -> str:
    stripped = value.lstrip()
    if not stripped or stripped[0] not in "{[":
        return value
    try:
        parsed = json.loads(value)
    except (ValueError, TypeError):
        return value
    if not isinstance(parsed, dict | list):
        return value
    return json.dumps(parsed, indent=2, ensure_ascii=False, default=str)


def display_value(value: Any, column: ColumnInfo | str, *, kind: ColumnKind | None = None) -> str | None:
    """One cell as a redacted display string (None for SQL NULL).

    JSON values (a JSON column, or a text value that parses as an object / array) are pretty-printed;
    bytes show their size only; a secret-named column is masked whole; every string goes through
    :func:`redact` and is capped at :data:`MAX_CELL_CHARS`.
    """
    name = column.name if isinstance(column, ColumnInfo) else column
    kind = kind or (column.kind if isinstance(column, ColumnInfo) else "other")
    if value is None:
        return None
    if isinstance(value, bytes | bytearray | memoryview):
        return f"<{len(bytes(value)):,} bytes>"
    if isinstance(value, bool | int | float) and not is_secret_column(name):
        if kind == "bool" and isinstance(value, bool | int):
            return "true" if value else "false"
        return str(value)
    if is_secret_column(name):
        return _SECRET_MASK
    if isinstance(value, dict | list):
        text = json.dumps(value, indent=2, ensure_ascii=False, default=str)
    else:
        text = str(value)
        if kind in ("json", "text", "other"):
            text = _maybe_json_text(text)
    return _cap(redact(text))


def _kind(type_: Any) -> ColumnKind:
    if isinstance(type_, sa.JSON) or type(type_).__name__.upper() in ("JSON", "JSONB"):
        return "json"
    if isinstance(type_, sa.Boolean):
        return "bool"
    if isinstance(type_, sa.Integer | sa.Numeric | sa.Float):
        return "number"
    if isinstance(type_, sa.DateTime | sa.Date | sa.Time | sa.Interval):
        return "time"
    if isinstance(type_, sa.LargeBinary):
        return "binary"
    if isinstance(type_, sa.String | sa.Text | sa.Enum | sa.Uuid):
        return "text"
    return "other"


@contextmanager
def read_only_connection(engine: Engine) -> Iterator[Connection]:
    """A connection that refuses writes (Postgres read-only transaction / SQLite ``query_only``),
    always rolled back. The DB enforces it, not this module."""
    dialect = engine.dialect.name
    with engine.connect() as conn:
        if dialect == "sqlite":
            conn.exec_driver_sql("PRAGMA query_only = ON")
        else:
            # Postgres allows switching a transaction TO read-only at any point (only read-write must
            # come before the first query), so the engine's search_path checkout hook is no obstacle.
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        try:
            yield conn
        finally:
            conn.rollback()
            if dialect == "sqlite":  # a pooled (StaticPool) connection must not stay read-only for others
                conn.exec_driver_sql("PRAGMA query_only = OFF")


def _columns(inspector: Any, table: str) -> tuple[ColumnInfo, ...]:
    pk = set((inspector.get_pk_constraint(table) or {}).get("constrained_columns") or ())
    return tuple(
        ColumnInfo(name=c["name"], type_name=str(c["type"]), kind=_kind(c["type"]), primary_key=c["name"] in pk)
        for c in inspector.get_columns(table)
    )


def _sa_table(name: str, columns: Sequence[ColumnInfo]) -> sa.TableClause:
    return sa.table(name, *(sa.column(c.name) for c in columns))


# ---------------------------------------------------------------------------------------- tables


def _table_names(conn: Connection) -> list[str]:
    """The browsable table names of the default schema (one catalog query), sorted."""
    return sorted(n for n in sa.inspect(conn).get_table_names() if n not in EXCLUDED_TABLES)


def list_tables(engine: Engine) -> list[TableInfo]:
    """Every browsable table of the default schema, by NAME only (no columns, no row counts)."""
    with read_only_connection(engine) as conn:
        return [TableInfo(name) for name in _table_names(conn)]


def _open_table(conn: Connection, table: str) -> tuple[ColumnInfo, ...]:
    """The columns of ``table``, read now; an unknown or excluded table is refused (never interpolated)."""
    if table in EXCLUDED_TABLES or table not in set(_table_names(conn)):
        raise BrowseError(f"No table named {table!r}")
    return _columns(sa.inspect(conn), table)


def _search_clause(table: sa.TableClause, columns: Sequence[ColumnInfo], query: str) -> Any:
    pattern = f"%{escape_like(query)}%"
    searchable = [c for c in columns if c.kind in ("text", "json", "other") and not is_secret_column(c.name)]
    if not searchable:
        return sa.false()
    return sa.or_(*(sa.cast(table.c[c.name], sa.Text).ilike(pattern, escape="\\") for c in searchable))


def read_page(
    engine: Engine, table: str, *, offset: int = 0, limit: int = DEFAULT_PAGE_SIZE, query: str = ""
) -> PageResult:
    """One page of ``table`` (``offset`` / ``limit`` rows, ordered by primary key when there is one),
    optionally filtered by ``query``: a case-insensitive substring match over the text and JSON
    columns (secret-named columns are never searched). Values are redacted display strings.

    No ``count(*)``: ``limit + 1`` rows are fetched and the extra one only sets ``has_more``."""
    if offset < 0:
        raise BrowseError("offset must not be negative")
    if limit < 1:
        raise BrowseError("limit must be positive")
    limit = min(int(limit), MAX_PAGE_SIZE)
    query = (query or "").strip()[:MAX_QUERY_CHARS]
    with read_only_connection(engine) as conn:
        columns = _open_table(conn, table)
        tbl = _sa_table(table, columns)
        stmt = sa.select(*(tbl.c[c.name] for c in columns))
        if query:
            stmt = stmt.where(_search_clause(tbl, columns, query))
        order = [tbl.c[c.name] for c in columns if c.primary_key]
        if order:
            stmt = stmt.order_by(*order)
        raw = conn.execute(stmt.offset(int(offset)).limit(limit + 1)).all()
    has_more = len(raw) > limit
    rows = tuple(tuple(display_value(v, col) for v, col in zip(r, columns, strict=True)) for r in raw[:limit])
    return PageResult(table, columns, rows, int(offset), limit, has_more, query)


def count_rows(engine: Engine, table: str, *, query: str = "") -> int:
    """The number of rows of ``table`` (matching ``query``, as :func:`read_page` filters). Runs a
    ``count(*)``, so only on an explicit request (the browser's "Count rows")."""
    query = (query or "").strip()[:MAX_QUERY_CHARS]
    with read_only_connection(engine) as conn:
        columns = _open_table(conn, table)
        tbl = _sa_table(table, columns)
        stmt = sa.select(sa.func.count()).select_from(tbl)
        if query:
            stmt = stmt.where(_search_clause(tbl, columns, query))
        return int(conn.execute(stmt).scalar_one())


# ---------------------------------------------------------------------------------------- memory


def _l5_standing(state_db: Any, *, user_id: int, project_id: int) -> tuple[dict[int, int], frozenset[int]]:
    """``(rank by fact id, ids inside the L5 block)`` of one project, exactly as the session snapshot
    selects them: ``list_project_memory_by_standing`` for the order, ``render_project_memory`` for the
    budget. The ids in the block are read back from the rendered lines' handles."""
    from scigent.memory.handles import parse_memory_handle  # noqa: PLC0415 — lazy: keeps config off import
    from scigent.memory.snapshot import render_project_memory  # noqa: PLC0415

    rows = state_db.list_project_memory_by_standing(user_id_int=user_id, project_id_int=project_id)
    rank = {int(r["id"]): i for i, r in enumerate(rows) if r.get("id") is not None}
    shown: set[int] = set()
    for line in render_project_memory(rows).splitlines():
        if not line.startswith("- ["):
            continue
        fid = parse_memory_handle(line[2:].split(" ", 1)[0], expected_namespace="p")
        if fid is not None:
            shown.add(fid)
    return rank, frozenset(shown)


def list_memory(state_db: Any, *, user_id: int = 1) -> list[MemoryRow]:
    """The user's memory, as the data browser lists it: user prefs (USER.md, via ``list_user_prefs``)
    first, then every project fact the user owns with its project's name.

    Facts are grouped by project (the project with the newest fact first) and, within a project, in the
    order L5 selects them (pinned, then reinforced, then recent); ``in_prompt`` marks the facts that fit
    that project's L5 budget (:func:`_l5_standing`). A fact L5 does not list sorts last, newest first."""
    out: list[MemoryRow] = [
        MemoryRow(
            scope="user",
            id=int(r["id"]),
            content=redact(str(r.get("content") or "")),
            category=str(r.get("category") or ""),
            updated_at=str(r.get("last_confirmed") or r.get("created_at") or ""),
        )
        for r in state_db.list_user_prefs(user_id=user_id)
    ]
    with read_only_connection(state_db._engine) as conn:  # noqa: SLF001 — the state DB's own engine
        facts = [
            dict(f)
            for f in conn.execute(
                sa.text(
                    "SELECT f.id, f.project_id, f.content, f.category, f.updated_at, f.pinned, "
                    "f.reinforcement_count, p.name AS project_name "
                    "FROM project_memory f LEFT JOIN projects p ON p.id = f.project_id "
                    "WHERE f.user_id = :uid ORDER BY f.id DESC"
                ),
                {"uid": user_id},
            ).mappings()
        ]
    projects: list[int] = []  # newest fact first, so the project order matches it
    for f in facts:
        if f["project_id"] is not None and int(f["project_id"]) not in projects:
            projects.append(int(f["project_id"]))
    standing = {pid: _l5_standing(state_db, user_id=user_id, project_id=pid) for pid in projects}
    group = {pid: i for i, pid in enumerate(projects)}

    def order(f: dict[str, Any]) -> tuple[int, int, int]:
        pid = int(f["project_id"]) if f["project_id"] is not None else -1
        rank = standing[pid][0].get(int(f["id"]), len(facts)) if pid in standing else len(facts)
        return (group.get(pid, len(group)), rank, -int(f["id"]))

    for f in sorted(facts, key=order):
        pid = int(f["project_id"]) if f["project_id"] is not None else None
        out.append(
            MemoryRow(
                scope="project",
                id=int(f["id"]),
                content=redact(str(f["content"] or "")),
                category=str(f["category"] or ""),
                updated_at=str(f["updated_at"] or ""),
                project_name=f["project_name"],
                pinned=bool(f["pinned"]),
                reinforcement_count=int(f["reinforcement_count"] or 0),
                in_prompt=pid is not None and int(f["id"]) in standing[pid][1],
            )
        )
    return out


def _owned_fact(state_db: Any, fact_id: int, *, user_id: int) -> dict[str, Any]:
    """The project fact ``fact_id`` if the user owns it — re-read through ``get_visible_project_memory``
    under the fact's own project (the memory tool's visibility + ownership rule)."""
    with read_only_connection(state_db._engine) as conn:  # noqa: SLF001
        project_id = conn.execute(
            sa.text("SELECT project_id FROM project_memory WHERE id = :fid"), {"fid": fact_id}
        ).scalar()
    if project_id is None:
        raise BrowseError("That memory entry no longer exists")
    fact = state_db.get_visible_project_memory(fact_id, user_id_int=user_id, project_id_int=int(project_id))
    if fact is None or fact.get("user_id") != user_id:
        raise BrowseError("That memory entry is not yours to change")
    return fact


def _guarded(content: str) -> str:
    from scigent.kernel.content_guard import guard_memory_content  # noqa: PLC0415 — lazy, as the memory tool

    if not content.strip():
        raise BrowseError("Memory text cannot be empty")
    cleaned = guard_memory_content(content).cleaned
    if not cleaned.strip():
        raise BrowseError("That text was flagged as unsafe; nothing was saved")
    return cleaned


def _pref_ops(state_db: Any, ops: list[dict[str, Any]], *, user_id: int) -> dict[str, Any]:
    from scigent.kernel.bg_review import reconcile_user_prefs  # noqa: PLC0415 — deferred, as the memory tool

    return dict(reconcile_user_prefs(state_db=state_db, user_id=user_id, ops=ops) or {})


def edit_memory(state_db: Any, scope: MemoryScope, entry_id: int, content: str, *, user_id: int = 1) -> None:
    """Supersede one memory entry with ``content`` (the memory tool's ``supersede``).

    A project fact is updated in place (``update_project_memory``, after the ownership check); a user
    pref is superseded by a new pref carrying a ``supersede`` relation to the old handle, through
    ``reconcile_user_prefs``. Raises :class:`BrowseError` when refused."""
    cleaned = _guarded(content)
    if scope == "project":
        fact = _owned_fact(state_db, int(entry_id), user_id=user_id)
        if not state_db.update_project_memory(int(fact["id"]), content=cleaned):
            raise BrowseError("That memory entry no longer exists")
        return
    if scope == "user":
        from scigent.state.pref_ops import normalize_category  # noqa: PLC0415

        current = {int(r["id"]): r for r in state_db.list_user_prefs(user_id=user_id)}
        row = current.get(int(entry_id))
        if row is None:
            raise BrowseError("That preference no longer exists")
        op = {
            "verb": "add",
            "content": cleaned,
            "category": normalize_category(str(row.get("category") or "")),
            "relations": [{"verb": "supersede", "handle": int(entry_id)}],
        }
        result = _pref_ops(state_db, [op], user_id=user_id)
        if not result.get("added_ids") and not result.get("retracted_ids"):
            raise BrowseError("The preference was not changed")
        return
    raise BrowseError(f"Unknown memory scope {scope!r}")


def delete_memory(state_db: Any, scope: MemoryScope, entry_id: int, *, user_id: int = 1) -> None:
    """Retract one memory entry (the memory tool's ``retract``): a project fact is removed after the
    ownership check (``remove_project_memory``); a user pref is retracted through ``reconcile_user_prefs``."""
    if scope == "project":
        fact = _owned_fact(state_db, int(entry_id), user_id=user_id)
        if not state_db.remove_project_memory(int(fact["id"])):
            raise BrowseError("That memory entry no longer exists")
        return
    if scope == "user":
        result = _pref_ops(state_db, [{"verb": "retract", "handle": int(entry_id)}], user_id=user_id)
        if not result.get("retracted_ids"):
            raise BrowseError("That preference no longer exists")
        return
    raise BrowseError(f"Unknown memory scope {scope!r}")


def set_memory_pinned(state_db: Any, scope: MemoryScope, entry_id: int, pinned: bool, *, user_id: int = 1) -> None:
    """Pin or unpin one project fact (the memory tool's ``pin`` / ``unpin``) after the ownership check
    (``set_project_memory_pinned``). USER.md preferences have no pin: refused."""
    if scope != "project":
        raise BrowseError("Only project facts can be pinned")
    fact = _owned_fact(state_db, int(entry_id), user_id=user_id)
    if not state_db.set_project_memory_pinned(int(fact["id"]), pinned=bool(pinned)):
        raise BrowseError("That memory entry no longer exists")

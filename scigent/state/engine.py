"""State DB engine factory — Postgres-only (SOFT-1847/pg3 + SOFT-1848/pg4).

``make_engine(config)`` builds a fresh ``postgresql+psycopg://`` Engine; the
process-wide singleton lives behind ``get_engine(config)``. The engine gets:

  * a ``first_connect`` listener that issues ``CREATE SCHEMA IF NOT EXISTS "scigent"``
    so all SCIGENT v2 objects live in a dedicated schema (default ``scigent``) and never
    collide with legacy SCIGENT v1's ``public``;
  * a ``connect`` + ``checkout`` listener pair that pins ``SET search_path TO "scigent",
    public`` on every connection AND every pool checkout — the checkout leg is what
    survives SA's pool ``reset`` (rollback + session-state wipe), which otherwise
    silently reverts search_path to Postgres's default ``"$user", public`` on the
    second checkout of the same physical connection. Without the checkout leg,
    bare ``users`` resolves to ``public.users`` on connections beyond the first,
    which on a cluster carrying SCIGENT v1 legacy in ``public`` yields
    ``UndefinedColumn`` on the seed INSERT.

The password is resolved once at engine-build time via ``resolve_db_password``
(env → ``SCIGENT_DB_PASSWORD`` → SM ARN → env-defaulted ARN) and embedded in the SA
URL. Rotation requires a rebuild (``_reset_engine_for_tests()`` + reconstructing
``StateDB``); ``creator=`` / ``do_connect`` didn't reliably propagate on this
SA 2.x + psycopg3 combination and SCIGENT's single-worker prod shape makes rebuild
the pragmatic story.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.engine import create_engine as _create_engine

from scigent.config import ScigentConfig
from scigent.state.credentials import resolve_db_password

logger = logging.getLogger(__name__)


def _create_postgres_schema(schema: str) -> Any:
    """Return a first_connect listener that issues CREATE SCHEMA IF NOT EXISTS.

    Closure over ``schema`` — captured once at engine-build time. Runs exactly
    once (the first connection ever taken from the pool) since it's registered
    on ``first_connect``, not ``connect``.
    """

    def _listener(dbapi_conn: Any, connection_record: Any) -> None:
        cur = dbapi_conn.cursor()
        try:
            # psycopg3 accepts %s but we use no params so a plain string is fine.
            # Schema names are not parameterizable — we validate the input at
            # config load, and this string comes from ScigentConfig.db_schema which
            # env-parses a bounded value; still, quote_ident-style guard would be
            # nicer if this ever accepts untrusted input.
            cur.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
            dbapi_conn.commit()
        finally:
            cur.close()

    return _listener


def _set_postgres_search_path(dbapi_conn: Any, connection_record: Any, *_args: Any) -> None:
    """Pin ``search_path`` on a connection.

    Registered on BOTH ``connect`` (first physical connect — signature
    ``(dbapi_conn, connection_record)``) AND ``checkout`` (every pool checkout —
    signature ``(dbapi_conn, connection_record, connection_proxy)``). The trailing
    ``*_args`` absorbs the extra ``connection_proxy`` argument the checkout event
    passes so one function serves both events.

    The checkout leg is load-bearing: SA's pool ``reset_on_return`` (rollback +
    session reset) between checkouts of the SAME physical connection wipes
    session-scoped ``SET search_path``, leaving the connection back at Postgres's
    default ``"$user", public`` on the second checkout. Without re-pinning here,
    bare identifiers resolve outside ``scigent`` — e.g. ``INSERT INTO users(...)``
    hits ``public.users`` (any SCIGENT v1 legacy) and fails with ``UndefinedColumn``.

    The schema is read off the engine's ``info`` dict at listener time — we
    stashed it there in ``make_engine`` so this function's identity stays stable
    (needed for ``event.contains`` checks in tests).
    """
    # connection_record.info doesn't propagate to dbapi_conn's engine; instead
    # we look it up through the connection's Engine-side info via the record.
    schema = connection_record.info.get("_scigent_db_schema")
    if not schema:
        return
    cur = dbapi_conn.cursor()
    try:
        cur.execute(f'SET search_path TO "{schema}", public')
    finally:
        cur.close()


def _pool_size(config: ScigentConfig) -> int:
    """5 (today's sizing) unless the capacity manager is on and derived a pool size (plan 2.7)."""
    if not getattr(config, "capacity_manager", False):
        return 5
    try:
        from scigent.runtime.capacity import get_capacity_manager

        derived = get_capacity_manager(config).caps.db_pool_size
    except Exception:  # noqa: BLE001 - sizing is advisory; never block engine construction
        logger.warning("capacity manager pool sizing unavailable; using pool_size=5", exc_info=True)
        return 5
    return derived if derived is not None else 5


def make_engine(config: ScigentConfig) -> Engine:
    """Build a fresh Postgres Engine from ``config``.

    Resolves the password once via :func:`resolve_db_password` (env →
    ``SCIGENT_DB_PASSWORD`` → SM ARN → env-defaulted ARN) and embeds it into the
    SA URL. Wires two listeners: ``CREATE SCHEMA IF NOT EXISTS`` on first connect
    and ``SET search_path`` on every connect.

    Not cached — call ``get_engine`` for the process-wide singleton. Callers who
    need an isolated engine (tests, tools, one-shot scripts) use this directly.
    """
    schema = config.db_schema
    from sqlalchemy.engine import URL as _URL

    password = resolve_db_password(config)
    if not password:
        # Without a password psycopg surfaces an opaque `fe_sendauth` from
        # the server side. Emit one line at WARNING so ops can distinguish
        # "SM fetch silently returned None" (env / IAM misconfig) from
        # "server rejected auth" (secret payload wrong). No stack.
        logger.warning(
            "resolve_db_password returned no password (db_secret_arn=%r, scigent_env=%r) — "
            "engine build will proceed but psycopg will fail with fe_sendauth on the first connect.",
            config.db_secret_arn,
            config.scigent_env,
        )

    url_obj = _URL.create(
        drivername="postgresql+psycopg",
        username=config.db_user,
        password=password,
        host=config.db_host,
        port=config.db_port,
        database=config.db_name,
    )

    engine = _create_engine(
        url_obj,
        future=True,
        pool_size=_pool_size(config),
        max_overflow=10,
        pool_pre_ping=True,
        pool_recycle=1800,
    )

    # Stash the schema on every connection_record's info dict so the connect
    # listener can retrieve it.
    @event.listens_for(engine, "connect")
    def _seed_record_info(dbapi_conn: Any, connection_record: Any) -> None:
        connection_record.info["_scigent_db_schema"] = schema

    event.listen(engine, "first_connect", _create_postgres_schema(schema))
    event.listen(engine, "connect", _set_postgres_search_path)
    # Re-pin search_path on every pool checkout — SA's reset_on_return wipes the
    # session-scoped SET between checkouts of the same physical connection. See the
    # docstring on _set_postgres_search_path for why this matters.
    event.listen(engine, "checkout", _set_postgres_search_path)
    return engine


_ENGINE_LOCK = threading.RLock()
_ENGINE_SINGLETON: Engine | None = None


def get_engine(config: ScigentConfig | None = None) -> Engine:
    """Process-wide Engine singleton — first-call-wins.

    Mirrors ``scigent.state.db.get_state_db``'s locking pattern. Tests reset via
    ``_reset_engine_for_tests``; ``tmp_scigent_home`` fixture already calls it.
    """
    global _ENGINE_SINGLETON
    with _ENGINE_LOCK:
        if _ENGINE_SINGLETON is None:
            cfg = config or ScigentConfig.from_env()
            _ENGINE_SINGLETON = make_engine(cfg)
        return _ENGINE_SINGLETON


def _reset_engine_for_tests() -> None:
    """Dispose the singleton and clear the reference.

    Called from the ``tmp_scigent_home`` fixture on entry + teardown so each test
    gets a fresh engine bound to its own tmp DB path. Safe to call when the
    singleton is None.
    """
    global _ENGINE_SINGLETON
    with _ENGINE_LOCK:
        if _ENGINE_SINGLETON is not None:
            _ENGINE_SINGLETON.dispose()
            _ENGINE_SINGLETON = None

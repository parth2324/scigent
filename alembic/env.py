"""Alembic environment — Postgres-only.

Reads SCIGENT v2's runtime config, builds an engine via ``scigent.state.engine.make_engine``
so Alembic inherits every listener the runtime installs (``search_path`` pinning +
``CREATE SCHEMA IF NOT EXISTS "scigent"`` on first connect, pool tuning). Points
``target_metadata`` at ``Base.metadata`` so autogenerate covers every declarative
model.

``version_table_schema=config.db_schema`` places ``alembic_version`` in the ``scigent``
schema alongside every SCIGENT v2 object, isolated from any legacy schema in ``public``.

``include_schemas=False`` on autogen — with ``search_path`` set on connect, PG
resolves tables in ``scigent`` first, so Alembic sees only what belongs to us.

The ``include_object`` hook filters Postgres-only hand-managed objects (tsvector
generated columns, HNSW indexes, the denormalized ``project_id`` scope column on
``session_context_embeddings``) that live in the DB but aren't declared on the SA
models. See ``scigent.state.alembic_helpers.include_object_filter``. There is no
matching ``include_name`` hook anymore — pg2/SOFT-1846 removed the last hand-managed
shadow TABLE that would have needed name-level filtering.
"""

from sqlalchemy import create_engine, event

from alembic import context
from scigent.config import ScigentConfig
from scigent.state.alembic_helpers import (
    include_object_filter as _include_object,
)
from scigent.state.engine import (
    _create_postgres_schema,
    _set_postgres_search_path,
    make_engine,
)
from scigent.state.models import Base

# Alembic's own Config object (parsed from alembic.ini + CLI flags).
config = context.config

# Intentionally NOT calling fileConfig() here.
#
# fileConfig() replaces the root logger's handlers with those in the .ini file,
# which kicks out pytest's caplog handler even with disable_existing_loggers=False.
# Every test in this suite that uses caplog to assert on a WARNING would then
# see empty caplog.text. Alembic works fine with Python's default logging;
# the [loggers] section in alembic.ini is dev-informational only.

# The MetaData Alembic compares against when autogenerating revisions.
target_metadata = Base.metadata


def _scigent_config() -> ScigentConfig:
    """Fresh ScigentConfig from env — Alembic runs each CLI command in its own process."""
    return ScigentConfig.from_env()


def _version_table_schema(cfg: ScigentConfig) -> str | None:
    """Where to put alembic_version — ``cfg.db_schema`` so it lives with the rest
    of SCIGENT v2's objects (SOFT-1847: Postgres-only)."""
    return cfg.db_schema


def run_migrations_offline() -> None:
    """Emit SQL script without opening a DB connection.

    Uses the URL directly instead of a live Engine. Suitable for reviewing what
    a migration would do (`alembic upgrade head --sql`) or for producing a
    script to hand to a DBA.

    Postgres preamble: online mode gets ``CREATE SCHEMA IF NOT EXISTS "scigent"``
    + ``search_path`` pinning via ``scigent.state.engine`` connect listeners.
    Offline mode has no live connection, so we emit those two statements as
    the first lines of the SQL script — otherwise a DBA who pipes the output
    into ``psql`` against a fresh cluster hits ``schema "scigent" does not exist``
    on the first CREATE TABLE.
    """
    cfg = _scigent_config()
    context.configure(
        url=cfg.database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table_schema=_version_table_schema(cfg),
        include_schemas=False,
        include_object=_include_object,
    )
    with context.begin_transaction():
        context.execute(f'CREATE SCHEMA IF NOT EXISTS "{cfg.db_schema}"')
        context.execute(f'SET search_path TO "{cfg.db_schema}", public')
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations against a live DB connection.

    Priority:
      1. ``config.attributes["state_db_engine"]`` — a pre-built SA Engine
         handed in by ``StateDB._alembic_config``. Preferred because it
         avoids serialising the URL (password would then sit in
         Alembic's ConfigParser as a raw string; any traceback that dumps
         the config or exception message would leak the credential).
      2. ``config.get_main_option("sqlalchemy.url")`` — a URL string, kept
         as a compat path for callers that don't have an engine handy
         (e.g. one-off scripts using ``AlembicConfig.set_main_option``).
      3. Fresh ``make_engine(ScigentConfig.from_env())`` — the CLI path when
         Alembic is invoked directly (``uv run alembic upgrade head``).

    ``make_engine`` installs the runtime listeners — ``search_path`` pinning
    + ``CREATE SCHEMA IF NOT EXISTS "scigent"`` on first connect, pool tuning.
    Engines built here are disposed after migrations to avoid leaking
    connections across CLI invocations; an engine passed via
    ``state_db_engine`` is left alone (it belongs to the caller).
    """
    passed_engine = config.attributes.get("state_db_engine")
    if passed_engine is not None:
        # Owning caller manages lifetime — do NOT dispose here.
        with passed_engine.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                version_table_schema=_scigent_config().db_schema,
                include_schemas=False,
                include_object=_include_object,
            )
            with context.begin_transaction():
                context.run_migrations()
        return

    explicit_url = (config.get_main_option("sqlalchemy.url") or "").strip()
    if explicit_url:
        # Programmatic invocation — caller supplied the URL directly. Build a
        # minimal engine from that URL. ScigentConfig rejects any non-Postgres URL
        # at construction (SOFT-1847), so an explicit_url here is Postgres.
        _engine = create_engine(explicit_url, future=True)
        # Mirror make_engine's listener wiring so programmatic Alembic runs
        # (e.g. StateDB._alembic_config) target the scigent schema exactly like
        # the CLI path — CREATE SCHEMA IF NOT EXISTS on first connect, and
        # SET search_path on every connect. Without these the initial migration
        # would land tables in `public` while `alembic_version` lives in `scigent`.
        _cfg = _scigent_config()
        _schema = _cfg.db_schema

        @event.listens_for(_engine, "connect")
        def _seed_record_info(dbapi_conn, connection_record):  # type: ignore[no-untyped-def]
            connection_record.info["_scigent_db_schema"] = _schema

        event.listen(_engine, "first_connect", _create_postgres_schema(_schema))
        event.listen(_engine, "connect", _set_postgres_search_path)
        try:
            with _engine.connect() as connection:
                context.configure(
                    connection=connection,
                    target_metadata=target_metadata,
                    version_table_schema=_schema,
                    include_schemas=False,
                    include_object=_include_object,
                )
                with context.begin_transaction():
                    context.run_migrations()
        finally:
            _engine.dispose()
        return

    cfg = _scigent_config()
    engine = make_engine(cfg)
    try:
        with engine.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                version_table_schema=_version_table_schema(cfg),
                include_schemas=False,
                include_object=_include_object,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

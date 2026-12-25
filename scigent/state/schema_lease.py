"""Crash-safe PostgreSQL schema leases shared by pytest and ``scigent livetest``."""

from __future__ import annotations

import os
import re
import secrets
import zlib
from types import TracebackType
from typing import Any, Final, Self

from scigent.config import _PG_IDENTIFIER_RE, ScigentConfig


class SchemaLeaseError(RuntimeError):
    """A schema lease cannot be acquired or is no longer authoritative."""


# Existing pytest families remain byte-for-byte stable. Their positive key1 space cannot collide
# with the production families below, whose key1 values are always negative.
_KEY_BITS = 29
_FAM_SLOT = 0
_FAM_WORKER = 1
_FAM_WORKER_EXCL = 2
_FAM_PGVEC = 3


def _lock_key1(family: int, name: str) -> int:
    """Return the tagged positive-int4 key used by the existing pytest families."""
    return (family << _KEY_BITS) | (zlib.crc32(name.encode()) % 2**_KEY_BITS)


_PGVECTOR_BOOTSTRAP_LOCK_KEY = (_lock_key1(_FAM_PGVEC, "scigent-pytest-pgvector-bootstrap"), 0)

_MAX_SLOTS = 8
_MAX_IDENTIFIER = 63
_SLOT_SUFFIX_WIDTH = len(f"_r{_MAX_SLOTS - 1}")
_WORKER_SUFFIX_WIDTH = 8
_BASE_BUDGET = _MAX_IDENTIFIER - _SLOT_SUFFIX_WIDTH - _WORKER_SUFFIX_WIDTH
_IMMUTABLE_BASE_ENV = "SCIGENT_TEST_SCHEMA_BASE"
_SLOT_ENV = "SCIGENT_TEST_SCHEMA_SLOT"
_RESERVED_SCHEMAS = ("public", "information_schema", "pg_catalog", "pg_toast")
_DERIVED_NAME_RE = re.compile(r"_(?:r|gw|lt)\d+$")

_CONNECT_TIMEOUT_S = 10
_LOCK_TIMEOUT_DEFAULT_MS = 30_000
_STATEMENT_TIMEOUT_DEFAULT_MS = 60_000
_TIMEOUT_RE = re.compile(r"^(\d+)(ms|s)$")

_LIVETEST_SUFFIX_WIDTH = len(f"_lt{_MAX_SLOTS - 1}")
_LIVETEST_BASE_BUDGET = _MAX_IDENTIFIER - _LIVETEST_SUFFIX_WIDTH
_LIVETEST_SLOT_KEY_MIN = -(2**31)
_LIVETEST_OCCUPANCY_KEY_MIN = -(2**30)
_LIVETEST_KEY_WIDTH = 2**30

_LEASE_SCHEMA_ENV: Final = "SCIGENT_INTERNAL_LIVETEST_SCHEMA"
_LEASE_BASE_ENV: Final = "SCIGENT_INTERNAL_LIVETEST_BASE"
_LEASE_SLOT_ENV: Final = "SCIGENT_INTERNAL_LIVETEST_SLOT"
_LEASE_GENERATION_ENV: Final = "SCIGENT_INTERNAL_LIVETEST_GENERATION"
_LEASE_ENV_NAMES = (
    "SCIGENT_DB_SCHEMA",
    "SCIGENT_DB_MIGRATE_ON_INIT",
    _LEASE_SCHEMA_ENV,
    _LEASE_BASE_ENV,
    _LEASE_SLOT_ENV,
    _LEASE_GENERATION_ENV,
)
_GENERATION_RE = re.compile(r"^[0-9a-f]{32}$")


def _bounded_base(base: str) -> str:
    """Fit a pytest base under ``{base}_rN_gwNNNNN`` without prefix aliasing."""
    if len(base) <= _BASE_BUDGET:
        return base
    digest = f"{zlib.crc32(base.encode()):08x}"
    return f"{base[: _BASE_BUDGET - len(digest) - 1]}_{digest}"


def _bounded_livetest_base(base: str) -> str:
    """Fit a livetest base under ``{base}_ltN`` without aliasing long identifiers."""
    if len(base) <= _LIVETEST_BASE_BUDGET:
        return base
    digest = f"{zlib.crc32(base.encode()):08x}"
    return f"{base[: _LIVETEST_BASE_BUDGET - len(digest) - 1]}_{digest}"


def _validate_base(base: str, *, owner: str) -> str:
    if not _PG_IDENTIFIER_RE.fullmatch(base):
        raise SchemaLeaseError(
            f"invalid {owner} schema base {base!r} — must match {_PG_IDENTIFIER_RE.pattern}; "
            "this identifier reaches exact CREATE/DROP SCHEMA statements"
        )
    if base.lower() in _RESERVED_SCHEMAS:
        raise SchemaLeaseError(
            f"refusing to derive {owner} schemas from reserved schema {base!r}; use a dedicated base"
        )
    if _DERIVED_NAME_RE.search(base):
        raise SchemaLeaseError(
            f"refusing to use {base!r} as the {owner} base schema: it is already derived "
            "(_rN, _gwN, or _ltN). Use the original unsuffixed base."
        )
    return base


def _resolve_base() -> str:
    """Resolve and validate the immutable base used by the pytest slot controller."""
    raw = os.environ.get(_IMMUTABLE_BASE_ENV, "").strip()
    if raw:
        if not _PG_IDENTIFIER_RE.fullmatch(raw):
            raise SchemaLeaseError(
                f"invalid {_IMMUTABLE_BASE_ENV}: {raw!r} — must match {_PG_IDENTIFIER_RE.pattern}. "
                "This value is interpolated into CREATE/DROP SCHEMA, so it is validated exactly "
                "like SCIGENT_DB_SCHEMA."
            )
        base = raw
    else:
        base = ScigentConfig.from_env().db_schema
    try:
        return _validate_base(base, owner="pytest slot")
    except SchemaLeaseError as exc:
        # Preserve the established operator-facing detail relied on by the slot regression oracle.
        if base.lower() in _RESERVED_SCHEMAS:
            raise SchemaLeaseError(
                f"refusing to derive pytest schema slots from the reserved schema {base!r}: the "
                "fixtures DROP and TRUNCATE this namespace wholesale, which on a reserved schema "
                "destroys unrelated objects and removes the 'vector' extension database-wide. "
                "Use a dedicated base (default 'scigent')."
            ) from exc
        if _DERIVED_NAME_RE.search(base):
            raise SchemaLeaseError(
                f"refusing to use {base!r} as the base schema: it is already a name a schema-slot "
                "arbiter mints, so this run could nest inside and be dropped by another run. Set "
                f"SCIGENT_DB_SCHEMA (or {_IMMUTABLE_BASE_ENV}) to the un-suffixed base."
            ) from exc
        raise


def _bounded_timeout(env_var: str, default_ms: int) -> str:
    """Parse a positive Postgres timeout that callers may shorten but never lengthen."""
    raw = os.environ.get(env_var, "").strip()
    if not raw:
        return f"{default_ms}ms"
    match = _TIMEOUT_RE.fullmatch(raw)
    if not match:
        raise SchemaLeaseError(
            f"invalid {env_var}={raw!r} — must be '<digits>ms' or '<digits>s'. This value is "
            "interpolated into the Postgres startup packet and is not free-form."
        )
    milliseconds = int(match.group(1)) * (1 if match.group(2) == "ms" else 1000)
    if milliseconds == 0:
        raise SchemaLeaseError(
            f"{env_var}=0 disables the timeout entirely, restoring the indefinite wait this "
            "lease exists to eliminate. Use a positive value."
        )
    return f"{min(milliseconds, default_ms)}ms"


def _connection(
    config: ScigentConfig,
    *,
    lock_timeout_env: str,
    statement_timeout_env: str,
) -> Any:
    """Open a credential-resolved autocommit connection with startup-time wait ceilings."""
    import psycopg

    from scigent.state.credentials import resolve_db_password

    return psycopg.connect(
        host=config.db_host,
        port=config.db_port,
        user=config.db_user,
        password=resolve_db_password(config),
        dbname=config.db_name,
        autocommit=True,
        connect_timeout=_CONNECT_TIMEOUT_S,
        options=(
            f"-c lock_timeout={_bounded_timeout(lock_timeout_env, _LOCK_TIMEOUT_DEFAULT_MS)} "
            f"-c statement_timeout="
            f"{_bounded_timeout(statement_timeout_env, _STATEMENT_TIMEOUT_DEFAULT_MS)}"
        ),
    )


def _slot_connection() -> Any:
    """Open the existing pytest controller/worker lease connection."""
    return _connection(
        ScigentConfig.from_env(),
        lock_timeout_env="SCIGENT_TEST_SLOT_LOCK_TIMEOUT",
        statement_timeout_env="SCIGENT_TEST_SLOT_STATEMENT_TIMEOUT",
    )


def _livetest_connection(config: ScigentConfig) -> Any:
    return _connection(
        config,
        lock_timeout_env="SCIGENT_LIVETEST_LOCK_TIMEOUT",
        statement_timeout_env="SCIGENT_LIVETEST_STATEMENT_TIMEOUT",
    )


def _try_lock(connection: Any, key1: int, key2: int, *, shared: bool = False) -> bool:
    """Take a non-blocking two-int4 advisory lock."""
    function = "pg_try_advisory_lock_shared" if shared else "pg_try_advisory_lock"
    return bool(
        connection.execute(
            f"SELECT {function}(%s::int4, %s::int4)",
            (key1, key2),
        ).fetchone()[0]
    )


def _unlock(connection: Any, key1: int, key2: int, *, shared: bool = False) -> None:
    """Release one advisory-lock acquisition on an alive owner connection."""
    function = "pg_advisory_unlock_shared" if shared else "pg_advisory_unlock"
    connection.execute(f"SELECT {function}(%s::int4, %s::int4)", (key1, key2))


def _reset_slot(connection: Any, slot_schema: str) -> None:
    """Drop exactly a pytest slot and children matching anchored ``{slot}_gwN`` names."""
    from psycopg import sql

    child_re = re.compile(rf"^{re.escape(slot_schema)}_gw\d+$")
    existing = [
        row[0]
        for row in connection.execute(
            "SELECT nspname FROM pg_namespace WHERE nspname = %s OR nspname ~ %s",
            (slot_schema, child_re.pattern),
        ).fetchall()
    ]
    victims = [slot_schema] + sorted(name for name in existing if child_re.fullmatch(name))
    assert all(name == slot_schema or child_re.fullmatch(name) for name in victims), victims
    for name in victims:
        connection.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(name)))


def _livetest_slot_key(base: str) -> int:
    return _LIVETEST_SLOT_KEY_MIN + (zlib.crc32(base.encode()) % _LIVETEST_KEY_WIDTH)


def _livetest_occupancy_key(base: str) -> int:
    return _LIVETEST_OCCUPANCY_KEY_MIN + (zlib.crc32(base.encode()) % _LIVETEST_KEY_WIDTH)


def _generation_comment(generation: str) -> str:
    return f"scigent-livetest-generation:{generation}"


def _schema_comment(connection: Any, schema: str) -> str | None:
    row = connection.execute(
        "SELECT description FROM pg_description AS d "
        "JOIN pg_namespace AS n ON n.oid = d.objoid "
        "WHERE d.classoid = 'pg_namespace'::regclass AND d.objsubid = 0 AND n.nspname = %s",
        (schema,),
    ).fetchone()
    return None if row is None else str(row[0])


def _reset_exact_livetest_schema(connection: Any, schema: str, generation: str) -> None:
    """Drop/recreate one validated ``_ltN`` schema and stamp its random generation."""
    from psycopg import sql

    connection.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
    connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    connection.execute(
        sql.SQL("COMMENT ON SCHEMA {} IS {}").format(
            sql.Identifier(schema),
            sql.Literal(_generation_comment(generation)),
        )
    )


def _specific_lock_held(connection: Any, key1: int, key2: int, *, shared: bool) -> bool:
    mode = "ShareLock" if shared else "ExclusiveLock"
    return bool(
        connection.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory' AND granted "
            "AND pid=pg_backend_pid() AND classid=%s::bigint AND objid=%s::bigint "
            "AND objsubid=2 AND mode=%s)",
            (key1 & 0xFFFFFFFF, key2 & 0xFFFFFFFF, mode),
        ).fetchone()[0]
    )


class SchemaLease:
    """One bounded livetest schema slot held by an exclusive controller connection.

    The controller can die before reset, during reset, or after handing the generation to children.
    PostgreSQL then releases its slot lock. A future controller takes both slot and occupancy locks
    exclusively before reset; surviving children hold occupancy shared, and late children must match
    the new random comment before they can migrate or access data.
    """

    def __init__(self, config: ScigentConfig, base: str) -> None:
        self._config = config
        self.base = _validate_base(base, owner="livetest")
        self.schema_name: str | None = None
        self.generation: str | None = None
        self.slot: int | None = None
        self._connection: Any | None = None
        self._prior_env: dict[str, str | None] | None = None

    def __enter__(self) -> Self:
        if self._connection is not None or self._prior_env is not None:
            raise SchemaLeaseError("a SchemaLease instance is single-use and is already entered")
        import psycopg

        bounded = _bounded_livetest_base(self.base)
        slot_key = _livetest_slot_key(bounded)
        occupancy_key = _livetest_occupancy_key(bounded)
        connection = _livetest_connection(self._config)
        try:
            for slot in range(_MAX_SLOTS):
                if not _try_lock(connection, slot_key, slot):
                    continue
                if not _try_lock(connection, occupancy_key, slot):
                    _unlock(connection, slot_key, slot)
                    continue
                schema = f"{bounded}_lt{slot}"
                generation = secrets.token_hex(16)
                try:
                    _reset_exact_livetest_schema(connection, schema, generation)
                except psycopg.errors.LockNotAvailable as exc:
                    raise SchemaLeaseError(
                        f"timed out resetting livetest schema {schema!r} on database "
                        f"{self._config.db_name!r}; another transaction still uses it"
                    ) from exc
                _unlock(connection, occupancy_key, slot)
                break
            else:
                raise SchemaLeaseError(
                    f"all {_MAX_SLOTS} livetest schema slots are in use on database "
                    f"{self._config.db_name!r} (base schema {self.base!r})"
                )
        except BaseException:
            connection.close()
            raise

        self._connection = connection
        self.schema_name = schema
        self.generation = generation
        self.slot = slot
        self._prior_env = {name: os.environ.get(name) for name in _LEASE_ENV_NAMES}
        os.environ["SCIGENT_DB_SCHEMA"] = schema
        os.environ["SCIGENT_DB_MIGRATE_ON_INIT"] = "1"
        os.environ[_LEASE_SCHEMA_ENV] = schema
        os.environ[_LEASE_BASE_ENV] = bounded
        os.environ[_LEASE_SLOT_ENV] = str(slot)
        os.environ[_LEASE_GENERATION_ENV] = generation
        return self

    def assert_intact(self) -> None:
        """Prove this backend still owns its slot and the schema still has this generation."""
        connection = self._connection
        if connection is None or self.schema_name is None or self.generation is None or self.slot is None:
            raise SchemaLeaseError("livetest schema lease is not active")
        try:
            if connection.closed:
                reason = "controller connection is closed"
            elif not _specific_lock_held(
                connection,
                _livetest_slot_key(_bounded_livetest_base(self.base)),
                self.slot,
                shared=False,
            ):
                reason = "controller connection no longer owns its exclusive slot lock"
            elif _schema_comment(connection, self.schema_name) != _generation_comment(self.generation):
                reason = "schema generation comment changed"
            else:
                return
        except Exception as exc:  # noqa: BLE001 - inability to prove ownership is lease loss
            reason = f"lease health query failed: {exc!r}"
        raise SchemaLeaseError(
            f"lost livetest schema lease for {self.schema_name!r}: {reason}; results are untrustworthy"
        )

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        del exc_type, exc_value, traceback
        prior = self._prior_env
        self._prior_env = None
        if prior is not None:
            for name, value in prior.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        connection = self._connection
        self._connection = None
        if connection is not None:
            # Closing is the recovery primitive: PostgreSQL releases every slot lock even if an
            # exception interrupted cleanup. The retained schema is intentionally not dropped.
            connection.close()


def acquire_livetest_schema(config: ScigentConfig) -> SchemaLease:
    """Capture the configured non-derived base and return a single-use lease context manager."""
    return SchemaLease(config, config.db_schema)


def acquire_livetest_occupancy(config: ScigentConfig) -> Any | None:
    """Acquire and validate a child's shared occupancy lock before its first DB access.

    No lease metadata means ordinary startup. Partial, malformed, wrong-schema, busy, or stale
    metadata fails closed. The returned dedicated connection must live through ``StateDB.close``;
    if the child dies first PostgreSQL releases the shared lock automatically.
    """
    metadata = {
        "schema": os.environ.get(_LEASE_SCHEMA_ENV),
        "base": os.environ.get(_LEASE_BASE_ENV),
        "slot": os.environ.get(_LEASE_SLOT_ENV),
        "generation": os.environ.get(_LEASE_GENERATION_ENV),
    }
    present = {name for name, value in metadata.items() if value is not None}
    if not present:
        return None
    if present != set(metadata):
        raise SchemaLeaseError(f"partial internal livetest lease metadata: present={sorted(present)!r}")

    schema = str(metadata["schema"])
    base = str(metadata["base"])
    slot_raw = str(metadata["slot"])
    generation = str(metadata["generation"])
    _validate_base(base, owner="livetest metadata")
    if not slot_raw.isdigit() or not 0 <= int(slot_raw) < _MAX_SLOTS:
        raise SchemaLeaseError(f"invalid internal livetest slot {slot_raw!r}")
    slot = int(slot_raw)
    expected_schema = f"{_bounded_livetest_base(base)}_lt{slot}"
    if schema != expected_schema or config.db_schema != schema:
        raise SchemaLeaseError(
            f"livetest lease metadata names schema {schema!r}, expected {expected_schema!r}, "
            f"while SCIGENT_DB_SCHEMA resolves to {config.db_schema!r}"
        )
    if not _GENERATION_RE.fullmatch(generation):
        raise SchemaLeaseError("invalid internal livetest generation token")

    connection = _livetest_connection(config)
    try:
        if not _try_lock(connection, _livetest_occupancy_key(base), slot, shared=True):
            raise SchemaLeaseError(f"livetest schema {schema!r} is being reset; refusing child access before migration")
        observed = _schema_comment(connection, schema)
        if observed != _generation_comment(generation):
            raise SchemaLeaseError(
                f"stale livetest generation for schema {schema!r}: the slot was reused before this "
                "child acquired occupancy; refusing before migration or data access"
            )
    except BaseException:
        connection.close()
        raise
    return connection

"""Refuse to start a gateway-mode suite whose required credentials cannot resolve (SOFT-2724, AC3).

Why this lives in ``livetest`` and not in ``scigent/credentials``
-------------------------------------------------------------
The resolvers inspect ``os.environ`` and nothing else. They cannot know *why* a variable is missing,
and they are called from far outside the harness, so teaching them to blame ``SCIGENT_HOME`` would be
both wrong and noisy. The harness, by contrast, knows exactly what it is about to do and under which
home — so the diagnostic belongs here.

Why it FAILS rather than warns
------------------------------
A missing model credential discovered mid-run produces a partial run and a report that looks fine.
Checking before the gateway is built costs one second and yields an actionable message instead.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from scigent.config import ScigentConfig
from scigent.livetest.suite import Suite

if TYPE_CHECKING:
    from scigent.state.db import StateDB

logger = logging.getLogger(__name__)


class PreflightError(RuntimeError):
    """A suite cannot run as configured. The message names ``SCIGENT_HOME`` and the ``.env`` consulted."""


@contextmanager
def livetest_state(
    *,
    config: ScigentConfig | None = None,
) -> Iterator[tuple[StateDB, str, Callable[[], None]]]:
    """Lease, migrate, and validate one disposable schema before any case can run.

    The configured base is captured before the lease mutates the environment and is never opened by
    this path. If the controller dies, PostgreSQL releases its exclusive slot lock; if this parent or
    a child dies while holding shared occupancy, PostgreSQL releases that too. Normal cleanup closes
    the context-owned :class:`StateDB` before releasing the controller, restores the exact prior
    environment, and intentionally retains the schema until its bounded slot is reused.
    """
    from scigent.state import db as state_db_module
    from scigent.state.schema_lease import acquire_livetest_schema

    resolved = config or ScigentConfig.from_env()
    lease_context = None
    lease = None
    db = None
    # Suite loading validates persona skill embeds and can initialize the process-wide StateDB
    # before the lease changes SCIGENT_DB_SCHEMA. The gateway and several tool implementations resolve
    # that singleton, while report attribution reads the context-owned handle below. Rebind the
    # singleton inside the lease so writer and reader are the same handle in the same schema.
    state_db_module._reset_singleton_for_tests()
    try:
        lease_context = acquire_livetest_schema(resolved)
        lease = lease_context.__enter__()
        db = state_db_module.get_state_db()
        lease.assert_intact()
    except Exception as exc:
        cleanup_failures: list[str] = []
        try:
            if db is not None:
                state_db_module._reset_singleton_for_tests()
        except Exception as cleanup_exc:  # noqa: BLE001 - preserve the preflight refusal below
            cleanup_failures.append(f"DB close failed: {cleanup_exc!r}")
        if lease_context is not None and lease is not None:
            try:
                lease_context.__exit__(type(exc), exc, exc.__traceback__)
            except Exception as cleanup_exc:  # noqa: BLE001 - preserve the preflight refusal below
                cleanup_failures.append(f"lease release failed: {cleanup_exc!r}")
        cleanup_detail = f"; cleanup failures: {', '.join(cleanup_failures)}" if cleanup_failures else ""
        raise PreflightError(
            f"live-test database pre-flight refused before any case ran: {type(exc).__name__}: {exc}{cleanup_detail}"
        ) from exc

    assert lease.schema_name is not None
    try:
        yield db, lease.schema_name, lease.assert_intact
    finally:
        try:
            state_db_module._reset_singleton_for_tests()
        finally:
            lease_context.__exit__(None, None, None)


def _isolation_hint(config: ScigentConfig) -> str:
    """The attribution every pre-flight failure carries.

    A provider's auth check reports the symptom truthfully ("not signed in") and it is exactly that
    truthfulness that misleads: the operator did not forget to sign in, they redirected the home the
    settings are read from.
    """
    from scigent.onboarding import env_file_path

    return (
        f"SCIGENT_HOME={config.scigent_home} — settings are read from {env_file_path(config)}. "
        "If you redirected SCIGENT_HOME to isolate this run, THAT may be what removed them: export the "
        "settings into the environment before running, or point SCIGENT_HOME at a home that has them."
    )


def check_credentials(suite: Suite, *, config: ScigentConfig | None = None) -> None:
    """Raise :class:`PreflightError` if the configured model provider cannot serve ``suite``.

    Runs before the gateway is built and before any case, so a credential problem costs one second
    and an actionable message rather than a partial run and a report that looks fine. The question
    goes through the provider contract (:func:`scigent.onboarding.worker_provider_problem`): no
    provider is named here, no API key is required, and no model call is made (X1).

    Parameters
    ----------
    suite
        The suite about to run.
    config
        Resolved config; defaults to :meth:`ScigentConfig.from_env`.

    Raises
    ------
    PreflightError
        The provider cannot be built or reports it cannot authenticate. The message names
        ``SCIGENT_HOME`` and the ``.env`` file consulted.
    """
    from scigent.onboarding import worker_provider_problem

    cfg = config or ScigentConfig.from_env()
    provider_name, problem = worker_provider_problem(cfg)
    if problem is not None:
        raise PreflightError(
            f"live-test pre-flight: model provider {provider_name!r} cannot serve suite {suite.name!r} — "
            f"{problem}. {_isolation_hint(cfg)}"
        )

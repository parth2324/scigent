"""Password resolution for the state DB — Postgres (via env or AWS Secrets Manager).

Called once per engine build (see :func:`scigent.state.engine.make_engine`), returns
the password string to embed in the SA URL. Rotation is handled by rebuilding the
engine (``_reset_engine_for_tests()`` + reconstructing ``StateDB``) rather than
per-connection fetches — matches SCIGENT's single-worker prod shape and keeps the
call path free of ``creator=`` / ``do_connect`` machinery that failed to reliably
propagate the password on SA 2.x + psycopg3.

Mirrors the legacy ``scigent-web/backend/scigent_api/secrets.py`` shape for the boto3
client (tight timeouts, narrow exception surface, DEBUG-level "skip" logging).
Secret payload contract: JSON blob with a ``"password"`` key.
"""

from __future__ import annotations

import logging
import os

from scigent.config import ScigentConfig

logger = logging.getLogger(__name__)


# AWS region for the RDS master-user secret pointed at by ``SCIGENT_DB_SECRET_ARN``.
# us-west-2 is where ``scigent_db`` and its secrets live; ``AWS_REGION`` overrides for a
# future non-us-west-2 deploy (or a test). The fail-fast client config (short timeouts,
# no retries) lives in :mod:`scigent.credentials._boto`, shared with the org-config store.
_AWS_REGION = os.environ.get("AWS_REGION", "us-west-2")


def fetch_password_from_secrets_manager(secret_arn: str) -> str | None:
    """Fetch an RDS master password from AWS Secrets Manager.

    The RDS-managed master secret is JSON (``{"password": ...}``) — the ONE
    non-bare-string secret in SCIGENT, distinct from the bare-string org secrets resolved
    by :func:`scigent.credentials.org_config.dereference_secret`. Returns ``None`` on ANY
    failure (no boto3, no creds, ``AccessDenied``, malformed secret, network timeout).
    The exception surface is narrow (``BotoCoreError``, ``ClientError``,
    ``JSONDecodeError``, ``KeyError``) so a real programming bug elsewhere still surfaces
    instead of being silently swallowed.
    """
    if not secret_arn:
        return None
    try:
        from scigent.credentials._boto import make_client

        client = make_client("secretsmanager", region=_AWS_REGION)
    except ImportError as exc:
        logger.debug("Secrets Manager lookup skipped (no boto3): %s", exc)
        return None

    import json

    from botocore.exceptions import BotoCoreError, ClientError

    try:
        payload = client.get_secret_value(SecretId=secret_arn)
        secret = json.loads(payload["SecretString"])
        return secret["password"]
    except (BotoCoreError, ClientError, json.JSONDecodeError, KeyError) as exc:
        # DEBUG (not exception): the common case is "no IAM creds available in
        # this env" and we don't want a stack trace on every engine build.
        logger.debug("Secrets Manager lookup skipped (%s): %s", type(exc).__name__, exc)
        return None


def resolve_db_password(cfg: ScigentConfig) -> str | None:
    """Return the Postgres password to embed in the SA engine URL, or None.

    Resolution order:

    1. ``cfg.db_password`` set → return it (dev/local: ``SCIGENT_DB_PASSWORD``).
    2. ``cfg.db_secret_arn`` set → fetch from that ARN via AWS SM. On dev/prod the
       ARN is served by the org config store (``SCIGENT_DB_SECRET_ARN``, SOFT-2190) and
       the host instance-profile role reads the RDS master secret.
    3. Neither set → ``None``. The old hardcoded env-selected dev/prod RDS ARN
       fallback is retired (SOFT-2190): a missing password yields a loud psycopg
       ``fe_sendauth`` rather than a silent guess at which RDS instance to hit.

    A ``None`` return is not fatal here — psycopg surfaces the resulting
    ``fe_sendauth`` from the DB side, which is the right error to see.
    """
    if cfg.db_password:
        return cfg.db_password
    if not cfg.db_secret_arn:
        return None
    return fetch_password_from_secrets_manager(cfg.db_secret_arn)

"""Shared boto3 client construction for the credential layer.

Single home for the fail-fast client config used by both the RDS-password path
(``scigent.state.credentials``) and the org-config store (``scigent.credentials.org_config``).
boto3 is an optional dependency, lazy-imported here so non-AWS paths pay no import
cost; callers handle :class:`ImportError`.

Short timeouts + no retries: these clients run on process-start / engine-build hot
paths, where "fail fast, return None/{}, let the caller decide" beats stalling ~60s
on a broken route.
"""

from __future__ import annotations

from typing import Any

_CONNECT_TIMEOUT_S = 3
_READ_TIMEOUT_S = 3
_MAX_ATTEMPTS = 1


def make_client(service_name: str, *, region: str = "us-west-2") -> Any:
    """Build a fail-fast boto3 client for ``service_name`` in ``region``.

    Auth is resolved by boto3's default provider chain — an SSO/named profile
    locally, an instance-profile role on a cloud host — the same code
    path in both places. Raises :class:`ImportError` if boto3 is not installed.

    Parameters
    ----------
    service_name
        e.g. ``"ssm"`` or ``"secretsmanager"``.
    region
        AWS region. Defaults to ``us-west-2`` (the region the SCIGENT org store and
        secrets live in); callers targeting a differently-regioned resource pass
        their own.
    """
    import boto3
    from botocore.config import Config

    return boto3.client(
        service_name,
        region_name=region,
        config=Config(
            connect_timeout=_CONNECT_TIMEOUT_S,
            read_timeout=_READ_TIMEOUT_S,
            retries={"max_attempts": _MAX_ATTEMPTS},
        ),
    )

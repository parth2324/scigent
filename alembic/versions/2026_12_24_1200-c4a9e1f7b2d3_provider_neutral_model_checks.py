"""provider_neutral_model_checks: drop the vendor model lists from the sessions CHECK constraints.

Revision ID: c4a9e1f7b2d3
Revises: d7e679558adf
Create Date: 2026-12-24 12:00:00+00:00

X1 (provider-agnostic, subscription only). The pay-per-token ``api`` worker backend and its Grok /
DeepSeek wires are gone, so a stored ``grok*`` / ``deepseek*`` runtime selection names a model no
provider serves any more. Model ids are provider vocabulary: ``model.runtime_controls`` validates them
against the active provider at app level, and the schema keeps only a vendor-neutral "not blank" check.

Upgrade:
  1. NULL every ``grok*`` / ``deepseek*`` root override (``host_model_override``,
     ``specialist_model_override``): NULL means "use the provider default", which is exactly the
     fallback a removed model needs. The effort overrides stay (their vocabulary is unchanged).
  2. NULL the whole ``worker_model_pin`` / ``worker_effort_pin`` pair of every delegate pinned to a
     ``grok*`` / ``deepseek*`` model. The pair must stay all-or-nothing
     (``ck_sessions_worker_runtime_pin_pair``); a NULL pair is the existing "predates runtime pins"
     sentinel, so such a delegate resumes on the controlling root's selection.
  3. Replace ``ck_sessions_host_model_override``, ``ck_sessions_specialist_model_override`` and
     ``ck_sessions_worker_model_pin`` with ``LENGTH(TRIM(col)) > 0`` checks (same names).

Downgrade restores the vendor lists. It first NULLs any value the old lists would refuse (a model a
later provider added), as the upgrade did for the removed vendors; the NULLed grok/deepseek values are
not restored (they were unservable).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "c4a9e1f7b2d3"
down_revision: str | Sequence[str] | None = "d7e679558adf"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_REMOVED_VENDOR = "(LOWER(TRIM({col})) LIKE 'grok%' OR LOWER(TRIM({col})) LIKE 'deepseek%')"

_OLD_MODELS = "('grok-4.6', 'claude-opus-5', 'claude-sonnet-5', 'deepseek-v4-flash-0731')"
_OLD_PIN = (
    "LOWER(TRIM(worker_model_pin)) LIKE 'grok%' OR "
    "LOWER(TRIM(worker_model_pin)) LIKE 'deepseek%' OR "
    "LOWER(TRIM(worker_model_pin)) LIKE '%claude%' OR "
    "LOWER(TRIM(worker_model_pin)) LIKE '%opus%' OR "
    "LOWER(TRIM(worker_model_pin)) LIKE '%sonnet%'"
)

_CHECKS = ("ck_sessions_host_model_override", "ck_sessions_specialist_model_override", "ck_sessions_worker_model_pin")


def _replace_checks(host: str, specialist: str, pin: str) -> None:
    for name in _CHECKS:
        op.drop_constraint(name, "sessions", type_="check")
    op.create_check_constraint("ck_sessions_host_model_override", "sessions", host)
    op.create_check_constraint("ck_sessions_specialist_model_override", "sessions", specialist)
    op.create_check_constraint("ck_sessions_worker_model_pin", "sessions", pin)


def upgrade() -> None:
    for col in ("host_model_override", "specialist_model_override"):
        op.execute(f"UPDATE sessions SET {col} = NULL WHERE {_REMOVED_VENDOR.format(col=col)}")
    op.execute(
        "UPDATE sessions SET worker_model_pin = NULL, worker_effort_pin = NULL "
        f"WHERE {_REMOVED_VENDOR.format(col='worker_model_pin')}"
    )
    _replace_checks(
        "host_model_override IS NULL OR LENGTH(TRIM(host_model_override)) > 0",
        "specialist_model_override IS NULL OR LENGTH(TRIM(specialist_model_override)) > 0",
        "worker_model_pin IS NULL OR LENGTH(TRIM(worker_model_pin)) > 0",
    )


def downgrade() -> None:
    for col in ("host_model_override", "specialist_model_override"):
        op.execute(f"UPDATE sessions SET {col} = NULL WHERE {col} NOT IN {_OLD_MODELS}")
    op.execute(
        "UPDATE sessions SET worker_model_pin = NULL, worker_effort_pin = NULL "
        f"WHERE worker_model_pin IS NOT NULL AND NOT ({_OLD_PIN})"
    )
    _replace_checks(
        f"host_model_override IS NULL OR host_model_override IN {_OLD_MODELS}",
        f"specialist_model_override IS NULL OR specialist_model_override IN {_OLD_MODELS}",
        f"worker_model_pin IS NULL OR ({_OLD_PIN})",
    )

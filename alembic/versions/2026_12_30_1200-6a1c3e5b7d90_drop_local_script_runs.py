"""drop_local_script_runs: the local script runner is gone, so its durable run table has no writer.

Revision ID: 6a1c3e5b7d90
Revises: f2b8d4a6c0e3
Create Date: 2026-12-30 12:00:00+00:00

The downgrade recreates the empty table and its indexes; the recorded runs are lost.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "6a1c3e5b7d90"
down_revision: str | Sequence[str] | None = "f2b8d4a6c0e3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_index("idx_local_script_runs_delivery", table_name="local_script_runs")
    op.drop_index("idx_local_script_runs_session", table_name="local_script_runs")
    op.drop_table("local_script_runs")


def downgrade() -> None:
    op.create_table(
        'local_script_runs',
        sa.Column('run_id', sa.String(), primary_key=True, nullable=False),
        sa.Column('session_id', sa.String(), nullable=False),
        sa.Column('source_display_path', sa.String(), nullable=False),
        sa.Column('pid', sa.Integer(), nullable=True),
        sa.Column('pgid', sa.Integer(), nullable=True),
        sa.Column('boot_id', sa.String(), nullable=True),
        sa.Column('leader_start_ticks', sa.BigInteger(), nullable=True),
        sa.Column('cgroup_path', sa.String(), nullable=True),
        sa.Column('effective_timeout_s', sa.Integer(), nullable=False),
        sa.Column('effective_max_rss_mb', sa.Integer(), nullable=False),
        sa.Column('memory_backend', sa.String(), nullable=False),
        sa.Column('run_dir', sa.String(), nullable=False),
        sa.Column('output_dir', sa.String(), nullable=False),
        sa.Column('stdout_path', sa.String(), nullable=False),
        sa.Column('stderr_path', sa.String(), nullable=False),
        sa.Column('staged_source_path', sa.String(), nullable=False),
        sa.Column('status', sa.String(), server_default=sa.text("'launching'"), nullable=False),
        sa.Column('submitted_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.Column('started_at', sa.String(), nullable=True),
        sa.Column('stop_requested_at', sa.String(), nullable=True),
        sa.Column('terminated_at', sa.String(), nullable=True),
        sa.Column('exit_code', sa.Integer(), nullable=True),
        sa.Column('terminating_signal', sa.Integer(), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('stdout_tail', sa.Text(), nullable=True),
        sa.Column('stderr_tail', sa.Text(), nullable=True),
        sa.Column('artifact_manifest', sa.Text(), nullable=True),
        sa.Column('history_injected_at', sa.String(), nullable=True),
        sa.Column('sort_ns', sa.BigInteger(), nullable=False),
        sa.CheckConstraint("status IN ('launching', 'running', 'stop_requested', 'succeeded', 'failed', 'timed_out', 'memory_limited', 'stopped', 'orphan_reaped', 'outcome_unknown_after_restart', 'launch_failed')", name='ck_local_script_runs_status'),
        sa.CheckConstraint("memory_backend IN ('cgroup_v2', 'proc_rlimit')", name='ck_local_script_runs_memory_backend'),
        sa.CheckConstraint('effective_timeout_s >= 1 AND effective_max_rss_mb >= 1', name='ck_local_script_runs_positive_limits'),
    )
    op.create_index('idx_local_script_runs_session', 'local_script_runs', ['session_id', 'submitted_at'])
    op.create_index('idx_local_script_runs_delivery', 'local_script_runs', ['history_injected_at', 'submitted_at'])

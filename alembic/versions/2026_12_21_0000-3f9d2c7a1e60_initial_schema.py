"""Initial schema (fresh baseline for the minimal harness).

Revision ID: 3f9d2c7a1e60
Revises:
Create Date: 2026-12-21 00:00:00+00:00

One squashed baseline replacing the inherited revision chain. It creates every table declared on
``scigent.state.models.Base.metadata`` (hand-rendered from the models; migrations never import app
code), then the Postgres-only objects the models deliberately do not declare and that
``scigent.state.alembic_helpers.include_object_filter`` hides from autogenerate:

- the ``vector`` extension, installed into ``public`` (database-scoped but schema-resident: an
  unqualified install would land in the app schema; ``public`` is on the pinned ``search_path`` so
  the unqualified ``vector(1536)`` / ``vector_cosine_ops`` references below still resolve);
- ``search_tsv`` ``tsvector`` GENERATED columns + GIN indexes on ``user_findings``,
  ``project_memory`` and ``session_context_embeddings`` (lexical recall / findings search);
- ``session_context_embeddings.embedding_vec vector(1536)``, its denormalized ``project_id`` scope
  column, the HNSW cosine index and the ``project_id`` B-tree index (semantic recall);
- the ``gateway_owner_generation_seq`` sequence (``StateDB`` reads it via ``nextval``);
- ``STORAGE EXTERNAL`` on ``session_shares.bundle_blob`` (already-compressed zip bytes).

Like the rest of the runtime this is Postgres-only.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "3f9d2c7a1e60"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Extension first: nothing below depends on it until session_context_embeddings, but a missing
    # pgvector install should fail before any table exists.
    op.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")

    op.create_table(
        'users',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('name', sa.String(), unique=True, nullable=False),
    )
    op.create_table(
        'messages',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('turn_id', sa.Integer(), nullable=False),
        sa.Column('role', sa.String(), nullable=False),
        sa.Column('content', sa.String(), nullable=False),
        sa.Column('thinking', sa.String(), nullable=True),
        sa.Column('thinking_duration_s', sa.Float(), nullable=True),
        sa.Column('tool_calls', sa.String(), nullable=True),
        sa.Column('content_offset', sa.Integer(), nullable=True),
        sa.Column('ingress_text', sa.Text(), nullable=True),
        sa.Column('created_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    )
    op.create_table(
        'cost_ledger',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('session_id', sa.String(), nullable=False),
        sa.Column('turn_id', sa.Integer(), nullable=True),
        sa.Column('provider', sa.String(), nullable=False),
        sa.Column('role', sa.String(), nullable=False),
        sa.Column('model', sa.String(), nullable=False),
        sa.Column('input_tokens', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('output_tokens', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('cache_read_tokens', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('cache_create_tokens', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('usd', sa.Float(), server_default=sa.text('0'), nullable=False),
        sa.Column('created_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    )
    op.create_index('idx_cost_session', 'cost_ledger', ['session_id'])
    op.create_table(
        'reasoning_traces',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('session_id', sa.String(), nullable=False),
        sa.Column('turn_id', sa.Integer(), nullable=False),
        sa.Column('capture_type', sa.String(), nullable=False),
        sa.Column('content', sa.String(), nullable=False),
        sa.Column('meta', sa.String(), nullable=True),
        sa.Column('created_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    )
    op.create_index('idx_traces_session_turn', 'reasoning_traces', ['session_id', 'turn_id'])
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
    op.create_table(
        'memo_nudge_state',
        sa.Column('root_session_id', sa.String(), primary_key=True, nullable=False),
        sa.Column('memo_id', sa.String(), nullable=True),
        sa.Column('memo_revision', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('governed_turns', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('last_counted_user_message_id', sa.BigInteger(), server_default=sa.text('0'), nullable=False),
        sa.Column('last_counted_turn_id', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('fired', sa.String(), nullable=True),
        sa.Column('updated_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.CheckConstraint('(memo_id IS NULL AND memo_revision = 0) OR (memo_id IS NOT NULL AND memo_revision >= 1)', name='ck_memo_nudge_state_memo_identity'),
        sa.CheckConstraint('governed_turns >= 0', name='ck_memo_nudge_state_governed_turns'),
        sa.CheckConstraint('last_counted_user_message_id >= 0', name='ck_memo_nudge_state_last_counted_user_message_id'),
        sa.CheckConstraint('last_counted_turn_id >= 0', name='ck_memo_nudge_state_last_counted_turn_id'),
        sa.CheckConstraint('(last_counted_user_message_id = 0 AND last_counted_turn_id = 0) OR (last_counted_user_message_id > 0 AND last_counted_turn_id > 0)', name='ck_memo_nudge_state_last_counted_identity'),
    )
    op.create_table(
        'child_finished_events',
        sa.Column('id', sa.String(), primary_key=True, nullable=False),
        sa.Column('parent_session_id', sa.String(), nullable=False),
        sa.Column('child_session_id', sa.String(), nullable=True),
        sa.Column('background_task_id', sa.String(), nullable=False),
        sa.Column('event_json', sa.String(), nullable=False),
        sa.Column('published_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.Column('drained_at', sa.String(), nullable=True),
        sa.Column('governing_brief_session_id', sa.String(), nullable=True),
        sa.Column('pinned_revision', sa.Integer(), nullable=True),
    )
    op.create_index('idx_child_finished_parent', 'child_finished_events', ['parent_session_id'])
    op.create_table(
        'projects',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('name', sa.String(), nullable=False),
        sa.Column('display_name', sa.String(), nullable=True),
        sa.Column('is_default', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.UniqueConstraint('user_id', 'name', name='uq_projects_user_name'),
    )
    op.create_index('uq_projects_one_default_per_user', 'projects', ['user_id'], unique=True, postgresql_where=sa.text('is_default'))
    op.create_index('uq_projects_user_label', 'projects', ['user_id', sa.text('COALESCE(display_name, name)')], unique=True)
    op.create_table(
        'tool_audit',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('session_id', sa.String(), nullable=False),
        sa.Column('turn_id', sa.Integer(), nullable=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('tool_name', sa.String(), nullable=False),
        sa.Column('args', sa.String(), nullable=True),
        sa.Column('result_summary', sa.String(), nullable=True),
        sa.Column('success', sa.Integer(), nullable=False),
        sa.Column('latency_ms', sa.Integer(), nullable=True),
        sa.Column('error', sa.String(), nullable=True),
        sa.Column('created_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.Column('effective_ok', sa.Integer(), nullable=True),
    )
    op.create_index('idx_tool_audit_session', 'tool_audit', ['session_id'])
    op.create_table(
        'ungoverned_turns',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('session_id', sa.String(), nullable=False),
        sa.Column('root_session_id', sa.String(), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('turn_id', sa.Integer(), nullable=False),
        sa.Column('spawn_kind', sa.String(), nullable=True),
        sa.Column('origin', sa.String(), nullable=False),
        sa.Column('tool_names', sa.String(), nullable=False),
        sa.Column('tool_count', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    )
    op.create_index('idx_ungoverned_turns_session', 'ungoverned_turns', ['session_id'])
    op.create_index('idx_ungoverned_turns_root_created', 'ungoverned_turns', ['root_session_id', 'created_at'])
    op.create_table(
        'session_messages',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('message_id', sa.Integer(), sa.ForeignKey('messages.id'), nullable=False),
        sa.Column('session_id', sa.String(), nullable=False),
        sa.UniqueConstraint('message_id', 'session_id', name='uq_session_messages_message_session'),
    )
    op.create_index('idx_session_messages_session', 'session_messages', ['session_id', 'message_id'])
    op.create_table(
        'message_attachments',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('message_id', sa.Integer(), sa.ForeignKey('messages.id'), unique=True, nullable=False),
        sa.Column('content_blocks', sa.String(), nullable=False),
    )
    op.create_table(
        'sessions',
        sa.Column('id', sa.String(), primary_key=True, nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('project_id', sa.Integer(), sa.ForeignKey('projects.id'), nullable=False),
        sa.Column('parent_session_id', sa.String(), sa.ForeignKey('sessions.id'), nullable=True),
        sa.Column('spawn_kind', sa.String(), nullable=True),
        sa.Column('active_agent_id', sa.String(), server_default=sa.text("'scigent_host'"), nullable=False),
        sa.Column('started_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.Column('ended_at', sa.String(), nullable=True),
        sa.Column('status', sa.String(), server_default=sa.text("'active'"), nullable=False),
        sa.Column('artifact_dir', sa.String(), nullable=True),
        sa.Column('title', sa.String(), nullable=True),
        sa.Column('archived', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('worker_sdk_session_id', sa.String(), nullable=True),
        sa.Column('exit_reason', sa.String(), nullable=True),
        sa.Column('stop_requested_at', sa.String(), nullable=True),
        sa.Column('iterations_used', sa.Integer(), nullable=True),
        sa.Column('gateway_owner_generation', sa.BigInteger(), nullable=True),
        sa.Column('last_turn_id', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('context_id', sa.Integer(), nullable=True),
        sa.Column('sort_ns', sa.BigInteger(), nullable=True),
        sa.Column('delegate_runtime', sa.String(), nullable=True),
        sa.Column('host_effort_override', sa.String(), nullable=True),
        sa.Column('specialist_effort_override', sa.String(), nullable=True),
        sa.Column('host_model_override', sa.String(), nullable=True),
        sa.Column('specialist_model_override', sa.String(), nullable=True),
        sa.Column('auto_mode', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('workflow_overlay_phase', sa.String(), server_default=sa.text("'off'"), nullable=False),
        sa.Column('worker_effort_pin', sa.String(), nullable=True),
        sa.Column('worker_model_pin', sa.String(), nullable=True),
        sa.Column('governing_brief_session_id', sa.String(), sa.ForeignKey('sessions.id'), nullable=True),
        sa.Column('pinned_revision', sa.Integer(), nullable=True),
        sa.Column('pinned_brief_content_sha256', sa.String(64), nullable=True),
        sa.CheckConstraint("pinned_brief_content_sha256 IS NULL OR (governing_brief_session_id IS NOT NULL AND pinned_revision >= 1 AND pinned_brief_content_sha256 ~ '^[0-9a-f]{64}$')", name='ck_sessions_pinned_brief_content_sha256'),
        sa.CheckConstraint("host_effort_override IS NULL OR host_effort_override IN ('low', 'medium', 'high', 'xhigh')", name='ck_sessions_host_effort_override'),
        sa.CheckConstraint("specialist_effort_override IS NULL OR specialist_effort_override IN ('low', 'medium', 'high', 'xhigh')", name='ck_sessions_specialist_effort_override'),
        sa.CheckConstraint("host_model_override IS NULL OR host_model_override IN ('grok-4.6', 'claude-opus-5', 'claude-sonnet-5', 'deepseek-v4-flash-0731')", name='ck_sessions_host_model_override'),
        sa.CheckConstraint("specialist_model_override IS NULL OR specialist_model_override IN ('grok-4.6', 'claude-opus-5', 'claude-sonnet-5', 'deepseek-v4-flash-0731')", name='ck_sessions_specialist_model_override'),
        sa.CheckConstraint("worker_effort_pin IS NULL OR worker_effort_pin IN ('low', 'medium', 'high', 'xhigh')", name='ck_sessions_worker_effort_pin'),
        sa.CheckConstraint("worker_model_pin IS NULL OR (LOWER(TRIM(worker_model_pin)) LIKE 'grok%' OR LOWER(TRIM(worker_model_pin)) LIKE 'deepseek%' OR LOWER(TRIM(worker_model_pin)) LIKE '%claude%' OR LOWER(TRIM(worker_model_pin)) LIKE '%opus%' OR LOWER(TRIM(worker_model_pin)) LIKE '%sonnet%')", name='ck_sessions_worker_model_pin'),
        sa.CheckConstraint('(worker_effort_pin IS NULL) = (worker_model_pin IS NULL)', name='ck_sessions_worker_runtime_pin_pair'),
        sa.CheckConstraint("(worker_effort_pin IS NULL AND worker_model_pin IS NULL) OR COALESCE(spawn_kind, '') = 'delegate'", name='ck_sessions_worker_runtime_pins_delegate_only'),
        sa.CheckConstraint("workflow_overlay_phase IN ('off', 'rds', 'pipeline')", name='ck_sessions_workflow_overlay_phase'),
    )
    op.create_index('idx_sessions_parent', 'sessions', ['parent_session_id'])
    op.create_index('idx_sessions_active_delegate_gateway_owner', 'sessions', ['gateway_owner_generation'], postgresql_where=sa.text("status = 'active' AND spawn_kind = 'delegate' AND gateway_owner_generation IS NOT NULL"))
    op.create_table(
        'skill_usage',
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), primary_key=True, nullable=False),
        sa.Column('project_id', sa.Integer(), sa.ForeignKey('projects.id'), primary_key=True, nullable=False),
        sa.Column('root', sa.String(), primary_key=True, nullable=False),
        sa.Column('name', sa.String(), primary_key=True, nullable=False),
        sa.Column('created_by', sa.String(), nullable=True),
        sa.Column('created_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.Column('last_used_at', sa.String(), nullable=True),
        sa.Column('last_viewed_at', sa.String(), nullable=True),
        sa.Column('last_patched_at', sa.String(), nullable=True),
        sa.Column('use_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('view_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('patch_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('load_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('failure_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('state', sa.String(), server_default=sa.text("'active'"), nullable=False),
        sa.Column('pinned', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('archived_at', sa.String(), nullable=True),
    )
    op.create_index('idx_skill_usage_curator', 'skill_usage', ['user_id', 'project_id', 'created_by', 'state'])
    op.create_table(
        'user_findings',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('session_id', sa.String(), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('project_id', sa.Integer(), sa.ForeignKey('projects.id'), nullable=False),
        sa.Column('title', sa.String(), nullable=False),
        sa.Column('body', sa.String(), nullable=False),
        sa.Column('confidence', sa.Float(), nullable=True),
        sa.Column('entity_drug', sa.String(), nullable=True),
        sa.Column('entity_gene', sa.String(), nullable=True),
        sa.Column('entity_cell_line', sa.String(), nullable=True),
        sa.Column('source', sa.String(), server_default=sa.text("'transcript'"), nullable=False),
        sa.Column('source_ref', sa.String(), nullable=True),
        sa.Column('content_hash', sa.String(), server_default=sa.text("''"), nullable=False),
        sa.Column('created_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    )
    op.create_index('idx_user_findings_dedup', 'user_findings', ['project_id', 'content_hash'], unique=True)
    op.create_table(
        'project_memory',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('project_id', sa.Integer(), sa.ForeignKey('projects.id'), nullable=False),
        sa.Column('scope', sa.String(), server_default=sa.text("'project'"), nullable=False),
        sa.Column('content', sa.String(), nullable=False),
        sa.Column('content_hash', sa.String(), server_default=sa.text("''"), nullable=False),
        sa.Column('category', sa.String(), server_default=sa.text("'general'"), nullable=False),
        sa.Column('created_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.Column('updated_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.Column('session_id', sa.String(), nullable=True),
        sa.CheckConstraint("scope IN ('project', 'user', 'global')", name='ck_project_memory_scope'),
    )
    op.create_index('idx_project_memory_partition', 'project_memory', ['user_id', 'project_id', 'scope'])
    op.create_index('idx_project_memory_dedup', 'project_memory', ['user_id', 'project_id', 'content_hash'], unique=True)
    op.create_table(
        'campaigns',
        sa.Column('id', sa.String(), primary_key=True, nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('project_id', sa.Integer(), sa.ForeignKey('projects.id'), nullable=False),
        sa.Column('hypothesis', sa.String(), nullable=False),
        sa.Column('max_iterations', sa.Integer(), server_default=sa.text('5'), nullable=False),
        sa.Column('status', sa.String(), server_default=sa.text("'pending'"), nullable=False),
        sa.Column('started_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.Column('completed_at', sa.String(), nullable=True),
        sa.Column('config', sa.String(), nullable=True),
        sa.Column('result_summary', sa.String(), nullable=True),
    )
    op.create_table(
        'tool_result_cache',
        sa.Column('key', sa.String(), primary_key=True, nullable=False),
        sa.Column('tool_name', sa.String(), nullable=False),
        sa.Column('params', sa.String(), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('project_id', sa.Integer(), sa.ForeignKey('projects.id'), nullable=False),
        sa.Column('last_accessed', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.Column('raw_len', sa.Integer(), nullable=True),
        sa.Column('authority', sa.String(), nullable=True),
        sa.Column('effective_base_budget', sa.Integer(), nullable=True),
    )
    op.create_index('idx_tool_result_cache_partition', 'tool_result_cache', ['user_id', 'project_id'])
    op.create_table(
        'session_artifacts',
        sa.Column('session_id', sa.String(), sa.ForeignKey('sessions.id', name='fk_session_artifacts_session', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('artifact_id', sa.String(), primary_key=True, nullable=False),
        sa.Column('kind', sa.String(), nullable=False),
        sa.Column('latest_revision', sa.Integer(), nullable=False),
        sa.CheckConstraint("artifact_id = 'research-memo'", name='ck_session_artifacts_artifact_id'),
        sa.CheckConstraint("kind = 'research_memo'", name='ck_session_artifacts_kind'),
        sa.CheckConstraint('latest_revision >= 1', name='ck_session_artifacts_latest_revision'),
        sa.UniqueConstraint('session_id', name='uq_session_artifacts_session_id'),
    )
    op.create_table(
        'session_shares',
        sa.Column('id', sa.String(), primary_key=True, nullable=False),
        sa.Column('token_hash', sa.String(), nullable=False),
        sa.Column('root_session_id', sa.String(), sa.ForeignKey('sessions.id', name='fk_session_shares_root_session', ondelete='CASCADE'), nullable=False),
        sa.Column('member_ids', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('member_labels', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('kind', sa.String(), server_default=sa.text("'session'"), nullable=False),
        sa.Column('message_watermark', sa.BigInteger(), nullable=True),
        sa.Column('memo_id', sa.String(), nullable=True),
        sa.Column('memo_revision', sa.Integer(), nullable=True),
        sa.Column('artifact_revision', sa.Integer(), nullable=True),
        sa.Column('brief_schema_version', sa.Integer(), nullable=True),
        sa.Column('brief_content', sa.Text(), nullable=True),
        sa.Column('frozen_at', sa.String(), nullable=False),
        sa.Column('created_by', sa.String(), nullable=False),
        sa.Column('created_at', sa.String(), nullable=False),
        sa.Column('expires_at', sa.String(), nullable=True),
        sa.Column('revoked_at', sa.String(), nullable=True),
        sa.Column('bundle_blob', sa.LargeBinary(), nullable=True),
        sa.Column('bundle_manifest', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.CheckConstraint('length(token_hash) > 0', name='ck_session_shares_token_hash_nonempty'),
        sa.CheckConstraint("member_ids <> '[]'", name='ck_session_shares_member_ids_nonempty'),
        sa.CheckConstraint('message_watermark >= 0', name='ck_session_shares_message_watermark'),
        sa.CheckConstraint("kind IN ('session','memo')", name='ck_session_shares_kind'),
        sa.CheckConstraint("(kind = 'session' AND message_watermark IS NOT NULL) OR (kind = 'memo' AND message_watermark IS NULL AND artifact_revision IS NOT NULL AND memo_id IS NOT NULL AND memo_revision IS NOT NULL)", name='ck_session_shares_kind_shape'),
        sa.CheckConstraint('memo_revision IS NULL OR memo_revision >= 1', name='ck_session_shares_memo_revision'),
        sa.CheckConstraint('artifact_revision IS NULL OR artifact_revision >= 1', name='ck_session_shares_artifact_revision'),
        sa.CheckConstraint('(brief_content IS NULL) = (brief_schema_version IS NULL)', name='ck_session_shares_brief_pin_pair'),
        sa.CheckConstraint('brief_schema_version IS NULL OR brief_schema_version >= 1', name='ck_session_shares_brief_schema_version'),
        sa.CheckConstraint("kind = 'session' OR brief_content IS NULL", name='ck_session_shares_memo_has_no_brief'),
    )
    op.create_index('idx_session_shares_root_session', 'session_shares', ['root_session_id'])
    op.create_table(
        'session_contexts',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('session_id', sa.String(), sa.ForeignKey('sessions.id'), nullable=False),
        sa.Column('parent_id', sa.Integer(), sa.ForeignKey('session_contexts.id'), nullable=True),
        sa.Column('content', sa.String(), nullable=False),
        sa.Column('tags', sa.String(), nullable=True),
        sa.Column('is_raw', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('created_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    )
    op.create_index('idx_session_contexts_session', 'session_contexts', ['session_id'])
    op.create_table(
        'user_prefs',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('category', sa.String(), nullable=False),
        sa.Column('content', sa.String(), nullable=False),
        sa.Column('content_hash', sa.String(), server_default=sa.text("''"), nullable=False),
        sa.Column('confirm_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('last_confirmed', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.Column('status', sa.String(), server_default=sa.text("'active'"), nullable=False),
        sa.Column('supersedes', sa.Integer(), sa.ForeignKey('user_prefs.id'), nullable=True),
        sa.Column('source_session_id', sa.String(), sa.ForeignKey('sessions.id'), nullable=True),
        sa.Column('source_project_id', sa.Integer(), sa.ForeignKey('projects.id'), nullable=True),
        sa.Column('created_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.Column('updated_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.CheckConstraint("category IN ('identity', 'preference', 'constraint', 'glossary')", name='ck_user_prefs_category'),
        sa.CheckConstraint("status IN ('active', 'retracted')", name='ck_user_prefs_status'),
    )
    op.create_index('idx_user_prefs_user', 'user_prefs', ['user_id'])
    op.create_table(
        'research_briefs',
        sa.Column('id', sa.String(), primary_key=True, nullable=False),
        sa.Column('session_id', sa.String(), sa.ForeignKey('sessions.id', ondelete='CASCADE'), nullable=False),
        sa.Column('schema_version', sa.Integer(), server_default=sa.text('1'), nullable=False),
        sa.Column('revision', sa.Integer(), server_default=sa.text('1'), nullable=False),
        sa.Column('state', sa.String(), server_default=sa.text("'draft'"), nullable=False),
        sa.Column('content', sa.String(), nullable=False),
        sa.Column('pending_question', sa.String(), nullable=True),
        sa.Column('pending_fields', sa.String(), nullable=True),
        sa.Column('pending_options', sa.String(), nullable=True),
        sa.Column('pending_recommended', sa.String(), nullable=True),
        sa.Column('answer_message_id', sa.Integer(), sa.ForeignKey('messages.id', ondelete='RESTRICT'), nullable=True),
        sa.Column('answer_source', sa.String(), server_default=sa.text("'user'"), nullable=False),
        sa.Column('asked_turn_id', sa.Integer(), nullable=True),
        sa.Column('answered_turn_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.Column('updated_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.CheckConstraint("state IN ('draft', 'awaiting_user', 'answer_received', 'ready')", name='ck_research_briefs_state'),
        sa.CheckConstraint("state <> 'awaiting_user' OR pending_question IS NOT NULL", name='ck_research_briefs_awaiting_needs_question'),
        sa.CheckConstraint("answer_source IN ('user', 'auto')", name='ck_research_briefs_answer_source'),
        sa.CheckConstraint("state <> 'answer_received' OR ((answer_source = 'user' AND answer_message_id IS NOT NULL) OR (answer_source = 'auto' AND answer_message_id IS NULL))", name='ck_research_briefs_answered_provenance'),
        sa.CheckConstraint("state <> 'awaiting_user' OR answer_message_id IS NULL", name='ck_research_briefs_awaiting_has_no_answer'),
        sa.CheckConstraint("pending_question IS NULL OR state IN ('awaiting_user', 'answer_received')", name='ck_research_briefs_pending_only_when_open'),
        sa.CheckConstraint("state <> 'ready' OR ((answer_source = 'user' AND answer_message_id IS NOT NULL) OR (answer_source = 'auto' AND answer_message_id IS NULL))", name='ck_research_briefs_ready_provenance'),
        sa.CheckConstraint('(pending_question IS NULL) = (pending_fields IS NULL)', name='ck_research_briefs_pending_pair'),
        sa.CheckConstraint("state <> 'answer_received' OR pending_question IS NOT NULL", name='ck_research_briefs_answered_needs_question'),
        sa.CheckConstraint("pending_options IS NULL OR state IN ('awaiting_user', 'answer_received')", name='ck_research_briefs_options_only_when_open'),
        sa.CheckConstraint('pending_options IS NULL OR pending_question IS NOT NULL', name='ck_research_briefs_options_need_question'),
        sa.CheckConstraint('pending_recommended IS NULL OR pending_options IS NOT NULL', name='ck_research_briefs_recommended_needs_options'),
        sa.CheckConstraint("pending_recommended IS NULL OR state IN ('awaiting_user', 'answer_received')", name='ck_research_briefs_recommended_only_when_open'),
        sa.UniqueConstraint('session_id', name='uq_research_briefs_session'),
    )
    op.create_table(
        'research_memos',
        sa.Column('memo_id', sa.String(), primary_key=True, nullable=False),
        sa.Column('root_session_id', sa.String(), sa.ForeignKey('sessions.id', ondelete='CASCADE'), nullable=False),
        sa.Column('supersedes_memo_id', sa.String(), sa.ForeignKey('research_memos.memo_id', ondelete='RESTRICT'), nullable=True),
        sa.Column('supersession_reason', sa.String(), nullable=True),
        sa.Column('superseded_by_memo_id', sa.String(), sa.ForeignKey('research_memos.memo_id', ondelete='RESTRICT', deferrable=True, initially='IMMEDIATE', name='research_memos_superseded_by_memo_id_fkey'), nullable=True),
        sa.Column('schema_version', sa.Integer(), server_default=sa.text(str(9)), nullable=False),
        sa.Column('mode', sa.String(), server_default=sa.text("'workflow'"), nullable=False),
        sa.Column('revision', sa.Integer(), server_default=sa.text('1'), nullable=False),
        sa.Column('question', sa.String(), nullable=True),
        sa.Column('hypothesis', sa.String(), nullable=True),
        sa.Column('decision', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('default_memo', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('created_at', sa.String(), nullable=False),
        sa.Column('updated_at', sa.String(), nullable=False),
        sa.CheckConstraint('schema_version >= 1', name='ck_research_memos_schema_version'),
        sa.CheckConstraint('revision >= 1', name='ck_research_memos_revision'),
        sa.CheckConstraint("mode IN ('ledger', 'workflow')", name='ck_research_memos_mode'),
        sa.CheckConstraint("(mode = 'workflow' AND question IS NOT NULL AND hypothesis IS NOT NULL) OR (mode = 'ledger' AND ((schema_version = 8 AND revision = 1) OR schema_version = 9) AND question IS NULL AND hypothesis IS NULL AND decision IS NULL AND supersedes_memo_id IS NULL AND supersession_reason IS NULL)", name='ck_research_memos_mode_shape'),
        sa.CheckConstraint('(schema_version < 9 AND default_memo IS NULL) OR (schema_version >= 9 AND default_memo IS NOT NULL)', name='ck_research_memos_default_memo_shape'),
        sa.CheckConstraint('supersedes_memo_id IS NULL OR supersedes_memo_id <> memo_id', name='ck_research_memos_no_self_supersede'),
        sa.CheckConstraint('superseded_by_memo_id IS NULL OR superseded_by_memo_id <> memo_id', name='ck_research_memos_not_superseded_by_self'),
        sa.CheckConstraint('(schema_version = 1 AND supersession_reason IS NULL) OR (schema_version >= 2 AND ((supersedes_memo_id IS NULL) = (supersession_reason IS NULL)))', name='ck_research_memos_supersession_reason_pair'),
        sa.CheckConstraint('(schema_version >= 3 OR decision IS NULL)', name='ck_research_memos_decision_version'),
        sa.UniqueConstraint('supersedes_memo_id', name='uq_research_memos_supersedes'),
        sa.UniqueConstraint('superseded_by_memo_id', name='uq_research_memos_superseded_by'),
    )
    op.create_index('uq_research_memos_one_live_per_root', 'research_memos', ['root_session_id'], unique=True, postgresql_where=sa.text('superseded_by_memo_id IS NULL'))
    op.create_table(
        'campaign_iterations',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('campaign_id', sa.String(), sa.ForeignKey('campaigns.id'), nullable=False),
        sa.Column('iteration', sa.Integer(), nullable=False),
        sa.Column('brief', sa.String(), nullable=False),
        sa.Column('child_session_id', sa.String(), nullable=True),
        sa.Column('status', sa.String(), server_default=sa.text("'pending'"), nullable=False),
        sa.Column('cost_usd', sa.Float(), nullable=True),
        sa.Column('summary', sa.String(), nullable=True),
        sa.Column('created_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.Column('completed_at', sa.String(), nullable=True),
    )
    op.create_index('idx_camp_iter_campaign', 'campaign_iterations', ['campaign_id', 'iteration'])
    op.create_table(
        'tool_result_nodes',
        sa.Column('key', sa.String(), primary_key=True, nullable=False),
        sa.Column('cache_key', sa.String(), sa.ForeignKey('tool_result_cache.key', ondelete='CASCADE'), nullable=False),
        sa.Column('value', sa.String(), nullable=False),
        sa.Column('children', sa.String(), server_default=sa.text("'[]'"), nullable=False),
    )
    op.create_index('idx_tool_result_nodes_cache', 'tool_result_nodes', ['cache_key'])
    op.create_table(
        'session_artifact_revisions',
        sa.Column('session_id', sa.String(), primary_key=True, nullable=False),
        sa.Column('artifact_id', sa.String(), primary_key=True, nullable=False),
        sa.Column('revision', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('stage', sa.String(), nullable=False),
        sa.Column('title', sa.String(), nullable=False),
        sa.Column('source_memo_revision', sa.Integer(), nullable=False),
        sa.Column('source_generation_id', sa.String(), nullable=True),
        sa.Column('updated_at', sa.String(), nullable=False),
        sa.Column('html', sa.Text(), nullable=False),
        sa.Column('media_manifest', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.CheckConstraint("artifact_id = 'research-memo'", name='ck_session_artifact_revisions_artifact_id'),
        sa.CheckConstraint('revision >= 1', name='ck_session_artifact_revisions_revision'),
        sa.CheckConstraint("stage IN ('memo', 'reporting', 'final')", name='ck_session_artifact_revisions_stage'),
        sa.CheckConstraint('source_memo_revision >= 1', name='ck_session_artifact_revisions_source_memo_revision'),
        sa.CheckConstraint('length(html) > 0', name='ck_session_artifact_revisions_html_nonempty'),
        sa.CheckConstraint("media_manifest IS NULL OR jsonb_typeof(media_manifest) = 'object'", name='ck_session_artifact_revisions_media_manifest_object'),
        sa.ForeignKeyConstraint(['session_id', 'artifact_id'], ['session_artifacts.session_id', 'session_artifacts.artifact_id'], name='fk_session_artifact_revisions_artifact', ondelete='CASCADE'),
    )
    op.create_table(
        'share_awakenings',
        sa.Column('id', sa.String(), primary_key=True, nullable=False),
        sa.Column('share_id', sa.String(), sa.ForeignKey('session_shares.id', name='fk_share_awakenings_share', ondelete='CASCADE'), nullable=False),
        sa.Column('forked_session_id', sa.String(), sa.ForeignKey('sessions.id', name='fk_share_awakenings_forked_session', ondelete='CASCADE'), nullable=False),
        sa.Column('source_session_id', sa.String(), nullable=False),
        sa.Column('awakened_by', sa.String(), nullable=False),
        sa.Column('awakened_at', sa.String(), nullable=False),
        sa.CheckConstraint('length(awakened_by) > 0', name='ck_share_awakenings_awakened_by_nonempty'),
        sa.CheckConstraint('length(source_session_id) > 0', name='ck_share_awakenings_source_session_id_nonempty'),
    )
    op.create_index('idx_share_awakenings_share_reader', 'share_awakenings', ['share_id', 'awakened_by', sa.desc('awakened_at')])
    op.create_index('idx_share_awakenings_forked_session', 'share_awakenings', ['forked_session_id'])
    op.create_table(
        'session_memo_attachments',
        sa.Column('id', sa.String(), primary_key=True, nullable=False),
        sa.Column('session_id', sa.String(), sa.ForeignKey('sessions.id', name='fk_session_memo_attachments_session', ondelete='CASCADE'), nullable=False),
        sa.Column('share_id', sa.String(), sa.ForeignKey('session_shares.id', name='fk_session_memo_attachments_share', ondelete='CASCADE'), nullable=False),
        sa.Column('artifact_revision', sa.Integer(), nullable=False),
        sa.Column('attached_by', sa.String(), nullable=False),
        sa.Column('attached_at', sa.String(), nullable=False),
        sa.CheckConstraint('length(attached_by) > 0', name='ck_session_memo_attachments_attached_by_nonempty'),
        sa.CheckConstraint('artifact_revision >= 1', name='ck_session_memo_attachments_artifact_revision'),
        sa.UniqueConstraint('session_id', 'share_id', name='uq_session_memo_attachments_session_share'),
    )
    op.create_index('idx_session_memo_attachments_session', 'session_memo_attachments', ['session_id', 'attached_at'])
    op.create_index('idx_session_memo_attachments_share', 'session_memo_attachments', ['share_id'])
    op.create_table(
        'session_context_embeddings',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('context_id', sa.Integer(), sa.ForeignKey('session_contexts.id', ondelete='CASCADE'), nullable=False),
        sa.Column('sentence', sa.String(), nullable=False),
        sa.Column('model', sa.String(), nullable=True),
        sa.Column('dims', sa.Integer(), nullable=True),
        sa.Column('embedding', sa.LargeBinary(), nullable=True),
        sa.Column('embed_status', sa.String(), nullable=True),
        sa.Column('created_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    )
    op.create_index('idx_session_context_embeddings_context', 'session_context_embeddings', ['context_id'])
    op.create_table(
        'research_brief_repair_audit',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('session_id', sa.String(), sa.ForeignKey('sessions.id', ondelete='CASCADE'), nullable=False),
        sa.Column('research_brief_id', sa.String(), sa.ForeignKey('research_briefs.id', ondelete='CASCADE'), nullable=False),
        sa.Column('diagnosis', sa.String(), nullable=False),
        sa.Column('strategy', sa.String(), nullable=False),
        sa.Column('from_schema_version', sa.Integer(), nullable=False),
        sa.Column('to_schema_version', sa.Integer(), nullable=False),
        sa.Column('from_revision', sa.Integer(), nullable=False),
        sa.Column('to_revision', sa.Integer(), nullable=False),
        sa.Column('before_content_sha256', sa.String(), nullable=False),
        sa.Column('after_content_sha256', sa.String(), nullable=False),
        sa.Column('reason', sa.String(), nullable=False),
        sa.Column('created_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.CheckConstraint("diagnosis IN ('future_schema_version', 'corrupt_content')", name='ck_research_brief_repair_audit_diagnosis'),
        sa.CheckConstraint("strategy IN ('use_stored_content', 'replacement_file')", name='ck_research_brief_repair_audit_strategy'),
    )
    op.create_index('idx_research_brief_repair_audit_session', 'research_brief_repair_audit', ['session_id'])
    op.create_table(
        'research_memo_edit_events',
        sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('event_id', sa.String(), nullable=False),
        sa.Column('memo_id', sa.String(), sa.ForeignKey('research_memos.memo_id', ondelete='CASCADE'), nullable=False),
        sa.Column('actor_session_id', sa.String(), sa.ForeignKey('sessions.id', ondelete='CASCADE'), nullable=False),
        sa.Column('actor_agent_id', sa.String(), nullable=False),
        sa.Column('from_revision', sa.Integer(), nullable=False),
        sa.Column('to_revision', sa.Integer(), nullable=False),
        sa.Column('operation', sa.String(), nullable=False),
        sa.Column('target_path', sa.String(), nullable=False),
        sa.Column('before_value', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('after_value', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('recorded_at', sa.String(), nullable=False),
        sa.CheckConstraint('from_revision >= 0', name='ck_research_memo_edit_events_from_revision'),
        sa.CheckConstraint('to_revision >= 1 AND to_revision = from_revision + 1', name='ck_research_memo_edit_events_revision_edge'),
        sa.CheckConstraint('octet_length(actor_agent_id) >= 1', name='ck_research_memo_edit_events_actor'),
        sa.CheckConstraint('octet_length(target_path) >= 1', name='ck_research_memo_edit_events_target_path'),
        sa.CheckConstraint("operation IN ('set_focus', 'add_finding', 'supersede_finding', 'add_unresolved', 'resolve_unresolved', 'set_next', 'clear_next', 'set_workflow_question', 'set_planned_step_field')", name='ck_research_memo_edit_events_operation'),
        sa.UniqueConstraint('event_id', name='uq_research_memo_edit_events_event_id'),
        sa.UniqueConstraint('memo_id', 'to_revision', name='uq_research_memo_edit_events_memo_revision'),
    )
    op.create_index('ix_research_memo_edit_events_memo_id_id', 'research_memo_edit_events', ['memo_id', 'id'])
    op.create_table(
        'research_memo_ledger_entries',
        sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('entry_id', sa.String(), nullable=False),
        sa.Column('memo_id', sa.String(), sa.ForeignKey('research_memos.memo_id', ondelete='CASCADE'), nullable=False),
        sa.Column('kind', sa.String(), nullable=False),
        sa.Column('source_kind', sa.String(), nullable=False),
        sa.Column('source_id', sa.String(), nullable=True),
        sa.Column('summary', sa.String(), nullable=False),
        sa.Column('recorded_at', sa.String(), nullable=False),
        sa.Column('note_kind', sa.String(), nullable=True),
        sa.Column('evidence_class', sa.String(), nullable=True),
        sa.Column('supersedes_entry_id', sa.String(), nullable=True),
        sa.CheckConstraint("kind IN ('ask', 'done', 'capture', 'note')", name='ck_research_memo_ledger_kind'),
        sa.CheckConstraint("source_kind IN ('message', 'tool_audit', 'delegation', 'artifact', 'stored_read', 'host')", name='ck_research_memo_ledger_source_kind'),
        sa.CheckConstraint('octet_length(summary) BETWEEN 1 AND 2000', name='ck_research_memo_ledger_summary_bytes'),
        sa.CheckConstraint('source_id IS NULL OR octet_length(source_id) BETWEEN 1 AND 512', name='ck_research_memo_ledger_source_id_bytes'),
        sa.CheckConstraint("(source_kind = 'host' AND kind = 'note' AND source_id IS NULL AND note_kind IN ('noted', 'established') AND ((note_kind = 'established' AND evidence_class IN ('descriptive_atlas_signal', 'cross_context_corroboration', 'mechanistic_support', 'independent_experimental_validation', 'unresolved')) OR (note_kind = 'noted' AND evidence_class IS NULL))) OR (source_kind <> 'host' AND kind <> 'note' AND source_id IS NOT NULL AND note_kind IS NULL AND evidence_class IS NULL AND supersedes_entry_id IS NULL)", name='ck_research_memo_ledger_authorship_shape'),
        sa.CheckConstraint('supersedes_entry_id IS NULL OR supersedes_entry_id <> entry_id', name='ck_research_memo_ledger_no_self_supersede'),
        sa.UniqueConstraint('memo_id', 'entry_id', name='uq_research_memo_ledger_memo_entry'),
        sa.ForeignKeyConstraint(['memo_id', 'supersedes_entry_id'], ['research_memo_ledger_entries.memo_id', 'research_memo_ledger_entries.entry_id'], name='fk_research_memo_ledger_supersedes_same_memo', ondelete='CASCADE'),
    )
    op.create_index('ix_research_memo_ledger_memo_id_id', 'research_memo_ledger_entries', ['memo_id', 'id'])
    op.create_index('uq_research_memo_ledger_machine_source', 'research_memo_ledger_entries', ['memo_id', 'source_kind', 'source_id'], unique=True, postgresql_where=sa.text("source_kind <> 'host'"))
    op.create_index('uq_research_memo_ledger_superseded_once', 'research_memo_ledger_entries', ['memo_id', 'supersedes_entry_id'], unique=True, postgresql_where=sa.text('supersedes_entry_id IS NOT NULL'))
    op.create_table(
        'research_memo_steps',
        sa.Column('memo_id', sa.String(), sa.ForeignKey('research_memos.memo_id', ondelete='CASCADE'), nullable=False),
        sa.Column('step_id', sa.String(), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('owner_persona', sa.String(), nullable=False),
        sa.Column('status', sa.String(), nullable=False),
        sa.Column('supersedes', sa.String(), nullable=True),
        sa.Column('blocked_reason', sa.String(), nullable=True),
        sa.Column('abandonment_reason', sa.String(), nullable=True),
        sa.Column('report_execution_receipt_id', sa.String(), nullable=True),
        sa.Column('delegate_task_refused_at', sa.String(), nullable=True),
        sa.Column('replaced_at', sa.String(), nullable=True),
        sa.Column('wave_id', sa.String(), nullable=True),
        sa.Column('wave_size', sa.Integer(), nullable=True),
        sa.Column('dispatch_id', sa.String(), nullable=True),
        sa.Column('plan', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('experiment', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('result', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('approval', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.CheckConstraint("status IN ('planned', 'dispatched', 'awaiting_user_approval', 'blocked', 'done', 'superseded', 'abandoned')", name='ck_research_memo_steps_status'),
        sa.CheckConstraint("step_id ~ '^s[0-9]+$'", name='ck_research_memo_steps_step_id_format'),
        sa.CheckConstraint('position >= 0 AND position < 64', name='ck_research_memo_steps_position_bounded'),
        sa.CheckConstraint("status <> 'planned' OR (experiment IS NULL AND result IS NULL)", name='ck_research_memo_steps_planned_has_no_e_or_r'),
        sa.CheckConstraint("status <> 'dispatched' OR result IS NULL", name='ck_research_memo_steps_dispatched_has_no_result'),
        sa.CheckConstraint("status <> 'done' OR (experiment IS NOT NULL AND result IS NOT NULL AND result->>'status' <> 'blocked' AND experiment->>'ended_at' IS NOT NULL)", name='ck_research_memo_steps_done_is_complete'),
        sa.CheckConstraint("status <> 'blocked' OR blocked_reason IS NOT NULL", name='ck_research_memo_steps_blocked_needs_reason'),
        sa.CheckConstraint("blocked_reason IS NULL OR status IN ('blocked', 'superseded', 'abandoned')", name='ck_research_memo_steps_reason_only_when_retired_or_blocked'),
        sa.CheckConstraint("abandonment_reason IS NULL OR status = 'abandoned'", name='ck_research_memo_steps_abandonment_reason_status'),
        sa.CheckConstraint('result IS NULL OR experiment IS NOT NULL', name='ck_research_memo_steps_result_needs_experiment'),
        sa.CheckConstraint('supersedes IS NULL OR supersedes <> step_id', name='ck_research_memo_steps_no_self_supersede'),
        sa.PrimaryKeyConstraint('memo_id', 'step_id'),
        sa.UniqueConstraint('memo_id', 'position', name='uq_research_memo_steps_position'),
    )
    op.create_table(
        'report_execution_receipts',
        sa.Column('receipt_id', sa.String(), primary_key=True, nullable=False),
        sa.Column('root_session_id', sa.String(), sa.ForeignKey('sessions.id', ondelete='CASCADE'), nullable=False),
        sa.Column('memo_id', sa.String(), sa.ForeignKey('research_memos.memo_id', ondelete='CASCADE'), nullable=False),
        sa.Column('memo_revision', sa.Integer(), nullable=False),
        sa.Column('step_id', sa.String(), nullable=False),
        sa.Column('execution_mode', sa.String(), nullable=False),
        sa.Column('created_at', sa.String(), nullable=False),
        sa.Column('consumed_at', sa.String(), nullable=True),
        sa.Column('consumed_memo_revision', sa.Integer(), nullable=True),
        sa.CheckConstraint('memo_revision >= 1', name='ck_report_execution_receipts_revision'),
        sa.CheckConstraint("step_id ~ '^s[0-9]+$'", name='ck_report_execution_receipts_step_id_format'),
        sa.CheckConstraint("execution_mode IN ('brief', 'full')", name='ck_report_execution_receipts_execution_mode'),
        sa.CheckConstraint('(consumed_at IS NULL AND consumed_memo_revision IS NULL) OR (consumed_at IS NOT NULL AND consumed_memo_revision IS NOT NULL AND consumed_memo_revision = memo_revision + 1)', name='ck_report_execution_receipts_consumed_pair'),
        sa.UniqueConstraint('memo_id', 'memo_revision', 'step_id', name='uq_report_execution_receipts_identity'),
    )
    op.create_table(
        'memo_story_documents',
        sa.Column('root_session_id', sa.String(), sa.ForeignKey('sessions.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('memo_id', sa.String(), sa.ForeignKey('research_memos.memo_id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('source_memo_revision', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('document', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('created_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.Column('updated_at', sa.String(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.CheckConstraint('source_memo_revision >= 1', name='ck_memo_story_documents_source_memo_revision'),
        sa.CheckConstraint("jsonb_typeof(document) = 'object'", name='ck_memo_story_documents_document_object'),
        sa.CheckConstraint("document->>'source_memo_revision' IS NOT NULL AND document->>'source_memo_revision' = CAST(source_memo_revision AS TEXT)", name='ck_memo_story_documents_revision_matches_document'),
    )
    op.create_table(
        'delegation_memo_returns',
        sa.Column('child_session_id', sa.String(), sa.ForeignKey('sessions.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('root_session_id', sa.String(), sa.ForeignKey('sessions.id', ondelete='CASCADE'), nullable=False),
        sa.Column('memo_id', sa.String(), sa.ForeignKey('research_memos.memo_id', ondelete='CASCADE'), nullable=False),
        sa.Column('memo_revision', sa.Integer(), nullable=False),
        sa.Column('step_id', sa.String(), nullable=False),
        sa.Column('dispatch_id', sa.String(), nullable=True),
        sa.Column('experiment', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('result', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('error', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('created_at', sa.String(), nullable=False),
        sa.Column('stranded_at', sa.String(), nullable=True),
        sa.Column('consumed_at_revision', sa.Integer(), nullable=True),
        sa.Column('non_citable_at_revision', sa.Integer(), nullable=True),
        sa.Column('non_citable_cleared_at_revision', sa.Integer(), nullable=True),
        sa.Column('non_citable_refusal', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.CheckConstraint('memo_revision >= 1', name='ck_delegation_memo_returns_revision'),
        sa.CheckConstraint("step_id ~ '^s[0-9]+$'", name='ck_delegation_memo_returns_step_id_format'),
        sa.CheckConstraint('((experiment IS NULL AND result IS NULL) OR (experiment IS NOT NULL AND result IS NOT NULL))', name='ck_delegation_memo_returns_pair_complete'),
        sa.CheckConstraint('experiment IS NOT NULL OR error IS NOT NULL', name='ck_delegation_memo_returns_payload_present'),
        sa.CheckConstraint('consumed_at_revision IS NULL OR consumed_at_revision > memo_revision', name='ck_delegation_memo_returns_consumed_revision'),
        sa.CheckConstraint('((non_citable_at_revision IS NULL AND non_citable_refusal IS NULL) OR (non_citable_at_revision IS NOT NULL AND non_citable_refusal IS NOT NULL))', name='ck_delegation_memo_returns_non_citable_pair'),
        sa.CheckConstraint('non_citable_at_revision IS NULL OR non_citable_at_revision > memo_revision', name='ck_delegation_memo_returns_non_citable_revision'),
        sa.CheckConstraint('non_citable_cleared_at_revision IS NULL OR (non_citable_at_revision IS NOT NULL AND non_citable_cleared_at_revision > non_citable_at_revision)', name='ck_delegation_memo_returns_non_citable_clear_revision'),
        sa.CheckConstraint("non_citable_refusal IS NULL OR jsonb_typeof(non_citable_refusal) = 'object'", name='ck_delegation_memo_returns_non_citable_refusal_object'),
    )
    op.create_table(
        'research_memo_ledger_artifacts',
        sa.Column('id', sa.BigInteger(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column('memo_id', sa.String(), nullable=False),
        sa.Column('entry_id', sa.String(), nullable=False),
        sa.Column('ordinal', sa.Integer(), nullable=False),
        sa.Column('label', sa.String(), nullable=False),
        sa.Column('path', sa.String(), nullable=False),
        sa.Column('recorded_at', sa.String(), nullable=False),
        sa.CheckConstraint('ordinal BETWEEN 1 AND 4', name='ck_research_memo_ledger_artifact_ordinal'),
        sa.CheckConstraint('octet_length(label) BETWEEN 1 AND 200', name='ck_research_memo_ledger_artifact_label_bytes'),
        sa.CheckConstraint('octet_length(path) BETWEEN 1 AND 4096', name='ck_research_memo_ledger_artifact_path_bytes'),
        sa.UniqueConstraint('memo_id', 'entry_id', 'ordinal', name='uq_research_memo_ledger_artifact_entry_ordinal'),
        sa.ForeignKeyConstraint(['memo_id', 'entry_id'], ['research_memo_ledger_entries.memo_id', 'research_memo_ledger_entries.entry_id'], name='fk_research_memo_ledger_artifact_entry', ondelete='CASCADE'),
    )
    op.create_index('ix_research_memo_ledger_artifact_memo_entry', 'research_memo_ledger_artifacts', ['memo_id', 'entry_id'])
    op.create_foreign_key('fk_sessions_context_id', 'sessions', 'session_contexts', ['context_id'], ['id'])
    op.create_foreign_key('fk_session_artifacts_latest_revision', 'session_artifacts', 'session_artifact_revisions', ['session_id', 'artifact_id', 'latest_revision'], ['session_id', 'artifact_id', 'revision'], ondelete='RESTRICT', deferrable=True, initially='DEFERRED')

    # ---- Postgres-only objects not declared on the SA models -------------------------------------
    op.execute(
        sa.text(
            "CREATE SEQUENCE gateway_owner_generation_seq AS BIGINT "
            "MINVALUE 1 MAXVALUE 4294967295 START WITH 1 INCREMENT BY 1 NO CYCLE"
        )
    )

    # Findings full-text search (title, body and the entity_* columns).
    op.execute(
        """
        ALTER TABLE user_findings
          ADD COLUMN search_tsv tsvector
          GENERATED ALWAYS AS (
            to_tsvector('simple',
              coalesce(title, '') || ' ' ||
              coalesce(body, '') || ' ' ||
              coalesce(entity_drug, '') || ' ' ||
              coalesce(entity_gene, '') || ' ' ||
              coalesce(entity_cell_line, '')
            )
          ) STORED
        """
    )
    op.execute("CREATE INDEX idx_user_findings_search_tsv ON user_findings USING GIN (search_tsv)")

    # Project-memory full-text search.
    op.execute(
        """
        ALTER TABLE project_memory
          ADD COLUMN search_tsv tsvector
          GENERATED ALWAYS AS (to_tsvector('simple', coalesce(content, ''))) STORED
        """
    )
    op.execute("CREATE INDEX idx_project_memory_search_tsv ON project_memory USING GIN (search_tsv)")

    # Per-sentence lexical recall source.
    op.execute(
        """
        ALTER TABLE session_context_embeddings
          ADD COLUMN search_tsv tsvector
          GENERATED ALWAYS AS (to_tsvector('simple', coalesce(sentence, ''))) STORED
        """
    )
    op.execute(
        "CREATE INDEX idx_session_context_embeddings_search_tsv ON session_context_embeddings USING GIN (search_tsv)"
    )

    # Semantic recall: pgvector column + denormalized project scope (plain int, no FK — maintained by
    # StateDB when a session moves project; the embedding row cascades away with its context).
    op.execute("ALTER TABLE session_context_embeddings ADD COLUMN embedding_vec vector(1536)")
    op.execute("ALTER TABLE session_context_embeddings ADD COLUMN project_id integer")
    op.execute(
        "CREATE INDEX idx_session_context_embeddings_embedding_vec "
        "ON session_context_embeddings USING hnsw (embedding_vec vector_cosine_ops) "
        "WITH (m = 16, ef_construction = 64)"
    )
    op.execute("CREATE INDEX idx_session_context_embeddings_project_id ON session_context_embeddings (project_id)")

    # Share bundles are already-compressed zip bytes: store out of line without re-compression.
    op.execute("ALTER TABLE session_shares ALTER COLUMN bundle_blob SET STORAGE EXTERNAL")


def downgrade() -> None:
    # Hand-managed columns/indexes go with their tables. The ``vector`` extension is deliberately
    # left installed: it is database-scoped and may be shared with other schemas.
    op.drop_constraint('fk_sessions_context_id', 'sessions', type_='foreignkey')
    op.drop_constraint('fk_session_artifacts_latest_revision', 'session_artifacts', type_='foreignkey')
    op.drop_table('research_memo_ledger_artifacts')
    op.drop_table('delegation_memo_returns')
    op.drop_table('memo_story_documents')
    op.drop_table('report_execution_receipts')
    op.drop_table('research_memo_steps')
    op.drop_table('research_memo_ledger_entries')
    op.drop_table('research_memo_edit_events')
    op.drop_table('research_brief_repair_audit')
    op.drop_table('session_context_embeddings')
    op.drop_table('session_memo_attachments')
    op.drop_table('share_awakenings')
    op.drop_table('session_artifact_revisions')
    op.drop_table('tool_result_nodes')
    op.drop_table('campaign_iterations')
    op.drop_table('research_memos')
    op.drop_table('research_briefs')
    op.drop_table('user_prefs')
    op.drop_table('session_contexts')
    op.drop_table('session_shares')
    op.drop_table('session_artifacts')
    op.drop_table('tool_result_cache')
    op.drop_table('campaigns')
    op.drop_table('project_memory')
    op.drop_table('user_findings')
    op.drop_table('skill_usage')
    op.drop_table('sessions')
    op.drop_table('message_attachments')
    op.drop_table('session_messages')
    op.drop_table('ungoverned_turns')
    op.drop_table('tool_audit')
    op.drop_table('projects')
    op.drop_table('child_finished_events')
    op.drop_table('memo_nudge_state')
    op.drop_table('local_script_runs')
    op.drop_table('reasoning_traces')
    op.drop_table('cost_ledger')
    op.drop_table('messages')
    op.drop_table('users')
    op.execute("DROP SEQUENCE IF EXISTS gateway_owner_generation_seq")

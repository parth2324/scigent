"""SQLAlchemy 2.x declarative models — SOFT-1338.

These models were originally the structural mirror of the raw DDL module
(``schema.py``, now deleted). SOFT-1338 (StateDB cutover) rewrote all
``db.py`` method bodies to use ORM sessions and deleted that DDL module. Alembic is now the authoritative
schema source; the baseline revision ``3f9d2c7a1e60`` (``alembic/versions/*_initial_schema.py``)
was rendered from this ``Base.metadata``.

Metadata deliberately carries no ``schema`` binding — Postgres routes into the
``scigent`` schema via ``search_path`` set by the engine factory
(``scigent.state.engine._set_postgres_search_path``), so the models themselves
stay schema-neutral.

Full-text search: ``search_tsv`` ``tsvector`` GENERATED columns plus their GIN
indexes on ``user_findings``, ``project_memory``, and
``session_context_embeddings`` (the per-sentence lexical /recall source) are
intentionally NOT modeled here — they are DB-generated columns (not ORM-declared),
created via hand-written Alembic ``op.execute()`` in the baseline revision.
"""

from typing import Any

import sqlalchemy as sa
from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    LargeBinary,
    MetaData,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from scigent.state.local_script import MEMORY_BACKEND_CHECK_SQL
from scigent.state.local_script import STATUS_CHECK_SQL as LOCAL_SCRIPT_STATUS_CHECK_SQL

# The ``session_ledger_nodes`` CHECK bodies, DERIVED from the ledger vocabularies (one source).
# ``scigent.state.session_ledger`` imports nothing from ``scigent.state``, so this cannot cycle.
from scigent.state.session_ledger import (
    LEDGER_NODE_KINDS,
    LEDGER_NODE_STATUSES,
    LEDGER_SOURCE_KINDS,
    MAX_LEDGER_DETAIL_CHARS,
    MAX_LEDGER_SOURCE_REF_CHARS,
    MAX_LEDGER_TITLE_CHARS,
)

# Runtime is Postgres-only (SOFT-1847/pg3 retired the sqlite CI job), but the sqlite VARIANT is still
# required: tests/test_state_models.py builds this metadata against `sqlite:///:memory:` to round-trip
# the models, and bare JSONB raises `CompileError: can't render element of type JSONB` there. Same
# pattern as the u1 migration (36e8ea6ae455).
_JSONB = JSONB().with_variant(JSON(), "sqlite")

LEDGER_NODE_ID_CHARS = 10


def _sql_in_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


_LEDGER_KINDS_SQL = _sql_in_list(LEDGER_NODE_KINDS)
_LEDGER_STATUSES_SQL = _sql_in_list(LEDGER_NODE_STATUSES)
_LEDGER_SOURCE_KINDS_SQL = _sql_in_list(LEDGER_SOURCE_KINDS)


class Base(DeclarativeBase):
    """Declarative base with a shared, schema-neutral MetaData.

    Schema binding is intentionally omitted on the metadata object — Postgres
    targets the ``scigent`` schema via ``search_path`` set on every connect in
    ``scigent.state.engine._set_postgres_search_path``. Leaving the schema off the
    models keeps them free of a hard-coded ``scigent.`` prefix.
    """

    metadata = MetaData()


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(unique=True, nullable=False)


class Project(Base):
    """``is_default`` (SOFT-2819) is the ONLY way code may identify a user's protected default
    project — never the string ``'default'``, which is a renamable display name like any other.
    Renaming used to be allowed because both the rename guard and ``delete_project``'s reparent
    lookup/protection check compared against the literal name; renaming it broke every later
    delete for that user (the lookup found nothing) and stripped its own delete protection. The
    partial unique index enforces the invariant the flag exists to carry: at most one flagged row
    per user, so the identity can never itself become ambiguous.

    ``name`` vs ``display_name`` (SOFT-3155 follow-on, migration ``f2b9c4d7a018``): ``name`` is the
    project's IMMUTABLE IDENTITY — the ``~/.scigent/users/<user>/projects/<name>/`` path segment and half the
    ``(user name, project name)`` partition-memo key — minted as a 6-char hex id for new projects
    (sessions use 8, deliberately a different width), reserved-and-never-hashed for ``'default'``,
    and GRANDFATHERED at its existing human value for every project that predates the split.
    ``display_name`` is the editable label; ``rename_project`` writes only it. The effective label
    is ``COALESCE(display_name, name)``, which is also the key of the second unique index:
    ``uq_projects_user_name`` guards identity uniqueness (one directory, one memo key per project),
    ``uq_projects_user_label`` guards the uniqueness the user experiences ("you already have a
    project called that") and is the constraint a 409 ``ProjectNameConflictError`` mirrors.
    """

    __tablename__ = "projects"
    __table_args__ = (
        UniqueConstraint("user_id", "name", name="uq_projects_user_name"),
        Index("uq_projects_one_default_per_user", "user_id", unique=True, postgresql_where=text("is_default")),
        # Declared here (not filtered out of autogen) so compare_metadata stays empty:
        # include_object_filter only hides the hand-managed session_context_embeddings objects,
        # which SQLAlchemy cannot model — this expression index it can.
        Index("uq_projects_user_label", "user_id", text("COALESCE(display_name, name)"), unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    name: Mapped[str] = mapped_column(nullable=False)
    display_name: Mapped[str | None] = mapped_column(nullable=True)
    is_default: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    # The user's manual position among their projects (desktop rail drag-and-drop); lower lists
    # first. NULL = never placed, listed BEFORE every placed project in creation order. Display-only:
    # no reader keys anything on it. Written by ``StateDB.set_project_sort_keys``.
    sort_key: Mapped[float | None] = mapped_column(sa.Float, nullable=True)


class Session_(Base):
    """`sessions` table — trailing underscore avoids shadowing SA's Session class.

    **The ``status`` / ``ended_at`` contract (SOFT-3289).** Settled here, once, because the writers
    are spread across three layers — the delegation layer stamps a child's outcome
    (``scigent/delegation/spawn.py``), the gateway's startup reconcile stamps orphans
    (``StateDB.reconcile_orphaned_delegate_sessions``), and the lifecycle close stamps a sweep
    (``StateDB.end_session``) — and each one used to mean something slightly different by them.

    ``status`` is the session's CURRENT state, never a historical record:

    ``active``
        Live: a process is serving this row, and ``gateway_owner_generation`` names which one. Also
        where a closed session lands again when it is resumed (below) — ``active`` means "is being
        served now", not "has never stopped". It is NOT the only state in which a turn may run: a
        parked or interrupted child is re-driven under its own status (see those entries), which is
        deliberate, because each is the gate its resume path keys on.
    ``ended``
        Closed by a LIFECYCLE sweep with no richer outcome of its own — LRU eviction, ``/exit``, the
        desktop app's process-exit hook, ``ScigentGateway.stop_session`` on a
        non-resident session, and ``CompletionReviewCycle.resolve`` releasing a reviewer wave. This
        is the weakest of the closed states and, deliberately, **not a claim that the session is
        over**: it says a process stopped serving it. A later resume reopens it
        (``StateDB.resume_session``).
    ``completed`` / ``error`` / ``timeout`` / ``stopped``
        A delegated child's own TERMINAL outcome, stamped once at its completion by
        ``StateDB.set_session_outcome`` with the matching ``exit_reason`` + ``iterations_used``, and
        already delivered to its parent. A later close never downgrades or restamps these.
    ``awaiting_background``
        NON-terminal park for local-script background work: the child is waiting for the gateway
        to wake it — and the wake runs a full billable turn while the row still reads parked. The
        gate ``ScigentGateway._maybe_deliver_pending_delegate`` keys on.
    ``awaiting_late_return``
        NON-terminal delivery state: (legacy rows only; spawn no longer enters it) a background child's worker is still alive after
        the delegate join bound. Its execution token, cancel registration, and capacity remain owned
        until that same worker ends. A matching immutable carrier resolves it to
        ``completed/late_completed_after_timeout``; confirmed producer death without a carrier resolves
        it to ``timeout/child_timeout_no_carrier``.
    ``interrupted``
        NON-terminal and RESUMABLE: the child's run raised mid-flight (SOFT-2139), or the gateway
        startup reconcile found it orphaned by a dead owner (SOFT-3006). The gate
        ``resume_delegation`` keys on — it refuses any other status, and deliberately leaves the
        status in place for the whole resumed run, so a child running RIGHT NOW can read
        ``interrupted``. Note the two writers disagree on ``ended_at``: ``_stamp_child_interrupted``
        leaves it NULL, the reconcile stamps it (with ``exit_reason='gateway_process_lost'``).

    ``paused_quota`` / ``paused_memory`` / ``paused_budget``
        NON-terminal PARK (throttling plan B.3; the one writer is ``scigent.runtime.park``): the usage
        governor's hard limit, the RAM governor's sustained red, or a turn that ran out of its
        iteration budget (``paused_budget``; DECISIONS 2026-12-24 "No wrap-up") stopped the session after a
        model-free ledger checkpoint (a ``note`` with ``source_ref='park:<id>'``, carrying
        ``resume_after``). Never woken automatically; only a user action flips it back to ``active``
        (``park.unpark``). ``ended_at`` is left alone.

    ``awaiting_parent_approval`` is read by the delegation layer (``spawn.py``) but has no writer in
    the tree today; it is listed so a future writer knows it is unhandled by both allowlists below.

    ``ended_at`` is **when the session last stopped being served** — not "when something last touched
    the row", which is what it silently degraded into. Two rules keep it that:

    1. A TERMINAL outcome's end time is written ONCE, at completion, and a later close preserves it
       (``end_session``'s ``_PRESERVED_END_TIME_ON_CLOSE`` arm). A teardown that leaves a finished
       delegate ``completed`` must not also claim the delegate finished at teardown; that restamp is
       what flattened two delegates' real completion times (20:35 and 20:55) onto one 20:57:47 batch
       value. The non-terminal park is excluded from that arm on purpose — it is re-entered after a
       wake, so freezing its stamp would understate the child's life instead of recording it.
    2. A resume SUPERSEDES the end rather than amending it: ``resume_session`` clears ``ended_at``
       (and the ``exit_reason`` that described that end), republishes ``gateway_owner_generation``,
       and the next natural close restamps, so the recorded lifetime of a restart-surviving session
       covers its post-restart turns.

    Corollary for readers: on a ``status='active'`` row a non-NULL ``ended_at`` is a contradiction to
    report, not a duration to compute from. The inverse does NOT hold — a NULL ``ended_at`` does not
    prove the session is running, because ``interrupted`` can carry NULL (rule 1 governs the column
    only where a stamp exists to protect).

    Known gap, stated so it is not mistaken for a rule: a lifecycle close DOWNGRADES an
    ``interrupted`` row to ``ended`` and restamps its ``ended_at``, leaving any
    ``gateway_process_lost`` ``exit_reason`` paired with a status that no longer matches it; a later
    resume then clears that ``exit_reason`` outright. After the downgrade ``resume_delegation``
    refuses the child whether or not it was reopened. Carrying an interrupted child's resumability
    (and its forensics) across a close is outside SOFT-3289's scope.
    """

    __tablename__ = "sessions"
    __table_args__ = (
        Index("idx_sessions_parent", "parent_session_id"),
        Index(
            "idx_sessions_active_delegate_gateway_owner",
            "gateway_owner_generation",
            postgresql_where=text(
                "status = 'active' AND spawn_kind = 'delegate' AND gateway_owner_generation IS NOT NULL"
            ),
        ),
        CheckConstraint(
            "host_effort_override IS NULL OR host_effort_override IN ('low', 'medium', 'high', 'xhigh')",
            name="ck_sessions_host_effort_override",
        ),
        CheckConstraint(
            "specialist_effort_override IS NULL OR specialist_effort_override IN ('low', 'medium', 'high', 'xhigh')",
            name="ck_sessions_specialist_effort_override",
        ),
        # Model ids are provider vocabulary (X1): ``model.runtime_controls`` validates them against the
        # active provider at app level. The schema only refuses a blank id (revision c4a9e1f7b2d3).
        CheckConstraint(
            "host_model_override IS NULL OR LENGTH(TRIM(host_model_override)) > 0",
            name="ck_sessions_host_model_override",
        ),
        CheckConstraint(
            "specialist_model_override IS NULL OR LENGTH(TRIM(specialist_model_override)) > 0",
            name="ck_sessions_specialist_model_override",
        ),
        CheckConstraint(
            "worker_effort_pin IS NULL OR worker_effort_pin IN ('low', 'medium', 'high', 'xhigh')",
            name="ck_sessions_worker_effort_pin",
        ),
        CheckConstraint(
            "worker_model_pin IS NULL OR LENGTH(TRIM(worker_model_pin)) > 0",
            name="ck_sessions_worker_model_pin",
        ),
        CheckConstraint(
            "(worker_effort_pin IS NULL) = (worker_model_pin IS NULL)",
            name="ck_sessions_worker_runtime_pin_pair",
        ),
        CheckConstraint(
            "(worker_effort_pin IS NULL AND worker_model_pin IS NULL) OR COALESCE(spawn_kind, '') = 'delegate'",
            name="ck_sessions_worker_runtime_pins_delegate_only",
        ),
        CheckConstraint(
            "fork_mode IS NULL OR (fork_mode IN ('branch', 'delegation', 'context', 'recovery') "
            "AND spawn_kind = 'fork')",
            name="ck_sessions_fork_mode",
        ),
        CheckConstraint(
            "(forked_at_message_uuid IS NULL AND fork_state IS NULL) OR fork_mode IS NOT NULL",
            name="ck_sessions_fork_fields_need_mode",
        ),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), nullable=False)
    parent_session_id: Mapped[str | None] = mapped_column(ForeignKey("sessions.id"), nullable=True)
    spawn_kind: Mapped[str | None] = mapped_column(nullable=True)
    active_agent_id: Mapped[str] = mapped_column(nullable=False, server_default=text("'scigent_host'"))
    started_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    ended_at: Mapped[str | None] = mapped_column(nullable=True)
    status: Mapped[str] = mapped_column(nullable=False, server_default=text("'active'"))
    artifact_dir: Mapped[str | None] = mapped_column(nullable=True)
    # SOFT-2824: the session's DISPLAY NAME (web sidebar / session listings), seeded from the first
    # user message at post time via StateDB.seed_session_title — a later message never renames the
    # session, though an out-of-band upgrade (background semantic title, user rename) legitimately
    # could via a compare-and-swap write; neither exists yet. NULL for legacy rows (and for a session
    # that has yet to receive a user message), which fall back to the teardown-tag display path.
    title: Mapped[str | None] = mapped_column(nullable=True)
    # SOFT-3397: reversible sidebar visibility marker. Independent of lifecycle status/end time;
    # the server default keeps every insert path and rolling-deploy writer on the non-null invariant.
    archived: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, server_default=text("false"))
    worker_sdk_session_id: Mapped[str | None] = mapped_column(nullable=True)
    exit_reason: Mapped[str | None] = mapped_column(nullable=True)
    # SOFT-3152 (durable): when a stop was requested for this session, as a UTC timestamp string.
    # The RAM stop registry (``scigent.delegation.stop_registry``) covers only a child with a LIVE
    # thread — it registers on launch and unregisters in a ``finally`` when the run returns. A
    # delegate parked on ``status='awaiting_background'`` has already returned, so it sits in neither
    # ``_agents`` nor ``_LIVE``, and a stop aimed at it reached nothing at all: the gateway would
    # later wake it on its work's completion and drive a FULL agent turn, spending real money on work
    # the user already cancelled. A RAM-only registry structurally cannot cover a child with no live
    # thread, so the flag has to outlive the process. NULL = no stop ever requested (the overwhelming
    # majority of rows). Written by ``StateDB.mark_session_stop_requested`` (idempotent, first write
    # wins) and CLEARED by ``resume_delegation``, which is a deliberate decision to run the child
    # again and must not inherit a stale refusal.
    stop_requested_at: Mapped[str | None] = mapped_column(nullable=True)
    iterations_used: Mapped[int | None] = mapped_column(nullable=True)
    # SOFT-3006: schema-local process generation stamped in create_session's single INSERT
    # after ScigentGateway has acquired its database-global composite advisory-lock lease. NULL
    # identifies legacy/non-gateway rows whose owner liveness cannot be inferred safely.
    gateway_owner_generation: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_turn_id: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))
    # context_id is managed by the Alembic migrations (authoritative for schema) — declared here for parity.
    context_id: Mapped[int | None] = mapped_column(ForeignKey("session_contexts.id"), nullable=True)
    # Monotonic tie-break for ORDER BY started_at — pinned even when CURRENT_TIMESTAMP resolves
    # to the same microsecond across two INSERTs (rare, but has happened under concurrent
    # session creation). Populated by StateDB at INSERT via time.time_ns(). Replaces the
    # pre-SOFT-1338 rowid tie-break (rowid isn't Postgres-portable).
    # Nullable at the DB level because ADD COLUMN NOT NULL requires a backfill; the app
    # always populates it on new INSERTs and the follow-on migration backfills existing rows,
    # so it's effectively never None in practice.
    sort_ns: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # SOFT-2378 + SOFT-2464 (durable): a delegate child's SPAWN-TIME runtime state, serialized as a
    # JSON object {tool_grant:[names]|null, brief:str, bg_review_enabled:bool,
    # worker_model_override:str|null, child_iteration_cap:int}. Written once at spawn (StateDB
    # .set_delegate_runtime); read by ScigentGateway._make_agent to RESTORE a cold-rehydrated delegate
    # instead of resetting it to host defaults. NULL = legacy/non-delegate row → cold rehydrate stays
    # fail-closed (empty grant via _bounded_delegate_manifest, host field defaults). A stored
    # tool_grant of [] ("resolved to empty") is DISTINCT from NULL ("absent") — the restore path must
    # not conflate them (SOFT-2378).
    delegate_runtime: Mapped[str | None] = mapped_column(nullable=True)
    # SOFT-3401: four nullable, user-selected root controls plus the immutable model/effort
    # copied into a delegated child in the same INSERT that creates it. NULL root values mean
    # "use the frozen process default" and are resolved only by model.runtime_controls.
    host_effort_override: Mapped[str | None] = mapped_column(nullable=True)
    specialist_effort_override: Mapped[str | None] = mapped_column(nullable=True)
    host_model_override: Mapped[str | None] = mapped_column(nullable=True)
    specialist_model_override: Mapped[str | None] = mapped_column(nullable=True)
    worker_effort_pin: Mapped[str | None] = mapped_column(nullable=True)
    worker_model_pin: Mapped[str | None] = mapped_column(nullable=True)
    # Plan §3.0 fork primitive (``scigent.sessions.fork``). Written ONLY by
    # ``StateDB.create_fork_session``, in the INSERT's own transaction. The SOURCE of a fork is not a
    # new column: it is ``parent_session_id`` on a ``spawn_kind='fork'`` row (one home per fact).
    # ``fork_mode`` names the policy the row was minted under (only ``branch`` mints rows today);
    # NULL = a legacy ``/fork`` or a non-fork row. ``forked_at_message_uuid`` is the CLI transcript
    # uuid the fork was cut at (NULL when the cut was scigent-side only). ``fork_state`` is the
    # JSON policy record from ``scigent.sessions.fork.plan_fork_state``: child/background stubs
    # pointing at the source (older rows may also carry memo/brief/ask keys, which readers ignore).
    fork_mode: Mapped[str | None] = mapped_column(nullable=True)
    forked_at_message_uuid: Mapped[str | None] = mapped_column(nullable=True)
    fork_state: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    # The always-present session ledger (``scigent.state.session_ledger``; SESSION_LEDGER.md). Every
    # ledger write bumps this FIRST (``UPDATE ... RETURNING``), which also serializes writers per
    # session. Because it is a column with a server default, EVERY sessions row has a ledger by
    # construction — root, delegate, fork, detach, reviewer, quick — with no creation call to forget.
    # 0 = an empty ledger. ``create_fork_session`` sets it to the number of nodes it copied.
    ledger_revision: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    # The user's manual position WITHIN the session's project bucket (desktop rail drag-and-drop);
    # lower lists first. Keys are only comparable inside one project. NULL = never placed (listed
    # BEFORE every placed session, newest first: ``contracts.sorted_by_sort_key``). Display-only,
    # written by ``StateDB.set_session_sort_keys``; a project change clears it in the same write
    # (``StateDB.move_session_to_project`` / ``delete_project``), and the facade may re-place it.
    sort_key: Mapped[float | None] = mapped_column(sa.Float, nullable=True)
    # Code-dev (revision a3f7c2e9d4b1; owner decisions Q1/Q2). ``active_dir`` is the session's logical
    # working directory (absolute, normalized, symlinks unresolved; ``cd`` moves it); NULL = not a
    # code session. ``write_root`` is where writes are pre-approved: the creation directory by
    # default, changed only by the user, inherited by children and only narrowing. Both are set and
    # validated in ``StateDB.create_session`` (the one child-minting seam) and the two setters. There
    # is deliberately no depth column: ``scigent.delegation.depth`` owns the one depth counter.
    active_dir: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    write_root: Mapped[str | None] = mapped_column(sa.Text, nullable=True)


class SessionLedgerNode(Base):
    """One node of a session's always-present ledger (``scigent.state.session_ledger``).

    A downward graph: ``parent_id`` points at a same-session node through a COMPOSITE foreign key,
    and is written only at INSERT (no reparenting), so the graph is acyclic by construction; depth
    (<= ``MAX_LEDGER_DEPTH``) and the per-session cap are enforced by the store. ``(source_kind,
    source_ref)`` is the idempotency key of automatic and fold writes (partial unique index).
    ``anchor_*`` is the node's source point: the fork cut (``anchor_message_id`` = ``messages.id``,
    no FK) and the jump target. ``id`` is the insertion-order key, exposed as ``seq``.

    Folding (LEDGER_ONLY.md s4.3): a ``kind='group'`` / ``source_kind='fold'`` node summarizes older
    nodes; each member points at it through ``folded_into`` (a second same-session composite FK).
    Folding never deletes or reparents: ``parent_id`` is untouched, the group is only the member's
    DISPLAY parent. ``title_pinned`` marks a group the model retitled, so fold passes leave its title.

    Contract units (ledger v2): a closed unit is a ``kind='unit'`` node its contract points at
    through ``folded_into`` (the same mechanism as a group); verdicts are append-only ``verdict``
    children of a criterion (``source_kind='check'``). Written by ``StateDB.apply_ledger_unit_plan``
    and ``StateDB.add_ledger_verdicts``.
    """

    __tablename__ = "session_ledger_nodes"
    __table_args__ = (
        CheckConstraint(f"kind IN ({_LEDGER_KINDS_SQL})", name="ck_session_ledger_nodes_kind"),
        CheckConstraint(f"status IN ({_LEDGER_STATUSES_SQL})", name="ck_session_ledger_nodes_status"),
        CheckConstraint(f"source_kind IN ({_LEDGER_SOURCE_KINDS_SQL})", name="ck_session_ledger_nodes_source_kind"),
        CheckConstraint(f"length(node_id) = {LEDGER_NODE_ID_CHARS}", name="ck_session_ledger_nodes_node_id"),
        CheckConstraint(f"length(title) BETWEEN 1 AND {MAX_LEDGER_TITLE_CHARS}", name="ck_session_ledger_nodes_title"),
        CheckConstraint(f"length(detail) <= {MAX_LEDGER_DETAIL_CHARS}", name="ck_session_ledger_nodes_detail"),
        CheckConstraint(
            f"source_ref IS NULL OR length(source_ref) BETWEEN 1 AND {MAX_LEDGER_SOURCE_REF_CHARS}",
            name="ck_session_ledger_nodes_source_ref",
        ),
        CheckConstraint(
            "superseded_by IS NULL OR (status = 'superseded' AND superseded_by <> node_id)",
            name="ck_session_ledger_nodes_superseded_by",
        ),
        CheckConstraint("parent_id IS NULL OR parent_id <> node_id", name="ck_session_ledger_nodes_no_self_parent"),
        CheckConstraint("folded_into IS NULL OR folded_into <> node_id", name="ck_session_ledger_nodes_no_self_fold"),
        UniqueConstraint("session_id", "node_id", name="uq_session_ledger_nodes_session_node"),
        ForeignKeyConstraint(
            ["session_id", "parent_id"],
            ["session_ledger_nodes.session_id", "session_ledger_nodes.node_id"],
            name="fk_session_ledger_nodes_parent_same_session",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["session_id", "folded_into"],
            ["session_ledger_nodes.session_id", "session_ledger_nodes.node_id"],
            name="fk_session_ledger_nodes_folded_into_same_session",
            ondelete="CASCADE",
        ),
        Index("ix_session_ledger_nodes_session_id_id", "session_id", "id"),
        Index("ix_session_ledger_nodes_session_parent", "session_id", "parent_id"),
        Index("ix_session_ledger_nodes_session_folded", "session_id", "folded_into"),
        Index(
            "uq_session_ledger_nodes_source",
            "session_id",
            "source_kind",
            "source_ref",
            unique=True,
            postgresql_where=text("source_ref IS NOT NULL"),
            sqlite_where=text("source_ref IS NOT NULL"),
        ),
    )

    # BIGSERIAL on Postgres; INTEGER on sqlite so the round-trip tests get rowid autoincrement.
    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True, autoincrement=True
    )
    session_id: Mapped[str] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False)
    node_id: Mapped[str] = mapped_column(nullable=False)
    parent_id: Mapped[str | None] = mapped_column(nullable=True)
    kind: Mapped[str] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(nullable=False, server_default=text("'active'"))
    superseded_by: Mapped[str | None] = mapped_column(nullable=True)
    title: Mapped[str] = mapped_column(nullable=False)
    detail: Mapped[str] = mapped_column(sa.Text, nullable=False, server_default=text("''"))
    source_kind: Mapped[str] = mapped_column(nullable=False)
    source_ref: Mapped[str | None] = mapped_column(nullable=True)
    anchor_turn_id: Mapped[int | None] = mapped_column(nullable=True)
    anchor_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    anchor_message_uuid: Mapped[str | None] = mapped_column(nullable=True)
    created_at: Mapped[Any] = mapped_column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    updated_at: Mapped[Any] = mapped_column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    folded_into: Mapped[str | None] = mapped_column(nullable=True)
    title_pinned: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, server_default=text("false"))


class SessionContext(Base):
    __tablename__ = "session_contexts"
    __table_args__ = (Index("idx_session_contexts_session", "session_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("sessions.id"), nullable=False)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("session_contexts.id"), nullable=True)
    content: Mapped[str] = mapped_column(nullable=False)
    tags: Mapped[str | None] = mapped_column(nullable=True)
    is_raw: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))
    created_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))


class SessionContextEmbedding(Base):
    """Per-sentence embedding rows (emb1, SOFT-1729).

    ``schema.py`` declares no PK — SA requires one for ORM mapping, so we add a
    synthetic autoincrement ``id``. This does not change semantic behavior: dedup
    is at the (context_id, sentence, model) level via ON DELETE CASCADE.
    """

    __tablename__ = "session_context_embeddings"
    __table_args__ = (Index("idx_session_context_embeddings_context", "context_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    context_id: Mapped[int] = mapped_column(ForeignKey("session_contexts.id", ondelete="CASCADE"), nullable=False)
    sentence: Mapped[str] = mapped_column(nullable=False)
    model: Mapped[str | None] = mapped_column(nullable=True)
    dims: Mapped[int | None] = mapped_column(nullable=True)
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    # Embed-attempt sentinel (SOFT-1833 #3): "ok" (embedding stored), "disabled" (no key —
    # never backfill), "failed" (embed raised — the backfill job re-embeds these). NULL on
    # legacy pre-migration rows, which the conservative backfill query deliberately skips.
    embed_status: Mapped[str | None] = mapped_column(nullable=True)
    created_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))


class Message(Base):
    """Messages table — transcript rows (Task 7 full model)."""

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    turn_id: Mapped[int] = mapped_column(nullable=False)
    role: Mapped[str] = mapped_column(nullable=False)
    content: Mapped[str] = mapped_column(nullable=False)
    thinking: Mapped[str | None] = mapped_column(nullable=True)
    # SOFT-3071: how long ``thinking`` took, in SECONDS — the wall-clock span from the row's first
    # extended-thinking chunk to its last, measured by the kernel (``ScigentAgent._call_llm``) over the
    # same window the live reasoning rail times. Persisted because the number used to exist ONLY as a
    # browser wall clock over the streaming section: a reloaded page never streamed, so a 79-second
    # thought rehydrated as the frontend's hardcoded "Thought for a few seconds".
    #
    # Seconds as ``Float`` (double precision), not integer milliseconds: seconds is already the unit
    # at every other boundary — ``time.monotonic()`` at the write site, ``performance.now() / 1000``
    # on the live rail, ``duration.toFixed(1)`` at the pixel — so nothing between the kernel and the
    # label converts, and no boundary can scale by 1000 twice or not at all.
    #
    # NULL is a first-class value and is never backfilled: every row written before this column, and
    # every turn that ran with no live thinking consumer (headless, delegated), genuinely has no
    # measurement. The renderer prints a plain "Thought" for those rather than inventing a number.
    thinking_duration_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    tool_calls: Mapped[str | None] = mapped_column(nullable=True)
    # SOFT-2270: for a user row whose content leads with a kernel-injected prefix (## Intent… /
    # ## Loaded skill: {name}\n\n{body}), the char index where the user's actual text begins
    # (`len(turn_prefix) + 2`). NULL for every other row. The stored content keeps the full prefix
    # (the model needs those bytes); the transcript projection slices at this offset for the bubble.
    content_offset: Mapped[int | None] = mapped_column(nullable=True)
    # SOFT-3410: the exact text accepted at the human send edge, before intent/skill prefixes.
    # Nullable for historical and machine-authored user rows; this is admission metadata and is
    # deliberately excluded from model/provider projections.
    ingress_text: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    created_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))


class SessionMessage(Base):
    """message_id ↔ session_id join. Synthetic PK for ORM parity — schema.py
    declares UNIQUE(message_id, session_id) but no PK; add a surrogate ``id``.
    """

    __tablename__ = "session_messages"
    __table_args__ = (
        UniqueConstraint("message_id", "session_id", name="uq_session_messages_message_session"),
        Index("idx_session_messages_session", "session_id", "message_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id"), nullable=False)
    # session_id intentionally has NO FK — per schema.py comment: "associations may
    # outlive / precede a strict sessions row."
    session_id: Mapped[str] = mapped_column(nullable=False)


class MessageAttachment(Base):
    """SOFT-2140 A2 — the structured content blocks (``input_file``/``input_image``) an
    uploaded attachment adds to a user turn, keyed on the SAME persisted ``messages.id``
    the web adapter already resolves for the live bubble/reload dedupe (SOFT-1776/1865) —
    never ``turn_id`` (a chain-resume crash-recovery gap can
    leave two ``role='user'`` rows sharing one ``turn_id``; keying there would silently
    attach a file to the wrong bubble).

    A separate table, not a new ``messages`` column, on purpose: the row is written by the
    WEB platform (a follow-up call once the turn's user row is durable), never by
    ``StateDB.append_messages`` (the kernel's own write path) — mirrors the read-only,
    web-projection role ``content_offset`` (SOFT-2270) plays alongside a kernel-written
    column, without the ownership ambiguity of two writers touching one table.


    READ-ONLY since 2026-12-22: its only writer (the web upload path) was removed with the browser
    UI, so no new rows are written; legacy rows still render through ``SessionHost``. Its removal
    is tied to the "real file attachments in Qt" follow-up (docs/WEB_REMOVAL.md s8).
    """

    __tablename__ = "message_attachments"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id"), nullable=False, unique=True)
    # JSON-serialized list of content blocks (mirrors the existing `tool_calls` column's
    # JSON-as-text convention on `messages`, not a native JSONB column).
    content_blocks: Mapped[str] = mapped_column(nullable=False)


class CostLedger(Base):
    """Cost accounting per turn — tracks tokens, provider, and USD cost."""

    __tablename__ = "cost_ledger"
    __table_args__ = (Index("idx_cost_session", "session_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(nullable=False)
    turn_id: Mapped[int | None] = mapped_column(nullable=True)
    provider: Mapped[str] = mapped_column(nullable=False)
    role: Mapped[str] = mapped_column(nullable=False)
    model: Mapped[str] = mapped_column(nullable=False)
    input_tokens: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))
    output_tokens: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))
    cache_read_tokens: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))
    cache_create_tokens: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))
    usd: Mapped[float] = mapped_column(nullable=False, server_default=text("0"))
    created_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))


class ToolAudit(Base):
    """Tool invocation audit — records all tool calls with timing and outcome."""

    __tablename__ = "tool_audit"
    __table_args__ = (Index("idx_tool_audit_session", "session_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(nullable=False)
    turn_id: Mapped[int | None] = mapped_column(nullable=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    tool_name: Mapped[str] = mapped_column(nullable=False)
    args: Mapped[str | None] = mapped_column(nullable=True)
    result_summary: Mapped[str | None] = mapped_column(nullable=True)
    success: Mapped[int] = mapped_column(nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(nullable=True)
    error: Mapped[str | None] = mapped_column(nullable=True)
    created_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    # SOFT-2123/livetest pre-flight: terminal dispatch/effect outcome (``agent.py``'s
    # ``effective_ok``). NULL on every row written before this column existed, or on a pre-execution
    # allow-gate row that has not computed a terminal outcome — never back-filled with a guess.
    # ``effective_ok = False`` is a trustworthy boundary finding (the call/future raised, its payload
    # genuinely reported failure, OR no usable result crossed the host dispatch boundary, including a
    # ToolGate/resource denial); ``effective_ok = True`` is NOT
    # a correctness verdict — it only means the ``{ok}`` contract read true (ANY payload without an
    # ``ok`` key — a bare string, ``None``, or a dict lacking ``ok`` — reads opaque-True here too), and
    # a semantically wrong ``ok: true`` is this campaign's entire reason for existing. A ``True`` row
    # still needs a shape check and human/model adjudication before it counts as "the tool actually
    # worked."
    #
    # EXECUTION-SEAM-CONDITIONAL, and this half is load-bearing: a call the kernel executes itself
    # (``_invoke_tool`` -> ``agent.py``'s ``_finish_tool_call``, e.g. execute-on-behalf) populates this
    # column, while dispatch-abandonment/error markers populate it with False because no usable result
    # crossed the host dispatch boundary. A ToolGate denial terminates its existing gate row with
    # False, as does ``resource:deny``; no execution or ``tool_exec`` is fabricated. When the provider
    # owns the tool loop, however, an ALLOWED call still has only the pre-execution gate callback row
    # (``_audit_worker_call``), because the provider executes it beyond the kernel's
    # ``_finish_tool_call`` seam. That allowed/executed row remains NULL until SOFT-2458 adds a
    # post-execution update. Thus NULL means only "no computed terminal dispatch/effect outcome" — it
    # is not proof that no execution occurred. Any consumer that needs execution-only rates must use
    # execution evidence such as ``tool_exec`` and assert
    # ``count(*) FILTER (WHERE effective_ok IS NOT NULL) > 0`` for the run DB.
    effective_ok: Mapped[int | None] = mapped_column(nullable=True)


class SkillUsage(Base):
    __tablename__ = "skill_usage"
    __table_args__ = (Index("idx_skill_usage_curator", "user_id", "project_id", "created_by", "state"),)

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    root: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(primary_key=True)
    created_by: Mapped[str | None] = mapped_column(nullable=True)
    created_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    last_used_at: Mapped[str | None] = mapped_column(nullable=True)
    last_viewed_at: Mapped[str | None] = mapped_column(nullable=True)
    last_patched_at: Mapped[str | None] = mapped_column(nullable=True)
    use_count: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))
    view_count: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))
    patch_count: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))
    load_count: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))
    failure_count: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))
    state: Mapped[str] = mapped_column(nullable=False, server_default=text("'active'"))
    pinned: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))
    archived_at: Mapped[str | None] = mapped_column(nullable=True)


class ReasoningTrace(Base):
    __tablename__ = "reasoning_traces"
    __table_args__ = (Index("idx_traces_session_turn", "session_id", "turn_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(nullable=False)
    turn_id: Mapped[int] = mapped_column(nullable=False)
    capture_type: Mapped[str] = mapped_column(nullable=False)
    content: Mapped[str] = mapped_column(nullable=False)
    meta: Mapped[str | None] = mapped_column(nullable=True)
    created_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))


class UserFindings(Base):
    __tablename__ = "user_findings"
    __table_args__ = (
        # UNIQUE(project_id, content_hash) — the dedup key. Was a plain Index in the
        # A2-restore revision; promoted to UNIQUE (B5) so the promote_user_findings
        # `INSERT ON CONFLICT DO NOTHING RETURNING id` path can rely on the DB to catch
        # a duplicate creator (Postgres has no BEGIN IMMEDIATE, so app-level dedup-check
        # + INSERT is a lost-race on PG). content_hash is blake2b-16 over the finding's
        # normalized title + entities; collision at this table's scale is astronomical.
        Index("idx_user_findings_dedup", "project_id", "content_hash", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), nullable=False)
    title: Mapped[str] = mapped_column(nullable=False)
    body: Mapped[str] = mapped_column(nullable=False)
    confidence: Mapped[float | None] = mapped_column(nullable=True)
    entity_drug: Mapped[str | None] = mapped_column(nullable=True)
    entity_gene: Mapped[str | None] = mapped_column(nullable=True)
    entity_cell_line: Mapped[str | None] = mapped_column(nullable=True)
    source: Mapped[str] = mapped_column(nullable=False, server_default=text("'transcript'"))
    source_ref: Mapped[str | None] = mapped_column(nullable=True)
    content_hash: Mapped[str] = mapped_column(nullable=False, server_default=text("''"))
    created_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))


class ProjectMemory(Base):
    __tablename__ = "project_memory"
    __table_args__ = (
        # 'global' is a RESERVED-but-dormant value: the app layer neither writes it
        # (scigent.state.db._FACT_SCOPES) nor serves it (_visibility_clause), so it's
        # unreachable in practice. It stays in the CHECK so re-enabling cross-user
        # memory when multi-user partitions land (SOFT-1327) is a pure app-code change
        # with no schema migration to round-trip.
        CheckConstraint("scope IN ('project', 'user', 'global')", name="ck_project_memory_scope"),
        Index("idx_project_memory_partition", "user_id", "project_id", "scope"),
        # UNIQUE(user_id, project_id, content_hash) — the dedup key. Was a plain Index;
        # promoted to UNIQUE (B5) so get_or_create_project_memory's ON CONFLICT DO NOTHING
        # RETURNING path can rely on the DB. content_hash is blake2b-16 of the normalized
        # content — collision at this table's scale is astronomical.
        Index("idx_project_memory_dedup", "user_id", "project_id", "content_hash", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), nullable=False)
    scope: Mapped[str] = mapped_column(nullable=False, server_default=text("'project'"))
    content: Mapped[str] = mapped_column(nullable=False)
    content_hash: Mapped[str] = mapped_column(nullable=False, server_default=text("''"))
    category: Mapped[str] = mapped_column(nullable=False, server_default=text("'general'"))
    created_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    updated_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    # PROVENANCE, not ownership — deliberately NO ForeignKey (SOFT-3155, migration c3b8f5a71d94,
    # which drops the constraint this column carried since 6eb3ba58d9d2). The fact belongs to the
    # PROJECT; session_id only records which session happened to produce it, for cataloguing. An FK
    # would assert that the two share a lifecycle — that the row is illegal once its session is
    # gone — which is the coupling the corrected model denies: the project's knowledge outlives the
    # occasion on which it was learned, so the note is allowed to dangle. `UserFindings.session_id`
    # has always had this shape. NULLABLE because only the checkpoint writer stamps it; the
    # memory-tool door (get_or_create_project_memory / add_project_memory) has no session to name.
    session_id: Mapped[str | None] = mapped_column(nullable=True)
    # STANDING (migration e5c1a9d3f7b2): what the L5 prompt layer selects by. ``pinned`` is set only
    # through the memory API (``StateDB.set_project_memory_pinned``); ``reinforcement_count`` counts
    # how often the memory API superseded or re-confirmed the fact (an add whose content matches it).
    pinned: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, server_default=text("false"))
    reinforcement_count: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))


class Campaign(Base):
    __tablename__ = "campaigns"

    id: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), nullable=False)
    hypothesis: Mapped[str] = mapped_column(nullable=False)
    max_iterations: Mapped[int] = mapped_column(nullable=False, server_default=text("5"))
    status: Mapped[str] = mapped_column(nullable=False, server_default=text("'pending'"))
    started_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    completed_at: Mapped[str | None] = mapped_column(nullable=True)
    config: Mapped[str | None] = mapped_column(nullable=True)
    result_summary: Mapped[str | None] = mapped_column(nullable=True)


class CampaignIteration(Base):
    __tablename__ = "campaign_iterations"
    __table_args__ = (Index("idx_camp_iter_campaign", "campaign_id", "iteration"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    campaign_id: Mapped[str] = mapped_column(ForeignKey("campaigns.id"), nullable=False)
    iteration: Mapped[int] = mapped_column(nullable=False)
    brief: Mapped[str] = mapped_column(nullable=False)
    child_session_id: Mapped[str | None] = mapped_column(nullable=True)
    status: Mapped[str] = mapped_column(nullable=False, server_default=text("'pending'"))
    cost_usd: Mapped[float | None] = mapped_column(nullable=True)
    summary: Mapped[str | None] = mapped_column(nullable=True)
    created_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    completed_at: Mapped[str | None] = mapped_column(nullable=True)


class LocalScriptRun(Base):
    """Durable authority for one driver-local authored-script lifecycle."""

    __tablename__ = "local_script_runs"
    __table_args__ = (
        Index("idx_local_script_runs_session", "session_id", "submitted_at"),
        Index("idx_local_script_runs_delivery", "history_injected_at", "submitted_at"),
        CheckConstraint(LOCAL_SCRIPT_STATUS_CHECK_SQL, name="ck_local_script_runs_status"),
        CheckConstraint(MEMORY_BACKEND_CHECK_SQL, name="ck_local_script_runs_memory_backend"),
        CheckConstraint(
            "effective_timeout_s >= 1 AND effective_max_rss_mb >= 1",
            name="ck_local_script_runs_positive_limits",
        ),
    )

    run_id: Mapped[str] = mapped_column(primary_key=True)
    session_id: Mapped[str] = mapped_column(nullable=False)
    source_display_path: Mapped[str] = mapped_column(nullable=False)
    pid: Mapped[int | None] = mapped_column(nullable=True)
    pgid: Mapped[int | None] = mapped_column(nullable=True)
    boot_id: Mapped[str | None] = mapped_column(nullable=True)
    leader_start_ticks: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cgroup_path: Mapped[str | None] = mapped_column(nullable=True)
    effective_timeout_s: Mapped[int] = mapped_column(nullable=False)
    effective_max_rss_mb: Mapped[int] = mapped_column(nullable=False)
    memory_backend: Mapped[str] = mapped_column(nullable=False)
    run_dir: Mapped[str] = mapped_column(nullable=False)
    output_dir: Mapped[str] = mapped_column(nullable=False)
    stdout_path: Mapped[str] = mapped_column(nullable=False)
    stderr_path: Mapped[str] = mapped_column(nullable=False)
    staged_source_path: Mapped[str] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(nullable=False, server_default=text("'launching'"))
    submitted_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    started_at: Mapped[str | None] = mapped_column(nullable=True)
    stop_requested_at: Mapped[str | None] = mapped_column(nullable=True)
    terminated_at: Mapped[str | None] = mapped_column(nullable=True)
    exit_code: Mapped[int | None] = mapped_column(nullable=True)
    terminating_signal: Mapped[int | None] = mapped_column(nullable=True)
    error: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    stdout_tail: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    stderr_tail: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    artifact_manifest: Mapped[str | None] = mapped_column(sa.Text(), nullable=True)
    history_injected_at: Mapped[str | None] = mapped_column(nullable=True)
    sort_ns: Mapped[int] = mapped_column(BigInteger, nullable=False)


class ToolResultCache(Base):
    """Metadata for a cached tool-result call (SOFT-1718, epic k).

    No ``root`` column (dropped, SOFT-1720): the ROOT node reuses the cache ``key`` itself, so the
    top node is simply ``tool_result_nodes WHERE key = <cache_key>``. The FK is now one-way
    (``tool_result_nodes.cache_key`` -> ``tool_result_cache.key``), so a call plus its stub tree
    still write atomically in one transaction (parent row first, then the nodes).
    """

    __tablename__ = "tool_result_cache"
    __table_args__ = (Index("idx_tool_result_cache_partition", "user_id", "project_id"),)

    key: Mapped[str] = mapped_column(primary_key=True)
    tool_name: Mapped[str] = mapped_column(nullable=False)
    params: Mapped[str] = mapped_column(nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), nullable=False)
    last_accessed: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    # Byte length of the whole raw tool result at put (SOFT-1722 F5). Drives the ``tokens_saved`` telemetry
    # (``(raw_len - len(served)) // 4``); persisted so a cross-session (warmed) HIT reports a correct
    # non-zero saving instead of 0. Immutable per content-addressed ``key`` (INSERT-only, never DO UPDATE).
    # Nullable — legacy rows read as NULL → treated as 0 downstream (no backfill).
    raw_len: Mapped[int | None] = mapped_column(nullable=True, default=None)
    # SOFT-2368: the canonical ToolAuthority token this row was PRODUCED under — role, entitlements,
    # persona id and a digest of the persona manifest's authorization-bearing fields. Restored by
    # ``warm`` so ``ProjectToolCache.get``'s confirm can be unconditional: an entry that cannot prove
    # which authority produced it is a MISS. Without it, a rehydrated row's only evidence was its
    # truncated key, which is a probability rather than an invariant. INSERT-only and immutable per
    # content-addressed ``key`` (same contract as ``raw_len``); nullable so a pre-migration row reads as
    # NULL and therefore fails closed — the SOFT-2368 purge removes those rows anyway.
    authority: Mapped[str | None] = mapped_column(nullable=True, default=None)
    # Knee-scaled base selected from the whole result at put. Resume/advance must use the same base to
    # reproduce the original depth schedule byte-for-byte. Nullable only for migration compatibility;
    # the migration purges this derived cache before new rows are written.
    effective_base_budget: Mapped[int | None] = mapped_column(nullable=True, default=None)


class ToolResultNode(Base):
    """One node in a cached tool-result stub tree (SOFT-1718). ``cache_key`` FK cascades on
    DELETE so evicting a call frees its whole subtree in one shot. ``children`` is a JSON
    array of the node's immediate child keys in stable order — edges live in a dedicated
    column rather than being embedded in ``value`` (post-review refinement of the k1 shape)."""

    __tablename__ = "tool_result_nodes"
    __table_args__ = (Index("idx_tool_result_nodes_cache", "cache_key"),)

    key: Mapped[str] = mapped_column(primary_key=True)
    cache_key: Mapped[str] = mapped_column(ForeignKey("tool_result_cache.key", ondelete="CASCADE"), nullable=False)
    value: Mapped[str] = mapped_column(nullable=False)
    children: Mapped[str] = mapped_column(nullable=False, server_default=text("'[]'"))


class UserPref(Base):
    """One durable user preference / fact row (SOFT-2053, USER_MD_SPEC §2).

    Rows-canon: the DB is canon and the L4 prefs block is RENDERED from these rows, never the
    other way; nothing is persisted to disk. Each row is one atomic fact about the user. Retraction is a soft state change
    (``status='retracted'``), and a supersede chain (``supersedes`` self-FK) links a
    replacement row back to the one it replaces so the reconcile pass can walk provenance.
    There is deliberately NO ``category`` / ``scope`` / ``retired_at`` column — category is
    the only taxonomy and status is the only lifecycle flag.

    SOFT-2088 (u2) dropped ``trust`` and ``evidence`` (and the migration-only ``embedding_vec``):
    reconcile is now LLM-judged-at-write and deterministically applied by row-id handle, so there is
    no trust score, no evidence tier, and no cosine dedup. Exact-duplicate suppression is APP-SIDE
    (no DB unique): the reconcile ``add`` path uses ``content_hash`` (blake2b-16 of the normalized
    content) as an initial filter, then compares the actual ``content`` to confirm before inserting
    (see ``db._insert_user_pref_in_conn``).
    """

    __tablename__ = "user_prefs"
    __table_args__ = (
        CheckConstraint(
            "category IN ('identity', 'preference', 'constraint', 'glossary')",
            name="ck_user_prefs_category",
        ),
        CheckConstraint("status IN ('active', 'retracted')", name="ck_user_prefs_status"),
        Index("idx_user_prefs_user", "user_id"),
        # No DB unique on content_hash — exact-dup suppression is APP-SIDE (the reconcile ``add`` path
        # SELECTs an active row with the same content_hash AND content before inserting; hash is the
        # initial filter, content confirms — guards a hash collision). See db._insert_user_pref_in_conn.
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    category: Mapped[str] = mapped_column(nullable=False)
    content: Mapped[str] = mapped_column(nullable=False)
    # blake2b-16 of the normalized content; the fast initial filter for the app-side dedup (no DB unique).
    content_hash: Mapped[str] = mapped_column(nullable=False, server_default=text("''"))
    confirm_count: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))
    last_confirmed: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    status: Mapped[str] = mapped_column(nullable=False, server_default=text("'active'"))
    # Self-ref supersede chain: this row replaces the row it points at.
    supersedes: Mapped[int | None] = mapped_column(ForeignKey("user_prefs.id"), nullable=True)
    # Audit-only provenance (sessions.id is a STRING PK; projects.id is int).
    source_session_id: Mapped[str | None] = mapped_column(ForeignKey("sessions.id"), nullable=True)
    source_project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    created_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    updated_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))


class ChildFinishedEventRow(Base):
    """Durable outbox row for ONE finished background delegation (SOFT-2536).

    ``ScigentGateway`` used to
    hold finished-child events in an in-memory queue ONLY, so a gateway death between
    ``CHILD_FINISHED.publish`` and the parent's drain LOST the event outright — the child's
    work was done, paid for, and never delivered. This table makes the event durable:

    * ``drained_at`` (the analogue of ``local_script_runs.history_injected_at``) is the
      single eligibility predicate (``drained_at IS NULL`` = still owed to the parent) and the
      single CAS target (``StateDB.stamp_child_drained``). Only the drainer writes it.
    * the writer inserts BEFORE the in-memory enqueue, so the RAM queue is a latency
      optimisation over a durable record rather than the record itself; a cold parent
      lazily rehydrates via ``StateDB.list_undrained_child_events``.

    Accepted duplicate direction: a crash between delivery and stamp
    re-delivers (duplicate narration) rather than dropping. Loss is the failure this table
    removes; duplication is the price.

    ``event_json`` is the FULL serialised :class:`scigent.delegation.child_events.ChildFinishedEvent`
    as text-encoded JSON — the portable house treatment (``Campaign.config``, ``sessions.delegate_runtime``), not JSONB.
    The denormalised ``parent_session_id`` / ``child_session_id`` / ``background_task_id``
    columns exist so the drain queries and dedup never have to parse the blob.

    KNOWN, ACCEPTED RETENTION GAP: rows are reaped only by ``StateDB.prune_drained_child_events``,
    which deletes ``drained_at IS NOT NULL`` rows only, and there is deliberately no FK to
    ``sessions`` — so an UNDRAINED row for a parent that is never turned again lives forever. Per-row
    SIZE is bounded (the writer stores a TRUNCATED ``result_text``, not the child's whole output;
    the fold itself uses a ≤160-char gist), but the row COUNT is unbounded. The missing FK costs
    nothing today: there is no ``DELETE FROM sessions`` anywhere in ``scigent/state/db.py``, so no
    session row is ever deleted and no orphan can arise. The exposure is FUTURE — add a session
    purge and orphaned undrained rows accumulate invisibly with no reaper. The design considered
    only ``ON DELETE CASCADE`` vs. no FK; the option not taken is ``ON DELETE SET NULL`` /
    ``RESTRICT``, which preserves referential integrity without destroying undelivered work.
    Age-purging UNDRAINED rows remains forbidden: it reintroduces the loss this table removes.
    """

    __tablename__ = "child_finished_events"
    __table_args__ = (
        # Three access paths exist, and only the first is hot: (1) the drain's lazy rehydrate,
        # (parent_session_id, drained_at IS NULL) ordered by published_at — this index; (2) undrained_child_event_ids' compose-time
        # WHERE id IN (...), served by the PK; (3) prune_drained_child_events' WHERE drained_at IS
        # NOT NULL AND a server-side age cutoff, an unindexed seq scan. A single-column index is
        # still the right call, and the seq scan is cheap at this table's scale (measured 2.7 ms at 6005 rows) even though it runs
        # HOURLY, not daily — it rides the gateway's `_sweep_loop`, whose interval is
        # `tool_cache_sweep_interval_s` (default 3600s; 0 disables the loop and the prune with it).
        # Rows-per-parent is NOT one-per-parent: `max_background_delegates` bounds CONCURRENCY, not
        # lifetime count, and this index is NON-partial so it covers drained rows too — so a parent
        # keys every background child the session ever ran, minus whatever the prune has caught.
        # Still small in practice, hence the trivial residual filter+sort.
        Index("idx_child_finished_parent", "parent_session_id"),
        # Exactly-once guard (plan §3.3.1 / task 4.7): the fan-out bridge writes its outbox row in
        # the terminal CAS's transaction with ``terminal_key = child_session_id``. NULL for every
        # other writer, and NULLs never collide under a unique index.
        Index("uq_child_finished_terminal_key", "terminal_key", unique=True),
    )

    # uuid4 hex, generated by the writer (record_child_finished_event) and returned to it —
    # the event carries no natural key (background_task_id is not unique across restarts).
    id: Mapped[str] = mapped_column(primary_key=True)
    parent_session_id: Mapped[str] = mapped_column(nullable=False)
    child_session_id: Mapped[str | None] = mapped_column(nullable=True)
    background_task_id: Mapped[str] = mapped_column(nullable=False)
    event_json: Mapped[str] = mapped_column(nullable=False)
    published_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    # The CAS column. NULL = not yet folded into the parent's transcript.
    drained_at: Mapped[str | None] = mapped_column(nullable=True)
    # Set only by ``StateDB.finalize_deferred_delegate_outcome(outbox=...)`` (= the child session id).
    terminal_key: Mapped[str | None] = mapped_column(nullable=True)


class WorkerProcessRow(Base):
    """One persistent Claude Code CLI process scigent spawned (wave 2, plan §3.1 / WAVE2 §3.3).

    ``kind='host'`` is a persistent host ``LiveSession`` (``SCIGENT_PERSISTENT_SESSIONS``);
    ``kind='fanout'`` is a fan-out process B (``SCIGENT_FANOUT_MODE``). Written only when one of those
    flags is on. ``owner_generation`` names the scigent server process that spawned it, so a restarted
    server's boot reconcile (``live_worker_processes(exclude_generation=<mine>)``) finds every process
    a dead generation left behind and kills it after a ``create_time`` check (a recycled PID never
    matches the recorded ``create_time``). ``state`` is ``live`` until teardown / recycle / crash.
    No FK to ``sessions``: ``session_id`` of a fan-out row is its host, and a row must outlive nothing.
    """

    __tablename__ = "worker_processes"
    __table_args__ = (Index("idx_worker_processes_state_generation", "state", "owner_generation"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(nullable=False)
    session_id: Mapped[str] = mapped_column(nullable=False)
    sdk_session_id: Mapped[str | None] = mapped_column(nullable=True)
    pid: Mapped[int] = mapped_column(BigInteger, nullable=False)
    create_time: Mapped[float] = mapped_column(Float, nullable=False)
    owner_generation: Mapped[str] = mapped_column(nullable=False)
    state: Mapped[str] = mapped_column(nullable=False, server_default=text("'live'"))
    started_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    updated_at: Mapped[str] = mapped_column(nullable=False, server_default=text("CURRENT_TIMESTAMP"))


__all__ = [
    "Base",
    "Campaign",
    "CampaignIteration",
    "ChildFinishedEventRow",
    "CostLedger",
    "LocalScriptRun",
    "Message",
    "Project",
    "UserFindings",
    "ReasoningTrace",
    "Session_",
    "SessionContext",
    "SessionContextEmbedding",
    "SessionLedgerNode",
    "ProjectMemory",
    "SessionMessage",
    "SkillUsage",
    "ToolAudit",
    "ToolResultCache",
    "ToolResultNode",
    "User",
    "UserPref",
    "WorkerProcessRow",
]

"""StateDB — Postgres-backed transactional API.

All access goes through the SA ``_session()`` context manager. See
``scigent.state.engine`` for the Postgres engine + ``scigent`` schema wiring.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import logging
import os
import re
import threading
import time
import uuid
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

import numpy as np
import sqlalchemy as sa
from alembic.config import Config as AlembicConfig
from pydantic import ValidationError
from sqlalchemy import bindparam, text
from sqlalchemy import exc as sa_exc
from sqlalchemy.engine import Connection as SAConnection
from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from scigent.model.router import ModelRouter
    from scigent.model.runtime_controls import RuntimeControlsInitial, RuntimeControlsUpdate

from scigent.config import ScigentConfig
from scigent.share.contract import ShareMember, SnapshotPin
from scigent.state.backup import upgrade_to_head
from scigent.state.engine import make_engine
from scigent.state.local_script import NONTERMINAL_STATUSES as LOCAL_SCRIPT_NONTERMINAL_STATUSES
from scigent.state.local_script import TERMINAL_STATUSES as LOCAL_SCRIPT_TERMINAL_STATUSES
from scigent.state.models import ProjectMemory, Session_, SessionLedgerNode, UserFindings
from scigent.state.pref_ops import AddOp, ConfirmOp, PrefOp, RetractOp
from scigent.state.schema_contract import assert_schema_contract
from scigent.state.schema_lease import acquire_livetest_occupancy
from scigent.state.session_ledger import (
    COLLAPSED_LEDGER_KINDS,
    MAX_LEDGER_DEPTH,
    MAX_LEDGER_DETAIL_CHARS,
    MAX_LEDGER_NODES_PER_SESSION,
    MAX_LEDGER_TITLE_CHARS,
    LedgerAnchor,
    LedgerError,
    LedgerFoldPlan,
    LedgerNode,
    LedgerNodeCreate,
    LedgerUnitApplied,
    LedgerUnitCheckInput,
    LedgerUnitPlan,
    LedgerUnitState,
    LedgerVerdictCreate,
    SessionLedgerView,
    build_unit_check_input,
    compute_ledger_unit_state,
    criteria_items,
    criteria_version_title,
    criterion_title,
    ledger_title,
    open_unit_progress,
    recount_unit_detail,
    regroup_title_detail,
    unit_criteria,
    unit_detail,
    units_pending_check,
)
from scigent.state.transcript import human_text_from_stored_row

logger = logging.getLogger(__name__)


# SOFT-2536: the child rail's twin of the above — "this finished child is still owed to its
# parent". ONE spelling shared by the work-page query (list_undrained_child_events) and the
# compose-time eligibility read (undrained_child_event_ids), for the same reason: a drain that
# filters against a differently-defined owed-set silently drops or re-folds events.
_CHILD_UNDRAINED_WHERE = "drained_at IS NULL"


def _activity_timestamp(row: dict[str, Any]) -> float:
    """Sort key for background-activity rows: epoch seconds of the row's start time, by kind
    (local scripts use ``submitted_at``, delegates use ``started_at``). Missing/unparseable → 0.0 (sorts
    last under a newest-first sort), never raises — parse, don't string-sort (mixed fractional
    precision misorders lexically at the ``.``/``+`` boundary)."""
    ts = row.get("submitted_at") if row.get("kind") == "local_script" else row.get("started_at")
    if not ts:
        return 0.0
    try:
        return datetime.fromisoformat(ts).timestamp()
    except (ValueError, TypeError):
        return 0.0


_DB_LOCK = threading.RLock()
_DB_SINGLETON: StateDB | None = None

_GATEWAY_OWNER_SEQUENCE = "gateway_owner_generation_seq"
_GATEWAY_OWNER_GENERATION_MAX = (1 << 32) - 1
_GATEWAY_OWNER_ACQUISITION_ATTEMPTS = 32
_GATEWAY_PROCESS_LOST_EXIT_REASON = "gateway_process_lost"
_SIGNED_BIGINT_BOUNDARY = 1 << 63
_UNSIGNED_BIGINT_MODULUS = 1 << 64

#: SOFT-3072 — the ``classid`` half of the TWO-``int4`` advisory-lock namespace, used for the
#: per-session TRANSCRIPT APPEND lock (see :func:`_transcript_lock_key`). Postgres keeps the
#: two-``int4`` and one-``bigint`` advisory namespaces in DISTINCT lock fields, so this can never
#: collide with the gateway-owner leases that reserve the one-``bigint`` space (line ~207).
_TRANSCRIPT_LOCK_CLASS = 3072


def _transcript_lock_key(session_id: str) -> int:
    """``session_id`` -> the ``objid`` half of its transcript-append advisory lock.

    Every writer of ``session_messages`` (:meth:`StateDB.append_messages`,
    :meth:`StateDB._do_clone_session_messages`) takes this lock SHARED for the whole of its
    transaction, before it draws a ``messages.id`` from the sequence. :meth:`StateDB.freeze_share_pin`
    takes it EXCLUSIVE and NON-BLOCKING across every member of the tree it is pinning.

    That pairing is what makes a share watermark a real cut. ``messages.id`` comes from a sequence,
    so id order is *assignment* order, not COMMIT order: a transaction that drew a LOW id can commit
    AFTER a transaction that drew a HIGH one, which lands it inside ``message_id <= watermark`` of a
    watermark read in between (reproduced: delegate row id 1 uncommitted, host row id 2 committed,
    watermark 2, delegate row materialised inside the frozen view on commit). Holding the exclusive
    lock means no member append can be mid-transaction while the watermark is read, and none can
    start until the freeze commits — so every id at or below the watermark is already durable, and
    every later append draws a strictly larger one.

    CRC32 (not a cryptographic hash) because this is a lock slot, not an identity: a collision
    between two unrelated session ids costs one spurious :class:`ShareFreezeConflict`, never a wrong
    answer. Folded into the signed ``int4`` domain Postgres exposes for the two-argument advisory
    functions.
    """
    return zlib.crc32(session_id.encode("utf-8")) - (1 << 31)


class ShareLabeller(Protocol):
    """What :meth:`StateDB.freeze_share_pin` asks of ``scigent/share/identity_map.py``.

    A Protocol rather than a bare ``Callable`` because the ``root_session_id`` keyword is the
    load-bearing part: the labeller must be TOLD which member is the root, never left to infer it
    from the shape of the tree. ``assign_labels`` infers it as "the one node whose parent is not in
    the set", and on a ``sessions`` cycle — which the tree walk survives deliberately, and which a
    store test asserts it survives — that finds ZERO roots and raises. The store cannot claim to be
    cycle-safe and then hand its labeller a puzzle with no answer.
    """

    def __call__(
        self, rows: Sequence[Mapping[str, Any]], *, root_session_id: str
    ) -> Sequence[ShareMember]:  # pragma: no cover - structural
        ...


class ShareFreezeConflict(RuntimeError):
    """:meth:`StateDB.freeze_share_pin` could not pin a consistent cut right now.

    Raised — never returned — because it is a RETRYABLE condition and not an answer: some member of
    the tree has a transcript append in flight (or an inherited-transcript clone that has not
    landed), so any watermark read at this instant could admit a row that commits afterwards. The
    route maps it to **409**, with a body that says "a turn is writing, try again"; a publish retried
    a moment later succeeds, because the window is one append transaction wide (milliseconds), not a
    whole turn. ``None`` stays reserved for its existing meaning — the tree does not exist or is not
    owned by the caller — so a route cannot confuse "not yours" with "busy".
    """


def _sql_status_tuple(statuses: tuple[str, ...]) -> str:
    """Render a status allowlist as a SQL ``IN`` tuple. Inputs are module-level literals only —
    never caller data — so the interpolation carries no injection surface."""
    return "(" + ", ".join(f"'{status}'" for status in statuses) + ")"


# Session statuses a lifecycle close (:meth:`StateDB.end_session`) must NOT overwrite — the four
# terminal delegate outcomes plus both nonterminal parks, each owned by the delegation layer's own
# chokepoints.
_PRESERVED_STATUS_ON_CLOSE = (
    "completed",
    "error",
    "timeout",
    "stopped",
    "awaiting_background",
    "awaiting_late_return",
)
_PRESERVED_STATUS_ON_CLOSE_SQL = _sql_status_tuple(_PRESERVED_STATUS_ON_CLOSE)
# SOFT-3289: the statuses whose ``ended_at`` a close must ALSO leave alone — the TERMINAL four only.
# A terminal outcome's end time was written once, truthfully, at the child's completion, and a later
# teardown must not overwrite it. ``awaiting_background`` is deliberately absent even though its
# STATUS is preserved: a park is non-terminal and is re-entered (``_stamp_child_pending`` after a
# wake, which does not touch ``ended_at``), so preserving its stamp would freeze the column at the
# FIRST eviction and understate the child's lifetime by the whole post-wake phase — the opposite of
# the rule this set exists to enforce. A parked child's end time is "when it last stopped being
# served", which is exactly what a fresh stamp records.
_PRESERVED_END_TIME_ON_CLOSE = ("completed", "error", "timeout", "stopped")
_PRESERVED_END_TIME_ON_CLOSE_SQL = _sql_status_tuple(_PRESERVED_END_TIME_ON_CLOSE)
# The status a session carries after a lifecycle close with no richer outcome (see ``Session_``).
# The one status :meth:`StateDB.resume_session` reopens.
_CLOSED_STATUS = "ended"
# DL-3: the terminal child outcomes ``set_session_outcome`` stamps (``delegation.query.terminal_status``
# buckets plus ``stopped``; the same set ``finalize_deferred_delegate_outcome`` accepts). A row in one of
# these is never moved again by the outcome/status setters: first terminal write wins.
SESSION_TERMINAL_STATUSES = ("completed", "error", "timeout", "stopped")
_NONTERMINAL_STATUS_PREDICATE = (
    "(status IS NULL OR status NOT IN (" + ", ".join(f"'{s}'" for s in SESSION_TERMINAL_STATUSES) + "))"
)


def _gateway_owner_lock_key(schema_oid: int, gateway_owner_generation: int) -> int:
    """Pack a schema OID and owner generation into PostgreSQL's signed-bigint lock space.

    The one-``bigint`` advisory-lock namespace is reserved for gateway-owner leases. Both
    inputs contribute their exact unsigned 32-bit patterns, so schema-local sequences remain
    injectively distinct across schemas in the same database.

    Parameters
    ----------
    schema_oid
        PostgreSQL OID of the configured schema.
    gateway_owner_generation
        Value allocated from that schema's non-cycling owner sequence.

    Returns
    -------
    int
        The identical 64-bit pattern represented in PostgreSQL's signed ``bigint`` domain.

    Raises
    ------
    ValueError
        Either input is not an unsigned 32-bit integer.
    """
    for name, value in (
        ("schema_oid", schema_oid),
        ("gateway_owner_generation", gateway_owner_generation),
    ):
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _GATEWAY_OWNER_GENERATION_MAX:
            raise ValueError(f"{name} must be an unsigned 32-bit integer, got {value!r}")
    unsigned_key = (schema_oid << 32) | gateway_owner_generation
    return unsigned_key if unsigned_key < _SIGNED_BIGINT_BOUNDARY else unsigned_key - _UNSIGNED_BIGINT_MODULUS


# Serializes Alembic migration runs process-wide. Alembic drives its operations via
# MODULE-GLOBAL proxies (``alembic.op`` / ``alembic.context``; ``EnvironmentContext`` sets them and
# ``_remove_proxy`` does ``del globals_[attr]``), which are NOT safe for concurrent in-process runs:
# two overlapping ``command.upgrade`` calls clobber each other's proxy → ``op`` unbinds mid-migration
# (``AttributeError: 'NoneType' object has no attribute 'create_table'``), ``KeyError('config'/
# 'script')``, or ``table alembic_version already exists``. StateDB constructions can overlap (a bg
# thread building one while another is created), so every migrate/verify pass holds this lock.
# Distinct from ``_DB_LOCK`` (the singleton lock) to avoid coupling migration serialization to
# singleton creation, and only ever acquired around the leaf Alembic call (no nested lock ordering).
_MIGRATION_LOCK = threading.Lock()


def alembic_config_for(engine: sa.Engine) -> AlembicConfig:
    """This checkout's Alembic Config carrying ``engine`` (rationale: :meth:`StateDB._alembic_config`)."""
    repo_root = Path(__file__).resolve().parent.parent.parent
    cfg = AlembicConfig(str(repo_root / "alembic.ini"))
    # Force ``script_location`` to an absolute path derived from repo_root.
    # The ini file has ``script_location = alembic`` (relative), which
    # Alembic resolves against CWD, not the ini's location — so any caller
    # running from a directory other than repo_root (e.g. ``scigent info``
    # in the user's cwd) crashes with ``CommandError: Path doesn't exist:
    # alembic``. Overriding here in-memory makes _alembic_config CWD-
    # independent. ``alembic.ini`` itself is separately hardened with
    # ``%(here)s/alembic`` so ``uv run alembic upgrade head`` also works
    # from any cwd.
    cfg.set_main_option("script_location", str(repo_root / "alembic"))
    cfg.attributes["state_db_engine"] = engine
    # script_location in alembic.ini is relative ("alembic"), which Alembic
    # resolves against CWD, not the ini file -- so a CLI command crashed
    # unless run from the repo root. Pin it to the absolute, __file__-derived
    # path so it works from any CWD and any git worktree.
    cfg.set_main_option("script_location", str(repo_root / "alembic"))
    return cfg


# project_memory store — scope ladder (ported from Hermes holographic store).
# 'global' (cross-user, install-wide) is intentionally OMITTED: under single-user infra it's
# indistinguishable from 'user' and only invites treating memory as a shared surface it isn't.
# This tuple is the app-level write guard (add/update reject anything not listed); the read side
# is _visibility_clause. The DB CHECK still permits 'global' as a reserved value, so re-enabling
# is a pure app-code change (add it back here + to _visibility_clause) when multi-user partitions
# land (SOFT-1327) — no migration needed.
_FACT_SCOPES = ("project", "user")
# Explicit SELECT column lists for tables carrying a Postgres `search_tsv` generated column —
# `SELECT *` would return the tsvector to callers, whose dict-consuming code (json.dumps,
# reranker asserts, memory-context rendering) can't handle a psycopg tsvector value. Derived
# directly from the SA table columns — the model is the single source of truth, and since
# search_tsv is added only by the Postgres branch of the Alembic revision (hand-written
# ALTER, never declared on the model), the derived tuple never includes it.
_PROJECT_MEMORY_COLS: tuple[str, ...] = tuple(c.name for c in ProjectMemory.__table__.columns)
_USER_FINDINGS_COLS: tuple[str, ...] = tuple(c.name for c in UserFindings.__table__.columns)


def _qualify(alias: str, cols: tuple[str, ...]) -> str:
    return ", ".join(f"{alias}.{c}" for c in cols)


# ---------- user_prefs canonicalization (SOFT-2053) ----------
# Allowed category values mirror the CHECK constraint declared on the UserPref model. Kept here so
# the validate-with-fallback coercion can be applied BEFORE the write hits the DB, turning a would-be
# IntegrityError into a defined fallback rather than a raised transaction. (u2 SOFT-2088 dropped the
# `trust`/`evidence` columns — a pref is now just content + category + lifecycle; the reconcile
# layer is LLM-judged-at-write, deterministically applied by id, so there is no trust score to seed.)
_USER_PREF_SUBCATEGORIES = ("identity", "preference", "constraint", "glossary")
_USER_PREF_CATEGORY_FALLBACK = "preference"

# ---------- user_prefs reconcile layer (SOFT-2088 [u2] §6) ----------
# Single shared tombstone / resurrection window in days (SOFT-2088 §6.1). A retracted row is KEPT
# (soft-delete) for this long so history/provenance survives; past the window the GC may hard-delete
# it. `last_confirmed` is the tombstone clock (written on retract). The GC CRON is deferred —
# `gc_retracted_user_prefs` below is the one-query mechanism only.
_PREF_RESURRECTION_WINDOW_DAYS = 90
# Alphanumeric token splitter for the lexical OR-query builder (mirrors retrieval._TOKEN_RE).
_LEX_TOKEN_RE = re.compile(r"[0-9a-zA-Z]+")
# search_sessions HYBRID RECALL (emb3, SOFT-1731). Two FIRST-CLASS retrievers, unioned, fused by
# SCORE-GAP RRF (SG-RRF) — a magnitude-aware, calibrated, max-pooled variant of Reciprocal Rank Fusion:
#   LEXICAL  — tsvector ts_rank over session_context_embeddings.sentence (search_tsv), OR-of-tokens
#              (_or_tsquery); per-pool relative score lex_norm = |ts_rank|/max|ts_rank|.
#   SEMANTIC — query-embedding cosine KNN via pgvector (SOFT-1843): _semantic_candidates runs a cosine
#              KNN over session_context_embeddings.embedding_vec. Fusion degrades to LEXICAL-only when
#              the `vector` extension is absent (the _vec_enabled gate) or the query can't be embedded.
# Each channel score s∈[0,1] becomes an effective rank that PRESERVES MAGNITUDE — a big score drop costs
# many effective-rank units, a tiny drop costs few (vs flat 1,2,3 in vanilla RRF):
#     e = 1 + _RRF_GAP_SCALE·(1 − s)
# Cosine is first CALIBRATED to the embedder's empirical range so an EXCELLENT match reaches 1.0 and thus
# starts level with the lexical relative-top (else cosine — whose great matches are only ~0.9 — is unfairly
# penalized vs lexical's always-1.0 top):  q(cos) = clip((cos − _COSINE_FLOOR)/(_COSINE_CEIL − _COSINE_FLOOR)).
# Fuse by MAX, not sum: a session is as good as its BEST channel —
#     score(session) = max( _RRF_LEXICAL_WEIGHT/(_RRF_K + e_lex),  _RRF_SEMANTIC_WEIGHT/(_RRF_K + e_sem) )
# MAX (over additive RRF) avoids the dual-channel bias where a mediocre session in BOTH channels out-sums a
# strong session in one — which otherwise buried strong no-embedding (lexical-only) sessions. The slight
# semantic weight edge makes an excellent cosine strictly outrank a top FTS match. Validated (SOFT-1731) to
# satisfy: high-cosine > high-FTS, low-cosine < high-FTS, strong no-embedding survives, high-cosine embedded
# wins — at no MRR cost (the channels agree, so these are edge-case correctness). _EMBED_DIMS is
# text-embedding-3-small's width (the fixed dimensionality the semantic channel calibrates against).
# _RRF_GAP_SCALE tunes within-channel separation (MRR-insensitive); floor/ceil are the embedder's cosine band.
_EMBED_DIMS = 1536
_RRF_K = 60
_RRF_GAP_SCALE = 60.0
_RRF_LEXICAL_WEIGHT = 0.45
_RRF_SEMANTIC_WEIGHT = 0.55
_COSINE_FLOOR = 0.30  # text-embedding-3-small: ~unrelated-text cosine
_COSINE_CEIL = 0.85  # ~excellent-match cosine → calibrates to 1.0
# /recall discovery targets only real user-facing sessions. ``None`` = a root/host session; ``fork`` /
# ``detach`` = user-created peers (fork-not-suppressed invariant). Machine-spawned specialist children —
# ``delegate`` (SubagentsPanel workers) and any FUTURE machine spawn_kind — are excluded. An ALLOWLIST
# (not a ``!= 'delegate'`` denylist) so a new machine kind is dropped by default rather than leaking into
# discovery. (SOFT-2705's Class-A reviewer is NOT a session at all — it's a transient activity beat — so
# it never reaches here; the allowlist's default-drop is the general guard.)
_RECALL_KEEP_SPAWN_KINDS: frozenset[str | None] = frozenset({None, "fork", "detach"})
# The mirror image of the above, for a PROJECT MOVE: which children a session carries with it when it
# is filed into another project (``_delegate_tree_ids``). Exactly the MACHINE kinds — ``delegate``
# (SubagentsPanel workers) and ``reviewer`` (the completion-review wave ``review/completion_cycle.py``
# mints per cycle). Both are minted BY the parent, under the parent's id, with the parent's
# ``project_id`` COPIED verbatim at mint: their partition was never a choice anyone made about them,
# so a session and its machine children are ONE partition and move as one. ``fork``/``detach`` are
# absent on purpose — those name sessions the USER owns independently (see `_delegate_tree_ids`).
# An ALLOWLIST, like the two above, but note the default-drop points the OTHER way here: a machine
# kind added later is NOT carried, which is the conservative failure (a row stranded in the project it
# was minted in) rather than moving a session nobody asked to move. That default is exactly how
# ``reviewer`` was missed for as long as it was (SOFT-3155), so the day a new machine kind lands is the
# day someone decides here, deliberately.
_MOVE_FOLLOWS_SPAWN_KINDS: frozenset[str] = frozenset({"delegate", "reviewer"})
# Session ids are short git-style hex prefixes (8 chars = 32 bits) rather than full 36-char UUIDs,
# so they're typeable/copy-pasteable at the REPL (/switch, /recall). create_session mints under the
# write txn with a uniqueness retry, so the smaller space can't collide on the sessions PK.
_SESSION_ID_LEN = 8
# Project IDENTITIES are minted the same way (SOFT-3155 follow-on): ``projects.name`` is an opaque
# generated hex id, never the user's label — see :meth:`StateDB.create_project` for WHY (the identity
# is a filesystem path segment and a process-memo key for the life of the project, so it can never be
# edited). SIX chars, deliberately not eight: a project id must never be mistakable for a session id
# at a glance, and projects are far fewer and get TYPED far more often (``--project``, the memo key,
# a directory name someone `cd`s into). 24 bits over a per-user population of tens is collision-free
# in practice, and ``_mint_project_identity`` redraws on the rare clash anyway, exactly as
# ``create_session`` does. TWO identities are NOT minted this way and never will be: the reserved
# ``'default'`` (see :meth:`_get_or_create_default_project`) and every project that already existed
# when this landed — those are GRANDFATHERED at whatever human name they have, forever. Identity is
# immutable per project regardless of which form it took; only NEW projects are born opaque.
_PROJECT_ID_LEN = 6

# The one project identity that is a fixed string, and therefore the one LABEL a user may not claim
# (see :meth:`StateDB._reject_reserved_label` — claiming it used to be an unrecoverable brick).
_RESERVED_PROJECT_LABEL = "default"

# How many times `create_project` will redraw an identity that lost an INSERT race. Three is already
# absurd at 24 bits over a per-user population of tens — it exists so a broken entropy source raises
# instead of spinning. See the retry loop for why a raw unique violation must not reach the caller.
_PROJECT_MINT_ATTEMPTS = 3


def _content_hash(content: str) -> str:
    """Stable 128-bit hex digest of fact content — the dedup index key.

    Only needs to be a good distributor: ``get_or_create_project_memory`` confirms ``content =``
    after the hash seek, so a collision can't cause a false dedup. blake2b is stdlib
    and fast; the digest is fixed-size, keeping idx_project_memory_dedup small regardless of
    content length.
    """
    return hashlib.blake2b(content.encode("utf-8"), digest_size=16).hexdigest()


def _normalize_pref_content(content: str) -> str:
    """Normalize a user_pref content for dedup: strip + lowercase + collapse internal whitespace, so
    casing/spacing variants of the same fact match (``"Uses Vim"`` == ``" uses  vim "``).

    The reconcile add path (``_insert_user_pref_in_conn``) computes this ONCE per content and derives
    BOTH the ``content_hash`` dedup fast-filter (``_content_hash`` of this) and the exact-dup CONFIRM
    (a normalized-content compare) from it — so a content is never normalized twice."""
    return " ".join(content.strip().lower().split())


def _user_findings_hash_key(
    title: str,
    entity_drug: str | None,
    entity_gene: str | None,
    entity_cell_line: str | None,
) -> str:
    """Stable string key for user_findings dedup — title (normalised) + present entity tags.

    Null entities are excluded so a gene-only finding and a drug-only finding with
    the same title never collide. Case-folded and stripped so re-extractions with
    minor capitalisation drift still match.
    """
    parts = [title.strip().lower()]
    if entity_drug:
        parts.append(f"drug:{entity_drug.strip().lower()}")
    if entity_gene:
        parts.append(f"gene:{entity_gene.strip().lower()}")
    if entity_cell_line:
        parts.append(f"cell:{entity_cell_line.strip().lower()}")
    return "|".join(parts)


# Shared dedup lookups — used by both the public get-or-create methods (read-only fast
# path) and their _in_conn variants (re-check inside a write txn), so the SQL can't drift.
_FINDINGS_DEDUP_SQL = """
    SELECT id FROM user_findings
    WHERE project_id = :dd_pid AND content_hash = :dd_chash
      AND title = :dd_title
      AND COALESCE(entity_drug, '') = COALESCE(:dd_drug, '')
      AND COALESCE(entity_gene, '') = COALESCE(:dd_gene, '')
      AND COALESCE(entity_cell_line, '') = COALESCE(:dd_cell, '')
    LIMIT 1
    """

_FACTS_DEDUP_SQL = "SELECT id FROM project_memory WHERE user_id = :dd_uid AND project_id = :dd_pid AND content_hash = :dd_chash AND content = :dd_content LIMIT 1"


class NonCitableProjectMemorySource(ValueError):
    """A project-memory write lacks an incorporated delegated source while a mark is active."""

    def __init__(self, child_session_ids: Sequence[str | Mapping[str, Any]]) -> None:
        self.child_session_ids = tuple(
            sorted(
                {
                    str(value.get("child_session_id")) if isinstance(value, Mapping) else str(value)
                    for value in child_session_ids
                }
            )
        )
        super().__init__("project-memory source is not incorporated and remains non-citable")


class NonCitableStateUnavailable(RuntimeError):
    """The authoritative marker state could not be established; consumers must fail closed."""


class ProjectNameConflictError(Exception):
    """Raised by ``create_project``/``rename_project`` on a duplicate project LABEL (SOFT-2794).

    A typed signal the route layer maps to 409 — distinct from ``None`` (not found / not owned, 404).

    WHICH constraint this now mirrors changed with the identity split (SOFT-3155 follow-on). It used
    to mirror ``UNIQUE(user_id, name)`` (``uq_projects_user_name``), because ``name`` was the thing
    the user typed. ``name`` is now an opaque generated IDENTITY that no caller chooses, so that
    index is no longer reachable from user input — the redraw loop in
    :meth:`StateDB._mint_project_identity` closes it. What this error mirrors today is the LABEL
    index, ``UNIQUE(user_id, COALESCE(display_name, name))``: "you already have a project called
    that". The ``name`` attribute carried on the exception is likewise the offending LABEL, which is
    what the route echoes back and what the user recognises — an opaque id in a 409 body would be
    meaningless to them. Both writers CONFIRM the label really is taken before mapping an
    ``IntegrityError`` onto this class, so an unrelated unique violation surfaces as itself instead
    of being mislabelled a name conflict.
    """

    def __init__(self, name: str) -> None:
        super().__init__(f"project name {name!r} already exists for this user")
        self.name = name


class DefaultProjectDeletionError(Exception):
    """Raised by ``delete_project`` when the target is the caller's default project (SOFT-2794).

    The default project is the fallback every session is pinned to (``sessions.project_id`` is a
    NOT NULL FK, models.py:75) — deleting it would leave no project to reparent future orphans
    into. Identified by ``projects.is_default`` (SOFT-2819), never the string ``'default'`` — see
    :class:`DefaultProjectRenameError` for why the name is untrustworthy.
    """

    def __init__(self, project_id: int) -> None:
        super().__init__(f"project {project_id} is the default project and cannot be deleted")
        self.project_id = project_id


class DefaultProjectRenameError(Exception):
    """Raised by ``rename_project`` when the target is the caller's default project (SOFT-2819).

    Before this guard, renaming the default project succeeded like any other rename (measured
    200 by advisor slot A) — and because ``delete_project`` identified it BY NAME, that rename
    (a) made its by-name reparent lookup find nothing, breaking every LATER delete of any project
    for that user (``RuntimeError`` -> 500) and (b) stripped the renamed project of its own
    delete protection, making it deletable even though ``sessions.project_id`` is NOT NULL and has
    nowhere else to reparent onto. The fix is identification by ``projects.is_default`` (an
    immutable flag) everywhere, not a rename guard alone — a guard alone would still let anyone
    who later inserts a project literally named ``'default'`` reproduce the same defect.
    """

    def __init__(self, project_id: int) -> None:
        super().__init__(f"project {project_id} is the default project and cannot be renamed")
        self.project_id = project_id


class SessionDirectoryError(ValueError):
    """A session ``active_dir`` / ``write_root`` was refused (code-dev I3; owner decisions Q1/Q2).

    ``code`` is a :mod:`scigent.code_dev.interfaces` error code (``INVALID_PATH`` or
    ``OUTSIDE_PARENT_SCOPE``) and ``detail`` carries structured fields (``reason``, ``path``,
    ``parent``...). The str() is a log line; model- or user-facing wording lives with the caller."""

    def __init__(self, code: str, detail: Mapping[str, Any]) -> None:
        self.code = code
        self.detail = dict(detail)
        super().__init__(f"{code}: {self.detail}")


def _dir_refusal(code: str, reason: str, path: object = None, **detail: Any) -> SessionDirectoryError:
    payload: dict[str, Any] = {"reason": reason}
    if path is not None:
        payload["path"] = str(path)
    payload.update(detail)
    return SessionDirectoryError(code, payload)


def _picked_dir(raw: str, *, field: str) -> Any:
    """An existing absolute directory the caller picked, as an ``ActiveDir`` (refusal otherwise)."""
    from scigent.code_dev.interfaces import INVALID_PATH
    from scigent.code_dev.workspace.active_dir import make_active_dir

    try:
        picked = make_active_dir(raw)
    except ValueError:
        raise _dir_refusal(INVALID_PATH, "not_absolute_or_invalid", raw, field=field) from None
    if not os.path.isdir(picked.real):
        raise _dir_refusal(INVALID_PATH, "not_a_directory", picked.logical, field=field)
    return picked


def _resolve_session_dirs(
    parent_row: Mapping[str, Any] | None,
    *,
    active_dir: str | None,
    write_root: str | None,
) -> tuple[str | None, str | None]:
    """The ``(active_dir, write_root)`` a new row stores (logical paths), or a refusal.

    Root (no parent row): ``active_dir`` is an existing absolute directory; ``write_root`` defaults to
    it (the creation directory) or is another existing directory the user picked.

    Child of any kind (delegate, fork, detach): ``None`` inherits the parent's value verbatim, so a
    fork copies both. An explicit ``active_dir`` must resolve (relative to the parent's CURRENT
    directory, or absolute) to that directory or a descendant; an explicit ``write_root`` must sit
    inside the parent's write root (it only narrows). A parent without an active directory cannot
    grant one, so a child of a non-code session gets none.
    """
    from scigent.code_dev.interfaces import INVALID_PATH, OUTSIDE_PARENT_SCOPE
    from scigent.code_dev.workspace.active_dir import is_within, make_active_dir, validate_child_dir
    from scigent.code_dev.workspace.step_policy import Refusal

    if parent_row is None:
        if active_dir is None:
            if write_root is not None:
                raise _dir_refusal(INVALID_PATH, "write_root_without_active_dir", write_root)
            return None, None
        cur = _picked_dir(active_dir, field="active_dir")
        root = cur if write_root is None else _picked_dir(write_root, field="write_root")
        return cur.logical, root.logical

    parent_cur_raw = parent_row.get("active_dir")
    parent_root_raw = parent_row.get("write_root")
    if not parent_cur_raw:
        if active_dir is not None or write_root is not None:
            raise _dir_refusal(OUTSIDE_PARENT_SCOPE, "parent_has_no_active_dir", active_dir or write_root)
        return None, None
    parent_cur = make_active_dir(parent_cur_raw)
    if active_dir is None:
        child_cur = parent_cur
    else:
        verdict = validate_child_dir(parent_cur, active_dir)
        if isinstance(verdict, Refusal):
            raise SessionDirectoryError(verdict.code, {**verdict.detail, "field": "active_dir"})
        child_cur = verdict
    if write_root is None:
        return child_cur.logical, (str(parent_root_raw) if parent_root_raw else None)
    if not parent_root_raw:
        raise _dir_refusal(OUTSIDE_PARENT_SCOPE, "parent_has_no_write_root", write_root)
    parent_root = make_active_dir(parent_root_raw)
    child_root = _picked_dir(write_root, field="write_root")
    if not is_within(child_root.key, parent_root.key):
        raise _dir_refusal(OUTSIDE_PARENT_SCOPE, "write_root_widens", child_root.logical, parent=parent_root.logical)
    return child_cur.logical, child_root.logical


class StateDB:
    """Postgres state handle — SA engine + ``_session()`` context manager.

    Use the module-level ``get_state_db()`` to obtain the process-wide singleton;
    construct ``StateDB`` directly only in tests. Test isolation is data-scoped:
    the autouse ``_truncate_postgres_data`` teardown in ``tests/conftest.py``
    wipes the shared ``scigent`` schema between tests.
    """

    def __init__(self) -> None:
        cfg = ScigentConfig.from_env()
        self._lock = threading.RLock()
        self._bg_threads: list[threading.Thread] = []
        # SOFT-3072: outstanding ``clone_session_messages`` threads, keyed by their DESTINATION
        # session. Guarded by ``_bg_lock`` (same lock as ``_bg_threads``, registered together).
        self._clone_threads: dict[str, list[threading.Thread]] = {}
        self._bg_lock = threading.Lock()
        # SOFT-3006: this mutex protects publication and deterministic teardown of the
        # process-lifetime gateway lease. The dedicated connection must never return to
        # the pool while its session advisory lock remains held.
        self._gateway_owner_mutex = threading.Lock()
        self._gateway_owner_schema_oid: int | None = None
        self._gateway_owner_generation: int | None = None
        self._gateway_owner_advisory_key: int | None = None
        self._gateway_owner_connection: SAConnection | None = None
        # close() can race with a gateway shutdown or exception cleanup. A thread may die while
        # holding this in-process mutex only if the process is itself dying; PostgreSQL then releases
        # every session lock, while the next process reconstructs state from the database.
        self._close_mutex = threading.Lock()
        self._closed = False
        self._lease_occupancy_connection: Any | None = None
        # SEMANTIC recall gate (pgvector). Safe default False; recomputed at the end of
        # _initialize() after migrations create the `vector` extension. See _probe_pgvector.
        self._vec_enabled = False
        self._engine = make_engine(cfg)
        try:
            # This opens no SQLAlchemy connection: a leased child must take shared occupancy and
            # prove its generation before engine first-connect can create/migrate the schema.
            self._lease_occupancy_connection = acquire_livetest_occupancy(cfg)
            self._initialize()
        except BaseException:
            self.close()
            raise

    def _initialize(self) -> None:
        """Bring the DB up to Alembic head + seed canonical lookup rows.

        Fresh empty DBs and existing Alembic-managed DBs both go through
        ``alembic upgrade head`` — Alembic creates ``alembic_version`` on first
        run and applies any missing revisions.
        """
        # Migrate-on-init vs. verify-only. Default is migrate-on-init: fresh DBs
        # get the initial revision, existing ones get any pending revisions. Prod
        # deployments set SCIGENT_DB_MIGRATE_ON_INIT=0 so migrations run out-of-band
        # (CI/CD job, K8s init container) and app startup only verifies the DB is
        # at head — refuses to serve otherwise. See ScigentConfig.db_migrate_on_init.
        cfg = ScigentConfig.from_env()
        # Serialize the Alembic pass process-wide: its module-global op/context proxies make
        # concurrent in-process migration runs unsafe (see _MIGRATION_LOCK). Both branches touch
        # those proxies, so both run under the lock.
        #
        # X6: ``db_migrate_on_init`` marks this process as the upgrade OWNER. When migrations are
        # pending the owner backs the DB up first (scigent.state.backup) and only then upgrades; a
        # non-owner refuses with MigrationsPendingError. Nothing pending -> no Alembic write at all.
        with _MIGRATION_LOCK:
            alembic_config = self._alembic_config()
            upgrade_to_head(
                self._engine,
                alembic_config,
                owner=cfg.db_migrate_on_init,
                version_table_schema=cfg.db_schema,
            )
            with self._engine.connect() as connection:
                assert_schema_contract(
                    connection,
                    alembic_config=alembic_config,
                    schema=cfg.db_schema,
                )

        # Seed the canonical rows — idempotent via ON CONFLICT DO NOTHING.
        with self._engine.connect() as sa_conn:
            self._seed_lookup_tables(sa_conn)
            sa_conn.commit()

        # Probe the SEMANTIC recall gate LAST — the migration above is what creates the `vector`
        # extension + the embedding_vec column/index, so this must run after upgrade/head.
        self._vec_enabled = self._probe_pgvector()
        if not self._vec_enabled:
            logger.warning(
                "pgvector extension not present; semantic session recall disabled "
                "(FTS-only). Install: CREATE EXTENSION vector."
            )

    def _probe_pgvector(self) -> bool:
        """True iff the Postgres ``vector`` extension is installed (semantic recall available).

        Read-only, best-effort: a probe failure must NEVER break init — we simply leave the gate False
        (semantic degrades to FTS-only) rather than refusing to serve.
        """
        try:
            with self._session() as session:
                row = session.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")).first()
            return row is not None
        except Exception:  # noqa: BLE001 — never break init on a probe failure
            return False

    def _alembic_config(self) -> AlembicConfig:
        """Alembic Config carrying THIS StateDB's live engine.

        Hands ``self._engine`` to env.py via ``config.attributes`` (Alembic's
        arbitrary-payload dict) rather than serialising the URL. Passing the
        engine object avoids two failure modes:

        1. **Credential exposure.** ``set_main_option("sqlalchemy.url", ...)``
           stores the URL in Alembic's ConfigParser as a raw string, which
           would land in any traceback / debug dump / exception message.
           ``config.attributes`` is a plain Python dict — never stringified
           by Alembic or SA. The password stays inside the ``URL`` object,
           which masks it in ``__str__``/``__repr__``.
        2. **ConfigParser interpolation.** ``%`` in a URL-encoded password
           (``qV(5!`` → ``qV%285%21``) trips ConfigParser's
           ``InterpolationSyntaxError``. Skipping ``set_main_option`` skips
           that whole failure mode.

        env.py's ``run_migrations_online`` prefers this attribute if present
        (see there); the ``explicit_url`` fallback stays as a compat path for
        callers that don't have an engine handy.
        """

        return alembic_config_for(self._engine)

    def close(self) -> None:
        """Idempotently release every process-lifetime database resource owned here.

        The process may die while holding the gateway-owner lease, a livetest occupancy lease, or
        pooled connections. PostgreSQL releases those session locks on connection/process death.
        On orderly shutdown this method closes the dedicated lock owners before disposing the pool;
        a future owner must reacquire and revalidate its generation before touching the schema.
        """
        with self._close_mutex:
            if self._closed:
                return
            self._closed = True
            occupancy = self._lease_occupancy_connection
            self._lease_occupancy_connection = None
        try:
            self._stop_gateway_owner()
        finally:
            try:
                if occupancy is not None:
                    occupancy.close()
            finally:
                self._engine.dispose()

    @staticmethod
    def _seed_lookup_tables(conn: SAConnection) -> None:
        """Insert the canonical seed rows — idempotent via ``ON CONFLICT DO NOTHING`` on the PK.

        Accepts a SQLAlchemy Connection (SA 2.x). The caller commits after return.
        """

        conn.execute(text("INSERT INTO users(id, name) VALUES (1, 'local') ON CONFLICT DO NOTHING"))
        conn.execute(
            text(
                "INSERT INTO projects(id, user_id, name, is_default) VALUES (1, 1, 'default', true) "
                "ON CONFLICT DO NOTHING"
            )
        )
        # Postgres SERIAL/IDENTITY sequences don't advance when a row is inserted
        # with an explicit id, so the next auto-generated INSERT would pick nextval=1
        # and collide with the seed row. Advance both sequences to MAX(id).
        conn.execute(text("SELECT setval(pg_get_serial_sequence('users','id'), (SELECT MAX(id) FROM users))"))
        conn.execute(text("SELECT setval(pg_get_serial_sequence('projects','id'), (SELECT MAX(id) FROM projects))"))

    @contextmanager
    def _session(self) -> Iterator[Session]:
        """Yield an SA ``Session`` bound to ``self._engine``.

        Transaction starts lazily on first statement execution. Commits on clean
        exit; rolls back and re-raises on exception. Callers issue Core ``text()``
        queries or ORM operations against the yielded session.

        Concurrent-writer protection comes from row-level locks that Postgres
        acquires automatically on UPDATE, plus caller-side ``SELECT ... FOR UPDATE``
        when a read-modify-write pattern needs it explicitly.
        """
        session = Session(self._engine, future=True)
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    # ---------- gateway-process ownership (SOFT-3006) ----------

    @property
    def gateway_owner_generation(self) -> int | None:
        """Published generation for this process, or ``None`` before owner startup."""
        with self._gateway_owner_mutex:
            return self._gateway_owner_generation

    @property
    def gateway_owner_lock_key(self) -> int | None:
        """Published composite advisory-lock key, or ``None`` before owner startup."""
        with self._gateway_owner_mutex:
            return self._gateway_owner_advisory_key

    @staticmethod
    def _unlock_gateway_owner_connection(connection: SAConnection, lock_key: int) -> None:
        """Release one session lock and close its dedicated connection.

        A failed/false unlock invalidates the connection so its backend is discarded instead
        of returning a possibly locked session to the pool. The caller decides whether teardown
        errors are fatal; startup and reconciliation propagate them, while the test singleton
        reset remains best-effort so it cannot mask the original failure.
        """
        try:
            if connection.in_transaction():
                connection.rollback()
            unlocked = bool(
                connection.execute(
                    text("SELECT pg_advisory_unlock(:gateway_owner_lock_key)"),
                    {"gateway_owner_lock_key": lock_key},
                ).scalar_one()
            )
            connection.commit()
            if not unlocked:
                raise RuntimeError(f"gateway owner advisory lock {lock_key} was not held by its connection")
        except Exception:
            connection.invalidate()
            raise
        finally:
            connection.close()

    def start_gateway_owner(self) -> int:
        """Acquire and publish this process's schema-qualified gateway-owner lease.

        Fresh schema-local generations should be unheld. A held key can nevertheless result
        from restored sequence state, schema-OID reuse, or violation of the reserved one-bigint
        namespace, so acquisition skips it and retries up to a fixed bound. No rejected
        generation is ever published or stamped into a session row.

        Returns
        -------
        int
            The acquired ``gateway_owner_generation``. Repeated calls are idempotent.

        Raises
        ------
        RuntimeError
            The 32-key retry bound is exhausted or the configured schema cannot be resolved.
        sqlalchemy.exc.SQLAlchemyError
            Sequence or advisory-lock database work fails. Startup callers let it propagate.
        """
        with self._gateway_owner_mutex:
            if self._gateway_owner_generation is not None:
                return self._gateway_owner_generation

            connection = self._engine.connect()
            acquired_key: int | None = None
            attempted_generations: list[int] = []
            try:
                schema_oid_value = connection.execute(
                    text("SELECT oid FROM pg_namespace WHERE nspname = current_schema()")
                )
                schema_oid_row = schema_oid_value.scalar_one_or_none()
                if schema_oid_row is None:
                    raise RuntimeError("cannot start gateway owner: configured PostgreSQL schema has no OID")
                schema_oid = int(schema_oid_row)

                for _ in range(_GATEWAY_OWNER_ACQUISITION_ATTEMPTS):
                    generation = int(
                        connection.execute(
                            text("SELECT nextval(CAST(:sequence_name AS regclass))"),
                            {"sequence_name": _GATEWAY_OWNER_SEQUENCE},
                        ).scalar_one()
                    )
                    attempted_generations.append(generation)
                    lock_key = _gateway_owner_lock_key(schema_oid, generation)
                    acquired = bool(
                        connection.execute(
                            text("SELECT pg_try_advisory_lock(:gateway_owner_lock_key)"),
                            {"gateway_owner_lock_key": lock_key},
                        ).scalar_one()
                    )
                    connection.commit()
                    if not acquired:
                        continue

                    acquired_key = lock_key
                    self._gateway_owner_schema_oid = schema_oid
                    self._gateway_owner_generation = generation
                    self._gateway_owner_advisory_key = lock_key
                    self._gateway_owner_connection = connection
                    return generation

                first = attempted_generations[0]
                last = attempted_generations[-1]
                raise RuntimeError(
                    "cannot start gateway owner: exhausted "
                    f"{_GATEWAY_OWNER_ACQUISITION_ATTEMPTS} advisory-lock attempts "
                    f"for schema_oid={schema_oid}, generations={first}..{last}"
                )
            except Exception:
                if acquired_key is not None:
                    try:
                        self._unlock_gateway_owner_connection(connection, acquired_key)
                    except Exception:  # noqa: BLE001 — invalidation above is the lock-release fallback
                        logger.exception("failed to unlock unpublished gateway owner lease")
                else:
                    connection.invalidate()
                    connection.close()
                raise

    def _stop_gateway_owner(self) -> None:
        """Release the process lease before engine disposal; idempotent and test-only today."""
        with self._gateway_owner_mutex:
            connection = self._gateway_owner_connection
            lock_key = self._gateway_owner_advisory_key
            self._gateway_owner_schema_oid = None
            self._gateway_owner_generation = None
            self._gateway_owner_advisory_key = None
            self._gateway_owner_connection = None
        if connection is None:
            return
        if lock_key is None:
            connection.invalidate()
            connection.close()
            raise RuntimeError("gateway owner connection existed without a published advisory-lock key")
        self._unlock_gateway_owner_connection(connection, lock_key)

    def reconcile_orphaned_delegate_sessions(self) -> int:
        """Resolve delegate sessions whose gateway owner is dead.

        The scope is a strict allowlist: only ``spawn_kind='delegate'`` is eligible. NULL,
        ``fork``, ``detach``, ``reviewer``, and every future kind are excluded. A successfully
        probed dead-owner key remains held as an exclusion fence through the conditional update
        commit and is always released before the connection returns to the pool.

        Returns
        -------
        int
            Total sessions with a terminal change. A zero-row CAS loss or
            repeat sweep is a benign no-op.

        Raises
        ------
        RuntimeError
            Gateway-owner startup has not completed or a probed lock cannot be released.
        sqlalchemy.exc.SQLAlchemyError
            Candidate enumeration, probing, or mutation fails; gateway startup fails closed.
        """
        with self._gateway_owner_mutex:
            schema_oid = self._gateway_owner_schema_oid
            current_generation = self._gateway_owner_generation
        if schema_oid is None or current_generation is None:
            raise RuntimeError("cannot reconcile orphaned delegates before gateway owner startup")

        total_changed = 0
        with self._engine.connect() as connection:
            generations = connection.execute(
                text(
                    "SELECT DISTINCT s.gateway_owner_generation FROM sessions s "
                    "WHERE s.spawn_kind = 'delegate' AND s.gateway_owner_generation IS NOT NULL "
                    "AND s.gateway_owner_generation <> :current_generation "
                    "AND s.status IN ('active', 'awaiting_late_return')"
                ),
                {"current_generation": current_generation},
            ).scalars()
            candidates = [int(generation) for generation in generations]
            connection.commit()

            for generation in candidates:
                lock_key = _gateway_owner_lock_key(schema_oid, generation)
                acquired = False
                try:
                    acquired = bool(
                        connection.execute(
                            text("SELECT pg_try_advisory_lock(:gateway_owner_lock_key)"),
                            {"gateway_owner_lock_key": lock_key},
                        ).scalar_one()
                    )
                    if not acquired:
                        connection.commit()
                        continue
                    rows = (
                        connection.execute(
                            text(
                                "SELECT id, parent_session_id, status, delegate_runtime FROM sessions "
                                "WHERE spawn_kind = 'delegate' "
                                "AND gateway_owner_generation = :gateway_owner_generation "
                                "AND status IN ('active', 'awaiting_late_return') FOR UPDATE"
                            ),
                            {"gateway_owner_generation": generation},
                        )
                        .mappings()
                        .all()
                    )
                    changed_for_generation = 0
                    for row in rows:
                        expected_status = str(row["status"])
                        if expected_status == "awaiting_late_return":
                            status, exit_reason = "timeout", "child_timeout_no_carrier"
                        else:
                            status, exit_reason = "interrupted", _GATEWAY_PROCESS_LOST_EXIT_REASON
                        result = connection.execute(
                            text(
                                "UPDATE sessions SET status = :status, "
                                "ended_at = CAST(CURRENT_TIMESTAMP AS VARCHAR), "
                                "exit_reason = :exit_reason "
                                "WHERE id = :id AND status = :expected_status "
                                "AND spawn_kind = 'delegate' "
                                "AND gateway_owner_generation = :gateway_owner_generation"
                            ),
                            {
                                "id": row["id"],
                                "status": status,
                                "exit_reason": exit_reason,
                                "expected_status": expected_status,
                                "gateway_owner_generation": generation,
                            },
                        )
                        if max(int(result.rowcount or 0), 0):
                            changed_for_generation += 1
                    connection.commit()
                    total_changed += changed_for_generation
                except Exception:
                    if connection.in_transaction():
                        connection.rollback()
                    raise
                finally:
                    if acquired:
                        try:
                            unlocked = bool(
                                connection.execute(
                                    text("SELECT pg_advisory_unlock(:gateway_owner_lock_key)"),
                                    {"gateway_owner_lock_key": lock_key},
                                ).scalar_one()
                            )
                            connection.commit()
                            if not unlocked:
                                raise RuntimeError(f"reconciliation advisory lock {lock_key} could not be released")
                        except Exception:
                            connection.invalidate()
                            raise
        return total_changed

    # ---------- users / projects ----------

    def get_user_id(self, name: str) -> int | None:
        """Read-only lookup: string user name → integer id, or None if absent.

        The default resolution path everywhere except a genuine entry point — it NEVER
        creates a row, so a typo'd name in a read path returns None rather than silently
        registering a bogus user. Use ``_get_or_create_user`` only where a partition is
        legitimately first established (e.g. session init).

        Names are normalised to lowercase (matching ``_get_or_create_user``) so that
        casing variants of the same identity — ``Asha@Example.org`` vs
        ``asha@example.org``, common when Google's id_token preserves an account's
        registered casing — resolve to the same users row. ``local`` is unaffected.
        """

        with self._session() as session:
            row = (
                session.execute(text("SELECT id FROM users WHERE name = :name"), {"name": name.strip().lower()})
                .mappings()
                .first()
            )
        return int(row["id"]) if row is not None else None

    def get_session_users(self, session_ids: list[str]) -> dict[str, str]:
        """Map each session id to its owner's ``users.name``, in ONE batched query.

        Ids with no matching session row are simply absent from the result (best-effort); an empty
        input returns ``{}``. Input is de-duplicated before the query.
        """
        ids = list(dict.fromkeys(session_ids))  # dedup, preserve order; also short-circuits []
        if not ids:
            return {}
        params = {f"id{i}": sid for i, sid in enumerate(ids)}
        placeholders = ", ".join(f":{k}" for k in params)
        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        "SELECT s.id AS sid, u.name AS name FROM sessions s "
                        f"JOIN users u ON u.id = s.user_id WHERE s.id IN ({placeholders})"
                    ),
                    params,
                )
                .mappings()
                .all()
            )
        return {r["sid"]: r["name"] for r in rows}

    def get_session_owner(self, session_id: str, default: str | None = None) -> str | None:
        """Scalar mirror of :meth:`get_session_users` for the common single-session lookup.

        Returns the owning ``users.name`` for ``session_id``, or ``default`` when the id is
        empty/unknown. Callers use this to resolve the artifact-path ``<user>`` segment
        (SOFT-2232 / SOFT-2643); an empty-string default lets
        :func:`scigent.artifacts.resolve_artifact_dir` fall to its ``"local"`` sentinel.
        """
        return self.get_session_users([session_id]).get(session_id, default)

    def get_session_identity(self, session_id: str) -> dict[str, str] | None:
        """Resolve a session's owning identity to the NAME strings a ``LocalProfile`` needs.

        ``get_session`` returns the integer FKs; a ``LocalProfile`` is built from the name
        strings (and re-derives the ints from them at ``ScigentAgent.__init__``). This joins both
        sides in ONE query so a spawn site can inherit its parent's identity without a second
        round trip — the read half of the delegate-ownership inheritance (SOFT-2818).

        Args:
            session_id: The session whose owner to resolve.

        Returns:
            ``{"user_id": <users.name>, "project_id": <projects.name>}``, or ``None`` when the
            session id is unknown. ``None`` means the caller must NOT invent an owner: it is
            the signal to fail rather than silently fall back to the ``local`` partition.

        ``project_id`` here is the IDENTITY (``projects.name``) and must stay that way — it becomes
        ``LocalProfile.project_id``, which is the filesystem path segment
        (``ScigentConfig.project_dir``), the ``scigent.resolve_ids`` memo key, and the write-allowlist
        root. It is NOT a display label and must never be swapped for ``display_name``
        (SOFT-3155 follow-on): a profile built from a label would point a live agent's memory card
        and skill roots at a directory that moves every time the user edits the label. No display
        variant is offered on this shape on purpose — nothing renders it.
        """
        with self._session() as session:
            row = (
                session.execute(
                    text(
                        "SELECT u.name AS user_name, p.name AS project_name FROM sessions s "
                        "JOIN users u ON u.id = s.user_id "
                        "JOIN projects p ON p.id = s.project_id "
                        "WHERE s.id = :sid"
                    ),
                    {"sid": session_id},
                )
                .mappings()
                .first()
            )
        if row is None:
            return None
        return {"user_id": row["user_name"], "project_id": row["project_name"]}

    def get_project_id(self, user_id_int: int | None, name: str) -> int | None:
        """Read-only lookup: ``(user_id, name)`` → integer id, or None if absent.

        Read-path counterpart to ``get_user_id``; never creates. A None ``user_id_int``
        (its user didn't resolve) yields None.

        ``name`` is the IDENTITY (the opaque 6-hex id, ``'default'``, or a grandfathered human
        name), never the user-facing ``display_name`` (SOFT-3155 follow-on). This is the resolver
        every name-keyed path goes through (``scigent.resolve_ids``, the memory snapshot, the
        tool-result cache, skills, the curator), so matching it against a label would let an edit
        to a cosmetic string repartition live data. Looking a project up BY LABEL is a UI concern
        and deliberately has no method here.
        """

        with self._session() as session:
            row = (
                session.execute(
                    text("SELECT id FROM projects WHERE user_id = :uid AND name = :name"),
                    {"uid": user_id_int, "name": name.strip()},
                )
                .mappings()
                .first()
            )
        return int(row["id"]) if row is not None else None

    def _get_or_create_user(self, name: str) -> int:
        """Return the integer id for ``name``, creating the row if absent.

        CREATION path — call ONLY where a partition is legitimately first established
        (session init); read paths use ``get_user_id`` so a stray name can't mint a row.
        Dedup key is ``name`` (backed by ``UNIQUE(name)``).

        Names are normalised to lowercase before lookup / insert so that casing variants
        of the same identity — ``Asha@Example.org`` vs ``asha@example.org``, common when
        Google's id_token preserves an account's registered casing (SAML/AD federations
        can carry mixed case) — resolve to the same users row rather than minting two.
        The ``"local"`` sentinel is already lowercase so unchanged.

        Race tolerance: two concurrent transactions can BOTH pass the re-check inside the
        session and BOTH INSERT; the second gets ``IntegrityError`` from ``UNIQUE(name)``.
        Catch it, re-read, and return the winning row's id — semantics stay "get or create".
        """
        name = name.strip().lower()
        if not name:
            raise ValueError("name must not be empty")

        existing = self.get_user_id(name)
        if existing is not None:
            return existing
        try:
            with self._session() as session:
                row = (
                    session.execute(text("SELECT id FROM users WHERE name = :name"), {"name": name}).mappings().first()
                )
                if row is not None:
                    return int(row["id"])
                result = session.execute(text("INSERT INTO users(name) VALUES (:name) RETURNING id"), {"name": name})
                new_id = result.scalar()
                return int(new_id or 0)
        except sa_exc.IntegrityError:
            # Concurrent creator won the race. Re-read outside the failed transaction.
            existing = self.get_user_id(name)
            if existing is None:
                raise  # unique-violation-but-still-not-there? real bug, don't swallow
            return existing

    def _get_or_create_project(self, user_id_int: int, name: str) -> int:
        """Return the integer id for ``(user_id_int, name)``, creating the row if absent.

        CREATION path — see :meth:`_get_or_create_user` for the race-tolerance rationale
        (``UNIQUE(user_id, name)`` catches concurrent creators). Raises ``ValueError`` on empty name.

        Creates an ORDINARY project — never flags ``is_default``. Do not call this with the
        string ``'default'`` expecting the caller's protected default project; use
        :meth:`_get_or_create_default_project` for that (SOFT-2819) — a caller mistakenly passing
        the string here would create an unflagged, renamable/deletable row that LOOKS like the
        default but carries none of its protection, reproducing the exact defect this ticket
        closes for anyone who later inserts a project literally named 'default'.

        ``name`` here is an IDENTITY, not a label, and this is the ONE creation path that still
        mints a human-readable one (SOFT-3155 follow-on). Deliberately left alone: its callers pass
        a partition string they already hold — ``LocalProfile.project_id``, i.e. a name that
        ALREADY names a live directory/memo key — so the get half is the normal outcome and the
        create half exists to materialise the row for a partition the process is already using.
        Handing that caller a fresh opaque id instead would file it under an identity it has never
        heard of while it keeps writing to the directory it named. ``display_name`` is left NULL,
        so such a project's effective label is its identity — the same shape as a grandfathered
        row, which is exactly what it is. What this DOES mean is that "identities are opaque" holds
        for :meth:`create_project` (the user-facing door) and not for this one: a caller who can
        reach here with an arbitrary string can still mint a human-named project. That is a real
        residual door, named here rather than papered over.

        **The lookup falls back to the LABEL before it creates anything** (SOFT-3155 follow-on).
        Once a project's identity became opaque, a human string can name a project in two different
        ways: as its identity (a grandfathered row, or one this method minted) or as its
        ``display_name``. A caller reaching here with ``"Drug screens"`` for a project created in
        an earlier UI — whose identity is some ``a3f9c2`` and whose LABEL is that string — means the
        project the user calls "Drug screens", and there is exactly one of those: the label index
        ``uq_projects_user_label`` is over ``COALESCE(display_name, name)``, so a label and an
        identity can never collide within one user. Without this fallback the INSERT below violated
        that index, and the ``except`` arm's re-read (by IDENTITY) found nothing and re-raised a raw
        ``IntegrityError`` — a 500 for the ordinary act of naming, from the CLI, a project you made
        in the sidebar. That failure did not exist before the identity/label split; the split
        introduced a second namespace and this resolves the string against both.
        """
        name = name.strip()
        if not name:
            raise ValueError("name must not be empty")

        existing = self.get_project_id(user_id_int, name)
        if existing is not None:
            return existing
        try:
            with self._session() as session:
                # Identity first, then label — one statement, ordered so an exact identity match
                # always wins. The ORDER BY is LOAD-BEARING, not cosmetic: two DIFFERENT rows can
                # match, because `uq_projects_user_label` constrains only the LABEL namespace. A row
                # that HAS a display_name puts just that label in the index — its `name` never
                # competes there — so project X {name:'zzz', display_name:'kras'} and project Y
                # {name:'a1b2c3', display_name:'zzz'} coexist legally, and the string 'zzz' matches
                # X by identity and Y by label. Identity wins by policy (it is what every path
                # builder and the partition memo are keyed on). `_mint_project_identity` refuses to
                # draw an id that is already some project's label, so a MINTED identity can never
                # create this ambiguity — only a rename onto a grandfathered project's name can.
                row = (
                    session.execute(
                        text(
                            "SELECT id FROM projects WHERE user_id = :uid "
                            "AND (name = :name OR COALESCE(display_name, name) = :name) "
                            "ORDER BY (name = :name) DESC LIMIT 1"
                        ),
                        {"uid": user_id_int, "name": name},
                    )
                    .mappings()
                    .first()
                )
                if row is not None:
                    return int(row["id"])
                result = session.execute(
                    text("INSERT INTO projects(user_id, name) VALUES (:uid, :name) RETURNING id"),
                    {"uid": user_id_int, "name": name},
                )
                new_id = result.scalar()
                return int(new_id or 0)
        except sa_exc.IntegrityError:
            # A concurrent creator won. Re-read the SAME way the pre-insert lookup does — identity
            # OR label — not by identity alone: the racer may have created it through
            # `create_project`, where this string is the LABEL over a minted identity, and an
            # identity-only re-read would find nothing and re-raise a raw IntegrityError for a
            # partition that now exists (SOFT-3155 follow-on).
            existing = self._project_id_by_identity_or_label(user_id_int, name)
            if existing is None:
                raise
            return existing

    def _project_id_by_identity_or_label(self, user_id_int: int, name: str) -> int | None:
        """``projects.id`` for a human string that may be either an IDENTITY or a LABEL.

        Since the identity/label split (SOFT-3155 follow-on) a project can be named two ways: by
        ``projects.name`` (opaque for new projects, human for grandfathered ones and for rows
        :meth:`_get_or_create_project` minted) or by its ``display_name``.

        TWO different rows CAN match, so the ordering decides: ``uq_projects_user_label`` constrains
        only the label namespace, and a row that has a ``display_name`` puts just that label in the
        index — its ``name`` never competes there. So ``{name:'zzz', display_name:'kras'}`` and
        ``{name:'a1b2c3', display_name:'zzz'}`` coexist legally and the string ``'zzz'`` matches one
        by identity and the other by label. **Identity wins**, by policy: it is what
        ``ScigentConfig.project_dir``, ``profile.project_id`` and the ``resolve_ids`` memo are all keyed
        on, so resolving to anything else would split a partition between a directory and a row set.
        :meth:`_mint_project_identity` refuses to draw an id that already matches some project's
        label, so a minted identity never creates this ambiguity — only renaming a project onto a
        grandfathered project's human ``name`` can.
        """
        with self._session() as session:
            row = (
                session.execute(
                    text(
                        "SELECT id FROM projects WHERE user_id = :uid "
                        "AND (name = :name OR COALESCE(display_name, name) = :name) "
                        "ORDER BY (name = :name) DESC LIMIT 1"
                    ),
                    {"uid": user_id_int, "name": name},
                )
                .mappings()
                .first()
            )
        return int(row["id"]) if row is not None else None

    def _get_default_project_id(self, user_id_int: int) -> int | None:
        """Read-only: the id of ``user_id_int``'s ``is_default`` project, or ``None`` (SOFT-2819)."""
        with self._session() as session:
            row = (
                session.execute(
                    text("SELECT id FROM projects WHERE user_id = :uid AND is_default = true"),
                    {"uid": user_id_int},
                )
                .mappings()
                .first()
            )
        return int(row["id"]) if row is not None else None

    def default_project(self, user_id_int: int) -> dict[str, Any] | None:
        """Read-only: ``{id, name, display_name}`` of ``user_id_int``'s ``is_default`` project, or
        ``None``.

        The public read over :meth:`_get_default_project_id`, for callers that need the NAME as well
        as the id — the web DELETE route repoints every resident agent in a doomed project onto the
        default, and ``ScigentGateway.repoint_project`` rebuilds a write policy and a memory snapshot
        from the project NAME, not just its id (SOFT-3155).

        **``name`` is the IDENTITY and this method's consumer depends on that** (SOFT-3155
        follow-on). ``repoint_project`` feeds it to ``ScigentConfig.project_dir`` and to the
        name-keyed ``resolve_ids`` memo, so handing it a ``display_name`` would repoint live agents
        onto a directory that does not exist and a memo key nobody else uses — a silently empty
        memory card, not an error. ``display_name`` is carried alongside for rendering only; for
        the default project it is ``'default'`` (the reserved identity, never hashed) unless the
        user has relabelled it.

        Identified by the ``is_default`` FLAG, never by the string ``'default'`` (SOFT-2819): the
        default is relabelable, and matching on the name is exactly the bug that broke every later
        project DELETE. :meth:`list_projects` / :meth:`get_project` don't surface ``is_default``, so
        without this a route either matches the string or reaches into the private helper.
        """
        with self._session() as session:
            row = (
                session.execute(
                    text(
                        "SELECT id, name, COALESCE(display_name, name) AS display_name "
                        "FROM projects WHERE user_id = :uid AND is_default = true"
                    ),
                    {"uid": user_id_int},
                )
                .mappings()
                .first()
            )
        return (
            {"id": int(row["id"]), "name": row["name"], "display_name": row["display_name"]}
            if row is not None
            else None
        )

    def _get_or_create_default_project(self, user_id_int: int) -> int:
        """Return the id of ``user_id_int``'s protected default project, creating it if absent.

        ``'default'`` is a RESERVED IDENTITY and this method still mints it literally (SOFT-3155
        follow-on): it is the one project name that is never hashed. About thirty call sites
        hardcode ``project_id="default"`` — ``scigent/tools/registry.py``, ``scigent/agents/registry.py``,
        the ``SkillsIndex`` singleton, ``LocalProfile``'s defaults, ``scigent/skills/manage.py`` — and
        are pinned there by a documented limitation (SOFT-1327 / SOFT-2104). Reserving the string
        keeps every one of them working untouched, and its directory
        (``~/.scigent_v2/projects/default/``) keeps the contents it already has. Opaque identities are
        for projects a USER creates; this one is infrastructure.

        The ONLY path that may set ``is_default=true`` (SOFT-2819) — session init
        (``kernel/agent.py``) is the sole legitimate caller when a brand-new user's profile
        resolves to the default project, mirroring :meth:`_get_or_create_user`'s own rationale.
        Kept separate from the generic :meth:`_get_or_create_project` — see that method's
        docstring — so a caller can never mint a second, unflagged 'default'-named project for a
        user by passing the string here instead. Race tolerance mirrors
        :meth:`_get_or_create_user`.

        ADOPTS an existing unflagged row named 'default' rather than inserting a second one —
        a real, pre-existing pattern (tests that call ``_get_or_create_project(uid, "default")``
        directly; any caller that predates this method) would otherwise collide with
        ``UNIQUE(user_id, name)`` on the very row this should have recognised as the default,
        mirroring the migration's own backfill for pre-existing data.
        """
        existing = self._get_default_project_id(user_id_int)
        if existing is not None:
            return existing
        try:
            with self._session() as session:
                row = (
                    session.execute(
                        text("SELECT id FROM projects WHERE user_id = :uid AND is_default = true"),
                        {"uid": user_id_int},
                    )
                    .mappings()
                    .first()
                )
                if row is not None:
                    return int(row["id"])
                adopted = (
                    session.execute(
                        text(
                            "UPDATE projects SET is_default = true WHERE user_id = :uid AND name = 'default' "
                            "RETURNING id"
                        ),
                        {"uid": user_id_int},
                    )
                    .mappings()
                    .first()
                )
                if adopted is not None:
                    return int(adopted["id"])
                result = session.execute(
                    text("INSERT INTO projects(user_id, name, is_default) VALUES (:uid, 'default', true) RETURNING id"),
                    {"uid": user_id_int},
                )
                new_id = result.scalar()
                return int(new_id or 0)
        except sa_exc.IntegrityError:
            # Concurrent creator won the race. Re-read outside the failed transaction.
            existing = self._get_default_project_id(user_id_int)
            if existing is None:
                raise
            return existing

    def list_projects(self, user_id_int: int) -> list[dict[str, Any]]:
        """Every project owned by ``user_id_int``, oldest first, as ``{id, name, display_name}``.

        THE TWO-KEY CONTRACT (SOFT-3155 follow-on), shared by every project shape this class
        returns: ``name`` is the immutable IDENTITY (an opaque 6-hex id for projects created after
        the split, ``'default'`` for the reserved default, a grandfathered human name for anything
        older) and ``display_name`` is the user-facing LABEL, always non-NULL via
        ``COALESCE(display_name, name)``. The identity deliberately keeps the familiar ``name`` key:
        every internal consumer that already reads it — path building, ``resolve_ids``,
        ``repoint_project``, ``profile.project_id`` — keeps the SAFE value without being touched,
        and RENDERING a label stays an explicit decision made at each boundary.
        """
        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        "SELECT id, name, COALESCE(display_name, name) AS display_name, sort_key "
                        "FROM projects WHERE user_id = :uid ORDER BY id"
                    ),
                    {"uid": user_id_int},
                )
                .mappings()
                .all()
            )
        return [
            {
                "id": int(r["id"]),
                "name": r["name"],
                "display_name": r["display_name"],
                # Manual rail position (None = never placed); ordering is the caller's job, so the
                # listing stays oldest first for every existing consumer.
                "sort_key": None if r["sort_key"] is None else float(r["sort_key"]),
            }
            for r in rows
        ]

    def get_project(self, project_id: int, user_id_int: int) -> dict[str, Any] | None:
        """One owned project as ``{id, name, display_name}``, or None if absent / not owned by
        ``user_id_int``. Same two-key contract as :meth:`list_projects` — ``name`` is the immutable
        identity, ``display_name`` the label to render."""
        with self._session() as session:
            row = (
                session.execute(
                    text(
                        "SELECT id, name, COALESCE(display_name, name) AS display_name "
                        "FROM projects WHERE id = :pid AND user_id = :uid"
                    ),
                    {"pid": project_id, "uid": user_id_int},
                )
                .mappings()
                .first()
            )
        return (
            {"id": int(row["id"]), "name": row["name"], "display_name": row["display_name"]}
            if row is not None
            else None
        )

    # ---------- manual rail order (display-only sort keys) ----------

    def set_project_sort_keys(self, keys: Mapping[int, float | None], user_id_int: int) -> int:
        """Write each owned project's manual rail position (``None`` clears it) in ONE transaction;
        returns how many rows were written. A project not owned by ``user_id_int`` (or absent) is
        skipped, never an error: the order is decoration, and the caller's listing may be a moment
        stale. Which keys to write (the reorder rule) is the facade's decision, not this store's."""
        written = 0
        with self._session() as session:
            for pid, key in keys.items():
                result = session.execute(
                    text("UPDATE projects SET sort_key = :key WHERE id = :pid AND user_id = :uid"),
                    {"key": None if key is None else float(key), "pid": int(pid), "uid": user_id_int},
                )
                written += int(result.rowcount or 0)
        return written

    def session_sort_keys(self, session_ids: Sequence[str], user_id_int: int) -> dict[str, float | None]:
        """``{session id: sort_key}`` for the owned sessions among ``session_ids`` (an unowned or
        absent id is simply missing). Empty input -> ``{}``."""
        ids = [str(sid) for sid in session_ids if sid]
        if not ids:
            return {}
        with self._session() as session:
            rows = session.execute(
                text("SELECT id, sort_key FROM sessions WHERE user_id = :uid AND id IN :ids").bindparams(
                    bindparam("ids", expanding=True)
                ),
                {"uid": user_id_int, "ids": ids},
            ).all()
        return {str(r[0]): (None if r[1] is None else float(r[1])) for r in rows}

    def project_session_sort_keys(self, project_id: int, user_id_int: int) -> list[tuple[str, float | None]]:
        """``[(session id, sort_key)]`` for every session owned by ``user_id_int`` and filed in
        ``project_id`` — archived and old ones included, since a reorder renumbers the WHOLE bucket —
        unplaced ones first, then the placed ones by ascending key (ties by id). Empty when the
        project holds none or isn't the caller's."""
        with self._session() as session:
            rows = session.execute(
                text(
                    "SELECT id, sort_key FROM sessions WHERE project_id = :pid AND user_id = :uid "
                    "ORDER BY CASE WHEN sort_key IS NULL THEN 0 ELSE 1 END, sort_key, id"
                ),
                {"pid": int(project_id), "uid": user_id_int},
            ).all()
        return [(str(r[0]), None if r[1] is None else float(r[1])) for r in rows]

    def set_session_sort_keys(self, keys: Mapping[str, float | None], user_id_int: int) -> int:
        """Write each owned session's manual rail position (``None`` clears it) in ONE transaction;
        returns how many rows were written. Ownership-scoped like :meth:`set_project_sort_keys`, with
        the same skip-not-raise rule. Touches nothing but ``sessions.sort_key``."""
        written = 0
        with self._session() as session:
            for sid, key in keys.items():
                result = session.execute(
                    text("UPDATE sessions SET sort_key = :key WHERE id = :sid AND user_id = :uid"),
                    {"key": None if key is None else float(key), "sid": str(sid), "uid": user_id_int},
                )
                written += int(result.rowcount or 0)
        return written

    @staticmethod
    def _mint_project_identity(session: Session, user_id_int: int) -> str:
        """Mint an unused opaque ``projects.name`` identity for ``user_id_int``, on an already-open
        session (SOFT-3155 follow-on).

        Mirrors ``create_session``'s id minting exactly — ``uuid.uuid4().hex`` truncated to
        :data:`_PROJECT_ID_LEN`, redrawn in a loop until a SELECT inside the WRITE transaction finds
        no existing row — rather than inventing a second strategy (no ON CONFLICT, no counter, no
        hash of the label). Same reason: the truncated space is small enough that a redraw is the
        honest guard, and doing it under the write txn means the check and the INSERT see the same
        snapshot.

        Scoped to ``user_id`` because that is what the uniqueness constraint is
        (``uq_projects_user_name`` on ``(user_id, name)``) — again mirroring ``create_session``,
        which checks against the constraint it must not violate (there, the ``sessions`` PK).
        HONEST NOTE: ``ScigentConfig.project_dir`` is ``~/.scigent_v2/projects/<name>`` with NO user
        segment, so two users CAN land on one directory. That is unchanged by this design — two
        users who both named a project ``kras`` already shared that directory — and a 24-bit clash
        across users is far rarer than the human collision it replaces. Widening the redraw to a
        global check would not fix the underlying single-tenant path layout, so it is left as the
        pre-existing property it is rather than half-addressed here.
        """
        while True:
            identity = uuid.uuid4().hex[:_PROJECT_ID_LEN]
            # Checked against BOTH namespaces, not just the identity index. A drawn id that happens
            # to equal some existing project's LABEL satisfies every constraint — the label index is
            # over COALESCE(display_name, name), and this row's own label is what enters it, so its
            # `name` never competes there — but it would make the string ambiguous to
            # `_project_id_by_identity_or_label`, which resolves identity OR label. Cheap to avoid at
            # mint time; impossible to fix afterwards without changing an identity (SOFT-3155).
            exists = session.execute(
                text(
                    "SELECT 1 FROM projects WHERE user_id = :uid "
                    "AND (name = :name OR COALESCE(display_name, name) = :name)"
                ),
                {"uid": user_id_int, "name": identity},
            ).first()
            if exists is None:
                return identity

    def _project_label_taken(self, user_id_int: int, label: str) -> bool:
        """True when ``user_id_int`` already has a project whose effective label is ``label``.

        The CONFIRM step both project writers run after catching an ``IntegrityError``, so a unique
        violation is mapped to :class:`ProjectNameConflictError` only when it really is a label
        clash (SOFT-3155 follow-on). Matches the label index's own expression,
        ``COALESCE(display_name, name)``, rather than a constraint NAME — a name check would silently
        stop working the day the index is renamed, whereas this asks the question the caller actually
        cares about. Run OUTSIDE the failed transaction (it is called from the ``except`` arm, after
        ``_session()`` has rolled back), exactly as ``_get_or_create_user`` re-reads after losing a
        race.
        """
        with self._session() as session:
            row = session.execute(
                text("SELECT 1 FROM projects WHERE user_id = :uid AND COALESCE(display_name, name) = :label"),
                {"uid": user_id_int, "label": label},
            ).first()
        return row is not None

    def create_project(self, user_id_int: int, name: str) -> dict[str, Any]:
        """Create a new project LABELLED ``name``. Raises :class:`ProjectNameConflictError` when the
        caller already has a project with that label.

        **``name`` is a LABEL here, not an identity** (SOFT-3155 follow-on). The row's
        ``projects.name`` is an opaque generated id (:meth:`_mint_project_identity`); the string the
        caller passed is stored as ``display_name`` and is the only part of this project a user can
        ever edit. The split exists because ``projects.name`` is load-bearing in three places that
        outlive any single request: it is the filesystem path segment
        ``~/.scigent_v2/projects/<name>/`` (``ScigentConfig.project_dir`` — the project memory card,
        project-scoped skills, curator state, the builtin-write allowlist roots), it is the key of
        the process-wide ``(user name, project name) -> ids`` memo in ``scigent/__init__``, and it is
        ``profile.project_id`` on every live agent. A string doing that job cannot also be a label
        the user retitles on a whim: renaming used to orphan the project's on-disk directory, and
        a NEW project reusing the freed name resolved to the OLD project's id. An identity nobody
        can edit removes the whole class.

        Returns ``{id, name, display_name}`` per the two-key contract on :meth:`list_projects`:
        ``name`` = the minted identity (what path builders and ``resolve_ids`` must use),
        ``display_name`` = the caller's own string (what a UI shows).

        A STRICT create, unlike :meth:`_get_or_create_project` (the idempotent session-init
        path): the CRUD contract omnigent's ``routes/projects.py`` documents 409s a duplicate
        name rather than silently handing back the existing row. The 409 now fires on the LABEL
        index ``UNIQUE(user_id, COALESCE(display_name, name))`` — the identity index is unreachable
        from user input, since the caller no longer supplies the identity — and is confirmed via
        :meth:`_project_label_taken` so an unrelated unique violation is re-raised as itself.

        The label ``'default'`` is RESERVED (:data:`_RESERVED_PROJECT_LABEL`) — see
        :meth:`_reject_reserved_label` for why claiming it used to be unrecoverable.
        """
        name = name.strip()
        if not name:
            raise ValueError("name must not be empty")
        self._reject_reserved_label(name)
        self._reject_label_shadowing_an_identity(user_id_int, name)
        # The mint's own SELECT can only see COMMITTED rows, so two creators drawing the same 6-hex
        # id both find it free and the loser's INSERT violates `uq_projects_user_name`. That is a
        # collision on a value nobody asked for, and the right answer is to draw again — NOT to
        # surface a unique violation the caller cannot act on. (Before the identity split any
        # IntegrityError here was mapped to a 409, which at least didn't 500; the confirm step that
        # made that mapping honest is what exposes this one.) Bounded rather than `while True`: at
        # 24 bits, needing three redraws means something is wrong with the entropy source, and a
        # loop that cannot terminate is worse than an error that says so.
        last_exc: sa_exc.IntegrityError | None = None
        for _ in range(_PROJECT_MINT_ATTEMPTS):
            try:
                with self._session() as session:
                    identity = self._mint_project_identity(session, user_id_int)
                    result = session.execute(
                        text(
                            "INSERT INTO projects(user_id, name, display_name) "
                            "VALUES (:uid, :name, :label) RETURNING id"
                        ),
                        {"uid": user_id_int, "name": identity, "label": name},
                    )
                    new_id = int(result.scalar() or 0)
            except sa_exc.IntegrityError as exc:
                # Ask the question the caller cares about first: a label clash is THEIR problem and
                # retrying would just lose the same race again.
                if self._project_label_taken(user_id_int, name):
                    raise ProjectNameConflictError(name) from exc
                last_exc = exc
                continue
            return {"id": new_id, "name": identity, "display_name": name}
        raise last_exc if last_exc is not None else RuntimeError("project mint exhausted its attempts")

    def _project_identity_taken(self, user_id_int: int, value: str) -> bool:
        """True when ``value`` is already some project's IDENTITY for this user.

        A label may not take a string that is in use as an identity, even when no project currently
        DISPLAYS that string (SOFT-3155 follow-on). The gap is narrow but real: a grandfathered
        project keeps its human ``name`` as its identity, and ``COALESCE(display_name, name)`` puts
        that string in the label namespace only while it has NO label of its own. Relabel it and its
        identity silently leaves the label namespace — at which point ``create_project`` could mint a
        SECOND project labelled with the first one's identity, and the string would then resolve two
        ways: to the old project by identity, to the new one by label.
        :meth:`_project_id_by_identity_or_label` breaks that tie deterministically (identity wins),
        so nothing corrupts — but it hands a caller who meant the new project the old one, which is
        a partition error with no error message. Refusing the label is the cheaper end of the trade:
        the string is genuinely still in use, just not visibly.
        """
        with self._session() as session:
            row = session.execute(
                text("SELECT 1 FROM projects WHERE user_id = :uid AND name = :value"),
                {"uid": user_id_int, "value": value},
            ).first()
        return row is not None

    @staticmethod
    def _user_name(session: Session, user_id_int: int) -> str | None:
        """``users.name`` for an integer id on an already-open session, or None if absent.

        Exists for the project writer that must invalidate ``scigent._PARTITION_IDS``
        (SOFT-3155): that memo is keyed by the string ``(user name, project name)`` pair, and
        :meth:`delete_project` holds only integer ids. Read on the SAME session as the write so the
        name that keys the invalidation is the one the write's own transaction saw.

        It served TWO writers until the identity split (SOFT-3155 follow-on) retired
        :meth:`rename_project`'s invalidation — a rename can no longer retire a memo KEY, because
        the key is the identity and the identity never changes. DELETE still needs it: that retires
        the memo's VALUE (the id genuinely stops existing).
        """
        row = session.execute(text("SELECT name FROM users WHERE id = :uid"), {"uid": user_id_int}).mappings().first()
        return str(row["name"]) if row is not None else None

    @staticmethod
    def _reject_reserved_label(label: str) -> None:
        """Refuse a label that would claim the RESERVED identity ``'default'`` (SOFT-3155 follow-on).

        The default project's identity is the literal string ``'default'`` — never minted, never
        renamed — because roughly thirty call sites hardcode it (``LocalProfile`` defaults, the
        tools/agents registries, the ``SkillsIndex`` singleton) and it must resolve identically
        through both :meth:`get_project_id` (identity) and the label namespace.

        Without this guard the two namespaces could disagree about that one string, and the failure
        was UNRECOVERABLE for the user who hit it. A user whose default project does not exist yet
        (every web user before their first session — ``_default_on_login`` mints the ``users`` row
        and nothing else; only user 1 is seeded) could create a project LABELLED ``'default'``:
        legal, since the label index was empty for them. Their first message then reached
        :meth:`_get_or_create_default_project`, whose adopt branch matches on ``name = 'default'``
        — the IDENTITY — and so matched nothing, and whose INSERT of ``name = 'default'`` then
        collided with their own project's label on ``uq_projects_user_label``. That escapes as a raw
        ``IntegrityError``: every message 500s, forever, and ``DELETE`` of the offending project
        500s too (the route skips the repoint on a missing default, then ``delete_project`` raises
        ``no default project ... cannot reparent``). Nothing told them that renaming it was the way
        out. Pre-split this could not happen — the row they created WAS ``name='default'``, so the
        adopt branch turned it into their protected default.

        Raising :class:`ProjectNameConflictError` (not a new error type) is deliberate: it is
        already mapped to a 409 by the web route, and "you already have a project called that" is
        exactly what a user with a default project has always seen here — the seeded default's own
        label occupies the same index key. This only makes the answer consistent for the user who
        does not have one yet.
        """
        if label == _RESERVED_PROJECT_LABEL:
            raise ProjectNameConflictError(label)

    def _reject_label_shadowing_an_identity(self, user_id_int: int, label: str) -> None:
        """Refuse a label already in use as some project's IDENTITY — see
        :meth:`_project_identity_taken` for the ambiguity this prevents."""
        if self._project_identity_taken(user_id_int, label):
            raise ProjectNameConflictError(label)

    @staticmethod
    def _invalidate_partition_memo(user_name: str | None, project_name: str | None) -> None:
        """Drop ``(user_name, project_name)`` from ``scigent``'s process-wide partition memo.

        ``scigent.resolve_ids`` LRU-caches ``(user name, project name) -> (user_id, project_id)`` for
        every name-keyed resolver (memory snapshot, tool-result cache, skills, curator). The memo
        assumes users/projects are effectively append-only — which :meth:`delete_project` and (at
        the time) ``rename_project`` falsified (SOFT-3155). Before this, ``invalidate_ids`` had ZERO
        production call sites, so a deleted project stayed cached at a dead id, and a rename left
        the OLD name cached at that id: create a new project reusing the freed name and every
        resolver served the OLD project's id — a durable cross-project data bleed, reachable from
        the shipped UI.

        ONE caller remains (SOFT-3155 follow-on): :meth:`delete_project`. Once ``projects.name``
        became an immutable identity, a rename stopped touching the memo key at all, so its
        invalidation was deleted as structurally dead code rather than kept as insurance. The two
        cases were never the same bug wearing different hats: a DELETE retires the memo's VALUE (the
        id stops existing, and no writer can bring it back), while a rename used to retire its KEY
        (the name became free for someone else to claim). Only the first is still possible.

        The import is local, exactly as :func:`_reset_singleton_for_tests` does it: ``scigent/__init__``
        imports :class:`StateDB` for typing, so a module-level import here is circular at load.

        HONEST SCOPE: ``_PARTITION_IDS`` is a PROCESS-LOCAL memo, so this only repairs the process
        that performed the write. A second gateway/worker process that resolved the same name keeps
        its own stale entry until its LRU evicts it or it restarts; nothing here (and nothing in the
        codebase) broadcasts the invalidation. Also exact-string keyed: ``users.name`` is normalised
        to lowercase at write, so a resolver that passed a different casing has a DIFFERENT key that
        this call does not reach. Both are out of scope for the single-process deployment this ships
        into — stated rather than papered over.
        """
        if not user_name or not project_name:
            return
        from scigent import invalidate_ids  # local — scigent/__init__ imports StateDB (circular at module load)

        invalidate_ids(user_name, project_name)

    def rename_project(self, project_id: int, user_id_int: int, name: str) -> dict[str, Any] | None:
        """Relabel an owned project — writes ``display_name`` ONLY. Returns None if absent / not
        owned. Raises :class:`ProjectNameConflictError` when another of the caller's projects
        already carries that label, or :class:`DefaultProjectRenameError` if the target is the
        default project (SOFT-2819) — checked by ``is_default``, not by name, before the UPDATE runs.

        **This no longer touches ``projects.name``** (SOFT-3155 follow-on). That column is the
        project's immutable IDENTITY — the ``~/.scigent_v2/projects/<name>/`` path segment, the
        ``resolve_ids`` memo key, ``profile.project_id`` on every live agent — and is never updated
        after creation for any project, ever. What the user edits is the LABEL. So a rename is now
        a purely cosmetic write: no directory is orphaned, no live agent is repointed, no name is
        freed for anyone else to claim.

        WHAT WAS REMOVED, AND WHY IT IS SAFE TO REMOVE: this method used to capture the OLD name on
        the locking SELECT and, post-commit, drop it from the process-wide partition memo via
        :meth:`_invalidate_partition_memo`. That was the CORRECT fix for the old design — the freed
        name was legal to reuse, so a new project created under it resolved to THIS project's id for
        the process lifetime, a durable cross-project data bleed. Under an immutable identity the
        memo key this method could invalidate is one it never changes, making the call dead code, so
        it is gone rather than kept as decorative insurance. :meth:`delete_project` KEEPS its
        invalidation: a delete retires the memo's VALUE (the id really does stop existing), which no
        identity guarantee can prevent.

        :class:`DefaultProjectRenameError` is likewise now a POLICY choice, not a correctness
        requirement. Its original justification (SOFT-2819) was that renaming ``default`` broke
        ``delete_project``'s by-name reparent lookup and stripped the row's own protection; both
        moved to the immutable ``is_default`` flag, and now the name cannot change at all — so
        relabelling the default is structurally incapable of hurting anything. The refusal stays
        because changing shipped product behaviour is out of scope here, NOT because removing it
        would reintroduce a bug. Anyone deleting this guard is making a product decision, and should
        say so.

        Returns ``{id, name, display_name}`` per the two-key contract on :meth:`list_projects` —
        ``name`` is the UNCHANGED identity (echoed back so a caller that repoints on the response
        can't accidentally pick up the label), ``display_name`` the label just written.

        The label ``'default'`` is RESERVED here too (:meth:`_reject_reserved_label`) — renaming an
        ordinary project onto it would take the identity namespace's one fixed string out from under
        a user whose default project has not been minted yet.
        """
        name = name.strip()
        if not name:
            raise ValueError("name must not be empty")
        self._reject_reserved_label(name)
        self._reject_label_shadowing_an_identity(user_id_int, name)
        try:
            with self._session() as session:
                current = (
                    session.execute(
                        text("SELECT is_default, name FROM projects WHERE id = :pid AND user_id = :uid FOR UPDATE"),
                        {"pid": project_id, "uid": user_id_int},
                    )
                    .mappings()
                    .first()
                )
                if current is None:
                    return None
                if current["is_default"]:
                    raise DefaultProjectRenameError(project_id)
                identity = current["name"]
                row = (
                    session.execute(
                        text(
                            "UPDATE projects SET display_name = :label WHERE id = :pid AND user_id = :uid RETURNING id"
                        ),
                        {"label": name, "pid": project_id, "uid": user_id_int},
                    )
                    .mappings()
                    .first()
                )
        except sa_exc.IntegrityError as exc:
            # The LABEL index (UNIQUE(user_id, COALESCE(display_name, name))) is the only one this
            # statement can violate — it does not write `name`. Confirmed rather than assumed so an
            # unrelated unique violation surfaces as itself; see `_project_label_taken`.
            if self._project_label_taken(user_id_int, name):
                raise ProjectNameConflictError(name) from exc
            raise
        if row is None:
            return None
        return {"id": project_id, "name": identity, "display_name": name}

    # Every (table, column) pair that FKs projects.id (models.py) — grep for
    # `ForeignKey("projects.id")` to keep this in sync if a new one is added. Six are NOT NULL
    # (sessions, skill_usage, user_findings, project_memory, campaigns, tool_result_cache);
    # user_prefs.source_project_id is nullable audit-only provenance but the FK still fires on
    # DELETE for any non-NULL row, so it reparents the same as the rest rather than being missed.
    _PROJECT_FK_COLUMNS = (
        ("sessions", "project_id"),
        ("skill_usage", "project_id"),
        ("user_findings", "project_id"),
        ("project_memory", "project_id"),
        ("campaigns", "project_id"),
        ("tool_result_cache", "project_id"),
        ("user_prefs", "source_project_id"),
    )

    def delete_project(self, project_id: int, user_id_int: int) -> bool:
        """Delete an owned, non-default project, reparenting every dependent row onto the
        caller's ``'default'`` project first.

        Every table in :data:`_PROJECT_FK_COLUMNS` FKs ``projects.id`` (models.py), so a bare
        DELETE would fail on the first dependent row. SCIGENT's membership is NOT NULL by design
        (SOFT-2794) — 'default' is the presentation-layer stand-in for omnigent's nullable
        "unfiled", so reparenting onto it is what "unfile" means here, not a workaround.

        ``session_context_embeddings.project_id`` is reparented too (SOFT-3155), by a SEPARATE
        statement — see the comment on it below for why it is not a member of the FK tuple.

        **The bare UPDATE is not enough for three of those tables** (SOFT-3155). ``user_findings``
        (``UNIQUE(project_id, content_hash)``), ``project_memory``
        (``UNIQUE(user_id, project_id, content_hash)``) and ``skill_usage`` (PRIMARY KEY
        ``(user_id, project_id, root, name)``) all carry a uniqueness constraint that INCLUDES the
        partition, so reparenting a row onto ``default`` collides whenever ``default`` already holds
        the same fact / finding / skill row. ``skill_usage`` collides almost by construction: a
        USER-lane skill is one file visible from every project, so loading it once in ``default`` and
        once here mints two rows differing only in ``project_id``. (Not a BUNDLED one — those are
        read-only and never curated, so both telemetry writers gate on ``root in ("user",
        "project")`` and a bundled skill never produces a row at all.) The collision surfaced as an
        ``IntegrityError`` the web route does not catch
        (it handles only :class:`DefaultProjectDeletionError`) — an HTTP 500, and the project stayed
        undeletable for as long as both rows existed. Each table now gets a COLLISION PRE-PASS that
        resolves the duplicates before the generic reparent runs; see the comments on them.

        Once the delete COMMITS, the ``(user name, project name)`` entry is dropped from the
        process-wide partition memo (:meth:`_invalidate_partition_memo`) — otherwise every
        name-keyed resolver in this process keeps handing out the id of a project that no longer
        exists. That helper documents what the invalidation does and does not cover.

        Returns False if the project doesn't exist / isn't owned by ``user_id_int``.
        Raises :class:`DefaultProjectDeletionError` if the target IS the default project —
        deleting it would leave nothing to reparent future orphans into. Identified by
        ``is_default``, not by name (SOFT-2819) — a rename can no longer break this lookup.
        """
        with self._session() as session:
            row = (
                session.execute(
                    text("SELECT id, is_default, name FROM projects WHERE id = :pid AND user_id = :uid FOR UPDATE"),
                    {"pid": project_id, "uid": user_id_int},
                )
                .mappings()
                .first()
            )
            if row is None:
                return False
            if row["is_default"]:
                raise DefaultProjectDeletionError(project_id)
            project_name = row["name"]
            user_name = self._user_name(session, user_id_int)
            default_row = (
                session.execute(
                    text("SELECT id FROM projects WHERE user_id = :uid AND is_default = true"), {"uid": user_id_int}
                )
                .mappings()
                .first()
            )
            if default_row is None:
                # No default project for this user -- a reparent target must exist before we
                # touch any dependent row. Shouldn't happen post-seed; fail loud rather than orphan rows.
                raise RuntimeError(f"no default project for user {user_id_int}; cannot reparent")
            default_id = int(default_row["id"])
            params = {"new_id": default_id, "old_id": project_id}
            # ---- collision pre-passes (SOFT-3155) ----
            # `_PROJECT_FK_COLUMNS` keeps its meaning ("every pair that FKs projects.id") and the
            # generic loop below still reparents ALL of them, including these three. What changes is
            # that the rows which CANNOT be reparented — a partition-scoped unique key already taken
            # in `default` — are resolved first, so by the time the bare UPDATE runs, nothing is left
            # that can collide. Expressing it as a pre-pass rather than by carving special cases out
            # of the loop keeps ONE reparent statement per table and ONE list of FK pairs to maintain.
            #
            # NOTE the policy here is DELETE, and it has to be: SKIPPING a colliding row — leaving it
            # stamped with `old_id` — is not available to a delete, because every one of these FKs is
            # plain NO ACTION (no ON DELETE clause, see the initial-schema migration), so that row
            # would fail the `DELETE FROM projects` a few lines down — the same 500, just from a
            # different statement. Deleting the duplicate loses nothing: `default` already holds a row
            # with that exact content_hash, and the hash is the dedup identity both tables are keyed
            # on. This whole pre-pass is a DELETION concern only. `move_session_to_project` has no
            # counterpart to it and needs none — it does not re-file facts or findings at all, so it
            # has no partition-scoped unique key to collide on (see there for why).
            session.execute(
                text(
                    """
                    DELETE FROM user_findings AS uf
                     WHERE uf.project_id = :old_id
                       AND EXISTS (SELECT 1 FROM user_findings AS other
                                    WHERE other.project_id = :new_id
                                      AND other.content_hash = uf.content_hash)
                    """
                ),
                params,
            )
            # The dedup key here DOES include user_id (unlike user_findings'), so the EXISTS must
            # match on it too — otherwise a fact of user A's would be dropped because user B happens
            # to hold the same content in `default`.
            session.execute(
                text(
                    """
                    DELETE FROM project_memory AS pm
                     WHERE pm.project_id = :old_id
                       AND EXISTS (SELECT 1 FROM project_memory AS other
                                    WHERE other.user_id = pm.user_id
                                      AND other.project_id = :new_id
                                      AND other.content_hash = pm.content_hash)
                    """
                ),
                params,
            )
            # skill_usage is MERGED, never dropped: unlike a fact or a finding, the colliding row is
            # not a duplicate of the target — it is additive telemetry about the SAME skill gathered
            # in a different project (the curator's step-9 failure-rate denominator among them), and
            # discarding it would silently rewrite history. So: sum the four counters plus
            # failure_count, take the LATEST of the three activity timestamps (PG's GREATEST ignores
            # NULLs, and these columns are all written as CURRENT_TIMESTAMP into a VARCHAR, so the
            # rendering is uniform and lexicographic order IS chronological order — same invariant
            # `recent_user_findings` documents), keep the EARLIEST created_at (first-seen), and fill
            # a missing created_by from the source. `pinned` maxes because a pin is user intent that
            # a merge must not silently revoke; `state`/`archived_at` stay the TARGET's, since those
            # two must agree with each other and the surviving row's lifecycle decision is the live
            # one. `old_id != new_id` is guaranteed by the is_default guard above, so this can never
            # self-join a row onto itself and double its counts.
            session.execute(
                text(
                    """
                    UPDATE skill_usage AS tgt
                       SET use_count = tgt.use_count + src.use_count,
                           view_count = tgt.view_count + src.view_count,
                           patch_count = tgt.patch_count + src.patch_count,
                           load_count = tgt.load_count + src.load_count,
                           failure_count = tgt.failure_count + src.failure_count,
                           last_used_at = GREATEST(tgt.last_used_at, src.last_used_at),
                           last_viewed_at = GREATEST(tgt.last_viewed_at, src.last_viewed_at),
                           last_patched_at = GREATEST(tgt.last_patched_at, src.last_patched_at),
                           created_at = LEAST(tgt.created_at, src.created_at),
                           created_by = COALESCE(tgt.created_by, src.created_by),
                           pinned = GREATEST(tgt.pinned, src.pinned)
                      FROM skill_usage AS src
                     WHERE tgt.project_id = :new_id
                       AND src.project_id = :old_id
                       AND src.user_id = tgt.user_id
                       AND src.root = tgt.root
                       AND src.name = tgt.name
                    """
                ),
                params,
            )
            # Drop the sources whose counts were just folded in. Same predicate as the merge, so a
            # row is deleted only if it was merged; anything with no counterpart in `default` is
            # untouched here and reparented by the generic loop below.
            session.execute(
                text(
                    """
                    DELETE FROM skill_usage AS src
                     WHERE src.project_id = :old_id
                       AND EXISTS (SELECT 1 FROM skill_usage AS tgt
                                    WHERE tgt.user_id = src.user_id
                                      AND tgt.project_id = :new_id
                                      AND tgt.root = src.root
                                      AND tgt.name = src.name)
                    """
                ),
                params,
            )
            # A manual rail position in the deleted project means nothing in `default`: unplace the
            # reparented sessions in THIS transaction (keys only compare within one project), so no
            # caller can observe them in `default` still carrying the old project's keys.
            session.execute(
                text("UPDATE sessions SET sort_key = NULL WHERE project_id = :old_id AND sort_key IS NOT NULL"),
                {"old_id": project_id},
            )
            for table, column in self._PROJECT_FK_COLUMNS:
                session.execute(text(f"UPDATE {table} SET {column} = :new_id WHERE {column} = :old_id"), params)
            # session_context_embeddings.project_id is deliberately NOT in _PROJECT_FK_COLUMNS: that
            # tuple is defined as the pairs that FK projects.id, and this one has no FK (it isn't even
            # declared on the ORM model — it's a hand-managed, denormalized copy of the owning
            # session's project, see store_context_embedding). Because there is no FK, the DELETE
            # below never complained and these rows were simply left stamped with a project id that no
            # longer exists — silent, and invisible to every semantic /recall query afterwards
            # (SOFT-3155). The column holds a project id and nothing else (both writers stamp
            # `sessions.project_id` verbatim, or leave it NULL for a non-searchable row), so matching
            # on the old id is exactly the set of rows scoped to the project being deleted.
            session.execute(
                text("UPDATE session_context_embeddings SET project_id = :new_id WHERE project_id = :old_id"),
                params,
            )
            session.execute(text("DELETE FROM projects WHERE id = :pid"), {"pid": project_id})
        # Outside the block = after the COMMIT: the memo must never be evicted for a delete that
        # then rolled back. A resolver racing us in the window between COMMIT and this call cannot
        # re-poison the memo either — `resolve_ids` caches only a FULLY-resolved partition, and the
        # row it would need is already gone, so it resolves to None and caches nothing.
        self._invalidate_partition_memo(user_name, project_name)
        return True

    # ---------- sessions ----------

    def create_session(
        self,
        *,
        user_id_int: int | None = None,
        project_id_int: int | None = None,
        parent_session_id: str | None = None,
        active_agent_id: str = "scigent_host",
        artifact_dir: str | None = None,
        spawn_kind: str | None = None,
        inherit_context: bool = False,
        worker_effort_pin: str | None = None,
        worker_model_pin: str | None = None,
        initial_runtime_controls: RuntimeControlsInitial | None = None,
        active_dir: str | None = None,
        write_root: str | None = None,
    ) -> str:
        """Mint a new session row. ``parent_session_id`` records spawn LINEAGE; ``spawn_kind``
        records the KIND of that edge ('delegate' | 'fork' | 'detach'; NULL for a root session).

        ``user_id_int``/``project_id_int`` are the OWNER. ``None`` (the default) means "not
        specified", and is resolved in this order (SOFT-2818):

        1. INHERIT the parent row's value, when ``parent_session_id`` is given. A child always
           belongs to whoever owns its parent — a session the initiating user cannot see is a
           bug, and every session-scoped web route is gated on that ownership
           (``_assert_owned``).
        2. Else the single-tenant default ``1`` (the seeded ``local``/``default`` rows) — a ROOT
           session with no lineage to inherit from.

        An EXPLICIT value always wins over inheritance: the sentinel distinguishes "the caller
        omitted this" from "the caller means user 1", which a bare ``= 1`` default could not.
        This is defense in depth, not the primary mechanism — spawn sites are expected to pass
        the owner they resolved (see ``scigent.delegation.spawn._child_profile``); it exists so a
        FUTURE child-minting site cannot silently land its rows in the ``local`` partition.

        ``inherit_context`` (default ``False`` — never inherit unless explicitly opted in) decides,
        ONLY when a parent is given, whether to copy the parent's ``context_id`` tip so this
        session's first delta branches off it — the ``/fork`` DAG behaviour. ``/fork`` passes
        ``True``; ``/detach`` and delegated workers pass ``False`` (lineage only / focused brief —
        they start a FRESH context chain). All non-test call sites pass it explicitly.

        ``active_dir`` / ``write_root`` (code-dev; owner decisions Q1/Q2) are resolved here, the one
        child-minting seam (legacy spawn, fan-out, Q-11, fork and detach all pass through it), by
        ``_resolve_session_dirs``: a root's ``active_dir`` is an existing absolute directory and its
        ``write_root`` defaults to it; a child's ``None`` inherits the parent's values (a fork copies
        both), an explicit child ``active_dir`` must be the parent's current directory or a
        descendant, and an explicit child ``write_root`` may only narrow the parent's. Refusals raise
        :class:`SessionDirectoryError` before any row is written. No depth is stored here:
        ``scigent.delegation.depth`` owns the one depth counter.
        """
        from scigent.model.runtime_controls import validate_initial_runtime_controls

        validated_initial_runtime_controls = (
            validate_initial_runtime_controls(initial_runtime_controls)
            if initial_runtime_controls is not None
            else None
        )
        if validated_initial_runtime_controls is not None and (parent_session_id is not None or spawn_kind is not None):
            raise ValueError("initial_runtime_controls are valid only for a new root session")

        with self._session() as session:
            return self._create_session_in_conn(
                session,
                user_id_int=user_id_int,
                project_id_int=project_id_int,
                parent_session_id=parent_session_id,
                active_agent_id=active_agent_id,
                artifact_dir=artifact_dir,
                spawn_kind=spawn_kind,
                inherit_context=inherit_context,
                worker_effort_pin=worker_effort_pin,
                worker_model_pin=worker_model_pin,
                initial_runtime_controls=validated_initial_runtime_controls,
                active_dir=active_dir,
                write_root=write_root,
            )

    def _create_session_in_conn(
        self,
        session: Session,
        *,
        user_id_int: int | None = None,
        project_id_int: int | None = None,
        parent_session_id: str | None = None,
        active_agent_id: str = "scigent_host",
        artifact_dir: str | None = None,
        spawn_kind: str | None = None,
        inherit_context: bool = False,
        worker_effort_pin: str | None = None,
        worker_model_pin: str | None = None,
        initial_runtime_controls: RuntimeControlsInitial | None = None,
        active_dir: str | None = None,
        write_root: str | None = None,
    ) -> str:
        """:meth:`create_session`'s whole body, on a connection the CALLER owns.

        Extracted so that a caller who must mint a row and something else in ONE transaction can do
        both. Every rule ``create_session`` documents lives here, so the two can never disagree about
        owner inheritance or the id collision redraw. ``create_session`` is now
        exactly "this, in its own transaction".
        """
        from scigent.model.runtime_controls import validate_initial_runtime_controls, worker_runtime_from_pins

        validated_initial_runtime_controls = (
            validate_initial_runtime_controls(initial_runtime_controls)
            if initial_runtime_controls is not None
            else None
        )
        if validated_initial_runtime_controls is not None and (parent_session_id is not None or spawn_kind is not None):
            raise ValueError("initial_runtime_controls are valid only for a new root session")

        if (worker_effort_pin is None) != (worker_model_pin is None):
            raise ValueError("worker_effort_pin and worker_model_pin must be supplied together")
        if worker_effort_pin is not None and worker_model_pin is not None:
            if spawn_kind != "delegate":
                raise ValueError("worker runtime pins are valid only for spawn_kind='delegate'")
            # The database repeats these checks, but validating before the INSERT gives callers a
            # precise failure and preserves the no-row-on-invalid-route invariant.
            worker_runtime_from_pins({"worker_effort_pin": worker_effort_pin, "worker_model_pin": worker_model_pin})

        with self._gateway_owner_mutex:
            gateway_owner_generation = self._gateway_owner_generation

        # SOFT-2818: resolve an OMITTED owner by inheriting the parent's, in the SAME
        # transaction as the INSERT — so the parent cannot be re-owned between the read and
        # the write. Only fills a None; an explicit value is authoritative. A parent id that
        # doesn't resolve leaves the default (the FK on the INSERT is the real guard).
        # The parent row is read whenever there is a parent: owner and runtime-control inheritance use
        # it as before, and the active directory is always inherited or bounded by it.
        parent_row = None
        if parent_session_id is not None:
            owner_row = (
                session.execute(
                    # SELECT * keeps current code compatible with migration tests that
                    # deliberately hold the schema at the previous head. The additive
                    # runtime columns are read with Mapping.get below and therefore
                    # resolve to null when that older row shape does not contain them.
                    text("SELECT * FROM sessions WHERE id = :id"),
                    {"id": parent_session_id},
                )
                .mappings()
                .first()
            )
            if owner_row is not None:
                parent_row = owner_row
                if user_id_int is None:
                    user_id_int = int(owner_row["user_id"])
                if project_id_int is None:
                    project_id_int = int(owner_row["project_id"])
        # No parent to inherit from (a ROOT session), or an unresolvable one → the
        # single-tenant default: the seeded 'local'/'default' rows.
        user_id_int = 1 if user_id_int is None else user_id_int
        project_id_int = 1 if project_id_int is None else project_id_int
        # Code-dev directories: validated before the INSERT, against the parent row read in this
        # same transaction (an unresolvable parent validates like a root; the FK refuses the row).
        dir_values = dict(
            zip(
                ("active_dir", "write_root"),
                _resolve_session_dirs(parent_row, active_dir=active_dir, write_root=write_root),
                strict=True,
            )
        )
        copied_controls = {
            "host_effort_override": None,
            "specialist_effort_override": None,
            "host_model_override": None,
            "specialist_model_override": None,
        }
        if spawn_kind in {"fork", "detach"} and parent_row is not None:
            copied_controls = {key: parent_row.get(key) for key in copied_controls}
        if validated_initial_runtime_controls is not None:
            copied_controls = {
                "host_effort_override": validated_initial_runtime_controls["host_effort"],
                "specialist_effort_override": validated_initial_runtime_controls["specialist_effort"],
                "host_model_override": validated_initial_runtime_controls["host_model"],
                "specialist_model_override": validated_initial_runtime_controls["specialist_model"],
            }
        # Mint a unique short id: redraw on the rare collision so the 32-bit space can
        # never violate the sessions PK.
        while True:
            session_id = uuid.uuid4().hex[:_SESSION_ID_LEN]
            exists = session.execute(text("SELECT 1 FROM sessions WHERE id = :id"), {"id": session_id}).first()
            if exists is None:
                break
        insert_values: dict[str, Any] = {
            "id": session_id,
            "user_id": user_id_int,
            "project_id": project_id_int,
            "parent_session_id": parent_session_id,
            "spawn_kind": spawn_kind,
            "active_agent_id": active_agent_id,
            "artifact_dir": artifact_dir,
            "sort_ns": time.time_ns(),
        }
        runtime_values = {
            **copied_controls,
            "worker_effort_pin": worker_effort_pin,
            "worker_model_pin": worker_model_pin,
        }
        # Keep current code usable while migration tests intentionally hold the database at the
        # prior head: a root whose entire additive runtime payload is null can omit those columns
        # and receive the same null defaults. Any selected/copied/pinned value still names every
        # runtime column explicitly and therefore requires the new migration, as it should.
        if any(value is not None for value in runtime_values.values()):
            insert_values.update(runtime_values)
        # Same rule for the code-dev directories: a non-code row names neither column.
        insert_values.update({key: value for key, value in dir_values.items() if value is not None})
        insert_values["gateway_owner_generation"] = gateway_owner_generation
        columns = tuple(insert_values)
        session.execute(
            text(
                f"INSERT INTO sessions ({', '.join(columns)}) VALUES ({', '.join(f':{column}' for column in columns)})"
            ),
            insert_values,
        )
        if parent_session_id is not None and inherit_context:
            # Fork: inherit the parent's context tip so this session's first delta
            # branches off it — the session_contexts chain is a DAG across forks (j8).
            prow = (
                session.execute(text("SELECT context_id FROM sessions WHERE id = :id"), {"id": parent_session_id})
                .mappings()
                .first()
            )
            if prow is not None and prow["context_id"] is not None:
                session.execute(
                    text("UPDATE sessions SET context_id = :ctx WHERE id = :id"),
                    {"ctx": prow["context_id"], "id": session_id},
                )
        return session_id

    def set_session_artifact_dir(self, session_id: str, artifact_dir: str) -> None:
        """Record the session's artifact dir after the id is minted.

        The dir path derives from the (post-INSERT) session_id, so the kernel sets it
        in a second step rather than at ``create_session`` time. Idempotent.
        """

        with self._session() as session:
            session.execute(
                text("UPDATE sessions SET artifact_dir = :artifact_dir WHERE id = :id"),
                {"artifact_dir": artifact_dir, "id": session_id},
            )

    def set_session_active_dir(self, session_id: str, active_dir: str) -> None:
        """Persist a move of a code session's active directory (``cd``, or a user change from the UI).

        Stores the normalized logical path. Only the spelling is checked here: WHERE a session may
        move is decided before this call (``code_dev.authority`` for ``cd``, owner decision Q2), and
        ``write_root`` is never touched, so a move cannot widen write authority. Raises
        ``LookupError`` for an unknown session and :class:`SessionDirectoryError` for an invalid path
        or a session that has no active directory (a move cannot turn a session into a code session).
        This is the ``PersistFn`` behind ``code_dev.session_dir``."""
        from scigent.code_dev.interfaces import INVALID_PATH
        from scigent.code_dev.workspace.active_dir import make_active_dir

        try:
            logical = make_active_dir(active_dir).logical
        except ValueError:
            raise _dir_refusal(INVALID_PATH, "not_absolute_or_invalid", active_dir, field="active_dir") from None
        with self._session() as session:
            row = (
                session.execute(text("SELECT active_dir FROM sessions WHERE id = :id"), {"id": session_id})
                .mappings()
                .first()
            )
            if row is None:
                raise LookupError(f"no sessions row {session_id!r}")
            if not row["active_dir"]:
                raise _dir_refusal(INVALID_PATH, "not_a_code_session", logical, field="active_dir")
            session.execute(
                text("UPDATE sessions SET active_dir = :dir WHERE id = :id"), {"dir": logical, "id": session_id}
            )

    def set_session_write_root(self, session_id: str, write_root: str) -> None:
        """Set a code session's write root. USER-ONLY: never call this from a tool or model path (the
        model must not widen its own write authority; owner decision Q1).

        ``write_root`` must be an existing absolute directory. A child's must stay inside its
        parent's write root (it only narrows, Q2); a root session's may be any directory the user
        picks. Children are not rewritten: their effective scope is bounded by every ancestor when
        ``code_dev.session_dir`` resolves it. Raises ``LookupError`` for an unknown session and
        :class:`SessionDirectoryError` for a refused directory or a non-code session."""
        from scigent.code_dev.interfaces import INVALID_PATH, OUTSIDE_PARENT_SCOPE
        from scigent.code_dev.workspace.active_dir import is_within, make_active_dir

        picked = _picked_dir(write_root, field="write_root")
        with self._session() as session:
            row = (
                session.execute(
                    text("SELECT active_dir, parent_session_id FROM sessions WHERE id = :id"), {"id": session_id}
                )
                .mappings()
                .first()
            )
            if row is None:
                raise LookupError(f"no sessions row {session_id!r}")
            if not row["active_dir"]:
                raise _dir_refusal(INVALID_PATH, "not_a_code_session", picked.logical, field="write_root")
            parent_id = row["parent_session_id"]
            if parent_id is not None:
                parent = (
                    session.execute(
                        text("SELECT active_dir, write_root FROM sessions WHERE id = :id"), {"id": parent_id}
                    )
                    .mappings()
                    .first()
                )
                if parent is not None and parent["active_dir"]:
                    if not parent["write_root"]:
                        raise _dir_refusal(OUTSIDE_PARENT_SCOPE, "parent_has_no_write_root", picked.logical)
                    parent_root = make_active_dir(parent["write_root"])
                    if not is_within(picked.key, parent_root.key):
                        raise _dir_refusal(
                            OUTSIDE_PARENT_SCOPE, "write_root_widens", picked.logical, parent=parent_root.logical
                        )
            session.execute(
                text("UPDATE sessions SET write_root = :root WHERE id = :id"),
                {"root": picked.logical, "id": session_id},
            )

    def bind_root_session_dir(self, session_id: str, active_dir: str, write_root: str | None = None) -> None:
        """Make a just-created ROOT session a code session: store the directory the user picked at
        creation as its active directory and its write root (``write_root`` defaults to it). USER-ONLY.

        The row is minted before the directory is known (the agent creates it), so this is the one
        step that turns a session into a code session; :meth:`set_session_active_dir` (a move) never
        does. Refused (:class:`SessionDirectoryError`) for a child row (children inherit at creation),
        for a row that already has another directory, and for a directory that does not exist.
        Re-binding the same directory is a no-op. Raises ``LookupError`` for an unknown session."""
        from scigent.code_dev.interfaces import INVALID_PATH
        from scigent.code_dev.workspace.active_dir import make_active_dir

        cur, root = _resolve_session_dirs(None, active_dir=active_dir, write_root=write_root)
        with self._session() as session:
            row = (
                session.execute(
                    text("SELECT active_dir, parent_session_id FROM sessions WHERE id = :id"), {"id": session_id}
                )
                .mappings()
                .first()
            )
            if row is None:
                raise LookupError(f"no sessions row {session_id!r}")
            if row["parent_session_id"] is not None:
                raise _dir_refusal(INVALID_PATH, "not_a_root_session", cur, field="active_dir")
            if row["active_dir"]:
                if make_active_dir(row["active_dir"]).key == make_active_dir(cur).key:
                    return
                raise _dir_refusal(INVALID_PATH, "already_a_code_session", cur, field="active_dir")
            session.execute(
                text("UPDATE sessions SET active_dir = :dir, write_root = :root WHERE id = :id"),
                {"dir": cur, "root": root, "id": session_id},
            )

    def seed_session_title(self, session_id: str, title: str) -> bool:
        """SOFT-2824: seed the session's display name from its FIRST user message — first writer wins.

        The UPDATE is guarded by ``title IS NULL``, so this is idempotent and safe to call on every
        post: only the first call for a session lands, every later one is a no-op. The guard makes this
        method a SEED-ONLY writer — it means "a later message never renames the session", NOT "the title
        is immortal". Upstream omnigent seeds the same way and then upgrades the title out of band (a
        background semantic-title pass, or a user rename), each via a compare-and-swap that overwrites
        only when the stored title still equals the seed. Porting either is additive: it wants its own
        ``WHERE title = :expected`` method beside this one, not a loosening of this guard. Returns True
        when this call seeded the title, False when the row already had one (or the id doesn't exist).
        """

        with self._session() as session:
            row = session.execute(
                text("UPDATE sessions SET title = :title WHERE id = :sid AND title IS NULL RETURNING id"),
                {"title": title, "sid": session_id},
            ).first()
        return row is not None

    def set_worker_sdk_session_id(self, session_id: str, sdk_session_id: str) -> None:
        """Record the Claude Code SDK session id the worker returned for this SCIGENT session.

        h3 PR1 (SOFT-1514): the worker's per-call SDK ``session_id`` (``ProviderResponse.raw``) is
        captured by the kernel and persisted here so a later phase can resume/fork the session after
        a restart. Idempotent; mirrors ``set_session_artifact_dir``.
        """

        with self._session() as session:
            session.execute(
                text("UPDATE sessions SET worker_sdk_session_id = :sdk_session_id WHERE id = :id"),
                {"sdk_session_id": sdk_session_id, "id": session_id},
            )

    def set_delegate_runtime(self, session_id: str, runtime: dict[str, Any]) -> None:
        """SOFT-2378 / SOFT-2464 (durable): persist a delegate child's spawn-time runtime state so a
        COLD rehydrate (LRU miss / fresh process / ``/switch``) can RESTORE it instead of resetting to
        host defaults. ``runtime`` is JSON-serialized into ``sessions.delegate_runtime``; expected keys:
        ``tool_grant`` (list[str] | None), ``brief`` (str), ``bg_review_enabled`` (bool),
        ``worker_model_override`` (str | None) and ``child_iteration_cap`` (int).
        Written once at spawn, after the child's fields are set. Idempotent; mirrors
        ``set_worker_sdk_session_id``.

        A ``tool_grant`` of ``[]`` ("resolved to empty") is stored verbatim and is DISTINCT from a NULL
        column ("absent" — legacy row, stays fail-closed): the restore path keys on the column, not on
        list truthiness (SOFT-2378).
        """

        with self._session() as session:
            session.execute(
                text("UPDATE sessions SET delegate_runtime = :runtime WHERE id = :id"),
                {"runtime": json.dumps(runtime), "id": session_id},
            )

    def merge_delegate_runtime(self, session_id: str, patch: Mapping[str, Any]) -> None:
        """Merge ``patch``'s top-level keys into ``sessions.delegate_runtime`` under a row lock.

        The read-merge-write of :meth:`set_delegate_runtime` is safe only with one writer; this
        holds ``FOR UPDATE`` across the read and the write so concurrent patchers (the fan-out
        bridge stamping ``fanout_state`` while a spawn path writes its keys) never lose a key.
        A NULL or unparseable column is treated as ``{}``. A missing row is a no-op.
        """
        with self._session() as session:
            row = session.execute(
                text("SELECT delegate_runtime FROM sessions WHERE id = :id FOR UPDATE"),
                {"id": session_id},
            ).first()
            if row is None:
                return
            try:
                current = json.loads(row[0]) if row[0] else {}
            except ValueError:
                current = {}
            if not isinstance(current, dict):
                current = {}
            current.update(patch)
            session.execute(
                text("UPDATE sessions SET delegate_runtime = :runtime WHERE id = :id"),
                {"runtime": json.dumps(current), "id": session_id},
            )

    # ---------- worker_processes (wave 2; plan §3.1, WAVE2_INTERFACES.md §3.3) ----------

    _WORKER_PROCESS_KINDS = frozenset({"host", "fanout"})

    def record_worker_process(
        self,
        *,
        kind: Literal["host", "fanout"],
        session_id: str,
        sdk_session_id: str | None,
        pid: int,
        create_time: float,
        owner_generation: str,
    ) -> int:
        """Record one persistent CLI process this server spawned (``state='live'``); returns its row id.

        Called by ``LiveSession.spawn`` (host) and ``FanoutSession.start`` (B) only when
        ``SCIGENT_PERSISTENT_SESSIONS`` / ``SCIGENT_FANOUT_MODE`` is on."""
        if kind not in self._WORKER_PROCESS_KINDS:
            raise ValueError(f"unknown worker process kind {kind!r}")
        with self._session() as session:
            row = session.execute(
                text(
                    "INSERT INTO worker_processes"
                    "(kind, session_id, sdk_session_id, pid, create_time, owner_generation, state) "
                    "VALUES (:kind, :session_id, :sdk_session_id, :pid, :create_time, :owner_generation, 'live') "
                    "RETURNING id"
                ),
                {
                    "kind": kind,
                    "session_id": session_id,
                    "sdk_session_id": sdk_session_id,
                    "pid": int(pid),
                    "create_time": float(create_time),
                    "owner_generation": owner_generation,
                },
            ).first()
        return int(row[0])

    def update_worker_process(self, row_id: int, *, state: str, sdk_session_id: str | None = None) -> None:
        """Move a process row to ``state`` (``closed`` / ``recycled`` / ``crashed`` / ``killed``…);
        ``sdk_session_id`` is updated only when given (the CLI reports it after ``init``)."""
        if not isinstance(state, str) or not state:
            raise ValueError("worker process state must be a non-empty string")
        with self._session() as session:
            session.execute(
                text(
                    "UPDATE worker_processes SET state = :state, "
                    "sdk_session_id = COALESCE(:sdk_session_id, sdk_session_id), "
                    "updated_at = CAST(CURRENT_TIMESTAMP AS VARCHAR) WHERE id = :id"
                ),
                {"id": int(row_id), "state": state, "sdk_session_id": sdk_session_id},
            )

    def live_worker_processes(self, *, exclude_generation: str) -> list[dict[str, Any]]:
        """Every ``state='live'`` row NOT spawned by ``exclude_generation`` (the current server): what a
        boot reconcile must verify (``pid`` + ``create_time``) and kill. Oldest first."""
        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        "SELECT id, kind, session_id, sdk_session_id, pid, create_time, owner_generation, state "
                        "FROM worker_processes WHERE state = 'live' AND owner_generation <> :generation "
                        "ORDER BY id"
                    ),
                    {"generation": exclude_generation},
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    # ---------- fork primitive (plan §3.0; scigent.sessions.fork) ----------

    #: Fork modes that mint a ``sessions`` row. ``delegation``/``context`` forks are internal (their
    #: children are parented to the host) and ``recovery`` relinks the SAME row — see
    #: ``scigent.sessions.fork.POLICIES``.
    _ROW_MINTING_FORK_MODES = frozenset({"branch"})

    def fork_state_inputs(self, session_id: str, *, as_of_message_id: int | None = None) -> Any:
        """The source's complex state a fork must REPRESENT rather than copy, read in one snapshot.

        Returns ``scigent.sessions.fork.ComplexStateInputs``: the ``spawn_kind='delegate'`` children
        (``{id, status}``, oldest first).

        ``as_of_message_id`` (the fork's cut) limits children to those started at or before that
        message's ``created_at`` -- a child the source spawned AFTER the cut is not part of the fork's
        history.
        """
        from scigent.sessions.fork import ComplexStateInputs

        cut_sql = ""
        child_params: dict[str, Any] = {"sid": session_id}
        if as_of_message_id is not None:
            cut_sql = " AND started_at <= (SELECT m.created_at FROM messages m WHERE m.id = :cut)"
            child_params["cut"] = int(as_of_message_id)
        with self._session() as session:
            children = [
                dict(r)
                for r in session.execute(
                    text(
                        "SELECT id, status FROM sessions WHERE parent_session_id = :sid "
                        f"AND spawn_kind = 'delegate'{cut_sql} ORDER BY sort_ns NULLS FIRST, id"
                    ),
                    child_params,
                ).mappings()
            ]
        return ComplexStateInputs(children=tuple(children))

    def create_fork_session(
        self,
        source_session_id: str,
        *,
        fork_mode: str,
        forked_at_message_uuid: str | None,
        message_watermark: int | None,
        worker_sdk_session_id: str | None,
        fork_state: Mapping[str, Any],
        active_agent_id: str,
    ) -> str:
        """Mint a plan-§3.0 fork of ``source_session_id``: the row, its fork columns and its transcript
        prefix, in ONE transaction (a fork row without its transcript is never visible).

        * ``spawn_kind='fork'``, ``parent_session_id`` = the source (that IS ``forked_from``).
        * A FRESH context chain (``inherit_context=False``): the source's summary tip may describe
          turns after the cut, so sharing it would leak post-cut content into the fork.
        * Transcript: the source's ``session_messages`` join rows with ``message_id <=
          message_watermark`` (``None`` = all), shared content rows, never duplicated.
        * Ledger: the source's ``session_ledger_nodes`` anchored at or before the watermark, plus their
          ancestors, are copied (same node ids, current status); ``ledger_revision`` = the count.
        * No child rows are written: ``fork_state`` REFERENCES them in the source (stubs), so the
          fork has nothing it could re-dispatch.
        * ``last_turn_id`` = the cloned prefix's high-water, so the fork's counter stays inside its cut.
        * Code-dev: ``active_dir`` and ``write_root`` are copied from the source by
          ``create_session``'s child inheritance (both ``None`` here = inherit).

        Raises ``ValueError`` for a mode that does not mint rows.
        """
        if fork_mode not in self._ROW_MINTING_FORK_MODES:
            raise ValueError(f"fork_mode {fork_mode!r} does not mint a sessions row")
        with self._session() as session:
            fork_id = self._create_session_in_conn(
                session,
                parent_session_id=source_session_id,
                spawn_kind="fork",
                inherit_context=False,
                active_agent_id=active_agent_id,
            )
            session.execute(
                text(
                    "UPDATE sessions SET fork_mode = :mode, forked_at_message_uuid = :uuid, "
                    "fork_state = :state, worker_sdk_session_id = :worker WHERE id = :id"
                ),
                {
                    "mode": fork_mode,
                    "uuid": forked_at_message_uuid,
                    "state": json.dumps(dict(fork_state), sort_keys=True),
                    "worker": worker_sdk_session_id,
                    "id": fork_id,
                },
            )
            self._clone_join_rows_in_conn(
                session,
                src_session_id=source_session_id,
                dst_session_id=fork_id,
                max_message_id=message_watermark,
            )
            # The always-present ledger: the prefix up to the cut plus its ancestors (SESSION_LEDGER.md s2).
            self._copy_ledger_prefix_in_conn(
                session,
                src_session_id=source_session_id,
                dst_session_id=fork_id,
                max_message_id=message_watermark,
            )
            session.execute(
                text(
                    "UPDATE sessions SET last_turn_id = ("
                    "SELECT COALESCE(MAX(m.turn_id), 0) FROM session_messages sm "
                    "JOIN messages m ON m.id = sm.message_id WHERE sm.session_id = :id) WHERE id = :id"
                ),
                {"id": fork_id},
            )
        return fork_id

    def get_fork_info(self, session_id: str) -> dict[str, Any] | None:
        """``{forked_from_session_id, fork_mode, forked_at_message_uuid, fork_state}`` for a plan-§3.0
        fork row; None for any other row (including a legacy ``/fork`` with no ``fork_mode``)."""
        with self._session() as session:
            row = (
                session.execute(
                    text(
                        "SELECT parent_session_id, fork_mode, forked_at_message_uuid, fork_state "
                        "FROM sessions WHERE id = :id AND spawn_kind = 'fork' AND fork_mode IS NOT NULL"
                    ),
                    {"id": session_id},
                )
                .mappings()
                .first()
            )
        if row is None:
            return None
        return {
            "forked_from_session_id": row["parent_session_id"],
            "fork_mode": row["fork_mode"],
            "forked_at_message_uuid": row["forked_at_message_uuid"],
            "fork_state": json.loads(row["fork_state"]) if row["fork_state"] else None,
        }

    def relink_worker_session_for_recovery(
        self, session_id: str, *, expected_sdk_session_id: str, new_sdk_session_id: str
    ) -> bool:
        """``recovery`` fork: swap the row's worker CLI session from ``expected`` to ``new``, by
        compare-and-swap. False (nothing written) when the link is no longer ``expected``."""
        with self._session() as session:
            row = session.execute(
                text(
                    "UPDATE sessions SET worker_sdk_session_id = :new "
                    "WHERE id = :id AND worker_sdk_session_id = :expected RETURNING id"
                ),
                {"new": new_sdk_session_id, "id": session_id, "expected": expected_sdk_session_id},
            ).first()
        return row is not None

    def set_last_turn_id(self, session_id: str, last_turn_id: int) -> None:
        """Persist the session's ``_turn_id`` high-water mark — the durable resume point so a rehydrated
        session continues the turn counter without reusing ids (its messages turn into the turn_id=-1
        loaded layer on chain resume, so the messages table can't supply it). Written per-turn by
        ``ScigentAgent._persist`` and seeded at fork; monotonic, so a plain UPDATE is fine."""

        with self._session() as session:
            session.execute(
                text("UPDATE sessions SET last_turn_id = :last_turn_id WHERE id = :id"),
                {"last_turn_id": int(last_turn_id), "id": session_id},
            )

    def set_session_outcome(
        self,
        session_id: str,
        *,
        status: str,
        exit_reason: str | None,
        iterations_used: int | None = None,
        ended_at: str | None = None,
    ) -> bool:
        """Stamp a session's terminal outcome (h7, SOFT-1514). Returns whether the row was updated.

        CHILDREN ONLY — never call on the long-lived host REPL session (it survives many
        turns; marking it terminal would corrupt the tree's host node + resume). ``ended_at``
        defaults to ``CAST(CURRENT_TIMESTAMP AS VARCHAR)`` when None.

        DL-3: a compare-and-set on a NON-terminal current status (:data:`SESSION_TERMINAL_STATUSES`).
        The first terminal outcome wins: a background child the rail reaped as ``timeout`` keeps
        running until its stop lands, and its late ``completed`` must not overwrite the reap. Every
        legitimate re-drive re-enters from a non-terminal status (``interrupted`` for resume,
        ``awaiting_background`` for a wake), so no caller needs to re-stamp a terminal row.
        """

        with self._session() as session:
            # CAST(CURRENT_TIMESTAMP AS VARCHAR) — PG unifies the COALESCE arms as timestamptz
            # otherwise and re-serialises the string param with a ``+00`` suffix, breaking the
            # string equality contract the callers rely on (see the scigent_dev coding rules).
            result = session.execute(
                text(
                    "UPDATE sessions SET status = :status, exit_reason = :exit_reason, "
                    "iterations_used = :iterations_used, "
                    "ended_at = COALESCE(:ended_at, CAST(CURRENT_TIMESTAMP AS VARCHAR)) "
                    f"WHERE id = :id AND {_NONTERMINAL_STATUS_PREDICATE}"
                ),
                {
                    "status": status,
                    "exit_reason": exit_reason,
                    "iterations_used": iterations_used,
                    "ended_at": ended_at,
                    "id": session_id,
                },
            )
            return result.rowcount == 1

    def list_child_sessions(
        self, parent_session_id: str, *, spawn_kind: str | None = None, since: str | None = None
    ) -> list[dict[str, Any]]:
        """Direct children of a session (h7 lineage walk), oldest first.

        ``spawn_kind`` (e.g. ``'delegate'``) narrows to children spawned via that edge kind —
        the delegation walks pass ``'delegate'`` so /fork + /detach lineage never shows up as a
        delegated worker. Default ``None`` returns ALL lineage children (any spawn_kind).

        ``since`` (a ``now_str()`` string) narrows to children with ``started_at >= :since`` — the
        turn-scoped SOFT-1967 live delegation panel passes the turn-start stamp so only children
        spawned this turn render. Default ``None`` = all lineage children (the ``scigent delegation
        tree`` full-history path)."""

        sql = "SELECT * FROM sessions WHERE parent_session_id = :parent_session_id"
        params: dict[str, Any] = {"parent_session_id": parent_session_id}
        if spawn_kind is not None:
            sql += " AND spawn_kind = :spawn_kind"
            params["spawn_kind"] = spawn_kind
        if since is not None:
            sql += " AND started_at >= :since"
            params["since"] = since
        sql += " ORDER BY started_at ASC, sort_ns ASC"
        with self._session() as session:
            rows = session.execute(text(sql), params).mappings().all()
        return [dict(r) for r in rows]

    def background_activity(self, session_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        """This session's background activity — its delegate children + local script runs — as
        transport-neutral, ``kind``-tagged (``"delegate"`` / ``"local_script"``) rows, newest-first,
        capped at ``limit``. Pure read (composes :meth:`list_child_sessions` + :meth:`list_local_script_runs`).

        The single read model behind BOTH the web Agents panel (via ``ScigentGateway.background_activity`` →
        ``scigent/delegation/child_sessions.py``) and the ``list_background_activity`` agent tool
        (``scigent/tools/background_activity.py``) — each consumer applies its own presentation shape on top."""
        delegates = [{**row, "kind": "delegate"} for row in self.list_child_sessions(session_id, spawn_kind="delegate")]
        local_scripts = [
            {
                "kind": "local_script",
                "run_id": row["run_id"],
                "session_id": row["session_id"],
                "source_display_path": row["source_display_path"],
                "status": row["status"],
                "busy": row["status"] in LOCAL_SCRIPT_NONTERMINAL_STATUSES,
                "submitted_at": row["submitted_at"],
                "terminated_at": row.get("terminated_at"),
                "output_dir": row["output_dir"],
                "error": (row.get("error") or "")[:500] or None,
            }
            for row in self.list_local_script_runs(session_id=session_id, limit=limit)
        ]
        return sorted(delegates + local_scripts, key=_activity_timestamp, reverse=True)[:limit]

    def latest_session_with_children(self, user_id_int: int) -> str | None:
        """Most recent session OWNED BY ``user_id_int`` that has >=1 DELEGATED child — the default
        root for ``scigent delegation tree``. Only ``spawn_kind='delegate'`` children count: a session
        merely /fork'd or /detach'd from is not a delegating host and must not be picked as the tree
        root. Scoped to the user so the default root never crosses into another user's tree."""

        with self._session() as session:
            row = session.execute(
                text(
                    "SELECT p.id FROM sessions p WHERE p.user_id = :uid AND EXISTS "
                    "(SELECT 1 FROM sessions c WHERE c.parent_session_id = p.id AND c.spawn_kind = 'delegate') "
                    "ORDER BY p.started_at DESC, p.sort_ns DESC LIMIT 1"
                ),
                {"uid": user_id_int},
            ).first()
        return row[0] if row else None

    def now_str(self) -> str:
        """The DB server's current timestamp as a varchar, lexicographically comparable to ``sessions.started_at``.

        ``started_at`` is written by the ``CURRENT_TIMESTAMP`` server default, so a turn-start stamp for the
        ``started_at >= :since`` filter (SOFT-1967 live delegation panel) MUST come from the same server clock
        and format. ``CAST(... AS VARCHAR)`` yields ``YYYY-MM-DD HH:MM:SS.ffffff+00`` — a prefix-comparable
        match against ``started_at`` (same implicit ``timestamptz -> varchar`` cast, as in set_session_outcome)."""
        with self._session() as session:
            return session.execute(text("SELECT CAST(CURRENT_TIMESTAMP AS VARCHAR)")).scalar_one()

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._session() as session:
            row = session.execute(text("SELECT * FROM sessions WHERE id = :id"), {"id": session_id}).mappings().first()
        return dict(row) if row else None

    def get_runtime_control_host(self, session_id: str) -> dict[str, Any]:
        """Return the top-level non-delegate row controlling a specialist dispatch.

        Fork and detach edges are independent roots for this purpose. Only a contiguous chain of
        ``spawn_kind='delegate'`` rows is walked upward.
        """

        seen: set[str] = set()
        current = session_id
        while True:
            if current in seen:
                raise RuntimeError(f"cycle in delegate session ancestry at {current!r}")
            seen.add(current)
            row = self.get_session(current)
            if row is None:
                raise LookupError(f"no sessions row for runtime-control ancestry node {current!r}")
            if row.get("spawn_kind") != "delegate":
                return row
            parent = row.get("parent_session_id")
            if not isinstance(parent, str) or not parent:
                raise RuntimeError(f"delegate session {current!r} has no parent runtime-control host")
            current = parent

    def update_session_runtime_controls(
        self,
        session_id: str,
        update: RuntimeControlsUpdate,
    ) -> dict[str, Any] | None:
        """Atomically validate and persist a partial root-control update."""

        from scigent.model.runtime_controls import validate_runtime_controls_update

        validated = validate_runtime_controls_update(update)
        columns = {
            "host_effort": "host_effort_override",
            "specialist_effort": "specialist_effort_override",
            "host_model": "host_model_override",
            "specialist_model": "specialist_model_override",
        }
        assignments = ", ".join(f"{columns[key]} = :{key}" for key in validated)
        params: dict[str, Any] = {**validated, "session_id": session_id}
        with self._session() as session:
            row = (
                session.execute(
                    text(f"UPDATE sessions SET {assignments} WHERE id = :session_id RETURNING *"),
                    params,
                )
                .mappings()
                .first()
            )
        return dict(row) if row is not None else None

    @staticmethod
    def _delegate_tree_ids(session: Session, session_id: str, user_id_int: int) -> list[str]:
        """The shared SELECT behind :meth:`delegate_tree_ids` and :meth:`move_session_to_project`,
        run on an already-open session. ONE definition of tree membership so the ids a caller locks
        cannot differ from the ids the move writes. Empty when the session row doesn't exist or
        isn't owned by ``user_id_int``.

        **Machine edges only** (``spawn_kind IN`` :data:`_MOVE_FOLLOWS_SPAWN_KINDS` — ``delegate``,
        as :meth:`list_child_sessions` documents for every delegation walk, plus ``reviewer``):
        ``/fork`` and ``/detach`` record a parent edge for sessions that are otherwise INDEPENDENT,
        and silently re-filing a user's fork because they moved the session it was forked from is a
        move they never asked for. A machine child is the exact opposite — the parent minted it, and
        copied its own ``project_id`` onto it because the row needed one.

        **NAME NOTE.** The membership is now WIDER than both names say (SOFT-3155): reviewer waves
        travel too. The names are kept anyway — :meth:`delegate_tree_ids` is the public read the web
        PATCH route locks with, and its ``StateDB``-level rename would have to land in the same
        change as the route, the gateway docstrings and the tests that quote it. Read both names as
        "the machine tree"; this docstring is the authority on what is in it.

        **Why ``reviewer`` is in the set.** ``review/completion_cycle.py``'s ``_ensure_wave`` mints
        ONE ``spawn_kind='reviewer'`` row per completion cycle, ``parent_session_id`` = the session
        that delegated the work, ``project_id`` = ``int(parent["project_id"])``. Under the old
        ``= 'delegate'`` predicate that row was in neither the locked nor the moved set, so every
        cycle a session ran BEFORE it was filed stayed in the source project permanently while every
        cycle it ran after landed in the new one — one host's waves split across two folders by mint
        date, with nothing to converge them. Nothing partition-scoped is READ for such a row TODAY
        (it runs no turn, holds no contexts — ``inherit_context=False`` — and its denial audit is
        written under the PARENT id, which is what ``count_reviewer_denials`` scopes on), so the
        damage is a stale stamp rather than a broken read. It travels anyway because
        :meth:`delete_project` ALREADY carries these rows — it repoints every session in the project,
        reviewer waves included — and two writers of one column disagreeing about whether a wave's
        project follows its host is precisely how the next reader of it gets it wrong.

        Widening the set widens what the PATCH route LOCKS, which is what turns a busy tree into a
        409 — but not measurably: a reviewer row never runs a turn, so it is never counted by
        ``has_in_flight_run`` and its ``lock_for`` RLock (``setdefault``-created on demand) is only
        ever taken by this route, i.e. always free. ``repoint_project`` skips it as well, since a
        wave is never resident in the gateway LRU. One free lock acquisition, and nothing else.

        ``UNION`` (not ``UNION ALL``) is the cycle guard — a corrupt parent chain stops adding rows
        and the recursion terminates. There is no depth cap: the CTE walks the REAL tree in the DB,
        including sessions that are not resident, so it cannot silently truncate a deep tree the way
        a bounded in-memory chain walk could.
        """
        rows = session.execute(
            text(
                "WITH RECURSIVE tree(id) AS ("
                "  SELECT id FROM sessions WHERE id = :sid AND user_id = :uid"
                "  UNION"
                "  SELECT c.id FROM sessions c JOIN tree t ON c.parent_session_id = t.id"
                "   WHERE c.spawn_kind IN :kinds AND c.user_id = :uid"
                ") SELECT id FROM tree"
            ).bindparams(bindparam("kinds", expanding=True)),
            # Sorted only so the emitted SQL is stable across processes (a frozenset's iteration
            # order is not); ``IN`` does not care.
            {"sid": session_id, "uid": user_id_int, "kinds": sorted(_MOVE_FOLLOWS_SPAWN_KINDS)},
        ).all()
        if not rows:
            return []
        # Root first: callers lock / repoint / compensate the moved session before its descendants.
        return [session_id] + [r[0] for r in rows if r[0] != session_id]

    def delegate_tree_ids(self, session_id: str, user_id_int: int) -> list[str]:
        """``session_id`` plus every MACHINE descendant of it — delegate workers AND reviewer waves
        (:data:`_MOVE_FOLLOWS_SPAWN_KINDS`) — root first, exactly the ids
        :meth:`move_session_to_project` would write. The name is narrower than the membership; see
        the NAME NOTE on :meth:`_delegate_tree_ids`.

        Exists so a caller can act on the whole tree BEFORE the write. The web PATCH route acquires
        every member's turn lock (non-blocking) first: those locks cover turn-driven work, while its
        in-flight registry check inside the locks covers background ``run_conversation`` calls that
        hold no turn lock. Together they refuse a busy tree with NOTHING written. After such a run
        leaves the registry, ``retain_completed_delegate`` takes the same turn lock and drops the
        warm object if its partition no longer matches the row, covering the completion tail.
        Ordering it the other way round left a real gap: a mid-turn child could spawn a grandchild
        whose ``_child_profile`` read the already-moved parent row, so the newborn was filed into the
        new project and then survived compensation, which knows only the rows the move itself touched.

        See :meth:`_delegate_tree_ids` for the membership rules (machine edges only, cycle-guarded,
        no depth cap). Empty when the session doesn't exist or isn't owned by ``user_id_int``.
        """
        with self._session() as session:
            return self._delegate_tree_ids(session, session_id, user_id_int)

    def session_ids_in_project(self, project_id: int, user_id_int: int) -> list[str]:
        """Every session id owned by ``user_id_int`` and filed in ``project_id``. Empty when the
        project holds none / isn't the caller's.

        The delete route's counterpart to :meth:`delegate_tree_ids` (SOFT-3155). ``DELETE
        /v1/projects/{id}`` rewrites the partition of every session in the project — reparenting the
        sessions, their embeddings, and the project's own facts, findings and campaigns onto
        ``default``. It reaches WIDER than the PATCH move does (a move leaves knowledge rows in the
        project that recorded them; a delete cannot, because that project is about to stop existing —
        see :meth:`move_session_to_project`), but it is the same class of write and needs the same
        protection: take every affected session's turn lock and check the in-flight registry inside
        those locks FIRST, so a busy project is refused with NOTHING written rather than having rows
        moved out from under a running turn. This is the read that names the set to lock.

        Ownership-scoped like its neighbours (``AND user_id``): the route's own check is the primary
        gate, this is defense in depth, and it also means the returned ids are safe to hand to a lock
        acquirer without a second ownership pass. Ordered by id for a STABLE lock-acquisition order —
        two concurrent deletes (or a delete racing a move) that take the same locks in the same order
        cannot deadlock on each other.
        """
        with self._session() as session:
            rows = session.execute(
                text("SELECT id FROM sessions WHERE project_id = :pid AND user_id = :uid ORDER BY id"),
                {"pid": project_id, "uid": user_id_int},
            ).all()
        return [r[0] for r in rows]

    def move_session_to_project(self, session_id: str, project_id: int, user_id_int: int) -> dict[str, Any] | None:
        """File ``session_id`` AND its machine subtree — delegate workers and reviewer waves — into
        ``project_id``.

        Returns ``{id, project_id, project_name, project_display_name, moved, previous}`` —
        ``project_name`` is the target project's immutable IDENTITY (``projects.name``) and
        ``project_display_name`` its user-facing label (SOFT-3155 follow-on); the caller repoints
        live agents off the IDENTITY and renders the label. ``moved`` is every session id
        written (the root first, then its machine descendants), ``previous`` maps each of those ids
        to the ``project_id`` it held before, which is what a caller needs to compensate the write
        (see the web PATCH route). ``None`` if the target project doesn't exist / isn't owned by
        ``user_id_int`` (checked FIRST — a session can't be filed into a project the caller can't
        see) or the session itself isn't owned by ``user_id_int`` (the ``AND user_id`` guard on the
        recursive term's anchor; the route's own ``_assert_owned`` already checks session ownership
        by identity string before this is called, so this is defense in depth, not the primary gate
        — mirrors ``rename_project``'s ownership-scoped ``UPDATE ... RETURNING``).

        **The subtree moves too, in the same statement.** A delegate tree is ONE partition: the
        gateway repoints resident descendants in memory, but memory alone is discarded on the first
        LRU eviction (``_pick_eviction_victim`` evicts the oldest DELEGATE first — precisely these
        agents) or on restart, because ``_make_agent`` sources a rehydrate's partition from the
        session's OWN row. Writing only the root row made every move last exactly until the next
        eviction, with the woken child then writing its result memory into the old project.

        A completion-review WAVE (``spawn_kind='reviewer'``) is in that partition for the same
        reason and travels too (SOFT-3155) — it is minted by the host with the host's ``project_id``
        copied onto it, so leaving it behind straddles one logical unit across two projects and
        splits a host's waves by mint date. :meth:`_delegate_tree_ids` carries the full argument,
        including what a wave does and does not cost the locking caller.

        Membership is :meth:`_delegate_tree_ids` — the SAME select :meth:`delegate_tree_ids` gives
        the caller to lock with, so the locked set and the written set cannot diverge (machine edges
        only, cycle-guarded, no depth cap; see there).

        **The embedding partition moves too** (SOFT-3155). ``session_context_embeddings.project_id``
        is a DENORMALIZED copy of the owning session's project stamped at embed time
        (:meth:`store_context_embedding` / :meth:`update_embedding_row`) so the pgvector KNN can scope
        without joining ``sessions``. It has NO foreign key, so nothing failed loudly when a move left
        it behind: ``/recall``'s lexical channel (:meth:`_lexical_candidates`, which joins ``sessions``)
        followed the move while its semantic channel (:meth:`_semantic_candidates`, which filters
        ``e.project_id``) stayed frozen — the old project kept surfacing the moved session's sentences
        forever, the new one had no semantic recall of it, and contexts embedded AFTER the move split
        the session across two partitions. So the same block re-stamps the embedding rows of every
        session the sessions UPDATE actually wrote.

        **KNOWLEDGE ROWS DO NOT MOVE. ``session_id`` IS PROVENANCE, NOT OWNERSHIP** (SOFT-3155,
        reverted after review — do not restore it). An earlier cut of this change also re-filed
        ``project_memory``, ``user_findings`` and ``campaigns`` onto the target, attributing each row
        by the ``session_id`` it carries (directly, or through ``campaign_iterations`` for a
        campaign). That read the column backwards. ``session_id`` on a knowledge row is a CATALOGUE
        REFERENCE — it records which session happened to write the row, and it is fine for it to keep
        pointing at a session that now lives elsewhere. ``project_id`` is the different thing: it is
        the partition the row is READ by, and every one of those readers is project-wide, not
        session-wide. ``_visibility_clause`` serves a ``project_memory`` row to EVERY session in the
        project (the per-turn ``<memory-context>`` injection among them), and
        :meth:`recent_user_findings` folds the project's findings into the L3 digest of every system
        prompt written in it.

        So a fact or a finding recorded while working in project A is **A's knowledge**, not the
        writing session's property. Carrying it out on a move deleted knowledge from A that A's OTHER
        sessions were still being served — the user files one session into a different folder and the
        rest of the folder quietly forgets things — which is a regression a move must never cause,
        and is strictly worse than the stale stamp it was trying to fix. The rule, stated once for
        the next reader: **a knowledge row belongs to the project it was recorded in and stays there;
        only rows that ARE the moved session's own context follow the session.** The embeddings above
        are the whole of that second category — they are the session's transcript sentences, nothing
        else's.

        ``campaigns.project_id`` is the same call. A campaign is work ordered and run inside a
        project; it stays there when its launcher is filed elsewhere. That :meth:`delete_project`
        reparents campaigns onto ``default`` is not a counter-example: a delete DESTROYS the source
        partition, so every row in it must land somewhere, while a move leaves the source project
        alive and still being read by the sessions that stayed in it.

        A consequence worth naming, because it looks like a bug and is not: a moved session does not
        take its own remembered facts with it, and on its next turn it is served the TARGET project's
        memory instead. That is the point — the session joined a new body of knowledge, it did not
        carry a private one around. Whether the row's ``session_id`` is set (checkpoint-mined) or
        NULL (everything the memory TOOL writes — ``scigent/bio_tools/memory.py`` passes no session id)
        is therefore no longer a distinction this method makes: neither kind moves, and the SOFT-2993
        repartition migration reached the same conclusion about the same rows.

        One ``_session()`` block for all four statements (not a separate :meth:`get_project` /
        :meth:`delegate_tree_ids` call first) — a single connection checkout/transaction.
        """
        with self._session() as session:
            project = (
                session.execute(
                    text(
                        "SELECT name, COALESCE(display_name, name) AS display_name "
                        "FROM projects WHERE id = :pid AND user_id = :uid"
                    ),
                    {"pid": project_id, "uid": user_id_int},
                )
                .mappings()
                .first()
            )
            if project is None:
                return None
            moved = self._delegate_tree_ids(session, session_id, user_id_int)
            if not moved:
                return None
            rows = (
                session.execute(
                    text(
                        # The ``prior`` subquery reads the SAME pre-statement snapshot as the UPDATE,
                        # so it carries the OLD project_id out (UPDATE ... RETURNING would hand back
                        # the new one) — that's what makes the caller's compensation exact for a
                        # descendant that was filed somewhere else.
                        # A row that changes project loses its manual rail position in the SAME
                        # write (keys only compare within one project); a same-project move keeps it.
                        "UPDATE sessions s SET project_id = :pid, "
                        "sort_key = CASE WHEN prior.project_id = :pid THEN s.sort_key ELSE NULL END "
                        "FROM (SELECT id, project_id FROM sessions WHERE id IN :ids) prior "
                        "WHERE s.id = prior.id AND s.user_id = :uid "
                        "RETURNING s.id, prior.project_id AS was"
                    ).bindparams(bindparam("ids", expanding=True)),
                    {"pid": project_id, "ids": moved, "uid": user_id_int},
                )
                .mappings()
                .all()
            )
            # Carry the denormalized recall scope with the rows we ACTUALLY wrote (SOFT-3155).
            # Driven off `rows` (what RETURNING handed back), NOT `moved`: a member that failed the
            # `AND s.user_id = :uid` ownership guard was not moved, and re-filing its embeddings would
            # hand the target project semantic recall of a session it does not own. Empty → no
            # statement at all (an empty expanding IN is pointless work, and `rows` empty means the
            # ownership guard rejected every member).
            written = [r["id"] for r in rows]
            if written:
                session.execute(
                    text(
                        "UPDATE session_context_embeddings e SET project_id = :pid "
                        "FROM session_contexts sc "
                        "WHERE sc.id = e.context_id AND sc.session_id IN :ids "
                        # Only rows that ALREADY carry a stamp. `store_context_embedding` writes
                        # `project_id` and `embedding_vec` as a PAIR — a sentence-only row (no key,
                        # failed embed, or non-production width) gets neither — and migration
                        # d9c4a7e1f052 makes `project_id IS NULL ⟹ embedding_vec IS NULL` an explicit
                        # invariant, scoping itself on it. Stamping a vector-less row here would
                        # break that pairing for no gain: `_semantic_candidates` requires
                        # `embedding_vec IS NOT NULL` before it ever reads `project_id`, so such a
                        # row is unreachable either way, and the re-embed writer stamps it from
                        # `sessions` if it ever acquires a vector — fresher than anything set here.
                        "AND e.project_id IS NOT NULL"
                    ).bindparams(bindparam("ids", expanding=True)),
                    {"pid": project_id, "ids": written},
                )
            # The embeddings statement is the ONLY derived write here. `project_memory`,
            # `user_findings` and `campaigns` are the PROJECT's knowledge and stay in the project
            # they were recorded in; see the docstring for why their `session_id` is provenance
            # rather than ownership. Their collision guards (`NOT EXISTS` / `DISTINCT ON`) went with
            # the statements — they existed only because a re-file could land on a dedup key the
            # target already held, and nothing re-files any more. `delete_project` keeps its own
            # collision handling: that is the reparent-onto-`default` path for a project being
            # DESTROYED, which this revert does not touch.
        return {
            "id": session_id,
            "project_id": project_id,
            # Identity first (what a repoint must use), label alongside it (what a UI renders).
            "project_name": project["name"],
            "project_display_name": project["display_name"],
            "moved": moved,
            "previous": {r["id"]: r["was"] for r in rows},
        }

    def restore_session_projects(self, previous: dict[str, int | None], user_id_int: int) -> None:
        """Put each ``session_id -> project_id`` back where it was — the compensation for a
        :meth:`move_session_to_project` whose caller could not complete the live repoint.

        Exists because that move is a single statement with no transaction spanning the caller's
        critical section: once it commits, the only way to undo it is another write. Per-row rather
        than one bulk UPDATE because descendants may have come from DIFFERENT projects, and a
        compensation that flattened them into the root's old project would be its own corruption.
        Ownership-scoped like the move itself.

        Membership needs no statement of its own: this iterates ``previous``, which IS the set the
        move wrote (:meth:`_delegate_tree_ids`), so a widening there — reviewer waves, SOFT-3155 —
        is compensated by construction rather than by a second predicate that could drift from the
        first. That is the property the move's docstring calls load-bearing, read from this side.

        The denormalized recall scope on ``session_context_embeddings.project_id`` is restored in
        LOCKSTEP with each sessions row (SOFT-3155) — the move carries it forward, so a compensation
        that put only the sessions row back would leave the embeddings stamped with the project the
        session no longer belongs to: the same lexical/semantic ``/recall`` divergence the move fix
        closes, merely inverted. Same per-row shape and the same ownership scoping as above.

        **``project_memory``, ``user_findings`` and ``campaigns`` are NOT compensated, because the
        forward move never touches them** (SOFT-3155, reverted after review — do not restore it).
        Those rows are the PROJECT's knowledge; their ``session_id`` is a catalogue reference to
        whoever wrote them, not a claim of ownership, so they stay in the project they were recorded
        in whether or not a session is filed elsewhere afterwards. A compensation has nothing to put
        back, and adding statements here would be worse than useless: it would drag a project's facts
        and findings around on the strength of a move that, by this method's own premise, did not
        happen. :meth:`move_session_to_project` carries the full ownership argument. The embeddings
        statement above is therefore the ONLY derived write this method has to keep in lockstep with
        the forward pass, and the two mirror each other exactly because BOTH now touch nothing but
        ``sessions`` and the moved session's own context rows.

        The restore of what IS compensated is idempotent by shape rather than by bookkeeping:
        ``previous`` maps SESSIONS to projects and holds no per-row history, and it does not need any.
        Both statements re-stamp a partition column from the sessions row's own truth, so running
        this twice, or over a session the forward pass never wrote (its ``AND user_id`` guard made it
        a no-op), writes the value that is already there. Nothing here can corrupt across users:
        ``user_id`` is a read-only guard, never a target."""
        if not previous:
            return
        with self._session() as session:
            for sid, pid in previous.items():
                session.execute(
                    text("UPDATE sessions SET project_id = :pid WHERE id = :sid AND user_id = :uid"),
                    {"pid": pid, "sid": sid, "uid": user_id_int},
                )
                # The embedding rows carry no user_id of their own, so the ownership guard has to come
                # from the sessions row itself: the join through `sessions` (with the same
                # `AND s.user_id = :uid`) is what stops a caller compensating a session it doesn't own
                # from re-filing that session's embeddings. Skipping a not-owned session here matches
                # the sessions UPDATE above, which its own guard turns into a no-op.
                session.execute(
                    text(
                        "UPDATE session_context_embeddings e SET project_id = :pid "
                        "FROM session_contexts sc JOIN sessions s ON s.id = sc.session_id "
                        "WHERE sc.id = e.context_id AND sc.session_id = :sid AND s.user_id = :uid "
                        # Same NOT NULL scoping as the forward move — see its comment. A row the
                        # move could not stamp must not acquire one from the compensation.
                        "AND e.project_id IS NOT NULL"
                    ),
                    {"pid": pid, "sid": sid, "uid": user_id_int},
                )
            # Two statements per session and no more: `project_memory`, `user_findings` and
            # `campaigns` are never written by the forward move, so there is nothing here to put
            # back. See the docstring, and `move_session_to_project` for the ownership model.

    def rename_session(self, session_id: str, title: str, user_id_int: int) -> dict[str, Any] | None:
        """Set ``session_id``'s display title. Returns ``{id, title}``, or ``None`` when the row
        doesn't exist / isn't owned by ``user_id_int``.

        SOFT-2993: the "out-of-band upgrade" :meth:`seed_session_title` names in its docstring —
        a USER rename, which is why it is a separate method and not a loosening of that seed's
        ``title IS NULL`` guard: seeding stays first-writer-wins, renaming is unconditional. The
        ownership-scoped ``UPDATE ... RETURNING`` mirrors :meth:`move_session_to_project` (the
        route's ``_assert_owned`` is the primary gate; this is defense in depth).

        Deliberately NOT a compare-and-swap: the human typing a new name in the sidebar means it
        regardless of what a background titler wrote a second earlier, and SCIGENT has no background
        titler to race with anyway.
        """
        with self._session() as session:
            row = (
                session.execute(
                    text("UPDATE sessions SET title = :title WHERE id = :sid AND user_id = :uid RETURNING id, title"),
                    {"title": title, "sid": session_id, "uid": user_id_int},
                )
                .mappings()
                .first()
            )
        return dict(row) if row else None

    def set_session_archived(self, session_id: str, archived: bool, user_id_int: int) -> dict[str, Any] | None:
        """Set only the owned host row's reversible archive marker.

        Returns the authoritative ``{id, archived}`` projection, or ``None`` when the row is
        absent/not owned. The route owns tree quiescence; this store primitive deliberately has no
        descendant or lifecycle side effects and is idempotent for repeated values.
        """
        with self._session() as session:
            row = (
                session.execute(
                    text(
                        "UPDATE sessions SET archived = :archived "
                        "WHERE id = :sid AND user_id = :uid RETURNING id, archived"
                    ),
                    {"archived": archived, "sid": session_id, "uid": user_id_int},
                )
                .mappings()
                .first()
            )
        return dict(row) if row else None

    def session_ancestors(
        self, session_id: str, *, max_depth: int = 10, spawn_kind: str | None = None
    ) -> Iterator[str]:
        """Yield the ``parent_session_id`` chain at and above ``session_id``, nearest first.

        ``spawn_kind`` (e.g. ``'delegate'``) walks only edges of that kind and STOPS at the first
        edge of another kind — the same filter :meth:`list_child_sessions` documents for delegation
        walks, in the up direction. ``/fork`` and ``/detach`` record a parent edge for sessions that
        are otherwise independent, so an unfiltered walk reports a fork as "descended from" the
        session it was forked from, and a caller acting on the whole lineage (the project-move
        repoint) would touch sessions the user never asked it to.

        Yields ``session_id``, then parent, grandparent, … — reflexive, so the first item is always
        ``session_id`` itself even when the row doesn't exist. Cycle-guarded via a seen set and
        depth-bounded (default 10 hops above the session) so a corrupt parent chain can't stall a
        bus subscriber.

        **Lazy on purpose.** Each hop is its own ``SELECT``, so a consumer that stops early pays only
        for the hops it walked — which is what keeps :meth:`session_has_ancestor` at ONE query for the
        overwhelmingly common "is this my immediate child?" case. Callers wanting the whole chain wrap
        it in ``list()``.

        SOFT-2269: this is how a bus subscriber routes a delegate-submitted or brain-fork-submitted
        background-run notification up to the session a user is actually watching — the run row's
        ``session_id`` names the immediate submitter (delegate / fork), which may not be that
        session. Publishing to every id in the chain lets whichever one holds an open stream
        receive it, with no need to ask who is listening.
        """
        yield session_id
        seen = {session_id}
        cur = session_id
        for _ in range(max_depth):
            row = self.get_session(cur)
            if row is None:
                return
            parent = row.get("parent_session_id")
            if parent is None or parent in seen:
                return
            if spawn_kind is not None and row.get("spawn_kind") != spawn_kind:
                return
            yield parent
            seen.add(parent)
            cur = parent

    def session_has_ancestor(
        self, descendant_id: str, ancestor_id: str, *, max_depth: int = 10, spawn_kind: str | None = None
    ) -> bool:
        """True iff ``ancestor_id`` sits at or above ``descendant_id`` on the ``parent_session_id`` chain.

        ``spawn_kind`` narrows to edges of one kind (see :meth:`session_ancestors`).

        ``max_depth`` bounds the walk (default 10 hops). A chain longer than that reads as "not a
        descendant", which is a SILENT TRUNCATION, so this is only for callers that can tolerate one.
        No bound derived from how many sessions are loaded is safe here: the chain is walked in the
        DB and every hop may be a session nobody has open, so two resident sessions can sit
        arbitrarily far apart. A caller that must enumerate a whole tree exactly wants a recursive
        CTE (:meth:`delegate_tree_ids`) instead — which is why the project move no longer calls this.

        Used by ``ReplEscalationPush`` to route a descendant's escalation up to the parent REPL
        session — the event's ``session_id`` names the immediate submitter (delegate / fork), which
        may not be the session the user is watching.

        Reflexive: ``descendant_id == ancestor_id`` returns True. Expressed in terms of
        :meth:`session_ancestors` so the cycle guard and depth bound live in exactly one place —
        and because that walk is a generator, ``any`` still stops at the FIRST match, so finding an
        immediate parent costs one ``SELECT``, not a walk to the root.
        """
        return any(
            candidate == ancestor_id
            for candidate in self.session_ancestors(descendant_id, max_depth=max_depth, spawn_kind=spawn_kind)
        )

    def session_exists(self, session_id: str) -> bool:
        """Cheap existence check — ``SELECT 1 … LIMIT 1``, not a full row read. Mirrors what
        ``get_session(...) is not None`` means (a ``sessions`` row is present) so the gateway's web
        ``require_session`` agrees with what switch/fork consider a known, resumable session."""
        with self._session() as session:
            return (
                session.execute(text("SELECT 1 FROM sessions WHERE id = :id LIMIT 1"), {"id": session_id}).first()
                is not None
            )

    def existing_session_ids(self, session_ids: Iterable[str]) -> set[str]:
        """Which of ``session_ids`` are real sessions — ONE round trip, not one per id.

        The share pseudonymiser (``scigent/share/identity_map.py``) needs an oracle to tell a real
        session id from an innocent 8-hex token that merely looks like one — a git short SHA, a
        CRC, a hex colour. It asks once per document with the whole deduped candidate set, and
        masks only what comes back, so a batch answer is the shape it was designed around;
        looping ``session_exists`` gives the same answer with N round trips on the egress path.

        Callers may scope this further if they wish: the pass acts only on ids that come back, so
        a narrower oracle can under-mask a non-member, never over-mask innocent text.
        """
        wanted = {s for s in session_ids if s}
        if not wanted:
            return set()
        with self._session() as session:
            rows = session.execute(
                text("SELECT id FROM sessions WHERE id IN :ids").bindparams(bindparam("ids", expanding=True)),
                {"ids": sorted(wanted)},
            ).all()
        return {row[0] for row in rows}

    def end_session(self, session_id: str) -> None:
        """Close a session: stamp ``'ended'`` + ``ended_at`` unless it already owns a richer outcome.

        The LIFECYCLE close — LRU eviction, ``/exit``, the desktop app's process-exit
        hook, ``ScigentGateway.stop_session`` on a non-resident session, and ``CompletionReviewCycle
        .resolve`` — as distinct from :meth:`set_session_outcome`, which is the delegation layer
        stamping a child's own result. ``'ended'`` is not a promise that the session is finished
        forever: a later resume reopens it through :meth:`resume_session`. See ``Session_`` for the
        vocabulary.
        """
        # CAST(CURRENT_TIMESTAMP AS VARCHAR) mirrors set_session_outcome so both
        # writers into ``sessions.ended_at`` produce the same PG-side default
        # format (a caller-supplied string is preserved in set_session_outcome
        # via the COALESCE arm; on this default-timestamp path the CAST keeps
        # PG from re-serialising with a ``+00`` suffix that set_session_outcome
        # deliberately avoids).
        #
        # SOFT-2464: never DOWNGRADE an already-terminal outcome. A delegate that finished is
        # stamped by ``set_session_outcome`` (status completed/error/timeout) and then — now that
        # a finished delegate is retained in the gateway LRU (Option B) — later closed on eviction,
        # which calls here. A bare ``status = 'ended'`` would clobber that richer outcome. The CASE
        # preserves any terminal status and still stamps ``'ended'`` for an active/host session.
        #
        # SOFT-3289: **a TERMINAL outcome's end time is written once, at completion.** ``ended_at``
        # used to advance unconditionally, so a close preserved the richer STATUS while overwriting
        # the end time that status was stamped with — two delegates that finished at 20:35 and 20:55
        # both came out of a 20:57:47 teardown sweep carrying 20:57:47, and their real durations were
        # unrecoverable. If this close is not the one that ended the session, it must not claim to be
        # the moment it ended. Note the two allowlists are NOT the same set: the status arm also
        # preserves the non-terminal park, the ended_at arm deliberately does not (see
        # ``_PRESERVED_END_TIME_ON_CLOSE``). Everything else — ``active``/``ended``, and the parked
        # child — gets a fresh stamp, so a session evicted-then-resumed-then-closed keeps its LATEST
        # end time, which is the whole point of the resume-side reopen (:meth:`resume_session`).
        #
        # SCOPE NOTE (PR #487 review): this preserves 'completed'/'error'/'timeout' for ANY session on
        # close, not only delegate children — a behaviour change beyond the delegate fix. A future
        # 'ended'-reader author should know that a terminally-stamped session that was later closed
        # reads as its terminal status, not 'ended'. There is now exactly one such reader —
        # :meth:`resume_session`, which reopens ONLY 'ended' — and that precedence is deliberate: a
        # delegate's delivered outcome must not be reopened by a rehydrate (SOFT-3289).
        with self._session() as session:
            session.execute(
                text(
                    "UPDATE sessions SET ended_at = CASE WHEN status IN "
                    f"{_PRESERVED_END_TIME_ON_CLOSE_SQL} "
                    # COALESCE, not a bare read: a legacy terminal row with no stamp at all still
                    # gets one, so this can only ever preserve a real end time, never erase one.
                    "THEN COALESCE(ended_at, CAST(CURRENT_TIMESTAMP AS VARCHAR)) "
                    "ELSE CAST(CURRENT_TIMESTAMP AS VARCHAR) END, "
                    # SOFT-2464 + SOFT-2379-successor: also preserve 'awaiting_background' — a PENDING
                    # delegate child (started background work, parked for its wake) that gets EVICTED
                    # before the work finishes must keep its pending marker so the wake-completion hook
                    # still delivers its result to the parent after a cold rehydrate. Everything else
                    # (active/host) still becomes 'ended'.
                    "status = CASE WHEN status IN "
                    f"{_PRESERVED_STATUS_ON_CLOSE_SQL} "
                    f"THEN status ELSE '{_CLOSED_STATUS}' END "
                    "WHERE id = :id"
                ),
                {"id": session_id},
            )

    def resume_session(self, session_id: str) -> bool:
        """Reopen a closed session that is being served again — the resume side of :meth:`end_session`.

        SOFT-3289. A gateway restart (or an LRU eviction) closes a session that is not over: the
        sweep stamps ``'ended'`` + ``ended_at``, and then the user's next message rehydrates it
        (SOFT-1366) and it answers normally. Rebuilding the transcript is not the whole of resuming:
        until the ROW says so too, every subsequent turn, tool call and dollar is attributed to a
        session that reads as finished. In the reported incident that was 35 minutes and two
        delegations' worth of report generation. The concrete consumers that were wrong — stated
        narrowly, because most readers turn out to be insulated — are the session's DURATION
        (``scigent.delegation.query._duration_s``, which feeds the delegation tree and its ``--json``),
        the orphan-reconcile scope (see the owner-generation note below), and any operator reading the
        row directly, which is how this was found. The end is SUPERSEDED, not amended: ``ended_at``
        goes back to NULL and the next natural close restamps it, so the recorded lifetime spans the
        post-restart turns too.

        Deliberately narrow — ``WHERE status = 'ended'``, the sweep-close state and nothing else:

        * ``completed``/``error``/``timeout``/``stopped`` are a delegate's OWN terminal outcome,
          already delivered to its parent. Reopening one on a rehydrate (a warm re-serve for a
          background-work wake, say) would erase a real result.
        * ``awaiting_background`` and ``interrupted`` are non-terminal by construction and are each
          the gate for their own resume protocol — ``_maybe_deliver_pending_delegate`` keys on the
          former, and ``resume_delegation`` REFUSES anything but the latter, so flipping either to
          ``active`` would make the child unresumable by the very path meant to resume it.
        * ``active`` is already live, so the conditional UPDATE also makes a resume of a
          never-closed session a zero-row no-op rather than a needless write.

        ``exit_reason`` clears with the end it described (it is the DELEGATION layer's outcome
        detail, and no lifecycle close writes one). ``iterations_used`` is deliberately left: it
        counts work the session really did, not how it ended.

        **``gateway_owner_generation`` is republished to THIS process**, exactly as ``create_session``
        stamps it, and that is load-bearing rather than tidy. The column is the liveness proof
        :meth:`reconcile_orphaned_delegate_sessions` requires: it sweeps direct delegate rows in
        ``active`` or ``awaiting_late_return`` whose owner generation's advisory lock is free. Reopening a
        delegate row to ``active`` without re-stamping the owner would hand that sweep a row naming a
        process that is definitively dead while a LIVE process serves it — so a third gateway's
        startup would probe the dead key, win it, and stamp a running child ``interrupted`` +
        ``gateway_process_lost``, which then satisfies ``resume_delegation``'s gate and admits a
        SECOND concurrent run against the same transcript. Re-stamping keeps the invariant the fence
        is built on: the generation on an ``active`` row names whoever is actually serving it. A
        process with no owner lease (a bare ``StateDB``) writes NULL here for the same reason
        ``create_session`` does — an owner that cannot be proven dead is never swept.

        Returns True iff THIS call reopened the row — the conditional UPDATE is the concurrency
        story, so two racing resumes cannot both claim it.
        """
        with self._gateway_owner_mutex:
            gateway_owner_generation = self._gateway_owner_generation
        with self._session() as session:
            result = session.execute(
                text(
                    "UPDATE sessions SET status = 'active', ended_at = NULL, exit_reason = NULL, "
                    "gateway_owner_generation = :gateway_owner_generation "
                    f"WHERE id = :id AND status = '{_CLOSED_STATUS}'"
                ),
                {"id": session_id, "gateway_owner_generation": gateway_owner_generation},
            )
            return result.rowcount == 1

    def set_session_status(self, session_id: str, status: str) -> bool:
        """Set a session's ``status`` WITHOUT touching ``ended_at`` — for a NON-terminal transition.

        Used to mark a delegate child ``'awaiting_background'`` (it started local background work
        and parked for the gateway to reawaken it) — distinct from ``set_session_outcome``, which
        stamps a TERMINAL outcome + ``ended_at``. Idempotent.

        DL-3: never moves a row out of a terminal status (same predicate as ``set_session_outcome``):
        a reaped ``timeout`` child that is torn down by its stop raises into the ``interrupted`` stamp,
        which must not turn the reap back into a resumable row. Returns whether the row was updated."""
        with self._session() as session:
            result = session.execute(
                text(f"UPDATE sessions SET status = :status WHERE id = :id AND {_NONTERMINAL_STATUS_PREDICATE}"),
                {"status": status, "id": session_id},
            )
            return result.rowcount == 1

    def finalize_deferred_delegate_outcome(
        self,
        session_id: str,
        *,
        expected_status: Literal["active", "awaiting_late_return"],
        status: str,
        exit_reason: str,
        iterations_used: int | None,
        outbox: Mapping[str, Any] | None = None,
    ) -> bool:
        """Conditionally terminalize a background delegate without last-write-wins behavior.

        ``active`` owns ordinary pre-bound outcomes. ``awaiting_late_return`` owns only the
        post-bound late-complete and confirmed-empty dispositions. Nothing ENTERS that status any
        more (its only writer was the removed memo-governed producer path, LEDGER_ONLY.md); the
        branch stays so legacy rows already in it can still finalize.
        Callers must re-read the row after a lost CAS; this method never overwrites an interruption
        or another terminal pair.

        ``active`` may also finalize as ``interrupted`` (plan §3.2.9 / A9: a lost fan-out process
        sweeps its children as ``interrupted`` / ``fanout_process_lost``, which is recoverable).

        ``outbox`` (plan §3.3.1 / task 4.7): ``{"parent_session_id", "event_json",
        "background_task_id"}`` plus optional ``id`` (the row id; the fan-out bridge supplies it so the published event carries the same
        ``event_id`` the drain stamps).
        When given, the ``child_finished_events`` row is inserted in the SAME transaction as a
        winning CAS, keyed ``terminal_key = session_id`` under a unique index, so a finished child
        is published to its parent at most once even across racing finalizers. A lost CAS writes
        nothing.
        """
        terminal_statuses = set(SESSION_TERMINAL_STATUSES)
        if expected_status not in {"active", "awaiting_late_return"}:
            raise ValueError(f"unsupported deferred source status: {expected_status!r}")
        if expected_status == "active":
            terminal_statuses = terminal_statuses | {"interrupted"}
        if status not in terminal_statuses:
            raise ValueError(f"deferred delegate outcome must be terminal, got {status!r}")
        if not isinstance(exit_reason, str) or not exit_reason:
            raise ValueError("deferred delegate exit_reason must be a non-empty string")
        if outbox is not None:
            missing = {"parent_session_id", "event_json", "background_task_id"} - set(outbox)
            if missing:
                raise ValueError(f"deferred delegate outbox is missing {sorted(missing)}")
        if expected_status == "awaiting_late_return" and (status, exit_reason) not in {
            ("completed", "late_completed_after_timeout"),
            ("timeout", "child_timeout_no_carrier"),
        }:
            raise ValueError("awaiting_late_return may finalize only as late-complete or confirmed-empty")
        with self._session() as session:
            result = session.execute(
                text(
                    "UPDATE sessions SET status = :status, exit_reason = :exit_reason, "
                    "iterations_used = :iterations_used, ended_at = CAST(CURRENT_TIMESTAMP AS VARCHAR) "
                    "WHERE id = :id AND status = :expected_status AND spawn_kind = 'delegate'"
                ),
                {
                    "id": session_id,
                    "expected_status": expected_status,
                    "status": status,
                    "exit_reason": exit_reason,
                    "iterations_used": iterations_used,
                },
            )
            won = result.rowcount == 1
            if won and outbox is not None:
                session.execute(
                    text(
                        "INSERT INTO child_finished_events"
                        "(id, parent_session_id, child_session_id, background_task_id, event_json, terminal_key) "
                        "VALUES (:id, :parent, :child, :task, :payload, :terminal_key)"
                    ),
                    {
                        "id": outbox.get("id") or uuid.uuid4().hex,
                        "parent": outbox["parent_session_id"],
                        "child": session_id,
                        "task": outbox["background_task_id"],
                        "payload": outbox["event_json"],
                        "terminal_key": session_id,
                    },
                )
            return won

    def mark_session_stop_requested(self, session_id: str) -> None:
        """Durably record that a stop was requested for ``session_id`` (SOFT-3152). Idempotent.

        The durable leg of a delegated-child stop. The RAM registry
        (:mod:`scigent.delegation.stop_registry`) indexes a child by its cancel Event and drops it in a
        ``finally`` when its run returns — so it covers exactly the window in which a child has a live
        thread, and a delegate PARKED on ``status='awaiting_background'`` has already left it. A stop
        aimed at a parked child therefore reached nothing at all, and the gateway would later wake it
        on its work's completion and drive a full, billable agent turn for work already cancelled.

        ``COALESCE`` makes the FIRST stop win: re-stopping an already-stopped session must not push
        the timestamp forward, so the marker answers "when did the user first ask for this to stop"
        rather than "when did someone last ask". Never clears — only :func:`resume_delegation` does
        that, because deliberately running the child again is the one act that supersedes a stop.
        """
        with self._session() as session:
            session.execute(
                text(
                    "UPDATE sessions SET stop_requested_at = "
                    "COALESCE(stop_requested_at, CAST(CURRENT_TIMESTAMP AS VARCHAR)) WHERE id = :id"
                ),
                {"id": session_id},
            )

    def clear_session_stop_requested(self, session_id: str) -> None:
        """Drop a session's durable stop marker (SOFT-3152) — the resume path's counterpart.

        ``resume_delegation`` is an explicit decision to run this child again; inheriting the previous
        run's refusal would make the resumed child un-wakeable for reasons the user already overrode.
        Mirrors the deliberate replacement of a stale cancel Event on the same path."""
        with self._session() as session:
            session.execute(
                text("UPDATE sessions SET stop_requested_at = NULL WHERE id = :id"),
                {"id": session_id},
            )

    def claim_pending_delegate_delivery(self, session_id: str, *, status: str, exit_reason: str) -> bool:
        """Atomically flip a PARKED delegate (``status='awaiting_background'``) to its terminal outcome,
        returning ``True`` iff THIS caller won the flip (rowcount == 1).

        The single-delivery gate for the pending-delegate wake (PR #487 review — TOCTOU): the whole
        read→check→publish in ``_maybe_deliver_pending_delegate`` runs unlocked across concurrent
        ``_deliver`` workers, so two near-simultaneous terminal jobs could both pass the checks and
        double-publish the parent fold. Folding the guard into a conditional UPDATE keyed on the parked
        status makes exactly one worker win — and, unlike an in-process lock, it holds even if the
        supervisor ever moves cross-process. The loser gets ``False`` and MUST NOT publish. Stamps
        ``ended_at`` (terminal), mirroring ``set_session_outcome``."""
        with self._session() as session:
            result = session.execute(
                text(
                    "UPDATE sessions SET status = :status, exit_reason = :exit_reason, "
                    "ended_at = CAST(CURRENT_TIMESTAMP AS VARCHAR) "
                    "WHERE id = :id AND status = 'awaiting_background'"
                ),
                {"status": status, "exit_reason": exit_reason, "id": session_id},
            )
            return result.rowcount == 1

    # ---------- session contexts ----------

    def append_session_context(
        self,
        session_id: str,
        content: str,
        tags: str | None,
        parent_id: int | None,
    ) -> int:
        """Append a context checkpoint and advance the session's tip.

        Inserts a new ``session_contexts`` row then updates ``sessions.context_id`` to the
        new row's id. Returns the new context row id.

        ``tags`` is today a SPACE-SEPARATED string of lowercase keywords (produced by
        ``bg_review._normalize_tags``, e.g. ``"kras mek a549"``), indexed for keyword search by the
        ``search_tsv`` tsvector over ``tags``. emb2 (SOFT-1730) will switch the writer to emit up to ~5
        descriptive sentences instead and embed each into ``session_context_embeddings`` (see
        ``store_context_embedding``); because the ``simple`` tsvector config tokenizes on
        whitespace/punctuation, that future format change leaves the keyword index working unchanged. This
        emb1 PR adds only the storage table + helpers — it does NOT change how ``tags`` is written.
        """

        with self._session() as session:
            result = session.execute(
                text(
                    "INSERT INTO session_contexts(session_id, content, tags, parent_id) VALUES (:sid, :content, :tags, :pid) RETURNING id"
                ),
                {"sid": session_id, "content": content, "tags": tags, "pid": parent_id},
            )
            ctx_id = int(result.scalar() or 0)
            session.execute(
                text("UPDATE sessions SET context_id = :cid WHERE id = :sid"),
                {"cid": ctx_id, "sid": session_id},
            )
        return ctx_id

    def store_context_embedding(
        self,
        context_id: int,
        sentences: list[str],
        vectors: list[list[float]] | None = None,
        model: str | None = None,
        embed_status: str | None = None,
    ) -> None:
        """Write one ``session_context_embeddings`` row per sentence (emb1, SOFT-1729; sentence-source v7).

        ``sentence`` is the lexical /recall FTS source and is ALWAYS written. ``vectors``/``model``
        are OPTIONAL — accepting a sentence-only write when embeddings are disabled/failed:

          * With ``vectors`` (embeddings available) — each vector is packed as float32 bytes
            (``np.asarray(v, np.float32).tobytes()``); each row's ``dims`` records its length and
            ``model`` its provenance. Requires ``len(sentences) == len(vectors)``. A production-width
            (``_EMBED_DIMS``) vector is ALSO written to the pgvector ``embedding_vec`` column (same
            row) so it's immediately KNN-searchable; non-1536 vectors leave it out (NULL). See
            ``_semantic_candidates``.
          * Without ``vectors`` (``None`` — no ``OPENAI_API_KEY`` / embed failed) — rows land with
            ``embedding``/``dims``/``model`` NULL, so the sentence still persists (the lexical channel
            searches ``session_context_embeddings.search_tsv`` over the ``sentence`` text) even in the
            vec-less degrade path. Nothing is mirrored to the pgvector ``embedding_vec`` column.

        ``embed_status`` (SOFT-1833 #3) is a sentinel recorded on every inserted row so a boot-time
        backfill can tell a TRANSIENT embed failure (``"failed"`` — retry) from an intentionally
        DISABLED write (``"disabled"`` — no key, never retry) from a good row (``"ok"``). The caller
        (``embed_and_store``) passes ``"ok"`` on the with-vectors path and ``"failed"``/``"disabled"``
        on the sentence-only path. It is written on BOTH insert paths; legacy rows keep it NULL.

        Rows are written in one transaction (insertion order == sentence order) so a delta's sentence set
        lands atomically. No-op on empty ``sentences``.
        """
        if vectors is not None and len(sentences) != len(vectors):
            raise ValueError(f"sentences/vectors length mismatch: {len(sentences)} != {len(vectors)}")
        if not sentences:
            return

        with self._session() as session:
            # DEDUP (PR #242 High #5): skip any (sentence, model) already present on this context_id. Without
            # this, a RAW superseded into a tip that then writes the SAME sentences (RAW→RAW carry-forward, or
            # a chained A→B→C supersede) accumulates duplicate rows on one context_id — O(N×sentences) growth
            # that biases recall and grows storage unbounded. The re-point in `_supersede_raw_in_conn` moves
            # the prior tip's rows FORWARD, then this method writes the new tip's own; deduping here is what
            # makes the combination bounded (the supersede runs before these rows exist, so it can't). NULL
            # model is treated as a distinct key from any named model.
            existing = {
                (r["sentence"], r["model"])
                for r in session.execute(
                    text("SELECT sentence, model FROM session_context_embeddings WHERE context_id = :cid"),
                    {"cid": context_id},
                ).mappings()
            }
            if vectors is None:
                # Sentence-only: lexical source without an embedding (no key / embed failed).
                # embedding/model/dims land NULL — the FTS ai trigger still indexes `sentence`.
                new_rows = [
                    {"cid": context_id, "sentence": s, "status": embed_status}
                    for s in sentences
                    if (s, None) not in existing
                ]
                # Guard against a duplicate WITHIN this same call's `sentences` too.
                seen: set[tuple[str, None]] = set()
                new_rows = [
                    r for r in new_rows if (r["sentence"], None) not in seen and not seen.add((r["sentence"], None))
                ]
                if new_rows:
                    session.execute(
                        text(
                            "INSERT INTO session_context_embeddings(context_id, sentence, embed_status) "
                            "VALUES (:cid, :sentence, :status)"
                        ),
                        new_rows,
                    )
                return
            # Resolve the owning project ONCE and denormalize it onto each embedding row
            # (mirrors the old vec0 metadata column). This lets `_semantic_candidates` scope the KNN on
            # e.project_id without joining `sessions`. Only meaningful alongside a production-width
            # `embedding_vec`.
            #
            # The stamp is invariant with respect to supersede/splice — those re-parent a context
            # WITHIN the same session, so the session→project mapping behind it doesn't change. It is
            # NOT invariant with respect to the session's PROJECT, which `move_session_to_project`
            # (and its compensation `restore_session_projects`) and `delete_project` change under it;
            # all three maintain this column explicitly (SOFT-3155). Treating it as maintenance-free
            # is what let a moved session's semantic recall stay stranded in its old project.
            prow = (
                session.execute(
                    text(
                        "SELECT s.project_id AS pid FROM session_contexts sc "
                        "JOIN sessions s ON s.id = sc.session_id WHERE sc.id = :cid"
                    ),
                    {"cid": context_id},
                )
                .mappings()
                .first()
            )
            scope_pid: int | None = int(prow["pid"]) if prow is not None else None
            for sentence, vec in zip(sentences, vectors):
                if (sentence, model) in existing:
                    continue  # already stored on this tip (re-pointed or re-embedded) — don't duplicate
                existing.add((sentence, model))  # also dedup within this same call
                arr = np.asarray(vec, dtype=np.float32)
                params: dict[str, Any] = {
                    "cid": context_id,
                    "sentence": sentence,
                    "model": model,
                    "dims": int(arr.shape[0]),
                    "embedding": arr.tobytes(),
                    "status": embed_status,  # SOFT-1833 #3: 'ok' on the with-vectors path
                }
                # Populate the pgvector column + denormalized project_id for production-width vectors —
                # vector bound as a TEXT literal cast with CAST(... AS vector). Non-1536 vectors leave
                # embedding_vec/project_id out of the column list (NULL), so only searchable-width
                # vectors join the project-scoped KNN.
                if arr.shape[0] == _EMBED_DIMS and scope_pid is not None:
                    params["embedding_vec"] = "[" + ",".join(str(float(x)) for x in arr) + "]"
                    params["scope_pid"] = scope_pid
                    insert_sql = (
                        "INSERT INTO session_context_embeddings"
                        "(context_id, sentence, model, dims, embedding, embedding_vec, project_id, embed_status) "
                        "VALUES (:cid, :sentence, :model, :dims, :embedding, "
                        "CAST(:embedding_vec AS vector), :scope_pid, :status)"
                    )
                else:
                    insert_sql = (
                        "INSERT INTO session_context_embeddings"
                        "(context_id, sentence, model, dims, embedding, embed_status) "
                        "VALUES (:cid, :sentence, :model, :dims, :embedding, :status)"
                    )
                session.execute(text(insert_sql), params)

    def find_failed_embedding_rows(self, limit: int) -> list[dict[str, Any]]:
        """Atomically CLAIM up to ``limit`` sentence rows eligible for embed BACKFILL (SOFT-1833 #3).

        A row is eligible when ``embed_status = 'failed'`` — the sentinel is the SINGLE SOURCE OF TRUTH
        for "needs backfill", set in exactly one place (``embed_and_store``'s except branch, which always
        stores ``vectors=None``), so ``embedding IS NULL`` holds by construction. Filtering on
        ``embedding IS NULL`` too would be redundant at best and, if a ``'failed'`` row ever carried a
        vector (a status/embedding drift), would SILENTLY skip it rather than self-heal — so we trust the
        status alone. This CONSERVATIVELY skips: ``'disabled'`` rows (no key — an intentional degrade,
        re-embedding would surprise-spend), ``'ok'`` rows (already have a vector), ``'claiming'`` rows
        (in-flight in another backfill — see below), and legacy NULL-status rows (pre-migration — we
        can't tell disabled from failed, so we never touch them).

        C3 (PR #287 review): this is a CROSS-PROCESS atomic claim, not a plain SELECT. The boot sweep's
        in-process one-shot lock (``_EMBED_BACKFILL_CLAIM``) only serializes ONE process — two concurrent
        gateway processes (two desktop apps, livetest fan-out, a daemon boot racing an admin command)
        would otherwise each SELECT the identical oldest-id ``'failed'`` rows, each call the metered
        ``router.embed``, and each write a cost row → the same sentences embedded and billed twice. So we
        flip the returned rows ``'failed' → 'claiming'`` in the SAME statement that selects them: an
        ``UPDATE ... WHERE id IN (SELECT ... WHERE embed_status='failed' ORDER BY id LIMIT :lim FOR
        UPDATE SKIP LOCKED) RETURNING ...``. ``FOR UPDATE SKIP LOCKED`` (Postgres) means a second caller
        racing the row-lock skips it rather than blocking, and because the UPDATE has already moved it off
        ``'failed'`` by commit, that second caller's own ``embed_status='failed'`` filter can't re-pull
        it. The claim closes on the ``backfill_failed_embeddings`` side: a successful re-embed flips
        ``'claiming' → 'ok'`` (``update_embedding_row``); a failure reverts ``'claiming' → 'failed'``
        (``release_claimed_embedding_rows``) so the row is retried next run and never stuck ``'claiming'``.

        Returns ``[{"id", "context_id", "session_id", "sentence"}]`` ordered by id (oldest failures
        first) so repeated bounded batches make forward progress. ``session_id`` (joined from the owning
        context) lets the backfill ledger the re-embed cost against the right session. Empty when
        nothing is eligible.
        """
        if limit <= 0:
            return []
        # Postgres supports FOR UPDATE SKIP LOCKED (this repo is PG-only since SOFT-1847); keep a dialect
        # branch so the claim degrades to a plain locking-free SELECT on any non-PG dialect rather than
        # emitting invalid SQL. On PG the SKIP LOCKED + status-flip is what makes the claim atomic.
        skip_locked = " FOR UPDATE SKIP LOCKED" if self._engine.dialect.name == "postgresql" else ""
        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        "WITH claimed AS ("
                        "  UPDATE session_context_embeddings SET embed_status = 'claiming' "
                        "  WHERE id IN ("
                        "    SELECT id FROM session_context_embeddings "
                        "    WHERE embed_status = 'failed' ORDER BY id LIMIT :lim"
                        + skip_locked
                        + "  ) RETURNING id, context_id, sentence"
                        ") "
                        "SELECT c.id AS id, c.context_id AS context_id, sc.session_id AS session_id, "
                        "c.sentence AS sentence FROM claimed c "
                        "JOIN session_contexts sc ON sc.id = c.context_id ORDER BY c.id"
                    ),
                    {"lim": int(limit)},
                )
                .mappings()
                .all()
            )
        return [
            {"id": r["id"], "context_id": r["context_id"], "session_id": r["session_id"], "sentence": r["sentence"]}
            for r in rows
        ]

    def release_claimed_embedding_rows(self, row_ids: list[int]) -> None:
        """Revert claimed rows ``'claiming' → 'failed'`` so a failed backfill retries them (SOFT-1833 #3, C3).

        The un-claim counterpart to ``find_failed_embedding_rows``'s claim: when a backfill batch fails to
        re-embed (``router.embed`` raised) or fails to persist mid-loop, the rows it claimed must go back
        to ``'failed'`` — else they're stranded in ``'claiming'`` and no future sweep (which filters on
        ``'failed'``) ever retries them. Only flips rows still ``'claiming'`` (a row already re-embedded to
        ``'ok'`` earlier in the same loop is left alone). No-op on an empty ``row_ids``.
        """
        ids = list(dict.fromkeys(int(r) for r in row_ids))  # dedup, preserve order; short-circuits []
        if not ids:
            return
        params = {f"id{i}": rid for i, rid in enumerate(ids)}
        placeholders = ", ".join(f":{k}" for k in params)
        with self._session() as session:
            session.execute(
                text(
                    "UPDATE session_context_embeddings SET embed_status = 'failed' "
                    f"WHERE id IN ({placeholders}) AND embed_status = 'claiming'"
                ),
                params,
            )

    def update_embedding_row(self, row_id: int, vector: list[float], model: str) -> None:
        """Fill in a previously-``'claiming'`` sentence row once it has been re-embedded (SOFT-1833 #3).

        Writes ``embedding``/``dims``/``model`` and flips ``embed_status`` to ``'ok'`` for the row
        with ``id = row_id`` (the row was moved ``'failed' → 'claiming'`` by ``find_failed_embedding_rows``;
        this is the success half of that claim — the failure half is ``release_claimed_embedding_rows``). On POSTGRES a production-width (``_EMBED_DIMS``) vector ALSO populates the
        pgvector ``embedding_vec`` column (+ denormalized ``project_id``) so the re-embedded row is
        immediately KNN-searchable — mirroring ``store_context_embedding``'s with-vectors path (SOFT-1843).
        SQLite and non-1536 vectors leave ``embedding_vec`` out (NULL). Transactional: the UPDATE lands in
        one ``_session()`` txn, so a crash can't flip the row to ``'ok'`` without its vector. No-op if the
        row no longer exists (e.g. its context was superseded/cascaded away).
        """
        arr = np.asarray(vector, dtype=np.float32)
        is_pg = self._engine.dialect.name == "postgresql"
        with self._session() as session:
            # Fetch the owning project alongside existence so a production-width Postgres row can populate
            # the denormalized project_id the pgvector KNN scopes on (mirrors store_context_embedding).
            row = (
                session.execute(
                    text(
                        "SELECT s.project_id AS pid FROM session_context_embeddings sce "
                        "JOIN session_contexts sc ON sc.id = sce.context_id "
                        "JOIN sessions s ON s.id = sc.session_id WHERE sce.id = :rid"
                    ),
                    {"rid": int(row_id)},
                )
                .mappings()
                .first()
            )
            if row is None:
                return  # row gone (superseded/cascaded) — nothing to backfill
            params: dict[str, Any] = {
                "embedding": arr.tobytes(),
                "dims": int(arr.shape[0]),
                "model": model,
                "rid": int(row_id),
            }
            if is_pg and arr.shape[0] == _EMBED_DIMS and row["pid"] is not None:
                params["embedding_vec"] = "[" + ",".join(str(float(x)) for x in arr) + "]"
                params["scope_pid"] = int(row["pid"])
                update_sql = (
                    "UPDATE session_context_embeddings "
                    "SET embedding = :embedding, dims = :dims, model = :model, embed_status = 'ok', "
                    "embedding_vec = CAST(:embedding_vec AS vector), project_id = :scope_pid "
                    "WHERE id = :rid"
                )
            else:
                update_sql = (
                    "UPDATE session_context_embeddings "
                    "SET embedding = :embedding, dims = :dims, model = :model, embed_status = 'ok' "
                    "WHERE id = :rid"
                )
            session.execute(text(update_sql), params)

    def get_context_tags(self, context_id: int) -> str | None:
        """Return the ``tags`` string AS WRITTEN on a context row (or None).

        Reads the landed value — so a carry-forward RAW tip (whose tags ``append_raw_checkpoint``
        copied from the prior tip when the caller passed ``tags=None``) reports the tags it actually
        holds, not the caller's local var. ``embed_and_store`` uses this so a carried-forward row is
        embedded rather than left tagged-but-unembedded."""

        with self._session() as session:
            row = (
                session.execute(text("SELECT tags FROM session_contexts WHERE id = :cid LIMIT 1"), {"cid": context_id})
                .mappings()
                .first()
            )
        return row["tags"] if row is not None else None

    def _embed_query(self, query: str, router: ModelRouter | None) -> np.ndarray | None:
        """Embed the NL query for hybrid session search via the **metered** ``ModelRouter.embed`` seam
        (bounded timeout + `cost_ledger` + telemetry — the same seam the write side uses through
        ``embed_and_store``), NOT a raw ``OpenAI()`` call. Returns a float32 vector, or None when there's
        no ``router`` (a direct ``StateDB`` caller with no gateway, e.g. tests), no ``OPENAI_API_KEY``, or
        the embed fails — callers then fall back to FTS-only. ``router.embed`` PROPAGATES provider errors
        (its only best-effort catch site is ``embed_and_store`` on the write path), so this read-side call
        catches them here."""
        if router is None:
            return None
        try:
            result = router.embed([query])
        except Exception:  # noqa: BLE001 — an embed failure must never break /recall
            logger.debug("query embed failed; degrading to FTS-only recall", exc_info=True)
            return None
        if result is None or not result.vectors:
            return None
        return np.asarray(result.vectors[0], dtype=np.float32)

    def get_context_embeddings(self, context_id: int) -> list[tuple[str, np.ndarray]]:
        """Return ``[(sentence, vector)]`` for a delta in insertion (sentence) order. Empty if none.

        Vectors are unpacked from the float32 BLOB into owned (writable) ``np.ndarray``s. Sentence-only
        rows (``embedding`` NULL — stored when embeddings were disabled/failed, v7) are EXCLUDED: this is
        the vector getter, so a row with no vector has nothing to return. Lexical recall reaches those
        rows through ``session_context_embeddings.search_tsv`` (the ``sentence`` tsvector) instead.
        """

        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        "SELECT sentence, embedding FROM session_context_embeddings "
                        "WHERE context_id = :cid AND embedding IS NOT NULL ORDER BY id"
                    ),
                    {"cid": context_id},
                )
                .mappings()
                .all()
            )
        return [(r["sentence"], np.frombuffer(r["embedding"], dtype=np.float32).copy()) for r in rows]

    def _splice_raw_in_conn(self, session: Session, session_id: str) -> None:
        """Remove the session's existing is_raw=1 row (at most one), keeping the chain valid.

        Re-parents the deleted row's children onto its parent (grandparent splice) and moves
        any tip that pointed at it back to the parent, so deleting the RAW row never orphans a
        descendant or leaves a dangling ``sessions.context_id``. Runs on an EXISTING write
        session (no own txn) so callers can fold it into a larger transaction. The deleted row's
        ``session_context_embeddings`` cascade away (FK ``ON DELETE CASCADE``) — including the PG-only
        ``embedding_vec``, which lives ON that same embeddings row, so it needs no separate handling.
        """

        row = (
            session.execute(
                text("SELECT id, parent_id FROM session_contexts WHERE session_id = :sid AND is_raw = 1"),
                {"sid": session_id},
            )
            .mappings()
            .first()
        )
        if row is None:
            return
        rid, rparent = row["id"], row["parent_id"]
        session.execute(
            text("UPDATE session_contexts SET parent_id = :rparent WHERE parent_id = :rid"),
            {"rparent": rparent, "rid": rid},
        )
        session.execute(
            text("UPDATE sessions SET context_id = :rparent WHERE context_id = :rid"),
            {"rparent": rparent, "rid": rid},
        )
        session.execute(text("DELETE FROM session_contexts WHERE id = :rid"), {"rid": rid})

    def _supersede_raw_in_conn(self, session: Session, old_id: int, new_id: int) -> None:
        """Supersede the raw row ``old_id`` with ``new_id`` (the just-inserted replacement tip) WITHOUT
        losing the old row's embeddings — they are RE-POINTED onto ``new_id`` so the superseded content
        stays searchable and its vectors accumulate on the new tip (the summary / new raw that now
        represents it). Contrasts with :meth:`_splice_raw_in_conn`, which DELETES the raw and its
        vectors; use splice only when there's no replacement to accumulate onto. Runs on an existing
        SQLAlchemy Session (no own txn) so callers can fold it into a larger transaction.

        - base ``session_context_embeddings``: re-pointed with an UPDATE, done BEFORE the old row is
          deleted so the FK ``ON DELETE CASCADE`` can never take them. The PG-only ``embedding_vec``
          rides along on that same row, so the ``SET context_id`` re-point carries the vector too — no
          vec-specific code here. DEDUPED — a sentence already
          present on ``new_id`` (same ``sentence`` + ``model``) is DELETED off ``old_id`` rather than
          moved, so chained A→B→C supersedes don't accumulate O(N×sentences) duplicate rows on one tip
          (which would bias recall and grow storage unbounded).
        - re-parents any children of ``old_id`` onto ``new_id`` and moves any session tip pointing at
          ``old_id`` onto ``new_id`` (else the ``sessions.context_id`` FK would fail on delete).
        - deletes ``old_id`` last, now that nothing references it."""

        # DEDUP the re-point: delete the OLD rows whose (sentence, model) already exists on new_id, then
        # move only the survivors. NULL-safe on model via `IS NOT DISTINCT FROM`. Done BEFORE the base
        # UPDATE so the "already present on new" check reads the pre-move state of new_id.
        session.execute(
            text(
                "DELETE FROM session_context_embeddings WHERE context_id = :old AND EXISTS ("
                "  SELECT 1 FROM session_context_embeddings n WHERE n.context_id = :new "
                "    AND n.sentence = session_context_embeddings.sentence "
                "    AND n.model IS NOT DISTINCT FROM session_context_embeddings.model)"
            ),
            {"new": new_id, "old": old_id},
        )
        # Re-point the surviving embeddings BEFORE deleting the old row so the FK ON DELETE CASCADE can
        # never fire on them.
        session.execute(
            text("UPDATE session_context_embeddings SET context_id = :new WHERE context_id = :old"),
            {"new": new_id, "old": old_id},
        )
        session.execute(
            text("UPDATE session_contexts SET parent_id = :new WHERE parent_id = :old"),
            {"new": new_id, "old": old_id},
        )
        session.execute(
            text("UPDATE sessions SET context_id = :new WHERE context_id = :old"),
            {"new": new_id, "old": old_id},
        )
        session.execute(text("DELETE FROM session_contexts WHERE id = :old"), {"old": old_id})

    def append_raw_checkpoint(
        self, session_id: str, content: str, parent_id: int | None = None, tags: str | None = None
    ) -> int:
        """Append a RAW (verbatim, is_raw=1) context checkpoint, enforcing at-most-1 raw row per
        session (supersedes any existing one). ``content`` is opaque (a JSON-lines transcript
        serialized by the caller). ``tags`` is the close/checkpoint extractor's tag slice; when None,
        it CARRIES FORWARD the prior raw tip's tags (so a RAW→RAW supersede never silently untags).
        The prior raw's embeddings are NOT deleted — they are RE-POINTED onto this new tip (via
        ``_supersede_raw_in_conn``) so the superseded content stays searchable and its vectors
        accumulate. Advances sessions.context_id. Returns the new row id."""

        # Serialise concurrent appenders on the SAME session so the
        # SELECT-splice-INSERT-UPDATE sequence stays atomic. Take a row lock on
        # ``sessions`` explicitly — without it, 8 concurrent
        # ``append_raw_checkpoint(sid, ...)`` calls produce 7-8 raw rows
        # (D14 regression test in ``test_postgres_smoke``).
        with self._session() as session:
            session.execute(text("SELECT id FROM sessions WHERE id = :sid FOR UPDATE"), {"sid": session_id})
            old = (
                session.execute(
                    text(
                        "SELECT id, parent_id, tags FROM session_contexts WHERE session_id = :sid AND is_raw = 1 "
                        "ORDER BY id DESC LIMIT 1"
                    ),
                    {"sid": session_id},
                )
                .mappings()
                .first()
            )
            if tags is None and old is not None:
                tags = old["tags"]  # carry forward
            if parent_id is None:
                if old is not None:
                    parent_id = old["parent_id"]  # the new raw takes the old raw's chain position
                else:
                    prow = (
                        session.execute(text("SELECT context_id FROM sessions WHERE id = :sid"), {"sid": session_id})
                        .mappings()
                        .first()
                    )
                    parent_id = int(prow["context_id"]) if prow and prow["context_id"] is not None else None
            result = session.execute(
                text(
                    "INSERT INTO session_contexts(session_id, content, tags, parent_id, is_raw) "
                    "VALUES (:sid, :content, :tags, :pid, 1) RETURNING id"
                ),
                {"sid": session_id, "content": content, "tags": tags, "pid": parent_id},
            )
            rid = int(result.scalar() or 0)
            if old is not None:
                self._supersede_raw_in_conn(session, int(old["id"]), rid)  # re-point old raw's embeddings → new tip
            session.execute(
                text("UPDATE sessions SET context_id = :rid WHERE id = :sid"), {"rid": rid, "sid": session_id}
            )
        return rid

    def delete_session_raw_checkpoint(self, session_id: str) -> None:
        """Splice out the session's RAW row (used when a later checkpoint supersedes it). No-op if none."""
        with self._session() as session:
            self._splice_raw_in_conn(session, session_id)

    def fork_raw_context_tip(self, src_session_id: str, dst_session_id: str) -> None:
        """Give ``dst`` its OWN copy of ``src``'s context tip WHEN that tip is a RAW row, repointing
        ``dst``'s context_id at the copy — so a later supersede of ``src``'s raw never disturbs ``dst``'s
        inheritance. A SUMMARY tip is left SHARED as-is (the durable summary deltas are reused across the
        fork DAG). No-op when ``src`` has no tip. Call AFTER ``create_session(parent_session_id=src)``,
        which already points ``dst`` at ``src``'s tip."""

        with self._session() as session:
            prow = (
                session.execute(text("SELECT context_id FROM sessions WHERE id = :sid"), {"sid": src_session_id})
                .mappings()
                .first()
            )
            tip = int(prow["context_id"]) if prow and prow["context_id"] is not None else None
            if tip is None:
                return
            trow = (
                session.execute(
                    text("SELECT content, tags, parent_id, is_raw FROM session_contexts WHERE id = :tid"),
                    {"tid": tip},
                )
                .mappings()
                .first()
            )
            if trow is None or not trow["is_raw"]:
                return
            result = session.execute(
                text(
                    "INSERT INTO session_contexts(session_id, content, tags, parent_id, is_raw) "
                    "VALUES (:sid, :content, :tags, :pid, 1) RETURNING id"
                ),
                {"sid": dst_session_id, "content": trow["content"], "tags": trow["tags"], "pid": trow["parent_id"]},
            )
            new_id = int(result.scalar() or 0)
            session.execute(
                text("UPDATE sessions SET context_id = :cid WHERE id = :sid"), {"cid": new_id, "sid": dst_session_id}
            )

    def write_checkpoint(
        self,
        *,
        session_id: str,
        user_id_int: int = 1,
        project_id_int: int = 1,
        findings: list[dict[str, Any]] | None = None,
        facts: list[dict[str, Any]] | None = None,
        compact_context: str | None = None,
        tags: str | None = None,
        supersede_raw: bool = False,
    ) -> dict[str, Any]:
        """Write one session-end extraction (findings + facts + context delta) atomically (j8).

        All supplied fields land in a SINGLE transaction. Independence is at the *parse*
        layer — the caller passes only what parsed, so findings/facts still persist when
        ``compact_context`` is None. The ``session_contexts`` row (``content`` is NOT NULL)
        is written only when ``compact_context`` is given and carries the ``tags`` slice;
        its ``parent_id`` is the session's current ``context_id``, which is then advanced
        to the new row. Lexical /recall is served by ``session_context_embeddings.search_tsv``
        (the per-sentence tsvector, written by ``store_context_embedding``), not this row.
        Returns the created ids.

        ``supersede_raw`` (reach-back fold): splice out the session's verbatim RAW row in the SAME
        transaction as the summary INSERT, so the RAW (the durable source of truth for that prior
        context) is dropped ONLY once its summary replacement is committed. A write failure rolls the
        whole txn back — RAW row intact, no data loss. Honoured only when ``compact_context`` is given
        (no replacement → nothing to supersede).

        Each ``findings``/``facts`` entry must be a kwargs dict for the matching
        ``_in_conn`` helper (findings: title/body/confidence/entity_*; facts:
        content/scope/category/tags/trust).
        """

        findings = findings or []
        facts = facts or []
        finding_ids: list[int] = []
        fact_ids: list[int] = []
        context_id: int | None = None
        with self._session() as session:
            # _promote_user_findings_in_conn / _get_or_create_project_memory_in_conn are now
            # migrated (SOFT-1338) to accept an SA session directly — no raw-conn bridge needed.
            for f in findings:
                finding_ids.append(
                    self._promote_user_findings_in_conn(
                        session, session_id=session_id, user_id_int=user_id_int, project_id_int=project_id_int, **f
                    )
                )
            for ft in facts:
                fid, _ = self._get_or_create_project_memory_in_conn(
                    session, user_id_int=user_id_int, project_id_int=project_id_int, session_id=session_id, **ft
                )
                fact_ids.append(fid)
            if compact_context:
                old = None
                if supersede_raw:
                    # Locate the RAW row to supersede. The summary parents onto the RAW's parent (taking
                    # its chain position) and, once inserted, RE-POINTS the RAW's embeddings onto itself
                    # (via _supersede_raw_in_conn) rather than deleting them — the folded content stays
                    # searchable. Atomic with the INSERT: any throw rolls back and the RAW survives.
                    old = (
                        session.execute(
                            text(
                                "SELECT id, parent_id FROM session_contexts WHERE session_id = :sid AND is_raw = 1 "
                                "ORDER BY id DESC LIMIT 1"
                            ),
                            {"sid": session_id},
                        )
                        .mappings()
                        .first()
                    )
                if old is not None:
                    parent_id = old["parent_id"]
                else:
                    prow = (
                        session.execute(text("SELECT context_id FROM sessions WHERE id = :sid"), {"sid": session_id})
                        .mappings()
                        .first()
                    )
                    parent_id = int(prow["context_id"]) if prow and prow["context_id"] is not None else None
                result = session.execute(
                    text(
                        "INSERT INTO session_contexts(session_id, content, tags, parent_id) VALUES (:sid, :content, :tags, :pid) RETURNING id"
                    ),
                    {"sid": session_id, "content": compact_context, "tags": tags, "pid": parent_id},
                )
                context_id = int(result.scalar() or 0)
                if old is not None:
                    self._supersede_raw_in_conn(
                        session, int(old["id"]), context_id
                    )  # re-point raw embeddings → summary
                session.execute(
                    text("UPDATE sessions SET context_id = :cid WHERE id = :sid"),
                    {"cid": context_id, "sid": session_id},
                )
        result_payload: dict[str, Any] = {
            "finding_ids": finding_ids,
            "fact_ids": fact_ids,
            "context_id": context_id,
        }
        return result_payload

    def get_session_context_chain(self, session_id: str, *, cross_sessions: bool = True) -> list[dict[str, Any]]:
        """Return the context chain for ``session_id``, chronological order.

        Traverses tip → root via ``parent_id``, then reverses to root → tip. Each entry is a dict
        ``{"id": int, "content": str, "is_raw": bool}`` so callers can distinguish RAW
        (verbatim transcript) rows from LLM-summary rows. Returns an empty list when the
        session has no context rows yet.

        ``cross_sessions`` (default True) follows ``parent_id`` across session boundaries — forked
        sessions share a common ancestor chain, so the full inherited context is returned. Set it
        False to bound the walk to THIS session's own rows: the traversal stops as soon as it
        reaches a row belonging to another session (an ancestor/fork parent), so only rows whose
        ``session_id`` matches are returned (e.g. the j12 vault export, which wants just this
        session's deltas + RAW transcript).
        """

        row = self.get_session(session_id)
        if not row or row.get("context_id") is None:
            return []
        entries: list[dict[str, Any]] = []
        with self._session() as session:
            current_id: int | None = row["context_id"]
            seen: set[int] = set()  # cycle guard: a corrupted/external cyclic parent_id must not spin forever
            while current_id is not None and current_id not in seen:
                seen.add(current_id)
                ctx = (
                    session.execute(
                        text("SELECT id, session_id, content, parent_id, is_raw FROM session_contexts WHERE id = :cid"),
                        {"cid": current_id},
                    )
                    .mappings()
                    .first()
                )
                if ctx is None:
                    break
                if not cross_sessions and ctx["session_id"] != session_id:
                    break  # reached an ancestor/fork-parent row — bound the walk to this session
                entries.append({"id": int(ctx["id"]), "content": ctx["content"], "is_raw": bool(ctx["is_raw"])})
                current_id = ctx["parent_id"]
        entries.reverse()
        return entries

    def get_session_context_tags(self, session_id: str) -> list[str]:
        """Union of all tag slices across the session's context chain (j12, SOFT-1597).

        Walks tip → root via ``parent_id`` (same traversal as ``get_session_context_chain``,
        crossing session boundaries), reads each row's ``tags`` column — stored as a
        whitespace-separated lowercase string by the extractor (see ``bg_review._normalize_tags``)
        — splits, unions, and returns them sorted. NULL/blank tag rows contribute nothing.
        Returns ``[]`` when the session has no context rows or none carry tags.
        """

        row = self.get_session(session_id)
        if not row or row.get("context_id") is None:
            return []
        tags: set[str] = set()
        with self._session() as session:
            current_id: int | None = row["context_id"]
            seen: set[int] = set()  # cycle guard: a corrupted/external cyclic parent_id must not spin forever
            while current_id is not None and current_id not in seen:
                seen.add(current_id)
                ctx = (
                    session.execute(
                        text("SELECT tags, parent_id FROM session_contexts WHERE id = :cid"), {"cid": current_id}
                    )
                    .mappings()
                    .first()
                )
                if ctx is None:
                    break
                if ctx["tags"]:
                    tags.update(ctx["tags"].split())
                current_id = ctx["parent_id"]
        return sorted(tags)

    def search_sessions(
        self,
        query: str,
        project_id: int,
        *,
        router: ModelRouter | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """NL session discovery — find a past session by describing what it was about (HYBRID, two-channel).

        ``router`` is the caller's ``ModelRouter`` (the gateway threads ``self._router``); it's the metered
        seam the semantic channel embeds the query through. Omitted (``None``) — e.g. a direct ``StateDB``
        caller with no gateway, or a test — disables the semantic channel, so search runs lexical-only.

        Scoped to ``project_id`` (the current project), NOT the whole user — recall stays within the work
        you're doing. ``project_id`` is user-specific (``projects.user_id`` + ``UNIQUE(user_id, name)``),
        so this is inherently per-user-safe (a project id belongs to exactly one user; no cross-user leak)
        and strictly narrower than user scope. Two INDEPENDENT retrievers, each returning its own
        top-``limit`` sessions, then fused:

          * LEXICAL  — tsvector match of the query against the per-sentence
            ``session_context_embeddings.search_tsv`` (OR-of-tokens ``to_tsquery`` via ``_or_tsquery``),
            top-``limit`` sessions by best ``ts_rank`` (``_lexical_candidates``). A session matches if ANY
            of its sentences share ANY query term — so terms split across different sentences of one session
            still recall it; scoped to ``project_id``. Same rows the semantic channel embeds — the two
            channels share a source.
          * SEMANTIC — the query embedding (``_embed_query``) run as a cosine KNN over
            ``session_context_embeddings``, top-``limit`` sessions by best cosine (``_semantic_candidates``).
            A FIRST-CLASS recall channel: a paraphrase with ZERO tag-token overlap still surfaces here — the
            lexical channel alone never could. Runs via pgvector (SOFT-1843); when the ``vector`` extension
            is absent or the query can't be embedded, the channel degrades to ``[]``. See
            ``_semantic_candidates`` for the degrade contract.

        The two candidate sets are UNIONED, then ranked by SCORE-GAP RRF (SG-RRF) — a magnitude-aware,
        calibrated, max-pooled variant of RRF (see the module-level constants for the full rationale). Each
        channel's score ``s∈[0,1]`` (pool-relative ``|ts_rank|/max`` for lexical; cosine CALIBRATED to the
        embedder's band for semantic) becomes an effective rank ``e = 1 + _RRF_GAP_SCALE·(1−s)`` — so a big
        score drop costs many rank units and a tiny drop costs few (vs flat 1,2,3). Sessions are fused by
        MAX (a session is as good as its best channel) with a slight semantic weight edge:
        ``score = max(wL/(_RRF_K+e_lex), wS/(_RRF_K+e_sem))``. The MAX avoids the additive dual-channel
        bias that buried strong lexical-only sessions. The semantic channel is silently absent when there's
        no ``OPENAI_API_KEY`` (query can't embed) or the ``vector`` extension isn't installed: search then
        degrades to the lexical channel alone (the per-channel weight scales uniformly, so ranking is
        unaffected).

        Fork peers are NOT suppressed: a parent and its ``fork``/``detach`` peer both surface when both
        match. Delegate children ARE suppressed (SOFT-2094): a ``spawn_kind='delegate'`` session is an
        autonomous background worker that belongs in the SubagentsPanel, not ``/recall`` discovery, so it is
        dropped from results (still reachable directly by id). Lineage rides along as ``parent_session_id``
        (the ``sessions`` FK, never the context DAG), paired with ``spawn_kind`` (fork | detach | delegate)
        so the caller can name the edge exactly. Each returned
        dict carries the session's columns, the matching delta's ``tags``, the owning project's
        ``project_name`` (identity) and ``project_display_name`` (label — see :meth:`_recall_row`),
        ``score`` (the fused score), and ``rank`` (the matched delta's ``ts_rank`` for a lexical hit,
        ``None`` for a semantic-only hit). Returns ``[]`` when neither channel yields a candidate
        (blank/token-less query with no semantic hit, or no embeddings) — discovery must not raise.
        """
        # CONCURRENT recall: run the SEMANTIC channel (query embed + pgvector KNN — network + DB) on a
        # background thread via _spawn_bg while the LEXICAL channel (tsvector, DB) runs on this calling
        # thread, then join before merging. The semantic channel owns its own SA Session + embed call, so
        # the two channels touch no shared mutable state. The lexical-only degrade path is PRESERVED: with
        # no key or without the `vector` extension, `_semantic_candidates` returns [] and the fusion below
        # runs lexical-only exactly as before.
        sem_box: dict[str, Any] = {}

        def _run_semantic() -> None:
            try:
                sem_box["result"] = self._semantic_candidates(self._embed_query(query, router), project_id, limit)
            except Exception:  # noqa: BLE001 — discovery must never raise; degrade to lexical-only
                logger.warning("semantic recall channel failed; degrading to lexical-only", exc_info=True)
                sem_box["result"] = []

        sem_thread = self._spawn_bg(_run_semantic, name="ScigentRecallSemantic")
        lexical = self._lexical_candidates(query, project_id, limit)  # {sid: display row}, best-rank order
        sem_thread.join()
        semantic = sem_box.get("result", [])  # [(sid, ctx_id, cosine)]
        if not lexical and not semantic:
            return []

        # Per-channel score → magnitude-preserving effective rank e = 1 + GAP·(1−s). Lexical s is the
        # pool-relative |ts_rank|/max; semantic s is the cosine CALIBRATED so an excellent match → 1.0 (and
        # so starts level with the lexical top). Fuse by MAX (best channel), slight semantic edge.
        max_abs = max((abs(float(r["rank"] or 0.0)) for r in lexical.values()), default=0.0) or 1.0
        lex_e = {
            sid: 1.0 + _RRF_GAP_SCALE * (1.0 - abs(float(r["rank"] or 0.0)) / max_abs) for sid, r in lexical.items()
        }
        sem_e = {sid: 1.0 + _RRF_GAP_SCALE * (1.0 - self._calibrate_cosine(cos)) for sid, _ctx, cos in semantic}
        # Union order: semantic-first (intersection kept in the semantic list), then lexical-only — the
        # stable tie-break, favoring the priority (semantic) channel.
        order = [sid for sid, _, _ in semantic] + [sid for sid in lexical if sid not in sem_e]
        scored = {
            sid: max(
                _RRF_LEXICAL_WEIGHT / (_RRF_K + lex_e[sid]) if sid in lex_e else 0.0,
                _RRF_SEMANTIC_WEIGHT / (_RRF_K + sem_e[sid]) if sid in sem_e else 0.0,
            )
            for sid in order
        }

        # Display rows: lexical hits already carry full rows; fetch the semantic-only sessions, tagging
        # each with its best-matching (KNN-closest) delta's tags.
        rows = dict(lexical)
        rows.update(self._display_rows({sid: ctx for sid, ctx, _ in semantic if sid not in lexical}))

        # SOFT-2094 / SOFT-2705: /recall discovery targets only real user-facing sessions — a root/host
        # session (``spawn_kind IS NULL``) or a ``/fork`` / ``/detach`` peer (fork-not-suppressed
        # invariant) — via ``_RECALL_KEEP_SPAWN_KINDS``. It EXCLUDES machine-spawned specialist children
        # (a ``spawn_kind='delegate'`` worker, and any future machine kind) by ALLOWLIST default-drop.
        # Filtered here (post-fusion) rather than in each channel's SQL so the pgvector KNN path stays
        # free of a `sessions` join; every display row carries `spawn_kind`.
        # `order ⊆ rows` holds today (FK-enforced, no `sessions` hard-delete), but this dereferences ALL of
        # `order` (not just the top-`limit` slice the nlargest loop reads), so guard the lookup: a future
        # lifecycle change can't turn a missing display row into a KeyError that aborts discovery. The miss
        # is logged (not silently dropped) so an FK/lifecycle regression surfaces instead of vanishing.
        kept: list[str] = []
        for sid in order:
            row = rows.get(sid)
            if row is None:
                logger.warning("recall: session %s is in the fusion order but has no display row; skipping", sid)
                continue
            if row["spawn_kind"] in _RECALL_KEEP_SPAWN_KINDS:
                kept.append(sid)
        order = kept

        out: list[dict[str, Any]] = []
        # nlargest is O(n log limit) and stably == sorted(reverse=True)[:limit], so the semantic-first
        # `order` is preserved as the tie-break (mirrors search_memory / search_findings).
        for sid in heapq.nlargest(limit, order, key=lambda s: scored[s]):
            row = dict(rows[sid])
            row["score"] = scored[sid]
            out.append(row)
        return out

    @staticmethod
    def _calibrate_cosine(cosine: float) -> float:
        """Map a raw cosine to a [0,1] quality via the embedder's empirical band (``_COSINE_FLOOR`` =
        unrelated-text level, ``_COSINE_CEIL`` = excellent-match level). This lets an excellent cosine
        reach 1.0 — starting level with the lexical channel's relative top — instead of being penalized
        for not being a (never-reached) perfect 1.0."""
        return min(1.0, max(0.0, (cosine - _COSINE_FLOOR) / (_COSINE_CEIL - _COSINE_FLOOR)))

    @staticmethod
    def _or_tsquery(query: str) -> str:
        """Build a Postgres OR-of-tokens ``tsquery`` string (``'a | b | c'``) from the query's
        alphanumeric tokens — lowercased, deduped, order-preserving. ``""`` when the query has no
        usable token (caller returns empty without issuing SQL).

        OR (``|``), not the AND of ``plainto_tsquery``, is deliberate: the lexical channel matches
        a row that shares ANY query term, so a wide recall-oriented pool reaches the reranker/fusion
        (which then narrows on precise scoring). This matters most for ``_lexical_candidates``, where
        ``search_tsv`` is PER-SENTENCE: under AND a session with "kras" in one sentence and "apoptosis"
        in another matches neither sentence and is lost; under OR each sentence matches its own term and
        the session surfaces. Tokens are ``[0-9a-zA-Z]+`` so they can't inject ``tsquery`` operators;
        the result is passed to ``to_tsquery('simple', :q)``."""
        seen: dict[str, None] = {}
        for tok in _LEX_TOKEN_RE.findall(query.lower()):
            seen.setdefault(tok, None)
        return " | ".join(seen)

    def _lexical_candidates(self, query: str, project_id: int, limit: int) -> dict[str, dict[str, Any]]:
        """LEXICAL channel — top-``limit`` sessions (in ``project_id``) by best tsvector ts_rank over the
        per-sentence ``session_context_embeddings.search_tsv`` (the descriptive sentences — the SAME rows the
        semantic channel embeds, NOT the human-facing keyword tags), as ``{session_id: display_row}`` in
        best-first order. Each row carries the session columns + ``project_name``/``project_display_name``
        (identity + label, see :meth:`_recall_row`) + the best-matching delta's
        ``tags`` (the keyword display, joined from ``session_contexts``) + ``rank`` (the best sentence's
        ts_rank). Matching is OR-of-tokens (``_or_tsquery`` → ``to_tsquery``): a session surfaces if ANY of
        its sentences share ANY query term — so a query spanning terms that live in DIFFERENT sentences of the
        same session still recalls it (per-sentence AND would lose it). Coverage spans every compression
        cycle, not just the tip. Empty for a token-less query or a project with no matching sentences yet."""

        match = self._or_tsquery(query)
        if not match:
            return {}
        # DISTINCT ON (s.id) collapses to one row per session, picking the
        # highest-ranked matching sentence's row (ORDER BY inside the DISTINCT
        # ON scope determines which). The outer wrapper then re-orders by
        # lex_rank and applies LIMIT — so LIMIT is a true session cap, not
        # a match-count cap. Without this, a session with N matching
        # sentences consumes N slots of LIMIT.
        sql = text(
            """
            SELECT * FROM (
                SELECT DISTINCT ON (s.id)
                    s.id, s.started_at, s.project_id, s.parent_session_id, s.spawn_kind,
                    s.title,
                    p.name AS project_name,
                    COALESCE(p.display_name, p.name) AS project_display_name,
                    sc.tags AS tags,
                    ts_rank(sce.search_tsv, to_tsquery('simple', :match)) AS lex_rank
                FROM session_context_embeddings sce
                JOIN session_contexts sc ON sc.id = sce.context_id
                JOIN sessions s ON s.id = sc.session_id
                LEFT JOIN projects p ON p.id = s.project_id
                WHERE sce.search_tsv @@ to_tsquery('simple', :match)
                  AND s.project_id = :project_id
                  -- /recall keeps only real user sessions (host/fork/detach); drops machine
                  -- specialist children (delegate, reviewer). Mirrors the post-fusion allowlist.
                  AND (s.spawn_kind IS NULL OR s.spawn_kind IN ('fork', 'detach'))
                ORDER BY s.id, ts_rank(sce.search_tsv, to_tsquery('simple', :match)) DESC
            ) dedup
            ORDER BY lex_rank DESC
            LIMIT :limit
            """
        )
        with self._session() as session:
            rows = (
                session.execute(
                    sql,
                    {"match": match, "project_id": project_id, "limit": limit},
                )
                .mappings()
                .all()
            )
        return {r["id"]: {**self._recall_row(r, r["tags"]), "rank": r["lex_rank"]} for r in rows}

    @staticmethod
    def _recall_row(r: Any, tags: str | None) -> dict[str, Any]:
        """The LEAN ``/recall`` display row — only the fields the renderer reads (``id``, ``started_at``,
        ``project_id`` + ``project_name`` + ``project_display_name``, ``title``, ``tags``,
        ``parent_session_id``, ``spawn_kind``).
        ``tags`` is passed in because its source differs per channel (the matched delta for search, the
        tip for recents). Search adds ``score`` + ``rank``. Deliberately omits
        ``user_id``/``context_id``/``status`` — nothing downstream reads them.

        ``project_name`` is the project's immutable IDENTITY and ``project_display_name`` the label a
        renderer should print (SOFT-3155 follow-on). Both are carried because this row feeds both
        kinds of consumer: ``/recall``'s human listing wants the label, while anything that turns a
        recall hit back into a partition (a switch, a repoint) needs the identity. The existing key
        keeps its existing meaning so no unreviewed consumer silently starts rendering — or worse,
        resolving — the wrong string.

        ``title`` (SOFT-2824) is read defensively: every in-tree SELECT feeding this helper supplies
        ``s.title``, but a row that doesn't (an older caller, a hand-built test row) degrades to ``None``
        — the same "no title, fall back to tags" state a legacy session row is in.
        ``project_display_name`` is read the same defensive way and falls back to ``project_name``,
        which is exactly the ``COALESCE`` the SELECTs apply."""
        return {
            "id": r["id"],
            "started_at": r["started_at"],
            "title": r["title"] if "title" in r else None,
            "project_id": r["project_id"],
            "project_name": r["project_name"],
            "project_display_name": (r["project_display_name"] if "project_display_name" in r else r["project_name"]),
            "tags": tags,
            "parent_session_id": r["parent_session_id"],
            "spawn_kind": r["spawn_kind"],
        }

    def _semantic_candidates(
        self, query_vec: np.ndarray | None, project_id: int, limit: int
    ) -> list[tuple[str, int, float]]:
        """SEMANTIC channel — Postgres pgvector cosine KNN over ``session_context_embeddings.embedding_vec``,
        scoped to ``project_id``, deduped to best-per-session, returning the SIMILARITY (``1 - distance``).

        KNN runs per-SENTENCE (one embedding row per sentence), so we over-fetch a pool and collapse to the
        single closest context per session (the first occurrence in distance-ascending order). Returns EVERY
        distinct session in the fetched pool (up to ``max(limit * 5, 20)``), NOT a ``limit``-truncated slice —
        the lower-similarity tail is delegate-drop backfill (SOFT-2094): this channel can't cheaply filter
        delegate children (its KNN deliberately avoids a ``sessions`` join), so ``search_sessions`` drops them
        post-fusion and needs non-delegate spares to still fill ``limit``. Handing fusion the whole
        already-fetched pool gives that drop maximum backfill at ZERO extra DB cost, so a delegate-dominated
        top-``limit`` can only shrink the result below ``limit`` if delegates dominate the ENTIRE pool (the
        honest bound). Returns ``[(session_id, context_id, cosine_similarity), ...]`` in descending-similarity
        order — the same contract ``search_sessions``' fusion consumes via ``_calibrate_cosine``.

        Returns ``[]`` (FTS-only degrade) when the ``vector`` extension isn't installed
        (``_vec_enabled`` False), when the query couldn't be embedded (``query_vec is None``), or on a
        query-time DB error."""
        if not self._vec_enabled or query_vec is None:
            return []
        # Bind the vector as a pgvector TEXT literal cast with CAST(... AS vector) — no numpy binding /
        # register_vector / pgvector-python dependency (see the module contract).
        qlit = "[" + ",".join(str(float(x)) for x in np.asarray(query_vec, dtype=np.float32)) + "]"
        pool = max(limit * 5, 20)  # over-fetch: KNN is per-sentence; dedup to best-per-session below.
        try:
            with self._session() as session:
                # Project scope is applied via the DENORMALIZED e.project_id (mirrors the old vec0 metadata
                # column) so it sits on the same row as the vector — no join to `sessions` needed. That copy
                # is only as true as its maintenance: every writer of `sessions.project_id`
                # (`move_session_to_project`, `restore_session_projects`, `delete_project`) re-stamps it in
                # the same transaction (SOFT-3155), which is what keeps THIS channel's partition identical to
                # the `s.project_id` one `_lexical_candidates` gets for free from its join. This lets
                # the planner pick the cheapest path: a selective project → B-tree(project_id) subset + exact
                # top-K (100% recall); a large project → HNSW graph walk. hnsw.iterative_scan keeps the HNSW
                # walk producing candidates until LIMIT rows pass the project filter (pgvector 0.8) — else a
                # selective project could return < limit when the graph's nearest nodes are other projects.
                # strict_order preserves distance ordering, which the best-per-session dedup below relies on.
                #
                # INVARIANT: `SET LOCAL` binds to the CURRENT transaction and is a SILENT no-op if the
                # Session is ever switched to AUTOCOMMIT — Postgres discards `SET LOCAL` outside a txn
                # block (WARNING-only, no error). That would silently drop iterative HNSW filtering and
                # under-fetch semantic recall on selective projects, with no test to catch it. This works
                # today only because `_session()` is non-autocommit and this is the FIRST statement, so it
                # opens the implicit txn this SET LOCAL binds to. The SHOW below verifies the setting stuck
                # so a future AUTOCOMMIT refactor fails LOUD instead of silently degrading recall.
                session.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
                applied = session.execute(text("SHOW hnsw.iterative_scan")).scalar()
                if applied != "strict_order":
                    logger.warning(
                        "hnsw.iterative_scan did not take effect (got %r, expected 'strict_order') — SET LOCAL "
                        "was likely discarded because _session() is no longer transactional (AUTOCOMMIT?). "
                        "Semantic recall will under-fetch on selective projects (iterative HNSW filtering off). "
                        "See SOFT-1843 _semantic_candidates.",
                        applied,
                    )
                rows = (
                    session.execute(
                        text(
                            "SELECT sc.session_id AS sid, e.context_id AS cid, "
                            "       1 - (e.embedding_vec <=> CAST(:qlit AS vector)) AS cosine "
                            "FROM session_context_embeddings e "
                            "JOIN session_contexts sc ON sc.id = e.context_id "
                            "WHERE e.embedding_vec IS NOT NULL AND e.project_id = :project_id "
                            "ORDER BY e.embedding_vec <=> CAST(:qlit AS vector) "
                            "LIMIT :pool"
                        ),
                        {"qlit": qlit, "project_id": project_id, "pool": pool},
                    )
                    .mappings()
                    .all()
                )
        except sa_exc.OperationalError:
            logger.warning("semantic KNN query failed; degrading to lexical-only", exc_info=True)
            return []
        # Rows are ordered by ascending cosine DISTANCE (== descending similarity). Keep the FIRST
        # occurrence per session (its closest context), preserving similarity order, over the WHOLE fetched
        # pool — no `limit` truncation (SOFT-2094). The pool (`max(limit*5, 20)` rows) is already in memory,
        # so returning every distinct session in it hands search_sessions' post-fusion delegate drop the
        # maximum backfill at zero extra DB cost; fusion + nlargest trim back to `limit`. This is
        # score-monotone but NOT output-equivalent to the old cap: a session that is both a lexical hit and a
        # weak semantic match beyond the old 3×limit can now fold its cosine into the fusion `max()` and climb
        # into the top-`limit` — results get more COMPLETE (never a lower-scored hit displacing a better one,
        # and no existing score decreases). Truncating here (the old fixed 3×limit cap) could starve the
        # post-fusion delegate drop and shrink /recall below `limit` when delegates crowded the top; the pool
        # is the honest bound instead.
        out: list[tuple[str, int, float]] = []
        seen: set[str] = set()
        for r in rows:
            sid = r["sid"]
            if sid in seen:
                continue
            seen.add(sid)
            out.append((sid, int(r["cid"]), float(r["cosine"])))
        return out

    def _display_rows(self, ctx_by_sid: dict[str, int]) -> dict[str, dict[str, Any]]:
        """Build display rows for SEMANTIC-only sessions (not already carried by the lexical channel):
        session columns + ``project_name``/``project_display_name`` (identity + label, see
        :meth:`_recall_row`) + the matched delta's ``tags`` (``ctx_by_sid[sid]``) + a
        ``None`` ``rank`` (no lexical match). ``{}`` for empty input."""

        if not ctx_by_sid:
            return {}
        sids = list(ctx_by_sid)
        ctx_ids = list(ctx_by_sid.values())
        sid_named = {f"s{i}": sid for i, sid in enumerate(sids)}
        sq = ", ".join(f":s{i}" for i in range(len(sids)))
        ctx_named = {f"c{i}": cid for i, cid in enumerate(ctx_ids)}
        cq = ", ".join(f":c{i}" for i in range(len(ctx_ids)))
        with self._session() as session:
            srows = (
                session.execute(
                    text(
                        f"""SELECT s.id, s.started_at, s.project_id, s.parent_session_id, s.spawn_kind,
                           s.title, p.name AS project_name,
                           COALESCE(p.display_name, p.name) AS project_display_name
                    FROM sessions s LEFT JOIN projects p ON p.id = s.project_id
                    WHERE s.id IN ({sq})"""
                    ),
                    sid_named,
                )
                .mappings()
                .all()
            )
            tags_by_ctx = {
                int(r["id"]): r["tags"]
                for r in session.execute(
                    text(f"SELECT id, tags FROM session_contexts WHERE id IN ({cq})"),
                    ctx_named,
                )
                .mappings()
                .all()
            }
        # rank=None marks a semantic-only hit (no lexical ts_rank); tags come from the KNN-closest delta.
        return {r["id"]: {**self._recall_row(r, tags_by_ctx.get(ctx_by_sid[r["id"]])), "rank": None} for r in srows}

    def recent_sessions(
        self,
        user_id: int,
        *,
        limit: int = 20,
        include_archived: bool = True,
    ) -> list[dict[str, Any]]:
        """`/recall` with no query — the user's most-recently-STARTED sessions from the ``sessions``
        table, newest first. Same lean display row as ``search_sessions`` (see ``_recall_row``):
        ``project_name``/``project_display_name`` + ``spawn_kind`` lineage + the tip context row's ``tags`` (via
        ``sessions.context_id``), so ``/recall`` renders a no-arg listing identically to a search (no
        ``score``/``rank`` — there's no query to rank against). **Scope divergence (deliberate):** this is
        ``user_id``-scoped (cross-project — your recent work everywhere), whereas ``search_sessions`` is
        ``project_id``-scoped. The no-arg listing is a "what was I just doing" recency view across projects;
        a keyword search narrows to the project you're in. Ordered by ``started_at`` DESC (the available
        recency proxy — no last-active column yet). Machine specialist children are EXCLUDED via the
        SAME allowlist as ``search_sessions`` (SOFT-2094 / SOFT-2705): only roots (NULL ``spawn_kind``) +
        ``/fork`` / ``/detach`` peers are listed; ``spawn_kind='delegate'`` (SubagentsPanel workers) and
        any future machine kind are dropped by default. Read-only; never raises on a missing
        project/context (LEFT JOINs).

        ``include_archived`` defaults to ``True`` for internal/CLI compatibility. Web list callers
        opt out explicitly so the archive predicate is applied before the recency ``LIMIT``.
        """

        archived_filter = "" if include_archived else "AND s.archived IS FALSE"

        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        f"""
                SELECT
                    s.id, s.started_at, s.project_id, s.parent_session_id, s.spawn_kind,
                    s.title, s.archived,
                    p.name AS project_name,
                    COALESCE(p.display_name, p.name) AS project_display_name,
                    sc.tags AS tags
                FROM sessions s
                LEFT JOIN projects p ON p.id = s.project_id
                LEFT JOIN session_contexts sc ON sc.id = s.context_id
                WHERE s.user_id = :user_id
                  -- SOFT-2705: keep only real user sessions (host/fork/detach); drop machine
                  -- specialist children (delegate + any future kind). Mirrors search_sessions.
                  AND (s.spawn_kind IS NULL OR s.spawn_kind IN ('fork', 'detach'))
                  {archived_filter}
                ORDER BY s.started_at DESC, s.sort_ns DESC
                LIMIT :limit
                """
                    ),
                    {"user_id": user_id, "limit": limit},
                )
                .mappings()
                .all()
            )
        return [{**self._recall_row(r, r["tags"]), "archived": bool(r["archived"])} for r in rows]

    def session_display_meta(self, session_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Display ``title`` + tip-context ``tags`` + ``project_name``/``project_display_name`` for a set
        of session ids, in ONE
        query — the enrichment behind the ``/switch`` (no-arg) MRU listing, which knows only the resident
        ids. Same sources as ``recent_sessions`` (``sessions.title``; ``sessions.context_id`` →
        ``session_contexts.tags``), so ``/switch``, ``/recall`` and the web sidebar all name a session the
        same way — ``title`` carries the SOFT-2824 first-message name and ``tags`` remains the fallback
        for rows seeded before it. Returns
        ``{id: {"title", "tags", "project_name", "project_display_name"}}``; an id with no
        title / context row / project resolves to ``None`` (LEFT JOINs). Empty input → ``{}``.

        ``project_name`` is the immutable IDENTITY, ``project_display_name`` the label to print
        (SOFT-3155 follow-on) — the same two-key contract :meth:`_recall_row` documents, so a listing
        that renders one of these shapes renders the other identically. A missing project LEFT-JOINs
        to ``None`` in BOTH keys (``COALESCE`` over two NULLs is NULL), which is the pre-existing
        "unknown project" state, not a new one."""

        if not session_ids:
            return {}
        named = {f"s{i}": sid for i, sid in enumerate(session_ids)}
        qmarks = ", ".join(f":s{i}" for i in range(len(session_ids)))
        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        f"""
                SELECT s.id AS id, s.title AS title, p.name AS project_name,
                       COALESCE(p.display_name, p.name) AS project_display_name, sc.tags AS tags
                FROM sessions s
                LEFT JOIN projects p ON p.id = s.project_id
                LEFT JOIN session_contexts sc ON sc.id = s.context_id
                WHERE s.id IN ({qmarks})
                """
                    ),
                    named,
                )
                .mappings()
                .all()
            )
        return {
            r["id"]: {
                "title": r["title"],
                "tags": r["tags"],
                "project_name": r["project_name"],
                "project_display_name": r["project_display_name"],
            }
            for r in rows
        }

    # ---------- messages ----------

    def append_messages(
        self,
        session_id: str,
        messages: Iterable[Mapping[str, Any]],
        *,
        flush_from: int = 0,
    ) -> list[int]:
        """Append messages from index ``flush_from`` onward. Returns the assigned ``messages.id`` row
        ids of the WRITTEN slice, in write order (SOFT-1776) — so a caller can ack each newly-persisted
        user row by its durable id (the ``session.input.consumed`` signal). The running persistence
        cursor is ``flush_from + len(returned_ids)``.

        Each message's CONTENT lands once in ``messages``; its association to ``session_id`` is a row in
        the ``session_messages`` join (so the same content row can later be shared by a fork).

        SOFT-3072: the batch takes this session's SHARED transcript-append advisory lock as its FIRST
        statement — before the first ``nextval`` — and holds it for the whole transaction. Shared, so
        appends never serialise against each other; see :func:`_transcript_lock_key` for what
        :meth:`freeze_share_pin`'s exclusive counterpart buys with it. One extra round trip per FLUSH
        (not per message), on a path that already issues two statements per row."""

        msgs = list(messages)
        if flush_from < 0:
            flush_from = 0
        to_write = msgs[flush_from:]
        if not to_write:
            return []
        row_ids: list[int] = []
        with self._session() as session:
            session.execute(
                text("SELECT pg_advisory_xact_lock_shared(:cls, :key)"),
                {"cls": _TRANSCRIPT_LOCK_CLASS, "key": _transcript_lock_key(session_id)},
            )
            for i, msg in enumerate(to_write):
                msg_result = session.execute(
                    text(
                        """
                    INSERT INTO messages(
                        turn_id, role, content, thinking, thinking_duration_s, tool_calls,
                        content_offset, ingress_text
                    )
                    VALUES (
                        :turn_id, :role, :content, :thinking, :thinking_duration_s, :tool_calls,
                        :content_offset, :ingress_text
                    )
                    RETURNING id
                    """
                    ),
                    {
                        "turn_id": msg.get("turn_id", flush_from + i),
                        "role": msg.get("role", "user"),
                        "content": json.dumps(msg.get("content", ""))
                        if not isinstance(msg.get("content"), str)
                        else msg.get("content"),
                        "thinking": msg.get("thinking"),
                        # SOFT-3071: the thought's measured wall-clock span in seconds. Absent on
                        # every row whose turn had no live thinking consumer, which is a NULL column
                        # and the renderer's honest "Thought" with no time phrase.
                        "thinking_duration_s": msg.get("thinking_duration_s"),
                        "tool_calls": json.dumps(msg["tool_calls"]) if msg.get("tool_calls") else None,
                        # SOFT-2270: where the user's text begins when a prefix was injected (else None).
                        "content_offset": msg.get("content_offset"),
                        # SOFT-3410: exact pre-injection human identity; never synthesized for machine rows.
                        "ingress_text": msg.get("ingress_text"),
                    },
                )
                message_id = int(msg_result.scalar() or 0)
                row_ids.append(message_id)
                session.execute(
                    text("INSERT INTO session_messages(message_id, session_id) VALUES (:message_id, :session_id)"),
                    {"message_id": message_id, "session_id": session_id},
                )
        return row_ids

    def append_turn_failure(
        self,
        session_id: str,
        turn_id: int,
        envelope: Mapping[str, Any],
    ) -> int:
        """Append one display-only turn failure through the transcript transaction."""
        from scigent.state.transcript import TURN_FAILURE_ROLE, encode_turn_failure

        row_ids = self.append_messages(
            session_id,
            [
                {
                    "role": TURN_FAILURE_ROLE,
                    "turn_id": turn_id,
                    "content": encode_turn_failure(envelope),
                }
            ],
        )
        return row_ids[0]

    def get_message_content_blocks(self, message_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
        """Bulk-fetch attachment content blocks for ``message_ids``, for ``SessionHost``'s transcript
        projection to merge into ``data.content`` alongside the row's own text (SOFT-2140 A2).
        READ-ONLY since the web upload path was removed (2026-12-22): nothing writes
        ``message_attachments`` any more; legacy rows still render. Missing ``message_id``s
        are simply absent from the returned dict — a row with no attachment carries none."""
        if not message_ids:
            return {}
        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        "SELECT message_id, content_blocks FROM message_attachments WHERE message_id IN :ids"
                    ).bindparams(bindparam("ids", expanding=True)),
                    {"ids": message_ids},
                )
                .mappings()
                .all()
            )
        return {r["message_id"]: json.loads(r["content_blocks"]) for r in rows}

    def register_bg(self, thread: threading.Thread) -> None:
        """Register a not-yet-started fire-and-forget daemon thread so ``flush_background`` can await it
        at shutdown (else a process-exit sweep kills it mid-write). Prunes finished threads; the CALLER
        starts ``thread``. This is the entry point for threads spawned OUTSIDE StateDB — the agent's
        close/checkpoint/rehydrate writes and compression's checkpoint write — so every durable background
        write lands in one registry. The in-StateDB clone uses ``_spawn_bg`` (which calls this)."""
        with self._bg_lock:
            self._bg_threads = [t for t in self._bg_threads if t.is_alive()]
            self._bg_threads.append(thread)

    def register_and_start_bg(self, thread: threading.Thread) -> None:
        """Atomically register AND start a fire-and-forget daemon thread under ``_bg_lock``.

        Closes the register-then-start window that ``register_bg(t)`` + ``t.start()`` opens:
        between those two calls the thread is registered but ``is_alive()`` is False, so a
        concurrent ``flush_background`` (which snapshots only live threads) SKIPS it — and a
        process-exit sweep can then kill the write mid-flight. Starting the thread while still
        holding ``_bg_lock`` means ``flush_background`` (which snapshots under the SAME lock)
        can never observe this thread registered-but-not-alive: it either hasn't seen the append
        yet, or sees it already started. Use this instead of ``register_bg`` + ``.start()`` for
        threads that must be reliably joined at shutdown."""
        with self._bg_lock:
            self._bg_threads = [t for t in self._bg_threads if t.is_alive()]
            self._bg_threads.append(thread)
            thread.start()

    def _spawn_bg(self, target, args=(), kwargs=None, name=None) -> threading.Thread:
        """Create + register + start a fire-and-forget daemon thread (the in-StateDB convenience over
        ``register_bg`` — e.g. clone_session_messages)."""
        t = threading.Thread(target=target, args=args, kwargs=kwargs or {}, name=name, daemon=True)
        self.register_bg(t)
        t.start()
        return t

    @staticmethod
    def _clone_join_rows_in_conn(
        session: Session, *, src_session_id: str, dst_session_id: str, max_message_id: int | None
    ) -> int:
        """The clone's one statement pair, on an OPEN transaction. Returns the join rows inserted.

        Shared by the fire-and-forget thread (:meth:`_do_clone_session_messages`) and the blocking
        caller (:meth:`clone_session_messages_sync`) so the LOCK and the cut predicate cannot
        diverge between them — a copy of this INSERT that forgot the advisory lock would be a
        second writer of below-watermark ids that ``freeze_share_pin`` cannot see.

        ``max_message_id`` is the CUT (SOFT-3072 T5): ``None`` copies the whole transcript (the
        ``/fork`` behaviour), an integer copies only ``message_id <= max_message_id`` — which is
        what an awakened share fork must carry, since the recipient is entitled to the transcript
        the link served them and to nothing the session has grown since.
        """
        # SOFT-3072: the SAME shared transcript-append lock ``append_messages`` takes, for the
        # same reason and one step further — this INSERT gives ``dst`` join rows carrying OLD,
        # LOW ``message_id``s, so it is the one writer that can put rows BELOW an already-taken
        # watermark. The lock covers it once the transaction is open; ``freeze_share_pin`` also
        # joins any clone thread that has not reached this point yet (see
        # :meth:`_await_pending_clones`), which is the window the lock alone cannot see.
        session.execute(
            text("SELECT pg_advisory_xact_lock_shared(:cls, :key)"),
            {"cls": _TRANSCRIPT_LOCK_CLASS, "key": _transcript_lock_key(dst_session_id)},
        )
        cut = "" if max_message_id is None else " AND message_id <= :watermark"
        result = session.execute(
            text(
                "INSERT INTO session_messages(message_id, session_id) "
                f"SELECT message_id, :dst FROM session_messages WHERE session_id = :src{cut} "
                "ON CONFLICT DO NOTHING"
            ),
            {"dst": dst_session_id, "src": src_session_id, "watermark": max_message_id},
        )
        return int(result.rowcount or 0)

    def _do_clone_session_messages(self, src_session_id: str, dst_session_id: str) -> None:
        """Synchronous body of ``clone_session_messages`` (run on a daemon thread, own connection):
        populate ``session_messages`` for ``dst`` from ``src``'s join rows. ``ON CONFLICT DO NOTHING`` +
        ``UNIQUE(message_id, session_id)`` make it idempotent and safe to interleave with ``dst``'s own
        first ``append_messages`` (different message_ids → no collision). Best-effort: a failure is
        logged, never raised."""

        try:
            with self._session() as session:
                self._clone_join_rows_in_conn(
                    session, src_session_id=src_session_id, dst_session_id=dst_session_id, max_message_id=None
                )
        except Exception:  # noqa: BLE001 — best-effort durability; never crash the fork's caller
            logger.warning("clone_session_messages %s -> %s failed", src_session_id, dst_session_id, exc_info=True)

    def clone_session_messages_sync(
        self, src_session_id: str, dst_session_id: str, *, max_message_id: int | None = None
    ) -> int:
        """Clone ``src``'s join rows into ``dst`` IN THE CALLER'S THREAD, cut at ``max_message_id``.

        The blocking twin of :meth:`clone_session_messages`, and the awaken path's clone (SOFT-3072
        T5). Two differences, both deliberate:

        * **It does not return until the rows are committed**, so the caller can hand the new
          session id straight to a client that will immediately type into it. ``/fork`` can afford
          the async clone because it also builds the forked agent HOT, with the transcript already
          in memory; an awakened fork has no live source to mirror and rehydrates COLD from exactly
          these rows, so a clone still in flight when the recipient sends their first message is an
          empty session wearing the transcript's name.
        * **It raises.** A silent failure there is the same empty session, arrived at quietly.

        It also needs NO ``_clone_threads`` registration, which is the hazard
        :meth:`_await_pending_clones` exists for rather than an omission of it: that registry
        covers a clone that has been SPAWNED but has not opened its transaction, and there is no
        such window here. By the time this returns, the rows are either committed — and any later
        ``freeze_share_pin`` of ``dst`` reads a watermark at or above them — or the exception has
        reached the caller. Publishing a fork that was awakened moments earlier therefore cannot
        gain rows below its own watermark afterwards.

        Returns the number of join rows inserted (0 when ``src`` has no transcript inside the cut,
        or when every row was already present — the ``ON CONFLICT DO NOTHING`` makes a repeat call
        idempotent).
        """
        with self._session() as session:
            return self._clone_join_rows_in_conn(
                session,
                src_session_id=src_session_id,
                dst_session_id=dst_session_id,
                max_message_id=max_message_id,
            )

    def session_transcript_max_turn_id(self, session_id: str) -> int:
        """The highest ``messages.turn_id`` this session's join rows point at (0 when empty).

        The durable turn high-water a freshly-cloned transcript implies. ``fork_session`` derives
        the same number from the in-memory transcript it just carried; a fork whose transcript was
        cloned rather than carried has to read it, and reading it from the JOIN (rather than from
        the source's ``last_turn_id``) is what keeps a watermark-cut fork's counter inside its own
        cut — the source's counter has moved on with the turns the fork does not have.
        """
        with self._session() as session:
            row = session.execute(
                text(
                    "SELECT COALESCE(MAX(m.turn_id), 0) FROM session_messages sm "
                    "JOIN messages m ON m.id = sm.message_id WHERE sm.session_id = :sid"
                ),
                {"sid": session_id},
            ).first()
        return int(row[0]) if row is not None else 0

    def clone_session_messages(self, src_session_id: str, dst_session_id: str) -> None:
        """Populate the ``session_messages`` join for ``dst`` with ALL of ``src``'s message associations —
        copy the join rows so ``dst`` references the SAME content rows in ``messages`` (shared, never
        duplicated). This is the book-keeping the split exists for: a durable per-session record of which
        messages belong to ``dst`` (its verbatim transcript stays queryable via the join → ``load_transcript``).
        It is independent of how a session RESUMES — resume goes through the context chain; this just keeps
        the message membership complete (used by the crash fallback + any verbatim read).

        ASYNC + fire-and-forget: spawns a daemon thread running ``_do_clone_session_messages`` (its own
        connection), so a fork returns immediately and the join rows land just after. The thread is
        REGISTERED via ``register_and_start_bg`` so ``flush_background`` can await it before a
        process-exit sweep.

        SOFT-3072: it is ALSO registered against ``dst`` in ``_clone_threads``, because this is the only
        writer that can add join rows BELOW an existing watermark — a share published between the fork
        and the clone would materialise the whole inherited transcript inside the pin afterwards
        (reproduced). :meth:`freeze_share_pin` joins the outstanding thread for any member before it
        reads a watermark; see :meth:`_await_pending_clones`.

        The registry is swept of finished threads on every registration, so it holds the IN-FLIGHT
        clones and not a record of every fork this process ever made."""
        thread = threading.Thread(
            target=self._do_clone_session_messages,
            args=(src_session_id, dst_session_id),
            name="ScigentCloneMessages",
            daemon=True,
        )
        with self._bg_lock:
            self._clone_threads = {
                sid: live
                for sid, threads in self._clone_threads.items()
                if (live := [t for t in threads if t.is_alive()])
            }
            self._clone_threads.setdefault(dst_session_id, []).append(thread)
        # register_and_start_bg registers + starts under ``_bg_lock``; the clone registry above is
        # written FIRST and under the same lock, so a freeze can never see the thread alive in
        # ``_bg_threads`` but absent from ``_clone_threads``.
        self.register_and_start_bg(thread)

    def _await_pending_clones(self, session_ids: Sequence[str], *, timeout: float = 5.0) -> None:
        """Join any in-flight :meth:`clone_session_messages` thread targeting one of ``session_ids``.

        The freeze's precondition, and the ONE part of the cut that a database lock cannot express: a
        clone that has been spawned but has not yet opened its transaction holds nothing, so
        ``freeze_share_pin``'s exclusive lock succeeds and the watermark it reads is taken over a
        transcript the fork is about to inherit. Joining the thread closes exactly that window —
        afterwards the rows are either committed (and correctly inside or outside the cut by id) or
        the clone has failed and logged.

        Raises :class:`ShareFreezeConflict` if the thread is still running after ``timeout``, rather
        than freezing over a transcript that is still growing downwards.

        **Process-local.** A clone spawned by a DIFFERENT process is invisible here; its transaction
        is not, so the advisory lock still refuses a freeze that overlaps the write itself. The
        uncovered residue is a cross-process fork whose clone thread has not started — which the
        awaken path (T5) does not produce, because it forks and publishes in the one web process.
        """
        with self._bg_lock:
            threads = [t for sid in session_ids for t in self._clone_threads.get(sid, ()) if t.is_alive()]
        for thread in threads:
            thread.join(timeout)
            if thread.is_alive():
                raise ShareFreezeConflict(
                    f"an inherited-transcript clone is still landing after {timeout}s; publish again in a moment"
                )
        if threads:
            with self._bg_lock:
                for sid in session_ids:
                    live = [t for t in self._clone_threads.get(sid, ()) if t.is_alive()]
                    if live:
                        self._clone_threads[sid] = live
                    else:
                        self._clone_threads.pop(sid, None)

    def flush_background(self, timeout: float | None = None) -> None:
        """Join outstanding fire-and-forget background write threads (e.g. clone_session_messages)
        so a process-exit sweep doesn't kill them mid-write. Best-effort; per-thread ``timeout``.

        A wedged embed/clone thread must NOT block daemon shutdown forever: pass a BOUNDED ``timeout``
        (``close_all`` uses 5.0s) and this logs each join at INFO; if a thread is still alive after its
        join it logs a WARNING and moves on to the next thread rather than re-blocking on the wedged one.
        ``timeout=None`` preserves the legacy infinite-wait for callers that explicitly want it."""
        with self._bg_lock:
            threads = [t for t in self._bg_threads if t.is_alive()]
        for t in threads:
            logger.info("flush_background: waiting for %s (timeout=%s) ...", t.name, timeout)
            t.join(timeout)
            if t.is_alive():
                logger.warning(
                    "flush_background: %s still alive after %ss join — continuing past wedged thread", t.name, timeout
                )
        with self._bg_lock:
            self._bg_threads = [t for t in self._bg_threads if t.is_alive()]

    def seed_chain_deltas(self, session_id: str, deltas: list[dict[str, Any]]) -> None:
        """Anchor a crash-net rebuild's reconstructed history at the ROOT of the session's chain. The agent
        rebuilds these ``deltas`` (group summaries + an optional verbatim RAW tip, each ``{"content": str,
        "is_raw": bool}``) on its own thread — the LLM calls need the router — and they are the session's
        OLDEST context. Insert them as one chronological chain in a SINGLE transaction (under the write
        lock). If a chain already EXISTS it must be NEWER (written meanwhile — e.g. the resumed session's
        first compression, since this rebuild only runs when no chain was present at resume), so we make our
        deltas its ancestors: graft the existing chain's root onto our tip and leave ``context_id`` at its
        existing (newest) tip. With no existing chain, our tip becomes the chain tip. Either way the
        reconstructed history is preserved rather than dropped. Best-effort: a failure is logged, never raised."""

        if not deltas:
            return
        try:
            with self._session() as session:
                prow = (
                    session.execute(text("SELECT context_id FROM sessions WHERE id = :id"), {"id": session_id})
                    .mappings()
                    .first()
                )
                existing_tip = prow["context_id"] if prow else None
                # Walk any existing chain to its root BEFORE inserting ours, so the root is unambiguous
                # (our about-to-be-inserted rows would otherwise also carry a NULL parent).
                existing_root: int | None = None
                cur_id = existing_tip
                seen: set[int] = set()  # cycle guard: a corrupted/external cyclic parent_id must not spin forever
                while cur_id is not None and cur_id not in seen:
                    seen.add(cur_id)
                    r = (
                        session.execute(
                            text("SELECT id, parent_id FROM session_contexts WHERE id = :id"), {"id": cur_id}
                        )
                        .mappings()
                        .first()
                    )
                    if r is None:
                        break
                    existing_root, cur_id = int(r["id"]), r["parent_id"]
                parent_id: int | None = None
                for d in deltas:  # chain them oldest→newest; the last becomes our tip
                    # Our RAW delta is is_raw=1 ONLY when these deltas form the WHOLE chain (their tip is the
                    # session tip). When grafting onto an EXISTING (newer) chain, that chain owns the
                    # at-most-1 RAW tip, so our rebuild raw is now an ancestor → demote it to a content row
                    # (else two is_raw=1 rows, which _splice_raw_in_conn only half-heals).
                    is_raw = 1 if (d.get("is_raw") and existing_root is None) else 0
                    ctx_result = session.execute(
                        text(
                            "INSERT INTO session_contexts(session_id, content, tags, parent_id, is_raw) "
                            "VALUES (:session_id, :content, NULL, :parent_id, :is_raw) RETURNING id"
                        ),
                        {"session_id": session_id, "content": d["content"], "parent_id": parent_id, "is_raw": is_raw},
                    )
                    parent_id = int(ctx_result.scalar() or 0)
                if existing_root is not None:
                    # A newer chain appeared meanwhile → it becomes our descendant (we are its ancestors).
                    # context_id already points at its (still-newest) tip, so it is left untouched.
                    session.execute(
                        text("UPDATE session_contexts SET parent_id = :parent_id WHERE id = :id"),
                        {"parent_id": parent_id, "id": existing_root},
                    )
                else:
                    session.execute(
                        text("UPDATE sessions SET context_id = :context_id WHERE id = :id"),
                        {"context_id": parent_id, "id": session_id},
                    )
        except Exception:  # noqa: BLE001 — best-effort self-heal; never crash the resume
            logger.warning("seed_chain_deltas failed for %s", session_id, exc_info=True)

    def load_transcript(self, session_id: str) -> list[dict[str, Any]]:
        """The whole transcript, oldest-first — the rehydrate/fork read path. Thin alias over the
        unbounded :meth:`load_transcript_page`, so there is one transcript SQL builder."""
        return self.load_transcript_page(session_id)[0]

    def unresolved_human_inputs(self, session_id: str) -> list[dict[str, Any]]:
        """Human user-row candidates after the newest terminal assistant, newest first.

        A terminal assistant has no tool calls.  Ordered message ids, rather than ``turn_id``,
        define answeredness; callers canonicalize historical null ``ingress_text`` rows with
        :func:`human_text_from_stored_row` and skip machine rows whose canonical text is empty.
        """
        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        """
                        SELECT m.id, m.ingress_text, m.content, m.content_offset
                        FROM messages m
                        JOIN session_messages sm ON sm.message_id = m.id
                        WHERE sm.session_id = :sid
                          AND m.role = 'user'
                          AND m.id > COALESCE((
                              SELECT MAX(answer.id)
                              FROM messages answer
                              JOIN session_messages answer_sm ON answer_sm.message_id = answer.id
                              WHERE answer_sm.session_id = :sid
                                AND answer.role = 'assistant'
                                AND answer.tool_calls IS NULL
                          ), 0)
                        ORDER BY m.id DESC
                        """
                    ),
                    {"sid": session_id},
                )
                .mappings()
                .all()
            )
        return [dict(row) for row in rows]

    def get_session_user_message(self, session_id: str, message_id: int) -> dict[str, Any] | None:
        """One ``role='user'`` message row of *session_id*, or ``None``.

        Scoped by BOTH the id and the session association, and restricted to ``role='user'`` —
        a three-part proof, because ``messages.role`` is an unconstrained string and ``session_messages.session_id``
        carries no FK, so an id alone would admit an assistant message, another session's row, or
        an orphan.

        Returns the complete authorship projection consumed by
        :func:`~scigent.state.transcript.human_text_from_stored_row`.
        """
        with self._session() as session:
            row = (
                session.execute(
                    text(
                        "SELECT m.id, m.role, m.content, m.content_offset, m.ingress_text, m.turn_id "
                        "FROM messages m JOIN session_messages sm ON sm.message_id = m.id "
                        "WHERE m.id = :mid AND sm.session_id = :sid AND m.role = 'user' LIMIT 1"
                    ),
                    {"mid": message_id, "sid": session_id},
                )
                .mappings()
                .first()
            )
            return dict(row) if row is not None else None

    def get_transcript_message(self, session_id: str, message_id: int) -> dict[str, Any] | None:
        """Return one transcript row only when it is associated with ``session_id``."""
        with self._session() as session:
            row = (
                session.execute(
                    text(
                        "SELECT m.* FROM messages m "
                        "JOIN session_messages sm ON sm.message_id = m.id "
                        "WHERE m.id = :mid AND sm.session_id = :sid LIMIT 1"
                    ),
                    {"mid": message_id, "sid": session_id},
                )
                .mappings()
                .first()
            )
            return dict(row) if row is not None else None

    def load_transcript_page(
        self,
        session_id: str,
        *,
        limit: int | None = None,
        order: Literal["asc", "desc"] = "asc",
        after: int | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """One cursor-window of a session's transcript → ``(rows, has_more)``.

        ``after`` is a ``sm.message_id`` cursor: ``asc`` selects ``> after``, ``desc`` selects
        ``< after`` — so a caller pages forward in whichever order it reads. ``limit`` bounds the
        window and drives ``has_more`` via an N+1 fetch (we read ``limit + 1``, report ``has_more``,
        and drop the extra); ``limit=None`` reads the whole transcript with ``has_more=False``.

        ORDER BY ``sm.message_id`` (== ``m.id`` via the join) so the covering index
        idx_session_messages_session(session_id, message_id) supplies both the order AND the ``after``
        range directly — no temp-B-tree sort, in either direction."""
        if limit is not None and limit < 1:
            # Reject silent-wrong-result inputs: limit=0 would fetch LIMIT 1 and report has_more=True
            # over an empty page (no cursor to advance), and a negative limit would silently
            # return an unrelated slice while has_more lies about whether more rows exist.
            # limit=None is the legitimate "whole transcript" read.
            raise ValueError(f"limit must be >= 1 or None, got {limit}")
        direction = "DESC" if order == "desc" else "ASC"
        cursor_cmp = "<" if order == "desc" else ">"
        params: dict[str, Any] = {"session_id": session_id}
        cursor = ""
        if after is not None:
            cursor = f" AND sm.message_id {cursor_cmp} :after"
            params["after"] = after
        sql = (
            "SELECT m.* FROM messages m JOIN session_messages sm ON sm.message_id = m.id "
            f"WHERE sm.session_id = :session_id{cursor} ORDER BY sm.message_id {direction}"
        )
        if limit is not None:
            sql += " LIMIT :lim"
            params["lim"] = limit + 1  # N+1: one extra row tells us whether another page exists
        with self._session() as session:
            rows = [dict(r) for r in session.execute(text(sql), params).mappings().all()]
        has_more = limit is not None and len(rows) > limit
        return (rows[:limit] if has_more else rows), has_more

    # ---------- cost ledger ----------

    def log_cost(
        self,
        *,
        session_id: str,
        turn_id: int | None,
        provider: str,
        role: str,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_create_tokens: int = 0,
        usd: float = 0.0,
        created_at: str | None = None,
    ) -> None:
        # created_at defaults to the column's CURRENT_TIMESTAMP; pass an explicit value to make
        # sibling rows share a timestamp.
        columns = (
            "session_id, turn_id, provider, role, model, "
            "input_tokens, output_tokens, cache_read_tokens, cache_create_tokens, usd"
        )
        values = (
            ":session_id, :turn_id, :provider, :role, :model, "
            ":input_tokens, :output_tokens, :cache_read_tokens, :cache_create_tokens, :usd"
        )
        params = {
            "session_id": session_id,
            "turn_id": turn_id,
            "provider": provider,
            "role": role,
            "model": model,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_tokens": cache_read_tokens,
            "cache_create_tokens": cache_create_tokens,
            "usd": usd,
        }
        if created_at is not None:
            columns += ", created_at"
            values += ", :created_at"
            params["created_at"] = created_at
        with self._session() as session:
            session.execute(text(f"INSERT INTO cost_ledger({columns}) VALUES ({values})"), params)

    def session_cost_usd(self, session_id: str) -> float:
        with self._session() as session:
            total = session.execute(
                text("SELECT COALESCE(SUM(usd), 0) FROM cost_ledger WHERE session_id = :session_id"),
                {"session_id": session_id},
            ).scalar()
        return float(total)

    def session_cost_usd_if_recorded(self, session_id: str) -> float | None:
        """Return SUM(usd), or None when the session has no cost-ledger row."""
        with self._session() as session:
            total = session.execute(
                text("SELECT SUM(usd) FROM cost_ledger WHERE session_id = :session_id"),
                {"session_id": session_id},
            ).scalar()
        return None if total is None else float(total)

    def session_visible_cost_usd_if_recorded(self, host_session_id: str) -> float | None:
        """Return the Agent Info cost projection for a host session, if recorded.

        Visible spend is limited to non-delegation host worker/synth rows; every child
        session's spend is excluded.
        """
        with self._session() as session:
            total = session.execute(
                text(
                    "SELECT SUM(cl.usd) "
                    "FROM cost_ledger AS cl "
                    "WHERE cl.provider != 'delegation' "
                    "AND cl.session_id = :host_session_id AND cl.role IN ('worker', 'synth')"
                ),
                {"host_session_id": host_session_id},
            ).scalar()
        return None if total is None else float(total)

    def session_cost_usd_direct(self, session_id: str) -> float:
        """Session cost excluding delegation rollup rows (provider='delegation').

        Use this for display/reporting — it avoids double-counting when delegation
        children's costs are also inspected individually. The governor uses
        :meth:`session_cost_usd` (inclusive) to see total fan-out spend.
        """
        with self._session() as session:
            total = session.execute(
                text(
                    "SELECT COALESCE(SUM(usd), 0) FROM cost_ledger "
                    "WHERE session_id = :session_id AND provider != 'delegation'"
                ),
                {"session_id": session_id},
            ).scalar()
        return float(total)

    def session_cost_usd_for_turns(self, session_id: str, turn_lo: int, turn_hi: int) -> float:
        """Cost summed over an inclusive turn range — a per-case delta (SOFT-1918 / LT2-3).

        Sibling to :meth:`session_cost_usd`: scopes the ``cost_ledger`` SUM to
        ``turn_id BETWEEN turn_lo AND turn_hi`` so a live-test chat case's own cost is
        separable from the session-cumulative total. Read-only; ``log_cost`` is unchanged.
        Rows with ``turn_id IS NULL`` (e.g. delegation rollups) fall outside any range and
        are excluded by design — folding delegated child cost is LT2-4's concern.

        Parameters
        ----------
        session_id
            The session whose ledger to scope.
        turn_lo, turn_hi
            Inclusive turn-id bounds of the case's range.

        Returns
        -------
        float
            Summed USD for rows in ``[turn_lo, turn_hi]``; ``0.0`` when none match.
        """
        with self._session() as session:
            total = session.execute(
                text(
                    "SELECT COALESCE(SUM(usd), 0) FROM cost_ledger "
                    "WHERE session_id = :session_id AND turn_id BETWEEN :turn_lo AND :turn_hi"
                ),
                {"session_id": session_id, "turn_lo": turn_lo, "turn_hi": turn_hi},
            ).scalar()
        return float(total)

    def session_tool_count(self, session_id: str) -> int:
        """Number of audited tool calls for a session (h7 — per-node TOOLS column)."""

        with self._session() as session:
            n = session.execute(
                text("SELECT COUNT(*) FROM tool_audit WHERE session_id = :session_id"),
                {"session_id": session_id},
            ).scalar()
        return int(n)

    # ---------- tool audit ----------

    @staticmethod
    def _decode_tool_audit_row(row: Mapping[str, Any]) -> dict[str, Any]:
        decoded = dict(row)
        decoded["args"] = json.loads(decoded["args"]) if decoded["args"] else {}
        decoded["success"] = bool(decoded["success"])
        decoded["effective_ok"] = None if decoded["effective_ok"] is None else bool(decoded["effective_ok"])
        return decoded

    def log_tool_call(
        self,
        *,
        session_id: str,
        turn_id: int | None,
        user_id_int: int = 1,
        tool_name: str,
        args: Mapping[str, Any] | None,
        result_summary: str | None,
        success: bool,
        latency_ms: int | None,
        error: str | None = None,
        effective_ok: bool | None = None,
    ) -> None:
        with self._session() as session:
            session.execute(
                text(
                    """
                INSERT INTO tool_audit(session_id, turn_id, user_id, tool_name, args,
                                       result_summary, success, latency_ms, error, effective_ok)
                VALUES (:session_id, :turn_id, :user_id, :tool_name, :args,
                        :result_summary, :success, :latency_ms, :error, :effective_ok)
                """
                ),
                {
                    "session_id": session_id,
                    "turn_id": turn_id,
                    "user_id": user_id_int,
                    "tool_name": tool_name,
                    "args": json.dumps(args) if args else None,
                    "result_summary": result_summary,
                    "success": 1 if success else 0,
                    "latency_ms": latency_ms,
                    "error": error,
                    "effective_ok": None if effective_ok is None else int(effective_ok),
                },
            )

    def list_tool_calls(self, session_id: str, tool_name: str | None = None) -> list[dict[str, Any]]:
        """Audited tool calls for a session in call order (by ``id``), each with full
        deserialized ``args`` (``{}`` when the row stored NULL). The curator's
        read-back for delete-time ``absorbed_into`` declarations (f7) — the worker
        path discards tool *results* but persists full *args*, so this is the
        authoritative source for the consolidate-vs-prune signal.
        """

        with self._session() as session:
            if tool_name is None:
                rows = (
                    session.execute(
                        text(
                            "SELECT tool_name, args, result_summary, success, turn_id, error, effective_ok "
                            "FROM tool_audit WHERE session_id = :session_id ORDER BY id"
                        ),
                        {"session_id": session_id},
                    )
                    .mappings()
                    .all()
                )
            else:
                rows = (
                    session.execute(
                        text(
                            "SELECT tool_name, args, result_summary, success, turn_id, error, effective_ok "
                            "FROM tool_audit WHERE session_id = :session_id AND tool_name = :tool_name ORDER BY id"
                        ),
                        {"session_id": session_id, "tool_name": tool_name},
                    )
                    .mappings()
                    .all()
                )
        return [self._decode_tool_audit_row(row) for row in rows]

    def load_tool_calls_page(
        self,
        session_id: str,
        *,
        limit: int,
        after: int | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Return one N+1 cursor page of audited calls, including stable audit ids."""
        if limit < 1:
            raise ValueError(f"limit must be >= 1, got {limit}")
        params: dict[str, Any] = {"session_id": session_id, "limit": limit + 1}
        cursor = ""
        if after is not None:
            cursor = " AND id > :after"
            params["after"] = after
        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        "SELECT id AS audit_id, tool_name, args, result_summary, success, "
                        "turn_id, error, effective_ok FROM tool_audit "
                        f"WHERE session_id = :session_id{cursor} ORDER BY id LIMIT :limit"
                    ),
                    params,
                )
                .mappings()
                .all()
            )
        has_more = len(rows) > limit
        visible = rows[:limit] if has_more else rows
        return [self._decode_tool_audit_row(row) for row in visible], has_more

    def get_tool_call(self, session_id: str, audit_id: int) -> dict[str, Any] | None:
        """Return one audited call only when both its id and session match."""
        with self._session() as session:
            row = (
                session.execute(
                    text(
                        "SELECT id AS audit_id, tool_name, args, result_summary, success, "
                        "turn_id, error, effective_ok FROM tool_audit "
                        "WHERE session_id = :session_id AND id = :audit_id LIMIT 1"
                    ),
                    {"session_id": session_id, "audit_id": audit_id},
                )
                .mappings()
                .first()
            )
        return self._decode_tool_audit_row(row) if row is not None else None

    # ---------- skill usage ----------

    def record_skill_created(
        self,
        *,
        user_id_int: int = 1,
        project_id_int: int = 1,
        root: str,
        name: str,
        created_by: str,
    ) -> None:
        """Stamp skill ownership at create time — the SOLE writer of ``created_by``.

        UPSERT so a row a prior bump created (``created_by`` NULL) is upgraded;
        keeps the existing ``created_at`` on conflict. ``created_by`` is ``'user'``
        or ``'agent'`` (the curator's safety filter, never SKILL.md frontmatter).
        """

        with self._session() as session:
            session.execute(
                text(
                    """
                    INSERT INTO skill_usage(user_id, project_id, root, name, created_by)
                    VALUES (:user_id, :project_id, :root, :name, :created_by)
                    ON CONFLICT(user_id, project_id, root, name)
                    DO UPDATE SET created_by = excluded.created_by
                    """
                ),
                {
                    "user_id": user_id_int,
                    "project_id": project_id_int,
                    "root": root,
                    "name": name,
                    "created_by": created_by,
                },
            )

    def bump_skill_use(self, *, user_id_int: int = 1, project_id_int: int = 1, root: str, name: str) -> None:
        """Record a skill body load — the recency signal the curator reads.

        UPSERT; never writes ``created_by`` (a first-touch row stays NULL-owner).
        """

        with self._session() as session:
            session.execute(
                text(
                    """
                    INSERT INTO skill_usage(user_id, project_id, root, name, use_count, last_used_at)
                    VALUES (:user_id, :project_id, :root, :name, 1, CURRENT_TIMESTAMP)
                    ON CONFLICT(user_id, project_id, root, name)
                    DO UPDATE SET use_count = skill_usage.use_count + 1, last_used_at = CURRENT_TIMESTAMP
                    """
                ),
                {"user_id": user_id_int, "project_id": project_id_int, "root": root, "name": name},
            )

    def get_skill_usage(
        self, *, user_id_int: int = 1, project_id_int: int = 1, root: str, name: str
    ) -> dict[str, Any] | None:
        """Return one usage row as a dict, or ``None`` if absent (never raises)."""

        with self._session() as session:
            row = (
                session.execute(
                    text(
                        "SELECT * FROM skill_usage WHERE user_id = :user_id AND project_id = :project_id AND root = :root AND name = :name"
                    ),
                    {"user_id": user_id_int, "project_id": project_id_int, "root": root, "name": name},
                )
                .mappings()
                .first()
            )
        return dict(row) if row else None

    def list_skill_usage(
        self,
        *,
        user_id_int: int = 1,
        project_id_int: int = 1,
        created_by: str | None = None,
    ) -> list[dict[str, Any]]:
        """Partition-scoped usage rows, optionally filtered by ``created_by`` (the curator's read)."""

        with self._session() as session:
            if created_by is None:
                rows = (
                    session.execute(
                        text(
                            "SELECT * FROM skill_usage WHERE user_id = :user_id AND project_id = :project_id ORDER BY name"
                        ),
                        {"user_id": user_id_int, "project_id": project_id_int},
                    )
                    .mappings()
                    .all()
                )
            else:
                rows = (
                    session.execute(
                        text(
                            "SELECT * FROM skill_usage WHERE user_id = :user_id AND project_id = :project_id AND created_by = :created_by ORDER BY name"
                        ),
                        {"user_id": user_id_int, "project_id": project_id_int, "created_by": created_by},
                    )
                    .mappings()
                    .all()
                )
        return [dict(r) for r in rows]

    def bump_skill_view(self, *, user_id_int: int = 1, project_id_int: int = 1, root: str, name: str) -> None:
        """UPSERT view_count + last_viewed_at. (Call-site: a future skill_view tool.)"""

        with self._session() as session:
            session.execute(
                text(
                    """
                    INSERT INTO skill_usage(user_id, project_id, root, name, view_count, last_viewed_at)
                    VALUES (:user_id, :project_id, :root, :name, 1, CURRENT_TIMESTAMP)
                    ON CONFLICT(user_id, project_id, root, name)
                    DO UPDATE SET view_count = skill_usage.view_count + 1, last_viewed_at = CURRENT_TIMESTAMP
                    """
                ),
                {"user_id": user_id_int, "project_id": project_id_int, "root": root, "name": name},
            )

    def bump_skill_patch(self, *, user_id_int: int = 1, project_id_int: int = 1, root: str, name: str) -> None:
        """UPSERT patch_count + last_patched_at. (Call-site: skill_manage patch = f2b.)"""

        with self._session() as session:
            session.execute(
                text(
                    """
                    INSERT INTO skill_usage(user_id, project_id, root, name, patch_count, last_patched_at)
                    VALUES (:user_id, :project_id, :root, :name, 1, CURRENT_TIMESTAMP)
                    ON CONFLICT(user_id, project_id, root, name)
                    DO UPDATE SET patch_count = skill_usage.patch_count + 1, last_patched_at = CURRENT_TIMESTAMP
                    """
                ),
                {"user_id": user_id_int, "project_id": project_id_int, "root": root, "name": name},
            )

    def record_skill_load(
        self,
        *,
        user_id_int: int = 1,
        project_id_int: int = 1,
        root: str,
        name: str,
        failed: bool = False,
    ) -> None:
        """UPSERT load_count (+failure_count when failed) — the step-9 failure-rate denominator.

        Does NOT bump use_count: a load is the prompt-injection event, not active use.
        """

        inc = 1 if failed else 0
        with self._session() as session:
            session.execute(
                text(
                    """
                    INSERT INTO skill_usage(user_id, project_id, root, name, load_count, failure_count)
                    VALUES (:user_id, :project_id, :root, :name, 1, :inc)
                    ON CONFLICT(user_id, project_id, root, name)
                    DO UPDATE SET load_count = skill_usage.load_count + 1, failure_count = skill_usage.failure_count + :inc
                    """
                ),
                {"user_id": user_id_int, "project_id": project_id_int, "root": root, "name": name, "inc": inc},
            )

    def set_skill_state(
        self, *, user_id_int: int = 1, project_id_int: int = 1, root: str, name: str, state: str
    ) -> None:
        """Set lifecycle state; manage archived_at (stamp on archived, clear on active, leave on stale)."""

        with self._session() as session:
            if state == "archived":
                session.execute(
                    text(
                        """
                        INSERT INTO skill_usage(user_id, project_id, root, name, state, archived_at)
                        VALUES (:user_id, :project_id, :root, :name, 'archived', CURRENT_TIMESTAMP)
                        ON CONFLICT(user_id, project_id, root, name)
                        DO UPDATE SET state = 'archived', archived_at = CURRENT_TIMESTAMP
                        """
                    ),
                    {"user_id": user_id_int, "project_id": project_id_int, "root": root, "name": name},
                )
            elif state == "active":
                session.execute(
                    text(
                        """
                        INSERT INTO skill_usage(user_id, project_id, root, name, state, archived_at)
                        VALUES (:user_id, :project_id, :root, :name, 'active', NULL)
                        ON CONFLICT(user_id, project_id, root, name)
                        DO UPDATE SET state = 'active', archived_at = NULL
                        """
                    ),
                    {"user_id": user_id_int, "project_id": project_id_int, "root": root, "name": name},
                )
            else:
                session.execute(
                    text(
                        """
                        INSERT INTO skill_usage(user_id, project_id, root, name, state)
                        VALUES (:user_id, :project_id, :root, :name, :state)
                        ON CONFLICT(user_id, project_id, root, name)
                        DO UPDATE SET state = excluded.state
                        """
                    ),
                    {"user_id": user_id_int, "project_id": project_id_int, "root": root, "name": name, "state": state},
                )

    def set_skill_pinned(
        self, *, user_id_int: int = 1, project_id_int: int = 1, root: str, name: str, pinned: bool
    ) -> None:
        """Set the pinned flag (exempts a skill from f5 auto-transitions)."""

        with self._session() as session:
            session.execute(
                text(
                    """
                    INSERT INTO skill_usage(user_id, project_id, root, name, pinned)
                    VALUES (:user_id, :project_id, :root, :name, :pinned)
                    ON CONFLICT(user_id, project_id, root, name)
                    DO UPDATE SET pinned = excluded.pinned
                    """
                ),
                {
                    "user_id": user_id_int,
                    "project_id": project_id_int,
                    "root": root,
                    "name": name,
                    "pinned": 1 if pinned else 0,
                },
            )

    # ---------- user_prefs (SOFT-2053) ----------

    def _insert_user_pref_in_conn(
        self,
        session: Session,
        *,
        user_id: int,
        category: str,
        content: str,
        supersedes: int | None,
        source_session_id: str | None,
        source_project_id: int | None,
    ) -> int | None:
        """INSERT one user-pref row on an OPEN session; return its id, or ``None`` on dedup-conflict.

        The single insert chokepoint shared by ``insert_user_pref`` (the u1 primitive) and the
        reconcile ``add`` path. Assumes ``category`` is already validated/coerced (its callers do).
        Runs on the caller's session so it participates in the caller's transaction (the whole
        reconcile batch is one txn).

        DEDUP is APP-SIDE (no DB unique): compute ``content_hash`` (blake2b-16 of the normalized
        content), SELECT an ACTIVE row with the same hash, and compare the actual ``content`` to
        confirm (the hash is only the INITIAL filter — a hash collision with different content is NOT
        a dup). A match returns ``None`` (the caller counts it ``skipped``); otherwise a plain INSERT
        returns the new id. Scoped to ACTIVE rows so a retracted tombstone never blocks a re-add.

        NO DB PARTIAL-UNIQUE INDEX — INTENTIONAL, NOT A GAP (unlike sibling ``user_findings`` /
        ``project_memory``). Under READ COMMITTED two concurrent identical adds can each miss the
        other's uncommitted row and both insert → a cold, cosmetic duplicate. We accept that because
        the pref write paths are effectively serialized or cold: the memory-tool add is a cold async
        path routed through the registry's single-consumer persist daemon (one serialized pass per user,
        not concurrent multi-session). A duplicate that does slip through is harmless — the LLM / u4
        pref-registry supersedes it on the next render. A partial-unique index was deliberately NOT
        added: the guard would cost a write conflict to defend against an outcome that self-heals.
        """
        # App-side exact-dup suppression (no DB unique): normalize the content ONCE, derive the
        # content_hash fast-filter from it, then CONFIRM on the normalized content — a hash collision
        # (different normalized content, same digest) is correctly NOT a dup, while a casing/spacing
        # variant (same normalized content) IS. The SELECT + INSERT run in the caller's txn (the
        # reconcile batch is one txn), so there is no lost-update within a batch; a cross-txn identical
        # add is a cold, cosmetic dup the LLM supersedes.
        norm = _normalize_pref_content(content)
        chash = _content_hash(norm)
        dup_rows = (
            session.execute(
                text(
                    "SELECT content FROM user_prefs "
                    "WHERE user_id = :user_id AND content_hash = :content_hash AND status = 'active'"
                ),
                {"user_id": user_id, "content_hash": chash},
            )
            .scalars()
            .all()
        )
        if any(_normalize_pref_content(c) == norm for c in dup_rows):
            return None  # active exact-dup → caller counts it ``skipped``
        result = session.execute(
            text(
                "INSERT INTO user_prefs("
                "user_id, category, content, content_hash, "
                "supersedes, source_session_id, source_project_id, last_confirmed) "
                "VALUES (:user_id, :category, :content, :content_hash, "
                ":supersedes, :source_session_id, :source_project_id, CURRENT_TIMESTAMP) "
                "RETURNING id"
            ),
            {
                "user_id": user_id,
                "category": category,
                "content": content,
                "content_hash": chash,
                "supersedes": supersedes,
                "source_session_id": source_session_id,
                "source_project_id": source_project_id,
            },
        )
        new_id = result.scalar()
        return int(new_id) if new_id is not None else None

    def insert_user_pref(
        self,
        *,
        user_id: int = 1,
        category: str,
        content: str,
        source_session_id: str | None = None,
        source_project_id: int | None = None,
        supersedes: int | None = None,
    ) -> int | None:
        """Insert one user-pref row and return its id (USER_MD_SPEC §2 primitive for SOFT-2088).

        Validate-with-fallback (never raise on a bad enum): an out-of-set ``category`` coerces to
        ``'preference'``. Returns the new row id, or ``None`` when the insert collapsed onto an already
        -active ``(user_id, content_hash)`` duplicate (see ``_insert_user_pref_in_conn``). There is no
        ``trust``/``evidence`` any more — a pref is content + category + lifecycle (SOFT-2088 u2).
        """

        if category not in _USER_PREF_SUBCATEGORIES:
            category = _USER_PREF_CATEGORY_FALLBACK

        with self._session() as session:
            return self._insert_user_pref_in_conn(
                session,
                user_id=user_id,
                category=category,
                content=content,
                supersedes=supersedes,
                source_session_id=source_session_id,
                source_project_id=source_project_id,
            )

    def list_user_prefs(self, *, user_id: int = 1, status: str = "active") -> list[dict[str, Any]]:
        """User-scoped prefs at a given ``status`` (default ``active``), ordered by id.

        Prefs are user-GLOBAL (no project scope), so the filter is ``user_id`` + ``status``. With
        ``trust`` gone (SOFT-2088 u2) the render order is simply insertion order (id ASC) — the L4 prefs
        render (SOFT-2052) applies its own per-section rank-and-budget on top of this stable base.
        """

        with self._session() as session:
            rows = (
                session.execute(
                    text("SELECT * FROM user_prefs WHERE user_id = :user_id AND status = :status ORDER BY id"),
                    {"user_id": user_id, "status": status},
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    def render_user_md_block(self, *, user_id: int = 1) -> str:
        """Render this user's active prefs into the L4 USER.md block (DB-canonical, no cache).

        The single source for the L4 prefs block: pull active user_prefs rows and hand them to the
        pure renderer. Cheap enough to call per system-prompt assembly at our traffic. Fail-open:
        any error → "" (L4 must never break assembly)."""
        try:
            from scigent.memory.user_md import render_user_md

            return render_user_md(self.list_user_prefs(user_id=user_id, status="active"))
        except Exception:  # noqa: BLE001 — L4 render is best-effort; never break assembly.
            logger.debug("render_user_md_block failed for user_id=%r", user_id, exc_info=True)
            return ""

    # ---------- user_prefs reconcile layer (SOFT-2088 [u2] §6) ----------

    def apply_pref_ops(
        self,
        *,
        user_id: int = 1,
        ops: list[PrefOp],
        source_session_id: str | None = None,
        source_project_id: int | None = None,
    ) -> dict[str, int | list[str]]:
        """Deterministic reconcile chokepoint every user-pref write flows through (SOFT-2088 [u2] §6).

        Takes ALREADY-VALIDATED ops (``parse_pref_ops`` produced them) — ``AddOp`` / ``RetractOp`` /
        ``ConfirmOp`` — and applies the whole batch as ONE all-or-nothing transaction, returning
        per-outcome counts ``{"added","retracted","superseded","confirmed","skipped","dropped"}`` PLUS
        fact lists ``{"added_ids","retracted_ids","confirmed_ids"}`` (each entry ``"[<id>] <content> (<updated_at>)"``).

        RECONCILE IS LLM-JUDGED-AT-WRITE, DETERMINISTICALLY APPLIED. There is NO cosine, NO
        contradiction heuristic, NO embedding: the model already decided what relates to what and told
        us by HANDLE (= the target row's integer id, copied from the render). This method just resolves
        ``handle → row`` and applies. A handle that doesn't resolve to an ACTIVE row of THIS user is
        SKIPPED (+log, ``skipped++``) — never an error; the model may reference a row that was retracted
        or GC'd since it read the render.

        Per op:
          * ``AddOp`` — first apply each ``relation`` by handle (all resolved against active rows of
            this user, FOR UPDATE):
              - ``supersede``  → retract the target; remember the FIRST supersede's old id to link the
                                 new row's ``supersedes``.
              - ``contradict`` → retract the target (no link).
              - ``confirm``    → bump the target (``confirm_count += 1``, touch clock).
            Then INSERT the new row (category, content, status='active', confirm_count=0,
            supersedes=<first-supersede-old-id or NULL>) with a computed ``content_hash``. On an active
            exact-content dup (the APP-SIDE ``content_hash``+content SELECT in ``_insert_user_pref_in_conn``
            finds a match) the insert is a no-op → ``skipped++`` (the relations already applied still
            stand — the model asked for them explicitly). Else ``added++`` (or ``superseded++`` when it
            carried a linking supersede).
          * ``RetractOp`` — resolve handle → active row → soft-retract (``retracted++``).
          * ``ConfirmOp`` — resolve handle → active row → bump (``confirmed++``).

        BATCH ORDER (deterministic): retracts, then adds, then confirms — all inside ONE
        ``self._session()``. Retracts-first keeps a standalone retract from racing an add's dedup;
        an add's own relations are applied inline (immediately before its insert) so ordering within
        the add is unambiguous.

        Real DB errors are NOT swallowed — ``_session()`` rolls back + re-raises; the fail-open
        wrapper (``bg_review.reconcile_user_prefs``) catches them. Only the defined skip cases here.
        """
        result: dict[str, int | list[str]] = {
            "added": 0,
            "retracted": 0,
            "superseded": 0,
            "confirmed": 0,
            "skipped": 0,
            "dropped": 0,
            "added_ids": [],
            "retracted_ids": [],
            "confirmed_ids": [],
        }

        # Partition by verb into the deterministic apply order. Ops are already validated models, so no
        # shape-gating here (a non-PrefOp entry is a caller bug, not a model artifact — parse_pref_ops
        # is the gate). isinstance keeps the buckets typed for the appliers below.
        # DETERMINISTIC LOCK ORDERING (deadlock avoidance): sort the handle-bearing buckets by ascending
        # handle so every batch acquires its FOR UPDATE row locks in the same global order — two
        # concurrent batches touching overlapping handles can otherwise lock them in opposite orders and
        # deadlock (Postgres aborts one, and the fail-open wrapper would silently drop its ops).
        retracts = sorted((op for op in ops if isinstance(op, RetractOp)), key=lambda op: op.handle)
        adds = [op for op in ops if isinstance(op, AddOp)]
        confirms = sorted((op for op in ops if isinstance(op, ConfirmOp)), key=lambda op: op.handle)

        with self._session() as session:
            for r_op in retracts:
                self._retract_by_handle_in_conn(session, user_id=user_id, handle=r_op.handle, counts=result)
            for a_op in adds:
                self._apply_add_in_conn(
                    session,
                    user_id=user_id,
                    op=a_op,
                    source_session_id=source_session_id,
                    source_project_id=source_project_id,
                    counts=result,
                )
            for c_op in confirms:
                self._confirm_by_handle_in_conn(session, user_id=user_id, handle=c_op.handle, counts=result)

        return result

    def _resolve_active_pref_in_conn(
        self, session: Session, *, user_id: int, handle: int
    ) -> tuple[int, str, str] | None:
        """Resolve a handle → ``(id, content)`` of that ACTIVE row of ``user_id``, locked FOR UPDATE,
        or ``None``.

        The single handle-resolution chokepoint. ``None`` (row missing, not this user's, or already
        retracted) is the deterministic SKIP signal — a handle the model copied from a render that has
        since changed. FOR UPDATE serializes concurrent reconcile batches touching the same row.
        """
        row = (
            session.execute(
                text(
                    "SELECT id, content, updated_at FROM user_prefs "
                    "WHERE id = :h AND user_id = :u AND status = 'active' FOR UPDATE"
                ),
                {"h": handle, "u": user_id},
            )
            .mappings()
            .first()
        )
        return (int(row["id"]), str(row["content"]), str(row["updated_at"])) if row is not None else None

    def _soft_retract_in_conn(self, session: Session, *, pref_id: int) -> None:
        """Soft-retract an already-resolved (locked, active) row: ``status='retracted'`` + tombstone
        clock. Row KEPT (audit + supersede chain). Caller owns the count bump (retract vs supersede)."""
        session.execute(
            text(
                "UPDATE user_prefs SET status = 'retracted', last_confirmed = CURRENT_TIMESTAMP, "
                "updated_at = CURRENT_TIMESTAMP WHERE id = :id"
            ),
            {"id": pref_id},
        )

    def _retract_by_handle_in_conn(
        self, session: Session, *, user_id: int, handle: int, counts: dict[str, int | list[str]]
    ) -> None:
        """Apply a standalone ``RetractOp`` by handle inside the batch txn. Unresolvable handle →
        ``skipped++`` (+log); else soft-retract → ``retracted++`` + entry appended to ``retracted_ids``."""
        resolved = self._resolve_active_pref_in_conn(session, user_id=user_id, handle=handle)
        if resolved is None:
            logger.warning("apply_pref_ops: retract handle=%s did not resolve to an active row; skipped", handle)
            counts["skipped"] += 1  # type: ignore[operator]
            return
        pref_id, content, updated_at = resolved
        self._soft_retract_in_conn(session, pref_id=pref_id)
        counts["retracted"] += 1  # type: ignore[operator]
        counts["retracted_ids"].append(f"[u{pref_id}] {content} ({updated_at})")  # type: ignore[union-attr]

    def _confirm_by_handle_in_conn(
        self, session: Session, *, user_id: int, handle: int, counts: dict[str, int | list[str]]
    ) -> None:
        """Apply a ``ConfirmOp`` (or an add-relation ``confirm``) by handle inside the batch txn.
        Unresolvable handle → ``skipped++`` (+log); else bump ``confirm_count``/clock → ``confirmed++`` +
        entry appended to ``confirmed_ids``."""
        resolved = self._resolve_active_pref_in_conn(session, user_id=user_id, handle=handle)
        if resolved is None:
            logger.warning("apply_pref_ops: confirm handle=%s did not resolve to an active row; skipped", handle)
            counts["skipped"] += 1  # type: ignore[operator]
            return
        pref_id, content, updated_at = resolved
        session.execute(
            text(
                "UPDATE user_prefs SET confirm_count = confirm_count + 1, last_confirmed = CURRENT_TIMESTAMP, "
                "updated_at = CURRENT_TIMESTAMP WHERE id = :id"
            ),
            {"id": pref_id},
        )
        counts["confirmed"] += 1  # type: ignore[operator]
        counts["confirmed_ids"].append(f"[u{pref_id}] {content} ({updated_at})")  # type: ignore[union-attr]

    def _apply_add_in_conn(
        self,
        session: Session,
        *,
        user_id: int,
        op: AddOp,
        source_session_id: str | None,
        source_project_id: int | None,
        counts: dict[str, int | list[str]],
    ) -> None:
        """Apply one ``AddOp`` inside the batch txn (SOFT-2088 §6 add path) — relations first, then insert.

        RELATIONS (each references an existing row by handle; unresolvable → ``skipped++`` + log, then
        the relation is dropped — the rest of the add still applies):
          * ``supersede``  → retract the target; the FIRST supersede's old id becomes the new row's
                             ``supersedes`` link (later supersedes just retract, no extra link).
          * ``contradict`` → retract the target (no link — the new row simply displaces it).
          * ``confirm``    → bump the target.

        INSERT the new row with a computed ``content_hash``. If it lands → ``superseded++`` when a
        supersede link was set, else ``added++``. If the APP-SIDE exact-dup backstop in
        ``_insert_user_pref_in_conn`` finds the same fact already active (``content_hash`` filter +
        content confirm), the insert is a no-op → ``skipped++``.
        """
        category = op.category  # already validated by pref_ops (Literal); no coercion needed
        content = op.content  # already stripped + non-empty by pref_ops

        supersede_link: int | None = None
        # DETERMINISTIC LOCK ORDERING (deadlock avoidance): resolve/lock the relation targets in
        # ascending-handle order so a batch never grabs FOR UPDATE locks in an order that could deadlock
        # against a concurrent batch touching the same rows. The first-supersede-wins link is unaffected:
        # a well-formed add carries at most one supersede, and sorting only orders lock acquisition.
        for rel in sorted(op.relations, key=lambda r: r.handle):
            resolved = self._resolve_active_pref_in_conn(session, user_id=user_id, handle=rel.handle)
            if resolved is None:
                logger.warning(
                    "apply_pref_ops: add relation %s handle=%s did not resolve to an active row; skipped",
                    rel.verb,
                    rel.handle,
                )
                counts["skipped"] += 1
                continue
            target_id, target_content, target_updated_at = resolved
            if rel.verb == "supersede":
                self._soft_retract_in_conn(session, pref_id=target_id)
                counts["retracted_ids"].append(f"[u{target_id}] {target_content} ({target_updated_at})")  # type: ignore[union-attr]
                if supersede_link is None:  # first supersede wins the new row's link
                    supersede_link = target_id
            elif rel.verb == "contradict":
                self._soft_retract_in_conn(session, pref_id=target_id)
                counts["retracted_ids"].append(f"[u{target_id}] {target_content} ({target_updated_at})")  # type: ignore[union-attr]
            else:  # "confirm"
                session.execute(
                    text(
                        "UPDATE user_prefs SET confirm_count = confirm_count + 1, "
                        "last_confirmed = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP WHERE id = :id"
                    ),
                    {"id": target_id},
                )
                counts["confirmed"] += 1  # type: ignore[operator]
                counts["confirmed_ids"].append(f"[u{target_id}] {target_content} ({target_updated_at})")  # type: ignore[union-attr]

        new_id = self._insert_user_pref_in_conn(
            session,
            user_id=user_id,
            category=category,
            content=content,
            supersedes=supersede_link,
            source_session_id=source_session_id,
            source_project_id=source_project_id,
        )
        if new_id is None:
            # The exact same content is already active for this user → the app-side content_hash+content
            # backstop made the insert a no-op. Count it skipped (the relations above still applied).
            logger.debug("apply_pref_ops: add collapsed on an active (user_id, content_hash) duplicate; skipped")
            counts["skipped"] += 1  # type: ignore[operator]
        elif supersede_link is not None:
            counts["superseded"] += 1  # type: ignore[operator]
            counts["added_ids"].append(
                f"[u{new_id}] {content} ({datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')})"
            )  # type: ignore[union-attr]
        else:
            counts["added"] += 1  # type: ignore[operator]
            counts["added_ids"].append(
                f"[u{new_id}] {content} ({datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')})"
            )  # type: ignore[union-attr]

    def gc_retracted_user_prefs(self, *, window_days: int = _PREF_RESURRECTION_WINDOW_DAYS) -> int:
        """Hard-delete retracted tombstones older than the resurrection window. Returns rows deleted.

        GATED on ``status='retracted'`` (that conjunct is what makes reusing ``last_confirmed`` as the
        tombstone clock safe — for an ACTIVE row ``last_confirmed`` means 'time since reinforced', so an
        old-but-active row must NOT be swept). The GC cron is deferred; this is the one-query mechanism
        (SOFT-2088 §6.1). Postgres: cast the string ``last_confirmed`` column to ``timestamptz`` and
        compare against ``now() - make_interval(days => :d)``.
        """
        with self._session() as session:
            result = session.execute(
                text(
                    "DELETE FROM user_prefs WHERE status = 'retracted' "
                    "AND last_confirmed::timestamptz < now() - make_interval(days => :d)"
                ),
                {"d": window_days},
            )
            return int(result.rowcount or 0)

    # ---------- reasoning ----------

    def append_traces(self, session_id: str, traces: Iterable[Mapping[str, Any]]) -> None:
        rows = [
            {
                "session_id": session_id,
                "turn_id": tr.get("turn_id", 0),
                "capture_type": tr.get("capture_type", "thinking"),
                "content": tr.get("content", ""),
                "meta": json.dumps(tr["meta"]) if tr.get("meta") else None,
            }
            for tr in traces
        ]
        if not rows:
            return
        with self._session() as session:
            session.execute(
                text(
                    """
                    INSERT INTO reasoning_traces(session_id, turn_id, capture_type, content, meta)
                    VALUES (:session_id, :turn_id, :capture_type, :content, :meta)
                    """
                ),
                rows,
            )

    def list_traces(self, session_id: str, *, turn_id: int | None = None) -> list[dict[str, Any]]:
        with self._session() as session:
            if turn_id is None:
                rows = (
                    session.execute(
                        text("SELECT * FROM reasoning_traces WHERE session_id = :session_id ORDER BY id ASC"),
                        {"session_id": session_id},
                    )
                    .mappings()
                    .all()
                )
            else:
                rows = (
                    session.execute(
                        text(
                            "SELECT * FROM reasoning_traces WHERE session_id = :session_id AND turn_id = :turn_id ORDER BY id ASC"
                        ),
                        {"session_id": session_id, "turn_id": turn_id},
                    )
                    .mappings()
                    .all()
                )
        return [dict(r) for r in rows]

    # ---------- user_findings ----------

    def promote_user_findings(
        self,
        *,
        session_id: str,
        user_id_int: int = 1,
        project_id_int: int = 1,
        title: str,
        body: str,
        confidence: float | None = None,
        entity_drug: str | None = None,
        entity_gene: str | None = None,
        entity_cell_line: str | None = None,
        source: str = "transcript",
        source_ref: str | None = None,
    ) -> int:
        """Insert a finding and return its id. If a finding with the same
        (project_id, title, entity_drug, entity_gene, entity_cell_line) already
        exists, return the existing id without inserting (get_or_create semantics).

        Dedup is app-enforced: seek idx_user_findings_dedup by content_hash, then
        confirm the actual fields to guard against hash collisions.
        """

        chash = _content_hash(_user_findings_hash_key(title, entity_drug, entity_gene, entity_cell_line))
        _dd_params = {
            "dd_pid": project_id_int,
            "dd_chash": chash,
            "dd_title": title,
            "dd_drug": entity_drug,
            "dd_gene": entity_gene,
            "dd_cell": entity_cell_line,
        }
        # GET — read-only fast path; a dedup hit skips the write lock.
        with self._session() as session:
            row = session.execute(text(_FINDINGS_DEDUP_SQL), _dd_params).mappings().first()
        if row is not None:
            return int(row["id"])
        # CREATE — re-check under the write lock to close the read→write race.
        with self._session() as session:
            return self._promote_user_findings_in_conn(
                session,
                session_id=session_id,
                user_id_int=user_id_int,
                project_id_int=project_id_int,
                title=title,
                body=body,
                confidence=confidence,
                entity_drug=entity_drug,
                entity_gene=entity_gene,
                entity_cell_line=entity_cell_line,
                source=source,
                source_ref=source_ref,
            )

    @staticmethod
    def _promote_user_findings_in_conn(
        session: Session,
        *,
        session_id: str,
        user_id_int: int,
        project_id_int: int,
        title: str,
        body: str,
        confidence: float | None = None,
        entity_drug: str | None = None,
        entity_gene: str | None = None,
        entity_cell_line: str | None = None,
        source: str = "transcript",
        source_ref: str | None = None,
    ) -> int:
        """get-or-create a finding on an EXISTING SA session (no own txn).

        Used by ``promote_user_findings`` (its CREATE branch) and by ``write_checkpoint``
        so findings + facts + context can share one transaction. Re-checks the dedup
        index before inserting, so it is safe to call inside a serialized write txn.

        Findings are content-guarded here (the shared INSERT choke point), so BOTH the
        per-run and the session-end paths neutralize prompt-injection before storage
        (SOFT-1317 / #147). Guarding here — not in the public method's read fast-path —
        avoids double-applying the truncation cap; that GET is then a raw false-miss at
        worst (never a false-hit), so dedup stays correct.
        """

        from scigent.kernel.content_guard import guard_memory_content  # lazy — avoids circular import

        title = guard_memory_content(title, max_chars=200).cleaned
        body = guard_memory_content(body, max_chars=4000).cleaned
        if not title.strip():
            # Containment (locked decision d): the guard emptied the title — an injection-only
            # finding. Store nothing and return id=0 (never a real finding id).
            return 0
        chash = _content_hash(_user_findings_hash_key(title, entity_drug, entity_gene, entity_cell_line))
        row = (
            session.execute(
                text(_FINDINGS_DEDUP_SQL),
                {
                    "dd_pid": project_id_int,
                    "dd_chash": chash,
                    "dd_title": title,
                    "dd_drug": entity_drug,
                    "dd_gene": entity_gene,
                    "dd_cell": entity_cell_line,
                },
            )
            .mappings()
            .first()
        )
        if row is not None:
            return int(row["id"])
        # ON CONFLICT DO NOTHING RETURNING id catches the concurrent-creator race
        # against UNIQUE(project_id, content_hash) — the second writer's INSERT
        # returns no row instead of raising, so a shared transaction (e.g. inside
        # write_checkpoint) doesn't get rolled back. Fall through to a SELECT for
        # the winning row's id.
        pm_result = session.execute(
            text(
                """
            INSERT INTO user_findings(session_id, user_id, project_id, title, body, confidence,
                                 entity_drug, entity_gene, entity_cell_line,
                                 source, source_ref, content_hash)
            VALUES (:session_id, :uid, :pid, :title, :body, :confidence,
                    :drug, :gene, :cell, :source, :source_ref, :chash)
            ON CONFLICT (project_id, content_hash) DO NOTHING
            RETURNING id
            """
            ),
            {
                "session_id": session_id,
                "uid": user_id_int,
                "pid": project_id_int,
                "title": title,
                "body": body,
                "confidence": confidence,
                "drug": entity_drug,
                "gene": entity_gene,
                "cell": entity_cell_line,
                "source": source,
                "source_ref": source_ref,
                "chash": chash,
            },
        )
        new_id = pm_result.scalar()
        if new_id is not None:
            return int(new_id)
        # Conflict — another creator won the race. Re-read on the actual UNIQUE
        # columns (project_id, content_hash), NOT the full dedup lookup:
        # content_hash is derived from title/entity_* normalised via
        # ``_user_findings_hash_key`` (.strip().lower()), while those columns
        # are stored raw. A same-content, case-drifted racer (A wrote "Aspirin",
        # B raced with "aspirin") shares a chash — but _FINDINGS_DEDUP_SQL's
        # ``title = :dd_title`` comparison against A's stored raw value would
        # miss and return 0, handing the caller a bogus finding id.
        existing = (
            session.execute(
                text("SELECT id FROM user_findings WHERE project_id = :pid AND content_hash = :chash LIMIT 1"),
                {"pid": project_id_int, "chash": chash},
            )
            .mappings()
            .first()
        )
        return int(existing["id"]) if existing is not None else 0

    def search_user_findings(
        self, query: str, *, user_id_int: int | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        """Raw tsvector search over findings, ordered by rank, optionally user-scoped.

        The query is matched against ``user_findings.search_tsv`` via an OR-of-tokens
        ``to_tsquery('simple', 'brca | survival')`` (built by ``_or_tsquery``) — so
        ``search_user_findings("brca survival")`` returns findings containing "brca" OR
        "survival". A blank/token-less query returns ``[]`` without issuing SQL. When
        ``user_id_int`` is given, results are restricted to that user's findings (across all
        of their projects — findings are a per-user cross-project discovery lens).

        This orders by raw ``ts_rank`` only. The agent-facing tool uses
        :func:`scigent.memory.retrieval.search_findings_ranked`, which reranks the candidate
        pool by a Jaccard/confidence/recency blend (mirrors the facts retriever).
        """
        match = self._or_tsquery(query)
        if not match:
            return []
        pm_cols = _qualify("f", _USER_FINDINGS_COLS)
        user_clause = " AND f.user_id = :uid" if user_id_int is not None else ""
        params: dict[str, Any] = {"lim": limit, "fts_q": match}
        if user_id_int is not None:
            params["uid"] = user_id_int
        sql = text(
            f"""
            SELECT {pm_cols} FROM user_findings f
            WHERE f.search_tsv @@ to_tsquery('simple', :fts_q){user_clause}
            ORDER BY ts_rank(f.search_tsv, to_tsquery('simple', :fts_q)) DESC
            LIMIT :lim
            """
        )
        with self._session() as session:
            rows = session.execute(sql, params).mappings().all()
        return [dict(r) for r in rows]

    def user_findings_candidates(
        self, query: str, *, user_id_int: int | None = None, limit: int = 30
    ) -> list[dict[str, Any]]:
        """Read-only tsvector candidate pool for the findings reranker (search_findings_ranked).

        The finding-side analog of :meth:`project_memory_candidates`: OR-of-tokens
        ``to_tsquery`` match against ``user_findings.search_tsv``, exposes the raw
        ``ts_rank`` as ``lex_rank``, writes nothing, and optionally restricts to one user's
        findings (across all of their projects).
        """
        match = self._or_tsquery(query)
        if not match:
            return []
        pm_cols = _qualify("f", _USER_FINDINGS_COLS)
        user_clause = " AND f.user_id = :uid" if user_id_int is not None else ""
        params: dict[str, Any] = {"lim": limit, "fts_q": match}
        if user_id_int is not None:
            params["uid"] = user_id_int
        sql = text(
            f"""
            SELECT {pm_cols},
                   ts_rank(f.search_tsv, to_tsquery('simple', :fts_q)) AS lex_rank
            FROM user_findings f
            WHERE f.search_tsv @@ to_tsquery('simple', :fts_q){user_clause}
            ORDER BY lex_rank DESC LIMIT :lim
            """
        )
        # tsvector search is tolerant of any query text, so any OperationalError here is a
        # real infra failure (connection reset, timeout) and is left to propagate.
        with self._session() as session:
            rows = session.execute(sql, params).mappings().all()
        return [dict(r) for r in rows]

    def recent_user_findings(
        self, project_id_int: int, *, user_id_int: int, min_confidence: float = 0.6, days: int = 90, limit: int = 5
    ) -> list[dict[str, Any]]:
        """Partition-scoped, confidence-ranked recent findings for the L3 digest.

        Quality-first: NULL / low-confidence findings are excluded so speculative
        observability data never reaches the always-loaded prompt. Deterministic
        order (confidence, then recency, then id) keeps the cached prompt stable.

        **Why ``user_id_int`` is REQUIRED and not a default (SOFT-2993).** A project belongs
        to exactly one user, so on correctly-stamped data ``project_id`` alone already implies
        the owner and this predicate is redundant. It is not there for the correct rows — it is
        there for the MISFILED one. Two writers used to take their partition from a
        process-global profile that in a gateway process is nobody's and reads
        ``local``/``default``, stamping findings ``(user 1, project 1)`` regardless of whose
        session produced them; the ``e3a17c5b9042`` repartition migration exists to re-file the
        rows they already wrote, and can only re-file the ones ``session_id`` can attribute.
        A row whose ``user_id`` and ``project_id`` disagree is therefore a shape this table has
        really held. Everything this method returns is folded into the ALWAYS-LOADED system
        prompt, so a single such row is read by the model on every turn of a session it does
        not belong to — the highest-blast-radius reader in the table. Scoping on the full
        partition pair makes the digest fail closed on that row instead of serving it.

        The parameter is keyword-only and has NO default deliberately. A default of ``1`` is
        precisely the mechanism that manufactured the misfile class in the first place, and an
        ``int | None = None`` "optional filter" (the shape ``search_user_findings`` and
        ``user_findings_candidates`` use, correctly — those are broadening searches where an
        unscoped sweep is a legitimate mode) would let a future caller silently reopen the leak
        by omission. Required means a caller that forgets gets a ``TypeError`` at its own call
        site on the first execution, not a quiet cross-user read in a system prompt.

        Note this does NOT re-file or repair the misfiled row; it only stops serving it. The
        row stays visible to an operator (and to the migration) exactly where it landed.
        """
        import datetime as _dt

        # Compute the recency cutoff in Python so the query stays a plain string compare, no
        # ``INTERVAL``/timezone dance at bind time.
        #
        # Format-matching invariant: ``created_at`` is a ``Mapped[str]`` (VARCHAR) with a
        # ``CURRENT_TIMESTAMP`` server default. PG's implicit ``timestamptz → varchar`` cast
        # produces ``YYYY-MM-DD HH:MM:SS.ffffff+00`` (space-separated, microsecond precision,
        # ``+00`` tz suffix). The cutoff format must be a lexicographically-comparable prefix —
        # ``YYYY-MM-DD HH:MM:SS`` works because the DB value at the same wall-clock second
        # extends this prefix with ``.ffffff+00``, so ``created_at >= :cutoff`` correctly
        # includes rows at the cutoff instant (space (0x20) < any digit, so ".100000+00" >
        # ""). ``.isoformat()`` is FORBIDDEN — it produces ``T``-separated with ``+00:00`` and
        # ``T (0x54) > space (0x20)``, which flips every same-day row into the exclude set
        # (original A3 review finding, now framed against the PG format that made it real).
        # A future migration to ``created_at: TIMESTAMPTZ`` collapses this whole invariant.
        cutoff = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=int(days))).strftime("%Y-%m-%d %H:%M:%S")
        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        """
                SELECT title, body, confidence, entity_drug, entity_gene, entity_cell_line,
                       source, source_ref, created_at
                FROM user_findings
                WHERE project_id = :pid AND user_id = :uid
                  AND confidence IS NOT NULL AND confidence >= :min_conf
                  AND created_at >= :cutoff
                ORDER BY confidence DESC, created_at DESC, id DESC
                LIMIT :lim
                """
                    ),
                    {
                        "pid": project_id_int,
                        "uid": user_id_int,
                        "min_conf": min_confidence,
                        "cutoff": cutoff,
                        "lim": int(limit),
                    },
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    def get_session_user_findings(self, session_id: str) -> list[dict[str, Any]]:
        """Project-memory rows (findings) written for ``session_id``, chronological (created_at, id).
        Empty when none.

        Session-scoped counterpart to ``recent_user_findings`` (project-scoped) — used by the j12
        vault export to list this session's discoveries.
        """

        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        """
                SELECT title, body, confidence, entity_drug, entity_gene, entity_cell_line,
                       source, source_ref, created_at
                FROM user_findings WHERE session_id = :sid ORDER BY created_at, id
                """
                    ),
                    {"sid": session_id},
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    # ---------- project_memory ----------

    @staticmethod
    def _visibility_clause(user_id_int: int, project_id_int: int) -> tuple[str, dict[str, Any]]:
        """SQL fragment + named params enforcing the scope visibility ladder.

        project → same (user_id, project_id); user → same user_id, any project.
        NO fragment crosses user_id: a fact is only ever visible to its owner. The
        cross-user 'global' tier is deliberately absent under single-user infra (see
        _FACT_SCOPES) — nothing is written at that scope and nothing is served from it,
        so a stray 'global' row (should one exist) is invisible until SOFT-1327 re-adds
        the branch here.

        Returns ``(sql_fragment, param_dict)`` using named placeholders compatible
        with ``sqlalchemy.text()``. Callers merge the returned dict into their own
        param dict before executing.
        """
        return (
            "(f.scope = 'project' AND f.user_id = :vis_uid AND f.project_id = :vis_pid)"
            " OR (f.scope = 'user' AND f.user_id = :vis_uid)",
            {"vis_uid": user_id_int, "vis_pid": project_id_int},
        )

    def add_project_memory(
        self,
        *,
        content: str,
        user_id_int: int = 1,
        project_id_int: int = 1,
        scope: str = "project",
        category: str = "general",
    ) -> int:
        """Insert a fact, returning its id — thin wrapper over ``get_or_create_project_memory``
        for callers that don't need the created flag (Hermes ``add_project_memory`` semantics:
        dedups on ``(user_id, project_id, content)``, returns the existing id on a hit)."""
        fact_id, _ = self.get_or_create_project_memory(
            content=content,
            user_id_int=user_id_int,
            project_id_int=project_id_int,
            scope=scope,
            category=category,
        )
        return fact_id

    def get_or_create_project_memory(
        self,
        *,
        content: str,
        user_id_int: int = 1,
        project_id_int: int = 1,
        scope: str = "project",
        category: str = "general",
        session_id: str | None = None,
    ) -> tuple[int, bool]:
        """Dict-style get-or-create. Returns ``(id, created)``.

        ``created=False`` means a fact with this ``(user_id, project_id, content)``
        already existed and is returned unchanged — scope/category and
        ``session_id`` are ignored on a hit (the producing session is recorded once,
        at creation). Dedup is app-enforced: the lookup seeks the small
        idx_project_memory_dedup index by ``content_hash`` then confirms ``content =`` (so a
        hash collision can never cause a false dedup). A hit is a plain read (no write
        txn); a miss re-checks **inside** the write transaction — closing the read→write
        race in the absence of a UNIQUE backstop — before inserting.

        Content is whitespace-normalized here (internal runs → single space, ends
        trimmed): it IS the dedup key, so doing it in the store keeps the key
        consistent for every caller and stored facts single-line for the
        ``<memory-context>`` block. ``add_project_memory`` delegates here, so it normalizes too.
        """
        from scigent.kernel.content_guard import guard_memory_content  # lazy — avoids circular import

        if not content or not content.strip():
            raise ValueError("content must not be empty")  # caller error — pre-guard
        content = " ".join(guard_memory_content(content).cleaned.split())
        if not content:
            # Containment, not refusal (locked decision d): the entire content was an
            # injection/secret payload the guard stripped away. Store nothing and report
            # not-created (id=0) instead of raising — id=0 is never a real fact id.
            return 0, False

        chash = _content_hash(content)
        _dd_params = {"dd_uid": user_id_int, "dd_pid": project_id_int, "dd_chash": chash, "dd_content": content}
        # GET — read-only; a dedup hit returns here without taking the write lock.
        with self._session() as session:
            row = session.execute(text(_FACTS_DEDUP_SQL), _dd_params).mappings().first()
        if row is not None:
            return int(row["id"]), False
        # CREATE — re-check + insert under the serialized write lock.
        with self._session() as session:
            return self._get_or_create_project_memory_in_conn(
                session,
                content=content,
                user_id_int=user_id_int,
                project_id_int=project_id_int,
                scope=scope,
                category=category,
                session_id=session_id,
            )

    @staticmethod
    def _get_or_create_project_memory_in_conn(
        session: Session,
        *,
        content: str,
        user_id_int: int,
        project_id_int: int,
        scope: str = "project",
        category: str = "general",
        session_id: str | None = None,
        reinforce_on_hit: bool = False,
    ) -> tuple[int, bool]:
        """get-or-create a fact on an EXISTING SA session (no own txn).

        Used by ``get_or_create_project_memory`` (its CREATE branch) and ``write_checkpoint``.
        Normalizes + content-guards (idempotent), re-checks the dedup index under the write
        lock, validates scope only on a miss (ignored on a hit), then inserts. Guarding here
        too means the ``write_checkpoint`` path (which bypasses the public method) is covered.

        ``reinforce_on_hit`` (the memory API's add, ``get_or_create_project_memory_admitted``): a hit
        is a RE-CONFIRM of the existing fact, so its ``reinforcement_count`` is incremented and its
        ``updated_at`` bumped. The checkpoint writer leaves it off: re-extracting a fact is not the
        agent re-asserting it.
        """

        from scigent.kernel.content_guard import guard_memory_content  # lazy — avoids circular import

        if not content or not content.strip():
            raise ValueError("content must not be empty")  # caller error — pre-guard
        content = " ".join(guard_memory_content(content).cleaned.split())
        if not content:
            return 0, False  # containment — guard stripped the entire payload
        chash = _content_hash(content)
        row = (
            session.execute(
                text(_FACTS_DEDUP_SQL),
                {"dd_uid": user_id_int, "dd_pid": project_id_int, "dd_chash": chash, "dd_content": content},
            )
            .mappings()
            .first()
        )
        if row is not None:
            if reinforce_on_hit:
                StateDB._reinforce_project_memory_in_conn(session, int(row["id"]))
            return int(row["id"]), False
        if scope not in _FACT_SCOPES:
            raise ValueError(f"invalid scope: {scope!r}")
        # ON CONFLICT DO NOTHING RETURNING id — same rationale as
        # _promote_user_findings_in_conn: the second concurrent creator hits UNIQUE
        # (user_id, project_id, content_hash) and returns no row instead of raising,
        # so a shared txn (write_checkpoint) stays intact. Fall through to a SELECT
        # for the winning row's id.
        sm_result = session.execute(
            text(
                """
            INSERT INTO project_memory(user_id, project_id, scope, content, content_hash, category, session_id)
            VALUES (:uid, :pid, :scope, :content, :chash, :category, :session_id)
            ON CONFLICT (user_id, project_id, content_hash) DO NOTHING
            RETURNING id
            """
            ),
            {
                "uid": user_id_int,
                "pid": project_id_int,
                "scope": scope,
                "content": content,
                "chash": chash,
                "category": category,
                "session_id": session_id,
            },
        )
        new_id = sm_result.scalar()
        if new_id is not None:
            return int(new_id), True
        # Conflict — another creator won the race. Re-read to get its id; report created=False.
        existing = (
            session.execute(
                text(_FACTS_DEDUP_SQL),
                {"dd_uid": user_id_int, "dd_pid": project_id_int, "dd_chash": chash, "dd_content": content},
            )
            .mappings()
            .first()
        )
        if existing is None:
            return 0, False
        if reinforce_on_hit:
            StateDB._reinforce_project_memory_in_conn(session, int(existing["id"]))
        return int(existing["id"]), False

    @staticmethod
    def _reinforce_project_memory_in_conn(session: Session, fact_id: int) -> None:
        """One reinforcement of fact ``fact_id``: count +1 and ``updated_at`` bumped (it is fresh again)."""
        session.execute(
            text(
                "UPDATE project_memory SET reinforcement_count = reinforcement_count + 1, "
                "updated_at = CURRENT_TIMESTAMP WHERE id = :fid"
            ),
            {"fid": fact_id},
        )

    def get_or_create_project_memory_admitted(
        self,
        content: str,
        *,
        caller_session_id: str,
        source_child_session_ids: Sequence[str],
        user_id_int: int = 1,
        project_id_int: int = 1,
        scope: str = "project",
        category: str = "general",
    ) -> tuple[int, bool]:
        """Get-or-create project memory on behalf of ``caller_session_id`` (the memory API's add).

        A hit re-confirms the existing fact and reinforces it (``reinforce_on_hit``).
        ``source_child_session_ids`` is accepted for call-site compatibility and recorded nowhere:
        delegated returns are plain text now (no non-citable carrier state to validate against).
        """
        if not caller_session_id:
            raise NonCitableStateUnavailable("active session is unavailable")
        with self._session() as session:
            return self._get_or_create_project_memory_in_conn(
                session,
                content=content,
                user_id_int=user_id_int,
                project_id_int=project_id_int,
                scope=scope,
                category=category,
                session_id=caller_session_id,
                reinforce_on_hit=True,
            )

    def search_project_memory(
        self,
        query: str,
        *,
        user_id_int: int = 1,
        project_id_int: int = 1,
        category: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Visibility-filtered tsvector search ordered by ts_rank.

        Matches the query against ``project_memory.search_tsv`` via an OR-of-tokens
        ``to_tsquery`` — a fact is recalled if it shares ANY query term. ``category``
        optionally narrows. The (user_id, project_id, scope) privacy boundary is applied
        via ``_visibility_clause``.
        """

        match = self._or_tsquery(query)
        if not match:
            return []
        vis_sql, vis_params = self._visibility_clause(user_id_int, project_id_int)
        category_clause = ""
        if category is not None:
            category_clause = "AND f.category = :category"
        sm_cols = _qualify("f", _PROJECT_MEMORY_COLS)
        sql = text(
            f"""
            SELECT {sm_cols} FROM project_memory f
            WHERE f.search_tsv @@ to_tsquery('simple', :fts_q)
              AND ({vis_sql})
              {category_clause}
            ORDER BY ts_rank(f.search_tsv, to_tsquery('simple', :fts_q)) DESC
            LIMIT :lim
            """
        )
        params: dict[str, Any] = {"fts_q": match, **vis_params}
        if category is not None:
            params["category"] = category
        params["lim"] = limit
        with self._session() as session:
            rows = session.execute(sql, params).mappings().all()
        return [dict(r) for r in rows]

    def list_project_memory(
        self,
        *,
        user_id_int: int = 1,
        project_id_int: int = 1,
        category: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Visibility-filtered browse ordered by recency. No FTS."""

        vis_sql, vis_params = self._visibility_clause(user_id_int, project_id_int)
        params: dict[str, Any] = {**vis_params}
        category_clause = ""
        if category is not None:
            category_clause = "AND f.category = :category"
            params["category"] = category
        params["lim"] = limit
        sm_cols = _qualify("f", _PROJECT_MEMORY_COLS)
        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        f"""
                SELECT {sm_cols} FROM project_memory f
                WHERE ({vis_sql})
                  {category_clause}
                ORDER BY f.id DESC
                LIMIT :lim
                """
                    ),
                    params,
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    def get_visible_project_memory(
        self, fact_id: int, *, user_id_int: int = 1, project_id_int: int = 1
    ) -> dict[str, Any] | None:
        """Return the fact with ``fact_id`` IF it is visible to ``(user_id, project_id)``
        under the scope ladder, else None. The id handle reaches the caller via search
        results or a ``<memory-context>`` ``#id``; this re-applies the privacy boundary
        so an id can't read across it. Callers needing *ownership* (replace/remove) also
        check ``row["user_id"] == user_id``."""

        vis_sql, vis_params = self._visibility_clause(user_id_int, project_id_int)
        params: dict[str, Any] = {"fid": fact_id, **vis_params}
        sm_cols = _qualify("f", _PROJECT_MEMORY_COLS)
        with self._session() as session:
            row = (
                session.execute(
                    text(f"SELECT {sm_cols} FROM project_memory f WHERE f.id = :fid AND ({vis_sql})"),
                    params,
                )
                .mappings()
                .first()
            )
        return dict(row) if row is not None else None

    def update_project_memory(
        self,
        fact_id: int,
        *,
        content: str | None = None,
        category: str | None = None,
        scope: str | None = None,
    ) -> bool:
        """Partial update; ``updated_at`` is bumped. Returns False if the row is absent.
        Raises ValueError on a bad scope. ``scope`` is the explicit promotion path
        (e.g. project → user).
        """

        if scope is not None and scope not in _FACT_SCOPES:
            raise ValueError(f"invalid scope: {scope!r}")
        with self._session() as session:
            return self._update_project_memory_in_conn(
                session,
                fact_id,
                content=content,
                category=category,
                scope=scope,
            )

    @staticmethod
    def _update_project_memory_in_conn(
        session: Session,
        fact_id: int,
        *,
        content: str | None = None,
        category: str | None = None,
        scope: str | None = None,
        reinforce: bool = False,
    ) -> bool:
        """``reinforce`` (the memory API's supersede): an applied content replacement also increments
        ``reinforcement_count``; a contained (guard-emptied) replacement or a metadata-only update does not."""
        if scope is not None and scope not in _FACT_SCOPES:
            raise ValueError(f"invalid scope: {scope!r}")
        assignments = ["updated_at = CURRENT_TIMESTAMP"]
        params: dict[str, Any] = {}
        if content is not None:
            from scigent.kernel.content_guard import guard_memory_content  # lazy — avoids circular import

            norm = " ".join(guard_memory_content(content).cleaned.split())
            # Containment (locked decision d): if the guard emptied the replacement content
            # (pure payload), skip the content update — leaving existing content unchanged.
            if norm:
                assignments.append("content = :content")
                params["content"] = norm
                assignments.append("content_hash = :content_hash")
                params["content_hash"] = _content_hash(norm)
                if reinforce:
                    assignments.append("reinforcement_count = reinforcement_count + 1")
        if category is not None:
            assignments.append("category = :category")
            params["category"] = category
        if scope is not None:
            assignments.append("scope = :scope")
            params["scope"] = scope
        params["fid"] = fact_id
        result = session.execute(text(f"UPDATE project_memory SET {', '.join(assignments)} WHERE id = :fid"), params)
        return bool(result.rowcount)

    def update_project_memory_admitted(
        self,
        fact_id: int,
        *,
        caller_session_id: str,
        source_child_session_ids: Sequence[str],
        content: str | None = None,
        category: str | None = None,
        scope: str | None = None,
    ) -> bool:
        """Update one project-memory fact on behalf of ``caller_session_id`` (the memory API's
        supersede, which reinforces the fact; see :meth:`get_or_create_project_memory_admitted` for
        ``source_child_session_ids``)."""
        if not caller_session_id:
            raise NonCitableStateUnavailable("active session is unavailable")
        with self._session() as session:
            return self._update_project_memory_in_conn(
                session,
                fact_id,
                content=content,
                category=category,
                scope=scope,
                reinforce=True,
            )

    def set_project_memory_pinned(self, fact_id: int, *, pinned: bool) -> bool:
        """Pin or unpin fact ``fact_id`` (the memory API's pin / unpin). Returns False if the row is
        absent. Not a content change, so ``updated_at`` and ``reinforcement_count`` are left alone.
        Callers check visibility and ownership first (``get_visible_project_memory``)."""
        with self._session() as session:
            result = session.execute(
                text("UPDATE project_memory SET pinned = :pinned WHERE id = :fid"),
                {"pinned": bool(pinned), "fid": fact_id},
            )
            return bool(result.rowcount)

    def list_project_memory_by_standing(
        self,
        *,
        user_id_int: int = 1,
        project_id_int: int = 1,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Visibility-filtered facts in L5 selection order: every pinned fact, then the unpinned by
        ``reinforcement_count`` (highest first), newest-first (``updated_at``, then ``id``) within
        each group. The caller applies the token budget (``scigent.memory.snapshot``)."""

        vis_sql, vis_params = self._visibility_clause(user_id_int, project_id_int)
        sm_cols = _qualify("f", _PROJECT_MEMORY_COLS)
        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        f"""
                SELECT {sm_cols} FROM project_memory f
                WHERE ({vis_sql})
                ORDER BY CASE WHEN f.pinned THEN 1 ELSE 0 END DESC,
                         CASE WHEN f.pinned THEN 0 ELSE f.reinforcement_count END DESC,
                         f.updated_at DESC, f.id DESC
                LIMIT :lim
                """
                    ),
                    {**vis_params, "lim": limit},
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    def remove_project_memory(self, fact_id: int) -> bool:
        """Delete a fact (FTS row removed via the AD trigger). Returns False if absent."""

        with self._session() as session:
            result = session.execute(text("DELETE FROM project_memory WHERE id = :fid"), {"fid": fact_id})
            return bool(result.rowcount)

    def project_memory_candidates(
        self,
        query: str,
        *,
        user_id_int: int = 1,
        project_id_int: int = 1,
        category: str | None = None,
        exclude_category: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        """Read-only tsvector candidate pool for the reranker (search_memory).

        Matches an OR of the query's tokens against ``project_memory.search_tsv`` via
        ``to_tsquery`` — so a multi-word turn recalls a fact that shares ANY term (a wide pool
        the reranker then narrows) — and exposes the raw ``ts_rank`` as ``lex_rank``.
        """

        match = self._or_tsquery(query)
        if not match:
            return []
        vis_sql, vis_params = self._visibility_clause(user_id_int, project_id_int)
        category_clause = ""
        if category is not None:
            category_clause = "AND f.category = :category"
        exclude_category_clause = ""
        if exclude_category is not None:
            exclude_category_clause = "AND f.category <> :exclude_category"
        sm_cols = _qualify("f", _PROJECT_MEMORY_COLS)
        sql = text(
            f"""
            SELECT {sm_cols}, ts_rank(f.search_tsv, to_tsquery('simple', :fts_q)) AS lex_rank
            FROM project_memory f
            WHERE f.search_tsv @@ to_tsquery('simple', :fts_q)
              AND ({vis_sql})
              {category_clause}
              {exclude_category_clause}
            ORDER BY lex_rank DESC
            LIMIT :lim
            """
        )
        params: dict[str, Any] = {"fts_q": match, **vis_params}
        if category is not None:
            params["category"] = category
        if exclude_category is not None:
            params["exclude_category"] = exclude_category
        params["lim"] = limit
        with self._session() as session:
            rows = session.execute(sql, params).mappings().all()
        return [dict(r) for r in rows]

    # ---------- tool_result_cache (epic k, SOFT-1718) ----------
    # Two tables (see models.py): ``tool_result_cache`` = call-level metadata + LRU/TTL surface (one
    # row per cached tool call, ``last_accessed`` = LRU recency + TTL anchor, live iff > now - ttl);
    # ``tool_result_nodes`` = the stub tree, one row per node keyed by its own git-style ``key`` (PK),
    # with ``cache_key`` FK -> tool_result_cache(key) ON DELETE CASCADE (evicting a call frees its whole
    # subtree for free) and ``value``. The ROOT node reuses the call's ``key`` (v9 root-key simplification),
    # so the top node is ``tool_result_nodes WHERE key = cache_key`` — there is no ``root`` column. The FK is
    # one-way (nodes.cache_key -> cache.key), so a call + its tree still write in ONE transaction
    # (``put_tool_call``: parent row first, then nodes). FK enforcement is armed on every connect, so the
    # cascade fires inside ``transaction()``.

    @staticmethod
    def _upsert_tool_cache_row(session: Session, e: Mapping[str, Any]) -> None:
        """Upsert one metadata row. Identity (tool_name/params/partition) is write-once; ``last_accessed``
        is refreshed on conflict (defaults to now when the entry omits it) but ONLY forward — the
        ``DO UPDATE ... WHERE excluded.last_accessed > tool_result_cache.last_accessed`` guard makes recency
        monotonic, so a peer process flushing a stale warm-load can't regress a newer durable recency back
        to an older value and get a still-hot row swept early (SOFT-1722 F6). The guard is a STRICT ``>``, so
        an incoming recency EQUAL to the stored one (both at whole-second resolution — see ``_now_iso``) is a
        no-op rather than a rewrite; that's harmless for recency (an equal-second tie leaves the row exactly
        as live/stale as it already was) and saves a redundant write. Gating the WHOLE update on
        newer recency is safe here because the identity columns are content-addressed/stable for a given
        ``key`` — the only mutable column is ``last_accessed`` itself, which we want monotonic. The root
        node reuses this ``key`` (v9), so there is no ``root`` column to carry forward — a metadata-only
        LRU/TTL bump (``put_tool_call`` with ``nodes=()``) simply re-stamps recency."""
        # Compute default recency in Python — mixing ``CURRENT_TIMESTAMP`` (timestamptz)
        # into a VARCHAR column via COALESCE trips a type mismatch on PG.
        import datetime as _dt

        last_accessed = e.get("last_accessed") or _dt.datetime.now(_dt.UTC).replace(tzinfo=None).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        # ``raw_len`` (SOFT-1722 F5) is INSERT-only: it's the raw result's byte length, immutable per
        # content-addressed ``key`` (the tokens_saved size handle). It is deliberately NOT in the DO UPDATE
        # SET — the update touches only ``last_accessed`` under the F6 monotonic guard; adding raw_len there
        # would fight that WHERE gate. A caller that omits it (an LRU/TTL metadata bump) defaults to NULL
        # (→ treated as 0 downstream), and since the first put's row already carries it, the omission on a
        # later bump never regresses it. CAVEAT: because it is write-once, raw_len can go STALE if a
        # NON-volatile tool is re-put with a DIFFERENT-sized result — the row keeps the FIRST length, so a
        # later warmed HIT computes tokens_saved from the OLD size. That is a caller misconfig precondition,
        # not a data bug: a tool whose output varies for the same params is non-deterministic and MUST be
        # marked ``volatile`` (never cached), so a well-configured cache never re-puts a size-changed result.
        session.execute(
            text(
                """
                INSERT INTO tool_result_cache(
                    key, tool_name, params, user_id, project_id, last_accessed, raw_len, authority,
                    effective_base_budget
                )
                VALUES (
                    :key, :tool_name, :params, :user_id, :project_id, :last_accessed, :raw_len, :authority,
                    :effective_base_budget
                )
                ON CONFLICT(key) DO UPDATE SET last_accessed = excluded.last_accessed
                WHERE excluded.last_accessed > tool_result_cache.last_accessed
                """
            ),
            {
                "key": e["key"],
                "tool_name": e["tool_name"],
                "params": e["params"],
                "user_id": e["user_id"],
                "project_id": e["project_id"],
                "last_accessed": last_accessed,
                "raw_len": e.get("raw_len"),
                # SOFT-2368: INSERT-only like raw_len — immutable per content-addressed key, and NOT in
                # the DO UPDATE SET (that update is gated on the F6 monotonic-recency WHERE, which an
                # identity column must not fight). A metadata-only LRU/TTL bump omits it and leaves the
                # first put's value in place.
                "authority": e.get("authority"),
                # INSERT-only identity like raw_len/authority: the deterministic result behind one call key
                # has one knee-scaled base, and metadata recency bumps must not erase it.
                "effective_base_budget": e.get("effective_base_budget"),
            },
        )

    @staticmethod
    def _insert_tool_nodes(session: Session, nodes: Iterable[Mapping[str, Any]]) -> None:
        """Upsert node rows. Conflict on ``key`` (the node's git-style hash) refreshes ``value`` and
        ``children`` (idempotent re-put). Each mapping MUST carry ``key``, ``cache_key``, ``value`` and
        MAY carry ``children`` — an iterable of immediate child node keys, JSON-encoded into the
        ``children`` column (defaults to ``[]`` for a leaf / when omitted)."""
        for n in nodes:
            session.execute(
                text(
                    """
                    INSERT INTO tool_result_nodes(key, cache_key, value, children)
                    VALUES (:key, :cache_key, :value, :children)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, children = excluded.children
                    """
                ),
                {
                    "key": n["key"],
                    "cache_key": n["cache_key"],
                    "value": n["value"],
                    "children": json.dumps(list(n.get("children", ()))),
                },
            )

    def put_tool_call(self, entry: Mapping[str, Any], nodes: Iterable[Mapping[str, Any]] = ()) -> None:
        """Atomically persist a tool call's metadata row + its stub-tree nodes in ONE transaction.

        This is THE initial-put path. The FK is one-way (nodes.cache_key -> cache.key), so the parent row
        is upserted first and the nodes second, all inside one ``_session()``. The ROOT node
        reuses the call's ``key`` (v9), so its row is just the node whose ``key == entry["key"]`` — there
        is no ``root`` column. ``entry`` carries ``key``, ``tool_name``, ``params``, ``user_id``,
        ``project_id``, optional ``last_accessed``. Each node carries ``key``, ``cache_key``, ``value``
        and optional ``children`` (immediate child keys). Pass ``nodes=()`` for a metadata-only upsert
        (e.g. an LRU/TTL bump).
        """
        with self._session() as session:
            self._upsert_tool_cache_row(session, entry)
            self._insert_tool_nodes(session, nodes)

    def put_tool_nodes(self, nodes: Iterable[Mapping[str, Any]]) -> None:
        """Incrementally upsert stub-tree nodes for an EXISTING call — the async tree-gen / on-demand-
        expand write path. Each mapping MUST carry ``key``, ``cache_key``, ``value`` and MAY carry
        ``children`` (immediate child keys); ``cache_key`` is an FK ON DELETE CASCADE, so the owning call
        must already exist. The caller owns key-collision resolution (git-style extend) so two distinct
        nodes never share a key.
        """
        with self._session() as session:
            self._insert_tool_nodes(session, nodes)

    def warm_tool_cache(self, user_id: int, project_id: int, ttl_seconds: int) -> list[dict[str, Any]]:
        """Load all LIVE metadata rows for a partition — the in-process warm-up read.

        Scoped to ``(user_id, project_id)``; a row is LIVE iff ``last_accessed > now - ttl_seconds``
        (the sliding-TTL gate). Read-only — pruning stale rows on disk is ``sweep`` /
        ``flush_reconcile``'s job. Nodes are NOT warmed here; they're pulled lazily via
        ``get_tool_node`` on expand.
        """
        # Compute the cutoff in Python — ``last_accessed`` is a ``Mapped[str]`` (VARCHAR)
        # populated by ``CURRENT_TIMESTAMP`` server-default in ``YYYY-MM-DD HH:MM:SS`` form;
        # mirror that here so the string compare works.
        import datetime as _dt

        cutoff = (_dt.datetime.now(_dt.UTC).replace(tzinfo=None) - _dt.timedelta(seconds=int(ttl_seconds))).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        "SELECT * FROM tool_result_cache "
                        "WHERE user_id = :uid AND project_id = :pid AND last_accessed > :cutoff"
                    ),
                    {"uid": user_id, "pid": project_id, "cutoff": cutoff},
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    def flush_reconcile_tool_cache(
        self,
        user_id: int,
        project_id: int,
        delete_keys: Iterable[tuple[str, str]],
        entries: Iterable[Mapping[str, Any]],
    ) -> None:
        """Reconcile a partition's on-disk metadata: PRUNE the explicitly-evicted keys + UPSERT the live set.

        One transaction, two phases:

        1. PRUNE — delete ONLY the exact keys in ``delete_keys`` (the keys THIS caller's cache explicitly
           evicted since its last flush — NOT "everything else"), each RECENCY-GUARDED. ``delete_keys`` is an
           iterable of ``(key, last_accessed)`` pairs where ``last_accessed`` is the entry's recency AT
           EVICTION time (captured in ``snapshot_for_flush``). Each delete is partition-scoped, per-key
           recency-matched (``key = K AND last_accessed <= :captured``), and CASCADE-drops that call's nodes.
           The recency match closes a snapshot→DELETE race: ``snapshot_for_flush`` captures ``delete_keys``
           then RELEASES the in-memory lock, and this DELETE runs later in a separate transaction; if K is
           re-put (a RAM-only get missed an LRU-evicted key → re-executed → wrote fresh nodes) or peer-warmed
           in that window, the fresh row carries a NEWER ``last_accessed`` than the captured value, so the
           ``<= :captured`` predicate SPARES it (would otherwise CASCADE-wipe the just-written row + nodes →
           a nodes-less phantom = cross-session dedup MISS; SOFT-1722 F2, mirrors ``sweep``'s cutoff guard).
           When ``delete_keys`` is EMPTY nothing is deleted — an empty delete-set is a pure upsert. There is
           deliberately NO partition-wide ``NOT IN`` prune: a process-local cache snapshot is not
           authoritative for the whole partition, so it must never delete rows a peer cache still owns / just
           wrote, nor wipe rows from earlier sessions after a failed warm (SOFT-1722 root-cause-A cluster).
           The partition scoping on the DELETE stays as defense-in-depth (a key can only ever exist in its
           minting partition, but scope anyway).
        2. UPSERT — write each metadata entry (see ``put_tool_cache`` for the row shape), persisting
           the in-process recency via ``last_accessed``.

        Nodes are written separately via ``put_tool_nodes`` (they accrue incrementally as the tree is
        built / expanded, not at flush) and freed by the cascade above. Entries carry only metadata
        (``key``/``tool_name``/``params``/partition/``last_accessed``) now that ``root`` is gone (v9), so
        ``flush_reconcile`` is pure prune + recency and can't trip a tree FK.
        """
        to_delete = list(delete_keys)
        with self._session() as session:
            # Per-key recency-matched DELETE: prune K only if its on-disk recency is still <= the value
            # captured when K was evicted. A re-put/peer-warm in the snapshot→DELETE window stamps a newer
            # last_accessed, so its row (and freshly-written nodes) survive (SOFT-1722 F2). One statement
            # per key: delete_keys is the evicted delta of ONE process-local cache, bounded by the cache's
            # max_entries (small), so the per-key loop never approaches Postgres's bind-parameter limit; a
            # per-key predicate is required because each key carries its OWN captured cutoff (an IN(...) list
            # can't pair a distinct cutoff per key).
            #
            # GRANULARITY: last_accessed has whole-second resolution, so a re-put landing in the SAME second as
            # the captured cutoff still satisfies ``<= :cutoff`` and IS pruned (a transient, self-healing cache
            # MISS — never wrong data). ``<=`` is deliberate over ``<``: tightening it would leak a genuine
            # same-second eviction (whose on-disk recency == cutoff). The realistic multi-second race is closed.
            for key, captured_la in to_delete:
                session.execute(
                    text(
                        "DELETE FROM tool_result_cache "
                        "WHERE user_id = :uid AND project_id = :pid AND key = :key AND last_accessed <= :cutoff"
                    ),
                    {"uid": user_id, "pid": project_id, "key": key, "cutoff": captured_la},
                )
            # Empty delete-set → delete NOTHING (a pure upsert). Never a partition-wide clear.
            for e in entries:
                self._upsert_tool_cache_row(session, e)

    def sweep_expired_tool_cache(self, ttl_seconds: int, protect_keys: Iterable[str] = ()) -> int:
        """Delete every expired metadata row across ALL partitions, EXCEPT leased ones; return the count.

        The global TTL janitor (``last_accessed <= now - ttl_seconds``) — run on a timer, partition-
        agnostic, so a partition that is never warmed again still has its stale rows reclaimed. Each
        deleted call CASCADE-drops its nodes. The count is metadata rows (= calls) reclaimed.

        The predicate is ``<=`` so it is the exact complement of ``warm_tool_cache``'s LIVE gate
        (``last_accessed > now - ttl``): a row exactly ``ttl`` seconds old is dead to every reader, so the
        janitor must reclaim it rather than strand it. ``last_accessed`` is written at whole-second
        granularity (the Python-computed ``%Y-%m-%d %H:%M:%S`` cutoff format below matches that), so the
        boundary is routinely hit, not a measure-zero edge.

        ``protect_keys`` is the in-process LEASE set (see ``cache.resident_cache_keys``): keys still resident
        in a live :class:`~scigent.tool_cache.cache.ProjectToolCache`. A cache hit slides ``last_accessed`` in RAM
        ONLY (persisted at flush), so an actively-used entry's durable row can age past the TTL mid-session; the
        janitor must NOT reclaim it, or a later flush would restore the metadata row without its nodes (nodes
        are written at put time, not flush), leaving the tree unrecoverable (SOFT-1722 finding 05). Protected
        keys are skipped — they get fresh recency at the next flush/close.

        Implementation: rather than a ``NOT IN (:p0,...)`` bind list (Postgres caps bind parameters at 65535, so a
        large lease set would overflow the single statement), we SELECT the expired keys, subtract
        ``protect_keys`` in Python, then DELETE the survivors in bounded chunks — and never at risk of deleting a
        protected row via a silent fallback.
        """
        import datetime as _dt

        cutoff = (_dt.datetime.now(_dt.UTC).replace(tzinfo=None) - _dt.timedelta(seconds=int(ttl_seconds))).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        protect = set(protect_keys)
        with self._session() as session:
            # No lease to honor → the simple bulk DELETE (unchanged fast path).
            if not protect:
                result = session.execute(
                    text("DELETE FROM tool_result_cache WHERE last_accessed <= :cutoff"),
                    {"cutoff": cutoff},
                )
                return int(result.rowcount or 0)
            # Otherwise gather the expired candidates, drop the leased ones in Python, and delete the rest in
            # chunks well under Postgres's 65535 bind-parameter limit — all in ONE txn, though under READ
            # COMMITTED the SELECT and DELETEs are NOT one snapshot, so each DELETE re-checks the TTL (see below).
            expired = [
                r[0]
                for r in session.execute(
                    text("SELECT key FROM tool_result_cache WHERE last_accessed <= :cutoff"),
                    {"cutoff": cutoff},
                ).all()
            ]
            reclaimable = [k for k in expired if k not in protect]
            deleted = 0
            for start in range(0, len(reclaimable), 500):
                batch = reclaimable[start : start + 500]
                binds = {f"k{i}": k for i, k in enumerate(batch)}
                placeholders = ",".join(f":{n}" for n in binds)
                # Re-check the TTL in the DELETE itself. SELECT and DELETE are separate statements under
                # READ COMMITTED (no consistent snapshot), so a live session can commit a fresh
                # last_accessed=now (+ a new node tree) for one of these keys in the window between them —
                # after the resident_cache_keys() lease snapshot too, so it's neither leased nor expired.
                # Without this predicate the key-only DELETE would drop that just-refreshed row and
                # CASCADE-wipe its nodes (SOFT-1722 F2 data-loss). The cutoff guard spares any row bumped
                # to > cutoff after it was selected as expired; matches the empty-lease fast path.
                result = session.execute(
                    text(f"DELETE FROM tool_result_cache WHERE key IN ({placeholders}) AND last_accessed <= :cutoff"),
                    {**binds, "cutoff": cutoff},
                )
                deleted += int(result.rowcount or 0)
            return deleted

    def get_tool_cache_row(self, key: str, user_id: int, project_id: int) -> dict[str, Any] | None:
        """Fetch one metadata row by ``key``, scoped to ``(user_id, project_id)``; ``None`` if absent.

        The DB-fallback resolver behind the in-process cache (k3/k8). ``key`` is already partition-unique
        (its k3 hash input includes ``user_id``/``project_id`` — see schema.py), so partition scoping here
        is defense-in-depth: a key minted under a DIFFERENT partition returns ``None``, so even a key
        collision can never read another partition's cached result. Pure read (no TTL gate, no touch): the
        resolver decides what to do with the row; recency is persisted at flush.
        """
        with self._session() as session:
            row = (
                session.execute(
                    text("SELECT * FROM tool_result_cache WHERE key = :key AND user_id = :uid AND project_id = :pid"),
                    {"key": key, "uid": user_id, "pid": project_id},
                )
                .mappings()
                .first()
            )
        return dict(row) if row else None

    def get_tool_node(self, node_key: str) -> dict[str, Any] | None:
        """Fetch one stub-tree node by its ``key`` (the PK); ``None`` if absent. Returns
        ``{"value": <str>, "children": <list[str]>}`` — the node's content plus its immediate child
        keys (decoded from the ``children`` JSON column), so a caller learns what it can drill into next
        without parsing ``value``.

        The raw node read behind k8's one-arg ``expand_tool_result(key)`` seam. This is an UNSCOPED
        global-PK lookup — it does NOT enforce partition isolation on its own. A node key is content-
        addressed and capability-like (a caller only learns one by walking from a ``root`` it already owns),
        but that is ergonomics, not a security boundary: the k8 handler MUST scope the read to the session's
        ``(user_id, project_id)`` before returning content — join this node's ``cache_key`` to a partition-
        scoped ``get_tool_cache_row`` (or read via a scoped join) — so a leaked/foreign key can't cross
        partitions. The unforgeable boundary is the session-bound cache's partition, never a shown hash.
        """
        with self._session() as session:
            row = session.execute(
                text("SELECT value, children FROM tool_result_nodes WHERE key = :nk"),
                {"nk": node_key},
            ).first()
        if row is None:
            return None
        return {"value": row[0], "children": json.loads(row[1])}

    def get_tool_node_scoped(self, node_key: str, user_id: int, project_id: int) -> dict[str, Any] | None:
        """Fetch one stub-tree node by ``key``, but ONLY if its owning call is in ``(user_id, project_id)``;
        ``None`` otherwise. Returns ``{"value", "children", "cache_key", "effective_base_budget"}``.

        The partition-scoped node read behind the one-arg ``expand_tool_result(key)`` wire (k8). A node
        ``key`` is a global git-style PK (``get_tool_node`` reads it unscoped), so a one-arg tool seam — which
        can't hand us a separately-verified call key — must enforce the partition itself. The JOIN to
        ``tool_result_cache`` does that at the storage layer: a node whose owning call belongs to a DIFFERENT
        partition returns nothing, so foreign content NEVER materializes out of the DB (tighter than reading
        the node then checking scope). It also hands back ``cache_key`` — since the root reuses the cache key,
        that IS the owning call key, which the handler feeds to the (call-keyed) in-memory drill mechanism.
        Pure read (no TTL gate, no touch), mirroring :meth:`get_tool_cache_row`.
        """
        with self._session() as session:
            row = session.execute(
                text(
                    """
                    SELECT n.value, n.children, n.cache_key, c.effective_base_budget
                    FROM tool_result_nodes n
                    JOIN tool_result_cache c ON n.cache_key = c.key
                    WHERE n.key = :nk AND c.user_id = :uid AND c.project_id = :pid
                    """
                ),
                {"nk": node_key, "uid": user_id, "pid": project_id},
            ).first()
        if row is None:
            return None
        return {
            "value": row[0],
            "children": json.loads(row[1]),
            "cache_key": row[2],
            "effective_base_budget": row[3],
        }

    def get_top_window_nodes(
        self,
        cache_keys: Iterable[str],
        user_id: int,
        project_id: int,
        depth: int = 2,
    ) -> dict[str, list[dict[str, Any]]]:
        """Batched, partition-scoped read of the TOP WINDOW (root + ``depth`` levels) of each call's
        node tree. Returns ``{cache_key: [node dicts]}`` where each node dict is
        ``{"key": str, "value": str, "children": list[str], "depth": int}`` and depth 0 is the root.
        Nodes deeper than ``depth`` are NOT returned (we do not recall the deep-drilled tail during
        warm). Roots not owned by ``(user_id, project_id)`` are omitted. ``cache_keys`` with no nodes on
        disk are omitted (absent from the returned dict).

        The warm-time top-window read for k5. Rather than pulling each call's whole tree
        (``WHERE cache_key IN (...)`` would drag in the deep-drilled tail we deliberately don't recall),
        this does a LEVEL-BFS: level 0 reads the roots (``key IN cache_keys``, partition-scoped by joining
        each root to its ``tool_result_cache`` row), then reads level ``L+1`` by the ``children`` keys
        collected from level ``L`` — at most ``depth + 1`` batched ``key IN (...)`` queries total,
        never one-per-root. A root that is absent or foreign never seeds a window, and since all of a
        call's nodes share its ``cache_key`` (= root key), scoping the roots suffices; descendant reads
        are further constrained to the same scoped ``cache_keys`` so a foreign node key can't graft onto
        an owned window. Duplicate keys within a level are read once (a shared child isn't queried twice).
        """
        roots = list(dict.fromkeys(cache_keys))  # dedup, preserve order
        if not roots:
            return {}
        # NOTE: the per-level IN(...) here is NOT chunked at 500 (unlike sweep_expired_tool_cache). roots is
        # the warmed metadata set of ONE partition's cache, bounded by max_entries, and each deeper level is
        # bounded by that level's children fan-out — both stay well under Postgres's 65535 bind-parameter limit.

        # Level 0 — the roots, partition-scoped via the JOIN to tool_result_cache. Only roots owned by
        # (user_id, project_id) survive; those keys are the authoritative scope for every deeper level.
        with self._session() as session:
            binds = {f"k{i}": k for i, k in enumerate(roots)}
            placeholders = ",".join(f":{n}" for n in binds)
            rows = session.execute(
                text(
                    f"""
                    SELECT n.key, n.value, n.children, n.cache_key
                    FROM tool_result_nodes n
                    JOIN tool_result_cache c ON n.cache_key = c.key
                    WHERE n.key IN ({placeholders}) AND c.user_id = :uid AND c.project_id = :pid
                    """
                ),
                {**binds, "uid": user_id, "pid": project_id},
            ).all()

            result: dict[str, list[dict[str, Any]]] = {}
            # A node's owning call = its cache_key; a root reuses the call key, so cache_key == key here.
            # scoped_keys is the set of call keys we're allowed to serve (owned roots present on disk).
            scoped_keys = {r[3] for r in rows}
            frontier: list[tuple[str, str]] = []  # (node_key, owning_cache_key) to fetch next level
            for key, value, children, cache_key in rows:
                child_keys = json.loads(children)
                result.setdefault(cache_key, []).append(
                    {"key": key, "value": value, "children": child_keys, "depth": 0}
                )
                frontier.extend((ck, cache_key) for ck in child_keys)

            # Levels 1..depth — read by the children keys collected from the prior level, still scoped to
            # the owned cache_keys so a foreign key can't be grafted onto an owned window.
            for level in range(1, depth + 1):
                if not frontier:
                    break
                want = {nk: ck for nk, ck in frontier}  # dedup shared children (last owner wins; all share scope)
                node_binds = {f"n{i}": nk for i, nk in enumerate(want)}
                node_placeholders = ",".join(f":{n}" for n in node_binds)
                level_rows = session.execute(
                    text(
                        f"""
                        SELECT n.key, n.value, n.children, n.cache_key
                        FROM tool_result_nodes n
                        WHERE n.key IN ({node_placeholders})
                        """
                    ),
                    node_binds,
                ).all()
                frontier = []
                for key, value, children, cache_key in level_rows:
                    if cache_key not in scoped_keys:
                        continue  # foreign node — never graft onto an owned window
                    child_keys = json.loads(children)
                    result.setdefault(cache_key, []).append(
                        {"key": key, "value": value, "children": child_keys, "depth": level}
                    )
                    frontier.extend((ck, cache_key) for ck in child_keys)

        return result

    # ---------- driver-local authored scripts ----------

    def reserve_local_script_run(
        self,
        *,
        run_id: str,
        session_id: str,
        source_display_path: str,
        effective_timeout_s: int,
        effective_max_rss_mb: int,
        memory_backend: str,
        run_dir: str,
        output_dir: str,
        stdout_path: str,
        stderr_path: str,
        staged_source_path: str,
    ) -> None:
        with self._session() as session:
            session.execute(
                text(
                    """
                    INSERT INTO local_script_runs(
                        run_id, session_id, source_display_path,
                        effective_timeout_s, effective_max_rss_mb, memory_backend,
                        run_dir, output_dir, stdout_path, stderr_path, staged_source_path, sort_ns
                    ) VALUES (
                        :run_id, :session_id, :source_display_path,
                        :effective_timeout_s, :effective_max_rss_mb, :memory_backend,
                        :run_dir, :output_dir, :stdout_path, :stderr_path, :staged_source_path, :sort_ns
                    )
                    """
                ),
                {
                    "run_id": run_id,
                    "session_id": session_id,
                    "source_display_path": source_display_path,
                    "effective_timeout_s": effective_timeout_s,
                    "effective_max_rss_mb": effective_max_rss_mb,
                    "memory_backend": memory_backend,
                    "run_dir": run_dir,
                    "output_dir": output_dir,
                    "stdout_path": stdout_path,
                    "stderr_path": stderr_path,
                    "staged_source_path": staged_source_path,
                    "sort_ns": time.time_ns(),
                },
            )

    def attach_local_script_identity(
        self,
        run_id: str,
        *,
        pid: int,
        pgid: int,
        boot_id: str,
        leader_start_ticks: int,
        cgroup_path: str | None,
    ) -> bool:
        with self._session() as session:
            result = session.execute(
                text(
                    "UPDATE local_script_runs SET pid=:pid, pgid=:pgid, boot_id=:boot_id, "
                    "leader_start_ticks=:leader_start_ticks, cgroup_path=:cgroup_path, status='running', "
                    "started_at=CAST(CURRENT_TIMESTAMP AS VARCHAR) "
                    "WHERE run_id=:run_id AND status='launching' AND pid IS NULL "
                    "AND stop_requested_at IS NULL"
                ),
                {
                    "run_id": run_id,
                    "pid": pid,
                    "pgid": pgid,
                    "boot_id": boot_id,
                    "leader_start_ticks": leader_start_ticks,
                    "cgroup_path": cgroup_path,
                },
            )
            return result.rowcount == 1

    def request_local_script_stop(self, run_id: str) -> bool:
        with self._session() as session:
            result = session.execute(
                text(
                    "UPDATE local_script_runs SET "
                    "status=CASE WHEN status='launching' THEN status ELSE 'stop_requested' END, "
                    "stop_requested_at=COALESCE(stop_requested_at, CAST(CURRENT_TIMESTAMP AS VARCHAR)) "
                    "WHERE run_id=:run_id AND status IN ('launching', 'running', 'stop_requested')"
                ),
                {"run_id": run_id},
            )
            return result.rowcount == 1

    def finish_local_script_run(
        self,
        run_id: str,
        *,
        status: str,
        exit_code: int | None,
        terminating_signal: int | None,
        error: str | None,
        stdout_tail: str,
        stderr_tail: str,
        artifact_manifest: str,
    ) -> bool:
        if status not in LOCAL_SCRIPT_TERMINAL_STATUSES:
            raise ValueError(f"invalid terminal local-script status: {status!r}")
        with self._session() as session:
            result = session.execute(
                text(
                    "UPDATE local_script_runs SET status=:status, exit_code=:exit_code, "
                    "terminating_signal=:terminating_signal, error=:error, stdout_tail=:stdout_tail, "
                    "stderr_tail=:stderr_tail, artifact_manifest=:artifact_manifest, "
                    "terminated_at=CAST(CURRENT_TIMESTAMP AS VARCHAR) "
                    "WHERE run_id=:run_id AND status IN ('launching', 'running', 'stop_requested')"
                ),
                {
                    "run_id": run_id,
                    "status": status,
                    "exit_code": exit_code,
                    "terminating_signal": terminating_signal,
                    "error": error[:500] if error else None,
                    "stdout_tail": stdout_tail,
                    "stderr_tail": stderr_tail,
                    "artifact_manifest": artifact_manifest,
                },
            )
            return result.rowcount == 1

    def get_local_script_run(self, run_id: str) -> dict[str, Any] | None:
        with self._session() as session:
            row = (
                session.execute(text("SELECT * FROM local_script_runs WHERE run_id=:run_id"), {"run_id": run_id})
                .mappings()
                .first()
            )
        return dict(row) if row else None

    def list_nonterminal_local_script_runs(self) -> list[dict[str, Any]]:
        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        "SELECT * FROM local_script_runs WHERE status IN "
                        "('launching', 'running', 'stop_requested') ORDER BY submitted_at, run_id"
                    )
                )
                .mappings()
                .all()
            )
        return [dict(row) for row in rows]

    def list_terminal_undelivered_local_script_runs(
        self, *, session_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        owner_clause = " AND session_id=:session_id" if session_id is not None else ""
        params: dict[str, Any] = {"limit": limit}
        if session_id is not None:
            params["session_id"] = session_id
        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        "SELECT * FROM local_script_runs WHERE status NOT IN "
                        "('launching', 'running', 'stop_requested') AND history_injected_at IS NULL "
                        + owner_clause
                        + " ORDER BY terminated_at, run_id LIMIT :limit"
                    ),
                    params,
                )
                .mappings()
                .all()
            )
        return [dict(row) for row in rows]

    def undelivered_local_script_run_ids(self, run_ids: Sequence[str]) -> set[str]:
        if not run_ids:
            return set()
        with self._session() as session:
            rows = session.execute(
                text(
                    "SELECT run_id FROM local_script_runs WHERE run_id IN :run_ids AND history_injected_at IS NULL"
                ).bindparams(bindparam("run_ids", expanding=True)),
                {"run_ids": list(run_ids)},
            ).all()
        return {row[0] for row in rows}

    def claim_local_script_delivery(self, run_id: str) -> bool:
        """Consume one terminal local result after narration or a stopped-delegate hand-off.

        The stopped refusal is the only non-narration caller, and it claims only when the outcome
        has somewhere to go: it first completes the delegate CAS and parent event, then claims here
        so restart reconciliation cannot buy a forbidden wake. It does NOT claim when
        ``ScigentGateway._maybe_deliver_pending_delegate`` withholds the license — a child that is
        neither parked nor genuinely terminal (``interrupted``, i.e. resumable, is the case that
        matters) keeps this row NULL and therefore keeps it in
        :meth:`list_terminal_undelivered_local_script_runs`, so a resumed child can still learn its
        durable run outcome (SOFT-3576 merge gate 2).
        """
        with self._session() as session:
            result = session.execute(
                text(
                    "UPDATE local_script_runs SET history_injected_at=CAST(CURRENT_TIMESTAMP AS VARCHAR) "
                    "WHERE run_id=:run_id AND history_injected_at IS NULL "
                    "AND status NOT IN ('launching', 'running', 'stop_requested')"
                ),
                {"run_id": run_id},
            )
            return result.rowcount == 1

    def has_inflight_local_script_run(self, session_id: str) -> bool:
        with self._session() as session:
            row = session.execute(
                text(
                    "SELECT 1 FROM local_script_runs WHERE session_id=:sid AND status IN "
                    "('launching', 'running', 'stop_requested') LIMIT 1"
                ),
                {"sid": session_id},
            ).first()
        return row is not None

    def has_inflight_background_run(self, session_id: str) -> bool:
        """Whether the async compute venue (local scripts) still has executing work for a session."""
        return self.has_inflight_local_script_run(session_id)

    def has_outstanding_background_delivery(self, session_id: str) -> bool:
        """Whether a local script run is executing or still owes its terminal fold to this session."""
        with self._session() as session:
            local = session.execute(
                text(
                    "SELECT 1 FROM local_script_runs WHERE session_id=:sid AND "
                    "(status IN ('launching', 'running', 'stop_requested') OR history_injected_at IS NULL) LIMIT 1"
                ),
                {"sid": session_id},
            ).first()
        return local is not None

    def latest_terminal_local_script_run(self, session_id: str) -> dict[str, Any] | None:
        with self._session() as session:
            row = (
                session.execute(
                    text(
                        "SELECT * FROM local_script_runs WHERE session_id=:sid AND status NOT IN "
                        "('launching', 'running', 'stop_requested') ORDER BY sort_ns DESC LIMIT 1"
                    ),
                    {"sid": session_id},
                )
                .mappings()
                .first()
            )
        return dict(row) if row else None

    def list_local_script_runs(self, *, session_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        "SELECT * FROM local_script_runs WHERE session_id=:session_id "
                        "ORDER BY submitted_at DESC, sort_ns DESC LIMIT :limit"
                    ),
                    {"session_id": session_id, "limit": limit},
                )
                .mappings()
                .all()
            )
        return [dict(row) for row in rows]

    # SOFT-2519: sentinel written into ``tool_audit.result_summary`` to mark a rabbit-hole
    # budget intervention (the "step back and rethink" nudge). Its ``created_at`` is a reset
    # boundary. Distinct from the ``reviewer:*`` verdict summaries so it is never miscounted as a
    # denial. Marker rows are written with ``success=True`` (B1): a control signal is NOT a tool
    # failure.
    _BUDGET_INTERVENTION_SUMMARY = "budget:intervention"

    # SOFT-3506: lineage-scoping CTE reused by count_reviewer_denials / count_budget_interventions /
    # last_intervention_ts / list_reviewer_denial_reasons. ``tool_audit`` has NO ``origin_session_id``
    # column, and a per-session filter never bridges one delegate child to a DIFFERENT,
    # freshly-spawned sibling — each wave's child would only match its own rows. B1's 4 waves each
    # ran under a brand-new ``session_id`` with no relation between them except a shared parent.
    #
    # The real cross-wave invariant lives in ``scigent/delegation/spawn.py``: every child dispatched for
    # one task, across every wave/replan, is created with ``root_session_id == parent_session_id``
    # — i.e. a delegate child of the host session that is currently driving that task — always
    # ``spawn_kind='delegate'``. The SOFT-3506 incident forensics (RESULT_c2b1.md) confirmed a FLAT
    # tree (host + 6 children, no grandchildren) for that specific incident, but nothing in the
    # delegation code PREVENTS a delegate child from itself delegating a nested child for the same
    # underlying step — so "the lineage of session_id" is defined generally: walk UP the
    # ``parent_session_id`` chain while every edge is ``spawn_kind='delegate'`` to find the topmost
    # HOST (the first non-delegate row, or the top of the chain), then walk back DOWN through every
    # ``spawn_kind='delegate'`` descendant of that host, at ANY depth — mirroring the existing
    # ``delegate_tree_ids``/``_delegate_tree_ids`` recursive-descent pattern (this file, above), just
    # filtered to ``'delegate'`` only (a ``/fork`` or ``/detach`` child of any node in the chain is a
    # genuinely independent session that merely shares a parent edge, and is never pulled in). A
    # session with no parent (the host itself, calling the tool directly) still finds its own delegate
    # descendants. A truly standalone session (no parent, no delegate descendants) is unaffected:
    # lineage = itself only, identical to the pre-SOFT-3506 behavior.
    #
    # The trailing ``UNION SELECT :session_id`` is a defensive floor, not redundant dead weight:
    # ``tool_audit.session_id`` carries no FK to ``sessions`` (``models.py``'s ``ToolAudit`` — by
    # design, an audit row must survive even a session-row write race/failure), so a ``session_id``
    # with no matching ``sessions`` row would otherwise make ``up_chain``'s base case return zero
    # rows and the whole lineage empty — silently undercounting the caller's OWN rows, which is
    # exactly the failure class this fix exists to close. UNION dedupes it away whenever the row
    # exists (the recursive walk always re-derives ``session_id`` on its own in that case).
    _LINEAGE_CTE = (
        "WITH RECURSIVE up_chain(id, parent_session_id, spawn_kind, depth) AS ("
        "  SELECT id, parent_session_id, spawn_kind, 0 FROM sessions WHERE id = :session_id"
        "  UNION ALL"
        "  SELECT s.id, s.parent_session_id, s.spawn_kind, u.depth + 1"
        "  FROM sessions s JOIN up_chain u ON s.id = u.parent_session_id"
        "  WHERE u.spawn_kind = 'delegate' AND u.depth < 32"
        "), lineage_root AS ("
        "  SELECT COALESCE((SELECT id FROM up_chain ORDER BY depth DESC LIMIT 1), :session_id) AS root"
        # Postgres allows exactly ONE recursive self-reference, as the SECOND branch of the
        # CTE's top-level UNION — the two non-recursive base rows (root, :session_id) must be
        # pre-combined into a single parenthesized non-recursive term first, or Postgres rejects
        # the self-reference as appearing inside a "non-recursive term".
        "), lineage(id) AS ("
        "  (SELECT root AS id FROM lineage_root UNION SELECT :session_id AS id)"
        "  UNION SELECT s.id FROM sessions s JOIN lineage l ON s.parent_session_id = l.id"
        "   WHERE s.spawn_kind = 'delegate'"
        ") "
    )

    def count_reviewer_denials(
        self,
        session_id: str,
        *,
        tool_name: str,
        artifact_key: str | None = None,
        exclude_turn_id: int | None = None,
        since_ts: str | None = None,
    ) -> int:
        """SOFT-2519: reviewer PLAN-denials for ``tool_name`` in this session — one of the two
        signals feeding the folded rabbit-hole budget (the other is infra job failures).

        A reviewer red/yellow verdict is audited as a ``tool_audit`` row with
        ``result_summary IN ('reviewer:red','reviewer:yellow')`` (a fail-open/unavailable or a
        green verdict is not a denial and is excluded).

        ``exclude_turn_id`` drops denials recorded on that turn — the gate passes the CURRENT
        turn so the durable count covers PRIOR turns only; the current turn's denials are held in
        the gate's in-memory counter, and counting them here too would double-count.

        ``since_ts`` counts only denials with ``created_at`` after that boundary — the gate passes
        the later of the last intervention marker and the last SUCCESSFUL run, so BOTH a nudge and
        a success RESET this half of the counter.

        SOFT-3506: scoped to ``session_id``'s whole LINEAGE — itself, its parent/root, and every
        other child of that same root (see :data:`_LINEAGE_CTE`) — not just ``session_id`` alone.
        A fresh replan child now sees the denials its superseded siblings already accrued for the
        same artifact instead of starting the count over at zero. ``artifact_key`` matches the
        exact ``notebook_path``/``python_file`` JSON field (not a ``LIKE`` substring), so ``/a.py``
        never collides with ``/lib/a.python`` and ``_`` is not a wildcard. Params are intentionally
        NOT part of the key.
        """
        clauses = ""
        binds: dict[str, Any] = {"session_id": session_id, "tool_name": tool_name}
        if artifact_key:
            # SOFT-2519 keys on the script artifact (notebook_path/python_file); SOFT-2707 (WU-E)
            # adds the persona_completion axis keyed on child_session_id. Match whichever JSON field
            # carries the artifact — still an exact ``->>`` compare (no LIKE, no wildcard collision).
            clauses += (
                " AND (CAST(args AS JSONB)->>'notebook_path' = :artifact"
                " OR CAST(args AS JSONB)->>'python_file' = :artifact"
                " OR CAST(args AS JSONB)->>'child_session_id' = :artifact)"
            )
            binds["artifact"] = artifact_key
        if exclude_turn_id is not None:
            clauses += " AND (turn_id IS NULL OR turn_id <> :exclude_turn_id)"
            binds["exclude_turn_id"] = exclude_turn_id
        if since_ts is not None:
            clauses += " AND created_at > :since_ts"
            binds["since_ts"] = since_ts
        with self._session() as session:
            row = session.execute(
                text(
                    f"{self._LINEAGE_CTE}"
                    "SELECT COUNT(*) FROM tool_audit"
                    " WHERE session_id IN (SELECT id FROM lineage)"
                    " AND tool_name = :tool_name"
                    # SOFT-2470: the gate COMPOSES the tag (``soul:green+reviewer:red``), so match the
                    # ``reviewer:<verdict>`` SUFFIX rather than an exact bare value.
                    " AND (result_summary LIKE '%reviewer:red' OR result_summary LIKE '%reviewer:yellow')"
                    f"{clauses}"
                ),
                binds,
            ).scalar()
        return int(row or 0)

    def list_reviewer_denial_reasons(
        self,
        session_id: str,
        *,
        tool_name: str,
        artifact_key: str | None = None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """SOFT-3506: the most recent reviewer red/yellow denial ROWS (not just a count) across
        ``session_id``'s whole lineage — feeds the M-tier lineage escalation's human-facing
        diagnosis ("what the reviewer kept flagging, what was tried"). Each row carries
        ``session_id`` (which child hit it), ``created_at``, ``result_summary``, ``error`` (the
        reviewer's own rationale/issue text — see ``gates.py``'s
        ``"; ".join(i.text for i in review.issues) or review.rationale``), and ``args`` (raw JSON,
        so a caller can recover the artifact path). Newest first."""
        clauses = ""
        binds: dict[str, Any] = {"session_id": session_id, "tool_name": tool_name, "limit": limit}
        if artifact_key:
            clauses += (
                " AND (CAST(args AS JSONB)->>'notebook_path' = :artifact"
                " OR CAST(args AS JSONB)->>'python_file' = :artifact"
                " OR CAST(args AS JSONB)->>'child_session_id' = :artifact)"
            )
            binds["artifact"] = artifact_key
        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        f"{self._LINEAGE_CTE}"
                        "SELECT session_id, created_at, result_summary, error, args FROM tool_audit"
                        " WHERE session_id IN (SELECT id FROM lineage)"
                        " AND tool_name = :tool_name"
                        " AND (result_summary LIKE '%reviewer:red' OR result_summary LIKE '%reviewer:yellow')"
                        f"{clauses}"
                        " ORDER BY created_at DESC LIMIT :limit"
                    ),
                    binds,
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    def record_budget_intervention(
        self, session_id: str, *, tool_name: str, artifact_key: str | None, user_id_int: int = 1
    ) -> None:
        """SOFT-2519: mark a rabbit-hole intervention (the "step back" nudge). Stored as a
        ``tool_audit`` marker row whose ``created_at`` becomes a reset boundary. Written with
        ``success=True`` (B1): the nudge is a control signal, NOT a tool failure.
        ``artifact_key`` is recorded in ``args`` so interventions/boundary are per-artifact."""
        self.log_tool_call(
            session_id=session_id,
            turn_id=None,
            user_id_int=user_id_int,
            tool_name=tool_name,
            args={"notebook_path": artifact_key} if artifact_key else {},
            result_summary=self._BUDGET_INTERVENTION_SUMMARY,
            success=True,
            latency_ms=None,
            error=None,
        )

    def count_budget_interventions(
        self, session_id: str, *, tool_name: str, artifact_key: str | None, since_ts: str | None = None
    ) -> int:
        """SOFT-2519: how many times we've nudged this artifact — the K-tier counter. At ``>= K``
        the gate hard-blocks instead of nudging again.

        ``since_ts`` (D1) bounds this to interventions AFTER the last SUCCESSFUL run, so a success
        clears the K-tier too — the artifact is never permanently blocked once the model has
        recovered. Without ``since_ts`` it is a lineage-lifetime count.

        SOFT-3506: scoped to ``session_id``'s whole LINEAGE (see :data:`_LINEAGE_CTE`), not just
        ``session_id`` alone — an intervention marker written under a superseded wave's child still
        counts against a later replan child working the same artifact."""
        clauses = ""
        binds: dict[str, Any] = {
            "session_id": session_id,
            "tool_name": tool_name,
            "summary": self._BUDGET_INTERVENTION_SUMMARY,
        }
        if artifact_key:
            clauses += " AND CAST(args AS JSONB)->>'notebook_path' = :artifact"
            binds["artifact"] = artifact_key
        if since_ts is not None:
            clauses += " AND created_at > :since_ts"
            binds["since_ts"] = since_ts
        with self._session() as session:
            row = session.execute(
                text(
                    f"{self._LINEAGE_CTE}"
                    "SELECT COUNT(*) FROM tool_audit"
                    " WHERE session_id IN (SELECT id FROM lineage) AND tool_name = :tool_name"
                    " AND result_summary = :summary"
                    f"{clauses}"
                ),
                binds,
            ).scalar()
        return int(row or 0)

    def last_intervention_ts(self, session_id: str, *, tool_name: str, artifact_key: str | None) -> str | None:
        """SOFT-2519: ``created_at`` of the latest intervention marker for this artifact, or None.
        Bounds denial/failure counting (``since_ts``) so a nudge resets the N-tier.

        SOFT-3506: scoped to ``session_id``'s whole LINEAGE (see :data:`_LINEAGE_CTE`) — a marker
        written under a superseded wave's child still bounds a later replan child's count."""
        clauses = ""
        binds: dict[str, Any] = {
            "session_id": session_id,
            "tool_name": tool_name,
            "summary": self._BUDGET_INTERVENTION_SUMMARY,
        }
        if artifact_key:
            clauses += " AND CAST(args AS JSONB)->>'notebook_path' = :artifact"
            binds["artifact"] = artifact_key
        with self._session() as session:
            row = session.execute(
                text(
                    f"{self._LINEAGE_CTE}"
                    "SELECT MAX(created_at) FROM tool_audit"
                    " WHERE session_id IN (SELECT id FROM lineage) AND tool_name = :tool_name"
                    " AND result_summary = :summary"
                    f"{clauses}"
                ),
                binds,
            ).scalar()
        return row

    # ---------- child-finished outbox (SOFT-2536) ----------

    def record_child_finished_event(
        self,
        *,
        parent_session_id: str,
        child_session_id: str | None,
        background_task_id: str,
        event_json: str,
        event_id: str | None = None,
    ) -> str:
        """Persist ONE finished-background-delegation event; returns the row id.

        Called BEFORE the gateway's in-memory enqueue, which is what makes the RAM queue a
        latency optimisation over a durable record instead of the record itself: a gateway
        death between ``CHILD_FINISHED.publish`` and the parent's drain now costs a re-read,
        not the event (SOFT-2536). ``drained_at`` starts NULL, so the row is immediately
        eligible for :meth:`list_undrained_child_events` — the child rail's analogue of
        ``history_injected_at IS NULL`` on ``local_script_runs``.

        ``event_json`` is the caller's already-serialised ``ChildFinishedEvent`` (the state
        layer deliberately does not import the delegation package).

        ``event_id`` is a TEST-DETERMINISM seam, nothing more: no production caller passes it
        (the gateway always takes the generated id off the return value), and the ordering /
        prune tests in ``tests/test_state.py`` need predictable ids. The default is a fresh
        uuid4 hex. There is no ``ON CONFLICT`` — supplying an id that already exists raises the
        PK violation straight into the caller.
        """

        row_id = event_id or uuid.uuid4().hex
        with self._session() as session:
            session.execute(
                text(
                    "INSERT INTO child_finished_events"
                    "(id, parent_session_id, child_session_id, background_task_id, event_json) "
                    "VALUES (:id, :parent, :child, :task, :payload)"
                ),
                {
                    "id": row_id,
                    "parent": parent_session_id,
                    "child": child_session_id,
                    "task": background_task_id,
                    "payload": event_json,
                },
            )
        return row_id

    def list_undrained_child_events(self, parent_session_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        """Events still owed to ``parent_session_id`` — the lazy-rehydrate read.

        The canonical "still owed" gate is ``drained_at IS NULL``: the drainer is the only
        writer of that column and it stamps only AFTER the fold was delivered
        (:meth:`stamp_child_drained`), so a row stays child-rail work until then. Exactly the
        ``history_injected_at IS NULL`` contract on the job rail, one predicate constant
        (``_CHILD_UNDRAINED_WHERE``) shared with :meth:`undrained_child_event_ids` so the
        eligibility read and this work query cannot drift apart.

        Ordered ``published_at, id`` — the id tie-break matters because ``published_at`` is a
        server-default timestamp and a burst of children finishing together ties routinely;
        without it the fold order is nondeterministic across reads. ``limit`` bounds per-drain
        work; a caller that must see every owed row pages by calling again after stamping.
        """

        with self._session() as session:
            rows = (
                session.execute(
                    text(
                        "SELECT * FROM child_finished_events "  # noqa: S608 — WHERE is a module literal
                        f"WHERE parent_session_id = :parent AND {_CHILD_UNDRAINED_WHERE} "
                        "ORDER BY published_at ASC, id ASC LIMIT :limit"
                    ),
                    {"parent": parent_session_id, "limit": limit},
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    def undrained_child_event_ids(self, event_ids: Sequence[str]) -> set[str]:
        """Plain read: which of ``event_ids`` still have ``drained_at IS NULL``.

        The drain's COMPOSE-time eligibility filter. Deliberately NOT the CAS — the claim
        (:meth:`stamp_child_drained`) fires only after the fold is reported delivered; this
        read gives restart/stale-redelivery dedup at compose time without consuming anything.
        An absent row reads as ineligible (it cannot be owed if it does not exist).
        """

        if not event_ids:
            return set()
        with self._session() as session:
            rows = session.execute(
                text(
                    "SELECT id FROM child_finished_events "  # noqa: S608 — WHERE is a module literal
                    f"WHERE id IN :ids AND {_CHILD_UNDRAINED_WHERE}"
                ).bindparams(bindparam("ids", expanding=True)),
                {"ids": list(event_ids)},
            ).all()
        return {r[0] for r in rows}

    def stamp_child_drained(self, event_id: str) -> bool:
        """CAS: stamp ``drained_at`` iff still NULL. Returns True iff this caller won.

        Only the gateway's child drainer calls this. A successful stamp means the child's
        result was DELIVERED into the parent (folded into a persisted turn, or narrated by a
        non-persisting early return) — the stamp fires after delivery, so a row is never
        marked drained without having been drained. An unknown id returns False.

        The accepted duplicate direction is the job rail's (SOFT-2609), unchanged: a crash
        between delivery and stamp re-delivers after restart, and two drainers on one DB can
        both pass the compose-time :meth:`undrained_child_event_ids` read before either
        stamps. Duplicate narration beats loss — and loss is precisely what this table
        removed from the child rail, which before SOFT-2536 had no row at all.
        """

        with self._session() as session:
            result = session.execute(
                text(
                    "UPDATE child_finished_events SET drained_at = CURRENT_TIMESTAMP "
                    "WHERE id = :id AND drained_at IS NULL"
                ),
                {"id": event_id},
            )
            return result.rowcount == 1

    def prune_drained_child_events(self, older_than_seconds: float = 86_400.0) -> int:
        """Delete already-drained rows older than the cutoff; returns the number removed.

        Retention for the gateway's periodic sweep. Bounded to ``drained_at IS NOT NULL`` —
        an undrained row is live work and is never pruned no matter how old, because deleting
        it is exactly the loss this table exists to prevent. The cutoff is measured against
        ``drained_at`` (delivery time), not ``published_at``: a long-parked event that drains
        today must not vanish the moment it is folded.

        The cutoff is computed and compared ENTIRELY SERVER-SIDE
        (``drained_at::timestamptz < now() - make_interval(secs => :secs)``), following
        :meth:`gc_retracted_user_prefs` — the other retention delete over a VARCHAR timestamp
        column in this file. That is deliberate: ``drained_at`` is a ``Mapped[str]`` VARCHAR
        holding whatever the server's ``CURRENT_TIMESTAMP`` rendered, so a Python-side cutoff
        string compared lexicographically would depend on two server settings this process does
        not control — ``TimeZone`` (PG renders LOCAL wall clock, so a non-UTC server prunes hours
        early or late against a UTC Python cutoff) and ``DateStyle`` (a non-ISO style renders
        ``'04.08.2026 …'``, which sorts BELOW every ISO cutoff, so a single sweep would delete
        every drained row regardless of age). Casting instead of string-comparing removes both:
        the arithmetic uses the same clock that wrote the column, and the value is PARSED rather
        than ordered as text.

        Remaining assumption, stated rather than asserted: ``drained_at`` must still be
        ``timestamptz``-PARSEABLE. Values written under one ``DateStyle`` and read under an
        incompatible one (e.g. a dump restored across a ``DMY``/``MDY`` change) can mis-parse or
        raise — but that fails LOUDLY on the whole statement instead of silently deleting the
        table's drained half, and it is why the write side uses only ``CURRENT_TIMESTAMP``.

        KNOWN, ACCEPTED RETENTION GAP: because of the ``drained_at IS NOT NULL`` bound, undrained
        rows for a parent that is never turned again live FOREVER. Per-row SIZE is bounded (the
        writer stores a truncated ``result_text``, not the child's whole output), but the row
        COUNT is not. There is deliberately no FK to ``sessions``, and today that costs nothing:
        there is no ``DELETE FROM sessions`` anywhere in this module, so no session row is ever
        removed and no orphan can be created. The exposure is purely future — add a session purge
        and orphaned undrained rows accumulate invisibly with no reaper. The design weighed only
        ``ON DELETE CASCADE`` vs. no FK at all; the option NOT taken is ``ON DELETE SET NULL`` /
        ``RESTRICT``, either of which would keep referential integrity without destroying
        undelivered work — record for whoever adds that purge. What must never be done is an
        age-based purge of UNDRAINED rows: that reintroduces exactly the silent loss SOFT-2536
        removed.
        """
        with self._session() as session:
            result = session.execute(
                text(
                    "DELETE FROM child_finished_events WHERE drained_at IS NOT NULL "
                    "AND drained_at::timestamptz < now() - make_interval(secs => :secs)"
                ),
                {"secs": float(older_than_seconds)},
            )
            return int(result.rowcount or 0)

    # ---------- campaigns ----------

    def create_campaign(
        self,
        *,
        campaign_id: str,
        user_id_int: int = 1,
        project_id_int: int = 1,
        hypothesis: str,
        max_iterations: int,
        config: Mapping[str, Any] | None = None,
    ) -> None:
        with self._session() as session:
            session.execute(
                text(
                    """
                INSERT INTO campaigns(id, user_id, project_id, hypothesis, max_iterations, status, config)
                VALUES (:campaign_id, :user_id, :project_id, :hypothesis, :max_iterations, 'running', :config)
                """
                ),
                {
                    "campaign_id": campaign_id,
                    "user_id": user_id_int,
                    "project_id": project_id_int,
                    "hypothesis": hypothesis,
                    "max_iterations": max_iterations,
                    "config": json.dumps(dict(config)) if config else None,
                },
            )

    def record_iteration(
        self,
        *,
        campaign_id: str,
        iteration: int,
        brief: str,
        child_session_id: str | None,
        status: str,
        cost_usd: float | None,
        summary: str | None,
    ) -> None:
        with self._session() as session:
            session.execute(
                text(
                    """
                INSERT INTO campaign_iterations(
                    campaign_id, iteration, brief, child_session_id, status, cost_usd, summary, completed_at
                )
                VALUES (:campaign_id, :iteration, :brief, :child_session_id, :status, :cost_usd, :summary,
                        CASE WHEN :status_check IN ('completed', 'failed', 'cancelled') THEN CAST(CURRENT_TIMESTAMP AS VARCHAR) ELSE NULL END)
                """
                ),
                {
                    "campaign_id": campaign_id,
                    "iteration": iteration,
                    "brief": brief,
                    "child_session_id": child_session_id,
                    "status": status,
                    # Second bind of the same value under a different name so
                    # Postgres doesn't hit AmbiguousParameter trying to unify
                    # the two occurrences of ``:status`` (VALUES + CASE WHEN).
                    "status_check": status,
                    "cost_usd": cost_usd,
                    "summary": summary,
                },
            )

    def finalize_campaign(self, *, campaign_id: str, status: str, summary: str | None) -> None:
        with self._session() as session:
            session.execute(
                text(
                    """
                UPDATE campaigns
                SET status = :status, completed_at = CURRENT_TIMESTAMP, result_summary = :summary
                WHERE id = :campaign_id
                """
                ),
                {"status": status, "summary": summary, "campaign_id": campaign_id},
            )

    def get_campaign(self, campaign_id: str) -> dict[str, Any] | None:
        with self._session() as session:
            row = (
                session.execute(
                    text("SELECT * FROM campaigns WHERE id = :campaign_id"),
                    {"campaign_id": campaign_id},
                )
                .mappings()
                .first()
            )
        return dict(row) if row else None

    def list_campaign_iterations(self, campaign_id: str) -> list[dict[str, Any]]:
        with self._session() as session:
            rows = (
                session.execute(
                    text("SELECT * FROM campaign_iterations WHERE campaign_id = :campaign_id ORDER BY iteration ASC"),
                    {"campaign_id": campaign_id},
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    def list_campaigns(self, *, user_id_int: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._session() as session:
            if user_id_int:
                rows = (
                    session.execute(
                        text("SELECT * FROM campaigns WHERE user_id = :user_id ORDER BY started_at DESC LIMIT :limit"),
                        {"user_id": user_id_int, "limit": limit},
                    )
                    .mappings()
                    .all()
                )
            else:
                rows = (
                    session.execute(
                        text("SELECT * FROM campaigns ORDER BY started_at DESC LIMIT :limit"),
                        {"limit": limit},
                    )
                    .mappings()
                    .all()
                )
        return [dict(r) for r in rows]

    # ---------- share export freeze (SOFT-3072) ----------
    #
    # The share EXPORT (``scigent/share/export.py``) freezes a session's delegate tree into a
    # ``SnapshotPin`` — the ids of the session and its delegate subtree, plus a ``message_watermark``
    # over an append-only transcript — and reads each member's transcript through that pin. Nothing
    # here writes a row (there are no hosted share links any more). Two rules shape these methods:
    #
    #   1. **Every pinned read takes the ``SnapshotPin`` and filters on BOTH membership and
    #      ``message_id <= watermark``.** The scoping is written twice on purpose — once by resolving
    #      a LABEL to a member id, once as an explicit ``IN (member ids)`` predicate — because the
    #      first is the design and the second is what still holds if someone later hands one of these
    #      helpers a raw id.
    #   2. A real session id is only ever produced by :meth:`SnapshotPin.resolve`. Labels are the
    #      address space these methods speak. An unknown label returns EMPTY rather than raising.

    #: The delegate subtree of one session, ownership-scoped, root first then creation order.
    #:
    #: **This duplicates ``delegate_tree_ids`` on ``main`` and MUST be reconciled at the next
    #: rebase** (it landed there after this branch's base and could not be rebased in — ~59
    #: uncommitted files under a no-commits rule). The membership rules are deliberately
    #: identical, so reconciling means deleting one of the two, not merging behaviour:
    #:
    #: * **Delegate edges only** (``spawn_kind = 'delegate'``). ``/fork`` and ``/detach`` record a
    #:   parent edge for sessions that are otherwise INDEPENDENT — pulling a user's fork into a
    #:   share because it was forked from the shared session would publish a session they never
    #:   shared.
    #: * ``UNION`` (not ``UNION ALL``) is the cycle guard: a corrupt parent chain stops adding
    #:   rows and the recursion terminates. No depth cap — the CTE walks the REAL tree in the DB,
    #:   including sessions that are not resident, so it cannot silently truncate the way a
    #:   bounded in-memory walk could.
    #: * Ownership-scoped on BOTH the anchor and the recursive term, so a tree cannot grow through
    #:   a row belonging to someone else.
    #:
    #: The extra columns (over ``main``'s id-only projection) are the raw material the labeller
    #: needs; the ORDER BY is what makes labels deterministic, so that re-freezing the same tree
    #: at the same watermark yields identical labels and two exports stay diffable.
    #:
    #: ``spawn_order`` is the SIBLING ORDER KEY — the 1-based rank of a member among the members
    #: sharing its parent, in the order the rows were CREATED. A delegate row is inserted by the
    #: ``delegate_task`` call that spawns it, so creation order IS spawn order, and unlike the
    #: transcript it is durable the instant the child exists (``started_at``/``sort_ns`` are written
    #: in ``create_session``'s own INSERT and never updated). That matters because "specialist-2"
    #: advertises *the host's second delegate*: an order key that is NULL mid-execution — which
    #: ``spawn_message_id`` is, see :meth:`freeze_share_pin` — silently degrades that promise into a
    #: ``session_id`` tiebreak while still presenting it as spawn order.
    _SHARE_TREE_SQL = (
        "WITH RECURSIVE tree(id) AS ("
        "  SELECT id FROM sessions WHERE id = :root AND user_id = :uid"
        "  UNION"
        "  SELECT c.id FROM sessions c JOIN tree t ON c.parent_session_id = t.id"
        "   WHERE c.spawn_kind = 'delegate' AND c.user_id = :uid"
        ") "
        "SELECT s.id, s.parent_session_id, s.title, s.active_agent_id, s.started_at, "
        "  ROW_NUMBER() OVER (PARTITION BY s.parent_session_id ORDER BY s.started_at, s.sort_ns, s.id)"
        "  AS spawn_order "
        "FROM sessions s JOIN tree t ON t.id = s.id "
        "ORDER BY (s.id = :root) DESC, s.started_at, s.sort_ns, s.id"
    )

    #: Every DELEGATION CAPTURE a member parent recorded — the structured spawn record, written by
    #: ``scigent.reasoning.capture.capture_delegation`` as one row per delegate tool call carrying
    #: ``meta = {"tool_name": …, "children": [{"child_session_id": …, "ok": …}], …}``.
    #:
    #: This replaces a ``position(child_id in m.content)`` scan of the parent's whole transcript,
    #: which was wrong twice over. Wrong ANSWER: it matched a MENTION, so a message that merely names
    #: the child — a plan, a recap, a memo citation, a re-delegation — beat the real delegating turn
    #: (reproduced: mention id 134 won over spawn id 136, which also swapped ``specialist-1`` /
    #: ``specialist-2``, because the edge is the sibling order key too). Wrong COST: ``position()``
    #: over ``content`` DETOASTS every tool result below the watermark, on the one path the design
    #: keeps independent of transcript size and safe mid-turn.
    #:
    #: Membership is enforced on BOTH sides here as well: only member parents are read (``session_id
    #: IN :ids``), and the Python side keeps a capture only when the named child is a member whose
    #: ``parent_session_id`` is that parent. ``ORDER BY id`` so the FIRST capture naming a child wins
    #: — a child re-engaged later (completion review, ``resume_delegation``) is spawned once.
    _SHARE_DELEGATION_CAPTURES_SQL = (
        "SELECT session_id AS parent_session_id, turn_id, meta FROM reasoning_traces "
        "WHERE session_id IN :ids AND capture_type = 'delegation' AND meta IS NOT NULL ORDER BY id"
    )

    #: ``(parent, delegating turn)`` -> the first message of that turn, which is the deep-link anchor
    #: the child->host jump lands on. Bounded by the watermark (an edge into a message the share does
    #: not serve is a dead link) and by membership. Reads ``messages.turn_id`` — a fixed-width inline
    #: column — so the row's TOASTed ``content`` is never dereferenced.
    _SHARE_SPAWN_TURN_SQL = (
        "SELECT sm.session_id AS parent_session_id, m.turn_id, MIN(sm.message_id) AS message_id "
        "FROM session_messages sm JOIN messages m ON m.id = sm.message_id "
        "WHERE sm.session_id IN :ids AND sm.message_id <= :watermark AND m.turn_id IN :turns "
        "GROUP BY sm.session_id, m.turn_id"
    )

    #: The watermark over every member's transcript, read AFTER the member locks (see
    #: :meth:`freeze_share_pin`).
    _SHARE_CUT_SQL = (
        "SELECT "
        "  (SELECT COALESCE(MAX(message_id), 0) FROM session_messages WHERE session_id IN :ids)"
        "    AS message_watermark"
    )

    def freeze_share_pin(
        self,
        root_session_id: str,
        *,
        user_id_int: int,
        frozen_at: str,
        label_members: ShareLabeller,
        clone_wait_seconds: float = 5.0,
    ) -> SnapshotPin | None:
        """Freeze ``root_session_id``'s delegate tree into a :class:`SnapshotPin`.

        The transcript is not copied. This enumerates the tree (:attr:`_SHARE_TREE_SQL`), takes
        every member's transcript-append lock NON-BLOCKING, and only then reads the watermark
        (:attr:`_SHARE_CUT_SQL`).

        **What the watermark actually guarantees, and why the lock is not optional.** ``messages`` is
        append-only (verified: no ``DELETE``/``UPDATE`` on it anywhere in this module), but ``id``
        comes from a SEQUENCE, so id order is *assignment* order and not COMMIT order. Reading
        ``MAX(message_id)`` and hoping therefore does NOT give a cut: a transaction that drew a lower
        id can commit after the read and land inside ``message_id <= watermark`` — reproduced with a
        delegate row at id 1 held uncommitted while the host's id 2 committed, watermark 2, and the
        delegate's row appearing in the frozen view the moment it committed. Two viewers of one link
        would then see different transcripts.

        So every ``session_messages`` writer (:meth:`append_messages`,
        :meth:`_do_clone_session_messages`) takes a SHARED per-session advisory lock before drawing
        an id, and this takes the EXCLUSIVE one across the whole tree with
        ``pg_try_advisory_xact_lock`` — try, never wait, so it can neither deadlock nor stall a
        publish behind a long turn. Holding it, "no member append is mid-transaction" is a fact
        rather than a hope, and any later append draws a strictly larger id. The claim the old
        docstring made — "rows that land afterwards simply fall outside the cut" — was false, and is
        now true.

        Publishing mid-execution still works: an append transaction is milliseconds wide, not a turn
        wide. When it does collide, this raises :class:`ShareFreezeConflict` (also for a
        fire-and-forget transcript clone that has not landed — see :meth:`_await_pending_clones`),
        which the route maps to **409 + retry**. ``None`` keeps its own meaning: the root row does not
        exist or is not owned by ``user_id_int`` — the fail-closed answer
        :meth:`move_session_to_project` gives, and the reason no caller has to decide what an unowned
        publish means.

        **The spawn edge is read from the structured delegation capture, never from message text.**
        See :attr:`_SHARE_DELEGATION_CAPTURES_SQL` for what the substring scan got wrong (a mention
        beat the spawn; and it detoasted the entire transcript on the publish path). Two consequences
        worth stating rather than discovering:

        * ``spawn_message_id`` is ``None`` until the delegating turn is PERSISTED, which mid-execution
          it is not — neither the capture nor the message exists while the delegate is still running.
          A ``None`` edge means "not knowable yet", and the only thing it costs is the child->host
          jump on a share published mid-run; the route should render that as an absent affordance,
          not a dead link.
        * Because of that, the sibling ORDER key is ``spawn_order`` (from lineage — always known, see
          :attr:`_SHARE_TREE_SQL`), NOT ``spawn_message_id``. A labeller that orders siblings on the
          edge silently renumbers ``specialist-1`` / ``specialist-2`` exactly when the edge is absent
          or wrong, while still presenting the number as spawn order.

        **``label_members`` is injected and has no default.** Assigning the public handles (``host``,
        ``specialist-1``, ``specialist-1.1``) belongs to ``scigent/share/identity_map.py`` (unit T1b): it
        is pure, it needs a persona vocabulary this layer has no business knowing, and — the real
        reason there is no fallback here — a default would be a SECOND labelling vocabulary. Two
        label schemes over one tree would make the pseudonyms non-deterministic across publishes,
        which is the property the whole identity design rests on. It receives the tree rows in freeze
        order (``id``, ``parent_session_id``, ``title``, ``active_agent_id``, ``started_at``,
        ``spawn_order``, ``spawn_message_id``) plus the ``root_session_id`` KEYWORD — passed because
        the labeller must not have to re-derive the root from the shape of the tree: on a corrupt
        parent chain (``sessions`` cycle) "the node whose parent is not in the set" finds ZERO roots
        and the real labeller raises, turning a walk this layer deliberately made cycle-safe into a
        500 on the publish route.

        ``frozen_at`` is passed in rather than stamped here, so the route's ``_share_stamp`` remains
        the single renderer for every timestamp this feature writes (the fixed-width form the text
        columns are sorted on). ``clone_wait_seconds`` bounds the one wait this method can do (a
        pending transcript clone); past it the publish is refused rather than taken over a moving
        transcript.
        """
        with self._session() as session:
            tree = (
                session.execute(text(self._SHARE_TREE_SQL), {"root": root_session_id, "uid": user_id_int})
                .mappings()
                .all()
            )
            if not tree:
                return None
            member_ids = [row["id"] for row in tree]

            # BEFORE the lock, because a clone thread that has not opened its transaction yet holds
            # nothing for the lock to see. Costs an idle-in-transaction connection for as long as the
            # join takes, which is zero unless a member was just forked.
            self._await_pending_clones(member_ids, timeout=clone_wait_seconds)
            self._lock_member_transcripts(session, member_ids)

            cut = (
                session.execute(
                    text(self._SHARE_CUT_SQL).bindparams(bindparam("ids", expanding=True)),
                    {"ids": member_ids},
                )
                .mappings()
                .one()
            )
            watermark = int(cut["message_watermark"])
            spawn_edges = self._share_spawn_edges(session, tree, watermark=watermark)

        members = label_members(
            [
                {**dict(row), "spawn_message_id": edge[0] if (edge := spawn_edges.get(row["id"])) else None}
                for row in tree
            ],
            root_session_id=root_session_id,
        )
        # The ORDINAL is welded on AFTER labelling rather than passed through it. The labeller's
        # input vocabulary is what a public handle is derived from (lineage, persona, sibling
        # order); "which of this turn's delegate calls produced you" decides no handle and would be
        # a field that whole module carries and never reads. ``spawn_message_id`` goes through it
        # because it is already there; a second passenger is not a precedent worth extending.
        ordinals = {child: edge[1] for child, edge in spawn_edges.items()}
        return SnapshotPin(
            root_session_id=root_session_id,
            members=tuple(
                member.model_copy(update={"spawn_ordinal": ordinals.get(member.session_id)}) for member in members
            ),
            message_watermark=watermark,
            frozen_at=frozen_at,
        )

    @staticmethod
    def _lock_member_transcripts(session: Session, member_ids: Sequence[str]) -> None:
        """Take every member's transcript-append lock EXCLUSIVE and non-blocking, or refuse.

        ``pg_try_advisory_xact_lock`` per member in one statement; the aggregate is evaluated over
        every row (Postgres aggregates do not short-circuit), so a member late in the list cannot be
        skipped just because an earlier one failed. All-or-nothing: on failure the caller's
        transaction unwinds and ROLLBACK releases whatever was taken, since these are *xact* locks —
        there is no unlock path to get wrong and no lock that can outlive a crashed publish.

        Non-blocking is the whole point (the SOFT-2993 pattern the design named): a publish must never
        queue behind a running turn, and ``try`` cannot deadlock against a concurrent freeze of an
        overlapping tree because it never waits.
        """
        acquired = session.execute(
            text("SELECT bool_and(pg_try_advisory_xact_lock(:cls, k)) FROM unnest(CAST(:keys AS integer[])) AS t(k)"),
            {"cls": _TRANSCRIPT_LOCK_CLASS, "keys": [_transcript_lock_key(sid) for sid in member_ids]},
        ).scalar_one()
        if not acquired:
            raise ShareFreezeConflict(
                "a member of this session tree has a transcript append in flight; publish again in a moment"
            )

    def _share_spawn_edges(
        self, session: Session, tree: Sequence[Mapping[str, Any]], *, watermark: int
    ) -> dict[str, tuple[int, int]]:
        """member id -> ``(first message of the spawning turn, which delegate call of it)``.

        Two narrow reads and a dict join, in place of the substring scan this replaced:

        1. the parent's DELEGATION CAPTURES (:attr:`_SHARE_DELEGATION_CAPTURES_SQL`) — the structured
           record of a ``delegate_task`` call, listing the child ids it produced. A capture is kept
           only when the child it names is a MEMBER whose parent is that very parent, so a capture
           mentioning some other session cannot pull a non-member into the map;
        2. those turns resolved to their first in-cut message (:attr:`_SHARE_SPAWN_TURN_SQL`).

        Members with no member parent (the root, always) and members whose delegating turn is not yet
        persisted are simply absent — the caller renders them as ``None``.

        **The ORDINAL is the second half of the answer, and it is free here.** A turn resolves to
        ONE message id (``MIN``), so a turn that dispatched three delegates gave all three children
        the same edge and every reader anchored all three to one card. The captures are one row per
        delegate CALL and are read ``ORDER BY id`` — call order — so counting them within a turn
        says which call each child came out of. It is recorded rather than re-derived because this
        is the only layer that ever sees the capture rows; a reader downstream has only the
        rendered cards, from which "the third delegate_task of this turn" is not recoverable.

        A fan-out (one ``delegate_parallel`` capture naming several children) gives every one of
        them the SAME ordinal, which is correct: they came out of one call and there is one card.
        """
        parents = {row["parent_session_id"] for row in tree} & {row["id"] for row in tree}
        if not parents:
            return {}
        member_parent = {row["id"]: row["parent_session_id"] for row in tree}
        captures = (
            session.execute(
                text(self._SHARE_DELEGATION_CAPTURES_SQL).bindparams(bindparam("ids", expanding=True)),
                {"ids": sorted(parents)},
            )
            .mappings()
            .all()
        )
        # child -> (parent, turn_id, ordinal within that turn), first capture wins
        spawn_turn: dict[str, tuple[str, int, int]] = {}
        seen_calls: dict[tuple[str, int], int] = {}  # (parent, turn) -> delegate calls counted so far
        for capture in captures:
            try:
                meta = json.loads(capture["meta"])
            except (TypeError, ValueError):  # a capture whose meta is not an object is not a spawn
                continue
            turn_key = (capture["parent_session_id"], int(capture["turn_id"]))
            # Counted for EVERY delegation capture of the turn, including ones that named no member
            # (a child outside the tree, a call that spawned nothing). The ordinal indexes the
            # turn's delegate CARDS, and a call that failed still rendered one.
            ordinal = seen_calls.get(turn_key, 0)
            seen_calls[turn_key] = ordinal + 1
            for child in meta.get("children") or ():
                child_id = (child or {}).get("child_session_id") if isinstance(child, Mapping) else None
                if not isinstance(child_id, str):
                    continue
                if member_parent.get(child_id) != capture["parent_session_id"] or child_id in spawn_turn:
                    continue
                spawn_turn[child_id] = (*turn_key, ordinal)
        if not spawn_turn:
            return {}
        turn_rows = (
            session.execute(
                text(self._SHARE_SPAWN_TURN_SQL).bindparams(
                    bindparam("ids", expanding=True), bindparam("turns", expanding=True)
                ),
                {
                    "ids": sorted({parent for parent, _turn, _ordinal in spawn_turn.values()}),
                    "turns": sorted({turn for _parent, turn, _ordinal in spawn_turn.values()}),
                    "watermark": watermark,
                },
            )
            .mappings()
            .all()
        )
        anchors = {(row["parent_session_id"], int(row["turn_id"])): int(row["message_id"]) for row in turn_rows}
        return {
            child: (anchors[(parent, turn)], ordinal)
            for child, (parent, turn, ordinal) in spawn_turn.items()
            if (parent, turn) in anchors
        }

    # ---------- share-scoped reads: pin in, frozen view out ----------

    def share_transcript_page(
        self,
        pin: SnapshotPin,
        label: str,
        *,
        limit: int | None = None,
        after: int | None = None,
        before: int | None = None,
        order: Literal["asc", "desc"] = "asc",
    ) -> tuple[list[dict[str, Any]], bool]:
        """One cursor-window of a SHARED member's transcript → ``(rows, has_more)``.

        :meth:`load_transcript_page` with the pin welded on: ``label`` is resolved through the
        share's own map (an unknown label yields ``([], False)`` — rule 2), the member id is
        checked against ``member_ids`` in SQL, and every row is bounded by
        ``sm.message_id <= watermark``. The watermark predicate is the one that makes this a
        FROZEN view: messages appended after publish — including by a turn that was already
        running when the link was minted — have larger ids and are simply not selected.

        ``after`` and ``before`` are EXCLUSIVE ``sm.message_id`` bounds; ``order`` decides both the
        direction of travel and which end ``limit`` truncates, and ``has_more`` always means "there
        is another page THAT way". Rows come back in ``order``, so a caller never re-sorts.

        * newest-first open ``/items`` — ``order="desc", limit=N``, then ``before=<oldest id seen>``;
        * a deep link at ``msg_X`` — ``before=X+1, order="desc", limit=w/2`` for the half above it and
          ``after=X, order="asc", limit=w/2`` for the half below.

        Both directions exist because the route otherwise reads the member's ENTIRE frozen transcript
        and slices in Python for ``order=desc`` (its default) and for ``around=`` — which turns every
        first paint of a long share into a full transcript read. This docstring used to claim
        descending "has no reader here"; that stopped being true the moment the viewer paged.
        """
        if limit is not None and limit < 1:
            # Same rejection as load_transcript_page: limit=0 would fetch LIMIT 1 and report
            # has_more=True over an empty page, and a negative limit would return an unrelated
            # slice while has_more lies about it.
            raise ValueError(f"limit must be >= 1 or None, got {limit}")
        if order not in ("asc", "desc"):
            raise ValueError(f"order must be 'asc' or 'desc', got {order!r}")
        member = pin.resolve(label)
        if member is None:
            return [], False
        params: dict[str, Any] = {
            "session_id": member.session_id,
            "ids": [m.session_id for m in pin.members],
            "watermark": pin.message_watermark,
        }
        cursor = ""
        if after is not None:
            cursor += " AND sm.message_id > :after"
            params["after"] = after
        if before is not None:
            cursor += " AND sm.message_id < :before"
            params["before"] = before
        # The direction is interpolated, never bound: it is one of two literals checked above, and a
        # bound parameter cannot appear in an ORDER BY direction anyway.
        direction = "ASC" if order == "asc" else "DESC"
        sql = (
            "SELECT m.* FROM messages m JOIN session_messages sm ON sm.message_id = m.id "
            "WHERE sm.session_id = :session_id AND sm.session_id IN :ids "
            f"AND sm.message_id <= :watermark{cursor} ORDER BY sm.message_id {direction}"
        )
        if limit is not None:
            sql += " LIMIT :lim"
            params["lim"] = limit + 1  # N+1: one extra row tells us whether another page exists
        with self._session() as session:
            rows = [
                dict(r)
                for r in session.execute(text(sql).bindparams(bindparam("ids", expanding=True)), params)
                .mappings()
                .all()
            ]
        has_more = limit is not None and len(rows) > limit
        return (rows[:limit] if has_more else rows), has_more

    #: How far :meth:`fork_lineage_owners` will walk before it stops asking. A lineage is a chain of
    #: deliberate human acts (fork, fork again), so a real one is one or two links
    #: long; this exists so a cycle written by a bug — or a chain somebody built on purpose — cannot
    #: turn one export into an unbounded walk. The visited set already terminates a cycle; this
    #: bounds the honest-but-absurd case as well.
    _FORK_LINEAGE_MAX_DEPTH = 32

    def fork_lineage_owners(self, session_id: str, *, max_depth: int | None = None) -> list[str]:
        """Every OTHER person whose writing is in ``session_id``'s rows, nearest origin first.

        Follows ``sessions.parent_session_id WHERE spawn_kind = 'fork'`` (an ordinary ``/fork``)
        so an export of a fork masks every upstream author, not only the exporter. Returns
        ``users.name`` values — deduplicated, order preserved. EMPTY for a session that was never
        forked. The caller drops its own ``owner_email`` and the accounts-off ``local`` sentinel;
        this method reports what the rows say and makes no policy.
        """
        limit = self._FORK_LINEAGE_MAX_DEPTH if max_depth is None else max_depth
        seen = {session_id}
        owners: list[str] = []
        current = session_id
        with self._session() as session:
            for _ in range(limit):
                row = (
                    session.execute(
                        text(
                            "WITH origin AS ("
                            "  SELECT s.parent_session_id AS id FROM sessions s "
                            "  WHERE s.id = :sid AND s.spawn_kind = 'fork'"
                            ") "
                            "SELECT o.id AS id, u.name AS owner FROM origin o "
                            "LEFT JOIN sessions s ON s.id = o.id "
                            "LEFT JOIN users u ON u.id = s.user_id"
                        ),
                        {"sid": current},
                    )
                    .mappings()
                    .first()
                )
                origin = None if row is None else row["id"]
                # No edge ends the walk, and so does an edge that leads somewhere already visited.
                # A cycle is not reachable through the writers (an origin always predates the copy
                # made from it), so the visited set guards a future one rather than handling a case.
                if origin is None or origin in seen:
                    break
                seen.add(origin)
                current = str(origin)
                # ``None`` when the origin row itself is gone — the sharer deleted the session after
                # the fork was taken. The chain is still walked past it (the edge above it, if any,
                # still names a real author) and nothing is invented for the missing link: an owner
                # this store cannot read is one no policy should be handed.
                owner = row["owner"]
                if owner and owner not in owners:
                    owners.append(str(owner))
        return owners

    #: Tools whose audit rows never become ledger ``result`` nodes: the ``ledger`` tool itself, so a
    #: ledger write can never echo back into the ledger as a result node.
    _LEDGER_SOURCE_EXCLUDED_TOOLS: tuple[str, ...] = ("ledger",)

    def load_session_ledger_sources(self, session_id: str, *, limit: int = 128) -> list[dict[str, Any]]:
        """Read the oldest durable source facts not yet represented in ``session_ledger_nodes``.

        Read-only (keyed by session). Returns at most ``limit`` sources whose ``source_ref`` has no
        node yet. Each dict carries ``source_kind`` (the SOURCE family: ``message`` |
        ``tool_audit`` | ``delegation`` | ``stored_read``), ``source_ref`` (the node idempotency
        key: ``message:<id>``, ``tool_audit:<id>``, ``delegation:<id>``, ``stored_read:<id>``;
        ``source_id`` is the same value), ``recorded_at``, ``sequence``, ``source_order``,
        ``turn_id``, plus family fields: messages ``message_id``/``role``/``text``; tool audits
        ``tool_name``/``effective_ok``; traces ``meta``. Only USER messages are sources. Workspace
        files are not a source here: the recorder scans the workspace itself at turn end and asks
        :meth:`ledger_existing_source_refs` which ``file:`` refs are already recorded.
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be an integer >= 1")
        recorded = "SELECT 1 FROM session_ledger_nodes n WHERE n.session_id = :sid AND n.source_ref = {ref}"
        with self._session() as session:
            rows: list[dict[str, Any]] = []
            message_after = 0
            while len(rows) < limit:
                message_rows = (
                    session.execute(
                        text(
                            "SELECT m.id, m.role, m.turn_id, m.content, m.content_offset, m.ingress_text, "
                            "m.created_at FROM messages m JOIN session_messages sm ON sm.message_id = m.id "
                            "WHERE sm.session_id = :sid AND m.id > :message_after AND m.role = 'user' "
                            "AND NOT EXISTS ("
                            + recorded.format(ref="'message:' || CAST(m.id AS TEXT)")
                            + ") ORDER BY m.id LIMIT :limit"
                        ),
                        {"sid": session_id, "message_after": message_after, "limit": limit},
                    )
                    .mappings()
                    .all()
                )
                if not message_rows:
                    break
                message_after = int(message_rows[-1]["id"])
                for row in message_rows:
                    source_text = human_text_from_stored_row(row)
                    if not source_text.strip():
                        continue
                    ref = f"message:{row['id']}"
                    rows.append(
                        {
                            "source_kind": "message",
                            "source_ref": ref,
                            "source_id": ref,
                            "recorded_at": row["created_at"],
                            "sequence": int(row["id"]),
                            "source_order": 0,
                            "turn_id": row["turn_id"],
                            "message_id": int(row["id"]),
                            "role": row["role"],
                            "text": source_text,
                        }
                    )
                    if len(rows) >= limit:
                        break
                if len(message_rows) < limit:
                    break

            tool_rows = (
                session.execute(
                    text(
                        "SELECT id, tool_name, turn_id, effective_ok, created_at FROM tool_audit "
                        "WHERE session_id = :sid AND effective_ok IS NOT NULL "
                        "AND tool_name NOT IN :excluded AND NOT EXISTS ("
                        + recorded.format(ref="'tool_audit:' || CAST(tool_audit.id AS TEXT)")
                        + ") ORDER BY id LIMIT :limit"
                    ).bindparams(bindparam("excluded", expanding=True)),
                    {"sid": session_id, "excluded": list(self._LEDGER_SOURCE_EXCLUDED_TOOLS), "limit": limit},
                )
                .mappings()
                .all()
            )
            for row in tool_rows:
                ref = f"tool_audit:{row['id']}"
                rows.append(
                    {
                        "source_kind": "tool_audit",
                        "source_ref": ref,
                        "source_id": ref,
                        "recorded_at": row["created_at"],
                        "sequence": int(row["id"]),
                        "source_order": 1,
                        "turn_id": row["turn_id"],
                        "tool_name": row["tool_name"],
                        "effective_ok": bool(row["effective_ok"]),
                    }
                )

            trace_rows = (
                session.execute(
                    text(
                        "SELECT id, capture_type, turn_id, meta, created_at FROM reasoning_traces "
                        "WHERE session_id = :sid AND capture_type IN ('delegation', 'stored_read') "
                        "AND NOT EXISTS ("
                        + recorded.format(
                            ref="reasoning_traces.capture_type || ':' || CAST(reasoning_traces.id AS TEXT)"
                        )
                        + ") ORDER BY id LIMIT :limit"
                    ),
                    {"sid": session_id, "limit": limit},
                )
                .mappings()
                .all()
            )
            for row in trace_rows:
                raw_meta = row["meta"]
                try:
                    meta = json.loads(raw_meta) if isinstance(raw_meta, str) else dict(raw_meta or {})
                except (TypeError, ValueError):
                    meta = {}
                ref = f"{row['capture_type']}:{row['id']}"
                rows.append(
                    {
                        "source_kind": row["capture_type"],
                        "source_ref": ref,
                        "source_id": ref,
                        "recorded_at": row["created_at"],
                        "sequence": int(row["id"]),
                        "source_order": 2 if row["capture_type"] == "delegation" else 4,
                        "turn_id": row["turn_id"],
                        "meta": meta,
                    }
                )

        rows.sort(
            key=lambda row: (
                str(row["recorded_at"]),
                int(row["source_order"]),
                int(row["sequence"]),
            )
        )
        return rows[:limit]

    # ---------- the session ledger (always present; scigent/state/SESSION_LEDGER.md) ----------
    #
    # One ledger per sessions row, by construction: ``sessions.ledger_revision`` (server default 0)
    # IS the ledger's existence, so there is no creation call and none may be added as a
    # precondition. Every write takes the session row lock first, and every node write bumps the
    # revision in the same transaction. Statements are SQLAlchemy Core over the mapped tables so the
    # store also runs on the sqlite round-trip harness (tests/state/test_session_ledger*.py).

    @staticmethod
    def _ledger_timestamp(value: Any) -> str:
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc).isoformat()
        return str(value)

    @classmethod
    def _ledger_node_from_row(cls, session_id: str, row: Mapping[str, Any]) -> LedgerNode:
        return LedgerNode(
            node_id=row["node_id"],
            parent_id=row["parent_id"],
            kind=row["kind"],
            status=row["status"],
            superseded_by=row["superseded_by"],
            title=row["title"],
            detail=row["detail"] or "",
            source_kind=row["source_kind"],
            source_ref=row["source_ref"],
            anchor=LedgerAnchor(
                session_id=session_id,
                turn_id=row["anchor_turn_id"],
                message_id=row["anchor_message_id"],
                message_uuid=row["anchor_message_uuid"],
            ),
            created_at=cls._ledger_timestamp(row["created_at"]),
            updated_at=cls._ledger_timestamp(row["updated_at"]),
            seq=int(row["id"]),
            folded_into=row.get("folded_into"),
            title_pinned=bool(row.get("title_pinned") or False),
        )

    #: Kinds / source kinds only the contract-unit machinery mints (``apply_ledger_unit_plan`` and
    #: ``add_ledger_verdicts``); a generic add or supersede refuses them.
    _UNIT_MACHINE_KINDS: frozenset[str] = frozenset({"contract", "criteria", "criterion", "verdict", "unit"})
    _UNIT_MACHINE_SOURCE_KINDS: frozenset[str] = frozenset({"envelope", "check"})

    @classmethod
    def _refuse_fold_create(cls, req: LedgerNodeCreate) -> None:
        """Groups and fold-sourced nodes are minted only by :meth:`apply_ledger_folds`; contract-unit
        nodes only by :meth:`apply_ledger_unit_plan` / :meth:`add_ledger_verdicts`."""
        if req.kind == "group" or req.source_kind == "fold":
            raise LedgerError("invalid_request", "group nodes are created by deterministic folding, not by an add")
        if req.kind in cls._UNIT_MACHINE_KINDS or req.source_kind in cls._UNIT_MACHINE_SOURCE_KINDS:
            raise LedgerError("invalid_request", f"{req.kind} nodes are written by the contract-unit store only")

    @staticmethod
    def _lock_ledger_session(session: Session, session_id: str) -> int:
        """Take the session row lock (the per-session writer serialization); return its revision.

        Raises ``KeyError`` for an unknown session.
        """
        sessions = Session_.__table__
        row = session.execute(
            sa.select(sessions.c.ledger_revision).where(sessions.c.id == session_id).with_for_update()
        ).first()
        if row is None:
            raise KeyError(f"no session {session_id!r}")
        return int(row[0])

    @staticmethod
    def _bump_ledger_revision(session: Session, session_id: str) -> int:
        sessions = Session_.__table__
        row = session.execute(
            sa.update(sessions)
            .where(sessions.c.id == session_id)
            .values(ledger_revision=sessions.c.ledger_revision + 1)
            .returning(sessions.c.ledger_revision)
        ).first()
        if row is None:
            raise KeyError(f"no session {session_id!r}")
        return int(row[0])

    @staticmethod
    def _ledger_row(session: Session, session_id: str, node_id: str) -> Mapping[str, Any] | None:
        nodes = SessionLedgerNode.__table__
        return (
            session.execute(sa.select(nodes).where(nodes.c.session_id == session_id, nodes.c.node_id == node_id))
            .mappings()
            .first()
        )

    @staticmethod
    def _ledger_row_by_source(
        session: Session, session_id: str, source_kind: str, source_ref: str
    ) -> Mapping[str, Any] | None:
        nodes = SessionLedgerNode.__table__
        return (
            session.execute(
                sa.select(nodes).where(
                    nodes.c.session_id == session_id,
                    nodes.c.source_kind == source_kind,
                    nodes.c.source_ref == source_ref,
                )
            )
            .mappings()
            .first()
        )

    def _ledger_depth(self, session: Session, session_id: str, node_id: str) -> int:
        """Depth of ``node_id`` (a root is 1). Parents are set only at insert, so this terminates."""
        nodes = SessionLedgerNode.__table__
        depth = 0
        current: str | None = node_id
        while current is not None:
            depth += 1
            if depth > MAX_LEDGER_DEPTH:
                return depth
            current = session.execute(
                sa.select(nodes.c.parent_id).where(nodes.c.session_id == session_id, nodes.c.node_id == current)
            ).scalar_one_or_none()
        return depth

    def _mint_ledger_node_id(self, session: Session, session_id: str) -> str:
        """A fresh 10-hex id, unique within the session (writers are serialized by the row lock)."""
        import secrets

        for _attempt in range(64):
            candidate = secrets.token_hex(5)
            if self._ledger_row(session, session_id, candidate) is None:
                return candidate
        raise RuntimeError("could not mint a unique ledger node id")  # pragma: no cover - 2^40 space

    def _insert_ledger_node_in_session(
        self,
        session: Session,
        session_id: str,
        req: LedgerNodeCreate,
        *,
        bump: bool = True,
        capped: bool = True,
    ) -> tuple[LedgerNode, bool]:
        """Insert one node inside a caller-owned transaction that already holds the session lock.

        Returns ``(node, created)``; a duplicate ``(source_kind, source_ref)`` returns the existing
        node with ``created=False`` and writes nothing. Raises :class:`LedgerError`. ``bump=False``
        leaves the revision to a caller that bumps once per transaction; ``capped=False`` exempts a
        store-minted collapse/verdict node from ``MAX_LEDGER_NODES_PER_SESSION`` (like fold groups).
        """
        if req.source_ref is not None:
            existing = self._ledger_row_by_source(session, session_id, req.source_kind, req.source_ref)
            if existing is not None:
                return self._ledger_node_from_row(session_id, existing), False
        if req.status == "superseded":
            raise LedgerError("invalid_status", "a node is superseded only through supersede_ledger_node")
        if req.parent_id is not None:
            if self._ledger_row(session, session_id, req.parent_id) is None:
                raise LedgerError("unknown_parent", f"parent node {req.parent_id!r} is not in this session's ledger")
            if self._ledger_depth(session, session_id, req.parent_id) + 1 > MAX_LEDGER_DEPTH:
                raise LedgerError("depth_exceeded", f"the ledger is at most {MAX_LEDGER_DEPTH} levels deep")
        nodes = SessionLedgerNode.__table__
        if capped:
            count = session.execute(
                sa.select(sa.func.count()).select_from(nodes).where(nodes.c.session_id == session_id)
            ).scalar_one()
            if int(count) >= MAX_LEDGER_NODES_PER_SESSION:
                raise LedgerError("ledger_full", f"a session ledger holds at most {MAX_LEDGER_NODES_PER_SESSION} nodes")
        if bump:
            self._bump_ledger_revision(session, session_id)
        node_id = self._mint_ledger_node_id(session, session_id)
        now = datetime.now(timezone.utc)
        session.execute(
            sa.insert(nodes).values(
                session_id=session_id,
                node_id=node_id,
                parent_id=req.parent_id,
                kind=req.kind,
                status=req.status,
                superseded_by=None,
                title=req.title,
                detail=req.detail,
                source_kind=req.source_kind,
                source_ref=req.source_ref,
                anchor_turn_id=req.anchor_turn_id,
                anchor_message_id=req.anchor_message_id,
                anchor_message_uuid=req.anchor_message_uuid,
                created_at=now,
                updated_at=now,
            )
        )
        row = self._ledger_row(session, session_id, node_id)
        assert row is not None
        return self._ledger_node_from_row(session_id, row), True

    def _supersede_ledger_node_in_session(
        self, session: Session, session_id: str, node_id: str, replacement: LedgerNodeCreate
    ) -> LedgerNode:
        old = self._ledger_row(session, session_id, node_id)
        if old is None:
            raise LedgerError("unknown_node", f"node {node_id!r} is not in this session's ledger")
        if old["status"] == "superseded":
            raise LedgerError("node_superseded", f"node {node_id!r} is already superseded")
        if old["kind"] == "group":
            raise LedgerError("invalid_request", f"node {node_id!r} is a fold group and cannot be superseded")
        if old["kind"] in self._UNIT_MACHINE_KINDS:
            raise LedgerError(
                "invalid_request", f"node {node_id!r} is a {old['kind']} node and is superseded only by refinement"
            )
        if replacement.parent_id is None and old["parent_id"] is not None:
            replacement = replacement.model_copy(update={"parent_id": old["parent_id"]})
        new_node, _created = self._insert_ledger_node_in_session(session, session_id, replacement)
        if new_node.node_id == node_id:
            raise LedgerError("invalid_request", "a node cannot supersede itself")
        nodes = SessionLedgerNode.__table__
        session.execute(
            sa.update(nodes)
            .where(nodes.c.session_id == session_id, nodes.c.node_id == node_id)
            .values(status="superseded", superseded_by=new_node.node_id, updated_at=datetime.now(timezone.utc))
        )
        return new_node

    def _latest_user_anchor(self, session: Session, session_id: str) -> tuple[int | None, int | None]:
        """``(turn_id, message_id)`` of the session's newest turn that has a user row: that turn's
        FIRST user row (the turn-start ask). ``(None, None)`` when there is none.

        Deliberately NOT keyed off ``sessions.last_turn_id``: that column is written only by the
        end-of-turn persist, so a write made DURING a running turn (Qt notes,
        unbound tool writes) would otherwise anchor to the previous turn. The turn-start user row
        is flushed by ``_persist_and_ack`` before the turn runs, so it is always visible here.
        """
        base = (
            "SELECT m.id, m.turn_id FROM messages m JOIN session_messages sm ON sm.message_id = m.id "
            "WHERE sm.session_id = :sid AND m.role = 'user'"
        )
        newest = session.execute(text(base + " ORDER BY m.id DESC LIMIT 1"), {"sid": session_id}).first()
        if newest is None:
            return None, None
        if newest[1] is None:
            return None, int(newest[0])
        turn = int(newest[1])
        first = self._turn_start_message_id(session, session_id, turn)
        return turn, (first if first is not None else int(newest[0]))

    @staticmethod
    def _turn_start_message_id(session: Session, session_id: str, turn_id: int) -> int | None:
        """The first user row of ``turn_id`` in this session (the anchor every node of the turn
        shares), or None."""
        value = session.execute(
            text(
                "SELECT MIN(m.id) FROM messages m JOIN session_messages sm ON sm.message_id = m.id "
                "WHERE sm.session_id = :sid AND m.role = 'user' AND m.turn_id = :turn"
            ),
            {"sid": session_id, "turn": int(turn_id)},
        ).scalar_one_or_none()
        return None if value is None else int(value)

    def ledger_turn_anchor_message_ids(self, session_id: str, turn_ids: Sequence[int]) -> dict[int, int]:
        """``turn_id -> first user message id`` for the given turns of this session (turns with no
        user row are absent). Used by the interim recorder to anchor turn-scoped automatic nodes."""
        wanted = sorted({int(t) for t in turn_ids if t is not None})
        if not wanted:
            return {}
        with self._session() as session:
            rows = session.execute(
                text(
                    "SELECT m.turn_id, MIN(m.id) FROM messages m JOIN session_messages sm "
                    "ON sm.message_id = m.id WHERE sm.session_id = :sid AND m.role = 'user' "
                    "AND m.turn_id IN :turns GROUP BY m.turn_id"
                ).bindparams(bindparam("turns", expanding=True)),
                {"sid": session_id, "turns": wanted},
            ).all()
        return {int(row[0]): int(row[1]) for row in rows}

    def get_ledger_goal_index(self, session_id: str) -> tuple[dict[int, LedgerNode], LedgerNode | None]:
        """``(turn_id -> newest non-superseded goal of that turn, newest non-superseded goal)``,
        read directly (not through the truncated view) so it holds at any ledger size."""
        nodes = SessionLedgerNode.__table__
        with self._session() as session:
            rows = (
                session.execute(
                    sa.select(nodes)
                    .where(nodes.c.session_id == session_id, nodes.c.kind == "goal", nodes.c.status != "superseded")
                    .order_by(nodes.c.id)
                )
                .mappings()
                .all()
            )
        by_turn: dict[int, LedgerNode] = {}
        latest: LedgerNode | None = None
        for row in rows:
            node = self._ledger_node_from_row(session_id, row)
            latest = node
            if node.anchor.turn_id is not None:
                by_turn[int(node.anchor.turn_id)] = node
        return by_turn, latest

    def _latest_goal_node_id(self, session: Session, session_id: str) -> str | None:
        nodes = SessionLedgerNode.__table__
        return session.execute(
            sa.select(nodes.c.node_id)
            .where(nodes.c.session_id == session_id, nodes.c.kind == "goal", nodes.c.status != "superseded")
            .order_by(nodes.c.id.desc())
            .limit(1)
        ).scalar_one_or_none()

    def add_ledger_node(self, session_id: str, req: LedgerNodeCreate) -> LedgerNode:
        """Add one node. Idempotent on ``(source_kind, source_ref)``: a duplicate returns the
        existing node and writes nothing. Raises ``KeyError`` (unknown session) or
        :class:`LedgerError` (``unknown_parent`` / ``depth_exceeded`` / ``ledger_full`` /
        ``invalid_status``; ``invalid_request`` for ``kind='group'`` or ``source_kind='fold'``,
        which only :meth:`apply_ledger_folds` mints)."""
        self._refuse_fold_create(req)
        with self._session() as session:
            self._lock_ledger_session(session, session_id)
            node, _created = self._insert_ledger_node_in_session(session, session_id, req)
            return node

    def update_ledger_node(
        self,
        session_id: str,
        node_id: str,
        *,
        title: str | None = None,
        detail: str | None = None,
        status: str | None = None,
    ) -> LedgerNode:
        """Edit a live node's title/detail or move it between ``active`` and ``resolved``.

        Superseded nodes are immutable (``node_superseded``); ``superseded`` is reachable only via
        :meth:`supersede_ledger_node` (``invalid_status``). A ``title`` given for a ``group`` node
        also sets ``title_pinned``, so later fold passes leave that title alone. A no-op returns the
        node unchanged without bumping the revision.

        Contract-unit nodes (``_UNIT_MACHINE_KINDS``: contract, criteria, criterion, verdict, unit)
        are owned by the unit store and refused (``invalid_request``) for every caller -- the model's
        ``ledger`` tool and the Qt status toggle alike: retitling a verdict would grade the worker's
        own work, rewriting a criterion would change what the checker judges, and resolving an open
        contract would close its unit without a switch-over.
        """
        values: dict[str, Any] = {}
        if title is not None:
            title = " ".join(str(title).split())
            if not 1 <= len(title) <= MAX_LEDGER_TITLE_CHARS:
                raise LedgerError("invalid_request", f"title must be 1..{MAX_LEDGER_TITLE_CHARS} characters")
            values["title"] = title
        if detail is not None:
            if len(detail) > MAX_LEDGER_DETAIL_CHARS:
                raise LedgerError("invalid_request", f"detail must be at most {MAX_LEDGER_DETAIL_CHARS} characters")
            values["detail"] = detail
        if status is not None:
            if status not in ("active", "resolved"):
                raise LedgerError("invalid_status", "status must be 'active' or 'resolved'")
            values["status"] = status
        with self._session() as session:
            self._lock_ledger_session(session, session_id)
            row = self._ledger_row(session, session_id, node_id)
            if row is None:
                raise LedgerError("unknown_node", f"node {node_id!r} is not in this session's ledger")
            if row["status"] == "superseded":
                raise LedgerError("node_superseded", f"node {node_id!r} is superseded and immutable")
            if row["kind"] in self._UNIT_MACHINE_KINDS:
                raise LedgerError(
                    "invalid_request",
                    f"node {node_id!r} is a {row['kind']} node and is written by the contract-unit store only",
                )
            if title is not None and row["kind"] == "group":
                values["title_pinned"] = True
            changes = {key: value for key, value in values.items() if row[key] != value}
            if not changes:
                return self._ledger_node_from_row(session_id, row)
            self._bump_ledger_revision(session, session_id)
            nodes = SessionLedgerNode.__table__
            session.execute(
                sa.update(nodes)
                .where(nodes.c.session_id == session_id, nodes.c.node_id == node_id)
                .values(**changes, updated_at=datetime.now(timezone.utc))
            )
            updated = self._ledger_row(session, session_id, node_id)
            assert updated is not None
            return self._ledger_node_from_row(session_id, updated)

    def supersede_ledger_node(self, session_id: str, node_id: str, replacement: LedgerNodeCreate) -> LedgerNode:
        """In ONE transaction: insert ``replacement`` (parent defaults to the old node's parent),
        then mark the old node ``superseded`` with ``superseded_by`` = the new node. Returns the new
        node. A ``group`` node cannot be superseded (``invalid_request``); a group MEMBER can, and
        stays in its group (renderers hide superseded nodes)."""
        self._refuse_fold_create(replacement)
        with self._session() as session:
            self._lock_ledger_session(session, session_id)
            return self._supersede_ledger_node_in_session(session, session_id, node_id, replacement)

    def get_ledger_view(self, session_id: str, *, limit: int = 1000) -> SessionLedgerView:
        """The session's ledger in insertion (``seq``) order. Never raises for an empty ledger;
        raises ``KeyError`` for an unknown session.

        When the ledger holds more than ``limit`` nodes the view keeps the NEWEST ``limit`` plus the
        closure of their ancestors and of the fold group each kept node is folded into (so every
        listed node's parent and group are listed and the graph stays connected), re-sorted by
        ``seq``; ``truncated`` is then True. Recency-first because the newest goals/decisions are
        what every consumer (compaction re-injection, the tool's ``view``, the Qt graph, the share
        snapshot) needs most."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be an integer >= 1")
        sessions = Session_.__table__
        nodes = SessionLedgerNode.__table__
        with self._session() as session:
            head = session.execute(
                sa.select(sessions.c.ledger_revision, sessions.c.active_dir).where(sessions.c.id == session_id)
            ).first()
            if head is None:
                raise KeyError(f"no session {session_id!r}")
            revision, active_dir = head[0], head[1]
            total, active_total = session.execute(
                sa.select(
                    sa.func.count(),
                    sa.func.coalesce(sa.func.sum(sa.case((nodes.c.status == "active", 1), else_=0)), 0),
                ).where(nodes.c.session_id == session_id)
            ).one()
            if int(total) <= limit:
                rows = list(
                    session.execute(sa.select(nodes).where(nodes.c.session_id == session_id).order_by(nodes.c.id))
                    .mappings()
                    .all()
                )
            else:
                rows = list(
                    session.execute(
                        sa.select(nodes)
                        .where(nodes.c.session_id == session_id)
                        .order_by(nodes.c.id.desc())
                        .limit(limit)
                    )
                    .mappings()
                    .all()
                )
                have = {row["node_id"] for row in rows}

                def _links(batch: Sequence[Mapping[str, Any]]) -> set[str]:
                    out: set[str] = set()
                    for row in batch:
                        for key in ("parent_id", "folded_into"):
                            value = row.get(key)
                            if value is not None:
                                out.add(value)
                    return out

                missing = _links(rows) - have
                # Ancestor + fold-group closure; depth is capped (MAX_LEDGER_DEPTH) and a group is
                # never a member, so this runs a bounded number of rounds.
                while missing:
                    parents = (
                        session.execute(
                            sa.select(nodes).where(
                                nodes.c.session_id == session_id, nodes.c.node_id.in_(sorted(missing))
                            )
                        )
                        .mappings()
                        .all()
                    )
                    rows.extend(parents)
                    have.update(row["node_id"] for row in parents)
                    missing = _links(parents) - have
                    if not parents:
                        break
                rows.sort(key=lambda row: int(row["id"]))
        listed = tuple(self._ledger_node_from_row(session_id, row) for row in rows)
        return SessionLedgerView(
            session_id=session_id,
            revision=int(revision),
            nodes=listed,
            total=int(total),
            active_total=int(active_total),
            truncated=int(total) > len(listed),
            active_dir=active_dir or None,
        )

    def get_ledger_node(self, session_id: str, node_id: str) -> LedgerNode | None:
        with self._session() as session:
            row = self._ledger_row(session, session_id, node_id)
            return None if row is None else self._ledger_node_from_row(session_id, row)

    def get_ledger_revision(self, session_id: str) -> int:
        """``sessions.ledger_revision`` (0 = empty ledger). ``KeyError`` for an unknown session."""
        sessions = Session_.__table__
        with self._session() as session:
            revision = session.execute(
                sa.select(sessions.c.ledger_revision).where(sessions.c.id == session_id)
            ).scalar_one_or_none()
        if revision is None:
            raise KeyError(f"no session {session_id!r}")
        return int(revision)

    def get_ledger_active_total(self, session_id: str) -> int:
        nodes = SessionLedgerNode.__table__
        with self._session() as session:
            return int(
                session.execute(
                    sa.select(sa.func.count())
                    .select_from(nodes)
                    .where(nodes.c.session_id == session_id, nodes.c.status == "active")
                ).scalar_one()
            )

    # -- the user write path (Qt CoreFacade.add_ledger_node / set_ledger_node_status) --

    def add_user_ledger_node(
        self,
        session_id: str,
        *,
        title: str,
        detail: str = "",
        kind: str = "note",
        parent_id: str | None = None,
    ) -> LedgerNode:
        """A user-authored node (``source_kind='user'``, ``source_ref=None``).

        Anchor: the parent's anchor when ``parent_id`` is given, else the session's latest user
        message (``sessions.last_turn_id``'s user row). Raises ``KeyError`` / :class:`LedgerError`;
        a malformed title/detail/kind raises ``LedgerError('invalid_request')``.
        """
        with self._session() as session:
            self._lock_ledger_session(session, session_id)
            anchor_turn: int | None
            anchor_message: int | None
            anchor_uuid: str | None = None
            if parent_id is not None:
                parent = self._ledger_row(session, session_id, parent_id)
                if parent is None:
                    raise LedgerError("unknown_parent", f"parent node {parent_id!r} is not in this session's ledger")
                anchor_turn = parent["anchor_turn_id"]
                anchor_message = parent["anchor_message_id"]
                anchor_uuid = parent["anchor_message_uuid"]
            else:
                anchor_turn, anchor_message = self._latest_user_anchor(session, session_id)
            try:
                req = LedgerNodeCreate(
                    kind=kind,  # type: ignore[arg-type]
                    title=" ".join(str(title).split()),
                    detail=detail,
                    parent_id=parent_id,
                    source_kind="user",
                    source_ref=None,
                    anchor_turn_id=anchor_turn,
                    anchor_message_id=anchor_message,
                    anchor_message_uuid=anchor_uuid,
                )
            except ValidationError as exc:
                raise LedgerError("invalid_request", f"ledger node is invalid: {exc}") from exc
            self._refuse_fold_create(req)
            node, _created = self._insert_ledger_node_in_session(session, session_id, req)
            return node

    def latest_ledger_anchor(self, session_id: str) -> LedgerAnchor:
        """The anchor a write gets when no turn anchor is bound: the latest user message."""
        with self._session() as session:
            turn_id, message_id = self._latest_user_anchor(session, session_id)
        return LedgerAnchor(session_id=session_id, turn_id=turn_id, message_id=message_id)

    def set_ledger_node_status(self, session_id: str, node_id: str, status: str) -> LedgerNode:
        """User status toggle (``active`` <-> ``resolved``); see :meth:`update_ledger_node`."""
        return self.update_ledger_node(session_id, node_id, status=status)

    # -- fork prefix copy (create_fork_session) --

    def _copy_ledger_prefix_in_conn(
        self,
        session: Any,
        *,
        src_session_id: str,
        dst_session_id: str,
        max_message_id: int | None,
    ) -> int:
        """Copy the source's ledger up to the cut into the fork, inside the fork's transaction.

        Copies nodes with ``anchor_message_id <= max_message_id`` (``None`` = every node), plus nodes
        with no message anchor whose ``anchor_turn_id`` is at or before the cut message's turn, plus
        all their ancestors. Preserves node_id, parent, kind, CURRENT status, title, detail, source
        and anchor, with one exception: a node superseded by a node OUTSIDE the copy (the supersession
        happened after the cut) is copied ``active`` with ``superseded_by`` cleared -- its status as
        of the cut -- so the fork does not silently lose it. Other status changes after the cut are
        still carried (SESSION_LEDGER.md section 7, question 4).

        Fold groups (LEDGER_ONLY.md s4.4): a group is copied iff at least one of its members is
        copied (plus the group's own ancestors); ``folded_into`` and ``title_pinned`` are carried.
        Contract units are carried AS OF THE CUT: a ``unit`` is anchored at its switch-over, so it is
        copied iff its contract is copied AND the switch-over is within the cut. A contract whose
        unit closed after the cut is copied open (``active``, not folded), and the verdicts of such
        a unit (judged after the cut) are not copied, so the fork resumes the unit where it stood. A
        copied unit keeps its title and has its detail recounted over the copied nodes.
        A group cut mid-way has its title (unless pinned) and detail recomputed over its copied
        members. Members are inserted first and folded afterwards, because a group's ``seq`` is newer than
        its members' and the ``folded_into`` FK must find the group row. Sets the fork's
        ``ledger_revision`` to the number copied. Returns that number.
        """
        nodes = SessionLedgerNode.__table__
        rows = [
            dict(row)
            for row in session.execute(
                sa.select(nodes).where(nodes.c.session_id == src_session_id).order_by(nodes.c.id)
            ).mappings()
        ]
        if not rows:
            return 0
        by_id = {row["node_id"]: row for row in rows}

        def _add_with_ancestors(node_id: str | None, into: set[str]) -> None:
            current: str | None = node_id
            while current is not None and current not in into and current in by_id:
                into.add(current)
                current = by_id[current]["parent_id"]

        if max_message_id is None:
            keep = set(by_id)
        else:
            keep = set()
            cut_turn = session.execute(
                text("SELECT turn_id FROM messages WHERE id = :mid"), {"mid": int(max_message_id)}
            ).scalar_one_or_none()

            def _within_cut(row: Mapping[str, Any]) -> bool:
                anchor = row["anchor_message_id"]
                if anchor is None:
                    turn = row["anchor_turn_id"]
                    return turn is not None and cut_turn is not None and int(turn) <= int(cut_turn)
                return int(anchor) <= int(max_message_id)

            for row in rows:
                if row["kind"] in COLLAPSED_LEDGER_KINDS:
                    continue
                if not _within_cut(row):
                    continue
                _add_with_ancestors(row["node_id"], keep)
            # A group travels iff one of its members does (its anchor is its first member's). A unit
            # also needs its own (switch-over) anchor within the cut: closed after it, the fork
            # carries the contract still open.
            for group_id in sorted(
                {row["folded_into"] for row in rows if row["node_id"] in keep and row.get("folded_into")}
            ):
                group = by_id.get(group_id)
                if group is not None and group["kind"] == "unit" and not _within_cut(group):
                    continue
                _add_with_ancestors(group_id, keep)
            # A copied group whose own ancestor pulled in nothing else is still well-formed; drop
            # any group that ended up in ``keep`` only as an ancestor with no copied member.
            members_kept = {row["folded_into"] for row in rows if row["node_id"] in keep and row.get("folded_into")}
            keep = {
                node_id
                for node_id in keep
                if by_id[node_id]["kind"] not in COLLAPSED_LEDGER_KINDS or node_id in members_kept
            }

            def _contract_of(node_id: str) -> Mapping[str, Any] | None:
                current: str | None = node_id
                while current is not None and current in by_id:
                    if by_id[current]["kind"] == "contract":
                        return by_id[current]
                    current = by_id[current]["parent_id"]
                return None

            # A verdict judges a CLOSED unit; one whose unit is not carried (closed after the cut)
            # did not exist at the cut. (Verdicts carry the unit's switch-over anchor; this also
            # drops legacy verdicts that carried their criterion's anchor.)
            post_cut_verdicts = set()
            for node_id in keep:
                if by_id[node_id]["kind"] != "verdict":
                    continue
                contract = _contract_of(node_id)
                if contract is not None and contract.get("folded_into") not in keep:
                    post_cut_verdicts.add(node_id)
            keep -= post_cut_verdicts
        copied = [row for row in rows if row["node_id"] in keep]
        # A contract whose unit is not carried was still open at the cut.
        reopened = {
            row["node_id"]
            for row in copied
            if row["kind"] == "contract" and row.get("folded_into") and row["folded_into"] not in keep
        }
        if not copied:
            return 0
        # A group whose members were only partly copied gets its deterministic summary recomputed
        # over the copied members, so the fork's re-injected ledger never names post-cut asks or
        # node ids (a pinned title is kept; its detail is recomputed).
        summaries: dict[str, tuple[str, str]] = {}
        copied_nodes = {row["node_id"]: self._ledger_node_from_row(src_session_id, row) for row in copied}
        for row in copied:
            if row["kind"] != "group":
                continue
            all_members = [r for r in rows if r.get("folded_into") == row["node_id"]]
            kept_members = [copied_nodes[r["node_id"]] for r in all_members if r["node_id"] in keep]
            if len(kept_members) != len(all_members):
                fresh = regroup_title_detail(copied_nodes[row["node_id"]], kept_members, copied_nodes)
                if fresh is not None:
                    summaries[row["node_id"]] = fresh
        # A unit travels with its contract (like a group with its members); cut mid-way it keeps its
        # title and its detail is recounted over the copied nodes.
        for row in copied:
            if row["kind"] != "unit":
                continue
            recount = recount_unit_detail(copied_nodes.values(), row["node_id"])
            if recount is not None and recount != row["detail"]:
                summaries[row["node_id"]] = (row["title"], recount)
        session.execute(
            sa.insert(nodes),
            [
                {
                    "session_id": dst_session_id,
                    "node_id": row["node_id"],
                    "parent_id": row["parent_id"],
                    "kind": row["kind"],
                    "status": (
                        "active"
                        if (row["status"] == "superseded" and row["superseded_by"] not in keep)
                        or row["node_id"] in reopened
                        else row["status"]
                    ),
                    "superseded_by": row["superseded_by"] if row["superseded_by"] in keep else None,
                    "title": summaries.get(row["node_id"], (row["title"], row["detail"]))[0],
                    "detail": summaries.get(row["node_id"], (row["title"], row["detail"]))[1],
                    "source_kind": row["source_kind"],
                    "source_ref": row["source_ref"],
                    "anchor_turn_id": row["anchor_turn_id"],
                    "anchor_message_id": row["anchor_message_id"],
                    "anchor_message_uuid": row["anchor_message_uuid"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "folded_into": None,
                    "title_pinned": bool(row.get("title_pinned") or False),
                }
                for row in copied
            ],
        )
        folds: dict[str, list[str]] = {}
        for row in copied:
            group_id = row.get("folded_into")
            if group_id is None or row["node_id"] in reopened:
                continue
            # Cannot happen given the copy rule above (a member's group is always copied).
            assert group_id in keep, f"copied ledger node {row['node_id']!r} lost its fold group {group_id!r}"
            folds.setdefault(group_id, []).append(row["node_id"])
        for group_id, member_ids in folds.items():
            session.execute(
                sa.update(nodes)
                .where(nodes.c.session_id == dst_session_id, nodes.c.node_id.in_(member_ids))
                .values(folded_into=group_id)
            )
        sessions = Session_.__table__
        session.execute(sa.update(sessions).where(sessions.c.id == dst_session_id).values(ledger_revision=len(copied)))
        return len(copied)

    # -- deterministic folding (LEDGER_ONLY.md s4.3-4.4) --

    def apply_ledger_folds(
        self,
        session_id: str,
        planner: Callable[[Sequence[LedgerNode]], LedgerFoldPlan],
    ) -> int:
        """Run ``planner`` over ALL of the session's nodes under the session lock and apply its plan.

        One transaction: lock the sessions row (``KeyError`` if unknown), read every node in ``seq``
        order (not the truncated view), ``plan = planner(nodes)``. An empty plan returns 0 with no
        write and no revision bump. Otherwise each :class:`LedgerFoldGroup` is upserted by
        ``(session_id, 'fold', source_ref)``:

        * a NEW group (only when it has ``add_members``) gets a minted node id, ``kind='group'``,
          ``status='active'``, the plan's ``parent_id`` and title/detail, and its FIRST member's
          anchor (turn, message, uuid) — so the fork copy rule carries it with its members;
        * an EXISTING group refreshes ``detail`` always and ``title`` only when not
          ``title_pinned`` (the model retitled it);
        * members are folded with ``folded_into = <group>`` only where still unfolded, not
          superseded and not themselves groups.

        Nothing is deleted or reparented. Fold inserts are exempt from
        ``MAX_LEDGER_NODES_PER_SESSION``; a leaf group whose depth (its parent's + 1) would exceed
        ``MAX_LEDGER_DEPTH`` is skipped. Bumps ``ledger_revision`` once and returns the new
        revision, or 0 when nothing changed.
        """
        nodes = SessionLedgerNode.__table__
        with self._session() as session:
            self._lock_ledger_session(session, session_id)
            rows = list(
                session.execute(sa.select(nodes).where(nodes.c.session_id == session_id).order_by(nodes.c.id))
                .mappings()
                .all()
            )
            current = [self._ledger_node_from_row(session_id, row) for row in rows]
            plan = planner(current)
            if plan.empty:
                return 0
            by_id = {row["node_id"]: row for row in rows}
            changed = False
            now = datetime.now(timezone.utc)
            for group in plan.groups:
                title = " ".join(str(group.title).split())[:MAX_LEDGER_TITLE_CHARS] or "folded steps"
                detail = str(group.detail)[:MAX_LEDGER_DETAIL_CHARS]
                existing = self._ledger_row_by_source(session, session_id, "fold", group.source_ref)
                members = [node_id for node_id in group.add_members if node_id in by_id]
                if existing is None:
                    if not members:
                        continue
                    if group.parent_id is not None:
                        if group.parent_id not in by_id:
                            continue
                        if self._ledger_depth(session, session_id, group.parent_id) + 1 > MAX_LEDGER_DEPTH:
                            continue
                    first = min((by_id[node_id] for node_id in members), key=lambda row: int(row["id"]))
                    group_id = self._mint_ledger_node_id(session, session_id)
                    session.execute(
                        sa.insert(nodes).values(
                            session_id=session_id,
                            node_id=group_id,
                            parent_id=group.parent_id,
                            kind="group",
                            status="active",
                            superseded_by=None,
                            title=title,
                            detail=detail,
                            source_kind="fold",
                            source_ref=group.source_ref,
                            anchor_turn_id=first["anchor_turn_id"],
                            anchor_message_id=first["anchor_message_id"],
                            anchor_message_uuid=first["anchor_message_uuid"],
                            created_at=now,
                            updated_at=now,
                            folded_into=None,
                            title_pinned=False,
                        )
                    )
                    changed = True
                else:
                    group_id = existing["node_id"]
                    updates: dict[str, Any] = {}
                    if existing["detail"] != detail:
                        updates["detail"] = detail
                    if not existing["title_pinned"] and existing["title"] != title:
                        updates["title"] = title
                    if updates:
                        session.execute(
                            sa.update(nodes)
                            .where(nodes.c.session_id == session_id, nodes.c.node_id == group_id)
                            .values(**updates, updated_at=now)
                        )
                        changed = True
                if members:
                    result = session.execute(
                        sa.update(nodes)
                        .where(
                            nodes.c.session_id == session_id,
                            nodes.c.node_id.in_(members),
                            nodes.c.node_id != group_id,
                            nodes.c.folded_into.is_(None),
                            nodes.c.status != "superseded",
                            nodes.c.kind.notin_(COLLAPSED_LEDGER_KINDS),
                            nodes.c.kind != "contract",
                        )
                        .values(folded_into=group_id)
                    )
                    if int(result.rowcount or 0) > 0:
                        changed = True
            if not changed:
                return 0
            return self._bump_ledger_revision(session, session_id)

    def ledger_existing_source_refs(self, session_id: str, source_kind: str, refs: Sequence[str]) -> set[str]:
        """The subset of ``refs`` already recorded as ``(source_kind, source_ref)`` in this ledger.

        The workspace file scan's "is this file new?" read (``source_kind='file'``). Read-only;
        an unknown session simply has no refs.
        """
        wanted = sorted({str(ref) for ref in refs if ref})
        if not wanted:
            return set()
        nodes = SessionLedgerNode.__table__
        found: set[str] = set()
        with self._session() as session:
            for start in range(0, len(wanted), 500):
                chunk = wanted[start : start + 500]
                found.update(
                    str(value)
                    for value in session.execute(
                        sa.select(nodes.c.source_ref).where(
                            nodes.c.session_id == session_id,
                            nodes.c.source_kind == source_kind,
                            nodes.c.source_ref.in_(chunk),
                        )
                    ).scalars()
                )
        return found

    # -- contract units (ledger v2; docs/plans/LEDGER_V2_PLAN.md s3.9) --

    @staticmethod
    def _require_ledger_session(session: Session, session_id: str) -> None:
        """``KeyError`` for an unknown session (a read-only check, no row lock)."""
        sessions = Session_.__table__
        if session.execute(sa.select(sessions.c.id).where(sessions.c.id == session_id)).first() is None:
            raise KeyError(f"no session {session_id!r}")

    def _ledger_nodes_in_session(self, session: Session, session_id: str) -> list[LedgerNode]:
        """Every node of the session in ``seq`` order (not the truncated view)."""
        nodes = SessionLedgerNode.__table__
        rows = session.execute(sa.select(nodes).where(nodes.c.session_id == session_id).order_by(nodes.c.id)).mappings()
        return [self._ledger_node_from_row(session_id, row) for row in rows]

    def get_ledger_unit_state(self, session_id: str) -> LedgerUnitState:
        """The unit state machine's input (:func:`compute_ledger_unit_state` over every node).
        ``KeyError`` for an unknown session."""
        with self._session() as session:
            self._require_ledger_session(session, session_id)
            return compute_ledger_unit_state(self._ledger_nodes_in_session(session, session_id))

    def apply_ledger_unit_plan(self, session_id: str, plan: LedgerUnitPlan) -> LedgerUnitApplied:
        """Apply one envelope's :class:`LedgerUnitPlan` in ONE transaction under the session lock.

        Ordered steps: (1) ``resolve_question_ids`` -> ``resolved`` (unknown, non-question or
        non-active ids are skipped silently); (2) ``close_contract_id`` -> the contract is resolved,
        a ``unit`` node is inserted (``source_kind='fold'``, ``source_ref='unit:<contract_id>'``,
        the contract's title and anchor) and the contract is folded into it; (3) ``open_contract``
        -> contract + criteria version v1 + criterion nodes; (4) ``refine`` -> a new criteria
        version and criterion children, the previously active version AND its active criteria
        marked superseded by the new version (append-only, never edited in place); (5) ``attach`` ->
        one node under ``parent_contract_id`` (or a root ``question``).

        Idempotent through the section 3.3 source_refs (``env:<base_ref>:…``, ``unit:<id>``): a
        re-applied plan writes nothing and returns the existing ids. ``ledger_revision`` is bumped
        once when anything was written. Raises ``KeyError`` (unknown session) and
        :class:`LedgerError` for bad ids (``unknown_node`` / ``unknown_parent`` / ``invalid_request``);
        a raise rolls the whole plan back.
        """
        nodes_t = SessionLedgerNode.__table__
        base = plan.base_ref
        written = 0
        closed_unit_id: str | None = None
        opened_contract_id: str | None = None
        with self._session() as session:
            self._lock_ledger_session(session, session_id)
            now = datetime.now(timezone.utc)

            def insert(
                kind: str,
                title: str,
                detail: str,
                parent_id: str | None,
                source_kind: str,
                source_ref: str,
                *,
                anchor: tuple[int | None, int | None, str | None] | None = None,
                capped: bool = True,
            ) -> LedgerNode:
                nonlocal written
                turn, message, uuid = (
                    anchor if anchor is not None else (plan.anchor_turn_id, plan.anchor_message_id, None)
                )
                req = LedgerNodeCreate(
                    kind=kind,  # type: ignore[arg-type]
                    title=title,
                    detail=detail[:MAX_LEDGER_DETAIL_CHARS],
                    parent_id=parent_id,
                    source_kind=source_kind,  # type: ignore[arg-type]
                    source_ref=source_ref,
                    anchor_turn_id=turn,
                    anchor_message_id=message,
                    anchor_message_uuid=uuid,
                )
                node, created = self._insert_ledger_node_in_session(session, session_id, req, bump=False, capped=capped)
                if created:
                    written += 1
                return node

            def contract_row(contract_id: str) -> Mapping[str, Any]:
                row = self._ledger_row(session, session_id, contract_id)
                if row is None:
                    raise LedgerError("unknown_node", f"node {contract_id!r} is not in this session's ledger")
                if row["kind"] != "contract":
                    raise LedgerError("invalid_request", f"node {contract_id!r} is not a contract")
                return row

            def add_criteria(version_id: str, items: tuple[str, ...]) -> None:
                for i, item in enumerate(items):
                    insert(
                        "criterion",
                        criterion_title(item) or f"Criterion {i + 1}",
                        item,
                        version_id,
                        "envelope",
                        f"env:{base}:criterion:{i}",
                    )

            # 1. a user message answers the open questions
            for question_id in plan.resolve_question_ids:
                row = self._ledger_row(session, session_id, question_id)
                if row is None or row["kind"] != "question" or row["status"] != "active":
                    continue
                session.execute(
                    sa.update(nodes_t)
                    .where(nodes_t.c.session_id == session_id, nodes_t.c.node_id == question_id)
                    .values(status="resolved", updated_at=now)
                )
                written += 1

            # 2. switch-over: close + collapse the previous unit
            if plan.close_contract_id is not None:
                cid = plan.close_contract_id
                contract = contract_row(cid)
                existing = self._ledger_row_by_source(session, session_id, "fold", f"unit:{cid}")
                if existing is not None:
                    closed_unit_id = str(existing["node_id"])
                else:
                    if contract["status"] == "superseded" or contract["folded_into"] is not None:
                        raise LedgerError("invalid_request", f"contract {cid!r} is not open")
                    current = self._ledger_nodes_in_session(session, session_id)
                    results = sum(
                        1 for n in current if n.kind == "result" and n.parent_id == cid and n.status == "active"
                    )
                    # Anchored at the switch-over (this plan's anchor), not the contract's opening:
                    # the fork copy carries the unit only when the cut is after it closed.
                    unit = insert(
                        "unit",
                        contract["title"],
                        unit_detail(len(unit_criteria(current, cid)), results),
                        None,
                        "fold",
                        f"unit:{cid}",
                        capped=False,
                    )
                    closed_unit_id = unit.node_id
                    session.execute(
                        sa.update(nodes_t)
                        .where(nodes_t.c.session_id == session_id, nodes_t.c.node_id == cid)
                        .values(status="resolved", folded_into=unit.node_id, updated_at=now)
                    )
                    written += 1

            # 3. open a new unit
            if plan.open_contract is not None:
                draft = plan.open_contract
                ref = f"env:{base}:contract"
                existing = self._ledger_row_by_source(session, session_id, "envelope", ref)
                if existing is not None:
                    opened_contract_id = str(existing["node_id"])
                else:
                    title = ledger_title(draft.title) or "Contract"
                    contract_node = insert("contract", title, draft.detail, None, "envelope", ref)
                    opened_contract_id = contract_node.node_id
                    items = criteria_items(draft.criteria)
                    version = insert(
                        "criteria",
                        criteria_version_title(1),
                        "\n".join(items),
                        contract_node.node_id,
                        "envelope",
                        f"env:{base}:criteria",
                    )
                    add_criteria(version.node_id, items)

            # 4. refine the open unit's criteria (append-only)
            if plan.refine is not None:
                draft_r = plan.refine
                contract_row(draft_r.contract_id)
                ref = f"env:{base}:criteria"
                if self._ledger_row_by_source(session, session_id, "envelope", ref) is None:
                    current = self._ledger_nodes_in_session(session, session_id)
                    versions = [n for n in current if n.kind == "criteria" and n.parent_id == draft_r.contract_id]
                    old_active = [n for n in versions if n.status == "active"]
                    number = draft_r.version if draft_r.version >= 1 else len(versions) + 1
                    items = criteria_items(draft_r.criteria)
                    version = insert(
                        "criteria",
                        criteria_version_title(number),
                        "\n".join(items),
                        draft_r.contract_id,
                        "envelope",
                        ref,
                    )
                    old_ids = {n.node_id for n in old_active}
                    stale = old_ids | {
                        n.node_id
                        for n in current
                        if n.kind == "criterion" and n.status == "active" and n.parent_id in old_ids
                    }
                    if stale:
                        session.execute(
                            sa.update(nodes_t)
                            .where(nodes_t.c.session_id == session_id, nodes_t.c.node_id.in_(sorted(stale)))
                            .values(status="superseded", superseded_by=version.node_id, updated_at=now)
                        )
                        written += 1
                    add_criteria(version.node_id, items)

            # 5. attach a result-like node (or a standalone question)
            if plan.attach is not None:
                draft_a = plan.attach
                parent = draft_a.parent_contract_id
                if parent is None and draft_a.kind != "question":
                    raise LedgerError("invalid_request", f"a {draft_a.kind} attaches under an open contract")
                if parent is not None:
                    row = self._ledger_row(session, session_id, parent)
                    if row is None:
                        raise LedgerError("unknown_parent", f"parent node {parent!r} is not in this session's ledger")
                    if row["kind"] != "contract":
                        raise LedgerError("invalid_request", f"node {parent!r} is not a contract")
                insert(
                    draft_a.kind,
                    ledger_title(draft_a.title) or draft_a.kind.replace("_", " "),
                    draft_a.detail,
                    parent,
                    "envelope",
                    f"env:{base}:{draft_a.kind}",
                )

            if written:
                self._bump_ledger_revision(session, session_id)
        return LedgerUnitApplied(closed_unit_id=closed_unit_id, opened_contract_id=opened_contract_id, written=written)

    def add_ledger_verdicts(self, session_id: str, verdicts: Sequence[LedgerVerdictCreate]) -> int:
        """Append verdict nodes (``kind='verdict'``, ``source_kind='check'``) under criteria, in one
        transaction. Idempotent on ``verdict:<criterion_id>:<pass>``; an id that is not a
        ``criterion`` of this session is skipped. The verdict carries its unit's anchor (the
        switch-over that closed the unit; the criterion's when no unit is found), so a fork cut
        before the unit closed does not copy it. Bumps the revision once; returns how many were
        written."""
        if not verdicts:
            return 0
        written = 0
        with self._session() as session:
            self._lock_ledger_session(session, session_id)
            for item in verdicts:
                row = self._ledger_row(session, session_id, item.criterion_id)
                if row is None or row["kind"] != "criterion":
                    continue
                anchor_row = self._ledger_unit_row_of(session, session_id, row) or row
                req = LedgerNodeCreate(
                    kind="verdict",
                    title=item.verdict,
                    detail=str(item.reason or "")[:MAX_LEDGER_DETAIL_CHARS],
                    parent_id=item.criterion_id,
                    source_kind="check",
                    source_ref=(
                        f"verdict:{item.criterion_id}:{item.round}:{item.pass_}"
                        if item.round
                        else f"verdict:{item.criterion_id}:{item.pass_}"
                    ),
                    anchor_turn_id=anchor_row["anchor_turn_id"],
                    anchor_message_id=anchor_row["anchor_message_id"],
                    anchor_message_uuid=anchor_row["anchor_message_uuid"],
                )
                _node, created = self._insert_ledger_node_in_session(session, session_id, req, bump=False, capped=False)
                written += int(created)
            if written:
                self._bump_ledger_revision(session, session_id)
        return written

    def _ledger_unit_row_of(
        self, session: Session, session_id: str, criterion: Mapping[str, Any]
    ) -> Mapping[str, Any] | None:
        """The ``unit`` row a criterion's contract is folded into (criterion -> criteria version ->
        contract -> unit), or ``None`` while the contract is open."""
        current: Mapping[str, Any] | None = criterion
        for _ in range(MAX_LEDGER_DEPTH + 1):
            if current is None:
                return None
            if current["kind"] == "contract":
                unit_id = current.get("folded_into")
                return self._ledger_row(session, session_id, unit_id) if unit_id else None
            parent = current["parent_id"]
            current = self._ledger_row(session, session_id, parent) if parent else None
        return None

    def ledger_unit_check_input(self, session_id: str, unit_id: str) -> LedgerUnitCheckInput:
        """What the contract checker judges for one closed unit (see
        :func:`build_unit_check_input`). Raises ``KeyError`` (unknown session) or
        :class:`LedgerError` ``unknown_node`` (not a unit or contract of this session)."""
        with self._session() as session:
            self._require_ledger_session(session, session_id)
            nodes = self._ledger_nodes_in_session(session, session_id)
        check = build_unit_check_input(nodes, session_id=session_id, unit_id=unit_id)
        if check is None:
            raise LedgerError("unknown_node", f"node {unit_id!r} is not a unit of this session's ledger")
        return check

    def ledger_unit_progress(self, session_id: str) -> tuple[int, int]:
        """``(met, total)`` of the session's open contract unit (:func:`open_unit_progress`); ``(0, 0)``
        with no open unit or an unknown session."""
        with self._session() as session:
            return open_unit_progress(self._ledger_nodes_in_session(session, session_id))

    def ledger_units_pending_check(self, session_id: str) -> list[str]:
        """Unit ids with an active criterion still lacking an ``llm`` or ``skip`` verdict (the
        checker's restart sweep). An unknown session has none."""
        with self._session() as session:
            return units_pending_check(self._ledger_nodes_in_session(session, session_id))


def get_state_db(config: ScigentConfig | None = None) -> StateDB:
    """Return the process-wide StateDB singleton, creating it on first call."""
    global _DB_SINGLETON
    with _DB_LOCK:
        if _DB_SINGLETON is None:
            cfg = config or ScigentConfig.from_env()
            cfg.ensure_home()
            _DB_SINGLETON = StateDB()
        return _DB_SINGLETON


def _reset_singleton_for_tests() -> None:
    """Test-only escape hatch — drop the cached DB so a new path is used.

    Also clears the partition-id cache: the new DB's user/project ids may differ
    from the prior one's, so cached (user, project) → (id, id) entries are stale.

    SOFT-2217: disposes the outgoing StateDB's engine before nulling the singleton.
    Every StateDB owns its own engine (make_engine — not the get_engine singleton)
    with a QueuePool of up to 15 connections; without an explicit dispose here, the
    pool leaked across every tmp_scigent_home teardown until PG hit "too many clients".
    """
    global _DB_SINGLETON
    with _DB_LOCK:
        outgoing = _DB_SINGLETON
        _DB_SINGLETON = None
    if outgoing is not None:
        try:
            outgoing.close()
        except Exception:  # noqa: BLE001 — teardown must never mask the real test result
            pass
    from scigent import invalidate_ids

    invalidate_ids()


__all__ = ["StateDB", "get_state_db"]

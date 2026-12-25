"""k3 — the in-memory ``ProjectToolCache`` + its per-project registry + singleton accessor (SOFT-1720).

The runtime face of epic k's tool-result cache. One :class:`ProjectToolCache` per ``(user, project)``
partition holds a bounded LRU of :class:`CacheEntry` in memory and mirrors every put durably to the
``tool_result_cache`` / ``tool_result_nodes`` tables (via the k1 ``StateDB`` helpers). The registry is a
second, smaller bounded LRU over the caches themselves (one cache per hot project), and the module-level
singleton accessor + ``_reset_singleton_for_tests`` mirror the ``get_state_db`` idiom exactly.

Two distinct get paths:

* :meth:`ProjectToolCache.get` — the **dedup** get. Hash ``(uid, pid, tool_name, params)``, then CONFIRM
  the stored ``tool_name`` + ``params`` actually match (the hash is truncated git-style, so confirm guards
  a truncation collision). A hit bumps recency (sliding TTL) + the hit counter and returns the entry so the
  caller can skip re-executing the tool; a miss returns ``None`` and the caller executes + :meth:`put`.
* :meth:`ProjectToolCache.get_by_key` — the **expansion** resolver (k8). No name/params confirm — a caller
  only ever learns a call key by already holding it — so it resolves purely by key, with a partition-scoped
  DB fallback (``get_tool_cache_row``) that rehydrates a metadata-only entry when the process was restarted.

The stub-tree construction lives behind the DRIVER seam (``scigent.tool_cache.driver.build_tree``), imported
LAZILY inside :meth:`put` (or injected at construction) so this module imports even before ``driver.py``
exists and so tests can drive the cache track in isolation with a trivial fake builder.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from scigent import resolve_ids
from scigent.config import ScigentConfig
from scigent.state.db import StateDB, get_state_db
from scigent.tool_cache._canonical import canonical_default, canonical_json
from scigent.tool_cache.authority import (
    AUTHORITY_KEY_SCHEMA_VERSION,
    ToolAuthority,
    exposure_policy_digest,
)
from scigent.tool_cache.drill_history import DrillHistory

# Alias the driver's canonical build-depth cap so the two can't drift (driver is a leaf module — no cycle).
from scigent.tool_cache.driver import _MAX_DEPTH as _MAX_DRILL_DEPTH

logger = logging.getLogger(__name__)

# How many levels below the top stub the async prefetch materializes on a fresh put — mirrors
# ``driver.PREFETCH_AHEAD`` (kept here too so an injected fake builder path needn't import the driver).
_PREFETCH_AHEAD = 2

# Max concurrent daemons draining the ``schedule_advance*`` queue. The routine "stay-ahead" maturations
# ride a BOUNDED POOL, not one daemon per call (which is the O(keys × holes) swarm under an 8-wide expand
# pool) and not a single serial consumer (which would bottleneck a burst behind one build+persist). Up to
# this many dedicated workers drain the shared queue in parallel; excess work simply waits in the queue.
# Fixed cap → the advance fan-out can never exceed this many threads, however large the batch.
_ADVANCE_MAX_WORKERS = 4

# SOFT-2368: a cache entry with no recorded authority is NEVER served for dedup.
#
# ``tool_result_cache`` has no authority column, so an entry rehydrated by :meth:`warm` after a restart
# carries ``authority is None`` and there is nothing to confirm against. An earlier version of this fix
# accepted such rows whenever ``hash_chars`` was "wide enough" (>= 8), reasoning that a 32-bit collision
# is implausible against a 512-entry cache. The diff review's verification round refuted that: the entry
# cap does not constrain an OFFLINE chosen-parameter search — an attacker iterates parameters until two
# authorities collide and only the final colliding row has to be resident. A width floor is risk
# reduction, not an invariant, and this is a security boundary, so it fails closed instead.
#
# The cost is real and bounded: cross-restart dedup is disabled until the authority is persisted
# (SOFT-2376), so the first call to each (tool, args, authority) after a process start re-executes.
# Everything else is unaffected — rows still persist, the drill path still resolves, TTL still applies.

# The builder seam — the driver's ``build_subtree``:
#   (content, *, cache_key, base_budget, hash_chars, start_depth, ahead)
#     -> (root_key, nodes, frontier)
# where each node = {"key", "cache_key", "value", "children"} and frontier = [(node_key, depth), ...]
# for the window-edge nodes that can still be drilled further.
Builder = Callable[..., "tuple[str, list[dict], list[tuple[str, int]]]"]


def _now_iso() -> str:
    """Wall-clock ``now`` as a UTC ``YYYY-MM-DD HH:MM:SS`` string (whole seconds).

    The DB stamps ``last_accessed`` via PG's ``CURRENT_TIMESTAMP`` cast to VARCHAR (same format);
    the in-memory sliding-TTL bump uses this so the two clocks agree — same zone, same ``' '``
    separator, same second-granularity — and an entry's in-mem recency lines up with what a
    subsequent warm-load would read back.
    """
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _stale_before(ttl_seconds: int) -> str:
    """The ``last_accessed`` cutoff for the sliding TTL: a row is EXPIRED iff ``last_accessed <=`` this.

    UTC whole-second string in the same format as :func:`_now_iso`, so a lexicographic string compare is a
    correct time compare — and it mirrors the DB's ``datetime('now', '-ttl seconds')`` gate that
    ``warm_tool_cache`` / ``sweep_expired_tool_cache`` use, so in-process expiry agrees with the disk gates.
    """
    return (datetime.now(timezone.utc) - timedelta(seconds=ttl_seconds)).strftime("%Y-%m-%d %H:%M:%S")


# SOFT-2368: the canonical encoder moved to ``scigent.tool_cache._canonical`` so
# ``scigent.tool_cache.authority`` can hash a manifest projection without importing this module — which now
# needs :class:`ToolAuthority` for its own signatures. Re-exported under the original private names: the
# row-serialization call sites below are unchanged, and several tests import ``_canonical_json`` from here.
_canonical_default = canonical_default
_canonical_json = canonical_json


@dataclass
class CacheEntry:
    """One cached tool call: its identity, the built stub-tree nodes, and its recency/hit stats.

    The **root node reuses** ``key`` (root-key simplification), so there is no separate root pointer — the
    top stub is ``nodes[key]``.

    ``nodes`` is the in-memory-only extra kept after a live :meth:`ProjectToolCache.put`: the built window
    of the tree as a flat ``node_key -> content`` dict (``content`` is the node's ``value`` — a stub with
    inline ``<hash>`` markers for an interior node, or verbatim text for a frontier/leaf), paired with
    ``node_children`` (the explicit child-edge list per node). The node tree is the SOLE source of the cached
    (SANITIZED) result — k3 dropped the redundant ``full_result`` copy, and the caller now sanitizes the
    result before caching it (Stage 1, sanitize@ingest); the byte-exact whole SANITIZED result is rebuilt on
    demand from ``nodes`` + ``node_children`` via :func:`~scigent.tool_cache.driver.reconstruct`
    (:func:`~scigent.tool_cache.reconstruct_raw`).
    A DB-rehydrated entry (:meth:`ProjectToolCache.get_by_key` fallback) leaves ``nodes`` ``None`` and carries
    only the metadata row's fields — its tree nodes are fetched lazily from disk by k8's expand path.

    ``frontier`` maps ``node_key -> depth`` for the window-edge nodes that are stored verbatim (the
    already-sanitized elided span) but still have structure to reveal (drillable further) — the "remember
    what can be recursed on" set. It's tracked
    in-memory only (the k1 node schema has no such flag); after a cold DB rehydrate it is ``None`` and a
    node's drillability is recomputed on drill by re-``split``-ting its value at its (walk-known) depth.
    """

    key: str
    tool_name: str
    params: dict
    nodes: dict[str, str] | None  # node_key -> content (value); the root is nodes[key]
    last_accessed: str
    cache_hit_count: int = 0
    # SOFT-2368: the canonical ToolAuthority TOKEN this entry was produced under — a string, so it
    # survives persistence and compares identically after a restart. :meth:`ProjectToolCache.get` confirms
    # on it unconditionally: without that leg the confirm would be strictly weaker than the key once
    # authority is a key component, and a truncated-hash collision spanning two authorities would serve
    # across the boundary. Persisted to ``tool_result_cache.authority`` and restored by :meth:`warm`, so
    # the guarantee holds across processes; ``None`` (a pre-migration row) can never match and therefore
    # fails closed.
    authority: str | None = None
    frontier: dict[str, int] | None = None
    # node_key -> ordered child node keys, kept in LOCKSTEP with ``nodes`` (the DB carries this as the
    # ``children`` edge list; RAM used to drop it). This is the EXPLICIT leaf-vs-interior signal: an
    # interior node has a non-empty list, a leaf/frontier has ``[]``. Render/reconstruct read it instead of
    # re-deriving structure from value bytes (``child_keys``), which mis-parses a lone ``\x1e`` in a raw
    # leaf/frontier value. ``None`` on a metadata-only rehydrate (mirrors ``nodes``).
    node_children: dict[str, list[str]] | None = None
    # Byte length of the whole raw result (set at put). The only thing the telemetry path needs off the raw
    # (the ``tokens_saved`` metric = ``raw_len // 4``): the served ToolEvent now carries the RETURNED text
    # 1:1, not the raw, so the raw never leaves the cache — this is the cheap size handle instead.
    raw_len: int = 0
    # Knee-scaled base selected from the whole result at put. Every resumed build must use this exact base
    # or its depth schedule can mint different values/children under the same content-addressed node keys.
    # Persisted with the call metadata; ``None`` is a legacy/injected-builder fallback to ``_base_budget``.
    effective_base_budget: int | None = None
    # Bumped on every advance_frontier merge; the async prefetch captures it before building and skips
    # its full-overwrite promote if it changed meanwhile (an advance landed a deeper window in-flight).
    gen: int = 0
    # Ingest-time content-guard attributes (Stage 1, sanitize@ingest), carried so the serve point can
    # re-attach them to the ``<untrusted_tool_output>`` envelope (Stage 2, envelope@serve) WITHOUT
    # re-scanning the already-sanitized cached bytes. In-memory serve-annotation hints only — NOT
    # persisted; a cold DB-rehydrated / warm entry defaults to ``()`` / ``False`` (harmless: the cached
    # content is already sanitized, so the envelope just omits the flagged_patterns/truncated attrs).
    guard_findings: tuple = ()
    guard_truncated: bool = False
    # F3 one-way latch: ``False`` until this entry's node tree is durably on disk. A fresh put's tree is
    # persisted by the ASYNC prefetch (the sole node writer for a put); until that commits, a close-flush
    # must NOT stamp a metadata-only row for this key (a nodes-less "phantom" that warm later loads as a
    # silent cross-session dedup MISS). Set True only where the tree is (or is being made) durable: on a
    # prefetch commit, on a warm rehydrate (on-disk by definition), and on a get_by_key DB-fallback
    # rehydrate. ``snapshot_for_flush`` routes on it — durable → upsert, failed-persist → salvage,
    # in-flight → skip (the prefetch's own put_tool_call, awaited at close_all, lands the full row).
    durable: bool = False


class ProjectToolCache:
    """A bounded per-project LRU of :class:`CacheEntry`, write-through to the durable cache tables.

    All state mutation happens under ``self._lock`` (an ``RLock``, so a method may call another). The cache
    is scoped to one ``(user_id_int, project_id_int)`` partition; the cache key folds those ids in so a key
    is globally unique in the shared table AND a different partition can never resolve another's entry.
    """

    def __init__(
        self,
        user_id_int: int,
        project_id_int: int,
        *,
        state_db: StateDB,
        max_entries: int,
        hash_chars: int,
        ttl_seconds: int,
        base_budget: int,
        builder: Builder | None = None,
        drill_history: bool = True,
    ) -> None:
        self._uid = user_id_int
        self._pid = project_id_int
        self._state_db = state_db
        self._max_entries = max_entries
        self._hash_chars = hash_chars
        self._ttl_seconds = ttl_seconds
        self._base_budget = base_budget
        # Session-scoped drill history. RAM only, never persisted. Lets `put` skip stubbing for a
        # (session, tool) this session has already shown it always drills — the one signal measured to
        # move the drill rate (-54% drills for +9% context at threshold 0.5; the session prior's lift is
        # +23pp against the global prior's +11pp). It lives on the partition cache because that is what
        # both seams already resolve; the SESSION is part of the history key, so one partition cache
        # serving several sessions never mixes their signals.
        # ``drill_history=False`` (config kill switch ``SCIGENT_TOOL_STUB_DRILL_HISTORY=0``) leaves this
        # None, and ``serve_view``'s existing "no history → render the stub" branch is then the whole
        # disabled path — no second code path to keep in step with the enabled one.
        self._drill_history = DrillHistory() if drill_history else None
        # None → resolve the real driver lazily inside put (never import driver.py at module top-level).
        self._builder = builder
        self._entries: OrderedDict[str, CacheEntry] = OrderedDict()
        # key -> in-flight-write ref-count: a pinned key is never evicted while its durable write is in
        # flight (the async prefetch/persist). Ref-counted so concurrent puts of one key pin correctly.
        self._pinned: dict[str, int] = {}
        # Keys this cache has genuinely EVICTED (LRU/over-cap drops) since its last flush — the EXACT set
        # a flush is authorized to prune on disk (captured-and-cleared in snapshot_for_flush). Never a
        # process-local cache's "everything I don't hold": a stale/partial cache must never delete a peer's
        # rows or wipe an earlier session's rows (SOFT-1722 root-cause-A cluster). Value is the entry's
        # ``last_accessed`` AT EVICTION time — the flush DELETE re-guards on it (delete K only if its on-disk
        # recency still matches, i.e. wasn't refreshed by a re-put/peer-warm in the snapshot→DELETE window;
        # SOFT-1722 F2 flush-side race, mirrors the sweep's cutoff re-guard).
        self._evicted: dict[str, str] = {}
        # True once warm() has fully loaded this partition's live membership without raising. A not-fully-
        # loaded cache (fresh, or a warm that failed partway) must never authorize deletes on flush.
        self._loaded: bool = False
        self._lock = threading.RLock()
        # Async frontier-advance work queue drained by a BOUNDED POOL of up to ``_ADVANCE_MAX_WORKERS``
        # dedicated daemons (bounds the expand-time bg fan-out to a fixed thread cap rather than one daemon
        # per schedule_advance* call, while still allowing parallel drains). Items are ``(key, node_key,
        # ahead)``; ``_advance_workers`` counts the live drain daemons. Both guarded by ``self._lock`` — the
        # atomicity of the enqueue-then-spawn vs. the drain empty-check-decrement is what closes the
        # lost-wakeup window and keeps the live-worker count from ever exceeding the cap (see
        # :meth:`_advance_drain`).
        self._advance_queue: list[tuple[str, str, int | None]] = []
        self._advance_workers: int = 0

    # ---------- key derivation ----------

    def key_for(self, tool_name: str, params: Mapping, *, authority: ToolAuthority) -> str:
        """The partition- AND authority-scoped cache key: a truncated sha256 over
        ``[schema_version, uid, pid, authority, tool_name, params]``.

        Folding ``(uid, pid)`` into the hashed tuple gives cross-project isolation for free — the same
        ``(tool_name, params)`` in two projects mints two distinct keys — and keeps the key globally unique
        in the shared ``tool_result_cache`` table. Truncated git-style to ``hash_chars``; the hash-then-
        confirm step in :meth:`get` guards the (rare) truncation collision, so a short key is safe.

        ``authority`` (SOFT-2368) extends that isolation to the **authorization** axis. A cache HIT skips
        ``spec.func`` entirely, so without this component any tool whose output depends on the caller's
        role or persona leaked across that boundary inside one partition; the sole defence was a per-tool
        ``volatile=True``, an opt-out defaulting to cacheable. It is **keyword-only and required, with no
        default**: a default of "the ambient authority" would be fail-ambient rather than fail-closed, and
        a new seam that omits it must not silently mint an authority-blind key.

        The schema version is folded INSIDE the payload rather than prefixed onto the digest —
        ``_GUARD_SERVED_RE`` in :mod:`scigent.tool_cache.expand` matches hex only, so a ``v2:`` prefix would
        silently break k6 transcript compaction. Bump it to invalidate every row without a purge migration.
        """
        payload = _canonical_json(
            [
                AUTHORITY_KEY_SCHEMA_VERSION,
                exposure_policy_digest(),
                self._uid,
                self._pid,
                authority.canonical(),
                tool_name,
                dict(params),
            ]
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[: self._hash_chars]

    # ---------- reads ----------

    def get(self, tool_name: str, params: Mapping, *, authority: ToolAuthority) -> CacheEntry | None:
        """The **dedup** get: derive the key from (name, params, authority), LRU-hit it, CONFIRM
        name+params+authority, then bump recency + hits. Self-computes the key (symmetric with
        :meth:`put`) — the caller passes only the call identity, never a precomputed key.

        Hash-then-confirm: the key is a TRUNCATED hash, so an LRU hit is only a real hit if the stored
        ``tool_name``, ``params`` AND ``authority`` match the args — a truncated-hash collision (two
        different calls mapping to the same short key) fails confirm and is treated as a miss (``None``),
        so the caller re-executes rather than serving the wrong result. A real hit slides the TTL
        (``last_accessed`` → now, in-mem), increments ``cache_hit_count``, promotes the entry to MRU, and
        returns it. A miss returns ``None`` (caller executes + :meth:`put`). (Deref-by-key — the k8 expand
        path — is :meth:`get_by_key`.)

        The authority leg of the confirm is not redundant with the key (SOFT-2368). Once authority is a key
        component, a confirm on name+params alone is **strictly weaker than the key**: a truncated-hash
        collision spanning two authorities would confirm and serve across the boundary. That is not
        hypothetical at every setting — ``tool_cache_hash_chars`` is a valid config down to 1 hex char
        (pinned by ``tests/test_config.py``), where collisions are routine rather than astronomical.

        **STALE PARAGRAPH BELOW — SOFT-2368 landed and REVERSED it (kept as a warning).** As of SOFT-2368
        ``tool_result_cache`` HAS an ``authority`` column and :meth:`warm` restores it (see ``warm`` below,
        "so get()'s confirm is unconditional across a restart too"), and migration ``d48682a27854`` purged
        the pre-authority rows. So a warmed entry now DOES satisfy the authority leg and IS served across a
        restart — cross-restart dedup is LIVE, not the "MISS" the next paragraph claims. Anything that needs
        per-process freshness therefore cannot rely on a warm row missing; it must add its own epoch/nonce to
        the key. (This exact stale claim misled SOFT-2516, which assumed warm rows miss.) Do not trust the
        paragraph below:

        [HISTORICAL] A warm entry can never satisfy the authority leg, and is therefore never served.
        ``tool_result_cache`` has no authority column, so an entry rehydrated by :meth:`warm` after a
        restart carries ``authority is None`` with nothing to confirm against. It is a MISS. Restoring
        cross-restart dedup means persisting the authority, which is SOFT-2376 (now DONE via SOFT-2368).
        """
        key = self.key_for(tool_name, params, authority=authority)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            # Confirm identity — guards a git-style truncation collision, across authority as well as args.
            if entry.tool_name != tool_name or entry.params != dict(params):
                return None
            if entry.authority != authority.token():
                # Covers both the mismatch AND the ``authority is None`` warm row: an entry that cannot
                # prove which authority produced it is a MISS, at any key width (see the module comment
                # on why a width floor was rejected).
                return None
            # A content-less rehydrate/warm entry (nodes is None — get_by_key's DB fallback or a k5 warm)
            # has no window to serve for dedup; treat it as a MISS so the caller re-executes + re-puts.
            # (nodes and the sanitized result are populated together at put, so nodes-None == the old
            # full_result-None.)
            if entry.nodes is None:
                return None
            # Sliding-TTL gate (mirrors get_by_key): an entry EXPIRES iff last_accessed <= now - ttl. Without
            # this a resident-and-hot entry renews its own TTL on every hit and never expires. Drop it and
            # treat as a MISS so the caller re-executes + re-puts, matching warm/sweep's disk gate.
            if entry.last_accessed <= _stale_before(self._ttl_seconds):
                del self._entries[key]
                return None
            entry.last_accessed = _now_iso()  # slide the TTL (in-mem; persisted at flush by k5)
            entry.cache_hit_count += 1
            self._entries.move_to_end(key)
            return entry

    def get_by_key(self, key: str) -> CacheEntry | None:
        """The **expansion** resolver (k8): resolve by key alone, with a partition-scoped DB fallback.

        No name/params confirm — a caller only learns a call key by already owning it (it walks from a root
        it holds), so the key itself is the capability. An LRU hit promotes to MRU and returns. A miss falls
        back to ``get_tool_cache_row(key, uid, pid)`` (partition-scoped, so a foreign key can't read across
        partitions); a returned row is rehydrated into a metadata-only :class:`CacheEntry` (``params`` is
        stored as JSON text → ``json.loads``; ``nodes`` stays ``None`` — the tree nodes are
        fetched lazily from disk by k8, keyed from the root which IS this ``key``; ``frontier`` is ``None``,
        recomputed on drill) and inserted into the LRU. A key that's gone from disk — or whose row is EXPIRED
        (``last_accessed <= now - ttl``, still awaiting the sweep) — returns ``None`` (the row read is pure /
        TTL-agnostic, so the sliding-TTL gate is applied here, matching warm/sweep).

        LOCK DISCIPLINE — the DB SELECT runs OUTSIDE ``self._lock``. Holding the RLock across the Postgres
        round-trip would serialize every cache op (get/put/advance/evict — they all take this one lock)
        behind a network read, stalling the event loop under contended PG. So: (1) a first, lock-held peek
        of the in-mem registry (fast common path — a warm hit never touches the DB); (2) on a miss, DROP the
        lock and do the pure DB read + TTL gate + entry build with no lock held; (3) re-acquire the lock only
        to publish. Step 3 DOUBLE-CHECKS ``_entries`` first: while we were reading the DB, another thread may
        have resolved and published this same key (get_by_key/warm/put all race on it). If so we keep the
        already-published entry (promote it to MRU) and DISCARD our freshly-built rehydrate — this avoids
        clobbering a richer live entry (e.g. one a concurrent put filled with real ``nodes``) with our
        metadata-only shell, and avoids a duplicate insert. Only when the slot is still empty do we insert
        ours. The read being pure (no writes) means racing DB reads are harmless — worst case two threads read
        the same row and one build is thrown away under the lock.
        """
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
                return entry
        # ---- outside the lock: the DB round-trip + pure TTL gate + entry build ----
        row = self._state_db.get_tool_cache_row(key, self._uid, self._pid)
        if row is None:
            return None
        if (row.get("last_accessed") or "") <= _stale_before(self._ttl_seconds):
            return None  # expired on disk (awaiting sweep) — treat as a miss, don't rehydrate
        rehydrated = CacheEntry(
            key=row["key"],
            tool_name=row["tool_name"],
            params=self._decode_params(row.get("params")),
            nodes=None,
            node_children=None,
            last_accessed=row.get("last_accessed") or _now_iso(),
            cache_hit_count=0,
            frontier=None,
            raw_len=row.get("raw_len") or 0,  # F5: carry the persisted size handle (fallback 0 on NULL)
            effective_base_budget=row.get("effective_base_budget"),
            durable=True,  # F3: the metadata row exists on disk → durable by definition
        )
        # ---- re-acquire only to publish; double-check nobody beat us to it while we read the DB ----
        with self._lock:
            existing = self._entries.get(key)
            if existing is not None:
                # Another thread published this key during our lock-free DB read — keep theirs (it may carry
                # richer state than our metadata-only shell) and drop our rehydrate; no lost update, no dup.
                self._entries.move_to_end(key)
                return existing
            self._insert_locked(rehydrated)
            return rehydrated

    def locate(self, node_key: str) -> tuple[str, CacheEntry] | None:
        """k8 bridge (WARM path): find the ``(call_key, entry)`` whose built window currently holds
        ``node_key`` in RAM, promoting that entry to MRU; ``None`` if no live entry holds it.

        A deep ``node_key`` (anything but a root, which reuses its cache key) is NOT a cache-table key, so
        :meth:`get_by_key` can't resolve it — the one-arg ``expand_tool_result(key)`` handler locates its
        owning call here first (RAM), falling back to the partition-scoped :meth:`resolve_node_scoped` (DB)
        only when no warm entry holds it. The scan is over ENTRIES (a bounded LRU), each an O(1) ``in``
        against that entry's ``nodes`` dict — so it's O(#entries), not O(#nodes). Returns the entry itself so
        the caller can read its ``nodes``/``frontier`` (render or drill) without a second lookup.
        """
        with self._lock:
            for entry in self._entries.values():
                if entry.nodes and node_key in entry.nodes:
                    self._entries.move_to_end(entry.key)
                    return entry.key, entry
        return None

    def resolve_node_scoped(self, node_key: str) -> dict | None:
        """k8 bridge (COLD path): partition-scoped DB read of one node → ``{"value", "children",
        "cache_key"}`` or ``None``.

        Wraps :meth:`StateDB.get_tool_node_scoped` with THIS cache's ``(uid, pid)`` so the one-arg wire never
        has to (and can't) pass a partition: a node whose owning call is in another partition returns
        ``None`` and its content never leaves the DB. ``cache_key`` is the owning call (the root reuses it),
        which the handler feeds to the call-keyed in-memory mechanism (:meth:`get_by_key` /
        :meth:`advance_frontier`).
        """
        return self._state_db.get_tool_node_scoped(node_key, self._uid, self._pid)

    def drill_cold(
        self,
        node_key: str,
        *,
        value: str,
        cache_key: str,
        base_budget: int | None = None,
        ahead: int | None = None,
    ) -> list[dict] | None:
        """k8 COLD-path drill: re-cut a childless PERSISTED node one window deeper WITHOUT the in-RAM working
        set (the entry was evicted / the process restarted, so :attr:`CacheEntry.frontier` is gone).

        A childless node on disk is a genuine leaf OR a window-edge frontier — indistinguishable in the row
        (no is-drillable flag). This resolves it the way the SOFT-1720 driver prescribes: recover the node's
        depth by walking the persisted tree from its root (:meth:`_persisted_depth`), then re-``build_subtree``
        its ``value`` at that depth. Because ``budget(depth)`` is deterministic and node keys are
        content-addressed, the re-cut is **byte-identical to what the warm/eager tree produced** — the same
        node key refreshed to interior in place ("the tree is frozen by content+depth, not by *when* it's
        cut"). A frontier gains holes (drill deeper); a genuine leaf re-cuts to itself (no holes → verbatim).

        Persists the fresh layer (idempotent — content-addressed keys, ``put_tool_nodes`` upserts) so the
        frontier row upgrades to interior on disk and a later cold drill hits it directly. Lock-free: it
        touches no in-RAM ``_entries`` state, only the pure builder + the (self-transacting) DB. Returns the
        new node dicts (a genuine leaf → just this one node, no children), or ``None`` when the depth can't be
        recovered (``node_key`` not reachable from its root — shouldn't happen for a persisted node).
        """
        depth = self._persisted_depth(cache_key, node_key)
        if depth is None:
            return None
        build_subtree = self._resolve_builder()
        _root, new_nodes, _frontier = build_subtree(
            value,
            cache_key=cache_key,
            base_budget=self._base_budget if base_budget is None else base_budget,
            hash_chars=self._hash_chars,
            start_depth=depth,
            ahead=_PREFETCH_AHEAD if ahead is None else ahead,
        )
        # Persist only if we actually cut deeper (a genuine leaf re-cuts to a single childless node identical
        # to what's already on disk — nothing to write).
        if any(n["key"] != node_key or n.get("children") for n in new_nodes):
            try:
                self._state_db.put_tool_nodes(new_nodes)
            except Exception:  # noqa: BLE001 — best-effort durability; never crash the drill turn
                logger.warning("tool-cache cold-drill persist failed for key %s", node_key, exc_info=True)
        return new_nodes

    def _persisted_depth(self, root_key: str, target: str) -> int | None:
        """Recover ``target``'s BUILD depth by replaying the SOFT-1720 driver's traversal over the persisted
        node tree (``get_tool_node`` ``children`` edges): a **pre-order DFS in child order**, returning the
        depth of ``target``'s **first visit**.

        This MUST mirror the eager build's mint order, not merely find *a* path. ``build_subtree`` recurses
        ``for part in parts: build(hole, depth + 1)`` — depth-first, child order — and a content-addressed
        node **collapses to its FIRST-mint depth** (``if key in nodes_by_key: return key``). So a shared node
        reachable at two depths is cut ONCE, at its first-DFS-reach depth, and its ``value``/``children`` are
        frozen at ``budget(that_depth)``. The cold re-cut is byte-identical to the warm tree ONLY if we
        recover THAT depth — hence DFS-first-visit, not a plain BFS (which returns the *shallowest* depth and,
        for such shared nodes, would re-cut at the wrong budget → cold over/under-elides vs warm; SOFT-1725
        §5). ``node_memo`` bounds the walk — a node visited once is never re-descended — so every node keeps
        its first-visit depth; ``_MAX_DRILL_DEPTH`` caps a pathological chain. ``None`` if ``target`` isn't reachable (not persisted). The walk starts from an
        already partition-verified root and follows only that call's own content-addressed children, so the
        unscoped ``get_tool_node`` reads can't cross partitions.

        REMAINING N+1 (deferred, precise): this DFS still issues ONE ``get_tool_node`` SELECT per distinct
        visited node — an N+1 on the prefix up to ``target``'s first visit. It cannot be collapsed to a single
        batched read without a NEW storage-layer helper (a recursive-CTE / chunked ``IN``-list
        ``get_tool_nodes(keys)`` on ``StateDB``): a true batch needs either the whole subtree in one query or a
        breadth-batched fetch, and a naive breadth-batch would visit in BFS order — which the analysis above
        forbids, because a content-addressed node shared across depths must be recovered at its DFS-FIRST-visit
        depth (BFS returns the shallowest → wrong budget → cold/warm byte divergence, SOFT-1725 §5). That
        batch helper is a ``db.py`` change, out of this cache-only change's scope. The in-file mitigation
        below (``node_memo``) removes only the redundant re-reads WITHIN one recovery — it does not remove the
        per-distinct-node round-trip, which awaits the batch helper. The walk is depth-capped
        (``_MAX_DRILL_DEPTH``) and ``node_memo``-bounded, so N is small and bounded in practice.
        """
        # Per-call memo of node reads that DOUBLES as the visited-guard: ``key in node_memo`` prevents
        # re-DESCENT (bounds the walk over a diamond DAG / cycle), and the stored value gives exactly one
        # ``get_tool_node`` SELECT per distinct node. A node that reads falsy is still recorded (value
        # ``None``) so membership still blocks a re-read. The guard MUST be membership (``in``), not
        # truthiness (``.get``): a ``None`` node has to keep blocking. This is the sole visited-tracker —
        # a node is recorded before descending into its children, so a child edge back to an on-stack
        # ancestor short-circuits here, and the single-read-per-node invariant holds if the traversal is
        # later reshaped.
        node_memo: dict[str, dict[str, Any] | None] = {}

        def visit(key: str, depth: int) -> int | None:
            if key == target:
                return depth  # first pre-order-DFS visit == the build's first-mint depth
            if depth >= _MAX_DRILL_DEPTH or key in node_memo:
                return None
            node_memo[key] = self._state_db.get_tool_node(key)
            node = node_memo[key]
            if not node:
                return None
            for child in node.get("children", []):  # child order == the build's recursion order
                found = visit(child, depth + 1)
                if found is not None:
                    return found
            return None

        return visit(root_key, 0)

    # ---------- writes ----------

    def put(
        self,
        tool_name: str,
        params: Mapping,
        full_result: str,
        *,
        authority: ToolAuthority,
        volatile: bool = False,
        guard_findings: tuple = (),
        guard_truncated: bool = False,
    ) -> CacheEntry | None:
        """Render the top stub SYNC, cache it, and async-prefetch ~2 levels + persist durably off-thread.

        ``volatile=True`` short-circuits to ``None`` — a volatile result is NEVER stored (belt-and-braces:
        enforced here as well as at the k4 call site).

        ``authority`` (SOFT-2368) is keyword-only and required, mirroring :meth:`get` and :meth:`key_for`:
        a result is stored under the authority that produced it, so a caller with different authority mints
        a different key and cannot be served it. It is also recorded on the entry for :meth:`get`'s confirm.

        ``guard_findings`` / ``guard_truncated`` are the ingest-time content-guard attributes (Stage 1,
        sanitize@ingest — the caller sanitizes ``full_result`` before caching it). They ride on the
        :class:`CacheEntry` in-memory so the serve point can re-attach them to the ``<untrusted_tool_output>``
        envelope (Stage 2) without re-scanning; they are NOT persisted. Both default empty/false, so every
        current caller works unchanged (Phase B's ingest seams pass the real values).

        Otherwise, mirroring SOFT-1720's "top stub sync, ~2 levels ahead async, on-demand beyond":

        1. **Sync top stub** — ONE ``split`` of ``full_result`` (``ahead=1``): the root is cut (its value
           is ``literals + <hash>`` markers) and its immediate holes are stored raw as drillable children.
           This is the one unavoidable split; the caller (a tool turn) gets a usable entry immediately.
        2. **Insert + PIN** — the entry goes into the LRU and its key is pinned so eviction can't drop it
           while its durable write is still in flight.
        3. **Async prefetch + persist** — a registered daemon thread builds the ``_PREFETCH_AHEAD``-level
           window (``build_subtree(..., ahead=_PREFETCH_AHEAD)``), writes the metadata row + all window
           nodes in ONE atomic ``put_tool_call``, promotes the entry's ``nodes``/``frontier`` to the deeper
           window, and unpins. The caller never blocks on the deep build or on disk I/O. Deeper layers than
           the window build on demand when the worker drills (k8), each drill re-running
           :func:`build_subtree` from the frontier node.

        Returns the entry (usable synchronously; its tree deepens shortly as the prefetch lands).
        """
        if volatile:
            return None  # bypass — a volatile result is never cached (also enforced at the k4 call site)

        key = self.key_for(tool_name, params, authority=authority)
        real_builder = self._builder is None
        build_subtree = self._resolve_builder()
        effective_base = self._base_budget
        if real_builder:
            from scigent.tool_cache.driver import effective_base_budget

            effective_base = effective_base_budget(full_result, self._base_budget)
        # NOTE: the tree is built the same way for every reader. The drill-history policy that can skip
        # stubbing lives at the SERVE boundary (`scigent.tool_cache.expand.serve_view`), not here: cache keys
        # deliberately exclude the session, so varying the stored TREE by session would hand one reader's
        # decision to every other reader of that key — and persist it.
        raw_len = len(full_result)  # measured once; also the entry's raw_len below
        now = _now_iso()
        params_dict = dict(params)

        # 1. Sync top stub: one split of the full result → root cut + raw (drillable) children. The root
        #    node reuses `key`, so the returned root key == key; we keep only node_key -> content in RAM.
        _root_key, top_nodes, top_frontier = build_subtree(
            full_result,
            cache_key=key,
            base_budget=effective_base,
            hash_chars=self._hash_chars,
            start_depth=0,
            ahead=1,
            tool_name=tool_name,  # enables the driver's root _CODE_TOOLS nudge
        )
        entry = CacheEntry(
            key=key,
            tool_name=tool_name,
            params=params_dict,
            nodes={n["key"]: n["value"] for n in top_nodes},
            node_children={n["key"]: list(n.get("children", [])) for n in top_nodes},
            last_accessed=now,
            cache_hit_count=0,
            authority=authority.token(),
            frontier=dict(top_frontier),
            raw_len=raw_len,
            effective_base_budget=effective_base,
            guard_findings=guard_findings,
            guard_truncated=guard_truncated,
        )
        # 2. Insert + pin (pin BEFORE insert so the fresh entry itself is never the eviction victim).
        with self._lock:
            self._pin_locked(key)
            self._insert_locked(entry)
        # 3. Off-thread: durable write-through, and — ONLY if the top stub left a drillable frontier —
        #    prefetch the deeper window first, then promote + unpin. A fully-expanded top stub (the root is
        #    a single leaf → empty frontier) has nothing deeper to build, so we persist it as-is: no wasted
        #    ahead-of-window rebuild. The durable write still happens either way (it's the entry's ONLY
        #    persist). ``top_nodes`` is handed through so the no-deepen branch can persist without rebuilding.
        self._spawn_prefetch(entry, top_nodes, raw=full_result, deepen=bool(top_frontier))
        return entry

    def _spawn_prefetch(self, entry: CacheEntry, top_nodes: list[dict], *, raw: str, deepen: bool) -> None:
        """Register + start a daemon thread that (optionally deepens), persists, and unpins.

        Fire-and-forget (best-effort durability): started via ``state_db.register_and_start_bg`` so a
        process-exit sweep / ``flush_background`` awaits it rather than killing it mid-write. The key stays
        pinned for the whole build+persist so the entry can't be evicted while its row is being written.

        ``raw`` is the put's local full result, closed over here for the deepen rebuild — the ``CacheEntry``
        no longer stores it (k3 dropped ``full_result``; the node tree is the sole persisted source).

        ``deepen`` gates the ``build_subtree(ahead=_PREFETCH_AHEAD)`` rebuild: it's ``True`` iff the sync
        top stub left a non-empty frontier (something to materialize deeper). When ``False`` — the top stub
        is already fully expanded (a single leaf) — we skip the rebuild entirely and persist ``top_nodes``
        as-is; the durable write is still required, only the redundant deeper build is elided.
        """
        build_subtree = self._resolve_builder()

        def _work() -> None:
            try:
                # Capture the generation BEFORE building: a concurrent advance_frontier that lands a deeper
                # window while we build bumps entry.gen, and we must not overwrite that deeper state below.
                with self._lock:
                    gen0 = entry.gen
                if deepen:
                    _root_key, window, frontier = build_subtree(
                        raw,  # the put's local raw, closed over (k3: CacheEntry no longer stores full_result)
                        cache_key=entry.key,
                        base_budget=(
                            self._base_budget if entry.effective_base_budget is None else entry.effective_base_budget
                        ),
                        hash_chars=self._hash_chars,
                        start_depth=0,
                        ahead=_PREFETCH_AHEAD,
                        tool_name=entry.tool_name,  # enables the driver's root _CODE_TOOLS nudge
                    )
                else:
                    # Top stub already fully expanded (root is a leaf) — nothing deeper to build; persist
                    # the ahead=1 nodes as-is. (No advance can intervene: an empty frontier is undrillable.)
                    window, frontier = top_nodes, []
                # Durable write-through: metadata row + every window node (with `children`) in ONE atomic
                # txn. The full node dicts go to the DB; RAM keeps only node_key -> content. Only write if
                # this entry is still the live one for its key (item 11): a superseded concurrent put must
                # not have its divergent RAM state diverge from disk. A superseded put's orphaned
                # (content-addressed) nodes are bounded — the eviction/sweep CASCADE reclaims them when the
                # replaced row is dropped.
                with self._lock:
                    live = self._entries.get(entry.key) is entry
                if live:
                    self._state_db.put_tool_call(
                        {
                            "key": entry.key,
                            "tool_name": entry.tool_name,
                            "params": _canonical_json(entry.params),  # stored as JSON text in the row
                            "user_id": self._uid,
                            "project_id": self._pid,
                            "last_accessed": entry.last_accessed,
                            # F5: persist the raw byte length so a cross-session (warmed) HIT reports a correct
                            # tokens_saved instead of 0 (INSERT-only in the row — immutable per content key).
                            "raw_len": entry.raw_len,
                            "authority": entry.authority,  # SOFT-2368: persisted so warm can confirm it
                            "effective_base_budget": entry.effective_base_budget,
                        },
                        window,
                    )
                with self._lock:
                    # F3: the tree is now durably on disk (the commit above succeeded) → latch durable so a
                    # close-flush upserts this key's row instead of routing it to salvage/skip. Set whenever
                    # the commit ran (``live``), independent of the gen check below: an intervening advance
                    # left the window durable too. Unreached if the build/put raised (jumps to ``except``) or
                    # the entry was superseded (``not live``) → durable stays False, as it must.
                    if live:
                        entry.durable = True
                    # Promote only if still live AND no advance intervened (gen unchanged). If an advance
                    # landed a deeper window (gen bumped), SKIP the full overwrite — no data loss: the DB
                    # already got this window, and the still-raw holes rebuild deterministically on demand.
                    if self._entries.get(entry.key) is entry and entry.gen == gen0:
                        entry.nodes = {n["key"]: n["value"] for n in window}
                        entry.node_children = {n["key"]: list(n.get("children", [])) for n in window}
                        entry.frontier = dict(frontier)
            except Exception:  # noqa: BLE001 — best-effort durability; never crash the tool turn
                logger.warning("tool-cache prefetch/persist failed for key %s", entry.key, exc_info=True)
            finally:
                with self._lock:
                    self._unpin_locked(entry.key)
                    self._evict_if_needed_locked()  # now unpinned + written → trim any over-cap

        self._register_and_start(_work, "ToolCachePrefetch", unpin_key_on_fail=entry.key)

    def advance_frontier(self, key: str, node_key: str, *, ahead: int | None = None) -> list[dict]:
        """Drill a frontier node one window deeper — SYNCHRONOUS build, ALWAYS-async DB push.

        The internal mechanism behind k8's one-arg ``expand_tool_result(key)`` seam. This method stays
        TWO-arg — ``key`` is the call/cache key, ``node_key`` the frontier under it — and the k8 handler
        bridges: it resolves the shown ``node_key`` to its owning ``cache_key`` (== the call key, root-key
        reuse) under a partition-scoped read, then calls this. Use this directly for the compute-on-demand
        "outrun" case (the worker drilled PAST the window and needs the node in-hand *now*): the build +
        RAM merge run on the caller's thread and the new layer is returned immediately, while the durable
        write is handed to a background thread so the caller never blocks on disk. For the routine
        prefetch-ahead trigger use :meth:`schedule_advance` (runs the build off-thread too).

        ``node_key`` must be a live drillable frontier of the entry at ``key`` (:attr:`CacheEntry.frontier`).
        Re-cuts that node's raw content ``ahead`` more levels (``build_subtree`` from its own depth), merges
        the new layer into RAM (the drilled node's raw ``value`` becomes ``literals + <hash>``, descendants
        added, frontier advanced), and — with the key pinned — schedules an async ``put_tool_call`` (the DB
        op at the bottom; row-ensuring + idempotent, so it can't lose the drilled nodes to an FK error if it
        races ahead of the initial async put). Returns the new node dicts (``[]`` if not a live frontier —
        already drilled, evicted, or a genuine leaf).
        """
        new_nodes, pinned, row = self._advance_and_merge(key, node_key, ahead)
        if pinned:
            # DB push is ALWAYS off the critical path: build ran here (sync), the durable write does not.
            self._register_and_start(
                lambda: self._persist_and_unpin(key, row, new_nodes),
                "ToolCacheNodePersist",
                unpin_key_on_fail=key,
            )
        return new_nodes

    def schedule_advance(self, key: str, node_key: str, *, ahead: int | None = None) -> None:
        """Fire-and-forget the routine "stay ~2 levels ahead" maturation — the k8 deeper-layer-access trigger.

        A worker expand reads the already-materialized layer and fires this to mature the NEXT one entirely
        in the background — build AND durable write both off the critical path. Rather than spawn a daemon per
        call (an O(keys × holes) swarm under an 8-wide expand pool), this ENQUEUES the advance and ensures the
        BOUNDED POOL (≤ ``_ADVANCE_MAX_WORKERS`` daemons) is draining it (see :meth:`_advance_drain`). Contrast
        :meth:`advance_frontier`, which runs the build synchronously for the caller and only backgrounds the
        write.
        """
        with self._lock:
            self._advance_queue.append((key, node_key, ahead))
        self._ensure_advance_workers()

    def schedule_advance_many(self, key: str, node_keys: list[str], *, ahead: int | None = None) -> None:
        """Fire-and-forget maturation of SEVERAL frontier children of ONE call.

        Same fully-backgrounded "stay ahead" maturation as :meth:`schedule_advance` (build AND durable write
        both off the critical path): ENQUEUES every node in ``node_keys`` onto the shared advance queue and
        ensures the bounded pool is draining it. This bounds the expand-time bg-thread fan-out to a FIXED cap
        (``_ADVANCE_MAX_WORKERS``) cache-wide (not one daemon per batch, and not one per hole). Each node is
        advanced + merged independently by whichever worker pops it, so an early miss (not a live frontier /
        already drilled) simply skips its persist and the drain continues to the rest.
        """
        if not node_keys:
            return
        with self._lock:
            self._advance_queue.extend((key, nk, ahead) for nk in node_keys)
        self._ensure_advance_workers()

    def _ensure_advance_workers(self) -> None:
        """Top the advance-drain pool up toward ``_ADVANCE_MAX_WORKERS`` dedicated daemons, capped at the
        fixed max and never more than there is pending work for.

        ``to_start = clamp(min(cap − live, pending), ≥0)``: we never push the live count past the cap, and we
        don't spawn an idle worker for work that isn't there (a spurious one would just exit immediately — see
        :meth:`_advance_drain` — so an occasional over-spawn under racing producers is harmless and still
        capped). Each worker drains the SHARED queue until empty. Registered via :meth:`_register_and_start`
        so ``flush_background`` joins every live worker — same durability contract as the old per-call daemons.
        ``unpin_key_on_fail=None``: each pin happens INSIDE :meth:`_advance_and_merge` on the worker thread, so
        a failed start leaks no pin (the queued items simply stay pending until the next ``schedule_advance*``
        tops the pool back up).

        RESERVE-then-spawn, correct on failure: we bump ``_advance_workers`` by ``to_start`` UNDER the lock
        FIRST — this reserves the slots so racing producers see the higher live count and honor the cap even
        before the threads exist. We then spawn each worker OUTSIDE the lock; a worker that actually starts
        will decrement its own slot in :meth:`_advance_drain` when it drains the queue empty. But if a spawn
        FAILS (``_register_and_start`` returns ``False`` — the OS can't create the thread), that worker will
        NEVER run and so never decrements — leaving the reserved slot stuck forever, permanently shrinking the
        pool's effective capacity for this partition. So we count the failed spawns and give their reserved
        slots back under the lock. Net: ``_advance_workers`` ends up counting exactly the workers that started.
        """
        with self._lock:
            to_start = max(0, min(_ADVANCE_MAX_WORKERS - self._advance_workers, len(self._advance_queue)))
            self._advance_workers += to_start  # reserve the slots so racing producers respect the cap
        failed = 0
        for _ in range(to_start):
            if not self._register_and_start(self._advance_drain, "ToolCacheAdvance", unpin_key_on_fail=None):
                failed += 1  # this worker never started → its drain-time decrement will never fire
        if failed:
            # Release the slots reserved for workers that failed to spawn — otherwise the counter believes
            # workers exist that never ran, and the pool stays wedged below cap for this partition forever.
            with self._lock:
                self._advance_workers -= failed

    def _advance_drain(self) -> None:
        """One worker of the bounded advance pool: pop a queued advance, build+merge+persist it, repeat until
        the queue is empty, then decrement ``_advance_workers`` and exit.

        No lost wakeup, no exceeding the cap — BOTH sides touch the shared state under ``self._lock``. The
        pop-or-exit decision and the ``_advance_workers -= 1`` decrement happen ATOMICALLY under ONE lock
        acquisition; the producer's append + :meth:`_ensure_advance_workers` spawn-decision happen under the
        SAME lock. So for any enqueue there are exactly two orderings: (a) the producer appends BEFORE some
        worker's empty-check — the item is in the queue when a worker looks, so it's processed; or (b) the
        producer appends AFTER a worker saw empty, decremented, and returned — the producer then observes a
        lower live count (capacity available) and spawns a worker for it. There is no interleaving where the
        item is both un-processed and un-started, because the empty-check and the decrement are inseparable
        (same lock hold) — a producer can never slip its append between "a worker saw empty" and "it
        decremented". And the live count only ever rises under the lock, clamped to the cap, so the pool can
        never exceed ``_ADVANCE_MAX_WORKERS``.

        Build + persist run OUTSIDE the lock (they're expensive / do I/O); only the queue peek/pop and the
        decrement are under it. One bad item is logged and skipped so it neither kills the worker nor strands
        the rest of the queue.
        """
        while True:
            with self._lock:
                if not self._advance_queue:
                    self._advance_workers -= 1
                    return
                key, node_key, ahead = self._advance_queue.pop(0)
            try:
                new_nodes, pinned, row = self._advance_and_merge(key, node_key, ahead)
                if pinned:
                    self._persist_and_unpin(key, row, new_nodes)  # inline — already off the critical path
            except Exception:  # noqa: BLE001 — one bad item must not kill the consumer or strand the rest
                logger.warning("tool-cache advance-queue item failed for key %s node %s", key, node_key, exc_info=True)

    def _advance_and_merge(self, key: str, node_key: str, ahead: int | None) -> tuple[list[dict], bool, dict | None]:
        """Frontier check + (synchronous) build + RAM merge, on the CALLING thread. Returns
        ``(new_nodes, pinned, row)``: ``pinned=True`` means the key was pinned and the caller MUST persist the
        nodes + unpin (via :meth:`_persist_and_unpin`), with ``row`` the metadata row to (idempotently)
        ensure alongside the nodes; ``pinned=False`` (``row`` is ``None``) means nothing to persist (not a
        live frontier, or the entry was evicted/replaced mid-drill — the layer is still returned for this
        turn). Never touches the DB — that's the caller's async concern.
        """
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or not entry.frontier or node_key not in entry.frontier:
                return [], False, None
            depth = entry.frontier[node_key]
            content = (entry.nodes or {}).get(node_key)  # the frontier node's raw content is its value
            if content is None:
                return [], False, None

        build_subtree = self._resolve_builder()
        _sub_root, new_nodes, new_frontier = build_subtree(
            content,
            cache_key=key,
            base_budget=self._base_budget if entry.effective_base_budget is None else entry.effective_base_budget,
            hash_chars=self._hash_chars,
            start_depth=depth,
            ahead=_PREFETCH_AHEAD if ahead is None else ahead,
        )
        with self._lock:
            if self._entries.get(key) is not entry:
                # evicted/replaced mid-drill — layer to this turn, skip persist
                return new_nodes, False, None
            # Merge the deeper window into RAM (node_key -> content), advance the frontier, pin for the write.
            # In-place ``update`` (review): the old ``{**old, **new}`` splat rebuilt the WHOLE dict on every
            # drill — O(|entry.nodes|) while holding ``self._lock``, so an entry's Nth drill serialized every
            # other cache op (quadratic cumulative, worse under the 4-wide advance pool). ``update`` is
            # O(len(new_nodes)). Safe against the one outside-lock reader — ``render_top_stub`` does keyed
            # ``.get`` lookups (never iterates), so a keyed read concurrent with an in-place update sees a
            # complete value or a miss, never a torn dict; ``reconstruct_raw`` (the sole iterator) has no
            # production caller.
            if entry.nodes is None:
                entry.nodes = {}
            if entry.node_children is None:
                entry.node_children = {}
            entry.nodes.update({n["key"]: n["value"] for n in new_nodes})
            # Lockstep merge of the child-edge map. The drilled node re-appears in ``new_nodes`` under the
            # SAME content-addressed key — now INTERIOR — so this overwrite upgrades its entry from ``[]`` (it
            # was a raw frontier) to its now-materialized children; descendants are added. A genuine-leaf
            # re-cut re-writes ``[]`` over ``[]``, harmless. Keeps node_children exact so render/reconstruct
            # never re-derive structure from bytes.
            entry.node_children.update({n["key"]: list(n.get("children", [])) for n in new_nodes})
            fr = dict(entry.frontier or {})
            fr.pop(node_key, None)  # this node is no longer a frontier — it's been cut
            fr.update(dict(new_frontier))
            entry.frontier = fr
            entry.gen += 1  # signal a concurrent prefetch's full-overwrite promote to stand down (item 5)
            self._pin_locked(key)  # pinned so eviction / (k5) reconcile can't drop the row mid-write
            # Capture the metadata row so the async persist can go through row-ensuring put_tool_call
            # (idempotent with the initial async put) — a drill that outruns the initial put_tool_call then
            # can't lose its nodes to the cache-row FK (item 7).
            row = {
                "key": key,
                "tool_name": entry.tool_name,
                "params": _canonical_json(entry.params),
                "user_id": self._uid,
                "project_id": self._pid,
                "last_accessed": entry.last_accessed,
                "raw_len": entry.raw_len,  # F5: keep the size handle on the idempotent advance upsert too
                "authority": entry.authority,  # SOFT-2368: same, for the authority token
                "effective_base_budget": entry.effective_base_budget,
            }
        return new_nodes, True, row

    def _persist_and_unpin(self, key: str, row: dict | None, nodes: list[dict]) -> None:
        """The DB op at the bottom of an advance: ``put_tool_call(row, nodes)`` — upsert the metadata row +
        insert the nodes in ONE atomic txn (idempotent with the initial async put), so a drill that races
        AHEAD of the initial ``put_tool_call`` still lands its nodes rather than tripping the cache-row FK
        (item 7). Then unpin. Runs on whatever thread the caller put it on (a dedicated persist thread for
        :meth:`advance_frontier`, or the routine thread for :meth:`schedule_advance`). Unpins in ``finally``
        so a write failure can't leak a pin."""
        try:
            self._state_db.put_tool_call(row or {"key": key}, nodes)
        except Exception:  # noqa: BLE001 — best-effort durability; never crash the drill turn
            logger.warning("tool-cache node persist failed for key %s", key, exc_info=True)
        finally:
            with self._lock:
                self._unpin_locked(key)
                self._evict_if_needed_locked()  # now unpinned + written → trim any over-cap

    # ---------- lifecycle (k5) ----------

    def warm(self, rows: Iterable[Mapping[str, Any]]) -> None:
        """Rehydrate a partition's LIVE metadata rows into LRU entries — WITH their top window loaded (k5).

        Fired once, lazily, the first time this partition's cache is constructed (:func:`get_project_cache`)
        — i.e. the first tool touch / resume-then-touch — so recency + membership + a servable stub survive a
        process restart. Each row (from ``StateDB.warm_tool_cache`` — already TTL-gated LIVE) becomes a
        :class:`CacheEntry`. In ONE batched :meth:`StateDB.get_top_window_nodes` read we also pull each call's
        TOP WINDOW (root + ``_PREFETCH_AHEAD`` levels — the same window a live :meth:`put` persists) and load
        it into the entry so a warmed entry is a dedup HIT via :meth:`get` (its top stub is served straight
        from RAM), NOT a MISS-then-re-execute. A row whose node tree is ABSENT on disk (a metadata row with no
        window) stays metadata-only (``nodes`` ``None``) — a dedup MISS resolvable via :meth:`get_by_key`'s DB
        fallback, exactly as before.

        The window fetch is off the hot path (construction-time) — :meth:`get` stays O(1) RAM-only and makes
        ZERO DB/lexer calls. It's wrapped defensively: if ``get_top_window_nodes`` raises (a cold-start DB
        hiccup), warm completes as metadata-only rather than leaving the partition unusable.

        Idempotent: a key already resident is skipped, so warm NEVER clobbers a live in-RAM entry that may
        already hold its built nodes. Rows are inserted OLDEST-first (``last_accessed`` ASC) so if the disk has
        more live rows than ``max_entries``, the LRU trim keeps the MOST-recent (matching the LRU intent —
        :meth:`_insert_locked` lands each at MRU, so ASC insertion ends newest at MRU).

        On clean completion (the loop finishes without raising — including a fresh/empty partition where
        ``rows`` is empty) sets ``self._loaded = True``: only then does :meth:`snapshot_for_flush` trust
        this cache's evicted-set to authorize deletes. If warm raises partway, ``_loaded`` stays ``False``
        and a subsequent flush prunes NOTHING — a transient warm failure can't wipe the partition (SOFT-1722
        finding 02).

        The windows are keyed by ``depth``/``children``; a childless window node is the drillable/ambiguous
        window edge (a genuine leaf OR a not-yet-drilled frontier — the row carries no is-drillable flag), so
        we mark it a ``frontier`` exactly as the cold path does: a drill re-lexes it (a genuine leaf harmlessly
        re-cuts to itself), preserving drillability of the window-edge frontiers.
        """
        with self._lock:
            # Snapshot the keys we'll warm (skip any already resident — never clobber a live entry) BEFORE the
            # window fetch, so the batched read pulls windows only for keys we're actually inserting.
            ordered = [
                row
                for row in sorted(rows, key=lambda r: r.get("last_accessed") or "")
                if row["key"] not in self._entries
            ]
            row_keys = [row["key"] for row in ordered]
            # ONE batched, partition-scoped read of every warmed call's top window (root + _PREFETCH_AHEAD
            # levels). Defensive: a DB hiccup here degrades warm to metadata-only, never leaves the partition
            # unusable (a metadata-only entry is still get_by_key-able + re-put-able).
            windows: dict[str, list[dict[str, Any]]] = {}
            if row_keys:
                try:
                    windows = self._state_db.get_top_window_nodes(row_keys, self._uid, self._pid, _PREFETCH_AHEAD)
                except Exception:  # noqa: BLE001 — best-effort window load; fall back to metadata-only
                    logger.warning(
                        "tool-cache warm window load failed for partition %s", (self._uid, self._pid), exc_info=True
                    )
                    windows = {}
            for row in ordered:
                key = row["key"]
                window = windows.get(key)
                if window:
                    # Servable rehydrate: load the top window so get() serves the top stub straight from RAM.
                    # A childless window node is the drillable window edge (frontier or genuine leaf) — mark it
                    # frontier so a drill re-lexes it, same as the cold path.
                    nodes = {n["key"]: n["value"] for n in window}
                    node_children = {n["key"]: list(n["children"]) for n in window}
                    frontier = {n["key"]: n["depth"] for n in window if not n["children"]}
                else:
                    # No window on disk — metadata-only, shaped exactly like get_by_key's DB fallback: a dedup
                    # MISS but get_by_key-able (the existing MISS-then-reput path handles it).
                    nodes = None
                    node_children = None
                    frontier = None
                self._insert_locked(
                    CacheEntry(
                        key=key,
                        tool_name=row["tool_name"],
                        params=self._decode_params(row.get("params")),
                        nodes=nodes,
                        node_children=node_children,
                        last_accessed=row.get("last_accessed") or _now_iso(),
                        cache_hit_count=0,
                        frontier=frontier,
                        # F5: read the persisted raw byte length back (fallback 0 for a legacy NULL / missing
                        # row) so a warmed cross-session HIT reports a correct non-zero tokens_saved, not 0.
                        raw_len=row.get("raw_len") or 0,
                        effective_base_budget=row.get("effective_base_budget"),
                        # SOFT-2368: restore the authority this row was PRODUCED under, so get()'s confirm
                        # is unconditional across a restart too. A pre-migration row reads NULL and can
                        # never match a real token, so it fails closed (and the SOFT-2368 purge removes
                        # those rows anyway) — which is what makes the confirm an invariant rather than a
                        # bet on key width.
                        authority=row.get("authority"),
                        durable=True,  # F3: warmed from disk → its tree (or metadata) is durable by definition
                    )
                )
            # A warm that overflowed the cap trims live rows it never truly "used" — those on-disk rows
            # must NOT be pruned on the next flush, so discard any evictions warm itself provoked.
            self._evicted.clear()
            self._loaded = True  # membership fully loaded (loop completed without raising)

    def snapshot_for_flush(self) -> tuple[list[tuple[str, str]], list[dict], list[tuple[dict, list[dict]]]]:
        """Snapshot the flush+reconcile inputs — ``(delete_keys, entries, salvage)``.

        INVARIANT (F3): a cache row is only ever WRITTEN for an entry whose node tree is (or is being made)
        durable — NEVER a metadata-only phantom. A fresh put's tree is persisted by the async prefetch (the
        sole node writer); the close-flush's ``_upsert_tool_cache_row`` writes the metadata row only. If the
        flush stamped a row for an entry whose prefetch hadn't committed, warm would later load ``nodes=None``
        → a silent cross-session dedup MISS. So each LIVE entry is routed by its ``durable`` latch:

        * **``durable`` (tree on disk)** → included in ``entries`` (metadata upsert, exactly as before —
          keeps the F5 ``raw_len``). This is the common case (a warmed/rehydrated entry, or one whose prefetch
          committed).
        * **not durable AND NOT pinned** → the prefetch RAN and FAILED (the pin is acquired synchronously at
          put and dropped only on success-or-failure, so unpinned + not-durable ⟹ the persist failed). We
          SALVAGE it: emit a ``(metadata_row_dict, node_dicts)`` pair carrying the in-RAM TOP STUB as-is (holes
          stay unexpanded), so ``_flush_cache`` can persist row+nodes ATOMICALLY (via ``put_tool_call``) and
          turn a lost write into a degraded cross-session HIT rather than a nodes-less phantom.
        * **not durable AND pinned** → the prefetch is still IN FLIGHT → SKIP entirely (no ``entries``, no
          ``salvage``, no ``delete_keys``). Its own ``put_tool_call`` — awaited by ``close_all``'s
          ``flush_background`` at process exit — will persist the full durable row; a metadata-only upsert now
          would be exactly the phantom we're avoiding.

        ``delete_keys`` is the EXACT set of keys this cache genuinely EVICTED (LRU/over-cap drops) since its
        last flush — the only keys a flush is authorized to prune on disk — each paired with the entry's
        ``last_accessed`` AT EVICTION time as ``(key, last_accessed)``. The flush DELETE re-guards on that
        recency (delete K only if its on-disk ``last_accessed`` still ``<=`` the captured value), so a key
        re-put or peer-warmed in the snapshot→DELETE window — which stamps a NEWER on-disk recency — is
        SPARED rather than CASCADE-wiped (SOFT-1722 F2 flush-side race; mirrors the sweep's cutoff re-guard).
        It is captured-AND-CLEARED here under the lock (so the same keys aren't re-deleted on the next flush;
        best-effort — if the later DB write fails those keys linger and the TTL sweep reclaims them, which is
        acceptable). Crucially it is ``[]`` unless ``self._loaded`` — a not-fully-loaded cache (fresh, or a
        warm that failed partway) never authorizes ANY delete, so a stale/partial cache can neither clobber a
        peer's rows nor wipe an earlier session's rows (SOFT-1722 findings 01/02). A concurrent ``put`` landing
        a NEW key after the snapshot is untouched: its key isn't in ``self._evicted``, so it's never pruned
        (finding 03).

        ``entries`` is one metadata dict per durable LIVE entry (the ``flush_reconcile_tool_cache`` /
        ``put_tool_call`` row shape), serializing ``CacheEntry.params`` (a dict) back to the SAME canonical
        JSON string the row carries via :func:`_canonical_json`, and persisting the in-mem sliding-TTL recency
        via ``last_accessed``.

        Everything here is a RAM read UNDER the lock — the salvage's DB I/O is deferred to ``_flush_cache``.
        """
        with self._lock:
            # Exclude any key that is CURRENTLY RESIDENT: a re-put after an evict (the dedup churn cycle)
            # puts K back into ``self._entries`` while it may still linger in ``self._evicted``. A resident
            # key is authoritative and must NEVER be pruned — pruning it would CASCADE-drop the live entry's
            # node tree and leave a nodes-less row on disk (F1 data-loss). ``_insert_locked`` already discards
            # a re-put's key eagerly; this is the authoritative guard regardless of that.
            delete_keys = [(k, la) for k, la in self._evicted.items() if k not in self._entries] if self._loaded else []
            self._evicted = {}  # capture-and-clear: don't re-delete these on the next flush
            entries: list[dict] = []
            salvage: list[tuple[dict, list[dict]]] = []
            for e in self._entries.values():
                if e.durable:
                    entries.append(self._flush_row(e))  # F3: durable → plain metadata upsert (as before)
                elif e.key not in self._pinned:
                    # F3: unpinned + not durable ⟹ its prefetch persist FAILED — salvage the in-RAM top stub.
                    # Capture row + node dicts here (RAM read); _flush_cache persists them atomically.
                    node_dicts = [
                        {
                            "key": k,
                            "cache_key": e.key,
                            "value": v,
                            "children": list((e.node_children or {}).get(k, [])),
                        }
                        for k, v in (e.nodes or {}).items()
                    ]
                    salvage.append((self._flush_row(e), node_dicts))
                # else: not durable AND pinned → prefetch in flight → skip (its own put_tool_call persists it).
        return delete_keys, entries, salvage

    def _flush_row(self, e: CacheEntry) -> dict:
        """The ``flush_reconcile_tool_cache`` / ``put_tool_call`` metadata-row dict for one LIVE entry.

        Serializes ``CacheEntry.params`` (a dict) back to the SAME canonical JSON string the row carries and
        carries the F5 ``raw_len`` size handle. Caller holds ``self._lock`` (pure RAM read)."""
        return {
            "key": e.key,
            "tool_name": e.tool_name,
            "params": _canonical_json(e.params),  # dict -> canonical JSON text (the row form)
            "user_id": self._uid,
            "project_id": self._pid,
            "last_accessed": e.last_accessed,
            "raw_len": e.raw_len,  # F5: carry the raw size handle through the flush upsert too
            "authority": e.authority,  # SOFT-2368: carry the authority token through the flush upsert too
            "effective_base_budget": e.effective_base_budget,
        }

    # ---------- internals ----------

    def _resolve_builder(self) -> Builder:
        """Return the injected builder, else lazily import the real driver's ``build_subtree``.

        NEVER import ``scigent.tool_cache.driver`` at module top-level — a lazy import here keeps ``cache.py``
        importable regardless of build order and keeps the seam injectable for tests (which pass a fake).
        """
        if self._builder is not None:
            return self._builder
        from scigent.tool_cache.driver import build_subtree  # lazy import of the driver seam

        return build_subtree

    def _register_and_start(
        self, target: Callable[[], None], name: str, *, unpin_key_on_fail: str | None = None
    ) -> bool:
        """Build a daemon thread for ``target`` and start it via the ATOMIC register+start, cleaning up on
        a start failure. Returns ``True`` iff the thread actually started (so a caller that reserved a slot
        for it — e.g. the advance pool's ``_advance_workers`` counter — can release that slot on failure).

        Uses ``state_db.register_and_start_bg`` so the append+start happen under one bg lock — closing the
        register-then-start window where ``flush_background`` could skip a registered-but-not-yet-alive
        thread and let a process-exit sweep kill the write mid-flight (items 3+4).

        If the register/start raises (e.g. the OS can't spawn a thread), the target never runs, so its
        ``finally``-unpin never fires. When the CALLER pinned the key BEFORE this call (put/advance),
        ``unpin_key_on_fail`` names that key so we drop the leaked pin here — a leaked pin permanently
        exempts that key from eviction (``_evict_if_needed_locked`` skips pinned keys). ``None`` means
        the pin (if any) happens INSIDE the target, so a failed start leaked nothing.
        """
        t = threading.Thread(target=target, name=name, daemon=True)
        try:
            self._state_db.register_and_start_bg(t)  # atomic append+start; awaited by flush_background
            return True
        except Exception:  # noqa: BLE001 — a failed spawn must never crash the caller's turn
            logger.warning("tool-cache failed to start background thread %s", name, exc_info=True)
            if unpin_key_on_fail is not None:
                with self._lock:
                    self._unpin_locked(unpin_key_on_fail)  # drop the pin the caller added pre-start
                    self._evict_if_needed_locked()  # a leaked pin would freeze eviction cache-wide
            return False

    def _pin_locked(self, key: str) -> None:
        """Ref-count-pin ``key`` against eviction (a durable write is in flight). Caller holds the lock."""
        self._pinned[key] = self._pinned.get(key, 0) + 1

    def _unpin_locked(self, key: str) -> None:
        """Drop one pin ref for ``key`` (write finished). Caller holds the lock."""
        n = self._pinned.get(key, 0) - 1
        if n <= 0:
            self._pinned.pop(key, None)
        else:
            self._pinned[key] = n

    def _insert_locked(self, entry: CacheEntry) -> None:
        """Insert/refresh ``entry`` at MRU, then trim past the cap. Caller holds ``self._lock``.

        A (re)insert makes ``entry.key`` a LIVE resident again, so eagerly clear any stale eviction mark:
        the dedup churn cycle (evict(K) → get MISS → re-execute → re-``put(K)``) would otherwise leave K in
        BOTH ``self._entries`` and ``self._evicted``, and the next flush would CASCADE-delete a live key's
        node tree (F1 data-loss). ``snapshot_for_flush`` guards this authoritatively too, but discarding here
        keeps ``_evicted`` from carrying a resident key at all.
        """
        self._entries[entry.key] = entry
        self._entries.move_to_end(entry.key)
        self._evicted.pop(entry.key, None)
        self._evict_if_needed_locked()

    def _evict_if_needed_locked(self) -> None:
        """Trim to ``max_entries`` by dropping the oldest UNPINNED entries. Caller holds ``self._lock``.

        Walks oldest-first and STOPS at the first pinned key (a durable write is in flight for it —
        dropping its row would strand the write) rather than skipping past it. Stopping, not skipping,
        is the load-bearing choice (SOFT-2677): two entries' background prefetch threads unpin
        independently, with no cross-thread synchronization, so at any instant an OLDER entry can still
        be pinned while a NEWER one has already unpinned. A version of this walk that SKIPPED the pinned
        older entry to keep collecting victims would evict that already-unpinned newer entry instead —
        making eviction order a function of which background thread happened to finish first, rather
        than of insertion order. Stopping means no entry is ever evicted ahead of an older one that is
        still pinned; the older entry's own unpin re-runs this call and evicts it in its turn, so the
        walk always converges to true LRU order regardless of thread completion order.

        "True LRU order" here means the live ``self._entries`` iteration order at call time, which
        already legitimately reflects a recency touch: :meth:`get` can serve a hit on an entry whose
        ``nodes`` were populated by the SYNC top stub even while its deeper prefetch is still pinned
        (``entry.nodes`` is set before ``_spawn_prefetch`` is even called), and a hit promotes that
        entry to MRU regardless of pin state. So a still-pinned entry CAN be touched ahead of an
        unpinned one, making the unpinned one the new oldest and the correct eviction victim once
        eviction runs — that is ordinary recency-based LRU, not a reopening of this bug: the walk
        re-derives its answer from live state on every call, so a touch-driven reorder is exactly as
        valid an input to it as raw insertion order was.

        CONTRACT CHANGE from the prior "skip-and-keep-collecting" walk: transient over-cap is no longer
        bounded by the COUNT of currently-pinned keys — it is bounded by however many entries land while
        the OLDEST live entry's write is still in flight (typically one DB round-trip; ``put()`` calls
        are not high-fanout enough in practice for this to be a meaningfully larger window). Checked
        before making this trade: no test asserts a tight bound on transient over-cap magnitude, and no
        onboarding doc ties memory sizing to ``max_entries`` being enforced eagerly — ``max_entries``
        defaults to 512 per project (``ScigentConfig.tool_cache_max_entries``), a large cushion against a
        few extra transiently-resident entries.

        A STUCK-FOREVER PIN (a write that starts but never reaches its ``finally`` — a hung DB
        connection, not a start failure, which ``unpin_key_on_fail`` already covers) behaves
        differently under the two versions, and this must be named rather than denied: the OLD walk
        bounded memory around a stuck pin by SKIPPING it and evicting everything newer — at the cost
        of the exact ordering bug this fix closes. The NEW walk does not: one stuck oldest pin now
        blocks eviction of every entry newer than it, so the cache grows unboundedly for as long as it
        stays stuck (measured: 6 resident at ``max_entries=2`` under a forced-stuck pin, vs. 2 resident
        under the old walk in the same scenario). The trade is deliberate and still the right one — a
        bounded correctness bug (wrong entry evicted, silently) is worse than an unbounded-only-while-
        genuinely-stuck memory risk, and no stuck-pin detector or TTL exists today to bound the new
        risk (a real gap, tracked as follow-up work, not fixed here). Collect-then-delete: victims are
        gathered first, then removed, so we never mutate the ``OrderedDict`` mid-iteration.
        """
        if len(self._entries) <= self._max_entries:
            return
        over = len(self._entries) - self._max_entries
        victims: list[str] = []
        for k in self._entries:  # oldest-first iteration order
            if len(victims) >= over:
                break
            if k in self._pinned:
                break  # SOFT-2677: stop, don't skip -- an older pin protects everything after it too
            victims.append(k)
        for k in victims:
            evicted = self._entries.pop(k)
            # k5: record the genuine LRU/over-cap eviction so the next flush per-key-prunes exactly this
            # key on disk (only real evictions — pinned keys are skipped above). NOT a partition-wide NOT-IN.
            # Capture the victim's ``last_accessed`` so the flush DELETE can re-guard on it: a key re-put (or
            # peer-warmed) between the flush snapshot and the DELETE gets a NEWER on-disk recency, so the
            # per-key recency-matched DELETE spares that just-written row + its nodes (SOFT-1722 F2 race).
            self._evicted[k] = evicted.last_accessed

    @staticmethod
    def _decode_params(raw: Any) -> dict:
        """Rehydrate a stored ``params`` value into a dict — the row holds JSON text, but tolerate a dict."""
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw:
            try:
                loaded = json.loads(raw)
                return loaded if isinstance(loaded, dict) else {}
            except (ValueError, TypeError):
                return {}
        return {}


# ---------- authority binding ----------


@dataclass(frozen=True, slots=True)
class AuthorityBoundCache:
    """A :class:`ProjectToolCache` view that supplies one caller's :class:`ToolAuthority` (SOFT-2368).

    **Why a view and not five threaded signatures.** One ``ProjectToolCache`` legitimately serves many
    identities — it is registry-held per ``(uid, pid)`` and shared by every seam in the process — so the
    authority cannot live on the cache object. But it also cannot be plumbed cheaply: the worker seams
    receive the cache as an opaque *handle* passed down ~17 sites through ``scigent/model/router.py`` and
    ``scigent/model/providers/claude_code.py``, and the shared put helper
    (``scigent.bio_tools.mcp_server.execute_and_stub``) takes that handle as a parameter. Binding the
    authority to the handle means **zero** signature changes along that path.

    That is not merely convenient. Threading a required ``authority`` into ``execute_and_stub`` instead
    would break ``claude_code.py``'s call, which sits inside a ``try`` whose ``except Exception`` buffers an
    is_error event and re-raises — turning every ``request_tool`` escalation on the claude_code backend into
    a permanent error. Defaulting it to ``None`` to avoid that would put authority-blind rows back into the
    same shared partition the other seams read, defeating the mechanism entirely.

    Everything other than ``get``/``put``/``key_for`` delegates to the wrapped cache, so a holder of this
    view can still reach ``get_by_key``, ``resident_cache_keys``, the flush/warm surface, and ``_uid``/
    ``_pid``. Obtaining the raw cache and calling ``get``/``put`` without an authority remains a
    ``TypeError`` — the binding is a convenience for the seams, never an escape hatch.
    """

    partition_cache: ProjectToolCache
    authority: ToolAuthority

    def key_for(self, tool_name: str, params: Mapping) -> str:
        return self.partition_cache.key_for(tool_name, params, authority=self.authority)

    def get(self, tool_name: str, params: Mapping) -> CacheEntry | None:
        return self.partition_cache.get(tool_name, params, authority=self.authority)

    def put(
        self,
        tool_name: str,
        params: Mapping,
        full_result: str,
        *,
        volatile: bool = False,
        guard_findings: tuple = (),
        guard_truncated: bool = False,
    ) -> CacheEntry | None:
        return self.partition_cache.put(
            tool_name,
            params,
            full_result,
            authority=self.authority,
            volatile=volatile,
            guard_findings=guard_findings,
            guard_truncated=guard_truncated,
        )

    def __getattr__(self, name: str) -> Any:
        """Delegate every non-authority-bearing attribute to the wrapped partition cache.

        Guarded against recursion: the two slot names and dunders raise :class:`AttributeError` directly
        rather than re-entering, so a half-constructed view can never loop.
        """
        if name.startswith("__") or name in ("partition_cache", "authority"):
            raise AttributeError(name)
        return getattr(object.__getattribute__(self, "partition_cache"), name)


# ---------- per-project registry + singleton ----------
#
# A second, smaller bounded LRU — one ProjectToolCache per HOT project — mirroring the agent LRU in
# scigent.gateway.runner and the resolve_ids partition cache. The module-level lock + accessor mirror the
# get_state_db singleton idiom exactly (RLock, lazy construct-on-first-call, test-only reset).
_REGISTRY: OrderedDict[tuple[int, int], ProjectToolCache] = OrderedDict()
_REGISTRY_LOCK = threading.RLock()


def get_project_cache(
    user_id: str,
    project_id: str,
    *,
    config: ScigentConfig | None = None,
    state_db: StateDB | None = None,
) -> ProjectToolCache | None:
    """Return the (constructed-on-first-call) :class:`ProjectToolCache` for a ``(user, project)`` partition.

    Resolves the string names to integer FK ids via ``resolve_ids``; if EITHER is ``None`` (the partition
    isn't created yet — creation only happens at session init) returns ``None``, since there is nothing to
    scope a cache to. On a registry hit the cache is promoted to MRU and returned; on a miss a new
    :class:`ProjectToolCache` is built from ``config`` (or ``ScigentConfig.from_env()``) + ``state_db`` (or the
    ``get_state_db`` singleton), inserted, and the oldest cache is evicted while over
    ``config.tool_cache_max_projects``. Locking mirrors the ``get_state_db`` idiom.
    """
    cfg = config or ScigentConfig.from_env()
    db = state_db or get_state_db()
    uid, pid = resolve_ids(user_id, project_id, state_db=db)
    if uid is None or pid is None:
        return None  # partition not created yet — nothing to cache against
    partition = (uid, pid)

    # 1. Resident hit → promote + return under the lock. Else CONSTRUCT the empty cache and release the
    #    lock BEFORE any DB I/O: warm must not run under _REGISTRY_LOCK (it serializes every partition
    #    lookup process-wide, so a cold-start read would stall an unrelated resident HIT — finding 04).
    with _REGISTRY_LOCK:
        cache = _REGISTRY.get(partition)
        if cache is not None:
            _REGISTRY.move_to_end(partition)
            return cache
        cache = ProjectToolCache(
            uid,
            pid,
            state_db=db,
            max_entries=cfg.tool_cache_max_entries,
            hash_chars=cfg.tool_cache_hash_chars,
            ttl_seconds=cfg.tool_cache_ttl_seconds,
            base_budget=cfg.tool_stub_prefix_chars,
            drill_history=cfg.tool_stub_drill_history,
        )

    # 2. OUTSIDE the lock: warm-on-construction — lazily rehydrate this partition's LIVE metadata rows so
    #    recency + membership survive a restart. Best-effort: a cold-start DB hiccup must never break tool
    #    execution (log + swallow). A failed warm leaves _loaded=False (so a later flush prunes nothing —
    #    finding 02) but the cache is still fully usable.
    try:
        cache.warm(db.warm_tool_cache(uid, pid, cache._ttl_seconds or cfg.tool_cache_ttl_seconds))
    except Exception:  # noqa: BLE001 — best-effort warm; never crash the first tool touch
        logger.warning("tool-cache warm failed for partition %s", partition, exc_info=True)

    # 3. RE-ACQUIRE the lock + RE-CHECK the registry (double-checked publication): if another thread
    #    published a cache for this partition while we warmed, discard ours and use theirs. Else publish
    #    ours, then collect over-cap evictions to flush after releasing the lock.
    evicted_caches: list[ProjectToolCache] = []
    with _REGISTRY_LOCK:
        published = _REGISTRY.get(partition)
        if published is not None:
            _REGISTRY.move_to_end(partition)
            cache = published
        else:
            _REGISTRY[partition] = cache
            _REGISTRY.move_to_end(partition)
            # k5: flush before evict — pop the cold projects under the lock, but reconcile them to disk
            # only AFTER releasing it (_flush_cache does a DB write txn and must not hold _REGISTRY_LOCK).
            while len(_REGISTRY) > cfg.tool_cache_max_projects:
                _partition, evicted = _REGISTRY.popitem(last=False)
                evicted_caches.append(evicted)

    # 4. OUTSIDE the lock: reconcile each evicted cold project so its recency/membership isn't lost.
    for evicted in evicted_caches:
        _flush_cache(evicted, db)
    return cache


def _flush_cache(cache: ProjectToolCache, state_db: StateDB | None) -> None:
    """Reconcile one cache's evicted keys + recency to disk in ONE txn — the shared flush primitive.

    Snapshots ``(delete_keys, entries)`` and hands it to ``StateDB.flush_reconcile_tool_cache``: prune ONLY
    the keys this cache explicitly evicted (CASCADE), then upsert the live set's recency. It never does a
    partition-wide ``NOT IN`` — a process-local cache is not authoritative for the whole partition — so a
    stale/partial cache prunes nothing and can't clobber a peer or wipe earlier sessions (SOFT-1722
    root-cause-A). Reused by both :func:`flush_project_cache` (session close) and the registry
    flush-before-evict. BEST-EFFORT: a flush failure is logged + swallowed so it can NEVER propagate into a
    session close or an eviction.
    """
    db = state_db or get_state_db()
    try:
        delete_keys, entries, salvage = cache.snapshot_for_flush()
        db.flush_reconcile_tool_cache(cache._uid, cache._pid, delete_keys, entries)
    except Exception:  # noqa: BLE001 — best-effort; a flush must never break a close or an eviction
        logger.warning("tool-cache flush failed for partition %s", (cache._uid, cache._pid), exc_info=True)
        return
    # F3: salvage failed-prefetch entries — persist each top stub (metadata row + its in-RAM nodes) in ONE
    # atomic put_tool_call so a lost async write becomes a degraded cross-session HIT (top stub servable; a
    # drill into an unexpanded hole is a graceful miss), never a nodes-less phantom. OUTSIDE the lock (DB I/O)
    # and PER-ITEM best-effort: a salvage failure just leaves that entry non-durable = a clean miss on warm,
    # never raises out of a close. On success, latch the entry durable so a later re-flush plain-upserts it.
    for row, node_dicts in salvage:
        try:
            db.put_tool_call(row, node_dicts)
        except Exception:  # noqa: BLE001 — best-effort salvage; a failure is a clean miss, never a crash
            logger.warning("tool-cache salvage persist failed for key %s", row.get("key"), exc_info=True)
            continue
        with cache._lock:
            resident = cache._entries.get(row["key"])
            if resident is not None:
                resident.durable = True


def resident_cache_keys() -> set[str]:
    """Every cache key currently resident in RAM across all ProjectToolCache instances in the registry.

    The in-process lease set for the TTL sweep: a key held by a live cache must not be reclaimed by the
    janitor even if its durable ``last_accessed`` has aged (recency slides in RAM only until flush). Keys are
    partition-unique (the partition is folded into the k3 hash), so a flat set is unambiguous.

    LOCK ORDER: acquire ``_REGISTRY_LOCK``, snapshot the cache list, RELEASE it, THEN take each cache's own
    ``_lock`` — never hold both at once, so this can't deadlock against any registry↔cache ordering elsewhere.
    """
    keys: set[str] = set()
    with _REGISTRY_LOCK:
        caches = list(_REGISTRY.values())
    for c in caches:
        with c._lock:
            keys.update(c._entries.keys())
    return keys


def flush_project_cache(
    user_id: str,
    project_id: str,
    *,
    config: ScigentConfig | None = None,
    state_db: StateDB | None = None,
) -> None:
    """Flush+reconcile a partition's resident cache to disk — LOOKUP-ONLY (never constructs).

    The session-close hook: persist a partition's in-RAM recency/membership before its cache goes cold.
    Resolves the string names to integer ids via ``resolve_ids``; returns silently if either is ``None``
    (partition not created). Acquires ``_REGISTRY_LOCK`` only to READ the resident cache (never held during
    DB I/O); if the partition has no cache resident there is nothing to flush and it returns. Otherwise
    delegates to :func:`_flush_cache` (best-effort — a flush failure never propagates into the close).
    """
    db = state_db or get_state_db()
    uid, pid = resolve_ids(user_id, project_id, state_db=db)
    if uid is None or pid is None:
        return  # partition not created — nothing to flush
    with _REGISTRY_LOCK:
        cache = _REGISTRY.get((uid, pid))  # lookup-only: do NOT construct
    if cache is None:
        return  # not resident — nothing to flush
    _flush_cache(cache, db)


def _reset_singleton_for_tests() -> None:
    """Test-only escape hatch — clear the whole per-project registry under the lock."""
    with _REGISTRY_LOCK:
        _REGISTRY.clear()

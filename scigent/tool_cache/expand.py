"""k8 — the ``expand_tool_result`` internal wire (worker-facing stub expansion; SOFT-1725).

A cached tool result is recorded not as its full body but as a tree of hole-stubs (k2/k3): the worker
sees literal text with inline ``<hash>`` holes, e.g. the served stub ``[tool_result key=k0] A B <k1> K L``.
``<k1>`` is a child node key. :func:`expand_tool_result` opens ONE such hole — one bounded level — and
returns that node's stub (framed in a ``-------- tool_result key=… --------`` block), itself the next
(exponentially-eased) hole layer. Full content only at a genuine leaf.

**Strictly internal.** No YAML manifest, no registry entry, no ``volatile`` flag — the seam (k4) recognizes
``expand_tool_result`` by name and routes here, so it never travels the registry/retrieval path and is
intrinsically outside the cache/stub machinery it drives (nothing to mark volatile, no recursion risk).

**One arg.** ``expand_tool_result(key)`` — the ``<hash>`` the worker was shown. The partition boundary is
the session-bound ``(uid, pid)`` on the resolving :class:`ProjectToolCache` (which the seam picks by
``get_project_cache(user, project)``); ``key`` is just a hash the worker holds, no stronger a capability as
a call key than as a node key, so requiring a separate ``call_key`` argument would add error surface, not
security. Scope is enforced at the storage layer instead (:meth:`ProjectToolCache.resolve_node_scoped`).

The internal *mechanism* stays two-arg (:meth:`ProjectToolCache.advance_frontier` /
:meth:`~ProjectToolCache.get_by_key` are correctly keyed by the call key — the RAM ``CacheEntry`` and its
``nodes``/``frontier`` live under the call). This module BRIDGES the one-arg seam to it:

* ``key`` resolves as a call/root (:meth:`get_by_key` hits — the root reuses its cache key) ⇒ ``call_key ==
  key``, expand the top stub;
* else ``key`` is a deeper node ⇒ find its owning call — in RAM via :meth:`ProjectToolCache.locate`, else via
  the partition-scoped :meth:`ProjectToolCache.resolve_node_scoped` (which also hands back ``cache_key``).
  Node keys are unique per call (``hash(cache_key + NUL + content)``, ``cache_key`` unique per call), so the
  ``node_key → call_key`` mapping is total and unambiguous.

Realizes and closes j5 (SOFT-1590, "tool result cross-turn lookup"). Transcript hygiene — the call/response
plumbing is not recorded, but the partial info it surfaces is promoted + persisted — is owned by k6.
"""

from __future__ import annotations

import concurrent.futures
import logging
import re

from scigent.tool_cache.cache import CacheEntry, ProjectToolCache, get_project_cache
from scigent.tool_cache.driver import reconstruct, reconstruct_bounded, render_stub

logger = logging.getLogger(__name__)

# The tool name the seam (k4) matches to route here — the whole point of the "hot wire": no manifest.
TOOL_NAME = "expand_tool_result"

# Expand-time lookahead depth. The ROOT put front-loads ``_PREFETCH_AHEAD`` (=2) levels, so a first expand
# of an L1 node returns its already-processed stub IMMEDIATELY. Its child holes, though, are still raw
# frontier — so on expand we async-mature JUST those holes ONE level (this constant), enough that the next
# drill is warm without the deeper (ahead=2) over-processing. Kept distinct from ``_PREFETCH_AHEAD`` so the
# root-seed depth and the per-expand step are tuned independently (SOFT-1725).
_EXPAND_AHEAD = 1

# Upper bound on the parallel-expand pool. A batch of ``keys`` is fanned out one thread per key up to this
# cap; excess keys beyond the cap simply queue and run as slots free (sequential batches). Keeps a
# pathologically large batch from spawning an unbounded thread swarm against the shared (locked) cache.
_EXPAND_POOL_CAP = 8

# The worker-facing tool description + input schema. Shared by BOTH execution seams (kernel-direct and the
# claude_code worker wire) so the model sees one consistent tool regardless of provider — it's advertised
# by these constants, never by a registry manifest.
DESCRIPTION = (
    "Reveal the next level of one or more abbreviated tool results. A prior tool result in your context may "
    "appear as a stub like `[tool_result key=k0] head text <hash> tail text`, where each `<hash>` is a "
    "collapsed section. Call this with `keys=[…]` (one OR MORE hashes) to open each ONE level — you get each "
    "section's text with its own sub-sections shown as new `<hash>` holes. Batching several hashes in one call "
    "is encouraged; each opened section is returned in its own `-------- tool_result key=<hash> --------` block "
    "so you can tell them apart. Repeat on deeper hashes to drill further; a section with no holes left is its "
    "complete content. Use this instead of re-running the tool when you need detail that was elided."
)

INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "keys": {
            "type": "array",
            "items": {
                "type": "string",
                "description": "A `<hash>` shown inside an abbreviated tool result (e.g. inside a `[tool_result …]` stub).",
            },
            "minItems": 1,
            "description": "One or more `<hash>` values to open. Pass several to reveal them together in one call.",
        }
    },
    "required": ["keys"],
    "additionalProperties": False,
}


# The served-stub key sentinel — the fixed prefix of :func:`_wrap`. Kept as a module constant so the
# writer (``_wrap``) and the reader (:func:`parse_served_key`, used by k6's compression evictor) share
# ONE literal and can never drift. Deliberately distinct from ``_wrap_expand``'s ``-------- …`` delimiter
# form, so an expand RETURN is never mistaken for a served stub.
_SERVED_KEY_PREFIX = "[tool_result key="

# The SOFT-1308 content-guard open tag that may wrap a served stub at the API boundary. Kept as a constant
# so :func:`parse_served_key`'s prefix anchor never drifts from the real tag.
_GUARD_OPEN = "<untrusted_tool_output"

# Regex for a guard-enveloped served stub. The envelope structure is:
#   <untrusted_tool_output {attrs}>\n{single-line preamble}\n[tool_result key={key}] …
# ``[^\n]*`` matches the preamble (which contains no embedded newlines), anchoring the key sentinel
# to the very FIRST line of the body. A ``[tool_result key=…]`` sentinel buried anywhere later in the
# body (e.g. a volatile Read result quoting a stub) never matches — regardless of whether the key is
# valid hex — because it would appear on line 4+ or mid-line, not at the exact body-start position.
_GUARD_SERVED_RE = re.compile(r"^<untrusted_tool_output[^>]*>\n[^\n]*\n\[tool_result key=([0-9a-f]{8,64})\]")


def _wrap(node_key: str, body: str) -> str:
    """The envelope for a SERVED cached tool result — the k2 stub marker ``[tool_result key=<node_key>]
    <body>``. This is the ORIGINAL tool's stubbed first-view (:func:`render_top_stub`); its format is
    UNCHANGED. The ``key`` lets the worker (and k6's transcript) identify the result. (The separate
    ``expand_tool_result`` RETURN uses the delimiter form :func:`_wrap_expand`; the hole markers `<hash>`
    inside a segment are the same in both.)"""
    return f"{_SERVED_KEY_PREFIX}{node_key}] {body}"


def parse_served_key(text: str) -> str | None:
    """Extract the cache ``key`` from a SERVED stub envelope (:func:`_wrap`'s ``[tool_result key=<k>] …``).

    The single source of truth k6 uses to recognize a recorded ``tool_result`` as a keyed stub and to
    recover its key for the compression breadcrumb — no separate metadata, no key re-derivation.

    **Prefix-anchored and structurally validated** — two paths:

    * **Bare stub** — text begins with ``[tool_result key=``. Key is extracted directly; bare volatile
      results start with their actual content so they fail the prefix check without further validation.
    * **Guard-enveloped stub** — text begins with ``<untrusted_tool_output``. Key is extracted ONLY
      when it appears at the exact body-start position: immediately after the tag line and the
      single-line preamble (``_GUARD_SERVED_RE``). A ``[tool_result key=…]`` sentinel buried anywhere
      later in the body — e.g. a volatile ``Read`` result quoting a stub — does NOT match, because it
      would appear on line 4+ not at ``{preamble}\\n[tool_result key=…]``. Key shape is enforced via
      the regex capture group (``[0-9a-f]{8,64}``), rejecting a non-hex spoof even if it appeared at
      the right structural position.

    Any other leading text returns ``None`` — raw/volatile results, eviction breadcrumbs, and the
    expand-return delimiter form all fail the prefix check."""
    if text.startswith(_SERVED_KEY_PREFIX):
        j = text.find("]", len(_SERVED_KEY_PREFIX))
        if j == -1:
            return None
        return text[len(_SERVED_KEY_PREFIX) : j] or None
    if text.startswith(_GUARD_OPEN):
        m = _GUARD_SERVED_RE.match(text)
        return m.group(1) if m else None
    return None


def _wrap_expand(node_key: str, body: str) -> str:
    """The envelope for the EXPAND tool's RETURN only: a delimiter header ``-------- tool_result key=<node_key>
    --------`` (8 dashes · ``tool_result key=<k>`` · 8 dashes) on its own line, then a newline, then the
    ``<body>``. Distinct from the served-stub :func:`_wrap` on purpose — when ``expand_tool_result`` opens
    several hashes in one call, this framing delimits each opened block so the model can tell them apart. Used
    ONLY on the expand return path (:func:`_expand_node`, :func:`_graceful_miss`); never the first-view serve."""
    return f"-------- tool_result key={node_key} --------\n{body}"


def _graceful_miss(key: str) -> str:
    """A key that outlived its entry (evicted / expired / a restart dropped the RAM working set, or a foreign
    partition) → a plain re-run hint, NOT an exception (SOFT-1725: "graceful miss"). Part of the EXPAND
    return, so it uses the :func:`_wrap_expand` delimiter envelope — a miss block reads identically to a hit
    block within the expand output."""
    return _wrap_expand(
        key,
        "no longer cached (it expired, was evicted, or the process restarted) — "
        "re-run the tool to regenerate this result.",
    )


def render_top_stub(entry: CacheEntry) -> str:
    """The worker-facing TOP stub for a freshly cached entry (the stub-live serve, SOFT-1717): the root
    node rendered with inline ``<hash>`` holes, in the canonical ``[tool_result key=…]`` serve envelope
    (:func:`_wrap` — the ORIGINAL tool's stubbed result; the ``expand_tool_result`` RETURN uses the distinct
    ``-------- … --------`` delimiter, but the ``<hash>`` holes are identical in both). A result below the stub
    bar has a hole-free root, so this renders it verbatim (the whole SANITIZED result — Stage 1 ran at ingest,
    a no-op on clean output). The root node ``nodes[entry.key]`` is the sole source (k3 dropped the
    redundant ``full_result`` RAM copy); an entry with no window (a metadata-only rehydrate) renders empty
    — but the dedup ``get`` never serves such an entry as a hit.

    Leaf-vs-interior is read from the carried ``entry.node_children`` (the explicit child-edge list kept in
    lockstep with ``nodes``), NOT re-derived from value bytes: render the root with ``<hash>`` holes only
    when it is a genuine interior node (non-empty children); a hole-free root or a raw leaf/frontier — whose
    content may contain a lone ``\\x1e`` that ``render_stub`` would mis-render into a phantom ``<hash>`` — is
    emitted VERBATIM."""
    nodes = entry.nodes or {}
    root_value = nodes.get(entry.key, "")
    interior = bool((entry.node_children or {}).get(entry.key))
    return _wrap(entry.key, render_stub(root_value) if interior else root_value)


def serve_view(cache, entry: CacheEntry, session_id: str) -> str:
    """What THIS reader gets for a freshly-cached result: the top stub, or the whole thing.

    The stub tree is always built and stored identically. Cache keys deliberately exclude the session, so
    varying the TREE by session would hand one reader's decision to every other reader of that key — and
    persist it. Varying only the served view keeps the cache session-independent while still letting a
    session that has proven it always drills this tool skip the round trip (see
    :mod:`scigent.tool_cache.drill_history` for the measurement behind that).

    Records the outcome either way, which is what keeps the policy a controller rather than a latch: a
    stub becomes an observation the reader can drill, and a whole-serve advances the probe streak that
    eventually forces another stub. Degrades to :func:`render_top_stub` whenever there is no history, no
    session id, or anything at all goes wrong.
    """
    history = getattr(cache, "_drill_history", None)
    if history is None or not session_id:
        return render_top_stub(entry)
    try:
        if history.should_serve_whole(session_id, entry.tool_name, entry.raw_len):
            history.note_served_whole(session_id, entry.tool_name)
            whole = reconstruct_raw(entry)
            if whole:
                # The ONE line that makes this policy visible in a log. Without it a session silently
                # stops being stubbed and the extra context has no attributable cause — which is the
                # first question anyone debugging a context blow-up will ask.
                logger.info(
                    "drill-history: serving %r whole (%d chars, session %s) — this session drills it",
                    entry.tool_name,
                    len(whole),
                    session_id[:8],
                )
                return whole
        history.note_offered(entry.key, session_id, entry.tool_name)
    except Exception:  # noqa: BLE001 — a heuristic must never break serving a tool result
        logger.warning("drill-history serve decision failed for %r", entry.key, exc_info=True)
    return render_top_stub(entry)


def reconstruct_raw(entry: CacheEntry) -> str:
    """The byte-exact whole SANITIZED result of a cached entry, rebuilt from its RAM node tree (k3: replaces
    the dropped ``full_result`` copy; the cache stores the Stage-1-sanitized bytes, which are byte-identical
    to the raw for clean output and a strict scrub otherwise). :func:`render_top_stub` gives the worker-facing
    ONE-level stub; this gives the complete cached result for a consumer that needs it verbatim — the k6
    transcript body buffered into a ``ToolEvent`` on a cache HIT (execution was skipped, so there is no local
    result to buffer). Empty when the entry has no window (a metadata-only rehydrate, which the dedup ``get``
    never serves as a hit). Best-effort: it can raise on a truncated window, so callers degrade to the stub
    on failure."""
    nodes = getattr(entry, "nodes", None)
    if not nodes:
        return ""
    # Rebuild the DB-shaped node map from the carried structure and reconstruct byte-exact. Using the
    # explicit ``node_children`` (not a bytes re-derivation) makes a raw leaf/frontier whose content holds a
    # lone ``\x1e`` reconstruct verbatim — the branch is KNOWN, never guessed.
    node_children = getattr(entry, "node_children", None) or {}
    nodes_by_key = {k: {"value": v, "children": node_children.get(k, [])} for k, v in nodes.items()}
    return reconstruct(entry.key, nodes_by_key)


def expand_tool_result(
    key: str,
    *,
    cache: ProjectToolCache,
    session_id: str = "",
) -> str:
    """Open ONE bounded level of a cached tool-result stub tree, addressed by node ``key`` (k8).

    ``cache`` is the session's partition-scoped :class:`ProjectToolCache` (the seam resolves it via
    ``get_project_cache``; a ``None`` — partition not created — is handled at the seam, not here).

    IDEMPOTENT: every call resolves + renders the level afresh, with NO memory of past expands. There used
    to be a per-session "already expanded, see above" dedup pointer, but that assumed an append-only context
    — false here (lifecycle-state compresses/summarizes), where the earlier expansion may have been dropped
    from context while its key lingered in the set, so the pointer would reference content that no longer
    exists. The LLM's decision to call expand IS the signal it needs the bytes: if the level is still
    adequately in its context it won't call; if it calls, serve it. So we just serve, every time.

    Returns worker-facing text in every case (never raises): the expanded stub or a graceful-miss re-run
    hint. One level only — the worker drills deeper by feeding back a child ``<hash>``.
    """
    # render_stub shows each hole as ``<key ~Nchars>`` (the size hint helps the LLM prioritize drills); a
    # model may copy the whole span back as the key. Strip any trailing ``~Nchars`` annotation so the bare
    # node key still resolves — mirrors the driver's marker parsers (reconstruct / child_keys).
    key = key.split()[0] if key.split() else key
    call_key, node_key, entry = _resolve(key, cache, session_id)
    if call_key is None:
        return _graceful_miss(key)  # unknown key / foreign partition / call metadata gone

    body = _expand_node(cache, call_key, node_key, entry)
    if body is None:
        return _graceful_miss(node_key)  # beyond what's cached for this call → re-run
    return body


def expand_for_session(
    keys: list[str] | str,
    *,
    user_id: str,
    project_id: str,
    config=None,
    state_db=None,
    session_id: str = "",
) -> str:
    """The seam entry point: resolve THIS session's partition-scoped cache ONCE and expand a LIST of keys.

    Both execution seams call this — the kernel-direct ``_invoke_tool`` (Anthropic/OpenAI + host) and the
    claude_code worker wire (via the kernel's ``on_expand`` callback) — so neither duplicates resolution.
    Turns the session's ``(user_id, project_id)`` strings into the :class:`ProjectToolCache` via
    :func:`get_project_cache` (a single resolve for the whole batch), dedups the requested ``keys``
    preserving first-occurrence order, then expands each surviving key ONE level via
    :func:`expand_tool_result` in parallel (a bounded :class:`~concurrent.futures.ThreadPoolExecutor`, since
    the cache is internally locked and each expand is idempotent). Results are reassembled in the deduped
    INPUT order — never completion order — and joined with a blank line so each block stands apart.

    Never raises. The partition resolve (``get_project_cache`` → ``resolve_ids`` → DB reads) can fault (e.g.
    a locked/corrupt DB); a fault OR a not-yet-created partition (``None``) degrades to one graceful-miss
    block per requested key, so a dead partition still answers each hash the caller asked about. An empty
    ``keys`` list returns the empty string. Per-key, :func:`expand_tool_result` is already contracted
    never-raise, but a stray exception there is caught and substituted with that key's graceful miss so one
    bad key can't sink the whole batch.
    """
    if not keys:
        return ""
    if isinstance(keys, str):
        keys = [keys]
    try:
        cache = get_project_cache(user_id, project_id, config=config, state_db=state_db)
    except Exception:  # noqa: BLE001 — resolve hits the DB; never let a drill raise (contract above)
        logger.warning("expand_for_session: partition resolve failed for keys %r", keys, exc_info=True)
        return "\n\n".join(_graceful_miss(str(k)) for k in keys)
    if cache is None:
        return "\n\n".join(_graceful_miss(str(k)) for k in keys)

    # Dedup preserving first-occurrence order: expand is idempotent, so a duplicate hash in one call is pure
    # waste — collapse it to a single block. ``dict.fromkeys`` gives ordered-unique cheaply. Coerce to ``str``
    # first so the unconditional never-raise contract holds even for an unhashable/non-str element (both seams
    # already pass ``[str(k) …]``; this is defense-in-depth so a direct caller can't trip ``dict.fromkeys``).
    deduped = list(dict.fromkeys(str(k) for k in keys))

    def _one(k: str) -> str:
        # expand_tool_result is contracted never-raise, but guard defensively so one key's fault (e.g. an
        # unexpected cache-internal error) can't sink the whole batch — substitute that key's graceful miss.
        try:
            return expand_tool_result(k, cache=cache, session_id=session_id)
        except Exception:  # noqa: BLE001 — never let one key's failure sink the batch (contract above)
            logger.warning("expand_for_session: expand failed for key %r", k, exc_info=True)
            return _graceful_miss(k)

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(deduped), _EXPAND_POOL_CAP)) as pool:
        # ``map`` yields in submission (= deduped input) order, so the joined output is deterministic and
        # independent of which expand finishes first.
        bodies = list(pool.map(_one, deduped))
    return "\n\n".join(bodies)


def _note_drilled(cache: ProjectToolCache, call_key: str, session_id: str) -> None:
    """Record one resolved drill without letting the optional heuristic affect reveal correctness."""
    history = getattr(cache, "_drill_history", None)
    if history is None or not session_id:
        return
    try:
        history.note_drilled(call_key, session_id)
    except Exception:  # noqa: BLE001 — a heuristic's telemetry must never break a reveal
        logger.debug("drill-history note failed for %r", call_key, exc_info=True)


def _resolve(key: str, cache: ProjectToolCache, session_id: str = "") -> tuple[str | None, str, CacheEntry | None]:
    """Bridge the one-arg ``key`` to ``(call_key, node_key, warm_entry_or_None)``.

    :meth:`get_by_key` resolves ONLY call keys (a root reuses its cache key; a deep node key is not a
    cache-table row, so it misses there cleanly). A deep node is then located in RAM (:meth:`locate`) or,
    failing that, via the partition-scoped DB read (:meth:`resolve_node_scoped`, which also yields the owning
    ``cache_key``). Returns ``call_key=None`` when the key can't be scoped to this partition at all.
    """
    entry = cache.get_by_key(key)
    if entry is not None:
        _note_drilled(cache, key, session_id)
        return key, key, entry  # `key` is a call/root — call_key == node_key == key

    warm = cache.locate(key)  # a deep node still held in a warm entry's window?
    if warm is not None:
        call_key, warm_entry = warm
        _note_drilled(cache, call_key, session_id)
        return call_key, key, warm_entry

    scoped = cache.resolve_node_scoped(key)  # cold deep node — partition-scoped (foreign ⇒ None)
    if scoped is None:
        return None, key, None
    call_key = scoped["cache_key"]
    _note_drilled(cache, call_key, session_id)
    # Rehydrate the call's metadata entry if its row is still live (may be None if the call expired even
    # though this node row lingers pre-cascade); the cold branch below reads nodes from disk regardless.
    return call_key, key, cache.get_by_key(call_key)


# Full reveal on drill (k9): a drill is the reader's DECLARED intent, and answering it with another
# stub re-imposes blindness at the one moment we actually know what the reader wants. Measured on the
# preserved multi-turn spans: 51% of bounded expand responses were nested stubs, 53% of those were
# drilled AGAIN, and 29% of ALL drill traffic was the reader re-drilling a previous drill's response
# (lineage depths reached 3). Serving the whole node instead costs a median of +222 chars per first
# drill (p90 +5,079). So up to this ceiling a drilled node is served WHOLE — no markers, no follow-up
# round trip, no child maturation to schedule. Deliberately the same 20k as the drill-history policy's
# ``_WHOLE_CEILING``: above it, a bounded level with drillable holes remains the honest answer.
_DRILL_REVEAL_CEILING = 20_000


def _node_content(entry: CacheEntry, node_key: str) -> str | None:
    """Byte-exact FULL content of ``node_key`` from the entry's carried window, or ``None``.

    The window is closed under ``children`` (a window-edge child is stored raw as a frontier leaf),
    so :func:`reconstruct` from any window node terminates inside the window and is byte-exact —
    deeper-than-window content rides verbatim inside the frontier values. Best-effort: a truncated
    window degrades to ``None`` and the caller falls back to the bounded one-level render."""
    nodes = getattr(entry, "nodes", None)
    if not nodes or node_key not in nodes:
        return None
    node_children = getattr(entry, "node_children", None) or {}
    try:
        return reconstruct(node_key, {k: {"value": v, "children": node_children.get(k, [])} for k, v in nodes.items()})
    except Exception:  # noqa: BLE001 — a reveal shortcut must never break a drill; fall back to the level
        logger.debug("full-reveal reconstruct failed for %r", node_key, exc_info=True)
        return None


def _persisted_node_content(cache: ProjectToolCache, node_key: str, root: dict) -> str | None:
    """Reconstruct a cold interior node within the reveal ceiling, or return ``None`` for fallback.

    Every descendant read remains partition-scoped. The node-count bound prevents a malicious/corrupt
    fan-out from issuing unbounded reads, while :func:`reconstruct_bounded` stops byte materialization at
    the same 20k ceiling used by warm reveals.
    """
    max_nodes = _DRILL_REVEAL_CEILING
    cache_key = root.get("cache_key")
    pending: list[tuple[str, dict | None]] = [(node_key, root)]
    nodes: dict[str, dict] = {}
    try:
        while pending:
            current_key, supplied = pending.pop()
            if current_key in nodes:
                continue
            if len(nodes) >= max_nodes:
                return None
            node = supplied if supplied is not None else cache.resolve_node_scoped(current_key)
            if node is None or node.get("cache_key") != cache_key:
                return None
            children = list(node.get("children") or [])
            if len(children) > max_nodes - len(nodes):
                return None
            nodes[current_key] = {"value": node["value"], "children": children}
            pending.extend((child, None) for child in reversed(children) if child not in nodes)
        return reconstruct_bounded(node_key, nodes, max_chars=_DRILL_REVEAL_CEILING)
    except Exception:  # noqa: BLE001 — truncated/corrupt/oversize trees fall back to the bounded level
        logger.debug("cold full-reveal reconstruct failed for %r", node_key, exc_info=True)
        return None


def _expand_node(cache: ProjectToolCache, call_key: str, node_key: str, entry: CacheEntry | None) -> str | None:
    """Render ``node_key`` one bounded level, or ``None`` (→ graceful miss). Two paths:

    * **WARM** — the node is in a live ``put`` entry's built window (``entry.nodes`` populated). The node's
      OWN content is already processed (holes present) ⇒ return it immediately. If it's itself a live frontier
      (we drilled PAST the root-seeded window), cut it one level (``ahead=1``) on the caller's thread via
      :meth:`advance_frontier` (sync build, async persist — never blocks, never dumps full), then render.
      Then fire :meth:`schedule_advance` (``ahead=1``) on this node's still-raw frontier CHILD holes only —
      maturing JUST those one level so the next drill is warm. No siblings, no deeper lookahead: the root put
      already front-loaded ``_PREFETCH_AHEAD`` levels, so each expand only tops up one level at the holes it
      just surfaced.
    * **COLD** — no warm window (a metadata-only rehydrate, or evicted): serve what's persisted via the
      partition-scoped node read. An interior node is reconstructed through scoped descendant reads and
      revealed whole at or below 20k; oversize, truncated, or corrupt trees fall back to one level. A childless persisted node
      (a genuine leaf OR a window-edge frontier — indistinguishable in the row) is re-cut at its walk-known
      depth (:meth:`ProjectToolCache.drill_cold`): deterministic ``budget(depth)`` + content-addressing make
      it byte-identical to the warm tree, so a frontier gains holes and a genuine leaf renders verbatim.
      Anything deeper than the persisted window isn't on disk ⇒ ``None`` ⇒ graceful miss.
    """
    if entry is not None and entry.nodes is not None and node_key in entry.nodes:
        # FULL REVEAL first (see _DRILL_REVEAL_CEILING): a childless node's value IS its whole
        # content, and an interior node's whole content reconstructs byte-exact from the window. At or
        # under the ceiling, serve it and stop — no re-cut, no markers, nothing left to mature.
        early = (entry.nodes or {}).get(node_key)
        if early is not None:
            if not (entry.node_children or {}).get(node_key) and len(early) <= _DRILL_REVEAL_CEILING:
                return _wrap_expand(node_key, early)
            if (entry.node_children or {}).get(node_key):
                full = _node_content(entry, node_key)
                if full is not None and len(full) <= _DRILL_REVEAL_CEILING:
                    return _wrap_expand(node_key, full)
        if node_key in (entry.frontier or {}):
            # Outran the seeded window (we drilled past the root prefetch): cut THIS node one level on the
            # caller's thread so we can serve it now. ahead=1 — just enough to render this level, no deeper.
            cache.advance_frontier(call_key, node_key, ahead=_EXPAND_AHEAD)  # outran the window: compute on demand
        value = (entry.nodes or {}).get(node_key)
        if value is None:
            return None
        # Read children AFTER the advance (lockstep-updated by advance_frontier). This is the explicit
        # leaf-vs-interior signal — an interior node renders its holes; a leaf/frontier value (possibly
        # containing a lone \x1e that render_stub would mis-render) is emitted verbatim.
        children = (entry.node_children or {}).get(node_key, [])
        # This node's content is already processed (holes present) → we return it immediately. Its child
        # holes are still raw frontier, so async-mature JUST them ONE level (ahead=1) so the next drill into a
        # hole is warm — no siblings, no deeper lookahead. ONE batched enqueue (schedule_advance_many) rather
        # than a call per child: all frontier children ride the cache's single advance-queue consumer, so an
        # expand adds no per-hole daemon (bounded bg-thread fan-out).
        frontier_children = [c for c in children if c in (entry.frontier or {})]
        if frontier_children:
            cache.schedule_advance_many(call_key, frontier_children, ahead=_EXPAND_AHEAD)
        return _wrap_expand(node_key, render_stub(value) if children else value)

    # COLD: no in-memory window. Serve the persisted node (partition-scoped).
    node = cache.resolve_node_scoped(node_key)
    if node is None:
        return None
    if not node["children"] and len(node["value"]) <= _DRILL_REVEAL_CEILING:
        # FULL REVEAL, cold childless: the persisted value IS the whole content (leaf or frontier
        # alike), so at or under the ceiling there is nothing to re-cut — serve it and stop.
        return _wrap_expand(node_key, node["value"])
    if node["children"]:
        full = _persisted_node_content(cache, node_key, node)
        if full is not None:
            return _wrap_expand(node_key, full)
        return _wrap_expand(node_key, render_stub(node["value"]))  # interior: already cut → render one level
    # Childless on disk = a genuine leaf OR a window-edge frontier (the row has no is-drillable flag). Re-cut
    # its value at its walk-known depth — deterministic + content-addressed, so byte-identical to the warm
    # tree (SOFT-1720 arch doc): a frontier gains holes to drill; a genuine leaf re-cuts to itself → verbatim.
    recut = cache.drill_cold(
        node_key,
        value=node["value"],
        cache_key=node["cache_key"],
        base_budget=node.get("effective_base_budget"),
    )
    # Locate THIS node in the re-cut dicts to read its explicit child-edge list — the same
    # leaf-vs-interior signal the WARM path and render_top_stub consult (never a bytes re-derivation).
    # A frontier gains holes (interior ⇒ render one level); a genuine leaf stays childless (⇒ verbatim,
    # so a raw leaf holding a doubled \x1e or a lone \x1e is never mangled by render_stub). If drill_cold
    # couldn't recover depth (None), the value is the untouched persisted leaf ⇒ also verbatim.
    recut_node = next((n for n in recut if n["key"] == node_key), None) if recut is not None else None
    value = node["value"] if recut_node is None else recut_node["value"]
    interior = bool(recut_node and recut_node.get("children"))
    return _wrap_expand(node_key, render_stub(value) if interior else value)

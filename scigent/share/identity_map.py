"""Session-id pseudonymisation for a shared session tree (SOFT-3072 / T1b).

Raw session ids must not appear in anything a share hands out. But ``[REDACTED_ID]``
everywhere destroys the thing worth reading — which specialist produced which figure, which
child the host delegated to twice. So ids are **pseudonymised consistently, not erased**:

    a3f9c2e1  ->  host
    7b1e4d90  ->  specialist-1        (the host's first delegate, persona-named)
    c04a88fe  ->  specialist-2
    1f77ab30  ->  specialist-1.1      (a delegate OF specialist-1 — lineage stays visible)

Two halves, and the split is the whole point:

:func:`assign_labels` derives the public handles from **tree position + persona**, so they are
readable, structural and deterministic — re-freezing the same tree at the same watermark yields
identical labels, which is what makes two exports diffable.

:func:`pseudonymise` performs the substitution and is **map-driven, never shape-driven**. A
session id is ``uuid.uuid4().hex[:8]`` (:data:`SESSION_ID_LEN`, mirroring ``db._SESSION_ID_LEN``):
8 lowercase hex characters, which is also the shape of a git short SHA, a CRC32, an ``#RRGGBBAA``
colour and any number of base64 fragments. Masking by shape would repeat the over-masking mistake
the path pass made before ``_qualifies_as_absolute`` learned to demand two segments — except that
here the collateral damage would be silent, because a mangled commit hash still looks like a
commit hash. So:

1. **Known member ids are substituted as exact literals.** Zero false positives, zero misses.
2. **Anything else that is id-shaped is a candidate, not a hit.** The candidates are handed to an
   injected ``confirm_ids`` oracle, which the caller backs with ONE
   ``SELECT id FROM sessions WHERE id IN (…)``. Confirmed non-members become ``other-session-1``,
   ``other-session-2`` in first-appearance order: traceable inside the document, meaningless
   outside it, carrying no hint of what they are. **Everything the oracle does not confirm is
   left completely alone**, because it was never a session id.

The module is pure apart from that injected oracle, so the pass is testable without a database.

ORDERING — this pass runs **after** the absolute-path rewrite in ``redact.py``. The other way
round, ``/Users/x/TARASessions/<real id>/out.csv`` becomes ``[workspace]/TARASessions/<real
id>/out.csv`` *after* the ids were masked, and the share ships the raw id in a surviving path
segment. Path rewriting shortens paths but never rewrites their trailing segments, so
path-then-ids is the only safe order.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from dataclasses import dataclass

from scigent.share.contract import ShareMember

#: Length of a session id — ``uuid.uuid4().hex[:8]``. Mirrors ``scigent.state.db._SESSION_ID_LEN``
#: deliberately rather than importing it: this module must stay importable (and testable)
#: without SQLAlchemy or a database. ``tests/share/test_identity_map.py`` asserts the two agree,
#: so the mirror cannot drift silently.
SESSION_ID_LEN = 8

#: The root of a shared tree. Always this, whatever its persona is called.
HOST_LABEL = "host"

#: Used when a delegate has no persona recorded. ``specialist`` rather than ``delegate`` or
#: ``child`` because the label is read by humans in a research document, where "specialist-2
#: produced figure 3" is a sentence and "child-2 produced figure 3" is not.
FALLBACK_STEM = "specialist"

#: A real session that is NOT in the shared tree. Numbered in first-appearance order.
OTHER_SESSION_STEM = "other-session"

#: How much of a persona name survives into a label. Long enough for any real persona id, short
#: enough that a pathological one cannot make a label unreadable.
_MAX_STEM_LEN = 24

#: Namespace noise on our own persona ids (``scigent_host``, ``scigent_librarian``): it is true of every
#: persona, so it distinguishes nothing and only costs width.
_STEM_NOISE_PREFIX = "scigent-"

_NON_STEM_RE = re.compile(r"[^a-z0-9]+")

#: What a persona id must LOOK like before any of it is allowed into a label.
#:
#: The same charset ``snapshot.safe_persona`` and ``_safe_tool_name`` admit, and here for the same
#: reason: a label is persona-derived, and an export renders labels, so ``_stem`` is a second door
#: for deployment-authored free text into a document that leaves the server. It used to be a
#: REPAIRING door — every non-alphanumeric run became ``-`` — which is precisely the
#: character-by-character substitution ``_safe_tool_name`` rejects: ``/Users/victim/private``
#: became the label ``users-victim-private-1``, still naming the user and the project, and the
#: 24-character bound was all that stood between a longer persona and more of it.
#:
#: Fail closed instead: a persona that is not a plain identifier yields
#: :data:`FALLBACK_STEM`, so the delegate is ``specialist-2`` — which is what a delegate with no
#: recorded persona already gets, and it is still a true statement about the tree. Nothing
#: legitimate is refused: persona ids are registry identifiers (``scigent_host``, ``librarian``,
#: ``delegated_worker``).
_PERSONA_SHAPE_RE = re.compile(r"[A-Za-z0-9_-]+")

#: Maximal runs of lowercase hex. ONE unbounded character class, no alternation and no nested
#: quantifier, so the scan is linear in the length of the input — the property ``redact.py``
#: learned the hard way when a scheme regex with a leading unbounded quantifier turned an 8 MiB
#: base64 payload into a 20x cost. Session ids are lowercase (``uuid4().hex``), so an uppercase
#: ``#A3F9C2E1`` colour is not even a candidate.
#:
#: Matching maximal RUNS (rather than 8 characters with lookarounds) is what makes a full-length
#: SHA safe by construction: ``a3f9c2e1b2d4…`` is one 40-character run, so no 8-character window
#: inside it is ever offered to the oracle. An id glued to non-hex text
#: (``msg_a3f9c2e1``, ``/TARASessions/a3f9c2e1/out.csv``, ``data-session="a3f9c2e1"``) still
#: yields a run of exactly 8, because none of ``_ / " =`` are hex.
_HEX_RUN_RE = re.compile(r"[0-9a-f]+")


@dataclass(frozen=True, slots=True)
class TreeNode:
    """One session in the tree being frozen, as the pin builder reads it out of ``sessions``.

    Deliberately a plain value object rather than a DB row: label assignment is pure, so it can
    be exercised with four lines of literals instead of a fixture tree.
    """

    session_id: str
    parent_session_id: str | None = None
    #: ``sessions.active_agent_id`` — the persona that ran this session.
    persona: str | None = None
    title: str = ""
    #: The parent message whose ``tool_use`` spawned this session — the child->host DEEP-LINK
    #: target, and nothing else. It is legitimately ``None`` mid-execution (the delegating turn is
    #: not persisted while the delegate is still running, and publishing mid-run is a headline
    #: feature), which is honest for a jump target — an absent affordance — and disqualifying for
    #: an order key. It does NOT decide sibling numbering; see :attr:`spawn_order`.
    spawn_message_id: int | None = None
    #: The SIBLING ORDER KEY: this session's 1-based rank among the children of its parent, in
    #: creation order (``db._SHARE_TREE_SQL``'s ``ROW_NUMBER() OVER (PARTITION BY
    #: parent_session_id ORDER BY started_at, sort_ns, id)``). A delegate row is INSERTed by the
    #: ``delegate_task`` call that spawns it, so creation order IS spawn order, and it is durable
    #: the instant the child exists — never NULL for a row that came from the store. Optional here
    #: only so a legacy row, or a test constructing four literals, still labels deterministically.
    spawn_order: int | None = None


# --------------------------------------------------------------------------------------
# Label assignment
# --------------------------------------------------------------------------------------


def _stem(persona: str | None) -> str:
    """Persona id -> the readable part of a label. Never empty, never contains ``.`` or ``-``
    runs that could be confused with the structural separators.

    SHAPE GATE FIRST (:data:`_PERSONA_SHAPE_RE`), then the cosmetic normalisation. A persona that
    is not a plain identifier is not repaired into a label — it is replaced by
    :data:`FALLBACK_STEM`, because half of an org's project name is still that project's name.
    Labels already frozen into a ``SnapshotPin`` are unaffected: a pin stores its labels, and this
    function only names the next freeze.
    """
    raw = (persona or "").strip()
    if not _PERSONA_SHAPE_RE.fullmatch(raw):
        return FALLBACK_STEM
    cleaned = _NON_STEM_RE.sub("-", raw.lower()).strip("-")
    if cleaned.startswith(_STEM_NOISE_PREFIX) and len(cleaned) > len(_STEM_NOISE_PREFIX):
        cleaned = cleaned[len(_STEM_NOISE_PREFIX) :]
    cleaned = cleaned[:_MAX_STEM_LEN].strip("-")
    return cleaned or FALLBACK_STEM


def _sibling_order(node: TreeNode) -> tuple[int, int, str]:
    """Spawn order, with a total tiebreak so assignment is deterministic for ANY input order.

    ``spawn_order`` is the meaningful key, and it is meaningful *because* it comes from lineage:
    the child's own row records when it was created, so it is known from the instant the delegate
    exists and stays known while the delegate is still running.

    It is deliberately NOT ``spawn_message_id``. That edge lives in the PARENT's delegating turn,
    which is unpersisted for as long as the child is executing — so on a share published
    mid-execution it is ``None`` for every sibling, and ordering on it would quietly collapse to
    the ``session_id`` tiebreak while the label still *claimed* to say "the host's second
    delegate". Numbering that means something only after the run finishes is worse than numbering
    that never meant anything, because nothing on the page says which one you are reading.

    ``spawn_order`` is optional here (a legacy row, a caller building literals), so rows that lack
    it sort after every row that has one and ``session_id`` breaks the remaining ties — arbitrary,
    but stable across freezes, which is the property that keeps two exports diffable.
    """
    return (0, node.spawn_order, node.session_id) if node.spawn_order is not None else (1, 0, node.session_id)


def assign_labels(tree: Iterable[TreeNode], *, root_session_id: str | None = None) -> dict[str, ShareMember]:
    """Real session id -> :class:`ShareMember`, with the public handle filled in.

    The rules, in full:

    * the root is :data:`HOST_LABEL`;
    * a child of the root is ``<persona-stem>-<n>``, where ``n`` is its **1-based position among
      its siblings in spawn order** (:func:`_sibling_order`, keyed on ``TreeNode.spawn_order``) —
      so ``specialist-2`` is the host's second delegate, and the number means something rather
      than merely disambiguating;
    * a deeper delegate is ``<parent label>.<n>``, which keeps the lineage on the face of the
      label: ``specialist-1.1`` is the first delegate of the host's first delegate;
    * a missing persona — or one that is not a plain identifier, see :func:`_stem` — falls back to
      :data:`FALLBACK_STEM`.

    Deliberately NOT ``S1.2``: a bare dotted-numeric handle reads as a citation or a version
    number, not as a name. Every label here opens with a word.

    Labels are unique by construction. At depth 1 the trailing ``-<n>`` is the sibling index, so
    two labels can only collide if the stems AND the indices match; deeper, the parent prefix is
    already unique and stems can never contain ``.``. The uniqueness check below is therefore a
    guard against a future edit to these rules, not against the data — a duplicate label would
    mean two different sessions resolving from one public handle, which is the failure that
    turns a pseudonym map into an authorization hole.

    Raises ``ValueError`` if the input is not exactly one rooted tree: no root, two roots, a node
    whose parent is missing from the set, or a cycle. The caller enumerates the tree with the
    recursive ``delegate_tree_ids`` CTE, so any of those means the enumeration is wrong, and
    labelling a broken tree would paper over it.
    """
    nodes = list(tree)
    by_id: dict[str, TreeNode] = {}
    for node in nodes:
        if node.session_id in by_id:
            raise ValueError(f"duplicate session in tree: {node.session_id!r}")
        by_id[node.session_id] = node
    if not by_id:
        return {}

    detached = [n.session_id for n in nodes if n.parent_session_id is None or n.parent_session_id not in by_id]
    if root_session_id is None:
        if len(detached) != 1:
            raise ValueError(f"tree must have exactly one root, found {len(detached)}: {sorted(detached)}")
        root_session_id = detached[0]
    elif root_session_id not in by_id:
        raise ValueError(f"root {root_session_id!r} is not in the tree")

    children: dict[str, list[TreeNode]] = {sid: [] for sid in by_id}
    for node in nodes:
        parent = node.parent_session_id
        if node.session_id != root_session_id and parent in children:
            children[parent].append(node)
    for kids in children.values():
        kids.sort(key=_sibling_order)

    members: dict[str, ShareMember] = {}
    labels_seen: set[str] = set()
    # Breadth-first from the root, so a parent always has its label before its children need it.
    queue: deque[tuple[str, str, str | None]] = deque([(root_session_id, HOST_LABEL, None)])
    while queue:
        session_id, label, parent_label = queue.popleft()
        if label in labels_seen:  # pragma: no cover - unreachable by the rules above
            raise ValueError(f"duplicate label {label!r} for session {session_id!r}")
        labels_seen.add(label)
        node = by_id[session_id]
        members[session_id] = ShareMember(
            session_id=session_id,
            label=label,
            parent_label=parent_label,
            spawn_message_id=node.spawn_message_id,
            title=node.title,
            persona=node.persona,
        )
        for index, child in enumerate(children[session_id], start=1):
            child_label = f"{_stem(child.persona)}-{index}" if label == HOST_LABEL else f"{label}.{index}"
            queue.append((child.session_id, child_label, label))

    if len(members) != len(by_id):
        unreachable = sorted(set(by_id) - set(members))
        raise ValueError(f"sessions unreachable from root {root_session_id!r}: {unreachable}")
    return members


# --------------------------------------------------------------------------------------
# Substitution
# --------------------------------------------------------------------------------------


def _label_by_id(members: Mapping[str, ShareMember] | Iterable[ShareMember]) -> dict[str, str]:
    """Accepts either :func:`assign_labels`' return value or ``SnapshotPin.members``."""
    values = members.values() if isinstance(members, Mapping) else members
    return {m.session_id: m.label for m in values}


def pseudonymise(
    text: str,
    *,
    members: Mapping[str, ShareMember] | Iterable[ShareMember],
    confirm_ids: Callable[[frozenset[str]], Iterable[str]],
    aliases: MutableMapping[str, str] | None = None,
) -> tuple[str, dict[str, str]]:
    """Replace session ids in *text* with their public handles. Returns ``(text, applied)``.

    ``applied`` maps every real id that OCCURRED here to what it was replaced with — the members'
    labels plus any ``other-session-N`` minted along the way. Ids that do not occur are absent,
    so the map doubles as "what did this string actually leak".

    ``confirm_ids`` is the injected oracle: it receives the id-shaped tokens that are **not**
    tree members and returns the subset that really are sessions. It is called **at most once**
    per invocation, and not at all when there is nothing to ask about. Back it with one
    ``SELECT id FROM sessions WHERE id IN (…)``; it is an exact lookup, which is the only kind of
    answer this pass will act on.

    ``aliases`` optionally threads the ``other-session-N`` numbering across calls, so a document
    rendered string-by-string gives one non-member session ONE handle throughout instead of
    restarting at 1 in every block. It holds non-member aliases only; members are named by
    ``members``. Pass the same dict for the whole document.

    RUNS AFTER THE PATH REWRITE — see the module docstring. Running it first leaves the real id
    in the trailing segments of ``[workspace]/TARASessions/<id>/out.csv``.
    """
    if not text:
        return text, {}
    labels = _label_by_id(members)

    # One linear scan. Every hit is recorded as a span here and resolved after the oracle has
    # answered, so the oracle is asked once for the whole string rather than once per candidate.
    spans: list[tuple[int, int, str]] = []
    candidates: list[str] = []
    seen: set[str] = set()
    for run in _HEX_RUN_RE.finditer(text):
        start, end = run.span()
        if end - start == SESSION_ID_LEN:
            token = run.group(0)
            spans.append((start, end, token))
            if token not in labels and token not in seen:
                seen.add(token)
                candidates.append(token)
        elif end - start > SESSION_ID_LEN and labels:
            # A run longer than an id is not a candidate: an 8-character window inside a
            # 40-character SHA is exactly the false positive this pass refuses to generate, and
            # asking the oracle about it would risk masking a random slice of a commit hash.
            # KNOWN member ids are different — they are already confirmed real, so an occurrence
            # inside a longer hex run is a leak wherever it sits, and "zero misses" means here
            # too.
            at = start
            while at + SESSION_ID_LEN <= end:
                token = text[at : at + SESSION_ID_LEN]
                if token in labels:
                    spans.append((at, at + SESSION_ID_LEN, token))
                    at += SESSION_ID_LEN
                else:
                    at += 1

    alias_map: MutableMapping[str, str] = aliases if aliases is not None else {}
    if candidates:
        unknown = frozenset(c for c in candidates if c not in alias_map)
        confirmed = set(confirm_ids(unknown)) if unknown else set()
        for candidate in candidates:  # first-appearance order
            if candidate in alias_map or candidate not in confirmed:
                continue
            alias_map[candidate] = f"{OTHER_SESSION_STEM}-{len(alias_map) + 1}"

    applied: dict[str, str] = {}
    parts: list[str] = []
    cursor = 0
    for start, end, token in spans:
        replacement = labels.get(token) or alias_map.get(token)
        if replacement is None:
            continue  # never confirmed as a session: a SHA, a colour, a CRC. Leave it alone.
        parts.append(text[cursor:start])
        parts.append(replacement)
        cursor = end
        applied[token] = replacement
    if not applied:
        return text, {}
    parts.append(text[cursor:])
    return "".join(parts), applied


__all__ = [
    "FALLBACK_STEM",
    "HOST_LABEL",
    "OTHER_SESSION_STEM",
    "SESSION_ID_LEN",
    "TreeNode",
    "assign_labels",
    "pseudonymise",
]

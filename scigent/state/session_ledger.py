"""The session ledger: one per session, always present, survives compaction.

Pinned interface: ``LEDGER_ONLY.md`` section 4 beside this file (it supersedes ``SESSION_LEDGER.md``
sections 4, 5 and 7.6). The data types here are final. The renderer is the ONE authoritative home
of every model-facing ledger rendering (compaction re-injection, load-time re-injection,
``@ledger:<id>`` references, the ``ledger`` tool's ``view``/``get``).

Dynamic granularity (``LEDGER_ONLY.md`` 4.3-4.5) also lives here: :func:`plan_ledger_folds` is the
pure, deterministic planner that decides WHEN the top level is compressed and WHAT is folded;
``StateDB.apply_ledger_folds`` executes a plan. Folding never deletes or reparents: a folded node
keeps its ``parent_id`` and only gains ``folded_into`` (its group, which becomes its DISPLAY
parent). This module imports nothing from ``scigent.state`` so ``state/models.py`` can import its
vocabularies without a cycle.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field

LedgerNodeKind = Literal[
    "goal",
    "question",
    "decision",
    "fact",
    "result",
    "artifact",
    "note",
    "group",
    "contract",
    "criteria",
    "criterion",
    "sub_result",
    "update",
    "issue",
    "verdict",
    "unit",
]
LedgerNodeStatus = Literal["active", "resolved", "superseded"]
LedgerSourceKind = Literal["turn", "tool", "delegation", "user", "file", "fold", "envelope", "check"]
LedgerVerdict = Literal["met", "unmet", "unknown"]
LedgerVerdictState = Literal["met", "unmet", "unknown", "pending"]

_T = TypeVar("_T")

#: The full stored vocabulary (the DB CHECKs are built from these).
LEDGER_NODE_KINDS: tuple[str, ...] = (
    "goal",
    "question",
    "decision",
    "fact",
    "result",
    "artifact",
    "note",
    "group",
    "contract",
    "criteria",
    "criterion",
    "sub_result",
    "update",
    "issue",
    "verdict",
    "unit",
)
LEDGER_NODE_STATUSES: tuple[str, ...] = ("active", "resolved", "superseded")
LEDGER_SOURCE_KINDS: tuple[str, ...] = ("turn", "tool", "delegation", "user", "file", "fold", "envelope", "check")
#: Kinds a writer (the ``ledger`` tool, the user, the recorder) may create. An explicit tuple: the
#: ``group``/``unit`` collapse nodes and the contract-unit kinds are minted only by the store
#: (``StateDB.apply_ledger_folds`` / ``apply_ledger_unit_plan`` / ``add_ledger_verdicts``).
AUTHORED_LEDGER_NODE_KINDS: tuple[str, ...] = ("goal", "question", "decision", "fact", "result", "artifact", "note")
#: Kinds drawn and rendered COLLAPSED (members hang under them via ``folded_into``).
COLLAPSED_LEDGER_KINDS: tuple[str, ...] = ("group", "unit")
#: A verdict node's title (``kind='verdict'``), newest by ``seq`` wins per criterion.
LEDGER_VERDICTS: tuple[str, ...] = ("met", "unmet", "unknown")
#: A criterion's displayed state: a verdict, or ``pending`` while it has no verdict node yet.
LEDGER_VERDICT_STATES: tuple[str, ...] = ("met", "unmet", "unknown", "pending")
#: Result-like kinds an envelope attaches under the open contract.
LEDGER_ATTACH_KINDS: tuple[str, ...] = ("result", "sub_result", "update", "issue", "question")
#: Verdict passes (``verdict:<criterion_id>:<pass>`` is the idempotency key).
LEDGER_VERDICT_PASSES: tuple[str, ...] = ("det", "llm", "skip")

MAX_LEDGER_TITLE_CHARS = 200
MAX_LEDGER_DETAIL_CHARS = 8000
MAX_LEDGER_SOURCE_REF_CHARS = 256
MAX_LEDGER_NODES_PER_SESSION = 5000
MAX_LEDGER_DEPTH = 16
#: Hard ceiling for any rendered block; callers pass a smaller budget.
MAX_LEDGER_RENDER_CHARS = 8000

#: Node ids are 10 lowercase hex chars, unique within a session. ``@ledger:<node_id>`` addresses a
#: node of the composing session.
LEDGER_NODE_ID_PATTERN = r"[0-9a-f]{10}"
LEDGER_NODE_ID_RE = re.compile(rf"^{LEDGER_NODE_ID_PATTERN}$")
LEDGER_REF_TOKEN_RE = re.compile(rf"@ledger:({LEDGER_NODE_ID_PATTERN})\b")

# -- dynamic granularity (LEDGER_ONLY.md 4.3). First guesses; tests pin behavior, not wisdom. ----
FOLD_MIN_NODES = 24  # never fold below this many visible (top-level) nodes
FOLD_BUDGET_BASE = 24
FOLD_BUDGET_PER_IDEA = 6
FOLD_BUDGET_MAX = 96
FOLD_BRANCHING_MAX = 6.0  # mean visible fan-out of internal visible nodes
FOLD_ROOTS_MAX = 12
FOLD_KEEP_RECENT_LEAVES = 3  # newest machine leaves per parent stay unfolded (matches render's cap)
FOLD_MIN_RUN = 3  # a NEW leaf group needs at least this many members
FOLD_KEEP_RECENT_ROOTS = 6
FOLD_ERA_SIZE = 6  # an era group is created with exactly this many roots

#: Share snapshot cap (LEDGER_ONLY.md 3.2 / D18).
SHARE_LEDGER_MAX_NODES = 2000

#: Workspace files the recorder turns into ``artifact`` nodes (LEDGER_ONLY.md 4.2).
ARTIFACT_FILE_EXTS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".svg", ".pdf", ".csv", ".tsv", ".json", ".h5ad", ".parquet", ".xlsx", ".html", ".md"}
)

_STRICT = ConfigDict(extra="forbid", frozen=True)


class LedgerAnchor(BaseModel):
    """The node's source point: what 'Fork from here' and 'Jump to turn' resolve against."""

    model_config = _STRICT

    session_id: str
    turn_id: int | None = None
    message_id: int | None = None  # messages.id — the fork watermark basis
    message_uuid: str | None = None  # CLI transcript entry uuid, when known


class LedgerNode(BaseModel):
    model_config = _STRICT

    node_id: str = Field(pattern=f"^{LEDGER_NODE_ID_PATTERN}$")
    parent_id: str | None = None
    kind: LedgerNodeKind
    status: LedgerNodeStatus = "active"
    superseded_by: str | None = None
    title: str = Field(min_length=1, max_length=MAX_LEDGER_TITLE_CHARS)
    detail: str = Field(default="", max_length=MAX_LEDGER_DETAIL_CHARS)
    source_kind: LedgerSourceKind
    source_ref: str | None = Field(default=None, max_length=MAX_LEDGER_SOURCE_REF_CHARS)
    anchor: LedgerAnchor
    created_at: str  # ISO-8601 UTC
    updated_at: str  # ISO-8601 UTC
    seq: int  # session_ledger_nodes.id — insertion order key
    #: The fold group this node is a member of (its DISPLAY parent); None when not folded. Groups
    #: are never members.
    folded_into: str | None = None
    #: Only meaningful on a ``group``: the model/user retitled it, so fold passes keep the title.
    title_pinned: bool = False


class LedgerNodeCreate(BaseModel):
    """Write request for ``StateDB.add_ledger_node`` (node_id/timestamps/seq are minted by the store).

    ``kind="group"`` and ``source_kind="fold"`` type-check but are refused by the store
    (``invalid_request``): groups are created only by folding.
    """

    model_config = _STRICT

    kind: LedgerNodeKind
    title: str = Field(min_length=1, max_length=MAX_LEDGER_TITLE_CHARS)
    detail: str = Field(default="", max_length=MAX_LEDGER_DETAIL_CHARS)
    parent_id: str | None = None
    status: LedgerNodeStatus = "active"
    source_kind: LedgerSourceKind
    source_ref: str | None = Field(default=None, max_length=MAX_LEDGER_SOURCE_REF_CHARS)
    anchor_turn_id: int | None = None
    anchor_message_id: int | None = None
    anchor_message_uuid: str | None = None


class SessionLedgerView(BaseModel):
    """Every consumer's read model. ``revision`` = ``sessions.ledger_revision`` (0 = empty ledger)."""

    model_config = _STRICT

    session_id: str
    revision: int = 0
    nodes: tuple[LedgerNode, ...] = ()
    total: int = 0
    active_total: int = 0
    truncated: bool = False
    #: The session's code-dev active directory (``sessions.active_dir``, logical path) for the ledger
    #: header, or ``None``. No node is written per directory change: the row is the truth.
    active_dir: str | None = None


class LedgerError(ValueError):
    """A refused ledger write. ``code`` is a stable snake_case machine code.

    Codes: ``unknown_parent``, ``depth_exceeded``, ``ledger_full``, ``unknown_node``,
    ``node_superseded``, ``invalid_status``, ``invalid_request``.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def ledger_title(text: str) -> str:
    """The first non-blank line of ``text``, whitespace-collapsed and bounded to a node title.

    Returns '' for blank input (callers supply a fallback)."""
    first = next((line for line in str(text or "").splitlines() if line.strip()), "")
    title = " ".join(first.split())
    if len(title) > MAX_LEDGER_TITLE_CHARS:
        title = title[: MAX_LEDGER_TITLE_CHARS - 1].rstrip() + "\u2026"
    return title


# ---------------------------------------------------------------------------------------------
# Contract units (ledger v2): evidence detail, graph visibility, verdicts, the store's plan types.
# ---------------------------------------------------------------------------------------------

#: The evidence block marker inside a result-like node's detail. Authored ONLY here.
_EVIDENCE_HEADER = "Evidence:"
_EVIDENCE_BULLET = "- "
#: One evidence pointer is clipped to this many characters (a pointer is a path / region / test id).
MAX_LEDGER_EVIDENCE_POINTER_CHARS = 1000


def _evidence_block(evidence: Sequence[str], room: int) -> str:
    """``Evidence:`` plus one bullet per (flattened, non-blank) pointer, dropping trailing pointers
    that do not fit in ``room`` characters; '' when no pointer is left."""
    lines: list[str] = []
    used = len(_EVIDENCE_HEADER)
    for raw in evidence:
        ptr = " ".join(str(raw or "").split())
        if not ptr:
            continue
        line = _EVIDENCE_BULLET + ptr[:MAX_LEDGER_EVIDENCE_POINTER_CHARS]
        if used + 1 + len(line) > room:
            break
        lines.append(line)
        used += 1 + len(line)
    return "\n".join([_EVIDENCE_HEADER, *lines]) if lines else ""


def compose_evidence_detail(msg: str, evidence: Sequence[str]) -> str:
    """The detail of a result-like node: ``msg``, then (when there is evidence) a blank line,
    ``Evidence:`` and one ``- <pointer>`` line per pointer. The one home of this format
    (:func:`ledger_evidence` is its inverse).

    The total never exceeds ``MAX_LEDGER_DETAIL_CHARS``: ``msg`` is clipped first; the evidence
    block is never clipped for the message's sake (only pointers that alone overflow the cap are
    dropped from its end)."""
    body = str(msg or "").strip()
    block = _evidence_block(evidence, MAX_LEDGER_DETAIL_CHARS)
    if not block:
        return _clip(body, MAX_LEDGER_DETAIL_CHARS)
    if not body:
        return block
    room = MAX_LEDGER_DETAIL_CHARS - len(block) - 2
    clipped = _clip(body, room)
    return f"{clipped}\n\n{block}" if clipped else block


def split_evidence_detail(detail: str) -> tuple[str, tuple[str, ...]]:
    """``(msg, evidence pointers)`` of a detail written by :func:`compose_evidence_detail`.

    A detail with no trailing evidence block returns ``(detail, ())``."""
    text = str(detail or "")
    marker = "\n\n" + _EVIDENCE_HEADER + "\n"
    candidates: list[tuple[str, str]] = []
    at = text.rfind(marker)
    if at > 0:
        candidates.append((text[:at], text[at + len(marker) :]))
    if text.startswith(_EVIDENCE_HEADER + "\n"):
        candidates.append(("", text[len(_EVIDENCE_HEADER) + 1 :]))
    for msg, block in candidates:
        lines = block.split("\n")
        if all(line.startswith(_EVIDENCE_BULLET) and line[len(_EVIDENCE_BULLET) :].strip() for line in lines):
            return msg, tuple(line[len(_EVIDENCE_BULLET) :] for line in lines)
    return text, ()


def ledger_evidence(detail: str) -> tuple[str, ...]:
    """The evidence pointers of a result-like node's detail; ``()`` when it has no evidence block."""
    return split_evidence_detail(detail)[1]


def ledger_graph_visible(node: object, by_id: Mapping[str, object] | None = None) -> bool:
    """Whether ``node`` belongs in the ledger GRAPH (pre-context, the Qt graph, the drill-in pane,
    the share export). The one home of the rule; ``by_id`` is accepted for callers that hold it.

    Hidden: legacy machine nodes (``source_kind`` ``tool`` / ``delegation``: delegations live in
    the Subagents tab); ``verdict`` nodes (shown as a dot on their criterion); root ``artifact``
    nodes (they live in the Artifacts tab); legacy tool-step fold groups (``fold:leaf:``). Legacy
    goals stay visible as history. Duck-typed on ``kind``/``source_kind``/``source_ref``/``parent_id``.
    """
    del by_id
    kind = getattr(node, "kind", None)
    if getattr(node, "source_kind", None) in _MACHINE_SOURCE_KINDS:
        return False
    if kind == "verdict":
        return False
    if kind == "artifact" and getattr(node, "parent_id", None) is None:
        return False
    ref = getattr(node, "source_ref", None) or ""
    return not (kind == "group" and ref.startswith("fold:leaf:"))


def latest_verdicts(nodes: Iterable[LedgerNode]) -> dict[str, LedgerNode]:
    """``criterion_id -> its newest verdict child`` (by ``seq``; verdicts are append-only)."""
    out: dict[str, LedgerNode] = {}
    for node in nodes:
        if node.kind != "verdict" or node.parent_id is None or node.status == "superseded":
            continue
        current = out.get(node.parent_id)
        if current is None or node.seq > current.seq:
            out[node.parent_id] = node
    return out


def criterion_verdict(criterion_id: str, latest: Mapping[str, LedgerNode]) -> str:
    """The criterion's state in ``LEDGER_VERDICT_STATES``: its newest verdict, or ``pending``."""
    verdict = latest.get(criterion_id)
    if verdict is None:
        return "pending"
    word = verdict.title.strip().lower()
    return word if word in LEDGER_VERDICTS else "unknown"


def unit_contract_id(nodes: Iterable[LedgerNode], unit_or_contract_id: str) -> str | None:
    """The contract of a ``unit`` id (its folded member), or the id itself when it is a contract."""
    listed = tuple(nodes)
    by_id = {n.node_id: n for n in listed}
    node = by_id.get(unit_or_contract_id)
    if node is None:
        return None
    if node.kind == "contract":
        return node.node_id
    if node.kind == "unit":
        member = next((n for n in listed if n.folded_into == node.node_id and n.kind == "contract"), None)
        return member.node_id if member is not None else None
    return None


def unit_criteria(nodes: Iterable[LedgerNode], contract_id: str) -> tuple[LedgerNode, ...]:
    """The ACTIVE criteria of ``contract_id`` (children of its criteria versions), seq order."""
    listed = tuple(nodes)
    versions = {n.node_id for n in listed if n.kind == "criteria" and n.parent_id == contract_id}
    return tuple(
        sorted(
            (n for n in listed if n.kind == "criterion" and n.status == "active" and n.parent_id in versions),
            key=lambda n: n.seq,
        )
    )


def unit_tally(nodes: Iterable[LedgerNode], unit_or_contract_id: str) -> tuple[int, int, int, int]:
    """``(met, unmet, unknown, pending)`` over the ACTIVE criteria of a unit (or a contract)."""
    listed = tuple(nodes)
    contract_id = unit_contract_id(listed, unit_or_contract_id)
    if contract_id is None:
        return 0, 0, 0, 0
    latest = latest_verdicts(listed)
    counts = Counter(criterion_verdict(c.node_id, latest) for c in unit_criteria(listed, contract_id))
    return counts["met"], counts["unmet"], counts["unknown"], counts["pending"]


def aggregate_verdict(tally: tuple[int, int, int, int]) -> str:
    """One state for a whole unit: any unmet -> ``unmet``; else any pending -> ``pending``; else all
    met (at least one) -> ``met``; else ``unknown`` (no criteria, or some unknown)."""
    met, unmet, unknown, pending = tally
    if unmet:
        return "unmet"
    if pending:
        return "pending"
    if met and not unknown:
        return "met"
    return "unknown"


def unit_detail(criteria_count: int, result_count: int) -> str:
    """A closed unit's detail. The one home of the sentence (store, fork copy, share snapshot)."""
    return f"Closed unit: {int(criteria_count)} criteria, {int(result_count)} results."


def recount_unit_detail(nodes: Iterable[LedgerNode], unit_id: str) -> str | None:
    """:func:`unit_detail` recounted over ``nodes`` (a cut: fork copy, share snapshot), or None
    when ``unit_id`` is not a unit with its contract among ``nodes``."""
    listed = tuple(nodes)
    if not any(n.node_id == unit_id and n.kind == "unit" for n in listed):
        return None
    contract_id = unit_contract_id(listed, unit_id)
    if contract_id is None:
        return None
    results = sum(1 for n in listed if n.kind == "result" and n.parent_id == contract_id and n.status == "active")
    return unit_detail(len(unit_criteria(listed, contract_id)), results)


def criteria_version_title(version: int) -> str:
    """A criteria version node's title. The one home of the wording."""
    return f"Acceptance criteria (v{int(version)})"


class LedgerUnitState(BaseModel):
    """What the deterministic unit state machine reads (``StateDB.get_ledger_unit_state``)."""

    model_config = _STRICT

    #: The newest ``contract`` with status active and ``folded_into`` None.
    open_contract: LedgerNode | None = None
    #: Its active ``criteria`` version child.
    criteria_version: LedgerNode | None = None
    #: The active criterion children of that version, seq order.
    criteria: tuple[LedgerNode, ...] = ()
    #: ``n`` of the active version (0 when none).
    criteria_version_number: int = 0
    #: ACTIVE ``result`` children of the open contract (``sub_result`` is not counted).
    result_count: int = 0
    #: Active ``question`` nodes with ``source_kind='envelope'`` (any parent), seq order.
    open_question_ids: tuple[str, ...] = ()


class LedgerContractDraft(BaseModel):
    model_config = _STRICT

    title: str
    detail: str = ""
    criteria: tuple[str, ...] = ()


class LedgerCriteriaDraft(BaseModel):
    model_config = _STRICT

    contract_id: str
    criteria: tuple[str, ...] = ()
    version: int


class LedgerAttachDraft(BaseModel):
    model_config = _STRICT

    kind: Literal["result", "sub_result", "update", "issue", "question"]
    title: str
    detail: str = ""
    #: None only for a standalone question.
    parent_contract_id: str | None = None


class LedgerUnitPlan(BaseModel):
    """One envelope's effect, applied by ``StateDB.apply_ledger_unit_plan`` in ONE transaction:
    resolve questions, close (switch-over), open, refine, attach (in that order)."""

    model_config = _STRICT

    #: ``m<message_id>:<ordinal>`` or ``t<turn_id>:<ordinal>``: the prefix of every source_ref.
    base_ref: str = Field(min_length=1, max_length=96)
    anchor_turn_id: int | None = None
    anchor_message_id: int | None = None
    resolve_question_ids: tuple[str, ...] = ()
    #: Switch-over: close and collapse this unit first.
    close_contract_id: str | None = None
    open_contract: LedgerContractDraft | None = None
    refine: LedgerCriteriaDraft | None = None
    attach: LedgerAttachDraft | None = None


class LedgerUnitApplied(BaseModel):
    model_config = _STRICT

    #: The new (or, on a re-apply, existing) ``unit`` node id.
    closed_unit_id: str | None = None
    opened_contract_id: str | None = None
    written: int = 0


class LedgerVerdictCreate(BaseModel):
    """One verdict write (``StateDB.add_ledger_verdicts``); idempotent on
    ``verdict:<criterion_id>:<pass>``. Construct with ``pass_=`` or ``pass=``."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    criterion_id: str
    verdict: LedgerVerdict
    pass_: Literal["det", "llm", "skip"] = Field(default="llm", alias="pass")
    reason: str = ""
    #: An open unit's check round (``r<results>``): keys ``verdict:<criterion_id>:<round>:<pass>`` so a
    #: later round can append a newer verdict; '' for a closed unit's single check.
    round: str = Field(default="", max_length=32, pattern=r"^[A-Za-z0-9_]*$")


class LedgerCheckCriterion(BaseModel):
    """One active criterion of a unit under check."""

    model_config = _STRICT

    criterion_id: str
    #: The full criterion text (the node's detail, else its title).
    text: str
    #: Its state in ``LEDGER_VERDICT_STATES`` (newest verdict, or ``pending``).
    verdict: str = "pending"
    #: The newest verdict's reason ('' when pending).
    reason: str = ""
    #: Every pass that already wrote a verdict for it (``det`` / ``llm`` / ``skip``), sorted.
    passes: tuple[str, ...] = ()


class LedgerCheckResult(BaseModel):
    """One ``result`` / ``sub_result`` of a unit under check."""

    model_config = _STRICT

    node_id: str
    kind: str
    msg: str
    evidence: tuple[str, ...] = ()


class LedgerUnitCheckInput(BaseModel):
    """What the contract checker judges (``StateDB.ledger_unit_check_input``)."""

    model_config = _STRICT

    session_id: str
    unit_id: str
    contract_id: str
    contract_title: str
    contract_detail: str = ""
    criteria: tuple[LedgerCheckCriterion, ...] = ()
    results: tuple[LedgerCheckResult, ...] = ()


def criterion_title(item: str) -> str:
    """A criterion node's title: the item whitespace-collapsed and clipped to the title cap."""
    return _clip(_flat(item), MAX_LEDGER_TITLE_CHARS)


def criteria_items(items: Iterable[str]) -> tuple[str, ...]:
    """The non-blank criteria items, stripped and clipped to the detail cap (store order kept)."""
    return tuple(_clip(str(i).strip(), MAX_LEDGER_DETAIL_CHARS) for i in items if str(i or "").strip())


def verdict_pass(node: LedgerNode) -> str | None:
    """The pass (``det`` / ``llm`` / ``skip``) of a verdict node, from its ``verdict:<id>:<pass>`` ref."""
    ref = node.source_ref or ""
    if node.kind != "verdict" or not ref.startswith("verdict:"):
        return None
    tail = ref.rsplit(":", 1)[-1]
    return tail if tail in LEDGER_VERDICT_PASSES else None


def compute_ledger_unit_state(nodes: Iterable[LedgerNode]) -> LedgerUnitState:
    """The unit state machine's input over ALL of a session's nodes (pure; the store wraps it)."""
    listed = sorted(nodes, key=lambda n: n.seq)
    questions = tuple(
        n.node_id for n in listed if n.kind == "question" and n.status == "active" and n.source_kind == "envelope"
    )
    contract = next(
        (n for n in reversed(listed) if n.kind == "contract" and n.status == "active" and n.folded_into is None),
        None,
    )
    if contract is None:
        return LedgerUnitState(open_question_ids=questions)
    versions = [n for n in listed if n.kind == "criteria" and n.parent_id == contract.node_id]
    version = next((n for n in reversed(versions) if n.status == "active"), None)
    criteria = (
        tuple(n for n in listed if n.kind == "criterion" and n.status == "active" and n.parent_id == version.node_id)
        if version is not None
        else ()
    )
    results = sum(1 for n in listed if n.kind == "result" and n.status == "active" and n.parent_id == contract.node_id)
    return LedgerUnitState(
        open_contract=contract,
        criteria_version=version,
        criteria=criteria,
        criteria_version_number=len(versions) if version is not None else 0,
        result_count=results,
        open_question_ids=questions,
    )


def open_unit_progress(nodes: Iterable[LedgerNode]) -> tuple[int, int]:
    """``(met, total)`` of the open contract unit: its ACTIVE (latest) criteria version's criteria and
    how many have a newest verdict of ``met``. ``(0, 0)`` with no open unit. The one home of n/m."""
    listed = tuple(nodes)
    state = compute_ledger_unit_state(listed)
    if state.open_contract is None or not state.criteria:
        return (0, 0)
    latest = latest_verdicts(listed)
    met = sum(1 for c in state.criteria if criterion_verdict(c.node_id, latest) == "met")
    return (met, len(state.criteria))


def _subtree_ids(nodes: Sequence[LedgerNode], root_id: str) -> set[str]:
    children: dict[str, list[str]] = {}
    for n in nodes:
        if n.parent_id is not None:
            children.setdefault(n.parent_id, []).append(n.node_id)
    out: set[str] = set()
    stack = [root_id]
    while stack:
        current = stack.pop()
        if current in out:
            continue
        out.add(current)
        stack.extend(children.get(current, ()))
    return out


def build_unit_check_input(
    nodes: Iterable[LedgerNode], *, session_id: str, unit_id: str
) -> LedgerUnitCheckInput | None:
    """The checker's view of one unit (a ``unit`` id, or a contract id): the contract, its ACTIVE
    criteria with their latest verdicts, and the non-superseded ``result`` / ``sub_result`` nodes of
    the contract's subtree (msg and evidence split back out of the detail). None when unknown."""
    listed = sorted(nodes, key=lambda n: n.seq)
    contract_id = unit_contract_id(listed, unit_id)
    if contract_id is None:
        return None
    by_id = {n.node_id: n for n in listed}
    contract = by_id[contract_id]
    latest = latest_verdicts(listed)
    passes: dict[str, set[str]] = {}
    for n in listed:
        p = verdict_pass(n)
        if p is not None and n.parent_id is not None:
            passes.setdefault(n.parent_id, set()).add(p)
    criteria = tuple(
        LedgerCheckCriterion(
            criterion_id=c.node_id,
            text=c.detail.strip() or c.title,
            verdict=criterion_verdict(c.node_id, latest),
            reason=latest[c.node_id].detail if c.node_id in latest else "",
            passes=tuple(sorted(passes.get(c.node_id, ()))),
        )
        for c in unit_criteria(listed, contract_id)
    )
    subtree = _subtree_ids(listed, contract_id)
    results = []
    for n in listed:
        if n.node_id not in subtree or n.kind not in ("result", "sub_result") or n.status == "superseded":
            continue
        msg, evidence = split_evidence_detail(n.detail)
        results.append(LedgerCheckResult(node_id=n.node_id, kind=n.kind, msg=msg.strip() or n.title, evidence=evidence))
    return LedgerUnitCheckInput(
        session_id=session_id,
        unit_id=unit_id,
        contract_id=contract_id,
        contract_title=contract.title,
        contract_detail=contract.detail,
        criteria=criteria,
        results=tuple(results),
    )


def units_pending_check(nodes: Iterable[LedgerNode]) -> list[str]:
    """Unit ids (seq order) with at least one ACTIVE criterion lacking an ``llm`` or ``skip``
    verdict: the restart sweep's work list."""
    listed = sorted(nodes, key=lambda n: n.seq)
    settled: set[str] = set()
    for n in listed:
        if verdict_pass(n) in ("llm", "skip") and n.parent_id is not None:
            settled.add(n.parent_id)
    out: list[str] = []
    for unit in (n for n in listed if n.kind == "unit"):
        contract_id = unit_contract_id(listed, unit.node_id)
        if contract_id is None:
            continue
        if any(c.node_id not in settled for c in unit_criteria(listed, contract_id)):
            out.append(unit.node_id)
    return out


# ---------------------------------------------------------------------------------------------
# Fold structure: display parents, the top level, group members.
# ---------------------------------------------------------------------------------------------

_MACHINE_SOURCE_KINDS = frozenset({"tool", "delegation"})
_IDEA_KINDS = frozenset({"goal", "question", "decision"})


def _nodes_of(view_or_nodes: SessionLedgerView | Iterable[LedgerNode]) -> tuple[LedgerNode, ...]:
    if isinstance(view_or_nodes, SessionLedgerView):
        return view_or_nodes.nodes
    return tuple(view_or_nodes)


def _raw_display_parent(node: LedgerNode, by_id: dict[str, LedgerNode]) -> str | None:
    """A member hangs under its group; everything else under its structural parent."""
    if node.folded_into is not None and node.folded_into in by_id:
        return node.folded_into
    return node.parent_id


def _is_hidden_by_fold(node: LedgerNode, by_id: dict[str, LedgerNode]) -> bool:
    """True when ``node`` or a structural ancestor is a member of a (known) group."""
    current: LedgerNode | None = node
    hops = 0
    while current is not None and hops <= MAX_LEDGER_DEPTH * 4:
        if current.folded_into is not None and current.folded_into in by_id:
            return True
        current = by_id.get(current.parent_id) if current.parent_id is not None else None
        hops += 1
    return False


def top_level_nodes(view_or_nodes: SessionLedgerView | Iterable[LedgerNode]) -> tuple[LedgerNode, ...]:
    """The folded top level: non-superseded nodes that are not folded and have no folded ancestor
    (a group counts as one node), in seq order."""
    nodes = _nodes_of(view_or_nodes)
    by_id = {n.node_id: n for n in nodes}
    return tuple(
        n for n in sorted(nodes, key=lambda n: n.seq) if n.status != "superseded" and not _is_hidden_by_fold(n, by_id)
    )


def fold_members(view_or_nodes: SessionLedgerView | Iterable[LedgerNode], group_id: str) -> tuple[LedgerNode, ...]:
    """The direct members of ``group_id`` in seq order (superseded members included: they stay in
    their group; consumers hide them like any superseded node)."""
    nodes = _nodes_of(view_or_nodes)
    return tuple(sorted((n for n in nodes if n.folded_into == group_id), key=lambda n: n.seq))


def fold_display_order(nodes: Sequence[_T]) -> list[_T]:
    """``nodes`` (given in seq order) with every fold group moved to its FIRST MEMBER's position.

    The store mints a group AFTER its members, so by raw seq a group would sort after newer unfolded
    siblings; every display (``render_ledger``'s sibling order, the Qt ledger drawer, the static
    share export) places it where its folded work began instead. This is the one home of that rule.
    Duck-typed: any object with ``node_id`` and ``folded_into`` (the Qt facade's nodes carry no
    ``seq``, so position in the seq-ordered input stands in for it).
    """
    first: dict[str, int] = {}
    for i, n in enumerate(nodes):
        group = getattr(n, "folded_into", None)
        if group is not None:
            first.setdefault(group, i)
    if not first:
        return list(nodes)
    order = {n.node_id: i for i, n in enumerate(nodes)}
    return sorted(nodes, key=lambda n: (first.get(n.node_id, order[n.node_id]), order[n.node_id]))


def _top_display_parents(top: Sequence[LedgerNode], by_id: dict[str, LedgerNode]) -> dict[str, str | None]:
    """Display parent of every top-level node, resolved to the nearest top-level ancestor."""
    top_ids = {n.node_id for n in top}
    out: dict[str, str | None] = {}
    for node in top:
        parent = _raw_display_parent(node, by_id)
        hops = 0
        while parent is not None and parent not in top_ids and hops <= MAX_LEDGER_DEPTH * 4:
            ancestor = by_id.get(parent)
            parent = _raw_display_parent(ancestor, by_id) if ancestor is not None else None
            hops += 1
        out[node.node_id] = parent if parent in top_ids else None
    return out


class LedgerFoldGroup(BaseModel):
    """One group write of a fold plan: create the group (by ``source_ref``) or update it."""

    model_config = _STRICT

    source_ref: str  # "fold:leaf:<parent_node_id>" | "fold:era:<first_member_node_id>"
    parent_id: str | None  # leaf: the parent P; era: None
    title: str  # deterministic (4.5); ignored by the store if the group is title_pinned
    detail: str
    add_members: tuple[str, ...] = ()  # node_ids newly folded into this group, seq order


class LedgerFoldPlan(BaseModel):
    model_config = _STRICT

    groups: tuple[LedgerFoldGroup, ...] = ()

    @property
    def empty(self) -> bool:
        """No group to create, extend or retitle (the planner emits only real changes)."""
        return not self.groups


class LedgerFoldStats(BaseModel):
    model_config = _STRICT

    visible: int
    roots: int
    ideas: int
    internal: int
    branching: float
    budget: int
    fold_leaves: bool
    fold_roots: bool


def _stats_core(nodes: Sequence[LedgerNode]) -> tuple[int, int, int, int, float, int]:
    by_id = {n.node_id: n for n in nodes}
    top = top_level_nodes(nodes)
    parents = _top_display_parents(top, by_id)
    visible = len(top)
    roots = sum(1 for n in top if parents[n.node_id] is None)
    ideas = sum(1 for n in top if n.kind in _IDEA_KINDS and n.status == "active")
    internal = len({p for p in parents.values() if p is not None})
    branching = (visible - roots) / max(1, internal)
    budget = min(FOLD_BUDGET_MAX, FOLD_BUDGET_BASE + FOLD_BUDGET_PER_IDEA * ideas)
    return visible, roots, ideas, internal, branching, budget


def _leaf_trigger(visible: int, branching: float, budget: int) -> bool:
    return visible >= FOLD_MIN_NODES and (visible > budget or branching > FOLD_BRANCHING_MAX)


def _root_trigger(visible: int, roots: int) -> bool:
    return visible >= FOLD_MIN_NODES and roots > FOLD_ROOTS_MAX


def fold_stats(nodes: Sequence[LedgerNode]) -> LedgerFoldStats:
    """The deterministic trigger (LEDGER_ONLY.md 4.3): WHEN the top level is compressed is a function
    of its size, its live ideas (active goals/questions/decisions) and its branching density.

    ``fold_roots`` here is evaluated on the node set AFTER the leaf plan is applied in memory (the
    primed stats of 4.3), exactly as :func:`plan_ledger_folds` uses it."""
    visible, roots, ideas, internal, branching, budget = _stats_core(nodes)
    fold_leaves = _leaf_trigger(visible, branching, budget)
    after = _apply_in_memory(nodes, _plan_leaf_groups(nodes)[0]) if fold_leaves else list(nodes)
    v2, r2, *_ = _stats_core(after)
    return LedgerFoldStats(
        visible=visible,
        roots=roots,
        ideas=ideas,
        internal=internal,
        branching=branching,
        budget=budget,
        fold_leaves=fold_leaves,
        fold_roots=_root_trigger(v2, r2),
    )


# -- deterministic titles (4.5) -------------------------------------------------------------------

_TOOL_TITLE_RE = re.compile(r"^(\S+) (succeeded|failed)$")


def _clip(value: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(value) <= limit:
        return value
    return value[: max(limit - 1, 0)] + "…"


def _flat(value: str) -> str:
    return " ".join(str(value).split())


def _member_tool(node: LedgerNode) -> tuple[str, bool]:
    """``(tool name, failed)`` of one leaf-group member."""
    title = _flat(node.title)
    if node.source_kind == "tool":
        match = _TOOL_TITLE_RE.match(title)
        if match:
            return match.group(1), match.group(2) == "failed"
    if node.source_kind == "delegation":
        return "delegation", title.endswith("failure")
    first = title.split(" ", 1)[0] if title else node.kind
    return first or node.kind, False


def _leaf_title_detail(parent: LedgerNode | None, parent_id: str, members: Sequence[LedgerNode]) -> tuple[str, str]:
    counts: Counter[str] = Counter()
    failures: Counter[str] = Counter()
    for member in members:
        name, failed = _member_tool(member)
        counts[name] += 1
        if failed:
            failures[name] += 1
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    parts = ", ".join(f"{name} ×{count}" for name, count in ordered[:3])
    if len(ordered) > 3:
        parts += f", +{len(ordered) - 3} more"
    failed_total = sum(failures.values())
    title = f"{len(members)} tool steps: {parts}" + (f" ({failed_total} failed)" if failed_total else "")
    parent_title = _clip(_flat(parent.title), 80) if parent is not None else ""
    lines = [f"Folded under {parent_id}: {parent_title}".rstrip()]
    lines.extend(f"{name}: {count} ({failures[name]} failed)" for name, count in ordered)
    if members:
        lines.append(f"seq {members[0].seq}-{members[-1].seq}")
    return _clip(_flat(title), MAX_LEDGER_TITLE_CHARS), _clip("\n".join(lines), MAX_LEDGER_DETAIL_CHARS)


def _era_title_detail(members: Sequence[LedgerNode]) -> tuple[str, str]:
    first, last = members[0], members[-1]
    title = f"{len(members)} earlier asks: {_clip(_flat(first.title), 60)} … {_clip(_flat(last.title), 60)}"
    detail = "\n".join(f"{m.node_id} {_clip(_flat(m.title), 100)}" for m in members)
    return _clip(_flat(title), MAX_LEDGER_TITLE_CHARS), _clip(detail, MAX_LEDGER_DETAIL_CHARS)


def _group_title_detail(
    group_ref: str, parent_id: str | None, members: Sequence[LedgerNode], by_id: dict[str, LedgerNode]
) -> tuple[str, str]:
    if group_ref.startswith("fold:era:"):
        return _era_title_detail(members)
    pid = parent_id or group_ref.removeprefix("fold:leaf:")
    return _leaf_title_detail(by_id.get(pid), pid, members)


def regroup_title_detail(
    group: LedgerNode, members: Sequence[LedgerNode], by_id: dict[str, LedgerNode]
) -> tuple[str, str] | None:
    """The deterministic ``(title, detail)`` of ``group`` over exactly ``members`` (seq order), or
    ``None`` when no member is left. Used when a cut (fork copy, share snapshot) keeps only part of
    a group, so its summary never names members after the cut. A ``title_pinned`` group keeps its
    stored title (the caller decides); the detail is always recomputed."""
    if not members or not group.source_ref or group.kind == "unit" or group.source_ref.startswith("unit:"):
        return None
    ordered = sorted(members, key=lambda m: m.seq)
    parent_id = group.parent_id if group.source_ref.startswith("fold:leaf:") else None
    title, detail = _group_title_detail(group.source_ref, parent_id, ordered, by_id)
    return (group.title if group.title_pinned else title), detail


# -- the planner (4.3) ----------------------------------------------------------------------------

_SIM_PREFIX = "~"  # simulated (not yet stored) group ids; never a valid node id
_FOLD_MAX_ROUNDS = 8  # leaf/era fixed-point rounds per plan (each round is monotone)


def _structural_children(nodes: Sequence[LedgerNode]) -> dict[str, list[LedgerNode]]:
    out: dict[str, list[LedgerNode]] = {}
    for node in nodes:
        if node.parent_id is not None:
            out.setdefault(node.parent_id, []).append(node)
    return out


def _existing_groups(nodes: Sequence[LedgerNode]) -> dict[str, LedgerNode]:
    return {n.source_ref: n for n in nodes if n.kind == "group" and n.source_ref}


def _plan_leaf_groups(nodes: Sequence[LedgerNode]) -> tuple[dict[str, list[str]], dict[str, str]]:
    """``({group source_ref: [new member ids]}, {source_ref: parent_id})`` for the leaf fold."""
    by_id = {n.node_id: n for n in nodes}
    top = top_level_nodes(nodes)
    parents = _top_display_parents(top, by_id)
    structural = _structural_children(nodes)
    groups = _existing_groups(nodes)
    display_children: dict[str, list[LedgerNode]] = {}
    for node in top:
        parent = parents[node.node_id]
        if parent is not None:
            display_children.setdefault(parent, []).append(node)
    adds: dict[str, list[str]] = {}
    parent_of: dict[str, str] = {}
    for parent in top:
        if parent.kind in COLLAPSED_LEDGER_KINDS:
            continue
        cand = [
            k
            for k in display_children.get(parent.node_id, [])
            if k.source_kind in _MACHINE_SOURCE_KINDS
            and k.kind not in COLLAPSED_LEDGER_KINDS
            and k.status != "superseded"
            and not structural.get(k.node_id)
        ]
        cand.sort(key=lambda k: k.seq)
        rest = cand[: max(0, len(cand) - FOLD_KEEP_RECENT_LEAVES)]
        ref = f"fold:leaf:{parent.node_id}"
        if (ref in groups and rest) or len(rest) >= FOLD_MIN_RUN:
            adds[ref] = [k.node_id for k in rest]
            parent_of[ref] = parent.node_id
    return adds, parent_of


def _apply_in_memory(
    nodes: Sequence[LedgerNode], adds: dict[str, list[str]], parent_of: dict[str, str] | None = None
) -> list[LedgerNode]:
    """``nodes`` with ``adds`` applied: members gain ``folded_into``; new groups are simulated."""
    if not adds:
        return list(nodes)
    groups = _existing_groups(nodes)
    max_seq = max((n.seq for n in nodes), default=0)
    by_id = {n.node_id: n for n in nodes}
    group_id: dict[str, str] = {}
    out = list(nodes)
    for i, (ref, member_ids) in enumerate(sorted(adds.items())):
        existing = groups.get(ref)
        if existing is not None:
            group_id[ref] = existing.node_id
            continue
        gid = f"{_SIM_PREFIX}{ref}"
        group_id[ref] = gid
        first = by_id[member_ids[0]]
        parent = (parent_of or {}).get(ref) if ref.startswith("fold:leaf:") else None
        if parent is None and ref.startswith("fold:leaf:"):
            parent = ref.removeprefix("fold:leaf:")
        out.append(
            first.model_copy(
                update={
                    "node_id": gid,
                    "parent_id": parent,
                    "kind": "group",
                    "status": "active",
                    "superseded_by": None,
                    "source_kind": "fold",
                    "source_ref": ref,
                    "folded_into": None,
                    "title_pinned": False,
                    "seq": max_seq + 1 + i,
                }
            )
        )
    target = {mid: group_id[ref] for ref, mids in adds.items() for mid in mids}
    return [
        n.model_copy(update={"folded_into": target[n.node_id]}) if n.node_id in target and n.folded_into is None else n
        for n in out
    ]


def _has_active_question(root_id: str, structural: dict[str, list[LedgerNode]], by_id: dict[str, LedgerNode]) -> bool:
    stack = [root_id]
    seen: set[str] = set()
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        node = by_id.get(current)
        if node is not None and node.kind == "question" and node.status == "active":
            return True
        stack.extend(k.node_id for k in structural.get(current, ()))
    return False


_ERA_EXCLUDED_KINDS = frozenset((*COLLAPSED_LEDGER_KINDS, "contract"))


def _plan_era_groups(nodes: Sequence[LedgerNode]) -> dict[str, list[str]]:
    by_id = {n.node_id: n for n in nodes}
    top = top_level_nodes(nodes)
    parents = _top_display_parents(top, by_id)
    structural = _structural_children(nodes)
    # Collapsed nodes are never era members, and neither is a contract: a contract is folded only
    # into its own unit at switch-over (an era-folded open contract would lose its unit).
    roots = [n for n in top if parents[n.node_id] is None and n.kind not in _ERA_EXCLUDED_KINDS]
    roots.sort(key=lambda n: n.seq)
    older = roots[: max(0, len(roots) - FOLD_KEEP_RECENT_ROOTS)]
    elig = [n for n in older if not _has_active_question(n.node_id, structural, by_id)]
    adds: dict[str, list[str]] = {}
    while len(elig) >= FOLD_ERA_SIZE:
        chunk, elig = elig[:FOLD_ERA_SIZE], elig[FOLD_ERA_SIZE:]
        adds[f"fold:era:{chunk[0].node_id}"] = [n.node_id for n in chunk]
    return adds


def plan_ledger_folds(nodes: Sequence[LedgerNode]) -> LedgerFoldPlan:
    """Plan the next fold pass over ALL of a session's nodes (pure and deterministic).

    Leaf fold when :func:`fold_stats` says ``fold_leaves``: per top-level parent, the machine leaves
    older than its newest ``FOLD_KEEP_RECENT_LEAVES`` fold under ``fold:leaf:<P>`` (a new group
    needs ``FOLD_MIN_RUN``; an existing one is extended by any count). Era fold when the primed
    ``fold_roots`` holds: older roots with no active question in their subtree fold in chunks of
    exactly ``FOLD_ERA_SIZE`` under ``fold:era:<first>`` (never extended). Every non-pinned group
    whose deterministic title/detail changed is retitled. Leaf and era passes repeat on the
    in-memory result until neither adds anything (one combined plan), so the plan is monotone
    (nothing is ever unfolded) and idempotent: applying it and re-planning yields an empty plan.
    """
    nodes = sorted(nodes, key=lambda n: n.seq)
    # Iterate leaf -> era to a fixed point: an era fold collapses roots (fewer live ideas, so a
    # smaller budget; higher branching), which can newly trip the leaf trigger, and vice versa.
    # Each round only folds still-unfolded nodes, so it is monotone and the cap is a safety net.
    final = list(nodes)
    adds: dict[str, list[str]] = {}
    for _round in range(_FOLD_MAX_ROUNDS):
        visible, _roots, _ideas, _internal, branching, budget = _stats_core(final)
        leaf_adds: dict[str, list[str]] = {}
        leaf_parent: dict[str, str] = {}
        if _leaf_trigger(visible, branching, budget):
            leaf_adds, leaf_parent = _plan_leaf_groups(final)
            leaf_adds = {ref: mids for ref, mids in leaf_adds.items() if mids}
        after_leaf = _apply_in_memory(final, leaf_adds, leaf_parent)
        v2, r2, *_ = _stats_core(after_leaf)
        era_adds = _plan_era_groups(after_leaf) if _root_trigger(v2, r2) else {}
        if not leaf_adds and not era_adds:
            break
        final = _apply_in_memory(after_leaf, era_adds)
        for ref, mids in (*leaf_adds.items(), *era_adds.items()):
            adds.setdefault(ref, []).extend(mids)

    by_id_final = {n.node_id: n for n in final}
    stored = _existing_groups(nodes)
    simulated = _existing_groups(final)
    refs = sorted(set(adds) | set(stored), key=lambda r: (_first_member_seq(r, final, simulated), r))
    out: list[LedgerFoldGroup] = []
    for ref in refs:
        group = simulated[ref]
        members = [m for m in fold_members(final, group.node_id)]
        if not members:
            continue
        parent_id = group.parent_id if ref.startswith("fold:leaf:") else None
        title, detail = _group_title_detail(ref, parent_id, members, by_id_final)
        new_members = tuple(sorted(adds.get(ref, ()), key=lambda mid: by_id_final[mid].seq))
        existing = stored.get(ref)
        if existing is None:
            if new_members:
                out.append(
                    LedgerFoldGroup(
                        source_ref=ref, parent_id=parent_id, title=title, detail=detail, add_members=new_members
                    )
                )
            continue
        if existing.title_pinned:
            # The store keeps a pinned title; emit only real membership changes so the plan settles.
            if new_members:
                out.append(
                    LedgerFoldGroup(
                        source_ref=ref, parent_id=parent_id, title=title, detail=detail, add_members=new_members
                    )
                )
            continue
        if new_members or title != existing.title or detail != existing.detail:
            out.append(
                LedgerFoldGroup(
                    source_ref=ref, parent_id=parent_id, title=title, detail=detail, add_members=new_members
                )
            )
    return LedgerFoldPlan(groups=tuple(out))


def _first_member_seq(ref: str, nodes: Sequence[LedgerNode], groups: dict[str, LedgerNode]) -> int:
    group = groups.get(ref)
    if group is None:
        return 0
    members = fold_members(nodes, group.node_id)
    return members[0].seq if members else group.seq


# ---------------------------------------------------------------------------------------------
# Share snapshot (LEDGER_ONLY.md 3.2): read at export time, cut at the message watermark.
# ---------------------------------------------------------------------------------------------


class LedgerShareNode(BaseModel):
    model_config = _STRICT

    node_id: str
    parent_id: str | None
    folded_into: str | None
    kind: LedgerNodeKind
    status: LedgerNodeStatus
    superseded_by: str | None
    title: str
    detail: str
    anchor_message_id: int | None  # None if > watermark or absent
    created_at: str
    seq: int
    #: The export-only verdict projection (the graph view never shows it): a ``criterion``'s state
    #: in ``LEDGER_VERDICT_STATES`` (its newest in-cut verdict, or ``pending``), and the aggregate
    #: state (:func:`aggregate_verdict`) on a ``unit`` and on a contract not folded into a kept
    #: unit. ``None`` for every other node, and for superseded criteria.
    verdict: LedgerVerdictState | None = None


class LedgerShareSnapshot(BaseModel):
    model_config = _STRICT

    session_id: str  # raw id; pseudonymised by redact_ledger_snapshot at export
    revision: int
    total: int
    truncated: bool
    nodes: tuple[LedgerShareNode, ...]  # seq order; superseded included (the renderer omits them)


def _drop_hidden(nodes: Sequence[LedgerNode], keep: set[str], by_id: dict[str, LedgerNode]) -> set[str]:
    """``keep`` minus the graph-hidden nodes no kept visible node hangs under (parent or fold)."""
    hidden = {nid for nid in keep if not ledger_graph_visible(by_id[nid], by_id)}
    changed = True
    while changed and hidden:
        changed = False
        needed = {
            linked
            for n in nodes
            if n.node_id in keep and n.node_id not in hidden
            for linked in (n.parent_id, n.folded_into)
            if linked in hidden
        }
        if needed:
            hidden -= needed
            changed = True
    return keep - hidden


def _share_verdicts(cut: Sequence[LedgerNode], keep: set[str]) -> dict[str, LedgerVerdictState]:
    """The export's verdict projection over the watermark ``cut`` (verdict nodes included, before
    the graph-hidden ones are dropped): ``node_id -> state`` for active criteria, units and contracts
    not folded into a kept unit. A verdict carries its unit's anchor, so it is in the cut exactly
    when its unit is; an open unit's unchecked criteria read ``pending``."""
    latest = latest_verdicts(cut)
    out: dict[str, LedgerVerdictState] = {}
    for node in cut:
        state: str | None = None
        if node.kind == "criterion" and node.status == "active":
            state = criterion_verdict(node.node_id, latest)
        elif node.kind == "unit" or (node.kind == "contract" and node.folded_into not in keep):
            state = aggregate_verdict(unit_tally(cut, node.node_id))
        if state in LEDGER_VERDICT_STATES:
            out[node.node_id] = state  # type: ignore[assignment]  # narrowed by the vocabulary check
    return out


def ledger_share_snapshot(view: SessionLedgerView, *, message_watermark: int | None) -> LedgerShareSnapshot:
    """The share-time ledger: nodes anchored at or before ``message_watermark`` (unanchored nodes
    included; ``None`` keeps everything), closed over ancestors and fold groups so the snapshot is a
    connected forest. ``source_kind``/``source_ref`` are dropped (they can leak ids and paths); an
    anchor after the watermark is reported as ``None``. ``total`` counts the cut ledger (plus what
    the view's truncation already dropped); ``truncated`` mirrors the view's.

    The export draws the ledger GRAPH, so nodes :func:`ledger_graph_visible` hides (machine nodes,
    verdicts, root artifacts, tool-step folds) are left out here, where ``source_kind`` is still
    known, unless a kept visible node hangs under one (the forest stays connected). A ``unit``
    travels exactly as a group does (with its contract); one whose unit is cut mid-way gets its
    detail recounted over the kept nodes and keeps its title.

    Verdict nodes stay out of the graph, but their STATE is projected onto the export: each active
    criterion, unit and unfolded contract carries ``verdict`` (:func:`_share_verdicts`), which the
    export renders as an "auto-checked" mark. Verdict reasons are not carried."""
    by_id = {n.node_id: n for n in view.nodes}

    def in_cut(message_id: int | None) -> bool:
        return message_watermark is None or message_id is None or message_id <= message_watermark

    keep = {n.node_id for n in view.nodes if in_cut(n.anchor.message_id)}
    frontier = list(keep)
    while frontier:
        nxt: list[str] = []
        for node_id in frontier:
            node = by_id[node_id]
            for linked in (node.parent_id, node.folded_into):
                if linked is not None and linked in by_id and linked not in keep:
                    keep.add(linked)
                    nxt.append(linked)
        frontier = nxt
    verdicts = _share_verdicts([n for n in view.nodes if n.node_id in keep], keep)
    keep = _drop_hidden(view.nodes, keep, by_id)
    kept = [n for n in view.nodes if n.node_id in keep]
    kept.sort(key=lambda n: n.seq)
    # A group partly cut by the watermark gets its summary recomputed over the kept members only,
    # so its title/detail never name asks or node ids after the cut.
    summaries: dict[str, tuple[str, str]] = {}
    for group in (n for n in kept if n.kind == "group"):
        all_members = [n for n in view.nodes if n.folded_into == group.node_id]
        kept_members = [n for n in all_members if n.node_id in keep]
        if len(kept_members) != len(all_members):
            fresh = regroup_title_detail(group, kept_members, by_id)
            if fresh is not None:
                summaries[group.node_id] = fresh
    for unit in (n for n in kept if n.kind == "unit"):
        recount = recount_unit_detail([n for n in view.nodes if n.node_id in keep], unit.node_id)
        if recount is not None and recount != unit.detail:
            summaries[unit.node_id] = (unit.title, recount)
    nodes = tuple(
        LedgerShareNode(
            node_id=n.node_id,
            parent_id=n.parent_id,
            folded_into=n.folded_into if n.folded_into in keep else None,
            kind=n.kind,
            status=n.status,
            superseded_by=n.superseded_by if n.superseded_by in keep else None,
            title=summaries.get(n.node_id, (n.title, n.detail))[0],
            detail=summaries.get(n.node_id, (n.title, n.detail))[1],
            anchor_message_id=n.anchor.message_id if in_cut(n.anchor.message_id) else None,
            created_at=n.created_at,
            seq=n.seq,
            verdict=verdicts.get(n.node_id),
        )
        for n in kept
    )
    dropped_by_view = max(0, view.total - len(view.nodes))
    return LedgerShareSnapshot(
        session_id=view.session_id,
        revision=view.revision,
        total=len(nodes) + dropped_by_view,
        truncated=view.truncated,
        nodes=nodes,
    )


# ---------------------------------------------------------------------------------------------
# The renderer — the ONE authoritative home of every model-facing ledger rendering.
# ---------------------------------------------------------------------------------------------

#: The trailing hint. Authored ONLY here (SESSION_LEDGER.md section 3).
_LEDGER_HINT = "Ask the ledger tool (op=get, node_id=…) for details."
#: Leaves written by tools/delegations show at most this many (most recent) per parent.
_MAX_MACHINE_LEAVES_PER_PARENT = FOLD_KEEP_RECENT_LEAVES
#: Per-node detail cap under ``with_detail`` for non-root nodes (the root gets up to half the budget).
_CHILD_DETAIL_CHARS = 400
_INDENT = "  "


def _one_line(value: str) -> str:
    """Collapse whitespace and neutralize tag delimiters so a title cannot break the envelope."""
    return " ".join(value.split()).replace("<", "&lt;").replace(">", "&gt;")


def _attr(value: str) -> str:
    """:func:`_one_line` plus quote escaping, for a header attribute value (a path may hold ``"``)."""
    return _one_line(value).replace('"', "&quot;")


def _neutralize_block(value: str) -> str:
    """Keep detail text verbatim except for anything that could open/close a ledger envelope."""
    out = value
    for tag in ("session-ledger", "ledger-ref"):
        out = out.replace(f"</{tag}", f"&lt;/{tag}").replace(f"<{tag}", f"&lt;{tag}")
    return out


def _node_line(node: LedgerNode, depth: int, folded: int | None = None, extra: str = "") -> str:
    suffix = " (resolved)" if node.status == "resolved" else ""
    if folded is not None:
        suffix += f" (+{folded} folded)"
    suffix += extra
    return f"{_INDENT * depth}- [{node.kind} {node.node_id}] {_one_line(node.title)}{suffix}"


def _detail_lines(node: LedgerNode, depth: int, detail_cap: int) -> list[str]:
    pad = _INDENT * (depth + 1) + "  "
    source = node.source_kind + (f" {_one_line(node.source_ref)}" if node.source_ref else "")
    meta = [f"source: {source}"]
    if node.anchor.turn_id is not None:
        meta.append(f"turn {node.anchor.turn_id}")
    meta.append(f"updated {node.updated_at}")
    lines = [pad + " · ".join(meta)]
    detail = _neutralize_block(_clip(node.detail.strip(), detail_cap))
    lines.extend(pad + line for line in detail.splitlines() if line.strip())
    return lines


def _more_line(depth: int, count: int, parent_id: str | None) -> str:
    where = f" under {parent_id}" if parent_id is not None else ""
    return f"{_INDENT * depth}- … +{count} more{where}"


def render_ledger(
    view: SessionLedgerView,
    *,
    char_budget: int,
    root_node_id: str | None = None,
    with_detail: bool = False,
) -> str:
    """Render ``view``'s folded top level (or the subtree at ``root_node_id``) as a bounded tree.

    Pinned contract (SESSION_LEDGER.md section 3, LEDGER_ONLY.md 4.6): returns '' for an empty
    ledger; never exceeds ``min(char_budget, MAX_LEDGER_RENDER_CHARS)``; each line is
    ``- [<kind> <node_id>] <title>`` with a `` (resolved)`` suffix when resolved; superseded nodes
    are counted, not listed; ``with_detail`` adds the detail under each node (used for ``@ledger``
    references and the tool's ``get``). Wrapped in ``<session-ledger ...>`` (or ``<ledger-ref ...>``
    when ``root_node_id``); the ``<session-ledger>`` header carries ``active_dir="…"`` when the view
    has one (code-dev sessions).

    Folding: a member hangs under its group (its display parent), with its whole subtree. Groups are
    shown COLLAPSED as ``- [group <id>] <title> (+<n> folded)`` (n = the group's non-superseded
    members and their descendants), except the ``root_node_id`` group itself, which is expanded: its
    members follow in seq order (uncapped by the machine-leaf rule), each with its own subtree.
    Groups count as authored (non-machine) for selection, and sort among their siblings at their
    first member's seq.

    Contract units (ledger v2): only :func:`ledger_graph_visible` nodes are listed or counted (no
    verdict, tool, delegation, root artifact or tool-step fold lines). A closed ``unit`` is drawn
    like a group, collapsed to ``- [unit <id>] <contract title> (criteria: <met> met, <unmet>
    unmet, <open> open)`` (open = unknown + pending, from :func:`unit_tally`; no ``(+n folded)``),
    and expanded only as the ``root_node_id``. A ``criterion`` line carries its verdict suffix
    `` (met)`` / `` (unmet)`` / `` (unknown)`` (none while pending).

    Display: siblings (roots included) are listed active before resolved, then in seq order;
    superseded nodes are counted only (their visible children re-hang on the nearest visible
    ancestor); tool/delegation leaves are capped at the 3 most recent per parent (the rest summarized
    as ``+k more``); anything not selected is summarized as ``+k more`` under its parent.

    Selection (what wins the budget), recency- and content-first so the block compaction re-injects
    carries what is live NOW, not the oldest asks: (0) the scope root / the newest active root and
    its authored (non-tool/delegation) subtree; (1) active authored non-root nodes, newest first;
    (2) active roots, newest first; (3) resolved authored non-root nodes, newest first; (4) resolved
    roots, newest first; (5) machine (tool/delegation) nodes, newest first. Every selected node
    brings its ancestors, so the shown set is always a connected forest. Returns '' when there is
    nothing to show, ``root_node_id`` is unknown, or the budget cannot hold the envelope. The output
    (close tag included) never exceeds the budget.
    """
    budget = min(int(char_budget), MAX_LEDGER_RENDER_CHARS)
    if budget <= 0 or not view.nodes:
        return ""
    by_id = {node.node_id: node for node in view.nodes}

    # Raw display tree: members under their group, everything else under its structural parent.
    raw_children: dict[str | None, list[LedgerNode]] = {}
    for node in view.nodes:
        parent = _raw_display_parent(node, by_id)
        raw_children.setdefault(parent if parent in by_id else None, []).append(node)

    # Graph-hidden nodes (ledger_graph_visible) are never listed or counted; the named ref target
    # itself is still shown, like a superseded one.
    hidden_ids = {
        node.node_id for node in view.nodes if not ledger_graph_visible(node, by_id) and node.node_id != root_node_id
    }
    latest = latest_verdicts(view.nodes)
    tally_cache: dict[str, tuple[int, int, int, int]] = {}

    def tally_of(unit_id: str) -> tuple[int, int, int, int]:
        cached = tally_cache.get(unit_id)
        if cached is None:
            cached = tally_cache[unit_id] = unit_tally(view.nodes, unit_id)
        return cached

    def display_seq(node: LedgerNode) -> int:
        if node.kind in COLLAPSED_LEDGER_KINDS:
            members = raw_children.get(node.node_id)
            if members:
                return min(m.seq for m in members)
        return node.seq

    folded_cache: dict[str, int] = {}

    def folded_count(group_id: str) -> int:
        cached = folded_cache.get(group_id)
        if cached is not None:
            return cached
        count = 0
        stack = [k.node_id for k in raw_children.get(group_id, [])]
        seen: set[str] = set()
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            node = by_id[current]
            if node.status != "superseded" and node.kind not in COLLAPSED_LEDGER_KINDS and current not in hidden_ids:
                count += 1
            stack.extend(k.node_id for k in raw_children.get(current, []))
        folded_cache[group_id] = count
        return count

    # Scope: walk the raw display tree from the roots (or root_node_id), superseded included; a group
    # is entered only when it IS the scope root (all other groups render collapsed).
    if root_node_id is not None:
        root = by_id.get(root_node_id)
        if root is None:
            return ""
        starts = [root]
    else:
        root = None
        starts = list(raw_children.get(None, []))
    scope: set[str] = set()
    stack = [n.node_id for n in starts]
    while stack:
        current = stack.pop()
        if current in scope:
            continue
        scope.add(current)
        node = by_id[current]
        if node.kind in COLLAPSED_LEDGER_KINDS and node is not root:
            continue
        stack.extend(k.node_id for k in raw_children.get(current, []))
    in_scope = [node for node in view.nodes if node.node_id in scope and node.node_id not in hidden_ids]
    scope_total = len(in_scope) if root is not None else max(view.total, len(view.nodes)) - len(hidden_ids)

    superseded = [node for node in in_scope if node.status == "superseded"]
    # The ref target itself is always shown, even when superseded: the caller named it.
    visible = [node for node in in_scope if node.status != "superseded" or (root is not None and node is root)]
    visible_ids = {node.node_id for node in visible}
    hidden_superseded = sum(1 for node in superseded if node.node_id not in visible_ids)
    if not visible:
        return ""

    def effective_parent(node: LedgerNode) -> str | None:
        if root is not None and node is root:
            return None
        parent = _raw_display_parent(node, by_id)
        hops = 0
        while parent is not None and parent not in visible_ids and hops <= MAX_LEDGER_DEPTH * 4:
            ancestor = by_id.get(parent)
            parent = _raw_display_parent(ancestor, by_id) if ancestor is not None else None
            hops += 1
        return parent if parent in visible_ids else None

    expanded_group = root.node_id if root is not None and root.kind in COLLAPSED_LEDGER_KINDS else None
    children: dict[str | None, list[LedgerNode]] = {}
    for node in visible:
        children.setdefault(effective_parent(node), []).append(node)
    for parent_key, siblings in children.items():
        if parent_key is not None and parent_key == expanded_group:
            siblings.sort(key=lambda n: n.seq)  # a group's members: strictly seq order
        else:
            siblings.sort(key=lambda n: (n.status != "active", display_seq(n)))  # active first, roots too

    def is_machine(node: LedgerNode) -> bool:
        return node.source_kind in _MACHINE_SOURCE_KINDS

    # Rule 4: cap machine-written leaves per parent; the remainder is pre-counted as "+k more".
    omitted: dict[str | None, int] = {}
    for parent_key, siblings in children.items():
        if parent_key is not None and parent_key == expanded_group:
            continue  # `get` on a group lists every member
        machine_leaves = [n for n in siblings if is_machine(n) and not children.get(n.node_id)]
        if len(machine_leaves) > _MAX_MACHINE_LEAVES_PER_PARENT:
            keep = {n.node_id for n in sorted(machine_leaves, key=lambda n: n.seq)[-_MAX_MACHINE_LEAVES_PER_PARENT:]}
            dropped = [n for n in machine_leaves if n.node_id not in keep]
            children[parent_key] = [n for n in siblings if n not in dropped]
            omitted[parent_key] = omitted.get(parent_key, 0) + len(dropped)

    # Depth and display parent of every listable node (the capped machine leaves are not listable).
    depth_of: dict[str, int] = {}
    shown_parent: dict[str, str | None] = {}
    frontier_nodes: list[tuple[LedgerNode, int]] = [(n, 0) for n in children.get(None, [])]
    for n, _d in frontier_nodes:
        shown_parent[n.node_id] = None
    while frontier_nodes:
        nxt: list[tuple[LedgerNode, int]] = []
        for node, depth in frontier_nodes:
            depth_of[node.node_id] = depth
            for child in children.get(node.node_id, []):
                shown_parent[child.node_id] = node.node_id
                nxt.append((child, depth + 1))
        frontier_nodes = nxt
    listable = [node for node in visible if node.node_id in depth_of]

    roots_now = children.get(None, [])
    focus_root = (
        root
        if root is not None
        else next((n for n in sorted(roots_now, key=lambda n: -display_seq(n)) if n.status == "active"), None)
        or (max(roots_now, key=display_seq) if roots_now else None)
    )
    focus: set[str] = set()
    if focus_root is not None:
        stack = [focus_root.node_id]
        while stack:
            current = stack.pop()
            focus.add(current)
            stack.extend(k.node_id for k in children.get(current, []) if not is_machine(k))

    def tier(node: LedgerNode) -> int:
        if node.node_id in focus:
            return 0
        if is_machine(node):
            return 5
        is_root = shown_parent.get(node.node_id) is None
        if node.status == "active":
            return 2 if is_root else 1
        return 4 if is_root else 3

    # Within a tier: shallower first (deeper levels are truncated first), then newest first.
    ranked = sorted(listable, key=lambda n: (tier(n), depth_of[n.node_id], -display_seq(n)))
    order: list[tuple[LedgerNode, int]] = [(n, depth_of[n.node_id]) for n in ranked]

    root_detail_cap = max(budget // 2, _CHILD_DETAIL_CHARS)

    def node_cost(node: LedgerNode, depth: int) -> list[str]:
        folded = folded_count(node.node_id) if node.kind == "group" else None
        extra = ""
        if node.kind == "unit":
            met, unmet, unknown, pending = tally_of(node.node_id)
            extra = f" (criteria: {met} met, {unmet} unmet, {unknown + pending} open)"
        elif node.kind == "criterion":
            state = criterion_verdict(node.node_id, latest)
            extra = f" ({state})" if state != "pending" else ""
        lines = [_node_line(node, depth, folded, extra)]
        if with_detail:
            cap = root_detail_cap if (root is not None and node is root) else _CHILD_DETAIL_CHARS
            lines.extend(_detail_lines(node, depth, cap))
        return lines

    if root is not None:
        open_tag = (
            f'<ledger-ref session="{_one_line(view.session_id)}" node="{root.node_id}" '
            f'revision="{view.revision}" shown="{{shown}}/{scope_total}">'
        )
        close_tag = "</ledger-ref>"
    else:
        dir_attr = f' active_dir="{_attr(view.active_dir)}"' if view.active_dir else ""
        open_tag = (
            f'<session-ledger session="{_one_line(view.session_id)}" revision="{view.revision}"{dir_attr} '
            f'shown="{{shown}}/{scope_total}">'
        )
        close_tag = "</session-ledger>"
    footer = (f"({hidden_superseded} superseded hidden) " if hidden_superseded else "") + _LEDGER_HINT

    def assemble(included: set[str]) -> str:
        body: list[str] = []

        def walk(parent_key: str | None, depth: int) -> None:
            kids = children.get(parent_key, [])
            missing = omitted.get(parent_key, 0)
            for kid in kids:
                if kid.node_id in included:
                    body.extend(node_cost(kid, depth))
                    walk(kid.node_id, depth + 1)
                else:
                    missing += 1 + _subtree_size(kid.node_id)
            if missing:
                body.append(_more_line(depth, missing, parent_key))

        walk(None, 0)
        head = open_tag.replace("{shown}", str(len(included)))
        return "\n".join([head, *body, footer, close_tag])

    subtree_cache: dict[str, int] = {}

    def _subtree_size(node_id: str) -> int:
        cached = subtree_cache.get(node_id)
        if cached is not None:
            return cached
        total = omitted.get(node_id, 0)
        for kid in children.get(node_id, []):
            total += 1 + _subtree_size(kid.node_id)
        subtree_cache[node_id] = total
        return total

    # Greedy breadth-first fill against an estimate, then trim exactly from the deepest end.
    envelope = len(assemble(set())) + 24  # + slack for the "+k more" line the fill will need
    if envelope - 24 > budget:
        return ""
    included: list[str] = []  # every prefix is ancestor-closed: ancestors are appended first
    chosen: set[str] = set()
    used = envelope
    for node, _depth in order:
        if node.node_id in chosen:
            continue
        chain: list[str] = []
        current: str | None = node.node_id
        while current is not None and current not in chosen:
            chain.append(current)
            current = shown_parent.get(current)
        chain.reverse()
        cost = sum(len(line) + 1 for nid in chain for line in node_cost(by_id[nid], depth_of[nid]))
        if used + cost > budget:
            continue  # a cheaper later candidate may still fit
        included.extend(chain)
        chosen.update(chain)
        used += cost
    rendered = assemble(set(included))
    while len(rendered) > budget and included:
        included.pop()
        rendered = assemble(set(included))
    return rendered if len(rendered) <= budget else ""

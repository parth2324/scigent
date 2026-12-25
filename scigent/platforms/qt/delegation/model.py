"""``ChildTreeModel``: the delegation tree of ONE host session (children, fan-out groups, nesting).

Shape: host session (invisible root) → fan-out group rows (one per ``fanout_id`` under a parent) and
direct children → their own children (any depth). Data arrives two ways:

* a snapshot from ``CoreFacade.list_children`` (initial load / refresh) via :meth:`apply_snapshot`;
* live ``EventHub`` child signals via :meth:`upsert` / :meth:`apply_progress`.

Live updates are COALESCED: field changes only mark a row dirty, and a short timer flushes every
dirty row with one ``dataChanged`` each (~10 Hz), so a fan-out of dozens of children ticking at
10 Hz costs a handful of repaints per second. Only structural changes (a new child) touch the view
immediately. A 1 s timer refreshes the elapsed column while anything is running.
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Iterable, Mapping
from typing import Any

from PySide6.QtCore import QAbstractItemModel, QModelIndex, QObject, QPersistentModelIndex, Qt, QTimer, Signal

from scigent.platforms.qt.contracts import TERMINAL_CHILD_STATUSES, ChildProgress, ChildSummary

# ------------------------------------------------------------------------------------------- vocab
STATUS_LABELS: dict[str, str] = {
    "launching": "Launching",
    "running": "Working",
    "idle": "Waiting",
    "completed": "Completed",
    "failed": "Failed",
    "stopped": "Stopped",
    "interrupted": "Interrupted",
}
ACTIVE_STATUSES: frozenset[str] = frozenset({"launching", "running", "idle"})

COL_TASK, COL_STATUS, COL_PROGRESS, COL_COST, COL_ELAPSED = range(5)
COLUMN_TITLES: tuple[str, ...] = ("Task", "Status", "Progress", "Cost", "Elapsed")

# custom roles
ChildRole = Qt.ItemDataRole.UserRole + 1  # ChildSummary | None (None for group rows)
KindRole = Qt.ItemDataRole.UserRole + 2  # "child" | "group"
ProgressRole = Qt.ItemDataRole.UserRole + 3  # float 0..1 | None
StatusRole = Qt.ItemDataRole.UserRole + 4  # status key ("running", ...); groups: "running"/"completed"/...
DetailRole = Qt.ItemDataRole.UserRole + 5  # second line of the task cell (persona · last tool · uses)
KeyRole = Qt.ItemDataRole.UserRole + 6  # node key (child id, or "fanout:<parent>:<fanout_id>")
PendingRole = Qt.ItemDataRole.UserRole + 7  # "stopping" | "resuming" | None
#: Status word for the row's status colour (the list's edge, the graph's border): the most CURRENT
#: status in the row's subtree (itself included; :func:`urgent_status`: running > needs-you > failed >
#: interrupted > done), so a collapsed parent still shows work or a failure below it.
DotStatusRole = Qt.ItemDataRole.UserRole + 8
#: ``SubtreeCounts`` of everything BELOW the row (None for leaves).
AggregateRole = Qt.ItemDataRole.UserRole + 9
#: Permission badge text of a child waiting on a permission request ("Permission" = the user must
#: answer; "Asking <ancestor>" = an ancestor agent decides), or None. Set by
#: ``scigent.platforms.qt.permissions.badges`` through :meth:`ChildTreeModel.set_permission_badge`.
PermissionRole = Qt.ItemDataRole.UserRole + 10

#: worst-wins order of semantic roles (index 0 = worst): only :attr:`ActivitySummary.worst`; colours use
#: :func:`urgent_status`
WORST_ORDER: tuple[str, ...] = ("failed", "needs_you", "running", "stopped", "done")

FLUSH_INTERVAL_MS = 100
ELAPSED_INTERVAL_MS = 1000
_PLAUSIBLE_WALL_ELAPSED_S = 86_400  # a snapshot row older than this uses the local clock


# ------------------------------------------------------------------------------------- formatting
def format_elapsed(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return ""
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    return f"{s // 3600}h {(s % 3600) // 60:02d}m"


def format_cost(cost: float | None) -> str:
    if not cost:
        return "—"
    return f"${cost:,.2f}" if cost >= 0.01 else f"${cost:.3f}"


def format_tokens(n: int | None) -> str:
    if not n:
        return ""
    return f"{n / 1000:.1f}k tok" if n >= 1000 else f"{n} tok"


def child_tokens(child: ChildSummary) -> int | None:
    """Token count if the contract ever grows one (``tokens`` / ``tokens_used``); None today."""
    for attr in ("tokens", "tokens_used", "total_tokens"):
        value = getattr(child, attr, None)
        if isinstance(value, int):
            return value
    return None


def child_detail(child: ChildSummary) -> str:
    """The muted second line: persona · last tool · N tool uses · tokens."""
    parts: list[str] = []
    if child.persona:
        parts.append(child.persona)
    if child.kind == "local_script":
        parts.append("script")
    if child.current_tool and child.status in ACTIVE_STATUSES:
        parts.append(child.current_tool)
    if child.iterations_used:
        parts.append(f"{child.iterations_used} tool use{'s' if child.iterations_used != 1 else ''}")
    tok = format_tokens(child_tokens(child))
    if tok:
        parts.append(tok)
    if child.status == "failed" and child.error:
        parts.append(child.error)
    return " · ".join(parts)


def child_tooltip(child: ChildSummary) -> str:
    lines = [f"<b>{_esc(child.title)}</b>"]
    if child.persona:
        lines.append(f"Persona: {_esc(child.persona)}")
    lines.append(f"Status: {STATUS_LABELS.get(child.status, child.status)}")
    if child.current_tool:
        lines.append(f"Last tool: {_esc(child.current_tool)}")
    uses = f"{child.iterations_used}" + (f" / {child.iterations_max}" if child.iterations_max else "")
    lines.append(f"Tool uses: {uses}")
    tok = child_tokens(child)
    if tok:
        lines.append(f"Tokens: {tok:,}")
    lines.append(f"Cost: {format_cost(child.cost_usd)}")
    if child.fanout_id:
        lines.append(f"Fan-out: {_esc(child.fanout_id)}")
    if child.last_message_preview:
        lines.append(f"<i>{_esc(child.last_message_preview)}</i>")
    if child.error:
        lines.append(f"<span>Error: {_esc(child.error)}</span>")
    lines.append(f"<small>{_esc(child.id)}</small>")
    return "<br>".join(lines)


def _esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def child_role(status: str) -> str:
    """Semantic role of a child status for aggregates (``launching`` counts as running)."""
    if status in ("launching", "running"):
        return "running"
    if status == "idle":
        return "needs_you"
    if status == "completed":
        return "done"
    if status == "failed":
        return "failed"
    return "stopped"


def worst_role(roles: Iterable[str]) -> str | None:
    best: int | None = None
    for role in roles:
        i = WORST_ORDER.index(role)
        best = i if best is None else min(best, i)
    return WORST_ORDER[best] if best is not None else None


def urgent_status(counts: Any, *, own: str = "") -> str:
    """The most CURRENT state of a set of children (a fan-out's members, the whole tree, a parent card
    and its subtree), as a status word for the Subagents colours (``theme.subagent_role``): running >
    needs you (``idle``) > failed > stopped (interrupted) > done; ``""`` when empty. Unlike
    :data:`WORST_ORDER` (failures first, kept for :attr:`ActivitySummary.worst`), live work leads here: a
    fan-out that is still working reads as working. ONE rule for the graph's pills and card borders and
    the list's status edges (``DotStatusRole``).

    ``counts`` is a :class:`SubtreeCounts` or an :class:`ActivitySummary` (same count fields) or None;
    ``own`` is an extra child status counted with them (a parent card's own status)."""
    present = {child_role(own)} if own else set()
    if counts is not None and counts.total:
        for role in ("running", "needs_you", "failed", "stopped", "done"):
            if getattr(counts, role):
                present.add(role)
    for role, word in (("running", "running"), ("needs_you", "idle"), ("failed", "failed"), ("stopped", "stopped")):
        if role in present:
            return word
    return "done" if "done" in present else ""


@dataclasses.dataclass(frozen=True, slots=True)
class SubtreeCounts:
    """Counts of the children BELOW a row (any depth)."""

    total: int = 0
    done: int = 0
    running: int = 0
    needs_you: int = 0
    failed: int = 0
    stopped: int = 0

    def text(self) -> str:
        """``"3/5 done, 1 running"`` (+ failed / stopped / waiting when non-zero)."""
        if not self.total:
            return ""
        parts = [f"{self.done}/{self.total} done"]
        for n, label in (
            (self.running, "running"),
            (self.needs_you, "waiting"),
            (self.failed, "failed"),
            (self.stopped, "stopped"),
        ):
            if n:
                parts.append(f"{n} {label}")
        return ", ".join(parts)


def merge_progress(child: ChildSummary, progress: ChildProgress) -> ChildSummary:
    changes: dict[str, Any] = {}
    if progress.progress is not None:
        changes["progress"] = progress.progress
    if progress.current_tool is not None:
        changes["current_tool"] = progress.current_tool
    if progress.iterations_used is not None:
        changes["iterations_used"] = progress.iterations_used
    if progress.cost_usd is not None:
        changes["cost_usd"] = progress.cost_usd
    if progress.message is not None:
        changes["last_message_preview"] = progress.message
    for attr in ("tokens", "tokens_used", "total_tokens"):  # forward-compatible with an additive field
        value = getattr(progress, attr, None)
        if value is not None and hasattr(child, attr):
            changes[attr] = value
    return dataclasses.replace(child, **changes) if changes else child


# ------------------------------------------------------------------------------------------ nodes
class _Node:
    __slots__ = ("key", "kind", "parent", "rows", "child", "fanout_id", "first_seen", "pending")

    def __init__(self, key: str, kind: str, parent: _Node | None) -> None:
        self.key = key
        self.kind = kind  # "root" | "group" | "child"
        self.parent = parent
        self.rows: list[_Node] = []
        self.child: ChildSummary | None = None
        self.fanout_id: str | None = None
        self.first_seen = time.monotonic()
        self.pending: str | None = None

    def row(self) -> int:
        return self.parent.rows.index(self) if self.parent is not None else 0

    def leaf_children(self) -> list[ChildSummary]:
        return [n.child for n in self.rows if n.child is not None]


@dataclasses.dataclass(frozen=True, slots=True)
class ActivitySummary:
    running: int = 0
    done: int = 0
    failed: int = 0
    stopped: int = 0
    cost_usd: float = 0.0
    stopping: int = 0  # rows with a stop request in flight (drives the red flash of the one-line status)
    worst: str = ""  # worst semantic role in the whole tree (WORST_ORDER), "" when empty
    needs_you: int = 0  # children waiting on the user (``child_role == "needs_you"``), not in ``running``

    @property
    def total(self) -> int:
        return self.running + self.needs_you + self.done + self.failed + self.stopped

    def text(self) -> str:
        if not self.total:
            return "No subagents in this session"
        parts = [f"{self.needs_you} need{'s' if self.needs_you == 1 else ''} you"] if self.needs_you else []
        parts += [f"{self.running} running", f"{self.done} done"]
        if self.failed:
            parts.append(f"{self.failed} failed")
        if self.stopped:
            parts.append(f"{self.stopped} stopped")
        cost = f" — {format_cost(self.cost_usd)}" if self.cost_usd else ""
        return " · ".join(parts) + cost


# ------------------------------------------------------------------------------------------ model
class ChildTreeModel(QAbstractItemModel):
    """Tree of children for one host session; see the module docstring."""

    summaryChanged = Signal(object)  # ActivitySummary
    childChanged = Signal(object)  # ChildSummary — after a flush, for each changed child
    #: ``(key, kind)`` live lifecycle edges for flash feedback: "started" (first seen live while active,
    #: or resumed) and "finished" (reached "completed"). Snapshots never emit.
    transition = Signal(str, str)
    #: ``(key, pending)`` when a row's pending action changes ("stopping" / "resuming" / None).
    pendingChanged = Signal(str, object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._root = _Node("", "root", None)
        self._nodes: dict[str, _Node] = {}
        self._root_session = ""
        self._dirty: set[str] = set()
        self._touched_live: set[str] = set()
        self._summary = ActivitySummary()
        self._agg_cache: dict[str, tuple[SubtreeCounts, str | None]] = {}
        #: child id -> permission badge text (:data:`PermissionRole`); kept apart from the nodes so a
        #: badge set before its row arrives shows when it does
        self._permission_badges: dict[str, str] = {}
        self.flushes = 0  # instrumentation for tests

        self._flush_timer = QTimer(self)
        self._flush_timer.setSingleShot(True)
        self._flush_timer.setInterval(FLUSH_INTERVAL_MS)
        self._flush_timer.timeout.connect(self.flush)

        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(ELAPSED_INTERVAL_MS)
        self._elapsed_timer.timeout.connect(self._tick_elapsed)

    # ---------------------------------------------------------------------------------- state API
    @property
    def root_session(self) -> str:
        return self._root_session

    @property
    def summary(self) -> ActivitySummary:
        return self._summary

    def reset(self, root_session: str) -> None:
        self.beginResetModel()
        self._root = _Node("", "root", None)
        self._nodes.clear()
        self._dirty.clear()
        self._touched_live.clear()
        self._agg_cache.clear()
        self._root_session = root_session or ""
        self.endResetModel()
        self._flush_timer.stop()
        self._update_summary(force=True)
        self._sync_elapsed_timer()

    def begin_snapshot(self) -> None:
        """Start tracking live-touched ids so a slower snapshot cannot overwrite newer live state."""
        self._touched_live.clear()

    def apply_snapshot(self, children: Iterable[ChildSummary]) -> None:
        """Merge a ``list_children`` result; rows updated live since :meth:`begin_snapshot` win."""
        for child in children:
            if child.id in self._touched_live and child.id in self._nodes:
                continue
            self._upsert(child)
        self._touched_live.clear()
        self.flush()

    def belongs(self, child: ChildSummary) -> bool:
        if not self._root_session:
            return False
        return (
            child.root_id == self._root_session
            or child.parent_id == self._root_session
            or child.parent_id in self._nodes
            or child.id in self._nodes
        )

    def upsert(self, child: ChildSummary) -> bool:
        """Live upsert (also used for ``childFinished``). Returns False if not in this tree."""
        if not self.belongs(child):
            return False
        self._touched_live.add(child.id)
        self._upsert(child, live=True)
        return True

    def apply_progress(self, progress: ChildProgress) -> bool:
        node = self._nodes.get(progress.child_id)
        if node is None or node.child is None:
            return False
        self._touched_live.add(progress.child_id)
        merged = merge_progress(node.child, progress)
        if merged != node.child:
            node.child = merged
            self._mark_dirty(node)
        return True

    def set_pending(self, child_id: str, pending: str | None) -> None:
        node = self._nodes.get(child_id)
        if node is not None and node.pending != pending:
            node.pending = pending
            self._mark_dirty(node)
            self.flush()
            self.pendingChanged.emit(child_id, pending)

    def pending(self, child_id: str) -> str | None:
        node = self._nodes.get(child_id)
        return node.pending if node is not None else None

    def set_permission_badges(self, badges: Mapping[str, str]) -> None:
        """Replace every child's permission badge (:data:`PermissionRole`); repaint only changed rows."""
        new = {k: v for k, v in badges.items() if k and v}
        changed = {k for k in new.keys() | self._permission_badges.keys() if new.get(k) != self._permission_badges.get(k)}
        if not changed:
            return
        self._permission_badges = new
        marked = False
        for key in changed:
            node = self._nodes.get(key)
            if node is not None:
                self._mark_dirty(node)
                marked = True
        if marked:
            self.flush()

    def permission_badge(self, child_id: str) -> str | None:
        return self._permission_badges.get(child_id)

    def descendants(self, key: str, *, active_only: bool = False) -> list[ChildSummary]:
        """Every child below ``key`` (a child id or a fan-out group key), depth-first, parents first."""
        node = self._nodes.get(key)
        out: list[ChildSummary] = []
        if node is None:
            return out
        stack = list(reversed(node.rows))
        while stack:
            n = stack.pop()
            if n.child is not None and (not active_only or n.child.status in ACTIVE_STATUSES):
                out.append(n.child)
            stack.extend(reversed(n.rows))
        return out

    def subtree(self, key: str) -> tuple[SubtreeCounts, str | None]:
        """``(counts below the row, worst role of the row's subtree including itself)`` (cached)."""
        cached = self._agg_cache.get(key)
        if cached is not None:
            return cached
        node = self._nodes.get(key)
        if node is None:
            return SubtreeCounts(), None
        counts = {"total": 0, "done": 0, "running": 0, "needs_you": 0, "failed": 0, "stopped": 0}
        roles: set[str] = set()
        if node.child is not None:
            roles.add(child_role(node.child.status))
        for c in self.descendants(key):
            role = child_role(c.status)
            roles.add(role)
            counts["total"] += 1
            counts[role] += 1
        result = (SubtreeCounts(**counts), worst_role(roles))
        self._agg_cache[key] = result
        return result

    def child(self, child_id: str) -> ChildSummary | None:
        node = self._nodes.get(child_id)
        return node.child if node is not None else None

    def children_list(self) -> list[ChildSummary]:
        return [n.child for n in self._nodes.values() if n.child is not None]

    def group_children(self, index: QModelIndex) -> list[ChildSummary]:
        node = self._node(index)
        return node.leaf_children() if node is not None and node.kind == "group" else []

    def index_for(self, key: str, column: int = 0) -> QModelIndex:
        node = self._nodes.get(key)
        if node is None or node.parent is None:
            return QModelIndex()
        return self.createIndex(node.row(), column, node)

    # ------------------------------------------------------------------------------- internals
    def _upsert(self, child: ChildSummary, *, live: bool = False) -> None:
        node = self._nodes.get(child.id)
        if node is None:
            self._insert(child, live=live)
            return
        if node.child != child:
            old = node.child
            if old is not None and old.terminal != child.terminal:
                node.first_seen = time.monotonic()
            node.child = child
            cleared = node.pending == "stopping" and child.terminal or node.pending == "resuming" and not child.terminal
            if cleared:
                node.pending = None
            self._mark_dirty(node)
            if cleared:
                self.pendingChanged.emit(child.id, None)
            if live and old is not None:
                if old.terminal and not child.terminal:
                    self.transition.emit(child.id, "started")
                elif not old.terminal and child.status == "completed":
                    self.transition.emit(child.id, "finished")

    def _container_for(self, child: ChildSummary) -> _Node:
        if child.parent_id == self._root_session or child.parent_id not in self._nodes:
            parent = self._root
        else:
            parent = self._nodes[child.parent_id]
        if not child.fanout_id:
            return parent
        key = f"fanout:{child.parent_id}:{child.fanout_id}"
        group = self._nodes.get(key)
        if group is None:
            group = _Node(key, "group", parent)
            group.fanout_id = child.fanout_id
            self._insert_node(parent, group)
        return group

    def _insert(self, child: ChildSummary, *, live: bool = False) -> None:
        container = self._container_for(child)
        node = _Node(child.id, "child", container)
        node.child = child
        if not live and not child.terminal:
            # A row first seen in a snapshot may have started earlier: trust the core's wall clock when
            # plausible. A row first seen live has just launched, so the local clock is exact (and
            # immune to a core whose clock is not wall time, like FakeCore's).
            wall = time.time() - child.started_at if child.started_at else -1.0
            if 0 <= wall < _PLAUSIBLE_WALL_ELAPSED_S:
                node.first_seen -= wall
        self._insert_node(container, node)
        self._agg_cache.clear()
        if container.kind != "root":
            self._mark_dirty(container)
        self._adopt_orphans(node)
        self._update_summary()
        self._sync_elapsed_timer()
        if live and not child.terminal:
            self.transition.emit(child.id, "started")

    def _insert_node(self, parent: _Node, node: _Node) -> None:
        row = len(parent.rows)
        self.beginInsertRows(self._index_of(parent), row, row)
        node.parent = parent
        parent.rows.append(node)
        self._nodes[node.key] = node
        self.endInsertRows()

    def _adopt_orphans(self, parent_node: _Node) -> None:
        """Children that arrived before their parent sit at the root; move them under it now."""
        orphans = [
            n
            for n in list(self._root.rows)
            if (n.child is not None and n.child.parent_id == parent_node.key)
            or (n.kind == "group" and n.key.startswith(f"fanout:{parent_node.key}:"))
        ]
        for orphan in orphans:
            row = orphan.row()
            self.beginRemoveRows(QModelIndex(), row, row)
            self._root.rows.pop(row)
            self.endRemoveRows()
            new_row = len(parent_node.rows)
            self.beginInsertRows(self._index_of(parent_node), new_row, new_row)
            orphan.parent = parent_node
            parent_node.rows.append(orphan)
            self.endInsertRows()

    def _mark_dirty(self, node: _Node) -> None:
        self._dirty.add(node.key)
        self._agg_cache.clear()
        up = node.parent
        while up is not None and up.kind != "root":  # ancestors show subtree aggregates
            self._dirty.add(up.key)
            up = up.parent
        if not self._flush_timer.isActive():
            self._flush_timer.start()

    def flush(self) -> None:
        """Emit the coalesced ``dataChanged`` for every dirty row (normally run by the timer)."""
        self._flush_timer.stop()
        if not self._dirty:
            return
        keys, self._dirty = self._dirty, set()
        self.flushes += 1
        last = len(COLUMN_TITLES) - 1
        changed: list[ChildSummary] = []
        for key in keys:
            node = self._nodes.get(key)
            if node is None or node.parent is None:
                continue
            row = node.row()
            self.dataChanged.emit(self.createIndex(row, 0, node), self.createIndex(row, last, node))
            if node.child is not None:
                changed.append(node.child)
        self._update_summary()
        self._sync_elapsed_timer()
        for child in changed:
            self.childChanged.emit(child)

    def _update_summary(self, *, force: bool = False) -> None:
        running = needs_you = done = failed = stopped = stopping = 0
        cost = 0.0
        roles: set[str] = set()
        for node in self._nodes.values():
            c = node.child
            if c is None:
                continue
            cost += c.cost_usd or 0.0
            roles.add(child_role(c.status))
            if node.pending == "stopping":
                stopping += 1
            role = child_role(c.status)
            if role == "needs_you":
                needs_you += 1
            elif role == "running":
                running += 1
            elif role == "done":
                done += 1
            elif role == "failed":
                failed += 1
            else:
                stopped += 1
        summary = ActivitySummary(
            running, done, failed, stopped, round(cost, 6), stopping, worst_role(roles) or "", needs_you
        )
        if force or summary != self._summary:
            self._summary = summary
            self.summaryChanged.emit(summary)

    def _sync_elapsed_timer(self) -> None:
        if self._summary.running or self._summary.needs_you:
            if not self._elapsed_timer.isActive():
                self._elapsed_timer.start()
        else:
            self._elapsed_timer.stop()

    def _tick_elapsed(self) -> None:
        for node in self._nodes.values():
            c = node.child
            if c is not None and c.status in ACTIVE_STATUSES and node.parent is not None:
                idx = self.createIndex(node.row(), COL_ELAPSED, node)
                self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DisplayRole])
                if node.parent.kind == "group":
                    gidx = self.createIndex(node.parent.row(), COL_ELAPSED, node.parent)
                    self.dataChanged.emit(gidx, gidx, [Qt.ItemDataRole.DisplayRole])
        self._sync_elapsed_timer()

    def _elapsed(self, node: _Node) -> float | None:
        c = node.child
        if c is None:
            return None
        if c.terminal:
            if c.finished_at and c.started_at and c.finished_at >= c.started_at:
                return c.finished_at - c.started_at
            return None
        return time.monotonic() - node.first_seen

    def _group_elapsed(self, node: _Node) -> float | None:
        values = [v for v in (self._elapsed(n) for n in node.rows if n.child is not None) if v is not None]
        return max(values) if values else None

    # -------------------------------------------------------------------------- Qt model plumbing
    def _node(self, index: QModelIndex | QPersistentModelIndex) -> _Node | None:
        if not index.isValid():
            return None
        return index.internalPointer()

    def _index_of(self, node: _Node) -> QModelIndex:
        if node.parent is None:
            return QModelIndex()
        return self.createIndex(node.row(), 0, node)

    def index(self, row: int, column: int, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> QModelIndex:  # noqa: B008
        pnode = self._node(parent) or self._root
        if 0 <= row < len(pnode.rows) and 0 <= column < len(COLUMN_TITLES):
            return self.createIndex(row, column, pnode.rows[row])
        return QModelIndex()

    def parent(self, index: QModelIndex | QPersistentModelIndex = QModelIndex()) -> QModelIndex:  # type: ignore[override]  # noqa: B008
        node = self._node(index)
        if node is None or node.parent is None or node.parent is self._root:
            return QModelIndex()
        return self.createIndex(node.parent.row(), 0, node.parent)

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        if parent.isValid() and parent.column() != 0:
            return 0
        node = self._node(parent) or self._root
        return len(node.rows)

    def columnCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        return len(COLUMN_TITLES)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return COLUMN_TITLES[section]
        return None

    def flags(self, index: QModelIndex | QPersistentModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        node = self._node(index)
        if node is None:
            return None
        if node.kind == "group":
            return self._group_data(node, index.column(), role)
        return self._child_data(node, index.column(), role)

    def _child_data(self, node: _Node, col: int, role: int) -> Any:
        c = node.child
        assert c is not None
        if role == Qt.ItemDataRole.DisplayRole:
            if col == COL_TASK:
                return c.title
            if col == COL_STATUS:
                if node.pending == "stopping":
                    return "Stopping…"
                if node.pending == "resuming":
                    return "Resuming…"
                badge = self._permission_badges.get(c.id)
                if badge:
                    return badge
                return STATUS_LABELS.get(c.status, c.status)
            if col == COL_PROGRESS:
                if c.iterations_max:
                    return f"{c.iterations_used}/{c.iterations_max}"
                return f"{round(c.progress * 100)}%" if c.progress is not None else ""
            if col == COL_COST:
                return format_cost(c.cost_usd)
            if col == COL_ELAPSED:
                return format_elapsed(self._elapsed(node))
            return None
        if role == ChildRole:
            return c
        if role == KindRole:
            return "child"
        if role == KeyRole:
            return c.id
        if role == StatusRole:
            return c.status
        if role == PendingRole:
            return node.pending
        if role == PermissionRole:
            return self._permission_badges.get(c.id)
        if role == ProgressRole:
            if c.status == "completed":
                return 1.0
            return c.progress
        if role == DetailRole:
            detail = child_detail(c)
            if node.rows:
                agg = self.subtree(node.key)[0].text()
                return f"{agg} · {detail}" if detail else agg
            return detail
        if role == DotStatusRole:
            if not node.rows:
                return c.status
            urgent = urgent_status(self.subtree(node.key)[0], own=c.status)
            return c.status if child_role(urgent) == child_role(c.status) else urgent
        if role == AggregateRole:
            return self.subtree(node.key)[0] if node.rows else None
        if role == Qt.ItemDataRole.ToolTipRole:
            tip = child_tooltip(c)
            if node.rows:
                tip += f"<br>Below: {_esc(self.subtree(node.key)[0].text())}"
            return tip
        if role == Qt.ItemDataRole.TextAlignmentRole and col in (COL_COST, COL_ELAPSED, COL_PROGRESS):
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if role == Qt.ItemDataRole.AccessibleTextRole and col == COL_TASK:
            return f"{c.title}, {STATUS_LABELS.get(c.status, c.status)}"
        return None

    def _group_status(self, node: _Node) -> str:
        """Most current status of the whole fan-out subtree (:func:`urgent_status`)."""
        return urgent_status(self.subtree(node.key)[0]) or "completed"

    def _group_data(self, node: _Node, col: int, role: int) -> Any:
        kids = node.leaf_children()
        total = len(kids)
        finished = sum(1 for k in kids if k.terminal)
        if role == Qt.ItemDataRole.DisplayRole:
            if col == COL_TASK:
                return f"Fan-out · {total} task{'s' if total != 1 else ''}"
            if col == COL_STATUS:
                return "Working" if any(k.status in ACTIVE_STATUSES for k in self.descendants(node.key)) else "Finished"
            if col == COL_PROGRESS:
                # The same subtree denominator as the aggregate subtitle ("6/8 done, …"): grandchildren
                # count, so the row never shows two different totals side by side.
                counts = self.subtree(node.key)[0]
                return f"{counts.done}/{counts.total}" if counts.total else f"{finished}/{total}"
            if col == COL_COST:
                return format_cost(sum(k.cost_usd or 0.0 for k in kids))
            if col == COL_ELAPSED:
                return format_elapsed(self._group_elapsed(node))
            return None
        if role == KindRole:
            return "group"
        if role == KeyRole:
            return node.key
        if role == ChildRole:
            return None
        if role in (StatusRole, DotStatusRole):
            return self._group_status(node)
        if role == AggregateRole:
            return self.subtree(node.key)[0]
        if role == ProgressRole:
            return finished / total if total else None
        if role == DetailRole:
            return self.subtree(node.key)[0].text()
        if role == Qt.ItemDataRole.ToolTipRole:
            return f"Parallel delegation <b>{_esc(node.fanout_id or '')}</b>: {finished} of {total} finished"
        if role == Qt.ItemDataRole.TextAlignmentRole and col in (COL_COST, COL_ELAPSED, COL_PROGRESS):
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return None


__all__ = [
    "ACTIVE_STATUSES",
    "COLUMN_TITLES",
    "COL_COST",
    "COL_ELAPSED",
    "COL_PROGRESS",
    "COL_STATUS",
    "COL_TASK",
    "STATUS_LABELS",
    "TERMINAL_CHILD_STATUSES",
    "ActivitySummary",
    "AggregateRole",
    "ChildRole",
    "DotStatusRole",
    "SubtreeCounts",
    "WORST_ORDER",
    "child_role",
    "worst_role",
    "ChildTreeModel",
    "DetailRole",
    "KeyRole",
    "KindRole",
    "PendingRole",
    "PermissionRole",
    "ProgressRole",
    "StatusRole",
    "child_detail",
    "child_tooltip",
    "format_cost",
    "format_elapsed",
    "merge_progress",
    "urgent_status",
]

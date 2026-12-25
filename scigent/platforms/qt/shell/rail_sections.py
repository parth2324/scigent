"""The session rail's display rows: project groups over the flat session model, plus the archived list.

:class:`SessionListModel` (``session_rail.py``) stays the one source of truth for every session. A
:class:`RailRowsModel` is a thin, rebuilt-on-change view over it: in the MAIN list it emits one header
row per project, that project's sessions when the group is expanded, then a muted "Sessions" label
and the unfiled sessions — both orders are ``contracts.sorted_by_sort_key`` over the core's natural
order (projects as the core lists them, sessions newest first), so the rail shows exactly the order
the core persists (a never-placed row, e.g. a new session, on top); in the ARCHIVED list it is a flat,
newest-first list of the archived sessions. Both apply the rail's find filter. Session rows forward
every role to the source model, so the delegate and the rail's callers read them exactly as before.

Both lists are :class:`SessionListView`, which carries the rail's drag and drop (:func:`plan_drop`
turns a pointer position into a :class:`DropPlan`; the rail applies it through the core, so the order
persists). User, 2026-12-23: the rail has no background S any more (it moved to the Subagents pane);
the MAIN list grows all the way down to the archived section.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Final

from PySide6.QtCore import (
    QAbstractListModel,
    QByteArray,
    QMimeData,
    QModelIndex,
    QPersistentModelIndex,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QCursor,
    QDrag,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
)
from PySide6.QtWidgets import QAbstractItemView, QApplication, QListView, QWidget

from scigent.platforms.qt.contracts import ProjectSummary, SessionSummary, sorted_by_sort_key
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.rendering.theme import SHAPE

SessionRole = Qt.ItemDataRole.UserRole + 1
IdRole = Qt.ItemDataRole.UserRole + 2
RunningRole = Qt.ItemDataRole.UserRole + 3
UnreadRole = Qt.ItemDataRole.UserRole + 4
FailedRole = Qt.ItemDataRole.UserRole + 6
#: "session" | "header" (a project group) | "label" (the muted "Sessions" caption)
KindRole = Qt.ItemDataRole.UserRole + 10
ProjectIdRole = Qt.ItemDataRole.UserRole + 11
CountRole = Qt.ItemDataRole.UserRole + 12
ExpandedRole = Qt.ItemDataRole.UserRole + 13
#: True for a session row shown inside a project group (the delegate then drops the project subtitle)
GroupedRole = Qt.ItemDataRole.UserRole + 14

KIND_SESSION = "session"
KIND_HEADER = "header"
KIND_LABEL = "label"
UNFILED_LABEL = "Sessions"
#: How the manual order is changed (row tooltips name it; the rail's drop and key handling act on it).
REORDER_HINT: Final = "Drag, or Alt+Up / Alt+Down, to reorder"


def session_title(summary: SessionSummary | None) -> str:
    if summary is None:
        return ""
    return (summary.title or "").strip() or "New session"


def matches_filter(summary: SessionSummary, needle: str) -> bool:
    """Every whitespace-separated word of ``needle`` (casefolded) occurs in the title, project or id."""
    if not needle:
        return True
    hay = " ".join(filter(None, (session_title(summary), summary.project_name or "", summary.id))).casefold()
    return all(part in hay for part in needle.split())


def _newest_first(rows: Iterable[SessionSummary]) -> list[SessionSummary]:
    return sorted(rows, key=lambda s: (-s.updated_at, s.id))


def _manual_order(rows: Iterable[SessionSummary]) -> list[SessionSummary]:
    """A group's sessions in the user's order: the core's rule (``contracts.sorted_by_sort_key``) over
    the core's natural order (newest first), so rail and core always agree."""
    return sorted_by_sort_key(_newest_first(rows))


def _project_order(projects: Iterable[ProjectSummary]) -> list[ProjectSummary]:
    """Projects in the user's order: the core's rule over the order the core listed them in (never
    re-sorted by name here, or the rail and the core would disagree about unplaced projects)."""
    return sorted_by_sort_key(list(projects))


class RailRowsModel(QAbstractListModel):
    """Display rows over a ``SessionListModel``. ``archived=False``: grouped main list; True: archived list."""

    def __init__(self, source: Any, *, archived: bool, parent: Any = None) -> None:
        super().__init__(parent)
        self._source = source
        self._archived = archived
        self._projects: list[ProjectSummary] = []
        self._collapsed: set[str] = set()
        self._needle = ""
        self._rows: list[tuple[str, str]] = []  # (kind, key): key = session id / project id / ""
        self._row_of: dict[str, int] = {}  # session id -> display row
        self._names: dict[str, str] = {}  # project id -> label (incl. ids only seen on sessions)
        source.modelReset.connect(self.rebuild)
        source.rowsInserted.connect(self.rebuild)
        source.rowsRemoved.connect(self.rebuild)
        source.dataChanged.connect(self._on_source_changed)
        self.rebuild()

    # -- configuration
    def sourceModel(self) -> Any:  # noqa: N802 - mirrors QSortFilterProxyModel for the delegate
        return self._source

    def status_label(self, session_id: str) -> str | None:
        return self._source.status_label(session_id)

    def set_projects(self, projects: Iterable[ProjectSummary]) -> None:
        self._projects = list(projects)
        self.rebuild()

    def projects(self) -> list[ProjectSummary]:
        return list(self._projects)

    def set_collapsed(self, collapsed: Iterable[str]) -> None:
        self._collapsed = set(collapsed)
        self.rebuild()

    def set_filter(self, text: str) -> None:
        needle = (text or "").strip().casefold()
        if needle != self._needle:
            self._needle = needle
            self.rebuild()

    @property
    def filtering(self) -> bool:
        return bool(self._needle)

    @property
    def archived(self) -> bool:
        return self._archived

    # -- structure
    def _structure(self) -> tuple[list[tuple[str, str]], dict[str, str]]:
        rows: list[tuple[str, str]] = []
        sessions = [s for s in self._source.summaries() if s.archived == self._archived]
        names = {p.id: p.name for p in self._projects}
        if self._archived:
            rows = [(KIND_SESSION, s.id) for s in _newest_first(sessions) if matches_filter(s, self._needle)]
            return rows, names
        members: dict[str, list[SessionSummary]] = {pid: [] for pid in names}
        unfiled: list[SessionSummary] = []
        for s in sessions:
            if s.project_id:
                if s.project_id not in names:  # the listing knows a project the project list has not caught up on
                    names[s.project_id] = s.project_name or "Project"
                    members[s.project_id] = []
                members[s.project_id].append(s)
            else:
                unfiled.append(s)
        any_header = False
        for pid in self._project_ids(names):
            shown = [s for s in _manual_order(members[pid]) if matches_filter(s, self._needle)]
            if self._needle and not shown:
                continue
            rows.append((KIND_HEADER, pid))
            any_header = True
            if self._needle or pid not in self._collapsed:
                rows.extend((KIND_SESSION, s.id) for s in shown)
        loose = [(KIND_SESSION, s.id) for s in _manual_order(unfiled) if matches_filter(s, self._needle)]
        if any_header and loose:
            rows.append((KIND_LABEL, ""))
        rows.extend(loose)
        return rows, names

    def _project_ids(self, names: dict[str, str]) -> list[str]:
        """Every project id in ``names`` in the user's order (listed projects first, by ``sort_key``; ids
        only seen on sessions after them, by name)."""
        listed = [p.id for p in _project_order(self._projects)]
        known = set(listed)
        extra = sorted((pid for pid in names if pid not in known), key=lambda p: (names[p].casefold(), p))
        return listed + extra

    def rebuild(self, *_: Any) -> None:
        rows, names = self._structure()
        self._names = names
        if rows == self._rows:
            if rows:
                self.dataChanged.emit(self.index(0, 0), self.index(len(rows) - 1, 0))
            return
        self.beginResetModel()
        self._rows = rows
        self._row_of = {key: i for i, (kind, key) in enumerate(rows) if kind == KIND_SESSION}
        self.endResetModel()

    def _on_source_changed(self, *_: Any) -> None:
        self.rebuild()  # an upsert may move a session between groups / lists; else this is a repaint

    # -- queries
    def kind_at(self, row: int) -> str:
        return self._rows[row][0] if 0 <= row < len(self._rows) else ""

    def key_at(self, row: int) -> str:
        return self._rows[row][1] if 0 <= row < len(self._rows) else ""

    def row_of(self, session_id: str) -> int:
        return self._row_of.get(session_id, -1)

    def header_row(self, project_id: str) -> int:
        for i, (kind, key) in enumerate(self._rows):
            if kind == KIND_HEADER and key == project_id:
                return i
        return -1

    def session_ids(self) -> list[str]:
        return [key for kind, key in self._rows if kind == KIND_SESSION]

    def project_name(self, project_id: str) -> str:
        return self._names.get(project_id, "")

    def members(self, project_id: str) -> list[SessionSummary]:
        return [s for s in self._source.summaries() if s.project_id == project_id and not s.archived]

    def group_order(self, project_id: str | None) -> list[str]:
        """Every (non-archived) session id of a group in display order, ignoring collapse and filter;
        ``None`` is the unfiled group."""
        rows = [
            s for s in self._source.summaries() if s.archived == self._archived and (s.project_id or None) == project_id
        ]
        return [s.id for s in (_newest_first(rows) if self._archived else _manual_order(rows))]

    def project_order(self) -> list[str]:
        """Every project id in display order (empty projects included)."""
        return self._project_ids(dict(self._names))

    def draggable(self, row: int) -> bool:
        """A session or project header of the MAIN list, while no filter is set, can be dragged."""
        return not self._archived and not self._needle and self.kind_at(row) in (KIND_SESSION, KIND_HEADER)

    def is_expanded(self, project_id: str) -> bool:
        return bool(self._needle) or project_id not in self._collapsed

    # -- Qt model API
    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008, N802
        return 0 if parent.isValid() else len(self._rows)

    def flags(self, index: QModelIndex | QPersistentModelIndex) -> Qt.ItemFlag:
        kind = self.kind_at(index.row()) if index.isValid() else ""
        if kind == KIND_SESSION:
            return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if kind == KIND_HEADER:
            return Qt.ItemFlag.ItemIsEnabled
        return Qt.ItemFlag.NoItemFlags

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._rows)):
            return None
        kind, key = self._rows[index.row()]
        if role == KindRole:
            return kind
        if kind == KIND_SESSION:
            if role == GroupedRole:
                s = self._source.summary(key)
                return bool(not self._archived and s is not None and s.project_id)
            src = self._source.index_of(key)
            return self._source.data(src, role) if src.isValid() else None
        if kind == KIND_LABEL:
            return UNFILED_LABEL if role == Qt.ItemDataRole.DisplayRole else None
        # project header
        if role == Qt.ItemDataRole.DisplayRole:
            return self._names.get(key, "")
        if role == Qt.ItemDataRole.AccessibleTextRole:  # the expanded state reaches screen readers too
            n = len(self.members(key))
            state = "expanded" if self.is_expanded(key) else "collapsed"
            return f"{self._names.get(key, '')}, {n} session{'s' if n != 1 else ''}, {state}"
        if role == ProjectIdRole:
            return key
        if role == CountRole:
            return len(self.members(key))
        if role == ExpandedRole:
            return self.is_expanded(key)
        if role == RunningRole:
            return any(self._source.is_running(s.id) for s in self.members(key))
        if role == UnreadRole:
            return any(self._source.is_unread(s.id) for s in self.members(key))
        if role == FailedRole:
            return False
        if role == Qt.ItemDataRole.ToolTipRole:
            n = len(self.members(key))
            state = "expanded" if self.is_expanded(key) else "collapsed"
            label = f"{self._names.get(key, '')} — {n} session{'s' if n != 1 else ''} ({state}; click to toggle)"
            return f"{label}\n{REORDER_HINT}"
        return None


# ------------------------------------------------------------------------------------------ drag & drop
#: The rail's drag payload (``session:<id>`` / ``project:<id>``); only the rail's own lists accept it.
RAIL_MIME: Final = "application/x-scigent-rail-item"
DRAG_SESSION: Final = "session"
DRAG_PROJECT: Final = "project"
#: While dragging within this distance of the list's top / bottom edge, the list scrolls.
DRAG_SCROLL_MARGIN: Final = 28
DRAG_SCROLL_STEP: Final = 10
DRAG_SCROLL_MS: Final = 30
#: The drop indicator: an insertion line this thick, inset from the row edges like the row fills.
DROP_LINE_W: Final = 2.0
DROP_INSET: Final = 6


@dataclass(frozen=True, slots=True)
class DropPlan:
    """Where a drop lands.

    ``kind`` :data:`DRAG_SESSION`: session ``key`` goes to group ``project_id`` (None = no project) at
    ``index`` of that group's order without it. :data:`DRAG_PROJECT`: project ``key`` goes to ``index``
    of the project order without it. The indicator is either ``line_y`` (an insertion line, viewport y)
    or ``box`` (a project header outlined: "into this project")."""

    kind: str
    key: str
    project_id: str | None
    index: int
    line_y: int | None = None
    box: QRect | None = None

    def apply_to(self, current: list[str]) -> list[str]:
        """``current`` (an order) with :attr:`key` moved / inserted at :attr:`index`."""
        rest = [k for k in current if k != self.key]
        i = max(0, min(self.index, len(rest)))
        return [*rest[:i], self.key, *rest[i:]]


def encode_drag(kind: str, key: str) -> QMimeData:
    mime = QMimeData()
    mime.setData(RAIL_MIME, QByteArray(f"{kind}:{key}".encode()))
    return mime


def decode_drag(mime: QMimeData | None) -> tuple[str, str] | None:
    if mime is None or not mime.hasFormat(RAIL_MIME):
        return None
    kind, _, key = bytes(mime.data(RAIL_MIME).data()).decode("utf-8", "replace").partition(":")
    return (kind, key) if kind in (DRAG_SESSION, DRAG_PROJECT) and key else None


def _rows_bottom(view: QListView, rows: RailRowsModel) -> int:
    n = rows.rowCount()
    return view.visualRect(rows.index(n - 1, 0)).bottom() + 1 if n else 0


def _group_of(rows: RailRowsModel, session_id: str) -> str | None:
    s = rows.sourceModel().summary(session_id)
    return (s.project_id or None) if s is not None else None


def _project_block(view: QListView, rows: RailRowsModel, project_id: str) -> tuple[int, int]:
    """Viewport y of the top of a project's header and of the bottom of its last shown row."""
    first = last = rows.header_row(project_id)
    while rows.kind_at(last + 1) == KIND_SESSION and rows.data(rows.index(last + 1, 0), GroupedRole):
        last += 1
    return view.visualRect(rows.index(first, 0)).top(), view.visualRect(rows.index(last, 0)).bottom() + 1


def plan_drop(view: QListView, pos: QPoint, payload: tuple[str, str]) -> DropPlan | None:
    """The drop for ``payload`` (from :func:`decode_drag`) at viewport ``pos``; None where dropping
    changes nothing or is not allowed (the archived list; while a find filter is set)."""
    rows = view.model()
    if not isinstance(rows, RailRowsModel) or rows.archived or rows.filtering:
        return None
    kind, key = payload
    plan = _plan_session(view, rows, pos, key) if kind == DRAG_SESSION else _plan_project(view, rows, pos, key)
    if plan is None:
        return None
    if kind == DRAG_SESSION:
        if plan.project_id == _group_of(rows, key):
            current = rows.group_order(plan.project_id)
            if plan.apply_to(current) == current:
                return None  # already there
    else:
        current = rows.project_order()
        if plan.apply_to(current) == current:
            return None
    return plan


def _plan_session(view: QListView, rows: RailRowsModel, pos: QPoint, key: str) -> DropPlan | None:
    if rows.sourceModel().summary(key) is None:
        return None
    idx = view.indexAt(pos)
    if not idx.isValid():  # below the rows: the end of the unfiled sessions
        rest = [k for k in rows.group_order(None) if k != key]
        return DropPlan(DRAG_SESSION, key, None, len(rest), line_y=_rows_bottom(view, rows))
    r, rect = idx.row(), view.visualRect(idx)
    kind = rows.kind_at(r)
    if kind == KIND_HEADER:  # onto a project: first in it
        return DropPlan(DRAG_SESSION, key, rows.key_at(r), 0, box=rect)
    if kind == KIND_LABEL:  # the "Sessions" caption: first of the unfiled sessions
        return DropPlan(DRAG_SESSION, key, None, 0, line_y=rect.bottom() + 1)
    target = rows.key_at(r)
    if target == key:
        return None
    pid = _group_of(rows, target)
    rest = [k for k in rows.group_order(pid) if k != key]
    upper = pos.y() < rect.center().y()
    index = rest.index(target) + (0 if upper else 1)
    return DropPlan(DRAG_SESSION, key, pid, index, line_y=rect.top() if upper else rect.bottom() + 1)


def _plan_project(view: QListView, rows: RailRowsModel, pos: QPoint, key: str) -> DropPlan | None:
    order = rows.project_order()
    if key not in order:
        return None
    rest = [p for p in order if p != key]
    if not rest:
        return None
    idx = view.indexAt(pos)
    owner: str | None = None
    if idx.isValid():
        kind = rows.kind_at(idx.row())
        if kind == KIND_HEADER:
            owner = rows.key_at(idx.row())
        elif kind == KIND_SESSION and rows.data(idx, GroupedRole):
            owner = _group_of(rows, rows.key_at(idx.row()))
    if owner is None or owner not in order:  # the unfiled part / below the rows: after every project
        return DropPlan(DRAG_PROJECT, key, None, len(rest), line_y=_project_block(view, rows, rest[-1])[1])
    if owner == key:
        return None
    top, bottom = _project_block(view, rows, owner)
    after = pos.y() >= (top + bottom) / 2
    return DropPlan(DRAG_PROJECT, key, None, rest.index(owner) + (1 if after else 0), line_y=bottom if after else top)


class SessionListView(QListView):
    """The rail's list, with the rail's own drag and drop: a session or project header dragged past
    the drag distance carries a :data:`RAIL_MIME` payload; while it is over the list a calm indicator
    (an accent insertion line, or an outlined project header) shows the :class:`DropPlan`, and a drop
    hands the plan to :attr:`drop_handler`. The rail model's rows decide what may be dragged.

    A left press on a draggable SESSION row only arms the drag: the row is selected (and so activated)
    on RELEASE, and only when no drag started, so dragging a session never switches the chat. A rebuild
    of the rows (a model reset) keeps the scroll position: nothing outside an explicit reveal
    (``SessionRail.select_session``) moves the list under the user."""

    dragStarted = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.drop_handler: Callable[[DropPlan], None] | None = None
        self.drop_plan: DropPlan | None = None
        self._drag_origin: tuple[QPoint, QPersistentModelIndex] | None = None
        self._deferred_press: QPersistentModelIndex | None = None  # a session row pressed, selected on release
        self._drag_payload: tuple[str, str] | None = None  # the drag over this list (while one is)
        self._drag_pos: QPoint | None = None  # its last viewport position
        self._kept_scroll: int | None = None
        self._scroll_dir = 0
        self._scroll_timer = QTimer(self)
        self._scroll_timer.setInterval(DRAG_SCROLL_MS)
        self._scroll_timer.timeout.connect(self._auto_scroll)
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        self.setDropIndicatorShown(False)  # the indicator is painted here (paintEvent)

    # -- scroll position across row rebuilds
    def setModel(self, model: Any) -> None:  # noqa: N802 - Qt override
        old = self.model()
        if old is not None:
            for signal, slot in ((old.modelAboutToBeReset, self._keep_scroll), (old.modelReset, self._restore_scroll)):
                try:
                    signal.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
        super().setModel(model)
        if model is not None:  # connected AFTER the view's own reset handling, so it runs after it
            model.modelAboutToBeReset.connect(self._keep_scroll)
            model.modelReset.connect(self._restore_scroll)

    def _keep_scroll(self) -> None:
        self._kept_scroll = self.verticalScrollBar().value()

    def _restore_scroll(self) -> None:
        kept, self._kept_scroll = self._kept_scroll, None
        if kept is None:
            return
        self.doItemsLayout()  # lay the new rows out now, so the scroll range is the new one
        self.verticalScrollBar().setValue(kept)  # (clamped when the list got shorter)

    # -- starting a drag
    def arm_drag(self, pos: QPoint) -> None:
        """A left press at viewport ``pos``: a drag may start from it (the rail calls this for the
        header presses it consumes)."""
        rows = self.model()
        idx = self.indexAt(pos)
        if isinstance(rows, RailRowsModel) and idx.isValid() and rows.draggable(idx.row()):
            self._drag_origin = (QPoint(pos), QPersistentModelIndex(idx))
        else:
            self._drag_origin = None

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        self._deferred_press = None
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            self.arm_drag(pos)
            origin = self._drag_origin
            rows = self.model()
            if (
                origin is not None
                and event.modifiers() == Qt.KeyboardModifier.NoModifier
                and isinstance(rows, RailRowsModel)
                and rows.kind_at(origin[1].row()) == KIND_SESSION
            ):
                # select on RELEASE: a press that becomes a drag must not activate the session
                self._deferred_press = QPersistentModelIndex(origin[1])
                self.setFocus(Qt.FocusReason.MouseFocusReason)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        origin = self._drag_origin
        if origin is not None:
            if not event.buttons() & Qt.MouseButton.LeftButton:
                self._drag_origin = None
            else:
                if (event.position().toPoint() - origin[0]).manhattanLength() >= QApplication.startDragDistance():
                    self._start_drag(QModelIndex(origin[1]))
                return  # no drag-selecting other rows on the way
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt override
        self._drag_origin = None
        deferred, self._deferred_press = self._deferred_press, None
        if deferred is not None:
            if event.button() == Qt.MouseButton.LeftButton:
                idx = QModelIndex(deferred)
                if idx.isValid() and self.indexAt(event.position().toPoint()) == idx:
                    self.setCurrentIndex(idx)  # a click (no drag): select, so the rail activates it
                    self.clicked.emit(idx)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def drag_payload(self, index: QModelIndex) -> tuple[str, str] | None:
        rows = self.model()
        if not isinstance(rows, RailRowsModel) or not index.isValid() or not rows.draggable(index.row()):
            return None
        kind = DRAG_SESSION if rows.kind_at(index.row()) == KIND_SESSION else DRAG_PROJECT
        return kind, rows.key_at(index.row())

    def _start_drag(self, index: QModelIndex) -> None:
        self._drag_origin = None
        self._deferred_press = None  # the press became a drag: nothing is selected or activated
        payload = self.drag_payload(index)
        if payload is None:
            return
        drag = QDrag(self)
        drag.setMimeData(encode_drag(*payload))
        rect = self.visualRect(index)
        pix = self.viewport().grab(rect)
        if not pix.isNull():
            drag.setPixmap(pix)
            drag.setHotSpot(self.viewport().mapFromGlobal(QCursor.pos()) - rect.topLeft())
        self.dragStarted.emit()
        drag.exec(Qt.DropAction.MoveAction)
        self._end_drag()
        self.setState(QAbstractItemView.State.NoState)  # the drag ate the release: no drag-select after it

    # -- receiving it
    def _plan_for(self, event: QDropEvent) -> DropPlan | None:
        payload = decode_drag(event.mimeData())
        pos = event.position().toPoint()
        self._drag_payload, self._drag_pos = payload, QPoint(pos)
        return plan_drop(self, pos, payload) if payload is not None else None

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802 - Qt override
        if decode_drag(event.mimeData()) is None:
            event.ignore()
            return
        event.setDropAction(Qt.DropAction.MoveAction)
        event.accept()
        self._set_plan(self._plan_for(event))

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802 - Qt override
        if decode_drag(event.mimeData()) is None:
            event.ignore()
            return
        y, h = event.position().y(), self.viewport().height()
        self._scroll_dir = -1 if y < DRAG_SCROLL_MARGIN else 1 if y > h - DRAG_SCROLL_MARGIN else 0
        if self._scroll_dir and not self._scroll_timer.isActive():
            self._scroll_timer.start()
        plan = self._plan_for(event)
        self._set_plan(plan)
        event.setDropAction(Qt.DropAction.MoveAction)
        if plan is None:
            event.ignore()
        else:
            event.accept()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:  # noqa: N802 - Qt override
        self._end_drag()
        event.accept()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802 - Qt override
        plan = self._plan_for(event)
        self._end_drag()
        if plan is None or self.drop_handler is None:
            event.ignore()
            return
        event.setDropAction(Qt.DropAction.MoveAction)
        event.accept()
        self.drop_handler(plan)

    def _end_drag(self) -> None:
        self._scroll_dir = 0
        self._scroll_timer.stop()
        self._drag_payload = self._drag_pos = None
        self._set_plan(None)

    def _auto_scroll(self) -> None:
        bar = self.verticalScrollBar()
        if not self._scroll_dir:
            self._scroll_timer.stop()
            return
        before = bar.value()
        bar.setValue(before + self._scroll_dir * DRAG_SCROLL_STEP)
        if bar.value() != before and self._drag_payload is not None and self._drag_pos is not None:
            # the rows moved under a still pointer: re-aim the indicator at what is under it now
            self._set_plan(plan_drop(self, self._drag_pos, self._drag_payload))

    def _set_plan(self, plan: DropPlan | None) -> None:
        if plan != self.drop_plan:
            self.drop_plan = plan
            self.viewport().update()

    # -- painting
    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        super().paintEvent(event)
        plan = self.drop_plan
        if plan is None:
            return
        accent = theme.palette().color("accent")
        p = QPainter(self.viewport())
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if plan.box is not None:
                half = SHAPE.border_rest / 2
                ring = QRectF(plan.box.adjusted(2, 1, -2, -1)).adjusted(half, half, -half, -half)
                p.setPen(QPen(accent, SHAPE.border_rest))
                p.setBrush(theme.palette().color("accent_fill"))
                p.drawRoundedRect(ring, SHAPE.radius_button, SHAPE.radius_button)
            elif plan.line_y is not None:
                y = min(max(plan.line_y, 1), self.viewport().height() - 1)
                pen = QPen(accent, DROP_LINE_W)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setPen(pen)
                p.drawLine(QPointF(DROP_INSET, y), QPointF(self.viewport().width() - DROP_INSET, y))
        finally:
            p.end()


__all__ = [
    "DRAG_PROJECT",
    "DRAG_SESSION",
    "KIND_HEADER",
    "KIND_LABEL",
    "KIND_SESSION",
    "RAIL_MIME",
    "REORDER_HINT",
    "UNFILED_LABEL",
    "CountRole",
    "DropPlan",
    "ExpandedRole",
    "FailedRole",
    "GroupedRole",
    "IdRole",
    "KindRole",
    "ProjectIdRole",
    "RailRowsModel",
    "RunningRole",
    "SessionListView",
    "SessionRole",
    "UnreadRole",
    "decode_drag",
    "encode_drag",
    "matches_filter",
    "plan_drop",
    "session_title",
]

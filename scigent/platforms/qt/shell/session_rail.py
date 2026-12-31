"""The session rail: wordmark + usage header, project-grouped session list, archived drop-up.

Data comes only from ``CoreFacade.list_sessions`` / ``list_projects`` (via ``run_async``) and the hub's
``sessionsChanged`` / ``sessionUpserted`` / ``projectsChanged`` / ``turnStateChanged`` signals. The
rail never calls ``hub.set_active_session`` itself; it emits :attr:`SessionRail.sessionActivated` and
the main window owns the active session.

Layout, top to bottom: :class:`RailHeader` (SCIGENT wordmark, plan-usage meter, "+" new session,
collapse chevron), the MAIN list (collapsible project groups, then the unfiled sessions; it takes all
the height down to the archived section), and the ARCHIVED section anchored at the bottom: an "Archived (n)" toggle whose list opens UPWARD
above it. Find (Ctrl+K) lays a transient :class:`SessionFindBar` over the header and filters both lists.

Manual order: drag a session within its group, onto a project header or into another group (the
unfiled sessions included) to move it; drag a project header to reorder the projects. Keyboard:
Alt+Up / Alt+Down moves the focused session within its group, or the focused project among the
projects. The order lives in the core (``CoreFacade.reorder_sessions`` / ``reorder_projects`` /
``move_session_to_project(..., index)``, read back as ``sort_key``), so it persists across restarts;
the rail applies it locally at once and re-lists if the core refuses.

Remembered state (``QSettings``): ``rail/collapsedProjects`` (JSON list of project ids) and
``rail/archivedOpen``.
"""

from __future__ import annotations

import dataclasses
import json
import math
import time
from typing import Any

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QRect,
    QRectF,
    QSettings,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QContextMenuEvent,
    QFont,
    QFontMetrics,
    QKeyEvent,
    QPainter,
    QPalette,
    QPen,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QInputDialog,
    QListView,
    QMenu,
    QMessageBox,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import chrome
from scigent.platforms.qt.contracts import CoreFacade, ProjectSummary, SessionSummary, TurnStatus
from scigent.platforms.qt.events import EventHub
from scigent.platforms.qt.rendering.theme import SHAPE, status_color
from scigent.platforms.qt.rendering.theme import palette as theme_palette
from scigent.platforms.qt.share_export import export_share_for
from scigent.platforms.qt.shell.rail_header import RailHeader, format_tokens
from scigent.platforms.qt.shell.rail_sections import (
    DRAG_PROJECT,
    KIND_HEADER,
    KIND_LABEL,
    KIND_SESSION,
    REORDER_HINT,
    CountRole,
    DropPlan,
    ExpandedRole,
    FailedRole,
    GroupedRole,
    IdRole,
    KindRole,
    ProjectIdRole,
    RailRowsModel,
    RunningRole,
    SessionListView,
    SessionRole,
    UnreadRole,
    session_title,
)
from scigent.platforms.qt.shell.session_find import SessionFindBar
from scigent.platforms.qt.workers import run_async

_RUNNING_STATES = frozenset({"running", "interrupting"})

#: QSettings keys (rail-owned).
COLLAPSED_PROJECTS_KEY = "rail/collapsedProjects"
ARCHIVED_OPEN_KEY = "rail/archivedOpen"
NO_ACTIVE_DIR = "No active directory"
#: The archived drop-up shows at most this many rows, and never more than this share of the rail.
ARCHIVED_MAX_ROWS = 6
ARCHIVED_MAX_SHARE = 0.40


def session_tokens_text(s: SessionSummary) -> str:
    """The rail row's spend figure: tokens, compact (``41k tok``, ``1.2M tok``); "" when unknown."""
    return f"{format_tokens(s.tokens_total)} tok" if s.tokens_total else ""


def _relative_time(ts: float, now: float | None = None) -> str:
    if not ts:
        return ""
    delta = max(0.0, (now or time.time()) - ts)
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)} min ago"
    if delta < 86_400:
        return f"{int(delta // 3600)} h ago"
    if delta < 86_400 * 7:
        return f"{int(delta // 86_400)} d ago"
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return bool(value)


# ------------------------------------------------------------------------------------------- model


class SessionListModel(QAbstractListModel):
    """Every known host session (archived included); the proxy decides what is shown."""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self._rows: list[SessionSummary] = []
        self._index: dict[str, int] = {}
        self._turn_state: dict[str, str] = {}
        self._unread: set[str] = set()
        self._read_overrides: set[str] = set()  # core said unread, the user has since looked at it
        self._turn_seq: dict[str, int] = {}  # per-session count of live turn-state updates

    def turn_seq_snapshot(self) -> dict[str, int]:
        return dict(self._turn_seq)

    def prime_turn_states(self, states: dict[str, TurnStatus], snapshot: dict[str, int]) -> None:
        """Apply polled turn states, skipping sessions that got a live update since ``snapshot``."""
        for sid, status in states.items():
            if self._turn_seq.get(sid, 0) == snapshot.get(sid, 0):
                self._turn_state[sid] = status.state
                row = self._index.get(sid)
                if row is not None:
                    self._changed(row)

    # -- Qt model API
    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(self._rows)

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not (0 <= index.row() < len(self._rows)):
            return None
        s = self._rows[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return session_title(s)
        if role == Qt.ItemDataRole.ToolTipRole:
            bits = [session_title(s), s.active_dir or NO_ACTIVE_DIR]
            if s.project_name:
                bits.append(f"Project: {s.project_name}")
            if s.tokens_total:
                bits.append(f"Tokens: {s.tokens_total:,}")
            if s.total_cost_usd:
                bits.append(f"Cost: ${s.total_cost_usd:.2f}")
            bits.append(f"State: {self.state_of(s.id)}")
            if not s.archived:
                bits.append(REORDER_HINT)
            return "\n".join(bits)
        if role == SessionRole:
            return s
        if role == IdRole:
            return s.id
        if role == RunningRole:
            return self.is_running(s.id)
        if role == UnreadRole:
            return self.is_unread(s.id)
        if role == FailedRole:
            return self.state_of(s.id) == "failed"
        return None

    # -- queries
    def index_of(self, session_id: str) -> QModelIndex:
        row = self._index.get(session_id)
        return QModelIndex() if row is None else self.index(row, 0)

    def summary(self, session_id: str) -> SessionSummary | None:
        row = self._index.get(session_id)
        return None if row is None else self._rows[row]

    def summaries(self) -> list[SessionSummary]:
        return list(self._rows)

    def state_of(self, session_id: str) -> str:
        if session_id in self._turn_state:
            return self._turn_state[session_id]
        s = self.summary(session_id)
        return s.status if s is not None else "idle"

    def is_running(self, session_id: str) -> bool:
        return self.state_of(session_id) in _RUNNING_STATES

    def is_unread(self, session_id: str) -> bool:
        if session_id in self._unread:
            return True
        s = self.summary(session_id)
        return bool(s and s.unread and session_id not in self._read_overrides)

    def running_ids(self) -> list[str]:
        return [s.id for s in self._rows if self.is_running(s.id)]

    def status_label(self, session_id: str) -> str | None:
        """The human status word for a session ("Running", "Failed", "Archived"), or
        None when idle. The ONE place these words are chosen (rail rows and the Usage table)."""
        s = self.summary(session_id)
        if s is not None and s.archived:
            return "Archived"
        if self.state_of(session_id) == "failed":
            return "Failed"
        if self.is_running(session_id):
            return "Running"
        return None

    # -- mutation
    def set_sessions(self, rows: list[SessionSummary]) -> None:
        self.beginResetModel()
        self._rows = [r for r in rows if not r.parent_session_id]
        self._index = {s.id: i for i, s in enumerate(self._rows)}
        self.endResetModel()

    def upsert(self, summary: SessionSummary) -> bool:
        """Insert or replace by id. Returns False for rows the rail never shows (delegate children)."""
        if summary.parent_session_id:
            return False
        row = self._index.get(summary.id)
        previous = None if row is None else self._rows[row]
        if summary.unread and (previous is None or not previous.unread):
            self._read_overrides.discard(summary.id)
        if summary.status == "running":
            self._turn_state.setdefault(summary.id, "running")
            if self._turn_state[summary.id] not in _RUNNING_STATES:
                self._turn_state[summary.id] = "running"
        elif self._turn_state.get(summary.id) in _RUNNING_STATES:
            self._turn_state[summary.id] = summary.status
        if row is None:
            self.beginInsertRows(QModelIndex(), len(self._rows), len(self._rows))
            self._rows.append(summary)
            self._index[summary.id] = len(self._rows) - 1
            self.endInsertRows()
        else:
            self._rows[row] = summary
            self._changed(row)
        return True

    def set_turn_state(self, status: TurnStatus) -> None:
        self._turn_state[status.session_id] = status.state
        self._turn_seq[status.session_id] = self._turn_seq.get(status.session_id, 0) + 1
        row = self._index.get(status.session_id)
        if row is not None:
            self._changed(row)

    def set_unread(self, session_id: str, unread: bool) -> None:
        if unread:
            self._unread.add(session_id)
            self._read_overrides.discard(session_id)
        else:
            self._unread.discard(session_id)
            self._read_overrides.add(session_id)
        row = self._index.get(session_id)
        if row is not None:
            self._changed(row)

    def replace_many(self, summaries: list[SessionSummary]) -> None:
        """Replace known rows by id (a local reorder / move): one change notification for all of them."""
        rows = [self._index[s.id] for s in summaries if s.id in self._index]
        for s in summaries:
            row = self._index.get(s.id)
            if row is not None:
                self._rows[row] = s
        if rows:
            self.dataChanged.emit(self.index(min(rows), 0), self.index(max(rows), 0))

    def _changed(self, row: int) -> None:
        idx = self.index(row, 0)
        self.dataChanged.emit(idx, idx)


# ---------------------------------------------------------------------------------------- delegate


class SessionDelegate(QStyledItemDelegate):
    """Two-line session row: indicator · title (bold when unread) / [project ·] time · tokens.

    Also paints the grouped list's one-line rows: a project header (chevron, name, muted count, and the
    group's aggregated running / unread indicator so collapsing never hides activity) and the muted
    "Sessions" caption above the unfiled sessions. Inside a group the project subtitle is dropped.
    """

    INDICATOR_W = 18
    ACTIVE_BAR_W = 3  # the active row's accent bar (a pill: radius = width / 2)

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self.spin_phase = 0.0
        #: the active session (painted as selected in whichever list shows it, even while keyboard focus
        #: sits on a project header, which is not selectable)
        self.active_id = ""

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> QSize:
        fm = QFontMetrics(option.font)
        if index.data(KindRole) in (KIND_HEADER, KIND_LABEL):
            return QSize(200, fm.height() + 2 * SHAPE.space_xs + 4)
        return QSize(200, fm.height() * 2 + 14)

    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        kind = index.data(KindRole)
        if kind == KIND_HEADER:
            self._paint_header(painter, option, index)
            return
        if kind == KIND_LABEL:
            self._paint_label(painter, option, index)
            return
        s: SessionSummary | None = index.data(SessionRole)
        if s is None:
            return
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        selected = bool(opt.state & QStyle.StateFlag.State_Selected) or (
            bool(self.active_id) and s.id == self.active_id
        )
        opt.state &= ~QStyle.StateFlag.State_Selected  # the theme paints the active row itself (below)
        # The style's dotted focus rect is replaced by an accent outline (the spec's focus ring), drawn
        # below; only while the list itself has keyboard focus, on its current row.
        focused = bool(opt.state & QStyle.StateFlag.State_HasFocus) and (
            opt.widget is not None and opt.widget.hasFocus()
        )
        opt.state &= ~QStyle.StateFlag.State_HasFocus
        widget = opt.widget
        style = widget.style() if widget is not None else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, widget)

        pal: QPalette = opt.palette
        text_color = pal.color(QPalette.ColorRole.Text)
        dim = QColor(text_color)
        dim.setAlphaF(0.62)
        accent = theme_palette().color("accent")

        painter.save()
        if selected:  # the active session: accent-fill row + a short accent bar on the left
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(theme_palette().color("accent_fill"))
            painter.drawRoundedRect(opt.rect.adjusted(2, 1, -2, -1), SHAPE.radius_button, SHAPE.radius_button)
            painter.setBrush(accent)
            bar = opt.rect.adjusted(3, 0, 0, 0)
            bar_w = self.ACTIVE_BAR_W
            painter.drawRoundedRect(bar.left(), bar.top() + 9, bar_w, bar.height() - 18, bar_w / 2, bar_w / 2)
        if focused:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(QPen(accent, SHAPE.border_rest))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            half = SHAPE.border_rest / 2
            ring = QRectF(opt.rect.adjusted(2, 1, -2, -1)).adjusted(half, half, -half, -half)
            painter.drawRoundedRect(ring, SHAPE.radius_button, SHAPE.radius_button)
        painter.restore()

        rect: QRect = opt.rect.adjusted(8, 5, -8, -5)
        ind = QRect(rect.left(), rect.top(), self.INDICATOR_W, rect.height())
        body = rect.adjusted(self.INDICATOR_W + 4, 0, 0, 0)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        self._paint_indicator(painter, ind, index, accent, dim)

        unread = bool(index.data(UnreadRole))
        title_font = QFont(opt.font)
        title_font.setBold(unread)
        if s.archived:
            title_font.setItalic(True)
        fm = QFontMetrics(title_font)
        line_h = fm.height()
        painter.setFont(title_font)
        painter.setPen(dim if s.archived else text_color)
        title = fm.elidedText(session_title(s), Qt.TextElideMode.ElideRight, body.width())
        painter.drawText(QRect(body.left(), body.top(), body.width(), line_h), Qt.AlignmentFlag.AlignVCenter, title)

        sub_font = QFont(opt.font)
        if sub_font.pointSizeF() > 0:
            sub_font.setPointSizeF(max(7.0, sub_font.pointSizeF() - 1))
        painter.setFont(sub_font)
        painter.setPen(dim)
        project = None if index.data(GroupedRole) else s.project_name  # the group header names it
        parts = [p for p in (project, _relative_time(s.updated_at)) if p]
        tokens = session_tokens_text(s)
        if tokens:
            parts.append(tokens)
        model = index.model()
        source = model.sourceModel() if hasattr(model, "sourceModel") else model
        state = source.status_label(s.id) if hasattr(source, "status_label") else None
        if state:
            parts.insert(0, state)
        sub = QFontMetrics(sub_font).elidedText("  ·  ".join(parts), Qt.TextElideMode.ElideRight, body.width())
        painter.drawText(
            QRect(body.left(), body.top() + line_h + 2, body.width(), body.height() - line_h - 2),
            Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft,
            sub,
        )
        painter.restore()

    def _paint_header(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        hovered = bool(opt.state & QStyle.StateFlag.State_MouseOver)
        focused = bool(opt.state & QStyle.StateFlag.State_HasFocus) and (
            opt.widget is not None and opt.widget.hasFocus()
        )
        pal = theme_palette()
        text_color = opt.palette.color(QPalette.ColorRole.Text)
        dim = QColor(text_color)
        dim.setAlphaF(0.62)
        accent = pal.color("accent")
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        row = QRectF(opt.rect.adjusted(2, 1, -2, -1))
        if hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(pal.hover_fill())
            painter.drawRoundedRect(row, SHAPE.radius_button, SHAPE.radius_button)
        if focused:
            half = SHAPE.border_rest / 2
            painter.setPen(QPen(accent, SHAPE.border_rest))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(row.adjusted(half, half, -half, -half), SHAPE.radius_button, SHAPE.radius_button)
        rect = opt.rect.adjusted(8, 0, -8, 0)
        glyph = SHAPE.glyph - 4
        chevron = chrome.glyph_icon(
            "expand" if index.data(ExpandedRole) else "chevron_right", role="muted", size=glyph
        ).pixmap(glyph, glyph)
        cy = rect.top() + (rect.height() - glyph) // 2
        painter.drawPixmap(rect.left() + (self.INDICATOR_W - glyph) // 2, cy, chevron)
        body = rect.adjusted(self.INDICATOR_W + 4, 0, 0, 0)
        # the group's aggregated activity, right-aligned (collapsing never hides a running / unread session)
        ind_w = self.INDICATOR_W if (index.data(RunningRole) or index.data(UnreadRole)) else 0
        if ind_w:
            ind = QRect(body.right() - ind_w + 1, rect.top(), ind_w, rect.height())
            painter.save()
            painter.translate(0, (rect.height() - QFontMetrics(opt.font).height()) / 2 - 2)
            self._paint_indicator(painter, ind, index, accent, dim)
            painter.restore()
            body = body.adjusted(0, 0, -ind_w - 4, 0)
        name_font = QFont(opt.font)
        name_font.setWeight(QFont.Weight.DemiBold)
        count = str(index.data(CountRole) or 0)
        count_fm = QFontMetrics(opt.font)
        count_w = count_fm.horizontalAdvance(count)
        fm = QFontMetrics(name_font)
        name = fm.elidedText(str(index.data() or ""), Qt.TextElideMode.ElideRight, max(0, body.width() - count_w - 8))
        painter.setFont(name_font)
        painter.setPen(text_color)
        painter.drawText(body, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, name)
        painter.setFont(opt.font)
        painter.setPen(dim)
        count_rect = QRect(body.left() + fm.horizontalAdvance(name) + 8, body.top(), count_w + 2, body.height())
        painter.drawText(count_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, count)
        painter.restore()

    def _paint_label(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> None:
        font = QFont(option.font)
        if font.pointSizeF() > 0:
            font.setPointSizeF(max(7.0, font.pointSizeF() - 1))
        painter.save()
        painter.setFont(font)
        painter.setPen(theme_palette().color("muted"))
        rect = option.rect.adjusted(8 + self.INDICATOR_W + 4, 0, -8, 0)
        painter.drawText(rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, str(index.data() or ""))
        painter.restore()

    def _paint_indicator(
        self, painter: QPainter, rect: QRect, index: QModelIndex | QPersistentModelIndex, accent: QColor, dim: QColor
    ) -> None:
        size = 9
        cx = rect.left() + rect.width() // 2
        cy = rect.top() + QFontMetrics(painter.font()).height() // 2 + 2
        box = QRect(cx - size // 2, cy - size // 2, size, size)
        if index.data(RunningRole):
            pen = QPen(accent, 2.0)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            start = int(-self.spin_phase * 360 * 16) % (360 * 16)
            painter.drawArc(box.adjusted(-1, -1, 1, 1), start, 270 * 16)
        elif index.data(FailedRole):
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(status_color("failed"))
            painter.drawEllipse(box)
        elif index.data(UnreadRole):
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(accent)
            painter.drawEllipse(box.adjusted(1, 1, -1, -1))


# -------------------------------------------------------------------------------------------- rail


class SessionRail(QWidget):
    """Rail header, project-grouped session list, and the archived drop-up at the bottom."""

    sessionActivated = Signal(str)  # user picked a session (or the rail auto-selected one)
    newSessionRequested = Signal()
    collapseRequested = Signal()  # the rail's own "hide" button (the shell owns visibility)
    loadedChanged = Signal()  # a listing was applied (tests / first-load hooks)
    usageRequested = Signal()  # the header's usage meter was clicked
    archivedOpenChanged = Signal(bool)

    def __init__(
        self, core: CoreFacade, hub: EventHub, parent: QWidget | None = None, *, settings: QSettings | None = None
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SessionRail")
        self._core, self._hub = core, hub
        self.settings = settings if settings is not None else QSettings()
        self._loaded = False
        self._preferred_id: str | None = None  # restored "last session" to select after first load
        self._suppress_activation = False
        self._projects: list[ProjectSummary] = []
        self._collapsed: set[str] = self._load_collapsed()
        self._archived_open = _as_bool(self.settings.value(ARCHIVED_OPEN_KEY, False))
        self._filter = ""
        self._last_header_press: tuple[str, int] = ("", -(10**9))  # (project id, event ms): double-click guard
        self._header_press: tuple[str, int] | None = None  # a header pressed, toggled on release unless dragged
        self.last_error = ""  # the last project-action failure shown to the user (tests)
        # sessionUpserted rows newer than an in-flight listing (seq, summary): a listing that started
        # BEFORE a session was created must not drop it (or the just-created, active session vanishes)
        self._upsert_seq = 0
        self._recent_upserts: dict[str, tuple[int, SessionSummary]] = {}
        self._error_box: QMessageBox | None = None

        self.model = SessionListModel(self)
        #: the MAIN list's rows (project headers, grouped sessions, unfiled sessions); kept as ``proxy``
        self.proxy = RailRowsModel(self.model, archived=False, parent=self)
        self.proxy.set_collapsed(self._collapsed)
        self.archived_rows = RailRowsModel(self.model, archived=True, parent=self)

        self.header = RailHeader(core, hub, self)
        self.header.newSessionRequested.connect(self.newSessionRequested)
        self.header.usageRequested.connect(self.usageRequested)
        self.header.collapseRequested.connect(self.collapseRequested)

        self.delegate = SessionDelegate(self)
        self.view = self._make_list("SessionList", self.proxy)
        self.view.viewport().installEventFilter(self)  # a click on a project header toggles it
        self.view.installEventFilter(self)  # Left / Right / Enter on a focused header; Alt+Up / Down reorders
        self.view.drop_handler = self.apply_drop
        self.view.dragStarted.connect(self._on_drag_started)
        self.archived_view = self._make_list("ArchivedSessionList", self.archived_rows)
        self.archived_view.installEventFilter(self)  # keyboard context menu, Escape closes the find bar
        self.archived_view.setAccessibleName("Archived sessions")
        self.archived_view.hide()

        self.archived_button = QToolButton(self)
        self.archived_button.setObjectName("ArchivedToggle")
        self.archived_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        chrome.set_variant(self.archived_button, "flat")
        self.archived_button.clicked.connect(lambda: self.set_archived_open(not self._archived_open))

        self.find_bar = SessionFindBar(self)
        self.find_bar.textChanged.connect(self.set_filter_text)
        self.find_bar.activated.connect(self._activate_first_match)
        self.find_bar.closed.connect(self._on_find_closed)
        self.find_bar.focusListRequested.connect(self._focus_list)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 6, 8)
        layout.setSpacing(8)
        layout.addWidget(self.header)
        layout.addWidget(self.view, 1)
        layout.addWidget(self.archived_view)
        layout.addWidget(self.archived_button, 0, Qt.AlignmentFlag.AlignLeft)

        self._spinner = QTimer(self)
        self._spinner.setInterval(60)
        self._spinner.timeout.connect(self._spin)

        self.proxy.modelReset.connect(self._after_rows_reset)
        self.archived_rows.modelReset.connect(self._after_rows_reset)
        hub.sessionsChanged.connect(self.refresh)
        hub.sessionUpserted.connect(self._on_upserted)
        hub.projectsChanged.connect(self.refresh)
        hub.turnStateChanged.connect(self._on_turn_state)
        hub.activeSessionChanged.connect(self._on_active_changed)
        self.model.dataChanged.connect(self._update_spinner)
        self.model.modelReset.connect(self._update_spinner)
        self._update_archived_section()

    def _make_list(self, name: str, rows: RailRowsModel) -> SessionListView:
        view = SessionListView(self)
        view.setObjectName(name)
        view.setModel(rows)
        view.setItemDelegate(self.delegate)
        view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        view.setFrameShape(QListView.Shape.NoFrame)
        # the rows sit on the rail pane's own surface: no Base-coloured box behind the list
        view.setAutoFillBackground(False)
        view.viewport().setAutoFillBackground(False)
        view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        view.setMouseTracking(True)
        view.viewport().setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        view.customContextMenuRequested.connect(lambda pos, v=view: self._context_menu(v, pos))
        view.selectionModel().currentChanged.connect(lambda cur, _prev, v=view: self._on_current_changed(v, cur))
        return view

    @property
    def collapse_button(self) -> QToolButton:
        """The header's collapse chevron (kept name: the shell and its tests click it)."""
        return self.header.collapse_button

    # ----------------------------------------------------------------------------------- theme
    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        if event.type() in (QEvent.Type.ApplicationPaletteChange, QEvent.Type.PaletteChange):
            self.view.viewport().update()  # header chevrons are drawn from the scheme's palette
            self.archived_view.viewport().update()
        super().changeEvent(event)

    def resizeEvent(self, event: Any) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_archived_section()
        if self.find_bar.isVisible():
            self.find_bar.setGeometry(self.header.geometry())

    # ------------------------------------------------------------------------------------ data
    @property
    def loaded(self) -> bool:
        return self._loaded

    def set_preferred_session(self, session_id: str | None) -> None:
        self._preferred_id = session_id or None

    def refresh(self) -> None:
        core = self._core
        snapshot = self.model.turn_seq_snapshot()
        mark = self._upsert_seq

        def job() -> tuple[list[SessionSummary], dict[str, TurnStatus], list[ProjectSummary] | None]:
            rows = core.list_sessions(include_archived=True)  # the archived count needs them all
            states: dict[str, TurnStatus] = {}
            for row in rows:  # bounded: one cheap status read per listed session (running / failed)
                if row.archived:
                    continue
                try:
                    states[row.id] = core.turn_status(row.id)
                except Exception:  # noqa: BLE001 - the indicator is best effort; the list still shows
                    continue
            projects: list[ProjectSummary] | None = None
            list_projects = getattr(core, "list_projects", None)
            if callable(list_projects):
                try:
                    projects = list(list_projects())
                except Exception:  # noqa: BLE001 - grouping is best effort; keep the last known projects
                    projects = None
            return rows, states, projects

        run_async(
            job, on_result=lambda res: self._on_listed(res[0], res[1], snapshot, res[2], upsert_mark=mark), context=self
        )

    def _on_listed(
        self,
        rows: list[SessionSummary],
        states: dict[str, TurnStatus] | None = None,
        snapshot: dict[str, int] | None = None,
        projects: list[ProjectSummary] | None = None,
        *,
        upsert_mark: int | None = None,
    ) -> None:
        if upsert_mark is not None:
            rows = self._merge_recent_upserts(rows, upsert_mark)
        self._suppress_activation = True
        try:
            if projects is not None:
                self._projects = list(projects)
                self._prune_collapsed(rows)
                self.proxy.set_projects(self._projects)
            self.model.set_sessions(list(rows))
            if states:
                self.model.prime_turn_states(states, snapshot or {})
            self._reselect(self._hub.active_session_id)
        finally:
            self._suppress_activation = False
        self._update_archived_section()
        first_load = not self._loaded
        self._loaded = True
        self.loadedChanged.emit()
        if first_load and not self._hub.active_session_id:
            pref = self.model.summary(self._preferred_id) if self._preferred_id else None
            target = pref.id if pref is not None and not pref.archived else None
            if target is None:
                ids = self.proxy.session_ids()
                target = ids[0] if ids else None
            if target:
                self.select_session(target)

    def _merge_recent_upserts(self, rows: list[SessionSummary], mark: int) -> list[SessionSummary]:
        """``rows`` from a listing started at upsert ``mark``, with every session upserted since then
        (newer than the listing: a fresh session it could not see yet, or a later rename)."""
        newer = {sid: s for sid, (seq, s) in self._recent_upserts.items() if seq > mark}
        self._recent_upserts = {sid: v for sid, v in self._recent_upserts.items() if v[0] > mark}
        if not newer:
            return rows
        out = [newer.pop(r.id, r) for r in rows]
        out.extend(newer.values())
        return out

    def _on_upserted(self, summary: SessionSummary) -> None:
        is_new = self.model.summary(summary.id) is None
        if not self.model.upsert(summary):
            return
        self._upsert_seq += 1
        self._recent_upserts[summary.id] = (self._upsert_seq, summary)
        self._update_archived_section()
        active = self._hub.active_session_id
        if active and is_new and summary.id == active:
            self._suppress_activation = True  # already active: reveal it, no second activation
            try:
                self.select_session(active)  # a new session the user just made: show it
            finally:
                self._suppress_activation = False
        elif active:
            self._reselect(active)

    def _on_turn_state(self, status: TurnStatus) -> None:
        self.model.set_turn_state(status)

    def _after_rows_reset(self) -> None:
        """A rows model was rebuilt (selection is lost): put the active session's highlight back."""
        self._reselect(self._hub.active_session_id)
        self._update_archived_section()

    # -------------------------------------------------------------------------------- projects
    def projects(self) -> list[ProjectSummary]:
        return list(self._projects)

    def _load_collapsed(self) -> set[str]:
        raw = self.settings.value(COLLAPSED_PROJECTS_KEY, "[]")
        try:
            ids = json.loads(raw) if isinstance(raw, str) else list(raw or [])
        except (TypeError, ValueError):
            return set()
        return {str(i) for i in ids if isinstance(i, (str, int))} if isinstance(ids, list) else set()

    def _save_collapsed(self) -> None:
        self.settings.setValue(COLLAPSED_PROJECTS_KEY, json.dumps(sorted(self._collapsed)))

    def _prune_collapsed(self, rows: list[SessionSummary]) -> None:
        known = {p.id for p in self._projects} | {s.project_id for s in rows if s.project_id}
        if not self._collapsed <= known:
            self._collapsed &= known
            self._save_collapsed()
            self.proxy.set_collapsed(self._collapsed)

    def is_project_collapsed(self, project_id: str) -> bool:
        return project_id in self._collapsed

    def set_project_collapsed(self, project_id: str, collapsed: bool) -> None:
        if collapsed == (project_id in self._collapsed):
            return
        if collapsed:
            self._collapsed.add(project_id)
        else:
            self._collapsed.discard(project_id)
        self._save_collapsed()
        self.proxy.set_collapsed(self._collapsed)

    def toggle_project(self, project_id: str, *, keep_focus: bool = False) -> None:
        if self.proxy.filtering:
            return  # while filtering every matching group is shown expanded (not persisted)
        self.set_project_collapsed(project_id, not self.is_project_collapsed(project_id))
        if keep_focus:
            row = self.proxy.header_row(project_id)
            if row >= 0:
                self.view.selectionModel().setCurrentIndex(
                    self.proxy.index(row, 0), self.view.selectionModel().SelectionFlag.NoUpdate
                )

    def _session_count(self, project_id: str) -> int:
        return sum(1 for s in self.model.summaries() if s.project_id == project_id)

    def _show_error(self, exc: BaseException) -> None:
        self.last_error = str(exc)
        box = QMessageBox(QMessageBox.Icon.Warning, "Projects", self.last_error, QMessageBox.StandardButton.Ok, self)
        box.setObjectName("ProjectErrorBox")
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.open()  # non-blocking
        self._error_box = box

    def create_project(self, name: str, move_session_id: str | None = None) -> None:
        def created(project: ProjectSummary) -> None:
            if all(p.id != project.id for p in self._projects):
                self._projects.append(project)
                self.proxy.set_projects(self._projects)
            if move_session_id:
                self.move_session(move_session_id, project.id)

        run_async(self._core.create_project, name, on_result=created, on_error=self._show_error, context=self)

    def prompt_new_project(self, move_session_id: str | None = None) -> QInputDialog:
        dlg = QInputDialog(self)
        dlg.setObjectName("NewProjectDialog")
        dlg.setWindowTitle("New project")
        dlg.setLabelText("Project name:")
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dlg.textValueSelected.connect(lambda text: text.strip() and self.create_project(text.strip(), move_session_id))
        dlg.open()  # non-blocking
        return dlg

    def prompt_rename_project(self, project_id: str) -> QInputDialog | None:
        name = next((p.name for p in self._projects if p.id == project_id), None)
        if name is None:
            return None
        dlg = QInputDialog(self)
        dlg.setObjectName("RenameProjectDialog")
        dlg.setWindowTitle("Rename project")
        dlg.setLabelText("Project name:")
        dlg.setTextValue(name)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dlg.textValueSelected.connect(lambda text: text.strip() and self.rename_project(project_id, text.strip()))
        dlg.open()  # non-blocking
        return dlg

    def rename_project(self, project_id: str, name: str) -> None:
        def renamed(project: ProjectSummary) -> None:
            self._projects = [project if p.id == project.id else p for p in self._projects]
            self.proxy.set_projects(self._projects)

        run_async(
            self._core.rename_project, project_id, name, on_result=renamed, on_error=self._show_error, context=self
        )

    def delete_project(self, project_id: str) -> QMessageBox | None:
        """Confirm (non-blocking), then delete: the project's sessions move out of it, none is deleted."""
        name = next((p.name for p in self._projects if p.id == project_id), None)
        if name is None:
            return None
        n = self._session_count(project_id)
        noun = "session moves" if n == 1 else "sessions move"
        box = QMessageBox(self)
        box.setObjectName("DeleteProjectDialog")
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Delete project")
        box.setText(f"Delete project \u201c{name}\u201d? Its {n} {noun} out of the project; nothing is deleted.")
        confirm = box.addButton("Delete Project", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        confirm.clicked.connect(lambda: self._confirm_delete_project(project_id))
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.open()  # non-blocking
        return box

    def _confirm_delete_project(self, project_id: str) -> None:
        def deleted(_moved: list[str]) -> None:
            self._projects = [p for p in self._projects if p.id != project_id]
            self._collapsed.discard(project_id)
            self._save_collapsed()
            self.proxy.set_collapsed(self._collapsed)
            self.refresh()

        run_async(self._core.delete_project, project_id, on_result=deleted, on_error=self._show_error, context=self)

    def move_session(
        self, session_id: str, project_id: str | None, index: int | None = None, *, order: list[str] | None = None
    ) -> None:
        """File ``session_id`` under ``project_id`` (None = no project); ``index``: its place in that
        group's order (None = where the core puts it). ``order``: the target group's whole order the
        rail shows after the move; it is written to the core too (``reorder_sessions``), so every row
        of the group is placed there exactly as here and a restart shows the same order."""

        def moved(summary: SessionSummary) -> None:
            self.model.upsert(summary)
            if order is not None:  # the core placed only part of the group: place all of it, as shown
                self._apply_local_order(project_id, order)
                run_async(
                    self._core.reorder_sessions, project_id, list(order), on_error=self._order_failed, context=self
                )
            if summary.id == self._hub.active_session_id and summary.project_id:
                self.set_project_collapsed(summary.project_id, False)  # the active session's group stays open
                self._reselect(summary.id)

        args: tuple[Any, ...] = (session_id, project_id) if index is None else (session_id, project_id, index)
        run_async(
            self._core.move_session_to_project,
            *args,
            on_result=moved,
            on_error=self._order_failed if index is not None else self._show_error,
            context=self,
        )

    # ---------------------------------------------------------------------------- manual order
    def apply_drop(self, plan: DropPlan) -> None:
        """Carry out a drag and drop on the main list (:class:`DropPlan` from ``rail_sections.plan_drop``)."""
        if plan.kind == DRAG_PROJECT:
            self.reorder_projects(plan.apply_to(self.proxy.project_order()))
        else:
            self.place_session(plan.key, plan.project_id, plan.index)

    def place_session(self, session_id: str, project_id: str | None, index: int) -> None:
        """Put ``session_id`` at ``index`` of group ``project_id`` (None = no project), moving it into
        that group when it is elsewhere. Applied locally at once; the core keeps it."""
        s = self.model.summary(session_id)
        if s is None or s.archived:
            return
        current = self.proxy.group_order(project_id)
        rest = [k for k in current if k != session_id]
        index = max(0, min(index, len(rest)))
        order = [*rest[:index], session_id, *rest[index:]]
        same_group = (s.project_id or None) == project_id
        if same_group and order == current:
            return
        moved = None if same_group else (session_id, self.proxy.project_name(project_id) if project_id else None)
        self._apply_local_order(project_id, order, moved)
        if same_group:
            run_async(self._core.reorder_sessions, project_id, order, on_error=self._order_failed, context=self)
        else:
            if project_id:
                self.set_project_collapsed(project_id, False)  # show where it went
            self.move_session(session_id, project_id, index, order=order)
        self._reselect(self._hub.active_session_id)

    def reorder_projects(self, ordered_ids: list[str]) -> None:
        """Put the projects in ``ordered_ids`` order. Applied locally at once; the core keeps it."""
        if ordered_ids == self.proxy.project_order():
            return
        rank = {pid: float(i) for i, pid in enumerate(ordered_ids)}
        self._projects = [dataclasses.replace(p, sort_key=rank[p.id]) if p.id in rank else p for p in self._projects]
        self.proxy.set_projects(self._projects)
        run_async(self._core.reorder_projects, list(ordered_ids), on_error=self._order_failed, context=self)

    def nudge_session(self, session_id: str, step: int) -> bool:
        """Alt+Up / Alt+Down: move a session one place within its group. False at the group's edge."""
        s = self.model.summary(session_id)
        if s is None or s.archived or self.proxy.filtering:
            return False
        pid = s.project_id or None
        order = self.proxy.group_order(pid)
        j = order.index(session_id) + step if session_id in order else -1
        if not 0 <= j < len(order):
            return False
        self.place_session(session_id, pid, j)
        return True

    def nudge_project(self, project_id: str, step: int) -> bool:
        """Alt+Up / Alt+Down on a project header: move it one place among the projects."""
        order = self.proxy.project_order()
        if self.proxy.filtering or project_id not in order:
            return False
        j = order.index(project_id) + step
        if not 0 <= j < len(order):
            return False
        rest = [p for p in order if p != project_id]
        self.reorder_projects([*rest[:j], project_id, *rest[j:]])
        return True

    def _apply_local_order(
        self, project_id: str | None, order: list[str], moved: tuple[str, str | None] | None = None
    ) -> None:
        """Give group ``project_id`` the order ``order`` now (``sort_key`` 0, 1, ...), ``moved`` =
        (session id, project name) also changing its group. Recorded like upserts, so a listing that
        was already in flight cannot put the old order back."""
        updates = []
        for i, sid in enumerate(order):
            s = self.model.summary(sid)
            if s is None:
                continue
            changes: dict[str, Any] = {"sort_key": float(i)}
            if moved is not None and sid == moved[0]:
                changes.update(project_id=project_id, project_name=moved[1])
            updates.append(dataclasses.replace(s, **changes))
        for s in updates:
            self._upsert_seq += 1
            self._recent_upserts[s.id] = (self._upsert_seq, s)
        self.model.replace_many(updates)

    def _order_failed(self, exc: BaseException) -> None:
        self._show_error(exc)
        self.refresh()  # put back what the core has

    def build_project_menu(self, project_id: str) -> QMenu:
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        rename = QAction("Rename Project…", menu)
        rename.triggered.connect(lambda: self.prompt_rename_project(project_id))
        menu.addAction(rename)
        contracts = QAction("Access Contracts…", menu)
        contracts.triggered.connect(lambda: self.open_project_contracts(project_id))
        menu.addAction(contracts)
        delete = QAction("Delete Project…", menu)
        delete.triggered.connect(lambda: self.delete_project(project_id))
        menu.addAction(delete)
        return menu

    def open_project_contracts(self, project_id: str) -> QDialog | None:
        """Open the project's access contracts (read or read-write paths its sessions inherit)."""
        from scigent.platforms.qt.permissions.contracts_section import open_project_contracts

        name = next((p.name for p in self._projects if p.id == project_id), None)
        return None if name is None else open_project_contracts(self._core, project_id, name, self)

    def _build_move_menu(self, session_id: str, parent: QMenu) -> QMenu:
        sub = QMenu("Move to Project", parent)
        sub.setObjectName("MoveToProjectMenu")
        return self.populate_move_menu(session_id, sub)

    def populate_move_menu(self, session_id: str, sub: QMenu) -> QMenu:
        """Fill ``sub`` (cleared first) with the "Move to Project" choices for ``session_id``: every
        project (the current one checked and disabled), New Project…, Remove from Project. The rail's
        context menu and the menu bar's Session > Move to Project share this."""
        sub.clear()
        for old in sub.findChildren(QActionGroup, "moveToProjectGroup"):
            old.deleteLater()  # the previous opening's group (clear() deletes only the actions)
        s = self.model.summary(session_id)
        current = s.project_id if s is not None else None
        group = QActionGroup(sub)
        group.setObjectName("moveToProjectGroup")
        by_id = {p.id: p for p in self._projects}
        ordered = [by_id.pop(pid) for pid in self.proxy.project_order() if pid in by_id]  # the rail's order
        for project in [*ordered, *by_id.values()]:
            act = QAction(project.name, sub)
            act.setCheckable(True)
            act.setChecked(project.id == current)
            act.setEnabled(project.id != current)
            act.setActionGroup(group)
            act.triggered.connect(lambda _=False, pid=project.id: self.move_session(session_id, pid))
            sub.addAction(act)
        if self._projects:
            sub.addSeparator()
        new = QAction("New Project…", sub)
        new.triggered.connect(lambda: self.prompt_new_project(session_id))
        sub.addAction(new)
        remove = QAction("Remove from Project", sub)
        remove.setEnabled(bool(current))
        remove.triggered.connect(lambda: self.move_session(session_id, None))
        sub.addAction(remove)
        return sub

    # ---------------------------------------------------------------------------- archived drop-up
    def archived_open(self) -> bool:
        return self._archived_open

    def set_archived_open(self, open_: bool) -> None:
        open_ = bool(open_)
        if open_ == self._archived_open:
            return
        self._archived_open = open_
        self.settings.setValue(ARCHIVED_OPEN_KEY, open_)
        self._update_archived_section()
        self.archivedOpenChanged.emit(open_)

    def archived_count(self) -> int:
        return sum(1 for s in self.model.summaries() if s.archived)

    def _archived_row_height(self) -> int:
        return QFontMetrics(self.archived_view.font()).height() * 2 + 14

    def _update_archived_section(self) -> None:
        n = self.archived_count()
        open_ = self._archived_open
        self.archived_button.setText(f"Archived ({n})")
        self.archived_button.setToolTip("Hide archived sessions" if open_ else "Show archived sessions")
        state = "expanded" if open_ else "collapsed"
        self.archived_button.setAccessibleName(f"Archived sessions ({n})")
        self.archived_button.setAccessibleDescription(state)
        chrome.set_glyph(self.archived_button, "expand" if open_ else "collapse", role="muted")
        # nothing archived: no toggle (the remembered open state reopens the list when one is archived)
        self.archived_button.setVisible(n > 0)
        rows = self.archived_rows.rowCount()
        show_list = open_ and rows > 0
        if show_list:
            cap = int(self.height() * ARCHIVED_MAX_SHARE) if self.height() > 0 else 0
            want = min(rows, ARCHIVED_MAX_ROWS) * self._archived_row_height() + 2
            self.archived_view.setFixedHeight(max(self._archived_row_height(), min(want, cap) if cap else want))
        self.archived_view.setVisible(show_list)

    # ------------------------------------------------------------------------------------ find
    def open_find(self) -> None:
        """Lay the find bar over the header and focus it (Session > Find Session…, Ctrl+K)."""
        if self.find_bar.field.text() != self._filter:
            self.find_bar.field.setText(self._filter)
        self.find_bar.open_over(self.header.geometry())

    def focus_search(self) -> None:
        self.open_find()

    def filter_text(self) -> str:
        return self._filter

    def set_filter_text(self, text: str) -> None:
        """Filter BOTH lists (title, project, id; every word must match). Matching groups show expanded
        while a filter is set, without touching the remembered collapsed state."""
        text = text or ""
        if text == self._filter:
            return
        self._filter = text
        if self.find_bar.isVisible() and self.find_bar.field.text() != text:
            self.find_bar.field.setText(text)
        self._suppress_activation = True
        try:
            self.proxy.set_filter(text)
            self.archived_rows.set_filter(text)
        finally:
            self._suppress_activation = False

    def _on_find_closed(self, had_focus: bool = False) -> None:
        self.set_filter_text("")
        # Escape in the field hands focus back to the list; a close caused by focus moving elsewhere
        # (the composer, a menu) must not steal it back.
        fw = QApplication.focusWidget()
        if had_focus or fw is None or fw is self.find_bar.field or self.find_bar.isAncestorOf(fw):
            self.view.setFocus(Qt.FocusReason.OtherFocusReason)

    def _focus_list(self) -> None:
        self.view.setFocus(Qt.FocusReason.OtherFocusReason)
        if not self.view.currentIndex().isValid():
            ids = self.proxy.session_ids()
            if ids:
                self.select_session(ids[0])

    def _activate_first_match(self) -> None:
        ids = self.visible_session_ids()
        if ids:
            self.select_session(ids[0])
            (self.archived_view if self.model.summary(ids[0]).archived else self.view).setFocus()

    # ------------------------------------------------------------------------------- selection
    def _view_for(self, session_id: str) -> tuple[QListView, RailRowsModel] | None:
        s = self.model.summary(session_id)
        if s is None:
            return None
        return (self.archived_view, self.archived_rows) if s.archived else (self.view, self.proxy)

    @staticmethod
    def _selected_session(view: QListView) -> str:
        idx = view.currentIndex()
        if idx.isValid() and idx.data(KindRole) == KIND_SESSION and view.selectionModel().isSelected(idx):
            return idx.data(IdRole) or ""
        return ""

    def current_session_id(self) -> str:
        return self._selected_session(self.view) or self._selected_session(self.archived_view)

    def visible_session_ids(self) -> list[str]:
        """Main-list sessions in display order (collapsed groups hide theirs), then the archived ones
        when the drop-up is open."""
        ids = self.proxy.session_ids()
        if self._archived_open:
            ids += self.archived_rows.session_ids()
        return ids

    def select_session(self, session_id: str) -> bool:
        """Select ``session_id``, revealing it: clears a filter that hides it, expands its project group
        (remembered), or opens the archived drop-up."""
        s = self.model.summary(session_id)
        if s is None:
            return False
        target = self._view_for(session_id)
        assert target is not None
        view, rows = target
        if rows.row_of(session_id) < 0:
            if self._filter:
                if self.find_bar.isVisible():
                    self.find_bar.close_bar()  # clears the filter too
                self.set_filter_text("")
            if s.archived:
                self.set_archived_open(True)
            elif s.project_id:
                self.set_project_collapsed(s.project_id, False)
        row = rows.row_of(session_id)
        if row < 0:
            return False
        idx = rows.index(row, 0)
        view.setCurrentIndex(idx)
        view.scrollTo(idx)
        self._clear_other(view)
        return True

    def _clear_other(self, view: QListView) -> None:
        other = self.archived_view if view is self.view else self.view
        prev = self._suppress_activation
        self._suppress_activation = True
        try:
            other.selectionModel().clear()
        finally:
            self._suppress_activation = prev

    def select_relative(self, step: int) -> str:
        """The next / previous SESSION in display order (project headers and captions are skipped)."""
        ids = self.visible_session_ids()
        if not ids:
            return ""
        cur = self.current_session_id() or self._hub.active_session_id
        if cur in ids:
            i = (ids.index(cur) + step) % len(ids)
        else:
            i = 0 if step > 0 else len(ids) - 1
        self.select_session(ids[i])
        return ids[i]

    def neighbour_of(self, session_id: str) -> str:
        """The visible session next to ``session_id`` (below, else above), for after it is archived."""
        ids = self.visible_session_ids()
        if session_id not in ids:
            return ids[0] if ids else ""
        i = ids.index(session_id)
        rest = ids[i + 1 :] + list(reversed(ids[:i]))
        return rest[0] if rest else ""

    def _reselect(self, session_id: str) -> None:
        """Put the highlight back on ``session_id`` WITHOUT scrolling (a rebuild, an upsert, a reorder
        must not move the list under the user; only :meth:`select_session` reveals)."""
        if not session_id:
            return
        target = self._view_for(session_id)
        if target is None:
            return
        view, rows = target
        row = rows.row_of(session_id)
        if row < 0:
            return
        prev = self._suppress_activation
        self._suppress_activation = True
        auto = view.hasAutoScroll()
        view.setAutoScroll(False)  # setCurrentIndex would otherwise scrollTo the row
        try:
            idx = rows.index(row, 0)
            if view.currentIndex() != idx or not view.selectionModel().isSelected(idx):
                view.setCurrentIndex(idx)
        finally:
            view.setAutoScroll(auto)
            self._suppress_activation = prev
        self._clear_other(view)

    def _on_current_changed(self, view: QListView, current: QModelIndex) -> None:
        if self._suppress_activation or not current.isValid() or current.data(KindRole) != KIND_SESSION:
            return
        sid = current.data(IdRole)
        if sid:
            self._clear_other(view)
            self.sessionActivated.emit(sid)
            if self.find_bar.isVisible() and not self.find_bar.field.hasFocus():
                # a session picked from the filtered list (click / keys in the list): the find bar
                # has done its job; it must not keep covering the header
                self.find_bar.close_bar()

    def _on_active_changed(self, session_id: str) -> None:
        self.delegate.active_id = session_id
        self.view.viewport().update()
        self.archived_view.viewport().update()
        if session_id and self.current_session_id() != session_id:
            self._suppress_activation = True
            try:
                self.select_session(session_id)  # also expands its group / opens the archived section
            finally:
                self._suppress_activation = False

    # --------------------------------------------------------------------------- header input
    def _lists(self) -> tuple[QListView, ...]:
        """The session lists built so far (events can arrive while the rail is being constructed)."""
        return tuple(v for v in (getattr(self, "view", None), getattr(self, "archived_view", None)) if v is not None)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt override
        kind = event.type()
        header_mouse = (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick, QEvent.Type.MouseButtonRelease)
        if obj is self.view.viewport() and kind in header_mouse:
            if event.button() == Qt.MouseButton.LeftButton:  # type: ignore[attr-defined]
                pos = event.position().toPoint()  # type: ignore[attr-defined]
                idx = self.view.indexAt(pos)
                on_header = idx.isValid() and idx.data(KindRole) == KIND_HEADER
                if kind == QEvent.Type.MouseButtonRelease:
                    pressed, self._header_press = self._header_press, None
                    if pressed is None:
                        return False
                    if on_header and idx.data(ProjectIdRole) == pressed[0]:
                        self._header_clicked(*pressed)
                    return True
                if on_header:
                    if kind == QEvent.Type.MouseButtonPress:
                        # toggled on RELEASE: a press that turns into a drag moves the project instead
                        self._header_press = (idx.data(ProjectIdRole), int(event.timestamp()))  # type: ignore[attr-defined]
                        self.view.arm_drag(pos)
                    return True  # the active session keeps its selection
        elif obj in self._lists() and kind == QEvent.Type.ContextMenu:
            if isinstance(event, QContextMenuEvent) and event.reason() == QContextMenuEvent.Reason.Keyboard:
                view = obj  # Menu key / Shift+F10: the menu for the CURRENT row, not the view's centre
                idx = view.currentIndex()  # type: ignore[attr-defined]
                if idx.isValid():
                    self._context_menu(view, view.visualRect(idx).center())  # type: ignore[attr-defined]
                return True
        elif (
            obj in self._lists()
            and kind == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
            and event.key() == Qt.Key.Key_Escape
            and self.find_bar.isVisible()
        ):
            self.find_bar.close_bar()  # Escape in the filtered list closes the find bar too
            return True
        if obj is self.view and kind == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
            idx = self.view.currentIndex()
            if (
                event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down)
                and event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier == Qt.KeyboardModifier.AltModifier
            ):
                self._nudge_current(idx, -1 if event.key() == Qt.Key.Key_Up else 1)
                return True  # never a plain cursor move
            if idx.isValid() and idx.data(KindRole) == KIND_HEADER:
                pid = idx.data(ProjectIdRole)
                key = event.key()
                if key == Qt.Key.Key_Left and not self.is_project_collapsed(pid):
                    self.toggle_project(pid, keep_focus=True)
                    return True
                if key == Qt.Key.Key_Right and self.is_project_collapsed(pid):
                    self.toggle_project(pid, keep_focus=True)
                    return True
                if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
                    self.toggle_project(pid, keep_focus=True)
                    return True
        return super().eventFilter(obj, event)

    def _header_clicked(self, project_id: str, pressed_at: int) -> None:
        """A click on a project header toggles it. A double-click (Qt 6: Press, Release, Press, DblClick,
        Release) acts as ONE click: a second press on the same header within the double-click interval
        does not toggle again (no collapse-and-reopen flicker)."""
        last_pid, last_at = self._last_header_press
        if project_id == last_pid and 0 <= pressed_at - last_at < QApplication.doubleClickInterval():
            return
        self._last_header_press = (project_id, pressed_at)
        self.toggle_project(project_id)

    def _on_drag_started(self) -> None:
        self._header_press = None  # the press became a drag: no toggle

    def _nudge_current(self, idx: QModelIndex, step: int) -> None:
        if not idx.isValid():
            return
        kind = idx.data(KindRole)
        if kind == KIND_SESSION:
            sid = idx.data(IdRole)
            if self.nudge_session(sid, step):
                row = self.proxy.row_of(sid)
                if row >= 0:  # the row the keyboard just moved stays in view (an explicit act)
                    self.view.scrollTo(self.proxy.index(row, 0))
        elif kind == KIND_HEADER:
            pid = idx.data(ProjectIdRole)
            if self.nudge_project(pid, step):
                row = self.proxy.header_row(pid)  # keyboard focus stays on the moved header
                if row >= 0:
                    self.view.selectionModel().setCurrentIndex(
                        self.proxy.index(row, 0), self.view.selectionModel().SelectionFlag.NoUpdate
                    )
                    self.view.scrollTo(self.proxy.index(row, 0))

    # ----------------------------------------------------------------------------- unread etc.
    def mark_unread(self, session_id: str, unread: bool = True) -> None:
        self.model.set_unread(session_id, unread)

    # ------------------------------------------------------------------------------- actions
    def rename_session(self, session_id: str, title: str) -> None:
        run_async(self._core.rename_session, session_id, title, on_result=self.model.upsert, context=self)

    def archive_session(self, session_id: str, archived: bool = True) -> None:
        if archived and session_id == self.current_session_id():
            ids = self.proxy.session_ids()  # move to a neighbour in the MAIN list
            if session_id in ids:
                i = ids.index(session_id)
                rest = ids[i + 1 :] + list(reversed(ids[:i]))
                if rest:
                    self.select_session(rest[0])
        run_async(self._core.archive_session, session_id, archived, on_result=self._on_upserted, context=self)

    def prompt_rename(self, session_id: str) -> QInputDialog | None:
        s = self.model.summary(session_id)
        if s is None:
            return None
        dlg = QInputDialog(self)
        dlg.setObjectName("RenameSessionDialog")
        dlg.setWindowTitle("Rename session")
        dlg.setLabelText("Title:")
        dlg.setTextValue(s.title or "")
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dlg.textValueSelected.connect(lambda text: text.strip() and self.rename_session(session_id, text.strip()))
        dlg.open()  # non-blocking
        return dlg

    def _context_menu(self, view: QListView, pos: Any) -> None:
        idx = view.indexAt(pos)
        if not idx.isValid():
            return
        kind = idx.data(KindRole)
        if kind == KIND_HEADER:
            menu = self.build_project_menu(idx.data(ProjectIdRole))
        elif kind == KIND_SESSION:
            menu = self.build_context_menu(idx.data(IdRole))
        else:
            return
        menu.popup(view.viewport().mapToGlobal(pos))

    def build_context_menu(self, session_id: str) -> QMenu:
        s = self.model.summary(session_id)
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        rename = QAction("Rename…", menu)
        rename.triggered.connect(lambda: self.prompt_rename(session_id))
        menu.addAction(rename)
        archived = bool(s and s.archived)
        archive = QAction("Unarchive" if archived else "Archive", menu)
        archive.triggered.connect(lambda: self.archive_session(session_id, not archived))
        menu.addAction(archive)
        export = QAction("Export Share…", menu)
        export.triggered.connect(lambda: export_share_for(self._core, session_id, self))
        menu.addAction(export)
        menu.addMenu(self._build_move_menu(session_id, menu))
        menu.addSeparator()
        mark = QAction("Mark as unread", menu)
        mark.triggered.connect(lambda: self.mark_unread(session_id, True))
        menu.addAction(mark)
        copy = QAction("Copy session ID", menu)
        copy.triggered.connect(lambda: QApplication.clipboard().setText(session_id))
        menu.addAction(copy)
        return menu

    # -------------------------------------------------------------------------------- spinner
    def _update_spinner(self, *_: Any) -> None:
        if self.model.running_ids():
            if not self._spinner.isActive():
                self._spinner.start()
        else:
            self._spinner.stop()
            self.view.viewport().update()

    def _spin(self) -> None:
        self.delegate.spin_phase = math.fmod(self.delegate.spin_phase + 0.08, 1.0)
        self.view.viewport().update()
        if self.archived_view.isVisible():
            self.archived_view.viewport().update()


__all__ = [
    "ARCHIVED_OPEN_KEY",
    "COLLAPSED_PROJECTS_KEY",
    "CountRole",
    "ExpandedRole",
    "FailedRole",
    "GroupedRole",
    "IdRole",
    "KindRole",
    "ProjectIdRole",
    "RunningRole",
    "SessionDelegate",
    "SessionListModel",
    "SessionRail",
    "SessionRole",
    "UnreadRole",
    "session_title",
]

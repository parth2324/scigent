"""Settings, "Access contracts": the user grants and revokes exclusive folder contracts (owner decision Q1).

A contract lets the active session (and, narrowed, its subagents: Q2) reach a folder and all of its
subfolders outside its active directory. Only the USER grants one: this section is the only caller of
``core.grant_access_contract`` / ``revoke_access_contract``, and only from a button press. Core calls
run off the GUI thread.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from scigent.platforms.qt import chrome
from scigent.platforms.qt.contracts import FolderContract
from scigent.platforms.qt.rendering.theme import SHAPE
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade
    from scigent.platforms.qt.events import EventHub

EXPLAINER = (
    "Folders the active session may use outside its active directory, with all their subfolders. "
    "Subagents inherit them and can only narrow them. Only you can grant or revoke a contract."
)
NO_SESSION = "Open a session to see its access contracts."


def _when(epoch: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch)) if epoch > 0 else ""


class AccessContractsSection(QWidget):
    """The contract list of the active session, plus Grant folder / Revoke."""

    def __init__(
        self,
        core: CoreFacade,
        hub: EventHub | None = None,
        parent: QWidget | None = None,
        *,
        session_id: Callable[[], str | None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("AccessContracts")
        self.core = core
        self._session_fn = session_id or (lambda: getattr(hub, "active_session_id", None))
        self.contracts: list[FolderContract] = []
        #: the folder picker (tests replace it): returns an absolute folder or "" when cancelled
        self.choose_folder: Callable[[], str] = self._pick_folder

        heading = QLabel("Access contracts", self)
        heading.setObjectName("AccessContractsHeading")
        f = heading.font()
        f.setBold(True)
        heading.setFont(f)
        self.explainer = QLabel(EXPLAINER, self)
        self.explainer.setWordWrap(True)
        self.explainer.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        self.table = QTreeWidget(self)
        self.table.setObjectName("AccessContractsTable")
        self.table.setRootIsDecorated(False)
        self.table.setHeaderLabels(["Folder", "Access", "Granted"])
        self.table.setFrameShape(QTreeWidget.Shape.NoFrame)
        self.table.setUniformRowHeights(True)
        self.table.setAccessibleName("Access contracts")
        header = self.table.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.table.itemSelectionChanged.connect(self._sync_buttons)
        self.status = QLabel(self)
        self.status.setObjectName("AccessContractsStatus")
        self.status.setWordWrap(True)
        self.status.setForegroundRole(QPalette.ColorRole.PlaceholderText)

        self.write_check = QCheckBox("Allow writing", self)
        self.write_check.setObjectName("AccessContractsWrite")
        self.write_check.setToolTip("Unchecked: read-only access to the folder")
        self.grant_button = self._button("AccessContractsGrant", "Grant folder…", "Grant the session a folder")
        self.grant_button.clicked.connect(self.grant_clicked)
        self.revoke_button = self._button("AccessContractsRevoke", "Revoke", "Revoke the selected contract")
        self.revoke_button.clicked.connect(self.revoke_clicked)
        row = QHBoxLayout()
        row.setSpacing(SHAPE.space_sm)
        row.addWidget(self.grant_button)
        row.addWidget(self.write_check)
        row.addStretch(1)
        row.addWidget(self.revoke_button)

        col = QVBoxLayout(self)
        col.setContentsMargins(0, SHAPE.space_md, 0, 0)
        col.setSpacing(SHAPE.space_xs)
        col.addWidget(heading)
        col.addWidget(self.explainer)
        col.addWidget(self.table, 1)
        col.addLayout(row)
        col.addWidget(self.status)
        if hub is not None:
            hub.activeSessionChanged.connect(lambda _sid: self.refresh())
        self._sync_buttons()

    def _button(self, name: str, text: str, tip: str) -> QToolButton:
        b = QToolButton(self)
        b.setObjectName(name)
        b.setText(text)
        b.setToolTip(tip)
        b.setAccessibleName(text.rstrip("…"))
        b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        b.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        chrome.set_variant(b, "flat")
        b.setMinimumHeight(SHAPE.button_h)
        return b

    # ------------------------------------------------------------------ state
    def session_id(self) -> str:
        try:
            return self._session_fn() or ""
        except Exception:  # noqa: BLE001 - a torn-down provider reads as "no session"
            return ""

    def selected_folder(self) -> str | None:
        items = self.table.selectedItems()
        return items[0].data(0, Qt.ItemDataRole.UserRole) if items else None

    def _sync_buttons(self) -> None:
        has_session = bool(self.session_id())
        self.grant_button.setEnabled(has_session)
        self.write_check.setEnabled(has_session)
        self.revoke_button.setEnabled(has_session and self.selected_folder() is not None)

    def refresh(self, note: str = "") -> None:
        sid = self.session_id()
        if not sid:
            self._show([], NO_SESSION)
            return
        method = getattr(self.core, "list_access_contracts", None)
        if method is None:
            self._show([], "This core does not support access contracts.")
            return
        run_async(
            method,
            sid,
            on_result=lambda rows, s=sid: self._show(list(rows or ()), note) if s == self.session_id() else None,
            on_error=lambda exc: self._show([], f"Could not read contracts: {exc}"),
            context=self,
        )

    def _show(self, rows: list[FolderContract], note: str) -> None:
        self.contracts = rows
        self.table.clear()
        for c in rows:
            item = QTreeWidgetItem([c.folder, "Read and write" if c.write else "Read only", _when(c.granted_at)])
            item.setData(0, Qt.ItemDataRole.UserRole, c.folder)
            item.setToolTip(0, c.folder)
            self.table.addTopLevelItem(item)
        if not note and not rows:
            note = "No contracts: the session can only reach its active directory."
        self.status.setText(note)
        self._sync_buttons()

    # ------------------------------------------------------------------ user actions (the ONLY callers)
    def _pick_folder(self) -> str:
        return QFileDialog.getExistingDirectory(self, "Grant access to a folder")

    def grant_clicked(self) -> None:
        sid = self.session_id()
        if not sid:
            return
        folder = self.choose_folder()
        if not folder:
            return
        write = self.write_check.isChecked()
        run_async(
            self.core.grant_access_contract,
            sid,
            folder,
            write=write,
            on_result=lambda c: self.refresh(f"Granted {c.folder}"),
            on_error=lambda exc: self.status.setText(f"Not granted: {exc}"),
            context=self,
        )

    def revoke_clicked(self) -> None:
        sid, folder = self.session_id(), self.selected_folder()
        if not sid or not folder:
            return
        run_async(
            self.core.revoke_access_contract,
            sid,
            folder,
            on_result=lambda ok: self.refresh(f"Revoked {folder}" if ok else "That contract was already gone"),
            on_error=lambda exc: self.status.setText(f"Not revoked: {exc}"),
            context=self,
        )

    def showEvent(self, event) -> None:  # noqa: ANN001, N802 - Qt override
        self.refresh()
        super().showEvent(event)

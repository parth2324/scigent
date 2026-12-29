""""Access contracts": the user grants and revokes read or read-write reach over files and folders.

One widget, two scopes: in Settings it lists the active session's own contracts; opened from a
project's context menu (:func:`open_project_contracts`) it lists that project's, which every session in
the project inherits. Only the USER grants one, from a button press. Core calls run off the GUI thread.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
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
from scigent.platforms.qt.contracts import ContractScope, FolderContract
from scigent.platforms.qt.rendering.theme import SHAPE
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade
    from scigent.platforms.qt.events import EventHub

EXPLAINERS: dict[str, str] = {
    "session": (
        "Files and folders the active session may use outside its active directory, folders with all their "
        "subfolders. Subagents inherit them and can only narrow them. Only you can grant or revoke a contract."
    ),
    "project": (
        "Files and folders every session in this project may use, folders with all their subfolders. "
        "Subagents inherit them and can only narrow them. Only you can grant or revoke a contract."
    ),
}
NO_OWNER: dict[str, str] = {
    "session": "Open a session to see its access contracts.",
    "project": "That project no longer exists.",
}


def _when(epoch: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch)) if epoch > 0 else ""


class AccessContractsSection(QWidget):
    """The contract list of one session or project, plus Grant folder / Grant file / Revoke."""

    def __init__(
        self,
        core: CoreFacade,
        hub: EventHub | None = None,
        parent: QWidget | None = None,
        *,
        scope: ContractScope = "session",
        owner: Callable[[], str | None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("AccessContracts")
        self.core = core
        self.scope: ContractScope = scope
        self._owner_fn = owner or (lambda: getattr(hub, "active_session_id", None))
        self.contracts: list[FolderContract] = []
        #: the pickers (tests replace them): an absolute path or "" when cancelled
        self.choose_folder: Callable[[], str] = self._pick_folder
        self.choose_file: Callable[[], str] = self._pick_file

        heading = QLabel("Access contracts", self)
        heading.setObjectName("AccessContractsHeading")
        f = heading.font()
        f.setBold(True)
        heading.setFont(f)
        self.explainer = QLabel(EXPLAINERS[scope], self)
        self.explainer.setWordWrap(True)
        self.explainer.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        self.table = QTreeWidget(self)
        self.table.setObjectName("AccessContractsTable")
        self.table.setRootIsDecorated(False)
        self.table.setHeaderLabels(["Path", "Access", "Granted"])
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
        self.write_check.setToolTip("Unchecked: read-only access")
        self.grant_button = self._button("AccessContractsGrant", "Grant folder…", "Grant access to a folder")
        self.grant_button.clicked.connect(lambda: self.grant(self.choose_folder()))
        self.grant_file_button = self._button("AccessContractsGrantFile", "Grant file…", "Grant access to a file")
        self.grant_file_button.clicked.connect(lambda: self.grant(self.choose_file()))
        self.revoke_button = self._button("AccessContractsRevoke", "Revoke", "Revoke the selected contract")
        self.revoke_button.clicked.connect(self.revoke_clicked)
        row = QHBoxLayout()
        row.setSpacing(SHAPE.space_sm)
        row.addWidget(self.grant_button)
        row.addWidget(self.grant_file_button)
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
        if hub is not None and owner is None:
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
    def owner(self) -> str:
        try:
            return self._owner_fn() or ""
        except Exception:  # noqa: BLE001 - a torn-down provider reads as "no owner"
            return ""

    def selected_path(self) -> str | None:
        items = self.table.selectedItems()
        return items[0].data(0, Qt.ItemDataRole.UserRole) if items else None

    def _sync_buttons(self) -> None:
        has_owner = bool(self.owner())
        for w in (self.grant_button, self.grant_file_button, self.write_check):
            w.setEnabled(has_owner)
        self.revoke_button.setEnabled(has_owner and self.selected_path() is not None)

    def refresh(self, note: str = "") -> None:
        owner = self.owner()
        if not owner:
            self._show([], NO_OWNER[self.scope])
            return
        method = getattr(self.core, "list_access_contracts", None)
        if method is None:
            self._show([], "This core does not support access contracts.")
            return
        run_async(
            method,
            owner,
            scope=self.scope,
            on_result=lambda rows, o=owner: self._show(list(rows or ()), note) if o == self.owner() else None,
            on_error=lambda exc: self._show([], f"Could not read contracts: {exc}"),
            context=self,
        )

    def _show(self, rows: list[FolderContract], note: str) -> None:
        self.contracts = rows
        self.table.clear()
        for c in rows:
            item = QTreeWidgetItem([c.path, "Read and write" if c.write else "Read only", _when(c.granted_at)])
            item.setData(0, Qt.ItemDataRole.UserRole, c.path)
            item.setToolTip(0, c.path)
            self.table.addTopLevelItem(item)
        if not note and not rows:
            note = "No contracts yet."
        self.status.setText(note)
        self._sync_buttons()

    # ------------------------------------------------------------------ user actions (the ONLY callers)
    def _pick_folder(self) -> str:
        return QFileDialog.getExistingDirectory(self, "Grant access to a folder")

    def _pick_file(self) -> str:
        return QFileDialog.getOpenFileName(self, "Grant access to a file")[0]

    def grant(self, path: str) -> None:
        owner = self.owner()
        if not owner or not path:
            return
        run_async(
            self.core.grant_access_contract,
            owner,
            path,
            write=self.write_check.isChecked(),
            scope=self.scope,
            on_result=lambda c: self.refresh(f"Granted {c.path}"),
            on_error=lambda exc: self.status.setText(f"Not granted: {exc}"),
            context=self,
        )

    def revoke_clicked(self) -> None:
        owner, path = self.owner(), self.selected_path()
        if not owner or not path:
            return
        run_async(
            self.core.revoke_access_contract,
            owner,
            path,
            scope=self.scope,
            on_result=lambda ok: self.refresh(f"Revoked {path}" if ok else "That contract was already gone"),
            on_error=lambda exc: self.status.setText(f"Not revoked: {exc}"),
            context=self,
        )

    def showEvent(self, event) -> None:  # noqa: ANN001, N802 - Qt override
        self.refresh()
        super().showEvent(event)


def open_project_contracts(core: CoreFacade, project_id: str, name: str, parent: QWidget | None = None) -> QDialog:
    """Open (non-blocking) the access contracts of one project in a dialog."""
    dlg = QDialog(parent)
    dlg.setObjectName("ProjectContractsDialog")
    dlg.setWindowTitle(f"Access contracts \u2014 {name}")
    dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dlg.section = AccessContractsSection(core, parent=dlg, scope="project", owner=lambda: project_id)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, dlg)
    buttons.rejected.connect(dlg.reject)
    col = QVBoxLayout(dlg)
    col.addWidget(dlg.section, 1)
    col.addWidget(buttons)
    dlg.resize(560, 360)
    dlg.open()
    return dlg

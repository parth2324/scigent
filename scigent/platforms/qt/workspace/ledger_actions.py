"""Session-ledger node actions: Fork from here / Ask about this / Jump to turn (+ the RIGHT-click menu).

One home for what a ledger node can DO, shared by the graph's right-click menu
(:func:`build_ledger_node_menu`, shown by ``workspace.ledger.LedgerPanel``) and the node window's
buttons (``workspace.ledger_node_window``):

* **Fork from here** — ``core.fork_from_ledger_node`` (RealCore: ``ScigentGateway.branch_at_ledger_node``,
  a user-initiated ``branch`` fork cut at the node's source anchor; the ``SCIGENT_FORK_PRIMITIVE``
  switch does not gate a fork the user asked for). On success the new session becomes active
  (``hub.set_active_session``), so the shell opens it. Disabled, with the reason as tooltip, when the
  ledger is not forkable (a delegated worker) or the node has no anchor.
* **Ask about this** — ``hub.request_ledger_ask``: the chat composer of the node's session gets
  ``@ledger:<node_id>``; the sent message then carries the node and its subtree as context.
* **Jump to turn** — ``hub.request_jump_to_turn``: the chat shows the node's session scrolled to the
  anchor message.

Errors from the fork are shown where the action was taken: a widget with ``show_action_error(title,
message)`` (the node window) gets them; otherwise a non-modal message box.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QGuiApplication
from PySide6.QtWidgets import QMenu, QMessageBox, QWidget

from scigent.platforms.qt.contracts import ledger_ref_token
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade, Ledger, LedgerNode
    from scigent.platforms.qt.events import EventHub

logger = logging.getLogger(__name__)

FORK_TEXT = "Fork from here"
ASK_TEXT = "Ask about this"
JUMP_TEXT = "Jump to turn"
COPY_REF_TEXT = "Copy reference"

FORK_TIP = (
    "Start a new session branched at this node's turn (the original session is untouched). "
    "Delegated work started before this point stays in the original session; the fork does not "
    "receive its results."
)
ASK_TIP = "Reference this node (and what is under it) in your next message."
JUMP_TIP = "Show the conversation at the turn this node came from."
UNANCHORED_REASON = "This node is not tied to a turn, so there is nothing to fork at."
NO_MESSAGE_REASON = "This node is not tied to a message in the conversation."


# ------------------------------------------------------------------------------------------ verdicts
def fork_block_reason(ledger: Ledger, node: LedgerNode) -> str | None:
    """Why "Fork from here" is unavailable for ``node`` (None = available)."""
    if not ledger.forkable:
        return ledger.fork_block_reason or "This session cannot be forked."
    if not node.anchored:
        return UNANCHORED_REASON
    return None


def jump_block_reason(node: LedgerNode) -> str | None:
    """Why "Jump to turn" is unavailable for ``node`` (None = available)."""
    return None if node.message_id is not None else NO_MESSAGE_REASON


# ------------------------------------------------------------------------------------------ actions
def _report_error(where: QWidget | None, title: str, message: str) -> None:
    w: Any = where
    while w is not None:
        handler = getattr(w, "show_action_error", None)
        if callable(handler):
            handler(title, message)
            return
        w = w.parentWidget() if isinstance(w, QWidget) else None
    box = QMessageBox(QMessageBox.Icon.Warning, title, message, QMessageBox.StandardButton.Ok, where)
    box.setObjectName("ledgerActionError")
    box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
    box.open()


def fork_from_node(
    core: CoreFacade,
    hub: EventHub,
    ledger: Ledger,
    node: LedgerNode,
    *,
    context: QWidget | None = None,
    on_forked: Callable[[str], None] | None = None,
    on_error: Callable[[BaseException], None] | None = None,
) -> bool:
    """Start "Fork from here" (async). Returns False when the fork is unavailable for this node."""
    reason = fork_block_reason(ledger, node)
    if reason is not None:
        _report_error(context, "Can't fork here", reason)
        return False
    session_id = ledger.session_id

    def done(new_sid: str) -> None:
        if on_forked is not None:
            on_forked(new_sid)
        if new_sid:
            hub.set_active_session(new_sid)

    def failed(exc: BaseException) -> None:
        logger.info("fork from ledger node %s/%s failed: %s", session_id, node.node_id, exc)
        _report_error(context, "Could not fork", str(exc) or type(exc).__name__)
        if on_error is not None:
            on_error(exc)

    run_async(
        core.fork_from_ledger_node,
        session_id,
        node.node_id,
        on_result=done,
        on_error=failed,
        context=context,
    )
    return True


def ask_about_node(hub: EventHub, ledger: Ledger, node: LedgerNode) -> None:
    """Ask about this: the composer of the ledger's session gets ``@ledger:<node_id>``."""
    hub.request_ledger_ask(ledger.session_id, node.node_id)


def jump_to_node(hub: EventHub, ledger: Ledger, node: LedgerNode) -> None:
    """Jump to turn: the chat shows the ledger's session at the node's anchor message."""
    hub.request_jump_to_turn(ledger.session_id, node.turn_id, node.message_id)


def copy_node_reference(node: LedgerNode) -> str:
    token = ledger_ref_token(node.node_id)
    QGuiApplication.clipboard().setText(token)
    return token


# ------------------------------------------------------------------------------------------ menu
def build_ledger_node_menu(core: CoreFacade, hub: EventHub, ledger: Ledger, node: LedgerNode, parent: QWidget) -> QMenu:
    """The RIGHT-click menu for ``node``: Fork from here / Ask about this / Jump to turn (+ Copy reference).

    The caller shows it (``menu.exec(globalPos)``); it deletes itself when closed.
    """
    menu = QMenu(parent)
    menu.setObjectName("ledgerNodeMenu")
    menu.setToolTipsVisible(True)
    menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

    fork = QAction(FORK_TEXT, menu)
    fork.setObjectName("ledgerForkAction")
    reason = fork_block_reason(ledger, node)
    fork.setEnabled(reason is None)
    fork.setToolTip(reason or FORK_TIP)
    fork.triggered.connect(lambda: fork_from_node(core, hub, ledger, node, context=parent))

    ask = QAction(ASK_TEXT, menu)
    ask.setObjectName("ledgerAskAction")
    ask.setToolTip(ASK_TIP)
    ask.triggered.connect(lambda: ask_about_node(hub, ledger, node))

    jump = QAction(JUMP_TEXT, menu)
    jump.setObjectName("ledgerJumpAction")
    jreason = jump_block_reason(node)
    jump.setEnabled(jreason is None)
    jump.setToolTip(jreason or JUMP_TIP)
    jump.triggered.connect(lambda: jump_to_node(hub, ledger, node))

    copy = QAction(COPY_REF_TEXT, menu)
    copy.setObjectName("ledgerCopyRefAction")
    copy.setToolTip(f"Copy {ledger_ref_token(node.node_id)} to paste into a message.")
    copy.triggered.connect(lambda: copy_node_reference(node))

    menu.addAction(fork)
    menu.addAction(ask)
    menu.addAction(jump)
    menu.addSeparator()
    menu.addAction(copy)
    return menu


__all__ = [
    "ASK_TEXT",
    "FORK_TEXT",
    "JUMP_TEXT",
    "ask_about_node",
    "build_ledger_node_menu",
    "copy_node_reference",
    "fork_block_reason",
    "fork_from_node",
    "jump_block_reason",
    "jump_to_node",
]

"""Permission cards above the composer: approve / deny / always, a 60-minute countdown, who is asking.

One :class:`PermissionCard` per request in the active session's subtree that the USER must answer
(``PermissionPrompt.asks_user``; a request an ancestor agent decides is a Subagents-tree badge only).
The card says which agent raised it (``chain`` root .. node) and why it came to the user: no agent
above it holds the permission (owner decision: the host decides for its children if it holds it,
else the user, at any depth). Parked requests show without buttons (the resumed turn asks again).

Answers go through ``core.answer_permission`` off the GUI thread; the card leaves on the
``permissionResolved`` echo (or at once when the core says the request is no longer pending). At the
deadline the card shows "Timed out" and leaves: the broker denies it then.

Colours come from the theme only (``theme.status_color("idle")`` = the needs-you role).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QPainter, QPaintEvent, QPalette
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QMenu, QToolButton, QVBoxLayout, QWidget

from scigent.platforms.qt import chrome
from scigent.platforms.qt.contracts import PermissionPrompt
from scigent.platforms.qt.permissions.store import PermissionTracker
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.rendering.theme import SHAPE
from scigent.platforms.qt.workers import run_async

if TYPE_CHECKING:  # pragma: no cover
    from scigent.platforms.qt.contracts import CoreFacade
    from scigent.platforms.qt.events import EventHub

LabelFn = Callable[[str], str]

#: at most this many cards show at once; the rest wait behind a "+N more" line (oldest first)
MAX_VISIBLE_CARDS = 3
INPUT_PREVIEW_CHARS = 240
TICK_MS = 1000

SCOPE_LABELS: Mapping[str, str] = {
    "node": "Always allow for this agent",
    "subtree": "Always allow for this agent and its subagents",
}


def short_id(session_id: str) -> str:
    return session_id if len(session_id) <= 12 else f"{session_id[:10]}…"


def format_remaining(seconds: float) -> str:
    """``59:07`` / ``1:00:00`` / ``0:00``."""
    s = max(0, int(seconds + 0.999))  # a running clock shows the ceiling: 0:00 only at the deadline
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def input_preview(tool_input: Mapping[str, object], limit: int = INPUT_PREVIEW_CHARS) -> str:
    """A one-glance view of the tool input: ``command`` / ``path`` first when present, else compact JSON."""
    if not tool_input:
        return ""
    for key in ("command", "cmd", "path", "file_path", "folder", "url"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            text = value.strip()
            break
    else:
        try:
            text = json.dumps(dict(tool_input), ensure_ascii=False, default=str, separators=(", ", ": "))
        except (TypeError, ValueError):
            text = str(dict(tool_input))
    text = " ".join(text.split())
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def chain_text(prompt: PermissionPrompt, label_of: LabelFn) -> str:
    """``Host › Analyst › Scout`` (root .. requesting node)."""
    chain = prompt.chain or (prompt.session_id,)
    return " › ".join(label_of(sid) for sid in chain)


def asker_text(prompt: PermissionPrompt, label_of: LabelFn) -> str:
    """Who raised it, and which ancestor (if any) it is under."""
    chain = prompt.chain or (prompt.session_id,)
    who = label_of(prompt.session_id)
    if len(chain) <= 1 or prompt.session_id == chain[0]:
        return f"{who} (the host agent) is asking"
    parent = label_of(chain[-2]) if chain[-1] == prompt.session_id else label_of(chain[0])
    depth = len(chain) - 1
    level = "subagent" if depth == 1 else f"level-{depth} subagent"
    return f"{who} ({level} of {parent}) is asking"


def route_text(prompt: PermissionPrompt, label_of: LabelFn) -> str:
    if prompt.status == "parked":
        return "Parked with its session; it will ask again when the session resumes."
    if not prompt.asks_user:
        return f"{label_of(prompt.routed_to)} is deciding."
    if prompt.user_only:
        return "Only you can grant this."
    if len(prompt.chain) > 1:
        return "No agent above it holds this permission, so you decide."
    return "You decide."


class PermissionCard(QFrame):
    """One request. ``answered(request_id, allow, scope)``."""

    answered = Signal(str, bool, str)

    def __init__(
        self, prompt: PermissionPrompt, label_of: LabelFn, clock: Callable[[], float], parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setObjectName("PermissionCard")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAutoFillBackground(False)  # painted (paintEvent)
        self.prompt = prompt
        self._clock = clock
        self.busy = False
        self.timed_out = False

        self.title = QLabel(self)
        self.title.setObjectName("PermissionTitle")
        f = self.title.font()
        f.setBold(True)
        self.title.setFont(f)
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.countdown = QLabel(self)
        self.countdown.setObjectName("PermissionCountdown")
        self.countdown.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        self.asker = QLabel(self)
        self.asker.setObjectName("PermissionAsker")
        self.asker.setTextFormat(Qt.TextFormat.PlainText)
        self.asker.setWordWrap(True)
        self.path = QLabel(self)
        self.path.setObjectName("PermissionPath")
        self.path.setTextFormat(Qt.TextFormat.PlainText)
        self.path.setWordWrap(True)
        self.path.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        self.detail = QLabel(self)
        self.detail.setObjectName("PermissionInput")
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setWordWrap(True)
        self.detail.setFont(theme.mono_font())
        self.detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        self.approve_button = self._button("PermissionApprove", "Approve", "primary", "Allow this call once")
        self.approve_button.clicked.connect(lambda: self._answer(True, "once"))
        self.always_button = self._button("PermissionAlways", "Always", "flat", SCOPE_LABELS["node"])
        self.always_menu = QMenu(self.always_button)
        self.always_menu.setObjectName("PermissionAlwaysMenu")
        self.always_button.setMenu(self.always_menu)
        self.always_button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.always_button.clicked.connect(lambda: self._answer(True, "node"))
        self.deny_button = self._button("PermissionDeny", "Deny", "danger", "Refuse this call")
        self.deny_button.clicked.connect(lambda: self._answer(False, "once"))

        head = QHBoxLayout()
        head.setSpacing(SHAPE.space_sm)
        head.addWidget(self.title, 1)
        head.addWidget(self.countdown, 0, Qt.AlignmentFlag.AlignRight)
        buttons = QHBoxLayout()
        buttons.setSpacing(SHAPE.space_sm)
        buttons.addStretch(1)
        for b in (self.deny_button, self.always_button, self.approve_button):
            buttons.addWidget(b)
        col = QVBoxLayout(self)
        pad = SHAPE.space_md
        col.setContentsMargins(pad, SHAPE.space_sm, pad, SHAPE.space_sm)
        col.setSpacing(SHAPE.space_xs)
        col.addLayout(head)
        col.addWidget(self.asker)
        col.addWidget(self.path)
        col.addWidget(self.detail)
        col.addLayout(buttons)
        self.set_prompt(prompt, label_of)

    def _button(self, name: str, text: str, variant: str, tip: str) -> QToolButton:
        b = QToolButton(self)
        b.setObjectName(name)
        b.setText(text)
        b.setToolTip(tip)
        b.setAccessibleName(text)
        b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        b.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        chrome.set_variant(b, variant)
        b.setMinimumHeight(SHAPE.button_h)
        return b

    def set_prompt(self, prompt: PermissionPrompt, label_of: LabelFn) -> None:
        self.prompt = prompt
        self.title.setText(f"Permission needed: {prompt.tool_name or 'a tool'}")
        self.asker.setText(f"{asker_text(prompt, label_of)}. {route_text(prompt, label_of)}")
        chain = chain_text(prompt, label_of)
        self.path.setText(f"Path: {chain}")
        self.path.setVisible(len(prompt.chain) > 1)
        preview = input_preview(prompt.tool_input)
        self.detail.setText(preview)
        self.detail.setVisible(bool(preview))
        self.always_menu.clear()
        scopes = [s for s in ("node", "subtree") if s in prompt.scopes]
        for scope in scopes:
            action = self.always_menu.addAction(SCOPE_LABELS[scope])
            action.setObjectName(f"PermissionScope_{scope}")
            action.triggered.connect(lambda _c=False, s=scope: self._answer(True, s))
        answerable = prompt.answerable
        self.approve_button.setVisible(answerable)
        self.deny_button.setVisible(answerable)
        self.always_button.setVisible(answerable and bool(scopes))
        self.setAccessibleName(f"Permission needed: {prompt.tool_name}. {asker_text(prompt, label_of)}")
        self.tick()

    def remaining(self) -> float:
        return (self.prompt.deadline_at - self._clock()) if self.prompt.deadline_at else 0.0

    def tick(self) -> None:
        if not self.prompt.deadline_at:
            self.countdown.setText("")
            return
        left = self.remaining()
        if left <= 0:
            self.timed_out = True
            self.countdown.setText("Timed out, denied")
            for b in (self.approve_button, self.always_button, self.deny_button):
                b.setEnabled(False)
            return
        self.countdown.setText(f"{format_remaining(left)} left")
        self.countdown.setToolTip("Unanswered requests are denied after 60 minutes")

    def set_busy(self, busy: bool) -> None:
        self.busy = busy
        for b in (self.approve_button, self.always_button, self.deny_button):
            b.setEnabled(not busy and not self.timed_out)

    def _answer(self, allow: bool, scope: str) -> None:
        if self.busy or self.timed_out or not self.prompt.answerable:
            return
        self.answered.emit(self.prompt.request_id, allow, scope)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt override
        p = QPainter(self)
        try:
            chrome.paint_rounded_card(
                p,
                QRectF(self.rect()),
                fill=self.palette().color(QPalette.ColorRole.Window),
                border=theme.status_color("idle"),  # the needs-you role
                width=SHAPE.border_active,
                radius=SHAPE.radius_popup,
            )
        finally:
            p.end()


class PermissionCardStack(QWidget):
    """The cards of the active session's subtree, oldest first; hidden while there are none.

    ``message(title, body)`` reports an answer that could not be delivered (the shell shows a toast)."""

    message = Signal(str, str)

    def __init__(
        self,
        core: CoreFacade,
        hub: EventHub | None,
        tracker: PermissionTracker,
        parent: QWidget | None = None,
        *,
        label_of: LabelFn | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("PermissionCardStack")
        self.core = core
        self.tracker = tracker
        self.label_of: LabelFn = label_of or short_id
        self.session_id = ""
        self.cards: dict[str, PermissionCard] = {}
        self.more = QLabel(self)
        self.more.setObjectName("PermissionMore")
        self.more.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(SHAPE.space_xs)
        self._layout.addWidget(self.more)
        self._timer = QTimer(self)
        self._timer.setInterval(TICK_MS)
        self._timer.timeout.connect(self.tick)
        tracker.changed.connect(self.sync)
        if hub is not None:
            hub.activeSessionChanged.connect(self.set_session)
            self.session_id = getattr(hub, "active_session_id", "") or ""
        self.sync()

    def set_session(self, session_id: str | None) -> None:
        self.session_id = session_id or ""
        self.sync()

    def visible_prompts(self) -> list[PermissionPrompt]:
        return [p for p in self.tracker.for_session(self.session_id) if p.asks_user]

    def sync(self) -> None:
        prompts = self.visible_prompts()
        shown = prompts[:MAX_VISIBLE_CARDS]
        keep = {p.request_id for p in shown}
        for rid in [r for r in self.cards if r not in keep]:
            card = self.cards.pop(rid)
            card.hide()
            card.deleteLater()
        for i, prompt in enumerate(shown):
            card = self.cards.get(prompt.request_id)
            if card is None:
                card = PermissionCard(prompt, self.label_of, self.tracker.clock, self)
                card.answered.connect(self.answer)
                self.cards[prompt.request_id] = card
            elif card.prompt != prompt:
                card.set_prompt(prompt, self.label_of)
            self._layout.insertWidget(i, card)
        hidden = len(prompts) - len(shown)
        self.more.setText(f"+{hidden} more permission request{'s' if hidden != 1 else ''} waiting")
        self.more.setVisible(hidden > 0)
        self.setVisible(bool(prompts))
        if prompts and not self._timer.isActive():
            self._timer.start()
        elif not prompts:
            self._timer.stop()

    def tick(self) -> None:
        for card in list(self.cards.values()):
            card.tick()
        if self.tracker.expire() == 0 and any(c.timed_out for c in self.cards.values()):
            self.sync()

    def answer(self, request_id: str, allow: bool, scope: str) -> None:
        card = self.cards.get(request_id)
        if card is not None:
            card.set_busy(True)

        def done(ok: object) -> None:
            if ok:
                self.tracker.drop(request_id)  # the resolved echo may follow; dropping twice is a no-op
                return
            self.tracker.drop(request_id)
            self.message.emit("Permission request closed", "That request is no longer waiting for an answer.")

        def failed(exc: BaseException) -> None:
            live = self.cards.get(request_id)
            if live is not None:
                live.set_busy(False)
            self.message.emit("Could not answer the permission request", str(exc))

        run_async(
            self.core.answer_permission, request_id, allow=allow, scope=scope, on_result=done, on_error=failed,
            context=self,
        )  # fmt: skip

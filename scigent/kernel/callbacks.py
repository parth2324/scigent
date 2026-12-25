"""Streaming + progress callbacks for the kernel.

The L1 spec (``level1_taraagent.md`` IN_CBS, in the external agent-arch design repo; not vendored here)
lists eight callbacks: stream_delta, tool_progress, clarify, step, status, thinking,
review_status, plus the gateway-level finalize hook. MVP ships the two that
unlock the UX win — text streaming and tool progress — and stubs the rest so
the kernel signature is stable when the others fill in.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict

# Type aliases for clarity at call sites.
StreamDeltaCallback = Callable[[str], None]
"""Called with each incremental text chunk during a streaming LLM call."""

ToolProgressCallback = Callable[[str, str], None]
"""Called with (tool_name, status) for tool-dispatch lifecycle events.

Status values: "starting" / "running" / "done" / "error".
"""


@dataclass(frozen=True, slots=True)
class InputConsumed:
    """The ``session.input.consumed`` signal (SOFT-1776): a user input became a durable message row.

    Fired once per user-message append (the initial ask, each drained QUEUE item, a folded STEER) so a
    frontend can promote its optimistic bubble to the server-assigned id. A payload (not two positional
    ``int``s) avoids an item_id/turn_id transpose and is the shape a future ``session.input.consumed`` bus
    event would publish. The kernel stays web-agnostic — the web boundary (``session_host/frames.py``)
    owns the wire form: it prefixes ``item_id`` as ``msg_<id>`` and mints response ids as
    ``resp_row_<id>`` / ``resp_<uuid>`` (row-id / uuid based, not from ``turn_id``).
    """

    item_id: int
    """The durable ``messages.id`` row id assigned to the consumed user message (web forms ``msg_<id>``)."""

    turn_id: int
    """The consumed user row's ``turn_id``. Carried for a future turn-scoped consumer; no web wire id is
    formed from it today (response ids are row-id / uuid based)."""


def _noop_stream(_text: str) -> None:
    pass


def _noop_progress(_tool: str, _status: str) -> None:
    pass


class Callbacks(BaseModel):
    """Bundle of optional callbacks the gateway hands the kernel.

    Each defaults to a no-op so the kernel can call them unconditionally. The
    gateway populates real implementations on the CLI/Web path; headless paths
    (campaigns, bg_review) typically leave them as no-ops.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    on_stream_delta: StreamDeltaCallback = _noop_stream
    on_tool_progress: ToolProgressCallback = _noop_progress
    on_thinking: Callable[[str], None] | None = None
    on_thinking_restart: Callable[[], None] | None = None
    on_step: Callable[[str], None] | None = None
    on_status: Callable[[str, dict[str, Any]], None] | None = None
    on_input_consumed: Callable[[InputConsumed], None] | None = None
    on_iteration_durable: Callable[[int], None] | None = None

    @classmethod
    def noop(cls) -> Callbacks:
        return cls()

    def stream_delta(self, text: str) -> None:
        try:
            self.on_stream_delta(text)
        except Exception:  # noqa: BLE001 — callbacks must never break the kernel
            pass

    def tool_progress(self, tool_name: str, status: str) -> None:
        try:
            self.on_tool_progress(tool_name, status)
        except Exception:  # noqa: BLE001
            pass

    def thinking(self, chunk: str) -> None:
        """Dispatch on_thinking if set; swallow exceptions like the other helpers (SOFT-3017).

        The EXTENDED-THINKING rail: one chunk of the model's reasoning as it streams. Declared here
        since the MVP but wired to nothing until SOFT-3017, which is why the long pre-answer pause
        rendered as dead air on the web. Kept separate from ``stream_delta`` because thinking is not
        the assistant's reply: the web publishes it on the ``response.reasoning.*`` rail, which renders
        it in its own panel rather than spliced into the answer text.

        The WEB is the only consumer today.
        """
        if self.on_thinking is None:
            return
        try:
            self.on_thinking(chunk)
        except Exception:  # noqa: BLE001 — callbacks must never break the kernel
            pass

    def status(self, label: str, data: dict[str, Any] | None = None) -> None:
        """Dispatch on_status if set; swallow exceptions like the other helpers.

        The phase-announcement channel (CLI renders it under its spinner; the web publishes it as
        ``session.phase``). Compression calls ``callbacks.on_status(...)`` directly and guards that
        call itself; model-capacity recovery uses this safe helper, giving every subscriber the same
        never-break-the-kernel guarantee as the other rails.
        """
        if self.on_status is None:
            return
        try:
            self.on_status(label, data or {})
        except Exception:  # noqa: BLE001 — callbacks must never break the kernel
            pass

    def thinking_restart(self) -> None:
        """Signal that whatever thinking was already surfaced is DEAD and a re-stream is coming.

        Fired by ``ModelRouter`` before it retries a transient send fault (SOFT-3017): the new attempt
        re-streams from the top, so a consumer that keeps appending would concatenate the abandoned
        partial thought with the fresh one ("I should check the I should check the schema first."). The
        web rail closes its reasoning section, so the retry renders as a separate thought instead of a
        corrupted one. No-op when unset (every headless caller); swallows like the other helpers.
        """
        if self.on_thinking_restart is None:
            return
        try:
            self.on_thinking_restart()
        except Exception:  # noqa: BLE001 — callbacks must never break the kernel
            pass

    def input_consumed(self, event: InputConsumed) -> None:
        """Dispatch on_input_consumed if set; swallow exceptions like the other helpers (SOFT-1776)."""
        if self.on_input_consumed is None:
            return
        try:
            self.on_input_consumed(event)
        except Exception:  # noqa: BLE001 — callbacks must never break the kernel
            pass

    def iteration_durable(self, turn_id: int) -> None:
        """Signal that a completed iteration's non-empty message batch committed."""
        if self.on_iteration_durable is None:
            return
        try:
            self.on_iteration_durable(turn_id)
        except Exception:  # noqa: BLE001 — durable state must not depend on a UI callback
            pass

"""Request and response models of the session host (snake_case, JSON-shaped).

The subset of the former HTTP session API's models the desktop still speaks: session list rows,
conversation items, runtime controls, the session PATCH body and its ack, and the event body
``SessionHost.post_event`` dispatches on. ``model_dump()`` of each is the dict shape the desktop
core reads.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, field_validator, model_validator

from scigent.model.runtime_controls import HostEffort, SpecialistEffort, UiEffort, validate_runtime_controls_update


def _provider_model(value: str) -> str:
    """A requested model id must be one the active provider serves. ``model.runtime_controls`` owns
    that vocabulary (X1: provider-relative, never a vendor list here); its ``RuntimeControlError`` is a
    ``ValueError``, so pydantic reports it as a validation error."""
    validate_runtime_controls_update({"host_model": value})
    return value


#: A model id the client asks for (PATCH / create); validated against the active provider.
RequestedRuntimeModel = Annotated[str, AfterValidator(_provider_model)]


class SessionListItem(BaseModel):
    """One session-list row (``SessionHost.list_sessions``)."""

    id: str
    archived: bool = False
    title: str | None = None
    # The owning project's LABEL (``projects.display_name``), NOT its identity.
    project_name: str | None = None
    # The RAW persona id (never a human label); ``display_name`` is the human-facing one, mapped
    # through ``scigent.delegation.child_sessions.display_persona``.
    agent_id: str | None = "scigent_host"
    agent_name: str | None = "scigent_host"
    display_name: str | None = "Scigent"
    # Integer epoch SECONDS, parsed from the row's ``started_at`` by
    # ``scigent.state.transcript.started_at_to_epoch``. ``updated_at`` mirrors ``created_at`` until a
    # real last-active column exists (a gateway/schema follow-up).
    created_at: int = 0
    updated_at: int = 0
    # None: SCIGENT has no per-session ACL (SOFT-2822). Always present on the row as an explicit null.
    permission_level: int | None = None
    # SOFT-2841: sampled from the in-memory turn lock / ingress / delegate registry at list-build
    # time. Only "idle"/"running": a resting row can't tell "never ran" from "last turn errored"; the
    # live ``session.status`` frame carries "failed" for the open view.
    status: Literal["idle", "running"] = "idle"
    # Code-dev plan I6: the session's directory (absolute logical path) for a code session, else None.
    active_dir: str | None = None


class ConversationItemModel(BaseModel):
    id: str
    type: str  # "message" | "function_call" | "function_call_output" | "reasoning" (SOFT-3071)
    status: str = "completed"
    response_id: str
    data: dict[str, Any]

    def to_api_dict(self) -> dict[str, Any]:
        """The FLAT item shape ``SessionHost.list_items`` serves — ``data`` spread to the top level
        (``{id, type, status, response_id, role, content}``)."""
        wire = self.model_dump()
        wire.update(wire.pop("data"))
        return wire


class SkillSummary(BaseModel):
    """One skill a session can invoke (``SessionHost.visible_skills``).

    ``name`` is the SLASH TOKEN the user types (``entry.slash or entry.name``), NOT necessarily the
    skill's registry name — the client matches typed ``/foo`` against this field verbatim, and the
    kernel's resolver also prefers ``slash`` over ``name``. Getting that backwards is why this
    field is documented rather than obvious (SOFT-2848).
    """

    name: str
    description: str = ""


class RuntimeControlsPatch(BaseModel):
    """A non-empty partial selection; omission is distinct from explicit null."""

    model_config = ConfigDict(extra="forbid")

    host_effort: HostEffort | None = None
    specialist_effort: SpecialistEffort | None = None
    host_model: RequestedRuntimeModel | None = None
    specialist_model: RequestedRuntimeModel | None = None

    @model_validator(mode="before")
    @classmethod
    def _non_empty_non_null(cls, value: Any) -> Any:
        if not isinstance(value, dict) or not value:
            raise ValueError("at least one runtime control is required")
        null_fields = [key for key, item in value.items() if item is None]
        if null_fields:
            raise ValueError(f"runtime controls may not be null: {sorted(null_fields)!r}")
        return value


class RuntimeControlsCreate(BaseModel):
    """A complete create-only selection; nested create controls are strict."""

    model_config = ConfigDict(extra="forbid")

    host_effort: HostEffort
    specialist_effort: SpecialistEffort
    host_model: RequestedRuntimeModel
    specialist_model: RequestedRuntimeModel


class SessionCreateRequest(BaseModel):
    """The SCIGENT-owned subset of the richer omnigent create body."""

    model_config = ConfigDict(extra="ignore")

    runtime_controls: RuntimeControlsCreate | None = None
    # Code-dev plan I6: the root persona to start (None = the default host) and, for a code-dev
    # persona, the absolute directory it works in (required there, refused elsewhere).
    persona: str | None = None
    active_dir: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _runtime_controls_may_be_omitted_but_not_null(cls, value: Any) -> Any:
        if isinstance(value, dict) and "runtime_controls" in value and value["runtime_controls"] is None:
            raise ValueError("runtime_controls may not be null when supplied")
        return value


class SetActiveDirRequest(BaseModel):
    """Move a code session to another directory (a user action; refused while a turn runs)."""

    model_config = ConfigDict(extra="forbid")

    active_dir: str


class RuntimeControlsStoredView(BaseModel):
    host_effort: HostEffort | None = None
    specialist_effort: SpecialistEffort | None = None
    # Already decoded by ``runtime_controls_stored_from_row``; reported verbatim.
    host_model: str | None = None
    specialist_model: str | None = None


class RuntimeControlsEffectiveView(BaseModel):
    host_effort: UiEffort
    specialist_effort: UiEffort
    # Process defaults are reported verbatim and may be outside the PATCH vocabulary.
    host_model: str
    specialist_model: str


class RuntimeControlsView(BaseModel):
    stored: RuntimeControlsStoredView
    effective: RuntimeControlsEffectiveView
    # The picker vocabulary the active provider offers (X1: served by the core, never a UI literal).
    models: list[str] = []
    efforts: list[str] = []


class UpdateSessionRequest(BaseModel):
    """``SessionHost.update_session`` body — rename, project move, and/or archive marker.

    All fields are optional, unlike the original move-only body (SOFT-2794, I4) whose single
    REQUIRED ``project_id`` is what made the frontend's rename 422: ``renameConversation``
    (``useConversations.ts``) PATCHes ``{title}``, so "project_id Field required" was the actual
    reason sessions couldn't be renamed from the web. At least one field must be present —
    an empty body is a client bug, not a no-op success.

    ``archived`` is optional by omission but may not be explicit JSON null. This preserves false as
    a supplied restore operation while keeping a malformed combined body from silently dropping the
    archive half. ``extra="forbid"`` continues to reject unknown future mutations.
    """

    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    project_id: int | None = None
    archived: bool | None = None

    @field_validator("archived", mode="before")
    @classmethod
    def _archived_not_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("archived may not be null")
        return value

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, v: str | None) -> str | None:
        # A whitespace-only rename is rejected rather than stored: the sidebar's inline editor
        # can submit one, and a blank title renders as an unclickable empty row. Mirrors
        # _validate_project_name's reasoning for projects.
        if v is None:
            return None
        v = v.strip()
        if not v:
            raise ValueError("title must not be empty")
        return v

    @model_validator(mode="after")
    def _at_least_one_field(self) -> UpdateSessionRequest:
        if self.title is None and self.project_id is None and self.archived is None:
            raise ValueError("at least one of title, project_id, archived is required")
        return self


class SessionUpdateResponse(BaseModel):
    """Ack for ``SessionHost.update_session``, shaped for all supported mutations.

    The rename hook overlays this response onto its ``["conversations"]`` cache rows
    (``useRenameConversation``), so ``title`` and ``updated_at`` have to be here — a bare
    ``{id}`` ack would leave the sidebar row showing the old name until the next refetch.
    ``project_id``/``project_name`` are always echoed (a rename doesn't change them, it reports
    them) because ``moveConversation`` reads them off the same response. ``project_name`` is the
    project's LABEL, matching ``SessionListItem.project_name`` — this response is overlaid onto the
    very cache rows the sidebar groups, so an identity here would drop the moved row out of the
    folder it was just filed into.

    ``object`` names what happened: ``session.moved`` for a project change (the pre-SOFT-2993
    value) and ``session.updated`` for a rename/archive update. INFORMATIONAL only -- no client branches on it
    (``moveSessionToProject`` reads ``project_id``/``project_name``, ``renameConversation`` casts
    to ``Conversation``); it is preserved for log/debug continuity, not as a compatibility
    contract, so a future change may collapse the two values.
    """

    id: str
    archived: bool = False
    object: str = "session.updated"
    project_id: int
    project_name: str
    title: str | None = None
    updated_at: int = 0


class EventRequest(BaseModel):
    """Body for :meth:`~scigent.session_host.host.SessionHost.post_event`.

    ``type`` is free-form (``str``) because ``post_event`` — not this model — owns dispatch and
    refuses anything it does not handle with ``HostRefused("invalid")`` naming the type. It accepts
    EXACTLY six, and ``data`` carries a different payload for each:

    - ``"message"``: the user's turn — the flat ``content`` field, or ``data.content`` as a string
      or a list of ``{type: "input_text", text}`` parts (``frames.extract_user_text``). Attachments
      travel as ``[Attached: <path>]`` lines in the text.
    - ``"interrupt"``: cancel the in-flight turn. ``data`` is ignored.
    - ``"leave"`` (SOFT-2825) / ``"checkpoint"`` (SOFT-2824): a durability flush through the same
      gateway seam; ``leave`` means the client is done with the session, ``checkpoint`` that the user
      looked away from a session that stays open. ``data`` is ignored.
    - ``"slash_command"``: ``{kind: "skill", name, arguments}``, optionally with ``load_only: true``
      only for argument-free ``brainstorm``. Reconstituted into ``/name args`` text and resolved by
      the KERNEL's intent dispatch against the session's visible skills.
    - ``"stop_session"`` (SOFT-2849 + SOFT-2848): END the session — the memory extract plus the
      ``sessions`` ended stamp — without deleting its conversation. It interrupts a live turn and
      WAITS (bounded) for it to unwind: ``{"queued": true, "stopped": true}``, or
      ``{"queued": false, "stopped": false, "reason": "interrupt_pending"}`` when the turn outlived
      the wait and the close was handed off to finish out of band. ``data`` takes one optional field,
      ``{"force": true}`` — the NO-GRACE variant: no extract runs (that session's findings are lost
      for good, SOFT-2266); answers ``{"queued": true, "stopped": <bool>, "forced": true}``.

    ``"compact"`` is deliberately not accepted (SOFT-2864).
    """

    type: str  # "message" | "interrupt" | "stop_session" | "leave" | "checkpoint" | "slash_command"
    content: str | None = None  # legacy/CLI flat form
    # omnigent nested form: {role, content: [{type: "input_text", text}, ...]}.
    # Parsed by frames.extract_user_text, which also accepts `content` above.
    data: dict[str, Any] | None = None


__all__ = [
    "ConversationItemModel",
    "EventRequest",
    "RuntimeControlsCreate",
    "RuntimeControlsEffectiveView",
    "RuntimeControlsPatch",
    "RuntimeControlsStoredView",
    "RuntimeControlsView",
    "SessionCreateRequest",
    "SessionListItem",
    "SessionUpdateResponse",
    "SetActiveDirRequest",
    "SkillSummary",
    "UpdateSessionRequest",
]

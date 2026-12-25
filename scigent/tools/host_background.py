"""Typed in-process background lifecycle for long-running host tools."""

from __future__ import annotations

import json
import logging
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from scigent.kernel.activity import bounded_args_json
from scigent.pubsub import registry
from scigent.pubsub.registry import Topic
from scigent.tool_cache import parse_served_key

#: Byte budget for a LATE tool completion folded into the next prompt.
#:
#: Deliberately its OWN number, not ``content_guard.DEFAULT_MAX_RESULT_SIZE_CHARS``, though it was
#: spelled with that symbol until the cap moved 50,000 -> 65,000 and silently widened this policy by
#: 30% as a side effect. The two answer different questions and have no reason to move together: the
#: content-guard cap bounds what ONE tool result may be when the model asked for it and is waiting on
#: it, while this bounds what a completion the model has already moved past may cost the NEXT turn's
#: prompt uninvited. Raising the former to stop truncating a result someone is reading is not a
#: reason to inline 15KB more of a result nobody asked for again.
#:
#: Held at the historical 50,000 so the cap raise is a no-op here. Over budget the content is
#: replaced by :func:`_late_content_omission`'s one-line sentinel, which still carries the
#: ``expand_tool_result`` key — nothing is lost, only deferred.
LATE_FOLD_MAX_CHARS = 50_000

logger = logging.getLogger(__name__)


class HostToolFinishedEvent(BaseModel):
    """One deferred terminal tool result routed to its owning session."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: str
    parent_session_id: str
    tool_name: str
    ok: bool
    result: dict[str, Any]
    delivery_kind: Literal["background_host_tool", "late_tool_completion", "local_script"] = "background_host_tool"
    delivery_attempt: int = 0


HOST_TOOL_FINISHED: Topic[HostToolFinishedEvent] = registry.topic("evt.tools.host_tool_finished", HostToolFinishedEvent)


def _bounded_arguments(arguments: dict[str, Any] | None) -> dict[str, Any]:
    """Apply the activity rail's always-valid bounded JSON policy to captured arguments."""
    bounded = json.loads(bounded_args_json(arguments))
    return bounded if isinstance(bounded, dict) else {"_unserializable": "arguments were not a JSON object"}


def _late_content_omission(*, tool_name: str, arguments: dict[str, Any], content: Any) -> str:
    served_key = parse_served_key(content) if isinstance(content, str) else None
    if served_key is not None:
        route = f"expand_tool_result(key={served_key!r})"
    else:
        route = f"rerun {tool_name} with arguments {json.dumps(arguments, sort_keys=True, ensure_ascii=False)}"
    return (
        f"[late tool content omitted because its bounded serialization exceeded "
        f"{LATE_FOLD_MAX_CHARS} characters; retrieve with {route}. "
        "Do not rerun solely because the dispatch bound elapsed; rerun only when doing so is safe.]"
    )


def fold_safe_late_tool_content(
    content: Any,
    *,
    tool_name: str,
    arguments: dict[str, Any] | None,
) -> str | list[dict[str, str]]:
    """Project a completed model-facing value into bounded, image-byte-free fold content."""
    bounded_arguments = _bounded_arguments(arguments)
    if isinstance(content, str):
        if len(content) <= LATE_FOLD_MAX_CHARS:
            return content
        return _late_content_omission(
            tool_name=tool_name,
            arguments=bounded_arguments,
            content=content,
        )
    elif isinstance(content, list):
        projected_blocks: list[dict[str, str]] = []
        retrieval_arguments = {
            key: bounded_arguments[key] for key in ("path", "page", "pages") if key in bounded_arguments
        }
        retrieval_json = json.dumps(retrieval_arguments, sort_keys=True, ensure_ascii=False)
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                projected_blocks.append({"type": "text", "text": block["text"]})
            else:
                projected_blocks.append(
                    {
                        "type": "text",
                        "text": (
                            f"[image bytes omitted from late completion; retrieve with view_as_image({retrieval_json})]"
                        ),
                    }
                )
        projected: str | list[dict[str, str]] = projected_blocks
    else:
        projected = (
            f"[late tool content of type {type(content).__name__} omitted; rerun {tool_name} with "
            f"arguments {json.dumps(bounded_arguments, sort_keys=True, ensure_ascii=False)} only when safe.]"
        )

    serialized = json.dumps(projected, sort_keys=True, ensure_ascii=False)
    if len(serialized) > LATE_FOLD_MAX_CHARS:
        return _late_content_omission(
            tool_name=tool_name,
            arguments=bounded_arguments,
            content=content,
        )
    return projected


def publish_late_tool_completion(
    *,
    origin_session_id: str,
    origin_turn_id: int,
    tool_name: str,
    arguments: dict[str, Any] | None,
    boundary_ok: bool,
    effective_ok: bool,
    content: Any,
) -> HostToolFinishedEvent:
    """Publish one bounded terminal notice for an already-running abandoned future."""
    bounded_arguments = _bounded_arguments(arguments)
    event = HostToolFinishedEvent(
        operation_id=uuid.uuid4().hex,
        parent_session_id=origin_session_id,
        tool_name=tool_name,
        ok=effective_ok,
        delivery_kind="late_tool_completion",
        result={
            "status": "completed_after_dispatch_bound",
            "origin_turn_id": origin_turn_id,
            "arguments": bounded_arguments,
            "boundary_ok": boundary_ok,
            "effective_ok": effective_ok,
            "content": fold_safe_late_tool_content(
                content,
                tool_name=tool_name,
                arguments=bounded_arguments,
            ),
        },
    )
    HOST_TOOL_FINISHED.publish(event)
    return event


@dataclass(frozen=True, slots=True)
class HostToolActivity:
    """Public-safe activity advertised while a host background operation is live."""

    kind: str
    id: str
    label: str
    status: str
    busy: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "id": self.id,
            "label": self.label,
            "status": self.status,
            "busy": self.busy,
        }


@dataclass(frozen=True, slots=True)
class HostToolOperationLease:
    """Opaque ownership token for one session/concurrency-key pair."""

    operation_id: str
    session_id: str
    concurrency_key: str
    activity: HostToolActivity | None = None


_operation_lock = threading.Lock()
_active_operations: dict[tuple[str, str], HostToolOperationLease] = {}


def try_acquire_host_tool_operation(
    *,
    session_id: str,
    concurrency_key: str,
    activity: HostToolActivity | None = None,
) -> HostToolOperationLease | None:
    """Acquire a process-local operation lease without waiting."""
    key = (session_id, concurrency_key)
    with _operation_lock:
        if key in _active_operations:
            return None
        lease = HostToolOperationLease(
            operation_id=uuid.uuid4().hex,
            session_id=session_id,
            concurrency_key=concurrency_key,
            activity=activity,
        )
        _active_operations[key] = lease
        return lease


def active_host_tool_operation_id(*, session_id: str, concurrency_key: str) -> str | None:
    """Read the current owner id; callers retry acquisition if an owner just released."""
    with _operation_lock:
        lease = _active_operations.get((session_id, concurrency_key))
        return lease.operation_id if lease is not None else None


def active_host_tool_activity(*, session_id: str) -> list[dict[str, Any]]:
    """Return sanitized activity rows for live host operations in one session."""
    with _operation_lock:
        activities = [
            lease.activity
            for lease in _active_operations.values()
            if lease.session_id == session_id and lease.activity is not None
        ]
    return [activity.as_dict() for activity in activities]


def _release_host_tool_operation(lease: HostToolOperationLease) -> None:
    """Idempotently release only the operation represented by ``lease``."""
    key = (lease.session_id, lease.concurrency_key)
    with _operation_lock:
        if _active_operations.get(key) is lease:
            _active_operations.pop(key, None)


def _bounded_failure(*, session_id: str, exc: BaseException) -> dict[str, Any]:
    return {
        "ok": False,
        "session_id": session_id,
        "error": type(exc).__name__,
        "detail": repr(exc)[:200],
    }


def launch_host_tool_operation(
    *,
    lease: HostToolOperationLease,
    tool_name: str,
    run: Callable[[], dict[str, Any]],
    launch_result: Callable[[HostToolOperationLease], dict[str, Any]],
) -> dict[str, Any]:
    """Transfer ``lease`` to a daemon worker and return after the thread starts."""

    def _worker() -> None:
        try:
            try:
                result = run()
                if not isinstance(result, dict):
                    raise TypeError(f"background host tool returned {type(result).__name__}, expected dict")
            except BaseException as exc:  # noqa: BLE001 — a terminal wake must survive worker death
                logger.exception(
                    "background host tool failed: tool=%s operation_id=%s session_id=%s",
                    tool_name,
                    lease.operation_id,
                    lease.session_id,
                )
                result = _bounded_failure(session_id=lease.session_id, exc=exc)
            HOST_TOOL_FINISHED.publish(
                HostToolFinishedEvent(
                    operation_id=lease.operation_id,
                    parent_session_id=lease.session_id,
                    tool_name=tool_name,
                    ok=bool(result.get("ok", True)),
                    result=result,
                )
            )
        finally:
            _release_host_tool_operation(lease)

    thread = threading.Thread(
        target=_worker,
        name=f"host-tool-{tool_name}-{lease.operation_id[:8]}",
        daemon=True,
    )
    try:
        thread.start()
    except BaseException as exc:  # noqa: BLE001 — failed ownership transfer is a synchronous result
        _release_host_tool_operation(lease)
        logger.exception(
            "background host tool thread failed to start: tool=%s operation_id=%s session_id=%s",
            tool_name,
            lease.operation_id,
            lease.session_id,
        )
        return _bounded_failure(session_id=lease.session_id, exc=exc)
    return launch_result(lease)


def _reset_for_tests() -> None:
    """Clear host-tool subscribers and process-local leases between tests."""
    HOST_TOOL_FINISHED._reset_for_tests()
    with _operation_lock:
        _active_operations.clear()

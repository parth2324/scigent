"""Stop resources indexed by owner session and resource id, so stopping a session cancels what it launched."""

from __future__ import annotations

import threading

_RESOURCES_BY_OWNER: dict[str, dict[str, threading.Event]] = {}
_RESOURCES_BY_ID: dict[str, tuple[str, threading.Event]] = {}
_LOCK = threading.Lock()


def request_stop(owner_session_id: str) -> bool:
    """Set every stop resource ``owner_session_id`` owns and return whether there was any."""
    if not owner_session_id:
        return False
    with _LOCK:
        resources = tuple(_RESOURCES_BY_OWNER.get(owner_session_id, {}).values())
    for event in resources:
        event.set()
    return bool(resources)


def register_resource(owner_session_id: str, resource_id: str, stop_event: threading.Event) -> None:
    """Index one independently-lived stop resource under owner and exact id."""
    if not owner_session_id or not resource_id:
        return
    with _LOCK:
        previous = _RESOURCES_BY_ID.get(resource_id)
        if previous is not None:
            previous_owner, previous_event = previous
            if previous_event is not stop_event:
                owner_resources = _RESOURCES_BY_OWNER.get(previous_owner)
                if owner_resources is not None:
                    owner_resources.pop(resource_id, None)
                    if not owner_resources:
                        _RESOURCES_BY_OWNER.pop(previous_owner, None)
        _RESOURCES_BY_ID[resource_id] = (owner_session_id, stop_event)
        _RESOURCES_BY_OWNER.setdefault(owner_session_id, {})[resource_id] = stop_event


def unregister_resource(owner_session_id: str, resource_id: str, stop_event: threading.Event) -> None:
    """Drop a resource only when owner, id, and Event identity still match."""
    with _LOCK:
        current = _RESOURCES_BY_ID.get(resource_id)
        if current != (owner_session_id, stop_event):
            return
        _RESOURCES_BY_ID.pop(resource_id, None)
        owner_resources = _RESOURCES_BY_OWNER.get(owner_session_id)
        if owner_resources is not None:
            owner_resources.pop(resource_id, None)
            if not owner_resources:
                _RESOURCES_BY_OWNER.pop(owner_session_id, None)


def request_resource_stop(resource_id: str) -> bool:
    """Signal exactly one resource outside the registry lock."""
    with _LOCK:
        current = _RESOURCES_BY_ID.get(resource_id)
        event = current[1] if current is not None else None
    if event is None:
        return False
    event.set()
    return True


def reset_for_tests() -> None:
    """Clear all state."""
    with _LOCK:
        _RESOURCES_BY_OWNER.clear()
        _RESOURCES_BY_ID.clear()

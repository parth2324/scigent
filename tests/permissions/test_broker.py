"""Permission broker (throttling plan §D): the ancestor walk at ANY depth, host answers, user elicitation,
the 60-minute deadline, the lock-release rule and the read model. Fakes only: no model, no CLI."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from scigent.permissions import broker as broker_mod
from scigent.permissions.broker import (
    EVT_PERMISSION_REQUESTED,
    EVT_PERMISSION_RESOLVED,
    TIMEOUT_MESSAGE,
    BrokerPorts,
    PermissionBroker,
    unit,
)
from scigent.permissions.state import PermissionState

# root -> child -> grand -> great (four levels: the walk must not assume one)
BASH = "mcp__scigent_tools__contract_bash"
PARENTS = {"child": "root", "grand": "child", "great": "grand"}


def _ancestors(sid: str):
    yield sid
    while sid in PARENTS:
        sid = PARENTS[sid]
        yield sid


class Rig:
    def __init__(self, modes: dict[str, int | None], *, live_hosts: set[str] | None = None, ui: bool = True) -> None:
        self.modes = modes
        self.live = live_hosts if live_hosts is not None else set()
        self.delivered: list[tuple[str, str]] = []
        self.frames: list[tuple[str, str, dict[str, Any]]] = []
        self.parking: set[str] = set()
        self.broker = PermissionBroker(
            PermissionState.memory(),
            BrokerPorts(
                ancestors=_ancestors,
                mode_of=lambda sid: self.modes.get(sid),
                deliver_to_host=self._deliver,
                publish=self._publish if ui else None,
                is_parking=lambda sid: sid in self.parking,
            ),
        )

    def _deliver(self, host: str, text: str) -> bool:
        if host not in self.live:
            return False
        self.delivered.append((host, text))
        return True

    def _publish(self, sid: str, event: str, data: dict[str, Any]) -> None:
        self.frames.append((sid, event, data))

    def requested(self) -> list[dict[str, Any]]:
        """One entry per (request, routing): the root card and the node badge are one request."""
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for _s, e, d in self.frames:
            if e == EVT_PERMISSION_REQUESTED:
                out.setdefault((d["request_id"], d["routed_to"]), d)
        return list(out.values())


async def _until(pred, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not pred():
        if loop.time() > end:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.005)


def _only_pending(b: PermissionBroker) -> str:
    with b._lock:  # noqa: SLF001
        ids = list(b._pending)  # noqa: SLF001
    assert len(ids) == 1, ids
    return ids[0]


async def test_host_that_holds_decides_for_a_grandchild_at_depth_3() -> None:
    # great/grand/child are step-by-step (network asks); root is autonomous, so ROOT holds "WebFetch".
    rig = Rig({"great": 0, "grand": 0, "child": 0, "root": 3}, live_hosts={"root"})
    b = rig.broker
    task = asyncio.create_task(b.resolve("great", "WebFetch", {"file_path": "/w/a.py"}))
    await _until(lambda: rig.delivered)
    host, text = rig.delivered[0]
    assert host == "root"
    rid = _only_pending(b)
    assert f'request_id="{rid}"' in text and "root > child > grand > great" in text
    # only the session the request was routed to may answer
    assert b.answer_child_permission("child", rid, "allow")["error"] == "not_yours"
    assert b.answer_child_permission("root", rid, "allow", "node") == {
        "ok": True, "request_id": rid, "decision": "allow", "scope": "node",
    }  # fmt: skip
    out = await task
    assert out.allow and out.decided_by == "root"
    # "node" scope: the grandchild now holds it - no second round-trip
    again = await b.resolve("great", "WebFetch", {})
    assert again.allow and again.decided_by == "grant:root"
    assert len(rig.delivered) == 1


async def test_nearest_holder_decides_not_the_root() -> None:
    rig = Rig({"great": 0, "grand": 0, "child": 0, "root": 3}, live_hosts={"root", "child"})
    b = rig.broker
    b.grant("child", BASH, granted_by="user")  # the user gave CHILD "always contract_bash"
    task = asyncio.create_task(b.resolve("great", BASH, {"command": "pytest"}))
    await _until(lambda: rig.delivered)
    assert rig.delivered[0][0] == "child"
    b.answer_child_permission("child", _only_pending(b), "deny")
    out = await task
    assert not out.allow and "the parent agent child" in out.message


async def test_grants_narrow_a_non_redelegable_grant_does_not_make_a_decider() -> None:
    rig = Rig({"great": 0, "grand": 0, "child": 0, "root": 3}, live_hosts={"root", "child"})
    b = rig.broker
    b.grant("child", BASH, granted_by="root", redelegate=False)  # child may use it, not pass it on
    assert (await b.resolve("child", BASH, {"command": "pytest"})).allow  # its own grant covers it
    task = asyncio.create_task(b.resolve("grand", BASH, {"command": "pytest"}))
    await _until(lambda: rig.delivered)
    assert rig.delivered[0][0] == "root"
    b.answer_child_permission("root", _only_pending(b), "allow")
    assert (await task).allow


async def test_subtree_grant_is_inherited_without_a_round_trip() -> None:
    rig = Rig({"great": 0, "grand": 0, "child": 0, "root": 0})
    b = rig.broker
    task = asyncio.create_task(b.resolve("child", "WebFetch", {}))
    await _until(lambda: rig.requested())
    req = rig.requested()[0]
    assert req["routed_to"] == "user" and req["chain"] == ["root", "child"]
    assert req["scopes"] == ["once", "node", "subtree"]
    # the host chat card (root) and the node badge (child) both get the frame
    assert {s for s, e, _d in rig.frames if e == EVT_PERMISSION_REQUESTED} == {"root", "child"}
    assert b.answer_user(req["request_id"], allow=True, scope="subtree")
    assert (await task).allow
    for sid in ("grand", "great"):
        out = await b.resolve(sid, "WebFetch", {})
        assert out.allow and out.decided_by == "grant:user"
    assert len(rig.requested()) == 1


async def test_no_holder_goes_to_the_user_and_the_answer_can_edit_the_input() -> None:
    rig = Rig({"child": 0, "root": 0}, live_hosts={"root"})
    b = rig.broker
    task = asyncio.create_task(b.resolve("child", "WebFetch", {"file_path": "a"}))
    await _until(lambda: rig.requested())
    assert rig.delivered == []  # root at mode 0 does not hold Write
    rid = rig.requested()[0]["request_id"]
    assert rig.requested()[0]["tool_input"] == {"file_path": "a"}
    b.answer_user(rid, allow=True, edited_input={"file_path": "b"})
    out = await task
    assert out.allow and out.updated_input == {"file_path": "b"}
    assert [d["status"] for _s, e, d in rig.frames if e == EVT_PERMISSION_RESOLVED] == ["allowed", "allowed"]


async def test_always_answer_is_remembered_only_in_the_grant_table() -> None:
    """Review finding 3: an "always" answer never becomes a provider-side allow rule (which the CLI
    resolves before the gate); the broker's own grant table answers the next call instead."""
    rig = Rig({"root": 0})
    b = rig.broker
    t = asyncio.create_task(b.resolve("root", "WebFetch", {}))
    await _until(lambda: rig.requested())
    b.answer_user(rig.requested()[-1]["request_id"], allow=True, scope="node")
    first = await t
    assert first.allow and not hasattr(first, "cli_rule")
    again = await b.resolve("root", "WebFetch", {})
    assert again.allow and again.decided_by.startswith("grant:")
    assert len(rig.requested()) == 1  # no second prompt


async def test_host_not_live_goes_to_the_user() -> None:
    rig = Rig({"child": 0, "root": 3}, live_hosts=set())
    task = asyncio.create_task(rig.broker.resolve("child", "WebFetch", {}))
    await _until(lambda: rig.requested())
    assert rig.requested()[0]["routed_to"] == "user"
    rig.broker.answer_user(rig.requested()[0]["request_id"], allow=False, reason="not now")
    out = await task
    assert not out.allow and "not now" in out.message


async def test_no_ui_denies_at_once_instead_of_waiting_an_hour() -> None:
    rig = Rig({"child": 0, "root": 0}, ui=False)
    out = await asyncio.wait_for(rig.broker.resolve("child", "WebFetch", {}), 1.0)
    assert not out.allow and out.message == unit("unreachable", tool="WebFetch")


async def test_timeout_denies_with_the_owner_message_measured_across_hops() -> None:
    assert TIMEOUT_MESSAGE == "permission request timed out (no answer within 60 min)"
    assert broker_mod.TIMEOUT_S == 3600.0
    rig = Rig({"child": 0, "root": 3}, live_hosts={"root"})
    b = rig.broker
    b.timeout_s = 0.3
    task = asyncio.create_task(b.resolve("child", "WebFetch", {}))
    await _until(lambda: rig.delivered)
    rid = _only_pending(b)
    deadline = b._pending[rid].row.deadline_at  # noqa: SLF001
    await asyncio.sleep(0.15)
    # the host is stopped before answering: re-routed to the user, SAME deadline
    assert b.release_session("root") == 1
    assert b._pending[rid].row.routed_to == "user"  # noqa: SLF001
    assert b._pending[rid].row.deadline_at == deadline  # noqa: SLF001
    out = await asyncio.wait_for(task, 1.0)
    assert not out.allow and out.message == TIMEOUT_MESSAGE
    assert b.state.request(rid)["status"] == "timed_out"


async def test_lock_release_rule_resolves_the_stopped_sessions_requests() -> None:
    rig = Rig({"child": 0, "root": 0})
    b = rig.broker
    task = asyncio.create_task(b.resolve("child", "WebFetch", {}))
    await _until(lambda: rig.requested())
    assert b.release_session("child", event="stopped") == 1
    out = await asyncio.wait_for(task, 1.0)
    assert not out.allow and out.interrupt
    assert b.pending_for("root") == []


async def test_park_keeps_the_request_and_shows_it_again() -> None:
    rig = Rig({"child": 0, "root": 0})
    b = rig.broker
    task = asyncio.create_task(b.resolve("child", "WebFetch", {"file_path": "x"}))
    await _until(lambda: rig.requested())
    rid = rig.requested()[0]["request_id"]
    assert [p["request_id"] for p in b.pending_for("root")] == [rid]
    rig.parking.add("child")
    b.release_session("child")
    out = await asyncio.wait_for(task, 1.0)
    assert not out.allow and out.interrupt and "parked" in out.message
    shown = b.pending_for("root")
    assert [(p["request_id"], p["status"]) for p in shown] == [(rid, "parked")]
    assert b.pending_for("other") == []
    assert b.dismiss_parked("child") == 1 and b.pending_for("root") == []


async def test_cancelled_turn_cancels_the_request() -> None:
    rig = Rig({"child": 0, "root": 0})
    b = rig.broker
    task = asyncio.create_task(b.resolve("child", "WebFetch", {}))
    await _until(lambda: rig.requested())
    rid = rig.requested()[0]["request_id"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not b.is_pending(rid) and b.state.request(rid)["status"] == "cancelled"


async def test_user_only_skips_the_ancestors() -> None:
    rig = Rig({"child": 0, "root": 3}, live_hosts={"root"})
    b = rig.broker
    b.grant("child", "*", granted_by="user")
    task = asyncio.create_task(
        b.resolve("child", "code_open", {"path": "/x"}, user_only=True, category="access_outside")
    )
    await _until(lambda: rig.requested())
    assert rig.delivered == [] and rig.requested()[0]["scopes"] == ["once"]
    b.answer_user(rig.requested()[0]["request_id"], allow=True, scope="subtree")
    assert (await task).allow
    assert [g.tool for g in b.state.grants()] == ["*"]  # no grant recorded for a user-only request


async def test_host_that_lost_the_permission_hands_the_request_to_the_user() -> None:
    rig = Rig({"child": 0, "root": 3}, live_hosts={"root"})
    b = rig.broker
    task = asyncio.create_task(b.resolve("child", "WebFetch", {}))
    await _until(lambda: rig.delivered)
    rig.modes["root"] = 0
    res = b.answer_child_permission("root", _only_pending(b), "allow")
    assert res["error"] == "no_longer_held" and rig.requested()[-1]["routed_to"] == "user"
    b.answer_user(rig.requested()[-1]["request_id"], allow=True)
    assert (await task).allow


async def test_inherit_grants_at_spawn() -> None:
    rig = Rig({"child": 0, "root": 0})
    b = rig.broker
    g = b.grant("root", "WebFetch", granted_by="user")
    not_passable = b.grant("root", BASH, granted_by="someone", redelegate=False)
    out = b.inherit_grants("root", "child", [g.grant_id, not_passable.grant_id])
    assert [(x.holder, x.tool, x.granted_by) for x in out] == [("child", "WebFetch", "root")]
    assert (await b.resolve("child", "WebFetch", {})).allow


def test_unit_has_every_section_and_rejects_missing_values() -> None:
    for name in ("child-request", "timed-out", "denied", "mode-denied", "unreachable", "stopped"):
        assert broker_mod._sections()[name]  # noqa: SLF001
    with pytest.raises(KeyError):
        unit("denied", who="x")


def test_frame_names_mirror_the_host_vocabulary() -> None:
    from scigent.platforms.qt.core import wire
    from scigent.session_host import frames

    assert frames.EVT_PERMISSION_REQUESTED == broker_mod.EVT_PERMISSION_REQUESTED == wire.EVT_PERMISSION_REQUESTED
    assert frames.EVT_PERMISSION_RESOLVED == broker_mod.EVT_PERMISSION_RESOLVED == wire.EVT_PERMISSION_RESOLVED


def test_spawn_denial_composes_the_autonomy_unit() -> None:
    from scigent.runtime.autonomy import unit_section

    rig = Rig({"root": 0})
    assert rig.broker.mode_verdict("root", "Agent", {}) == "deny"
    assert rig.broker.mode_denial("root", "Agent") == unit_section("spawn-refused")
    assert "WebFetch" in rig.broker.mode_denial("root", "WebFetch")


async def test_tool_input_is_secret_redacted_everywhere_it_is_kept_or_shown() -> None:
    """Review finding 6: the audit row in permissions.json, the UI frame, the read model and the text a
    deciding host sees never carry a credential from the tool input; the call itself gets it unchanged."""
    secret = "sk-ant-api03-" + "abcdefghijklmnopqrstuvwxyz0123456789" + "-ABCDEFG"
    command = f"curl -H 'x-api-key: {secret}' https://example.invalid"
    rig = Rig({"child": 0, "root": 3}, live_hosts={"root"})
    b = rig.broker
    t = asyncio.create_task(b.resolve("child", BASH, {"command": command}))
    await _until(lambda: rig.delivered and rig.requested())
    rid = rig.requested()[0]["request_id"]
    shown = [
        repr(b.state.requests()),
        repr(rig.frames),
        repr(b.pending_for("root")),
        repr(rig.delivered),
    ]
    for text in shown:
        assert secret not in text
        assert "[REDACTED:" in text
    assert "curl -H" in rig.requested()[0]["tool_input"]["command"]  # the rest stays readable
    b.answer_user(rid, allow=True)
    await t
    assert secret not in repr(b.state.requests())

"""``SessionHost`` project CRUD (UI_SHELL_D WS-B): list / create / rename / delete.

No Postgres: an in-memory StateDB carries the two-key project contract (``name`` = identity,
``display_name`` = label, one ``is_default`` per user) and a fake gateway records the lock and
repoint calls, so the delete's quiescence contract (lifecycle lock -> session locks -> in-flight
check, repoint BEFORE the durable delete) is pinned without a database.
"""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Iterator
from typing import Any

import pytest

from scigent.config import ScigentConfig
from scigent.gateway.runner import SessionBusyError
from scigent.state.db import DefaultProjectDeletionError, DefaultProjectRenameError, ProjectNameConflictError


class _ProjectDB:
    def __init__(self) -> None:
        self.projects: dict[int, dict[str, Any]] = {1: {"id": 1, "name": "default", "display_name": "default"}}
        self.default_id = 1
        self.sessions: dict[str, int] = {"s1": 1, "s2": 1}
        self.log: list[str] = []
        self.user: int | None = 7
        self.session_keys: dict[str, float | None] = {}

    def get_user_id(self, name: str) -> int | None:
        return self.user if name == "local" else None

    def default_project(self, uid: int) -> dict[str, Any] | None:
        return dict(self.projects[self.default_id])

    def list_projects(self, uid: int) -> list[dict[str, Any]]:
        return [dict(p) for _, p in sorted(self.projects.items())]

    def get_project(self, pid: int, uid: int) -> dict[str, Any] | None:
        p = self.projects.get(int(pid))
        return dict(p) if p else None

    def _taken(self, label: str, exclude: int | None = None) -> bool:
        return any(p["display_name"] == label and pid != exclude for pid, p in self.projects.items())

    def create_project(self, uid: int, name: str) -> dict[str, Any]:
        if self._taken(name):
            raise ProjectNameConflictError(name)
        pid = max(self.projects) + 1
        self.projects[pid] = {"id": pid, "name": f"id{pid:04x}", "display_name": name}
        return dict(self.projects[pid])

    def rename_project(self, pid: int, uid: int, name: str) -> dict[str, Any] | None:
        if pid == self.default_id:
            raise DefaultProjectRenameError(pid)
        if pid not in self.projects:
            return None
        if self._taken(name, exclude=pid):
            raise ProjectNameConflictError(name)
        self.projects[pid]["display_name"] = name
        return dict(self.projects[pid])

    def session_ids_in_project(self, pid: int, uid: int) -> list[str]:
        return sorted(sid for sid, p in self.sessions.items() if p == pid)

    def delete_project(self, pid: int, uid: int) -> bool:
        if pid == self.default_id:
            raise DefaultProjectDeletionError(pid)
        if pid not in self.projects:
            return False
        self.log.append(f"delete:{pid}")
        for sid, p in self.sessions.items():
            if p == pid:
                self.sessions[sid] = self.default_id
        del self.projects[pid]
        return True

    # --- manual rail order (display-only sort keys)
    def session_sort_keys(self, ids: list[str], uid: int) -> dict[str, float | None]:
        self.log.append(f"keys?{uid}:{','.join(ids)}")
        return {sid: self.session_keys.get(sid) for sid in ids if sid in self.sessions}

    def project_session_sort_keys(self, pid: int, uid: int) -> list[tuple[str, float | None]]:
        self.log.append(f"keys?{uid}:project{pid}")
        rows = [(sid, self.session_keys.get(sid)) for sid, p in sorted(self.sessions.items()) if p == pid]
        return sorted(rows, key=lambda r: (r[1] is not None, r[1] or 0.0, r[0]))

    def set_session_sort_keys(self, keys: dict[str, float | None], uid: int) -> int:
        self.log.append(f"keys!{uid}")
        hits = [sid for sid in keys if sid in self.sessions]
        self.session_keys = {**self.session_keys, **{sid: keys[sid] for sid in hits}}
        return len(hits)

    def set_project_sort_keys(self, keys: dict[int, float | None], uid: int) -> int:
        self.log.append(f"pkeys!{uid}")
        hits = [pid for pid in keys if pid in self.projects]
        for pid in hits:
            self.projects[pid]["sort_key"] = keys[pid]
        return len(hits)


class _Gateway:
    def __init__(self, db: _ProjectDB) -> None:
        self.db = db
        self.busy: set[str] = set()

    def session_owner(self, sid: str) -> str | None:
        return "local" if sid in self.db.sessions else None

    @contextlib.contextmanager
    def lock_project_lifecycle(self, pid: int) -> Iterator[None]:
        self.db.log.append(f"lifecycle:{pid}")
        yield

    @contextlib.contextmanager
    def lock_sessions(self, ids: Any) -> Iterator[None]:
        ids = list(ids)
        hit = next((s for s in ids if s in self.busy), None)
        if hit is not None:
            raise SessionBusyError(hit)
        self.db.log.append(f"lock:{','.join(ids)}")
        yield

    def repoint_project(self, ids: Any, *, project_id: str, project_id_int: int) -> int:
        self.db.log.append(f"repoint:{','.join(ids)}->{project_id}/{project_id_int}")
        return 0

    def repoint_partition(self, stale: int, *, project_id: str, project_id_int: int) -> int:
        self.db.log.append(f"partition:{stale}->{project_id}/{project_id_int}")
        return 0


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> _ProjectDB:
    import scigent.session_host.host as host_mod
    import scigent.state.db as db_mod

    fake = _ProjectDB()
    monkeypatch.setattr(db_mod, "get_state_db", lambda *_a, **_k: fake)
    for name, module in list(sys.modules.items()):
        if name.startswith("scigent.session_host") and hasattr(module, "get_state_db"):
            monkeypatch.setattr(module, "get_state_db", lambda *_a, **_k: fake)
    monkeypatch.setattr(host_mod, "has_in_flight_run", lambda ids: False)
    return fake


@pytest.fixture
def host(db: _ProjectDB) -> Any:
    from scigent.session_host import NullFramePublisher, SessionHost

    return SessionHost(_Gateway(db), ScigentConfig(), NullFramePublisher(), caller="local")  # type: ignore[arg-type]


def test_list_marks_the_default_and_create_rename_round_trip(host: Any, db: _ProjectDB) -> None:
    from scigent.session_host import HostRefused

    created = host.create_project("Hypoxia")
    assert created["display_name"] == "Hypoxia" and created["is_default"] is False
    listing = host.list_projects()
    assert listing["default_id"] == 1
    assert [(r["id"], r["is_default"]) for r in listing["data"]] == [(1, True), (created["id"], False)]
    renamed = host.rename_project(created["id"], "Hypoxia 2")
    assert renamed["display_name"] == "Hypoxia 2" and renamed["name"] == created["name"]  # identity kept
    with pytest.raises(HostRefused) as dup:
        host.create_project("Hypoxia 2")
    assert dup.value.code == "conflict"
    with pytest.raises(HostRefused) as default_rename:
        host.rename_project(1, "x")
    assert default_rename.value.code == "conflict"
    with pytest.raises(HostRefused) as missing:
        host.rename_project(99, "x")
    assert missing.value.code == "not_found"


def test_no_user_row_lists_nothing_and_refuses_create(host: Any, db: _ProjectDB) -> None:
    from scigent.session_host import HostRefused

    db.user = None
    assert host.list_projects() == {"data": [], "default_id": None}
    with pytest.raises(HostRefused):
        host.create_project("X")


def test_delete_locks_then_repoints_before_deleting_and_reports_moved(host: Any, db: _ProjectDB) -> None:
    pid = host.create_project("P")["id"]
    db.sessions.update(s1=pid, s2=pid)
    assert host.delete_project(pid) == {"moved": ["s1", "s2"]}
    assert db.log == [
        f"lifecycle:{pid}",
        "lock:s1,s2",
        "repoint:s1,s2->default/1",
        f"delete:{pid}",
        f"partition:{pid}->default/1",
    ]
    assert db.sessions == {"s1": 1, "s2": 1}  # moved to no project, never deleted


def test_delete_is_refused_while_busy_and_for_default_or_missing(
    host: Any, db: _ProjectDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scigent.session_host.host as host_mod
    from scigent.session_host import HostRefused

    pid = host.create_project("P")["id"]
    db.sessions["s1"] = pid
    host.gateway.busy.add("s1")
    with pytest.raises(HostRefused) as busy:
        host.delete_project(pid)
    assert busy.value.code == "busy" and pid in db.projects and not any(e.startswith("delete") for e in db.log)

    host.gateway.busy.clear()
    monkeypatch.setattr(host_mod, "has_in_flight_run", lambda ids: "s1" in ids)
    with pytest.raises(HostRefused) as inflight:
        host.delete_project(pid)
    assert inflight.value.code == "busy" and pid in db.projects

    with pytest.raises(HostRefused) as default:
        host.delete_project(1)
    assert default.value.code == "conflict"
    with pytest.raises(HostRefused) as missing:
        host.delete_project(99)
    assert missing.value.code == "not_found"


def test_sort_keys_are_read_and_written_for_the_caller_without_locks(host: Any, db: _ProjectDB) -> None:
    assert host.session_sort_keys(["s1", "s2", "zz"]) == {"s1": None, "s2": None}
    assert host.set_session_sort_keys({"s2": 0.0, "s1": 1.0, "zz": 2.0}) == {"updated": 2}
    assert host.session_sort_keys(["s1", "s2"]) == {"s1": 1.0, "s2": 0.0}
    assert host.project_session_sort_keys(1) == [("s2", 0.0), ("s1", 1.0)]  # the whole bucket, by key
    assert host.set_session_sort_keys({"s1": None}) == {"updated": 1}
    assert host.project_session_sort_keys("1") == [("s1", None), ("s2", 0.0)]  # unplaced first
    assert host.session_sort_keys(["s1"]) == {"s1": None}

    pid = host.create_project("P")["id"]
    assert host.set_project_sort_keys({str(pid): 0.0, 99: 1.0}) == {"updated": 1}  # ids coerced to int
    assert next(r for r in host.list_projects()["data"] if r["id"] == pid)["sort_key"] == 0.0
    # scoped to the caller's user id, and no turn or lifecycle lock is taken for a display-only write
    assert all(e.endswith("7") or e.startswith("keys?7") for e in db.log if "keys" in e)
    assert not any(e.startswith(("lifecycle", "lock")) for e in db.log)

    db.user = None  # a caller with no user row owns nothing: every sort-key call is a quiet no-op
    assert host.session_sort_keys(["s1"]) == {}
    assert host.project_session_sort_keys(1) == []
    assert host.set_session_sort_keys({"s1": 0.0}) == {"updated": 0}
    assert host.set_project_sort_keys({pid: 0.0}) == {"updated": 0}


def test_access_contract_endpoints(host: Any, db: _ProjectDB, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from scigent.permissions import access
    from scigent.permissions.broker import BrokerPorts, PermissionBroker, install_broker
    from scigent.permissions.state import PermissionState
    from scigent.session_host import HostRefused

    monkeypatch.setattr(access, "_ports", access._Ports(project_of=lambda sid: str(db.sessions[sid])))  # noqa: SLF001
    monkeypatch.setattr(db, "get_session", lambda sid: {"id": sid} if sid in db.sessions else None, raising=False)
    install_broker(PermissionBroker(PermissionState.memory(), BrokerPorts(ancestors=lambda sid: [sid])))
    try:
        folder, attached = str(tmp_path / "data"), str(tmp_path / "notes.txt")
        granted = host.grant_project_contract(1, folder, write=True)
        assert granted["path"] == os.path.normpath(folder) and granted["write"] is True
        assert [c["path"] for c in host.list_project_contracts(1)["data"]] == [os.path.normpath(folder)]
        host.grant_session_contract("s1", attached)
        res = access.resolver()
        assert res.may_write("s1", os.path.join(folder, "x.csv")) and res.may_read("s1", attached)
        assert not res.may_write("s1", attached)  # a session contract defaults to read-only
        assert host.revoke_project_contract(1, folder) == {"revoked": True}
        assert host.list_project_contracts(1)["data"] == []
        with pytest.raises(HostRefused) as missing:
            host.list_project_contracts(99)
        assert missing.value.code == "not_found"
        with pytest.raises(HostRefused) as bad:
            host.grant_project_contract(1, "relative/path")
        assert bad.value.code == "invalid"
    finally:
        install_broker(None)

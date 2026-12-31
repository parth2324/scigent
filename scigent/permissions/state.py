"""The persisted permission state: tool grants, exclusive access contracts, child narrowing, and the
durable permission-request rows (review F1).

Where it lives: one JSON document in the per-user settings directory (the same directory as the
autonomy mode store, :func:`scigent.runtime.autonomy.settings_dir`), never inside ``SCIGENT_HOME``.
Every row here is privilege-bearing - a forged grant or contract would widen what an agent may do - and
the agent can write inside its home, so a store there would repeat the ``.env`` mistake. A store path
that resolves inside ``SCIGENT_HOME`` is REFUSED: it reads as empty and never writes.

Why not a database table: the review's F1 asks for a durable ``permission_requests`` row so a park or a
restart can show a pending request again. The state DB lives in ``SCIGENT_HOME`` (see above), and a
schema migration would make every install back up and upgrade for rows that are small and few. The
store is behind :class:`PermissionState`; a table can replace the file without touching the broker.

Answers are NEVER read back from the file: a pending request resolves only through the broker's API in
this process. The file keeps rows for display (a parked request is shown again on resume) and for audit.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Final, Literal, TypeAlias

logger = logging.getLogger(__name__)

STORE_FILE: Final = "permissions.json"
_VERSION: Final = 1
#: Terminal request rows kept for audit (newest first); pending / parked rows are always kept.
MAX_TERMINAL_REQUESTS: Final = 200
#: A stored tool-input value is clipped to this many characters (the live request keeps the full input).
MAX_STORED_VALUE_CHARS: Final = 2000

GrantScope: TypeAlias = Literal["node", "subtree"]
ContractScope: TypeAlias = Literal["session", "project"]
RequestStatus: TypeAlias = Literal["pending", "allowed", "denied", "timed_out", "parked", "cancelled"]
OPEN_STATUSES: Final = frozenset({"pending", "parked"})


class PermissionStateError(RuntimeError):
    """The store cannot be written (refused location, or an I/O failure)."""


@dataclass(frozen=True, slots=True)
class ToolGrant:
    """``holder`` may run ``tool`` (``"*"`` = any tool) without asking.

    ``scope="subtree"`` also covers every descendant of ``holder`` (spawn-time inheritance, no
    round-trip). ``granted_by`` is ``"user"`` or the granting ancestor's session id. A holder decides
    for its own descendants only when ``granted_by == "user"`` or ``redelegate`` (grants narrow at every
    level: a node never holds more than its parent granted)."""

    grant_id: str
    holder: str
    tool: str
    scope: GrantScope = "node"
    granted_by: str = "user"
    redelegate: bool = False
    granted_at: float = 0.0

    def matches(self, tool_name: str) -> bool:
        return self.tool == "*" or self.tool == tool_name

    @property
    def can_decide_for_children(self) -> bool:
        return self.granted_by == "user" or self.redelegate


@dataclass(frozen=True, slots=True)
class ContractRow:
    """A stored access contract (:mod:`scigent.workspace.access`); ``owner`` is a session or project id."""

    owner: str
    logical: str
    write: bool
    granted_at: float
    scope: ContractScope = "session"
    granted_by: Literal["user"] = "user"


@dataclass(frozen=True, slots=True)
class NarrowRow:
    """A spawn-time narrowing of a child's inherited contracts to ``logical`` (and below)."""

    session_id: str
    logical: str
    write: bool


@dataclass(slots=True)
class RequestRow:
    """One permission request as stored (durable F1 row)."""

    request_id: str
    session_id: str
    tool_name: str
    category: str
    chain: list[str]  # root .. session_id
    raised_at: float
    deadline_at: float
    routed_to: str  # "user" or the deciding ancestor's session id
    status: RequestStatus = "pending"
    agent_id: str | None = None
    tool_input: dict[str, Any] = field(default_factory=dict)
    scope: str | None = None
    answered_by: str | None = None
    reason: str = ""
    resolved_at: float | None = None
    user_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def clip_input(value: Any, limit: int = MAX_STORED_VALUE_CHARS) -> Any:
    """A JSON-safe, size-bounded, secret-redacted copy of a tool input (strings redacted with
    :func:`scigent.telemetry.redact.redact_secrets` and then clipped, depth bounded). Every copy that is
    persisted (``permissions.json``), published to the UI or shown to a deciding host goes through here."""
    from scigent.telemetry.redact import redact_secrets  # lazy: the telemetry package pulls in the kernel

    def _clip(v: Any, depth: int) -> Any:
        if depth > 4:
            return "..."
        if isinstance(v, str):
            v = redact_secrets(v).cleaned if v else v
            return v if len(v) <= limit else v[:limit] + f"... [{len(v) - limit} more chars]"
        if isinstance(v, bool) or v is None or isinstance(v, int | float):
            return v
        if isinstance(v, Mapping):
            return {str(k): _clip(x, depth + 1) for k, x in list(v.items())[:64]}
        if isinstance(v, list | tuple):
            return [_clip(x, depth + 1) for x in list(v)[:64]]
        return _clip(str(v), depth + 1)

    return _clip(value, 0)


def _scigent_home() -> Path:
    return Path(os.environ.get("SCIGENT_HOME") or Path.home() / ".scigent")


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return False
    return True


def default_store_path() -> Path:
    from scigent.runtime.autonomy import settings_dir

    return settings_dir() / STORE_FILE


class PermissionState:
    """The JSON-backed store. Thread-safe; reads are cached on the file's ``(mtime_ns, size)``."""

    def __init__(
        self, path: Path | None, *, scigent_home: Path | None = None, clock: Callable[[], float] = time.time
    ) -> None:
        self.path = Path(path) if path is not None else None
        self._clock = clock
        home = scigent_home if scigent_home is not None else _scigent_home()
        self.refused = self.path is not None and _inside(self.path.parent, home)
        if self.refused:
            logger.warning("permissions: refusing a permission store inside SCIGENT_HOME (%s)", self.path)
        self._lock = threading.RLock()
        self._stamp: tuple[int, int] | None = None
        self._doc: dict[str, Any] = self._empty()
        self._revision = 0

    @classmethod
    def memory(cls, *, clock: Callable[[], float] = time.time) -> PermissionState:
        """An in-memory store (tests, and a process with no usable settings directory)."""
        return cls(None, clock=clock)

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {"version": _VERSION, "grants": [], "contracts": [], "narrow": [], "requests": []}

    # -- io ----------------------------------------------------------------------------------------
    def _load(self) -> dict[str, Any]:
        if self.path is None:
            return self._doc
        if self.refused:
            return self._empty()
        try:
            st = self.path.stat()
        except FileNotFoundError:
            self._replace(None, self._empty())
            return self._doc
        except OSError:
            logger.warning("permissions: cannot stat %s", self.path, exc_info=True)
            return self._doc
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp == self._stamp:
            return self._doc
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("permissions: unreadable store %s; reading it as empty", self.path, exc_info=True)
            raw = {}
        doc = self._empty()
        if isinstance(raw, Mapping):
            for key in ("grants", "contracts", "narrow", "requests"):
                rows = raw.get(key)
                if isinstance(rows, list):
                    doc[key] = [r for r in rows if isinstance(r, Mapping)]
        self._replace(stamp, doc)
        return doc

    def _replace(self, stamp: tuple[int, int] | None, doc: dict[str, Any]) -> None:
        if doc != self._doc:
            self._revision += 1
        self._stamp, self._doc = stamp, doc

    @property
    def revision(self) -> int:
        """A counter bumped whenever the stored document changes (a write here or an edit of the file)."""
        with self._lock:
            self._load()
            return self._revision

    def _save(self, doc: dict[str, Any]) -> None:
        doc = {**doc, "requests": self._pruned(doc.get("requests", []))}
        self._revision += 1
        if self.path is None:
            self._doc = doc
            return
        if self.refused:
            raise PermissionStateError(f"refusing to write the permission store inside SCIGENT_HOME: {self.path}")
        payload = json.dumps(doc, indent=1, sort_keys=True) + "\n"
        tmp: str | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".permissions-", suffix=".tmp", dir=self.path.parent)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
            os.replace(tmp, self.path)
            tmp = None
        except OSError as exc:
            raise PermissionStateError(f"cannot write the permission store {self.path}: {exc}") from exc
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        self._stamp = None
        self._doc = doc

    @staticmethod
    def _pruned(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        open_rows = [r for r in rows if r.get("status") in OPEN_STATUSES]
        done = [r for r in rows if r.get("status") not in OPEN_STATUSES]
        done.sort(key=lambda r: float(r.get("resolved_at") or r.get("raised_at") or 0.0), reverse=True)
        return open_rows + done[:MAX_TERMINAL_REQUESTS]

    def _mutate(self, fn: Callable[[dict[str, Any]], Any]) -> Any:
        with self._lock:
            doc = self._load()
            doc = {k: (list(v) if isinstance(v, list) else v) for k, v in doc.items()}
            result = fn(doc)
            self._save(doc)
            return result

    # -- grants ------------------------------------------------------------------------------------
    def grants(self) -> list[ToolGrant]:
        with self._lock:
            rows = list(self._load()["grants"])
        out: list[ToolGrant] = []
        for r in rows:
            try:
                out.append(
                    ToolGrant(
                        grant_id=str(r["grant_id"]),
                        holder=str(r["holder"]),
                        tool=str(r["tool"]),
                        scope="subtree" if r.get("scope") == "subtree" else "node",
                        granted_by=str(r.get("granted_by") or "user"),
                        redelegate=bool(r.get("redelegate")),
                        granted_at=float(r.get("granted_at") or 0.0),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def grants_for(self, holders: Iterable[str]) -> list[ToolGrant]:
        wanted = set(holders)
        return [g for g in self.grants() if g.holder in wanted]

    def add_grant(
        self, holder: str, tool: str, *, scope: GrantScope = "node", granted_by: str = "user", redelegate: bool = False
    ) -> ToolGrant:
        if not holder or not tool:
            raise ValueError("a grant needs a holder and a tool")
        grant = ToolGrant(
            grant_id=uuid.uuid4().hex[:16],
            holder=holder,
            tool=tool,
            scope="subtree" if scope == "subtree" else "node",
            granted_by=granted_by or "user",
            redelegate=bool(redelegate),
            granted_at=self._clock(),
        )

        def _add(doc: dict[str, Any]) -> None:
            doc["grants"].append(asdict(grant))

        self._mutate(_add)
        return grant

    def remove_grants(self, *, holder: str | None = None, grant_id: str | None = None) -> int:
        def _rm(doc: dict[str, Any]) -> int:
            before = len(doc["grants"])
            doc["grants"] = [
                g
                for g in doc["grants"]
                if not (
                    (holder is None or g.get("holder") == holder)
                    and (grant_id is None or g.get("grant_id") == grant_id)
                )
            ]
            return before - len(doc["grants"])

        if holder is None and grant_id is None:
            raise ValueError("remove_grants needs a holder or a grant id")
        return int(self._mutate(_rm))

    # -- contracts ---------------------------------------------------------------------------------
    @staticmethod
    def _contract_key(r: Mapping[str, Any]) -> tuple[str, Any]:
        """``(scope, owner)`` of a stored contract row (a row from before scopes is a session row)."""
        return str(r.get("scope") or "session"), r.get("owner", r.get("session_id"))

    def contracts(self, scope: ContractScope = "session", owner: str | None = None) -> list[ContractRow]:
        """The user's contracts of ``scope``, for ``owner`` only when given."""
        with self._lock:
            rows = list(self._load()["contracts"])
        out: list[ContractRow] = []
        for r in rows:
            row_scope, row_owner = self._contract_key(r)
            if row_scope != scope or (owner is not None and row_owner != owner):
                continue
            if r.get("granted_by", "user") != "user":
                continue  # only the user grants contracts; anything else in the file is ignored
            try:
                granted_at = float(r.get("granted_at") or 0.0)
                out.append(ContractRow(str(row_owner), str(r["logical"]), bool(r.get("write")), granted_at, scope))
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def put_contract(self, row: ContractRow) -> None:
        def _put(doc: dict[str, Any]) -> None:
            doc["contracts"] = [
                c
                for c in doc["contracts"]
                if not (self._contract_key(c) == (row.scope, row.owner) and c.get("logical") == row.logical)
            ]
            doc["contracts"].append(asdict(row))

        self._mutate(_put)

    def remove_contract(self, scope: ContractScope, owner: str, logical: str) -> bool:
        def _rm(doc: dict[str, Any]) -> bool:
            before = len(doc["contracts"])
            doc["contracts"] = [
                c
                for c in doc["contracts"]
                if not (self._contract_key(c) == (scope, owner) and c.get("logical") == logical)
            ]
            return len(doc["contracts"]) != before

        return bool(self._mutate(_rm))

    def narrowing(self, session_id: str) -> list[NarrowRow] | None:
        """The child's spawn-time narrowing, or ``None`` when none was declared (inherit everything)."""
        with self._lock:
            rows = [r for r in self._load()["narrow"] if r.get("session_id") == session_id]
        if not rows:
            return None
        out: list[NarrowRow] = []
        for r in rows:
            logical = r.get("logical")
            if isinstance(logical, str) and logical:
                out.append(NarrowRow(session_id, logical, bool(r.get("write"))))
        return out

    def set_narrowing(self, session_id: str, rows: Iterable[NarrowRow]) -> None:
        new = [asdict(r) for r in rows]
        if not new:
            # An explicit empty narrowing means "inherit no contracts": keep a sentinel row.
            new = [{"session_id": session_id, "logical": "", "write": False}]

        def _set(doc: dict[str, Any]) -> None:
            doc["narrow"] = [r for r in doc["narrow"] if r.get("session_id") != session_id] + new

        self._mutate(_set)

    # -- requests ----------------------------------------------------------------------------------
    def put_request(self, row: RequestRow) -> None:
        stored = row.to_dict()
        stored["tool_input"] = clip_input(row.tool_input)

        def _put(doc: dict[str, Any]) -> None:
            doc["requests"] = [r for r in doc["requests"] if r.get("request_id") != row.request_id]
            doc["requests"].append(stored)

        self._mutate(_put)

    def requests(self, *, statuses: Iterable[str] | None = None) -> list[dict[str, Any]]:
        wanted = set(statuses) if statuses is not None else None
        with self._lock:
            rows = list(self._load()["requests"])
        return [dict(r) for r in rows if wanted is None or r.get("status") in wanted]

    def request(self, request_id: str) -> dict[str, Any] | None:
        for r in self.requests():
            if r.get("request_id") == request_id:
                return r
        return None

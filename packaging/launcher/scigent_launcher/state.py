"""Persistent launcher settings (``<config>/launcher.json``) and port selection.

The PostgreSQL port is sticky: the launcher reuses the last port (a running postmaster from an
earlier session can be adopted) and only moves when it is taken by someone else.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import socket
from dataclasses import asdict, dataclass
from pathlib import Path

log = logging.getLogger("scigent_launcher")

LOOPBACK = "127.0.0.1"
DEFAULT_PG_PORT = 55432  # deliberately not 5432: never collide with a user's own Postgres
DB_USER = "postgres"
DB_NAME = "scigent"
DEFAULT_UI = "qt"  # the native window is the only UI; "none" is the headless smoke (never saved)


@dataclass
class Settings:
    pg_port: int = DEFAULT_PG_PORT
    db_password: str = ""
    db_name: str = DB_NAME
    setup_done: bool = False  # first-run credential step completed or explicitly skipped
    worker_backend: str = ""  # "" = app default ("claude_code"); else SCIGENT_WORKER_BACKEND chosen at setup

    @classmethod
    def load(cls, path: Path) -> Settings:
        if not path.exists():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("ignoring unreadable %s: %s", path, exc)
            return cls()
        if raw.get("ui") not in (None, "qt"):
            # Files from launchers that had the browser UI may say "browser" (or "none").
            log.info("the browser UI was removed; Scigent now opens the desktop window")
        # Unknown keys (ui, ui_explicit, core_port from older launchers) are dropped on the next save().
        known = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
        return cls(**known)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2) + "\n", encoding="utf-8")
        if os.name == "posix":
            os.chmod(tmp, 0o600)  # holds the generated DB password
        os.replace(tmp, path)

    def ensure_password(self) -> bool:
        """Generate the local DB superuser password once. Returns True if newly generated."""
        if self.db_password:
            return False
        self.db_password = secrets.token_urlsafe(24)
        return True


def port_free(port: int, host: str = LOOPBACK) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if os.name != "nt":
            # Match what servers do so a port in TIME_WAIT from our last run still counts as free.
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


def pick_port(preferred: int, *, avoid: set[int] = frozenset(), search: int = 50) -> int:
    """``preferred`` if free, else the next free port in ``preferred+1 .. preferred+search``,
    else an OS-assigned ephemeral port."""
    for candidate in range(preferred, min(preferred + search, 65535) + 1):
        if candidate not in avoid and port_free(candidate):
            return candidate
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((LOOPBACK, 0))
        return s.getsockname()[1]

"""Prove a PostgreSQL bin dir works and has pgvector, on Linux, macOS and Windows.

    python packaging/postgres/selftest.py <PG_BIN_DIR>

Throwaway cluster in a temp dir: initdb, start on a free loopback port, CREATE EXTENSION vector,
one vector query, stop, delete. Standard library only (the installers run it before or without
the project's dependencies). Exit 0 and one "selftest ok" line on success.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

SQL = (
    "CREATE EXTENSION vector;"
    "SELECT 'pgvector ' || extversion FROM pg_extension WHERE extname = 'vector';"
    "SELECT '[1,2,3]'::vector <-> '[1,2,4]'::vector;"
)


def _tool(bindir: Path, name: str) -> str:
    found = shutil.which(name, path=str(bindir))
    if not found:
        sys.exit(f"selftest: {name} not found in {bindir}")
    return found


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main() -> int:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    bindir = Path(sys.argv[1])
    initdb, pg_ctl, psql = (_tool(bindir, n) for n in ("initdb", "pg_ctl", "psql"))
    tmp = Path(tempfile.mkdtemp(prefix="scigent-pgself-"))
    data, log, port = tmp / "data", tmp / "pg.log", _free_port()
    env = {**os.environ, "PGCONNECT_TIMEOUT": "5"}
    started = False
    try:
        subprocess.run(
            [initdb, "-D", str(data), "-U", "postgres", "--auth=trust", "--encoding=UTF8", "--no-locale",
             "--no-instructions"],
            check=True, capture_output=True, text=True,
        )  # fmt: skip
        opts = f"-c port={port} -c listen_addresses=127.0.0.1 -c unix_socket_directories="
        # No pipes: on Windows the server inherits them and run() would wait for it to exit. Its log is -l.
        subprocess.run([pg_ctl, "-D", str(data), "-l", str(log), "-w", "-o", opts, "start"], check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # fmt: skip
        started = True
        out = subprocess.run(
            [psql, "-X", "-h", "127.0.0.1", "-p", str(port), "-U", "postgres", "-d", "postgres", "-v",
             "ON_ERROR_STOP=1", "-qAt", "-c", SQL],
            check=True, capture_output=True, text=True, env=env,
        ).stdout.split()  # fmt: skip
        print(f"selftest ok: PostgreSQL in {bindir} runs, {' '.join(out[:2])} works")
        return 0
    except subprocess.CalledProcessError as exc:
        print(f"selftest FAILED: {' '.join(map(str, exc.cmd[:1]))}: {(exc.stderr or exc.stdout or '').strip()}",
              file=sys.stderr)  # fmt: skip
        if log.exists():
            print(log.read_text(errors="replace")[-2000:], file=sys.stderr)
        return 1
    finally:
        if started:
            subprocess.run([pg_ctl, "-D", str(data), "-m", "fast", "-w", "stop"], capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())

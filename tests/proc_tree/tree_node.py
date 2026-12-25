"""Helper process for the proc_tree tests (run as a script, not collected).

    tree_node.py OUT_DIR NAME DEPTH [--server] [--trigger FILE] [--new-group]

Writes ``OUT_DIR/NAME.pid`` (after ``--server`` setup), then (once ``--trigger`` FILE exists, if given) spawns
``NAME.1`` with DEPTH-1, and sleeps. ``--server`` first calls
``proc_tree.install_server_job()`` (and records the result in ``NAME.job``). ``--new-group`` starts
children in a new POSIX session.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[2]


def load_proc_tree():
    """Load proc_tree.py by path: it is stdlib-only, and importing the scigent package costs ~15 s."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "_proc_tree_under_test", REPO / "scigent" / "model" / "providers" / "proc_tree.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(module)
    return module


def _write(path: Path, text: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("name")
    ap.add_argument("depth", type=int)
    ap.add_argument("--server", action="store_true")
    ap.add_argument("--trigger")
    ap.add_argument("--new-group", action="store_true")
    a = ap.parse_args()
    out = Path(a.out)

    if a.server:
        proc_tree = load_proc_tree()
        ok = proc_tree.install_server_job()
        _write(out / f"{a.name}.job", "1" if ok else "0")

    _write(out / f"{a.name}.pid", str(os.getpid()))
    if a.depth > 0:
        if a.trigger:
            while not Path(a.trigger).exists():
                time.sleep(0.05)
        child_name = f"{a.name}.1"
        argv = [sys.executable, str(HERE), str(out), child_name, str(a.depth - 1)]
        kwargs = {"start_new_session": True} if a.new_group and os.name != "nt" else {}
        subprocess.Popen(argv, stdin=subprocess.DEVNULL, **kwargs)

    time.sleep(600)


if __name__ == "__main__":
    main()

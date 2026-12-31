"""Run a Python script with a guard installed before its first line (research POC).

The launcher owns the interpreter's command line, so a script cannot skip the guard:

1. run the static pre-run check (``static_check.py``) and stop on ``refused``
   (``needs_approval`` stops too unless ``--approve`` is given);
2. write a run config (pins, reach, log path) to a temp file;
3. start the chosen interpreter (any Python, e.g. a project's ``.venv``) as
   ``python -I -B -c <BOOTSTRAP> <config> [script args]``. ``-I`` ignores ``PYTHON*`` environment
   variables and the user's site-packages, so nothing outside the launcher can change what loads
   first (a venv's own site-packages still load); ``-B`` stops imports writing ``__pycache__``;
4. the bootstrap verifies the pins, installs the audit hook, then runs the script with
   ``runpy.run_path(..., run_name="__main__")`` so it behaves as if started directly.

The hook in this POC only records events (JSON lines) and calls ``decide()``, which allows
everything: the real guard (reach checks, backups, import policy) replaces ``decide()`` later.

Usage::

    python launch.py [--python PATH] [--read DIR]... [--write DIR]... [--log FILE]
                     [--approve] [--skip-static] script.py [script args...]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

import static_check

#: Runs inside the target interpreter before the script. Keep it dependency-free (stdlib only).
BOOTSTRAP = r'''
import hashlib, json, os, runpy, sys, threading

with open(sys.argv[1], encoding="utf-8") as f:
    CFG = json.load(f)

# 1. Pins: refuse to run anything that changed after the static check.
for path, digest in CFG["pins"].items():
    with open(path, "rb") as f:
        if hashlib.sha256(f.read()).hexdigest() != digest:
            sys.stderr.write(f"scigent guard: {path} changed after the pre-run check; refusing to run\n")
            sys.exit(126)

PINNED = {os.path.normcase(p) for p in CFG["pins"]}
SCRIPT_DIR = os.path.normcase(os.path.dirname(CFG["script"]))
WATCH = ("open", "os.", "shutil.", "import", "ctypes.", "subprocess.", "socket.", "sqlite3.", "mmap.",
         "winreg.", "_winapi.", "msvcrt.", "exec", "marshal.", "pickle.")

# The log handle is opened before the hook exists: writes to an open handle raise no audit events.
LOG = open(CFG["log"], "a", encoding="utf-8", buffering=1)
_busy = threading.local()


def _clean(value):
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, os.PathLike):
        return os.fspath(value)
    return type(value).__name__


def decide(event, args):
    """Placeholder policy: the real guard raises PermissionError here to refuse an operation."""
    return None


def _hook(event, args):
    if getattr(_busy, "on", False) or not event.startswith(WATCH):
        return
    _busy.on = True
    try:
        record = {"event": event, "args": [_clean(a) for a in args[:3]]}
        if event == "import" and len(args) > 1 and isinstance(args[1], str):
            f = os.path.normcase(args[1])
            if f.startswith(SCRIPT_DIR) and f not in PINNED:
                record["unpinned_local"] = True
        LOG.write(json.dumps(record) + "\n")
        decide(event, args)
    finally:
        _busy.on = False


sys.addaudithook(_hook)  # cannot be removed for the life of the process

# 2. Run the script as if it had been started directly.
sys.argv = [CFG["script"], *sys.argv[2:]]
sys.path.insert(0, os.path.dirname(CFG["script"]))
del f
runpy.run_path(CFG["script"], run_name="__main__")
'''


def summarize(log_path: Path) -> str:
    """A short summary of the recorded events."""
    counts: Counter[str] = Counter()
    writes: set[str] = set()
    unpinned: set[str] = set()
    for line in log_path.read_text(encoding="utf-8").splitlines():
        rec = json.loads(line)
        counts[rec["event"]] += 1
        args = rec["args"]
        if rec["event"] == "open" and len(args) > 1 and isinstance(args[0], str) and any(c in str(args[1] or "") for c in "wax+"):
            writes.add(args[0])
        if rec.get("unpinned_local"):
            unpinned.add(str(args[1]) if len(args) > 1 else "?")
    out = ["events: " + ", ".join(f"{k}={v}" for k, v in counts.most_common(12))]
    out += [f"opened for writing: {w}" for w in sorted(writes)]
    out += [f"UNPINNED local import: {u}" for u in sorted(unpinned)]
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--python", default=sys.executable, help="interpreter to run under, e.g. .venv/Scripts/python.exe")
    ap.add_argument("--read", action="append", default=[])
    ap.add_argument("--write", action="append", default=[])
    ap.add_argument("--allow-network", action="store_true")
    ap.add_argument("--log", help="event log (JSON lines); default: next to the script")
    ap.add_argument("--approve", action="store_true", help="run even when the check needs approval")
    ap.add_argument("--skip-static", action="store_true", help="POC only: run without the pre-run check")
    ap.add_argument("script")
    ap.add_argument("script_args", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)

    script = Path(args.script).resolve()
    if args.skip_static:
        pins = {str(script): __import__("hashlib").sha256(script.read_bytes()).hexdigest()}
    else:
        report = static_check.check(script, read=tuple(args.read), write=tuple(args.write),
                                    allow_network=args.allow_network, argv=(str(script), *args.script_args))
        if report.verdict != "ok":
            static_check._print(report)  # noqa: SLF001 - POC: reuse the CLI printer
            if report.verdict == "refused" or not args.approve:
                print(f"\nnot started: {report.verdict}", file=sys.stderr)
                return 2 if report.verdict == "refused" else 1
        pins = report.pins

    log = Path(args.log) if args.log else script.with_suffix(".guard.jsonl")
    log.write_text("", encoding="utf-8")
    cfg = {"script": str(script), "pins": pins, "log": str(log.resolve()),
           "reach": {"read": args.read, "write": args.write}}
    fd, cfg_path = tempfile.mkstemp(prefix="scigent-guard-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    try:
        code = subprocess.call([args.python, "-I", "-B", "-c", BOOTSTRAP, cfg_path, *args.script_args], cwd=script.parent)
    finally:
        os.unlink(cfg_path)
    print(f"\n[guard] exit {code}\n{summarize(log)}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())

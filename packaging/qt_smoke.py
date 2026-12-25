#!/usr/bin/env python3
"""Headless Qt smoke test for a built bundle (CI): FakeCore, no database, no models.

    <bundle python> -s -E packaging/qt_smoke.py --bundle-root <root> [--timeout 120]

Runs the launcher's real Qt path (``scigent_launcher.qt_shell.run_app``: splash, boot worker,
``create_application``, ``Bootstrap`` -> ``MainWindow``, supervision, reverse shutdown) with the
in-memory FakeCore under ``QT_QPA_PLATFORM=offscreen``. Proves the bundled PySide6 (plugins,
styles, fonts), the bundled ``scigent.platforms.qt`` package and the launcher agree. Exit 0 when the
main window (``MainWindow``, not the fallback) was created and the app shut down cleanly.
The full stack (PostgreSQL + migrations + RealCore) is covered by ``launch.py --ui-smoke``.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import threading
import time
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--bundle-root", type=Path, required=True)
    ap.add_argument("--timeout", type=float, default=120.0, help="hard limit in seconds")
    args = ap.parse_args()
    root = args.bundle_root.resolve()

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ["SCIGENT_QT_INSTANCE_KEY"] = f"scigent-qt-smoke-{os.getpid()}"
    if os.environ["QT_QPA_PLATFORM"] == "offscreen" and not os.environ.get("QT_QPA_FONTDIR"):
        for d in (
            os.path.join(os.environ.get("WINDIR", "C:/Windows"), "Fonts"),
            "/System/Library/Fonts",
            "/usr/share/fonts",
        ):
            if os.path.isdir(d):
                os.environ["QT_QPA_FONTDIR"] = d
                break
    app_dir = root / "app" if (root / "bundle.json").exists() else root
    sys.path.insert(0, str(root / "launcher") if (root / "launcher").is_dir() else str(root / "packaging" / "launcher"))
    sys.path.insert(0, str(app_dir))

    # Never hang CI: a watchdog exits hard if the event loop wedges.
    def watchdog() -> None:
        time.sleep(args.timeout)
        print(f"qt smoke: TIMEOUT after {args.timeout:.0f}s", file=sys.stderr, flush=True)
        os._exit(2)

    threading.Thread(target=watchdog, daemon=True).start()

    from scigent_launcher import qt_shell

    reason = qt_shell.preflight_for_app_dir(app_dir)
    if reason:
        print(f"qt smoke: preflight failed: {reason}", file=sys.stderr)
        return 1

    from scigent.platforms.qt.fake_core import FakeCore

    # A throwaway run dir (stop/focus request files): never left behind in the bundle or checkout.
    tmp = tempfile.TemporaryDirectory(prefix="qt-smoke-", dir=os.environ.get("RUNNER_TEMP") or None)
    run_dir = Path(tmp.name)
    calls: list[str] = []
    report = qt_shell.SmokeReport()
    started = time.monotonic()
    code = qt_shell.run_app(
        boot=lambda handle: (handle.status("Smoke: fake boot…"), calls.append("boot")),
        shutdown=lambda: calls.append("shutdown"),
        alive=lambda: None,
        stop_event=threading.Event(),
        stop_file=run_dir / "stop.request",
        focus_file=run_dir / "focus.request",
        options=qt_shell.QtOptions(smoke=True, smoke_linger_ms=1500, dialogs=False),
        core_factory=lambda: FakeCore(delay_scale=0.0, start_delay_s=0.0),
        report=report,
    )
    elapsed = time.monotonic() - started
    from PySide6 import __version__ as pyside_version
    from PySide6.QtWidgets import QApplication

    style = QApplication.style().name() if QApplication.instance() else "?"
    print(
        f"qt smoke: exit={code} window={report.window_class or '-'} calls={calls} "
        f"PySide6={pyside_version} platform={os.environ['QT_QPA_PLATFORM']} style={style} {elapsed:.1f}s",
        flush=True,
    )
    tmp.cleanup()
    if code != 0 or report.window_class != "MainWindow" or calls != ["boot", "shutdown"]:
        print("qt smoke: FAILED", file=sys.stderr)
        return 1
    print("qt smoke: passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())

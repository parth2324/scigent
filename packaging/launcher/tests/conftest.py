"""Launcher tests: ``python -m pytest packaging/launcher/tests`` (offscreen Qt; no Postgres, no models).

The Qt cases drive ``qt_shell.run_app`` with FakeCore and stub boot/shutdown callables, so the
thread model, supervision (stop.request, focus.request, signals, a dying component) and the
reverse shutdown are exercised without a database. They skip when PySide6 is not installed.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")  # before any Qt import
if os.environ.get("QT_QPA_PLATFORM") == "offscreen" and not os.environ.get("QT_QPA_FONTDIR"):
    for _d in (
        os.path.join(os.environ.get("WINDIR", "C:/Windows"), "Fonts"),
        "/System/Library/Fonts",
        "/usr/share/fonts",
    ):
        if os.path.isdir(_d):
            os.environ["QT_QPA_FONTDIR"] = _d
            break

LAUNCHER_DIR = Path(__file__).resolve().parent.parent
if str(LAUNCHER_DIR) not in sys.path:
    sys.path.insert(0, str(LAUNCHER_DIR))

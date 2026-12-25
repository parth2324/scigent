"""Native-style check of the flat variant (UI_POLISH §4.6): Windows only, ``windows11`` style.

Some Qt 6.7-6.9 builds paint partly-native results under ``windows11`` + QSS. Every variant rule sets
every box key to prevent that; this test proves it on the real platform plugin. It runs a subprocess
(``QT_QPA_PLATFORM=windows``; the in-process suite is pinned to ``offscreen``) with a 60 s timeout,
killing the process on any exit path. The window is never shown on screen (``WA_DontShowOnScreen``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native windows11 style check (Windows only)")

REPO = Path(__file__).resolve().parents[2]
TIMEOUT_S = 60

_PROBE = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QHBoxLayout, QStyleFactory, QToolButton, QWidget

app = QApplication(sys.argv[:1])
if "windows11" not in [k.lower() for k in QStyleFactory.keys()]:
    print(json.dumps({"skip": "no windows11 style: " + ", ".join(QStyleFactory.keys())}))
    sys.exit(0)
app.setStyle("windows11")
style_name = app.style().name()  # before the stylesheet wraps it in a proxy
from scigent.platforms.qt import chrome
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.rendering.theme import SHAPE

theme.apply_app_stylesheet(app, False)
t = theme.LIGHT
host = QWidget()
host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
pal = host.palette()
pal.setColor(QPalette.ColorRole.Window, QColor(t.window))
host.setPalette(pal)
host.setAutoFillBackground(True)
lay = QHBoxLayout(host)
lay.setContentsMargins(12, 12, 12, 12)
out = {}
buttons = {}
for variant in ("flat", "icon", "danger"):
    b = QToolButton()
    chrome.set_glyph(b, "close")
    chrome.set_variant(b, variant)
    b.setFixedSize(SHAPE.icon_button, SHAPE.icon_button)
    lay.addWidget(b)
    buttons[variant] = b
lay.addStretch(1)
host.resize(200, 60)
host.show()
app.processEvents()
img = host.grab().toImage()
dpr = img.devicePixelRatio()
bg = QColor(t.window)
for variant, b in buttons.items():
    s = b.iconSize()
    glyph = QRect(QPoint(0, 0), s)
    glyph.moveCenter(b.rect().center())
    glyph = glyph.adjusted(-2, -2, 2, 2).translated(b.pos())
    geo = b.geometry()
    stray = []
    for x in range(geo.left(), geo.right() + 1):
        for y in range(geo.top(), geo.bottom() + 1):
            if glyph.contains(x, y):
                continue
            c = img.pixelColor(round(x * dpr), round(y * dpr))
            if any(abs(p - q) > 3 for p, q in zip(c.getRgb()[:3], bg.getRgb()[:3])):
                stray.append([x, y, c.name()])
    out[variant] = stray[:12]
host.close()
print(json.dumps({"style": style_name, "stray": out}))
"""


def test_flat_variants_paint_nothing_but_the_glyph_under_windows11() -> None:
    env = dict(os.environ, QT_QPA_PLATFORM="windows", PYTHONIOENCODING="utf-8")
    env.pop("QT_SCALE_FACTOR", None)
    env.pop("SCIGENT_QT_NO_STYLESHEET", None)  # the probe needs the stylesheet
    proc = subprocess.Popen(  # noqa: S603 - our own interpreter and an inline probe
        [sys.executable, "-c", _PROBE, str(REPO)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=str(REPO),
    )
    try:
        stdout, stderr = proc.communicate(timeout=TIMEOUT_S)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == 0, stderr[-2000:]
    result = json.loads(stdout.strip().splitlines()[-1])
    if "skip" in result:
        pytest.skip(result["skip"])
    assert result["style"].lower() == "windows11"
    assert all(not stray for stray in result["stray"].values()), result["stray"]

"""Launcher branding: window icon and wordmark splash, loaded by path before ``scigent`` is importable."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
LAUNCHER_DIR = REPO / "packaging" / "launcher"
BRAND_ICONS = REPO / "branding" / "icons"
BRAND_SVG = REPO / "branding" / "svg"


def _fake_bundle(root: Path, *, sizes=(16, 32, 48, 256), wordmark: bool = True) -> Path:
    """A bundle dir with bundle.json and the §2.8 icons layout (a subset is enough)."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "bundle.json").write_text(json.dumps({"name": "Scigent"}), encoding="utf-8")
    png = root / "icons" / "png"
    png.mkdir(parents=True)
    for n in sizes:
        shutil.copy2(BRAND_ICONS / "png" / f"scigent-{n}.png", png / f"scigent-{n}.png")
    if wordmark:
        brand = root / "icons" / "brand"
        brand.mkdir()
        shutil.copy2(BRAND_SVG / "scigent-wordmark.svg", brand / "scigent-wordmark.svg")
    return root


def test_paths_resolve_bundle_and_dev_icon_locations(tmp_path):
    from scigent_launcher import paths

    root = _fake_bundle(tmp_path / "b")
    assert paths.icons_dir(root) == root / "icons"
    assert paths.brand_svg("wordmark", root) == root / "icons" / "brand" / "scigent-wordmark.svg"
    dev = tmp_path / "not-a-bundle"
    dev.mkdir()
    assert paths.icons_dir(dev) == REPO / "branding" / "icons"
    assert paths.brand_svg("mark", dev) == REPO / "branding" / "svg" / "scigent-mark.svg"


def test_bundle_build_layout_matches_launcher_lookup(tmp_path):
    """build_bundle.step_icons writes exactly what paths.icons_dir/brand_svg read."""
    sys.path.insert(0, str(REPO / "packaging"))
    try:
        import build_bundle
    finally:
        sys.path.remove(str(REPO / "packaging"))
    from scigent_launcher import paths

    out = tmp_path / "bundle"
    out.mkdir()
    (out / "bundle.json").write_text("{}", encoding="utf-8")
    icons = build_bundle.step_icons(out)
    assert icons == paths.icons_dir(out)
    for rel in (
        "scigent.ico",
        "scigent.icns",
        "scigent.png",
        "png/scigent-512.png",
        "hicolor/256x256/apps/scigent.png",
        "hicolor/scalable/apps/scigent.svg",
        "svg/scigent-tile.svg",
        "template/scigent-16Template.png",
        "brand/scigent-wordmark.svg",
    ):
        assert (icons / rel).is_file(), rel
    assert (icons / "scigent.png").read_bytes() == (BRAND_ICONS / "png" / "scigent-512.png").read_bytes()
    assert (icons / "scigent.ico").read_bytes() == (BRAND_ICONS / "scigent.ico").read_bytes()
    assert paths.brand_svg("wordmark", out).is_file()
    assert "currentColor" in paths.brand_svg("wordmark", out).read_text(encoding="utf-8")


pytest.importorskip("PySide6.QtWidgets", reason="the qt shell needs PySide6 (the `qt` extra)")


def test_bundle_icon_has_every_size_from_a_fake_bundle(qapp, tmp_path):
    from scigent_launcher import paths, qt_shell

    root = _fake_bundle(tmp_path / "b")
    icon = qt_shell._bundle_icon(paths.icons_dir(root))
    assert not icon.isNull()
    assert {s.width() for s in icon.availableSizes()} >= {16, 32, 48, 256}


def test_bundle_icon_is_silently_empty_when_missing(qapp, tmp_path):
    from scigent_launcher import qt_shell

    assert qt_shell._bundle_icon(tmp_path / "nowhere").isNull()


def _ink(img, color) -> int:
    """Pixels close to ``color`` in the middle band (where the wordmark/text sits)."""
    n = 0
    for y in range(60, 160, 2):
        for x in range(60, 360, 2):
            c = img.pixelColor(x, y)
            if (
                abs(c.red() - color.red()) + abs(c.green() - color.green()) + abs(c.blue() - color.blue()) < 60
                and c.alpha() > 200
            ):
                n += 1
    return n


def test_splash_paints_the_tinted_wordmark_on_a_rounded_card(qapp, tmp_path):
    from PySide6.QtGui import QPalette
    from scigent_launcher import paths, qt_shell

    root = _fake_bundle(tmp_path / "b")
    pm = qt_shell._splash_pixmap(paths.brand_svg("wordmark", root))
    assert (pm.width(), pm.height()) == qt_shell.SPLASH_SIZE
    img = pm.toImage()
    assert img.pixelColor(0, 0).alpha() == 0  # rounded corner, not the old square rect
    assert img.pixelColor(pm.width() // 2, 4).alpha() == 255  # card body
    text = qapp.palette().color(QPalette.ColorRole.WindowText)
    assert _ink(img, text) > 50  # the wordmark is drawn in WindowText


def test_splash_prefers_the_cached_app_splash(qapp, tmp_path):
    from PySide6.QtGui import QColor, QPixmap
    from scigent_launcher import qt_shell

    w, h = qt_shell.SPLASH_SIZE
    cached = tmp_path / "splash.png"
    big = QPixmap(w * 2, h * 2)
    big.fill(QColor(10, 200, 30))
    assert big.save(str(cached), "PNG")
    pm = qt_shell._splash_pixmap(tmp_path / "missing.svg", cached)
    assert pm.deviceIndependentSize().toSize().width() == w and pm.devicePixelRatio() == 2.0
    assert pm.toImage().pixelColor(5, 5) == QColor(10, 200, 30)
    wrong = QPixmap(100, 100)  # not splash-shaped: ignored
    wrong.fill(QColor(10, 200, 30))
    assert wrong.save(str(cached), "PNG")
    assert qt_shell._splash_pixmap(tmp_path / "missing.svg", cached).size().width() == w
    assert qt_shell._splash_pixmap(tmp_path / "missing.svg", tmp_path / "absent.png").size().width() == w


def test_splash_cache_is_off_without_a_logs_dir(qapp, tmp_path):
    from scigent_launcher import qt_shell

    assert qt_shell._splash_cache_path(qt_shell.QtOptions()) is None
    path = qt_shell._splash_cache_path(qt_shell.QtOptions(logs_dir=tmp_path))
    assert path is not None and path.name == qt_shell.SPLASH_CACHE_NAME


def test_splash_refresh_shows_and_caches_the_app_splash(qapp, tmp_path):
    pytest.importorskip("scigent.platforms.qt.shell.branding")
    from scigent_launcher import qt_shell

    cached = tmp_path / "cache" / "splash.png"
    splash = qt_shell._make_splash(tmp_path / "missing.svg")
    try:
        before = splash.pixmap().cacheKey()
        qt_shell._refresh_splash(splash, cached)
        assert splash.pixmap().cacheKey() != before
        assert cached.is_file()
        again = qt_shell._cached_splash(cached)
        assert again is not None and again.deviceIndependentSize().toSize().width() == qt_shell.SPLASH_SIZE[0]
    finally:
        splash.close()
        splash.deleteLater()


def test_splash_refresh_starts_the_busy_orbit_and_finish_stops_it(qapp, tmp_path, monkeypatch):
    """The pre-import splash is the cached still; once scigent imports, the live black hole orbits at busy
    speed until the splash hides (``splash.finish`` when the main window shows)."""
    pytest.importorskip("scigent.platforms.qt.shell.branding")
    from PySide6.QtCore import QCoreApplication, QElapsedTimer
    from scigent_launcher import qt_shell

    from scigent.platforms.qt.shell import branding, logo_orbit

    monkeypatch.setattr(logo_orbit.flash, "animations_enabled", lambda: True)
    splash = qt_shell._make_splash(tmp_path / "missing.svg")
    try:
        splash.show()
        qt_shell._refresh_splash(splash, None)
        anim = splash.findChild(branding.SplashAnimator)
        assert anim is not None and anim.running and anim.orbit.busy
        clock = QElapsedTimer()
        clock.start()
        while anim.frames < 2 and clock.elapsed() < 3000:
            QCoreApplication.processEvents()
        assert anim.frames >= 2
        splash.close()
        assert anim.stopped and not anim.running
    finally:
        splash.close()
        splash.deleteLater()


def test_splash_falls_back_to_text_without_the_wordmark(qapp, tmp_path):
    from PySide6.QtGui import QPalette
    from scigent_launcher import qt_shell

    pm = qt_shell._splash_pixmap(tmp_path / "missing.svg")
    text = qapp.palette().color(QPalette.ColorRole.WindowText)
    assert _ink(pm.toImage(), text) > 5  # bold "Scigent"
    splash = qt_shell._make_splash(tmp_path / "missing.svg")
    try:
        assert not splash.pixmap().isNull()
    finally:
        splash.close()
        splash.deleteLater()


def test_splash_and_icon_never_import_scigent(tmp_path):
    """The launcher brands itself before boot; importing ``scigent`` then would read a stale env."""
    root = _fake_bundle(tmp_path / "b")
    code = textwrap.dedent(
        """
        import sys
        from PySide6.QtWidgets import QApplication
        from scigent_launcher import paths, qt_shell
        app = QApplication([])
        icon = qt_shell._bundle_icon()
        splash = qt_shell._make_splash()
        assert not icon.isNull(), "icon"
        assert not splash.pixmap().isNull(), "splash"
        bad = sorted(m for m in sys.modules if m == "scigent" or m.startswith("scigent."))
        assert not bad, bad
        print("ok")
        """
    )
    env = dict(
        os.environ, QT_QPA_PLATFORM="offscreen", SCIGENT_LAUNCHER_BUNDLE_ROOT=str(root), PYTHONPATH=str(LAUNCHER_DIR)
    )
    res = subprocess.run(
        [sys.executable, "-c", code], env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=120
    )
    assert res.returncode == 0, res.stderr
    assert "ok" in res.stdout

"""In-app branding (UI_PHASE_B §2.7 / WS5): app icon, brand pixmaps, rail header wordmark, splash, About."""

from __future__ import annotations

from PySide6.QtCore import QEvent, QSize
from PySide6.QtGui import QColor, QImage, QPixmap
from PySide6.QtWidgets import QApplication, QWidget

from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.shell import branding, icons
from scigent.platforms.qt.shell.notifier import tray_icon
from scigent.platforms.qt.shell.session_rail import SessionRail


def _image(pixmap: QPixmap) -> QImage:
    return pixmap.toImage().convertToFormat(QImage.Format.Format_ARGB32)


def _off_colour_pixels(image: QImage, expected: QColor) -> list[tuple[int, int, str, int]]:
    """Pixels whose (un-premultiplied) RGB is not ``expected``; low-alpha pixels get a rounding allowance."""
    bad = []
    for y in range(image.height()):
        for x in range(image.width()):
            c = image.pixelColor(x, y)
            a = c.alpha()
            if a == 0:
                continue
            tol = 255 / a + 1
            if any(
                abs(v - e) > tol
                for v, e in zip((c.red(), c.green(), c.blue()), (expected.red(), expected.green(), expected.blue()))
            ):
                bad.append((x, y, c.name(), a))
    return bad


# ------------------------------------------------------------------------------------------ app icon
def test_app_icon_is_multi_size(qapp) -> None:
    sizes = {s.width() for s in icons.app_icon().availableSizes()}
    assert {16, 32, 48, 256} <= sizes


def test_app_icon_uses_the_brand_tile_not_the_monogram(qapp) -> None:
    image = _image(icons.app_icon().pixmap(QSize(64, 64)))
    assert image.size() == QSize(64, 64)
    centre = image.pixelColor(32, 32)
    assert centre.red() > centre.blue() + 30  # the gold black hole, not the old white S
    shadow = QColor(theme.LOGO_ORBIT_WARM[3])
    tile = image.pixelColor(9, 9)  # the tile: the logo's own near-black
    assert max(abs(u - v) for u, v in zip(tile.getRgb()[:3], shadow.getRgb()[:3])) <= 6
    assert image.pixelColor(0, 0).alpha() == 0  # rounded tile
    expected = next(path for size, path in _first_icon_dir_files() if size == 64)
    assert _max_diff(image, QImage(str(expected))) <= 2  # the shipped raster (premultiply rounding aside)
    assert _max_diff(image, _image(icons._monogram(64))) > 64  # noqa: SLF001


def _max_diff(a: QImage, b: QImage) -> int:
    """Worst channel difference in premultiplied space (a near-transparent pixel's un-premultiplied RGB is
    rounding noise: the pixmap round trip premultiplies, so alpha 2 keeps only ~7 levels of red)."""
    a = a.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    b = b.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    assert a.size() == b.size()
    worst = 0
    for y in range(a.height()):
        for x in range(a.width()):
            pa, pb = a.pixel(x, y), b.pixel(x, y)  # raw premultiplied ARGB words
            worst = max(worst, *(abs((pa >> s & 0xFF) - (pb >> s & 0xFF)) for s in (0, 8, 16, 24)))
    return worst


def _first_icon_dir_files():
    for directory in icons.icon_png_dirs():
        files = icons._sized_pngs(directory)  # noqa: SLF001
        if files:
            return files
    raise AssertionError("no icon PNGs found")


def test_monogram_radius_is_a_named_proportion() -> None:
    assert 0 < icons.MONOGRAM_RADIUS_RATIO < 0.5


def test_tray_icon_is_a_template_mask_on_macos(qapp) -> None:
    mac = tray_icon("darwin")
    assert not mac.isNull() and mac.isMask()
    other = tray_icon("win32")
    assert not other.isNull() and not other.isMask()


# --------------------------------------------------------------------------------------- brand pixmaps
def test_brand_svg_keeps_current_color() -> None:
    for name in ("mark", "wordmark", "logo"):
        assert b"currentColor" in branding.brand_svg(name)  # type: ignore[arg-type]


def test_brand_pixmap_keeps_the_viewbox_aspect(qapp) -> None:
    mark = branding.brand_pixmap("mark", height=100, dpr=1.0)
    assert mark.height() == 100 and abs(mark.width() - 100 * 288.27 / 273.96) <= 1
    word = branding.brand_pixmap("wordmark", height=40, dpr=2.0)
    assert word.devicePixelRatio() == 2.0 and word.height() == 80
    assert abs(word.width() / 2 - 40 * 1041.45 / 128.73) <= 1


def test_brand_pixmaps_carry_only_the_theme_colour(qapp) -> None:
    for dark in (False, True):
        t = theme.palette(dark)
        for name, role in (("mark", "accent"), ("wordmark", "text"), ("logo", "text")):
            colour = t.color(role)
            image = _image(branding.brand_pixmap(name, height=48, color=colour, dpr=1.0))  # type: ignore[arg-type]
            assert any(image.pixelColor(x, image.height() // 2).alpha() for x in range(image.width()))
            assert not _off_colour_pixels(image, colour), (name, dark)


def test_brand_pixmap_default_colours_follow_the_theme(qapp) -> None:
    t = theme.palette()
    mark = _image(branding.brand_pixmap("mark", height=48, dpr=1.0))
    assert not _off_colour_pixels(mark, t.color("accent"))
    word = _image(branding.brand_pixmap("wordmark", height=24, dpr=1.0))
    assert not _off_colour_pixels(word, t.color("text"))


def _warm_pixels(image: QImage) -> int:
    """Opaque-ish pixels with a gold cast (red clearly above blue): the lit black hole, not flat ink."""
    n = 0
    for y in range(0, image.height(), 2):
        for x in range(0, image.width(), 2):
            c = image.pixelColor(x, y)
            if c.alpha() > 0 and c.red() > c.blue() + 30:
                n += 1
    return n


# ------------------------------------------------------------------------------------- black hole
def test_black_hole_pixmap_is_the_cached_lit_still(qapp) -> None:
    from scigent.platforms.qt.shell import logo_orbit

    for dark in (False, True):
        pixmap = branding.black_hole_pixmap(64, dark=dark, dpr=1.0)
        assert pixmap.height() == 64 and pixmap.width() == round(64 * logo_orbit.mark_aspect())
        image = _image(pixmap)
        assert image.pixelColor(0, 0).alpha() == 0  # transparent around the S
        assert _warm_pixels(image) > 50  # gold, not the flat accent mark
        again = branding.black_hole_pixmap(64, dark=dark, dpr=1.0)
        assert again.cacheKey() != pixmap.cacheKey()  # a fresh pixmap (labels retint by key) ...
        assert _image(again) == image  # ... of the one cached frame
        frame = logo_orbit.render_orbit(pixmap.width(), 64, logo_orbit.STATIC_ANGLE, dark=dark, dpr=1.0)
        assert frame.convertToFormat(QImage.Format.Format_ARGB32) == image  # the canonical still pose
    small = branding.black_hole_pixmap(18, dark=False, dpr=1.0)  # below GAS_MIN_PX: the simple form
    assert small.height() == 18 and _warm_pixels(_image(small)) > 0


def test_lockup_is_mark_then_wordmark(qapp) -> None:
    lockup = branding.lockup_pixmap(48, 20, 10, dark=False, dpr=1.0)
    mark = branding.black_hole_pixmap(48, dark=False, dpr=1.0)
    word = branding.brand_pixmap("wordmark", height=20, dpr=1.0)
    assert lockup.height() == 48 and lockup.width() == mark.width() + 10 + word.width()
    image = _image(lockup)
    left = image.copy(0, 0, mark.width(), 48)
    assert _warm_pixels(left) > 20
    text = theme.palette(False).color("text")
    right = image.copy(mark.width() + 10, 0, word.width(), 48)
    assert not _off_colour_pixels(right, text)  # the wordmark in the text colour only


def test_no_watermark_api_remains() -> None:
    # user, 2026-12-23: both watermarks (chat empty state, session list) are removed
    assert not hasattr(branding, "watermark_pixmap")
    assert not any(name.startswith("WATERMARK") for name in vars(branding))


# ---------------------------------------------------------------------------------------- rail header
def test_no_brand_header_remains() -> None:
    # the rail header (shell/rail_header.py) shows the wordmark; the old mark + wordmark widget is gone
    assert not hasattr(branding, "BrandHeader")
    assert not any(name.startswith("HEADER_") for name in vars(branding))


def test_brand_image_matches_the_brand_pixmap(qapp) -> None:
    colour = theme.palette(False).color("text")
    image = branding.brand_image("wordmark", height_px=24, color=colour)
    pixmap = branding.brand_pixmap("wordmark", height=24, color=colour, dpr=1.0)
    assert image.size() == pixmap.size()
    assert image.convertToFormat(QImage.Format.Format_ARGB32) == _image(pixmap)


def test_rail_header_is_wordmark_plus_and_collapse_over_the_meter(qtbot, hub, fake_core) -> None:
    from scigent.platforms.qt.shell.rail_header import HEADER_ROW_H, RailHeader

    rail = SessionRail(fake_core, hub)
    qtbot.addWidget(rail)
    rail.resize(300, 500)
    rail.show()
    qtbot.waitExposed(rail)
    assert isinstance(rail.header, RailHeader)
    assert rail.header.height() == HEADER_ROW_H + rail.header.meter.height()  # the meter grows with its rows
    assert rail.header.geometry().bottom() < rail.view.geometry().top()
    assert rail.header.wordmark_shown()
    assert rail.header.meter.width() == rail.header.width()  # the meter has its own full-width row
    word = rail.header.wordmark.pixmap()
    assert not _off_colour_pixels(_image(word), theme.palette().color("text"))  # the text colour only
    plus, collapse = rail.header.new_session_button, rail.header.collapse_button
    assert plus.property("variant") == "icon" and plus.toolTip() == "New session (Ctrl+N)"
    assert collapse.property("variant") == "icon"
    assert not collapse.icon().isNull()
    assert collapse.text() == ""  # glyph only (the accessible name carries the label)
    assert collapse.accessibleName() == "Collapse session list"
    assert not hasattr(rail, "new_button")  # the "+ New" button and the search field are gone
    assert not hasattr(rail.header, "logo_button")  # the logo is no longer the new-session button
    rail.resize(150, 500)
    QApplication.processEvents()
    assert not rail.header.wordmark_shown()  # narrow: the wordmark gives way, the controls stay


def test_rail_header_wordmark_retints_on_palette_change(qtbot, hub, fake_core) -> None:
    from scigent.platforms.qt.shell.rail_header import RailHeader

    header = RailHeader(fake_core, hub)
    qtbot.addWidget(header)
    before = header.wordmark.pixmap().cacheKey()
    QApplication.sendEvent(header, QEvent(QEvent.Type.PaletteChange))  # what setPalette/scheme flips deliver
    assert header.wordmark.pixmap().cacheKey() != before


# ------------------------------------------------------------------------------------- splash / about
def test_splash_pixmap(qapp) -> None:
    for dark in (False, True):
        t = theme.palette(dark)
        assert branding.splash_pixmap(dark, 2.0).deviceIndependentSize().toSize() == QSize(420, 220)
        pixmap = branding.splash_pixmap(dark, 1.0)
        assert pixmap.size() == QSize(420, 220)
        image = _image(pixmap)
        assert image.pixelColor(0, 0).alpha() == 0  # rounded card corners
        assert image.pixelColor(30, 200) == t.color("window_base")
        colours = {image.pixel(x, y) for y in range(0, 220, 4) for x in range(0, 420, 4)}
        assert len(colours) > 3  # card, border, logo edges: not a flat fill
        logo_row = [image.pixelColor(x, 110 - theme.SHAPE.space_md) for x in range(420)]
        assert any(c.rgb() != t.color("window_base").rgb() for c in logo_row)
        assert _warm_pixels(image) > 100  # the full-detail black hole, not the flat logo


def test_splash_still_is_the_static_angle_frame(qapp) -> None:
    from scigent.platforms.qt.shell import logo_orbit

    still = _image(branding.splash_pixmap(False, 1.0))
    assert still == _image(branding.splash_pixmap(False, 1.0, angle=logo_orbit.STATIC_ANGLE))
    moved = _image(branding.splash_pixmap(False, 1.0, angle=logo_orbit.STATIC_ANGLE + 40))
    assert moved != still
    _card, origin, mark_w = branding._splash_card(False, 1.0)  # noqa: SLF001
    right = round(origin.x()) + mark_w  # only the mark changes: the card and the wordmark stay put
    assert moved.copy(right, 0, 420 - right, 220) == still.copy(right, 0, 420 - right, 220)
    assert moved.copy(0, 0, round(origin.x()), 220) == still.copy(0, 0, round(origin.x()), 220)


def test_splash_orbits_at_busy_speed_then_stops_when_hidden(qtbot, monkeypatch) -> None:
    from PySide6.QtWidgets import QSplashScreen

    from scigent.platforms.qt.shell import logo_orbit

    monkeypatch.setattr(logo_orbit.flash, "animations_enabled", lambda: True)
    splash = QSplashScreen(branding.splash_pixmap(False))
    qtbot.addWidget(splash)
    anim = branding.animate_splash(splash, dark=False)
    assert anim.parent() is splash and not anim.running  # not shown yet: paused
    splash.show()
    qtbot.waitExposed(splash)
    assert anim.running and anim.orbit.busy
    assert anim.orbit.target_speed() == 360.0 / logo_orbit.BUSY_PERIOD_S
    before, seen = splash.pixmap().cacheKey(), anim.frames
    qtbot.waitUntil(lambda: anim.frames >= seen + 2, timeout=3000)
    assert splash.pixmap().cacheKey() != before  # a new frame
    assert splash.pixmap().deviceIndependentSize().toSize() == QSize(420, 220)
    splash.close()  # what finish(window) does once the main window shows
    assert anim.stopped and not anim.orbit.running
    frames, key = anim.frames, splash.pixmap().cacheKey()
    splash.show()  # shown again (the launcher's "Stopping..." splash): stays still
    qtbot.waitExposed(splash)
    qtbot.wait(120)
    assert anim.frames == frames and splash.pixmap().cacheKey() == key and not anim.running
    splash.close()


def test_splash_is_still_under_reduced_motion(qtbot, monkeypatch) -> None:
    from PySide6.QtWidgets import QSplashScreen

    from scigent.platforms.qt.shell import logo_orbit

    monkeypatch.setattr(logo_orbit.flash, "animations_enabled", lambda: False)
    splash = QSplashScreen(branding.splash_pixmap(True))
    qtbot.addWidget(splash)
    anim = branding.animate_splash(splash, dark=True)
    splash.show()
    qtbot.waitExposed(splash)
    key = splash.pixmap().cacheKey()
    qtbot.wait(150)
    assert not anim.running and anim.frames == 0 and splash.pixmap().cacheKey() == key
    splash.close()


def test_app_splash_is_animated_and_freed_after_the_window_shows(qtbot, hub, monkeypatch) -> None:
    from scigent.platforms.qt import app as qt_app
    from scigent.platforms.qt.fake_core import FakeCore
    from scigent.platforms.qt.shell import logo_orbit

    monkeypatch.setattr(logo_orbit.flash, "animations_enabled", lambda: True)
    core = FakeCore(delay_scale=0, start_delay_s=0)
    boot = qt_app.Bootstrap(core, hub, window_factory=qt_app.FallbackWindow)
    splash = boot.splash
    anim = splash.findChild(branding.SplashAnimator)
    assert anim is not None
    gone: list[bool] = []
    splash.destroyed.connect(lambda: gone.append(True))
    with qtbot.waitSignal(boot.ready, timeout=8000) as blocker:
        boot.start()
    window = blocker.args[0]
    assert boot.splash is None
    qtbot.waitUntil(lambda: bool(gone), timeout=3000)  # the splash (and its animator) are deleted
    window.close()
    core.shutdown()


# ------------------------------------------------------------------------------------- app icons
def _mark_luminance(image: QImage, frame: QImage, ox: int, oy: int, bg: QColor) -> float:
    """Mean luminance of ``image`` (flattened on ``bg``) where ``frame`` (placed at ox, oy) is >= 50% opaque."""
    total, n = 0.0, 0
    for y in range(frame.height()):
        for x in range(frame.width()):
            if frame.pixelColor(x, y).alpha() < 128:
                continue
            c = image.pixelColor(ox + x, oy + y)
            a = c.alphaF()
            rgb = [v * a + b * (1 - a) for v, b in zip((c.red(), c.green(), c.blue()), bg.getRgb()[:3])]
            total += (0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]) / 255
            n += 1
    return total / n


def test_app_icon_is_a_true_frame_no_brighter_than_the_logo(qapp) -> None:
    """User: the taskbar logo "should be like a frame from the actual seq, it seems unusually brighter"."""
    from scigent.platforms.qt.shell import logo_orbit

    path = next(p for size, p in _first_icon_dir_files() if size == 128)
    icon = QImage(str(path)).convertToFormat(QImage.Format.Format_ARGB32)
    box = round(128 * (1 - 2 * 0.13))  # make_icons.PAD
    o = (128 - box) // 2
    frame = logo_orbit.render_orbit(box, box, logo_orbit.STATIC_ANGLE, dpr=1.0, scheme="warm")
    frame = frame.convertToFormat(QImage.Format.Format_ARGB32)
    shadow = QColor(theme.LOGO_ORBIT_WARM[3])
    ours = _mark_luminance(icon, frame, o, o, shadow)
    theirs = _mark_luminance(frame, frame, 0, 0, shadow)
    assert abs(ours - theirs) <= 0.03 * theirs  # the exact frame: no lift, glow or sharpening
    tile = icon.pixelColor(64, 6)  # the flat tile, no lift toward the gold, no rim
    assert max(abs(u - v) for u, v in zip(tile.getRgb()[:3], shadow.getRgb()[:3])) <= 2
    edge = icon.pixelColor(64, 1)  # near the top edge: no gold rim
    assert edge.red() - edge.blue() < 12


def test_about_dialog_icon_is_the_black_hole_lockup(qtbot) -> None:
    parent = QWidget()
    qtbot.addWidget(parent)
    box = branding.about_dialog(parent, "core ready")
    try:
        assert box.objectName() == "AboutBox"
        icon = box.iconPixmap()
        assert icon.deviceIndependentSize().height() == branding.ABOUT_LOGO_H
        assert _warm_pixels(_image(icon)) > 20
        assert "core ready" in box.informativeText()
        assert box.windowTitle() == "About Scigent"
    finally:
        box.close()

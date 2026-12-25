"""``chrome`` + the app stylesheet (UI_POLISH §4, UI_PHASE_B §2.1/§2.2), offscreen under Fusion.

Pixel probes: a flat/icon/danger button at rest paints nothing but its glyph; hover fills; primary
and chip bodies carry their fills; a Tab-focused button shows the ring and a mouse click leaves none;
``set_dimmed`` never disables; every glyph renders and the Disabled icon mode differs from Normal.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QPushButton,
    QStyleFactory,
    QToolButton,
    QWidget,
)

from scigent.platforms.qt import chrome
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.rendering.theme import SHAPE

TOL = 3


@pytest.fixture
def sheet(qapp) -> Iterator[theme.ThemePalette]:
    """The light app stylesheet under Fusion; the previous stylesheet and style come back afterwards."""
    app = QApplication.instance()
    before_sheet, before_style = app.styleSheet(), app.style().name()
    fusion = QStyleFactory.create("Fusion")
    app.setStyle(fusion)
    theme.apply_app_stylesheet(app, False)
    yield theme.LIGHT
    app.setStyleSheet(before_sheet)
    app.setStyle(QStyleFactory.create(before_style) or fusion)


def _close(a: QColor, b: QColor, tol: int = TOL) -> bool:
    return all(abs(x - y) <= tol for x, y in zip(a.getRgb()[:3], b.getRgb()[:3], strict=True))


def _host(qtbot, t: theme.ThemePalette, *buttons: QWidget) -> QWidget:
    host = QWidget()
    pal = host.palette()
    pal.setColor(QPalette.ColorRole.Window, QColor(t.window))
    host.setPalette(pal)
    host.setAutoFillBackground(True)
    lay = QHBoxLayout(host)
    lay.setContentsMargins(SHAPE.space_md, SHAPE.space_md, SHAPE.space_md, SHAPE.space_md)
    for b in buttons:
        lay.addWidget(b)
    lay.addStretch(1)
    qtbot.addWidget(host)
    host.resize(240, 64)
    host.show()
    qtbot.waitExposed(host)
    QApplication.processEvents()
    return host


def _icon_button(variant: str, glyph: str = "close", role: str = "muted") -> QToolButton:
    b = QToolButton()
    chrome.set_glyph(b, glyph, role=role)  # type: ignore[arg-type]
    chrome.set_variant(b, variant)
    b.setFixedSize(SHAPE.icon_button, SHAPE.icon_button)
    return b


def _grab(w: QWidget) -> QImage:
    w.repaint()
    QApplication.processEvents()
    return w.grab().toImage()


def _glyph_rect(b: QToolButton) -> QRect:
    s = b.iconSize()
    r = QRect(QPoint(0, 0), s)
    r.moveCenter(b.rect().center())
    return r.adjusted(-2, -2, 2, 2)  # antialiasing / centring slack


# ------------------------------------------------------------------------------- stylesheet text
def test_stylesheet_scopes_every_rule_by_property_and_sets_every_box_key() -> None:
    for t in (theme.LIGHT, theme.DARK):
        qss = theme.build_stylesheet(t)
        assert qss.startswith(theme.STYLESHEET_MARKER)
        for variant in theme.BUTTON_VARIANTS:
            head = f'QToolButton[variant="{variant}"], QPushButton[variant="{variant}"] {{'
            line = next(ln for ln in qss.splitlines() if ln.startswith(head))
            for key in ("background:", "border:", "border-radius:", "padding:", "margin: 3px", "outline: none"):
                assert key in line, (variant, key)
        assert '[variant="primary"][dimmed="true"]' in qss
        for w in ("QPlainTextEdit", "QLineEdit", "QTextEdit"):
            assert f'{w}[variant="bare"]' in qss
        assert 'QSplitter[paneGutter="true"]::handle { background: transparent; }' in qss
        assert 'QSplitter[paneGutter="true"]::handle:horizontal:hover' in qss
        for line in qss.splitlines()[1:]:  # nothing unscoped but QComboBox: other native widgets stay native
            combo = line.startswith(("QComboBox ", "QComboBox:", "QComboBox::", "QComboBoxPrivateContainer "))
            scoped = ("[variant=", "[paneGutter=", "[field=", "[flatTabs=", "[graphView=")
            assert combo or any(s in line for s in scoped), line


def test_combo_box_rules_set_every_box_key_and_a_chevron_file() -> None:
    for t in (theme.LIGHT, theme.DARK):
        lines = theme.build_stylesheet(t).splitlines()
        body = next(ln for ln in lines if ln.startswith("QComboBox {"))
        for key in ("background:", "border:", f"border-radius: {SHAPE.radius_input}px", "padding:", "margin:"):
            assert key in body, key
        assert theme._qss(t.surface) in body and theme._qss(t.hairline()) in body
        focus = next(ln for ln in lines if ln.startswith("QComboBox:focus"))
        assert theme._qss(t.accent) in focus
        arrow = next(ln for ln in lines if ln.startswith("QComboBox::down-arrow {"))
        path = arrow.split('url("', 1)[1].split('")', 1)[0]
        svg = Path(path).read_text(encoding="utf-8")
        assert svg.startswith("<svg") and QColor(t.muted).name() in svg
        view = next(ln for ln in lines if ln.startswith("QComboBox QAbstractItemView {"))
        assert f"border-radius: {SHAPE.radius_popup}px" in view
        selected = next(ln for ln in lines if ln.startswith("QComboBox QAbstractItemView::item:selected"))
        assert theme._qss(t.accent_fill) in selected and theme._qss(t.accent) in selected


def test_glyph_svg_matches_the_painted_glyph(qapp) -> None:
    svg = chrome.glyph_svg("expand", 24, QColor(theme.LIGHT.muted))
    img = QImage()
    assert img.loadFromData(svg.encode("utf-8"), "SVG")
    painted = chrome.render_glyph("expand", 24, QColor(theme.LIGHT.muted))
    ink = [(x, y) for x in range(24) for y in range(24) if painted.pixelColor(x, y).alpha() > 200]
    assert ink and all(img.pixelColor(x, y).alpha() > 100 for x, y in ink)
    assert chrome.glyph_svg_file("expand", 16, QColor(theme.LIGHT.muted)).endswith(".svg")


def test_apply_is_idempotent_and_honours_the_opt_out(qapp, monkeypatch) -> None:
    app = QApplication.instance()
    before = app.styleSheet()
    try:
        theme.apply_app_stylesheet(app, True)
        assert app.styleSheet() == theme.build_stylesheet(theme.DARK)
        theme.apply_app_stylesheet(app, True)
        assert app.styleSheet() == theme.build_stylesheet(theme.DARK)
        monkeypatch.setenv(theme.NO_STYLESHEET_ENV, "1")
        theme.apply_app_stylesheet(app, False)
        assert app.styleSheet() == ""
    finally:
        app.setStyleSheet(before)


# ------------------------------------------------------------------------------- combo box (pixels)
def test_combo_box_has_no_native_frame_at_rest(qtbot, sheet) -> None:
    """Outside its rounded rect a combo box paints nothing (the parent background shows); inside, the
    surface fill; the edge midpoints carry the hairline, not a native bevel."""
    combo = QComboBox()
    combo.addItems(["claude-opus-5-5", "claude-sonnet-5"])
    combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # at rest: no focus border
    combo.setFixedWidth(200)
    host = _host(qtbot, sheet, combo)
    img = _grab(host)
    bg, surface = QColor(sheet.window), QColor(sheet.surface)
    g = combo.geometry()
    for x, y in ((g.left(), g.top()), (g.right(), g.top()), (g.left(), g.bottom()), (g.right(), g.bottom())):
        assert _close(img.pixelColor(x, y), bg), ((x, y), img.pixelColor(x, y).name())
    for x, y in ((g.left() + 1, g.top() + 1), (g.right() - 1, g.bottom() - 1)):  # still outside the arc
        assert _close(img.pixelColor(x, y), bg), ((x, y), img.pixelColor(x, y).name())
    assert _close(img.pixelColor(g.right() - SHAPE.combo_drop - 2, g.center().y()), surface)  # past the text
    assert not _close(img.pixelColor(g.center().x(), g.top()), surface, 0)  # the hairline


def test_combo_popup_is_rounded_with_a_styled_delegate(qtbot, sheet) -> None:
    combo = QComboBox()
    combo.addItems(["a", "b"])
    host = _host(qtbot, sheet, combo)
    combo.showPopup()
    QApplication.processEvents()
    try:
        container = combo.view().parentWidget()
        assert container.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert type(combo.itemDelegate()).__name__ == "QStyledItemDelegate"
    finally:
        combo.hidePopup()
    assert host is not None


# ------------------------------------------------------------------------------- variants (pixels)
@pytest.mark.parametrize("variant", ["flat", "icon", "danger"])
def test_quiet_variants_are_transparent_at_rest(qtbot, sheet, variant: str) -> None:
    b = _icon_button(variant)
    host = _host(qtbot, sheet, b)
    img = _grab(host)
    bg = QColor(sheet.window)
    geo, glyph = b.geometry(), _glyph_rect(b).translated(b.pos())
    stray = [
        (x, y)
        for x in range(geo.left(), geo.right() + 1)
        for y in range(geo.top(), geo.bottom() + 1)
        if not glyph.contains(x, y) and not _close(img.pixelColor(x, y), bg)
    ]
    assert not stray, (variant, stray[:8])


@pytest.mark.parametrize("variant", ["flat", "icon", "danger"])
def test_hover_shows_a_soft_fill(qtbot, sheet, variant: str) -> None:
    b = _icon_button(variant)
    host = _host(qtbot, sheet, b)
    probe = b.pos() + QPoint(SHAPE.button_margin + 3, b.height() // 2)
    rest = _grab(host).pixelColor(probe)
    b.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
    hovered = _grab(host).pixelColor(probe)
    assert _close(rest, QColor(sheet.window)) and not _close(hovered, rest, 0), (variant, hovered.name())


def test_primary_and_chip_bodies_carry_their_fills(qtbot, sheet) -> None:
    primary = _icon_button("primary", "send", "on_accent")
    primary.setFixedSize(SHAPE.primary_widget, SHAPE.primary_widget)
    chip = QToolButton()
    chip.setText("results.csv")
    chrome.set_variant(chip, "chip")
    host = _host(qtbot, sheet, primary, chip)
    img = _grab(host)
    m = SHAPE.button_margin
    body = primary.pos() + QPoint(m + 4, primary.height() // 2)
    assert _close(img.pixelColor(body), QColor(sheet.accent))
    assert _close(img.pixelColor(primary.pos() + QPoint(1, 1)), QColor(sheet.window))  # ring margin stays clear
    assert _close(img.pixelColor(chip.pos() + QPoint(chip.width() // 2, m + 2)), QColor(sheet.accent_fill))


def test_dimmed_primary_stays_enabled_clickable_and_paints_faded(qtbot, sheet) -> None:
    b = _icon_button("primary", "send", "on_accent")
    b.setFixedSize(SHAPE.primary_widget, SHAPE.primary_widget)
    host = _host(qtbot, sheet, b)
    probe = b.pos() + QPoint(SHAPE.button_margin + 4, b.height() // 2)
    lit = _grab(host).pixelColor(probe)
    chrome.set_dimmed(b, True)
    assert b.isEnabled() and b.property("dimmed") is True
    dim = _grab(host).pixelColor(probe)
    assert not _close(dim, lit) and not _close(dim, QColor(sheet.window))
    with qtbot.waitSignal(b.clicked, timeout=1000):
        qtbot.mouseClick(b, Qt.MouseButton.LeftButton)
    chrome.set_dimmed(b, False)
    assert _close(_grab(host).pixelColor(probe), lit)


def test_set_variant_rejects_unknown_names_and_marks_the_property(qapp) -> None:
    b = QPushButton("x")
    with pytest.raises(ValueError):
        chrome.set_variant(b, "fancy")
    chrome.set_variant(b, "flat")
    assert b.property("variant") == "flat" and isinstance(chrome.install_focus_ring(b, 1), chrome.FocusRing)
    assert chrome.install_focus_ring(b, 8) is chrome.install_focus_ring(b, 8)  # idempotent
    assert chrome.VARIANTS == {"flat", "icon", "primary", "chip", "danger", "bare"}


def test_style_primary_button_is_a_shim_over_the_variant(qtbot) -> None:
    b = QPushButton("Send")
    qtbot.addWidget(b)
    theme.style_primary_button(b)
    assert b.property("variant") == "primary"
    assert not hasattr(theme, "_FlatPrimaryPainter")


# ----------------------------------------------------------------------------------- focus ring
def test_focus_ring_shows_for_keyboard_focus_only(qtbot, sheet) -> None:
    a, b = _icon_button("icon"), _icon_button("flat", "plus")
    for w in (a, b):
        w.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    host = _host(qtbot, sheet, a, b)
    host.activateWindow()
    qtbot.waitUntil(host.isActiveWindow, timeout=2000)
    ring = chrome.install_focus_ring(a, SHAPE.radius_button)
    b.setFocus(Qt.FocusReason.OtherFocusReason)  # activation may have focused ``a`` already
    qtbot.waitUntil(b.hasFocus, timeout=2000)
    assert not ring.isVisible()  # window activation is not keyboard navigation
    a.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(a.hasFocus, timeout=2000)
    assert ring.isVisible() and ring.geometry() == a.rect()
    edge = a.pos() + QPoint(0, a.height() // 2)
    assert not _close(_grab(host).pixelColor(edge + QPoint(1, 0)), QColor(sheet.window))  # ring ink
    b.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(b.hasFocus, timeout=2000)
    assert not ring.isVisible()
    qtbot.mouseClick(a, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(a.hasFocus, timeout=2000)
    assert not ring.isVisible()  # a mouse click never leaves a ring behind
    a.clearFocus()
    a.setFocus(Qt.FocusReason.BacktabFocusReason)
    assert ring.isVisible()
    qtbot.mousePress(a, Qt.MouseButton.LeftButton)
    assert not ring.isVisible()
    qtbot.mouseRelease(a, Qt.MouseButton.LeftButton)


def _popup_round_trip(qtbot, popup: QWidget, inner: QWidget) -> None:
    popup.show()
    inner.setFocus(Qt.FocusReason.PopupFocusReason)
    qtbot.waitUntil(inner.hasFocus, timeout=2000)
    popup.hide()


def test_focus_ring_comes_back_after_a_popover_round_trip(qtbot, sheet) -> None:
    """A pop-over hands focus back with PopupFocusReason: the ring returns only if it was showing."""
    a, b = _icon_button("icon"), _icon_button("flat", "plus")
    for w in (a, b):
        w.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    host = _host(qtbot, sheet, a, b)
    host.activateWindow()
    qtbot.waitUntil(host.isActiveWindow, timeout=2000)
    ring = chrome.install_focus_ring(a, SHAPE.radius_button)
    popup = QWidget(host, Qt.WindowType.Popup)
    inner = QPushButton("row", popup)
    inner.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    popup.resize(80, 40)
    b.setFocus(Qt.FocusReason.OtherFocusReason)  # activation may have focused ``a`` already
    qtbot.waitUntil(b.hasFocus, timeout=2000)

    a.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(ring.isVisible, timeout=2000)
    _popup_round_trip(qtbot, popup, inner)
    qtbot.waitUntil(a.hasFocus, timeout=2000)
    qtbot.waitUntil(ring.isVisible, timeout=2000)  # keyboard focus survives the pop-over

    qtbot.mousePress(a, Qt.MouseButton.LeftButton)  # a mouse press forgets it
    qtbot.mouseRelease(a, Qt.MouseButton.LeftButton)
    assert not ring.isVisible()
    _popup_round_trip(qtbot, popup, inner)
    qtbot.waitUntil(a.hasFocus, timeout=2000)
    qtbot.wait(20)
    assert not ring.isVisible()

    host.activateWindow()  # offscreen, a closed popup may leave no active window behind
    qtbot.waitUntil(host.isActiveWindow, timeout=2000)
    b.setFocus(Qt.FocusReason.OtherFocusReason)
    qtbot.waitUntil(b.hasFocus, timeout=2000)
    a.setFocus(Qt.FocusReason.TabFocusReason)  # ring on, then focus moves on by Tab: no memory left
    qtbot.waitUntil(ring.isVisible, timeout=2000)
    b.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(b.hasFocus, timeout=2000)
    a.setFocus(Qt.FocusReason.PopupFocusReason)
    qtbot.waitUntil(a.hasFocus, timeout=2000)
    assert not ring.isVisible()


# --------------------------------------------------------------------------------------- glyphs
def test_every_glyph_renders_non_empty_ink(qapp) -> None:
    ink = QColor(theme.LIGHT.text)
    for name in sorted(chrome.GLYPH_NAMES):
        path = chrome.glyph_path(name, 18)
        assert not path.isEmpty() and QRectF(0, 0, 18, 18).adjusted(-0.5, -0.5, 0.5, 0.5).contains(
            path.boundingRect()
        ), name
        img = chrome.render_glyph(name, 18, ink, dpr=2.0)
        assert (img.width(), img.height(), img.devicePixelRatio()) == (36, 36, 2.0)
        assert any(img.pixelColor(x, y).alpha() > 0 for x in range(36) for y in range(36)), name
    with pytest.raises(ValueError):
        chrome.glyph_path("nope", 18)


def test_drawer_toolbar_glyphs_are_their_own_shapes(qapp) -> None:
    """The panel-toolbar glyphs (history, export, fit, minus, tree) exist and do not repeat
    the look-alike they replace (copy, send, maximize, a text "−", view_graph). ``minus`` is
    ``plus``'s bar alone: same weight, so the zoom pair matches."""
    stand_ins = {
        "history": "copy",
        "export": "send",
        "fit": "maximize",
        "minus": "plus",
        "tree": "view_graph",
    }
    assert set(stand_ins) <= chrome.GLYPH_NAMES
    ink = QColor(theme.LIGHT.text)
    for name, old in stand_ins.items():
        new_img, old_img = chrome.render_glyph(name, 18, ink, dpr=2.0), chrome.render_glyph(old, 18, ink, dpr=2.0)
        assert new_img != old_img, name
    minus, plus = chrome.glyph_path("minus", 24).boundingRect(), chrome.glyph_path("plus", 24).boundingRect()
    assert abs(minus.width() - plus.width()) < 0.01 and abs(minus.height() - chrome._LINE) < 0.01


def test_glyph_icons_carry_1x_2x_and_a_distinct_disabled_mode(qapp) -> None:
    for role in ("muted", "text", "accent", "on_accent", "danger"):
        for name in sorted(chrome.GLYPH_NAMES):
            icon = chrome.glyph_icon(name, role=role, size=18)  # type: ignore[arg-type]
            for dpr in (1.0, 2.0):
                normal = icon.pixmap(QSize(18, 18), dpr, QIcon.Mode.Normal).toImage()
                disabled = icon.pixmap(QSize(18, 18), dpr, QIcon.Mode.Disabled).toImage()
                assert normal.width() == round(18 * dpr), (name, role, dpr)
                assert normal != disabled, (name, role, dpr)
    with pytest.raises(ValueError):
        chrome.glyph_icon("send", role="loud")  # type: ignore[arg-type]


def test_set_glyph_retints_on_a_scheme_change(qtbot) -> None:
    b = QToolButton()
    qtbot.addWidget(b)
    chrome.set_glyph(b, "close")
    before = b.icon().pixmap(18, 18).toImage()
    theme.set_scheme_override("dark")
    try:
        QApplication.sendEvent(b, _palette_event())
        after = b.icon().pixmap(18, 18).toImage()
        assert before != after and b.iconSize() == QSize(SHAPE.glyph, SHAPE.glyph)
    finally:
        theme.set_scheme_override("system")


def _palette_event():
    from PySide6.QtCore import QEvent

    return QEvent(QEvent.Type.ApplicationPaletteChange)


# ------------------------------------------------------------------------------- rounded cards
def test_paint_rounded_card_stays_inside_its_rect(qapp) -> None:
    img = QImage(40, 30, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    fill, border = QColor(theme.LIGHT.surface), QColor(theme.LIGHT.accent)
    p = QPainter(img)
    chrome.paint_rounded_card(
        p, QRectF(0, 0, 40, 30), fill=fill, border=border, width=SHAPE.border_active, radius=SHAPE.radius_pane
    )
    assert not p.testRenderHint(QPainter.RenderHint.Antialiasing)  # the painter state is restored
    p.end()
    assert img.pixelColor(0, 0).alpha() == 0  # the corner arc leaves the corner empty
    assert _close(img.pixelColor(20, 15), fill)
    assert _close(img.pixelColor(20, 0), border)  # the snapped 2 px border lands on the edge
    assert theme.snap_px(SHAPE.border_active, 1.0) == 2.0

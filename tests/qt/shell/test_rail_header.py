"""Rail header (UI_SHELL_D §3.4): wordmark, "+" new session, collapse; the all-provider usage meter below; find bar."""

from __future__ import annotations

import time

import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QWidget

from scigent.platforms.qt.contracts import CoreStatus, PlanUsage, PlanUsageWindow, ProviderUsage, TurnStatus
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.shell import rail_header
from scigent.platforms.qt.shell.rail_header import RailHeader, UsageMeter, usage_level
from scigent.platforms.qt.shell.session_find import SessionFindBar


def _usage(five: float, week: float | None = None, *, resets: float | None = None) -> PlanUsage:
    windows = [PlanUsageWindow("five_hour", "5-hour", five, resets)]
    if week is not None:
        windows.append(PlanUsageWindow("seven_day", "Weekly", week, resets))
    return PlanUsage(tuple(windows), observed_at=time.time())


@pytest.fixture
def header(qtbot, fake_core, hub) -> RailHeader:
    h = RailHeader(fake_core, hub)
    qtbot.addWidget(h)
    h.resize(320, h.sizeHint().height())
    h.show()
    qtbot.waitExposed(h)
    return h


# ------------------------------------------------------------------------------------------ levels
@pytest.mark.parametrize(
    ("u", "level"), [(0.0, "ok"), (0.79, "ok"), (0.80, "soft"), (0.94, "soft"), (0.95, "hard"), (1.3, "hard")]
)
def test_usage_level_boundaries(u: float, level: str) -> None:
    assert usage_level(u) == level


# ----------------------------------------------------------------------------------------- layout
def _geo(w: QWidget, header: RailHeader) -> QRect:
    return QRect(w.mapTo(header, QPoint(0, 0)), w.size())


def test_header_is_wordmark_plus_collapse_over_a_full_width_meter(qtbot, header: RailHeader) -> None:
    word, meter = header.wordmark, header.meter
    plus, collapse = header.new_session_button, header.collapse_button
    header.meter.set_providers(())
    assert header.height() == rail_header.HEADER_H == rail_header.HEADER_ROW_H + rail_header.METER_H
    assert word.isVisible() and word.objectName() == "RailWordmark"
    assert word.pixmap().deviceIndependentSize().height() == rail_header.WORDMARK_H
    g_word, g_plus, g_coll, g_meter = (_geo(w, header) for w in (word, plus, collapse, meter))
    assert g_word.left() <= theme.SHAPE.space_xs  # at the left
    assert g_plus.left() > g_word.right()
    assert g_coll.left() > g_plus.right()
    assert g_coll.right() == header.width() - 1  # right-aligned
    row1_mid = rail_header.HEADER_ROW_H / 2
    for g in (g_word, g_plus, g_coll):
        assert abs(g.center().y() + 0.5 - row1_mid) <= 1  # one centred first row
    assert g_meter.top() >= max(g_word.bottom(), g_plus.bottom(), g_coll.bottom())  # the meter is BELOW
    assert g_meter.left() == 0 and g_meter.width() == header.width()  # and spans the full width
    assert g_meter.height() == rail_header.METER_H
    header.meter.set_providers(
        tuple(ProviderUsage(k, k.title(), k[:1].upper(), (), 1, 1) for k in ("claude", "openai", "deepseek"))
    )
    assert header.meter.height() == rail_header.meter_height(3)  # the header grows with the rows
    assert header.height() == rail_header.HEADER_ROW_H + rail_header.meter_height(3)
    assert header.minimumSizeHint().height() == header.height()


def test_plus_is_a_borderless_new_session_button(qtbot, header: RailHeader) -> None:
    plus = header.new_session_button
    assert plus.objectName() == "NewSessionButton"
    assert plus.property("variant") == "icon"  # borderless until hovered
    assert plus.property("scigentGlyph").startswith("plus|")
    assert not plus.icon().isNull() and plus.text() == ""
    assert plus.toolTip() == "New session (Ctrl+N)"
    assert plus.accessibleName() == "New session"
    with qtbot.waitSignal(header.newSessionRequested, timeout=1000):
        qtbot.mouseClick(plus, Qt.MouseButton.LeftButton)
    assert not hasattr(rail_header, "LogoButton")


def test_icon_buttons_keep_the_icon_button_size_under_the_app_stylesheet(qtbot, fake_core, hub) -> None:
    host = QWidget()
    qtbot.addWidget(host)
    host.setStyleSheet(theme.build_stylesheet(theme.palette()))  # the app's sheet pads tool buttons
    h = RailHeader(fake_core, hub, host)
    h.resize(320, rail_header.HEADER_H)
    QApplication.processEvents()
    host.show()
    qtbot.waitExposed(host)
    size = (theme.SHAPE.icon_button, theme.SHAPE.icon_button)
    assert (h.collapse_button.width(), h.collapse_button.height()) == size  # was 31 px under the sheet
    assert (h.new_session_button.width(), h.new_session_button.height()) == size


def test_header_narrows_by_hiding_the_wordmark_the_meter_follows_the_width(qtbot, header: RailHeader) -> None:
    assert header.meter.width() == header.width() == 320
    assert header.wordmark_shown()
    minimum = header.minimumSizeHint().width()
    assert minimum < 100  # never forces the rail wide
    header.resize(minimum, header.height())
    QApplication.processEvents()
    assert not header.wordmark_shown()
    assert header.meter.width() == minimum >= rail_header.METER_MIN_W
    assert _geo(header.collapse_button, header).right() <= header.width()
    header.resize(320, header.height())
    QApplication.processEvents()
    assert header.wordmark_shown()


def test_collapse_button_in_the_header(qtbot, header: RailHeader) -> None:
    btn = header.collapse_button
    assert btn.objectName() == "CollapseRailButton"
    assert btn.property("variant") == "icon" and not btn.icon().isNull() and btn.text() == ""
    assert btn.toolTip() == "Hide the session list (Ctrl+B)"
    with qtbot.waitSignal(header.collapseRequested, timeout=1000):
        qtbot.mouseClick(btn, Qt.MouseButton.LeftButton)


def test_header_has_no_animated_logo(qtbot, header: RailHeader) -> None:
    from scigent.platforms.qt.shell.logo_orbit import OrbitMark

    assert header.findChildren(OrbitMark) == []  # the S moved behind the session list


# ------------------------------------------------------------------------------------------ meter
def _providers(five: float = 0.42, week: float = 0.18) -> tuple[ProviderUsage, ...]:
    return (
        ProviderUsage("claude", "Claude", "C", _usage(five, week).windows, 1_240_000, 9_000_000),
        ProviderUsage("openai", "OpenAI", "O", (), 312_000, 900_000),
        ProviderUsage("deepseek", "DeepSeek", "D", (), 2_450_000, 5_000_000),
    )


def _meter(qtbot, providers=(), width: int = 300) -> UsageMeter:
    meter = UsageMeter()
    qtbot.addWidget(meter)
    meter.set_providers(providers)
    meter.resize(width, meter.height())
    return meter


def test_meter_uses_the_shared_token_formatter() -> None:
    """One home for compact token figures (``rendering.tokens``); rail_header only re-exports it."""
    from scigent.platforms.qt.rendering import tokens

    assert rail_header.format_tokens is tokens.format_tokens
    assert rail_header.format_tokens(999_999) == "1M"  # never "1000k" on the meter


def test_meter_tooltip_lists_every_row(qtbot) -> None:
    meter = UsageMeter()
    qtbot.addWidget(meter)
    assert meter.tooltip_text() == "No usage data yet" == meter.toolTip()
    assert meter.levels() == ()
    soon = time.time() + 2 * 3600
    later = time.time() + 3 * 86_400
    windows = (
        PlanUsageWindow("five_hour", "5-hour", 0.42, soon),
        PlanUsageWindow("seven_day", "Weekly", 0.18, later, status="allowed_warning"),
    )
    meter.set_providers(
        (
            ProviderUsage("claude", "Claude", "C", windows, 1_240_000),
            ProviderUsage("openai", "OpenAI", "O", (), 312_000),
            ProviderUsage("grok", "Grok", "G", (), 0, 0),  # configured, never used: no row, not listed
        )
    )
    lines = meter.tooltip_text().splitlines()
    assert lines[0] == "Claude  · 1.2M tokens today"
    assert lines[1] == f"  5-hour  42%  · resets {time.strftime('%H:%M', time.localtime(soon))}"
    assert lines[2].startswith(f"  Weekly  18%  · resets {time.strftime('%a %H:%M', time.localtime(later))}")
    assert "allowed warning" in lines[2]
    assert lines[3] == "OpenAI  · 312k tokens today  (no plan limit known)"
    assert lines[-1] == "Click for Usage & Settings"
    assert "Grok" not in meter.toolTip()
    assert meter.toolTip() == meter.tooltip_text()
    assert meter.levels() == ("ok", "ok")
    meter.set_usage(PlanUsage(()))  # an empty plan sample is "no data"
    assert meter.usage() is None and meter.toolTip() == "No usage data yet"


def test_meter_stacks_one_full_width_row_per_provider(qtbot) -> None:
    meter = _meter(qtbot, _providers())
    assert meter.height() == rail_header.meter_height(3) == rail_header.METER_H + 2 * rail_header.METER_ROW_H
    items = meter.items()
    assert meter.shown_providers() == ["claude", "openai", "deepseek"]
    assert [it.text for it in items if it.kind == "icon"] == ["claude", "openai", "deepseek"]  # marks, not names
    assert not any(it.kind == "name" for it in items)
    assert [it.text for it in items if it.kind == "value"] == ["42/18%", "312k", "2.5M"]
    tracks = [it for it in items if it.kind == "track"]
    assert [(it.provider, it.window) for it in tracks] == [(0, 0), (0, 1)]  # Claude's split bar
    a, b = tracks[0].rect, tracks[1].rect
    assert a.center().y() == pytest.approx(b.center().y()) and b.left() > a.right()
    assert a.width() == pytest.approx(b.width())
    opens = [it for it in items if it.kind == "open"]  # token-only: an unfilled track (no limit known)
    assert [it.provider for it in opens] == [1, 2]
    for row in range(3):  # each row: icon | bar | value, left to right, in its own band
        parts = [it for it in items if it.provider == row]
        assert [it.kind for it in parts][0] == "icon" and parts[-1].kind == "value"
        for prev, nxt in zip(parts, parts[1:]):
            assert prev.rect.right() <= nxt.rect.left() + 0.01
        top = rail_header.METER_PAD_Y + row * rail_header.METER_ROW_H
        assert all(top <= it.rect.top() and it.rect.bottom() <= top + rail_header.METER_ROW_H for it in parts)
        assert parts[-1].rect.right() <= 300
    # columns line up: every bar starts and every figure ends at the same x
    assert len({round(it.rect.left(), 3) for it in items if it.kind in ("open",) or it.window == 0}) == 1
    assert len({round(it.rect.right(), 3) for it in items if it.kind == "value"}) == 1


def test_meter_hides_providers_never_used(qtbot) -> None:
    """Stack all, always, but only providers used at least once (a configured, unused Grok gets no row)."""
    grok = ProviderUsage("grok", "Grok", "G", (), 0, 0)
    meter = _meter(qtbot, (*_providers(), grok))
    assert meter.shown_providers() == ["claude", "openai", "deepseek"]
    assert len(meter.providers()) == 4 and len(meter.rows()) == 3
    assert "grok" not in [it.text for it in meter.items() if it.kind == "icon"]
    used_before = ProviderUsage("grok", "Grok", "G", (), 0, 12_000)  # nothing today, but used once: a row
    meter.set_providers((*_providers(), used_before))
    assert meter.shown_providers()[-1] == "grok" and meter.height() == rail_header.meter_height(4)
    assert [it.text for it in meter.items() if it.kind == "value"][-1] == "0"
    meter.set_providers((ProviderUsage("claude", "Claude", "C", (), 0, 0), grok))  # nothing used yet
    assert [it.kind for it in meter.items()] == ["empty"] and meter.shown_providers() == []
    assert meter.height() == rail_header.METER_H
    meter.grab()


def test_meter_height_follows_the_rows_and_signals(qtbot) -> None:
    meter = UsageMeter()
    qtbot.addWidget(meter)
    assert meter.height() == rail_header.METER_H
    with qtbot.waitSignal(meter.rowsChanged, timeout=1000) as sig:
        meter.set_providers(_providers()[:2])
    assert sig.args == [2] and meter.height() == rail_header.meter_height(2)
    assert meter.sizeHint().height() == meter.height()


def test_icon_column_is_fixed_and_the_bars_get_the_width(qtbot) -> None:
    """The mark sits in a fixed METER_ICON square (about the text height); the bars take what is left."""
    meter = _meter(qtbot, (*_providers(), ProviderUsage("grok", "Grok", "G", (), 54_000, 54_000)))
    for w in range(300, rail_header.METER_MIN_W - 1, -2):
        meter.resize(w, meter.height())
        items = meter.items()
        icons = [it for it in items if it.kind == "icon"]
        assert len(icons) == 4, w  # never folded: every used provider keeps its row
        for it in icons:
            assert it.rect.width() == it.rect.height() == rail_header.METER_ICON, w
            assert it.rect.left() == pytest.approx(theme.SHAPE.focus_gap)
        bars = [it for it in items if it.kind in ("track", "open")]
        assert all(r.rect.left() >= icons[0].rect.right() + rail_header.METER_COL_GAP - 0.01 for r in bars), w
    meter.resize(240, meter.height())
    items = meter.items()
    value_w = max(it.rect.width() for it in items if it.kind == "value")
    open_w = next(it.rect.width() for it in items if it.kind == "open")
    inner = 240 - 2 * theme.SHAPE.focus_gap
    assert open_w == pytest.approx(inner - rail_header.METER_ICON - value_w - 2 * rail_header.METER_COL_GAP)
    assert [it.text for it in items if it.kind == "value"][0] == "42/18%"


def test_meter_paints_icons_and_no_provider_names(qtbot, monkeypatch) -> None:
    """Names live in the tooltip / accessible description only: the meter draws the figures as text."""
    drawn: list[str] = []
    real = rail_header.QPainter

    class SpyPainter(real):  # type: ignore[misc, valid-type]
        def drawText(self, *args):  # noqa: N802 - Qt override
            drawn.extend(a for a in args if isinstance(a, str))
            return super().drawText(*args)

    monkeypatch.setattr(rail_header, "QPainter", SpyPainter)
    meter = _meter(qtbot, _providers(), 240)
    image = meter.grab().toImage().convertToFormat(QImage.Format.Format_ARGB32)
    assert sorted(drawn) == sorted(["42/18%", "312k", "2.5M"])
    assert not any(name in "".join(drawn) for name in ("Claude", "OpenAI", "DeepSeek"))
    muted = QColor(theme.palette().muted)
    for it in (it for it in meter.items() if it.kind == "icon"):  # each mark has muted ink in its square
        r = it.rect.toAlignedRect()
        inked = [
            image.pixelColor(x, y)
            for x in range(r.left(), r.right() + 1)
            for y in range(r.top(), r.bottom() + 1)
            if _close(image.pixelColor(x, y), muted, 24)
        ]
        assert len(inked) >= 8, it.text
    assert all(name in meter.toolTip() for name in ("Claude", "OpenAI", "DeepSeek"))


def _fill_pixel(meter: UsageMeter, bar: int = 0) -> QColor:
    image = meter.grab().toImage().convertToFormat(QImage.Format.Format_ARGB32)
    track = meter.bar_rects()[bar]
    x = int(track.left() + track.width() * 0.2)
    y = int(track.center().y())
    return image.pixelColor(x, y)


def _close(a: QColor, b: QColor, tol: int = 3) -> bool:
    return all(abs(u - v) <= tol for u, v in zip(a.getRgb()[:3], b.getRgb()[:3]))


@pytest.mark.parametrize(
    ("u", "expected"),
    [
        (0.40, lambda: QColor(theme.palette().muted)),
        (0.86, lambda: theme.warn_color()),
        (0.97, lambda: theme.status_color("failed")),
    ],
)
def test_meter_paints_calm_amber_red(qtbot, u: float, expected) -> None:
    meter = _meter(qtbot, _providers(u, 0.10), 240)
    colour = _fill_pixel(meter)
    assert _close(colour, expected()), (colour.name(), expected().name())
    other = _fill_pixel(meter, bar=1)  # 10 % never reaches the 20 % sample point: the track shows there
    assert not _close(other, expected())


def test_meter_soft_limit_is_amber_not_needs_you_in_champagne(qtbot, monkeypatch) -> None:
    """Champagne's ``needs_you`` is azure: the soft limit must still paint the amber warn colour."""
    from scigent.platforms.qt.app import apply_color_scheme

    monkeypatch.setenv(theme.PALETTE_ENV, "champagne")
    try:
        for scheme in (Qt.ColorScheme.Light, Qt.ColorScheme.Dark):
            apply_color_scheme(QApplication.instance(), scheme)
            assert theme.active_palette_name() == "champagne"
            assert rail_header.level_color("soft") == theme.warn_color()
            assert rail_header.level_color("soft") != theme.status_color("needs_you")
            assert rail_header.level_color("ok") == QColor(theme.palette().muted)  # calm at rest
            assert rail_header.level_text_color("soft") == theme.warn_text_color()
            assert rail_header.level_text_color("ok") == QColor(theme.palette().muted)
            meter = _meter(qtbot, _providers(0.85, 0.10), 240)
            colour = _fill_pixel(meter)
            assert _close(colour, theme.warn_color()), (colour.name(), theme.warn_color().name())
    finally:
        monkeypatch.setenv(theme.PALETTE_ENV, "builtin")
        theme.set_scheme_override("system")
        apply_color_scheme(QApplication.instance(), Qt.ColorScheme.Light)


def test_provider_level_is_the_worst_window() -> None:
    assert rail_header.provider_level(_providers(0.97, 0.1)[0]) == "hard"
    assert rail_header.provider_level(_providers(0.1, 0.86)[0]) == "soft"
    assert rail_header.provider_level(_providers()[1]) == "ok"  # no windows


def test_meter_without_data_paints_one_empty_track(qtbot) -> None:
    meter = _meter(qtbot, (), 240)
    rects = meter.bar_rects()
    assert len(rects) == 1 and rects[0].height() == theme.SHAPE.space_xs  # never two lines (a menu glyph)
    assert rects[0].width() > 240 * 0.9
    assert [it.kind for it in meter.items()] == ["empty"]


def test_meter_token_only_providers_show_figures(qtbot) -> None:
    meter = _meter(
        qtbot, (ProviderUsage("claude", "Claude", "C", (), 5_000), ProviderUsage("grok", "Grok", "G", (), 12)), 240
    )
    assert meter.bar_rects() == [] and meter.usage() is None and meter.levels() == ()
    assert [it.text for it in meter.items() if it.kind == "value"] == ["5k", "12"]
    meter.grab()  # paints without bars


def test_header_heights_are_ints() -> None:
    for value in (rail_header.HEADER_ROW_H, rail_header.METER_H, rail_header.HEADER_H, rail_header.meter_height(3)):
        assert type(value) is int, value


def test_meter_is_an_accessible_button_with_a_name_and_description(qtbot, header: RailHeader) -> None:
    from PySide6.QtGui import QAccessible

    meter = header.meter
    meter.set_providers(_providers())
    iface = QAccessible.queryAccessibleInterface(meter)
    assert iface is not None and iface.role() == QAccessible.Role.Button
    assert iface.text(QAccessible.Text.Name) == "Provider usage"
    description = iface.text(QAccessible.Text.Description)
    assert all(name in description for name in ("Claude", "OpenAI", "DeepSeek")) and "\n" not in description
    actions = iface.actionInterface()
    assert actions is not None and actions.pressAction() in actions.actionNames()
    with qtbot.waitSignal(header.usageRequested, timeout=1000):  # the screen reader's "press"
        actions.doAction(actions.pressAction())


def test_wordmark_rerenders_when_the_dpr_changes(qtbot, header: RailHeader, monkeypatch) -> None:
    """Dragged to a monitor with another scale: the wordmark is re-rendered, not left blurry."""
    from PySide6.QtCore import QEvent

    assert header.wordmark_dpr() == pytest.approx(header.devicePixelRatioF())
    rendered: list[float] = []
    real = rail_header.brand_pixmap

    def spy(*args, **kwargs):
        pix = real(*args, **kwargs)
        rendered.append(pix.devicePixelRatio())
        return pix

    monkeypatch.setattr(rail_header, "brand_pixmap", spy)
    QApplication.sendEvent(header, QEvent(QEvent.Type.DevicePixelRatioChange))
    assert rendered == []  # same dpr: nothing to redo
    monkeypatch.setattr(header, "devicePixelRatioF", lambda: 2.0)
    QApplication.sendEvent(header, QEvent(QEvent.Type.DevicePixelRatioChange))
    assert rendered[-1:] == [pytest.approx(2.0)] and header.wordmark_dpr() == pytest.approx(2.0)
    assert header.wordmark.width() == header._tier_width(header.wordmark_height())  # noqa: SLF001 - same logical size
    monkeypatch.setattr(header, "devicePixelRatioF", lambda: 1.0)
    QApplication.sendEvent(header, QEvent(QEvent.Type.ScreenChangeInternal))
    assert header.wordmark_dpr() == pytest.approx(1.0)


def test_meter_click_and_keys_emit_usage_requested(qtbot, header: RailHeader) -> None:
    with qtbot.waitSignal(header.usageRequested, timeout=1000):
        qtbot.mouseClick(header.meter, Qt.MouseButton.LeftButton, pos=QPoint(10, 10))
    with qtbot.waitSignal(header.meter.clicked, timeout=1000):
        qtbot.keyClick(header.meter, Qt.Key.Key_Space)


def test_meter_ignores_a_stray_release_and_key_autorepeat(qtbot) -> None:
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QKeyEvent, QMouseEvent

    meter = UsageMeter()
    qtbot.addWidget(meter)
    meter.resize(240, rail_header.METER_H)
    clicks: list[int] = []
    meter.clicked.connect(lambda: clicks.append(1))
    pos = QPointF(10, 10)
    left, no_mod = Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    release = QMouseEvent(QEvent.Type.MouseButtonRelease, pos, pos, left, Qt.MouseButton.NoButton, no_mod)
    QApplication.sendEvent(meter, release)  # a press that started elsewhere
    assert clicks == []
    qtbot.mouseClick(meter, left, pos=QPoint(10, 10))
    assert clicks == [1]
    for repeat in (False, True, True):
        QApplication.sendEvent(meter, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Space, no_mod, "", repeat))
    assert clicks == [1, 1]  # one activation for one held key


def test_header_tab_order_follows_the_drawing(qtbot, header: RailHeader) -> None:
    """Row 1 ("+", collapse) comes before the meter drawn below it."""
    plus, collapse, meter = header.new_session_button, header.collapse_button, header.meter

    def next_focusable(w: QWidget) -> QWidget:  # skips the focus-ring overlays (NoFocus)
        n = w.nextInFocusChain()
        while n is not w and not (n.focusPolicy() & Qt.FocusPolicy.TabFocus):
            n = n.nextInFocusChain()
        return n

    assert next_focusable(plus) is collapse
    assert next_focusable(collapse) is meter
    plus.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.waitUntil(plus.hasFocus, timeout=1000)
    qtbot.keyClick(plus, Qt.Key.Key_Tab)
    assert collapse.hasFocus()
    qtbot.keyClick(collapse, Qt.Key.Key_Tab)
    assert meter.hasFocus()


def test_narrow_rail_keeps_a_smaller_wordmark(qtbot, header: RailHeader) -> None:
    """Between the full wordmark's width and the bare controls, a smaller tier keeps the brand."""
    tiers = rail_header.WORDMARK_TIERS
    assert tiers[0] == rail_header.WORDMARK_H and list(tiers) == sorted(tiers, reverse=True)
    header.resize(320, header.height())
    QApplication.processEvents()
    assert header.wordmark_shown() and header.wordmark_height() == rail_header.WORDMARK_H
    seen: list[int] = []
    for w in range(320, header.minimumSizeHint().width() - 1, -2):
        header.resize(w, header.height())
        QApplication.processEvents()
        if header.wordmark_shown():
            seen.append(header.wordmark_height())
            word = _geo(header.wordmark, header)
            assert word.right() < _geo(header.new_session_button, header).left(), w  # never overlaps
            assert header.wordmark.pixmap().deviceIndependentSize().height() == header.wordmark_height()
    assert set(seen) == set(tiers)  # every tier is used on the way down
    assert seen == sorted(seen, reverse=True)
    header.resize(181, header.height())  # a 197 px rail minus its margins
    QApplication.processEvents()
    assert header.wordmark_shown()
    header.resize(320, header.height())
    QApplication.processEvents()
    assert header.wordmark_height() == rail_header.WORDMARK_H


def test_header_reads_provider_usage_from_the_core(qtbot, header: RailHeader, fake_core, hub) -> None:
    qtbot.waitUntil(lambda: len(header.meter.providers()) == 3, timeout=3000)  # FakeCore default sample
    assert header.meter.shown_providers() == ["claude", "openai"]  # the third was never used
    assert header.height() == rail_header.HEADER_ROW_H + rail_header.meter_height(2)
    fake_core.set_plan_usage(_usage(0.86, 0.5))
    hub.coreStatusChanged.emit(CoreStatus("ready"))
    qtbot.waitUntil(lambda: header.meter.levels() == ("soft", "ok"), timeout=3000)
    fake_core.set_plan_usage(_usage(0.97, 0.5))
    hub.turnStateChanged.emit(TurnStatus("s", "running"))  # a running turn does not refresh
    QApplication.processEvents()
    assert header.meter.levels() == ("soft", "ok")
    hub.turnStateChanged.emit(TurnStatus("s", "idle"))
    qtbot.waitUntil(lambda: header.meter.levels() == ("hard", "ok"), timeout=3000)
    fake_core.set_provider_usage(())
    header.refresh_usage()
    qtbot.waitUntil(lambda: header.meter.providers() == (), timeout=3000)
    assert header.meter.toolTip() == "No usage data yet"
    assert header.height() == rail_header.HEADER_H


def test_header_falls_back_to_plan_usage(qtbot, hub) -> None:
    class PlanOnly:
        def plan_usage(self) -> PlanUsage:
            return _usage(0.5, 0.2)

    h = RailHeader(PlanOnly(), hub)  # type: ignore[arg-type]
    qtbot.addWidget(h)
    qtbot.waitUntil(lambda: h.meter.levels() == ("ok", "ok"), timeout=3000)
    assert [p.key for p in h.meter.providers()] == ["claude"]


def test_header_without_usage_on_the_core(qtbot, hub) -> None:
    h = RailHeader(object(), hub)  # type: ignore[arg-type]
    qtbot.addWidget(h)
    assert h.meter.usage() is None and h.meter.toolTip() == "No usage data yet"


def test_stale_usage_result_is_dropped(qtbot, header: RailHeader) -> None:
    header._generation = 5  # noqa: SLF001
    header._on_usage(4, _usage(0.99))  # noqa: SLF001
    assert header.meter.levels() != ("hard",)
    header._on_usage(5, _usage(0.99))  # noqa: SLF001
    assert header.meter.levels() == ("hard",)


# --------------------------------------------------------------------------------------- find bar
def test_find_bar_escape_closes_and_clears(qtbot) -> None:
    host = QWidget()
    qtbot.addWidget(host)
    host.resize(300, 400)
    bar = SessionFindBar(host)
    host.show()
    qtbot.waitExposed(host)
    assert bar.isHidden()
    assert bar.field.objectName() == "SessionSearch" and bar.field.property("field") == "search"
    assert bar.field.placeholderText() == "Find session"
    bar.open_over(QRect(10, 10, 200, 28))
    assert bar.isVisible() and bar.geometry() == QRect(10, 10, 200, 28)
    texts: list[str] = []
    bar.textChanged.connect(texts.append)
    qtbot.keyClicks(bar.field, "lac")
    assert texts[-1] == "lac"
    with qtbot.waitSignal(bar.activated, timeout=1000):
        qtbot.keyClick(bar.field, Qt.Key.Key_Return)
    with qtbot.waitSignal(bar.focusListRequested, timeout=1000):
        qtbot.keyClick(bar.field, Qt.Key.Key_Down)
    with qtbot.waitSignal(bar.closed, timeout=1000):
        qtbot.keyClick(bar.field, Qt.Key.Key_Escape)
    assert bar.isHidden() and bar.field.text() == "" and texts[-1] == ""

"""The fixed palette (TODO.md "Palette spec"): values, contrast, live override, and ONE colour home.

``rendering/theme.py`` is the only module allowed to spell a colour; every widget reads it from there.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication

import scigent.platforms.qt as qt_pkg
from scigent.platforms.qt.app import apply_color_scheme
from scigent.platforms.qt.rendering import theme

QT_ROOT = Path(qt_pkg.__file__).parent
THEME_FILE = QT_ROOT / "rendering" / "theme.py"

SPEC = {  # role: (light, dark) — the user's table, verbatim
    "accent": ("#4F46E5", "#818CF8"),
    "accent_fill": ("#EEF0FD", "#23264A"),
    "surface": ("#F6F7F9", "#1C1F24"),
    "user_bubble": ("#F1F3F5", "#262A31"),
    "code_bg": ("#F4F4F5", "#17191D"),
    "code_border": ("#E4E4E7", "#2A2E35"),
    "muted": ("#6B7280", "#9CA3AF"),
}
STATUS_SPEC = {
    "running": ("#4F46E5", "#818CF8"),
    "needs_you": ("#D97706", "#FBBF24"),
    "done": ("#16A34A", "#4ADE80"),
    "failed": ("#DC2626", "#F87171"),
    "stopped": ("#6B7280", "#9CA3AF"),
    "warn": ("#D97706", "#FBBF24"),  # soft limits: amber (the built-in needs_you is amber too)
}
FLASH_SPEC = {
    "stopping": ("#DC2626", "#F87171"),
    "started": ("#16A34A", "#22C55E"),
    "finished": ("#22C55E", "#86EFAC"),
}


def _luminance(hex_color: str) -> float:
    c = QColor(hex_color)

    def chan(v: int) -> float:
        s = v / 255
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * chan(c.red()) + 0.7152 * chan(c.green()) + 0.0722 * chan(c.blue())


def contrast(a: str, b: str) -> float:
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


@pytest.fixture(autouse=True)
def _restore_scheme(qapp):
    yield
    theme.set_scheme_override("system")
    apply_color_scheme(QApplication.instance(), Qt.ColorScheme.Light)


def test_palette_matches_the_spec_table() -> None:
    for role, (light, dark) in SPEC.items():
        assert getattr(theme.LIGHT, role).upper() == light, role
        assert getattr(theme.DARK, role).upper() == dark, role
    for role, pair in STATUS_SPEC.items():
        assert tuple(c.upper() for c in theme.STATUS_COLORS[role]) == pair, role
    for kind, pair in FLASH_SPEC.items():
        assert tuple(c.upper() for c in theme.FLASH_COLORS[kind]) == pair, kind
    assert theme.STATUS_COLORS["running"] == (theme.LIGHT.accent, theme.DARK.accent)  # running == accent
    assert theme.palette(dark=True) is theme.DARK and theme.palette(dark=False) is theme.LIGHT


def test_text_and_accent_pairs_reach_aa_contrast() -> None:
    for t in (theme.LIGHT, theme.DARK):
        for bg in (t.surface, t.window_base, t.user_bubble, t.code_bg, t.accent_fill):
            assert contrast(t.text, bg) >= 4.5, (t.dark, bg)
        for bg in (t.surface, t.window_base, t.code_bg):
            assert contrast(t.accent, bg) >= 4.5, ("accent", t.dark, bg)
        assert contrast(t.on_accent, t.accent) >= 4.5, ("primary button", t.dark)
        # muted is secondary text (the spec's own value); it stays clearly readable on the surface
        assert contrast(t.muted, t.surface) >= 4.0, ("muted", t.dark)


def test_warn_color_is_its_own_role_and_readable() -> None:
    """``warn_color`` (soft limits) reads the ``warn`` role, never ``needs_you`` by reference."""
    for dark in (False, True):
        light_hex, dark_hex = theme.STATUS_COLORS["warn"]
        assert theme.warn_color(dark=dark) == QColor(dark_hex if dark else light_hex)
        assert theme.status_role("warn") == "warn"
        t = theme.palette(dark)
        for bg in (t.surface, t.window_base):
            assert contrast(theme.warn_text_color(dark=dark).name(), bg) >= 4.5, (dark, bg)
            assert round(contrast(theme.warn_color(dark=dark).name(), bg), 1) >= 3.0, (dark, bg)


def test_tinted_palette_lays_the_accent_on_the_native_palette(qapp) -> None:
    base = QApplication.style().standardPalette()
    tinted = theme.tinted_palette(base, dark=False)
    assert tinted.color(QPalette.ColorRole.Highlight).name().upper() == theme.LIGHT.accent_fill
    assert tinted.color(QPalette.ColorRole.Link).name().upper() == theme.LIGHT.accent
    assert tinted.color(QPalette.ColorRole.Accent).name().upper() == theme.LIGHT.accent
    assert tinted.color(QPalette.ColorRole.HighlightedText) == base.color(QPalette.ColorRole.Text)
    # Window / Base stay native
    assert tinted.color(QPalette.ColorRole.Window) == base.color(QPalette.ColorRole.Window)
    assert tinted.color(QPalette.ColorRole.Base) == base.color(QPalette.ColorRole.Base)


def test_apply_color_scheme_installs_the_tint_in_both_schemes(qapp) -> None:
    app = QApplication.instance()
    apply_color_scheme(app, Qt.ColorScheme.Dark)
    assert app.palette().color(QPalette.ColorRole.Window).lightness() < 128
    assert app.palette().color(QPalette.ColorRole.Link).name().upper() == theme.DARK.accent
    apply_color_scheme(app, Qt.ColorScheme.Light)
    assert app.palette().color(QPalette.ColorRole.Window).lightness() >= 128
    assert app.palette().color(QPalette.ColorRole.Link).name().upper() == theme.LIGHT.accent


def test_scheme_override_is_live_and_announced(qapp) -> None:
    seen: list[object] = []
    hints = QGuiApplication.styleHints()
    hints.colorSchemeChanged.connect(seen.append)
    try:
        theme.set_scheme_override("dark")
        assert theme.is_dark() and theme.scheme_override() == "dark" and theme.palette() is theme.DARK
        assert seen and seen[-1] == Qt.ColorScheme.Dark
        theme.set_scheme_override("light")
        assert not theme.is_dark() and theme.palette() is theme.LIGHT
        assert seen[-1] == Qt.ColorScheme.Light
        theme.set_scheme_override("system")
        assert theme.scheme_override() == "system"
    finally:
        hints.colorSchemeChanged.disconnect(seen.append)


def test_render_theme_uses_the_fixed_palette(qapp) -> None:
    rt = theme.current_theme(dark=False)
    assert rt.link.upper() == theme.LIGHT.accent
    assert rt.code_bg.upper() == theme.LIGHT.code_bg and rt.code_border.upper() == theme.LIGHT.code_border
    rt = theme.current_theme(dark=True)
    assert rt.link.upper() == theme.DARK.accent and rt.muted.upper() == theme.DARK.muted


# ---------------------------------------------------------------------- one home for colour literals
_LITERAL_PATTERNS = (
    re.compile(r"""["']#[0-9A-Fa-f]{3,8}["']"""),  # "#rrggbb" string literals
    re.compile(r"""QColor\(\s*\d"""),  # QColor(r, g, b)
    re.compile(r"""QColor\(\s*["'](?:[A-Za-z]+|#[0-9A-Fa-f]{3,8})["']"""),  # QColor("white") / QColor("#fff")
    re.compile(r"""Qt\.GlobalColor\.(?!transparent\b)\w+"""),  # Qt.GlobalColor.white ...
    re.compile(r"""\brgba?\(\s*\d"""),  # CSS rgb()/rgba() with literal numbers
    re.compile(r"""(?:color|background)\s*:\s*#[0-9A-Fa-f]{3,8}"""),  # inline CSS colours
)


def _python_sources() -> list[Path]:
    out = []
    for path in QT_ROOT.rglob("*.py"):
        rel = path.relative_to(QT_ROOT).as_posix()
        if rel.startswith("_fake_assets/") or "__pycache__" in rel:
            continue  # fixture generator: synthetic figure files, not UI colours
        out.append(path)
    return out


def test_no_hard_coded_colours_outside_the_theme_module() -> None:
    offenders: list[str] = []
    for path in _python_sources():
        if path == THEME_FILE:
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0] if not re.search(r"""["']#""", line) else line
            for pattern in _LITERAL_PATTERNS:
                if pattern.search(code):
                    offenders.append(f"{path.relative_to(QT_ROOT).as_posix()}:{n}: {line.strip()}")
    assert not offenders, "colours belong in rendering/theme.py:\n" + "\n".join(offenders)


def test_the_guard_catches_literals() -> None:
    samples = ['QColor("#ff6b6b")', "QColor(230, 150, 20)", "Qt.GlobalColor.white", "x = '#c62828'"]
    for sample in samples:
        assert any(p.search(sample) for p in _LITERAL_PATTERNS), sample
    assert not any(p.search("Qt.GlobalColor.transparent") for p in _LITERAL_PATTERNS)
    assert not any(p.search('QColor("#" + s["color"])') for p in _LITERAL_PATTERNS)  # pygments-derived


def test_on_accent_glyphs_reach_aa_contrast_on_the_accent_in_both_schemes() -> None:
    """The primary button: white glyph on #4F46E5 (light), near-black on #818CF8 (dark)."""
    for t in (theme.LIGHT, theme.DARK):
        assert contrast(t.on_accent, t.accent) >= 4.5, t.dark
        assert contrast(t.on_accent, t.accent_hover().name()) >= 4.5, ("hover", t.dark)


def test_derived_colours_are_alpha_of_text_or_accent() -> None:
    for t in (theme.LIGHT, theme.DARK):
        for name, (light, dark) in {
            "hairline": (0.10, 0.14),
            "hover_fill": (0.06, 0.08),
            "hover_border": (0.16, 0.20),
            "pressed_fill": (0.11, 0.14),
        }.items():
            c = getattr(t, name)()
            assert c.rgb() == QColor(t.text).rgb(), name
            assert abs(c.alphaF() - (dark if t.dark else light)) < 0.01, (name, t.dark)
        assert t.accent_disabled().rgb() == QColor(t.accent).rgb()
        assert abs(t.accent_disabled().alphaF() - 0.38) < 0.01
        acc = QColor(t.accent)
        assert t.accent_hover() != acc and t.accent_pressed() != acc


def test_shape_tokens_and_snap() -> None:
    s = theme.SHAPE
    assert (s.radius_pane, s.radius_input, s.radius_button, s.radius_primary) == (14, 12, 8, 10)
    assert (s.radius_node, s.radius_popup, s.radius_badge, s.chip_h, s.radius_chip) == (10, 10, 4, 22, 11)
    assert (s.slider_track, s.slider_dot, s.slider_handle) == (7, 4, 16)
    assert s.radius_input + 2 == s.radius_pane
    assert s.primary_widget == s.primary_size + 2 * s.button_margin
    assert s.pane_padding >= -(-3 * s.radius_pane // 10)  # >= ceil(0.3 * radius_pane)
    assert theme.snap_px(1.5, 1.0) == 2.0 and theme.snap_px(1.5, 2.0) == 1.5 and theme.snap_px(0.2, 1.0) == 1.0
    with pytest.raises(AttributeError):
        s.radius_pane = 3  # type: ignore[misc]  # frozen


def test_child_card_colours_follow_the_status_tables() -> None:
    for dark in (False, True):
        t = theme.palette(dark)
        fill, border, text = theme.child_card_colors("running", dark=dark)
        assert border == theme.status_color("running", dark=dark) and text == QColor(t.text)
        assert fill != QColor(t.window_base)
        assert theme.child_card_colors("idle", dark=dark)[1] == theme.status_color("needs_you", dark=dark)
        assert theme.child_card_colors("failed", dark=dark)[1] == theme.status_color("failed", dark=dark)
        # completed: the faded "resolved" recipe; stopped / interrupted: the muted one
        assert theme.child_card_colors("completed", dark=dark)[1] != theme.status_color("done", dark=dark)
        for word in ("stopped", "interrupted"):
            f, _b, tx = theme.child_card_colors(word, dark=dark)
            assert f == QColor(t.surface) and tx == theme.status_text_color("stopped", dark=dark)
        for word in ("running", "idle", "failed", "completed", "stopped", "interrupted", "launching"):
            f, _b, tx = theme.child_card_colors(word, dark=dark)
            assert contrast(tx.name(), f.name()) >= 4.5, (dark, word)


def _dist(a: QColor, b: QColor) -> float:
    return sum((x - y) ** 2 for x, y in zip(a.getRgb()[:3], b.getRgb()[:3], strict=True)) ** 0.5


def test_light_ledger_cards_are_calm_at_rest() -> None:
    """Light mode (user, 2026-12-22: FACT / ARTIFACT cards still read green): an active card's border
    sits under a third of the way from the surface to the kind hue and its tint is near-white; a
    resolved card is quieter still. The kind label and an open question keep the full hue."""
    t = theme.LIGHT
    surface, base = QColor(t.surface), QColor(t.window_base)
    for kind in ("goal", "decision", "fact", "result", "artifact", "note"):
        hue = theme.ledger_kind_color(kind, dark=False)
        fill, border, _text = theme.ledger_node_colors(kind, "active", dark=False)
        assert _dist(border, surface) <= 0.32 * _dist(hue, surface) + 1, kind
        assert _dist(fill, base) <= 0.04 * _dist(hue, base) + 1, kind
        resolved_border = theme.ledger_node_colors(kind, "resolved", dark=False)[1]
        assert _dist(resolved_border, surface) <= _dist(border, surface), kind
    q = theme.ledger_node_colors("question", "active", dark=False)[1]
    assert q == theme.ledger_kind_color("question", dark=False)
    # dark is unchanged: the border is the hue half-way from the surface
    hue = theme.ledger_kind_color("fact", dark=True)
    border = theme.ledger_node_colors("fact", "active", dark=True)[1]
    assert abs(_dist(border, QColor(theme.DARK.surface)) - 0.5 * _dist(hue, QColor(theme.DARK.surface))) <= 2


# ------------------------------------------------------------------------ one home for radii (§2)
RADIUS_HOMES = {QT_ROOT / "rendering" / "theme.py", QT_ROOT / "flash.py", QT_ROOT / "chrome.py"}
#: Files of OTHER streams that still carried a radius literal at HEAD 7385d94 (UI_PHASE_B §4.1). It was
#: emptied at integration (UI_PHASE_B §5); it may only SHRINK, so it stays empty.
PENDING_RADIUS_FILES: frozenset[str] = frozenset()
_PENDING_AT_HEAD = frozenset(
    {
        "chat/transcript.py",
        "shell/session_rail.py",
        "shell/icons.py",
        "workspace/ledger.py",
        "workspace/ledger_node_window.py",
    }
)
_ROUNDED_CALL = re.compile(r"\bdrawRoundedRect\(")
_NUMBER = re.compile(r"^\s*-?\d+(?:\.\d*)?\s*$")
_QSS_RADIUS = re.compile(r"border-radius\s*:\s*\d+(?:\.\d+)?\s*px")


def _call_args(text: str, open_paren: int) -> list[str]:
    """Top-level, comma-separated arguments of the call whose ``(`` is at ``open_paren``."""
    depth, args, cur = 0, [], []
    for ch in text[open_paren:]:
        if ch in "([{":
            depth += 1
            if depth == 1:
                continue
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                args.append("".join(cur))
                return args
        elif ch == "," and depth == 1:
            args.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    return args


def radius_literals(text: str) -> list[str]:
    """``drawRoundedRect(rect, 6, 6)``-style numeric radii and ``border-radius: 4px`` strings in ``text``."""
    found = []
    for m in _ROUNDED_CALL.finditer(text):
        args = _call_args(text, m.end() - 1)
        if any(_NUMBER.match(a) for a in args[1:]):
            line = text.count("\n", 0, m.start()) + 1
            found.append(f"{line}: drawRoundedRect({', '.join(a.strip() for a in args)})")
    for n, line in enumerate(text.splitlines(), 1):
        if _QSS_RADIUS.search(line):
            found.append(f"{n}: {line.strip()}")
    return found


def test_no_hard_coded_radii_outside_the_shape_homes() -> None:
    offenders: list[str] = []
    for path in _python_sources():
        rel = path.relative_to(QT_ROOT).as_posix()
        if path in RADIUS_HOMES or rel in PENDING_RADIUS_FILES:
            continue
        offenders += [f"{rel}:{hit}" for hit in radius_literals(path.read_text(encoding="utf-8"))]
    assert not offenders, "radii belong in theme.SHAPE:\n" + "\n".join(offenders)


def test_pending_radius_files_may_only_shrink() -> None:
    assert PENDING_RADIUS_FILES <= _PENDING_AT_HEAD
    for rel in PENDING_RADIUS_FILES:
        assert (QT_ROOT / rel).is_file(), rel


def test_the_radius_guard_catches_literals() -> None:
    assert radius_literals("p.drawRoundedRect(rect, 6, 6)")
    assert radius_literals("p.drawRoundedRect(\n    rect.adjusted(0.5, 0.5, -0.5, -0.5),\n    7.0,\n    7.0,\n)")
    assert radius_literals('w.setStyleSheet("QFrame { border-radius: 4px; }")')
    assert not radius_literals("p.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), SHAPE.radius_node, r)")
    assert not radius_literals('f"border-radius: {SHAPE.radius_badge}px;"')


# ------------------------------------------------------------------------------------------ ledger v2
LEDGER_V2_KIND_ROLES = {
    "contract": "accent",
    "unit": "accent",
    "criteria": "muted",
    "criterion": "text",
    "sub_result": "status:stopped",
    "update": "muted",
    "issue": "status:needs_you",
    "verdict": "muted",
}


def test_ledger_v2_kinds_borrow_existing_roles_only() -> None:
    for kind, role in LEDGER_V2_KIND_ROLES.items():
        assert theme.LEDGER_KIND_ROLES[kind] == role, kind
    for role in theme.LEDGER_KIND_ROLES.values():  # every role is an existing palette / status role
        if role.startswith("status:"):
            assert role.split(":", 1)[1] in theme.STATUS_COLORS
        else:
            assert hasattr(theme.LIGHT, role) and hasattr(theme.DARK, role)
    for dark in (False, True):
        t = theme.palette(dark)
        assert theme.ledger_kind_color("contract", dark=dark).name().upper() == t.accent
        assert theme.ledger_kind_color("issue", dark=dark) == theme.status_color("needs_you", dark=dark)
        assert theme.ledger_kind_color("sub_result", dark=dark) == theme.status_color("stopped", dark=dark)


@pytest.mark.parametrize(
    ("verdict", "status"),
    [("met", "done"), ("unmet", "failed"), ("unknown", "stopped"), ("pending", "running"), (None, "running")],
)
def test_ledger_verdict_dot_uses_the_status_dot_scheme(verdict, status) -> None:
    for dark in (False, True):
        assert theme.ledger_verdict_dot_color(verdict, dark=dark) == theme.status_dot_color(status, dark=dark)
        assert theme.ledger_verdict_text_color(verdict, dark=dark) == theme.status_text_color(status, dark=dark)
    assert theme.ledger_verdict_status(verdict) == status


def test_ledger_verdict_dots_are_distinct_and_pending_is_the_accent() -> None:
    for dark in (False, True):
        colors = {theme.ledger_verdict_dot_color(v, dark=dark).name() for v in ("met", "unmet", "unknown", "pending")}
        assert len(colors) == 4
        assert theme.ledger_verdict_dot_color(None, dark=dark) == theme.status_color("running", dark=dark)

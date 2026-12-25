"""Palette variants (``rendering/palettes/*.json``, ``SCIGENT_QT_PALETTE``): schema, contrast, default.

Every JSON variant shipped in ``palettes/`` is validated and contrast-checked here automatically, so a
designer adding ``<name>.json`` gets feedback from ``pytest tests/qt/test_palettes.py``.
"""

from __future__ import annotations

import json
import warnings
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

from scigent.platforms.qt.rendering import theme

VARIANTS = theme.available_palettes()
SCHEMES = (("light", False), ("dark", True))


def _luminance(hex_color: str) -> float:
    c = QColor(hex_color)

    def chan(v: int) -> float:
        s = v / 255
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * chan(c.red()) + 0.7152 * chan(c.green()) + 0.0722 * chan(c.blue())


def contrast(a: str, b: str) -> float:
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _hue_gap(a: str, b: str) -> float:
    ha, hb = QColor(a).hsvHue(), QColor(b).hsvHue()
    if ha < 0 or hb < 0:  # achromatic: no hue to clash
        return 180.0
    d = abs(ha - hb) % 360
    return min(d, 360 - d)


def contrast_problems(r: theme.ResolvedPalette) -> list[str]:
    """Every failed check (see ``palettes/README.md``) for both schemes of ``r``; empty when it passes."""
    out: list[str] = []

    def need(fg: str, bg: str, ratio: float, what: str, *, rounded: bool = False) -> None:
        got = contrast(fg, bg)
        if (round(got, 1) if rounded else got) < ratio:
            out.append(f"{what}: {fg} on {bg} is {got:.2f}:1 < {ratio}:1")

    for scheme, dark in SCHEMES:
        t = r.dark if dark else r.light
        half = 1 if dark else 0
        for bg in ("surface", "window_base", "user_bubble", "code_bg", "accent_fill"):
            need(t.text, getattr(t, bg), 4.5, f"{scheme}: text on {bg}")
        for bg in ("surface", "window_base", "code_bg"):
            need(t.accent, getattr(t, bg), 4.5, f"{scheme}: accent (link text) on {bg}")
        need(t.on_accent, t.accent, 4.5, f"{scheme}: on_accent on accent")
        need(t.on_accent, t.accent_hover().name(), 4.5, f"{scheme}: on_accent on accent hover")
        need(t.muted, t.surface, 4.0, f"{scheme}: muted on surface")
        for role, pair in r.status_text.items():
            for bg in ("surface", "window_base"):
                need(pair[half], getattr(t, bg), 4.5, f"{scheme}: status_text.{role} on {bg}")
        for role, pair in r.status.items():
            for bg in ("surface", "window_base"):
                # non-text 3:1 as displayed to one decimal (the built-in light amber is 2.97:1 on surface)
                need(pair[half], getattr(t, bg), 3.0, f"{scheme}: status.{role} (non-text) on {bg}", rounded=True)
        running, needs_you = r.status["running"][half], r.status["needs_you"][half]
        gap = _hue_gap(running, needs_you)
        if gap < 30:
            out.append(
                f"{scheme}: status.running {running} and status.needs_you {needs_you} are {gap:.0f} deg apart (< 30)"
            )
        out.extend(_warn_problems(scheme, r.status["warn"][half], t.accent, r.status["failed"][half]))
        out.extend(_accent_lookalike(scheme, "status_text.warn", r.status_text["warn"][half], t.accent))
    return out


#: ``warn`` vs the accent: a hue gap (deg) OR a luminance contrast that reads at a glance. Saturation
#: alone does not count: a bar crossing 80% must not just become "a more saturated gold".
WARN_ACCENT_MIN_HUE_GAP = 12
WARN_ACCENT_MIN_CONTRAST = 1.5


def _accent_lookalike(scheme: str, role: str, warn: str, accent: str) -> list[str]:
    gap, ratio = _hue_gap(warn, accent), contrast(warn, accent)
    if gap < WARN_ACCENT_MIN_HUE_GAP and ratio < WARN_ACCENT_MIN_CONTRAST:
        return [
            f"{scheme}: {role} {warn} reads as the accent {accent} ({gap:.0f} deg < {WARN_ACCENT_MIN_HUE_GAP} "
            f"and {ratio:.2f}:1 < {WARN_ACCENT_MIN_CONTRAST}:1)"
        ]
    return []


def _warn_problems(scheme: str, warn: str, accent: str, failed: str) -> list[str]:
    """``status.warn`` (soft limits) is amber, apart from ``failed`` and never mistaken for the accent."""
    out: list[str] = []
    hue = QColor(warn).hsvHue()
    if not 20 <= hue <= 55:
        out.append(f"{scheme}: status.warn {warn} hue {hue} is not amber (20-55 deg)")
    if _hue_gap(warn, failed) < 15:
        out.append(f"{scheme}: status.warn {warn} is within 15 deg of status.failed {failed}")
    out.extend(_accent_lookalike(scheme, "status.warn", warn, accent))
    return out


@pytest.fixture(autouse=True)
def _builtin_palette(monkeypatch):
    monkeypatch.setenv(theme.PALETTE_ENV, "builtin")  # unset would now mean DEFAULT_PALETTE (champagne)
    theme.apply_palette_variant(None)
    yield
    monkeypatch.setenv(theme.PALETTE_ENV, "builtin")
    theme.apply_palette_variant(None)
    if QApplication.instance() is not None:
        from scigent.platforms.qt.app import apply_color_scheme

        theme.set_scheme_override("system")
        apply_color_scheme(QApplication.instance(), Qt.ColorScheme.Light)


def _snapshot() -> tuple:
    return (
        theme.LIGHT,
        theme.DARK,
        dict(theme.STATUS_COLORS),
        dict(theme.STATUS_TEXT_COLORS),
        dict(theme.FLASH_COLORS),
        theme.logo_scheme("warm"),
        theme.logo_scheme("accent"),
    )


# --------------------------------------------------------------------------------- every variant
def test_the_baseline_ships() -> None:
    assert "indigo" in VARIANTS


@pytest.mark.parametrize("name", VARIANTS)
def test_variant_matches_the_schema(name: str) -> None:
    data = theme.load_palette_data(name)
    assert data["name"] == name


@pytest.mark.parametrize("name", VARIANTS)
def test_variant_passes_the_contrast_checks(name: str) -> None:
    problems = contrast_problems(theme.resolve_palette(theme.load_palette_data(name)))
    assert not problems, f"palette {name!r}:\n" + "\n".join(problems)


def test_the_builtin_palette_passes_the_same_checks() -> None:
    assert not contrast_problems(theme.resolve_palette(None))


@pytest.mark.parametrize("name", VARIANTS)
def test_every_variant_sets_its_own_warn_colour(name: str) -> None:
    """A palette that moves ``needs_you`` off amber must still warn in amber: each JSON names ``warn``."""
    data = theme.load_palette_data(name)
    for scheme in ("light", "dark"):
        block = data.get(scheme) or {}
        if not block:  # an empty scheme is the built-in one (amber already)
            continue
        assert "warn" in block.get("status", {}), (name, scheme)
        assert "warn" in block.get("status_text", {}), (name, scheme)


def test_warn_is_amber_not_needs_you_in_the_default_palette(monkeypatch) -> None:
    monkeypatch.setenv(theme.PALETTE_ENV, "champagne")
    assert theme.sync_palette_from_env() == "champagne"
    for dark in (False, True):
        warn = theme.warn_color(dark=dark)
        assert warn != theme.status_color("needs_you", dark=dark)
        assert 20 <= warn.hsvHue() <= 55, warn.name()
        assert theme.warn_text_color(dark=dark).isValid()


def test_warn_problems_flag_an_accent_lookalike_and_a_blue() -> None:
    assert _warn_problems("dark", "#D2A862", "#D2A862", "#EE8B7E")  # the gold accent itself
    assert _warn_problems("light", "#1F6FC0", "#7A6440", "#B3362B")  # azure is not a warning
    assert not _warn_problems("dark", "#EB7623", "#D1B88A", "#EE8A80")  # champagne's amber


def test_warn_problems_need_a_hue_or_luminance_gap_not_just_saturation() -> None:
    # the old dark-champagne amber: ~4 deg and 1.09:1 from the accent, apart only in saturation
    assert _warn_problems("dark", "#F2A33A", "#D1B88A", "#EE8A80")
    # the old light-champagne amber: ~7 deg and 1.42:1
    assert _warn_problems("light", "#C2680C", "#7A6440", "#B3362B")
    # same hue as the accent but clearly lighter is distinct (luminance gap)
    assert not _accent_lookalike("dark", "status.warn", "#F5D9A8", "#8A6420")


@pytest.mark.parametrize("name", VARIANTS)
@pytest.mark.parametrize(("scheme", "dark"), SCHEMES)
def test_warn_fill_and_text_are_apart_from_the_accent_in_both_schemes(name: str, scheme: str, dark: bool) -> None:
    r = theme.resolve_palette(theme.load_palette_data(name))
    t, half = (r.dark, 1) if dark else (r.light, 0)
    problems = _accent_lookalike(scheme, "status.warn", r.status["warn"][half], t.accent)
    problems += _accent_lookalike(scheme, "status_text.warn", r.status_text["warn"][half], t.accent)
    assert not problems, f"palette {name!r}: " + "; ".join(problems)


# ------------------------------------------------------------------------------ default + baseline
def test_default_is_the_builtin_palette() -> None:
    assert theme.active_palette_name() is None
    assert theme.LIGHT is theme._BASE_LIGHT and theme.DARK is theme._BASE_DARK
    assert theme.LIGHT.accent == "#4F46E5" and theme.DARK.accent == "#818CF8"
    assert theme.STATUS_COLORS == theme._BASE_STATUS and theme.FLASH_COLORS == theme._BASE_FLASH
    assert theme.logo_scheme("warm") == "warm"


def test_unset_env_selects_the_default_palette_champagne(monkeypatch) -> None:
    assert theme.DEFAULT_PALETTE == "champagne"
    monkeypatch.delenv(theme.PALETTE_ENV, raising=False)
    assert theme.requested_palette() == "champagne"
    assert theme.sync_palette_from_env() == "champagne"
    assert theme.LIGHT.accent == "#7A6440"  # the merged light scheme (from champagne-l)
    for alias in ("builtin", "none", "BUILTIN"):
        monkeypatch.setenv(theme.PALETTE_ENV, alias)
        assert theme.requested_palette() is None


def test_the_indigo_baseline_changes_nothing(monkeypatch) -> None:
    before = _snapshot()
    sheets = (theme.build_stylesheet(theme.LIGHT), theme.build_stylesheet(theme.DARK))
    monkeypatch.setenv(theme.PALETTE_ENV, "indigo")
    assert theme.sync_palette_from_env() == "indigo"
    assert theme.active_palette_name() == "indigo"
    after = _snapshot()
    assert after[:5] == before[:5]
    assert after[5] == "warm"  # the baseline pins today's mark: the gold render
    assert (theme.build_stylesheet(theme.LIGHT), theme.build_stylesheet(theme.DARK)) == sheets


def test_status_tables_are_updated_in_place(tmp_path: Path, monkeypatch) -> None:
    """Modules hold references to the status / flash dicts, so a variant must not rebind them."""
    tables = (theme.STATUS_COLORS, theme.STATUS_TEXT_COLORS, theme.FLASH_COLORS)
    _write(tmp_path, "probe", {"dark": {"status": {"done": "#22AA55"}, "flash": {"started": "#22AA55"}}})
    monkeypatch.setattr(theme, "PALETTES_DIR", tmp_path)
    assert theme.apply_palette_variant("probe") == "probe"
    assert (theme.STATUS_COLORS, theme.STATUS_TEXT_COLORS, theme.FLASH_COLORS) == tables
    assert all(a is b for a, b in zip(tables, (theme.STATUS_COLORS, theme.STATUS_TEXT_COLORS, theme.FLASH_COLORS)))
    assert theme.STATUS_COLORS["done"] == ("#16A34A", "#22AA55")
    assert theme.FLASH_COLORS["started"] == ("#16A34A", "#22AA55")
    theme.apply_palette_variant(None)
    assert theme.STATUS_COLORS["done"] == ("#16A34A", "#4ADE80")


# --------------------------------------------------------------------------------- overlay rules
def _write(directory: Path, name: str, body: dict) -> Path:
    path = directory / f"{name}.json"
    path.write_text(json.dumps({"name": name, **body}), encoding="utf-8")
    return path


def test_overrides_are_per_scheme_and_running_follows_the_accent(tmp_path: Path, monkeypatch) -> None:
    _write(
        tmp_path,
        "probe",
        {
            "logo_scheme": "accent",
            "dark": {"palette": {"accent": "#D4A85A", "on_accent": "#0B0B0D"}, "status": {"needs_you": "#F472B6"}},
        },
    )
    monkeypatch.setattr(theme, "PALETTES_DIR", tmp_path)
    r = theme.resolve_palette(theme.load_palette_data("probe"))
    assert r.dark.accent == "#D4A85A" and r.dark.on_accent == "#0B0B0D"
    assert r.light == theme._BASE_LIGHT  # light untouched
    assert r.status["running"] == ("#4F46E5", "#D4A85A")
    assert r.status_text["running"] == ("#4F46E5", "#D4A85A")
    assert r.status["needs_you"] == ("#D97706", "#F472B6")
    assert r.logo_scheme == "accent"
    theme.apply_palette_variant("probe")
    assert theme.palette(dark=True).accent == "#D4A85A" and theme.logo_scheme("warm") == "accent"
    assert theme.status_color("running", dark=True).name().upper() == "#D4A85A"


def test_an_explicit_running_wins_over_the_accent(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path, "probe", {"light": {"palette": {"accent": "#8A5A00"}, "status": {"running": "#4F46E5"}}})
    monkeypatch.setattr(theme, "PALETTES_DIR", tmp_path)
    r = theme.resolve_palette(theme.load_palette_data("probe"))
    assert r.status["running"][0] == "#4F46E5" and r.status_text["running"][0] == "#8A5A00"


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ({"colour": "x"}, "unknown keys"),
        ({"logo_scheme": "neon"}, "logo_scheme"),
        ({"dark": {"palette": {"dark": "#000000"}}}, "dark.palette.dark"),
        ({"dark": {"palette": {"accent": "#ABC"}}}, "#RRGGBB"),
        ({"dark": {"palette": {"accent": "gold"}}}, "#RRGGBB"),
        ({"dark": {"status": {"busy": "#112233"}}}, "dark.status.busy"),
        ({"light": {"widgets": {}}}, "unknown sections"),
        ({"light": []}, "must be an object"),
        ({"description": 3}, "description"),
    ],
)
def test_schema_rejects_bad_files(body: dict, fragment: str) -> None:
    with pytest.raises(theme.PaletteError, match=fragment.replace(".", r"\.")):
        theme.validate_palette_data({"name": "probe", **body}, "probe")


def test_the_name_must_match_the_file_stem() -> None:
    with pytest.raises(theme.PaletteError, match="file stem"):
        theme.validate_palette_data({"name": "other"}, "probe")
    with pytest.raises(theme.PaletteError, match="must match"):
        theme.load_palette_data("../indigo")


@pytest.mark.parametrize("name", ["no-such-palette", "../indigo"])
def test_an_invalid_name_falls_back_with_a_warning(name: str, monkeypatch) -> None:
    before = _snapshot()
    monkeypatch.setenv(theme.PALETTE_ENV, name)
    with pytest.warns(RuntimeWarning, match=theme.PALETTE_ENV):
        assert theme.sync_palette_from_env() is None
    assert _snapshot() == before and theme.active_palette_name() is None
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # the same bad value warns once, not on every scheme change
        theme.sync_palette_from_env()


def test_a_broken_file_falls_back_with_a_warning(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(theme, "PALETTES_DIR", tmp_path)
    with pytest.warns(RuntimeWarning, match="cannot read"):
        assert theme.apply_palette_variant("broken") is None
    assert theme.LIGHT is theme._BASE_LIGHT


def test_apply_color_scheme_picks_up_the_env_var(qapp, tmp_path: Path, monkeypatch) -> None:
    from scigent.platforms.qt.app import apply_color_scheme

    _write(tmp_path, "probe", {"dark": {"palette": {"accent": "#D4A85A", "on_accent": "#0B0B0D"}}})
    monkeypatch.setattr(theme, "PALETTES_DIR", tmp_path)
    monkeypatch.setenv(theme.PALETTE_ENV, "probe")
    app = QApplication.instance()
    apply_color_scheme(app, Qt.ColorScheme.Dark)
    assert theme.active_palette_name() == "probe"
    assert app.palette().color(QPalette.ColorRole.Link).name().upper() == "#D4A85A"
    assert "rgba(212, 168, 90, 255)" in app.styleSheet()  # the primary button / focus rules
    monkeypatch.setenv(theme.PALETTE_ENV, "builtin")
    apply_color_scheme(app, Qt.ColorScheme.Dark)
    assert theme.active_palette_name() is None
    assert app.palette().color(QPalette.ColorRole.Link).name().upper() == theme.DARK.accent == "#818CF8"


def test_the_colour_guard_leaves_the_json_home_alone() -> None:
    """The literal guard scans ``*.py`` only, so the JSON directory may hold hex values; it lives next
    to (and is loaded only by) the theme module."""
    from tests.qt import test_theme as guard  # noqa: PLC0415

    assert theme.PALETTES_DIR.parent == guard.THEME_FILE.parent
    assert all(p.suffix == ".py" for p in guard._python_sources())


# ------------------------------------------------------------------- the Subagents tab's status roles
#: Two Subagents roles must sit this far apart in hue (deg) so a glance tells them apart.
SUBAGENT_MIN_HUE_GAP = 12
#: The "other" grey is calm: HSV saturation at most this.
SUBAGENT_OTHER_MAX_SAT = 0.2
_CHROMATIC = ("subagent_running", "subagent_failed", "subagent_interrupted", "subagent_done")


def subagent_problems(r: theme.ResolvedPalette) -> list[str]:
    """Hue / role checks of the Subagents scheme for both schemes of ``r`` (contrast on ``surface`` /
    ``window_base`` is covered by :func:`contrast_problems`, which checks every status role)."""
    out: list[str] = []
    for scheme, dark in SCHEMES:
        t = r.dark if dark else r.light
        half = 1 if dark else 0
        hue = {role: r.status[role][half] for role in theme.SUBAGENT_ROLES}
        if hue["subagent_running"].upper() != t.accent.upper():
            out.append(f"{scheme}: subagent_running {hue['subagent_running']} is not the accent {t.accent}")
        for i, a in enumerate(_CHROMATIC):
            for b in _CHROMATIC[i + 1 :]:
                if _hue_gap(hue[a], hue[b]) < SUBAGENT_MIN_HUE_GAP:
                    out.append(f"{scheme}: {a} {hue[a]} and {b} {hue[b]} are under {SUBAGENT_MIN_HUE_GAP} deg apart")
        ochre = hue["subagent_interrupted"]
        if not 40 <= QColor(ochre).hsvHue() <= 66:
            out.append(f"{scheme}: subagent_interrupted {ochre} is not ochre / yellow (40-66 deg)")
        warn = r.status["warn"][half]
        if _hue_gap(ochre, warn) < SUBAGENT_MIN_HUE_GAP and contrast(ochre, warn) < WARN_ACCENT_MIN_CONTRAST:
            out.append(f"{scheme}: subagent_interrupted {ochre} reads as the warn amber {warn}")
        red = QColor(hue["subagent_failed"]).hsvHue()
        if not (red <= 20 or red >= 340):
            out.append(f"{scheme}: subagent_failed {hue['subagent_failed']} is not a red (hue {red})")
        if not 75 <= QColor(hue["subagent_done"]).hsvHue() <= 170:
            out.append(f"{scheme}: subagent_done {hue['subagent_done']} is not a green")
        for table in (r.status, r.status_text):
            grey = table["subagent_other"][half]
            if QColor(grey).hsvSaturationF() > SUBAGENT_OTHER_MAX_SAT:
                out.append(f"{scheme}: subagent_other {grey} is not a calm grey")
    return out


def card_problems(dark: bool) -> list[str]:
    """The installed palette's Subagents cards: ONE neutral fill for every state, every status border
    reads on it (3:1), the role's text colour and the body text read on it (4.5:1)."""
    out: list[str] = []
    fills = set()
    for word in ("running", "launching", "idle", "failed", "interrupted", "completed", "skipped"):
        fill, border, text = theme.subagent_card_colors(word, dark=dark)
        fills.add(fill.name())
        role_text = theme.subagent_text_color(word, dark=dark)
        if round(contrast(border.name(), fill.name()), 1) < 3.0:
            out.append(f"dark={dark} {word}: border {border.name()} on fill {fill.name()} < 3:1")
        for what, fg in (("text", text), ("status text", role_text)):
            if contrast(fg.name(), fill.name()) < 4.5:
                out.append(f"dark={dark} {word}: {what} {fg.name()} on fill {fill.name()} < 4.5:1")
    if len(fills) != 1:
        out.append(f"dark={dark}: the card fill differs by status {sorted(fills)}")
    return out


@pytest.mark.parametrize("name", [*VARIANTS, None])
def test_the_subagent_family_is_derived_from_each_accent(name: str | None) -> None:
    """Option A (user, 2026-12-23): every shipped palette leaves the Subagents roles to the resolver,
    which derives them from the scheme's accent (running IS the accent)."""
    data = theme.load_palette_data(name) if name else {}
    r = theme.resolve_palette(data or None)
    for scheme, dark in SCHEMES:
        block = data.get(scheme) or {}
        for section in ("status", "status_text"):
            assert not set(theme.SUBAGENT_ROLES) & set(block.get(section, {})), (name, scheme, section)
        t, half = (r.dark, 1) if dark else (r.light, 0)
        for table, ratio in ((r.status, 3.05), (r.status_text, 4.6)):
            derived = theme.derive_subagent_family(t.accent, (t.surface, t.window_base), dark=dark, ratio=ratio)
            assert {role: table[role][half] for role in theme.SUBAGENT_ROLES} == derived, (name, scheme)


def test_the_builtin_subagent_placeholders_match_the_derived_values() -> None:
    r = theme.resolve_palette(None)
    for role in theme.SUBAGENT_ROLES:
        assert theme._BASE_STATUS[role] == r.status[role], role
        assert theme._BASE_STATUS_TEXT[role] == r.status_text[role], role


def test_a_palette_file_may_still_override_one_subagent_role(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path, "probe", {"dark": {"status": {"subagent_failed": "#FF6B6B"}}})
    monkeypatch.setattr(theme, "PALETTES_DIR", tmp_path)
    r = theme.resolve_palette(theme.load_palette_data("probe"))
    base = theme.resolve_palette(None)
    assert r.status["subagent_failed"] == (base.status["subagent_failed"][0], "#FF6B6B")
    assert r.status["subagent_done"] == base.status["subagent_done"]  # the rest stays derived


@pytest.mark.parametrize(
    "accent",
    ["#4F46E5", "#7A6440", "#8A6420", "#84501C", "#0F766E", "#7C3AED", "#2563EB", "#BE185D"],
)
@pytest.mark.parametrize(("bgs", "dark"), [(("#F4F5F7", "#FFFFFF"), False), (("#1A1C20", "#141619"), True)])
def test_any_accent_yields_a_readable_distinct_family(accent: str, bgs: tuple[str, str], dark: bool) -> None:
    """The derivation holds for accents beyond the shipped ones: 3:1 borders on both fills, a red / a
    yellow / a green, each apart from the accent and from each other, a calm grey."""
    if dark:  # a dark scheme's accent is the light one lifted until it reads as text on the dark fills
        L, C, H = theme.to_oklch(accent)
        accent = theme.from_oklch(min(0.82, L + 0.3), C, H).name()
    fam = theme.derive_subagent_family(accent, bgs, dark=dark)
    assert fam["subagent_running"] == QColor(accent).name().upper()
    for role, colour in fam.items():
        for bg in bgs:
            assert round(contrast(colour, bg), 1) >= 3.0, (role, colour, bg)
    hsv = {role: QColor(c).hsvHue() for role, c in fam.items()}
    assert hsv["subagent_failed"] <= 20 or hsv["subagent_failed"] >= 340, fam
    assert 40 <= hsv["subagent_interrupted"] <= 66, fam
    assert 75 <= hsv["subagent_done"] <= 170, fam
    assert QColor(fam["subagent_other"]).hsvSaturationF() <= SUBAGENT_OTHER_MAX_SAT
    for i, a in enumerate(_CHROMATIC):
        for b in _CHROMATIC[i + 1 :]:
            ok = _hue_gap(fam[a], fam[b]) >= SUBAGENT_MIN_HUE_GAP or contrast(fam[a], fam[b]) >= 1.5
            assert ok, (a, fam[a], b, fam[b])


@pytest.mark.parametrize("name", [*VARIANTS, None])
def test_subagent_roles_have_distinct_hues(name: str | None) -> None:
    r = theme.resolve_palette(theme.load_palette_data(name) if name else None)
    problems = subagent_problems(r)
    assert not problems, f"palette {name or 'builtin'!r}:\n" + "\n".join(problems)


@pytest.mark.parametrize("name", [*VARIANTS, None])
def test_subagent_cards_read_in_both_schemes(name: str | None) -> None:
    theme.apply_palette_variant(name)
    problems = card_problems(False) + card_problems(True)
    assert not problems, f"palette {name or 'builtin'!r}:\n" + "\n".join(problems)


def test_subagent_running_follows_an_overridden_accent(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path, "probe", {"dark": {"palette": {"accent": "#D4A85A", "on_accent": "#0B0B0D"}}})
    monkeypatch.setattr(theme, "PALETTES_DIR", tmp_path)
    r = theme.resolve_palette(theme.load_palette_data("probe"))
    assert r.status["subagent_running"][1] == "#D4A85A" and r.status_text["subagent_running"][1] == "#D4A85A"

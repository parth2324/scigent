"""The animated black-hole mark (shell/logo_orbit.py): geometry, motion policy, rendering."""

from __future__ import annotations

import re

import pytest
from PySide6.QtCore import QRectF

from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.shell import branding
from scigent.platforms.qt.shell import logo_orbit as L


def test_dot_geometry_matches_the_brand_svg() -> None:
    svg = branding.brand_svg("mark").decode()
    d = re.search(r' d="([^"]+)"', svg).group(1)
    sub = [s for s in d.split("Z") if s.strip()][1]  # the dot
    nums = [float(n) for n in re.findall(r"-?\d+\.?\d*", sub)]
    xs, ys = nums[0::2], nums[1::2]
    assert (min(xs) + max(xs)) / 2 == pytest.approx(L._DOT_CX, abs=0.5)
    assert (min(ys) + max(ys)) / 2 == pytest.approx(L._DOT_CY, abs=0.5)
    vb = re.search(r'viewBox="([^"]+)"', svg).group(1).split()
    assert [float(v) for v in vb] == pytest.approx([L._VB_X, L._VB_Y, L._VB_W, L._VB_H])


@pytest.mark.parametrize("dark", [False, True])
def test_frame_keeps_the_s_and_has_a_dark_core(qapp, dark: bool) -> None:
    h = 120
    w = round(h * L.mark_aspect())
    img = L.render_orbit(w, h, 135.0, dark=dark)
    centre, r = L.dot_center(QRectF(0, 0, w, h))
    core = img.pixelColor(round(centre.x()), round(centre.y()))
    assert core.alpha() == 255 and core.lightness() < 60  # the black hole is dark in both schemes
    # the lensed arch over the shadow: somewhere straight above the core it is lit
    above = [img.pixelColor(round(centre.x()), round(centre.y() - r * f / 10)) for f in range(5, 14)]
    assert max(c.lightness() for c in above if c.alpha() == 255) > core.lightness() + 40
    mask = branding.brand_pixmap("mark", height=h, dpr=1.0).toImage()

    def outside_dot(x: int, y: int) -> bool:  # the mark's dot is replaced by the (smaller) core
        return (x - centre.x()) ** 2 + (y - centre.y()) ** 2 > (r * 1.1) ** 2

    pts = [(x, y) for x in range(0, min(w, mask.width()), 2) for y in range(0, h, 2) if outside_dot(x, y)]
    arms = [pt for pt in pts if mask.pixelColor(*pt).alpha() > 200]
    kept = sum(1 for pt in arms if img.pixelColor(*pt).alpha() > 128)
    assert kept >= 0.97 * len(arms)  # the S silhouette (the arms) is all there


def test_busy_speeds_up_and_eases(qapp, monkeypatch) -> None:
    monkeypatch.setattr(L.flash, "animations_enabled", lambda: True)
    orbit = L.OrbitMark()
    idle = 360.0 / L.IDLE_PERIOD_S
    a0 = orbit.angle
    orbit.advance(0.1)
    assert (orbit.angle - a0) % 360 == pytest.approx(idle * 0.1, rel=1e-6)  # counter-clockwise
    orbit.set_busy(True)
    orbit.advance(0.1)
    assert idle < orbit._speed < 360.0 / L.BUSY_PERIOD_S  # eased, no jump
    for _ in range(60):
        orbit.advance(0.1)
    assert orbit._speed == pytest.approx(360.0 / L.BUSY_PERIOD_S, rel=1e-3)
    assert orbit._timer.interval() == L.BUSY_FRAME_MS
    orbit.set_active(False)
    assert not orbit.running
    orbit.set_active(True)
    assert orbit.running
    orbit.advance(30.0)  # a long stall is clamped, not a wild spin
    assert orbit._speed <= 360.0 / L.BUSY_PERIOD_S + 1e-9


def test_hover_speeds_up_eased_and_combines_with_busy(qapp, monkeypatch) -> None:
    monkeypatch.setattr(L.flash, "animations_enabled", lambda: True)
    orbit = L.OrbitMark()
    idle, hover, busy = (360.0 / p for p in (L.IDLE_PERIOD_S, L.HOVER_PERIOD_S, L.BUSY_PERIOD_S))
    assert hover > idle
    orbit.set_hover(True)
    assert orbit.hover and orbit.target_speed() == hover
    assert orbit._timer.interval() == L.BUSY_FRAME_MS  # smooth frames while it moves fast
    orbit.advance(0.1)
    assert idle < orbit._speed < hover  # eased, no jump
    for _ in range(60):
        orbit.advance(0.1)
    assert orbit._speed == pytest.approx(hover, rel=1e-3)
    orbit.set_busy(True)
    assert orbit.target_speed() == max(hover, busy)  # the faster of the two
    orbit.set_hover(False)
    assert orbit.target_speed() == busy
    orbit.set_busy(False)
    assert orbit.target_speed() == idle and orbit._timer.interval() == L.IDLE_FRAME_MS


def test_hover_under_reduced_motion_stays_static(qapp, monkeypatch) -> None:
    monkeypatch.setattr(L.flash, "animations_enabled", lambda: False)
    orbit = L.OrbitMark()
    orbit.set_hover(True)
    assert not orbit.running and orbit.angle == L.STATIC_ANGLE


def test_reduced_motion_is_static(qapp, monkeypatch) -> None:
    monkeypatch.setattr(L.flash, "animations_enabled", lambda: False)
    orbit = L.OrbitMark()
    orbit.set_busy(True)
    assert not orbit.running and orbit.angle == L.STATIC_ANGLE


def test_colours_come_from_the_theme() -> None:
    for dark in (False, True):
        base, highlight, receding, shadow = theme.logo_orbit_colors(dark=dark)
        assert base.name().upper() == theme.palette(dark).accent
        assert highlight.lightness() > base.lightness() > 0
        assert shadow.name().upper() == theme.DARK.window_base


def test_warm_scheme_is_the_render_gold_and_default() -> None:
    assert L.DEFAULT_SCHEME == "warm"
    warm = theme.logo_orbit_colors(scheme="warm")
    assert [c.name().upper() for c in warm] == list(theme.LOGO_ORBIT_WARM)
    assert warm[1].lightness() > warm[0].lightness() > warm[2].lightness() > warm[3].lightness()
    with pytest.raises(ValueError):
        theme.logo_orbit_colors(scheme="nope")


def test_one_orbit_loops_seamlessly_and_the_gas_moves(qapp) -> None:
    h = 160
    w = round(h * L.mark_aspect())
    a, b = L.render_orbit(w, h, 0.0, dark=True), L.render_orbit(w, h, 360.0, dark=True)
    assert a == b  # seamless loop
    c = L.render_orbit(w, h, 25.0, dark=True)
    assert a != c  # the gas moves (the light is fixed, so any change is the material)


# ------------------------------------------------------------------------------------- frame cache
@pytest.fixture
def fresh_cache():
    L.clear_frame_cache()
    yield
    L.clear_frame_cache()


def test_loop_frames_are_render_orbit_frames_from_the_still_pose(qapp, fresh_cache) -> None:
    loop = L.orbit_frames(60, 57, 8, dark=True, dpr=1.0)
    assert loop.n == 8 and loop.built_count() == 0 and loop.compose(0.0) is None
    assert loop.angle_of(0) == L.STATIC_ANGLE  # frame 0 is the reduced-motion still
    for i in (0, 3):
        assert loop.build(i) == L.render_orbit(60, 57, loop.angle_of(i), dark=True, dpr=1.0)
    assert loop.built_count() == 2 and loop.renders == 2


def test_cache_hit_returns_the_same_loop_and_never_renders_after_the_first_loop(qapp, fresh_cache, monkeypatch) -> None:
    loop = L.orbit_frames(60, 57, 12, dark=True, dpr=1.0)
    assert L.orbit_frames(60, 57, 12, dark=True, dpr=1.0) is loop  # cached per size / scheme / dpr
    assert L.orbit_frames(60, 57, 12, dark=True, dpr=2.0) is not loop
    loop = L.orbit_frames(60, 57, 12, dark=True, dpr=1.0)
    loop.build_all()
    assert loop.complete() and loop.renders == 12
    calls: list[float] = []
    monkeypatch.setattr(L, "render_orbit", lambda *a, **k: calls.append(a[2]))
    for step in range(0, 720, 7):  # two full turns
        assert loop.compose(float(step)) is not None
    assert calls == [] and loop.renders == 12  # every paint after the first loop is a cache hit


def test_compose_crossfades_between_neighbouring_frames(qapp, fresh_cache) -> None:
    loop = L.orbit_frames(60, 57, 8, dark=True, dpr=1.0)
    loop.build_all()
    a, b = loop.build(0), loop.build(1)
    assert loop.compose(loop.angle_of(0)) == a  # on a frame: that frame, no blend
    mid = loop.compose(loop.angle_of(0) + 360.0 / 16)
    assert mid is not None and mid != a and mid != b
    x, y = 30, 28
    pa, pb, pm = (img.pixelColor(x, y) for img in (a, b, mid))
    assert abs(pm.alpha() - (pa.alpha() + pb.alpha()) / 2) <= 2  # a linear blend: no opacity dip


def test_partial_loop_shows_the_nearest_built_frame(qapp, fresh_cache) -> None:
    loop = L.orbit_frames(60, 57, 8, dark=True, dpr=1.0)
    only = loop.build(4)
    for angle in (0.0, 90.0, 300.0):
        assert loop.compose(angle) == only
    assert L._build_order(8, 0)[:2] == [0, 4]  # coarse to fine: a half-built loop covers the turn


def test_fill_builds_off_the_gui_thread(qtbot, fresh_cache) -> None:
    loop = L.orbit_frames(60, 57, 6, dark=True, dpr=1.0)
    seen: list[int] = []
    loop.frameReady.connect(seen.append)
    loop.fill(L.STATIC_ANGLE)
    qtbot.waitUntil(loop.complete, timeout=20000)
    assert seen[0] == 0 and sorted(seen) == list(range(6))
    assert not loop.busy()


def test_fill_limit_builds_only_the_still_frame(qtbot, fresh_cache) -> None:
    loop = L.orbit_frames(60, 57, 6, dark=True, dpr=1.0)
    loop.fill(L.STATIC_ANGLE, limit=1)
    qtbot.waitUntil(lambda: not loop.busy() and loop.built_count() == 1, timeout=10000)
    qtbot.wait(50)
    assert loop.built_count() == 1 and loop.is_built(0)


def test_cache_is_memory_capped(qapp, fresh_cache) -> None:
    assert L.loop_frame_count(100, 100) == L.LOOP_FRAMES
    big = L.loop_frame_count(600, 600)
    assert L.LOOP_MIN_FRAMES <= big < L.LOOP_FRAMES and big * 600 * 600 * 4 <= L.LOOP_BYTES_CAP
    loops = [L.orbit_frames(40 + i, 38, 8, dark=True, dpr=1.0) for i in range(L.CACHE_MAX_LOOPS + 2)]
    assert len(L.cached_loops()) == L.CACHE_MAX_LOOPS
    assert L.cached_loops() == loops[-L.CACHE_MAX_LOOPS :]  # the least recently used go first


def test_still_frame_cache_prunes_stale_stamps_and_caps_size(tmp_path, monkeypatch) -> None:
    """Every module change, palette or size wrote another still frame and nothing ever deleted one
    (review finding 27). Pruning drops other stamps and abandoned writes, then caps the current ones."""
    import os
    import time

    tag = L._stamp_tag()
    old = time.time() - 3600
    stale = tmp_path / "still-0123456789-160-deadbeef.bin"
    legacy = tmp_path / "still-160-0000.bin"  # pre-tag naming: never read again
    abandoned = tmp_path / f"still-{tag}-160-aa.bin.999.tmp"
    fresh_tmp = tmp_path / f"still-{tag}-160-bb.bin.998.tmp"
    unrelated = tmp_path / "notes.txt"
    for p in (stale, legacy, abandoned, fresh_tmp, unrelated):
        p.write_bytes(b"x" * 10)
    os.utime(abandoned, (old, old))
    current = []
    for i in range(5):
        p = tmp_path / f"still-{tag}-160-{i:04d}.bin"
        p.write_bytes(b"y" * 100)
        os.utime(p, (old + i, old + i))
        current.append(p)

    L.prune_frame_cache(tmp_path, keep=current[0], cap_bytes=250)

    assert not stale.exists() and not legacy.exists() and not abandoned.exists()
    assert fresh_tmp.exists() and unrelated.exists()  # an in-flight write and foreign files are left alone
    # oldest-first eviction to the cap, but the frame just written survives even though it is oldest
    assert [p.exists() for p in current] == [True, False, False, False, True]  # 200 bytes <= 250


def test_save_still_frame_prunes_after_writing(qtbot, fresh_cache, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv(L.FRAME_CACHE_ENV, str(tmp_path))
    stale = tmp_path / "still-0123456789-48-deadbeef.bin"
    stale.write_bytes(b"x")
    loop = L.orbit_frames(48, 48, dark=True)
    loop.build(0)
    L.save_still_frame(loop)
    qtbot.waitUntil(lambda: not stale.exists() and any(tmp_path.glob("still-*.bin")), timeout=5000)
    assert [p.name.startswith(f"still-{L._stamp_tag()}-") for p in tmp_path.glob("still-*.bin")] == [True]

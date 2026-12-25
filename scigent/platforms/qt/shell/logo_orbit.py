"""The animated scigent mark: the S as a black hole (user, 2026-12-22/23; final design "fibres F").

The S silhouette is the brand mark (``branding/svg/scigent-mark.svg``), never distorted. The design:

* the ARMS carry real streamlines from each arm's outer tail to its inner tip: silky fibres advected
  along them with a viscous (Poiseuille) speed profile, fastest on the arm's centreline, near-still at
  its edges, speeding up toward the core, flowing counter-clockwise inward;
* the CORE is a small black shadow with a larger tilted accretion disk (the near half crossing in
  front of the shadow) and the far half bent over the shadow by an approximate point lens into an arch
  that is thin at the apex and thickens as it reaches down into the disk plane, plus a thin lensed band
  underneath; disk and arch carry the same fibres (Keplerian, gentle inflow);
* the LIGHT is fixed (the approaching side brighter, as in the ray-traced render): only the gas moves.
  One orbit loops seamlessly. Marks too small for the texture sweep the light instead.

Motion policy (user: "working fast, idle slow"): one turn per :data:`IDLE_PERIOD_S` at rest, one per
:data:`BUSY_PERIOD_S` while any agent runs, one per :data:`HOVER_PERIOD_S` while its button is hovered
(the faster wins), eased; paused while hidden / the window is inactive; static
under reduced motion. Colours: ``theme.logo_orbit_colors`` (scheme from the active palette).

A full frame costs tens of ms at large sizes, so animated marks never render per paint: an
:class:`OrbitLoop` (:func:`orbit_frames`, cached per size / scheme / dpr / colours, memory-capped)
pre-renders one seamless loop off the GUI thread, and :class:`OrbitMark`'s angle picks (and crossfades)
the cached frames, so a paint is a blit.
"""

from __future__ import annotations

import bisect
import hashlib
import logging
import math
import os
import re
import struct
import time
from collections import OrderedDict
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Final

import numpy as np
import shiboken6
from PySide6.QtCore import (
    QCoreApplication,
    QElapsedTimer,
    QObject,
    QPointF,
    QRectF,
    QStandardPaths,
    Qt,
    QThreadPool,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QConicalGradient,
    QGuiApplication,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)

from scigent.platforms.qt import flash
from scigent.platforms.qt.rendering import theme
from scigent.platforms.qt.shell import branding
from scigent.platforms.qt.workers import run_async

logger = logging.getLogger(__name__)

#: Colour scheme: "warm" = the ray-traced render's gold (user, for now), "accent" = the brand indigo.
#: A palette variant (``SCIGENT_QT_PALETTE``) may pick another; read once, at import.
DEFAULT_SCHEME: Final = theme.logo_scheme(default="warm")
IDLE_PERIOD_S: Final = 30.0
BUSY_PERIOD_S: Final = 4.0
#: While the pointer (or keyboard focus) is on the mark's button: a lively turn, so the hover reads.
#: Combined with busy as the faster of the two.
HOVER_PERIOD_S: Final = 3.0
#: Seconds for the speed to settle when busy toggles (exponential ease of the angular speed).
SPEED_EASE_S: Final = 0.8
IDLE_FRAME_MS: Final = 66
BUSY_FRAME_MS: Final = 33
#: Static angle (degrees) for reduced motion: the bright side at the upper left, like the film still.
STATIC_ANGLE: Final = 135.0

# The mark's geometry in its viewBox (scigent-mark.svg: viewBox 139.19 308.47 288.27 273.96). The dot is
# the path's second subpath, bounds x 282.08..325.26, y 424.58..469.12 (checked by a test).
_VB_X, _VB_Y, _VB_W, _VB_H = 139.19, 308.47, 288.27, 273.96
_DOT_CX, _DOT_CY = (282.08 + 325.26) / 2, (424.58 + 469.12) / 2
_DOT_R = ((325.26 - 282.08) + (469.12 - 424.58)) / 4
#: Disk tilt (degrees, counter-clockwise from horizontal): the line through the arms' inner tips
#: (349.6, 431.3) and (261.0, 463.6), i.e. the S's own axis.
DISK_TILT: Final = math.degrees(math.atan2(463.6 - 431.3, 349.6 - 261.0))
#: Disk flattening (minor / major axis): the near-edge-on view of the render.
DISK_FLAT: Final = 0.28

GAS_MIN_PX: Final = 48


def mark_aspect() -> float:
    return _VB_W / _VB_H


def dot_center(rect: QRectF) -> tuple[QPointF, float]:
    """Centre and radius of the mark's dot when the mark is drawn into ``rect`` (aspect kept, centred)."""
    scale = min(rect.width() / _VB_W, rect.height() / _VB_H)
    ox = rect.x() + (rect.width() - _VB_W * scale) / 2
    oy = rect.y() + (rect.height() - _VB_H * scale) / 2
    return QPointF(ox + (_DOT_CX - _VB_X) * scale, oy + (_DOT_CY - _VB_Y) * scale), _DOT_R * scale


@lru_cache(maxsize=16)
def _mask(width_px: int, height_px: int) -> QImage:
    """The mark as an alpha mask (colour irrelevant), ``width_px`` x ``height_px`` device pixels (centred)."""
    # only alpha is used; a QImage (never a QPixmap) so the frame cache may render off the GUI thread
    mark = branding.brand_image("mark", height_px=height_px, color=theme.accent_color())
    img = QImage(width_px, height_px, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.drawImage(round((width_px - mark.width()) / 2), 0, mark)
    p.end()
    return img


def _shade_image(shade: np.ndarray, color: QColor) -> QImage:
    h, w = shade.shape
    a8 = np.clip(shade * 255.0, 0, 255).astype(np.uint16)
    out = np.empty((h, w, 4), dtype=np.uint8)
    out[..., 3] = a8
    out[..., 2] = a8 * color.red() // 255  # premultiplied BGRA
    out[..., 1] = a8 * color.green() // 255
    out[..., 0] = a8 * color.blue() // 255
    return QImage(out.tobytes(), w, h, w * 4, QImage.Format.Format_ARGB32_Premultiplied).copy()


# ---------------------------------------------------------------------------------------- geometry
#: Shadow radius, flat disk inner / outer radius, lensed arch (all x dot radius).
SHADOW_R: Final = 0.4
DISK_IN: Final = 0.5
DISK_OUT: Final = 2.0
#: Lens: Einstein radius (x dot radius) and the half-width (disk-frame v, x dot radius) of the depth
#: hand-over between the near (unbent) and the far (fully lensed) half of the disk.
LENS_E: Final = 0.71
LENS_SOFT: Final = 0.3
#: Range of the bending (x dot radius) along the disk's axis: the deflection fades as
#: exp(-|x / LENS_RANGE|**LENS_EDGE), so the disk's outer flanks stay in its plane and only the far disk behind
#: the hole is lifted into the arch, which comes down into the plane on either side.
LENS_RANGE: Final = 1.2
#: Fall-off of the deflection with distance from the hole, ~ 1 / |theta|**LENS_P (1 = point lens: the far
#: disk's inner edge is lifted more than its outer edge, so the arch is thin at its apex; lower keeps more
#: of the far disk's radial depth, so the arch is thicker and more uniform).
LENS_P: Final = 1.0
#: Sharpness of that fade (2 = Gaussian: the arch descends gradually, gathering more of the far disk as
#: it goes, so it widens toward its feet; higher keeps the top round and drops the ends faster).
LENS_EDGE: Final = 2.5
#: Share of the bending that pushes sideways (along the disk's axis); 1 = radial point lens. Lower keeps
#: the hole under the arch narrow (no wide dark void) while the far disk is still lifted over the shadow.
LENS_XK: Final = 0.3
#: Samples of the lens strength used to find every image of a pixel (roots of the lens equation).
_LENS_K: Final = 48
HALO_FRAC: Final = 2.3
#: Soft dark around the shadow, under the arch (radius x dot radius, opacity at the shadow's edge).
VOID_R: Final = 0.85
VOID_ALPHA: Final = 0.8
#: Arm subpaths of the mark (0 = lower arm, 2 = upper arm) with their inner tip and outer tail (viewBox).
_ARMS: Final = ((0, (350.99, 431.33), (165.5, 498.0)), (2, (256.67, 463.3), (400.5, 386.0)))

# ------------------------------------------------------------------------------------------ fibres
#: Device px between neighbouring fibres of the coarse layer (the fine layer is 1.6x denser).
FIBRE_PX: Final = 2.3
FINE_RATIO: Final = 1.6
#: Arm flow: tau(u) = integral of du / (FLOW_A + FLOW_B u^2) (speed grows toward the tip); the fibre
#: noise repeats every ARM_PERIOD of tau; the centreline moves ARM_NMAX periods per turn.
FLOW_A: Final = 0.45
FLOW_B: Final = 1.6
ARM_PERIOD: Final = 0.32
ARM_NMAX: Final = 5
ARM_BRAID: Final = 0.3
#: Smoothing of the arm coordinates (box radius x height).
SMOOTH_FRAC: Final = 0.012
#: Disk: Keplerian turns per orbit at the outer edge, inflow in coarse fibres per orbit.
DISK_TURNS_OUT: Final = 0.5
DISK_INFLOW: Final = 2
#: Shading: darkening between fibres, glow on bright fibres.
DARK_DEPTH: Final = 0.62
GLOW: Final = 0.55
_TABLE_N: Final = 512


# ------------------------------------------------------------------------------------- noise tables
@lru_cache(maxsize=8)
def _tables(count: int, seed: int, bumps: int) -> np.ndarray:
    """``count`` periodic 1-D noise rows (``_TABLE_N`` samples, values 0..1): smooth band-limited noise
    with about ``bumps`` features per period, sharpened into filaments with soft gaps between them."""
    rng = np.random.default_rng(seed)
    freqs = np.arange(_TABLE_N // 2 + 1)
    amp = np.where((freqs >= 1) & (freqs <= 3 * bumps), 1.0 / (1.0 + (freqs / bumps) ** 2), 0.0)
    spec = amp * np.exp(2j * np.pi * rng.random((count, freqs.size)))
    rows = np.fft.irfft(spec, n=_TABLE_N, axis=1)
    rows -= rows.min(axis=1, keepdims=True)
    rows /= np.maximum(rows.max(axis=1, keepdims=True), 1e-9)
    x = np.clip((rows - 0.3) / 0.6, 0.0, 1.0)
    return (0.08 + 0.92 * x * x * (3.0 - 2.0 * x)).astype(np.float32)


def _lookup(table: np.ndarray, row: np.ndarray, pos: np.ndarray) -> np.ndarray:
    """Linear interpolation of ``table[row]`` at ``pos`` (in periods; wraps)."""
    x = (pos % 1.0) * _TABLE_N
    i0 = x.astype(np.int64) % _TABLE_N
    f = (x - np.floor(x)).astype(np.float32)
    return table[row, i0] * (1.0 - f) + table[row, (i0 + 1) % _TABLE_N] * f


def _ridges(fs: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Fibre index below ``fs`` and the cross profiles of the fibres at ``k`` and ``k + 1`` (thin bright
    cores, dark gaps between)."""
    k = np.floor(fs)
    f = fs - k
    b = f * f * (3.0 - 2.0 * f)  # smooth hand-over between neighbouring fibres (no dark gap)
    core = 0.8 + 0.2 * np.cos(2 * np.pi * f)  # each fibre's thin core, only lightly marked
    return k.astype(np.int64), ((1.0 - b) * core).astype(np.float32), (b * core).astype(np.float32)


# ------------------------------------------------------------------------------------- arm geometry
def _svg_subpaths() -> list[np.ndarray]:
    """The mark's subpaths as dense polylines in viewBox units (cubics flattened)."""
    d = re.search(rb'\sd="([^"]+)"', branding.brand_svg("mark")).group(1).decode("ascii")
    toks = re.findall(r"[MCLZmclz]|-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?", d)
    subs: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []
    i, cmd = 0, "M"
    pen = (0.0, 0.0)
    ts = np.linspace(0.0, 1.0, 25)[1:]
    while i < len(toks):
        if toks[i].isalpha():
            cmd = toks[i]
            i += 1
            if cmd in "Zz":
                if cur:
                    subs.append(cur)
                cur = []
                continue
        nums = [float(t) for t in toks[i : i + (6 if cmd == "C" else 2)]]
        if cmd == "M":
            if cur:
                subs.append(cur)
            pen = (nums[0], nums[1])
            cur = [pen]
            cmd = "L"
            i += 2
        elif cmd == "L":
            pen = (nums[0], nums[1])
            cur.append(pen)
            i += 2
        elif cmd == "C":
            p0, p1, p2, p3 = (np.array(pen), np.array(nums[0:2]), np.array(nums[2:4]), np.array(nums[4:6]))
            t = ts[:, None]
            pts = (1 - t) ** 3 * p0 + 3 * (1 - t) ** 2 * t * p1 + 3 * (1 - t) * t * t * p2 + t**3 * p3
            cur.extend(map(tuple, pts))
            pen = (nums[4], nums[5])
            i += 6
        else:
            raise ValueError(f"unsupported path command {cmd!r} in the mark")
    if cur:
        subs.append(cur)
    return [np.array(s, dtype=np.float64) for s in subs]


def _resample(poly: np.ndarray, n: int) -> np.ndarray:
    seg = np.hypot(*np.diff(poly, axis=0).T)
    acc = np.concatenate([[0.0], np.cumsum(seg)])
    t = np.linspace(0.0, acc[-1], n)
    return np.stack([np.interp(t, acc, poly[:, 0]), np.interp(t, acc, poly[:, 1])], axis=1)


def _nearest(px: np.ndarray, edge: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Distance from each point in ``px`` to the polyline ``edge`` (densely sampled) and the index hit.

    ``|p - e|^2 = |p|^2 - 2 p.e + |e|^2``; ``|p|^2`` is constant per point, so the nearest sample is the
    argmin of ``[p, 1] . [-2 e, |e|^2]``: one matrix product per chunk (about 10x the broadcast
    difference, which made the first frame of a new size take seconds)."""
    aug_e = np.hstack([-2.0 * edge, (edge * edge).sum(axis=1, keepdims=True)]).T.copy()
    aug_p = np.hstack([px, np.ones((len(px), 1))])
    idx = np.empty(len(px), dtype=np.int64)
    for a in range(0, len(px), 4096):
        idx[a : a + 4096] = (aug_p[a : a + 4096] @ aug_e).argmin(axis=1)
    return np.hypot(*(px - edge[idx]).T), idx


def _box(a: np.ndarray, rad: int) -> np.ndarray:
    for ax in (0, 1):
        pad = [(rad + 1, rad) if i == ax else (0, 0) for i in range(2)]
        c = np.cumsum(np.pad(a, pad, mode="constant"), axis=ax)
        hi = [slice(None)] * 2
        lo = [slice(None)] * 2
        hi[ax] = slice(2 * rad + 1, None)
        lo[ax] = slice(0, -(2 * rad + 1))
        a = c[tuple(hi)] - c[tuple(lo)]
    return a


def _smooth_within(inside: np.ndarray, ys: np.ndarray, xs: np.ndarray, vals: np.ndarray, rad: int) -> np.ndarray:
    """Normalised box blur (x3) of per-pixel ``vals`` restricted to the ``inside`` region."""
    field = np.zeros(inside.shape)
    field[ys, xs] = vals
    w = inside.astype(np.float64)
    for _ in range(3):
        field = _box(field * w, rad) / np.maximum(_box(w, rad), 1e-9)
    return field[ys, xs]


@lru_cache(maxsize=8)
def _arm_coords(width_px: int, height_px: int) -> dict[str, np.ndarray | int]:
    """Streamline coordinates of every arm pixel: flat pixel index, ``u`` (0 tail .. 1 tip), ``s``
    (-1 .. 1 across), local arm width (px) and the arm's coarse fibre count."""
    scale = height_px / _VB_H
    ox = round((width_px - math.ceil(height_px * _VB_W / _VB_H)) / 2)
    subs = _svg_subpaths()
    out: dict[str, list] = {"idx": [], "u": [], "s": [], "width": [], "n": []}
    for arm_i, (sub, tip, tail) in enumerate(_ARMS):
        poly = (subs[sub] - (_VB_X, _VB_Y)) * scale + (ox, 0.0)
        tip_px = (np.array(tip) - (_VB_X, _VB_Y)) * scale + (ox, 0.0)
        tail_px = (np.array(tail) - (_VB_X, _VB_Y)) * scale + (ox, 0.0)
        i_tip = int(np.hypot(*(poly - tip_px).T).argmin())
        i_tail = int(np.hypot(*(poly - tail_px).T).argmin())
        ring = poly if np.allclose(poly[0], poly[-1]) else np.vstack([poly, poly[:1]])
        m = len(ring) - 1
        fwd = [(i_tail + k) % m for k in range((i_tip - i_tail) % m + 1)]
        bwd = [(i_tail - k) % m for k in range((i_tail - i_tip) % m + 1)]
        edges = []
        for path in (fwd, bwd):
            e = ring[path]
            n = max(32, int(np.hypot(*np.diff(e, axis=0).T).sum() * 1.5))
            edges.append(_resample(e, n))
        # the arm's pixels: its own outline rasterised (with a pen so the mask's antialiased rim is in)
        img = QImage(width_px, height_px, QImage.Format.Format_Grayscale8)
        img.fill(0)
        qp = QPainter(img)
        qp.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        path = QPainterPath(QPointF(*poly[0]))
        for x, y in poly[1:]:
            path.lineTo(x, y)
        path.closeSubpath()
        qp.setPen(QPen(QColor(theme.MASK_INK), 3.0))
        qp.setBrush(QColor(theme.MASK_INK))
        qp.drawPath(path)
        qp.end()
        raw = np.frombuffer(img.constBits(), dtype=np.uint8, count=img.sizeInBytes())
        inside = raw.reshape(height_px, img.bytesPerLine())[:, :width_px] > 0
        ys, xs = np.nonzero(inside)
        pts = np.stack([xs + 0.5, ys + 0.5], axis=1)
        d_a, i_a = _nearest(pts, edges[0])
        d_b, i_b = _nearest(pts, edges[1])
        tot = np.maximum(d_a + d_b, 1e-6)
        u_a, u_b = i_a / (len(edges[0]) - 1), i_b / (len(edges[1]) - 1)
        rad = max(1, round(height_px * SMOOTH_FRAC))
        u_f = _smooth_within(inside, ys, xs, (u_a * d_b + u_b * d_a) / tot, rad)
        s_f = _smooth_within(inside, ys, xs, (d_a - d_b) / tot, rad)
        s_f /= max(float(np.abs(s_f).max()), 1e-6)
        out["idx"].append(ys * width_px + xs)
        out["u"].append(np.clip(u_f, 0.0, 1.0))
        out["s"].append(np.clip(s_f, -1.0, 1.0) * (1 if arm_i == 0 else -1))
        out["width"].append(tot)
        out["n"].append(np.full(len(xs), max(3, round(float(np.percentile(tot, 99)) / FIBRE_PX))))
    res = {k: np.concatenate(v) for k, v in out.items()}
    a, b = FLOW_A, FLOW_B
    res["tau"] = np.arctan(res["u"] * math.sqrt(b / a)) / math.sqrt(a * b)  # integral of du / (a + b u^2)
    return res


def _arm_layer(c: dict, fibres: np.ndarray, seed: int, t: float) -> np.ndarray:
    """One fibre layer on the arms: brightness 0..1 per arm pixel at time ``t`` (turns)."""
    s, tau = c["s"], c["tau"]
    fs = (s + 1.0) * 0.5 * fibres + ARM_BRAID * np.sin(2 * np.pi * (1.9 * c["u"]) + 2.5 * s + seed)
    k, w0, w1 = _ridges(fs)
    table = _tables(256, seed, 3)
    total = np.zeros(len(s), dtype=np.float32)
    for kk, w in ((k, w0), (k + 1, w1)):
        centre = 2.0 * kk / fibres - 1.0  # this fibre's position across the arm
        speed = np.round(ARM_NMAX * np.clip(1.0 - centre * centre, 0.0, 1.0))  # Poiseuille, whole periods
        total += w * _lookup(table, (kk + 37 * seed) % 256, tau / ARM_PERIOD - speed * t)
    return total


# ------------------------------------------------------------------------------------ disk geometry
def _depth(v: np.ndarray) -> np.ndarray:
    """How far behind the hole a disk point at disk-frame ``v`` (far side positive) lies: 0 .. 1."""
    x = np.clip((v + LENS_SOFT) / (2.0 * LENS_SOFT), 0.0, 1.0)
    return x * x * (3.0 - 2.0 * x)


def _px_per(field: np.ndarray) -> np.ndarray:
    """Screen px per unit of ``field`` (NaN-safe: where a neighbour is missing, the other side is used)."""
    gy0, gx0 = np.diff(field, axis=0), np.diff(field, axis=1)
    gy = np.fmax(
        np.abs(np.pad(gy0, ((1, 0), (0, 0)), constant_values=np.nan)),
        np.abs(np.pad(gy0, ((0, 1), (0, 0)), constant_values=np.nan)),
    )
    gx = np.fmax(
        np.abs(np.pad(gx0, ((0, 0), (1, 0)), constant_values=np.nan)),
        np.abs(np.pad(gx0, ((0, 0), (0, 1)), constant_values=np.nan)),
    )
    g = np.hypot(np.nan_to_num(gx, nan=0.0), np.nan_to_num(gy, nan=0.0))
    return 1.0 / np.maximum(g, 1e-6)


@lru_cache(maxsize=8)
def _lens_fields(width_px: int, height_px: int) -> dict[str, object]:
    """The lensed disk, solved once per size, on a box around the core. For the ``back`` layer (the far
    disk's images: the arch over the shadow and the thin band under it) and the ``front`` layer (the near
    disk, crossing in front): per box pixel the source ``ln rho`` and ``phi`` (phi counter-clockwise on
    screen, as the flat disk of "fibres"), px per unit ln rho (aliasing) and the antialiased coverage."""
    centre, r = dot_center(QRectF(0, 0, width_px, height_px))
    half = math.ceil(r * (DISK_OUT + 0.25)) + 2
    x0, x1 = max(0, int(centre.x()) - half), min(width_px, int(centre.x()) + half + 1)
    y0, y1 = max(0, int(centre.y()) - half), min(height_px, int(centre.y()) + half + 1)
    yy, xx = np.mgrid[y0:y1, x0:x1].astype(np.float64)
    dx, dy = (xx + 0.5 - centre.x()) / r, (yy + 0.5 - centre.y()) / r
    tr = math.radians(DISK_TILT)
    X = dx * math.cos(tr) - dy * math.sin(tr)  # along the disk's major axis
    Y = -(dx * math.sin(tr) + dy * math.cos(tr))  # across it, up = far side, not squashed
    q = np.maximum(np.hypot(X, Y), 1e-3)
    # beta = theta * (1 - s / q2): deflection s / q2 * |theta| = (s / LENS_E**2) * LENS_E * (LENS_E / q)**LENS_P,
    # faded along the disk's axis
    q2 = q * q**LENS_P * LENS_E ** (1.0 - LENS_P) / np.exp(-(np.abs(X / LENS_RANGE) ** LENS_EDGE))
    e2 = LENS_E * LENS_E
    # roots of g(s) = e2 * depth(v(s)) - s over s in [0, e2]: every image of the disk at this pixel
    ss = np.linspace(0.0, e2, _LENS_K)[:, None, None]
    vs = Y[None] * (1.0 - ss / q2[None]) / DISK_FLAT
    g = e2 * _depth(vs) - ss
    ga, gb = g[:-1], g[1:]
    cross = (ga >= 0) & (gb <= 0) & ((ga > 0) | (gb < 0)) | (ga <= 0) & (gb >= 0) & ((ga < 0) | (gb > 0))
    cross |= (np.arange(_LENS_K - 1)[:, None, None] == _LENS_K - 2) & (np.abs(gb) < 1e-12)  # root at s = e2
    frac = np.where(np.abs(ga - gb) > 1e-12, ga / np.where(np.abs(ga - gb) > 1e-12, ga - gb, 1.0), 0.0)
    s_root = ss[:-1] + np.clip(frac, 0.0, 1.0) * (ss[1] - ss[0])
    f = 1.0 - s_root / q2[None]
    u_r, v_r = X[None] * (1.0 - LENS_XK * s_root / q2[None]), Y[None] * f / DISK_FLAT
    rho_r = np.hypot(u_r, v_r)
    lo, hi = math.log(DISK_IN), math.log(DISK_OUT)
    on_disk = cross & (rho_r > DISK_IN * 0.85) & (rho_r < DISK_OUT * 1.15)
    out: dict[str, object] = {"box": (x0, y0, x1, y1)}
    for name, pick in (
        ("back", on_disk & (v_r > 0.0) & ((f > 0.0) | (Y[None] < 0.0))),
        ("front", on_disk & (v_r <= 0.0) & (f > 0.0)),
    ):
        # back: the strongest-lensed image (largest s); front: the least-lensed image (smallest s)
        key = np.where(pick, s_root, -np.inf if name == "back" else np.inf)
        k = key.argmax(axis=0) if name == "back" else key.argmin(axis=0)
        have = np.take_along_axis(pick, k[None], 0)[0]
        u = np.where(have, np.take_along_axis(u_r, k[None], 0)[0], np.nan)
        v = np.where(have, np.take_along_axis(v_r, k[None], 0)[0], np.nan)
        lr = np.log(np.maximum(np.hypot(u, v), 1e-3))
        pxl = _px_per(lr)
        cov = np.clip((lr - lo) * pxl + 0.5, 0.0, 1.0) * np.clip((hi - lr) * pxl + 0.5, 0.0, 1.0)
        if name == "front":  # its far edge (v = 0) is hard: soften it over one pixel
            cov *= np.clip(-v * _px_per(v) + 0.5, 0.0, 1.0)
        cov = np.where(have, cov, 0.0)
        sel = cov > 0.0
        out[name] = {
            "sel": sel,
            "lr": lr[sel],
            "phi": np.arctan2(v[sel], u[sel]),
            "px": pxl[sel],
            "cov": cov.astype(np.float32),
        }
    return out


def _ring_layer(
    lr: np.ndarray, phi: np.ndarray, lo: float, hi: float, fibres: int, inflow: int, seed: int, t: float
) -> np.ndarray:
    """Circular fibres between radii ``e**lo .. e**hi``: Keplerian turning, ``inflow`` fibres per turn
    drifting inward. Fibre identity ``j`` moves with the gas; its tables repeat every ``inflow`` fibres
    and its phase depends only on where its centre is, so ``t = 0`` and ``t = 1`` match exactly."""
    span = hi - lo
    fs = (lr - lo) / span * fibres
    chi = fs + inflow * t  # material coordinate: the gas drifts to smaller fs
    j, w0, w1 = _ridges(chi)
    table = _tables(64, seed, 6)
    a = 1.5 * span / fibres
    omega_in = 2 * np.pi * DISK_TURNS_OUT * math.exp(1.5 * (math.log(DISK_OUT) - lo))  # rad / turn at fs = 0
    total = np.zeros(lr.shape, dtype=np.float32)
    for jj, w in ((j, w0), (j + 1, w1)):
        fc = jj - inflow * t  # this fibre's centre now
        theta = -(omega_in / inflow) * (1.0 - np.exp(-a * fc)) / a  # d theta / dt = omega(rho_centre)
        total += w * _lookup(table, (jj % inflow) * 7 + seed % 7, (phi - theta) / (2 * np.pi))
    return total


def _fade(px_per_fibre: np.ndarray) -> np.ndarray:
    """Texture contrast: full where fibres are >= ~1.6 px apart, soft (not gone) where they converge and would alias."""
    return (0.3 + 0.7 * np.clip((px_per_fibre - 0.6) / 1.0, 0.0, 1.0)).astype(np.float32)


# ------------------------------------------------------------------------------------------- render
def _paint_layer(
    size: QRectF,
    brush: QBrush,
    shape: QImage,
    dark_img: QImage | None,
    glow_img: QImage | None,
) -> QImage:
    img = QImage(int(size.width()), int(size.height()), QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    try:
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.fillRect(size, brush)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
        p.drawImage(0, 0, shape)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceAtop)
        for extra in (dark_img, glow_img):
            if extra is not None:
                p.drawImage(0, 0, extra)
    finally:
        p.end()
    return img


def _full(wpx: int, hpx: int, box: tuple[int, int, int, int], sel: np.ndarray, vals: np.ndarray) -> np.ndarray:
    """Per-pixel ``vals`` (on the selected box pixels) placed into a full ``hpx`` x ``wpx`` field."""
    x0, y0, x1, y1 = box
    out = np.zeros((hpx, wpx), dtype=np.float32)
    sub = out[y0:y1, x0:x1]
    sub[sel] = vals
    return out


@lru_cache(maxsize=16)
def _core_masks(wpx: int, hpx: int, color_rgb: int) -> tuple[QImage, QImage]:
    """Coverage of the back (lensed far disk) and front (near disk) layers as alpha masks."""
    lf = _lens_fields(wpx, hpx)
    x0, y0, x1, y1 = lf["box"]
    res = []
    for name in ("back", "front"):
        cov = np.zeros((hpx, wpx), dtype=np.float32)
        cov[y0:y1, x0:x1] = lf[name]["cov"]
        res.append(_shade_image(cov, QColor.fromRgb(color_rgb)))
    return res[0], res[1]


def _shades(value: np.ndarray, contrast: np.ndarray, shadow: QColor, glow: QColor) -> tuple[QImage, QImage]:
    dark = DARK_DEPTH * contrast * (1.0 - value)
    bright = GLOW * contrast * np.clip((value - 0.45) / 0.55, 0.0, 1.0) ** 1.5
    return _shade_image(dark, shadow), _shade_image(bright, glow)


def render_orbit(
    width: int, height: int, angle: float, *, dark: bool | None = None, dpr: float = 1.0, scheme: str = DEFAULT_SCHEME
) -> QImage:
    """One frame, ``width`` x ``height`` logical px at ``dpr``; ``angle`` (deg) is the orbit phase (one
    full turn loops). The light is fixed; the fibres (the gas) move."""
    wpx, hpx = max(1, round(width * dpr)), max(1, round(height * dpr))
    base, highlight, receding, shadow = theme.logo_orbit_colors(dark=dark, scheme=scheme)
    full = QRectF(0, 0, wpx, hpx)
    centre, r = dot_center(full)
    textured = hpx >= GAS_MIN_PX
    grad = QConicalGradient(centre, STATIC_ANGLE if textured else angle)
    grad.setColorAt(0.00, highlight)
    grad.setColorAt(0.10, base)
    grad.setColorAt(0.50, receding)
    grad.setColorAt(0.90, base)
    grad.setColorAt(1.00, highlight)
    light = QBrush(grad)
    arm_sh = back_sh = front_sh = (None, None)
    if textured:
        t = (angle / 360.0) % 1.0
        c = _arm_coords(wpx, hpx)
        n = c["n"].astype(np.float64)
        val = 0.55 * _arm_layer(c, n, 1, t) + 0.45 * _arm_layer(c, np.round(n * FINE_RATIO), 2, t)
        contrast = _fade(c["width"] / (n * FINE_RATIO) * 1.4)
        flat_v = np.zeros(hpx * wpx, dtype=np.float32)
        flat_c = np.zeros(hpx * wpx, dtype=np.float32)
        flat_v[c["idx"]] = val
        flat_c[c["idx"]] = contrast
        arm_sh = _shades(flat_v.reshape(hpx, wpx), flat_c.reshape(hpx, wpx), shadow, highlight)
        lf = _lens_fields(wpx, hpx)
        lo, hi = math.log(DISK_IN), math.log(DISK_OUT)
        nf = max(3, round(r * (DISK_OUT - DISK_IN) * DISK_FLAT / FIBRE_PX * 1.6))
        nf2 = round(nf * FINE_RATIO)
        sh = []
        for name in ("back", "front"):
            L = lf[name]
            v = 0.55 * _ring_layer(L["lr"], L["phi"], lo, hi, nf, DISK_INFLOW, 3, t)
            v += 0.45 * _ring_layer(L["lr"], L["phi"], lo, hi, nf2, round(DISK_INFLOW * FINE_RATIO), 4, t)
            con = _fade(L["px"] * (hi - lo) / nf2 * 1.4)
            sh.append(
                _shades(
                    _full(wpx, hpx, lf["box"], L["sel"], v),
                    _full(wpx, hpx, lf["box"], L["sel"], con),
                    shadow,
                    highlight,
                )
            )
        back_sh, front_sh = sh
    back_mask, front_mask = _core_masks(wpx, hpx, 0xFFFFFF)
    img = QImage(wpx, hpx, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    try:
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        halo = QRadialGradient(centre, r * HALO_FRAC)
        halo.setColorAt(0.0, theme.with_alpha(highlight, 0.30))
        halo.setColorAt(0.45, theme.with_alpha(highlight, 0.10))
        halo.setColorAt(1.0, theme.with_alpha(highlight, 0.0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(halo)
        p.drawEllipse(centre, r * HALO_FRAC, r * HALO_FRAC)
        arms = _paint_layer(full, light, _mask(wpx, hpx), *arm_sh)
        ap = QPainter(arms)  # the mark's own dot: replaced by the black hole
        ap.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        ap.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
        ap.setPen(Qt.PenStyle.NoPen)
        ap.setBrush(shadow)
        ap.drawEllipse(centre, r * 1.03, r * 1.03)
        ap.end()
        p.drawImage(0, 0, arms)
        void = QRadialGradient(centre, r * VOID_R)  # the dark the arch spans (no disk light reaches it)
        void.setColorAt(0.0, theme.with_alpha(shadow, VOID_ALPHA))
        void.setColorAt(SHADOW_R / VOID_R, theme.with_alpha(shadow, VOID_ALPHA))
        void.setColorAt(1.0, theme.with_alpha(shadow, 0.0))
        p.setBrush(void)
        p.drawEllipse(centre, r * VOID_R, r * VOID_R)
        p.drawImage(0, 0, _paint_layer(full, light, back_mask, *back_sh))
        p.setBrush(shadow)
        p.drawEllipse(centre, r * SHADOW_R, r * SHADOW_R)
        p.drawImage(0, 0, _paint_layer(full, light, front_mask, *front_sh))
    finally:
        p.end()
    img.setDevicePixelRatio(dpr)
    return img


class OrbitMark(QObject):
    """Animation state for the mark; emits :attr:`changed` per frame while it moves."""

    changed = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._angle = STATIC_ANGLE
        self._busy = False
        self._hover = False
        self._active = True
        self._speed = 360.0 / IDLE_PERIOD_S  # deg/s, eased toward the target
        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._sync_timer()

    # ------------------------------------------------------------------ state
    @property
    def angle(self) -> float:
        return self._angle

    @property
    def busy(self) -> bool:
        return self._busy

    @property
    def hover(self) -> bool:
        return self._hover

    @property
    def running(self) -> bool:
        return self._timer.isActive()

    def target_speed(self) -> float:
        """Degrees per second: the fastest of idle, hover (while hovered) and busy (while agents run)."""
        period = IDLE_PERIOD_S
        if self._hover:
            period = min(period, HOVER_PERIOD_S)
        if self._busy:
            period = min(period, BUSY_PERIOD_S)
        return 360.0 / period

    def set_busy(self, busy: bool) -> None:
        if bool(busy) != self._busy:
            self._busy = bool(busy)
            self._sync_timer()

    def set_hover(self, hover: bool) -> None:
        """True while the mark's button is hovered or keyboard-focused: the orbit speeds up (eased)."""
        if bool(hover) != self._hover:
            self._hover = bool(hover)
            self._sync_timer()

    def set_active(self, active: bool) -> None:
        """False while the window is inactive, minimised or the mark is hidden: the orbit pauses."""
        if bool(active) != self._active:
            self._active = bool(active)
            self._sync_timer()

    def _sync_timer(self) -> None:
        if not flash.animations_enabled():
            self._timer.stop()
            self._angle = STATIC_ANGLE
            return
        if not self._active:
            self._timer.stop()
            return
        self._timer.setInterval(BUSY_FRAME_MS if (self._busy or self._hover) else IDLE_FRAME_MS)
        if not self._timer.isActive():
            self._clock.start()
            self._timer.start()

    def advance(self, dt: float) -> None:
        """Move the light by ``dt`` seconds (eased speed); public so tests can drive it."""
        dt = max(0.0, min(dt, 0.5))  # a long stall must not spin the mark
        target = self.target_speed()
        self._speed += (target - self._speed) * (1.0 - math.exp(-dt / SPEED_EASE_S))
        self._angle = (self._angle + self._speed * dt) % 360.0  # counter-clockwise: the arms flow into their tips
        self.changed.emit()

    def _tick(self) -> None:
        dt = self._clock.restart() / 1000.0
        self.advance(dt)


# ------------------------------------------------------------------------------------- frame cache
#: Frames per pre-rendered loop: at most this many, fewer when one frame is large (memory cap below).
LOOP_FRAMES: Final = 96
LOOP_MIN_FRAMES: Final = 24
#: Memory budgets (bytes of 32-bit pixels): one loop, and all cached loops together.
LOOP_BYTES_CAP: Final = 40 * 1024 * 1024
CACHE_BYTES_CAP: Final = 64 * 1024 * 1024
CACHE_MAX_LOOPS: Final = 3
#: Below this blend weight a crossfade shows the nearer frame alone (no compositing).
_BLEND_EPS: Final = 1.0 / 64


def loop_frame_count(wpx: int, hpx: int, wanted: int | None = None) -> int:
    """How many frames a ``wpx`` x ``hpx`` (device px) loop keeps: ``wanted``, capped by
    :data:`LOOP_BYTES_CAP`, never below :data:`LOOP_MIN_FRAMES` (unless fewer are wanted)."""
    per = max(1, int(wpx) * int(hpx) * 4)
    wanted = LOOP_FRAMES if wanted is None else int(wanted)
    return max(1, min(wanted, max(LOOP_MIN_FRAMES, LOOP_BYTES_CAP // per)))


def _build_order(n: int, start: int) -> list[int]:
    """Coarse to fine from ``start``: every frame once, so a partly built loop covers the whole turn."""

    def coarseness(i: int) -> int:
        return n if i == 0 else i & -i

    return [(start + i) % n for i in sorted(range(n), key=lambda i: (-coarseness(i), i))]


_POOL: QThreadPool | None = None


def _pool() -> QThreadPool:
    """One worker thread for frame rendering (never competes with the core's calls)."""
    global _POOL
    if _POOL is None or not shiboken6.isValid(_POOL):
        app = QCoreApplication.instance()
        _POOL = QThreadPool(app)
        _POOL.setMaxThreadCount(1)
        if app is not None:
            app.aboutToQuit.connect(stop_frame_rendering)  # no frame may land while the app tears down
    return _POOL


def stop_frame_rendering(timeout_ms: int = 2000) -> None:
    """Cancel every loop's fill and wait for the frame in flight (app quit, tests)."""
    for loop in _LOOPS.values():
        loop.cancel()
    if _POOL is not None and shiboken6.isValid(_POOL):
        _POOL.clear()
        _POOL.waitForDone(timeout_ms)


def render_orbit_async(
    width: int,
    height: int,
    angle: float,
    *,
    on_result: Callable[[QImage], None],
    context: QObject | None = None,
    dark: bool | None = None,
    scheme: str = DEFAULT_SCHEME,
) -> None:
    """:func:`render_orbit` (dpr 1) on the frame worker; ``on_result`` runs on the calling thread."""
    dark = theme.is_dark() if dark is None else bool(dark)
    run_async(
        lambda: render_orbit(width, height, angle, dark=dark, scheme=scheme),
        on_result=on_result,
        on_error=lambda exc: logger.debug("orbit render failed: %s", exc),
        context=context,
        pool=_pool(),
    )


_PAINT_WARMED = False


def _warm_draw() -> None:
    src = QImage(256, 256, QImage.Format.Format_ARGB32_Premultiplied)
    src.fill(Qt.GlobalColor.transparent)
    dst = QImage(320, 320, QImage.Format.Format_ARGB32_Premultiplied)
    dst.fill(Qt.GlobalColor.transparent)
    p = QPainter(dst)
    try:
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        p.setOpacity(0.5)
        p.drawImage(QRectF(dst.rect()), src, QRectF(src.rect()))
    finally:
        p.end()


def warm_painting() -> None:
    """Once per process, on the frame worker: one large scaled ``drawImage``. Qt's raster engine pays a
    one-off ~100 ms setup on the first large image blend in a process (whichever thread does it); doing
    it here keeps that off the GUI thread's first paint of a cached frame."""
    global _PAINT_WARMED
    if _PAINT_WARMED:
        return
    _PAINT_WARMED = True
    run_async(_warm_draw, on_error=lambda exc: logger.debug("paint warm-up failed: %s", exc), pool=_pool())


class OrbitLoop(QObject):
    """One seamless orbit pre-rendered as :attr:`n` frames: frame ``i`` is :func:`render_orbit` at
    ``phase + i * 360 / n`` (``phase`` defaults to :data:`STATIC_ANGLE`, so frame 0 is the still pose).

    Frames are built lazily: :meth:`build` (synchronous), or :meth:`fill`, which renders the missing ones
    on a worker thread coarse to fine (``render_orbit`` only touches ``QImage`` and numpy) and emits
    :attr:`frameReady` on the GUI thread per frame. Painting is then a blit: :meth:`compose` returns the
    frame for an orbit angle, crossfaded between the two nearest built frames. Create it on the GUI
    thread (through :func:`orbit_frames`, which caches loops).
    """

    frameReady = Signal(int)

    def __init__(
        self,
        width: int,
        height: int,
        n: int,
        *,
        dark: bool,
        dpr: float,
        scheme: str = DEFAULT_SCHEME,
        phase: float = STATIC_ANGLE,
    ) -> None:
        super().__init__()
        self.width, self.height = max(1, int(width)), max(1, int(height))
        self.dark, self.dpr, self.scheme = bool(dark), float(dpr), scheme
        self.n = max(1, int(n))
        self.phase = float(phase)
        self.renders = 0  # frames rendered into this loop (tests: no render after the first loop)
        self._frames: list[QImage | None] = [None] * self.n
        self._built: list[int] = []  # sorted indices of the built frames
        self._queue: list[int] = []
        self._pending = False
        self._token = 0
        self._scratch: tuple[QImage, ...] | None = None

    # -- geometry / bookkeeping
    @property
    def size_px(self) -> tuple[int, int]:
        return max(1, round(self.width * self.dpr)), max(1, round(self.height * self.dpr))

    def frame_bytes(self) -> int:
        w, h = self.size_px
        return w * h * 4

    def planned_bytes(self) -> int:
        return self.n * self.frame_bytes()

    def built_count(self) -> int:
        return len(self._built)

    def complete(self) -> bool:
        return len(self._built) == self.n

    def is_built(self, index: int) -> bool:
        return self._frames[index % self.n] is not None

    def busy(self) -> bool:
        """True while :meth:`fill` has a frame in flight."""
        return self._pending

    def angle_of(self, index: int) -> float:
        return (self.phase + (index % self.n) * 360.0 / self.n) % 360.0

    def position(self, angle: float) -> float:
        """Fractional frame index of orbit ``angle`` (``0 <= position < n``)."""
        return ((float(angle) - self.phase) % 360.0) / 360.0 * self.n

    def nearest_index(self, angle: float) -> int:
        return round(self.position(angle)) % self.n

    # -- building
    def _store(self, index: int, image: QImage) -> None:
        if self._frames[index] is None:
            self._frames[index] = image
            bisect.insort(self._built, index)
            self.renders += 1
            self.frameReady.emit(index)

    def build(self, index: int) -> QImage:
        """Frame ``index``, rendered now (on this thread) if it is not built yet."""
        index %= self.n
        if self._frames[index] is None:
            img = render_orbit(
                self.width, self.height, self.angle_of(index), dark=self.dark, dpr=self.dpr, scheme=self.scheme
            )
            self._store(index, img)
        frame = self._frames[index]
        assert frame is not None
        return frame

    def build_all(self) -> None:
        for i in range(self.n):
            self.build(i)

    def fill(self, start_angle: float | None = None, *, limit: int | None = None) -> None:
        """Render the missing frames on the worker thread, coarse to fine from the frame nearest
        ``start_angle``; ``limit`` caps how many (e.g. 1: only the still frame under reduced motion)."""
        start = 0 if start_angle is None else self.nearest_index(start_angle)
        order = [i for i in _build_order(self.n, start) if self._frames[i] is None]
        self._queue = order[:limit] if limit is not None else order
        if not self._pending:
            _mask(*self.size_px)  # warm the silhouette on the GUI thread
            self._next()

    def cancel(self) -> None:
        """Stop :meth:`fill` after the frame in flight (which is still kept)."""
        self._queue = []
        self._token += 1

    def _next(self) -> None:
        while self._queue and self._frames[self._queue[0]] is not None:
            self._queue.pop(0)
        if not self._queue:
            self._pending = False
            return
        index = self._queue.pop(0)
        self._pending = True
        token = self._token
        args = (self.width, self.height, self.angle_of(index))
        kwargs = {"dark": self.dark, "dpr": self.dpr, "scheme": self.scheme}
        run_async(
            lambda: render_orbit(*args, **kwargs),
            on_result=lambda img, i=index, t=token: self._on_frame(i, img, t),
            on_error=lambda exc, t=token: self._on_error(exc, t),
            context=self,
            pool=_pool(),
        )

    def _on_frame(self, index: int, image: QImage, token: int) -> None:
        self._store(index, image)
        self._pending = False
        if token == self._token:
            self._next()

    def _on_error(self, exc: BaseException, token: int) -> None:
        logger.debug("orbit frame failed: %s", exc)
        self._pending = False
        self._queue = []

    # -- painting
    def pair(self, angle: float) -> tuple[QImage | None, QImage | None, float]:
        """The built frames either side of ``angle`` and the weight of the second: ``(a, b, t)``.
        ``b`` is None when only one frame is built; ``a`` is None when none is."""
        if not self._built:
            return None, None, 0.0
        pos = self.position(angle)
        k = bisect.bisect_right(self._built, pos)
        lower = self._built[k - 1] if k > 0 else self._built[-1] - self.n
        upper = self._built[k] if k < len(self._built) else self._built[0] + self.n
        a = self._frames[lower % self.n]
        if lower % self.n == upper % self.n:
            return a, None, 0.0
        return a, self._frames[upper % self.n], (pos - lower) / (upper - lower)

    def compose(self, angle: float) -> QImage | None:
        """The frame for ``angle``: the nearest built one, or a linear crossfade of the two nearest
        (premultiplied lerp, so the mark's overall opacity never dips between frames). The crossfade
        is returned in a scratch image reused by the next call: paint it before calling again."""
        a, b, t = self.pair(angle)
        if a is None or b is None or t < _BLEND_EPS:
            return a
        if t > 1.0 - _BLEND_EPS:
            return b
        if self._scratch is None or self._scratch[0].size() != a.size():
            self._scratch = tuple(QImage(a.size(), QImage.Format.Format_ARGB32_Premultiplied) for _ in range(2))
        scratch, second = self._scratch
        # Plus with a painter opacity interpolates toward the saturated sum, so scale each frame on its
        # own transparent image first (SourceOver on transparent = frame x opacity), then add them.
        for img, src, weight in ((scratch, a, 1.0 - t), (second, b, t)):
            img.setDevicePixelRatio(1.0)
            img.fill(Qt.GlobalColor.transparent)
            p = QPainter(img)
            try:
                p.setOpacity(weight)
                p.drawImage(QRectF(img.rect()), src, QRectF(src.rect()))
            finally:
                p.end()
        p = QPainter(scratch)
        try:
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)
            p.drawImage(0, 0, second)
        finally:
            p.end()
        scratch.setDevicePixelRatio(a.devicePixelRatio())
        return scratch


_LOOPS: OrderedDict[tuple, OrbitLoop] = OrderedDict()


def orbit_frames(
    width: int,
    height: int,
    n_frames: int | None = None,
    *,
    dark: bool | None = None,
    dpr: float = 1.0,
    scheme: str = DEFAULT_SCHEME,
) -> OrbitLoop:
    """The cached :class:`OrbitLoop` for this size / scheme / dpr / colours (created empty on a miss;
    build it with :meth:`OrbitLoop.fill` or :meth:`OrbitLoop.build`). The least recently used loops are
    dropped beyond :data:`CACHE_MAX_LOOPS` or :data:`CACHE_BYTES_CAP`."""
    dark = theme.is_dark() if dark is None else bool(dark)
    dpr = float(dpr) or 1.0
    wpx, hpx = max(1, round(width * dpr)), max(1, round(height * dpr))
    n = loop_frame_count(wpx, hpx, LOOP_FRAMES if n_frames is None else n_frames)
    colours = tuple(c.rgba() for c in theme.logo_orbit_colors(dark=dark, scheme=scheme))
    key = (int(width), int(height), round(dpr, 3), n, dark, scheme, colours)
    loop = _LOOPS.get(key)
    if loop is not None:
        _LOOPS.move_to_end(key)
        return loop
    loop = OrbitLoop(width, height, n, dark=dark, dpr=dpr, scheme=scheme)
    _LOOPS[key] = loop
    while len(_LOOPS) > 1 and (
        len(_LOOPS) > CACHE_MAX_LOOPS or sum(x.planned_bytes() for x in _LOOPS.values()) > CACHE_BYTES_CAP
    ):
        _key, old = _LOOPS.popitem(last=False)
        old.cancel()  # its holder may still paint the frames it has (scaled, while a new loop builds)
    return loop


def cached_loops() -> list[OrbitLoop]:
    return list(_LOOPS.values())


def clear_frame_cache() -> None:
    """Drop every cached loop after stopping their fills (tests; a palette switch makes new keys anyway)."""
    stop_frame_rendering()
    _LOOPS.clear()


# ------------------------------------------------------------------------------------- still-frame disk cache
#: Overrides where still frames persist between launches: a directory, or "off". Unset: the app's cache
#: dir (``QStandardPaths.CacheLocation``/``orbit_frames``), except on the headless ``offscreen`` platform
#: (tests, renders), which never persists.
FRAME_CACHE_ENV: Final = "SCIGENT_QT_FRAME_CACHE"
#: Bump when a frame's look changes in a way the module stamp below would not catch.
FRAME_CACHE_VERSION: Final = 1
_DISK_MAGIC: Final = b"SGOF1\0"
_DISK_HEADER: Final = 6 + 8  # magic + width, height (uint32 little endian)
#: Ceiling on the still-frame directory. A frame is up to ~450 KB, so this keeps a few dozen current
#: frames (sizes x schemes x palettes); past it the oldest-written current frames go first.
FRAME_CACHE_DISK_CAP: Final = 24 * 1024 * 1024
#: A ``.tmp`` older than this is a write a crashed or killed process never renamed into place.
_STALE_TMP_S: Final = 600.0


def frame_cache_dir() -> Path | None:
    """Where still frames persist (see :data:`FRAME_CACHE_ENV`); ``None`` when disabled."""
    forced = os.environ.get(FRAME_CACHE_ENV, "").strip()
    if forced:
        return None if forced.lower() in {"0", "off", "none", "false"} else Path(forced)
    if QGuiApplication.platformName() == "offscreen":
        return None
    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.CacheLocation)
    return Path(base) / "orbit_frames" if base else None


@lru_cache(maxsize=1)
def _module_stamp() -> str:
    """Changes whenever this module changes (a new render must never show a stale frame)."""
    try:
        st = os.stat(__file__)
        return f"{st.st_size}-{st.st_mtime_ns}"
    except OSError:
        return "0"


@lru_cache(maxsize=1)
def _stamp_tag() -> str:
    """The cache generation in a file name: every frame written by another module stamp or cache version
    carries a different tag, so pruning can tell stale files from current ones without reading them."""
    return hashlib.sha1(f"{FRAME_CACHE_VERSION}:{_module_stamp()}".encode()).hexdigest()[:10]


def _still_path(loop: OrbitLoop) -> Path | None:
    root = frame_cache_dir()
    if root is None:
        return None
    colours = tuple(c.rgba() for c in theme.logo_orbit_colors(dark=loop.dark, scheme=loop.scheme))
    key = (FRAME_CACHE_VERSION, _module_stamp(), *loop.size_px, loop.dark, loop.scheme, colours, loop.phase)
    digest = hashlib.sha1(repr(key).encode("utf-8")).hexdigest()[:20]
    return root / f"still-{_stamp_tag()}-{loop.size_px[1]}-{digest}.bin"


def prune_frame_cache(root: Path, *, keep: Path | None = None, cap_bytes: int = FRAME_CACHE_DISK_CAP) -> None:
    """Bound the still-frame directory: drop every frame from another stamp (no launch of this build will
    ever read it), abandoned ``.tmp`` writes, and then the oldest-written current frames until the rest
    fit ``cap_bytes``. ``keep`` (the frame just written) is never evicted. Best effort: a file another
    process removes or holds open is skipped."""
    try:
        entries = list(root.iterdir())
    except OSError:
        return
    now = time.time()
    current_prefix = f"still-{_stamp_tag()}-"
    live: list[tuple[float, int, Path]] = []
    for path in entries:
        name = path.name
        try:
            st = path.stat()
            if name.endswith(".tmp"):
                if name.startswith("still-") and now - st.st_mtime > _STALE_TMP_S:
                    path.unlink()
            elif name.startswith("still-") and name.endswith(".bin"):
                if not name.startswith(current_prefix):
                    path.unlink()
                else:
                    live.append((st.st_mtime, st.st_size, path))
        except OSError:
            continue
    total = sum(size for _mtime, size, _path in live)
    for _mtime, size, path in sorted(live):
        if total <= cap_bytes:
            break
        if keep is not None and path == keep:
            continue
        try:
            path.unlink()
        except OSError:
            continue
        total -= size


def load_still_frame(loop: OrbitLoop) -> bool:
    """Put the persisted frame 0 (the still pose) into ``loop`` if it is not built yet; True when it was
    loaded. A raw premultiplied ARGB32 read (about a millisecond), so it may run inside a paint."""
    if loop.is_built(0):
        return False
    path = _still_path(loop)
    if path is None:
        return False
    try:
        data = path.read_bytes()
    except OSError:
        return False
    w, h = loop.size_px
    if len(data) != _DISK_HEADER + w * h * 4 or data[:6] != _DISK_MAGIC or struct.unpack("<II", data[6:14]) != (w, h):
        return False
    img = QImage(data[_DISK_HEADER:], w, h, w * 4, QImage.Format.Format_ARGB32_Premultiplied).copy()
    img.setDevicePixelRatio(loop.dpr)
    loop._store(0, img)
    return True


def _write_atomic(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(payload)
    os.replace(tmp, path)


def save_still_frame(loop: OrbitLoop) -> None:
    """Persist ``loop``'s frame 0 for the next launch (written on the frame worker, atomically)."""
    path = _still_path(loop)
    if path is None or not loop.is_built(0) or path.exists():
        return
    img = loop.build(0).convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    w, h = img.width(), img.height()
    rows = img.constBits().tobytes()
    bpl = img.bytesPerLine()
    pixels = rows if bpl == w * 4 else b"".join(rows[y * bpl : y * bpl + w * 4] for y in range(h))
    payload = _DISK_MAGIC + struct.pack("<II", w, h) + pixels

    def _write_and_prune() -> None:
        _write_atomic(path, payload)
        prune_frame_cache(path.parent, keep=path)

    run_async(
        _write_and_prune,
        on_error=lambda exc: logger.debug("orbit still frame not cached: %s", exc),
        pool=_pool(),
    )

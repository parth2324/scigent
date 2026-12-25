"""Build the scigent app-icon set from the black-hole mark (dev-time tool).

Run: ``QT_QPA_PLATFORM=offscreen python branding/tools/make_icons.py``

Design (user, 2026-12-23: "the logo i see on task bar should be like a frame from the actual seq, it
seems unusually brighter"): the icon is the app's own logo, ``scigent/platforms/qt/shell/logo_orbit.py``
(the S as a gold black hole), as one TRUE frame of the animation: ``render_orbit`` at
``logo_orbit.STATIC_ANGLE`` in the ``"warm"`` scheme, untouched. Colours come from
``theme.LOGO_ORBIT_WARM`` (``base, highlight, receding, shadow``); this file holds no colour literal.

* **tile**: a superellipse ("squircle", n = 5, corners read as a ~22% radius), flat, in the render's own
  near-black (the hole's ``shadow``). No lift, no rim, no glow. The mark fits an inner box with 13% padding
  on each side (``logo_orbit`` centres it by its bbox; the S is point-symmetric).
* **large** (> 32 px): the frame is rendered at each icon's own box size and composited pixel-aligned:
  no resampling, no sharpening, so the icon is exactly what the app paints at that size. A box below
  ``logo_orbit.GAS_MIN_PX`` (the 40/48/64 px icons) would get the untextured lit form, so there the frame
  is rendered at an integer multiple (device pixel ratio ``f``) and box-averaged by ``f``: the same frame,
  its mean colour preserved exactly.
* **small** (<= 32 px): the fine fibres and the lens cannot survive, so a pure-vector form: the S's two arms
  (dilated: stroked in their own colour with round joins), the mark's dot replaced by a dark void, a tilted
  disk across it and a dark core on the disk, enlarged a little (``SMALL_CORE``) so the core reads at
  16-24 px. Its two fills are MEASURED from the real frame (the mean colour of the frame's arms and of its
  disk), so the small icon is as bright as the animation, not the palette's brightest gold.
* **dark**: ``scigent-dark-N.png`` / ``scigent-tile-dark*.svg`` are kept for packaging; with the flat
  tile they are the same artwork.
* **template**: the S silhouette (unchanged): black mark on transparent, ~6% padding, for the macOS
  menu bar (``*Template.png``) and system trays.

``scigent-tile{,-dark,-macos}.svg`` and the hicolor scalable icon are the vector squircle with the frame
(rendered at :data:`EMBED_PX`) embedded as a PNG ``<image>``; the small and template SVGs are pure vector.
The script prints a brightness report: the mean luminance of the mark region of the 256 px icon against a
256 px ``render_orbit`` frame on the same background (must agree within a few %). Output is deterministic
for a given PySide6/Pillow/numpy. Outputs go to ``icons/``; the contact sheet goes to ``preview/``.

At the end it runs ``branding/tools/sync_runtime_resources.py``, which byte-copies the runtime subset
(``png/scigent-N.png``, ``template/``, ``svg/scigent-{mark,wordmark,logo}.svg``) into
``scigent/platforms/qt/shell/resources/``. Packaging copies the committed ``icons/``
(``packaging/build_bundle.py`` ``step_icons``); it never renders.
"""

from __future__ import annotations

import base64
import hashlib
import io
import math
import re
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw
from PySide6.QtCore import QByteArray, QRectF
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT.parent
MARK_SVG = ROOT / "svg" / "scigent-mark.svg"
OUT = ROOT / "icons"
PREVIEW = ROOT / "preview"

if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256, 512, 1024)
SMALL_MAX = 32  # sizes <= this use the vector small form
ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)
HICOLOR_SIZES = (16, 24, 32, 48, 64, 96, 128, 256, 512)
TEMPLATE_SIZES = (16, 18, 22, 32, 36, 44, 64)
MAC_SIZES = (16, 32, 64, 128, 256, 512, 1024)

VB = 1024  # tile canvas (SVG user units)
PAD = 0.13  # padding each side, black-hole tile
PAD_SMALL = 0.11  # padding each side, small form
SMALL_STROKE = 0.018  # arm dilation as a share of the tile, small form
SMALL_CORE = 1.35  # small form: core (void, disk, hole) scale vs the mark's own dot
SMALL_VOID = 1.35  # small form, x core radius: dark void (where the dot was), disk half-length and
SMALL_DISK = 1.7  # flattening (fatter than logo_orbit.DISK_FLAT so it survives at 16 px), hole
SMALL_DISK_FLAT = 0.4
SMALL_HOLE = 0.55
SQUIRCLE_N = 5.0  # superellipse exponent; corners read as ~22% radius
EMBED_PX = 384  # the frame embedded in the tile SVGs (px square)
MATCH_PX = 256  # the frame the small form's colours are measured from
REPORT_SIZE = 256  # the icon the brightness report checks
REPORT_TOLERANCE = 0.05  # max relative mean-luminance difference, icon mark vs the real frame
TEMPLATE_PAD = 0.06
MAC_INSET = 100  # Apple's Big Sur grid: 824 px tile centred on 1024


# --------------------------------------------------------------------------- colours


def _hex(rgb: np.ndarray) -> str:
    r, g, b = (int(round(float(v))) for v in np.clip(rgb, 0, 255))
    return f"#{r:02x}{g:02x}{b:02x}"


def _colors() -> dict[str, str]:
    """The render's palette (``theme.LOGO_ORBIT_WARM``) plus the small form's fills measured from the real
    frame (``arm``, ``disk``: see :func:`matched_colors`), as ``#rrggbb``."""
    from scigent.platforms.qt.rendering import theme

    base, highlight, receding, shadow = (QColor(c) for c in theme.LOGO_ORBIT_WARM)
    c = {
        "base": base.name(),
        "highlight": highlight.name(),
        "receding": receding.name(),
        "shadow": shadow.name(),
        "black": QColor(0, 0, 0).name(),
    }
    c.update(matched_colors(c["shadow"]))
    return c


def _luminance(rgb: np.ndarray) -> np.ndarray:
    """Rec. 709 luma of sRGB values in 0..255, as 0..1 (the same measure as :func:`legibility`)."""
    return (0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]) / 255


def _over(frame: Image.Image, bg: str) -> np.ndarray:
    """``frame`` composited on a solid ``bg``, as float RGB."""
    under = Image.new("RGBA", frame.size, bg)
    under.alpha_composite(frame)
    return np.asarray(under.convert("RGB")).astype(np.float64)


def _core_geometry(px: int) -> tuple[float, float, float]:
    """``(cx, cy, r)``: the dot's centre and radius in a ``px`` square frame (``logo_orbit.dot_center``)."""
    from scigent.platforms.qt.shell import logo_orbit as lo

    centre, r = lo.dot_center(QRectF(0, 0, px, px))
    return centre.x(), centre.y(), r


def matched_colors(shadow: str) -> dict[str, str]:
    """The mean colour of the real frame's arms and of its disk (on the tile's ``shadow``), so the small form
    is as bright as the animation. Arms: opaque pixels outside the core; disk: the tilted disk ellipse
    (``DISK_OUT`` long, ``DISK_FLAT`` thin, along ``DISK_TILT``) outside the shadow."""
    from scigent.platforms.qt.shell import logo_orbit as lo

    frame = frame_image(MATCH_PX)
    rgb = _over(frame, shadow)
    alpha = np.asarray(frame.getchannel("A")).astype(np.float64) / 255
    cx, cy, r = _core_geometry(MATCH_PX)
    ys, xs = np.mgrid[0:MATCH_PX, 0:MATCH_PX]
    dx, dy = xs + 0.5 - cx, ys + 0.5 - cy
    a = math.radians(-lo.DISK_TILT)  # rising to the right (y-down), as in small_svg
    u = dx * math.cos(a) + dy * math.sin(a)
    v = -dx * math.sin(a) + dy * math.cos(a)
    long_r = r * lo.DISK_OUT
    disk = (u / long_r) ** 2 + (v / (long_r * lo.DISK_FLAT)) ** 2 <= 1.0
    disk &= np.hypot(dx, dy) > r * lo.SHADOW_R * 1.15
    arms = (alpha >= 0.95) & (np.hypot(dx, dy) > r * lo.DISK_OUT)
    return {"arm": _hex(rgb[arms].mean(axis=0)), "disk": _hex(rgb[disk].mean(axis=0))}


# --------------------------------------------------------------------------- geometry


def _mark() -> tuple[str, tuple[float, float, float, float]]:
    text = MARK_SVG.read_text(encoding="utf-8")
    d = re.search(r'\sd="([^"]+)"', text).group(1)
    vb = tuple(float(v) for v in re.search(r'viewBox="([^"]+)"', text).group(1).split())
    return d, vb  # type: ignore[return-value]


def _subpaths(d: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?=M)", d.strip()) if s.strip()]


def _render_rgba(svg: str, w: int, h: int) -> np.ndarray:
    r = QSvgRenderer(QByteArray(svg.encode()))
    img = QImage(w, h, QImage.Format.Format_RGBA8888)
    img.fill(QColor(0, 0, 0, 0))
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    r.render(p, QRectF(0, 0, w, h))
    p.end()
    arr = np.frombuffer(img.constBits(), dtype=np.uint8).reshape(h, img.bytesPerLine() // 4, 4)
    return arr[:, :w].copy()


def _ink_box(d: str, vb: tuple[float, float, float, float]) -> tuple[float, float, float, float, float, float]:
    """Ink bbox and centroid of the mark, in mark viewBox units (from a 2048 px render)."""
    x0, y0, w, h = vb
    s = 2048 / max(w, h)
    W, H = round(w * s), round(h * s)
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{x0} {y0} {w} {h}" width="{W}" height="{H}">'
        f'<path fill="#000" fill-rule="evenodd" d="{d}"/></svg>'
    )
    a = _render_rgba(svg, W, H)[:, :, 3].astype(np.float64) / 255
    ys, xs = np.nonzero(a > 0.5)
    tot = a.sum()
    cx = (a.sum(axis=0) * np.arange(W)).sum() / tot
    cy = (a.sum(axis=1) * np.arange(H)).sum() / tot
    f = lambda v, o: o + v / s  # noqa: E731
    return f(xs.min(), x0), f(ys.min(), y0), f(xs.max() + 1, x0), f(ys.max() + 1, y0), f(cx, x0), f(cy, y0)


def _squircle(x: float, y: float, size: float, n: float = SQUIRCLE_N, steps: int = 256) -> str:
    """Closed superellipse path |x|^n + |y|^n = 1 scaled into the square (x, y, size)."""
    c, r = x + size / 2, size / 2
    pts = []
    for i in range(steps):
        t = 2 * math.pi * i / steps
        ct, st = math.cos(t), math.sin(t)
        px = c + r * math.copysign(abs(ct) ** (2 / n), ct)
        py = y + r + r * math.copysign(abs(st) ** (2 / n), st)
        pts.append(f"{px:.2f} {py:.2f}")
    return "M" + " L".join(pts) + "Z"


def _mark_transform(ink, *, box: float, origin: float, optical: bool = True) -> tuple[float, float, float]:
    """``(tx, ty, k)`` placing the mark in a ``box``-sized square at (origin, origin)."""
    bx0, by0, bx1, by1, cx, cy = ink
    k = box / max(bx1 - bx0, by1 - by0)
    ox, oy = (bx0 + bx1) / 2, (by0 + by1) / 2
    if optical:  # bbox centre nudged halfway toward the ink centroid
        ox, oy = ox + 0.5 * (cx - ox), oy + 0.5 * (cy - oy)
    mid = origin + box / 2
    return mid - k * ox, mid - k * oy, k


def _svg(body: str) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        f'viewBox="0 0 {VB} {VB}" width="{VB}" height="{VB}" role="img" aria-label="scigent">\n'
        f"  <title>scigent</title>\n{body}</svg>\n"
    )


def _tile_body(c: dict[str, str], *, inset: float) -> str:
    """The flat squircle in the frame's own near-black (``shadow``): no lift, no rim."""
    return f'  <path fill="{c["shadow"]}" d="{_squircle(inset, inset, VB - 2 * inset)}"/>\n'


def _mark_box(inset: float, pad: float) -> tuple[float, float]:
    """``(origin, box)`` of the mark's square inside a tile inset by ``inset`` (VB units)."""
    size = VB - 2 * inset
    return inset + size * pad, size * (1 - 2 * pad)


def tile_svg(c: dict[str, str], *, inset: float = 0.0) -> str:
    """The vector tile + the real frame (rendered at :data:`EMBED_PX`) embedded as an RGBA PNG. Not a clipped
    raster of the whole tile: QtSvg ignores ``clip-path`` on images, and a palette PNG bands the soft halo."""
    origin, box = _mark_box(inset, PAD)
    buf = io.BytesIO()
    frame_image(EMBED_PX).save(buf, format="PNG", optimize=True)
    href = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    image = (
        f'  <image x="{origin:.2f}" y="{origin:.2f}" width="{box:.2f}" height="{box:.2f}" '
        f'preserveAspectRatio="xMidYMid meet" xlink:href="{href}" href="{href}"/>\n'
    )
    return _svg(_tile_body(c, inset=inset) + image)


def small_svg(c: dict[str, str], *, inset: float = 0.0) -> str:
    """The <= 32 px form: dilated arms, dark void, tilted disk, dark core, in the real frame's measured arm
    and disk colours (:func:`matched_colors`). Pure vector."""
    from scigent.platforms.qt.shell import logo_orbit as lo

    d, vb = _mark()
    subs = _subpaths(d)
    arms = " ".join(s for i, s in enumerate(subs) if i != 1)  # subpath 1 is the dot (bounds checked below)
    dot = [float(v) for v in re.findall(r"-?\d+\.?\d*", subs[1])]
    dcx = (min(dot[0::2]) + max(dot[0::2])) / 2
    dcy = (min(dot[1::2]) + max(dot[1::2])) / 2
    assert abs(dcx - (282.08 + 325.26) / 2) < 1 and abs(dcy - (424.58 + 469.12) / 2) < 1, "dot moved"
    r = ((max(dot[0::2]) - min(dot[0::2])) + (max(dot[1::2]) - min(dot[1::2]))) / 4 * SMALL_CORE
    size = VB - 2 * inset
    origin, box = _mark_box(inset, PAD_SMALL)
    tx, ty, k = _mark_transform(_ink_box(d, vb), box=box, origin=origin, optical=False)
    sw = SMALL_STROKE * size / k
    rx, ry = r * SMALL_DISK, r * SMALL_DISK * SMALL_DISK_FLAT
    tilt = -lo.DISK_TILT  # rising to the right (y-down)
    g = (
        f'  <g transform="translate({tx:.3f} {ty:.3f}) scale({k:.6f})">\n'
        f'    <path fill="{c["arm"]}" fill-rule="evenodd" stroke="{c["arm"]}" stroke-width="{sw:.3f}" '
        f'stroke-linejoin="round" d="{arms}"/>\n'
        f'    <circle cx="{dcx:.2f}" cy="{dcy:.2f}" r="{r * SMALL_VOID:.2f}" fill="{c["shadow"]}"/>\n'
        f'    <ellipse cx="{dcx:.2f}" cy="{dcy:.2f}" rx="{rx:.2f}" ry="{ry:.2f}" fill="{c["disk"]}" '
        f'transform="rotate({tilt:.3f} {dcx:.2f} {dcy:.2f})"/>\n'
        f'    <circle cx="{dcx:.2f}" cy="{dcy:.2f}" r="{r * SMALL_HOLE:.2f}" fill="{c["shadow"]}"/>\n'
        "  </g>\n"
    )
    return _svg(_tile_body(c, inset=inset) + g)


def template_svg(c: dict[str, str]) -> str:
    d, vb = _mark()
    tx, ty, k = _mark_transform(_ink_box(d, vb), box=VB * (1 - 2 * TEMPLATE_PAD), origin=VB * TEMPLATE_PAD)
    g = (
        f'<g transform="translate({tx:.3f} {ty:.3f}) scale({k:.6f})">'
        f'<path fill="{c["black"]}" fill-rule="evenodd" d="{d}"/></g>'
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {VB} {VB}" width="{VB}" height="{VB}" '
        f'role="img" aria-label="scigent">\n  <title>scigent</title>\n  {g}\n</svg>\n'
    )


# --------------------------------------------------------------------------- raster


def raster(svg: str, size: int) -> Image.Image:
    big = max(1024, size * 8)
    big -= big % size  # exact integer box factor
    img = Image.fromarray(_render_rgba(svg, big, big), "RGBA")
    return img if big == size else img.resize((size, size), Image.Resampling.BOX)


def _qimage_rgba(img: QImage, w: int, h: int) -> Image.Image:
    img = img.convertToFormat(QImage.Format.Format_RGBA8888)
    arr = np.frombuffer(img.constBits(), dtype=np.uint8).reshape(h, img.bytesPerLine() // 4, 4)
    return Image.fromarray(arr[:, :w].copy(), "RGBA")


_FRAMES: dict[int, Image.Image] = {}


def frame_image(px: int) -> Image.Image:
    """The real frame (``render_orbit`` at ``STATIC_ANGLE``, warm scheme), ``px`` square, transparent.

    At ``px >= GAS_MIN_PX`` it is ``render_orbit``'s output as is. Below, ``render_orbit`` would draw the
    untextured lit form, so the frame is rendered at device pixel ratio ``f`` (the smallest integer giving a
    textured frame) and box-averaged by ``f`` in premultiplied space: the same frame, mean colour preserved.
    """
    if px in _FRAMES:
        return _FRAMES[px]
    from scigent.platforms.qt.shell import logo_orbit as lo

    f = max(1, math.ceil(lo.GAS_MIN_PX / px))
    big = lo.render_orbit(px, px, lo.STATIC_ANGLE, dpr=float(f), scheme="warm")
    if f == 1:
        out = _qimage_rgba(big, px, px)
    else:
        img = big.convertToFormat(QImage.Format.Format_RGBA8888_Premultiplied)
        n = px * f
        arr = np.frombuffer(img.constBits(), dtype=np.uint8).reshape(n, img.bytesPerLine() // 4, 4)
        pre = arr[:, :n].astype(np.float64).reshape(px, f, px, f, 4).mean(axis=(1, 3))
        alpha = pre[..., 3:4]
        rgb = np.where(alpha > 0, pre[..., :3] * 255.0 / np.maximum(alpha, 1e-9), 0.0)
        rgba = np.concatenate([rgb, alpha], axis=-1)
        out = Image.fromarray(np.clip(np.round(rgba), 0, 255).astype(np.uint8), "RGBA")
    _FRAMES[px] = out
    return out


def _box_px(size: int, inset: float) -> tuple[int, int]:
    """``(origin, box)`` in px of the mark's square in a ``size`` px icon (tile inset ``inset`` VB units),
    pixel-aligned and centred."""
    _, box = _mark_box(inset, PAD)
    bpx = round(size * box / VB)
    return (size - bpx) // 2, bpx


def tile_icon(c: dict[str, str], size: int, *, inset: float = 0.0) -> Image.Image:
    """A > 32 px icon: the flat tile with the real frame rendered at the box size, composited pixel-aligned."""
    tile = raster(_svg(_tile_body(c, inset=inset)), size)
    origin, bpx = _box_px(size, inset)
    tile.alpha_composite(frame_image(bpx), (origin, origin))
    return tile


def mark_luminance(img: Image.Image, frame: Image.Image, origin: int, bg: str) -> float:
    """Mean luminance of ``img`` over the mark region: where ``frame`` (placed at ``origin``) has alpha >= 0.5.
    ``img`` is first flattened on ``bg``."""
    n = frame.width
    rgb = _over(img, bg)[origin : origin + n, origin : origin + n]
    mask = np.asarray(frame.getchannel("A")) >= 128
    return float(_luminance(rgb)[mask].mean())


def brightness_report(c: dict[str, str], icon: Image.Image) -> tuple[float, float]:
    """``(icon mark luminance, frame luminance)``: the :data:`REPORT_SIZE` icon's mark region against a
    :data:`REPORT_SIZE` px ``render_orbit`` frame flattened on the same background (the tile colour)."""
    origin, bpx = _box_px(REPORT_SIZE, 0)
    ours = mark_luminance(icon, frame_image(bpx), origin, c["shadow"])
    ref = frame_image(REPORT_SIZE)
    theirs = mark_luminance(ref, ref, 0, c["shadow"])
    return ours, theirs


def _components(mask: np.ndarray) -> int:
    """4-connected components of a boolean mask (small images only)."""
    seen = np.zeros_like(mask, dtype=bool)
    h, w = mask.shape
    n = 0
    for y in range(h):
        for x in range(w):
            if mask[y, x] and not seen[y, x]:
                n += 1
                stack = [(y, x)]
                seen[y, x] = True
                while stack:
                    cy, cx = stack.pop()
                    for ny, nx in ((cy + 1, cx), (cy - 1, cx), (cy, cx + 1), (cy, cx - 1)):
                        if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not seen[ny, nx]:
                            seen[ny, nx] = True
                            stack.append((ny, nx))
    return n


def legibility(img: Image.Image) -> tuple[int, float]:
    """(components of gold pixels, i.e. luminance >= 35%, inside the tile; mean luminance of those pixels)."""
    a = np.asarray(img).astype(np.float64)
    tile = a[:, :, 3] > 200
    lum = _luminance(a)
    m = (lum >= 0.35) & tile
    return _components(m), float(lum[m].mean()) if m.any() else 0.0


# --------------------------------------------------------------------------- outputs


def _write(path: Path, data: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode()
    path.write_bytes(data)
    return path


def main() -> int:
    _app = QGuiApplication.instance() or QGuiApplication(sys.argv)
    print("rendering the frames (the first render at each size builds caches) ...", flush=True)
    c = _colors()
    print(f"small form fills measured from the {MATCH_PX} px frame: arms {c['arm']}, disk {c['disk']}")
    written: list[Path] = []

    svgs = {
        "scigent-tile.svg": tile_svg(c),
        "scigent-tile-small.svg": small_svg(c),
        "scigent-tile-macos.svg": tile_svg(c, inset=MAC_INSET),
        "scigent-template.svg": template_svg(c),
    }
    # the flat tile: the dark variants are the same artwork (kept for packaging's file names)
    svgs["scigent-tile-dark.svg"] = svgs["scigent-tile.svg"]
    svgs["scigent-tile-dark-small.svg"] = svgs["scigent-tile-small.svg"]
    for name, text in svgs.items():
        written.append(_write(OUT / "svg" / name, text))

    light: dict[int, Image.Image] = {}
    for s in SIZES:
        light[s] = raster(svgs["scigent-tile-small.svg"], s) if s <= SMALL_MAX else tile_icon(c, s)
        for kind in ("", "-dark"):
            p = OUT / "png" / f"scigent{kind}-{s}.png"
            p.parent.mkdir(parents=True, exist_ok=True)
            light[s].save(p, optimize=False)
            written.append(p)

    for s in TEMPLATE_SIZES:
        p = OUT / "template" / f"scigent-{s}Template.png"
        p.parent.mkdir(parents=True, exist_ok=True)
        raster(svgs["scigent-template.svg"], s).save(p)
        written.append(p)

    # Windows .ico: exact per-size bitmaps (PNG-compressed 256, BMP for the rest)
    ico = OUT / "scigent.ico"
    light[256].save(
        ico, format="ICO", sizes=[(s, s) for s in ICO_SIZES], append_images=[light[s] for s in ICO_SIZES if s != 256]
    )
    written.append(ico)

    # macOS .icns: Big Sur grid (inset tile); <= 32 px from the small form on the same grid
    mac_small = small_svg(c, inset=MAC_INSET)
    mac = {s: (raster(mac_small, s) if s <= SMALL_MAX else tile_icon(c, s, inset=MAC_INSET)) for s in MAC_SIZES}
    icns = OUT / "scigent.icns"
    mac[1024].save(icns, format="ICNS", append_images=[mac[s] for s in (16, 32, 64, 128, 256, 512)])
    written.append(icns)
    # iconset folder too, so `iconutil -c icns` on macOS can rebuild it
    iconset = OUT / "scigent.iconset"
    for s in (16, 32, 128, 256, 512):
        for scale, px in ((1, s), (2, s * 2)):
            suffix = "" if scale == 1 else "@2x"
            p = iconset / f"icon_{s}x{s}{suffix}.png"
            p.parent.mkdir(parents=True, exist_ok=True)
            mac[px].save(p)
            written.append(p)

    # Linux hicolor theme
    for s in HICOLOR_SIZES:
        p = OUT / "hicolor" / f"{s}x{s}" / "apps" / "scigent.png"
        p.parent.mkdir(parents=True, exist_ok=True)
        light[s].save(p)
        written.append(p)
    written.append(_write(OUT / "hicolor" / "scalable" / "apps" / "scigent.svg", svgs["scigent-tile.svg"]))

    # legibility report: the real frame at small sizes vs the small form
    print("size  real frame(comp, lum)  small form(comp, lum)   [ideal comp = 3: two arms + disk]")
    for s in (16, 20, 24, 32):
        r = legibility(tile_icon(c, s))
        b = legibility(light[s])
        print(f"{s:>4}  {r[0]:>3}  {r[1]:.2f}             {b[0]:>3}  {b[1]:.2f}")

    ours, theirs = brightness_report(c, light[REPORT_SIZE])
    diff = abs(ours - theirs) / theirs if theirs else 0.0
    print(
        f"brightness: {REPORT_SIZE} px icon mark {ours:.4f} vs {REPORT_SIZE} px render_orbit frame {theirs:.4f} "
        f"(mean luminance on {c['shadow']}; {diff:+.1%} apart, limit {REPORT_TOLERANCE:.0%})"
    )
    if diff > REPORT_TOLERANCE:
        print("brightness check FAILED", file=sys.stderr)
        return 1

    contact = contact_sheet(c, svgs, light, mac[128])
    sums = "".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(OUT).as_posix()}\n" for p in sorted(written)
    )
    _write(OUT / "SHA256SUMS", sums)
    print(f"wrote {len(written)} files under {OUT}")
    print(f"contact sheet: {contact}")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import sync_runtime_resources

    return sync_runtime_resources.main([])


def contact_sheet(c: dict[str, str], svgs: dict[str, str], light: dict[int, Image.Image], mac: Image.Image) -> Path:
    """Preview only: neutral greys for the backgrounds, not brand colours."""
    PREVIEW.mkdir(exist_ok=True)
    show = (16, 20, 24, 32, 48, 64, 128, 256)
    gap, row_h = 24, 256 + 48
    W = sum(show) + gap * (len(show) + 1)
    rows = []
    for bg, label in (
        ("#ffffff", "flat tile on light"),
        ("#1e1e1e", "flat tile on dark grey"),
        ("#000000", "flat tile on black"),
    ):
        row = Image.new("RGBA", (W, row_h), bg)
        dr = ImageDraw.Draw(row)
        dr.text((gap, 8), label, fill="#808080")
        x = gap
        for s in show:
            row.alpha_composite(light[s], (x, 32 + (256 - s) // 2))
            dr.text((x, row_h - 14), f"{s}", fill="#808080")
            x += s + gap
        rows.append(row)
    # the brightness check, side by side: the 256 icon vs the 256 px render_orbit frame on the tile colour
    cmp_row = Image.new("RGBA", (W, row_h), "#ffffff")
    dc = ImageDraw.Draw(cmp_row)
    dc.text((gap, 8), "256 icon (left) vs 256 px render_orbit frame on the tile colour (right)", fill="#808080")
    cmp_row.alpha_composite(light[256], (gap, 32))
    ref = Image.new("RGBA", (256, 256), c["shadow"])
    ref.alpha_composite(frame_image(256))
    cmp_row.alpha_composite(ref, (2 * gap + 256, 32))
    rows.append(cmp_row)
    # small sizes zoomed 4x (nearest) to judge pixels: the real frame vs the small form
    zh = 300
    zoom = Image.new("RGBA", (W, zh), "#ffffff")
    dz = ImageDraw.Draw(zoom)
    dz.text((gap, 8), "4x zoom: real frame (top) vs small form (bottom) - 16 / 20 / 24 / 32", fill="#808080")
    x = gap
    for s in (16, 20, 24, 32):
        reg = tile_icon(c, s).resize((s * 4, s * 4), Image.Resampling.NEAREST)
        small = light[s].resize((s * 4, s * 4), Image.Resampling.NEAREST)
        zoom.alpha_composite(reg, (x, 28))
        zoom.alpha_composite(small, (x, 28 + s * 4 + 8))
        x += s * 4 + gap
    tmpl = raster(svgs["scigent-template.svg"], 64)
    zoom.alpha_composite(tmpl, (x + gap, 28))
    dz.text((x + gap, 100), "template", fill="#808080")
    zoom.alpha_composite(mac, (x + 2 * gap + 64, 28))
    dz.text((x + 2 * gap + 64, 160), "macOS grid", fill="#808080")
    sheet = Image.new("RGBA", (W, row_h * len(rows) + zh), "#ffffff")
    for i, r in enumerate(rows):
        sheet.alpha_composite(r, (0, i * row_h))
    sheet.alpha_composite(zoom, (0, row_h * len(rows)))
    out = PREVIEW / "icons_contact_sheet.png"
    sheet.convert("RGB").save(out)
    return out


if __name__ == "__main__":
    raise SystemExit(main())

"""Trace the scigent logo raster into scalable SVGs (dev-time tool; not imported by the app).

Inputs:  branding/source/scigent_logo_source.png (the user's original artwork, 1672x941); the adopted master
         applies one edit to it: the E is redrawn as Ξ (see master_source).
Outputs: branding/svg/scigent-mark.svg      (icon only)
         branding/svg/scigent-wordmark.svg  (text only)
         branding/svg/scigent-logo.svg      (horizontal lockup, original spacing)
Every path is filled with ``currentColor`` so the fill is set by the host (CSS ``color``, Qt palette, or a
``fill`` override); nothing in the geometry encodes a colour.

Method: master_source() -> grayscale -> 3x bicubic upscale -> Gaussian blur (1.2 source px) -> threshold at 50% -> potrace (``pip install potracer``, a pure-Python
port of potrace: corner detection + optimal Bezier fitting) -> coordinates mapped back to source pixels.
Run: ``python branding/tools/trace_logo.py`` (deterministic; prints the IoU check written by verify_svgs.py).
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import potrace
from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "source" / "scigent_logo_source.png"
OUT = ROOT / "svg"
UP = 3  # supersampling factor before tracing
THRESH = 128
SPLIT_X = 462  # gap between icon (x 144..423) and wordmark (x 502..1533) in source pixels
PAD = 4.0  # viewBox padding, source pixels
BLUR = 1.2  # source-pixel Gaussian radius applied before thresholding


# The adopted wordmark (user, 2026-12-22) draws the E as a serif-style capital Xi (Ξ). The edit is applied to
# the source raster before tracing, so stroke weight and corner rounding match the other letters.
# E geometry measured on the source (px): three bars of thickness ~17, x 1088..1199.
E_X0, E_X1 = 1088, 1199
E_TOP, E_MID, E_BOT = (383, 399), (432, 448), (482, 499)
XI_MID_FRAC = 0.64  # middle bar length as a share of the full bar
XI_TICK_W = 17  # tick width = stroke thickness
XI_TICK_LEN = 10  # how far a tick extends past its bar


def raw_source() -> Image.Image:
    """The user's original artwork, untouched (E drawn as three equal bars, reading as ≡)."""
    return Image.open(SRC).convert("L")


def master_source() -> Image.Image:
    """The adopted master: the original with the E redrawn as Ξ (shorter centred middle bar, end ticks)."""
    im = raw_source()
    d = ImageDraw.Draw(im)
    width = E_X1 - E_X0 + 1
    keep = round(width * XI_MID_FRAC)
    m0 = E_X0 + (width - keep) // 2
    d.rectangle([E_X0, E_MID[0], E_X1, E_MID[1]], fill=255)
    d.rectangle([m0, E_MID[0], m0 + keep - 1, E_MID[1]], fill=0)
    for x0 in (E_X0, E_X1 - XI_TICK_W + 1):
        d.rectangle([x0, E_TOP[1] + 1, x0 + XI_TICK_W - 1, E_TOP[1] + XI_TICK_LEN], fill=0)
        d.rectangle([x0, E_BOT[0] - XI_TICK_LEN, x0 + XI_TICK_W - 1, E_BOT[0] - 1], fill=0)
    return im


def mask_of(im: Image.Image) -> np.ndarray:
    big = im.resize((im.width * UP, im.height * UP), Image.Resampling.BICUBIC)
    # Smooth source compression noise before thresholding so edges trace as clean curves (radius in upscaled px).
    big = big.filter(ImageFilter.GaussianBlur(BLUR * UP))
    return np.asarray(big) < THRESH


def _fmt(v: float) -> str:
    s = f"{v:.2f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def _trace(mask: np.ndarray, x0: int, x1: int) -> tuple[str, tuple[float, float, float, float]]:
    """Path data for ink with source-x in [x0, x1), in source-pixel coordinates; plus its bbox."""
    sub = np.zeros_like(mask)
    sub[:, x0 * UP : x1 * UP] = mask[:, x0 * UP : x1 * UP]
    # potracer treats False as ink, so pass the inverted mask (background True, ink False).
    plist = potrace.Bitmap(~sub).trace(
        turdsize=8, turnpolicy=potrace.POTRACE_TURNPOLICY_MINORITY, alphamax=1.1, opticurve=True, opttolerance=0.35
    )
    parts: list[str] = []
    xs: list[float] = []
    ys: list[float] = []

    def pt(p) -> str:
        x, y = p.x / UP, p.y / UP
        xs.append(x)
        ys.append(y)
        return f"{_fmt(x)} {_fmt(y)}"

    for curve in plist:
        parts.append("M" + pt(curve.start_point))
        for seg in curve.segments:
            if seg.is_corner:
                parts.append("L" + pt(seg.c) + "L" + pt(seg.end_point))
            else:
                parts.append("C" + pt(seg.c1) + " " + pt(seg.c2) + " " + pt(seg.end_point))
        parts.append("Z")
    return "".join(parts), (min(xs), min(ys), max(xs), max(ys))


def _svg(d: str, box: tuple[float, float, float, float], title: str) -> str:
    x0, y0, x1, y1 = box[0] - PAD, box[1] - PAD, box[2] + PAD, box[3] + PAD
    w, h = x1 - x0, y1 - y0
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{_fmt(x0)} {_fmt(y0)} {_fmt(w)} {_fmt(h)}" '
        f'width="{_fmt(w)}" height="{_fmt(h)}" role="img" aria-label="{title}">\n'
        f"  <title>{title}</title>\n"
        f'  <path fill="currentColor" fill-rule="evenodd" d="{d}"/>\n'
        "</svg>\n"
    )


def main() -> None:
    mask = mask_of(master_source())
    width = mask.shape[1] // UP
    OUT.mkdir(parents=True, exist_ok=True)
    mark_d, mark_box = _trace(mask, 0, SPLIT_X)
    word_d, word_box = _trace(mask, SPLIT_X, width)
    (OUT / "scigent-mark.svg").write_text(_svg(mark_d, mark_box, "scigent"), encoding="utf-8")
    (OUT / "scigent-wordmark.svg").write_text(_svg(word_d, word_box, "scigent"), encoding="utf-8")
    both = (
        min(mark_box[0], word_box[0]),
        min(mark_box[1], word_box[1]),
        max(mark_box[2], word_box[2]),
        max(mark_box[3], word_box[3]),
    )
    (OUT / "scigent-logo.svg").write_text(_svg(mark_d + word_d, both, "scigent"), encoding="utf-8")
    for name in ("scigent-mark.svg", "scigent-wordmark.svg", "scigent-logo.svg"):
        print(name, (OUT / name).stat().st_size, "bytes")


if __name__ == "__main__":
    main()

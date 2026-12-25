#!/usr/bin/env python
"""Deterministic generator for a large synthetic bio "multi-panel figure" fixture.

Why synthesized (not copied from a real repo figure): the largest real candidate
in-repo (scigent/research/.../embedding_space.png) is only 2783px on its long edge.
The vision livetest needs a long edge >= ~3500px so that an aggressive downscale
to 1568px vs a milder 2576px produces a MEASURABLE legibility gap. Upscaling the
real figure would add zero real detail (blurry pixels), which cannot stress a
downscaler. So we render a fresh figure at 3500px with genuinely small text
(~7-9pt-equivalent) that is crisp at full resolution.

Output: real_bio.png  (RGB, 2800 x 3500 -> long edge 3500)
Re-runnable and deterministic (no RNG seed dependence in the drawn text; the
synthetic "microscopy" texture uses a fixed seed).
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
from matplotlib import font_manager
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
OUT = HERE / "real_bio.png"

W, H = 2800, 3500  # long edge = 3500

# --- fonts (matplotlib's bundled DejaVuSans, always present) -------------------
_REG_PATH = font_manager.findfont(font_manager.FontProperties(family="DejaVu Sans"))
_BOLD_PATH = font_manager.findfont(font_manager.FontProperties(family="DejaVu Sans", weight="bold"))


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(_BOLD_PATH if bold else _REG_PATH, size)


def _synthetic_micrograph(w: int, h: int, seed: int, hue: tuple[int, int, int]) -> Image.Image:
    """A fake fluorescence micrograph: dark field + bright blobby 'cells'."""
    rng = np.random.default_rng(seed)
    # sparse bright cell centers
    field = np.zeros((h, w), dtype=np.float32)
    n_cells = 55
    ys = rng.integers(0, h, n_cells)
    xs = rng.integers(0, w, n_cells)
    amps = rng.uniform(0.5, 1.0, n_cells)
    radii = rng.uniform(w * 0.02, w * 0.05, n_cells)
    yy, xx = np.mgrid[0:h, 0:w]
    for cy, cx, a, r in zip(ys, xs, amps, radii):
        field += a * np.exp(-((yy - cy) ** 2 + (xx - cx) ** 2) / (2 * r * r))
    field += rng.normal(0.0, 0.02, (h, w))  # background noise
    field = np.clip(field, 0, 1)
    r, g, b = hue
    rgb = np.stack([field * r, field * g, field * b], axis=-1).astype(np.uint8)
    return Image.fromarray(rgb, "RGB")


def build() -> Image.Image:
    img = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(img)

    # ---- title strip ----------------------------------------------------------
    d.text(
        (70, 40),
        "Figure 3.  Spatial IF profiling of KRAS G12C tumor microenvironment",
        font=font(58, bold=True),
        fill=(20, 20, 20),
    )
    d.text((70, 116), "Patient cohort TH-118  |  4-marker panel  |  confocal 40x", font=font(34), fill=(90, 90, 90))

    # ---- 2x2 panel grid -------------------------------------------------------
    margin_x = 70
    top = 200
    gap = 60
    panel_w = (W - 2 * margin_x - gap) // 2  # ~1300
    panel_h = 1180
    panels = [
        ("A", "DAPI (nuclei)", (60, 80, 230), 101),
        ("B", "CD8 T-cells", (230, 60, 60), 202),
        ("C", "PanCK epithelium", (60, 210, 90), 303),
        ("D", "Merge", (200, 200, 60), 404),
    ]
    positions = [
        (margin_x, top),
        (margin_x + panel_w + gap, top),
        (margin_x, top + panel_h + gap),
        (margin_x + panel_w + gap, top + panel_h + gap),
    ]

    for (label, caption, hue, seed), (px, py) in zip(panels, positions):
        micro = _synthetic_micrograph(panel_w, panel_h, seed, hue)
        img.paste(micro, (px, py))
        pd = ImageDraw.Draw(img)
        # panel label (bold, top-left, on the dark field)
        pd.text((px + 22, py + 18), label, font=font(72, bold=True), fill=(255, 255, 255))
        # small caption inside panel, top-right-ish
        pd.text((px + 120, py + 40), caption, font=font(30), fill=(235, 235, 235))
        # thin border
        pd.rectangle([px, py, px + panel_w - 1, py + panel_h - 1], outline=(30, 30, 30), width=2)

    # ---- scale bar in panel D (bottom-right) ----------------------------------
    dpx, dpy = positions[3]
    bar_len = 260
    bar_x2 = dpx + panel_w - 60
    bar_x1 = bar_x2 - bar_len
    bar_y = dpy + panel_h - 70
    d.rectangle([bar_x1, bar_y, bar_x2, bar_y + 14], fill=(255, 255, 255))
    d.text((bar_x1, bar_y - 46), "50 µm", font=font(32, bold=True), fill=(255, 255, 255))

    # ---- annotation callouts (small text with specific values) ---------------
    apx, apy = positions[0]  # panel A
    d.text((apx + 300, apy + 300), "← ROI-1: 42 nuclei", font=font(26), fill=(255, 255, 0))
    bpx, bpy = positions[1]  # panel B
    d.text((bpx + 250, bpy + 500), "← CD8+ density 318 cells/mm²", font=font(26), fill=(255, 255, 0))
    cpx, cpy = positions[2]  # panel C
    d.text((cpx + 200, cpy + 260), "PanCK+ fraction: 0.67", font=font(26), fill=(255, 255, 0))

    # ---- legend box (right of title area / below grid) -----------------------
    legend_top = top + 2 * panel_h + gap + 40
    d.text((margin_x, legend_top), "Legend", font=font(40, bold=True), fill=(20, 20, 20))
    entries = [
        ((60, 80, 230), "DAPI  —  nuclear stain"),
        ((230, 60, 60), "CD8   —  cytotoxic T lymphocytes"),
        ((60, 210, 90), "PanCK —  pan-cytokeratin (epithelium)"),
        ((200, 200, 60), "Merge —  composite overlay"),
    ]
    ly = legend_top + 64
    for color, text in entries:
        d.rectangle([margin_x, ly, margin_x + 40, ly + 40], fill=color, outline=(0, 0, 0))
        d.text((margin_x + 60, ly + 2), text, font=font(32), fill=(40, 40, 40))
        ly += 58

    # ---- small-font caption strip (genuinely small ~7-9pt equiv) -------------
    cap_y = H - 150
    small = font(22)  # deliberately small to stress the downscaler
    d.text(
        (margin_x, cap_y),
        "Quantification performed on n = 3 serial sections per patient; "
        "intensities normalized to isotype control. Sample ID TH-118-S4.",
        font=small,
        fill=(70, 70, 70),
    )
    d.text(
        (margin_x, cap_y + 34),
        "Statistical test: two-sided Mann-Whitney U, p = 0.003. "
        "Scale bar = 50 um. Acquisition: LSM-980, pixel size 0.31 um.",
        font=small,
        fill=(70, 70, 70),
    )
    d.text(
        (margin_x, cap_y + 68),
        "Cohort accession GEO-GSE214077 | analysis pipeline v2.4 | doi:10.1101/2026.03.14.582901",
        font=small,
        fill=(70, 70, 70),
    )

    return img


def main() -> None:
    img = build()
    img.save(OUT, "PNG")
    print(f"wrote {OUT}  {img.size[0]}x{img.size[1]}  long={max(img.size)}")


if __name__ == "__main__":
    main()

"""Check the traced SVGs against the source raster (dev-time tool).

Renders scigent-logo.svg with Qt's SVG renderer back into the master frame (the source plus the Ξ edit) (its viewBox is in source pixels),
thresholds both, and reports IoU and the share of mismatched pixels. Also writes preview PNGs (gitignored) of
each SVG at 4x and in two fills so the "fills are changeable" claim is visible.
Run: ``QT_QPA_PLATFORM=offscreen python branding/tools/verify_svgs.py``
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import trace_logo as T  # noqa: E402
from PIL import Image
from PySide6.QtCore import QByteArray, QRectF
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "source" / "scigent_logo_source.png"
SVG = ROOT / "svg"
PREVIEW = ROOT / "preview"


def _render(
    svg_text: str, w: int, h: int, *, src_frame: bool, color: str = "#000000", bg: str = "#ffffff"
) -> np.ndarray:
    data = svg_text.replace('fill="currentColor"', f'fill="{color}"')
    r = QSvgRenderer(QByteArray(data.encode()))
    img = QImage(w, h, QImage.Format.Format_RGB32)
    img.fill(QColor(bg))
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    if src_frame:  # place the viewBox at its own source-pixel position
        vb = r.viewBoxF()
        r.render(p, QRectF(vb.x(), vb.y(), vb.width(), vb.height()))
    else:
        r.render(p, QRectF(0, 0, w, h))
    p.end()
    ptr = img.constBits()
    arr = np.frombuffer(ptr, dtype=np.uint8).reshape(h, img.bytesPerLine() // 4, 4)[:, :w, :3]
    return arr[:, :, ::-1].copy()  # BGRA -> RGB


def main() -> int:
    _app = QGuiApplication.instance() or QGuiApplication(sys.argv)
    src = np.asarray(T.master_source()) < 128  # the adopted master (original + Ξ edit)
    h, w = src.shape
    logo = (SVG / "scigent-logo.svg").read_text(encoding="utf-8")
    got = _render(logo, w, h, src_frame=True).mean(axis=2) < 128
    inter, union = (src & got).sum(), (src | got).sum()
    mism = (src ^ got).sum()
    print(f"IoU {inter / union:.4f}  mismatched px {mism} ({mism / src.sum():.2%} of ink)")
    PREVIEW.mkdir(exist_ok=True)
    for name in ("scigent-mark.svg", "scigent-wordmark.svg", "scigent-logo.svg"):
        text = (SVG / name).read_text(encoding="utf-8")
        vb = QSvgRenderer(QByteArray(text.encode())).viewBoxF()
        W, H = int(vb.width() * 4), int(vb.height() * 4)
        dark = _render(text, W, H, src_frame=False, color="#111111", bg="#ffffff")
        indigo = _render(text, W, H, src_frame=False, color="#818CF8", bg="#0f172a")
        Image.fromarray(np.vstack([dark, indigo])).save(PREVIEW / name.replace(".svg", "_4x.png"))
    return 0 if inter / union > 0.97 else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Regenerate the FakeCore fixture files in this directory (deterministic, stdlib only).

Run: ``python -m scigent.platforms.qt._fake_assets._generate``. The outputs are committed so
FakeCore and the Qt tests never need to run this; it exists so the binary fixtures (PNG, PDF) are
reproducible and reviewable rather than opaque blobs.
"""

from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _png(width: int, height: int, pixel) -> bytes:
    """Encode an RGB PNG from ``pixel(x, y) -> (r, g, b)``."""
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter: none
        for x in range(width):
            raw.extend(pixel(x, y))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b"")
    )


def growth_curve_png() -> bytes:
    """A 320x200 'figure': white plot area, grey axes, two logistic curves with markers."""
    w, h = 320, 200
    left, bottom, top, right = 30, 170, 15, 305

    def curve(x: float, k: float, mid: float) -> float:
        return 1.0 / (1.0 + math.exp(-k * (x - mid)))

    ys_a = {x: bottom - (bottom - top) * curve((x - left) / (right - left) * 10, 1.1, 4.5) for x in range(left, right)}
    ys_b = {
        x: bottom - (bottom - top) * 0.8 * curve((x - left) / (right - left) * 10, 0.8, 6.0) for x in range(left, right)
    }

    def pixel(x: int, y: int) -> tuple[int, int, int]:
        if (x == left and top <= y <= bottom) or (y == bottom and left <= x <= right):
            return (90, 90, 90)
        if left < x < right and top <= y < bottom:
            if abs(y - ys_a[x]) <= 1.2:
                return (31, 119, 180)
            if abs(y - ys_b[x]) <= 1.2:
                return (214, 39, 40)
            if (x - left) % 45 == 0 and y % 4 == 0:
                return (225, 225, 225)
        return (255, 255, 255)

    return _png(w, h, pixel)


PATHWAY_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="360" height="200" viewBox="0 0 360 200">
  <rect x="0" y="0" width="360" height="200" fill="#ffffff"/>
  <defs><marker id="arrow" markerWidth="10" markerHeight="10" refX="9" refY="3" orient="auto">
    <path d="M0,0 L0,6 L9,3 z" fill="#555"/></marker></defs>
  <g font-family="sans-serif" font-size="13" text-anchor="middle">
    <rect x="20" y="80" width="90" height="40" rx="8" fill="#e8f1fb" stroke="#1f77b4"/>
    <text x="65" y="105">Glucose</text>
    <rect x="135" y="80" width="90" height="40" rx="8" fill="#fdecea" stroke="#d62728"/>
    <text x="180" y="105">Pyruvate</text>
    <rect x="250" y="30" width="90" height="40" rx="8" fill="#eaf6ea" stroke="#2ca02c"/>
    <text x="295" y="55">Lactate</text>
    <rect x="250" y="130" width="90" height="40" rx="8" fill="#f4eefa" stroke="#9467bd"/>
    <text x="295" y="155">Acetyl-CoA</text>
  </g>
  <g stroke="#555" stroke-width="2" fill="none" marker-end="url(#arrow)">
    <line x1="110" y1="100" x2="133" y2="100"/>
    <line x1="225" y1="92" x2="248" y2="55"/>
    <line x1="225" y1="108" x2="248" y2="148"/>
  </g>
</svg>
"""


def report_pdf() -> bytes:
    """A two-page Letter PDF (Helvetica text + a rule), with a correct xref table."""
    pages = [
        [
            ("F1", 20, 72, 720, "Scigent report: lactate shift under hypoxia"),
            ("F1", 11, 72, 690, "Brief one-pager (fixture)"),
            ("F1", 11, 72, 650, "Finding 1: lactate rises 2.1x at 1% O2 (n=6, p<0.01)."),
            ("F1", 11, 72, 632, "Finding 2: PDH flux falls; LDHA expression up 3.4x."),
        ],
        [
            ("F1", 16, 72, 720, "Methods"),
            ("F1", 11, 72, 690, "Logistic growth fit; bootstrap CI over 1000 resamples."),
            ("F1", 11, 72, 672, "Page 2 of 2."),
        ],
    ]
    objects: list[bytes] = []
    n_pages = len(pages)
    # 1 catalog, 2 pages, 3 font, then (page, content) pairs
    page_ids = [4 + 2 * i for i in range(n_pages)]
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {n_pages} >>".encode())
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for i, lines in enumerate(pages):
        content_id = page_ids[i] + 1
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
            f"/Contents {content_id} 0 R >>".encode()
        )
        ops = ["0.2 0.2 0.2 RG 1 w 72 705 m 540 705 l S"]
        for font, size, x, y, text in lines:
            safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            ops.append(f"BT /{font} {size} Tf {x} {y} Td ({safe}) Tj ET")
        stream = "\n".join(ops).encode()
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for num, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{num} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


FIT_MODEL_PY = '''"""Fit a logistic growth model to plate-reader OD600 data (fixture)."""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class Fit:
    k: float
    midpoint: float
    capacity: float


def logistic(t: float, fit: Fit) -> float:
    return fit.capacity / (1.0 + math.exp(-fit.k * (t - fit.midpoint)))


def sse(points: list[tuple[float, float]], fit: Fit) -> float:
    # sum of squared errors; 42 is not special here
    return sum((y - logistic(t, fit)) ** 2 for t, y in points)


if __name__ == "__main__":
    data = [(0, 0.05), (2, 0.11), (4, 0.42), (6, 0.81), (8, 0.95)]
    print(sse(data, Fit(k=1.1, midpoint=4.5, capacity=1.0)))
'''

README_MD = """# Hypoxia lactate study (fixture workspace)

This folder holds the **analysis outputs** for the session.

| File | What |
|---|---|
| `analysis/fit_model.py` | logistic fit |
| `figures/growth_curve.png` | growth curves |
| `figures/pathway.svg` | pathway sketch |

- [x] fit growth curves
- [ ] replicate at 0.5% O2

> Note: values are synthetic.
"""

RESULTS_CSV = "condition,o2_pct,lactate_mM,sd\nnormoxia,21,1.9,0.2\nhypoxia,1,4.0,0.4\nsevere,0.5,4.6,0.5\n"


def generate(target: Path = HERE) -> dict[str, Path]:
    files = {
        "growth_curve.png": growth_curve_png(),
        "pathway.svg": PATHWAY_SVG.encode(),
        "report_brief.pdf": report_pdf(),
        "fit_model.py": FIT_MODEL_PY.encode(),
        "README.md": README_MD.encode(),
        "results.csv": RESULTS_CSV.encode(),
    }
    written = {}
    for name, data in files.items():
        path = target / name
        path.write_bytes(data)
        written[name] = path
    return written


if __name__ == "__main__":
    for name, path in generate().items():
        print(f"{name}: {path.stat().st_size} bytes")

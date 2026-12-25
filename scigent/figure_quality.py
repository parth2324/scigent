"""Saved-raster geometry policy shared by report delivery and figure producers."""

from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

MAX_REPORT_FIGURE_ASPECT = 3.0


@dataclass(frozen=True)
class RasterGeometry:
    """Decoded pixel geometry used for report figure admission."""

    width_px: int
    height_px: int
    aspect: float


class FigureQualityRefusal(ValueError):
    """A saved raster cannot be admitted under the report geometry policy."""


class FigureDecodeRefusal(FigureQualityRefusal):
    """Saved raster bytes could not be decoded into inspectable pixels."""

    def __init__(self, source: str, cause: BaseException) -> None:
        self.source = source
        self.cause = cause
        super().__init__(f"refused figure {source}: saved raster could not be decoded ({type(cause).__name__})")


class FigureAspectRefusal(FigureQualityRefusal):
    """A decoded saved raster is too slender to deliver legibly."""

    def __init__(self, source: str, geometry: RasterGeometry) -> None:
        self.source = source
        self.geometry = geometry
        super().__init__(
            f"refused figure {source}: saved raster {geometry.width_px}x{geometry.height_px} pixels "
            f"has aspect {geometry.aspect:.2f}, exceeding limit {MAX_REPORT_FIGURE_ASPECT:.1f}"
        )


def inspect_png_bytes(raw: bytes, *, source: str) -> RasterGeometry:
    """Decode saved raster bytes and refuse orientation-independent aspect above 3.0."""
    try:
        with Image.open(io.BytesIO(raw)) as image:
            image.load()
            width_px, height_px = image.size
    except Exception as exc:  # noqa: BLE001 — decode failure is a fail-closed delivery disposition
        raise FigureDecodeRefusal(source, exc) from exc
    if width_px <= 0 or height_px <= 0:
        raise ValueError(f"invalid raster dimensions for {source}: {width_px}x{height_px}")
    geometry = RasterGeometry(
        width_px=width_px,
        height_px=height_px,
        aspect=max(width_px, height_px) / min(width_px, height_px),
    )
    if geometry.aspect > MAX_REPORT_FIGURE_ASPECT:
        raise FigureAspectRefusal(source, geometry)
    return geometry


def inspect_png_path(path: Path) -> RasterGeometry:
    """Inspect a saved raster path using the same byte policy as report ingest."""
    return inspect_png_bytes(path.read_bytes(), source=str(path))

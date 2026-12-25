"""Public publication-plotting mechanics for authored figure code.

Owns the publication palette (parsed from the bundled ``publication_figures_guide`` skill), the
Matplotlib publication style, journal figure-size presets, Agg layout inspection, title-extent
verification, and the lightweight verified ``save_figure`` / ``save_figure_pair`` writers.
"""

from __future__ import annotations

import ast
import hashlib
import math
import os
import re
import threading
import unicodedata
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, TypeAlias

MAX_LAYOUT_ARTISTS = 512

FigureSize: TypeAlias = tuple[float, float]
NATURE_1COL: FigureSize = (89 / 25.4, 89 / 25.4)
NATURE_15COL: FigureSize = (136 / 25.4, 100 / 25.4)
NATURE_2COL: FigureSize = (183 / 25.4, 120 / 25.4)
CELL_1COL: FigureSize = (85 / 25.4, 85 / 25.4)
CELL_2COL: FigureSize = (174 / 25.4, 120 / 25.4)
FIGURE_SIZE_PRESETS: Mapping[str, FigureSize] = MappingProxyType(
    {
        "NATURE_1COL": NATURE_1COL,
        "NATURE_15COL": NATURE_15COL,
        "NATURE_2COL": NATURE_2COL,
        "CELL_1COL": CELL_1COL,
        "CELL_2COL": CELL_2COL,
    }
)

_PALETTE_SECTION_SHA256 = "1e0c9976fbf5d3644df21f9be23b4d245344cfa49ddab8fbbb0c6971c10cff9d"
_HEX_LITERAL = re.compile(r"#[0-9A-Fa-f]{6}\b")
_RENDER_LOCK = threading.RLock()


class FigureContractError(RuntimeError):
    """Base class for internal figure contract failures."""


class FigureRenderError(FigureContractError):
    """A renderer or format writer failed before verification."""

    def __init__(self, cause: BaseException):
        self.cause = cause
        super().__init__(str(cause))


class FigureVerificationError(FigureContractError):
    """A written artifact could not satisfy the reopen contract."""


@dataclass(frozen=True)
class Palette:
    """Runtime palette parsed from the publication guide."""

    okabe_ito: tuple[str, ...]
    color_up: str
    color_down: str
    color_ns: str
    sequential_maps: tuple[str, ...]
    diverging_map: str
    source_section_sha256: str


@dataclass(frozen=True)
class ResolvedFigureStyle:
    """Process-local publication settings resolved for the installed fonts."""

    selected_font: str
    base_size: float = 7.0
    title_size: float = 8.0
    label_size: float = 7.0
    tick_size: float = 6.0
    png_dpi: int = 300
    pad_inches: float = 0.12


@dataclass(frozen=True)
class LayoutArtistRef:
    """Stable structural identity for one enrolled layout artist."""

    kind: Literal["axes_title", "suptitle", "legend", "colorbar", "tick_label", "annotation"]
    artist_id: str
    axes_index: int | None
    text: str


@dataclass(frozen=True)
class LayoutCollision:
    """One positive-area intersection between enrolled layout artists."""

    collision_class: str
    left: LayoutArtistRef
    right: LayoutArtistRef


@dataclass(frozen=True)
class FigureLayoutInspection:
    """Deterministic Agg layout facts for one live Matplotlib figure."""

    primary_axes_count: int
    enrolled_artist_count: int
    advisory_scan_status: Literal["complete", "skipped_enrollment_limit"]
    enrollment_limit: int
    refusal_collisions: tuple[LayoutCollision, ...]
    advisory_collisions: tuple[LayoutCollision, ...]


@dataclass(frozen=True)
class _EnrolledLayoutArtist:
    artist: Any
    ref: LayoutArtistRef
    box: Any


def _guide_path() -> Path:
    return Path(__file__).resolve().parent / "skills" / "_bundled" / "publication_figures_guide.md"


def normalize_palette_section(section: str) -> str:
    """Normalize the palette section for its semantic mutation guard."""
    normalized = unicodedata.normalize("NFC", section.replace("\r\n", "\n").replace("\r", "\n"))
    lines = [line.rstrip(" \t") for line in normalized.splitlines()]
    return "\n".join(lines).rstrip("\n") + "\n"


def isolate_palette_section(document: str) -> str:
    """Return exactly one level-two Color Palettes section."""
    matches = list(re.finditer(r"(?ms)^## Color Palettes\n.*?(?=^## |\Z)", document))
    if len(matches) != 1:
        raise FigureContractError(f"expected exactly one Color Palettes section, found {len(matches)}")
    return normalize_palette_section(matches[0].group(0))


def _subsection(section: str, heading_prefix: str) -> str:
    pattern = rf"(?ms)^### {re.escape(heading_prefix)}[^\n]*\n(.*?)(?=^### |\Z)"
    matches = re.findall(pattern, section)
    if len(matches) != 1:
        raise FigureContractError(f"expected exactly one {heading_prefix!r} palette subsection")
    return matches[0]


def _python_fence(subsection: str, label: str) -> str:
    fences = re.findall(r"(?ms)^```python\n(.*?)^```\s*$", subsection)
    if len(fences) != 1:
        raise FigureContractError(f"expected exactly one Python fence in {label}")
    return fences[0]


def _literal_assignments(source: str, label: str) -> dict[str, Any]:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise FigureContractError(f"malformed palette Python fence in {label}") from exc
    assignments: dict[str, Any] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            raise FigureContractError(f"unexpected statement in {label} palette fence")
        name = node.targets[0].id
        if name in assignments:
            raise FigureContractError(f"duplicate palette assignment {name}")
        try:
            assignments[name] = ast.literal_eval(node.value)
        except (TypeError, ValueError) as exc:
            raise FigureContractError(f"nonliteral palette assignment {name}") from exc
    return assignments


def _affirmative_names(subsection: str, label: str, count: int) -> tuple[str, ...]:
    affirmative = [line for line in subsection.splitlines() if line.startswith("Use ")]
    if len(affirmative) != 1:
        raise FigureContractError(f"expected one affirmative Use sentence in {label}")
    names = tuple(re.findall(r"`([^`]+)`", affirmative[0]))
    if len(names) != count:
        raise FigureContractError(f"expected {count} affirmative map name(s) in {label}")
    prohibitions = [line for line in subsection.splitlines() if "Never use" in line]
    if len(prohibitions) != 1:
        raise FigureContractError(f"expected one Never use sentence in {label}")
    return names


def parse_palette_section(section: str, *, enforce_digest: bool = True) -> Palette:
    """Strictly parse a normalized SOFT-906 palette section.

    Parameters
    ----------
    section
        Palette-section text, which may have non-normalized line endings.
    enforce_digest
        Whether the full-section semantic mutation digest must match the
        repository-owned guide.
    """
    normalized = normalize_palette_section(section)
    if not normalized.startswith("## Color Palettes\n"):
        raise FigureContractError("palette section has an unexpected opening")
    if len(_HEX_LITERAL.findall(normalized)) != 11:
        raise FigureContractError("palette section must contain exactly eleven color literals")

    categorical = _literal_assignments(
        _python_fence(_subsection(normalized, "Categorical"), "Categorical"),
        "Categorical",
    )
    if set(categorical) != {"OKABE_ITO"}:
        raise FigureContractError("Categorical fence must contain only OKABE_ITO")
    okabe_ito = categorical["OKABE_ITO"]
    if not isinstance(okabe_ito, list) or len(okabe_ito) != 8:
        raise FigureContractError("OKABE_ITO must contain exactly eight ordered entries")

    comparison = _literal_assignments(
        _python_fence(_subsection(normalized, "Two-group comparison"), "Two-group comparison"),
        "Two-group comparison",
    )
    expected_roles = {"COLOR_UP", "COLOR_DOWN", "COLOR_NS"}
    if set(comparison) != expected_roles:
        raise FigureContractError("Two-group fence must contain exactly the three named roles")

    color_values = [*okabe_ito, *(comparison[name] for name in ("COLOR_UP", "COLOR_DOWN", "COLOR_NS"))]
    if any(not isinstance(value, str) or _HEX_LITERAL.fullmatch(value) is None for value in color_values):
        raise FigureContractError("palette color entries must be six-digit color literals")

    sequential = _affirmative_names(_subsection(normalized, "Sequential"), "Sequential", 3)
    diverging = _affirmative_names(_subsection(normalized, "Diverging"), "Diverging", 1)
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    if enforce_digest and digest != _PALETTE_SECTION_SHA256:
        raise FigureContractError("SOFT-906 palette section digest does not match the reviewed guide")
    return Palette(
        okabe_ito=tuple(okabe_ito),
        color_up=comparison["COLOR_UP"],
        color_down=comparison["COLOR_DOWN"],
        color_ns=comparison["COLOR_NS"],
        sequential_maps=sequential,
        diverging_map=diverging[0],
        source_section_sha256=digest,
    )


@lru_cache(maxsize=1)
def get_palette() -> Palette:
    """Lazily parse and validate the packaged publication-guide palette."""
    document = _guide_path().read_text(encoding="utf-8")
    return parse_palette_section(isolate_palette_section(document))


@lru_cache(maxsize=1)
def _resolve_font() -> str:
    from matplotlib import font_manager

    for family in ("Arial", "Helvetica", "DejaVu Sans"):
        try:
            font_manager.findfont(family, fallback_to_default=False)
        except ValueError:
            continue
        return family
    raise FigureContractError("none of the publication font fallbacks is installed")


@contextmanager
def _base_publication_style() -> Iterator[ResolvedFigureStyle]:
    """Serialize renderer construction and isolate Matplotlib global style."""
    import matplotlib as mpl

    resolved = ResolvedFigureStyle(selected_font=_resolve_font())
    settings = {
        "font.family": resolved.selected_font,
        "font.size": resolved.base_size,
        "axes.titlesize": resolved.title_size,
        "axes.labelsize": resolved.label_size,
        "xtick.labelsize": resolved.tick_size,
        "ytick.labelsize": resolved.tick_size,
        "legend.fontsize": resolved.tick_size,
        "pdf.fonttype": 42,
        "ps.fonttype": 42,
        "figure.facecolor": "white",
        "axes.facecolor": "white",
        "savefig.facecolor": "white",
        "savefig.transparent": False,
        "axes.linewidth": 0.6,
        "xtick.major.width": 0.6,
        "ytick.major.width": 0.6,
    }
    with _RENDER_LOCK, mpl.rc_context(settings):
        yield resolved


@contextmanager
def publication_style() -> Iterator[ResolvedFigureStyle]:
    """Apply the publication defaults used by newly authored figure scripts."""
    import matplotlib as mpl

    settings = {
        "axes.spines.top": False,
        "axes.spines.right": False,
        "xtick.major.size": 2.0,
        "ytick.major.size": 2.0,
        "xtick.direction": "out",
        "ytick.direction": "out",
        "lines.linewidth": 0.75,
        "lines.markersize": 2.0,
        "legend.frameon": False,
        "figure.dpi": 150,
        "savefig.dpi": 300,
        "savefig.bbox": "tight",
    }
    with _base_publication_style() as resolved, mpl.rc_context(settings):
        yield resolved


def _drawn_tick_ids(figure: Any) -> dict[int, set[int]]:
    """Return, per drawn axis object, the ids of the ticks Matplotlib drew.

    This is ``Axis._update_ticks()``'s membership half without its mutation half.  ``Axis.draw``
    uses ``_update_ticks()`` to decide which ticks to draw, but it also rewrites every tick's
    label text and position, so the inspector can call it neither after the draw -- it resets 3D
    tick labels from their drawn projected positions back to unprojected data coordinates -- nor
    before it, because the draw is what settles the geometry membership depends on: layout engines
    run inside ``Figure.draw``, ``apply_aspect`` inside ``Axes.draw`` and view autoscaling inside
    ``Axes3D.draw``, and each can change the axes box or the view interval, hence the locator's
    tick count.  Membership is therefore re-derived here from the drawn state, mutating nothing.

    The gates are Matplotlib's own, in ``Axes.draw``'s order: a hidden ``Axes`` returns from
    ``draw`` before anything reaches the renderer, ``Axes.draw`` then removes both axis artists
    when the axes is not ``axison``, and ``Axis.draw`` returns before drawing anything when the
    axis object itself is not visible.  ``Axes3D`` is the exception to ``axison``: it leaves
    ``axison`` False for life and gates its own axis drawing on ``_axis3don``, so ``_axis3don``
    governs wherever it exists.

    The view test is Matplotlib's too -- ``_interval_contains_close`` in ``get_transform()`` space,
    with its ``rtol=1e-10``.  An exact data-space containment test instead drops drawn boundary
    labels whose locator value carries float error (``xlim(0, 0.7)`` -> ``0.7000000000000001``).
    """
    from matplotlib.transforms import _interval_contains_close

    drawn_tick_ids: dict[int, set[int]] = {}
    for axis in figure.axes:
        if not axis.get_visible():
            continue
        if not getattr(axis, "_axis3don", axis.axison):
            continue
        for axis_object in (axis.xaxis, axis.yaxis):
            if not axis_object.get_visible():
                continue
            # get_major_ticks/get_minor_ticks only ever extend the tick list; unlike
            # _update_ticks() they never reposition or relabel the ticks the draw just placed.
            ticks = (
                *axis_object.get_major_ticks(len(axis_object.get_majorticklocs())),
                *axis_object.get_minor_ticks(len(axis_object.get_minorticklocs())),
            )
            transform = axis_object.get_transform()
            view_low, view_high = sorted(axis_object.get_view_interval())
            interval = transform.transform([view_low, view_high])
            in_view: set[int] = set()
            for tick in ticks:
                try:
                    location = transform.transform(tick.get_loc())
                except AssertionError:
                    # transform() rejects masked values, which some scales produce; Matplotlib's
                    # own membership test swallows exactly this error and skips the tick.
                    continue
                if _interval_contains_close(interval, location):
                    in_view.add(id(tick))
            drawn_tick_ids[id(axis_object)] = in_view
    return drawn_tick_ids


def inspect_figure_layout(
    figure: Any,
    *,
    primary_axes: Any = None,
) -> FigureLayoutInspection:
    """Return Agg layout evidence without refusing the figure."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.colorbar import Colorbar
    from matplotlib.legend import Legend
    from matplotlib.text import Annotation

    def is_colorbar_axes(axis: Any) -> bool:
        return isinstance(getattr(axis, "_colorbar", None), Colorbar)

    def legend_text(legend: Any) -> str:
        title = legend.get_title().get_text()
        if title.strip():
            return title
        return ", ".join(text.get_text() for text in legend.get_texts() if text.get_text().strip())

    if primary_axes is None:
        primary_axes_count = sum(not is_colorbar_axes(axis) for axis in figure.axes)
    else:
        try:
            primary_axes_override = tuple(primary_axes)
        except TypeError as exc:
            raise ValueError("primary_axes must be an ordered sequence of figure axes") from exc
        if not primary_axes_override:
            raise ValueError("primary_axes must contain at least one axes")
        if len({id(axis) for axis in primary_axes_override}) != len(primary_axes_override):
            raise ValueError("primary_axes must not contain duplicates")
        if any(not any(axis is member for member in figure.axes) for axis in primary_axes_override):
            raise ValueError("primary_axes contains an axes outside the figure")
        if any(is_colorbar_axes(axis) for axis in primary_axes_override):
            raise ValueError("primary_axes must not contain a colorbar axes")
        primary_axes_count = len(primary_axes_override)
    canvas = FigureCanvasAgg(figure)
    canvas.draw()
    renderer = canvas.get_renderer()
    # Both membership and boxes come from the drawn figure; _update_ticks() is never invoked after
    # the draw, because it would undo the 3D tick projection the draw just applied.
    drawn_tick_ids = _drawn_tick_ids(figure)
    enrolled: list[_EnrolledLayoutArtist] = []
    seen_artists: set[int] = set()

    def enroll(
        artist: Any,
        *,
        kind: Literal["axes_title", "suptitle", "legend", "colorbar", "tick_label", "annotation"],
        artist_id: str,
        axes_index: int | None,
        text: str,
    ) -> None:
        identity = id(artist)
        if identity in seen_artists or not artist.get_visible() or (kind != "colorbar" and not text.strip()):
            return
        if isinstance(artist, Annotation) and not artist._check_xy(renderer):
            return
        box = artist.get_window_extent(renderer)
        coordinates = (box.x0, box.y0, box.x1, box.y1)
        if not all(math.isfinite(value) for value in coordinates) or box.width <= 0 or box.height <= 0:
            return
        seen_artists.add(identity)
        enrolled.append(
            _EnrolledLayoutArtist(
                artist=artist,
                ref=LayoutArtistRef(
                    kind=kind,
                    artist_id=artist_id,
                    axes_index=axes_index,
                    text=text,
                ),
                box=box,
            )
        )

    for axes_index, axis in enumerate(figure.axes):
        # Axes.draw and Axes3D.draw both begin `if not self.get_visible(): return`, so a hidden
        # panel -- the ordinary way to blank an unused subplot slot -- contributes no artist of any
        # kind to the saved figure. Enumerated over figure.axes so the skip leaves artist ids of
        # the visible panels unchanged.
        if not axis.get_visible():
            continue
        for position, artist in (
            ("center", axis.title),
            ("left", axis._left_title),
            ("right", axis._right_title),
        ):
            enroll(
                artist,
                kind="axes_title",
                artist_id=f"axes[{axes_index}].title.{position}",
                axes_index=axes_index,
                text=artist.get_text(),
            )
        legends = [child for child in axis.get_children() if isinstance(child, Legend)]
        for legend_index, legend in enumerate(legends):
            enroll(
                legend,
                kind="legend",
                artist_id=f"axes[{axes_index}].legend[{legend_index}]",
                axes_index=axes_index,
                text=legend_text(legend),
            )
        if is_colorbar_axes(axis):
            enroll(
                axis,
                kind="colorbar",
                artist_id=f"axes[{axes_index}].colorbar",
                axes_index=axes_index,
                text="",
            )
        for axis_name, axis_object in (("x", axis.xaxis), ("y", axis.yaxis)):
            # Membership comes from _drawn_tick_ids above; an axis absent from it is one
            # Matplotlib does not draw. Ticks are indexed off the full collection so artist ids
            # stay stable.
            axis_drawn_tick_ids = drawn_tick_ids.get(id(axis_object))
            if axis_drawn_tick_ids is None:
                continue
            for tick_kind, ticks in (
                ("major_tick", axis_object.get_major_ticks()),
                ("minor_tick", axis_object.get_minor_ticks()),
            ):
                for tick_index, tick in enumerate(ticks):
                    if id(tick) not in axis_drawn_tick_ids:
                        continue
                    for label_name in ("label1", "label2"):
                        label = getattr(tick, label_name)
                        enroll(
                            label,
                            kind="tick_label",
                            artist_id=(f"axes[{axes_index}].{axis_name}.{tick_kind}[{tick_index}].{label_name}"),
                            axes_index=axes_index,
                            text=label.get_text(),
                        )
        for annotation_index, annotation in enumerate(axis.texts):
            enroll(
                annotation,
                kind="annotation",
                artist_id=f"axes[{axes_index}].annotation[{annotation_index}]",
                axes_index=axes_index,
                text=annotation.get_text(),
            )
    suptitle = getattr(figure, "_suptitle", None)
    if suptitle is not None:
        enroll(
            suptitle,
            kind="suptitle",
            artist_id="figure.suptitle",
            axes_index=None,
            text=suptitle.get_text(),
        )
    for legend_index, legend in enumerate(figure.legends):
        enroll(
            legend,
            kind="legend",
            artist_id=f"figure.legend[{legend_index}]",
            axes_index=None,
            text=legend_text(legend),
        )

    def intersects(left: Any, right: Any) -> bool:
        return (
            min(left.x1, right.x1) - max(left.x0, right.x0) > 0 and min(left.y1, right.y1) - max(left.y0, right.y0) > 0
        )

    def collision(left: _EnrolledLayoutArtist, right: _EnrolledLayoutArtist) -> LayoutCollision:
        ordered = sorted((left.ref, right.ref), key=lambda ref: ref.artist_id)
        return LayoutCollision(
            collision_class="-".join(sorted((left.ref.kind, right.ref.kind))),
            left=ordered[0],
            right=ordered[1],
        )

    refusal: dict[tuple[str, str], LayoutCollision] = {}
    titled = [item for item in enrolled if item.ref.kind in {"axes_title", "suptitle"}]
    for index, left in enumerate(titled):
        for right in titled[index + 1 :]:
            if left.artist is right.artist or not intersects(left.box, right.box):
                continue
            hit = collision(left, right)
            refusal[(hit.left.artist_id, hit.right.artist_id)] = hit

    scan_status: Literal["complete", "skipped_enrollment_limit"] = "complete"
    advisory: dict[tuple[str, str], LayoutCollision] = {}
    if len(enrolled) > MAX_LAYOUT_ARTISTS:
        scan_status = "skipped_enrollment_limit"
    else:
        for index, left in enumerate(enrolled):
            for right in enrolled[index + 1 :]:
                if (
                    left.artist is right.artist
                    or {left.ref.kind, right.ref.kind} <= {"axes_title", "suptitle"}
                    or not intersects(left.box, right.box)
                ):
                    continue
                hit = collision(left, right)
                advisory[(hit.left.artist_id, hit.right.artist_id)] = hit

    return FigureLayoutInspection(
        primary_axes_count=primary_axes_count,
        enrolled_artist_count=len(enrolled),
        advisory_scan_status=scan_status,
        enrollment_limit=MAX_LAYOUT_ARTISTS,
        refusal_collisions=tuple(refusal[key] for key in sorted(refusal)),
        advisory_collisions=tuple(advisory[key] for key in sorted(advisory)),
    )


def verify_title_extents(figure: Any, *, primary_axes: Any = None) -> FigureLayoutInspection:
    """Refuse positive-area Agg intersections among panel titles and the suptitle."""
    inspection = inspect_figure_layout(figure, primary_axes=primary_axes)
    if inspection.refusal_collisions:
        first = inspection.refusal_collisions[0]
        raise FigureVerificationError(
            f"title extents overlap: {first.left.artist_id} {first.left.text!r} "
            f"intersects {first.right.artist_id} {first.right.text!r}"
        )
    return inspection

def _write_figure_format(figure: Any, path: Path, *, format_name: str, resolved: ResolvedFigureStyle) -> None:
    """Write one concrete Matplotlib figure format to a noncanonical path."""
    try:
        figure.savefig(
            path,
            format=format_name,
            dpi=resolved.png_dpi if format_name == "png" else None,
            facecolor="white",
            transparent=False,
            bbox_inches="tight",
            pad_inches=resolved.pad_inches,
        )
        if format_name == "png":
            from PIL import Image

            with Image.open(path) as image:
                rgb = image.convert("RGB")
                rgb.save(path, format="PNG", dpi=(resolved.png_dpi, resolved.png_dpi))
    except Exception as exc:  # noqa: BLE001
        raise FigureRenderError(exc) from exc


def _simple_figure_path(path: str | Path) -> tuple[Path, str]:
    concrete = Path(path)
    suffix = concrete.suffix
    if suffix not in {".png", ".pdf"}:
        raise FigureRenderError(ValueError("unsupported figure suffix; expected .png or .pdf"))
    return concrete, suffix[1:]


def _simple_figure_candidate(path: Path) -> Path:
    return path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")


def save_figure(figure: Any, path: str | Path) -> Path:
    """Verify and save one lightweight PNG or PDF without closing the figure."""
    concrete, format_name = _simple_figure_path(path)
    with publication_style() as resolved:
        verify_title_extents(figure)
        concrete.parent.mkdir(parents=True, exist_ok=True)
        candidate = _simple_figure_candidate(concrete)
        try:
            _write_figure_format(figure, candidate, format_name=format_name, resolved=resolved)
            _promote_temp(candidate, concrete)
        finally:
            candidate.unlink(missing_ok=True)
    return concrete


def save_figure_pair(figure: Any, stem: str | Path) -> tuple[Path, Path]:
    """Verify once and save a lightweight PNG/PDF pair without closing the figure."""
    concrete_stem = Path(stem)
    if concrete_stem.suffix:
        raise FigureRenderError(ValueError("figure-pair stem must be suffix-free"))
    png_path, png_format = _simple_figure_path(concrete_stem.with_suffix(".png"))
    pdf_path, pdf_format = _simple_figure_path(concrete_stem.with_suffix(".pdf"))
    with publication_style() as resolved:
        verify_title_extents(figure)
        concrete_stem.parent.mkdir(parents=True, exist_ok=True)
        png_candidate = _simple_figure_candidate(png_path)
        pdf_candidate = _simple_figure_candidate(pdf_path)
        try:
            _write_figure_format(figure, png_candidate, format_name=png_format, resolved=resolved)
            _write_figure_format(figure, pdf_candidate, format_name=pdf_format, resolved=resolved)
            _promote_temp(png_candidate, png_path)
            _promote_temp(pdf_candidate, pdf_path)
        finally:
            png_candidate.unlink(missing_ok=True)
            pdf_candidate.unlink(missing_ok=True)
    return png_path, pdf_path


def _promote_temp(temp_path: Path, canonical_path: Path) -> None:
    with temp_path.open("rb") as handle:
        os.fsync(handle.fileno())
    os.replace(temp_path, canonical_path)



__all__ = [
    "CELL_1COL",
    "CELL_2COL",
    "FIGURE_SIZE_PRESETS",
    "NATURE_1COL",
    "NATURE_15COL",
    "NATURE_2COL",
    "FigureLayoutInspection",
    "FigureRenderError",
    "FigureSize",
    "FigureVerificationError",
    "Palette",
    "ResolvedFigureStyle",
    "get_palette",
    "inspect_figure_layout",
    "publication_style",
    "save_figure",
    "save_figure_pair",
    "verify_title_extents",
]

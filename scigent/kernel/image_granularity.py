"""Image-granularity classification for tool-result image blocks.

WHAT IT DOES
------------
Every image a tool returns is projected to a downscale tier — a long-edge pixel budget:

    full=2576  standard=1568  gist=1024  thumbnail=512   (see IMAGE_TIER_EDGES)

Each tier roughly halves the visual-token cost of the one above it. The tier is bounded
at the kernel tool-result boundary (D10) before the durable transcript, so the stored
bytes match what the model sees. `full` (2576) is the server-side ceiling — bounding to
it is lossless (the API downscales anything larger to exactly this anyway).

POLICY: DEFAULT-FULL, SHRINK ONLY THE PROVABLY-EMPTY
----------------------------------------------------
This does NOT try to pick the "optimal" tier per image. A live study settled that it
can't: on 101 strict-verbatim ground-truth labels (the deepest tier at which the model
still reproduces every number and label — training/eval_tiersweep.py --strict), **73% of
real scientific pages need full**, and **no cheap image feature separates the
downscalable pages from the full-needing ones**. The band-energy *fraction* was actually
anti-correlated with the safe tier (spearman -0.17); its *magnitude*, ink density, and
stroke width all overlap completely between the two classes (full pages span mean-energy
7.6..1025, downscalable pages 124..2004). "Safe to shrink" depends on whether the
*critical* information is fine text — which no global statistic can see.

So the policy is conservative and asymmetric:

  * Keep EVERY image at FULL unless it has so little detail that shrinking is
    unambiguously lossless — i.e. blank / whitespace-dominated / empty-plot frames.
  * `_energy_per_px` measures the ABSOLUTE mean band energy (fine 1-2px + mid 3-8px
    detail) per pixel — "how much detail is here to lose". Above `_DETAIL_FLOOR` (5.0,
    set just under the lowest-energy real page at 7.59 → zero false-downscale) the image
    is real content and stays FULL. Below it, a magnitude ladder shrinks by how empty the
    frame is (`_BELOW_FLOOR_LADDER`).

Consequence: on real document corpora this yields ~0 savings (every page stays full) —
that is the point. Savings come only from genuinely-empty images (blank renders, sparse
single-panel figures, whitespace pages) that show up in production, where shrinking loses
nothing. The trade is deliberate: never risk a real page's verbatim detail; harvest the
free wins on empty ones.

OTHER GUARANTEES
----------------
  * ALPHA is composited onto WHITE before grayscale (see _to_gray). A bare convert("L")
    drops alpha, so a transparent-background figure (RGB=0 under alpha=0, near-black ink)
    would collapse to a uniform frame and be misread as blank; compositing keeps the ink
    visible exactly as the model sees it.
  * A GATE short-circuits images already <= GIST_EDGE on the long edge: returned at FULL
    untouched (a later lossless bound no-ops the "upscale"; also skips all compute).
  * Any error at all falls back to FULL_EDGE — an image must never break a tool call, and
    must never be silently over-shrunk because of a decode hiccup.
  * Large frames are strided down before the box-filter pass to bound cost. For broadband
    content striding aliases fine detail UPWARD, which is safe for the near-blank test.
    CAVEAT (SOFT-2164 follow-up): this is NOT unconditional. A pixel-exact periodic frame
    whose fundamental period is commensurate with the data-dependent stride (e.g. a synthetic
    grating / aligned ordered-dither halftone) aliases DOWN — its measured energy can collapse
    toward zero and be false-downscaled. Real (anti-aliased, noisy, non-periodic) renders do
    not trigger this; a follow-up replaces the naked subsample with an area/box decimation and
    re-calibrates the floor.
"""

from __future__ import annotations

import base64
import io

import numpy as np
from PIL import Image
from scipy import ndimage

# --- Tier ladder (long-edge pixels), most -> least detail ---------------------
FULL_EDGE = 2576
STANDARD_EDGE = 1568
GIST_EDGE = 1024
THUMBNAIL_EDGE = 512

# Canonical ordered ladder (most -> least detail).
IMAGE_TIER_EDGES = (FULL_EDGE, STANDARD_EDGE, GIST_EDGE, THUMBNAIL_EDGE)

# Readable name -> edge, for callers/logging.
IMAGE_TIERS = {
    "full": FULL_EDGE,
    "standard": STANDARD_EDGE,
    "gist": GIST_EDGE,
    "thumbnail": THUMBNAIL_EDGE,
}

# DETAIL FLOOR — the single decision boundary. Above it, keep FULL; below it, ladder down.
#
# Calibrated on 101 strict-verbatim ground-truth labels (training/eval_tiersweep.py --strict
# + calibrate_floor.py): the deepest tier at which the model still reproduces EVERY number
# and label. Finding: 73% of real scientific pages need FULL, and NO cheap feature — neither
# the band-energy fraction (spearman -0.17, anti-correlated) NOR its magnitude — separates
# the downscalable pages from the full-needing ones; they overlap completely (full pages span
# mean-energy 7.6..1025, downscalable pages 124..2004). So we do NOT try to pick the optimal
# tier. Instead: keep everything at FULL and only shrink content with so little detail that
# shrinking is unambiguously lossless. The lowest-energy real page measured 7.59, so 5.0 sits
# just below it — guaranteeing ZERO false-downscale of real content. In practice only blank /
# whitespace-dominated / empty-plot frames fall below it; every real page stays FULL.
_DETAIL_FLOOR = 5.0  # mean (fine+mid) band energy per pixel

# Below-floor ladder (near-blank content only): how empty -> how deep. (energy < x -> tier)
# THUMBNAIL is reserved for essentially-ZERO energy (truly blank / uniform frames). A live
# spot-check caught a near-blank page at energy 0.30 — a single faint caption — losing a
# digit ("Figure 3."->"Figure 2") when it went to thumbnail; at gist (1024px) a ~14px caption
# survives as ~5.6px (above the 5px legibility floor). So anything with *detectable* content
# routes to gist, not thumbnail.
_BELOW_FLOOR_LADDER = ((0.1, THUMBNAIL_EDGE), (2.5, GIST_EDGE), (_DETAIL_FLOOR, STANDARD_EDGE))

# Cost cap: frames larger than this are strided down before the box-filter energy pass.
# For broadband content a stride aliases fine detail UPWARD, which is safe for a "is this
# near-blank?" magnitude test, and the tier is stride-INVARIANT for such content (corpus +
# dense classify identically at 1.0 vs 2.5 MP), so this is a pure LATENCY knob for it.
# CAVEAT (SOFT-2164 follow-up): NOT unconditional — a pixel-exact periodic frame commensurate
# with the (data-dependent) stride aliases DOWN and can be false-downscaled; anti-aliased real
# renders don't, but the follow-up swaps this naked subsample for an area/box decimation.
# Recalibrated 2.5->1.0 MP: bounds
# worst-case classify to ~7 ms even on a 48 MP frame (vs ~13-30 ms at higher caps), with no
# tier change. The near-blank decision only ever fires on small (unstrided) frames, so the
# floor stays calibration-consistent. (Was the whole-frame/packed crossover before the
# ratio classifier was removed; that rationale is gone.)
_ONE_PASS_MAX_PX = 1_000_000


def _to_gray(img: Image.Image) -> np.ndarray:
    """Grayscale float32 array, compositing any alpha onto WHITE first.

    A bare ``img.convert("L")`` drops the alpha channel, so a transparent-
    background figure (e.g. matplotlib ``savefig(transparent=True)``, which
    leaves RGB=0 under alpha=0 and draws near-black text) collapses to a
    uniform frame — its text reads as zero energy and the image is wrongly
    classified blank. Compositing onto an opaque white background first keeps
    dark ink visible against the paper, exactly as the model will see it.
    """
    has_alpha = img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info)
    if has_alpha:
        rgba = img.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        img = Image.alpha_composite(bg, rgba)
    return np.asarray(img.convert("L"), dtype=np.float32)


def _bands(c: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Return (hp^2, mp^2): squared fine-band (1-2px) and mid-band (3-8px) detail of a tile."""
    b1 = ndimage.uniform_filter(c, 3)  # ~1-2px detail (tiny-text strokes)
    b3 = ndimage.uniform_filter(c, 9)  # ~3-8px detail (normal text/lines)
    hp = c - b1
    mp = b1 - b3
    return hp * hp, mp * mp


def _energy_per_px(gray: np.ndarray) -> float:
    """Mean (fine+mid) band energy per pixel — "how much detail is here to lose".

    This is the ABSOLUTE detail magnitude (not the fine/mid fraction). Large frames are
    strided down to bound the box-filter cost; for broadband content a stride aliases fine
    detail UPWARD, which is safe for the near-blank test. CAVEAT (SOFT-2164 follow-up): a
    pixel-exact periodic frame commensurate with the stride aliases DOWN and its energy can
    collapse toward zero (false-downscale); anti-aliased real renders don't. A follow-up
    replaces this naked subsample with an area/box decimation and re-calibrates the floor.
    """
    n = gray.size
    if n > _ONE_PASS_MAX_PX:
        step = int(np.ceil((n / _ONE_PASS_MAX_PX) ** 0.5))
        gray = gray[::step, ::step]
    hp2, mp2 = _bands(gray)
    return (float(hp2.sum()) + float(mp2.sum())) / gray.size


def classify_long_edge(img: Image.Image) -> int:
    """Choose a granularity tier (long-edge px) for a PIL image.

    Policy (calibrated on strict-verbatim ground truth — see _DETAIL_FLOOR): keep every
    image at FULL unless it has so little detail that shrinking is unambiguously lossless.
    Above the detail floor -> FULL. Below it (blank / whitespace / empty-plot frames) ->
    a magnitude ladder picks how far to shrink by how empty the frame is.

    Returns one of IMAGE_TIER_EDGES. Never raises: any error falls back to FULL_EDGE so an
    image can never break a tool call.

    GATE: an image already <= GIST_EDGE on the long edge is returned at FULL_EDGE untouched
    (a later lossless bound no-ops the "upscale", and there is nothing to gain from shrinking).
    """
    try:
        if max(img.size) <= GIST_EDGE:
            return FULL_EDGE
        energy = _energy_per_px(_to_gray(img))
        if energy >= _DETAIL_FLOOR:
            return FULL_EDGE  # real content — never risk it
        for thr, edge in _BELOW_FLOOR_LADDER:  # near-blank: shrink by how empty
            if energy < thr:
                return edge
        return STANDARD_EDGE
    except Exception:
        return FULL_EDGE


def classify_block_edge(block: dict) -> int:
    """Classify an Anthropic base64 image content-block.

    Expects {"type": "image", "source": {"type": "base64", "media_type": ..,
    "data": ..}}. Decodes to a PIL image and delegates to classify_long_edge.
    On any failure (non-image block, undecodable data) returns FULL_EDGE and
    never raises. This is the kernel-facing entry point.
    """
    try:
        source = block["source"]
        if source.get("type") != "base64":
            return FULL_EDGE
        raw = base64.b64decode(source["data"])
        with Image.open(io.BytesIO(raw)) as img:
            img.load()
            return classify_long_edge(img)
    except Exception:
        return FULL_EDGE

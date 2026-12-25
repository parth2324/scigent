"""Figure generation for SCIGENT telemetry reports.

Requires matplotlib. Imported lazily — if matplotlib is absent the report
is written without figures and no exception is raised.

Four figures per run:
  fig_cost_<stamp>.png        — USD cost by role / provider / model
  fig_token_io_<stamp>.png    — normalized token composition by role / provider / model
  fig_cache_<stamp>.png       — cache hit + write rate by role / provider / model
  fig_cache_bp_<stamp>.png    — per-breakpoint cache hit rate (single-axis bar)
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from scigent.telemetry.logger import TelemetryReport


def gen_figures(
    report: TelemetryReport,
    run_dir: Path,
    stamp: str,
) -> tuple[Path, Path, Path, Path] | None:
    """Generate the four telemetry figures and save as PNGs in run_dir.

    Returns (cost_path, token_io_path, cache_path, cache_bp_path) on success,
    None if matplotlib is not installed.
    """
    try:
        import matplotlib

        matplotlib.use("Agg")  # non-interactive backend — safe in atexit
        import matplotlib.pyplot as plt
        import matplotlib.ticker as mticker
        import numpy as np
    except ImportError:
        return None

    def _breakdowns() -> list[tuple[str, dict[str, Any]]]:
        return [("role", report.by_role), ("provider", report.by_provider), ("model", report.by_model)]

    # -----------------------------------------------------------------------
    # Cost
    # -----------------------------------------------------------------------
    fig_cost, axes = plt.subplots(1, 3, figsize=(12, 4))
    fig_cost.suptitle("Cost (USD)", fontsize=12, fontweight="bold")
    for ax, (dim, breakdown) in zip(axes, _breakdowns()):
        names = sorted(breakdown)
        if not names:
            ax.set_visible(False)
            continue
        x = np.arange(len(names))
        values = [breakdown[n]["usd"] for n in names]
        bars = ax.bar(x, values, color="#4C72B0", width=0.5, edgecolor="white")
        ax.set_xticks(x)
        ax.set_xticklabels(names, fontsize=9)
        ax.set_ylabel("USD", fontsize=9)
        ax.set_title(f"by {dim}", fontsize=10, fontweight="bold")
        ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"${v:.4f}"))
        ax.spines[["top", "right"]].set_visible(False)
        for bar, val in zip(bars, values):
            ax.text(
                bar.get_x() + bar.get_width() / 2, bar.get_height(), f"${val:.4f}", ha="center", va="bottom", fontsize=8
            )
    fig_cost.tight_layout()

    # -----------------------------------------------------------------------
    # Token composition (100% normalized stacked)
    # -----------------------------------------------------------------------
    COLORS = ["#4C72B0", "#55A868", "#C44E52", "#8172B2"]
    TOKEN_KEYS = ["input_tokens", "output_tokens", "cache_read_tokens", "cache_create_tokens"]
    TOKEN_LABELS = ["input", "output", "cache_read", "cache_create"]

    fig_tok, axes = plt.subplots(1, 3, figsize=(13, 4))
    fig_tok.suptitle("Token Composition (normalized)", fontsize=12, fontweight="bold")
    for ax, (dim, breakdown) in zip(axes, _breakdowns()):
        names = sorted(breakdown)
        if not names:
            ax.set_visible(False)
            continue
        x = np.arange(len(names))
        raw = {k: np.array([breakdown[n][k] for n in names], dtype=float) for k in TOKEN_KEYS}
        totals = sum(raw[k] for k in TOKEN_KEYS)
        safe_totals = np.where(totals == 0, 1, totals)
        bottoms = np.zeros(len(names))
        for key, label, color in zip(TOKEN_KEYS, TOKEN_LABELS, COLORS):
            fracs = raw[key] / safe_totals
            ax.bar(x, fracs, bottom=bottoms, label=label, color=color, width=0.5, edgecolor="white")
            bottoms += fracs
        for i, total in enumerate(totals):
            ax.text(i, 1.02, f"{total:,.0f}", ha="center", va="bottom", fontsize=7.5, color="#444")
        ax.set_xticks(x)
        ax.set_xticklabels(names, fontsize=9)
        ax.set_ylabel("Token share", fontsize=9)
        ax.set_ylim(0, 1.15)
        ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:.0%}"))
        ax.set_title(f"by {dim}", fontsize=10, fontweight="bold")
        ax.spines[["top", "right"]].set_visible(False)
        if dim == "role":
            ax.legend(fontsize=8, loc="lower right")
    fig_tok.tight_layout()

    # -----------------------------------------------------------------------
    # Cache rates (grouped bars)
    # -----------------------------------------------------------------------
    fig_cache, axes = plt.subplots(1, 3, figsize=(12, 4))
    fig_cache.suptitle("Cache Rates", fontsize=12, fontweight="bold")
    width = 0.3
    for ax, (dim, breakdown) in zip(axes, _breakdowns()):
        names = sorted(breakdown)
        if not names:
            ax.set_visible(False)
            continue
        x = np.arange(len(names))
        hit_rates, write_rates = [], []
        for n in names:
            s = breakdown[n]
            inp, cr, cc = s["input_tokens"], s["cache_read_tokens"], s["cache_create_tokens"]
            hit_rates.append(cr / (inp + cr) if (inp + cr) > 0 else None)
            write_rates.append(cc / (inp + cr + cc) if (inp + cr + cc) > 0 else None)
        hit_vals = [v if v is not None else 0.0 for v in hit_rates]
        write_vals = [v if v is not None else 0.0 for v in write_rates]
        hit_bars = ax.bar(x - width / 2, hit_vals, width, label="hit rate", color="#55A868", edgecolor="white")
        write_bars = ax.bar(x + width / 2, write_vals, width, label="write rate", color="#C44E52", edgecolor="white")
        for bar, rate in zip(hit_bars, hit_rates):
            if rate is None:
                bar.set_hatch("///")
                bar.set_alpha(0.3)
        for bar, rate in zip(write_bars, write_rates):
            if rate is None:
                bar.set_hatch("///")
                bar.set_alpha(0.3)
        ax.set_xticks(x)
        ax.set_xticklabels(names, fontsize=9)
        ax.set_ylabel("Rate", fontsize=9)
        ax.set_ylim(0, 1.1)
        ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:.0%}"))
        ax.set_title(f"by {dim}", fontsize=10, fontweight="bold")
        ax.spines[["top", "right"]].set_visible(False)
        if dim == "role":
            ax.legend(fontsize=8)
    fig_cache.tight_layout()

    # -----------------------------------------------------------------------
    # Cache breakpoint hit rates (single-axis bar)
    # -----------------------------------------------------------------------
    bp_rates = report.cache_breakpoint_hit_rate
    fig_bp, ax = plt.subplots(figsize=(7, 4))
    fig_bp.suptitle("Cache Breakpoint Hit Rate", fontsize=12, fontweight="bold")
    if bp_rates:
        labels = list(bp_rates.keys())
        values = [bp_rates[lbl] for lbl in labels]
        x = np.arange(len(labels))
        bars = ax.bar(x, values, color="#55A868", width=0.5, edgecolor="white")
        ax.set_xticks(x)
        ax.set_xticklabels(labels, fontsize=9)
        ax.set_ylabel("Hit rate", fontsize=9)
        ax.set_ylim(0, 1.1)
        ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:.0%}"))
        for bar, val in zip(bars, values):
            ax.text(
                bar.get_x() + bar.get_width() / 2, bar.get_height(), f"{val:.0%}", ha="center", va="bottom", fontsize=8
            )
        ax.spines[["top", "right"]].set_visible(False)
    else:
        ax.set_visible(False)
    if bp_rates:
        fig_bp.tight_layout()

    # -----------------------------------------------------------------------
    # Save
    # -----------------------------------------------------------------------
    cost_path = run_dir / f"fig_cost_{stamp}.png"
    tok_path = run_dir / f"fig_token_io_{stamp}.png"
    cache_path = run_dir / f"fig_cache_{stamp}.png"
    bp_path = run_dir / f"fig_cache_bp_{stamp}.png"

    fig_cost.savefig(cost_path, dpi=150, bbox_inches="tight")
    fig_tok.savefig(tok_path, dpi=150, bbox_inches="tight")
    fig_cache.savefig(cache_path, dpi=150, bbox_inches="tight")
    fig_bp.savefig(bp_path, dpi=150, bbox_inches="tight")

    plt.close("all")
    return cost_path, tok_path, cache_path, bp_path

#!/usr/bin/env python3
"""Deterministically generate 4 large synthetic PNG fixtures for a vision livetest.

Each image has a long edge of ~3800px so a kernel downscale to 1568/2576px
actually degrades the fine-grained content. Fixtures are graded by information
density (sparse -> ultra). A machine-readable ground-truth JSON records the exact
dimensions and a set of planted probe questions/answers per image.

Run:
    .venv/bin/python livetest/fixtures/low_effort_stress/_generate_synthetic.py

Output is fully deterministic: fixed RNG seed, no timestamps, no run-to-run
randomness. Re-running (re)produces byte-stable content (modulo library version).
"""

from __future__ import annotations

import json
import os

import matplotlib

matplotlib.use("Agg")  # headless, deterministic raster backend
import matplotlib.pyplot as plt
from matplotlib import font_manager

HERE = os.path.dirname(os.path.abspath(__file__))
GROUND_TRUTH_PATH = os.path.join(HERE, "ground_truth_synthetic.json")

# Long edge target. Must be comfortably above 2576px so a downscale engages.
LONG_EDGE = 3800

# Deterministic font: matplotlib's bundled DejaVuSans (TrueType, crisp).
_FONT = font_manager.FontProperties(family="DejaVu Sans")
_FONT_MONO = font_manager.FontProperties(family="DejaVu Sans Mono")

# Deterministic global style.
plt.rcParams["font.family"] = "DejaVu Sans"
plt.rcParams["svg.hashsalt"] = "scigent-low-effort-stress"


def _save(fig, path, w_px, h_px, dpi=100):
    fig.set_size_inches(w_px / dpi, h_px / dpi)
    fig.savefig(path, dpi=dpi, facecolor="white")
    plt.close(fig)


# --------------------------------------------------------------------------- #
# 1. sparse_chart.png  -- 6 bars, HUGE labels
# --------------------------------------------------------------------------- #
def gen_sparse_chart(path):
    W, H = LONG_EDGE, int(LONG_EDGE * 0.62)  # 3800 x 2356
    categories = ["Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot"]
    values = [42, 87, 63, 128, 95, 51]

    fig, ax = plt.subplots()
    bars = ax.bar(categories, values, color="#3b6fb0", width=0.6)

    ax.set_title("Quarterly Widget Output by Team", fontsize=52, pad=40, weight="bold")
    ax.set_ylabel("Units Produced", fontsize=44)
    ax.set_xlabel("Team", fontsize=44)
    ax.tick_params(axis="x", labelsize=40)
    ax.tick_params(axis="y", labelsize=36)
    ax.set_ylim(0, 150)

    # Huge value labels on top of each bar.
    for rect, v in zip(bars, values):
        ax.text(
            rect.get_x() + rect.get_width() / 2,
            v + 3,
            str(v),
            ha="center",
            va="bottom",
            fontsize=46,
            weight="bold",
        )

    fig.tight_layout()
    _save(fig, path, W, H)

    probes = [
        {"q": "What is the value of the 'Delta' bar?", "a": "128"},
        {"q": "What is the value of the 'Bravo' bar?", "a": "87"},
        {"q": "What is the value of the 'Alpha' bar?", "a": "42"},
        {"q": "What is the value of the 'Echo' bar?", "a": "95"},
        {"q": "What is the value of the 'Charlie' bar?", "a": "63"},
        {"q": "What is the value of the 'Foxtrot' bar?", "a": "51"},
        {"q": "Which team has the highest bar?", "a": "Delta"},
    ]
    return (W, H), probes


# --------------------------------------------------------------------------- #
# 2. medium_figure.png -- line plot with legend + annotations
# --------------------------------------------------------------------------- #
def gen_medium_figure(path):
    W, H = LONG_EDGE, int(LONG_EDGE * 0.66)  # 3800 x 2508

    x = list(range(0, 13))
    # Three deterministic series.
    series_a = [10, 14, 19, 23, 28, 35, 41, 44, 47, 46, 44, 43, 42]  # "North Region"
    series_b = [22, 24, 27, 30, 34, 39, 45, 52, 61, 73, 88, 81, 76]  # "South Region"
    series_c = [5, 6, 8, 11, 15, 20, 26, 33, 41, 50, 60, 71, 83]  # "West Region"

    fig, ax = plt.subplots()
    ax.plot(x, series_a, marker="o", linewidth=3, markersize=9, label="North Region", color="#c0392b")
    ax.plot(x, series_b, marker="s", linewidth=3, markersize=9, label="South Region", color="#27ae60")
    ax.plot(x, series_c, marker="^", linewidth=3, markersize=9, label="West Region", color="#2980b9")

    ax.set_title("Monthly Active Sensors by Region (2024)", fontsize=40, pad=30, weight="bold")
    ax.set_xlabel("Month Index", fontsize=30)
    ax.set_ylabel("Active Sensors (thousands)", fontsize=30)
    ax.tick_params(labelsize=24)
    ax.set_xlim(-0.3, 12.8)
    ax.set_ylim(0, 100)
    ax.grid(True, alpha=0.3)

    # Legend at a moderate size (~14-16pt equivalent at this scale).
    ax.legend(fontsize=28, loc="upper left", framealpha=0.95)

    # Annotate the South Region peak (value 88 at month index 10).
    ax.annotate(
        "South peak = 88",
        xy=(10, 88),
        xytext=(6.2, 92),
        fontsize=26,
        weight="bold",
        arrowprops=dict(arrowstyle="->", color="#27ae60", lw=2.5),
    )
    # Annotate the West Region endpoint.
    ax.annotate(
        "West end = 83",
        xy=(12, 83),
        xytext=(8.5, 66),
        fontsize=26,
        weight="bold",
        arrowprops=dict(arrowstyle="->", color="#2980b9", lw=2.5),
    )

    fig.tight_layout()
    _save(fig, path, W, H)

    probes = [
        {"q": "What is the peak value of the South Region series, per its annotation?", "a": "88"},
        {"q": "What value does the annotation give for the West Region endpoint?", "a": "83"},
        {"q": "List the three legend entries (region names).", "a": "North Region, South Region, West Region"},
        {"q": "At which month index does the South Region reach its annotated peak?", "a": "10"},
    ]
    return (W, H), probes


# --------------------------------------------------------------------------- #
# 3. dense_table.png -- 30 rows x 8 columns, small numbers
# --------------------------------------------------------------------------- #
def gen_dense_table(path):
    import random

    rng = random.Random(20240117)  # fixed seed -> deterministic cell contents

    W, H = LONG_EDGE, int(LONG_EDGE * 0.72)  # 3800 x 2736

    col_headers = ["ID", "Q1", "Q2", "Q3", "Q4", "Total", "Growth", "Score"]
    n_rows = 30
    row_labels = [f"R{str(i + 1).zfill(2)}" for i in range(n_rows)]

    # Build deterministic cell data.
    table = []
    for i in range(n_rows):
        rid = 1000 + i * 7
        q1 = rng.randint(100, 999)
        q2 = rng.randint(100, 999)
        q3 = rng.randint(100, 999)
        q4 = rng.randint(100, 999)
        total = q1 + q2 + q3 + q4
        growth = round(rng.uniform(-15.0, 40.0), 1)
        score = round(rng.uniform(0.0, 100.0), 2)
        table.append([str(rid), str(q1), str(q2), str(q3), str(q4), str(total), f"{growth:+.1f}%", f"{score:.2f}"])

    fig, ax = plt.subplots()
    ax.axis("off")

    # bbox=[x0, y0, w, h] in axes coords makes the table fill the whole axes,
    # so all 31 rows stretch across the tall canvas (default loc="center" tables
    # collapse into a thin centered strip — the bug this replaces).
    the_table = ax.table(
        cellText=table,
        colLabels=col_headers,
        rowLabels=row_labels,
        cellLoc="center",
        rowLoc="center",
        bbox=[0.0, 0.0, 1.0, 1.0],
    )
    the_table.auto_set_font_size(False)
    the_table.set_fontsize(13)  # crisp at full 3800px res, blurs under a 1568px downscale

    # Bold the header row and row labels.
    for (r, c), cell in the_table.get_celld().items():
        if r == 0 or c == -1:
            cell.set_text_props(weight="bold")
            cell.set_facecolor("#e8eef5")
        cell.set_edgecolor("#888888")

    # Reserve the top strip for the title; the axes (and thus the full-bleed table)
    # occupy the rest.
    fig.suptitle("Regional Performance Ledger", fontsize=34, y=0.975, weight="bold")
    fig.subplots_adjust(left=0.04, right=0.99, top=0.94, bottom=0.01)
    _save(fig, path, W, H)

    # Pick 6 named-coordinate cells for probes (row label + column header).
    def cell(row_label, col_header):
        r = row_labels.index(row_label)
        c = col_headers.index(col_header)
        return table[r][c]

    probes = [
        {"q": "In the table, what is the value at row R01, column ID?", "a": cell("R01", "ID")},
        {"q": "In the table, what is the value at row R15, column Total?", "a": cell("R15", "Total")},
        {"q": "In the table, what is the value at row R30, column Score?", "a": cell("R30", "Score")},
        {"q": "In the table, what is the value at row R07, column Q3?", "a": cell("R07", "Q3")},
        {"q": "In the table, what is the value at row R22, column Growth?", "a": cell("R22", "Growth")},
        {"q": "In the table, what is the value at row R11, column Q1?", "a": cell("R11", "Q1")},
    ]
    return (W, H), probes


# --------------------------------------------------------------------------- #
# 4. finegrid.png -- ~200 tiny unique alphanumeric codes in labeled grid
# --------------------------------------------------------------------------- #
def gen_finegrid(path):
    import random

    rng = random.Random(770991)  # fixed seed -> deterministic codes

    W, H = LONG_EDGE, int(LONG_EDGE * 0.80)  # 3800 x 3040

    n_rows = 16
    n_cols = 13  # 16*13 = 208 cells
    row_labels = [f"R{i + 1}" for i in range(n_rows)]
    col_labels = [f"C{j + 1}" for j in range(n_cols)]

    letters = "ABCDEFGHJKLMNPQRSTUVWXYZ"  # no I/O to avoid ambiguity
    digits = "0123456789"

    def make_code():
        return rng.choice(letters) + rng.choice(digits) + rng.choice(letters) + rng.choice(digits)

    # Ensure uniqueness deterministically.
    codes = {}  # (r,c) -> code
    seen = set()
    for r in range(n_rows):
        for c in range(n_cols):
            code = make_code()
            while code in seen:
                code = make_code()
            seen.add(code)
            codes[(r, c)] = code

    fig, ax = plt.subplots()
    ax.set_xlim(0, n_cols + 1)
    ax.set_ylim(0, n_rows + 1)
    ax.invert_yaxis()
    ax.axis("off")
    ax.set_title("Component Serial Grid", fontsize=30, pad=18, weight="bold")

    # Column headers (top).
    for c in range(n_cols):
        ax.text(
            c + 1,
            0.35,
            col_labels[c],
            ha="center",
            va="center",
            fontsize=9,
            weight="bold",
            color="#1a3a6b",
            fontproperties=_FONT_MONO,
        )
    # Row headers (left).
    for r in range(n_rows):
        ax.text(
            0.35,
            r + 1,
            row_labels[r],
            ha="center",
            va="center",
            fontsize=9,
            weight="bold",
            color="#1a3a6b",
            fontproperties=_FONT_MONO,
        )

    # Tiny codes (~6pt-equivalent at this DPI).
    for r in range(n_rows):
        for c in range(n_cols):
            ax.text(
                c + 1,
                r + 1,
                codes[(r, c)],
                ha="center",
                va="center",
                fontsize=8,
                fontproperties=_FONT_MONO,
                color="#111111",
            )

    # Light grid lines.
    for c in range(n_cols + 1):
        ax.plot([c + 0.5, c + 0.5], [0.5, n_rows + 0.5], color="#cccccc", lw=0.6)
    for r in range(n_rows + 1):
        ax.plot([0.5, n_cols + 0.5], [r + 0.5, r + 0.5], color="#cccccc", lw=0.6)

    fig.tight_layout()
    _save(fig, path, W, H)

    def code_at(row_label, col_label):
        r = row_labels.index(row_label)
        c = col_labels.index(col_label)
        return codes[(r, c)]

    picks = [
        ("R1", "C1"),
        ("R4", "C7"),
        ("R8", "C3"),
        ("R12", "C4"),
        ("R16", "C13"),
        ("R10", "C10"),
        ("R2", "C11"),
        ("R14", "C6"),
    ]
    probes = [
        {"q": f"In the serial grid, what alphanumeric code is at row {rl}, col {cl}?", "a": code_at(rl, cl)}
        for rl, cl in picks
    ]
    return (W, H), probes


# --------------------------------------------------------------------------- #
def main():
    ground_truth = {}

    specs = [
        ("sparse_chart.png", "sparse", gen_sparse_chart),
        ("medium_figure.png", "medium", gen_medium_figure),
        ("dense_table.png", "dense", gen_dense_table),
        ("finegrid.png", "ultra", gen_finegrid),
    ]

    for filename, density, fn in specs:
        path = os.path.join(HERE, filename)
        (w, h), probes = fn(path)
        ground_truth[filename] = {
            "dims": [w, h],
            "density": density,
            "probes": probes,
        }
        print(f"wrote {path}  ({w}x{h})")

    with open(GROUND_TRUTH_PATH, "w") as f:
        json.dump(ground_truth, f, indent=2)
        f.write("\n")
    print(f"wrote {GROUND_TRUTH_PATH}")


if __name__ == "__main__":
    main()

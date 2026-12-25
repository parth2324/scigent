---
name: publication_figures_guide
slash: figures
description: Publication-quality figure standards (Nature/Cell/Science) — public plotting setup, journal column sizes, colorblind-safe palettes, per-plot recipes (volcano, heatmap, GSEA dot, dose-response, UMAP, reversal, phenotype), multi-panel composition, deterministic static posters, the params contract for an interactive `viewer` rendition (embedding, table, plotly, 3dmol), saving, and common-mistake fixes.
# required_tools: the EXECUTION-SUBSTRATE case. Read in full: not one name in this body
# resolves to a registry manifest — every recipe is library-level scigent.plotting/matplotlib/seaborn/scanpy
# (public setup, size presets, palettes, per-plot recipes, subplot_mosaic, save + close).
# So the honest declaration is neither [] nor a plotting tool: the procedure IS code that must run
# somewhere, and that somewhere is the sandbox. This qualifies under the substrate rule because the
# fences are executable code (defs, assignments, loops, savefig), not call-notation for a registry
# tool — the discriminator applied uniformly across this batch. `[]` would have made the guide
# maximally scopeable, including to personas that cannot run Python at all.
# NOT drift: the registry ships plot_volcano / plot_heatmap / plot_umap / plot_dose_response and this
# guide deliberately reimplements all four in raw matplotlib for journal-grade control — it never
# calls them, so they are correctly absent.
required_tools: [run_python]
domain: infra
tags: [figures, visualization, matplotlib, seaborn, publication, plotting]
---

# Publication-Quality Figure Guide

**Vision figure provenance.** A pathway/program movement figure must receive values from
`query_vision_scores(..., dataset="tahoe100m", relation="differential")` or the same call with
`dataset="caspian"`; vocabulary comes from `list_vision_gene_sets` with matching selectors. Record
the selected tool, dataset, relation, and release. Never cite a raw member filename as the scoring
source. Absolute-activity figures explicitly use `relation="absolute"` and do not imply movement.

Standards and best practices for generating figures suitable for Nature, Cell, and Science.
All SCIGENT-generated figures should follow these guidelines by default. (Soul rule: every figure is
saved to `ARTIFACT_DIR`, never `plt.show()` — see the Saving section.)

## Scientific Pre-Plot Specification

Before plotting, write and retain this pre-plot specification. Every field MUST be explicit; `not applicable` is allowed only with a reason.

```text
CLAIM / QUESTION:
STATISTICAL UNIT:
N DEFINITION:
X / Y QUANTITIES AND UNITS:
SIGN / FAVORABLE DIRECTION:
GROUPING / FACETING:
UNCERTAINTY / SUMMARY:
FILTERS / EXCLUSIONS:
SOURCE / RELEASE:
CLAIM STATUS:
```

## Statistical Units and Summaries

- Every discrete claim-bearing group MUST display N computed after all filters and exclusions; the caption and per-figure manifest MUST state the statistical unit and define what N counts.
- When raw units are interpretable, show them together with median/IQR or a compact box summary; SEM-only bars never substitute for raw units.
- A dense plot MAY rasterize marks or sample them for display only when the full plotted-data sidecar is preserved and the caption/manifest discloses the visual sampling; sampling never changes the reported N.

## Sign and Endpoint Semantics

- Every signed axis, color scale, score, and effect MUST define its sign and favorable direction in the pre-plot specification, labels, and manifest; the endpoint MUST be named rather than assuming that larger is better.
- For PRISM `LFC` — log2 viability on the 25Q2 viability tools, `AUC − 1` on the v0 biomarker matrix — more-negative values mean greater sensitivity in both; never relabel that direction as greater resistance.
- For a signed signature, state explicitly whether each direction means activation, reversal, or the desired response; never use a bare "higher is better" label.
- Signature identity refers to the SOFT-3034 validated-signature roster; this guide does not add a roster or validator.
- Signature annotations preserve the behavior owned by SOFT-3037; this guide does not add a per-signature label, annotation, or duplicate-annotation rule.

## Literal-Value-Free Aesthetic Contract

- Categorical encodings MUST be color-vision-safe and consume `OKABE_ITO` from `## Color Palettes` by name.
- Sequential and diverging encodings MUST use the perceptually uniform named maps from `## Color Palettes`; signed quantities MUST use a zero-centered diverging scale.
- Missing values MUST use an encoding distinct from every measured value and explain it in the legend.
- Fonts MUST use the first available fallback and satisfy the minimum rendered sizes in `## Figure Sizes`; no commercial or system font is required.
- Whitespace MUST adapt to panel count, label density, and rendered dimensions.
- Annotations MUST be restrained and balanced across comparison groups.
- Labels MUST be overlap-aware; prioritize or omit labels rather than allowing collisions.
- Multi-panel figures MUST share legends where scales match, align axes and panel edges, and use consistent panel letters.
- PDF text MUST remain editable; rasterize dense marks only, never labels or other text.

## Setup — Apply Once Per Script

```python
import matplotlib.pyplot as plt
import scigent.plotting as plotting

with plotting.publication_style():
    fig, ax = plt.subplots(figsize=plotting.NATURE_1COL)
```

Create every artist inside `plotting.publication_style()`. It selects an available sans-serif font,
applies the journal-safe authored profile, embeds PDF fonts as Type 42, and restores ambient
Matplotlib settings on exit. Do not copy or extend a local rcParams dictionary.

## Figure Sizes

Use `plotting.FIGURE_SIZE_PRESETS` or its five named constants to match journal column widths (set
at creation, not after):

```python
fig, ax = plt.subplots(figsize=plotting.NATURE_1COL)
```

Minimum font size after rendering at print width: **5 pt** (Nature), **6 pt** (Cell/Science).
Always create figures at the final print width so fonts render at the correct size.

## Color Palettes

`## Color Palettes` is the single SOFT-906-owned literal block. All hex/RGB palette literals belong in this section; every other section refers to `OKABE_ITO`, `COLOR_UP`, `COLOR_DOWN`, `COLOR_NS`, or the named maps from this block and states properties only.

### Categorical — Okabe-Ito (Nature Methods recommended, colorblind-safe)

```python
OKABE_ITO = [
    "#E69F00",  # orange
    "#56B4E9",  # sky blue
    "#009E73",  # bluish green
    "#F0E442",  # yellow (use sparingly on white)
    "#0072B2",  # blue
    "#D55E00",  # vermillion
    "#CC79A7",  # reddish purple
    "#000000",  # black
]
```

### Two-group comparison (up/down, treated/control)

```python
COLOR_UP   = "#E64B35"   # warm red (NPG)
COLOR_DOWN = "#4DBBD5"   # cool blue (NPG)
COLOR_NS   = "#BBBBBB"   # non-significant grey
```

### Sequential (expression, counts, density)

Use `viridis`, `magma`, or `inferno` — perceptually uniform and colorblind-safe.
**Never use `jet`, `rainbow`, or `hot`** — they create phantom boundaries.

### Diverging (fold change, z-scores)

Use `RdBu_r` (red-white-blue) centered at 0. **Never use red-green.**
Clip extremes: `vmin=-2, vmax=2` for z-scores to prevent outlier washout.

## Plot-Specific Guidelines

### Volcano Plots

The planning menu key for this section is `de-volcano`.

```python
# Three categories: up (red), down (blue), NS (grey)
ax.scatter(ns_fc, ns_pval, c=COLOR_NS, s=8, alpha=0.3, edgecolors="none")
ax.scatter(up_fc, up_pval, c=COLOR_UP, s=12, alpha=0.8, edgecolors="none")
ax.scatter(down_fc, down_pval, c=COLOR_DOWN, s=12, alpha=0.8, edgecolors="none")

# Set fdr_threshold explicitly from the DE/ORA owner before plotting.
# Source of truth: `methodological_constraints.md`, “FDR defaults”.
ax.axhline(-np.log10(fdr_threshold), ls="--", lw=0.5, c="grey")
ax.axvline(1, ls="--", lw=0.5, c="grey")
ax.axvline(-1, ls="--", lw=0.5, c="grey")
```

- x-axis: returned log2FC; label it apeglm-shrunk only when provenance records explicit opt-in shrinkage. y-axis: -log10(padj).
- Label top 5-15 genes per direction using `adjustText` to avoid overlap.
- Italicize gene names: `fontstyle="italic"`.

### Heatmaps

The planning menu key for this section is `condition-heatmap`.

```python
import seaborn as sns
g = sns.clustermap(
    z_scored_df,
    cmap="RdBu_r", vmin=-2, vmax=2, center=0,
    row_cluster=True, col_cluster=False,   # preserve dose/condition order
    method="ward", metric="euclidean",  # For correlation-based data (sensitivity, activity scores), use metric="correlation" instead of "euclidean"
    figsize=(8, 10),
    cbar_kws={"label": "z-score"},
    row_colors=gene_module_colors,
    col_colors=condition_colors,
)
```

- For gene expression heatmaps, always z-score rows. Do NOT z-score correlation coefficients, activity scores, or viability data.
- Use DESeq2 `vst()` or `rlog()` before z-scoring.
- Cluster rows (genes), but impose biological order on columns (dose, time).
- Annotate: top bar for condition/treatment, side bar for gene module.

### GSEA / Enrichment Dot Plots

The planning menu key for this section is `enrichment-dot`.

```python
# Dot plot: y = pathway, x = NES, size = gene ratio, color = FDR
ax.scatter(nes, pathways, s=gene_ratio * 200, c=fdr, cmap="viridis_r")
```

- Show top 10 up + top 10 down pathways sorted by NES.
- Dot size = gene set overlap. Dot color = FDR (viridis_r: yellow = significant).
- Truncate pathway names to ~50 chars.
- Always report gene set database and version (e.g., MSigDB Hallmark v2024.1).

### Dose-Response Curves

The planning menu key for this section is `dose-response-curve`.

```python
ax.set_xscale("log")
ax.scatter(conc_replicates, viability_replicates, c=COLOR_NS, s=8, alpha=0.3,
           edgecolors="none", rasterized=True)
ax.vlines(unique_conc, q1, q3, color=COLOR_UP, lw=1)
ax.scatter(unique_conc, median, c=COLOR_UP, s=12, zorder=3)
ax.plot(conc_fine, fitted, "-", lw=1.5)
ax.fill_between(conc_fine, ci_lo, ci_hi, alpha=0.15)
ax.axhline(50, ls=":", lw=0.5, c="grey")        # IC50 reference
ax.set_xlabel("Concentration (µM)")
ax.set_ylabel("% Viability")
```

- x-axis: log10(concentration). Label with human units (nM, µM, mM).
- Show individual replicates as translucent points with median/IQR or a compact box summary; SEM-only bars never substitute for those raw units.
- Fit 4-parameter Hill equation. Annotate IC50 ± 95% CI.

### Replicate Dispersion and S/N Display

This section owns figure display only; `perturbation_biology_best_practices.md` § `Reporting, two views, and S/N` owns the S/N definition and interpretation. The planning menu key for this section is `replicate-dispersion`.

- For a replicate-bearing design, show replicate units and within-unit dispersion using the median/IQR idiom; S/N MAY be annotated only under the cited definition, and an annotated value `≲1` MUST carry that warning in the caption.
- For Tahoe-100M and Caspian, the caption and manifest MUST state that within-condition dispersion is unavailable, and the figure MUST NOT render a numeric S/N; both are one-well-per-condition designs, and Caspian Plate 6/14 is not an exemption.

### UMAP / Embeddings

The planning menu key for this section is `embedding-umap`.

```python
sc.pl.umap(adata, color="cell_type", palette=color_dict,
           size=2, alpha=0.6, frameon=False, title="")
```

- **Remove tick labels** — UMAP coordinates are arbitrary.
- **Avoid overplotting**: >50k cells → downsample to 20k for display, or use `rasterized=True`.
- Plot expressing cells on top of non-expressing (scanpy default: `sort_order=True`).
- Use a fixed color dictionary so the same cell type always gets the same color.
- **Never** claim cluster proximity = transcriptomic similarity (UMAP distorts distances).

### Validation and Positive-Control Violin

This ONE recipe serves `validation-violin`, `drug-class-violin`, and `cell-context-violin`; select the plan-supplied unit mode before any aggregation or rendering.

- For all three modes, render a violin with every post-filter statistical unit as a raw point, overlay an unfilled box showing median and IQR, label every group with its post-filter N, and report the predeclared Wilcoxon comparison with effect direction and effect size.
- For `validation-violin`, use one DepMap cell line as the statistical unit, define comparison groups before inspection, and verify the displayed direction against the claimed biology.
- For `drug-class-violin`, take the median per drug before plotting, so every point and N count one drug; plotting cells as points is pseudoreplication.
- For `cell-context-violin`, take the median per cell line before plotting, so every point and N count one cell line; plotting lower-grain observations as points is pseudoreplication.
- For the sparse-N `strata-box` form, render a box with unit-level jitter instead of a violin and show the declared cutoff and group N on the figure; the plan-supplied statistical unit is unchanged.

### Replication Scatter

Render BOTH views for `replication-scatter`; neither view may substitute for the other.

- The unaggregated view uses one point per matched drug:dose:line observation, names `drug:dose:line` as the statistical unit, and plots the same quantity and units on both axes.
- The drug-median view first collapses matched observations to one median per drug in each dataset, then names drug as the statistical unit and plots the same quantity and units on both axes.
- Both views MUST include an identity line, Spearman concordance, N, and exclusions; if a fitted trend is drawn, show its uncertainty band.
- The caption and manifest MUST name each view's aggregation and explain any agreement change between the unaggregated and drug-median views; marginal distributions MAY supplement but MUST NOT replace either scatter.
- Reporting only the favorable view is forbidden; if either view cannot be rendered, mark the replication incomplete rather than presenting the other view as the replication result.

### Count QC Before Sensitivity Clustering

This required figure or panel MUST be rendered before any sensitivity clustering figure. The planning menu key for this section is `count-qc`.

- Plot Q1 on the x-axis against Q3 on the y-axis of log10 raw counts, with one point per candidate drug sensitivity profile (one drug row); compute both quartiles over the raw-count observations contributing to that profile.
- Exclude non-positive raw-count observations before the log10 transform and disclose the excluded N in the caption and the manifest's `filters_exclusions_transforms`; do not add an undisclosed pseudocount.
- Use this scatter as count-QC evidence without inventing a numeric outlier or clustering-blocking threshold.
- The downstream sensitivity-clustering figure's manifest MUST name this count-QC figure's `figure_id` in `warnings`.

### Drug Sensitivity Heatmaps

Drug (rows) x cell line (columns), values are AUC or viability. The planning menu key for this section is `prism-heatmap`.

- Use **Pearson correlation distance** (`metric="correlation"`) to capture profile shape, but correlation distance is magnitude-blind; magnitude remains part of the scientific interpretation and requires the companion below.
- Every correlation-distance sensitivity heatmap/clustermap MUST show an on-figure annotation column (or equivalent on-figure sidecar encoding) with each row's mean effect, computed from the same unfiltered profile vector used for Pearson clustering; a separate table MAY be added but MUST NOT substitute for this on-figure companion.
- Ward linkage works well (compact clusters); average linkage is also reasonable.
- Annotate rows with MOA color bar, columns with cancer lineage.
- Do NOT z-score (values are already normalized viability scores).
- Colormap: `magma_r` for AUC [0,1].

### Feature-Sensitivity Correlation Heatmaps

Feature (rows) x drug (columns), values are Spearman rho. The planning menu key for this section is `feature-heatmap`.

- Use `RdBu_r` centered at 0, clip to ±0.6.
- Do NOT z-score (values are already correlation coefficients).
- Annotate rows by feature type (expression, mutation, CNV), columns by MOA.
- If a feature row is sign-flipped for display, append the literal `**` to that row's on-figure label; the caption MUST say that `**` marks a sign-flipped feature and translate each color direction back to the original feature and sensitivity-endpoint semantics. This is a feature-row transformation marker, not a signature-identity annotation.
- This figure consumes an upstream feature family computed from a sensitivity vector and feature matrix with inputs already in hand. Mask cells using the FDR threshold pre-specified for that family in `feature_scoring_and_sensitivity.md`, “Per-feature correlation framework”; this figure recipe does not choose a second cutoff.

### Signature Activity Heatmaps

The planning menu key for this section is `signature-activity-heatmap`.

Pathway (rows) x treatment (columns). For a `tahoe_analyst` Tahoe-100M pathway figure, values come
only from `query_vision_scores(..., dataset="tahoe100m", relation="differential")`; record the
selected tool, dataset, relation, and release in `source_release` as the sole scoring source.
Absolute activity, GMT/gseapy, and gene-level follow-up must never appear as a second scoring
source. Cite gene-level evidence separately at gene grain.
- Values from `query_vision_scores(..., dataset="tahoe100m", relation="differential")` are already
  treatment-minus-plate-matched-DMSO and must NOT be z-scored again.
- Use `RdBu_r` centered at 0
- Preserve treatment ordering on columns (dose escalation)

### Differential VISION Dose-Pair Scatter
The planning menu key for this section is `vision-dose-pair-scatter`. Its selected relation is
`query_vision_scores(..., dataset="tahoe100m", relation="differential")`, or the same call with
`dataset="caspian"` when that is the active dataset.

- Use the same selected diff-Vision artifact that supports the claim and signature heatmap: `query_vision_scores(..., dataset="tahoe100m", relation="differential")`, or the same call with `dataset="caspian"`, returns producer-stored treatment-minus-plate-DMSO scores as the sole numeric source. If one primary dose is missing, make one bounded counterpart retrieval with the same dataset, drug, cell-line, and public-program filters; never locally subtract, z-score, impute scores, or treat dose/program rows as replicates.
- Use x = 0.5 and y = 5.0 in the authoritative panel's declared dose unit by default; use a different lower/higher pair only when the plan or authoritative data card declares the panel-equivalent primary pair, and put the actual lower dose on x and higher dose on y without mixing units.
- Pair on every non-dose identity column, at minimum dataset, drug, cell line, and public program. Report the number of complete pairs and disclose incomplete-pair and ambiguous-duplicate exclusions; never silently aggregate duplicates.
- Draw an identity line, equal x/y limits and aspect, and zero reference lines so sign reversals and off-identity departures are visible. A fitted trend or correlation may be supplementary but never replaces the identity line or becomes replication evidence.
- Make drug, cell line, and public program identifiable through restrained labels, facets, or an equally explicit encoding, and label salient off-identity and sign-reversing points without creating an unreadable text field.
- Use the existing colorblind palette, typography, figure dimensions, caption, plotted-data export, manifest, PDF/PNG, and static-poster bundle rules. For `query_vision_scores(..., dataset="tahoe100m", relation="differential")`, or the same call with `dataset="caspian"`, axis titles include the actual dose values and units plus ‘differential VISION score’.
- State in the caption that dose conditions may be on different plates and bound interpretation to qualitative cross-dose concordance/divergence; do not claim biological replication, infer a dose-response curve, or imply that the figure removes plate confounding.

### Transcriptome Reversal Plots

The planning menu key for this section is `reversal-plot`.

- **Scatter**: Disease log2FC (x) vs drug log2FC (y). Points in Q2/Q4 = reversal. Show diagonal reference line. Annotate key genes.
- **Ranked bar plot**: Drugs ranked by reversal/connectivity score, colored by MOA.
- Always report: scoring method, signature size, background.

### Phenotype Association Plots

The planning menu key for this section is `phenotype-association`.

Scatter: phenotype A (e.g., G1 arrest) vs phenotype B (e.g., sensitivity).
- Show regression line with Pearson/Spearman r and p-value
- Label outlier cell lines by name
- Use `sns.regplot` for quick versions with confidence bands

## Deterministic Static Posters

If an interactive view is possible, generate a deterministic static poster from the same pre-plot specification and full plotted-data sidecar; fix ordering, labels, renderer settings, and any camera pose.

- Dose-response poster — show raw units, median/IQR or a compact box summary, the fitted curve and interval, human-readable dose units, and N.
- Volcano poster — show log2FC against adjusted significance, thresholds, effect direction, and overlap-aware labels.
- Feature-sensitivity heatmap poster — show Spearman rho on a zero-centered diverging map, encode missing/FDR-masked cells explicitly, and preserve the full plotted-data sidecar.
- Replication scatter poster — show the same quantity and units on both axes, an identity line, concordance, N, and exclusions.
- 3D structure walkthrough poster — fix camera poses and view order, record structure and selection identifiers, and render a deterministic 2D frame/grid and callouts.

## Multi-Panel Composition

```python
import scigent.plotting as plotting

fig, axd = plt.subplot_mosaic(
    [["volcano", "volcano", "heatmap"],
     ["dotplot", "dotplot", "dose"]],
    figsize=plotting.NATURE_2COL,
    gridspec_kw={"wspace": 0.3, "hspace": 0.35},
)
# Panel labels: bold, 8pt, top-left
for label, ax in axd.items():
    ax.set_title(label.upper()[0], loc="left", fontweight="bold", fontsize=8)

# Run after the final subplots_adjust/tight/constrained layout has resolved.
plotting.verify_title_extents(fig)
```

Treat the numeric `wspace` and `hspace` values above as starting points, not fixed layouts; adapt whitespace, shared legends, alignment, and panel-letter placement after rendering at the target dimensions.

### Canvas, titles, and provenance

- Size the canvas from the panel grid and the 6.5-inch report width or journal target, with enough short-edge for that grid; never size from title or provenance length.
- Reopen every saved raster before promotion and require `max(width_px, height_px) / min(width_px, height_px) <= 3.0`; square and portrait figures are legal, including an 89 x 240 mm heatmap.
- Keep provenance off the canvas: never paint a provenance stamp into a Matplotlib `Text` artist and never use an unwrapped provenance `suptitle`; provenance fields belong in the per-figure manifest and report caption/source line.
- After the final layout, call `verify_title_extents(figure)`, which measures Agg `Text.get_window_extent(renderer)` boxes; positive-area title intersections must be fixed before saving.
- Every figure the specialist returns carries a nonblank one-sentence caption in its result; never leave the caption to be inferred from a neighboring `_manifest.json`.
- `bbox_inches="tight"` remains allowed, but only the reopened saved pixels decide whether the candidate satisfies the 3.0 maximum.

## Per-Figure Artifact Bundle

A final figure is one atomic directory under `ARTIFACT_DIR`, named by one stable figure ID shared by all files and the manifest.

- Plotted data — one tidy `.tsv` or `.parquet` sidecar containing the same full data used by the render, before display-only sampling.
- Manifest — one `.json` file containing the fields below.
- Vector render — one PDF with editable text.
- Raster render — one white-background PNG at 300 dpi.
- Static poster — required when an interactive view is possible and generated from the same data/specification.

An optional run-level `figure_manifest.tsv` is an index only and MUST NOT replace any per-figure file.

### Manifest fields

| Field | Required content |
|---|---|
| `figure_id` | Stable ID shared by the directory and filenames. |
| `generating_script` | String containing the sandbox/repo path or stable script ID that generated the figure; it is provenance, not a bundle role or copied output. |
| `claim_question` | Claim or question the figure addresses. |
| `source_release` | Data source and release/version. For a `tahoe_analyst` Tahoe-100M pathway figure, record `query_vision_scores(..., dataset="tahoe100m", relation="differential")` plus release/path identity as the sole scoring source; absolute Vision, GMT/gseapy, the verification proxy, and gene-level follow-up never appear as a second scoring source. |
| `statistical_unit` | Unit of independent evidence. |
| `n_definition_by_group` | Per-group post-exclusion N and what it counts. |
| `x_y_quantities_units` | X/Y quantities and physical or transformed units. |
| `sign_favorable_direction` | Meaning of each sign and the favorable endpoint direction. |
| `grouping_faceting` | Group, facet, and comparison definitions. |
| `filters_exclusions_transforms` | Applied filters, exclusions, and transforms. |
| `uncertainty_summary_model_smoother` | Summary, uncertainty, model, fit, and smoother semantics. |
| `claim_status` | Exploratory, descriptive, or confirmatory status used for the claim. |
| `interpretation` | Figure-specific interpretation of what the displayed encodings show, or `not applicable` with a reason. |
| `warnings` | Figure-specific limitations, cautions, and required cross-figure references; if none, `not applicable` with a reason. |
| `renderer_version` | Renderer/library name and version plus deterministic settings. |
| `outputs` | Verified role, relative path, byte size, and render dimensions for every output. |
| `visual_sampling` | Display sampling/rasterization disclosure or `not applicable`. |
| `poster` | Required whenever an interactive view of the same data is also produced: the poster's path and its deterministic settings — the poster is the figure a claim cites. Otherwise `not applicable`. |

### Verification and promotion

- Render every candidate file under `ARTIFACT_DIR/_incomplete/<figure_id>/` with temporary names, then close all writers before verification.
- Reopen both the PDF and PNG, check that each is readable, and verify required labels, expected page/pixel dimensions, white PNG background, and 300 dpi metadata.
- Record every verified output role, relative path, byte size, and render dimensions in the manifest; verify the poster too when required.
- Promote the complete directory with one atomic directory rename only after every required file and check succeeds.
- If rendering, panel assembly, validation, or promotion fails, leave the candidate in `_incomplete/`; no missing or half-written file is a final figure.

## Saving Figures

```python
# Candidate writes only; verify and atomically promote the complete directory per the section above.
from pathlib import Path
from scigent.figure_quality import inspect_png_path
import scigent.plotting as plotting

candidate_stem = Path(ARTIFACT_DIR) / "_incomplete" / figure_id / figure_id
png_path, pdf_path = plotting.save_figure_pair(fig, candidate_stem)
inspect_png_path(png_path)
# Reopen and verify pdf_path, then promote the complete bundle per the contract above.
plt.close(fig)
```

- Save candidates beneath `ARTIFACT_DIR` (set by SCIGENT per experiment; never hardcode `/tmp/...`).
- PDF for journal submission / editing in Illustrator.
- PNG at 300 DPI for quick inspection.
- Always `plt.close(fig)` to free memory.

This example is subordinate to `### Verification and promotion`: temporary candidates are not final figures until every bundle file passes verification and the directory is promoted atomically.

## Mechanical Port Rejections

When adapting source R workflows, preserve the scientific contract but reject mechanical ports of these practices:

- Never port red/green palettes; use the color-vision-safe categorical constants or perceptually uniform diverging maps named in `## Color Palettes`.
- Never port fixed centimetre layouts; derive dimensions from target rendered size, panel count, and label density.
- Never port base-R or gplots APIs; express the scientific contract with the supported Python renderer.
- Never port fixed core counts; concurrency remains an execution-policy decision.
- Never port p-value-only text; pair inferential results with effect direction, effect size, uncertainty, and N.
- Never port jet or rainbow palettes; use the perceptually uniform named maps in `## Color Palettes`.
- Never port bars of means without raw units; show raw units with a robust summary when interpretable.

## Common Mistakes to Avoid

Refer to `scigent.plotting` for the mechanical style, size, title-verification, and save rules instead
of copying local setup or save arguments. The retained `## Plot-Specific Guidelines` sections own
scientific encodings, scales, annotations, and recipe-specific rejection rules.

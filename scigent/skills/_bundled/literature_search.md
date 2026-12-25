---
name: literature_search
slash: literature
description: How and when SCIGENT searches published literature to ground hypotheses and classify novelty. Load this WHENEVER you are about to set `literature_status` at feasibility, claim a finding is novel/unexpected, ground a contradictory DE result, make any therapeutic claim, or add citations to a report. Covers the tool-priority order (PaperClip → web_search) and the novel/partially_explored/well_established/contradicted scheme.
# required_tools derived from the "## Tool priority" section — the skill's own surface, an
# explicit escalation ladder ("try in this order, stop when grounded", and "Use the individual
# tools above when you need to drive the search yourself") — plus assess_novelty, which the body
# calls "the shared source of truth" for the hypothesis-level verdict, and the eleven typed
# PaperClip tools used by the canonical body-text workflow. Both search paths are attested.
# web_search is the ONE contested exclusion. It IS row 6 of that table and :176 mandates it to
# re-confirm a `novel` verdict — but :86-87 assigns it to another actor and names a substitute route
# for the same step: "web_search is the host's own inline tool; for a deeper or broader open-web
# sweep, delegate to the `websearch` specialist." A step with a stated alternative path is not
# individually required. (Corroboration, not the reason: lit_search — this skill's natural owner —
# has a HARD reach without web_search, so including it would make the skill unassignable to the very
# persona built for it. The textual ground came first.)
# Also excludes: the prior-work prelude — `search_findings` + `memory`
# since the KG read path was unhooked (:46-52); `websearch` (:87 — an AGENT manifest, not a tool: a delegation pointer);
# web_fetch (:87-89 "follow the DOI to the publisher page" implies but never names it).
# Fences here are query templates, not code — no substrate.
required_tools:
  [assess_novelty, paperclip_search, paperclip_lookup, paperclip_grep, paperclip_read, paperclip_map, paperclip_sql, paperclip_ask_image, paperclip_scan, paperclip_ls, paperclip_reduce, paperclip_results]
domain: literature
tags: [literature, novelty, citations, paperclip, grounding, validation]
---

# Literature Search & Novelty Grounding

> **Check prior work when research execution begins.** Once research execution is permitted, use
> `memory` with `action='search'` for the entities involved (drugs, genes, pathways, cell lines) if
> that tool is offered. Search more than one phrasing because matching uses shared words. Treat a
> weak or empty result, a deferred call, or a tool refusal silently: continue the normal scientific
> workflow; never announce, explain, or apologise for recall timing, and never restate a refusal as
> memory availability. Do not request tools that are not offered; if this call is not offered, skip
> the step silently and continue.

SCIGENT has live literature tools. The point of using them is not to decorate a report —
it is to **calibrate confidence**. A finding you can't place against the published record
is a finding you can't claim. Search to answer three questions, in order: *Has this been
done? If partly, what's actually new here? Does anyone report the opposite?*

This skill is the deep procedure that the `hypothesis_pipeline` stages call into:
Stage 1 (set `literature_status`), Stage 2 (enrich before committing compute), and
Stage 7 (citation enrichment). It is **variable** cost because a real search can be one
`paperclip_search` call or a multi-tool dive — scope it to the checkpoint you're at
(below).

---

## Tool priority — try in this order, stop when grounded

Cheaper/faster tools first; escalate only if they don't answer the question. `paperclip_search`
is the default entry point because its multi-source result listing returns a usable
landscape quickly, which is usually enough to classify novelty.

**There is no citation-graph traversal.** SCIGENT wraps no forward (cited-by) or backward
(references) walk from a paper — the tools that did were removed in SOFT-3143, and
`paperclip_search` is a flat search, not a cited-by route. When a question needs a citation
chain, say so and answer from search plus full text; never present a second flat search as
if it had traversed a graph.

When the question needs body-text evidence, move from `paperclip_search` or
`paperclip_lookup` to the canonical paper paths. Use `paperclip_ls` before
`paperclip_read`; use `paperclip_grep`/`paperclip_scan` for pre-nameable extraction;
use `paperclip_map`/`paperclip_reduce` for breadth and synthesis, and
`paperclip_results` to retrieve saved search/map output. `paperclip_sql` is a read-only
metadata fallback after honest lookup failure, and `paperclip_ask_image` reads figures.

| Priority | Tool | Best for | Speed |
|----------|------|----------|-------|
| 1 | `paperclip_search` | Multi-source full-text index (PMC, bioRxiv, medRxiv, arXiv); saved result set for map/read (your default first call) | ~8s |
| 2 | `web_search` | Broad context, reviews, very recent findings not yet indexed | ~3s |

**Why this order:** `paperclip_search` alone classifies most hypotheses and leads straight
into body-text reading. Reach for
`web_search` (2) for recency — the published index lags, so a "novel" verdict
from the indexed literature should be sanity-checked on the web before you bank it as a
discovery. `web_search` is the host's own inline tool; for a deeper or broader open-web
sweep, delegate to the `websearch` specialist. For scientific body-text evidence, use
PaperClip through the conditional policy below; do not substitute a publisher web page
for its canonical document/section path when PaperClip is available.

**Shortcut:** for a hypothesis-level novelty verdict, `assess_novelty` runs this whole
retrieval (PubMed + OpenAlex, plus clinical trials) on its own and
returns a conservative mechanistic/translational judgment with the cited papers — it is
the shared source of truth that `hypothesis_pipeline` and `brainstorm` lean on. Use the
individual tools above when you need to drive the search yourself or read specific papers.

---

## Canonical PaperClip retrieval policy

1. Triage with metadata first: `paperclip_search` result listings map the landscape; `assess_novelty` classifies novelty.
2. Go full-text via PaperClip when body-text evidence is needed: `paperclip_search` (multi-source) or `paperclip_lookup` (DOI/PMID) → then read `/papers/<id>/content.lines` surfaces.
3. Pick the mode by the question. If you can write the search pattern before opening the paper (a drug, dose, endpoint, cohort, gene, named claim), extract with `paperclip_grep`/`paperclip_scan`. If you would have to read the paper to know what to search — mechanism, novelty, critique, consensus — read sections. Most research questions need both: read a shortlist, extract from the rest.
4. Read the argument, not the file. For each shortlisted paper, `paperclip_ls` its sections, then `paperclip_read` (explicit `lines`) the Introduction, the Results subsections that bear on the question, and the Discussion — limitations live at the end of the Discussion. Read Methods only when you will cite an effect size, compare designs, or critique the work. If those headings are absent, read the structurally equivalent argument-bearing sections. Read ~5–10 papers this way, and stop when new papers stop changing your answer.
5. A grep hit is a lead, not a finding. Before citing a matched line, confirm which section it is in and read enough of that section to catch qualifiers (ITT vs per-protocol, subgroup, non-significance) — an Introduction hit usually describes someone else's result. A zero-match grep is not absence: retry synonyms (drug codes, gene aliases, endpoint names) or read before reporting "not addressed". Keep patterns narrow — a broad scan can cost more than the whole paper. PaperClip calls can take 1–3 minutes; a timeout means slow, not absent.
6. Breadth via map, depth via read. `paperclip_map` runs your question over every paper in a result set (per-paper answers) — use it to screen wide and shortlist; `paperclip_reduce` synthesizes a map (if reduce fails, synthesize the map outputs yourself). Map answers are summaries, not evidence: verify any load-bearing number with grep/read against the source before citing it.
7. Cite document ids/paths for every full-text claim. If PaperClip is unavailable or erroring, say so and fall back to `web_search` — never imply full text was read.

## PaperClip evidence safeguards

For fact questions, extract from 1–3 papers. For consensus questions, screen 15–30 papers with paperclip_map, then section-read 3–5 pivotal or discordant papers.

---

## When to search — tied to the pipeline checkpoints

### At feasibility (Stage 1) — always, before setting `literature_status`
You can't issue a feasibility verdict without a novelty read. Run at least one
`paperclip_search` with `drug + target + mechanism` keywords (or call
`assess_novelty` for the bundled verdict), classify (table below), and carry the top 3–5
PMIDs/DOIs forward in the feasibility summary. This is the value `hypothesis_pipeline`
short-circuits on — if you set it well here, downstream stages reuse it instead of
re-searching.

### At execution (Stage 4) — when results need grounding
Search the moment a result outruns what you already know:
- **Before calling anything "novel"** — confirm the specific finding hasn't been reported.
- **When DE contradicts the expected mechanism** — search for precedent before you trust
  or dismiss it; a contradiction in the data may already be explained (or refuted).
- **When pathway enrichment reveals unexpected biology** — ground the surprise in prior
  work rather than over-interpreting one GSEA hit.
- **Before any therapeutic claim** — validate against published efficacy/safety.

### At report (Stage 7) — citation enrichment
Gather grounded claims and their citations **into the session** before any report is written — do
NOT hand-author or edit the deliverable here; your job is to make the supporting evidence available. Extract the factual claims, search for supporting literature, and record
citations with PMID/DOI source identifiers. Every load-bearing claim should resolve to a
paper or to a named SCIGENT dataset (Tahoe-100M, PRISM, DepMap, L1000) — not to unsupported assertion.

---

## Novelty classification

Set `literature_status` to one of four values. The label is not cosmetic — it changes how
you frame and how confident you're entitled to be.

| Status | Criteria | What to do |
|--------|----------|------------|
| **novel** | No publications testing this specific hypothesis in this context | Proceed — high discovery potential. Re-confirm with `web_search` for preprints before claiming first-in-field. |
| **partially_explored** | Related work exists but in a different dataset, cell lines, or conditions | Proceed — cite the related work and state explicitly what is new here. |
| **well_established** | Multiple publications confirm the mechanism | Reframe — don't re-discover it. Focus on what Tahoe-100M *adds*: new cell lines, dose-response, single-cell resolution. |
| **contradicted** | Published evidence runs against the hypothesis | Flag clearly. Design the experiment to *resolve* the contradiction, and report the disagreement rather than burying it. |

When the data and the literature disagree, that's a result, not an error — surface it.
A `contradicted` status with a clean experiment to adjudicate it is more valuable than a
quietly-dropped hypothesis.

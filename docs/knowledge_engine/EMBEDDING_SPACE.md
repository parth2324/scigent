# Knowledge engine and constructed embedding space: design record

Status: 2026-12-24. This is a design and history document. It is not runtime code, and it does not describe anything the scigent package currently loads.

Purpose of this file: when this repository left `TARA_v2/`, the embedding-space lab (`TARA_v2/ke_lab/`) and the knowledge-engine design notes stayed behind. This file records what was tried, the numbers, what was kept or dropped and why, and the plans for the engine, so the repository carries that record by itself.

Rules used while writing it:
- Every number cites the file it came from. Paths in the form `ke_lab/...` are relative to `TARA_v2/` and were **not** copied into this repository. The lab scripts, data and outputs stay in TARA_v2.
- "Memory note" means the assistant's project memory files `knowledge-engine-thread.md` and `ke-global-error-objective.md`, which recorded the user's decisions as they were made. Where the memory note and a report disagree, the report wins.
- No code is copied here; scripts are referred to by name.
- Updated 2026-12-24 after the four-scenario mini finished.

---

## 1. What the knowledge engine is for

The goal is a Cognee-like knowledge engine owned by scigent. The knowledge graph had been dropped when TARA was ported to scigent, and the user wanted a fresh implementation rather than a wrapper (memory note).

**Operations and inputs**
- Operations, in build order: add, then update, then delete.
- Inputs are structured items plus learnings distilled from agent sessions in the background.
- There is **no** LLM extraction from raw text.

**Use cases**
1. **Projection** of a user query onto stored items. Each returned item carries two scores, relevance and belief.
2. **Guidance injection** into LLM code and thinking sessions:
   - Each session has a smart buffer, and hooks **check that buffer first**.
   - On a miss, a configurable miss policy chooses a bounded synchronous projection, an asynchronous fill, or both.
   - Workers keep the buffer warm by prefetching.
   - The load, keep, suppress, staleness and injection policies are pluggable, with metrics (hit rate, latency, unused injections) so they can be compared.

**Where the embedding space fits.** The constructed embedding space is the engine's final semantic layer, milestone M6 (section 8).
- Once a base word-to-vector space exists, it is all the engine needs at runtime for precision.
- WordNet, web evidence and LLM judgments are used only while the space is being built.
- The M1 dictionary and alias tables are an interim matcher. Base-space lookups are meant to replace them (memory note, user decision 3b).

### 1.1 The objective: minimise global error, weighted by priority

This is the governing rule for all embedding-space work (memory note `ke-global-error-objective.md`; the user stressed it explicitly).

- **Minimise the total global error, weighted by priority.** High accuracy on particular directions or relations is not the goal. MRR, hits@k and per-relation tables are diagnostics only.
- **Why:** the space is one coupled system, so per-direction wins trade away global consistency. The earlier relation-test and constraint-first experiments were gated on MRR, which was the wrong criterion.
- **Original form:**

  E = w_sim·E_similarity + Σ_c w_c·‖residual_c‖² + w_not·Σ‖p_b − R(p_a)‖² + nesting/ε/density penalties

  where w_c = direction rank × applicability × source confidence.
- **Choose arms and hyper-parameters** on held-out total weighted error. The bar to pass is a lower error than controls fitted under the same objective.
- **Make the weights explicit,** and show the w_sim-versus-direction trade-off curve instead of picking a point silently.

**Objective v3.1** (2026-12-23, memory note; `ke_lab/embedding-v2/REPORT.md` is the judge under it):
- TOTAL = similarity error + priority-weighted verb error over the triplets that **exist**.
- Applicability is not scored. A nonsense pair such as car + milk has no triplet, so it costs nothing. Undefined is not violated.
- Applicability, collisions and antonym collapse are reported as diagnostics only.
- v3's local-spacing normalisation was dropped, because it let random layouts win.

**Priority rules (memory note):**
- 'not' is the highest-priority verb. More frequent verbs rank higher, verbs that are also nouns rank lower, and science or research words rank higher.
- After v1, the user added a rule: verb priority weights must **not** vary much across verbs. In v1, 'not' had weight 2× and carried about 87% of the relational weight, which was wrong.

---

## 2. Data

All of it lives under `ke_lab/` in TARA_v2.

| item | what it is | source |
|---|---|---|
| Vocabulary | 12,475 words, from the wordfreq top-20,000 core mapped through Open English WordNet, then cleaned (`vocab-v1/s1_clean`, `s1b_variants`). Proper names (1,616) and uncovered forms (2,352) were left out. | memory note; `embedding-v1/REPORT.md` §7 (12,475 × 41 array) |
| Noun/verb split | NOUN = an object with no verb use ("car"). Everything else counts as a VERB, including adjectives, adverbs and function words. Labels were confirmed three ways: WordNet, web (Datamuse), and LLM judgment. | memory note; `ke_lab/pos-split/` |
| Aliases (folds) | Inflections, spelling variants (colour = color) and act/process nominalisations (analysis → analyze) share the base word's vector. There are 2,628 aliases. None of them is itself a vocabulary word, and there are no chains. | `embedding-v1/REPORT.md` §4; memory note |
| Raw similarity graph | `embedding-v1/sim/graph.npz`: 12,475 words and 302,160 weighted undirected edges, using the "fused" score. | `embedding-v5/DESIGN.md` §1 |
| Antonym channel | Stored in the same file: 9,094 pairs, each with a weight and a kind (direct, or indirect = kind 2). The weights are stored **signed**, all below 0 (see the bug in §4.6). | `embedding-v5/DESIGN.md` §1; `run_v5.py` `load_data` |
| Verb triplets | (x, verb, result) rows for an ordered add x ⊕ v, recorded only when the add makes sense. A null result is a composite or new-group proposal. Nonsense combinations are kept as negatives. They are built from vocab-v1 judgments with no RNG (`embedding-v1/data/constraints.jsonl`). 46 hand-curated degree-form triplets (good + more → better, etc.) are included. | memory note; `embedding-v5/DESIGN.md` §1 |
| Verb classes | `embedding-v2/data/verb_classes.jsonl`: translate, not/antonym, synonym, degree, other, each with a priority. From v3 on, only the **translate** class gets a vector: about 140 verbs (140 in random_stratified, 142 in by_x). | `embedding-v4/METHODOLOGY.md` §2; `embedding-v4/out41/REPORT.md` |
| Translate rows used by v6 | 825 rows in total (every translate row, all splits pooled). | `embedding-v6/out_smoke/REPORT.md` |
| Duplets | `embedding-v2/data/duplets.jsonl`: 820 antonym pairs and 185 synonym pairs. | `embedding-v4/METHODOLOGY.md` §2 |
| Row weights | priority × confidence (high 1.0, medium 0.7, low 0.4). In v5 and v6 the verb priority is the `affine` priority, mapped to [0,1]. | `run_v5.py` `load_data` |

**Splits, used up to v5**
- **random_stratified:** verb rows split at random into train, dev and test.
- **by_x:** split by source word, so test words are never seen in training.
- **by_verb_tier:** split by verb, so test verbs are unseen. It was dropped in v4, because an unseen verb has no vector to test (memory note).
- **Edge hold-out:** a separate 15% of similarity edges is held out by hash (`DEV_EDGE_PCT = 15`) and used to score the noun space.

**v6 dropped verb-row splits.** The user's reasoning was that the data is practically the full modern English vocabulary, so splitting only throws away fit. v6 therefore trains on all 825 rows (section 6.4). A 70/30 split is back only as one measurement arm of the in-progress mini experiment (section 7).

---

## 3. Before v1: v0, relation test, constraint-first

Summarised from the memory note and `ke_lab/REPORT.md`.

**embedding_v0** (`ke_lab/REPORT.md`, `ke_lab/embedding_v0/`)
- Setup: the Ogden Basic English 850 seed roster (600 nouns as points, 150 qualities as regions, 100 operations as operators), a gravity refine engine, and an 85-bit, 31-dim grid.
- Findings:
  - Exact a − b offsets are mostly artefacts of the group tree, apart from the sex axis.
  - a + b lands in a's or b's own ball 93% of the time.
  - The operations collapse onto about 10 shared directions (come = get = take = keep = to).

**Relation test** (`ke_lab/relation-test/REPORT.md`, memory note)
- Data: 283 gold triples and 102 contrast pairs.
- v0 is effectively a **similarity** space. Its shipped operators are worse than no operator and equal to random ones.
- Translation works only on axes that are populated: sex MRR 0.80, vitality 1.00.

**Constraint-first** (`ke_lab/constraint-first/REPORT.md`)
- Arms A–G tested direction constraints applied before similarity, ε-ball relaxation, 'not' as a Householder reflection, and adaptive bisection of t.
- The verdict on 283 triples was negative on MRR, but it was judged on the wrong objective with too little data. That led to the larger vocab-v1 triplet set.

**User design ideas from this period** (memory note). Some were tested later; others were carried as open ideas:
- Every word is both a point and a direction.
- 'not' is an involution, a reflection rather than a translation.
- Operator families: translation, reflection and scaling.
- Ordered auto-scaled addition a ⊕ b = a + s(a)·unit(b), with norm-shell banding.
- The tolerance t ∈ [0,1] defines nested balls, refined by adaptive bisection.
- Gravity between groups with mass ∝ set size.
- The dimension rule D = ⌈α·log₂N⌉, with α swept.

---

## 4. The journey, v1 to v6

### 4.1 v1: a joint similarity + operator space, shipped with caveats

Source: `ke_lab/embedding-v1/REPORT.md`.

**What it was**
- Several constructions (bar = gravity baseline, joint, pipeline) were scored with one shared objective, `ev1-objective-2`.
- Operators:
  - translation x ⊕ v = x + M(e_v − μ);
  - scaling for more, most and less;
  - 'not' as a reflection R(x) = x − 2n(n·(x − μ) − τ).

**Shipped:** `embedding_v1/`, using the build_pipeline recipe at D 41.

| scheme | Δ test TOTAL vs best baseline | 95% CI | significant? |
|---|---|---|---|
| random_stratified | −0.0161 | [−0.0306, −0.0021] | yes |
| by_x | −0.0084 | [−0.0228, +0.0049] | **no** |
| by_verb_tier | −0.0933 | [−0.1649, −0.0387] | yes |
| pooled | −0.0393 | [−0.0634, −0.0199] | yes |

The ship rule (pooled significant, no scheme significantly worse) was chosen after the fact. Under a stricter "significant in every scheme" rule, by_x fails.

**What it showed**
- **Operators were about the identity on held-out rows.** For 'not', MRR was 0.133 with the operator against 0.134 with the identity (rs, pipeline).
- **'not' was memorised.**
  - It was an exact involution (error about 1e-16).
  - Held-out antonym pairs fell on opposite sides of the plane only 0.35–0.50 of the time; 0.5 is chance.
  - Since 'not' carried about 87% of the relational weight, E_rel stuck near the identity floor.
- **E_not fell through co-location instead.** Antonyms became each other's nearest neighbours (hot ↔ cold, buy ↔ sell).
- **The gains came from placement and the applicability read-out,** not from an operator algebra.
- **D was not identified by the continuous objective:** the dev curve was flat within about 0.01–0.03. Only the bit grid needs about 82 bits to be nearly lossless.

**Kept:** `embedding_v1/` stayed the shipped space through v2.

**Lesson:** at about 1k positional rows and about 800 antonym pairs, directions cannot be identified from this similarity geometry.

### 4.2 v2: duplets, soft forces, verb classes (no ship)

Source: `ke_lab/embedding-v2/REPORT.md`, judged under objective v3.1.

**User direction after v1 (memory note)**
1. Collect duplets and the set of verbs acting on each pair, and place words using a priority-weighted combination.
2. Treat constraints as **soft** forces, comparable in strength to similarity and never hard.
3. Give each verb class its own correction. For example, the antonym class gets mirrored placement instead of co-location.

**Arms:** A_forces, B_consensus, C_control and D_sparse.

**Result: v2 DOES NOT SHIP.**
- The dev-chosen candidate, C_control (mean dev 0.2225), failed against at least one bar in every scheme. Against the v1 ship recipe:

  | scheme | Δ | 95% CI |
  |---|---|---|
  | rs | −0.0040 | [−0.0146, +0.0059] |
  | by_x | −0.0019 | [−0.0133, +0.0098] |
  | by_verb_tier | −0.0128 | [−0.0306, +0.0057] |

- No arm passed by_x against its best baseline, the collapsed `spectral-eigenmap_D28` layout. That layout co-locates antonyms (76% of test pairs within 0.25) and wins through the opposite mix of error terms.
- **'not' still did not generalise:**
  - held-out side-of-plane accuracy was 0.35–0.59;
  - the mirror/identity error ratio on held-out pairs was 0.94–1.05.
- **A_forces was the only arm that kept antonyms apart everywhere,** collapsing 1–7% of all pairs.

**Status:** the user stepped back after v2. Open decisions at that point were the antonym mask, widening the grid, 'not' supervision, an identity/abstain gate, and the ship rule.

### 4.3 v3: cones as the measuring instrument, gravity as the noun space

Sources: `ke_lab/embedding-v3/out/REPORT.md`, `run_v3.py`, memory note.

**User direction**
- Gravity **is** the noun space. There are no competing arms, only ablations: a shuffled-verb control, and cones measured with no repositioning.
- Verbs are built **after** the nouns, from deltas. Each verb is a cone sector: a direction v̂, a half-angle θ and a step band r.
- **Multi-map:** noun + verb gives a candidate set (the nouns inside the sector), and a round trip back through the converse verb picks one.
- **One knob:** λ, the cone force as a fraction of the gravity force.
- **Repulsion rule:** members linked by a verb are pushed apart, so they stay distinguishable. Plain synonyms are not pushed.

**Result**
- The run stopped at 363 of 513 tasks at the user's request (`out/REPORT.md`: "363 tasks ok"; memory note).
- Selected configuration for random_stratified: D41, λ = 0.3, mix mode. On test:

  | run | sector R@10 |
  |---|---|
  | selected | 0.147 |
  | λ = 0 | 0.034 |
  | shuffled, λ = 0.3 | 0.042 |
  | shuffled, λ = 1.0 | 0.097 |

- by_x selected D28, λ = 0.3, giving test sector R@10 0.184, against 0.036 at λ = 0 and 0.036–0.096 for the shuffled controls.
- **The round trip hurt:** rt R@1 was 0.000–0.075.
- **by_verb_tier was pointless,** since unseen verbs have no cone.

**Kept:** the cone as a measuring instrument.

**Dropped, later:** the multi-map and the round trip (v5).

### 4.4 v4 to v4.3: a mature noun space, then verbs one at a time

Sources: `ke_lab/embedding-v4/METHODOLOGY.md` (v4.3), `out*/REPORT.md`, memory note.

**Stage A: a spring layout plus gravity group levels.**
- K(t) = N^(1−t) k-means groups, with every word pulled toward its group centres with strength γ.
- Levels were chosen by a midpoint search, with a plateau derived from seed noise and patience 2.

**Stage B: the verb curriculum.**
- Verbs are added one at a time, highest priority first, and only movers move.
- Forces: a cone force (λ), a keep force for already-accepted verbs, repulsion, an anchor, and the similarity springs.
- Acceptance tests: tight, no drift, similarity kept, a null test against randomly re-paired cones, and a global neighbour floor.
- When blocked, the verb gets room (spread groups, add 2 axes) and retries; a verb that still fails is marked **faint**.
- Priority sets the tolerance: high-priority verbs get more force, retries and dimensions.

**Versions**

| version | what changed | result |
|---|---|---|
| v4 (`out/`) | first run | Stopped as flawed. Stage A tried only t = ½ and stopped, so there was no grouping. The per-verb kNN check was dominated by global re-optimisation noise. Adam made λ irrelevant. |
| v4.1 (`out41/`) | all midpoints × γ; verb moves limited to verb words + 10 NN + finest group, anchored; normalised steps | rs test cone R@10 0.247 vs no force 0.111 vs shuffled 0.182. Accepted verbs only: 0.307 vs shuffled 0.094 (by_x 0.239 vs 0.000). 95 of 97 faint verbs failed the ratio drift check. No stage A level helped held-out similarity (best +0.18%). |
| v4.2 (`out42/`) | drift measured in degrees (3–10 by priority); up to 3 retries | More verbs accepted (rs 81/140 at λ 0.3), **but shuffled verbs were accepted at similar rates**. Test cone R@10: real ≈ shuffled (rs 0.208 vs 0.194; by_x 0.175 vs 0.176). Point prediction still showed real direction (rs 0.359 vs 0.256; by_x 0.307 vs 0.231). Also found and fixed a kNN-cache bug (`id()` reuse) in `run_v3.knn_overlap`, so the knn10 numbers in the v3 and v4.x reports are unreliable. |
| v4.3 (`out43/`, `run_v43.py`) | duplet forces in the noun space (synonyms target 0.10, antonyms held at 0.35) | Stage A at D28 went deep (levels {⅛, ¼, ⅜, ½, ¾}) for about 0.9% total gain. Duplets barely changed the noun space. At D28, λ = 1, sector R@10 real vs shuffled: rs dev 0.21–0.235 vs 0.085–0.106; by_x 0.10–0.185 vs 0.10–0.13. Dev point R@10 on by_x: 0.205–0.261 vs 0.142–0.159. About 60% of verbs ended faint, mostly through the drift test. |

**The METHODOLOGY.md verdict** (§7): about 40 numeric knobs over two stages. Most of the signal comes from **springs plus the cone force at λ = 1, at D28**. Everything else either showed no measurable effect, was never tested on its own, or mainly limited how many verbs got a cone.

**Why gravity groups were dropped.** Across v4.1–v4.3 and v5, group levels never measurably helped held-out similarity:
- v4.1: best +0.18%.
- v4.2: best +0.39%.
- v4.3: about 0.9% total, for most of stage A's time.
- v5: levels made it **worse**. t = ½ scored dev 0.1341 against the 0.1373 baseline, a change of −2.37% (`embedding-v5/out/run.log`). In the mini run, t = ¼ scored 0.1347 and t = {¼, ½} scored 0.1317 (`embedding-v5/out_mini/REPORT.md`).

v6 removed groups and levels entirely.

**Insight on dimension** (user, memory note). In high dimension, a private subspace per verb makes an exact fit trivial, which is memorisation. Dimension is the dial between conflict and memorisation.

### 4.5 v5: dynamic net forces from raw data, a verb is a vector

Sources: `ke_lab/embedding-v5/DESIGN.md`, `run_v5.py`, `out/REPORT.md`, `out_mini/REPORT.md`, `out/run.log`.

**Principles, from the user's points 1–11 of 2026-12-24 (DESIGN.md §0)**
- Everything is dynamic net forces. There are **no target distances**, no γ, no anchors and no mover subsets.
- **A verb is a vector.** The cone is only an instrument whose spread shows how far the verb is from being one vector. There is no multi-map: one x gives one predicted y.
- Start from the **raw** similarity graph and a random initialisation, not from v1's spectral layout.

**Forces**
- similarity: a zero-rest-length spring, F = s·(x_j − x_i);
- antonym: repulsive gravity, a/(d² + ε), with indirect antonyms weighted 0.5;
- anti-collapse: global repulsion between random pairs (`NEG_C = 4`). The short-range packing force was switched off, because a probe showed it pushes similar words apart.
- tolerance-merged groups that move as bodies, with mass-weighted repulsion between groups.

**Scoring the noun space:** top-K satisfaction. For each word, count how many of its K most similar graph words are among its K nearest neighbours in space, with K ∈ {1, 5, 10, 25}. "dev" is computed on the 15% of edges held out.

**Verbs**
- Each training pair's step is pulled toward the representative point axis·(r10 + r90)/2. Rounds repeat until the cone width ≤ θ_tol and the band ≤ r_tol.
- When the noun score drops by more than 2%, the space is relaxed: 2 axes added and group repulsion raised, at most 3/2/1 times by priority tier.
- If a verb still fails, it is **noted, and the space is reverted to its pre-verb state.**
- Q verbs can be fitted at once.

**Stage A results** (`out/REPORT.md`)

| layout | dev top-K | all top-K |
|---|---|---|
| no levels, seeds 0/1/2 | 0.1379 / 0.1376 / 0.1365 | — |
| final layout on all edges | — | 0.3455 |

**Stage B results** (`out/REPORT.md`)

| scheme | Q | λ | accepted | noted | few | D end | noun score before → after | test R@1 | test R@10 | test wrong-nearer |
|---|---|---|---|---|---|---|---|---|---|---|
| random_stratified | 1 | 1.0 | 55 | 40 | 45 | 30 | 0.3455 → 0.3206 | 0.070 | 0.201 | 244 |
| random_stratified | 1 | 0.0 | – | – | – | – | 0.3455 | 0.019 | 0.145 | 411 |
| random_stratified | 4 | 1.0 | 56 | 39 | 45 | 60 | 0.3455 → 0.3143 | 0.063 | 0.182 | 292 |
| by_x | 1 | 1.0 | 50 | 57 | 35 | 32 | 0.3455 → 0.3205 | 0.030 | 0.115 | 358 |
| by_x | 1 | 0.0 | – | – | – | – | 0.3455 | 0.013 | 0.146 | 341 |

The full v5 run took 116.5 minutes (`out/run.log`). The full run included **no shuffled control**.

**Mini experiments with 16 verbs** (`out_mini/REPORT.md`):
- Shuffled labels at Q4 did much worse than real ones:

  | scheme | test R@10, real | test R@10, shuffled |
  |---|---|---|
  | random_stratified | 0.153 | 0.027 |
  | by_x | 0.114 | 0.052 |

- By_x Q1 reached test R@10 0.170, against 0.146 with no verb force.

**Why v5 was superseded**
1. **Reverting failed verbs threw progress away.** The user's rule is: "for verbs that didn't reach the threshold, do the best possible and move on", not drop that verb's progress.
2. **Splits.** The user decided not to split (section 2).
3. **Groups and levels** made the noun score worse (section 4.4).
4. **On by_x, the full run lost to doing nothing:** test R@10 was 0.115 with λ = 1 against 0.146 with λ = 0.

### 4.6 The antonym sign bug

`run_v5.py` `load_data` carries the fix with this comment: "the raw channel is SIGNED (all weights < 0): strength = |w|".

- **The mechanism:** every antonym weight in `graph.npz` is negative. If those weights are used directly as the scale of a repulsive force, the force changes sign and antonyms **attract**.
- **The fix:** the force uses |w| as its strength. v6 inherits it, since it imports `run_v5.py` for its data (`run_v6.py` docstring: "raw channel is signed: strength |a|").
- **Diagnostic to watch:** the "antonym = nearest" share. It stays at 0.000–0.003 in every v5 and v6 table.
- The lab files do not record which earlier runs, if any, ran with the unfixed sign. Treat that as unknown.

### 4.7 v6: velocity, damping and confinement; no groups; all data

Sources: `ke_lab/embedding-v6/run_v6.py` (stage A sweep) and `run_v6_full.py` (stage A + stage B), with `out_a/REPORT.md`, `out_smoke/REPORT.md` and `out_smoke/run.log`.

**Stage A sweep** (`out_a/REPORT.md`): 3 repulsion strengths × 2 initialisations × 5 seeds, all converged. The v5 reference is dev 0.1373.

| init | neg_c | mean steps | dev mean ± sd | dev after 200 drift steps | all top-K |
|---|---|---|---|---|---|
| random | 1 | 460 | 0.1431 ± 0.0008 | 0.1430 | 0.3732 |
| random | 4 | 390 | 0.1426 ± 0.0013 | 0.1423 | 0.3743 |
| random | 16 | 400 | 0.1367 ± 0.0009 | 0.1390 | 0.3595 |
| smooth | 1 | 370 | 0.1434 ± 0.0010 | 0.1439 | 0.3739 |
| **smooth** | **4** | 380 | **0.1437 ± 0.0010** | 0.1436 | **0.3763** |
| smooth | 16 | 320 | 0.1384 ± 0.0013 | 0.1386 | 0.3642 |

- **Winner:** smooth initialisation with repulsion 4. It is used by `run_v6_full.py`.
- The noun space is about 4–5% better than v5 on dev (0.1437 against 0.1373), with no groups at all.
- Antonym-is-nearest is 0.000 at neg_c 1 and 4.
- The layout stays put after it stops: the dev score after drift is within noise.

**Smoke run on the first 12 verbs, all data** (`out_smoke/REPORT.md`): 8 closed, 3 few, 1 partial. Dimensions went 28 → 34, the noun score 0.3791 → 0.3691, in 2 minutes.

| rows | real R@1 | real R@10 | real wrong-nearer (median) | shuffled R@1 | shuffled R@10 | shuffled wrong-nearer |
|---|---|---|---|---|---|---|
| all, before any verb force | 0.119 | 0.332 | 52 | 0.062 | 0.228 | 154 |
| all, after | 0.216 | 0.439 | 23 | 0.147 | 0.304 | 79 |
| forced verbs (closed), after | 1.000 | 1.000 | 0 | 1.000 | 1.000 | 0 |
| unforced verbs (none), after | 0.122 | 0.370 | 38 | 0.068 | 0.239 | 109 |

The shuffled control's curriculum also ended with 8 closed, 3 few and 1 partial, with dimensions 28 → 34 and the noun score 0.3791 → 0.3683.

Partial verbs behaved as designed. 'real' kept its best state, a width of 17° against a 17° tolerance, instead of being reverted (`out_smoke/run.log`: "'real' rows 7 partial: width 130->17 (tol 17)").

---

## 5. The current v6 method

Everything below is from `run_v6_full.py` (docstring and knob block) and `run_v6.py`.

**Stage A: the noun space**
1. **Smooth initialisation.** Start from random positions, then do 10 rounds of neighbour averaging (α 0.8), so similar words start close.
2. **Forces on every word.** There are no groups, levels or target distances.
   - similarity: a zero-rest-length spring, F_i += s_ij·(x_j − x_i);
   - antonym: repulsive gravity, |a_ij|·u_ij/(d² + εR²);
   - repulsion: the same inverse-square law applied between random pairs (`NEG_C = 4`, 8 samples), the global anti-collapse force;
   - confinement: F_i = −C·(|x_i|/R)^P·x̂_i, with R = 1, P = 4, C = 1. It is negligible inside R and the strongest force at R and beyond. Density is set by repulsion against confinement.
3. **Integration with velocity and damping.** Each step does v ← γv + dt·F, then x ← x + dt·v, with γ = 0.85 and dt = 0.1. Per-step displacement is capped at 0.05R.
4. **Stability stop rule.** Every 50 steps, compare the 10-NN lists of 600 probe words. Stop when the overlap stops **changing** (|Δoverlap| < 0.01 for 3 consecutive checks, after at least 150 steps), or at 1,500 steps.
   - The overlap plateaus around 0.65, not 1, because sampled repulsion keeps reshuffling neighbours that are nearly tied.
   - After stopping, a 50-step cool-down shrinks the step size to 0.
5. **D0 = 28.**

**Stage B: verbs**

**Order and form**
- Verbs are fitted **one at a time** (Q = 1), highest priority first.
- **A verb is a vector.** Its cone (axis width = 2 × the 90th-percentile angle, step band r10–r90) is only the instrument.

**Each round** runs 10 steps. In those steps, the forces of every kept verb, plus the current verb's force, pull each pair's step toward the verb's representative point axis·(r10 + r90)/2. The current verb's force is k·(0.5 + 0.5p)·w·(mean degree), with k = `VERB_K` = 16. Then the cone is measured again.

**Closed:** the width is within θ_tol (20° down to 10° as priority rises), the band is within r_tol (0.20 down to 0.10 of the median step), and the noun score has stayed within `SIM_DROP` = 2% of its pre-verb value.

**Relax:** one is triggered when any of these happens:
- the noun score dropped by more than 2%;
- 3 rounds pass without the cone gap shrinking by at least 0.02;
- 10 rounds pass.

A relaxation adds 2 axes, up to 32 extra. Each verb gets 1, 2 or 3 relaxations by priority tier.

**Partial, the best-effort rule** (user, 2026-12-24): when a verb runs out of relaxations, keep the **best** state it reached (the narrowest cone while the noun score held). Nothing is reverted.

**After fitting:** closed and partial verbs keep their force at full strength.

**Few:** a verb with fewer than 3 rows is not fitted.

**Batches (Q > 1)** share a relaxation budget (the maximum of their members' tiers). When it runs out, the batch's best state is restored, and its open verbs become partial.

### 5.1 Evaluation with no splits

The metric is the rank of the nearest gold word to x + v⃗, reported as R@1, R@10 and "wrong words nearer than the target" (median). It is reported per verb status (closed, partial, few, none) and before and after the verb stage, together with the noun score before and after.

**The control is the same pipeline with the verb labels shuffled.**

### 5.2 Key finding: forced verbs fit anything

This is from the v6 smoke run (`out_smoke/REPORT.md`), with the conclusions as given to the user.

1. **The verb force fits anything.** It is strong enough to pull arbitrary word pairs into a tight cone and put every target first. Shuffled "verbs" closed just like real ones (8 closed each, forced rows R@1 1.000 in both cases) and cost the nouns about the same (0.3691 against 0.3683).
   - So **fit on the forced rows says nothing about meaning.** It is memorisation.
   - With no held-out data, only the shuffled control exposes it.
2. **The real signal is in the noun space itself.**
   - Before any verb force, real verbs already score about 2× the shuffled ones on R@1 (0.119 against 0.062), with 52 wrong words nearer against 154.
   - v6's noun space encodes verb structure by itself.
3. **Honest measures of the verb stage, without splits,** are the ones the force cannot game:
   - **Cost:** real verbs should be cheaper to fit than shuffled ones (fewer rounds, fewer added dimensions, a smaller noun drop). On 12 verbs they were about equal.
   - **Spillover:** does forcing real verbs improve the verbs not yet forced? On unforced rows, real went 0.332 → 0.370 and shuffled 0.228 → 0.239. That is a small positive sign.

---

## 6. Decisions on record

| decision | when / source |
|---|---|
| Minimise global priority-weighted error; per-direction metrics are diagnostics only | memory note `ke-global-error-objective.md` |
| Score only existing triplets; nonsense combinations cost nothing (objective v3.1) | memory note, 2026-12-23 |
| Low variance of verb priority across verbs | memory note, v2 direction |
| Gravity / force layout is the noun space; verbs come after the nouns | memory note, v3 direction |
| Cone = instrument only; a verb is a vector; no multi-map | `embedding-v5/DESIGN.md` §0 |
| No target distances, anchors or mover subsets; dynamic net forces only | `embedding-v5/DESIGN.md` §0 |
| Drop gravity groups and levels | `run_v6.py` docstring (no groups, no levels), after the v4–v5 evidence (§4.4) |
| Antonym strength = |w| (the signed raw channel) | `run_v5.py` `load_data` |
| Best-effort partial verbs, never reverted | `run_v6_full.py` docstring (user, 2026-12-24) |
| No verb-row splits; use all data, since the vocabulary is practically all of modern English | `run_v6_full.py` docstring (user, 2026-12-24) |
| Run one experiment at a time | user, 2026-12-24 |
| D14 dropped; D0 = 28 | `embedding-v4/METHODOLOGY.md` §7; `embedding-v5/DESIGN.md` §7 |
| Only the translate class gets vectors for now ('not' and degree verbs left out) | `embedding-v4/METHODOLOGY.md` §2; `embedding-v5/DESIGN.md` §1 |

---

## 7. Open questions and next steps

**Done: the v6 four-scenario mini experiment** (`research/embedding/v6/out_mini4/REPORT.md`; first 24 verbs, smoke noun space, each arm against shuffled verb labels).

| scenario | labels | closed / partial / few | dims | noun score (from 0.3791) | unforced rows R@10 | held-out R@1 / R@10 (before -> after) |
|---|---|---|---|---|---|---|
| weak (k=4, Q1) | real | 1 / 19 / 4 | 60 | 0.3684 | 0.332 -> 0.373 | |
| weak (k=4, Q1) | shuffled | 1 / 19 / 4 | 60 | 0.3651 | 0.228 -> 0.254 | |
| weak+Q4 | real | 1 / 19 / 4 | 46 | **0.3735** | 0.332 -> 0.370 | |
| weak+Q4 | shuffled | 1 / 19 / 4 | 46 | 0.3661 | 0.228 -> 0.241 | |
| Q4 (k=16) | real | 18 / 2 / 4 | 38 | 0.3672 | 0.332 -> 0.347 | |
| Q4 (k=16) | shuffled | 16 / 4 / 4 | 40 | 0.3684 | 0.228 -> 0.252 | |
| split70 (k=16, Q1) | real | 15 / 1 / 8 | 34 | 0.3726 | 0.404 -> 0.413 | 0.030/0.161 -> 0.049/0.179 |
| split70 (k=16, Q1) | shuffled | 15 / 1 / 8 | 34 | 0.3677 | 0.305 -> 0.317 | 0.021/0.070 -> 0.003/0.078 |

- Forced rows reach R@1 = 1.0 in every arm, real and shuffled: fit on forced rows is not a quality measure.
- Closing is not discriminative (k=16: shuffled closes nearly as often; k=4: almost nothing closes).
- **Noun cost separates real from shuffled**, most clearly at weak+Q4 (-1.5% real vs -3.4% shuffled).
- **Spillover** to unforced verbs is larger for real verbs (about +0.04 R@10) than shuffled (+0.01 to +0.03).
- **Split:** real verbs improve held-out rows; shuffled verbs make held-out R@1 worse. Small sample (about 60 held-out rows).
- Weak+Q4 is about 3x faster than weak+Q1.

**Next (decided with the user):** `run_v6_full.py --final`: weak force (k=4), Q=4, all ~140 verbs, (1) on all data and (2) with the 70/30 split, each with its shuffled control, writing to `research/embedding/v6/out_final/`.

**Next, as proposed to the user**
- Run the full set of about 140 verbs (about 30 minutes) at the setting where real and shuffled separate most.
- Judge it by **cost** and **spillover**, real against shuffled.

**Open questions**
1. **Can the verb stage be made discriminative?** That needs a force weak enough that shuffled verbs fail, or a cost or spillover measure that separates real from shuffled verbs.
2. **Non-translate verbs.** 'not' (top priority, a reflection or involution), degree and scaling verbs (more/most, very/little), and the synonym and antonym classes are all still left out. Through v1 and v2, 'not' never generalised to unseen antonym pairs.
3. **Comparison with `embedding_v1`** on the agreed total priority-weighted error. This was planned in `embedding-v5/DESIGN.md` §6 and has not been done.
4. **Dimension.** Added axes are the relaxation lever, and more dimensions make memorisation easier (§4.4). D0 = 28 has not been re-derived since D14 was dropped.
5. **Seeds.** The v6 stage B numbers come from one seed. v4.3 already noted that differences around 0.02 are within noise.
6. **Abstention and applicability.** The projection must be able to abstain when x is outside a verb's domain or lands far from every noun. This was not scored under v3.1.
7. **Bit grid / quantisation** of the final space. v1 needed about 82 bits to be nearly lossless.

---

## 8. Knowledge-engine design plans

From the memory note `knowledge-engine-thread.md`. The fuller documents (`knowledge_engine_reference.md` and `knowledge_engine_m1_design.md`) stay in `TARA_v2/` and were not copied.

### 8.1 Storage and traversal

**Storage:** Postgres (scigent's database, with pgvector) is the durable source of truth.

**Traversal index:** an owned, derived index for faster traversal.
- An in-memory CSR plus a delta overlay, versioned by change sequence and rebuildable.

**Workload**
- Mostly search: hybrid ANN + lexical seeds, then in-memory expansion, then a batched hydrate.
- Occasional restructuring ops (merge, split, re-type, consolidate) run as Postgres transactions plus an ops log. They are followed by an incremental index apply or an atomic snapshot swap.

**The engine is global.** Scope is a qualifier, not a partition, and users and sessions are context nodes.

### 8.2 Uniform node model

A node is (id, parent_ptr, key, value (literal | ptr), kind (state | event | guidance), provenance + surface_form, belief inputs, version).

- Qualifiers and contexts are child nodes.
- There are two edge types: parent containment and ptr-valued references.
- Deleting a node cascades to its subtree.
- Both the decomposed form and the surface form are kept, for example "I am Cole" alongside `<ptr:speaker> —name→ "Cole"`.

**Supersession.** The new value replaces the old one, whose status becomes `superseded`.
- A superseded value leaves the contest for current value; it does not count as a −1 vote.
- It stays queryable as history, and an explicit re-assertion reinstates it.

**Tuning-set rulings** (A-1 to A-4) are in the M1 design doc §9b, in TARA_v2.

### 8.3 Add pipeline

1. Tokenize (word boundaries for now).
2. Project onto the current graph.
3. Run a **pluggable decision layer**: rules, then an LLM adjudicator, then deferral.
4. Add.

- Every add is logged as evaluation data.
- The **projection output contract** (candidates, token alignment, match type, coverage) is shared by query and add.

### 8.4 Scoring

**Basis:** TARA's mature findings scoring.

**Relevance** is score-gap RRF max-fusion of three terms:
- lexical (FTS + Jaccard);
- semantic (calibrated cosine, best sentence per item);
- graph proximity.

**Belief** = confidence × recency decay, with a half-life per type. The M1 draft uses a Beta posterior.

**User decision on M1 revision 2:**
- Relevance and belief are reported **separately**, and results are ranked by relevance.
- Belief is used only as a tie-break or filter.
- Recency depends on kind, and fixed facts do not decay.
- A high-belief, low-relevance item must never outrank a relevant one.
- No fuzzy matching in M1 (pg_trgm dropped).

### 8.5 Milestones

| milestone | content |
|---|---|
| M1 | schema + `ke_` tables (term, alias, node, node_version, belief_event, change, add_log, node_vec) + vocab/dictionary import (Open English WordNet Plus + a wordfreq frequency cut; wordfreq is share-alike, so it is a build-time proxy only and is never shipped) + add + lexical projection |
| M2 | traversal index + graph proximity |
| M3 | update/delete + change feed |
| M4 | guidance buffer (the check-first smart buffer of §1) |
| M5 | learning distillation from agent sessions |
| M6 | the constructed embedding space (sections 2–7 of this file) |

**Blockers recorded before M1:**
- the structured-item schema;
- confirming the dictionary source;
- scoping and module placement.

**The modern dictionary** means the most commonly used words: a core of about 10–30k lemmas cut by frequency, with the most frequent senses. Permissive licences are preferred.

### 8.6 The embedding space's role in the engine

**Rejected and replaced representations** (memory note, in order)
1. **Neural embeddings of full items: rejected.**
2. **Random HRR/VSA hypervectors: superseded.** A random VSA has no semantic geometry, so it is only a numeric encoding.
3. **The replacement: a constructed semantic space.** Nouns are points and verbs are directions or operators. A typed-geometry and layered-abstraction variant was discussed along the way.

**What happened to it.** The lab work in sections 3–7 reduced this to the current v6 form:
- a force-built noun space;
- verbs fitted as vectors on top.

**Fold rule:** aliases share their base word's vector. The KE tokenizer normalises through the alias table before projection.

### 8.7 Integrating into scigent, and its constraints

**What exists in scigent today** (read from this repository, 2026-12-24):
- `scigent/model/router.py` `ModelRouter.embed()` embeds through **OpenAI** `text-embedding-3-small` (`_EMBEDDING_MODEL`), metered into the cost ledger. It returns `None` when `OPENAI_API_KEY` is unset.
- `scigent/kernel/embedding.py` stores sentences unconditionally and embeds them when possible.
- `scigent/state/db.py` search fuses a lexical channel (Postgres FTS `ts_rank`) with a semantic channel calibrated for that model's cosine. When embedding is disabled, it falls back to FTS only.

**The subscription-only constraint** (user memory index entry "Subscription only, no API calls"): all model usage goes through the Claude Code CLI/SDK plan login, with no pay-per-token API calls. A metered OpenAI embedding call conflicts with that.

**Open question:** should the engine (and scigent's semantic channel) go **lexical-only** (BM25-style / FTS, no neural embedding) until the constructed base space can serve the semantic term locally?
- That is consistent with "no neural embeddings of full items" and with use case (1).
- It would drop the semantic leg of the RRF fusion in the meantime.
- Not decided.

**Placement in this repository** is still open (an M1 blocker). Nothing from the knowledge engine is implemented in `scigent/` yet.

---

## 9. Source index

The code, raw inputs and results the current work uses are copied into this repo under `research/embedding/` (`data/`, `v4/`, `v5/`, `v6/`), and the engine design drafts into `docs/knowledge_engine/` (`knowledge_engine_reference.md`, `knowledge_engine_m1_design.md`). Everything else below stays in the original `TARA_v2/ke_lab` workspace and is not copied.

| path | contents |
|---|---|
| `ke_lab/REPORT.md` | v0 evaluation (Basic English 850, gravity refine engine) |
| `ke_lab/relation-test/`, `ke_lab/constraint-first/` | relation test and constraint-first arms A–G |
| `ke_lab/vocab-v1/`, `ke_lab/pos-split/`, `ke_lab/vocab-relevance/` | vocabulary, noun/verb split, aliases, triplets |
| `ke_lab/embedding-v1/REPORT.md`, `embedding_v1/`, `sim/graph.npz`, `data/` | v1 report, shipped space, raw similarity graph, triplets and splits |
| `ke_lab/embedding-v2/REPORT.md`, `data/verb_classes.jsonl`, `data/duplets.jsonl` | v2 judge report, verb classes, duplets |
| `ke_lab/embedding-v3/run_v3.py`, `out/REPORT.md` | cones on gravity, multi-map, round trip |
| `ke_lab/embedding-v4/METHODOLOGY.md`, `run_v4.py`, `run_v43.py`, `out*/REPORT.md` | v4 to v4.3 |
| `ke_lab/embedding-v5/DESIGN.md`, `run_v5.py`, `out/`, `out_mini/` | v5 design, code, full and mini results |
| `ke_lab/embedding-v6/run_v6.py`, `out_a/REPORT.md` | v6 stage A sweep |
| `ke_lab/embedding-v6/run_v6_full.py`, `out_smoke/`, `out_mini4/` | v6 full method, 12-verb smoke run, four-scenario mini (done; copied to `research/embedding/v6/`) |
| `knowledge_engine_reference.md`, `knowledge_engine_m1_design.md` | Cognee reference, engine design §3b–§3f, M1 design draft §9b |

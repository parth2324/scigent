# Embedding space: current methodology (v4.3)

How `ke_lab/embedding-v4/run_v43.py` builds and evaluates the space, as of 2026-12-24. Each part has the knobs it introduces and what the v4.3 run (`out43/REPORT.md`) showed about whether it matters. The last section counts the moving parts.

## 1. What the space is for

Words (about 12.5k) become points in a D-dimensional space (D = 14 or 28, can grow).

- **Nouns:** similar words sit close together, in nested groups.
- **Verbs:** a verb is a relation between words ("x —verb→ y"). Applying verb v to word x should land on y.
- **A verb is a cone sector, not a fixed vector.** It has a direction v̂, a half-angle θ (θ80: the angle containing 80% of its training pairs), and a step band (the low, median and high step length r).
- **One verb can map one x to several y's** (a multi-map).

## 2. Data

- **Words, similarity edges and verb rows** come from embedding-v1's data, read only. The evaluation helpers come from `embedding-v3/run_v3.py`.
- **Verb rows** are (x, verb, y, weight, class) triples. Only the **translate** class is used: about 140 verbs. "Not", antonym, synonym, degree and other closure-type verbs are left out, because they can't be one direction.
- **Duplets** (`embedding-v2/data/duplets.jsonl`):
  - 820 antonym pairs and 185 synonym pairs.
  - Only pairs marked train in **both** splits are used as forces.
- **Splits:**
  - **random_stratified:** verb rows split at random into train, dev and test.
  - **by_x:** split by source word, so test words are never seen in training.
  - Dev chooses settings; test is read once.
  - Within stage A, a separate 15% of the similarity edges is held out ("dev edges").

## 3. Stage A: the noun space (gravity)

**Base layout: springs.**
- Each similarity edge pulls its two words toward a target distance.
- Random non-edges push toward distance 1.
- Plain gradient steps (Adam), 120 epochs.

**Groups (gravity).**
- A group level is a tolerance t in (0,1). Level t splits the words into K(t) = N^(1−t) k-means groups. For example, t=½ gives about 112 groups.
- Every word is pulled toward its group centre at each level, with strength γ.

**Choosing the levels (midpoint search).**
- Start with no levels.
- Each round, try the midpoint of every adjacent pair in {0} ∪ levels ∪ {1}, each at γ ∈ {0.01, 0.05, 0.2}, and keep the best candidate.
- **Score:** error on the held-out dev edges, plus error on sampled non-edges. Lower is better.
- **Stop rule:**
  - The plateau is max(0.1%, 2 × the seed-to-seed noise). The noise is measured by re-running the baseline with 3 seeds.
  - The search stops after **2 consecutive rounds** without beating the best by the plateau.
- Then γ is chosen the same way, and the final noun space is rebuilt on all edges.

**Duplet forces (new in v4.3).** They're added to the spring edges as extra copies, with weight 0, 1 or 3:
- synonym pairs → target distance 0.10;
- antonym pairs → target distance 0.35. This is a two-sided spring: it pulls in pairs further apart than 0.35.

**Knobs:** γ candidates, plateau floor, noise seeds, patience, max levels, epochs, duplet targets (2), duplet weight, dev-edge %.

**What v4.3 showed**
- D28 went deep, ending with levels {⅛, ¼, ⅜, ½, ¾}, but the **total gain was about 0.9%** on the dev score. Edge recall@10 stayed flat at about 0.10.
- D14 accepted only t=½.
- Duplets **barely change the noun space**.
- Antonyms rarely collapse onto each other: their partner is the nearest neighbour only 0–6% of the time.
- But only about 20% of antonym pairs share a group at t=½, and the duplet force doesn't move that.

## 4. Stage B: the verb curriculum

Verbs are added **one at a time, highest priority first**. For each verb:

1. **Movers.** Only the verb's own words, their 10 nearest neighbours, and their fine group (t=¼, about 1,180 groups) move. Everything else is frozen.
2. **Forces**, applied for 20 epochs, scaled by priority. Steps are normalised gradient steps of size 0.01:
   - a **cone force** pulling each pair's step (y − x) toward the verb's direction and step band, with strength λ;
   - a **keep force** holding the cones of verbs already accepted;
   - **repulsion** between verb-linked words, so related words stay distinguishable;
   - an **anchor** pulling movers back toward where they started;
   - the ongoing **similarity springs**.
3. **Fit the cone.** The direction is the weighted mean step direction. θ80 and the step band come from the training pairs.
4. **Acceptance tests.** All must pass:
   - **Tight:** θ80 ≤ θ_acc (45°), plus priority slack of up to 20° for low-priority verbs.
   - **No drift:** no earlier accepted verb widened by more than 3–10° (looser for higher priority) or by more than its own allowed θ.
   - **Similarity kept:** the movers' similarity error rose by at most 0.02–0.12 (by priority).
   - **Null test:** the real cone is at least 8° tighter than the median of 5 cones made from the same verb's pairs randomly re-paired. This shows direction, not just co-location.
   - **Global:** overall neighbour overlap with the stage A space stays ≥ 0.45.
5. **If blocked, add room and retry** (up to 3 retries, fewer for low priority):
   - spread the groups the verb's words live in (×1.12);
   - and/or add 2 new axes (up to 64), then a 10-epoch global similarity relax.
6. **Still blocked:** revert, mark the verb **faint** and move on. Verbs with fewer than 3 training rows are marked **few** and not judged.

**Priority** p ∈ [0,1] scales the force, the θ slack, the similarity tolerance, the allowed drift, the retries and the epochs. Effort goes to the verbs we'll actually use.

**Knobs:** λ, θ_acc, θ slack, drift range, similarity-tolerance range, null permutations and margin, mover neighbourhood, move level, anchor strength, verb epochs, step size, retries, spread factor, added-dimension step and cap, relax epochs, keep strength, repulsion settings (ρ, margin), neighbour floor, minimum rows, priority mapping (6 formulas).

## 5. Evaluation

For each held-out (x, verb, y) row whose verb has a cone:

| Metric | Meaning |
|---|---|
| **sector R@k** | Rank all words by how well they fit the verb's sector from x (angle and step band). Is y in the top k? |
| **point R@k** | Rank by distance to the single point x + r_median·v̂. |
| **id R@k** | Rank by distance to x itself (a "do nothing" baseline). |
| **rt R@1** | Round trip: rerank the forward candidates by how well the converse verb maps them back to x. |
| **in_cone** | Share of held-out y that fall inside θ80 (hard membership). |
| **set size** | How many words sit inside the sector (how many wrong nouns come with a hit). |
| **knn10** | Neighbour overlap with the stage A space (how much the verbs disturbed the nouns). |
| **accepted-only** | The same metrics restricted to accepted verbs. |

**Controls**, each at the same D and duplet weight:
- **no verb force** (λ=0): the stage A space only;
- **shuffled verbs:** verb labels permuted, with the same pipeline.

**Grid:** 2 splits × D ∈ {14, 28} × duplet weight ∈ {0, 1, 3} × λ ∈ {0, 0.3, 1}, plus the shuffled controls. That's 36 stage B runs: about 7 h on 8 cores, with one D28 run taking about 1.75 h.

**Selection:** the best run on dev point R@10 per split, then read on test once.

## 6. What v4.3 showed (D28)

| | Random split | by_x (unseen words) |
|---|---|---|
| Sector R@10, real λ=1 vs shuffled (dev) | **0.21–0.235 vs 0.085–0.106** | 0.10–0.185 vs 0.10–0.13 |
| Sector R@10, real λ=1 vs shuffled (test) | **0.19–0.215 vs 0.12–0.156** | (mixed) |
| Point R@10, real λ=1 vs shuffled (dev) | 0.253–0.26 vs 0.18–0.20 | **0.205–0.261 vs 0.142–0.159** |
| Verbs accepted at λ=1 | about 36 / 140 | about 16–24 / 142 |
| Target inside the sector (test) | 14–16% | about 30% |
| Words inside the sector (median, test) | about 1 | 21–52 |

- **The cones carry real direction** for words seen in training: about 2× shuffled on dev.
- **For unseen words, only point predictions generalise.**
- **Accepted cones are overfit:** for held-out x the median accepted-verb sector is empty. Retrieval works by ranking, not by membership.
- **Selection by point R@10 picked λ=0.3**, which loses most of the cone gain. Point and cone recall pull in opposite directions.
- **Most rejections are the drift test**, so about 60% of verbs end up faint.
- **One seed only.** Differences around 0.02 are within noise.
- **Not stored or compared:** the stage B spaces were not saved, and nothing has been compared with embedding_v1, the engine's current space.

## 7. Moving parts, and which earned their place

| Part | Effect seen in v4.3 |
|---|---|
| Spring layout + similarity springs | the foundation; needed |
| Gravity groups at t=½ | small; the space is about as good without them |
| Deep midpoint search (5 levels) | about 0.9% gain; costs most of stage A's time |
| Noise-derived plateau + patience | worked as a stop rule; only matters if levels matter |
| Duplet forces (synonyms / antonyms) | no change to the noun space; helps verb acceptance at D14, small cone gain at D28 |
| Cone force λ | **the main effect** (λ=1 ≫ λ=0.3 ≫ 0) |
| Keep force + drift test | blocks about 60% of verbs; drift is the main limit on coverage |
| Null test | rarely the deciding test at λ=1 |
| Similarity-rise test, neighbour floor | rarely the deciding test |
| Add room (spread groups, add axes) | rarely used: D grew 28 → 30–32 only at λ=0.3 |
| Priority scaling (6 formulas) | untested on its own |
| Repulsion between verb-linked words | untested on its own |
| Round trip | rt R@1 stays low (0–0.06); hasn't helped since v3 |
| D=14 vs D=28 | D28 better everywhere; D14 can be dropped |

About 40 numeric knobs across two stages and a 36-run grid. The evidence says most of the signal comes from **springs + the cone force at λ=1, at D28**. Everything else either showed no measurable effect, wasn't tested on its own, or mainly limits how many verbs get a cone.

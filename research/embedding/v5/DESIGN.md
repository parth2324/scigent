# embedding-v5 design (draft for review)

This replaces the v4 line. Each section notes which of your points (1–11, 2026-12-24) it implements. Places where I had to fill in a detail are marked **[interpretation]**. Those need your OK.

## 0. Principles

- **It's all dynamic net forces.** There are no target distances, no γ, no anchors and no mover subsets. Every word moves under the sum of forces. (Points 3, 6, 8, 9)
- **A verb is a vector.** The cone is only a measuring instrument during optimisation: its spread says how far the verb still is from being one vector. There's no multi-map: one x, one predicted y. (Points 1, 2)
- **Start from raw data, not from v1's layout.** (Point 4)

## 1. Data (point 4)

- **Similarity:** `embedding-v1/sim/graph.npz`, the raw similarity graph:
  - 12,475 words, 302,160 weighted undirected edges ("fused" score);
  - a separate **signed antonym channel** of 9,094 pairs, each with a weight and a kind (direct or indirect).
- **Verb rows and splits:** the raw triplet tables and splits (`constraints.jsonl`, `splits/{random_stratified,by_x}.json`). They are built from vocab-v1 judgments, with no RNG.
- **Kept:** these files are raw data that happen to live in the embedding-v1 folder. v4 also started from v1's **spectral layout**; v5 does not.
- **Initial positions:** random, in D=28.
- **Verbs:** translate class only, as before. Non-translate verbs ("not", degree) stay out for now.

## 2. Forces

**Similarity: attraction that weakens as the pair gets closer ("nuclear-like").**
- For an edge (i,j) with weight s: F = s · g(d), pointing from each word toward the other.
- **[interpretation]** g(d) = d, a zero-rest-length spring: strong when far apart, fading to zero as they meet.

**Antonyms: true gravity, repulsive.**
- For a pair (i,j) with weight a: F = a / (d² + ε), pushing them apart. Strong when close, negligible when far.
- Indirect antonyms (kind 2) are noisy, so they're down-weighted.

**Anti-collapse: short-range repulsion between all words.**
- F = c / (d² + ε) for d < r_c, sampled.
- This stops zero-rest-length springs from collapsing everything to a point. No similarity targets are needed.

**Groups as first-class bodies (points 5, 6)**
- **Attraction between groups:** the summed member-to-member similarity between the two groups, applied to whole groups.
- **Repulsion between groups:** mass-weighted, where mass = member count. Bigger groups push others away harder. That's the sparsity pressure.
- **Move as a body:** a group's net force moves all its members together, on top of each member's own forces.

**Duplets (point 8):** no separate force; they're relaxers.
- Synonym duplets are ordinary similarity edges.
- Antonym duplets join the antonym channel.

**Integration:** all forces are summed each step, with a step size and damping (velocity Verlet or plain damped gradient steps).

## 3. Groups and levels (point 5)

- **t is a merge tolerance.** t=0: every word is its own group. t=1: everything is one group.
- **Building level t:**
  - start from the groups at the next lower level;
  - let the forces act on those groups;
  - merge two groups when they are "close enough", meaning their centroid distance is ≤ tol(t);
  - repeat until nothing more merges.

  This is agglomerative merging under the forces, with no target group count.
- **[interpretation]** tol(t) = t × L, where L = the median distance between randomly chosen pairs of words in the current space. That makes t scale-free.
- **Choosing levels by midpoints:**
  - start with no levels;
  - each round, try the midpoint of every adjacent pair in {0} ∪ levels ∪ {1};
  - keep the best one by the score in §4;
  - stop when the score gets worse or plateaus. The plateau is measured from seed noise, as in v4.3, with patience 2.

## 4. Scoring the noun space (point 7)

**Top-K satisfaction.**
- For each word w, take its top-K most similar words from the raw graph, by fused weight.
- **Satisfied** = how many of them appear among w's K nearest neighbours in the space.
- K comes in discrete buckets: **K ∈ {1, 5, 10, 25}**.

**Score** = the mean satisfaction fraction over all words and all buckets.
- It's measured on similarity edges withheld from the layout (15%, as before) and also on all edges.

**Group check, reported but not used for selection:** the fraction of a word's top-K that share its group at each level.

**The weighted version is held back,** following your caution. A rank-aware variant would count pairs where N1 is more similar than N2 and N1 sits nearer than N2. It's reported as a diagnostic only, not used to select, until we agree how to weight it.

## 5. Verbs (points 1, 9, 10)

**Measuring a verb (the cone as an instrument).** Take the verb's training pairs (x→y) and their steps d = y − x:
- **Direction:** **[interpretation]** In D dimensions, "θ_start…θ_end from a basis" becomes this:
  - the axis is the centre of the smallest cone containing the step directions, approximated by the midpoint of the two most separated directions and refined;
  - the angular width is the largest angle from the axis.
- **Length band:** r_min … r_max over |d|.
- **[interpretation]** Use the 10th and 90th percentiles instead of strict min and max, so one bad pair can't hold a verb open forever.

**The verb's vector** is the representative point: axis × (r_min + r_max)/2.

**Forces while optimising verb v**, on all words (no mover subset):
- **Verb force:** pull each training pair so that y − x moves toward the verb's vector. Equal and opposite on x and y.
- **Every other force keeps running:** similarity, antonym, anti-collapse and groups. Similarity holds the space together; no anchor.
- **Optional extra repulsion between verb-linked words**, nuclear-style (short range), to prevent collapse.

**Stop rule for one verb.**
- Repeat the force rounds until the cone is small enough:
  - angular width ≤ θ_tol;
  - and (r_max − r_min) ≤ r_tol.
- Tolerances are looser for low-priority verbs.
- After each round, check the similarity score (§4).

**Relaxation when similarity drops.**
- **Trigger:** the score falls more than X% below its pre-verb value.
- **Relaxation operation:** add 2 dimensions, and/or raise the sparsity pressure (inter-group repulsion).
- **Limits:**
  - at most **3 relaxations** for high-priority verbs;
  - fewer for low priority: 3, 2 or 1 by priority tier.
- **If the verb still can't reach tolerance:** note it, revert to the pre-verb state, and move on.

**Batched mode.**
- Optimise **Q verbs at once**, chosen from adjacent priorities.
- Each keeps its own cone and tolerance; each one stops when it's done, or is noted and dropped.
- Run as an ablation against Q=1.
- **[interpretation]** Q ∈ {1, 4, 8}.

**Verb order:** highest priority first.

## 6. Evaluation (point 11)

- **Splits:** random_stratified and **by_x** (generalisation to words never seen in training). Dev selects settings, test is read once.
- **Verb metrics** (point prediction only, since there's no multi-map):
  - **point R@1, R@10:** rank the words by distance to x + v⃗ and check where y lands;
  - **mean rank of y;**
  - **wrong words nearer than y:** how many words sit closer to the predicted point than y does. This is the error rate you asked about.
- **Noun metrics:** the top-K satisfaction score (§4) before and after the verbs, which shows how much the verbs cost the nouns.
- **Controls:**
  - **no verb force:** the noun space only, with verb vectors fit afterwards;
  - **shuffled verb labels:** same pipeline.
- **Final comparison** against embedding_v1 on total priority-weighted error, the knowledge engine's agreed objective.

## 7. Knobs

| Knob | Default |
|---|---|
| D | 28 (D14 dropped) |
| Force scales | similarity 1, antonym a₀, anti-collapse c, group-repulsion scale |
| Antonym kind-2 weight | 0.5 |
| θ_tol, r_tol | by priority: 10–20°, 0.1–0.2 × the median step |
| Similarity-drop trigger X | 2% |
| Relaxations | 3 / 2 / 1 by priority tier |
| Dimensions per relaxation | 2 |
| Q (batch size) | 1, 4, 8 |
| Withheld edges, seeds | 15%, 3 seeds for the finalists |

**Grid:** 2 splits × Q ∈ {1, 4, 8}, plus 2 controls per split, with 3 seeds only for the finalists. The force scales get a short sweep in stage A only.

## 8. What changes from v4.3

**Removed:**
- target distances; γ; the anchor force; mover subsets;
- the keep force, the drift test, the null test and the similarity-rise test;
- multi-map metrics (sector, round trip, in_cone);
- starting from the v1 spectral layout; D14.

**Added:**
- nuclear-like similarity attraction, gravity-like antonym repulsion, mass-weighted group repulsion;
- tolerance-merge levels;
- top-K satisfaction scoring;
- cone-width stopping with up to 3 relaxations;
- batched Q verbs;
- the "wrong words nearer than y" error rate.

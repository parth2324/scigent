# Knowledge engine: reference for a Cognee-like engine in scigent

Audience: the scigent maintainer and the agents who will design and build a knowledge engine. Last updated 2026-12-22. Starting context for the dedicated knowledge-engine thread.

Sources:
- **Cognee:** topoteretes/cognee docs and repo, fetched 2026-12-22 (URLs in §5).
- **TARA's previous integration:** `TARA_v2/tara/state/cognee*.py`, `tara/bio_tools/kg_search.py`, `kg_curate.py`, `tara/state/ontology.yaml`, `curate_review.py`, `graph_audit.py`. The scigent port removed these, keeping only findings + pgvector embeddings.

---

## 1. Cognee in one page

**What it is:** an Apache-2.0 "agent memory SDK", v1.6.12 or later, Python 3.10–3.14, very active (34k stars). Its API recently moved to **`remember` / `recall` / `improve` / `forget`**. The older `add` / `cognify` / `search` are "legacy" but still describe the internal stages; `memify` is deprecated.

**Data model:**
- **DataPoint:** a Pydantic model whose fields map to nodes, with edges for DataPoint-typed fields.
  - Per-field `Embeddable()` creates one vector collection per `Class_field` (e.g. `DocumentChunk_text`, `Entity_name`).
  - **The same UUID is the graph node id, the vector row id and the relational id.** Vector hits resolve to nodes with no lookup.
  - `Dedup()` / `identity_fields` give a deterministic UUID5. Re-adding upserts.
- **Provenance** is stamped by the pipeline (source pipeline/task/user/content hash), plus `importance_weight` and `feedback_weight`.
- **Built-in types:** Document, DocumentChunk, TextSummary, Entity, EntityType, NodeSet. Datasets are the isolation unit.

**Pipeline (`remember` = add + cognify + improve):**
1. **add:** loaders by extension (text, PDF, code, CSV via dlt, images via vision, audio via Whisper, docs via Unstructured). Content-hash dedup per dataset.
2. **cognify pass 1 (no LLM):** chunk → index the chunks, which are searchable immediately.
3. **cognify pass 2:** **one LLM call per chunk** to extract `{nodes: name/type/description, edges: source/target/relationship_name}`. Relations are free-text verb phrases, and the schema emerges from the data. A summary per chunk is derived from the extraction by default (no extra LLM call). Then embed the indexed fields and write graph + vectors.
4. **improve:** session-to-graph bridging, entity consolidation, conflict review (LLM calls). It's on by default in `remember`.

**Retrieval:** vector seeds → graph expansion → LLM answer.
- `GRAPH_COMPLETION`: seeds from every indexed collection, 1-hop projection, triplets scored by summed distances × importance, top_k triplets rendered as "Nodes / Connections" for the LLM.
- `HYBRID_COMPLETION` (the `recall` default): RRF over chunks + summaries, plus an entity lane and edge-derived facts.
- Also: `CHUNKS`, `SUMMARIES`, `CHUNKS_LEXICAL` (BM25), `TEMPORAL`, `CODE`, CoT/decomposition variants, `CYPHER` (opt-in).
- `recall()` routes queries with **regex rules**, not an LLM.

**Storage:**
- Three layers (relational / vector / graph), with defaults SQLite + LanceDB + Ladybug (a Kuzu fork).
- **All-Postgres works**: pgvector with `halfvec`, an HNSW cosine index per collection, 16 hash partitions. But **Cognee's Postgres *graph* store is labelled a demo**: no Cypher, advisory-lock write serialisation. The production Postgres graph adapter is commercial.
- The "production shape" per the docs is Postgres + pgvector + Neo4j.

**Known weaknesses:**
- Entity dedup is exact normalised name only, so `NYC` ≠ `New York City`.
- A schema change requires empty + re-add + re-cognify.
- Cost scales at one LLM call per chunk, plus improve calls.
- Embedded backends are single-process.
- The API has churned heavily (memify and triplet embeddings were removed).
- Many open issues, including flaky "runs never finish" telemetry reports.

## 2. How TARA used Cognee (what we learned the hard way)

| TARA module (`tara/state/…`) | What it did | Lesson |
|---|---|---|
| `cognee_ingest.py` | One ingestion unit **per turn** (user msg + thinking + tool calls + output), read from the `messages` table, not compressed summaries | The unit is the turn, so provenance back to session/turn is natural |
| `cognee_ontology.py` + `ontology.yaml` | A **typed ontology** (a curated Biolink slice). Deterministic row→node mappers. Claims minted as HYPOTHESIS, with epistemic status derived later | Typed backbone + LLM-extracted semantics on top |
| `cognee_models.py` | DataPoint subclasses. **Only the single text field is embedded**; trust/provenance are structured fields. A hub-free `SemanticEntity` (category as an attribute), because Cognee's Entity→EntityType `is_a` hub collapses graph distance | Avoid type hubs; embed only text |
| `cognee_graph_extract.py` | **Forked** Cognee's `extract_graph_from_data` (1.2.1) to filter extracted nodes through the ontology; misfits went to a review queue | Cognee's extraction hooks weren't enough, so they forked it. A sign to own this stage |
| `cognee.py` | Full build: prune → add (one item per turn) → cognify. Best-effort, never raises | The full rebuild was O(corpus) every run |
| `cognee_reconcile.py` + `graph_audit.py` | **Incremental reconcile**: diff the deterministic backbone (Session/Turn/Delta/Claim/Experiment/Artifact/Error) against an audit table; idempotent MERGE of deltas + soft delete; LLM cognify only for new transcript content | Two layers: a cheap deterministic backbone synced often, expensive LLM semantics synced periodically |
| `cognee_triplets.py` | Verbalised semantic edges as `(head, relation, tail)` text in a `Triplet_text` collection, so pattern queries hit **edges** | Edge embeddings matter for "link between X and Y" queries. (Cognee later removed its own triplet embeddings) |
| `cognee_embed.py` | Embedding primitive over the graph's vector store | Kept in the scigent port |
| `cognee_query.py` + `bio_tools/kg_search.py` | Agent tools `kg_vector_search` (NL → nodes), `kg_edge_search` (NL → relations), `kg_graph_search` (neighbourhood / N-hop), provenance walk (node → Sessions that discussed it). Pattern: **vector anchor, then graph traverse** | The agent composes cheap primitives rather than calling one black-box "answer" |
| `kg_curate.py` + `curate_review.py` | Agent **proposes** create/merge/soft-delete/gloss edits; **a human approves** before anything mutates. Approved edits stored durably (synonym table + audit) and reproduced on rebuild | Human-in-the-loop curation; merges fix alias dedup |
| `cognee_cost.py`, `cognee_logging.py` | Exact per-build LLM + embedding cost capture; quarantining Cognee's global logging side effects | Wrapping a third-party engine costs effort in cost tracking and log hygiene |

**Net:** TARA ended up owning the ontology, extraction filtering, reconcile, triplets, curation and query layers itself, and used Cognee mainly for storage engines + the extraction LLM call + chunking.

## 3. What scigent has today

- Postgres + **pgvector** (kept): findings store (`user_findings`, `search_findings`) and semantic session recall (`state/cognee_embed.py`, `cognee_models.py` embedding parts).
- **Gone:** the cognee dependency, the ontology, kg_curate/kg_search, triplets, reconcile, graph audit, curate review/labels.
- Relevant neighbours:
  - transcripts in `messages`;
  - research brief/memo/ledger (structured facts and claims);
  - delegation trees;
  - the SDK `SessionStore` option (CLI transcripts could be mirrored into Postgres; see `scigent_sessions_delegation_plan.md` §3.0);
  - Postgres as a KV store.

## 3b. Working direction (user, 2026-12-22)

**Postgres is the durable source of truth; we build our own derived traversal index for fast reads.** The workload is mostly search-oriented, with occasional heavier restructuring ops.

- **Postgres holds:**
  - nodes, edges, aliases/redirects, provenance;
  - pgvector embeddings plus full-text (lexical) search;
  - an ops log for restructuring, versioned and reversible;
  - a change feed (outbox sequence plus LISTEN/NOTIFY).
- **Traversal index:** in the core process, scoped per project/user, budgeted by the capacity manager.
  - CSR adjacency: node → int, offsets + neighbour / edge-type / weight arrays.
  - A delta overlay for recent writes, with periodic compaction.
  - Tagged with the last applied change sequence, and persisted as an mmap snapshot for fast startup.
  - Rebuildable from Postgres at any time.
- **Search path:**
  1. Hybrid seeds: ANN + lexical.
  2. In-memory expansion: typed filters, degree caps, scoring.
  3. One batched hydrate query to Postgres.

  Reads are eventually consistent by default, with an optional wait-for-seq for read-your-writes.
- **Restructuring ops** (merge / split / re-type / consolidate / re-extract):
  - Each runs as a Postgres transaction plus an ops-log entry.
  - Merges leave redirects so old ids still resolve.
  - Small ops apply incrementally. Large batch ops build a new snapshot off to the side and swap it in atomically (double-buffer), so search is never blocked.
- **Implementation language:** Python + numpy first, with vectorized frontier expansion. Move the hot loop to Rust only if profiling demands it.

## 3c. Requirements (user, 2026-12-22): authoritative

- **Operations:** `add`, `update`, `delete`, implemented in that order.
  - update = a new version; the old one stays reachable for provenance and history.
  - delete = tombstone + index removal; hard purge later.
- **Inputs (via add):**
  - (a) **structured items**: typed facts, claims and guidance records, with explicit links, authored by agents or users;
  - (b) **agent-session learnings**, distilled from scigent's own sessions and delegations (decisions, fixes, pitfalls, outcomes) by a background LLM distillation step.
  - **No raw-text / per-chunk LLM extraction pipeline**, unlike Cognee's cognify.
- **Use case 1: projection.** Given a user query, project it onto the engine:
  1. hybrid seeds;
  2. in-memory graph expansion;
  3. return structured items with provenance + the reaching path, and **two scores**:
     - **relevance** (match to the query or context: similarity, graph distance, edge types);
     - **belief** (trust in the item: source trust, corroboration, contradiction, recency/decay, verification);
     - plus a combined rank.
- **Use case 2: guidance injection** into LLM code-dev and solution-thinking sessions. **Async, thread-based, zero throttling:**
  1. Session events (user message, tool call, files touched, turn end, delegation result) are enqueued at no cost.
  2. Background worker threads project the context and **stage** ranked guidance in a per-session buffer, deduplicated against guidance already delivered. Speculative prefetch is allowed (e.g. project the files a turn is touching).
  3. Hooks (`UserPromptSubmit` additionalContext, `PreToolUse`) only **drain what is already staged, never waiting**, within a token budget and above a threshold. Anything not ready waits for the next hook.
  4. Projection is never on the agent's critical path.

  **Revision (user, 2026-12-22): a "smart buffer, check first", not pure zero-throttling.**
  - Each session has a guidance buffer: a warm working set.
  - Hooks CHECK THE BUFFER FIRST (in-memory, near-free) and inject on a hit.
  - On a miss or stale entry, a configurable **miss policy** chooses between: a bounded sync projection (N ms budget), an async fill for the next hook, or both.
  - Background workers keep the buffer warm via event-driven prefetch.
  - Everything is a pluggable, tunable policy to experiment with:
    - **load:** what to prefetch (topic/brief, files touched, persona domain, recent tools, children's results);
    - **keep:** LRU, relevance decay over turns, TTL, pin high-belief items, token/item caps;
    - **suppress:** no re-injection of already-delivered items, per-item cool-down;
    - **staleness:** invalidate on the engine change sequence;
    - **injection:** relevance/belief thresholds, per-hook token budget, ordering.
  - Built-in metrics for comparing policies: hit rate, check latency, miss fallbacks, items injected, items injected but unused.

  Workers and the traversal index live in the core process. Delivery reuses the persistent-session per-turn context path and the PreToolUse hooks (`scigent_sessions_delegation_plan.md` §3.1, `scigent_spikes.md` S1c).

## 3d. Scoring: what to reuse from TARA's findings store and recall (user: "fairly mature")

**Findings/facts reranker** (`tara/memory/retrieval.py`):
1. Postgres FTS OR-token candidates, over-fetched 3×k.
2. Normalise `ts_rank` within the pool (best = 1.0).
3. relevance = `0.6·fts_norm + 0.4·jaccard(query, title∪body∪entities)`.
4. score = relevance · confidence (NULL → 0.5) · recency decay, where decay = `0.5^(age/half-life)` (facts 30 d, findings 90 d).
5. Bounded-heap top-k.
6. Dedup: blake2b-16 content hash over normalised title + entities, `UNIQUE(project, hash)` + `INSERT … ON CONFLICT DO NOTHING`.

**Session recall, hybrid "score-gap RRF"** (`tara/state/db.py` `search_sessions`, constants at ~640–662):
- **Channels:** lexical (FTS, calling thread) ∥ semantic (embed + pgvector cosine KNN, background thread).
- **Sentence-level vectors:** KNN over-fetches 5× and collapses to the best sentence per item.
- **Cosine calibration:** `q = clip((cos−0.30)/(0.85−0.30))`, band for text-embedding-3-small.
- **Score-gap rank:** `e = 1 + 60·(1−s)`.
- **Max-fusion:** `max(0.45/(60+e_lex), 0.55/(60+e_sem))`. Max, not sum, so items matching both channels mediocrely don't bury strong single-channel hits.
- **Degrades:** lexical-only with no pgvector or no key; embed status sentinel + backfill.
- **Scope:** a denormalised scope column on vector rows; HNSW `iterative_scan` with filters.

**Mapping to the engine's two scores:**
- **relevance** = score-gap-RRF max-fusion of lexical (pool-normalised ts_rank + Jaccard) and semantic (calibrated cosine, best sentence per item), + a graph-proximity term (decay per hop) for traversal-reached items.
- **belief** = confidence (neutral 0.5 default) × recency decay with a half-life per item type, later + corroboration/contradiction.
- **combined rank** = relevance × belief (TARA's multiplicative form), with the two scores reported separately.

**DECISION (user, 2026-12-22): no neural embeddings of full items.** Use a **deterministic, order-sensitive, local-vocabulary representation**: HRR / vector symbolic architecture (the "holographic" path TARA's reranker docstring references from Hermes).
- **Hypervectors:** each canonical vocab term → a fixed random hypervector (4k–10k bits, binary or bipolar), seeded by a hash of the term's canonical id. Deterministic and reproducible.
- **Order and structure via binding:**
  - sequences: positional permutation/rotation + bundling (with local n-gram binding);
  - structured items: role–filler binding, `bind(SUBJECT,s) ⊕ bind(RELATION,r) ⊕ bind(OBJECT,o) ⊕ bind(CONTEXT,c) …`. This is role-sensitive and supports unbinding for compositional queries.
- **Vocabulary:** canonical term ids (normalise + snowball stem) + alias/synonym table (paraphrase handling lives here) + a char-trigram fallback for OOV/typos.
- **Similarity:** Hamming / bit agreement (random baseline ≈ 0.5, so the calibration band is [0.5, 1]). popcount in the in-memory index; Postgres storage as pgvector `bit` (Hamming), optional `sparsevec` for hashed n-grams.
- **Relevance:** score-gap-RRF max-fusion of lexical (FTS + Jaccard) and VSA similarity, + graph proximity. Belief is unchanged.
- **Consequences:** no embeddings provider, key or cost. Vectors are rebuildable from Postgres. Quality depends on vocabulary/alias curation, which fits structured inputs and the update/restructure ops. No learned paraphrase semantics beyond aliases, stems and shared roles.

**REFINEMENT (user, 2026-12-22): a constructed semantic space, not a random VSA.**

The VSA problem: random hypervectors are quasi-orthogonal, so there is no semantic geometry or directions (similarity comes only from shared symbols). It is a numeric encoding, not an embedding space.

Direction: **build a proper space by construction.**
1. Minimal independent primitive nouns are orthonormal basis vectors.
2. Verbs/relations are direction vectors (or operators).
3. Other nouns are placed by composition from already-placed ones: an assertion (x, r, n) constrains x ≈ n ± r; with several assertions, least squares.
4. Repeat iteratively. A periodic global joint re-solve (a restructuring op, built off to the side and atomically swapped) removes insertion-order dependence.

Properties:
- This is the deterministic, constructive analogue of KG embeddings (TransE: h + r ≈ t).
- Asymmetry/order comes for free.
- Queries can follow directions (h + r → nearest t), giving analogy and inference.
- **The least-squares residual is a geometric contradiction signal that feeds belief.**
- Unconstrained nouns become new primitives (a new axis) or uncertain placements.

Known limits and remedies:
- 1-to-N relations: relation-specific projections (TransH/TransR-style) or rotations (RotatE).
- Symmetric relations: rotations/reflections.
- Hierarchy (`is_a`): containment/region (box) placement instead of a direction.
- Dimension growth: sparse vectors + periodic re-basing/compaction.

Channels:
- lexical (FTS + Jaccard)
- constructed-space semantic similarity / direction-following
- graph proximity
- the hash/VSA identity vector, kept only for not-yet-placed vocab terms

**TYPED GEOMETRY (user critique, 2026-12-22). This supersedes "verbs as direction vectors".**

Problems with pure translation:
- (1) many predicates take ONE noun (properties, intransitive verbs: "is toxic", "barks", "hangs"), so there is no second noun to point at;
- (2) "noun − verb" is meaningless, because mixing nouns and verbs as addable vectors is incoherent.

Fix: only nouns live in the space; verbs act on it.

| Kind | Examples | Representation | Rule |
|---|---|---|---|
| individuals | aspirin, a specific run | **points** in entity space | placed from constraints |
| concepts / abstractions | animal, enzyme, kinase inhibitor | **regions** (boxes/cones) | contain their members |
| unary predicates (1 noun) | toxic, barks, hangs | **regions** | P(x) ⇔ x ∈ region(P) |
| binary relations (2 nouns) | inhibits, part_of, causes | **operators/maps** on entity space (not vectors in it) | R(x) lands on/inside y; reverse via inverse/pseudo-inverse |

Consequences:
- Genus + differentia = **intersection**: dog ∈ region(animal) ∩ region(barks) (box embeddings: Query2Box, BoxE).
- Queries APPLY operators, never subtract.
- Asymmetry/order: operators are non-commutative.
- Contradictions = disjoint-region or incompatible-operator residuals → belief.
- Abstraction levels = nested regions; promotion = naming a coherent region.

Still deterministic and constructive:
- regions fitted from members (bounding/ellipsoid);
- operators = closed-form least-squares linear maps from known (subject, object) pairs;
- points solved from combined constraints;
- the joint re-solve stays the restructuring op.

**LAYERING (user, 2026-12-22): the dictionary is the first step, but the space must generalise to higher ABSTRACTIONS.**
- **Level 0, dictionary:**
  - base axes = a small primitive set (NSM's ~65 semantic primes, or a defining vocabulary such as Longman's ~2k);
  - words placed from definitions in genus + differentia form ("dog = animal that barks" → the genus region shifted along differentia relation directions);
  - circular definitions resolved by the joint re-solve;
  - sources: WordNet (glosses + hypernyms), Wiktionary, open defining vocabularies, all deterministic and offline.
- **Levels 1…n, abstractions:**
  - concepts = REGIONS (box/cone) containing their instances; generalisation = the minimal covering region, specialisation = a sub-region;
  - consistent shared offsets across many items become named DERIVED RELATIONS;
  - coherent, frequently used abstractions are PROMOTED (chunked) into named concepts with their own vectors, which act as primitives for the next level;
  - periodic RE-BASING expresses detail relative to promoted concepts, keeping dimension bounded (a restructuring op, atomic swap).
- **Domain items** are placed on top at the level of their terms.
- **Abbreviations/acronyms** = alias entries in the vocabulary layer.

**Note: WordNet has NO embedding space.** It is symbolic: synsets, glosses, typed relations (hypernym/hyponym, meronym, antonym, entailment), ~117k synsets, permissive licence, offline via nltk or data files. It supplies STRUCTURE (genus via is-a, differentia via glosses, synonyms via synsets). The geometry is OURS to construct.

Optional yardsticks, not sources of truth:
- learned WordNet embeddings (Poincaré/hyperbolic, Nickel & Kiela 2017; node2vec/path2vec), to compare hierarchy-distance fidelity; this also hints at hyperbolic geometry for is-a;
- pretrained static word vectors (GloVe/fastText), as a neighbour sanity check or optional initial placement guess.

User agreed (2026-12-22): WordNet as the level-0 starting skeleton.

**MATH = a LATER, HIGHER TIER (user, 2026-12-22).** Not part of the first build. Order:
1. WordNet level 0;
2. domain items;
3. abstraction levels;
4. later, a specialised maths tier.

Candidate maths resources (from memory; verify before use):
- **concept/glossary layer:** SMGloM (sTeX, WordNet-style maths glossary), OntoMathPRO (OWL maths ontology, EN/RU, Wikidata-linked), MathGloss (links mathlib / nLab / Wikidata terms), Wikidata + the MaRDI KG;
- **structure:** formal libraries (Lean 4 mathlib definition DAG + typeclass is-a hierarchy, Mizar MML, Metamath set.mm, Isabelle AFP);
- **symbol semantics:** OpenMath Content Dictionaries;
- **field taxonomy only:** MSC2020.

Maths fits the constructive approach well: real primitives (axioms), definitions in genus + differentia form, an exact definitional DAG.

**Next step: a prototype.** Level 0 from WordNet or a defining vocabulary for one domain's terms + 100–300 structured items + level-1 regions and derived relations. Additionally measure whether abstract queries retrieve members that are never named. ~100–300 structured items in one domain. Measure:
- (a) nearest-neighbour sanity;
- (b) hits@k for head + relation → tail;
- (c) whether residuals flag real contradictions.

**(Superseded) Open issue: embeddings provider.** TARA used OpenAI `text-embedding-3-small` (1536 dims). scigent is now Claude-subscription-only, and Claude has no embeddings API. Options:
- keep an OpenAI key for embeddings only; or
- a LOCAL embedding model (small BGE/E5-class on ONNX Runtime; verify win-arm64/mac/linux wheels).

The calibration band (0.30/0.85) and the vector width must be re-measured for the chosen model.

## 3e. Build order (user, 2026-12-22): dictionary first, embedding space LAST

**Focus first on a modern dictionary** as the vocabulary base. Recommended: **Open English WordNet** (the maintained successor of Princeton WordNet: yearly editions, CC-BY 4.0, same synset/relation model, newer vocabulary). Princeton 3.1 dates from 2011; Wiktionary/Kaikki extracts are more current but noisier.

**The constructed embedding space (§3d) is the FINAL stage.** Until then, relevance = lexical (FTS + Jaccard) + graph proximity.

Milestones:
- **M1:** item schema + Postgres tables + vocabulary with dictionary import + **add** + lexical projection (relevance + belief).
- **M2:** traversal index (CSR + overlay) + graph-proximity scoring.
- **M3:** **update/delete** + change feed + index sync.
- **M4:** guidance smart buffer + injection hooks.
- **M5:** background session-learning distillation.
- **M6:** constructed embedding space.

**User clarifications (2026-12-22):**
- **The engine is GLOBAL.** It is not partitioned per user/project; scope/context is a statement qualifier, not a partition.
- **"Modern dictionary" = the most commonly used words**, not exotic ones. Level 0 = a FREQUENCY-CUT CORE: top ~10–30k lemmas by usage frequency (e.g. `wordfreq` Zipf scores or subtitle-corpus lists), each with its most frequent senses from Open English WordNet. Rare words go through the alias / char-trigram path.
- **The schema depends on fact TOKENIZATION.** "I am Cole" can be atomic, or decomposed into `<ptr:speaker> —name→ "Cole"`, i.e. (subject pointer, key, value) with representations for both K and V.

Proposed statement model (adapted from Wikidata: claim + qualifiers + references + rank):
- `subject`: entity pointer, resolved at ingestion (deixis: "I" → speaker entity).
- `key`: a vocabulary term id (paraphrased keys match via aliases now, K-embeddings in M6).
- `value`: a literal OR an entity pointer. A pointer value = a relation edge, which unifies attributes and relations.
- `qualifiers`: valid_from/valid_to, context, condition…
- `kind`: state | event | guidance | …
- `provenance`: source (session/turn/agent/user) + the original `surface_form` ("I am Cole"). KEEP both forms; the decomposed one is canonical.
- `belief` inputs: confidence, corroborations, contradictions, recency.
- `version` / `tombstone`.

Same subject + key with a different value → contradiction-or-update signal. K/V vector slots are empty until M6.

**REVISION (user, 2026-12-22): `parent_ptr` instead of `subject`, i.e. a uniform NODE model.**

```
node: id, parent_ptr (containment), key (vocab id [+K vec in M6]),
      value (literal | ptr(node) [+V vec in M6]), kind (state|event|guidance|note|entity|context|…),
      provenance (source, surface_form), belief inputs, version/tombstone
```

- "I am Cole" = `{parent: <ptr:speaker>, key: name, value: "Cole", kind: state}`.
- **Qualifiers / conditions / contexts / sources = CHILD NODES**, to any depth (e.g. `{parent: <name node>, key: valid_from, value: 2024}`).
- Two edge types from one row: **parent_ptr** (containment tree) and a **ptr-valued value** (reference graph). The CSR index needs exactly these two adjacencies.
- Tombstoning a node cascades to its subtree (mirrors subagent stop cascade).
- Same parent + key, different value → contradiction/update signal.
- Global scope: users/sessions/projects are context nodes, not partitions.
- JSON-like shape: `add` can accept a small node tree in one call.

**ADD PIPELINE (user, 2026-12-22):** input → **tokenize** (word boundaries for now) → **project onto the current graph** (the same projection as user queries; embedding-space based eventually, lexical/structural until M6) → **parameter decision layer** (parent, key, value type, new vs merge vs update vs reference) → **add op**.
- The decision layer is OPEN (user: "tricky, depends on projection structure and quality").
- Make it pluggable from day one. Starter policies:
  - thresholded rules (strong parent+key match → update/attach; weak → create under nearest context; ambiguous → "uncertain");
  - an LLM adjudicator over the top-k candidates (async);
  - deferral as low-belief provisional nodes or a review queue (TARA kg_curate style).
- **The projection OUTPUT CONTRACT is the key design artifact** (shared by queries and add):
  - candidate nodes + relevance + belief + path;
  - **token alignment** (input token ↔ node/key/value);
  - **match type** (parent/context vs key vs value);
  - **coverage** (unmatched tokens → new nodes/literals).
- **Log every add** (tokens, projection snapshot, decision, later corrections) as the eval/training set for designing the real decision layer.
- M1 therefore = tokenizer + vocab mapping + projection + a simple pluggable decision policy + add.

**Remaining blockers before M1:**
1. the **structured-item schema** (types, fields/roles, links to items and vocabulary terms, belief inputs);
2. confirming the dictionary source;
3. scoping (reuse scigent's user/project partitioning?) and module placement (e.g. `scigent/knowledge/`).

## 3f. Embedding-space construction method (user, 2026-12-22): M6 design

1. **Dynamicity, ε-ball movements:**
   - Incremental updates minimise `E(x) + λ·Σ‖xᵢ − xᵢ_prev‖²` with a hard cap `‖Δxᵢ‖ ≤ ε`, so neighbourhoods stay stable for caches, the guidance buffer and indexes.
   - Larger re-solves are explicit, versioned restructuring ops (`space_version`).
2. **Extendibility, bit by bit:** vocabulary growth adds dimensions without invalidating existing coordinates (old vectors are 0 in new dims). Proposed hybrid code:
   - **coarse** = the group path in the threshold hierarchy (a prefix code; new groups/leaves add bits);
   - **fine** = real-valued coordinates within the group (where ε movements happen).
3. **Construction:**
   - (a) **Threshold grouping**, t ∈ [0,1] (0 = one group, 1 = singletons). Implement as hierarchical agglomerative clustering with t QUANTISED to fixed levels (e.g. 8). **Nestedness required** (groups at higher t inside groups at lower t). Groups = regions = abstraction levels (§3d).
   - (b) **Pairwise effect check:** for a, b in different groups at the same level, test where a−b and a+b land (match to a group first).
     - Loop ONLY over a fixed seed roster, to prevent blow-up.
     - Recurring offsets (a−b ≈ c−d) → **derived relation directions/operators**.
     - a+b needs a defined meaning; proposed: a composition test (which region the combination lands in / intersection of regions), consistent with genus ∩ differentia.
   - (c) **Final assignment:** use group info + web search + LLM/own judgement. Every judgement is **recorded in the ops log as a decision**, so the space rebuilds deterministically by replay (no re-querying).
   - **Objective (global error minimisation):** membership violations at each level + offset/operator consistency + judgement constraints + the ε stability term.
- **Resolved (user, 2026-12-22):** relevance = **WordNet + web evidence first, then LLM judgment as the overview/adjudication pass.**
  - Thresholds refine **dyadically**: T={0,1}, then midpoints inserted recursively.
  - Each supergroup split is its own optimisation evaluated against GLOBAL error.
  - Work proceeds in **high throughput, batch style**: WordNet is loaded once into arrays and similarity computed in vectorised bulk; web queries are deduplicated, cached and issued in batches; judgments are batched.
  - The lab started in `TARA_v2/ke_lab/` (workflow `ke-space-lab`).
- **Open (originally):** the INITIAL relevance measure for grouping, before positions exist. Proposed: WordNet structure (path/Wu–Palmer over hypernyms) + gloss overlap (deterministic, offline). Alternatives: corpus co-occurrence, or recorded LLM/web judgements.
- Other open parameters: seed roster size, number of t levels, ε, λ, and the meaning of a+b.

## 4. Design questions for the dedicated thread

1. **Build vs wrap.**
   - Wrap Cognee (pgvector + its demo Postgres graph, or + Neo4j), or
   - build a native engine on Postgres (nodes/edges tables + pgvector + recursive CTEs for traversal), reusing TARA's lessons?

   TARA's history argues for owning the extraction, reconcile and query layers.
2. **Graph store.** Notes on Postgres for traversal (2026-12-22):
   - `WITH RECURSIVE` is iterative BFS: each hop is an indexed join of the frontier against the edges table. There is no index-free adjacency.
   - Good for seeded 1–3-hop expansion with degree caps, which is exactly the Cognee/TARA retrieval pattern. Weak on hub fan-out, cycles (use PG14+ `CYCLE`/`SEARCH`), deep, weighted or all-paths queries, and graph algorithms.
   - Recommended shape: an edges table indexed on `(src, rel)` and `(dst, rel)`; app-side batched frontier expansion (one `src = ANY($frontier)` query per hop, with dedup and degree caps in Python) or a bounded CTE; heavy algorithms (consolidation, clustering, PageRank) offline in rustworkx/igraph.
   - Postgres-native alternatives: Apache AGE (Cypher; adds packaging work per OS), pgRouting (path algorithms), materialized adjacency.
   - A native graph DB is only warranted for deep, unbounded interactive path queries.

   Options:
   - Pure Postgres (tables + `WITH RECURSIVE`, maybe Apache AGE for Cypher), or
   - an embedded graph DB (Kuzu/Ladybug), or
   - Neo4j?

   A desktop app favours staying all-Postgres.
3. **Ingestion unit and sources:** turns (as in TARA), documents (scout/docling), memo/brief entries, delegation results, artifacts.
4. **Schema:** emergent (Cognee-style free-text relations) vs a typed ontology (TARA-style), vs typed backbone + emergent semantics.
5. **Dedup and aliasing:** exact name, embedding-similarity merge candidates, LLM adjudication, or human curation (TARA's `kg_curate`).
6. **Incrementality:** deterministic backbone reconcile vs LLM extraction cadence; provenance + soft delete.
7. **Retrieval surface:** agent tools (vector anchor → traverse, edge search, provenance) vs a single `recall()`; hybrid lexical + vector + graph.
8. **Cost:** extraction model choice (the subscription worker vs a cheap API model), chunk size, batching, and when to run (idle time, the capacity manager).
9. **Multi-tenancy:** per user / project / session scoping, matching scigent's existing partitioning.
10. **UI:** whether the Qt app gets a graph explorer, or retrieval stays agent-facing only.

## 5. Key Cognee URLs
- https://github.com/topoteretes/cognee
- https://docs.cognee.ai/core-concepts/architecture.md
- https://docs.cognee.ai/core-concepts/building-blocks/datapoints.md
- https://docs.cognee.ai/core-concepts/main-operations/remember.md
- https://docs.cognee.ai/core-concepts/main-operations/recall.md
- https://docs.cognee.ai/core-concepts/main-operations/legacy-operations/cognify.md
- https://docs.cognee.ai/core-concepts/main-operations/legacy-operations/search.md
- https://docs.cognee.ai/guides/store-configurations.md
- https://docs.cognee.ai/setup-configuration/graph-stores.md
- https://docs.cognee.ai/setup-configuration/vector-stores.md
- https://docs.cognee.ai/core-concepts/multi-user-mode/data-isolation-and-multi-tenancy.md

## Changelog
- 2026-12-22: initial version. Covers Cognee's docs/README as of v1.6.12 or later, and TARA's integration as of the pre-port tree.

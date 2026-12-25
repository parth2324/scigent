# Knowledge engine: M1 design (projection contract + node tables)

Status: **REVISION 2** (2026-12-22). This revision applies five critic reviews and three measured spikes (see [Evidence](#evidence)). Audience: the scigent maintainer and the implementing agents. It builds on `knowledge_engine_reference.md` §3b–§3e. The user decisions recorded there are authoritative and are not overturned here; where a finding pulls against one of them, the tension is recorded in §10.

M1 scope: tokenizer, vocabulary and dictionary import, projection (lexical, structural and SQL graph), a pluggable decision layer, and `add`. Update and delete land in M3 and the constructed embedding space in M6. The schema already holds the M3 columns. M6 storage will be added by an additive migration once its typed geometry is known (§3d), and that migration will not change the shape of `ke_node`.

---

## Revision log

Sources: SP = schema-perf, PS = projection-scoring, TD = tokenizer-dictionary, DA = decision-add, FIT = scigent-fit (critic reviews). DP = dictionary-pipeline, PG = postgres-features, SS = scoring-sim (spikes). B = blocker, M = major, m = minor, s = suggestion.

| # | Issue (sources) | Change | Status |
|---|---|---|---|
| 1 | `ke_change.seq` (bigserial) is not commit order, so consumers skip changes (SP-B, DA-M, FIT-M, PG) | One KE writer `pg_advisory_xact_lock` taken at the start of apply. Seqs are preallocated under the lock, so seq order is commit order. Consumers tolerate gaps (§7.3) | applied |
| 2 | Read-then-insert race: duplicate siblings and missed contradictions; retries are not idempotent (SP-B, DA-B, PS-M, FIT-m) | Add `value_hash` + `qual_hash` and the partial unique index `uq_ke_node_dedup`. Apply re-validates slots under the lock. `ke_add_log.idempotency_key` is UNIQUE and a replay returns Noop. A belief event is written at most once per (node, version, kind, corroborator) | applied |
| 3 | Circular insert order (`change_seq` ↔ `ke_change`); positional `new:N` refs (SP-B, DA-M, PG) | Preallocate node ids and change seqs with `nextval`. The self-FKs are `DEFERRABLE INITIALLY DEFERRED`. Producers use `"$label"` refs, which resolve to the item's **effective** node | applied |
| 4 | Belief changes are invisible to the change feed; summing events on every hydrate does not scale (SP-M, DA-M, FIT-s) | New narrow table `ke_node_belief` with decayed running sums, giving O(1) hydrate. Every belief event writes a `ke_change` row with `op='belief'` | applied |
| 5 | The structural channel has no access path; there are two tokenizers (SP-M, FIT-M, TD-M) | Add the posting table `ke_node_term(term_id, role, node_id)`. The Python tokenizer is the single source of truth: `norm_text` is persisted, and FTS runs over it | applied |
| 6 | FTS: stopwords, `surface_form` repeated on every node, no stemming, non-partial GIN (SP-M, PS-M, TD-m, PG) | `search_tsv` is built from `norm_text` (lemmatised, function words dropped). `surface_form` moves to `ke_statement`. The GIN index is partial. The tsquery drops tokens with zipf ≥ 6.0, and the match set is capped before ranking. Measured: 115 ms → 1.5–13.6 ms p50 | applied |
| 7 | `ke_add_log` growth and node→add lookup (SP-M) | `batch_id` is UNIQUE, with an index on `ke_change(batch_id)`. `result_nodes` is dropped. The projection is stored compactly, with lz4 if the server supports it | applied; retention open (Q-L) |
| 8 | Tombstone cascade, `parent_id` cycles, dangling refs, purge FKs (SP-M, DA-M) | Columns now: `tombstone_reason`, `merged_into`, plus ON DELETE policies. Behaviour specified for M3 (§2.7): `delete_subtree` change row, batched CYCLE-guarded tombstoning, reparent cycle guard | schema applied, behaviour M3 |
| 9 | pg_trgm is missing from the Unix desktop bundles (FIT-B, SP-M, PG) | The fuzzy tier is probe-gated (`_probe_pg_trgm`). The packaging fix (`make -C contrib/pg_trgm install` + selftests) is a separate ticket | applied; ticket open (Q-P) |
| 10 | The only `parent_id` index is partial, so FK checks and deletes seq-scan (PG: >10 min vs 8 s) | `idx_ke_node_parent_key` is **non-partial** | applied |
| 11 | NULL-parent conflict SQL seq-scans (PG: 33 ms vs 0.06 ms) | A single global root node. `parent_id` is NULL only on the root (`uq_ke_node_root`) | applied |
| 12 | `source` jsonb repeated on every node; no session index; no context-node mapping (SP-m, FIT-M) | New tables `ke_source` and `ke_statement`. `ke_node.ext_ref` (partial UNIQUE) maps scigent users and sessions to context nodes | applied |
| 13 | Free-text enums; `value_type` not tied to the value columns (SP-m, FIT-M) | `scigent/knowledge/vocab.py` Literals generate the CHECK SQL. A portable value-shape CHECK. `kind` stays open | applied |
| 14 | `pg_notify` fires per row; LISTEN goes through the pool (SP-m, PG) | One `pg_notify` per transaction, with payload = max seq. LISTEN runs on a dedicated psycopg connection | applied |
| 15 | `ke_node_vec`: an untyped `vector` cannot be indexed, and the M6 shape is unknown (SP-m, FIT-m, PG) | Dropped from M1 | applied |
| 16 | House conventions: bigserial, index names, sqlite round-trip, timestamps (SP-m, FIT-M ×2, PG) | Identity columns. `ke_term.id` is int4. Indexes named `idx_/uq_/ck_`. Hand-managed objects are created via `op.execute` and registered in `include_object_filter`. Bookkeeping timestamps are app-written RFC 3339 text | applied |
| 17 | No provisional state (SP-s, DA-M, FIT-m) | `status` live \| provisional \| superseded. Provisional nodes are excluded from default projection, dedup and injection | applied |
| 18 | relevance × belief lets belief decide (RRF spans only 2×) (PS-B, FIT-M, SS) | Three numbers: `quality` (absolute, used for thresholds), `rank_key` (SG-RRF), `score` (RRF rescaled to [0,1]). `combined = score × belief^λ`. Measured MRR 0.033 → 0.776 | applied (λ tuning open) |
| 19 | The graph term can never beat a seed (PS-B, SS) | Propagate in channel space, then fuse graph as its own channel. Per-edge-type factors, noisy-OR across distinct roles, damping by the degree of the node passed through | applied, unmeasured (sim measured the rescale only) |
| 20 | No value-equality or slot signal; conflicts are circular and cut at top-k (PS-B, DA-B) | `SlotHypothesis` / `SlotValue`, filled by a direct `(parent, key)` lookup independent of k. `value_canonical` is defined per type | applied |
| 21 | Multi-valued and temporal keys produce false conflicts (PS-M, DA-B) | `ke_key_schema(cardinality, temporal, half_life_days)`. Conflicts arise only for `one`. `unknown` → Defer | applied |
| 22 | Recency drives belief toward "false"; entities never decay (PS-M, SS) | Evidence decays toward the prior, `freshness` is reported separately, and half-life is set per key with a per-kind fallback. Measured: the "my theme" query moved from rank 1,167 to rank 1 | applied |
| 23 | Weak, uniform prior; replay and echo inflation (PS-M, DA-B) | `n0` and the default confidence depend on source kind. Corroboration counts once per source. Echo guard. `n_eff` and `n_sources` are reported | applied (numbers untuned) |
| 24 | Symmetric contradictions; a stale-but-confident value beats its correction (PS-M, SS) | Contradict weight = the other node's belief × trust ratio, and it can be withdrawn. Slot grouping in ranking. The producer's confidence is never lowered. Measured: stale-wins 4/4 → 0/4 | applied |
| 25 | Hub flooding; deixis seeds (PS-M, SS) | Via-degree damping, no expansion through degree > 50, context/root nodes not traversable at depth > 1. Deixis is a parent constraint plus a query term, not a scored seed | applied |
| 26 | Candidates lack provenance; contested facts are hidden (PS-M) | `Candidate.provenance`, timestamps, version, `contested_with`, `children_preview` | applied |
| 27 | Coverage has no score or role; implicit keys ("I am Cole") (PS-M, DA-M) | `TokenCoverage`. Text v0 = two named frame rules, otherwise a note + links (§6.4) | applied |
| 28 | Non-determinism: `now()`, budget, ties, trgm GUC (PS-M, SS: 28 ties in 11/32 queries) | `as_of`, `config_hash`, a full tiebreak order, `SET LOCAL` for the trgm threshold, no budget in add mode | applied |
| 29 | The add log is too thin for tuning or evaluation (PS-M, DA-M, DA-s) | Per-channel raw inputs, slots + margins, top-k + 10 near misses, alternatives, shadow plans, effects, versions, `config_hash` | applied; sampled `ke_projection_log` → M4 |
| 30 | `context: Mapping = {}` raises ValueError at import (PS-m, FIT-M) | `tuple[tuple[str,int],...] = ()` | applied |
| 31 | No SG-RRF weights; Alignment has no target (PS-m, PS-s) | Defaults table (§5.6); `Alignment.node_id` + roles | applied |
| 32 | Negation lost; contractions shredded (TD-B) | Contraction expansion, `func='neg'`, a `polarity` column included in `value_hash`. A polarity mismatch is a conflict | applied |
| 33 | Paths, identifiers, numbers and dates shredded, then fuzzy-matched (TD-B) | Ordered, versioned protected-span recognisers. Protected spans carry typed values and are never fuzzy-matched | applied |
| 34 | Proper nouns lowercased into dictionary words (Bill, US/us) (TD-M, DP) | `shape`, `sent_initial`, a `proper_candidate` penalty, and `case_sensitive` aliases | applied |
| 35 | No representation for multiword expressions (TD-M, DP) | `TermSpan` + phrase trie (max 5 tokens) over multi-token alias rows. OEWN MWE import deferred | partial (Q-M) |
| 36 | Term ids unstable across editions (TD-M) | `term_key` UNIQUE as the stable identity, `ke_dict_edition`, retire rather than delete | applied |
| 37 | Synonym aliases shadow core words (46% of them; "bed"→"fuck") (TD-M, DP) | Aliases map rare→core only. Core–core synonymy is a shared synset in `ke_term_sense`. Hypernym alias at 0.4 | applied |
| 38 | POS ambiguity; zipf is per string, not per POS (TD-M, DP) | `ke_term` is **lemma-level**. POS and senses live in `ke_term_sense` | applied |
| 39 | Ambiguous lookup order; over-stemming; trgm 0.3 too permissive (TD-M) | A single ranked candidate generation. No `stem` rows: inflection aliases are built at import. Fuzzy only if similarity ≥ 0.6, length ≥ 5, and not protected or proper | applied |
| 40 | Deixis is under-specified and not bound to provenance (TD-M, FIT-m, DA-B) | Deictic classes. Speaker and addressee come from `source.kind`. Unresolved → Defer, never root | applied |
| 41 | Parent hijack in a global graph (DA-B) | Policy invariants (§6.2), enforced by tests | applied |
| 42 | Incomplete action set; OOV keys not logged (DA-M, TD-M) | Explicit `CreateTerm`, `AddAlias`, `Reject`, `Noop`. CHECK: a node with a key has a term. Uncovered text never mints terms | applied |
| 43 | "No adequate parent" mixes containment with provenance (DA-M) | An "unfiled" context node per source, provisional. Root only for entity and context kinds | applied |
| 44 | Belief events are not version-scoped (DA-M) | `node_version`, `resolved_at`, `resolved_by_seq` | applied |
| 45 | Explicit-tree semantics are undefined (DA-m) | Producer fields are binding. `projection_mode='structural'` | applied |
| 46 | Frequency core built from wordfreq per string; no closed-class list (TD-M, DP) | Lemma frequency summed over inflections, cut after OEWN intersection, ~300-word curated closed-class override, frequency-only terms | applied |
| 47 | Dictionary import at runtime or in alembic; licences (FIT-M, TD-M, DP) | Offline build script → a deterministic seed `.tsv.gz` → COPY loader, outside alembic | applied; licence open (Q-W) |
| 48 | No kill switch; tool caching (FIT-M ×2) | `SCIGENT_KNOWLEDGE_ENGINE` defaults to off. `ke_*` manifests are `volatile`, in `_FORCED_VOLATILE_IMPLS`, and withdrawn in `_reload` | applied |
| 49 | Per-token alias round trips; thread-unsafe stemmer (FIT-m, SP-M) | One batched `= ANY` query per input (0.59 ms for 12 tokens) + a bounded LRU. No snowball on the M1 path | applied |
| 50 | A per-parent cap of 3 breaks entity-card queries (SS) | The cap applies only to graph-reached siblings under an unmatched parent | applied |
| 51 | M2/M4 seams: index memory budget; `additional_context` not populated (FIT-m) | Recorded in §9 and §10 | open (Q-I) |
| 52 | No golden fixtures (TD-s) | ~50-sentence golden corpus test (§3.5) | applied |

---

## 1. Concepts

| Concept | Meaning |
|---|---|
| **Term** | A vocabulary entry at **lemma level** (`term_key`, e.g. `name`). Its POS/senses live in `ke_term_sense`. Sources: frequency-cut core, closed-class list, frequency-only strings, or `derived` (explicit keys created by `CreateTerm`) |
| **Alias** | A normalised surface string → term (self, inflection, variant, abbreviation, curated, rare→core synonym, hypernym, typo) |
| **Node** | THE unit of knowledge: `(parent_ptr, key, value, kind)` + polarity + provenance (`source_id`, `statement_id`) + belief inputs + version + status |
| **Statement** | The original input text (`surface_form`), stored once per add, not once per node |
| **Slot** | `(parent_id, key_term_id)`. Siblings in the same slot are compared on value identity (`value_hash`, `qual_hash`) and key cardinality |
| **Containment / reference edge** | `parent_id` (a tree; NULL only on the global root) / `value_ptr` (a graph) |
| **Change feed** | `ke_change`: append-only, seq order = commit order. Covers node, belief, status, term and alias changes |
| **Add log** | Input, compact projection, features, decision, alternatives and effects for every add: eval and training data |

The engine is **global**: users, sessions and projects are context nodes (with `ext_ref`), not partitions.

## 2. Postgres tables

House rules (FIT, PG):
- One hand-written alembic revision with `down_revision = '9d4e2f6a7b13'`; `alembic/HEAD` is updated by the post-write hook.
- All tables are modeled in `scigent/state/models.py`, because the schema contract requires it. Models must build on sqlite: use `_JSONB` for jsonb, and keep the tsvector out of the model.
- The `search_tsv` column, its GIN index, the trgm index if `postgresql_ops` cannot model it, and the lz4 settings are created via `op.execute` and registered in `alembic_helpers.include_object_filter`.
- CHECK bodies come from Literals in `scigent/knowledge/vocab.py`, which imports nothing from `scigent.state`.
- Bookkeeping timestamps (`*_at`) are RFC 3339 UTC **text** written by the app, following the house convention. `value_time` is a data value (`timestamptz`, UTC-canonical).
- Index names: `idx_ke_<table>_<cols>`, `uq_…`, `ck_…`.

### 2.1 Dictionary

```sql
-- step 0 (probe-gated, see §8.4): CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public;

CREATE TABLE ke_dict_edition (
  edition          text PRIMARY KEY,        -- e.g. 'oewn2026-base.wf311.n20000.r1'
  oewn_release     text NOT NULL,           -- '2026'
  oewn_variant     text NOT NULL,           -- base | plus   (the XML header is identical for both)
  oewn_sha256      text NOT NULL,
  freq_source      text NOT NULL,           -- 'wordfreq 3.1.1 en/best' (+ data checksum)
  n_core           integer NOT NULL,        -- N lemmas
  zipf_cut         real NOT NULL,           -- 3.17 at N=20k
  rules_versions   jsonb NOT NULL,          -- lemmatizer, closed-class list, alias weight table, normaliser, unicodedata
  artifact_sha256  text NOT NULL,           -- the shipped seed .tsv.gz
  imported_at      text NOT NULL
);

CREATE TABLE ke_term (
  id               integer GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  term_key         text NOT NULL,           -- STABLE identity ('name'; 'derived:ic50'). Never seed M6/VSA from id.
  lemma            text NOT NULL,
  pos              text NOT NULL,           -- POS letters present in OEWN, e.g. 'nv'; 'x' = none (closed/freq/derived)
  func_class       text,                    -- det|prep|pron|aux|copula|neg|conj|quant; NULL = content word
  source           text NOT NULL,           -- core | closed | freq | derived
  zipf             real,                    -- LEMMA-level (10^zipf summed over inflected forms); NULL for derived
  edition_added    text REFERENCES ke_dict_edition(edition),
  edition_retired  text REFERENCES ke_dict_edition(edition),   -- dropped out of top-N: retired, never deleted
  created_by_seq   bigint,                  -- ke_change.seq for derived terms (reversible)
  created_at       text NOT NULL,
  CONSTRAINT uq_ke_term_term_key UNIQUE (term_key)
);

CREATE TABLE ke_term_sense (               -- ordered senses; "MFS" = rank 1 = first in OEWN file order (no tag counts in 2026)
  term_id    integer NOT NULL REFERENCES ke_term(id) ON DELETE CASCADE,
  pos        text NOT NULL,                -- n|v|a|r|s
  rank       smallint NOT NULL,            -- 1-based OEWN sense order (keep all; ~2.2/term)
  synset_id  text NOT NULL,                -- oewn-XXXXXXXX-n (not stable across editions)
  ili        text,                         -- cross-edition id; 'in' = unassigned → fall back to synset_id
  gloss      text,
  PRIMARY KEY (term_id, pos, rank)
);
CREATE INDEX idx_ke_term_sense_synset ON ke_term_sense (synset_id);   -- core–core synonymy = shared synset (join)

CREATE TABLE ke_alias (
  alias_norm      text NOT NULL,           -- normalised surface ("named", "colour", "machine learning")
  term_id         integer NOT NULL REFERENCES ke_term(id),
  kind            text NOT NULL,           -- self|inflection|variant|abbrev|curated|synonym|hypernym|typo
  weight          real NOT NULL,           -- from the versioned weight table (§8.3)
  case_sensitive  boolean NOT NULL DEFAULT false,   -- abbrev rows: match on original surface ("US" ≠ "us")
  surface         text,                    -- original-case surface for case_sensitive rows
  created_by_seq  bigint,
  PRIMARY KEY (alias_norm, term_id)
);
CREATE INDEX idx_ke_alias_term ON ke_alias (term_id);
CREATE INDEX idx_ke_alias_alias_norm_trgm ON ke_alias USING gin (alias_norm gin_trgm_ops);   -- only if pg_trgm present

CREATE TABLE ke_key_schema (               -- key semantics; missing row ⇒ cardinality 'unknown'
  term_id          integer PRIMARY KEY REFERENCES ke_term(id),
  cardinality      text NOT NULL,          -- one | many | unknown
  temporal         boolean NOT NULL DEFAULT false,  -- 'one' + temporal ⇒ succession, not contradiction
  value_type_hint  text,
  half_life_days   real,                   -- NULL = no decay (name, birth_date, is_a, alias)
  source           text NOT NULL           -- seed | curated
);
```

### 2.2 Provenance

```sql
CREATE TABLE ke_source (
  id          bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  source_key  bytea NOT NULL,              -- blake2b-16(kind, session_id, turn, agent, persona, user_id)
  kind        text NOT NULL,               -- user | agent | distiller | import | system
  session_id  text, turn integer, agent text, persona text, user_id text,
  extra       jsonb,                       -- e.g. projected_node_ids for distilled items (echo guard, §5.4)
  created_at  text NOT NULL,
  CONSTRAINT uq_ke_source_source_key UNIQUE (source_key)
);
CREATE INDEX idx_ke_source_session ON ke_source (session_id);   -- "everything learned from session X"

CREATE TABLE ke_statement (                -- surface_form stored ONCE per add; not in node FTS
  id                bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  source_id         bigint NOT NULL REFERENCES ke_source(id),
  batch_id          text NOT NULL,
  surface_form      text NOT NULL,
  tokenizer_version smallint NOT NULL,
  created_at        text NOT NULL
);
CREATE INDEX idx_ke_statement_batch ON ke_statement (batch_id);
```

Sources are get-or-create via `INSERT … ON CONFLICT DO NOTHING` + re-select, the same pattern as UserFindings.

### 2.3 Nodes

```sql
CREATE TABLE ke_node (
  id                bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,  -- BY DEFAULT: batches preallocate via nextval
  parent_id         bigint REFERENCES ke_node(id) DEFERRABLE INITIALLY DEFERRED,  -- NULL ONLY for the global root
  kind              text NOT NULL,         -- open vocabulary (entity|context|state|event|guidance|note|…), validated in Python
  status            text NOT NULL DEFAULT 'live',   -- live | provisional | superseded
  key_term_id       integer REFERENCES ke_term(id),
  key_text          text,                  -- key as authored
  value_type        text NOT NULL,         -- none|text|number|bool|time|ptr|json
  value_text        text,
  value_num         double precision,      -- number, and bool as 0/1
  value_time        timestamptz,           -- data value, UTC-canonical
  value_ptr         bigint REFERENCES ke_node(id) DEFERRABLE INITIALLY DEFERRED,
  value_json        jsonb,
  polarity          smallint NOT NULL DEFAULT 1,     -- 1 asserted | -1 negated ("X does not fix Y")
  value_hash        bytea NOT NULL,        -- blake2b-16(value_type, value_canonical, polarity)  §6.3
  qual_hash         bytea NOT NULL DEFAULT '\x'::bytea,  -- blake2b-16 of identity-bearing qualifier children; empty = none
  norm_text         text,                  -- tokenizer output for key+value (lemmas, MWE joined, protected verbatim,
                                           --   function words dropped); ptr nodes append the target's name
  tokenizer_version smallint NOT NULL,
  conflict_group    bigint,                -- id of the group's first member; NULL = none
  ext_ref           text,                  -- 'scigent:user:1', 'scigent:session:ab12…', 'ke:root', 'ke:unfiled:<source_key>'
  statement_id      bigint REFERENCES ke_statement(id),
  source_id         bigint NOT NULL REFERENCES ke_source(id),
  confidence        real,                  -- producer-asserted; NULL → per-source-kind default (§5.4); never lowered by policy
  version           integer NOT NULL DEFAULT 1,
  tombstoned_at     text,                  -- M3
  tombstone_reason  text,                  -- wrong|superseded|expired|merged|cascade (M3)
  merged_into       bigint REFERENCES ke_node(id),    -- M3 merge redirect
  created_at        text NOT NULL,
  updated_at        text NOT NULL,
  change_seq        bigint NOT NULL,       -- preallocated with its ke_change row; NOT indexed (sync reads ke_change)
  CONSTRAINT ck_ke_node_value_shape CHECK (            -- portable (sqlite-safe): exactly the typed column is set
    (value_type = 'ptr')  = (value_ptr  IS NOT NULL) AND
    (value_type = 'text') = (value_text IS NOT NULL) AND
    (value_type IN ('number','bool')) = (value_num IS NOT NULL) AND
    (value_type = 'time') = (value_time IS NOT NULL) AND
    (value_type = 'json') = (value_json IS NOT NULL)),
  CONSTRAINT ck_ke_node_key_has_term CHECK (key_text IS NULL OR key_term_id IS NOT NULL),
  CONSTRAINT ck_ke_node_polarity CHECK (polarity IN (1, -1))
  -- + ck_ke_node_status / ck_ke_node_value_type / ck_ke_node_tombstone_reason generated from vocab.py Literals
);
CREATE UNIQUE INDEX uq_ke_node_root       ON ke_node ((parent_id IS NULL)) WHERE parent_id IS NULL;   -- one root
CREATE INDEX idx_ke_node_parent_key       ON ke_node (parent_id, key_term_id);   -- NOT partial: FK RI checks, purge, children
CREATE INDEX idx_ke_node_value_ptr        ON ke_node (value_ptr) WHERE value_ptr IS NOT NULL;   -- backrefs (fine as partial)
CREATE UNIQUE INDEX uq_ke_node_dedup      ON ke_node (parent_id, key_term_id, value_hash, qual_hash)
  WHERE tombstoned_at IS NULL AND status = 'live' AND key_term_id IS NOT NULL;   -- race backstop
CREATE UNIQUE INDEX uq_ke_node_ext_ref    ON ke_node (ext_ref) WHERE ext_ref IS NOT NULL;
CREATE INDEX idx_ke_node_review           ON ke_node (created_at) WHERE status = 'provisional' AND tombstoned_at IS NULL;
CREATE INDEX idx_ke_node_conflict_group   ON ke_node (conflict_group) WHERE conflict_group IS NOT NULL;
CREATE INDEX idx_ke_node_source           ON ke_node (source_id);
CREATE INDEX idx_ke_node_statement        ON ke_node (statement_id);
CREATE INDEX idx_ke_node_kind             ON ke_node (kind) WHERE tombstoned_at IS NULL;
-- hand-managed (op.execute; not modeled; filtered by include_object_filter by name):
ALTER TABLE ke_node ADD COLUMN search_tsv tsvector
  GENERATED ALWAYS AS (to_tsvector('simple', coalesce(norm_text, ''))) STORED;
CREATE INDEX idx_ke_node_search_tsv ON ke_node USING gin (search_tsv) WHERE tombstoned_at IS NULL;

CREATE TABLE ke_node_term (                -- term→node postings: structural channel, weighted overlap, M2 bipartite
  term_id  integer NOT NULL REFERENCES ke_term(id),
  role     smallint NOT NULL,              -- 1 key | 2 value | 3 value_ref (ptr target's name terms)
  node_id  bigint NOT NULL REFERENCES ke_node(id) ON DELETE CASCADE,
  weight   real NOT NULL,                  -- token weight × match score at add time
  PRIMARY KEY (term_id, role, node_id)
);
CREATE INDEX idx_ke_node_term_node ON ke_node_term (node_id);
```

Why `simple` over `norm_text`: the Python tokenizer has already lemmatised the text, joined MWEs and dropped function words, so FTS and the structural channel see the same token set (PG: `'simple'` over raw text never matched `named`→`name`). The global root has `ext_ref='ke:root'` and `kind='context'`. Conflict SQL is therefore always `parent_id = $1 AND key_term_id = $2` (0.06 ms p50).

### 2.4 Belief

```sql
CREATE TABLE ke_node_belief (              -- narrow, HOT-friendly aggregate; one row per node, upserted with each event
  node_id          bigint PRIMARY KEY REFERENCES ke_node(id) ON DELETE CASCADE,
  support_d        real NOT NULL DEFAULT 0,   -- exponentially decayed Σ support weights, as of decayed_at
  against_d        real NOT NULL DEFAULT 0,
  decayed_at       text NOT NULL,
  half_life_days   real,                      -- resolved at write from ke_key_schema → kind default; NULL = none
  n_events         integer NOT NULL DEFAULT 0,
  n_sources        integer NOT NULL DEFAULT 0,
  last_support_at  text,
  verified         boolean NOT NULL DEFAULT false,
  change_seq       bigint NOT NULL
);

CREATE TABLE ke_belief_event (             -- audit/replay only; hydrate never aggregates it
  id               bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  node_id          bigint NOT NULL REFERENCES ke_node(id) ON DELETE CASCADE,
  node_version     integer NOT NULL,       -- events apply to this version only (value change ⇒ no carry-over)
  kind             text NOT NULL,          -- corroborate | contradict | verify | refute
  weight           real NOT NULL,
  source_id        bigint NOT NULL REFERENCES ke_source(id),
  corroborator_key bytea NOT NULL,         -- blake2b-16(source.kind, session_id, agent): one event per session/agent
  other_node       bigint REFERENCES ke_node(id) ON DELETE SET NULL,
  conflict_group   bigint,
  resolved_at      text,                   -- M3 conflict resolution withdraws contradict events
  resolved_by_seq  bigint,
  add_log_id       bigint,
  change_seq       bigint NOT NULL,
  at               text NOT NULL,
  CONSTRAINT uq_ke_belief_event_once UNIQUE (node_id, node_version, kind, corroborator_key)
);
CREATE INDEX idx_ke_belief_event_node_at ON ke_belief_event (node_id, at);
CREATE INDEX idx_ke_belief_event_other   ON ke_belief_event (other_node) WHERE other_node IS NOT NULL;
```

### 2.5 History, change feed, add log

```sql
CREATE TABLE ke_node_version (             -- M3 update writes the previous row here; empty in M1
  node_id    bigint NOT NULL REFERENCES ke_node(id) ON DELETE CASCADE,
  version    integer NOT NULL,
  snapshot   jsonb NOT NULL,
  change_seq bigint NOT NULL,
  PRIMARY KEY (node_id, version)
);

CREATE TABLE ke_change (
  seq          bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,  -- allocated under the writer lock ⇒ commit order
  entity_kind  text NOT NULL,              -- node | belief | term | alias | key_schema
  entity_id    bigint NOT NULL,
  op           text NOT NULL,              -- add|update|delete|delete_subtree|restructure|belief|status|term|alias
  batch_id     text,
  add_log_id   bigint,
  reason       text,                       -- M3: correction|supersede|expire|merge|user_edit
  actor        jsonb,
  at           text NOT NULL
);
CREATE INDEX idx_ke_change_batch  ON ke_change (batch_id);
CREATE INDEX idx_ke_change_entity ON ke_change (entity_kind, entity_id, seq);
-- no trigger: apply calls pg_notify('ke_change', max_seq::text) once per transaction (§7.3)

CREATE TABLE ke_add_log (
  id                bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  batch_id          text NOT NULL,
  idempotency_key   bytea NOT NULL,        -- producer-supplied or blake2b-16(normalised input + source identity)
  source_id         bigint NOT NULL REFERENCES ke_source(id),
  as_of             text NOT NULL,
  index_seq         bigint,
  dict_edition      text NOT NULL,
  tokenizer_version smallint NOT NULL,
  policy_name       text NOT NULL,
  policy_version    text NOT NULL,
  config_hash       text NOT NULL,         -- hash of effective scoring + policy config (experiment key)
  projection_mode   text NOT NULL,         -- full | structural
  input             jsonb NOT NULL,        -- raw input + token spans
  projection        jsonb NOT NULL,        -- COMPACT: ids, per-channel raw inputs, slots + margins, top-k + next 10, truncation
  features          jsonb NOT NULL,        -- the numbers the policy read
  decision          jsonb NOT NULL,        -- applied AddPlan
  alternatives      jsonb NOT NULL,        -- ranked runner-up plans (counterfactual eval)
  shadow_decisions  jsonb,                 -- plans of shadow policies (not applied)
  effects           jsonb NOT NULL,        -- [{action, node_id, version, belief_event_id, label}] + label→node map
  timings           jsonb NOT NULL,
  at                text NOT NULL,
  CONSTRAINT uq_ke_add_log_batch UNIQUE (batch_id),
  CONSTRAINT uq_ke_add_log_idempotency UNIQUE (idempotency_key)
);
-- op.execute, only if the server supports lz4 (probe): ALTER TABLE ke_add_log ALTER COLUMN projection SET COMPRESSION lz4;
```

Node → add: `ke_change(entity_kind='node', entity_id)` → `add_log_id`. Both are indexed, so the lookup is one hop.

### 2.6 Notes

- An entity is a node with `kind='entity'`, `value_type='none'`, and its name and attributes as child nodes. A note is a node with `kind='note'`, `value_type='text'`, and the statement's `norm_text`.
- Context nodes for scigent users, sessions and projects are got-or-created by `ext_ref` (`INSERT … ON CONFLICT DO NOTHING RETURNING`).
- `ke_node_vec` is removed. M6 adds its own table in an additive revision. Note for M6: an unsized `vector` cannot carry HNSW/IVFFlat.
- Measured write cost at 200k nodes with all indexes: about 5k rows/s batched, 0.8–1.0 ms for a single autocommit row (x64-on-ARM emulation, so treat these as lower bounds). This is ample for structured items and learnings. One add call = one transaction.

### 2.7 Reserved for M3 (columns exist now)

- **Tombstoning a subtree**: write one `ke_change(op='delete_subtree')` for the root. Postgres tombstones in chunks of about 5k rows per transaction using `WITH RECURSIVE … CYCLE id SET is_cycle USING path`. The index drops the subtree in memory.
- **Inbound `value_ptr` from live nodes**: keep the referrer and mark it as a broken reference; projection skips it.
- **Reparenting**: guarded by a recursive ancestor walk under the writer lock, so it cannot create a cycle.
- **Re-asserting a retracted fact**: if `tombstone_reason` is `wrong` or `superseded` and `value_hash` and `qual_hash` match, Defer and log `reassert_retracted`. If the reason is `expired` or `cascade`, create normally.
- **Hard purge**: `ke_node_version`, `ke_node_belief`, `ke_node_term` and `ke_belief_event` cascade, and `other_node` is set to NULL. Purge refuses while live inbound `value_ptr` references exist.

## 3. Tokenizer contract

One in-process Python module, `scigent/knowledge/tokenize.py`, is the only tokenizer. Its output (`norm_text`, term postings, `tokenizer_version`) is persisted on nodes, and Postgres never tokenizes a second time.

### 3.1 Pipeline (versioned as `tokenizer_version`)

1. **Normalise:** NFKC → map U+2019/U+2018 to `'` → unify dashes → strip zero-width characters. Diacritics are kept (import adds diacritic-free `variant` aliases). The original text is kept for `shape` and for case-sensitive aliases.
2. **Language guess** (ASCII ratio + closed-class hit rate). Non-English input skips dictionary lookup and stays lexical-only.
3. **Protected spans**, by ordered regex recognisers: url > email > path > version > datetime > quantity (number + unit, using a unit alias table) > number > code_ident (snake/camel/dotted) > alnum_symbol (`BRCA1`, `IL-6`) > flag (`-I`, `--no-verify`).
   - Each match is ONE span with `type` and a typed `value` (float, ISO datetime anchored to the source turn, (num, unit)).
   - Protected spans are never looked up in the dictionary and never fuzzy-matched.
   - Recall-only sub-tokens (camel/snake split) carry `parent_span` and weight 0.3.
4. **Contractions:** expand from a fixed table before splitting.
   - `n't→not`, `'m→be`, `'re→be`, `'ve→have`, `'ll→will`, `'d→would`.
   - `'s` → `be` after a pronoun or wh-word, otherwise possessive.
   - Apostrophe-less forms (`dont`, `cant`, `im`, `thats`, `didnt`, …) are expanded too.
5. **Word split** on Unicode word characters. A hyphenated form emits the joined form, the parts, and the compound as alternatives; the phrase trie resolves them.
6. **Lookup** (§3.3) → `TermMatch` candidates. Then the phrase trie: greedy longest match over multi-token `alias_norm` rows, up to 5 tokens, keeping component tokens as lower-ranked alternatives.
7. **Classify:** `func` class from the closed-class list; deixis class; `weight` (§5.6); `proper_candidate`.
8. **Polarity:** a `neg` token negates its clause (up to punctuation or a coordinating conjunction). The clause polarity goes into the add input.

### 3.2 Types

```python
from dataclasses import dataclass
from typing import Literal

TokType  = Literal["word", "url", "email", "path", "version", "datetime", "quantity",
                   "number", "code_ident", "alnum_symbol", "flag"]
Func     = Literal["det", "prep", "pron", "aux", "copula", "neg", "conj", "quant"]
Deixis   = Literal["speaker", "speaker_group", "addressee", "time", "place", "anaphor"]
AliasVia = Literal["self", "inflection", "variant", "abbrev", "curated", "synonym",
                   "hypernym", "typo", "fuzzy"]

@dataclass(frozen=True)
class TermMatch:
    term_id: int
    term_key: str                 # stable identity
    via: AliasVia
    score: float                  # alias weight × pass factor × proper penalty
    fuzzy: bool                   # fuzzy-only: may not bind a key or claim coverage

@dataclass(frozen=True)
class TokenSpan:
    i: int
    start: int; end: int          # char offsets in the normalised input
    text: str                     # surface (original case)
    norm: str                     # casefolded normal form
    type: TokType
    value: str | float | tuple | None   # typed value for protected spans
    shape: str                    # Xxxx | xxxx | XXXX | dddd | Xx-dd | mixed
    sent_initial: bool
    proper_candidate: bool        # capitalised non-initial, name slot, or ALL-CAPS ≥2
    func: Func | None
    weight: float                 # retrieval weight (§5.6); func tokens 0
    deictic: Deixis | None
    parent_span: int | None       # recall sub-token of a protected span
    terms: tuple[TermMatch, ...]  # best first; empty = OOV

@dataclass(frozen=True)
class TermSpan:                   # multi-token unit (MWE, name, protected)
    id: int
    start_tok: int; end_tok: int  # inclusive token range
    kind: Literal["mwe", "name", "protected"]
    terms: tuple[TermMatch, ...]
```

### 3.3 Lookup: one ranked candidate generation

1. Run one batched query: `alias_norm = ANY(:norms)` across all alias kinds, with score = weight. Case-sensitive rows match the original surface instead. Results go through a bounded LRU.
2. No `stem` rows exist and snowball is not on the M1 path. Inflections are precomputed at import (§8.2).
3. Fuzzy matching runs only on tokens that are still unmatched, satisfy `len ≥ 5`, and are neither protected nor `proper_candidate`. It is one batched query:
   ```sql
   SET LOCAL pg_trgm.similarity_threshold = 0.6;
   SELECT … FROM unnest(:toks) t, LATERAL (SELECT … WHERE alias_norm % t ORDER BY similarity(alias_norm, t) DESC LIMIT 3) …;
   ```
   Measured at 1.6 ms p50 per token. KNN `<->` ordering cannot use GIN, so it is not used. Results are marked `fuzzy=True`. If pg_trgm is absent, this tier is skipped.
4. A `proper_candidate` token gets a ×0.3 penalty on its term scores and an entity/literal alternative.
5. All candidates are returned sorted by `(score desc, term_key asc)`.

### 3.4 Deixis

| Class | Tokens | Resolves to (via `ProjectionRequest.context`) |
|---|---|---|
| speaker | i, me, my, mine, myself | the user context node if `source.kind='user'`; the agent/persona context node if `agent` or `distiller` |
| addressee | you, your, yours, yourself, yourselves | the counterpart of the speaker |
| speaker_group | we, us, our, ours, ourselves | session/project context; left unresolved in M1 |
| time | now, today, yesterday, tomorrow, tonight, currently | the timestamp of `source.turn` → `value_time` |
| place | here, this project/repo/session | session/project context |
| anaphor | he, him, his, she, her, it, its, they, them, their, this, that | left unresolved in M1 (stays uncovered) |

Context is built by the tool seam from provenance (`get_active_session_id()`, `get_profile()`, `source.kind`) and never from model-supplied arguments. If the speaker, the speaker group or an anaphor cannot be resolved, the result is **Defer**, never root. In agent learnings "you" is ambiguous, so the M5 distiller should send explicit trees.

### 3.5 Golden corpus (test)

About 50 sentences with the expected spans, types, deixis, polarity and term keys. They include "I am Cole", "I'm Bill", "don't use -I", "X does not inhibit Y" (must not corroborate "X inhibits Y"), "New York", "machine learning", "scigent/state/db.py fails on 3.5 mg at 2026-12-22", "US vs us", and "BRCA1 inhibits apoptosis". Every `ke_add_log` row records `tokenizer_version` and `dict_edition`.

## 4. Projection contract (shared by query and add)

Projection is a **pure function** of `(index_seq, as_of, config_hash, dict_edition, tokenizer_version, request)`. Ties are broken totally (§5.5). `budget_ms` is ignored in add mode.

```python
from dataclasses import dataclass
from typing import Literal

ValueCmp = Literal["equal", "equivalent", "differs", "type_differs", "polarity_differs", "incomparable"]
Role     = Literal["parent", "key", "value", "value_ref", "surface", "qualifier"]

@dataclass(frozen=True)
class ProjectionRequest:
    text: str | None = None
    tokens: tuple[TokenSpan, ...] | None = None        # pre-tokenised (add pipeline)
    mode: Literal["query", "add"] = "query"
    projection_mode: Literal["full", "structural"] = "full"   # structural: explicit trees (no FTS seeds)
    context: tuple[tuple[str, int], ...] = ()          # (("speaker", node_id), ("session", node_id), …); hashable
    kinds: frozenset[str] | None = None
    include_provisional: bool = False
    k: int = 20
    depth: int = 2
    budget_ms: int | None = None                       # query mode only
    min_index_seq: int | None = None                   # read-your-writes
    as_of: str | None = None                           # RFC 3339; None → now, resolved value is logged

@dataclass(frozen=True)
class Alignment:
    token: int                                         # TokenSpan.i
    node_id: int                                       # the node the token matched (candidate, path parent or ptr target)
    role: Role
    match: Literal["self", "inflection", "variant", "abbrev", "curated", "synonym",
                   "hypernym", "typo", "fuzzy", "lexical", "deictic", "typed_eq"]
    score: float

@dataclass(frozen=True)
class PathStep:
    node_id: int
    via: Literal["seed", "parent", "child", "ref", "backref"]
    edge_factor: float
    through_degree: int

@dataclass(frozen=True)
class Relevance:
    quality: float        # ABSOLUTE [0,1]: weighted coverage of query content tokens (§5.2); thresholds use this
    lexical: float        # s_lex  [0,1] (idf-weighted coverage on the FTS pool)
    structural: float     # s_struct [0,1] (compositional, §5.1)
    graph: float          # s_graph [0,1] (propagated in channel space)
    rank_key: float       # SG-RRF max-fusion value (ordering only)
    score: float          # rank_key rescaled to [0,1]: (rank_key − floor)/(ceil − floor)
    channel: Literal["lexical", "structural", "graph"]   # winning channel
    semantic: float | None = None                        # M6

@dataclass(frozen=True)
class Belief:
    mean: float           # α/(α+β) after evidence decay (§5.4)
    alpha: float; beta: float
    n_eff: float          # α+β−2: separates "confident 0.5" from "empty 0.5"
    n_sources: int
    freshness: float      # 0.5^(age/half_life), age from max(created_at, last_support_at); 1.0 if no decay
    confidence: float | None   # producer value (None = defaulted by source kind)
    verified: bool

@dataclass(frozen=True)
class Provenance:
    source_id: int
    source_kind: str
    session_id: str | None
    statement_id: int | None
    surface_form: str | None

@dataclass(frozen=True)
class Candidate:
    node_id: int
    kind: str
    status: str
    parent_id: int | None
    key_term_id: int | None
    key_text: str | None
    value_type: str
    value_preview: str
    polarity: int
    relevance: Relevance
    belief: Belief
    combined: float                          # relevance.score × belief.mean ** λ
    alignments: tuple[Alignment, ...]
    path: tuple[tuple[PathStep, ...], ...]   # top-2 paths
    provenance: Provenance
    created_at: str; updated_at: str; version: int
    contested_with: tuple[int, ...]          # same-slot live siblings with value_cmp ∈ differs/polarity_differs (both modes)
    children_preview: tuple[tuple[str, str], ...]   # top qualifiers (key, value)

@dataclass(frozen=True)
class SlotValue:
    node_id: int
    value_cmp: ValueCmp                      # vs the input's value for this slot
    belief: float
    status: str
    has_temporal_qualifier: bool
    conflict_group: int | None

@dataclass(frozen=True)
class SlotHypothesis:                        # add mode: evidence for the policy; policy chooses
    parent_id: int
    parent_basis: Literal["explicit", "context", "structural", "root"]
    parent_score: float
    key_term_id: int | None
    key_score: float
    key_via: str                             # AliasVia of the key binding; fuzzy never binds
    cardinality: Literal["one", "many", "unknown"]
    temporal: bool
    value_tokens: tuple[int, int] | None     # inclusive token range of the value
    value_hash: bytes | None
    polarity: int
    existing: tuple[SlotValue, ...]          # DIRECT idx_ke_node_parent_key lookup; independent of k/budget
    margin: float                            # this hypothesis' score − the next one's

@dataclass(frozen=True)
class TokenCoverage:
    token: int
    best_node: int | None
    role: Role | None
    score: float
    covered: bool                            # score ≥ cover_threshold and not fuzzy-only

@dataclass(frozen=True)
class ProjectionResult:
    request: ProjectionRequest
    tokens: tuple[TokenSpan, ...]
    spans: tuple[TermSpan, ...]
    candidates: tuple[Candidate, ...]        # best first, total order (§5.5)
    slots: tuple[SlotHypothesis, ...]        # add mode; top-N parent×key hypotheses
    coverage: tuple[TokenCoverage, ...]
    uncovered: tuple[tuple[int, int], ...]   # uncovered CONTENT ranges (stop/func tokens do not break contiguity)
    conflicts: tuple[SlotValue, ...]         # derived: cardinality 'one' slots, value_cmp ∈ differs/type_differs/polarity_differs
    no_adequate_match: bool                  # top quality < quality_floor
    index_seq: int
    as_of: str
    config_hash: str
    dict_edition: str
    tokenizer_version: int
    truncated: bool
    timings_ms: tuple[tuple[str, float], ...]
```

Text-mode key inference: a sentence such as "I am Cole" contains no token for the key `name`. A key can come from an explicit key hint or from a named frame rule (§6.4), and nothing else. Without either, the decision is note or Defer, and the case is logged so the frame table can grow from data.

## 5. Scoring (M1: lexical + structural + SQL graph; semantic deferred to M6)

### 5.1 Seed channels (each produces s ∈ [0,1])

- **Lexical:**
  1. Build the tsquery as an OR over the non-func tokens' `norm`/lemma strings, excluding lemmas with zipf ≥ `tsq_zipf_cut`; negators are excluded.
  2. Select the match set `search_tsv @@ q LIMIT fts_cap`, ranked by `ts_rank` and taking the pool of 3×k by `(ts_rank desc, id asc)`.
  3. Score each candidate as s_lex = idf-weighted query-term coverage of its `norm_text` (Σ_matched w_t / Σ_query w_t), not raw pool-normalised ts_rank and not Jaccard.
- **Structural:** lookups in `ke_node_term` by term id and role, with posting fan-out capped per term (newest `posting_cap` live rows; terms with zipf ≥ `tsq_zipf_cut` are skipped).
  - A key match counts fully (s = 1.0) only when it is **compositional**: a different query term also matches the parent (its name or value), the value, or the resolved speaker context.
  - Key only: 0.5. Value only: 0.8.
  - All structural scores are multiplied by query coverage of the node plus its parent.
  - A resolved deictic counts as a covered query term, but **only** for children of the context node it resolves to. It is a constraint and a ×1.2 prior, not a scored seed.

### 5.2 Quality (absolute) and fusion (ordering)

- `quality = Σ_aligned w_t · match_score / Σ_query w_t`, over content tokens. A token aligned to the candidate, to its path parent or to its ptr target counts as covered. This value is the coverage fraction, and it is the only relevance used in thresholds.
- Fusion: `e_c = 1 + G·(1 − s_c)` and `rank_key = max_c w_c / (K + e_c)` over the lexical, structural and graph channels. This is max-fusion because the channels are redundant views of the same evidence.
- `score = (rank_key − floor) / (ceil − floor)`, where `floor = w_max/(K+1+G)` and `ceil = w_max/(K+1)`. This rescaling is the second-largest single gain in the sim (MRR 0.623 → 0.776).

### 5.3 Graph (batched SQL in M1; CSR in M2)

- Expand from seeds to `depth` hops via `parent_id` (parent), children (`idx_ke_node_parent_key`, filtered on `tombstoned_at IS NULL`), `value_ptr` (ref), and backrefs (`idx_ke_node_value_ptr`). Measured at 3.2 ms p50 for 2 hops from 60 seeds (9.4 ms with hydration) at 200k nodes.
- Propagation happens in **channel space**: `s_graph(v) = s_seed · Π edge_factor / (1 + log(1 + deg(u)))`.
  - `u` is the node expanded **through**, never the target.
  - Evidence from distinct seeds or roles combines by noisy-OR, `1 − Π(1 − s_i)`. The top-2 paths are kept.
- Expansion never passes **through** a node with degree > `deg_cap` beyond hop 1. At hop 1, neighbours are limited to the top-M by edge factor, then recency (`LIMIT` in SQL). Context and root nodes are not traversable at depth > 1. Fan-out and cap hits are logged per hop.
- The per-parent diversity cap (3) applies only to graph-reached siblings under a parent that was not itself matched. Children of a matched parent are exempt, so entity cards stay whole.

### 5.4 Belief (evidence decays toward the prior)

```
n0, c_default = PRIOR[source.kind]          # c = confidence if not NULL else c_default
r0 = 0.5^(age/hl)                           # age from max(created_at, last_support_at); hl from ke_key_schema → kind; none ⇒ 1
S  = support_d · 0.5^((as_of − decayed_at)/hl)      # O(1) from ke_node_belief (exact for exponential decay)
A  = against_d · 0.5^((as_of − decayed_at)/hl)
α  = 1 + r0·n0·c + S
β  = 1 + r0·n0·(1 − c) + A
mean = α/(α+β);  freshness = r0;  n_eff = α+β−2
```

- **Write-time update:** `support_d ← support_d·0.5^(Δt/hl) + w`, and `decayed_at ← now`.
- **Stale evidence:** a stale fact reverts to "unknown" (0.5), not to "false". Each corroboration renews it.
- **Corroborate weight:** `trust[source.kind] × (alias weight if the match was equivalent, else 1)`.
  - Counted at most once per `(node, version, corroborator_key)`.
  - Ignored (and logged) when the node id is in `source.extra.projected_node_ids` (echo guard).
- **Contradict weight:** `min(1, belief(other) × trust[src]/trust[other_src])`, written to `other_node`. Each event can be withdrawn later (`resolved_at`).
- **Slot grouping (ranking):**
  - Live siblings in a `one`-cardinality slot collapse to one result.
  - Winner: the verified sibling first, then by `(support − against)`, then the newest.
  - The slot scores with the **highest** sibling belief.
  - The losers are returned in `contested_with`.
  - The sim measured: stale value wins 4/4 → 0/4, both contradicting sides in the top 5 3/3 → 0/3, superseded MRR 0.29 → 1.0. Using the winner's own belief instead halves superseded MRR.

### 5.5 Combined rank and total order

`combined = relevance.score × belief.mean^λ`. Sort by `(combined desc, relevance.score desc, belief.mean desc, updated_at desc, node_id asc)`. Every component is always returned. Thresholds are expressed in `quality` and `belief` units, never in `combined`.

### 5.6 Defaults (all in the versioned scoring config, hashed into `config_hash`)

| Parameter | Default | Evidence / status |
|---|---|---|
| `w_struct`, `w_lex`, `w_graph` | 0.5, 0.4, 0.35 | PS. The sim used 0.5/0.5 (lex/struct) with no graph channel. Tune by replay |
| `K`, `G` (RRF, gap scale) | 60, 60 | TARA. `floor/ceil` = 0.504 before rescaling (SS) |
| structural s: compositional / value-only / key-only | 1.0 / 0.8 / 0.5 | SS (key-only 1.0 flooded the results: 609 `name` nodes) |
| edge factors child / parent / ref / backref | 0.8 / 0.7 / 0.6 / 0.4 | PS. Unmeasured |
| `depth` | 2 | SS: depth 1/2/3 give the same MRR; PG: 2 hops cost 3 ms. Depth 2 is kept for path evidence |
| `deg_cap` (no expansion through) | 50 | SS: MRR unchanged, query time 8.6 → 4.4 ms |
| pool / `fts_cap` | 3×k / 3000 | PG |
| `tsq_zipf_cut` | 6.0 | PG: a stopword-like token pushes FTS to 115 ms p50 (293 ms max) |
| `posting_cap` per term | 500 | Unmeasured |
| token weight `w_t` | `clip((7 − zipf)/4, 0.05, 1)`; OOV/protected 1.0; func 0 | TD. Idf-weighting and coverage each add MRR (SS) |
| proper-candidate penalty | ×0.3 | TD |
| fuzzy | similarity ≥ 0.6, len ≥ 5, unmatched only | TD |
| `cover_threshold` | 0.6 | Unmeasured |
| `quality_floor` (no adequate match) | 0.3 | Unmeasured. Calibrate from the add log |
| `PRIOR[kind]` `(n0, c_default)` | import (10, 0.8), user (4, 0.7), agent (2, 0.6), distiller (1, 0.55), system (2, 0.5) | PS/DA. In the SS sweep, a uniform n0 of 0.5–10 gave MRR 0.734–0.776 (best 2). Per-kind values are untuned |
| `trust[kind]` | import 1.0, user 1.0, agent 0.7, distiller 0.5 | Untuned |
| half-life fallback by kind | state/event 30 d, note/guidance 90 d, entity/context none. Stable keys (name, birth_date, is_a, alias): none via `ke_key_schema` | SS: MRR flat across 0.25–8× |
| `λ` | 1.0 | Measured in SS. 0.5 (PS) is the candidate to compare by replay (Q-T) |
| per-parent cap | 3 (graph-reached, unmatched parent only) | SS |

Sim headline (synthetic graph of 5,848 nodes, 32 queries; directional only): the draft scoring gave MRR 0.033 and hit@5 0.033. These guards give MRR 0.776 and hit@5 0.933. Removing any single guard lowers MRR, in this order of impact: shrink-recency 0.517, rescale 0.623, deictic-as-term 0.687, slot grouping 0.709, max slot belief 0.709, structural coverage 0.738, coverage instead of Jaccard 0.755, idf 0.759.

## 6. Decision layer (pluggable; M1 ships `rules_v0`)

### 6.1 Contract

```python
from typing import Protocol

class DecisionPolicy(Protocol):
    name: str
    version: str
    def decide(self, request: AddRequest, projection: ProjectionResult) -> AddPlan: ...
    def revalidate(self, plan: AddPlan, live: LiveSlots) -> AddPlan: ...   # re-run slot rules under the writer lock

# AddPlan = (actions in topological order, alternatives: ranked runner-up plans, features: dict)
Action = (CreateNode      # (label, parent, parent_basis: explicit|context|structural|root, key, value, kind, status)
        | Corroborate     # (node, weight, equivalence: exact|alias)
        | Link            # = CreateNode with value_type='ptr' (named explicitly for the log)
        | AddAlias        # (target, alias): a new surface name for an existing term
        | CreateTerm      # (lemma, source='derived'): explicit OOV key only
        | ProposeUpdate   # (node, new_value): M1 logs only, never mutates
        | Defer           # provisional node(s) + the ranked alternative plans
        | Reject          # (reason)
        | Noop)           # (prior add_log id): idempotent replay
```

`AttachChild` from the draft is `CreateNode(parent_basis='structural')`. Policies are selected by `SCIGENT_KE_POLICY` from a registry. Shadow mode runs N policies, logs every plan in `shadow_decisions`, and applies one.

### 6.2 Invariants (tested; not thresholds)

1. If any deictic token is present, the parent comes **only** from `request.context`. If the role is missing, Defer.
2. Parent selection with `parent_basis='structural'` needs an identity match on the parent: an exact, alias or inflection match against its key or name child, with score ≥ 0.8. A lexical-only (FTS) match never qualifies.
3. A candidate parent that is reachable only through another user's or speaker's context subtree is excluded unless the producer passed it explicitly.
4. A key binds only through `self`, `inflection`, `variant`, `abbrev` or `curated` aliases with score ≥ 0.9, never through `fuzzy`. Otherwise there is no Conflict: Defer.
5. A polarity mismatch is never Corroborate.
6. Producer-supplied confidence is never overwritten.
7. Root is a parent only for `kind ∈ {entity, context}`.

### 6.3 Value identity

`value_canonical` by type:
- text: NFKC + casefold + whitespace and edge punctuation trimmed
- number: normalised float repr (unit-normalised for quantities)
- time: UTC ISO
- ptr: the target id after following `merged_into`
- json: canonical sorted JSON

`value_hash` = blake2b-16(value_type, value_canonical, polarity). `qual_hash` hashes the identity-bearing qualifier children in the batch (`valid_from`, `valid_to`, `context`, `condition`).

| value_cmp | Meaning |
|---|---|
| `equal` | Same hash |
| `equivalent` | Both values resolve to the same term or entity through aliases |
| `polarity_differs` | Same canonical value, opposite polarity |
| `type_differs` / `differs` | Otherwise |

Same slot and value but a different `qual_hash` means a new sibling, not a conflict.

### 6.4 `rules_v0`

| Slot evidence | Action |
|---|---|
| `existing` has `equal` | **Corroborate** (weight per §5.4). The new children are applied under the existing node, each through the same identity check |
| `existing` has `equivalent` | **Corroborate** at the alias weight, logged as `equivalent` |
| Cardinality `many` | **CreateNode** as a plain sibling |
| `one` + temporal, value differs | **CreateNode** as a live sibling with `conflict_group`, **no** contradict events. Ranking takes the newest valid sibling. M3 supersedes |
| `one` + non-temporal, value or polarity differs | **CreateNode** as a live sibling with `conflict_group`, plus **one contradict event per group membership** (weight per §5.4, withdrawable). Query mode shows `contested_with` |
| `unknown` cardinality, value differs | **Defer**: a provisional sibling, logged `possible_conflict` |
| Structural parent match (invariant 2), new key | **CreateNode** (`parent_basis='structural'`) |
| Deictic subject resolved from context | **CreateNode** (`parent_basis='context'`) |
| No adequate parent, input about the speaker | Under the speaker context |
| No adequate parent, otherwise | **Defer** under `ke:unfiled:<source_key>` (provisional), for later re-parenting |
| An exact name-child/alias match to exactly 1 entity | **Link**. More than one match → Defer. Zero matches → new entity |
| Explicit key not in the vocabulary | **CreateTerm** (`source='derived'`, self alias, `created_by_seq`) |
| Below thresholds / `no_adequate_match` | **Defer** |
| Invalid input | **Reject** with a per-item reason |
| `idempotency_key` seen | **Noop**, returning the original plan and effects |

**Text input v0.** Two named, versioned frame rules: `frame.my_key_is.v1` ("my K is V" → key K) and `frame.copula_name.v1` (speaker deixis + copula + a `proper_candidate` span → key `name`). These follow the reference's "I am Cole" example. Any other text becomes `CreateNode(kind='note', value_type='text')` under the context-resolved subject, plus a `Link` child to each entity aligned by exact name. Uncovered text never creates terms. An OOV surface seen as a value or name in ≥ k distinct adds goes to a promotion review queue. Abbreviations enter as `abbrev` aliases (case-sensitive) only through curation or an `X (ABC)` pattern, with low weight until confirmed.

## 7. `add`

### 7.1 Input shapes

1. **Explicit tree:**
   ```
   {"label": "$cole", "parent": <id | "$label" | {"ext_ref": …}>, "key": "name", "value": "Cole" | {"ref": "$x"},
    "kind": "state", "polarity": 1, "confidence": 0.9, "children": [...]}
   ```
   - This is the primary structured path.
   - Producer parent, key and value are binding.
   - Projection runs with `projection_mode='structural'`: term mapping and slot lookup only, no FTS seeds.
   - The policy only chooses between Create, Corroborate, conflict group, Defer and Reject.
2. **Text + hints:** `{"text": "I am Cole", "kind": "state", "key_hint": "name"?}`. This takes the full pipeline (§6.4).

Every add also carries `source` (required; built by the tool seam) and an optional `idempotency_key`.

Labels (`"$x"`) resolve to the item's **effective** node: the new node for Create, the existing node for Corroborate, the provisional node for Defer. Rules for a batch:
- The batch is planned in topological order against a staged overlay, so identical items within one batch dedup against each other.
- Parent-ref cycles are rejected. `value_ptr` cycles are allowed.
- Children of a Deferred parent are provisional. Children of a Rejected parent are rejected.
- The batch applies all-or-nothing.

Every add returns the applied `AddPlan`, the effects (node id, version, label map) and a compact projection summary.

### 7.2 Phases

`tokenize → project → decide` runs **outside** the lock. Only `apply` holds it.

```python
def apply(conn, plan: AddPlan, policy: DecisionPolicy) -> Effects:
    conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('scigent.ke_writer:' || current_schema(), 0))"))
    if (prior := find_add_log(conn, plan.idempotency_key)):        # uq_ke_add_log_idempotency
        return prior.effects                                       # Noop
    plan = policy.revalidate(plan, live_slots(conn, plan.slots))   # parent_id = :p AND key_term_id = :k (0.06 ms)
    node_ids = nextval_n(conn, "ke_node", plan.n_new_nodes)        # SELECT nextval(pg_get_serial_sequence('ke_node','id'))
    seqs     = nextval_n(conn, "ke_change", plan.n_change_rows)    #   FROM generate_series(1, :n)
    rows = resolve_labels(plan, node_ids, seqs)                    # "$label" → effective node id; FKs are DEFERRABLE
    upsert_source_and_statement(conn, rows)                        # ON CONFLICT DO NOTHING + re-select
    insert_nodes(conn, rows)          # uq_ke_node_dedup violation ⇒ abort and replan (cannot occur under the lock)
    insert_node_terms_and_beliefs(conn, rows)                      # ke_node_term, ke_node_belief, ke_belief_event (+upsert)
    insert_changes(conn, rows)                                     # one row per node/belief/term/alias touched
    insert_add_log(conn, plan, rows)
    conn.execute(text("SELECT pg_notify('ke_change', :s)"), {"s": str(max(seqs))})   # once per transaction
    return rows.effects
```

### 7.3 Change-feed semantics

- The lock is held until commit, so seqs commit in order. Rolled-back transactions leave gaps, and consumers tolerate them.
- A notification is only a wake-up call. Consumers always read `ke_change WHERE seq > last`, and they catch up the same way after a reconnect.
- LISTEN uses a dedicated psycopg connection outside the SQLAlchemy pool.
- The lock key includes the schema, so livetest schemas do not contend. A second writer process (gateway, CLI) is serialised by the same Postgres lock.
- If writes ever need to run in parallel, the alternative is a `xid8` column plus a `pg_snapshot_xmin` horizon.

### 7.4 M2 index load (forward note)

- Open one REPEATABLE READ transaction.
- Stream with `COPY (SELECT id, parent_id, value_ptr, kind_code, tombstoned_at IS NULL, status FROM ke_node ORDER BY id) TO STDOUT` into numpy int64.
- Map node ids to dense int32 with `np.searchsorted`; ids have gaps, so they are not dense on their own.
- Tag the index with the max visible seq, then replay `ke_change` from there.
- There is **one global** index (§10, T-2). Kind becomes a smallint code.

## 8. Dictionary import

### 8.1 Source and edition (measured, DP)

- **Open English WordNet 2026** (released 2026-12-11, lexicon `oewn`/`2026`, CC-BY 4.0, WN-LMF 1.5).
  - `english-wordnet-2026.xml.gz`: sha256 `4be64823…c5c`, 136,018 entries, 107,535 synsets.
  - `-plus` variant: sha256 `4a99c0f6…3ac72`, 161,925 entries, 8,598 instance_hypernym relations. Base has 0: in 2026 the proper nouns moved to plus.
  - **Default: base**, recommended because plus collides with common words: IT, WHO, More, Begin. See Q-V.
- Parsed with stdlib `iterparse`. The `wn` package (1.1.1) does not list the 2026 edition and is not needed.
- "MFS" means **first sense in file order**: OEWN 2026 has no `<Count>` elements and all 185,181 `index.sense` counts are 0.
- Frequency: **wordfreq 3.1.1** (en/best, 321,180 forms). The data was frozen around 2021, so "modern" means roughly 2021 usage. Licence question: Q-W.

### 8.2 Build (offline: `scripts/ke_build_vocab.py`, dev dependencies only)

1. Lemma frequency = 10^zipf summed over the lemma's attested inflected forms, converted back to Zipf. Rank after intersecting with **non-instance** OEWN lemmas. Sort deterministically by `(-zipf, lemma)`.
2. Keep the top N lemmas as `source='core'`, plus a hand-curated, versioned **closed-class list** of about 300 words (pronouns, determiners, prepositions, conjunctions, auxiliaries, modals, negators, everyone/something/anything/else/others/cannot) as `source='closed'` with `pos='x'`, `func_class` set and no senses. The list overrides OEWN: in the spike, 85 function words matched nonsense senses (it→IT, be→beryllium, will.v "decree").
3. High-frequency strings in the top N that are not in OEWN become `source='freq'`, `pos='x'`, with zipf and no senses. These are names, brands and slang (about 4.2k at N=20k base). The tokenizer still knows them, and `proper_candidate` handles case.
4. Senses: all OEWN senses per POS, in order, with ILI, into `ke_term_sense`.
5. Aliases:
   - `self`.
   - `inflection`, built in reverse from attested wordfreq forms using WordNet suffix rules plus OEWN irregular forms (4,473), with the v2 guards: skip suffix rules when an irregular form matches the POS, and require a base of at least 3 characters. This yields about 22k aliases, of which only 278 are ambiguous (saw, left, better).
   - `variant` (UK/US, diacritic-free, hyphenation).
   - `synonym` (0.7) **only for non-core OEWN lemmas** sharing a synset with a core term, and only if the string is not already a core self or inflection alias.
   - `hypernym` (0.4) for non-core lemmas with no core synonym.
   - Core–core synonymy is a shared `synset_id`, not alias rows.
6. Multiword lemmas: **not imported in M1**. wordfreq's phrase estimates are junk ("to that" 6.87 vs "ice cream" 4.47).
7. Output: a deterministic `scigent/knowledge/data/core_vocab_<edition>.tsv.gz` (package data, hatch include) + the `ke_dict_edition` row. In the spike, two runs produced byte-identical output, with a random hash seed under `-I`.

### 8.3 Alias weight table (versioned in `rules_versions`)

self 1.0 · inflection 0.95 · variant 0.95 · abbrev 0.9 (case-sensitive) · curated/user 0.9 · synonym 0.7 · typo 0.5 (curated only) · hypernym 0.4. When one form maps to several lemmas, each keeps its weight, and role/POS priors break the tie.

### 8.4 Load

- `scigent ke import-vocab`, or the first run with the kill switch on, loads the seed with COPY in one transaction keyed by the edition. Spike timings: 20k terms in 0.3 s; 45k aliases + trgm GIN in 2.3 s.
- Re-import upserts by `term_key`. Terms that drop out get `edition_retired` and are never deleted.
- The load never runs inside alembic, and there is no network at runtime.
- A test asserts that two imports produce identical `term_key` → row content.
- OEWN attribution goes into the bundle NOTICE.
- pg_trgm is probe-gated (`_probe_pg_trgm`, like `_probe_pgvector`): the trgm index and the fuzzy tier exist only if it is available.

### 8.5 Measured sizes (plus variant / v2 lemmatizer unless noted)

| N | Zipf cut | OEWN coverage plus / base | (lemma,pos) rows | aliases (self / infl / syn) | senses |
|---|---|---|---|---|---|
| 10k | 3.71 | 91.8% / 87.1% | 13,607 | 48,902 (13,607 / 14,971 / 20,324) | 38,588 |
| 20k | 3.17 | 84.8% / 79.2% | 25,025 | 82,492 (25,025 / 22,346 / 35,121) | 55,136 |
| 30k | 2.84 | 77.7% / 72.0% | 35,801 | 108,553 | 66,088 |

With lemma-level `ke_term`, N=20k base gives about 20k terms: 15,832 OEWN-covered plus about 4.2k `freq`, plus the closed-class words that fall outside the top N. 30% of covered lemmas have more than one POS. The rare→core synonym rule removes the 46% of synonym rows that shadow core terms. Build: about 17 s, peak ≤ 430 MB, offline only.

## 9. Placement, config, exposure

- **Code layout** under `scigent/knowledge/`:
  - `__init__` (facade: `add`, `project`), `vocab.py` (Literals + CHECK SQL), `store.py` (a `KnowledgeStore` repository over StateDB's engine, not more methods on `db.py`), `tokenize.py`, `lexicon.py`, `projection.py`, `scoring.py`, `decision/{base,rules}.py`, `add.py`, `dictionary/load.py`, `data/`.
  - Later: `index/` (M2) and `guidance/` (M4).
  - ORM classes stay in `scigent/state/models.py`. Tests go in `tests/knowledge/`.
- **Shared constants:** `_RRF_K`, `_RRF_GAP_SCALE` and the retrieval half-lives are promoted to a public `scigent/memory/scoring.py` instead of being copied a third time.
- **Config:**
  - `knowledge_engine = _strict_bool_env('SCIGENT_KNOWLEDGE_ENGINE', False)`.
  - `ke_policy = _choice_env('SCIGENT_KE_POLICY', 'rules_v0')`, validated against the policy registry.
  - `ke_vocab_size = _strict_optional_int_env('SCIGENT_KE_VOCAB_SIZE')`.
  - Scoring and policy thresholds live in frozen, versioned dataclasses hashed into `config_hash`, not in env vars.
  - Migrations always create the tables; only behaviour is gated.
- **Agent surface:**
  - `scigent/tools/_bundled/ke_add.yaml` and `ke_project.yaml` with `volatile: true`, `compute_class: local`, `mcp_server: infra`, `always_available: false`, and impls in `scigent/bio_tools/knowledge.py`. Both impls are also listed in `_FORCED_VOLATILE_IMPLS`.
  - They are withdrawn in `registry._reload` when the kill switch is off, and the impl itself refuses as a backstop.
  - Explicit trees use a recursive Pydantic model (`$defs`).
  - No `ke_update`/`ke_delete` in M1, not even as stubs.
- **Runtime:** in-process in the core. Tokenizing runs on `asyncio.to_thread` hops, so shared state is the read-only alias LRU (thread-safe) and nothing else.

## 9b. User decisions on revision 2 (2026-12-22): authoritative, override the sections above where they conflict

1. **Scoring is NOT adopted as written in §5.** Revision 2's formula is a proposal until the tuning set exists.
   - Interim rule: **relevance and belief are always reported separately, with no blended default score.**
   - **Rank by relevance first; belief is tie-break/filter only.**
   - **Recency is kind-dependent: "fixed" facts (identity, definitions, attributes true once asserted) do NOT decay.** Only time-sensitive kinds (events, transient states, possibly guidance) decay.
   - Rationale: recency/belief must never let a high-belief, low-relevance item outrank a relevant one.
   - Any combined formula is chosen later against the tuning set (Q-T).
2. **No fuzzy matching in M1.** `pg_trgm` and the trigram alias fallback are DROPPED. Matching is exact + import-time inflection aliases. This removes the Linux/macOS packaging prerequisite (Q-P closed). Fuzzy matching may return later as an optional, probe-gated feature if the add log shows real misses.
3. **OEWN: Plus is fine** (user, 2026-12-22; supersedes an earlier "base"). Q-V closed.
3b. **The embedding base is the runtime artifact** (user, 2026-12-22). WordNet/OEWN, web evidence and judgments are CONSTRUCTION-TIME inputs for building the base embedding space (word → vector map). Once the base exists, it is all the engine needs for precise matching/placement. M1's dictionary/alias tables are an INTERIM tokenizer and matcher until `embedding_vN` exists, and are then replaced by base-space lookups, not grown.
4. **Licences:** permissive sources are preferred. Share-alike/restrictive sources may be used only as INTERMEDIATE PROXIES, not shipped. `wordfreq` (CC BY-SA) is build-time vocabulary selection only, and its data is not shipped; replacing it with a permissive frequency source is a later task. OEWN (CC BY 4.0) and Ogden's Basic English (public domain) can ship.
6. **Spec gaps from the tuning set (user rulings, 2026-12-22):**
   - **A-1:** same value with OPPOSITE polarity in a `many` slot → **conflict group (`contested_with`) + contradict event**, as for `one` slots. A direct negation is a contradiction regardless of cardinality.
   - **A-2:** winner of a temporal `one` slot = **verified first, then net support (support − against), then newest** (§5.4 grouping, NOT newest-wins).
   - **A-3:** a text note with no deixis that names an existing entity exactly (by name OR exact path) is **structurally parented under that entity**.
   - **A-2 addendum (user, 2026-12-22, final):** an **explicit supersession** ("replaced by", "no longer needed", "use X instead") **by definition makes the new value replace the old one**.
     - It sets the old value's status to **`superseded`**, which removes it from the contest for the slot's current value. It is NOT a −1 contradict event (a first attempt; insufficient, because an old value with more corroborations would still win).
     - The superseded value stays stored and queryable as history ("what was it before?").
     - An explicit re-assertion after the supersession ("go back to X") reinstates it.
     - Corroborations of the old value only count if made AFTER the supersession.
     - Plain temporal succession still writes no event, and A-2 ordering applies among the non-superseded values.
   - **A-4:** a child explicitly added under a PROVISIONAL parent is **provisional too** until the parent is confirmed.
5. **Tuning set (Q-T): the assistant creates it** (generated + independently validated), at `TARA_v2/ke_lab/tuning_set/`.

## 10. Open questions

**Resolved by this revision (draft Q1–Q6):**

- **Q1 ids:** `bigint GENERATED BY DEFAULT AS IDENTITY`; `ke_term.id` is int4. Stable vocabulary identity is `term_key`. External identity is `ext_ref`. A `uid uuid` column can be added later as an additive change if cross-install merging becomes real. M2 owns the dense id remap.
- **Q2 deixis:** §3.4 classes, bound to provenance. Deictic tokens act as parent constraints and query terms, not as seeds. Unresolved → Defer.
- **Q3 belief priors:** the form is decided: evidence decay toward the prior, `n0`/`c_default` per source kind, half-life per key with a per-kind fallback, `freshness` reported separately. The numbers remain untuned (Q-T).
- **Q4 conflicts in M1:** driven by key cardinality (§6.4). Siblings are kept, so labelled conflict data is not lost before M3.
- **Q5 where it runs:** in-process, single writer lock, `ke_add`/`ke_project` as volatile bundled tools behind the kill switch.
- **Q6 N:** default 20k, configurable through `SCIGENT_KE_VOCAB_SIZE`. Coverage falls 91.8 → 84.8 → 77.7% (plus) from 10k to 30k, and the extra misses are almost all names, brands and slang. Import cost is negligible at any N. Before changing N, measure core token coverage on real scigent findings and messages at 10k/20k/30k.

**Still open (user decisions):**

- **Q-V, OEWN base vs plus:** base is recommended and is the default. Plus adds about 5 points of coverage but brings gazetteer collisions.
- **Q-W, wordfreq licence and recency:** the wordfreq data is CC BY-SA 4.0 (verify) and frozen around 2021. Options:
  - (a) ship only rank-derived cutoffs and weights, not stored zipf values;
  - (b) ship zipf values and accept share-alike on the derived file;
  - (c) switch to SUBTLEX-US or exquisite-corpus counts (licence unchecked).
- **Q-P, packaging:** a ticket to add `make -C contrib/pg_trgm install` (and `unaccent`?) to `build_postgres_unix.sh`, plus checks in the selftests, `build_bundle.py` and the launcher probe. It touches `minimal_harness/packaging`, which needs approval. Until it lands, Linux and macOS bundles run without the fuzzy tier.
- **Q-M, multiword expressions:** whether to import OEWN multiword lemmas, under a separate quota with all components in the core, or keep MWEs curated-only.
- **Q-T, tuning data:** a hand-labelled set of 100–300 add and query items (the §3d prototype set) for the replay harness (MRR/hits@k) to tune λ, the weights, `n0`/trust, `quality_floor` and the edge factors. Who labels it, and from which domain?
- **Q-L, `ke_add_log` retention:** keep everything, export to parquet and delete by id range, or move to monthly partitioning (which would need a timestamptz `at`, an exception to the house text-timestamp convention).
- **Q-U, the `unknown` cardinality default:** Defer (as drafted; conservative, more provisional nodes) or treat as `many` (PS; fewer defers, risks missing contradictions). Decide after the first add-log sample.

**Tensions with recorded user decisions (decision kept, tension noted):**

- **T-1 (§3c, M4 hooks):** the reference names UserPromptSubmit `additionalContext` as an injection seam. In scigent today `TurnBinding.additional_context` is fixed at binding time, nothing populates it, and it exists only on the persistent path (default off). PreToolUse is a fail-closed gate. Proposal for M4: inject at turn start through the kernel's `_API_TEXT_OVERLAYS` registry, inject mid-turn through PostToolUse `additionalContext`, and make drains O(1) in memory. The smart-buffer decision is unchanged; only the seam choice is open.
- **T-2 (§3b):** the reference scopes the traversal index "per project/user", but the later decision makes the engine GLOBAL. The global decision is kept: one global CSR, with a hard cap `SCIGENT_KE_INDEX_MAX_MB` in M2 that is independent of the capacity manager, plus an `add_pressure_listener` to drop caches when the manager is on.
- **T-3 (§3e, "I am Cole" decomposition by the add pipeline):** lexical projection cannot infer an implicit key. M1 keeps the decision through two named frame rules (§6.4) and routes everything else to note + Link until the decision layer matures.
- **T-4 (§3d, TARA's multiplicative `relevance × belief`):** kept as `combined = score × belief^λ`, but with relevance rescaled to [0,1] and recency moved into belief as evidence decay. Using TARA's literal form here gave MRR 0.033.
- **T-5 (§3d, "normalise + snowball stem" for canonical term ids):** M1 uses import-time inflection aliases instead. Snowball over-stems (universe/university), and the guarded inflection aliases are only 278-ambiguous out of about 22k. The decision to use canonical term ids is unchanged.

## Evidence

Spike and critic artifacts are under `C:/Users/parth/AppData/Local/Temp/claude/s/113186035242/scratchpad/ke/`. This location is scratch and may be cleared; copy anything that needs to be kept.

| Spike | Artifacts | Key numbers used above |
|---|---|---|
| dictionary-pipeline | `dictionary-pipeline/src/build_core.py` (v2 guards), `src/build_core_v1.py`; `out/run_plus_v2/stats.json`, `terms_20000.jsonl`, `aliases_20000.jsonl`, `uncovered_20000.jsonl`; `out/run1/stats.json` (base); `dl_oewn2026/english-wordnet-2026.xml.gz`, `dl_oewn2026plus/english-wordnet-2026-plus.xml.gz`, `dl_oewn2026_wndb/oewn2026/index.sense` | §8.1, §8.2, §8.5: edition and sha256 values, coverage, counts, 85 closed-class mis-senses, 46% shadowing synonyms, 278 ambiguous inflections, ~17 s / ≤430 MB build, byte-identical reruns |
| postgres-features | `postgres-features/draft_ddl.sql`, `ddl_novec.sql`, `gen.py`, `load.sql`, `ins.sql`, `ins2.sql`, `prof.sql`, `bench.sql`, `bench1.txt` | §2 and §5: FTS 1.49 / 115 / 13.6 ms p50; trgm 1.6 ms; exact alias 0.27 ms, batched 12 tokens 0.59 ms; slot lookup 0.06 ms vs 33 ms for NULL parent; 2-hop 3.2 ms, +hydrate 9.4 ms; ~5k rows/s; delete >10 min → 8 s after the non-partial index; EDB zip has pg_trgm 1.6 / unaccent 1.1, Unix source build has no contrib |
| scoring-sim | `scoring-sim/graphgen.py`, `scorer.py` (Cfg guards), `run.py` (DRAFT/GUARD configs), `analysis.py`, `results.json`, `analysis.json` | §5: MRR 0.033 → 0.776, hit@5 0.033 → 0.933; RRF floor/ceil 0.504; graph max/seed floor 0.703; belief p50 0.315 (multiply) vs 54.5% exactly 0.5 (shrink); stale-correction window 26 d; one-at-a-time guard removal; 28 ties in 11/32 queries; deg cap 8.6 → 4.4 ms |
| critic projection-scoring | `critic-projscore/sim.py` | SG-RRF range 0.0164–0.0083; a confidence-0 top match (0.00410) ranked below the worst pool item at neutral belief (0.00413); 180-day fact verified 20× = 0.015; frozen-dataclass `ValueError` |

Critic reviews (schema-perf, projection-scoring, tokenizer-dictionary, decision-add, scigent-fit) were delivered inline to the revising agent. Their issue IDs are mapped in the [Revision log](#revision-log).

## Changelog
- 2026-12-22: initial draft.
- 2026-12-22: revision 2. Applied 5 critic reviews and 3 spikes. Added the revision log, the evidence section and resolved/open questions. Schema: lemma-level terms with senses; provenance, posting, belief-aggregate and key-schema tables; global root; dedup and idempotency; writer lock; `ke_node_vec` dropped. Contracts: rewritten tokenizer and projection contracts. Scoring: rescaled, compositional, evidence-decay belief, slot grouping. Decision layer: cardinality-driven conflicts and invariants.

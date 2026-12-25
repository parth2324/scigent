"""BM25F lexical index over tool manifests — the tool-retrieval ranker (SOFT-2882).

Replaces the substring-containment scorer that ``ToolsRegistry.retrieve`` grew as an MVP
placeholder. That scorer counted, per query word, whether the word appeared ANYWHERE in a
concatenated haystack of the manifest's prose. Three defects followed from that one choice, and
this module exists to fix exactly those three:

1. **Substring, not token.** ``"rna"`` matched ``"learnrname"`` — any short query word hits
   unrelated tools, so the ranking degrades toward noise precisely for the domain's most common
   query terms (rna, de, gi50). Fixed by tokenizing both sides and matching WHOLE tokens.
2. **No morphology.** ``"annotating variants"`` scored zero against a tool described as
   ``"variant annotation"``. Fixed by Porter2 stemming applied identically to documents and
   queries.
3. **Flat, unweighted, unsaturated.** Every field counted the same, so an incidental prose
   mention in a long ``semantic_description`` tied with a curated ``tags`` entry, and a term
   repeated five times in prose beat a term that is rare across the whole corpus. Fixed by
   BM25F: per-field weights, length normalization, and corpus-wide IDF.

Design constraints worth stating because they justify the simplicity:

* **The BM25F formula stays in-house; the stemmer does not.** The ~15-line scoring formula below
  has no maintenance surface and no library implements BM25F (rank_bm25 is plain BM25, one field),
  so it is written out. Stemming is the opposite: it is a body of linguistic judgment calls, so it
  is delegated to ``snowballstemmer`` (Porter2) — see :func:`_stem`.
* **Immutable after ``__init__``.** The index is built once at registry load and read
  concurrently from session-assembly threads. ``rank()`` allocates only locals and never mutates
  state SHARED between threads, so no lock is needed — the one stateful object in the path, the
  Porter2 stemmer, is deliberately thread-local (see the stemming section). Do not add memoization
  inside ``rank()`` — that would reintroduce the lock this design avoids.
* **No import of ``scigent.tools.registry`` at module scope.** The registry imports THIS module;
  ``ToolManifest`` is therefore referenced under ``TYPE_CHECKING`` only, and ranking touches the
  manifest purely by duck-typed attribute access.
"""

from __future__ import annotations

import math
import re
import threading
from collections import Counter
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING

import snowballstemmer

if TYPE_CHECKING:  # lazy: registry imports tool_index, so tool_index must not import registry
    from scigent.tools.format import ToolManifest

# ---------------------------------------------------------------------------
# Tokenization
# ---------------------------------------------------------------------------

# Split on any run of non-alphanumerics. DIGITS ARE KEPT deliberately: tool names and domain
# terms carry them (``nci60``, ``gi50``, ``log2fc``, ``pca10``), and stripping them would merge
# distinct identifiers into the same token.
_TOKEN_RE = re.compile(r"[a-z0-9]+")

# ~40 common English function words. Dropped from both sides because they carry no retrieval
# signal yet dominate term frequency in prose fields, which under BM25 length normalization
# penalizes exactly the tools whose descriptions are written as full sentences.
#
# ``like``/``likely`` are here for a measured reason and not just because they are common
# (SOFT-2882). Porter2 stems "likely" -> "like", which collides with the comparison word "like"
# (df 11 in this corpus, pure filler); on "how likely is this drug to be hepatotoxic" that
# collision promoted ``atac_peak_annotate`` from rank 83 to rank 3 on three incidental prose
# "like"s, ahead of ``admet_predict``. Dropping both forms restores rank 82 and costs no measured
# recall — neither word discriminates between tools at this surface. This is deliberately the
# stopword fix rather than a stemmer exception; see the stemming section.
_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "but",
        "by",
        "can",
        "do",
        "does",
        "for",
        "from",
        "get",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "like",
        "likely",
        "me",
        "my",
        "no",
        "not",
        "of",
        "on",
        "or",
        "please",
        "so",
        "that",
        "the",
        "then",
        "there",
        "these",
        "this",
        "to",
        "was",
        "we",
        "what",
        "when",
        "which",
        "with",
        "you",
        "your",
    }
)

# ---------------------------------------------------------------------------
# Stemming
# ---------------------------------------------------------------------------

# Porter2 ("english") via snowballstemmer. Delegated, not hand-rolled, on purpose (SOFT-2882): a
# stemmer is a body of linguistic judgment calls — which suffix steps run, in what order, and with
# what gates — and an in-house version means every one of those calls is ours to re-derive whenever
# the corpus shifts. The previous hand-rolled pipeline was ~500 lines encoding ~20 such decisions
# and needed Porter fluency to touch safely. Upstream owns them now.
#
# Why the ordered-pipeline shape matters at all, since that is the property retrieval depends on:
# the invariant is that every inflection of a word reaches ONE stem, and ad-hoc suffix rules break
# it quietly and asymmetrically. Porter2 closes the families this corpus actually splits on —
# "gene"/"genes", "cluster"/"clustering", "dosing"/"dose", "annotating"/"annotation", plural and
# verb forms alike — because it strips inflection and derivation in gated stages rather than in one
# pass.
#
# Observations still true and still load-bearing, all re-verified against Porter2 on this corpus:
#
#   * ``news`` does NOT stem to ``new``. Porter2 carries an upstream invariant list ("news", "bias",
#     "atlas", "cosmos", "howe", "andes", …), which retires the hand-rolled ``_PLURAL_INVARIANT``
#     table for free. This is not cosmetic: ``web_search`` carries ``news`` as a weight-3.0 TAG, and
#     stemming it to the near-filler adjective "new" pulled a web search into the top 3 of any query
#     containing "new" ("add a new gene to the knowledge graph", "make a new umap for my cells").
#   * ``likely`` DOES stem to ``like``, and that collision is real — it promoted
#     ``atac_peak_annotate`` from rank 83 to rank 3 on "how likely is this drug to be hepatotoxic",
#     on three incidental prose occurrences of the comparison word "like". The fix is in
#     :data:`_STOPWORDS`, NOT in the stemmer: "like" is a genuine English function word and pure
#     filler at this surface, and a stopword entry needs no Porter fluency to understand. Adding a
#     stemmer exception would reintroduce exactly the hand-tuning this module deleted.
#   * The agentive/comparative ``-er``/``-or`` family still does not always meet its verb
#     ("annotate"/"annotator", "cluster"/"clusterer"). Porter2 closes more of it than the
#     hand-rolled rules did — "degraders"/"degrade", "dividers"/"divide", "reversers"/"reverse" now
#     agree — and the measured corpus-internal split count went DOWN, 8 attested pairs to 7. The
#     residual ("parsers"/"parse", "referenced"/"reference", "pasted"/"past") is accepted: the
#     agentive noun is rarely the discriminating query term.
#
# SINGLE-PASS CONTRACT — stemming is applied EXACTLY ONCE per token, and no caller may re-stem a
# stem. This still holds under Porter2, and was re-verified rather than assumed: stems are NOT fixed
# points (``stem(stem(w)) != stem(w)`` for thousands of English words), because each step assumes it
# is looking at a surface form. That is retrieval-neutral only as long as the property holds on BOTH
# sides, which it does because :func:`_tokenize` is the sole entry point for documents and
# :func:`_tokenize_query` the sole entry point for queries, and each stems once per token.

# THREAD SAFETY — snowballstemmer's ``EnglishStemmer`` is NOT thread-safe. It inherits from
# ``BaseStemmer``, which keeps the word being stemmed in mutable instance attributes (``current``,
# ``cursor``, ``limit``, ``bra``, ``ket``) that every step mutates in place, so two threads sharing
# one instance would interleave and corrupt each other's state. The index is built once and then
# read from concurrent session-assembly threads, and ``rank()`` must stay lock-free, so each thread
# lazily gets its OWN stemmer from this thread-local instead. That keeps the no-lock property
# without serializing ranking. Do NOT hoist this to a single module-level instance.
_STEMMER_TLS = threading.local()


def _stem(token: str) -> str:
    """Porter2-stem one token, using this thread's own stemmer instance.

    The output need not be a real word (``annotation`` -> ``annot``); only agreement between the
    document and query sides matters for retrieval, and both go through this exact function.
    """
    stemmer = getattr(_STEMMER_TLS, "stemmer", None)
    if stemmer is None:
        stemmer = _STEMMER_TLS.stemmer = snowballstemmer.stemmer("english")
    return stemmer.stemWord(token)


def _tokenize(text: str, *, drop_stopwords: bool = True) -> list[str]:
    """Lowercase → whole-token split → optional stopword drop → stem.

    Applied IDENTICALLY to documents and queries; any asymmetry here silently breaks matching,
    which is how the substring scorer's morphology gap went unnoticed.
    """
    tokens = _TOKEN_RE.findall(text.lower())
    if drop_stopwords:
        tokens = [t for t in tokens if t not in _STOPWORDS]
    return [_stem(t) for t in tokens]


def _tokenize_query(text: str) -> list[str]:
    """Query-side tokenization with an all-stopwords fallback.

    A query like ``"how do i"`` or ``"what is that"`` reduces to nothing once stopwords go, which
    would leave the ranking undefined. Rather than error, fall back to the raw tokens: every
    document then scores near-identically and ``rank()`` degrades to the deterministic name
    ordering, which is a defined and safe answer for the caller's never-empty contract.
    """
    filtered = _tokenize(text)
    if filtered:
        return filtered
    return _tokenize(text, drop_stopwords=False)


# ---------------------------------------------------------------------------
# Field weights
# ---------------------------------------------------------------------------

# BM25F folds the fields into ONE weighted pseudo-document before saturation, so these weights
# express "how much authorial intent does a match in this field prove?":
#
#   name (3.0)                 — the agent frequently half-remembers the tool's name; a token
#                                match here is near-certain intent.
#   tags (3.0)                 — hand-curated retrieval keys. A tag exists *because* an author
#                                decided this tool should be found by that word. Deliberately
#                                equal to name, per SOFT-2882: a precise tag match must outrank
#                                any amount of incidental prose.
#   used_for (1.5)             — curated but sentence-shaped; states task fit rather than a key.
#   semantic_description (1.0) — the longest, least deliberate field. It mentions neighbouring
#                                concepts to orient the model, so a term here is the weakest
#                                evidence available and is the baseline.
#
# The 2x gap between tags and used_for, and the 3x gap to prose, are what make a single tag hit
# beat three prose hits — the specific inversion the flat scorer produced.
_FIELD_WEIGHTS: dict[str, float] = {
    "name": 3.0,
    "tags": 3.0,
    "used_for": 1.5,
    "semantic_description": 1.0,
}

# Standard BM25 constants, kept at the literature defaults on purpose.
#
# k1 = 1.2 — term-frequency saturation. Our documents are short manifests, so the 2nd and 3rd
# occurrence of a term is almost always restatement, not extra evidence; 1.2 flattens quickly,
# which is what we want. Raising it would re-enable the "long description repeats the word"
# win that BM25F is here to stop.
#
# b = 0.75 — length normalization. Needed rather than optional here because manifest lengths vary
# by an order of magnitude (a two-line local util vs. a paragraph-long Databricks tool). Without
# it, verbose manifests dominate every query. Full normalization (b=1.0) over-punishes the
# genuinely thorough manifests, so the default partial normalization is the right compromise.
_K1 = 1.2
_B = 0.75


def _field_texts(manifest: ToolManifest) -> dict[str, str]:
    """Project a manifest onto the four ranked text fields.

    Duck-typed with ``getattr`` defaults so a manifest-shaped stub (tests) or a future field
    rename cannot raise inside ranking — a ranker that crashes takes down session assembly.
    """
    tags = getattr(manifest, "tags", None) or []
    used_for = getattr(manifest, "used_for", None) or []
    return {
        "name": str(getattr(manifest, "name", "") or ""),
        "tags": " ".join(str(t) for t in tags),
        "used_for": " ".join(str(u) for u in used_for),
        "semantic_description": str(getattr(manifest, "semantic_description", "") or ""),
    }


class _Doc:
    """Precomputed, immutable per-manifest ranking state."""

    __slots__ = ("length", "tf")

    def __init__(self, manifest: ToolManifest) -> None:
        tf: Counter[str] = Counter()
        length = 0.0
        # Projected ONCE, outside the loop: it builds all four field strings, so calling it per
        # field rebuilt them four times per document (~880 wasted projections per index build).
        texts = _field_texts(manifest)
        for field, weight in _FIELD_WEIGHTS.items():
            tokens = _tokenize(texts[field])
            for token in tokens:
                tf[token] += weight
            # The pseudo-document's length is the weighted token count, matching how tf was
            # accumulated — otherwise length normalization and tf are on different scales and b
            # would punish tag-rich manifests for the very field we weight up.
            length += weight * len(tokens)
        #: token -> weighted term frequency, summed across fields (the BM25F fold).
        self.tf: dict[str, float] = dict(tf)
        #: weighted length, used by the b-normalizer.
        self.length: float = length


class ToolIndex:
    """In-process BM25F lexical index over tool manifests (SOFT-2882).

    Built once from the full manifest corpus and then read-only, so instances are safe to share
    across threads without locking. IDF is computed over the WHOLE corpus passed to ``__init__``,
    never over the candidate subset handed to ``rank()`` — a caller that authorization-filters
    down to 5 tools must get the same relative ordering it would get with all 200 present, or
    scores stop being comparable between personas and the retrieval becomes context-dependent.
    """

    def __init__(self, manifests: Iterable[ToolManifest]) -> None:
        docs: dict[str, _Doc] = {}
        for manifest in manifests:
            name = str(getattr(manifest, "name", "") or "")
            # Last-one-wins on a duplicate name mirrors the registry's own name-keyed dict.
            docs[name] = _Doc(manifest)
        self._docs: dict[str, _Doc] = docs
        self._n_docs: int = len(docs)

        df: Counter[str] = Counter()
        for doc in docs.values():
            for token in doc.tf:
                df[token] += 1
        self._df: dict[str, int] = dict(df)
        self._avg_len: float = (sum(d.length for d in docs.values()) / self._n_docs) if self._n_docs else 0.0

    # -- scoring ----------------------------------------------------------

    def _idf(self, token: str) -> float:
        """Robertson/Sparck-Jones IDF with the +1 smoothing that keeps it non-negative.

        A term in 1 of 200 documents scores far above a term in 150 of them, which is the
        property the flat scorer lacked: it let a ubiquitous word like ``data`` contribute as
        much as a discriminating one like ``deseq2``.

        An UNKNOWN token (df 0 — it appears only in an off-corpus candidate) gets the maximal
        IDF for this corpus rather than a KeyError. That is the honest reading: a term the
        indexed corpus never uses is maximally discriminating.
        """
        if self._n_docs == 0:
            return 0.0
        df = self._df.get(token, 0)
        return math.log(1.0 + (self._n_docs - df + 0.5) / (df + 0.5))

    def _score(self, doc: _Doc, query_tokens: Sequence[str]) -> float:
        if not doc.length:
            return 0.0
        norm = _K1 * (1.0 - _B + _B * (doc.length / self._avg_len)) if self._avg_len else _K1
        total = 0.0
        for token in query_tokens:
            tf = doc.tf.get(token, 0.0)
            if not tf:
                continue
            total += self._idf(token) * (tf * (_K1 + 1.0)) / (tf + norm)
        return total

    def rank(self, query: str, candidates: Sequence[ToolManifest]) -> list[ToolManifest]:
        """Order ``candidates`` by BM25F relevance to ``query``, best first.

        Contract, all of it load-bearing for callers:

        * **Candidates only.** The returned list is a permutation of ``candidates``. The caller
          has already authorization-filtered (see the ``authorize`` hook in
          ``ToolsRegistry.retrieve``), so surfacing a manifest that is merely *indexed* would be
          an authorization bypass, not a ranking bug.
        * **Off-corpus candidates are tolerated.** A manifest absent from the ``__init__`` corpus
          (a runtime-registered or test-constructed tool) is tokenized on the fly and scored
          against the existing IDF/average-length statistics. No KeyError, and no mutation of
          shared state — the throwaway ``_Doc`` is a local.
        * **ALL candidates come back.** top-k, score floors and never-empty semantics belong to
          the caller; a ranker that also truncated would make those policies invisible.
        * **Deterministic, load-order-independent ties.** Sort key is
          ``(-score, manifest.name)``, so equal scores — including the entire zero-scoring tail —
          resolve by name, not by manifest load order or dict insertion order. This matters
          beyond tidiness: ``find_tools`` results are CACHED, and a ranking that permuted with
          YAML discovery order would produce cache entries that disagree across processes for the
          same query (see tests/test_tool_cache_authority_tripwire.py).
        """
        query_tokens = _tokenize_query(query or "")
        scored: list[tuple[float, str, ToolManifest]] = []
        for manifest in candidates:
            name = str(getattr(manifest, "name", "") or "")
            doc = self._docs.get(name)
            if doc is None:
                doc = _Doc(manifest)  # off-corpus candidate; scored with corpus-wide statistics
            scored.append((self._score(doc, query_tokens), name, manifest))
        scored.sort(key=lambda row: (-row[0], row[1]))
        return [row[2] for row in scored]

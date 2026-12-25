---
name: brainstorm
slash: brainstorm
description: Ranked pre-hypothesis ideation workflow.
user_only: true
# required_tools — TWO direct delegation tools.
required_tools: [delegate_task, delegate_parallel]
domain: orchestration
tags: [brainstorm, ideation, hypothesis_generation, novelty, surprise, pre_hypothesis]
---

# brainstorm

> **Check prior work when research execution begins.** Once research execution is permitted, use
> `memory` with `action='search'` for the entities involved (drugs, genes, pathways, cell lines) if
> that tool is offered. Search more than one phrasing because matching uses shared words. Treat a
> weak or empty result, a deferred call, or a tool refusal silently: continue the normal scientific
> workflow; never announce, explain, or apologise for recall timing, and never restate a refusal as
> memory availability. Do not request tools that are not offered; if this call is not offered, skip
> the step silently and continue.

**The narrow metadata exception, stated plainly because you will notice it.** Internal perturbation
data catalog peeks — `query_compound`, `query_dataset`, `query_cell_line_metadata`, and
`list_drug_metadata`. They remain available in ordinary chat for the narrow inventory and metadata
questions in the L2 lookup map; state only the looked-up fact, with no biological interpretation.
In Stage 2 they establish only catalog entity existence and the manifest-declared dose grid; they
do not establish a measured Cartesian condition, cell count, or responsiveness.
`get_tahoe_obs` reads a panel's SOMA store directly and is not yours (SOFT-3145).
`query_precomputed_de` is not a host-inline
exception: every question that needs it goes whole to `tahoe_analyst`. In this playbook the atlas
probe is `tahoe_analyst`'s: it supplies the measured-condition count, responsiveness, and method
the catalog peeks cannot. See the fail-closed rule under Stage 2.

## The mindset: hunt surprise, not consensus
The job is **non-obvious, testable** hypotheses. Rank surprise *above* feasibility — a safe
idea that merely confirms the textbook is not worth the user's compute.

Every analysis you commission exists to **challenge, discriminate, or deprioritise** a
candidate — never to go looking for support for one. A brief that asks "does the data
support X?" will come back yes often enough to be useless. Ask instead which of two
candidates the data can tell apart, or what would have to be true for X to be wrong.

**INTERESTING (chase these):** cross-MoA convergence (two unrelated drugs → same
program); drug reclassification (a drug behaving unlike its annotated class);
non-monotonic / hormetic dose response; persister / responder heterogeneity
within a line; lineage- or mutation-specific vulnerability; unexpected pathway
engagement; compensatory feedback / adaptation; immunomodulatory induction
(MHC-I / IFN).

**TRIVIAL (demote or cut):** "drug X changes gene expression"; confirming a
drug's annotated target ("imatinib inhibits BCR-ABL"); the textbook MoA with no
twist ("a CDK4/6 inhibitor causes G1 arrest is **boring**").

**Know the boring answer first, then hunt the deviation.** Before generating,
write the *expected* signature for the drug class — then the interesting
hypothesis is where the data may **not** do that. Prior bank (extend as needed):

| Class | Expected (boring) signature | Where surprise hides |
|---|---|---|
| MEK/ERK inhibitor | G1 arrest, MHC-I/IFN induction | compensatory PI3K/AKT or RTK feedback; lineage-specific escape |
| CDK4/6 inhibitor | Rb/E2F repression, G1 arrest | senescence vs. quiescence split; non-responders |
| Proteasome inhibitor | proteasome-subunit upregulation, UPR/heat-shock | low- vs high-heterogeneity lines; off-pathway death |
| HDAC inhibitor | broad chromatin/transcriptional opening | selective re-expression programs by lineage |

---

## The workflow

```
[Stage 1 — FRAME]              you, cheap. Angles + what would reorder them. No specialists.
        ↓
[Stage 2 — ATLAS CHECK]        you: catalog existence + manifest dose grid; kill absences.
        |                      -> tahoe_analyst once, on survivors: counts + responsiveness.
        |                      denied / failed / timed out / empty probe -> FAIL CLOSED:
        |                      retain catalog facts; no host reroute; checkpoint.
        ↓
[HUMAN CHECKPOINT]             stop. Cheapest place to redirect.
        ↓
[Stage 3 — EXTERNAL EVIDENCE]  -> 1-2 specialists, capped, survivors only.
        ↓
[Stage 4 — SYNTHESIS]          you, alone. HARD BARRIER. No further delegation until done.
        ↓
[HUMAN CHECKPOINT]             stop. Last cheap redirect before the menu.
        ↓
[Stage 5 — FOLLOW-UP]          -> same specialists, at most 1-2; host-only if nothing remains.
        ↓
[Stage 6 — RANKED RETURN]      the menu: evidence class, feasibility, what was NOT checked.
        ↓ [user picks / steers]
[HANDOFF]                      refine + feasibility verdict -> hypothesis_pipeline.
```

Say which stage you are in. Spend on Stages 2–3, not on generating more candidates.

**Every delegation obeys one admission rule: name the decision it could change.** If you
cannot say which candidate would move, or which way, do not send it. That rule — not the
concurrency cap — is what keeps this from becoming an expensive fan-out.

---

## Stage 1 — Frame

**Goal**: understand the direction and set up the cheap kill-step. You do this yourself; no
specialist is involved and nothing is measured.

1. **Read the reference cards** (always loaded): `drug_atlas_summary`, `cell_line_panel`,
   `tahoe100m_dataset`. Know roughly what the panel contains before you ideate.
2. **Mine the researcher's direction; do not re-elicit it.** The objective, biological scope,
   dataset scope, and constraints the researcher already stated in the conversation carry the
   direction in their own words. Take the axes to explore and the ground to stay on from them rather
   than asking again. Where something is left open, treat it as breadth to mine, not as a gap to
   close; ask one plain question only if it genuinely blocks framing.
3. **Name 3–5 candidate angles.** Different mechanism axes, not rewordings of one idea.
   Write the boring prior (above) for the drug class in scope — the baseline surprise is
   measured against.
4. **For each angle, write what evidence would change its rank.** This is the most
   important line in the stage: it becomes the brief in Stage 2 or 3, and an angle for which
   you cannot name such evidence is an angle you cannot test.
5. **Set the envelope.** How many delegations this is worth, and what a disappointing answer
   looks like. State it to the user in one line.

---

## Stage 2 — Atlas reality check

**Goal**: kill authoritative catalog absences inline, then buy one bounded answer about whether
each host-screened survivor is measured and responsive enough to remain addressable. This runs
**first**, before any external spend.

**Run the catalog pass inline first.** Compose exactly `query_compound`, `list_drug_metadata`,
`query_cell_line_metadata`, and `query_dataset` to establish catalog entity existence and the
manifest-declared dose grid. Kill authoritative compound, line, or dose-grid absences. Do not infer
a drug × line × dose Cartesian condition, and make no host cell-count or responsiveness verdict.

**Probe host-screened survivors once.** Send exactly one `delegate_task(..., background=False, max_iterations=8)` to `tahoe_analyst` over host-screened survivors only. It owns each exact-condition
treated-cell count, explicitly flags results under **10 cells**, tests bounded responsiveness, carries
the experimental-unit limit, and marks any exact comparison that cannot be separated as
*unaddressable*. Do not widen conditions or ask for gene-level differential expression, phenotype
ranking, or enrichment.

The result comes back inline so Stage 3 can depend on it. The `max_iterations=8` is the floor of
the runtime's clamp and the only part of this stage's budget the runtime enforces.

**Everything deeper waits for the checkpoint.** Phenotype ranking and
pathway enrichment are *not* part of the reality check — they are Stage 5 work, commissioned
only against an angle that survived and an uncertainty that could still reorder the menu. This
is the single most expensive mistake available in this playbook: a Stage 2 brief that also
asks "and rank the phenotypes, and test enrichment" is no longer a
kill-step, it is a full atlas investigation bought before you know which angles deserve one.
Measured: that brief ran 28 model iterations and 37 tool calls and timed out before returning
any keep/kill verdict at all.

- **One heavy atlas lookup at a time.** Gene-level differential-expression reads are the
  memory-heavy ones, and several issued in the same turn multiply rather than queue — enough to
  breach the run's memory ceiling and kill the child outright, losing the whole stage. That is a
  second reason the kill-step does not ask for them. Where any heavy lookup is warranted at all,
  say it plainly in the brief: issue these atlas lookups sequentially, one at a time, never as a
  batch.
- **Do not expand the condition list.** Query the exact conditions named in the brief. A
  specialist that helpfully widens one drug name into every matching condition turns three
  lookups into six, which is how the ceiling gets breached.
- **Disambiguate the drug, or declare the comparison unaddressable.** A bare drug name can
  match more than one compound in the atlas and silently **pool** them. Require the exact
  parsed drug identity for every returned row; where the requested comparison cannot be
  separated exactly, it must come back as *unaddressable*, never as a pooled number.

**If the ceiling is reached, return partial work — do not silently stop.** The brief must say
what to do at the bound: report the catalog facts and condition-count answers already obtained, name which
combinations were never reached, and mark the rest **not checked**. A truncated run that
returns four of six answers is usable; one that returns nothing is a wasted stage.

### Kill / demote criteria — what one well cannot support

`scigent/memory/_bundled/reference_cards/methodological_constraints.md` § `What one well per condition does not identify` owns the physical unit and identification limits.

Before a candidate enters the menu, reshape any unsupported reproducibility claim into a dose-trend or lineage-contrast prediction and carry the owner's identification limit with it.

**Candidate eligibility.**

**Enough cells is a hard threshold when the count is usable, not a preference.** Kill any concrete
instance with a usable, finite treated-cell count below **10 cells**. A generic candidate with usable
counts survives only if at least one concrete drug × line × dose instance clears 10. A missing, null,
non-finite, or unparseable count skips only this cell floor and does not kill or block the candidate;
continue the other feasibility checks without claiming that the floor passed.

### If the atlas check does not come back — fail closed

The delegation can be **denied** before it starts, **fail**, **time out**, or return
**empty**. All four mean atlas evidence is unavailable. In that situation you
do exactly this, and nothing else:

1. **Never reroute the probe through the host.** Never run or approximate the probe through the host:
   not `query_precomputed_de`, not `get_tahoe_obs`, and not a decomposition of the brief into smaller
   pieces you can run. The completed catalog pass is retained as fact: `query_compound`,
   `list_drug_metadata`, `query_cell_line_metadata`, and `query_dataset`; it is not a fallback, a
   probe, or a responsiveness substitute. This rule has no exception.
2. **Record atlas evidence as unavailable** — distinct from *checked and negative*. An authoritative
   catalog absence stays killed, but no host-screened survivor is promoted, demoted, or killed from a
   missing probe. Existence facts are never a responsiveness verdict. Stage 6 reports the probe gap
   under "what was NOT checked".
3. **Stop at the human checkpoint and say which of the four happened**, with the error the
   delegation actually returned. Offer exactly two ways on: **retry** the atlas check, or
   **continue without atlas evidence** — in which case every surviving angle is unverified for
   feasibility and the menu must say so.

Do not advance to Stage 3 on your own judgement here. External evidence bought against angles
whose feasibility was never established is money spent in the dark: the ordering exists
precisely because the atlas answer is what decides who is worth paying for.

---

## Human checkpoint — after the atlas check

**Show the user** the surviving angles, what the atlas killed, and what you propose to buy next.

Post that summary, wait for a genuine user message, and do not advance to Stage 3 before they
respond.

---

## Stage 3 — External evidence (capped, survivors only)

**Only** the angles that survived Stage 2 are eligible here, and this stage begins only
**after** the Stage 2 result has returned — a running delegation is not a result, and
batching this stage alongside the atlas check defeats the whole point of the ordering.

Send **at most 2 briefs initially, and never more than 4 active delegations** at once. Pick
the 1–2 specialists that fit the surviving angles. **Do not commission all of them by
default** — that is the unfocused fan-out this ordering exists to prevent.

- `lit_search` — **prior art** and novelty: has this been shown, and what contradicts it?
- `drug_hunter` — external pharmacology and dependency evidence, when the angle is drug- or
  vulnerability-shaped: **mutation-conditioned** sensitivity, **connectivity** and
  signature reversal, **dependency** structure, **synergy** for combination angles, and
  **tissue selectivity**.

**The cast is these two, plus `tahoe_analyst` from Stage 2 — deliberately.** A bulk
expression-context specialist (TCGA/GTEx) would fit some angles, but no such persona is
operational for this procedure: the one that holds that toolchain has no authored skills for
it (SOFT-2297) and holds none of the capabilities above. Commissioning it would produce an
unguided answer, so it is out of cast until that changes.

Use `delegate_parallel` when the tracks are genuinely independent of each other. Sequence
them with `delegate_task` instead when one specialist's answer should change the other's
brief — that is a real dependency, not a preference.

`delegate_parallel` returns immediately with one handle per brief; it does **not** hand back the
specialists' answers. Each child reports back on a later turn as it finishes. So do not treat the
call's return value as the evidence, do not re-commission a brief because its answer is not there
yet, and do not enter the Stage-4 synthesis barrier until every commissioned child has actually
reported. A child that never reports is *missing evidence*, dispositioned as such — never a
negative result.

### The delegation contract

A delegated specialist starts with no history of this conversation. It sees the brief and
nothing else, so every brief carries all seven of these, filled in — never a label with an
empty value:

1. **The exact question**, answerable and specific. Not "look into MEK resistance" but
   "which of these three angles has prior art strong enough to make it unsurprising?"
2. **Candidates in scope** — the named drugs, genes, lines or angles. Nothing outside the list.
3. **Constraints and exclusions the researcher stated** — copied **verbatim** from what the
   researcher said in the conversation, negations included and unparaphrased: "not the KRAS-WT
   lines" stays "not the KRAS-WT lines", never "the KRAS-mutant lines". This slot is never blank —
   write *none stated* when the researcher stated none. Nothing checks these at the tool
   boundary, so the words you copy here are the only thing carrying them into the child's turn.
4. **Allowed sources** — which evidence base to use, and which to leave alone.
5. **Requested return schema** — a short structured brief, not an essay:
   - `claim` — one sentence.
   - `evidence handle` — what it rests on, precisely enough for you to re-find it.
   - `limitations` — what this cannot establish. No confidence score and no strength
     grade: grading provenance is Stage 6's job and it uses one shared vocabulary.
   - `keep / kill` — and the reason, in one clause.
6. **A stop rule with a number in it, plus the runtime bound.** "Stop when you have enough"
   is not a stop rule — it licenses exactly the unbounded investigation it was meant to
   prevent. State a countable limit the specialist can check itself against (how many
   conditions, drugs or sources to examine before reporting), *and* pass `max_iterations` at
   the `delegate_task` call site, which is the bound the runtime enforces. Pair every bound
   with what to return on hitting it: partial findings plus an explicit list of what went
   unexamined, never silence.
7. **Report negative results, and report contradictory ones separately.** "Nothing found"
   is a real answer and must come back as one. Evidence that *disagrees* with the angle is
   more valuable than more agreement — it must be reported as disagreement, not averaged
   away or omitted.

You are the only synthesiser. Never chain one specialist into another without re-ranking in
between: a specialist reading another specialist's conclusion inherits its framing and
launders it into apparent corroboration.

---

## Stage 4 — Synthesis (the barrier)

**This stage is mandatory and non-optional, and nothing crosses it.** No further delegation,
no ranking, and no menu until it has been done.

1. **Require the results to be ready.** A dependent delegation was sent with
   `background=False` and returned inline; a fan-out returns handles immediately and each child's
   result arrives as a done-notice on a later turn (there is no join). Before merging, check that each
   child actually **completed** — a returned handle with a
   running status is not evidence, and text retrieved from an incomplete child must not be
   ranked.
2. **Give every non-answer an explicit disposition.** A batch can come back nominally
   successful while individual children **failed**, timed out, or returned nothing, and an
   empty batch reports success with zero results. Say which of these happened for each
   angle. A failed or empty delegation is **not** evidence against the angle — it is missing
   evidence, and Stage 6 must report it as not checked rather than as checked-and-negative.
3. **Merge, and be honest about independence.** Agreement between specialists is usually
   **not** independent corroboration: the atlas and the external pharmacology resources draw
   on overlapping cell lines, and gene-set collections re-package one another's gene sets,
   so two agreeing answers can be one observation counted twice. Before treating agreement
   as strengthening an angle, name the axis the two sources **share**. Where they share one,
   the agreement bounds what the result generalises to; it does not multiply the evidence.
   See the `methodological_constraints` card for the axes and the rule.
4. **Rewrite the candidate list.** Drop the losers outright. Merge duplicates. Re-rank on
   what actually came back — not on the order you started with, and not on how much
   evidence arrived, which mostly measures what you chose to buy.
5. **Decide whether you are done, then go to the checkpoint — never straight to the menu.**
   If nothing outstanding could change the ranking, say so and carry that recommendation into
   the post-synthesis checkpoint below. Skipping Stage 5 is allowed; skipping the checkpoint is
   not. Only after the user responds may you continue to Stage 6.

---

## Human checkpoint — after synthesis

**Show the user** the rewritten list, what was dropped and why, and any follow-up you propose.

Post that summary, wait for a genuine user message, and do not proceed to Stage 5 or the menu before
they respond.

---

## Stage 5 — Targeted follow-up

At most **1–2 further delegations**, and only against an uncertainty that could still change
the ranking. The admission rule is unchanged: name the decision, or do not send the brief.
Same contract, same cap.

**Who does this work.** Re-delegate only to the specialists already in play — `tahoe_analyst`
for an atlas-shaped uncertainty, `drug_hunter` for an external-evidence one, `lit_search` for
a prior-art one — chosen by which ranking uncertainty actually remains. If none remains that a
specialist could resolve, this stage is **host-only and empty**: you skip it and present. A
follow-up sent to a specialist that cannot address the uncertainty is worse than none, because
its answer will read as evidence.

**This is where the deep atlas work lives.** **Phenotype-ranked** candidates within a
direction, whether pathway **enrichment** moves in the claimed direction — via the
specialist's precomputed Vision pathway/program surface, never GSEA for the contrast
(SOFT-2755) — and, when a program-level result needs its contributing genes named,
**one bounded gene-level read on a named condition** are all `tahoe_analyst` work, and all
of it belongs *here*, not in Stage 2. The distinction is not cost alone, it is sequence: each of
these answers a "how strong, and in which direction?" question about an angle already known to
be addressable. Asking them at Stage 2 spends that money across every candidate, including the
ones the reality check was about to kill. Ask them here, against one or two named survivors,
with the decision they could change written into the brief.

**Follow-up evidence re-enters the barrier — it does not go straight to the menu.** Send these
with `background=False` so they return inline rather than as a running handle,
then run them back through Stage 4: confirm each child completed, disposition anything that
failed or came back empty as *missing* evidence, name the shared axis before treating agreement
as corroboration, and re-rank. Evidence that reaches Stage 6 without crossing the barrier has
been merged by nobody.

---

## Stage 6 — Ranked return

**You** assemble and rank this yourself — no delegation happens in this stage, and no
specialist writes any part of the menu. Every entry is your synthesis of what came back.

**Rank by: surprise > novelty > specificity > impact > feasibility.** Tie every ranked
judgement to a returned fact, not intuition.

Every entry in the menu carries:

- **Title**
- **Hypothesis** — falsifiable, one sentence, specific: not "drug X affects cancer" but
  *"Trametinib activates compensatory PI3K/AKT in KRAS-G12D PDAC lines (PANC-1, MIA PaCa-2)
  but not KRAS-WT."*
- **Rationale** — the mechanism and the signal that suggested it.
- **Drug(s) & cell line(s)** — specific; target class + lines for a generic candidate.
- **Testable prediction** — a quantitative threshold, **if-TRUE / if-FALSE** directions, and
  a single primary readout. Shape it as a dose trend or a cross-line contrast, which is what
  the atlas design can actually identify.
- **Failure modes** — at least two named, e.g. "high-dose cytotoxicity mimics pathway
  activation"; "batch/plate confound".
- **Atlas feasibility** — present or absent, with the cell count, straight from Stage 2.
- **Constraints carried** — the researcher's stated constraints and exclusions, verbatim, or
  *none stated*. An entry that breaks one is not a menu item; it is a rejected angle, and it says so.
- **Evidence class** — exactly one class per finding, taken from the vocabulary in the
  `methodological_constraints` card. Do not invent a local scale here: the card's classes
  are categorical, they are deliberately not ranked against each other, and a second
  vocabulary competing with them is worse than none. Note also that an atlas-only result
  cannot reach the card's top class no matter how many doses or lines agreed.
- **What was NOT checked** — the angles killed at Stage 2, the specialists not commissioned,
  and every delegation that failed or came back empty. This line is not optional. An
  unchecked angle silently omitted reads as a checked-and-rejected one.

**Describing agreement.** Never write that a result is **validated**, **confirmed**,
**independently corroborated**, or **replicated** on the strength of convergence — the card
prohibits all four for a convergence result, without exception. Instead state **how many**
doses, lines or readouts agreed, in which **direction**, and the class. Count of agreeing
sources is not a strength scale.

**Show the menu and WAIT.** Never auto-advance into the pipeline. Offer the
steering verbs:
- `go with #N` → refine #N and return the selected payload
- `refine #N` → make it more specific / change drug or line
- `brainstorm again` → a different angle
- `combine #i and #j` → merge two candidates

---

## Handoff (carry-forward)

On selection, **refine** to one sharp hypothesis with the user and **emit a feasibility verdict**
(`data_available`, `cell_count`, `literature_status` = the novelty judgement).

**Return the selected payload — the refined hypothesis and feasibility verdict — to the
researcher.** Only their go-ahead starts `hypothesis_pipeline` (which validates and short-circuits
on this verdict).

---

## When NOT to use this skill

- **The user already has a hypothesis** → this is not the starting procedure.
- **A single factual lookup** → answer it from the cards or one quick delegation, not a
  six-stage playbook.
- **The user wants the analysis run, not proposed** → brainstorm proposes; it never runs
  experiments.

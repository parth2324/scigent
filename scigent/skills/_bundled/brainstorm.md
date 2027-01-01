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
[HUMAN CHECKPOINT]             stop. Cheapest place to redirect.
        ↓
[Stage 2 — EXTERNAL EVIDENCE]  -> 1-2 specialists, capped.
        ↓
[Stage 3 — SYNTHESIS]          you, alone. HARD BARRIER. No further delegation until done.
        ↓
[HUMAN CHECKPOINT]             stop. Last cheap redirect before the menu.
        ↓
[Stage 4 — FOLLOW-UP]          -> same specialists, at most 1-2; host-only if nothing remains.
        ↓
[Stage 5 — RANKED RETURN]      the menu: evidence class, feasibility, what was NOT checked.
        ↓ [user picks / steers]
[HANDOFF]                      refine + feasibility verdict to researcher.
```

Say which stage you are in. Spend on Stage 2, not on generating more candidates.

**Every delegation obeys one admission rule: name the decision it could change.** If you
cannot say which candidate would move, or which way, do not send it. That rule — not the
concurrency cap — is what keeps this from becoming an expensive fan-out.

---

## Stage 1 — Frame

**Goal**: understand the direction and set up the cheap kill-step. You do this yourself; no
specialist is involved and nothing is measured.

1. **Understand the research context.** Know the biological scope, cell lines, and datasets available 
   before you ideate.
2. **Mine the researcher's direction; do not re-elicit it.** The objective, biological scope,
   dataset scope, and constraints the researcher already stated in the conversation carry the
   direction in their own words. Take the axes to explore and the ground to stay on from them rather
   than asking again. Where something is left open, treat it as breadth to mine, not as a gap to
   close; ask one plain question only if it genuinely blocks framing.
3. **Name 3–5 candidate angles.** Different mechanism axes, not rewordings of one idea.
   Write the boring prior (above) for the drug class in scope — the baseline surprise is
   measured against.
4. **For each angle, write what evidence would change its rank.** This is the most
   important line in the stage: it becomes the brief in Stage 2, and an angle for which
   you cannot name such evidence is an angle you cannot test.
5. **Set the envelope.** How many delegations this is worth, and what a disappointing answer
   looks like. State it to the user in one line.

---

## Human checkpoint — after framing

**Show the user** the candidate angles, your assessment of what evidence would change their rank,
and what you propose to buy next.

Post that summary, wait for a genuine user message, and do not advance to Stage 2 before they
respond.

---

## Stage 2 — External evidence (capped)

Send **at most 2 briefs initially, and never more than 4 active delegations** at once. Pick
the specialist that fits the candidate angles. **Do not commission all of them by
default** — that is the unfocused fan-out this ordering exists to prevent.

- `librarian` — **prior art** and novelty: has this been shown, and what contradicts it?

**Focus the specialist cast tightly.** Commission only specialists whose capabilities directly address 
the candidate angles from Stage 1. An unfocused fan-out defeats the whole point of the ordering.

Use `delegate_parallel` when the tracks are genuinely independent of each other. Sequence
them with `delegate_task` instead when one specialist's answer should change the other's
brief — that is a real dependency, not a preference.

`delegate_parallel` returns immediately with one handle per brief; it does **not** hand back the
specialists' answers. Each child reports back on a later turn as it finishes. So do not treat the
call's return value as the evidence, do not re-commission a brief because its answer is not there
yet, and do not enter the Stage-3 synthesis barrier until every commissioned child has actually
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

## Stage 3 — Synthesis (the barrier)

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
   evidence, and Stage 5 must report it as not checked rather than as checked-and-negative.
3. **Merge, and be honest about independence.** Agreement between specialists is usually
   **not** independent corroboration: different data sources may draw on overlapping cell lines 
   and reagents, and gene-set collections re-package one another's gene sets, so two agreeing 
   answers can be one observation counted twice. Before treating agreement as strengthening an 
   angle, name the axis the two sources **share**. Where they share one, the agreement bounds 
   what the result generalises to; it does not multiply the evidence.
4. **Rewrite the candidate list.** Drop the losers outright. Merge duplicates. Re-rank on
   what actually came back — not on the order you started with, and not on how much
   evidence arrived, which mostly measures what you chose to buy.
5. **Decide whether you are done, then go to the checkpoint — never straight to the menu.**
   If no remaining uncertainties could change the ranking, say so and carry that recommendation 
   into the post-synthesis checkpoint below. Skipping follow-up work is allowed; skipping the 
   checkpoint is not. Only after the user responds may you continue to Stage 4.

---

## Human checkpoint — after synthesis

**Show the user** the rewritten list, what was dropped and why, and any follow-up you propose.

Post that summary, wait for a genuine user message, and do not proceed to Stage 5 or the menu before
they respond.

---

## Stage 4 — Targeted follow-up

At most **1–2 further delegations**, and only against an uncertainty that could still change
the ranking. The admission rule is unchanged: name the decision, or do not send the brief.
Same contract, same cap.

**Who does this work.** Re-delegate only to specialists whose capabilities directly address the remaining 
ranking uncertainties. If none remains that a specialist could resolve, this stage is **host-only and empty**: 
you skip it and present. A follow-up sent to a specialist that cannot address the uncertainty is worse than 
none, because its answer will read as evidence.

**Defer deep analysis until needed.** Ranked phenotypes, pathway enrichment, and gene-level reads 
belong *here*, not in Stage 2. The distinction is not cost alone, it is sequence: each of these 
answers a "how strong, and in which direction?" question about an angle that has already survived 
synthesis. Asking them earlier spends that money across every candidate. Ask them here, against one or two named survivors, with 
the decision they could change written into the brief.

**Follow-up evidence re-enters the barrier — it does not go straight to the menu.** Send these
with `background=False` so they return inline rather than as a running handle,
then run them back through Stage 3: confirm each child completed, disposition anything that
failed or came back empty as *missing* evidence, name the shared axis before treating agreement
as corroboration, and re-rank. Evidence that reaches Stage 5 without crossing the barrier has
been merged by nobody.

---

## Stage 5 — Ranked return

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
  the experimental design can actually identify.
- **Failure modes** — at least two named, e.g. "high-dose cytotoxicity mimics pathway
  activation"; "batch/plate confound".
- **Measured feasibility** — present or absent, with the cell count if available.
- **Constraints carried** — the researcher's stated constraints and exclusions, verbatim, or
  *none stated*. An entry that breaks one is not a menu item; it is a rejected angle, and it says so.
- **Evidence class** — exactly one class per finding. Do not invent a local scale here: use 
  standard evidence-class categories that are categorical and deliberately not ranked against 
  each other; a second vocabulary competing with them is worse than none.
- **What was NOT checked** — the angles filtered at Stage 1, the specialists not commissioned,
  and every delegation that failed or came back empty. This line is not optional. An
  unchecked angle silently omitted reads as a checked-and-rejected one.

**Describing agreement.** Never write that a result is **validated**, **confirmed**,
**independently corroborated**, or **replicated** on the strength of convergence — the card
prohibits all four for a convergence result, without exception. Instead state **how many**
doses, lines or readouts agreed, in which **direction**, and the class. Count of agreeing
sources is not a strength scale.

**Show the menu and WAIT.** Never auto-advance. Offer the steering verbs:
- `go with #N` → refine #N and return the selected payload
- `refine #N` → make it more specific / change drug or line
- `brainstorm again` → a different angle
- `combine #i and #j` → merge two candidates

---

## Handoff (carry-forward)

On selection, **refine** to one sharp, testable hypothesis with the user and **emit a feasibility 
verdict** noting whether measured data, cell count, and literature status support it.

**Return the selected payload — the refined hypothesis and feasibility verdict — to the researcher.**

---

## When NOT to use this skill

- **The user already has a hypothesis** → this is not the starting procedure.
- **A single factual lookup** → answer it from the cards or one quick delegation, not a
  six-stage playbook.
- **The user wants the analysis run, not proposed** → brainstorm proposes; it never runs
  experiments.

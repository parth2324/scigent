---
name: red_team_hypothesis
slash: red_team
description: >-
  Attack an already-held claim: kill this claim, attack my hypothesis, play devil's advocate,
  stress-test it, or ask am I fooling myself; rank claim-specific attacks, run only admitted
  evidence checks, and return a local advisory verdict.
# required_tools — ONE, a call this ORCHESTRATION procedure makes DIRECTLY: `delegate_task`
# dispatches each admitted attack to the specialist that owns its evidence.
# Excludes specialist toolchains because delegated attacks contribute `delegate_task`, never the
# delegate's tools; `load_skill` because it is ambient plumbing; the `ledger` because this skill
# never writes a program disposition; cluster tools because cluster work is offered, never
# auto-run; and prior-work `memory` because its verbatim callout is an efficiency prelude rather
# than this procedure.
required_tools: [delegate_task]
domain: orchestration
tags: [red_team, hypothesis, falsification, retrospective, orchestration]
---

# red_team_hypothesis

> **Check prior work when research execution begins.** Once research execution is permitted, use
> `memory` with `action='search'` for the entities involved (drugs, genes, pathways, cell lines) if
> that tool is offered. Search more than one phrasing because matching uses shared words. Treat a
> weak or empty result, a deferred call, or a tool refusal silently: continue the normal scientific
> workflow; never announce, explain, or apologise for recall timing, and never restate a refusal as
> memory availability. Do not request tools that are not offered; if this call is not offered, skip
> the step silently and continue.

Use this retrospective mode only for a claim the researcher already holds. It is a thin
orchestration layer over the existing methodology owners, not a new scientific method or the
prospective `hypothesis_pipeline`.

## Attack-class pointer menu

- `dose implausibility (only-at-5µM)` — `scigent/skills/_bundled/perturbation_biology_best_practices.md` § `Dose-Response Analysis`; `scigent/skills/_bundled/dataset_description.md` § `Interpreting DE results (precomputed and custom)`; `scigent/skills/_bundled/phenotype_scores.md` § `Dose-response shape`; `scigent/memory/_bundled/reference_cards/methodological_constraints.md` § `What one well per condition does not identify`
- `same-MOA non-reproduction` — `scigent/skills/_bundled/cross_validation_playbook.md` § `The routing table`; `scigent/skills/_bundled/drug_prioritization.md` § `Within-MOA outliers are leads, not errors`
- `lineage/genotype confound` — `scigent/memory/_bundled/reference_cards/methodological_constraints.md` § `Agreement that is not corroboration`; `scigent/skills/_bundled/perturbation_biology_best_practices.md` § `Cell-Line Specificity`
- `broad toxicity as selectivity` — `scigent/skills/_bundled/cross_validation_playbook.md` § `The routing table`
- `aggregation artifact` — `scigent/memory/_bundled/reference_cards/methodological_constraints.md` § `What one well per condition does not identify`; `scigent/skills/_bundled/brainstorm.md` § `Kill / demote criteria — what one well cannot support`
- `small-N subgroup` — `scigent/skills/_bundled/brainstorm.md` § `Kill / demote criteria — what one well cannot support`; `scigent/skills/_bundled/phenotype_scores.md` § `Pitfalls that change the answer`
- `signature-name-without-benchmark` — `scigent/skills/_bundled/hypothesis_pipeline.md` § `Stage 5 — Validate`; `scigent/skills/_bundled/signature_validation.md` § `Define the signature before scoring`; `scigent/skills/_bundled/signature_validation.md` § `Choose a directional benchmark`
- `timepoint mismatch` — `scigent/skills/_bundled/hypothesis_pipeline.md` § `Timepoint exception`; `scigent/skills/_bundled/phenotype_scores.md` § `Pitfalls that change the answer`

## Step 1 — Restate the held claim

Restate the researcher's existing claim as one falsifiable sentence and identify its stated scope:
perturbation/exposure, biological context, endpoint, timepoint, and predicted direction when those
are present. Separate current artifacts and completed evidence from assertions. If a missing premise
prevents a faithful attack, name it; do not silently narrow, repair, or invent the claim.

Every user-supplied number must be labeled `(user-reported, unverified)` at first use and whenever it
appears in the verdict basis. It may motivate an attack, but cannot settle the verdict.

This step is unconditional. It uses no spend, lookup, or delegation.

## Step 2 — Rank claim-specific attacks

Select the 3–5 strongest concrete attack instances that could materially change this claim, then
rank them by claim-dispositive value. The 3–5 target counts attack instances, not distinct menu
classes.

Each ranked entry names its menu class and owner pointer, explains why it applies to this claim, and
states the observation that would defeat or materially weaken the claim. Load and follow the named
owner before applying a selected class; the always-loaded `methodological_constraints` card needs no
duplicate load. If an owner disagrees with this skill, the owner wins.

If the claim does not support three honest attacks, say what is underspecified or inapplicable
instead of filling the list. Do not pad with class names or invent attacks.

This step is also unconditional. It reasons over the stated claim and already available evidence
only; it performs no substantive lookup or delegation.

## Step 3 — Run admitted attacks

Only evidence acquisition begins here.

For each admitted attack, follow its existing owner and dispatch the required evidence question with
`delegate_task` to the owning specialist. The host does not call or declare the specialist's
toolchain.

Preserve the real spend and delegation gates: Step 3 has no carve-out for red-team work.

If a call is refused, do not retry, route around, split the request to evade the gate, disguise the
request, or present an unrun check as evidence. Stop evidence acquisition on any spend or
delegation refusal.

On refusal, still return the Step-1 restatement, the Step-2 ranked attacks, a verdict from completed
available evidence only, and a plain statement of what the refused check would unlock.
User-reported numbers remain labeled and cannot settle that fallback verdict.

If the discriminating check requires cluster compute, say “this would be a cluster job” and offer
it. Never submit, launch, or wait for cluster work automatically.

## Step 4 — Render the advisory verdict and next check

Return exactly one local verdict with its evidence basis and tested/untested attack coverage:

- `refuted` only when a decisive completed attack defeats the central claim;
- `weakened` when completed evidence is materially contrary, partial, or unresolved; or
- `survives (for now)` when no completed attack defeats the claim, together with explicit tested
  and untested coverage.

Timepoint mismatch alone cannot produce `refuted`. User-reported, unverified numbers cannot settle
any verdict. `survives (for now)` is not an evidence class; retain the evidence class assigned by
`methodological_constraints` for every finding.

The verdict is local and advisory, not a program disposition. Never record a program decision from
this skill. When the researcher wants an advance/refine/replicate/stop decision recorded, route them
to `hypothesis_pipeline` Stage 6.

Render the selected check's internal cost class in researcher language as exactly one of “a quick
lookup”, “a background pass of a few minutes”, or “a cluster run”. Never print the internal class
itself or list the three alternatives in the public close.

Close with one local discriminating check in exactly this shape:

```text
Next:
- Decides: <what this check distinguishes>
- Takes: <one researcher-facing cost-band rendering>
- Would change the recommendation if: <result that changes the current verdict/recommendation>
```

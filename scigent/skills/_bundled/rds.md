---
name: rds
slash: rds
description: Recursive data intelligence — make recursive decisions over data in hand, using falsification as the method rather than the goal; every exit chooses a sharper claim, one named ask, or a check-in.
required_tools: [delegate_task]
domain: orchestration
tags: [rds, recursive_data_intelligence, falsification, hypothesis_refinement, orchestration]
---

# Recursive data intelligence

Use this standing host loop as a recursive decision procedure over data in hand. Falsification
is the method, not the goal: a killed split chooses a sharper claim, a promoted survivor chooses
one named ask, and a stuck loop chooses a check-in. Own the hypothesis, ledger, routing, spend
decisions, and visible transitions; specialists own only one bounded check at a time.

## The loop

1. **Seed.** Convert the live observation into Hn with an explicit in-group, out-group, and one discriminator with its killing condition. Keep exactly one live H and queue any mid-loop surprise.
2. **Choose one free check.** Select the cheapest applicable unused row most capable of killing the split. Run host-owned route-table rows inline; delegate only the one-gene DepMap row.
3. **Classify.** Classify each host-owned captured fact against the killing condition. For delegated DepMap, accept only the closed specialist status vocabulary and its fact; a failed or unavailable check is inconclusive.
4. **Kill or continue.** On survived-this-check, record the fact and choose another applicable unused row. On inconclusive, record the gap and try another row only if it can decide the same discriminator. On killed, ledger Hn and emit the visible kill beat.
5. **Refine.** Derive Hn+1 from the killing fact only when an unused discriminator exists. Do not ask permission for the kill or let a queued surprise preempt Hn; after about three deaths, or with no unused discriminator, check in instead of inventing another split.
6. **Promote.** Exhaust applicable quick checks, then have any named gated in-universe test run or explicitly declined before saying the free set earned a new experiment. A survivor is promoted, never confirmed.
7. **Exit.** Render the promoted survivor, compact ledger, and one named next ask; end RDS, and hand off only after an affirmative answer.

## Entry and live state

A user-named hypothesis does not select RDS by itself; an explicit `/rds`, or the researcher asking
for this kind of recursive check over data in hand, selects this procedure. Once selected, enter this
loop only when the live focus can form an in-group/out-group split.

After selection, a decision-relevant surprise produced on this arc may become the live split.
Incidental mentions, ordinary inventory or metadata questions, ordinary direct explanations, and
ordinary design or prospective-test requests are answered as ordinary chat. Never begin with an
unprompted atlas scan.

Maintain exactly one live Hn. Keep dead hypotheses in a short chat-visible list (conversation state),
and a queued surprise waits until the live split resolves. Register no rejected or declined
hypothesis durably.

## The free set

1. Tahoe metadata
2. named Tahoe DE
3. phenotypes
4. differential Vision
   The differential calculation is producer-owned: use `query_vision_scores(..., dataset="tahoe100m", relation="differential")` to select producer-stored matched-DMSO values; the reader performs no subtraction.
5. one-compound PRISM
6. one-gene DepMap

Each row is one bounded discriminator check. Surviving one row means only
`survived-this-check`; continue through applicable unused rows before promotion. Wide vocabulary
ranking, genome-wide coessentiality, L1000 sweeps, custom DE, and a new experiment are
not quick-set rows.

## Route one check

| Free-set class | Owner | Exact tool(s) | Execution |
|---|---|---|---|
| Tahoe metadata | host | `query_compound`, `query_dataset`, `query_cell_line_metadata`, `list_drug_metadata` | Run only the applicable instant metadata peek(s) inline. |
| named Tahoe DE | host | `query_precomputed_de` | Run one exact named-gene/condition stored read inline with frozen projection arguments and zero child sessions. |
| phenotypes | host | `query_phenotype_scores` | Run one exact stored phenotype check inline with `min_cells=10` and zero child sessions. |
| differential Vision | host | `query_vision_scores` with `relation="differential"` | Run one named producer-stored matched-DMSO check inline with the live split's explicit dataset (Tahoe pins `dataset="tahoe100m"`, Caspian pins `dataset="caspian"`) and zero child sessions. Never pass `relation="absolute"`. |
| one-compound PRISM | host | `query_compound`, then `prism_dose_response` | Run exact-parent `membership.prism25q2` preflight inline. On `present:true`, make one dataset-free call with its exact `name` and `lfc_threshold=-1.0`, no synonym retry, and zero child sessions. On `present:false`, emit terminal `not_screened` with zero PRISM calls. |
| one-gene DepMap | `lit_search` | `depmap_search` | Delegate one gene lookup only. |

The differential calculation for the Vision row is producer-owned: `query_vision_scores(...,
dataset="tahoe100m", relation="differential")` selects producer-stored matched-DMSO values, and the
reader performs no subtraction.

Only the one-gene DepMap row is delegated. It uses `delegate_task` and carries exactly these brief components:

- **Live split.** Current H number plus its in-group and out-group.
- **Discriminator.** The one discriminator being tested.
- **Assigned row.** The one-gene DepMap row and exactly `depmap_search`.
- **Grain.** Entity, dataset, and statistical or lookup grain.
- **Killing condition.** The predeclared result that contradicts the split.
- **Return.** The required two-field `status` and `fact` response.

The DepMap specialist must not broaden the assignment beyond the named gene.

## Classify one return

Accept only the exact status vocabulary in this return line:

status: killed | survived-this-check | inconclusive

Require the accompanying fact with source/version and grain. Reject a return that omits a status,
adds another status, or proposes the next hypothesis, check, spend decision, or experiment. A failed
or unavailable check is `inconclusive` with its fact, never `survived-this-check`. Inconclusive
evidence never kills the live hypothesis. A survived check records only that this discriminator did
not kill Hn; it is not confirmation.

## Kill and refine

Kill a contradicted live split autonomously; do not ask permission for the kill. Append Hn and its
killing fact to the short chat ledger, then show exactly this ordered beat:

Each kill appends the dead split and killing fact in the single `noted` turn-end row, and that row satisfies the host duty.

```text
Dead split: Hn — <the rejected in-group/out-group claim>
Killing fact: <the returned fact>
Next split: Hn+1 — <fact-shaped refinement>
```

Derive the next split from the killing fact only when an unused discriminator exists. If none
remains, keep the third line as `Next split: none — no unused discriminator; checking in.` A queued
surprise cannot replace the live refinement, and after about three deaths check in before inventing
another split.

## Spend gate and promotion

The spend gate decides whether a check leaves the six-row free set; it does not choose the compute venue. When a Tahoe check is batch-shaped, the owning analyst's one-script rule applies. Claim-bearing promotion remains governed by the existing analysis-authoring contract.

Run all six quick rows without asking. An inapplicable row is skipped, not relabeled or forced.
Before costly compute over already-held data, name the exact test and ask to run or decline it.
Every new experiment requires a named ask, and RDS never dispatches it. Surviving the free set alone
does not earn a new experiment. Only a promoted survivor can reach the ask.

Exhaust every applicable unused quick row. After the six classes are exhausted, name any
context-specific remaining test over already-held data and have it run or explicitly declined before
promotion; this gated seam does not turn an out-of-scope operation into a free check.
`Survived-this-check` is neither confirmation nor promotion. A surviving split becomes a promoted
survivor, never a confirmed mechanism.

## Exit to hypothesis_pipeline

Render the promoted survivor, its evidence, the compact dead-split ledger, and one named next ask,
then end RDS. This section owns only the promoted-survivor handoff. When RDS is live, do not load_skill("hypothesis_pipeline") until Exit.

Only affirmative user intent hands the promoted survivor and its evidence to `hypothesis_pipeline`.
The handoff carries only that survivor and its evidence, and only this affirmative Exit may hand off
to the unchanged `hypothesis_pipeline`. A decline ends at the RDS record in chat and registers
nothing durably.

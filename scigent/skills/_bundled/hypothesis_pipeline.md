---
name: hypothesis_pipeline
slash: hypothesis
description: Test and decide one feasible hypothesis end to end.
# Direct tools
required_tools: [delegate_task, ledger]
domain: orchestration
tags: [hypothesis, methodology, end_to_end, orchestrator]
---

# hypothesis_pipeline

> **Check prior work when research execution begins.** Once research execution is permitted, use
> `memory` with `action='search'` for the entities involved (drugs, genes, pathways, cell lines) if
> that tool is offered. Search more than one phrasing because matching uses shared words. Treat a
> weak or empty result, a deferred call, or a tool refusal silently: continue the normal scientific
> workflow; never announce, explain, or apologise for recall timing, and never restate a refusal as
> memory availability. Do not request tools that are not offered; if this call is not offered, skip
> the step silently and continue.

Program movement: use `query_vision_scores(..., dataset="tahoe100m", relation="differential")`;
Caspian uses `dataset="caspian"`.

## The 7-stage state machine

```
[Stage 1 — FEASIBILITY]  →  Can we actually test this with internal perturbation data?
        ↓ yes
[Stage 2 — ENRICH]       →  What does the literature / DepMap / PRISM say first?
        ↓
[Stage 3 — PLAN]         →  experiment_planning builds the plan
        ↓ approved
[Stage 4 — EXECUTE]      →  Run a LOCAL plan (Python-tier tools)
        ↓
[Stage 5 — VALIDATE]     →  Cross-validate (PRISM, DepMap, L1000, druggability)
        ↓
[Results-acceptance]     →  Judge the registered result and record acceptance with it
        ↓ accept only
[Stage 6 — DECIDE]       →  Advance, refine, replicate, or stop the program
        ↓ disposition recorded
[Stage 7 — REPORT]       →  Deliver the gist (a report file only on request)
```

---

## Stage 1 — Feasibility

**Goal**: confirm the hypothesis is testable with the data + tools we have.

**Carry-forward from brainstorm:** if this hypothesis arrived from the
`brainstorm` skill with a feasibility verdict attached (`data_available`,
`cell_count`, `literature_status`/novelty), **validate-and-short-circuit** — do
NOT re-run the checks below. Confirm the verdict is internally consistent
(drug/line named, and when `cell_count` is parseable and finite it is ≥ 10; a missing, null,
non-finite, or unparseable `cell_count` skips only the cell-floor decision and does not block the
candidate; and a usable atlas signal was found on **some** readout —
pathway activity, phenotype, or gene level; a gene-level result is not required and its absence
does not fail the check), **complete the
feasibility sketch below if the verdict did not already carry one**, then move
straight to Stage 2. Re-run a single check
only if a field is missing or the hypothesis was edited after the verdict was
issued.

Otherwise, run the full feasibility check:
1. **Is the perturbation in the panel?** Resolve `DATASET` from the brief or request before the
   checks. For an unscoped cross-panel membership check, set `DATASET = "both"`; once a panel is
   selected, carry that single explicit value into planning and execution rather than taking a panel
   from a tool default. Use `list_drug_metadata(drug=..., dataset=DATASET)` or
   the `drug_atlas_summary` reference card. If absent from the selected panel or panels, the
   hypothesis cannot be tested with that internal perturbation data — propose an alternative drug
   from the same class, or suggest L1000/CMap as a substitute.
2. **Are the cell lines available + biologically appropriate?** Call
   `query_cell_line_metadata` with the explicit dataset. If the user asks about a tissue absent from
   the returned roster (e.g., prostate), say so. If they ask about KRAS-mutant lines, query
   `driver_gene="KRAS"` and list only returned rows; if metadata is unavailable, state that.
3. **Is the target expressed in the relevant lines?** For mechanism claims,
   you'll need to confirm this in Stage 5 — flag it now.
4. **Are statistical assumptions met?** Single-replicate design means
   strength of evidence = dose-response monotonicity + cross-line concordance,
   NOT replicate variance. State this upfront.

**Thin feasibility sketch (every hypothesis, both paths above).** Five lines,
no more — enough to tell a testable hypothesis from an interesting one:

- **Measurable endpoint** — what would actually be read out of the internal perturbation data.
- **Relevant model** — which lines and drug make this the right place to ask.
- **Predicted direction** — which way the endpoint should move if the
  hypothesis holds.
- **Plausible negative control** — a comparison that should show nothing. Not
  the `DMSO_TF` vehicle, which is the comparator the effect is measured against.
- **Primary falsifier** — the result that would count against the hypothesis.

Keep it thin here. `experiment_planning` turns these into a real design; the
point at this stage is only to avoid ranking a hypothesis nothing could test.

**Keep the program in the session ledger.** Durable program state lives in the `ledger` tool and in
workspace files, not in chat. Before the pipeline's first delegation, record the research question
and hypothesis as a `goal` node, with the sketch's measurable endpoint, relevant model, predicted
direction, plausible negative control, and primary falsifier in its detail. That framing is what a
later turn reads back after a compaction; author it now and never reconstruct it after evidence
arrives. For each delegated experiment or validation check, add one `question` node under the goal
before dispatch.

**Pre-register every delegated step.** Its pre-registration names the question, method, expected
artifacts, any prior artifacts the child may cite, and at least one falsification criterion that
states the concrete result that would refute this step. The first step's falsification criterion
mirrors the sketch's primary falsifier without weakening, broadening, or post-hoc reconstruction.
Record it in the step's `question` node detail (or a plan file in the workspace whose path the
detail names) before execution; do not retrofit the criterion after evidence arrives.

**Author the task brief as the child's complete brief.** A child sees only `task_brief`, so put
everything the specialist needs in it: the question, the method stated as a testable comparison
followed by the constraints that decide validity, the expected artifacts, the falsification
criteria, and the workspace paths of any prior artifacts it may cite. Use a line beginning
`REQUIRED:` only when the exact procedure is part of the claim. For every claim-bearing Stage 3–5
analysis step, list every figure in the estimand-class default set among the expected artifacts,
one separate `figure:<menu-name> (unit=<unit>)` entry per logical figure; a reasoned
`no figure — <reason>` entry is legal only for non-visual, non-claim-bearing work, and omitting the
matching set from a claim-bearing brief makes it incomplete.

**Route the owner from the stage's authority.** Pick the persona from the routing instruction in the
stage being entered. For Stage 5, follow that stage's existing deference to
`cross_validation_playbook`'s **Owning persona** column; this block does not copy or reinterpret
its table.

**Covered measured-biology and validation dispatches.** In Stage 2, the measured-biology enrichment rows `expression_profile`, `depmap_coessentiality`,
`prism_dose_response`, and `l1000_connectivity_query` are covered; the `assess_druggability`
tractability row and `disease_association` clinical-context row are not covered in Stage 2, but
`assess_druggability` and `disease_association` become covered when selected as a Stage 5 validation
check. Stage 3 supplies the approved plan but is not itself a dispatch. Every Stage 4 `delegate_task`
to `tahoe_analyst` is covered, including new analyses and multi-step sub-experiments;
host-inline metadata inventory is not covered because it is not a child delegation. The pre-validated quick lookup that skips Stages 2
and 3 is host-owned and creates no delegated step, while every Stage 5
validation delegation is covered regardless of owning persona. Equivalent measured-biology or
validation delegations reached through the pipeline are covered; non-biology, report,
literature-only, and administrative steps are not. For every covered dispatch, the task brief states
the expected direction, the statistical unit, the dose/timepoint scope, the positive controls, and
the negative controls, plus a named `Inclusion/exclusion:` element. When a control or
inclusion/exclusion rule genuinely does not apply, give a reasoned explicit N/A; omission, blank
content, and unexplained N/A are missing. This is an authoring obligation, not runtime enforcement.
`experiment_planning` retains ownership of threshold selection. This complete contract is additive
to the narrower Stage 2 and Stage 5 brief lists; it neither replaces nor narrows them.

**Dispatch independent work together, dependent work in order.** Launch genuinely independent steps
with `delegate_parallel`; sequence a step whenever an earlier result could change its brief or it
would need to cite a sibling's output.

Output: lead with a verdict header — `## Feasibility: GREEN` (or `YELLOW` /
`RED`) — then a 3-5 bullet summary and the sketch. If RED (infeasible), stop and
propose alternatives. If YELLOW (partial), note caveats and proceed.

## Stage 2 — Enrich
Run a background enrichment check **only when a named answer could change the Stage-3 plan or kill the hypothesis.**
Otherwise skip Stage 2 silently: textbook hypothesis goes Stage 1 → Stage 3 with zero enrichment delegation.
On the admitted branch, call exactly once:
`delegate_task(persona="drug_hunter", task_brief=<the question>, max_iterations=8)`
It carries the question, entities, constraints, and return shape; the host does not choose
tools or sequence calls.

The task brief carries the question, entities, constraints, and return shape.

`drug_hunter` follows the owning skill, which owns tool selection and call sequencing.

## Stage 3 — Plan

**The plan is built by `experiment_planning`; load and follow it.** Pass `TARGET` and the Stage 1 sketch; retain `## Plan`; thresholds belong to `methodological_constraints`.

**On approval, follow one order: positive-control reproduction → primary
contrast → specificity → cross-line recurrence → external validation.**

**On approval, compute path decides, not Stage 4.**

## Stage 4 — Execute

**Analysis arc — after plan approval, follow these five owned steps in order:**

1. **Positive-control reproduction.** Owner: `positive_control_battery`. Reproduce the plan's predeclared applicable battery control before interpreting the novel result.
2. **Primary contrast.** Owner: the registered plan built by `experiment_planning`. Execute the approved primary contrast at its registered grain and thresholds.
3. **Specificity.** Owner: `tahoe_analyst` for the comparator read. Check genotype strata, within-atlas same-class comparators, and same-dose background.
4. **Cross-line recurrence.** Owner: `tahoe_analyst` via `perturbation_biology_best_practices.md` § `Multi-line hit calling: descriptive atlas triage`. Use its descriptive candidate-list recipe across the registered lines; do not treat cell lines as replicates or recurrence as generality.
5. **External validation.** Owner: the persona named by `cross_validation_playbook`'s **Owning persona** column. Continue to Stage 5; Stage 4 does not run external validation.

- **Custom DE / batch slices** — delegate the whole declared slice to `tahoe_analyst`; bounded scoping lookups may precede authoring, but the deliverable is one `.py` and never a chain of point calls.

- **Multi-step sub-experiments** (e.g., loop over 6 cell lines) — keep a homogeneous item loop in one child and one script. Split into separate delegations only when each coarse slice has its own fixed estimand, falsifier, controls, and outputs, no result could change a sibling brief, and no sibling citation is needed; then launch the slices together with `delegate_parallel`.

## Stage 5 — Validate

**This stage routes; it does not run checks.** The external-validation tools sit with the
specialists and none of them is yours. `cross_validation_playbook` owns the decision table —
finding type, the check that tests it, the tool that runs it, and the **Owning persona** that
must run it — and this stage does not copy that table. Call
`load_skill(name="cross_validation_playbook")`, read the table, and dispatch each warranted check
with `delegate_task` to the persona its owner column names; the drug-side legs are
`drug_hunter`'s. Take every owner from the table rather than from here — where this stage and
that table ever appear to differ, **the table wins**.

Restate the finding, the entity identifiers, the dataset and its version, the threshold, and what
you want returned in `task_brief`, because a child sees only the brief.

- Signature-dependent central claim carries a recorded directional benchmark (`pass` / `partial` / `fail`) under `signature_validation`? ✓
- Multi-cell-line recurrence assessed as descriptive triage before any generality claim? Owner: `tahoe_analyst` via `perturbation_biology_best_practices.md` § `Multi-line hit calling: descriptive atlas triage`. ✓

Before handing the current evidence to Results-acceptance, apply its signature-dependence predicate. When the live central claim is signature-dependent and no directional benchmark is recorded, dispatch the check defined by `signature_validation` with `delegate_task` to the persona that already embeds that skill (typically `tahoe_analyst`); the host must not run the specialist tools. Exploratory-labeled signature work may skip this dispatch only while it remains outside the accepted central claim; an incidental exploratory mention does not block an independently grounded advance. Once every required benchmark record is present, hand the current evidence to Results-acceptance. Do not reward a failed gate with unbounded additional analysis: the acceptance gate judges this registered result before any later disposition.

## Results-acceptance

The host applies these checks to the step it authored, using the pre-registration recorded in the
ledger and the returned evidence. It consumes the registered criterion; it does not invent a
replacement after return.

1. **Decide the registered falsifier from returned numbers.** Read the pre-registered
   falsification criteria and the returned numeric observations, claims, and outcomes. Apply the
   decision rule in `experiment_planning` under **What would falsify this**: evaluate the registered
   direction and SESOI from the CI, not the point estimate; distinguish Supported, Refuted, and
   Inconclusive/underpowered; and flag an opposite-direction large effect rather than relabeling it.
   Do not invent a threshold or treat the child's own verdict as the host judgment.
2. **Check the positive control, the directional signature benchmark, and Ns/effect sizes.** When the plan registered a positive control, quote and check whether it moved in the relevant run and line. For this gate, the central claim is the result proposition whose acceptance authorizes Stage 6 and could supply grounds for `advance`; it is signature-dependent exactly when it relies on a named or custom signature's identity, score, direction, enrichment, or similarity and removing that signature-derived evidence would leave the same proposition unsupported at the same cohort, context, grain, and direction. A signature mention is incidental when removing it leaves that proposition independently supported at the same grain. Signature work is exploratory-labeled only when the result labels it exploratory and excludes it from both the accepted central claim and the grounds for `advance`; it may omit the directional benchmark, and an incidental exploratory mention does not block an independently grounded result. For a signature-dependent central claim, quote the recorded `pass` / `partial` / `fail` directional-benchmark verdict required by `signature_validation`. When the readout conventionally has N and effect size, quote and check them. The positive-control part is N/A only when no positive control was registered; the signature-benchmark part is N/A only when the accepted central claim is not signature-dependent; the N/effect-size part is N/A only when the readout has no conventional N or effect size. Every N/A needs a reason. Missing applicable quoted values require a challenge, never an accept. A missing recorded directional benchmark on a signature-dependent central claim must be a challenge that names the absent benchmark; it is never an accept.
3. **Name an alternative or why none matters.** Identify the material alternative explanation that
   could change interpretation, or state why none matters for this registered decision. This
   assesses the returned evidence; it does not create another falsifier or unbounded analysis.

Record the outcome as a `result` node under the step's `question` node, with the acceptance outcome
and its reasons in the detail, then route exactly as follows:

- **Accept.** Only when all three checks pass, including justified N/A cases. Resolve the step's
  `question` node. Only then may the host enter Stage 6.
- **Challenge.** For one specific repairable deficiency, name it in the result detail, resolve the
  step, and add one bounded successor `question` node. Do not enter Stage 6 first.
- **Re-dispatch.** When the wrong inputs or run were used or the attempt is unusable, say so in the
  result detail, resolve the step, and add a replacement `question` node. Do not enter Stage 6 first.
- **Blocked.** Leave the step's `question` node active, note what blocked it, and retry the same step
  once the blocker clears.
- **Cold wake.** A returned result with no recorded acceptance is unjudged, must not be treated as
  accepted, and cannot authorize Stage 6. Re-read the child's result with `get_delegation_result`
  and judge it now.

The Stage-6 program disposition is a separate `decision` node, not result acceptance.

---

## Stage 6 — Decide

### Decision vocabulary

Use exactly one disposition: `advance` when the current evidence supports continuing the
registered program; `refine` when the hypothesis or method needs a bounded revision; `replicate`
when the same hypothesis needs additional evidence; or `stop` when the central claim is defeated.

### Stop and downgrade rules

| Unit | Owner pointer | Stop vs refine/replicate and authority | SCIGENT readout |
|---|---|---|---|
| Primary falsifier met | The step's pre-registered falsification criteria; `scigent/skills/_bundled/experiment_planning.md` § `What would falsify this` | Autonomous statistical `stop` when the registered primary falsifier is met. | A current, non-retracted claim/result tied to the exact pre-registered criterion and its decisive refuting observation. |
| Required control or benchmark defeats the claim | `scigent/skills/_bundled/experiment_planning.md` § `Controls`; `scigent/memory/_bundled/reference_cards/positive_control_battery.md` | Autonomous statistical `stop` when a required control/benchmark defeats the central claim. A failed or absent assay-sensitivity positive control makes the result uninformative (the owner forbids reading it as a biological negative); Stage 6 itself routes that case to `replicate`. | The named required control/benchmark, expected direction, observed outcome, and recorded pass/fail consequence. |
| Direction reversal / orthogonal evidence in the wrong direction | `scigent/skills/_bundled/cross_validation_playbook.md` § `The routing table`; `scigent/skills/_bundled/signature_validation.md` § `Choose a directional benchmark` | Autonomous statistical `stop` when the registered signed central claim is reversed. | The signed registered prediction beside the signed orthogonal readout at the owner's declared grain. |
| Signature benchmark failure | `scigent/skills/_bundled/signature_validation.md` §§ `Define the signature before scoring`, `Record the benchmark`, and `Control the claim` | Autonomous statistical `stop` when the failed benchmark invalidates a signature-dependent central claim. Partial results follow the owner's refine/replicate consequence. | Versioned signature, predeclared sign, cohort, effect direction/magnitude, test, and pass/partial/fail verdict. |
| Effect exists only at 5.0 µM | `scigent/skills/_bundled/perturbation_biology_best_practices.md` § `Dose-Response Analysis`; `scigent/skills/_bundled/phenotype_scores.md` § `Dose-response shape`; `scigent/skills/_bundled/drug_prioritization.md` § `Dose-discordant and biphasic responses` | `refine` by default to a dose-coherence discriminator. Autonomous statistical `stop` only after lower doses were inspected and are clean and the exposure is implausible with no credible potency or formulation explanation. | All release-observed dose rows for the exact condition/formulation, read as a qualitative trajectory with the matching DE/phenotype evidence. |
| Same-MOA compounds do not reproduce, without a potency/formulation explanation | `scigent/skills/_bundled/drug_prioritization.md` §§ `Salt forms and formulations have functional consequences` and `Within-MOA outliers are leads, not errors`; `scigent/skills/_bundled/cross_validation_playbook.md` § `The routing table` | Autonomous statistical `stop` only after exact formulations and potency/effective-dose explanations have been resolved; otherwise `refine`. | Exact in-atlas same-MOA compound/formulation rows across available doses, plus the owner-led MOA coherence readout and the accepted or rejected explanation. |
| Broad toxicity or mean depletion explains the claimed selectivity | `scigent/skills/_bundled/phenotype_scores.md` §§ `Reading phenotypes against DE / external data` and `Pitfalls that change the answer`; `scigent/skills/_bundled/cross_validation_playbook.md` § `The routing table` | Autonomous statistical `stop` of the selective central claim when broad killing, mean depletion, or village-composition effects explain it. | Survival/Augur/Gini and treated/control counts at the checked grain, village-composition diagnosis, and the owner-led tissue-selectivity readout. |
| Subgroup sample count is too small for the proposed indication | `scigent/skills/_bundled/phenotype_scores.md` § `Pitfalls that change the answer`; `scigent/skills/_bundled/brainstorm.md` § `Kill / demote criteria — what one well cannot support` | `replicate` to obtain adequate evidence or `refine` the claim/design; never `advance`. Autonomously stop the proposed-indication claim only when its registered evidentiary requirement cannot be met by the available design. | The owner-defined eligible subgroup and observed usable units/cells, with all points/uncertainty and the registered adequacy requirement; Stage 6 supplies no number. |
| Replicate variation is comparable to or larger than biological separation | `scigent/memory/_bundled/reference_cards/methodological_constraints.md` § `What one well per condition does not identify`; `scigent/skills/_bundled/experiment_planning.md` § `Design limits: what internal perturbation data cannot identify` | `replicate` on a registered repeat; autonomous statistical `stop` if the registered repeat still cannot separate signal from replicate dispersion. N/A when no replicate structure exists. | Replicate-level separation versus within-condition dispersion from PRISM or genuine technical plate repeats, explicitly labeled by replicate type. Never Tahoe dose CV, cross-line CV, cell count, or one-well strata as a proxy. |
| Combination adds no benefit over the active single agent | `scigent/skills/_bundled/combination_rationale.md` §§ `The falsification requirement` and `Delegation — out of scope, name the gap` | Autonomous `program_strategy` `stop` when the registered measured comparison shows no incremental benefit. If no measured comparison exists, record a deferred check and `refine`; a prediction or absence from the available scope cannot stop. | A completed, registered combination-versus-active-single-agent comparison at matched context and endpoint, with incremental benefit and uncertainty. |
| Therapeutic index, clinical crowding, IP, or development status makes the program unattractive | `scigent/skills/_bundled/clinical_safety_context.md` §§ `Clinical / competitive — pick the granularity` and `Safety — four entry points, not a chain`. Patent/IP: delegate the question to `lit_search` (that persona's system prompt owns patent/IP reading; the host does not load that prompt as a skill). | Autonomous `program_strategy` `stop` when source-labeled strategy evidence makes the program unattractive. These factors are labeled separately from assay evidence and are never converted into statistical grounds. | Source-labeled therapeutic-window/safety evidence, competitive programs and trial status, patent/IP findings, and development status, including unavailable or failed source legs. |
| No next experiment can clearly distinguish the leading hypotheses | `scigent/skills/_bundled/experiment_planning.md` §§ `Required input`, `Design limits: what internal perturbation data cannot identify`, and `What would falsify this` | If a discriminating design exists, `refine`; only the demonstrated absence of a discriminating next experiment becomes an autonomous `program_strategy` `stop`. | Whether a feasible plan can name both leading alternatives, a separating readout, divergent expected results, and a stop criterion under the stated design limits. |
| Partial or unresolved evidence | `scigent/skills/_bundled/experiment_planning.md` §§ `Plan` and `What would falsify this` | `refine` when the hypothesis/method needs bounded revision; `replicate` when the same hypothesis needs more evidence; never `advance`. | The recorded inconclusive/partial outcome, failed or deferred leg, and discrepancy class that selects the successor discriminator. |

### Timepoint exception

A weak 24-hour sensitivity correlation must NOT be a hard rejection of an otherwise credible
transcriptional hit. A timepoint mismatch can motivate `refine` or `replicate`, but cannot cause
`stop` by itself.

### Refine and replicate

Follow this procedure for every `refine` or `replicate` disposition:

1. Dispose of the current evidence first. Do not run or launch a rescue analysis before recording the current `refine` or `replicate` disposition.
2. Select the applicable discrepancy row below. If no row honestly applies, name the unresolved alternatives rather than inventing a follow-up.
3. Load and follow `experiment_planning` for the full design. Stage 6 contributes only the discrepancy, the smallest/cheapest high-information discriminator, and the persistence requirement.
4. Write the discriminator into the successor step's question. It must name the leading alternatives and the observation that separates them.
5. Write the expected result and the stop criterion into the successor's falsification criteria. Both must answer the same question at the same grain; keyword presence is insufficient.
6. Persist the successor before the turn ends as a new `question` node. A `refine` that changes the hypothesis supersedes the program's `goal` node with the revised hypothesis after recording the decision.
7. Let the host's existing `Next:` projection restate that recorded step. `Next:` or chat prose is never a substitute for the successor's ledger entry.

Use this closed discrepancy-to-discriminator mapping:

| Discrepancy | Smallest discriminating successor question | Expected-result / stop coupling | Owner pointer |
|---|---|---|---|
| Shared-well or aggregation artifact | Does the effect recur in another independently prepared experimental unit or an owner-approved non-shared unit? | Expected recurrence at the same signed grain; stop the biological claim if the effect is confined to the shared unit. | `methodological_constraints.md` §§ `What one well per condition does not identify` and `Agreement that is not corroboration` |
| Highest-dose-only effect | Is the effect coherent across all observed doses once exact formulation and plausible exposure are resolved? | Expected owner-defined coherent trajectory; stop if lower doses remain clean and exposure remains implausible without explanation. | `phenotype_scores.md` § `Dose-response shape`; `drug_prioritization.md` dose/formulation sections |
| Lineage or genotype confound | Does a pre-specified stratified re-test separate the proposed biology from lineage/genotype composition? | Expected within-stratum signed effect or registered interaction; stop/narrow if the signal disappears after stratification. | `perturbation_biology_best_practices.md` § `Cell-Line Specificity`; `cross_validation_playbook.md` § `The routing table` |
| Same-MOA non-reproduction | Do exact same-MOA formulations reproduce at potency-matched effective exposure? | Expected signed class coherence; stop if non-reproduction persists without a credible potency/formulation explanation. | `drug_prioritization.md` salt/formulation and within-MOA sections |
| Signature or orthogonal direction conflict | Does an independent, predeclared directional benchmark recover the registered sign? | Expected registered sign; stop if the benchmark remains reversed. | `signature_validation.md` directional-benchmark sections |
| Replicate dispersion | Does a registered repeat with real replicate structure separate biological groups beyond within-condition dispersion? | Expected separation beyond dispersion; stop if the registered repeat remains inseparable. | `methodological_constraints.md` one-well section; `experiment_planning.md` design limits |
| Broad toxicity / incremental-combination ambiguity | Does a matched readout distinguish selective activity or incremental combination benefit from general killing/active-single-agent activity? | Expected selective or incremental effect; stop the corresponding claim if broad toxicity or the active single agent explains the result. | `phenotype_scores.md` pitfalls; `combination_rationale.md` falsification section |

### Record the disposition

Pure statistical stops remain autonomous and cite current, non-retracted evidence. Strategy
grounds include combination-adds-nothing, therapeutic index, clinical crowding, IP, development
status, and owner-demonstrated absence of a discriminating experiment. Record every disposition as
one `decision` node under the program's `goal`: its title names the disposition (`advance`,
`refine`, `replicate`, or `stop`) and its grounds (`statistical`, `program_strategy`, or `both`);
its detail cites the evidence (the result nodes and artifact paths it rests on) and carries the
complete negative ledger. Do not request or wait for approval for a `stop`.

`both` grounds require at least one current statistical result in the evidence; `program_strategy`
may carry none. Preserve the source labels that support every strategy ground instead of converting
them into statistical evidence.

In the same reply, state `Status: stopped`; state `Grounds (program_strategy)` or `Grounds (both)`
with the source-labelled grounds; and include the complete `Negatives:` ledger. The decision node's
detail must preserve that same complete ledger so a reply lost after the write can be reconstructed.

Build one complete negative ledger: name every failed control; every refuted or direction-reversed
validation leg; every deferred or unavailable check; and every ground that caused `stop` or
`refine`. When the whole ledger is empty, write exactly `Negatives: none identified.`

A recorded `stop` ends new scientific dispatch for this program: resolve the `goal` node. Recording
results for work already in flight remains legal. To resume science, record a grounded non-stop
`decision` node first, then dispatch in a later call.

### Worked halt example

Suppose the predeclared signature expects activation in the defined genotype cohort, but the
current result records the directional benchmark in the opposite direction. Add a `decision` node
titled `stop (statistical): directional benchmark reverses the predeclared activation sign`, cite
that result node and its artifact in the detail with the negative ledger, and resolve the program's
`goal`. This records the defeated central claim and explicitly halts advancement of this program;
do not launch another analysis to rescue it.

---

## Stage 7 — Report

Give the user a **short in-chat gist** — 3-5 key-finding bullets with the SPECIFIC numbers (gene
names, log2FC, FDR, NES, OR) plus where the evidence and figures were saved in the workspace.

One of those existing 3-5 bullets must be a `Negatives:` ledger naming every failed control; every
refuted or direction-reversed validation leg; every deferred or unavailable check; and every ground
that caused `stop` or `refine`. The gist and the decision node's detail must carry the same complete
set. It may use semicolon-separated items so the gist stays within the existing bullet count. When
the whole ledger is empty, write exactly `Negatives: none identified.`

A written report is produced only on explicit user request: delegate it to `analyst` with the
recorded evidence, artifact paths, and the negative ledger in the brief, to write a report file
into the workspace. Never paste a full report into chat.

## When to depart from the pipeline

- **Pure metadata questions** — answer from cards.
- **Pre-validated quick lookups** — a known drug/line/dose may skip Stages 2 and 3. Use the host-owned stored-read path, interpret its captured rows once, and answer without delegation or a new program step. If the stored read cannot establish the answer, say what is missing rather than silently widening authority.
- **User asks for a campaign** — escalate to `launch_campaign`.

**Continuation.** Present the Stage 3 plan and wait for the user's approval before dispatch. After a
Stage 4 or Stage 5 child finishes, record the result, propose the next step, and continue only on
the user's go-ahead.

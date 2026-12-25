---
name: analysis_authoring_contract
slash: analysis_contract
description: Choose LITE for exploratory or collection scripts and FULL for claim-bearing scripts; LITE fails loudly with complete artifacts, while FULL preserves the existing durability, accounting, and provenance contract.
# required_tools: [] is deliberate: the contract remains usable outside the conditional figure-authoring branch.
# That branch explicitly calls the persona-scoped load_skill tool and fails closed when it is unavailable.
required_tools: []
domain: infra
tags: [analysis, scripts, durability, checkpointing, provenance]
---

# Analysis authoring contract

## Tier selection

Select the tier before authoring. The claim boundary—not the execution venue—picks the tier: LITE is only for exploratory or collection scripts whose outputs will not feed a recorded claim, a returned finding, or a report; FULL is mandatory for every script whose outputs will feed any of those destinations.

## LITE

LITE has exactly four requirements:
1. **One `CONFIG` block.** Put every input, analysis parameter, filter, threshold, and any stochastic seed in one `CONFIG` block; use no unexplained analysis literals.
2. **Fail loudly.** Surface every failed input, computation, table write, or plot write as a run failure; never swallow a failure or substitute a silent fallback.
3. **Keep outputs together.** Write every table, plot, and other output under `ARTIFACT_DIR`.
4. **Keep tables complete.** Save complete tables, never only selected hits.

LITE requires none of FULL's `verdict.txt`, `items.jsonl`, atomic write-then-verify/promotion, five required global gates, or run-completion checklist.

## Promotion to claim evidence

LITE output is exploratory only and cannot silently become claim evidence. Promoting a LITE result into evidence for a recorded claim, a returned finding, or a report requires rerunning the script under FULL or upgrading it to FULL and running it; copying, citing, or relabeling existing LITE artifacts is not promotion.

## FULL

FULL is the existing contract below, unchanged. Its application preamble and every following section through `Reporting negative and stopping results` remain mandatory.

Apply this contract to scientific-analysis scripts (local/sandbox/subprocess). Only closed, verified, atomically promoted final files are durable. Experimental-unit and replicate rules remain in the always-loaded `methodological_constraints` reference card.

## Declared store access

- **Declare by identity.** Declare every dataset input by stable catalog identity and treat its `access_contract` as the authority for how the store is queried.
- **State intent, not storage mechanics.** When `access_contract` is non-null, call its `canonical_query_entrypoint` with selective filters and reuse `sctahoe`/`scigent.bio_tools`; never pass the contracted descriptor's `path` to a raw reader.
- **Audit exceptional raw I/O.** Use alias-scoped `raw_io_reason` only when no existing primitive can express the required novel computation, and record the specific reason in the declaration.

## Run-completion checklist

Use `N/A — <specific plan/dataset reason>` only for inapplicable items; missing applicable evidence is FAIL.

### Question
- `question answered`
- `falsification criteria answered`

### Data
- `cohort reported from input_qc.tsv`
- `id_mapping reported when join-bearing`
- `standing exclusions + floors reported`
- `row + coverage counts reported`

### Measurement
- `unit stated`
- `N per group`
- `controls reported with outcomes`
- `FDR named with threshold`

### Result
- `artifacts non-empty`
- `complete result tables`

### Decision-ready
- `alternatives + next-experiment present`

Answer the question and each falsification criterion separately from artifacts. For join-bearing runs, report cohort expected/observed in `ARTIFACT_DIR/input_qc.tsv` and mapping dispositions in `ARTIFACT_DIR/id_mapping.tsv`; for no-join runs, each may be `N/A — no join in this run`. Report applicable exclusions/floors, expected/observed row/ID/group/coverage, and omissions. State unit, N/group, each declared control's observed outcome, and applicable FDR quantity and numeric threshold. Artifacts must be present, non-empty, and openable; `artifacts non-empty` is never N/A. Provide complete result tables, not only selected hits; non-tabular runs need a specific N/A reason. A major result is a completed principal scientific answer with a biological, chemical, comparative, prioritization, or decision-relevant interpretation, including substantiated negative, inconclusive, and partial findings; it excludes blocked or empty-handed execution, lookups/annotation-only answers, status turns, untested proposals, and bounded partials with no finding. Use six compact blocks in order: Observation (only what was measured: source/dataset, endpoint/readout, direction, quantitative effect, uncertainty, and N when applicable); Interpretation (narrowest supported claim); Alternatives (a concrete confounder/competing mechanism such as lineage, toxicity, dose, or small N, or states why none is material); Cross-validation status (agreeing, conflicting, or unavailable evidence); Decision (recommendation) (starts `advance`, `refine`, `replicate`, or `stop`; advisory specialist prose, not a host disposition, and orthogonal to `result.status`); Next experiment (check, expected outcome, and stop criterion). Only a `stop` recommendation may use exactly `none — stop criterion already met` for Next experiment.

## Plan, provenance, and retrieval

Predeclare fan-out IDs, required artifacts/gates, and minimum useful coverage. Use only curated tool/manifest or guide paths; record dataset/release/schema/grain/keys.

Before authoring any new figure code, call `load_skill(name="publication_figures_guide")`. Continue only after the full guide loads successfully. Import `scigent.plotting` for style, palette, sizes, saving, and title verification; do not inline rcParams. If `load_skill` is unavailable or the guide load fails, do not author or execute the figure portion; report it blocked. Pre-built plotting adapters remain governed by their own tool contracts; this duty applies to authored figure code and does not create a `governs_tools` claim.

The owning prompt chooses direct, sandbox, or runner from answer shape before authoring; this contract never chooses the venue. For a quick sandbox transformation, use the existing `run_python` namespace contract. For runner-admitted work, put `CONFIG` in the authored file and use the runner-provided `ARTIFACT_DIR` and `OUTPUT_DIR`.

Before analysis, fill one `CONFIG` as the single source for the seed, endpoint/sign, doses, time points, cohort filters, signature version/direction, and statistics including explicit model parameters, every threshold, and multiple-testing family; use no unexplained analysis literals. Seed every stochastic library used from `CONFIG`; recording the seed captures the stochastic input, not bit-identical results across environments. Write `ARTIFACT_DIR/session_info.json` with `CONFIG`, runtime/package versions, and explicit model parameters through mechanism 3, and put its verified path in `outputs`; the script must rerun from a clean session without hidden state. For FDR, follow `methodological_constraints`' “pass the threshold explicitly” rule. Dose/cohort filters must retain vehicle/DMSO or the plan-declared negative-control rows in saved tidy outputs.

Report numbers only from this run's received output: tool results or files read after their paths are resolved this run via curated tool/manifest. Resolving/citing an entry alone does not provide contents.

Validated contents, even undocumented precomputes, may be processed/modeled/combined/visualized; unknown lineage permits only exploratory/unresolved claims.

## Analysis modes: exact reproduction and improved rerun

1. **Declare one mode.** Every run sets exactly one durable `CONFIG["mode"]`: `exact_reproduction` or `improved_rerun`, and carries the same label in each result/report output's provenance. Run `exact_reproduction` first with the historical code, inputs, parameters, environment, and behavior as recoverable, recording every unavailable element rather than silently replacing it. Start `improved_rerun` only after that baseline completes, with every method change predeclared in the plan.
2. **Never mix modes invisibly.** Use separate `ARTIFACT_DIR`s and separately labelled outputs. An `improved_rerun` never edits the historical source, writes into the `exact_reproduction` artifact directory, or silently substitutes changed code, dependencies, parameters, or results into the baseline.
3. **Preserve both outputs when the conclusion changes.** Before either run, put the name and definition of any plan-declared headline metric in `CONFIG`. A conclusion changes only when the improved run's single `## Verdict: supported|refuted|inconclusive` differs from the exact-reproduction baseline, or that headline metric differs from its baseline. When either differs, retain and report both complete labelled outputs side by side and state the difference; other numeric drift is a note and does not trigger this rule.

## Exactly three durable accounting mechanisms

Exactly three:

1. **Failed-by-default `verdict.txt`.** Atomically initialize line one before risk as exactly `STATUS: failed (initialized; script did not complete)`; atomically finalize it as exactly `STATUS: success|partial|failed; planned: N; completed: N; failed: N; skipped: N; failed_ids: [...]; skipped_ids: [...]` from reread `items.jsonl` counts. Keep later `## Verdict: supported|refuted|inconclusive` separate from execution status. For a major result, keep that as the exactly one overall scientific verdict line, then write these six plain-label lines immediately after it and before any `## Metrics` or `## Artifact`: `Observation: <only what was measured>`; `Interpretation: <narrowest supported claim>`; `Alternatives: <concrete confounder/mechanism or why none is material>`; `Cross-validation status: <agreeing, conflicting, or unavailable evidence>`; `Decision (recommendation): <advance|refine|replicate|stop> — <advisory rationale>`; `Next experiment: <check; expected outcome; stop criterion>`. Only for `Decision (recommendation): stop`, the final line may instead be exactly `Next experiment: none — stop criterion already met`. The recommendation is advisory specialist prose, never the host's decision, and is orthogonal to `result.status`; keep per-criterion outcomes as prose below the one overall verdict.
2. **Append-only `items.jsonl`.** Each planned item (completed/failed/controlled-stop skipped) gets exactly one complete JSON line: required `id`/`status`/`stage`; optional `error`/`outputs`. Flush/`fsync`/close before the next item. Errors record exception type/stable signature after stripping volatile paths/IDs. Only verified finals enter `outputs`; reread it, not memory, for counts/ID lists.
3. **Atomic write-then-verify.** Each checkpoint/deliverable stages at a unique `<final-directory>/_incomplete/` path, never a global temp directory. Flush/`fsync`/close; verify staged size/openability; same-filesystem promote via `os.replace`; reopen final to verify existence/expected size/openability. Only verified staged files get final names and verified finals enter `outputs`.

NO nested run-summary schema, gate record, stage record, artifact inventory, plan fingerprint, or hash ledger is permitted.

## Failure boundaries and coverage

Identifier/nonempty, schema/types/keys, join-cardinality/attrition, required-control, and methodology are required global gates specified below; the always-loaded `positive_control_battery` reference card is the required-control gate's content source. They raise through top-level `error.log` traceback capture, then re-raise; never become item failure or partial success.

Fail soft only for independent items/optional renderings. On item error, append a failed line; continue only while failures stay independent. If ≥3 items OR ≥25% of attempted items fail at the same stage with the same exception type/signature, stop fan-out, append skipped lines for remaining planned IDs, and fail as a suspected design defect. Correlated failure implicates the script, not biology.

Below declared minimum useful coverage: failed run, inconclusive conclusion. Coverage never overrides correlated failure, failed required gates, or missing required artifacts. Partial claims cover only completed strata; list failed/skipped IDs/omissions.

## Required gates, specified

Exactly five required global gates:
1. **Identifier/nonempty.** Before load, declare expected row/distinct-ID counts and ID grain/namespace; then require nonempty rows and nonnull/nonblank IDs. Authority: plan + guide/manifest.
2. **Schema/types/keys.** Require guide/manifest columns/types and unique keys; re-declare grain there, carry missing keys, or raise—no synthetic row indices.
3. **Join-cardinality/attrition.** Before each join, declare relationship and expected left/right IDs, matches, unmatched IDs, output rows; validate cardinality and fail expansion/unexplained attrition. Authority: plan + guide/manifest.
4. **Required-control.** Before novel results, require an applicable `positive_control_battery` control available in context and meeting its predeclared direction, else raise; no-claim scripts declare this disposition. Authority: that card.
5. **Methodology.** Aggregate at the plan-declared experimental unit consistently with `methodological_constraints`; make no within-condition biological-replicate claims on Tahoe. Authority: that card.
Expectations are exact integers or authority-backed ranges/formulas declared before load/join, never derived from observed data; log each observed beside expected, name mismatch causes, and raise unless predeclared tolerance covers them.
Join-bearing runs require one `ARTIFACT_DIR/input_qc.tsv` [`input,metric,expected,observed,authority,status,cause`] and one `ARTIFACT_DIR/id_mapping.tsv` [`join,source,source_id,target,target_id,disposition`] per run, aggregating all named inputs/joins; mechanism 3 writes them and verified paths enter `outputs`.

## Data and checkpoint economy

For large reads, use metadata → column projection → predicate pushdown → chunking; OOM is not reliably catchable. Checkpoint prepared data, costly items, and tidy plot data as saved tables before rendering figures. Never rewrite a monolith per cheap row.

## Reporting negative and stopping results

Question-answering negative evidence means run success. Stop/pivot/refine recommendations are first-class, falsifier-tied findings. Conclusion is the layers' supported intersection; aggregation sensitivity is a result. Cite—not reproduce—`methodological_constraints` § “Evidence classes”.

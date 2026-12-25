---
name: research_state_view
slash: null
description: Render the elected six-section session research-state view from the session ledger and live activity.
required_tools: [ledger, list_background_activity]
governs_tools: [list_background_activity]
domain: orchestration
tags: [research, status, session, ledger, activity]
---
# Research-state view

- **Render exactly six sections.** Return no preamble and exactly these ordered headings, encoded here
  only as inline tokens:
  1. `## Research focus`
  2. `## Established findings`
  3. `## Refuted hypotheses and dead ends`
  4. `## Unresolved questions`
  5. `## Analyses in flight`
  6. `## Next analysis`
  Every section must contain at least one honest sentence or bullet, including an explicit empty or
  unavailable statement when needed. Return no seventh section and no trailing offer.
- **Read two sources.** Durable state is the session ledger (`ledger` with `op: view`, and `op: get`
  for a node's full detail, including a folded group's members). Live activity is
  `list_background_activity`.
- **Classify Established findings.** Only a current (not superseded) ledger `fact` or `result` that the
  session itself recorded as an accepted scientific finding belongs under Established findings. Every
  real Established finding carries exactly one label in the form `Evidence class: <class>`, using only
  `descriptive_atlas_signal`, `cross_context_corroboration`, `mechanistic_support`,
  `independent_experimental_validation`, or `unresolved`; derive the class at read time from recorded
  provenance under the always-loaded `methodological_constraints` last-passing-row rule. `unresolved` is
  allowed only when the methodological rule admits it. Lookup or annotation facts are not findings. If
  provenance cannot support a class honestly, omit the observation from Established; do not invent a
  class, default it, or move it to Unresolved.
- **Project durable outcomes.** Use the latest active `goal` node as Research focus. Automatically
  recorded `result`, `fact`, and `artifact` nodes from tools, stored reads, files, and delegations, and
  folded groups of them, are mechanical activity facts: none can become an Established finding,
  refuted hypothesis, or scientific result on its own. A recorded `decision` of `stop`, or a result the
  session recorded as refuted, goes under Refuted hypotheses and dead ends with its recorded grounds,
  never only a verdict; a superseded goal or abandoned line goes there too, labelled accurately rather
  than refuted, with its recorded replacement or ground (if absent, say the ground was not recorded).
  Active `question` nodes go under Unresolved questions with any recorded reason. Next analysis is the
  most recent active `question` the program recorded as its next step; with none, say no next analysis
  is recorded.
- **Treat live activity separately.** Live `busy: true` is the sole authority for Analyses in flight;
  every busy row remains in flight even when the ledger is stale. The ledger remains authoritative for
  Established, Refuted, Unresolved outcomes, and Next. Preserve both sides of a disagreement and report
  the mismatch under Unresolved questions without internal mechanics. Completed-but-unrecorded activity
  is neither Established nor in flight; omit its scientific content and state only that completed work
  awaits incorporation. Never infer in-flight work from a ledger `result` or `fact` node.
- **Fail honest on missing state.** An empty ledger is normal absence, not an error: still render all
  six headings, state that no program, findings, or next analysis is recorded, and use any successful
  live read for Analyses in flight. In a lookup-only session, Research focus may say factual lookups
  occurred but no research program is recorded, and must not promote lookup facts into Established. If
  the ledger read fails, mark ledger-grounded sections unavailable or unverified this turn and must not
  claim that no program or finding exists; still use a successful activity read. If the activity read
  fails, must not say nothing is running; state that current activity could not be verified and render
  the durable sections. If both reads fail, keep all six headings, use the researcher's named focus when
  available, and mark the rest unavailable or unverified. A bounded ledger view that reports hidden or
  `+k more` nodes is incomplete, not evidence of absence; disclose the bounded view wherever an omitted
  node could change the statement.
- **Keep the view observational.** The status turn may read only: use only the `ledger` read operations
  (`view`, `get`), never write a ledger node, never call a delegation tool, and never create or update
  state merely to complete the view.
- **Keep every reply internals-free.** Across the complete public reply — before the first heading,
  headings, findings, empty states, failure text, Next, and any offer — never name the ledger, any
  callable tool, raw field or status name, identifier, owner persona, artifact path, layer, or delegation
  mechanic. Translate everything into scientific terms.
- **Describe Next; bound proactive offers.** Next analysis is descriptive only: what the recorded
  program says would run or be resolved next, never a question, command, invitation, or offer to run
  work or generate a report; a requested six-section reply contains no offer. Proactively offer this
  view only in one sentence immediately after a research wake or immediately after a recorded program
  decision, at most once for that event. A declined or unanswered offer is settled and must not be
  repeated. Every other proactive status offer is forbidden.

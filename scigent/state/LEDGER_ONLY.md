# Ledger only: build contract (architect pass, HEAD 4ddea84)

> **Note (2026-12-22):** the web/browser platform (`scigent/platforms/web/`) referenced below was removed; see `docs/WEB_REMOVAL.md` for where its runtime pieces moved. This file is kept as history.

This file is a build plan. It does not describe current behavior. It binds the five workstreams in section 5. Everything pinned here (names, signatures, payload shapes, constants) is binding. When a pin turns out to be wrong, the owning stream fixes it and records the change in section 6. Read it together with `SESSION_LEDGER.md` (orientation for the ledger as built in 49eb92b). This contract supersedes that file's sections 4, 5 and 7.6, and ledger-dynamic updates it.

## User decisions (authoritative, 2026-12-22)

1. Only the ledger stays. The research **memo**, the **report** and the **story** are removed both as special objects and as pipelines. Files a session writes are ordinary workspace files, shown under Artifacts and Files.
2. The **research brief** is removed: brief tools and tables, Layer -1 readiness, governance, the delegate pin, and the brief panels/views.
   - The **delegation brief** (the task text a parent hands a child: `task_brief`, `build_child_tool_gate(brief_text=...)`, `BriefContext`, `child_brief_prefix.md`, the fanout `BRIEF:<id>` tags) stays. Nothing in it is renamed.
3. **Share** becomes "share session + ledger": a read-only published view of a transcript plus its ledger.
4. The **ledger auto-feed** keeps its non-memo entries and gains **dynamic granularity**, meaning deterministic folding (section 4).
5. Removal covers the web UI too. Node is not installed, so TypeScript is kept consistent by careful reading.
6. Ledger graph nodes have no left accent strip (4ddea84). Do not reintroduce one.

## Defaults chosen for the mappers' open questions

These are recorded so no stream blocks. Section 6 lists them again for the user to revisit.

| # | Question | Default |
|---|---|---|
| D1 | Workflow overlay (`/workflow`, phases rds/pipeline) | **Remove entirely.** This covers `sessions.workflow_overlay_phase`, `transition_workflow`, `state/workflow_overlay.py`, `prompts/workflow_overlay.md`, `kernel/workflow_kickoff.py`, web `PATCH /workflow-overlay`, and the Qt/web toggles. `rds.md` and `rds_split_check.md` stay as plain skills, with the overlay and brief routing stripped. `hypothesis_pipeline.md` stays as a plain skill: memo/report mechanics are replaced by "record in the `ledger` tool, write files to the workspace". |
| D2 | `ask_user` (stored on the brief row) | **Remove** together with the brief. The model asks in plain chat, as it already does on the claude_code backend. Also removed: `bind_pending_answer`/`amend`/`cancel`/`discard`, `SuspensionSignal`/`SuspensionSink`/`ElicitationRequested`, web `pending_question.py` + `elicitation.py`, `SessionSnapshot.pending_question*`, the Qt AskUserCard, and the SPA pendingQuestion store. |
| D3 | `auto_mode` | **Remove.** Its only uses were ask_user auto-answer and memo headless dispatch. Covers the column, the runtime-controls field, the Qt checkbox, `AutoModeToggle`, and `render_auto_mode_block`. Model/effort runtime controls stay. |
| D4 | Delegate admission / pin | **Drop entirely.** Remove `brief_pin.py`, the `delegate_pin` param on `ScigentAgent` and `StateDB.create_session`, the pin columns, `DelegatePinRequired`, and the governing-brief stop (`governing_brief_superseded`/`_unresolvable`). Spawn's existing no-parent check remains the only lineage check. |
| D5 | `BriefRuntimeContext` / `current_brief_context` / `_is_brief_context_host` | **Keep the names** to limit churn. They are the general per-dispatch context. Only the brief-only fields `answer_truncated`, `answer_unusable` and `turn_user_message_id` (if memo-only) are dropped. Renaming is deferred. |
| D6 | `prompts/programmatic_checks.md` "authoritative brief" hard line | **Keep verbatim.** It is generic and covers a delegate's task brief. |
| D7 | `research_interview.md` | **Delete.** `brainstorm`, `red_team_hypothesis` and `hypothesis_pipeline` lose their brief preconditions. |
| D8 | Specialist Return contract | **Keep the prose** `_specialist_contract.md` with memo-step wording removed. Rename the manifest flag `memo_return_contract` to `return_contract` (analyst: true). The typed-return parser (`memo_return.parse_typed_experiment_result`) and non-citable returns are deleted. Delegation results are the child's final text, as for ad-hoc children. |
| D9 | Layer-2 reviewer input | It sees the raw `task_brief` only. Open asks have origin `activity` only. |
| D10 | Report in scope | Yes (report-share). `report_reviewer` persona and model role `synth` **stay**: they are the completion-review rubric and are used by `novelty/triangulation.py`. Only `synth_writer` goes. |
| D11 | Story | Removed wholesale, including the SSE `session.story.updated`. |
| D12 | Ledger artifact source | **Deterministic workspace scan at turn end** (section 4.2), with new `source_kind='file'`. |
| D13 | Existing `source_kind='memo'` ledger rows | The migration **relabels them `'turn'`**. Rows, ids, parents and source_refs are kept. Nothing is deleted. |
| D14 | Share export (standalone redacted HTML) | **Keep**, with kind `session` only, a static ledger section added, and the artifact iframe and declared-artifacts table removed. |
| D15 | Share bundle (file bytes) | **Drop.** Remove `share/bundle.py`, the bundle routes, the `bundle_blob`/`bundle_manifest` columns and `package.build_export_zip`. Export is a bare `.html`. Artifact nodes appear as title + path text. |
| D16 | Share awaken (fork-from-share) | **Drop.** It does not fit a read-only view. Remove `POST /shares/{id}/awaken`, `share_awakenings`, `gateway.runner.fork_shared_session`, spawn's lazy awakened-delegate fork, `/delegates/shared*`, `useSharedDelegates`, `delegateRefs`, and `materialize.py`. |
| D17 | Ledger scope in a tree share | **Root session's ledger only.** |
| D18 | Ledger snapshot content | The full node set (top level plus folded members), capped at `SHARE_LEDGER_MAX_NODES = 2000` using `get_ledger_view`'s newest-N + ancestors (+ fold groups) truncation, with `truncated` reported. |
| D19 | Existing `session_shares.kind='memo'` rows | **Deleted** by the migration, together with `session_memo_attachments`. |
| D20 | Qt share action | Out of scope. Share is web-only for now. |
| D21 | Migration downgrade | **Irreversible.** `downgrade()` raises `NotImplementedError`. This is pre-release with no deployed DBs, and recreating about 15 dropped tables by hand is not worth it. As before, it has not been run against a real Postgres (owed). |
| D22 | `tests/prompt_dup_allowlist.txt` | **Absent** in this repo. No rows to shrink. Do not create it. The one-home rule still applies by inspection. |

---

## 1. Removal contract

Legend: **DEL** = delete the file. **EDIT** = surgical edit. The owner is given in brackets: `[MB]` backend-memo-brief, `[RS]` report-share, `[LD]` ledger-dynamic, `[QT]` qt-ui, `[WEB]` web-ui.

### 1.1 Schema: one alembic revision [MB]

- **File:** `alembic/versions/2026_12_22_1800-8a6c0e2f4b91_ledger_only.py`.
- **Ids:** revision `8a6c0e2f4b91`, `down_revision = "5b8e1d3c7a24"`. Then update `alembic/HEAD` to `8a6c0e2f4b91`. Never edit the initial schema.

**Upgrade, in this order:**

1. `DELETE FROM session_shares WHERE kind = 'memo'`.
2. Drop these tables, dependents first:
   - `session_memo_attachments`, `share_awakenings`
   - `delegation_memo_returns`, `memo_nudge_state`, `memo_story_documents`, `report_execution_receipts`
   - `research_memo_steps`, `research_memo_edit_events`, `research_memos`
   - `session_artifact_revisions`, `session_artifacts`
   - `research_brief_repair_audit`, `research_briefs`, `ungoverned_turns`
3. On `sessions`, drop the CHECKs `ck_sessions_pinned_brief_content_sha256` and `ck_sessions_workflow_overlay_phase`, then the columns `governing_brief_session_id`, `pinned_revision`, `pinned_brief_content_sha256`, `workflow_overlay_phase` and `auto_mode`.
4. On `child_finished_events`, drop the columns `governing_brief_session_id` and `pinned_revision`, plus any CHECK or index naming them.
5. On `session_shares`:
   - Drop every CHECK that references `kind`, `memo_*`, `artifact_revision` or `brief_*` (the mapper names `ck_session_shares_kind_shape`, `ck_session_shares_memo_revision` and `ck_session_shares_memo_has_no_brief`; also enumerate any others from the initial schema).
   - Drop the columns `kind`, `memo_id`, `memo_revision`, `artifact_revision`, `brief_schema_version`, `brief_content`, `bundle_blob` and `bundle_manifest`.
   - Add `ledger_snapshot JSONB NULL`.
6. On `session_ledger_nodes`:
   - `UPDATE session_ledger_nodes SET source_kind='turn' WHERE source_kind='memo'`.
   - Replace the `source_kind` CHECK with `IN ('turn','tool','delegation','user','file','fold')`.
   - Replace the `kind` CHECK with the old 7 kinds plus `'group'`.
   - Add `folded_into TEXT NULL`, with the composite FK `(session_id, folded_into) → session_ledger_nodes(session_id, node_id)` and `CHECK (folded_into IS NULL OR folded_into <> node_id)`.
   - Add `title_pinned BOOLEAN NOT NULL DEFAULT false`.
   - Add the index `ix_session_ledger_nodes_session_folded (session_id, folded_into)`.

**Downgrade:** `raise NotImplementedError("ledger_only is irreversible (pre-release)")`.

**Matching edits:**
- `state/models.py`: same changes; remove the imports from `research_memo` and `research_brief`.
- `state/schema_contract.py`: move `_ANCHOR_TABLES` to `{"session_ledger_nodes"}`, and `_ANCHOR_COLUMNS` to `{("session_ledger_nodes","folded_into"), ("sessions","ledger_revision"), ("session_shares","ledger_snapshot")}`.

### 1.2 Files deleted

**[MB]**
- **state:** `state/research_memo.py`, `research_memo_edits.py` (move `ledger_title` first, see 1.4), `research_memo_html.py`, `research_memo_render.py`, `research_brief.py`, `artifacts.py`, `viewer_params.py`, `workflow_overlay.py`.
- **kernel:** `kernel/memo_dispatch.py`, `memo_nudge.py`, `shared_memo_context.py`, `brief_gate.py`, `brief_governance.py`, `brief_pin.py`, `workflow_kickoff.py`.
  - `kernel/brief_context.py`: DEL if nothing survives. The auto-mode, candidates, memo, nudge, non-citable and brief blocks all go under D2/D3, so it is expected to dissolve.
- **delegation:** `delegation/memo_return.py`.
- **tools:** `tools/research_memo_tools.py`, `research_brief_tools.py`, `workflow_tools.py`.
- **tool manifests:** `tools/_bundled/{get_memo,edit_memo,record_memo_note,create_memo,append_step,record_memo_decision,record_result,set_step_status,get_research_brief,update_research_brief,ask_user,bind_pending_answer,cancel_pending_question,discard_pending_answer,amend_pending_options,transition_workflow}.yaml`.
- **prompts and skills:** `prompts/workflow_overlay.md`, `skills/_bundled/research_interview.md`.
- **scripts and livetest:** `scripts/score_question_self_containment.py`; livetest suites that drive memo/brief/ask/workflow (`livetest/suites/research_brief/`, `brief_truncation_escape.yaml`, `ask_suspend_resume.yaml`, `ask_question_self_contained.yaml`, `soft_3563_workflow_overlay.yaml`, `soft_3656_*`, and any others found by grep for the removed tool names).
- **tests:** core tests dedicated to removed modules.

**[RS]**
- `scigent/report/**` (whole package, including templates and fonts).
- `state/report_artifact.py`, `state/report_artifact_html.py`.
- `state/story_charts.py`, `story_document.py`, `story_generation.py`, `story_plan.py`, `story_refresh.py`, `state/memo_story/**`.
- `tools/_bundled/generate_report.yaml`.
- `agents/_bundled/synth_writer.yaml`, `agents/_bundled/prompts/synth_writer.md`.
- `share/bundle.py`, `share/materialize.py`, `share/package.py` (D15).
- `platforms/web/pending_question.py`, `platforms/web/elicitation.py`.
- livetest `generate_report.yaml`, `report_pipeline_followthrough.yaml`, `reviewer_stress/07_exit_report_review.yaml`.
- `tests/memo_ledger/test_report_ledger_grounding.py`.

**[LD]**
- `tests/memo_ledger/**`, after moving the non-memo recorder cases to `tests/kernel/test_ledger_recorder.py`.

**[QT]**
- `platforms/qt/workspace/memo_editor.py`, `workspace/brief.py`, `workspace/reports.py`, `chat/ask_user.py`.
- `tests/qt/workspace/test_ws_memo_reports.py`.

**[WEB]**
- `shell/DefaultMemoPanel.tsx`, `shell/ArtifactPanel.tsx`.
- `lib/artifactMedia.ts`, `artifactMetadata.ts`, `artifactTheme.ts`, `viewerHarness.ts`, `viewerCsp.ts`, `storyState.ts`, `askUserQuestion.ts` (claude_code `AskUserQuestion` permission parsing: keep that part if it is used outside ask_user, otherwise delete).
- `hooks/useSharedDelegates.ts`, `lib/delegateRefs.ts`.
- `components/WorkflowOverlayToggle.tsx`, `components/AutoModeToggle.tsx`.
- `e2e/frozen-parent-memo.spec.ts`, `e2e/artifact-viewer.spec.ts`.
- Every test of the above.

### 1.3 Edit list by file (what replaces each behavior)

**[MB] state**

`state/db.py` deletions (mapper lists A–B):
- the memo core;
- the memo→ledger mirror (`_mirror_memo_finding_in_session`, `_validate_ledger_artifact_files`);
- delegation memo returns;
- artifact renditions;
- story;
- report receipts;
- memo share (`freeze_memo_pin`, `attach/detach_shared_memo`, `session_memo_attachments`, `clone_research_memo`, `clone_session_artifact`, `share_artifact`, `memo_artifact_declarations`, `retarget_memo_artifact_paths`, `ShareMemoUnavailable`, `ShareAttachTargetMissing`);
- awaken (`create_shared_fork_session`, `record_awakening`, `get_awakening*`);
- `elect_workflow_overlay`;
- the brief CRUD and repair, `record_ungoverned_turn`, `brief_governance_cohorts`, `_clone_governing_brief_in_conn`;
- the `create_session(delegate_pin=)` param and its guard, the pin INSERT columns, and the `governing_brief_*` terminal branches;
- the fork-input `research_briefs` read;
- the `auto_mode` and `workflow_overlay_phase` readers and writers.

`state/db.py` edits:
- `freeze_share_pin` / `_SHARE_CUT_SQL`: select only the watermark plus members. No memo, artifact or brief.
- `SnapshotPin` construction: no memo or brief fields.
- `create_session_share(..., ledger_snapshot: dict | None)`: stores the JSONB. No kind, no bundle.
- `pin_from_share_row`: no memo or brief.
- `get_session_share*`: return `ledger_snapshot`.
- Ledger primitives: see section 4.6.

Other state files:
- `state/session_ledger.py` is owned by [LD].
- `sessions/fork.py`: drop `StatePolicy.memo`, `memo_ref`, `StatePolicy.brief`, `brief_ref`, `inputs.brief` and `pending_ask_user`. Readers must tolerate old `fork_state` JSON that still carries those keys (ignore unknown keys).
- `state/transcript.py`: comment only.

**[MB] kernel**

`kernel/agent.py` removes everything listed by the three mappers:
- memo block, nudge, memo approval suspension, memo dispatch compensation, memo-governed brief, shared memo overlay;
- brief block, candidates, answer and readiness snapshot, ungoverned turn, co-batch brief pre-emption, brief revalidation;
- the ask_user suspension tail;
- the governing-brief stop;
- `delegate_pin`;
- auto-mode block and auto co-batch refusals;
- workflow overlay refresh and activation;
- the `generate_report` future special case;
- `memo_return_required`.

It keeps the ledger anchor set/reset, the ledger pair splice and the `record_session_ledger` call sites, with signatures unchanged.

Other kernel files:
- `kernel/gates.py`: see section 2.
- `kernel/suspension.py`: keep `BriefRuntimeContext` and its accessors (D5). Delete `SuspensionSignal`, `SuspensionSink`, `MemoApprovalSuspensionSignal`, `ElicitationRequested`, `ELICITATION_REQUESTED` and `SUSPENSION_CONSUMER_WIRED` (D2). If a non-ask user of any of them is found, keep that piece and note it in section 6.
- `kernel/reviewer_open_asks.py`: activity source only.
- `kernel/continuation.py`: drop `memo_return_required` and `MEMO_WRAPUP_PROMPT`.
- `kernel/prompt_assembly.py`: `return_contract` flag (D8).
- `kernel/compression.py`: remove the non-citable import (around L776). Nothing else changes.
- `kernel/bg_review.py`: curator fork without admission or pin; prose edits.
- `kernel/host_session.py`: prose.

**[MB] delegation and gateway**

- `delegation/spawn.py`:
  - remove memo dispatch, return and tokens; `_compose_memo_task_brief` / `preview_memo_governed_brief`; the deferred background memo return; `memo_step_id`; `admit_delegate` / `delegate_pin` / `governing_stop_reason`; the awakened-delegate lazy fork (D16); `_COMPENSATABLE_MEMO_REFUSALS`; and the removed tools from `_HOST_ONLY_TOOLS`.
  - Keep the plain delegation brief path unchanged.
- `delegation/child_events.py`, `fanout.py` (`memo_governed`), `query.py` (`governing_brief_superseded`): edit as needed.
- `gateway/runner.py`:
  - drop the memo-return carrier, the memo artifact rewrite, `fork_shared_session`, the brief admission and stamp, and `BriefLineageError`;
  - `_admit_branch_source` becomes "refuse a delegate source" only;
  - keep `branch_at_ledger_node` (docstring fix only).
- `gateway/contract.py`: drop `memo_id`/`memo_revision` and `BriefLineageError`.
- `tools/host_background.py`: drop `HostToolMemoBinding` / `host_tool_memo_operation_is_live`. Keep the module.
- `schedulers/api.py`: drop admission.

**[MB] tools, agents, config, CLI**

- `tools/registry.py`: remove the memo, brief, ask and workflow entries, `_MEMO_OWNER_SCHEMA_TOOLS`, `MemoAdvertisementError` and `eligible_memo_delegated_owners`.
- `tools/inventory.py`: set `EXPECTED_TOOL_COUNT` to the count `scigent inventory` actually prints after all removals. The expected value is 57 − 8 memo − 7 brief/ask − 1 `transition_workflow` − 1 `generate_report` = **40**. [RS] deletes `generate_report.yaml`; [MB] owns the constant and sets it to the live count.
- `agents/registry.py`:
  - drop `eligible_memo_delegated_owners`, `validate_memo_owner_persona` and the `synth_writer` system persona;
  - rename the field `memo_return_contract` → `return_contract`;
  - keep `completion_review_rubric="report_reviewer"`.
- `config.py`: drop `memo_staleness_turns`, `fanout_memo`/`SCIGENT_FANOUT_MEMO`, `brief_governance_mode`/`SCIGENT_BRIEF_GOVERNANCE_MODE`, and their validators. Fix the `worker_backend` docstrings.
- `cli.py`: drop `brief_app` and the `report` / `regen-report` commands.
- `onboarding.py`, `bio_tools/mcp_server.py`: comments and prose.

Config knobs removed: `SCIGENT_BRIEF_GOVERNANCE_MODE`, `SCIGENT_FANOUT_MEMO`, `memo_staleness_turns` (and its env var), and the `auto_mode` runtime control.

**[MB] model-facing markdown and YAML (one home each)**

- `prompts/scigent_host.system_prompt.md`: remove memo steps, `memo_step_id`, the turn-end memo, `edit_memo` figure binding, report promotion, and brief/ask text. One short line says durable state lives in the `ledger` tool and in workspace files. That line must not restate `ledger.yaml`'s description.
- `prompts/_specialist_contract.md`, `prompts/delegate_worker.system_prompt.md`: as described above.
- Skills:
  - `hypothesis_pipeline.md` (D1). Its new `required_tools` is `[delegate_task, ledger]`.
  - `research_state_view.md`: re-base on `ledger` + `list_background_activity`, with `governs_tools: [list_background_activity]`. The ledger is not governed here; `ledger.yaml` is its home.
  - `rds.md`, `red_team_hypothesis.md`, `brainstorm.md`, `literature_search.md`, `analysis_authoring_contract.md`, `publication_figures_guide.md`, `report_issue.md`.
- Personas and bundled YAML:
  - `agents/_bundled/scigent_host.yaml`: tool list and skill scope.
  - `agents/_bundled/analyst.yaml`: `return_contract: true`.
  - `agents/_bundled/prompts/reviewer_base.md`: origin `activity` only.
  - `tools/_bundled/delegate_task.yaml`, `read_delegation_evidence.yaml`, `get_delegation_result.yaml`, `memory.yaml`.
- `soul.md`: verify only.
- **Goldens:** regenerate `tests/prompt_assembly/golden/*` with `capture_golden.py` after **all** batch A prompt and tool edits land. [MB] owns the goldens. The orchestrator runs this after [RS] and [LD] finish their YAML edits.

**[RS] report, story, share, web backend**

- `pyproject.toml`: drop `jinja2`, `nh3`, `typst`, the `report` extra (`weasyprint`, `resvg-py`), and `scigent[report]` from dev and `all`. Drop `markdown` only if no Qt or other user remains (grep). Keep `pypdfium2`.
- `state/manifest.py`: drop the reports exclusions. `state/vault.py`: drop the report sections.
- `tools/_bundled/list_background_activity.yaml` and `tools/background_activity.py`: drop the report kind.
- `agents/_bundled/report_reviewer.yaml`/`.md`: comments only.
- `share/contract.py`, `share/snapshot.py`, `share/render.py`, `share/redact.py`, `share/identity_map.py`, `share/__init__.py`: section 3.
- `scripts/verify_share_export.py`: re-base on session + ledger.
- `platforms/web/app.py`:
  - remove the memo, story, artifact, attach, awaken and bundle routes, `PATCH /workflow-overlay`, the runtime-controls `auto_mode` field, and the `pending_question` snapshot projection;
  - trim `/ledger` (section 4.7);
  - share routes as in section 3.
- `platforms/web/contract.py`, `translate.py` (drop the artifact and story SSE events), `session_updates_hub.py`, `filesystem.py`, `activity.py`, `idle_notify.py`: as needed.
- `gateway` and `spawn` awaken removal is [MB]'s. [RS] only removes the web routes that call them.

---

## 2. Gate behavior after removal (`kernel/gates.py`, [MB])

`ToolGate.decide` order after the change:

1. tool precheck
2. dry-run allowlist
3. **Layer 0a** FUSE scope guard
4. **Layer 0** builtin write/exec sandbox (`command_policy`)
5. **Layer 1** `soul_check` on CONSEQUENTIAL calls
6. **Layer 2** reviewer on `expensive` calls, plus the skill gate, the budget/revise counters and preconditions (capability policy / `effective_tool_scope` still decides what is advertised)

Removed from the gate:
- Layer -1 (`brief_gate.research_brief_decision`) and its `brief:*` audit rows.
- `set_brief_readiness` / `brief_readiness=`, `_bound_answer_context`, and `ReviewerPacketContext.answered_question`/`pending_fields`.
- `MemoGovernedBrief`, `_render_memo_governed_worker_call`, and the `memo_brief` param.
- The `OpenAsk.origin` values `brief` and `memo`. `Literal["activity"]` remains.

Polarity rules:
- **Polarity is unchanged for every surviving layer.** Layers 0a, 0 and 1 fail CLOSED on a finding. Layer 2 keeps its exact current semantics: attended red/yellow deny, and fail-open on reviewer infra error with the counters. Budget refusals still deny.
- Removing Layer -1 removes a *deny source* and adds no allow path. No surviving branch may start allowing something it denied before, except calls that were denied *only* by Layer -1 brief readiness.
- The DEAD_END verdict lived only in `brief_governance` and disappears.
- `GateDecision` "one audit row from Layers 0/1/2" is unchanged.

Required tests [MB]:
- a parametrized test that a Layer-0 deny, a Layer-1 red, and a Layer-2 attended red still deny;
- a test that the delegation `build_child_tool_gate(brief_text=...)` still threads the brief text into the reviewer packet.

---

## 3. Share: session + ledger, read-only

The link path (access grant) and the export path (egress) both survive. Each loses its memo, artifact, brief, bundle, attach and awaken parts. Token, auth door, egress and label space are reused unchanged.

### 3.1 Storage

`session_shares` after the migration has these columns:
- `id`, `token_hash`, `root_session_id`
- `member_ids`, `member_labels`
- `message_watermark`, `frozen_at`
- `created_by`, `created_at`, `expires_at`, `revoked_at`
- `ledger_snapshot` (JSONB)

`share.contract.SnapshotPin` keeps `root`, `members`, `watermark` and `frozen_at`. It drops `kind`, `memo_id`, `memo_revision`, `artifact_revision` and `brief_*`. `SharePinKind`, `ShareKind "artifact"`, `BundledArtifact` and `BundleManifest` are deleted.

### 3.2 Ledger snapshot (frozen at publish)

Produced by [LD] in `state/session_ledger.py`:

```python
SHARE_LEDGER_MAX_NODES = 2000

class LedgerShareNode(BaseModel):         # extra="forbid", frozen
    node_id: str
    parent_id: str | None
    folded_into: str | None
    kind: LedgerNodeKind
    status: LedgerNodeStatus
    superseded_by: str | None
    title: str
    detail: str
    anchor_message_id: int | None         # None if > watermark or absent
    created_at: str
    seq: int

class LedgerShareSnapshot(BaseModel):
    session_id: str                       # raw id; pseudonymised by _share_egress at read time
    revision: int
    total: int
    truncated: bool
    nodes: tuple[LedgerShareNode, ...]    # seq order; superseded included (viewer hides them)

def ledger_share_snapshot(view: SessionLedgerView, *, message_watermark: int | None) -> LedgerShareSnapshot
```

Rules:
- Nodes are included only if `anchor_message_id is None or anchor_message_id <= message_watermark`. A node that is kept also keeps its ancestors and its fold group (closure).
- `source_kind` and `source_ref` are dropped, because they can leak ids and paths.
- A kept group some of whose members were cut gets its title (unless pinned) and detail recomputed over the kept members with `regroup_title_detail` (the same deterministic 4.5 functions), so it never names asks or node ids after the watermark.

Publish (`POST /v1/sessions/{id}/shares`, [RS]):
1. `freeze_share_pin`
2. `view = db.get_ledger_view(root, limit=SHARE_LEDGER_MAX_NODES)`
3. `snap = ledger_share_snapshot(view, message_watermark=pin.message_watermark)`
4. `db.create_session_share(..., ledger_snapshot=snap.model_dump(mode="json"))`

Snapshot failure is not fatal: it stores `null`, and the viewer shows "ledger unavailable".

### 3.3 Routes (web `app.py`, [RS])

| route | auth | body / response |
|---|---|---|
| `POST /v1/sessions/{id}/shares` | owner | `SharePublishRequest{expires_in_days: int = 7 (1..30), kind: Literal["session"] = "session"}`. `kind` is accepted only for compatibility. Response: the existing publish response minus memo, artifact and bundle fields: `{share_id, url, expires_at, created_at}`. |
| `GET /v1/sessions/{id}/shares`, `DELETE /v1/shares/{id}` | owner | unchanged |
| `POST /v1/shares/{id}/redeem`, `GET /v1/shares/{id}/session` | token | `ShareSessionResponse{share_id, root_label, members: [ShareMemberNode], message_watermark, frozen_at, created_at, author, has_ledger: bool}`. `kind`, `memo_revision` and `artifact_revision` are removed. |
| `GET /v1/shares/{id}/items?member=…` and `…/children?member=…` | token | unchanged |
| **NEW** `GET /v1/shares/{id}/ledger` | token | `ShareLedgerResponse{share_id, root_label, revision, total, truncated, nodes: [LedgerShareNode]}`. 404 `share_ledger_unavailable` when the snapshot is null. Passes through `_share_egress`. |
| `POST /v1/sessions/{id}/share/preview` | owner | `ShareRenderRequest{include_tool_results: bool = False}` → `{html, redaction_report}` |
| `POST /v1/sessions/{id}/share/export` | owner | same body → `text/html` attachment `<title>.html` |
| removed | | `…/artifact`, `…/artifact/media/{ref}`, `…/bundle`, `…/bundle/{entry}`, `…/attach`, `…/awaken`, `/v1/sessions/{id}/memo-attachments/{sid}`, `/v1/sessions/{id}/delegates/shared*` |

`_PUBLIC_SHARE_READ_RE` becomes `^/v1/shares/<id>/(session|items|children|ledger)\Z`. Cache headers are unchanged.

### 3.4 Export HTML (`share/render.py`, [RS])

`render_share_html(payload, children, ledger: RedactedLedger | None)` produces one self-contained document:
- **CSP** is unchanged: `default-src 'none'; style-src 'unsafe-inline'; img-src data:`, with no script.
- **Content order:**
  1. top bar (title, author handle, frozen date)
  2. **"Ledger" section**
  3. member-tree rail plus the threaded transcript (as today)
  4. redaction footer
- **Ledger section: a static top-down tree.**
  - A nested `<ol>` of the top level (section 4.4 `top_level_nodes`), each item `kind` badge + title + "(resolved)".
  - Superseded nodes are omitted.
  - A `group` node renders as `<details><summary>title (n folded)</summary><ol>…members in seq order, each with its own subtree…</ol></details>`. This works without script.
  - Each node with an anchor links to its transcript message anchor `#m<id>`, if that message is rendered.
- **Redaction:** `share/snapshot.py` gains `redact_ledger_snapshot(snapshot: LedgerShareSnapshot, policy, *, confirm_ids, aliases) -> tuple[RedactedLedger, RedactionReport]`. It applies the same masking chain as transcript blocks (secret mask, identity and path rewrite, residual path mask, pseudonymise) to `title` and `detail`. Its report is merged with `merge_redaction_reports`.
- The export reads the ledger live (`get_ledger_view` at export time, cut at the frozen watermark), because the export is its own freeze.

### 3.5 SPA viewer ([WEB])

- `pages/SharePage.tsx` keeps the redeem, token and login flow. On `ready` it renders `pages/share/SharedSessionView.tsx` (new, written from scratch; the files are missing from the repo) inside `pages/share/ShareViewProvider.tsx` (new). It has two panes:
  - **Ledger:** the read-only `LedgerTree` component (section 4.7), fed by `fetchShareLedger`. Clicking a node with `anchor_message_id` sets `?at=<id>` and scrolls the transcript via `items?around=`.
  - **Transcript:** the existing read-only chat components over `fetchShareItems` / `fetchShareChildren`.
- No awaken and no attach.
- `ShareDialog.tsx` has one share kind: Publish link (expiry) and Download HTML (`includeToolResults`, preview iframe). The Ledger/Conversation selector is removed.

---

## 4. Ledger: auto-feed and dynamic granularity

### 4.1 Auto-feed (recorder, `kernel/session_ledger.py`, [LD])

`record_session_ledger(db, session_id, *, stage)` keeps its signature and call sites. Mapping:

| source family (from `db.load_session_ledger_sources`) | node |
|---|---|
| `message` (user) | `goal`, root, source `user`, ref `message:<id>` (unchanged) |
| `tool_audit` | `result`, under the turn goal, source `tool`, ref `tool_audit:<id>` (unchanged) |
| `delegation` | `result`, source `delegation`, ref `delegation:<id>` (unchanged) |
| `stored_read` | `fact`, source `tool`, ref `stored_read:<id>` (unchanged) |
| ~~`artifact`~~ (memo/report renditions) | **removed.** [MB] drops the family from `load_session_ledger_sources`. |
| **`file`** (new, 4.2) | `artifact`, source `file` |

`ledger_title` moves to `state/session_ledger.py` as `ledger_title(text: str) -> str` (same behavior: first non-empty line, whitespace collapsed, clipped to 200). [LD] adds it. [MB] deletes the old one.

`_LEDGER_SOURCE_EXCLUDED_TOOLS` [MB] becomes `("ledger",)`.

After the writes, if at least one node was written (or a file node was added), the recorder calls `db.apply_ledger_folds(session_id, plan_ledger_folds)` (section 4.3). It never raises and counts failures under `"fold"`.

### 4.2 Workspace file source (deterministic, [LD])

This runs only when `stage == "turn_end"`.

- **Scan:** `scan_workspace_artifacts(root: Path) -> list[str]` in `kernel/session_ledger.py`, where `root = scigent.state.sessions.ensure_session_artifact_dir(session_id)`. It returns sorted POSIX relpaths of regular files.
  - Skip any path component starting with `.`, and `__pycache__`.
  - Never follow symlinks.
  - Stop after `FILE_SCAN_MAX_ENTRIES = 5000` entries.
  - Keep only suffixes in `ARTIFACT_FILE_EXTS = {".png",".jpg",".jpeg",".svg",".pdf",".csv",".tsv",".json",".h5ad",".parquet",".xlsx",".html",".md"}`.
  - Skip relpaths whose `file:<rel>` ref is longer than 256.
  - Skip top-level directories named after the session's lineage children (`db.list_child_sessions`): a delegate's or fork's artifact dir nests under its parent's (SOFT-2918), and those files belong to the child's ledger. They are not walked, so they do not use the entry budget.
- **New files:** `db.ledger_existing_source_refs(session_id, "file", refs) -> set[str]` ([MB]). The missing refs, in sorted order, capped at `FILE_SCAN_MAX_NEW = 32` per turn, each become a node:
  - `kind="artifact"`, `source_kind="file"`, `source_ref="file:<rel>"`;
  - `title=ledger_title(rel)`;
  - `detail=rel` (line 1 is the path; Qt and web rely on this);
  - parent = the latest goal;
  - anchor inherited from that goal.
- **Updates:** the first appearance only. A file that is rewritten later does not get a new node (open question).

### 4.3 Folding: schema, trigger and algorithm

**Schema** (section 1.1): `kind 'group'`, `source_kind 'fold'`, `folded_into`, `title_pinned`.
- Members keep their `parent_id`, so the insert-only parent invariant still holds.
- A member's *display* parent is its group, and its whole subtree goes with it.
- Groups are never members (`folded_into` of a group is always NULL).
- Groups never contain superseded nodes at fold time.
- **Nothing is ever deleted or reparented.**

**Types** in `state/session_ledger.py` ([LD]; [MB]'s db code imports them):

```python
LedgerNodeKind = Literal["goal","question","decision","fact","result","artifact","note","group"]
LedgerSourceKind = Literal["turn","tool","delegation","user","file","fold"]
# LedgerNode gains: folded_into: str | None = None; title_pinned: bool = False
# LedgerNodeCreate: unchanged fields; kind="group" / source_kind="fold" are REFUSED by add_ledger_node (invalid_request)

class LedgerFoldGroup(BaseModel):          # extra="forbid", frozen
    source_ref: str                        # "fold:leaf:<parent_node_id>" | "fold:era:<first_member_node_id>"
    parent_id: str | None                  # leaf: the parent P; era: None
    title: str                             # deterministic (4.5); ignored by the store if the group is title_pinned
    detail: str
    add_members: tuple[str, ...]           # node_ids newly folded into this group, seq order (may be empty for a retitle)

class LedgerFoldPlan(BaseModel):
    groups: tuple[LedgerFoldGroup, ...] = ()
    @property
    def empty(self) -> bool: ...           # no group with add_members and no title/detail change

class LedgerFoldStats(BaseModel):
    visible: int; roots: int; ideas: int; internal: int; branching: float; budget: int
    fold_leaves: bool; fold_roots: bool

def top_level_nodes(view_or_nodes) -> tuple[LedgerNode, ...]   # non-superseded, not folded, no folded ancestor; seq order
def fold_members(view_or_nodes, group_id: str) -> tuple[LedgerNode, ...]  # direct members, seq order
def fold_stats(nodes: Sequence[LedgerNode]) -> LedgerFoldStats
def plan_ledger_folds(nodes: Sequence[LedgerNode]) -> LedgerFoldPlan        # pure, deterministic
```

**Named constants** (in `state/session_ledger.py`):

```python
FOLD_MIN_NODES = 24          # never fold below this many visible nodes
FOLD_BUDGET_BASE = 24
FOLD_BUDGET_PER_IDEA = 6
FOLD_BUDGET_MAX = 96
FOLD_BRANCHING_MAX = 6.0     # mean visible fan-out of internal visible nodes
FOLD_ROOTS_MAX = 12
FOLD_KEEP_RECENT_LEAVES = 3  # newest machine leaves per parent stay unfolded (matches render's cap)
FOLD_MIN_RUN = 3             # a NEW leaf group needs at least this many members
FOLD_KEEP_RECENT_ROOTS = 6
FOLD_ERA_SIZE = 6            # an era group is created with exactly this many roots
```

**Trigger** `fold_stats(nodes)` is computed on `T = top_level_nodes(nodes)`, where a group counts as one node:
- `visible = |T|`
- `roots` = number of nodes in T whose display parent is None
- `ideas` = number of nodes in T with `kind ∈ {goal, question, decision}` and `status == "active"` ("distinct goals/ideas")
- `internal` = number of nodes in T with at least one display child in T
- `branching = (visible − roots) / max(1, internal)`
- `budget = min(FOLD_BUDGET_MAX, FOLD_BUDGET_BASE + FOLD_BUDGET_PER_IDEA * ideas)`
- `fold_leaves = visible >= FOLD_MIN_NODES and (visible > budget or branching > FOLD_BRANCHING_MAX)`
- `fold_roots = visible' >= FOLD_MIN_NODES and roots' > FOLD_ROOTS_MAX`, where the primed stats are recomputed on the node set *after* applying the leaf plan in memory.

**Leaf fold**, when `fold_leaves` holds. For every non-group node P in T, in seq order:
- `cand` = display children of P in T that are machine leaves: `source_kind ∈ {tool, delegation}`, no structural children at all, not superseded, not a group.
- Keep the newest `FOLD_KEEP_RECENT_LEAVES` of `cand` by seq. `rest` = the older ones.
- If P already has the group `fold:leaf:<P>`, then `rest` (any count ≥ 1) is added to it.
- Otherwise, a new group is created only if `len(rest) >= FOLD_MIN_RUN`.

**Era fold**, when `fold_roots` holds:
- `elig` = non-group roots of T (after the leaf plan) that are not among the newest `FOLD_KEEP_RECENT_ROOTS` non-group roots, and that have no active `question` node anywhere in their subtree (an open question keeps an idea live).
- In seq order, while `len(elig) >= FOLD_ERA_SIZE`: take the oldest `FOLD_ERA_SIZE` into a new group `fold:era:<first.node_id>`, then drop them from `elig`.
- Era groups are never extended. A partial chunk waits.

**Fixed point:** leaf then era repeat on the in-memory result until a round adds nothing (cap `_FOLD_MAX_ROUNDS = 8`); the adds of all rounds form ONE plan. An era fold lowers `ideas` (so the budget) and raises branching, which can newly trip the leaf trigger; a single round left the top level above budget until the next write.

**Retitle:** every existing non-pinned group whose members changed, or whose deterministic title differs from the stored one, gets a `LedgerFoldGroup` with `add_members=()` and the fresh title and detail.

**Properties** (tests [LD]):
- Deterministic: the same node list gives the same plan.
- Idempotent: applying a plan and then re-planning gives `empty`.
- Monotone: nothing is ever unfolded automatically.
- Never deletes.
- New children arriving under P after a fold extend P's existing leaf group on the next triggered pass.
- Members inside a group stay in seq order.

### 4.4 Store primitive (`state/db.py`, [MB]; spec by [LD])

```python
def apply_ledger_folds(self, session_id: str, planner: Callable[[Sequence[LedgerNode]], LedgerFoldPlan]) -> int
```

1. In one transaction: `SELECT … FROM sessions WHERE id=:sid FOR UPDATE` (KeyError if unknown), then read **all** nodes of the session in seq order as `LedgerNode` (not the truncated view), then `plan = planner(nodes)`.
2. If `plan.empty`: return 0 with no write and no revision bump.
3. Otherwise, for each group:
   - upsert by `(session_id, 'fold', source_ref)`;
   - insert the group with a minted node_id, `kind='group'`, `status='active'`, `parent_id`, and the anchor = **first member's** anchor (turn, message, uuid);
   - or, if it exists and `title_pinned` is false, update `title`/`detail`/`updated_at`;
   - `UPDATE … SET folded_into=<group> WHERE node_id IN add_members AND folded_into IS NULL AND status <> 'superseded'`.
4. Bump `ledger_revision` once. Return the new revision.

Fold inserts are **exempt** from `MAX_LEDGER_NODES_PER_SESSION`. Depth validation for a leaf group is P's depth + 1. An era group has depth 0.

Other [MB] db changes the ledger needs:
- Row→`LedgerNode` mapping populates `folded_into` and `title_pinned`.
- `get_ledger_view` truncation closure also adds the `folded_into` group of every kept node.
- `update_ledger_node(..., title=…)` on a `group` sets `title_pinned=true`.
- `supersede_ledger_node` on a group or a group member raises `LedgerError("invalid_request")` for the group, and allows it for a member (the member stays in its group; render hides superseded nodes).
- `add_ledger_node` refuses `kind='group'` and `source_kind='fold'`.
- `create_fork_session` ledger copy:
  - copies `folded_into` and `title_pinned`;
  - copies a group iff at least one of its members is copied (its anchor is the first member's, so the existing anchor rule already includes it);
  - nulls `folded_into` for a copied node whose group was not copied (cannot happen given the rule; assert).
  - recomputes the title (unless pinned) and detail of a group whose members were only partly copied, from the copied members (`regroup_title_detail`), so the fork's re-injected ledger never names post-cut asks or node ids.
- `ledger_existing_source_refs(session_id, source_kind, refs: Sequence[str]) -> set[str]`.
- `load_session_ledger_sources` loses the `artifact` family.

### 4.5 Deterministic summary titles ([LD], `state/session_ledger.py`)

- **Leaf group.** `n` = number of members. Per member, the tool name is:
  - for `source_kind == "tool"` with title `"<name> succeeded|failed"`: `<name>` (a failure when the title ends with `failed`);
  - for `"delegation"`: `delegation`;
  - for a stored-read fact: the first token of its title.

  Sort by count descending, then name ascending. `parts = ", ".join(f"{name} ×{c}")` over the top 3, plus `f", +{k} more"` if more. Title: `f"{n} tool steps: {parts}"` plus `f" ({f} failed)"` if f > 0, clipped to 200.

  Detail: `f"Folded under {P.node_id}: {clip(P.title, 80)}"`, then one line per tool `"<name>: <c> (<f> failed)"`, then `f"seq {first}-{last}"`.
- **Era group.** Title: `f"{n} earlier asks: {clip(first.title,60)} … {clip(last.title,60)}"`. Detail: one line per member, `"<node_id> <clip(title,100)>"`.
- The model may retitle with `ledger update` (sets `title_pinned`). After that, fold passes still add members and refresh `detail`, but never touch `title`.

### 4.6 Consumers of the folded top level

- **`render_ledger`** ([LD]). With no `root_node_id`, it renders the **top level**:
  - Members are hidden under their group, and so are their subtrees.
  - A group line is `- [group <id>] <title> (+<n> folded)`, where n = members + their non-superseded descendants.
  - Group selection tier: groups count as "authored" (non-machine) for the tier rules.
  - With `root_node_id=<group>`, it renders the group and then its members **in seq order** as its display children (each with its own subtree, capped by the existing rules). This is the `ledger get` view of a group.
  - Compaction and load re-injection call `render_ledger` unchanged, so they get the compressed top level automatically.
- **`ledger` tool** ([LD], `tools/ledger_tools.py`, `tools/_bundled/ledger.yaml`):
  - `get` on a group shows its ordered members.
  - `update` (title) on a group pins its title.
  - `add` with kind `group` is refused.
  - The YAML drops the "use the memo tools" exclusion and adds one sentence saying folded groups summarize older steps and `get` expands them. `ledger.yaml` stays the one home.
- **`@ledger` refs** (`kernel/ledger_refs.py`): unchanged. They use `render_ledger(root_node_id=…)`, so a group ref lists its members.

### 4.7 Wire shapes for batch B

**Web `/v1/sessions/{id}/ledger`** ([RS] backend, `platforms/web/contract.py`):

```json
{"session_id":"","revision":0,"total":0,"active_total":0,"truncated":false,
 "nodes":[{"node_id":"","parent_id":null,"folded_into":null,"title_pinned":false,"kind":"goal|question|decision|fact|result|artifact|note|group",
           "status":"","superseded_by":null,"title":"","detail":"","source_kind":"turn|tool|delegation|user|file|fold","source_ref":null,
           "anchor":{"session_id":"","turn_id":null,"message_id":null,"message_uuid":null},"created_at":"","updated_at":"","seq":0}]}
```

`memo_mode`, `memo_revision`, `document_html`, `artifacts` and the `/artifact/media/n<id>` route are removed.

**Web frontend** ([WEB]):
- `lib/types.ts` `SessionLedger` / `LedgerNode` mirror the shape above.
- `shell/LedgerPanel.tsx` is split into `components/LedgerTree.tsx`: a read-only nested list of the top level, where a group is a collapsible row whose expansion lists its members in seq order. It takes props `{ledger: {nodes, truncated, revision}, onNodeClick?(node)}`.
- `LedgerPanel` (owner session, `fetchSessionLedger`) and `SharedSessionView` (`fetchShareLedger`) both use it.
- The top-level and fold-member derivation is implemented once in `lib/ledgerFold.ts`, mirroring `top_level_nodes` / `fold_members`.

**Qt** ([QT]):
- `contracts.LedgerNode` gains `folded_into: str | None = None` and `title_pinned: bool = False`. Kinds and source kinds follow section 4.3.
- `contracts.Ledger` gains `top_level() -> tuple[LedgerNode, ...]` and `members(group_id) -> tuple[LedgerNode, ...]` with the same semantics as section 4.3. `real_core` may delegate to `state.session_ledger.top_level_nodes` / `fold_members` on the state models before projecting.
- **Graph:** lays out `top_level()` only. A group node shows its title and a count badge `(+n)`. Hover shows the detail. LEFT-click opens the node window. RIGHT-click opens the menu (unchanged). No left accent strip.
- **Node window** (`workspace/ledger_node_window.py`): for a `group` node, it shows a **"Folded steps"** section. This is an ordered list (seq order) of `ledger.members(group_id)`; each row shows kind, title, status, `turn N` and relative time. Double-click or Enter opens that member's own node window. "Jump to turn" on a row emits `jumpToTurnRequested`. Non-group nodes are unchanged.
  - The PNG preview applies to any `kind == "artifact"` node whose detail line 1 is a `.png`/`.jpg`/`.jpeg`/`.svg` path inside the workspace, regardless of source_kind.
- **Artifacts panel:** `RealCore.list_artifacts` returns, in seq order, every non-superseded ledger `artifact` node whose detail line 1 resolves inside the session workspace. The ref is the node_id, the label is the title, and the path is the relpath. There is no memo branch.
- **Files panel:** unchanged; it is the full workspace browser.
- **Drawer tabs** in order: `ledger`, `subagents`, `files`, `artifacts`. `DEFAULT_DRAWER_TAB="ledger"`, `LAYOUT_VERSION=4`. `WorkspaceAspect = Literal["files","artifacts","ledger"]`. Panels `memo`, `brief` and `reports` are removed, along with their shortcuts.

---

## 5. Workstreams (disjoint ownership)

Batch A runs first, with 3 streams in parallel. Batch B runs after A, with 2 streams in parallel. Rules:
- An edit outside a stream's owned list goes to the owner as a request.
- Import breakage *across* batch-A streams during parallel work is expected. Each stream runs only its targeted tests.
- After batch A, the orchestrator runs: one core suite, then the golden regeneration ([MB]), then batch B.
- Never run two full suites at once.

| key | batch | owns |
|---|---|---|
| backend-memo-brief | A | listed below |
| report-share | A | listed below |
| ledger-dynamic | A | listed below |
| qt-ui | B | `scigent/platforms/qt/**`, `tests/qt/**`, `packaging/qt_smoke.py`, `packaging/launcher/tests/test_qt_shell.py` |
| web-ui | B | `scigent/platforms/web/frontend/**` |

**backend-memo-brief owns:**
- **State:** `state/models.py`, `state/db.py`, `state/schema_contract.py`, the new alembic revision, `alembic/HEAD`. The state DEL files in 1.2[MB]. `state/transcript.py`, `sessions/**`.
- **Kernel:** `kernel/**` except `kernel/session_ledger.py` and `kernel/ledger_refs.py`.
- **Delegation and gateway:** `delegation/**`, `gateway/**`, `schedulers/**`.
- **Tools:** `tools/**` except `tools/ledger_tools.py`, `tools/_bundled/ledger.yaml`, `tools/_bundled/generate_report.yaml`, `tools/_bundled/list_background_activity.yaml` and `tools/background_activity.py`.
- **Agents:** `agents/**` except `synth_writer.*` and `report_reviewer.*`.
- **Model-facing text:** `prompts/**`, `skills/_bundled/**`, `soul.md`.
- **Other source:** `config.py`, `cli.py`, `onboarding.py`, `bio_tools/**` (comments), `review/**`, `livetest/**` except the report suites.
- **Tests:** `tests/**` except `tests/qt/**`, `tests/web/**`, `tests/state/test_session_ledger*.py`, `tests/state/test_ledger_fold*.py`, `tests/kernel/test_ledger_*.py`, `tests/memo_ledger/**` and `tests/integration/test_wave1_integration.py`. This includes `tests/prompt_assembly/golden/*`.

**report-share owns:**
- **Report and story:** `scigent/report/**`, `state/report_artifact*.py`, `state/story_*.py`, `state/memo_story/**`, `state/manifest.py`, `state/vault.py`.
- **Share:** `share/**`, `scripts/verify_share_export.py`.
- **Web backend:** `platforms/web/*.py` (backend only: `app.py`, `contract.py`, `translate.py`, `session_updates_hub.py`, `filesystem.py`, `activity.py`, `idle_notify.py`, `pending_question.py`, `elicitation.py`).
- **Tools and agents:** `tools/_bundled/generate_report.yaml`, `tools/_bundled/list_background_activity.yaml`, `tools/background_activity.py`, `agents/_bundled/synth_writer.yaml`, `agents/_bundled/prompts/synth_writer.md`, `agents/_bundled/report_reviewer.yaml`, `agents/_bundled/prompts/report_reviewer.md`.
- **Other:** `pyproject.toml`, `livetest/suites/{generate_report.yaml,report_pipeline_followthrough.yaml,reviewer_stress/**,soft_3388_reasoning_scratch.yaml}`.
- **Tests:** `tests/web/**`, `tests/integration/test_wave1_integration.py`.

**ledger-dynamic owns:**
- `state/session_ledger.py`, `state/SESSION_LEDGER.md`, `state/LEDGER_ONLY.md` (section 6 log).
- `kernel/session_ledger.py`, `kernel/ledger_refs.py`.
- `tools/ledger_tools.py`, `tools/_bundled/ledger.yaml`.
- Tests: `tests/state/test_session_ledger*.py`, `tests/state/test_ledger_fold.py` (new), `tests/kernel/test_ledger_recorder.py` (new), `tests/kernel/test_ledger_compaction.py`, `tests/kernel/test_ledger_refs.py`, `tests/memo_ledger/**` (to delete).

### Batch A → B interface summary

- **Python state:** `state.session_ledger` exports `LedgerNode` (+`folded_into`, `title_pinned`), `top_level_nodes`, `fold_members`, `plan_ledger_folds`, `fold_stats`, `ledger_title`, `ledger_share_snapshot`, `LedgerShareSnapshot`, `LedgerShareNode`, `LedgerFoldPlan`, `LedgerFoldGroup`, and the `FOLD_*`, `SHARE_LEDGER_MAX_NODES` and `ARTIFACT_FILE_EXTS` constants. `ARTIFACT_FILE_EXTS` is defined in `state/session_ledger.py` and the kernel imports it.
- **StateDB:** `get_ledger_view` (with fold fields), `get_ledger_node`, `add_ledger_node`, `update_ledger_node`, `supersede_ledger_node`, `apply_ledger_folds`, `ledger_existing_source_refs`, `get_ledger_revision`, `get_ledger_active_total`. Removed: every `*memo*`, `*research_brief*`, `*story*`, `*report*`, `*awaken*` and `session_artifact*` method. `get_current_research_memo` is gone, so Qt must stop calling it.
- **Web wire:** the section 3.3 and 4.7 JSON shapes. The SSE event types `session.artifact.*`, `session.story.updated` and elicitation/pending-question are removed. `SessionSnapshot.pending_question` / `pending_question_unavailable` and the runtime-controls `auto_mode` are removed. `/v1/info` keeps `share_mode`.
- **Qt** reads StateDB directly through `real_core`. Its facade loses `get_memo`, `save_memo`, `get_brief`, `list_reports`, `render_report`, `pending_question`, `answer_ask_user` and the auto-mode controls.

## 6. Open questions (defaults taken; revisit) and change log

1. D2 (`ask_user` removed): if the user wants structured questions back, add a small standalone `session_pending_questions` store later.
2. D16 (awaken removed): "continue from a share" can return as a plain fork of the snapshot later.
3. D21: the migration is irreversible and untested on real Postgres (owed).
4. File artifacts record first appearance only. Rewrites and deletions are not reflected. The node keeps its path, and Qt shows "missing" if the file is gone.
5. Unfold: there is no automatic or manual unfold op. Left-click and `get` expose the sequence. Add `ledger op=unfold` if wanted.
6. Fold constants are first guesses. Tune them on real sessions; the tests pin behavior, not the numbers' wisdom.
7. Delegate (child) sessions fold by the same rule. Roll-up into the parent is still deferred.
8. `BriefRuntimeContext` rename is deferred (D5).
9. Qt share action (D20).
10. `awaiting_late_return` (sessions status) has no writer any more (`mark_delegate_late_return_pending` was deleted with the memo-governed producers). The status, its CAS branch in `finalize_deferred_delegate_outcome` and the spawn/runner read-side checks stay so legacy rows can finalize. Owed: a migration mapping legacy rows to `interrupted`, then deleting the status. Same for the legacy `governing_brief_superseded` / `_unresolvable` exit reasons in `delegation/query.py` (read-side only).
11. This file and `SESSION_LEDGER.md` sit inside the importable package (`scigent/state/`) and will ship in wheels. Before committing, move them to `.plans/` or `docs/` (history per CLAUDE.md), together with the "beside this file" references between them.
12. Web frontend: the vendored elicitation / AskUserQuestion surface is unreachable and is marked VENDORED-DORMANT in `lib/sse.ts` (one note) rather than deleted.

Change log (owning streams append here):
- [LD] `LEDGER_NODE_KINDS` is the full stored vocabulary (8, with `group`; the DB CHECKs are built from it). New `AUTHORED_LEDGER_NODE_KINDS` (the 7 non-group kinds) is what writers may create; the `ledger` tool validates `add`/`supersede` kinds against it. Qt `contracts.LEDGER_NODE_KINDS` must mirror the 8 (`tests/qt/core/test_core_wire.py` asserts equality).
- [LD] `fold_members` returns ALL direct members in seq order, superseded ones included (they stay in their group); consumers hide superseded rows as usual.
- [LD] `LedgerFoldPlan.empty` is `not groups`: the planner emits only real changes. A **pinned** group gets an entry only when it gains members (never a title/detail-only entry), so the plan settles whatever the store does with a pinned group's detail. The store (MB) refreshes `detail` on every existing group and `title` only when not pinned; consistent with 4.5.
- [LD] 4.5 details: a `delegation` member counts as failed when its title ends with `failure`; other non-`<name> succeeded|failed` members use the first token of their title. The per-tool detail line always prints `(<f> failed)`, including `(0 failed)`. Titles/details are whitespace-collapsed and clipped to the node limits.
- [LD] `render_ledger`: a group sorts among its siblings at its FIRST MEMBER's seq (so leaf groups list before the newer unfolded leaves and era groups before newer roots; also used for the focus root and newest-first ranking). The expanded `root_node_id` group lists its members strictly by seq with no machine-leaf cap; every other group inside the scope stays collapsed. `(+n folded)` counts non-superseded, non-group nodes reachable from the group through members and their subtrees.
- [LD] `ledger_share_snapshot`: closure follows `parent_id` and `folded_into`; a `folded_into`/`superseded_by` pointing outside the cut is nulled. `total` = nodes in the cut + nodes the view's truncation already dropped; `truncated` mirrors the view.
- [LD] `ledger` tool: `get` on a group also returns `members` (node ids, seq order); `supersede` on a group is refused in the tool with `invalid_request`; node payloads add `folded_into` (when set) and `title_pinned` (groups only).
- [LD] Recorder failure keys: `file_scan` (scan or `ledger_existing_source_refs` failed) and `fold`, besides the existing ones. The scan root is resolved through `kernel.session_ledger._workspace_root(session_id)` (a monkeypatchable seam over `ensure_session_artifact_dir`).
- [LD] Observation (fixed by the fixer pass below): a delegate's artifact dir nests under its parent's (`resolve_artifact_dir`), so the parent's turn-end scan also recorded files its children wrote. Era folding also applies to goal-less root nodes (e.g. file artifacts recorded before any ask); its title still says "earlier asks".
- [LD] Request to [MB] (owner of `tests/state/ledger_support.py`): drop `session_artifacts` and `session_artifact_revisions` from `LEDGER_TABLES`; the sqlite harness raises `KeyError` at fixture setup once the models are gone. Verified locally that `tests/state/test_session_ledger.py` (fold store tests included) passes against MB's db.py with that one change.
- [fixer, 2026-12-22] Planner fixed point (4.3): `plan_ledger_folds` iterates leaf then era until a round adds nothing (era folds could newly trip the leaf trigger, so re-planning was not empty). Store-level property test: `tests/state/test_session_ledger.py::test_store_fold_passes_settle_and_never_delete_or_reparent` (seeds 16, 23, 29 fail with one round).
- [fixer] Cut groups (3.2, 4.4): new `state.session_ledger.regroup_title_detail(group, members, by_id)`; the fork copy and `ledger_share_snapshot` recompute a partly cut group's summary over the kept members (pinned title kept, detail recomputed). Tests: `test_fork_copy_recomputes_a_group_cut_mid_way`, `test_fork_copy_of_a_cut_pinned_group_keeps_the_title_and_recomputes_the_detail`, `test_share_snapshot_recomputes_a_group_cut_mid_way`.
- [fixer] Workspace scan (4.2): `scan_workspace_artifacts(root, *, skip_top_dirs=())`; the recorder passes the session's lineage child ids, so child files stay in the child's ledger and cannot exhaust the parent's entry budget.
- [fixer] Model-facing: `skills/_bundled/brainstorm.md` delegation slot 3 and the menu's "Constraints carried" now point at the constraints the researcher stated in the conversation (*none stated*), not the removed brief's fields.
- [fixer] Dead code: `Reviewer.review_output` (old report exit gate) and `StateDB.mark_delegate_late_return_pending` deleted. `REPORT_SCHEMA` stays (base of `COMPLETION_REPORT_SCHEMA`).
- [fixer] Stale wording: `config.py` artifacts-root and reasoning-role comments, `delegation/WAVE2_INTERFACES.md` (superseded note), `platforms/qt/TODO.md`, frontend fixtures (`ShareDialog.test.tsx`, `reconnectGapOrdering.test.ts`).

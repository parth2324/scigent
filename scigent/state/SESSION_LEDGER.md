# Session ledger: build contract (architect pass, HEAD 47a7634)

This is a build plan, not a source of truth for current behavior. **Superseded in part by `LEDGER_ONLY.md` (beside this file), which removed the memo, report, story and brief and added folding (dynamic granularity): its sections 1.1, 3.2 and 4 replace this file's sections 4, 5 and 7.6 and the memo vocabulary below.** The interface pins below are binding on the seven workstreams. The pinned types live in `scigent/state/session_ledger.py`, which is real code: the models, constants, regexes, and the `render_ledger` signature.

**Decisions**
- Every session always has exactly one ledger.
- It replaces the memo-attached ledger entirely.
- There is no flag or mode that disables it, and it does not depend on a memo.
- Growth semantics are deferred. The writers are: the `ledger` agent tool, the user, the automatic recorder (section 4; no memo mapping since `LEDGER_ONLY.md`), and the fold pass (`group` nodes only).

## 1. Schema

### Table `session_ledger_nodes`

| column | type | notes |
|---|---|---|
| id | bigserial PK | order key, exposed as `seq` |
| session_id | text NOT NULL FK sessions(id) ON DELETE CASCADE | |
| node_id | text NOT NULL | `[0-9a-f]{10}`. UNIQUE(session_id, node_id). Minted by the store, which retries on conflict. |
| parent_id | text NULL | Composite FK (session_id, parent_id) → (session_id, node_id). Set only at insert, so there is no reparenting and the graph stays acyclic. Depth ≤ 16. |
| kind | text CHECK in goal, question, decision, fact, result, artifact, note (+ `group` since `LEDGER_ONLY.md`) | |
| status | text CHECK in active, resolved, superseded; default active | |
| superseded_by | text NULL | Same-session node_id. Required iff status=superseded and the supersession came via `supersede`. |
| title | text CHECK 1..200 chars | |
| detail | text NOT NULL default '' CHECK ≤ 8000 chars | |
| source_kind | text CHECK in turn, tool, delegation, user, memo (now: turn, tool, delegation, user, file, fold; `memo` rows relabelled `turn`) | `folded_into` and `title_pinned` were added by `LEDGER_ONLY.md` 1.1. |
| source_ref | text NULL ≤ 256 | Partial UNIQUE(session_id, source_kind, source_ref) WHERE source_ref IS NOT NULL. This is the idempotency key for automatic and memo writes. |
| anchor_turn_id | int NULL | |
| anchor_message_id | bigint NULL | messages.id. No FK. |
| anchor_message_uuid | text NULL | CLI transcript uuid, when known |
| created_at, updated_at | timestamptz NOT NULL default now() | |

Indexes: (session_id, id) and (session_id, parent_id).

### Revision column

- Add `sessions.ledger_revision bigint NOT NULL DEFAULT 0`.
- Every ledger write does `UPDATE sessions SET ledger_revision = ledger_revision + 1 … RETURNING` first. This also serializes writers per session.
- Because of this column, the ledger exists by construction for every sessions row: root, delegate, fork, detach, reviewer, quick. **No creation call is needed, and none may be added as a precondition.**
- `create_fork_session` additionally copies the prefix (section 2).

### Migration

- New alembic revision, down_revision `9d4e2f6a7b13`. It:
  - drops `research_memo_ledger_artifacts`, then `research_memo_ledger_entries`;
  - creates `session_ledger_nodes`;
  - adds `sessions.ledger_revision`.
- Update `alembic/HEAD`.
- Downgrade removes the new objects and recreates the two memo-ledger tables EMPTY with the initial schema's exact DDL, so the schema matches the code at `9d4e2f6a7b13`. Rows are not restored (schema-reversible, not data-reversible).
- **Owed:** the upgrade → downgrade → upgrade round trip has not been run against a real Postgres (none in the dev env); the sqlite harness proves the ORM mirror only.
- `research_memos.mode` ('ledger'|'workflow') and `default_memo` stay. The memo's "ledger" mode is memo naming only. Renaming it is an open question.

## 2. StateDB / API surface (schema-tool)

| method | semantics |
|---|---|
| `add_ledger_node(session_id, req: LedgerNodeCreate) -> LedgerNode` | Validates parent, depth, the per-session cap (5000), and that the session exists. On a duplicate (source_kind, source_ref) it returns the existing node (idempotent). |
| `update_ledger_node(session_id, node_id, *, title=None, detail=None, status=None) -> LedgerNode` | Bumps updated_at and revision. |
| `supersede_ledger_node(session_id, node_id, replacement: LedgerNodeCreate) -> LedgerNode` | In one transaction: inserts the replacement (parent defaults to the old node's parent), then sets old.status=superseded and old.superseded_by=new. |
| `get_ledger_view(session_id, *, limit=1000) -> SessionLedgerView` | Ordered by id. Over `limit` it keeps the NEWEST `limit` nodes plus the closure of their ancestors (connected graph), `truncated=True`. Never raises for an empty ledger. Raises KeyError for an unknown session. |
| `get_ledger_goal_index(session_id)` / `ledger_turn_anchor_message_ids(session_id, turns)` | Direct reads for the interim recorder (goal of a turn, latest goal; first user row of a turn), independent of the view's truncation. |
| `get_ledger_node(session_id, node_id) -> LedgerNode \| None` | |
| `get_ledger_revision(session_id) -> int` / `get_ledger_active_total(session_id) -> int` | |
| `ensure_default_memo(session_id)` | Rename of `ensure_session_ledger` / `_get_or_create_session_ledger_row`. It is the memo default row only and has nothing to do with ledger existence. |
| `create_fork_session(...)` (existing) | Inside its transaction, copies source nodes with `anchor_message_id <= watermark` (and nodes with no message anchor whose `anchor_turn_id` is at or before the cut message's turn), plus all their ancestors. It preserves node_id, parent, kind, status (current, not historical — except a node superseded by a node outside the copy, which is copied `active`: its status as of the cut), title, detail, source and anchor. A `None` watermark copies all. It sets the fork's `ledger_revision` = number copied. |

### Removed

- From db.py: `_MEMO_LEDGER_*` SQL fragments and their splice into memo reads, `get_session_ledger_projection`, `resolve_session_ledger_artifact`, `append_session_ledger_*`, `_default_memo_content_in_session`, and the ledger fields in the MemoDocument assembly / `create_research_memo`.
- `load_session_ledger_sources` is rekeyed to session_id. It reads only, needs no memo row, and returns at most `limit` sources whose `source_ref` is not yet in `session_ledger_nodes`. Its tool_audit exclusion list must also cover the `ledger` tool, so that ledger writes never echo themselves as result nodes.

### Agent tool `ledger`

Files: `tools/ledger_tools.py:ledger`, `tools/_bundled/ledger.yaml`, the registry entry, and `_FORCED_VOLATILE_IMPLS`.

- Manifest: `volatile: true`, `always_available: true`, category meta.
- Available to **every** session, including delegate children. It is not on the host-only list. Its context is `get_active_session_id()`.

| op | args | result |
|---|---|---|
| view | - | `render_ledger(view, char_budget=6000)` plus revision |
| get | node_id | `render_ledger(..., root_node_id=id, with_detail=True, char_budget=6000)` |
| add | kind, title, detail?, parent_id? | node_id |
| update | node_id, title?, detail? | node |
| resolve | node_id | status=resolved |
| supersede | node_id, kind?, title, detail? | new node_id |

- Writes use `source_kind='turn'` and `source_ref='turn:<turn_id>/call:<tool_call_id>'` (or NULL when no call id is available). The call id comes from `kernel.session_context.get_active_tool_call_id()`, bound by the agent's `_invoke_tool` around the callable, so a retried call returns the node it already wrote (a retried `supersede` returns its earlier replacement).
- **Reach (`agents/capability_policy.UNIVERSAL_SESSION_TOOLS`):** `effective_tool_scope` unions `ledger` into every non-`inert` persona (orchestrator already gets it as `always_available`), and `delegation/spawn._strip_non_advertisable` exempts it, so persona children AND ad-hoc host children are advertised it. `inert` (prompt-only) personas get no tools at all; their sessions still have a ledger.
- The anchor comes from `kernel.session_context.get_active_ledger_anchor() -> LedgerAnchor | None` (provided by compaction-anchors).
- The YAML describes **what** the tool does, not **when** to record. "When" is growth policy and stays deferred.

### User write path

- Qt: `CoreFacade.add_ledger_node` / `set_ledger_node_status`, then StateDB with `source_kind='user'`, `source_ref=None`. The anchor is the session's newest turn that has a user row (its FIRST user row) unless a parent node is given, in which case the parent's anchor is inherited. Not keyed off `sessions.last_turn_id`: that is written only at turn end, so a mid-turn write would anchor to the previous turn. Memo-mirror writes prefer the turn's bound anchor (`get_active_ledger_anchor()`) when it is for that session.
- Web is frozen: no write routes.

## 3. Compaction contract (compaction-anchors)

### Renderer

There is exactly one renderer: `state.session_ledger.render_ledger`.

Format:

```
<session-ledger session="<sid>" revision="N" shown="k/total">
- [goal 0a1b2c3d4e] Title
  - [decision 9f8e7d6c5b] Title (resolved)
  - … +4 more under 0a1b2c3d4e
(2 superseded hidden) Ask the ledger tool (op=get, node_id=…) for details.
</session-ledger>
```

The trailing hint sentence is authored only here.

Display: siblings (roots too) are listed active before resolved, then in seq order; superseded nodes are counted only; leaves with source_kind tool/delegation show at most the 3 most recent per parent; anything not selected is summarized as `+k more` under its parent.

Selection (what wins the budget), recency- and content-first, so the re-injected block carries what is live now rather than the oldest asks (with one root goal per user message, a seq-ordered root fill spent the whole budget on old asks):
0. The newest active root (the live goal) and its authored (non-tool/delegation) subtree.
1. Active authored non-root nodes (decision/question/fact/note/...).
2. Active roots.
3. Resolved authored non-root nodes.
4. Resolved roots.
5. Machine (tool/delegation) nodes.

Within a tier: shallower first (deeper levels truncated first), then newest first. Every selected node brings its ancestors, so the shown set is a connected forest. The output, close tag included, never exceeds the budget.

### Budget

`ledger_char_budget = min(MAX_LEDGER_RENDER_CHARS, summary_budget_chars(agent._compression_threshold_tokens) // 2)`. This is a helper in compression.py.

### Injection: one synthetic pair

- A user/assistant pair, `[<session-ledger …>, "Ledger noted."]`.
- Messages are tagged `ledger_context=True`, `turn_id=-1`, and `loaded_context=True`.
- One helper, `compression.splice_ledger_pair(agent, messages) -> list`, removes any prior tagged pair and inserts a fresh one **immediately after the newest `<compressed-history>`/`<loaded-context>` pair**, inside the protected loaded layer. The boundary moves by +2.
- When the ledger is empty, nothing is inserted — unless the session is a `branch` fork with child stubs: the same pair then carries `sessions.fork.fork_children_notice` (see section 6, fork API), which is re-injected on every load and compaction.

| path | call site |
|---|---|
| A. preflight `maybe_compress`, LLM branch | after the compact pair is spliced (≈L684-700) |
| A. `compress_middle` fallback | after the fallback pair (≈L716-726) |
| A. j8 `_maybe_fold_loaded_layer` | after the fold commit (≈L492). The ledger pair is excluded from the folded `bodies`. |
| B. `load_session_context` (both the over-budget and normal injections) and `_rebuild_chain_from_transcript` | after `inject_prior_context`, so a cold rehydrate gets the ledger |

### Invariants

- After any compaction or load, `_messages` holds **exactly one** ledger pair, or none if the ledger is empty (and there is no fork notice).
- The pair is never persisted as message rows (it lies before last_flushed).
- It is never passed to `extract_checkpoint_payload`, `collapse_to_narrative`, or `payload['compact_context']`.
- It reaches claude_code through `_force_worker_reseed`.
- It is **not** a per-send `_API_TEXT_OVERLAYS` entry. That would cost tokens every turn and grow the CLI JSONL.

### Design note: ledger first, summarizer fallback

- Compaction relies on the ledger pair first. `extract_checkpoint_payload` stays as the cheap fallback and as today's findings/facts miner.
- Add `compression.ledger_sufficient(view: SessionLedgerView) -> bool`, which returns `False` for now. It is evaluated at the `if agent.bg_review_enabled` block (≈L604-632).
- When it returns True later, the LLM summary is skipped: the `compress_middle` floor plus the ledger pair are used, and mining moves to close/checkpoint (a split is required).
- CLI-side autocompact is not handled (the kernel fires first at 80%). This is an open question.

### Anchor capture

- Add `kernel/session_context.py: active_ledger_anchor` ContextVar, with `set_active_ledger_anchor(LedgerAnchor|None)` and `get_active_ledger_anchor()`.
- The agent sets it right after `_turn_user_message_id = self._persist_and_ack()` (agent.py ≈9858) to `(session_id, self._turn_id, that id, cli_uuid or None)`, and resets it at turn end.
- The CLI uuid stays None unless the worker surfaces a verified transcript uuid. That is an open question.

## 4. Automatic writer (superseded: see `LEDGER_ONLY.md` 4.1-4.2)

The interim memo-pipeline mapping is gone with the memo. `kernel/session_ledger.py:record_session_ledger` (same signature and call sites: tool_batch / turn_end / ingress) now maps only:

- user message → **goal** (root, source `user`, ref `message:<id>`);
- tool_audit → **result** under the turn's goal (source `tool`, ref `tool_audit:<id>`);
- delegation trace → **result** (source `delegation`, ref `delegation:<id>`);
- stored_read trace → **fact** (source `tool`, ref `stored_read:<id>`);
- at turn end only, new workspace files → **artifact** under the latest goal (source `file`, ref `file:<relpath>`, detail line 1 = the relpath; at most 32 per turn, first appearance only).

The anchor rules above (turn's first user row; a source with no turn inherits its goal's anchor) are unchanged. After any write the recorder runs the deterministic fold pass (`db.apply_ledger_folds(session_id, plan_ledger_folds)`, `LEDGER_ONLY.md` 4.3-4.5). Memo findings, finding figures and artifact revisions no longer produce nodes.

## 5. Consumer mapping (superseded: see `LEDGER_ONLY.md` 4.6-4.7 and 3)

The memo/report/story consumers listed here were removed. The current consumers of the folded top level are `render_ledger` (compaction and load re-injection, `@ledger` refs, the `ledger` tool), the web `/ledger` route (shape in `LEDGER_ONLY.md` 4.7: `memo_mode`, `memo_revision`, `document_html`, `artifacts` and the `/artifact/media/n<id>` route are gone; nodes carry `folded_into` and `title_pinned`), the share snapshot (`LEDGER_ONLY.md` 3.2), and the Qt graph, node window and Artifacts panel (`LEDGER_ONLY.md` 4.7).

## 6. Workstreams: file ownership (disjoint) and interfaces

| workstream | owns (edit only these) |
|---|---|
| **schema-tool** | `state/session_ledger.py` (implement `render_ledger`), `state/models.py`, the new alembic revision + `alembic/HEAD`, `state/db.py` (all ledger, memo-read and fork-copy edits), `tools/ledger_tools.py` (new), `tools/_bundled/ledger.yaml` (new), `tools/registry.py`, tests `tests/state/test_session_ledger*.py` |
| **compaction-anchors** | `kernel/compression.py`, `kernel/agent.py` (pair splices on load paths, anchor set/reset, the @ledger ref wiring call), `kernel/session_context.py`, `model/providers/worker_process.py` (only if surfacing the CLI uuid), tests `tests/kernel/test_ledger_compaction*.py` |
| **fork-refs** | `sessions/fork.py`, `gateway/runner.py`, `gateway/contract.py`, `kernel/ledger_refs.py` (new), tests `tests/session_fork/test_fork_ledger*.py`, `tests/kernel/test_ledger_refs.py` |
| **memo-report-share** | `kernel/session_ledger.py`, `state/research_memo.py`, `state/research_memo_edits.py`, `state/research_memo_html.py`, `state/artifacts.py`, `tools/research_memo_tools.py`, `tools/_bundled/{get_memo,edit_memo,record_memo_note,create_memo}.yaml`, `report/**`, `skills/_bundled/research_state_view.md`, `prompts/scigent_host.system_prompt.md`, `kernel/brief_gate.py`, `kernel/memo_nudge.py`, `delegation/spawn.py`, related tests |
| **web** | `removed-web/app.py`, `removed-web/contract.py`, `state/session_ledger_digest.py` (delete), `removed-web/frontend/**` (types, sessionsApi mapper, LedgerPanel nested list, delete LedgerDigestSection, `hasLedger = conversationId != null`), web tests |
| **qt-graph** | `platforms/qt/workspace/ledger.py` (downward graph), `platforms/qt/shell/drawers.py`, `platforms/qt/shell/main_window.py`, `platforms/qt/workspace/panels.py`, `platforms/qt/rendering/theme.py`, tests `tests/qt/workspace/test_ws_ledger_graph.py`, `tests/qt/shell/test_shell_main_window.py` |
| **qt-window-core** | `platforms/qt/contracts.py`, `platforms/qt/fake_core.py`, `platforms/qt/core/real_core.py`, `platforms/qt/core/projections.py`, `platforms/qt/events.py`, `platforms/qt/workspace/ledger_node_window.py` (new), `platforms/qt/workspace/ledger_actions.py` (new), `platforms/qt/chat/**` (composer `@ledger:` token, jump-to-turn), tests `tests/qt/core/*`, `test_fake_core_contract.py`, `tests/qt/workspace/test_ledger_node_window.py` |

Anyone may delete their own obsolete tests. Edits outside the owned list must go to the owning stream.

### Pinned interfaces

| interface | signature / contract | provider → consumers |
|---|---|---|
| types | `state.session_ledger`: `LedgerNode`, `LedgerAnchor`, `LedgerNodeCreate`, `SessionLedgerView`, `LEDGER_REF_TOKEN_RE` | schema-tool → all |
| renderer | `render_ledger(view, *, char_budget, root_node_id=None, with_detail=False) -> str` | schema-tool → compaction, refs, tool |
| StateDB | section 2 table | schema-tool → all backends |
| anchor | `kernel.session_context.get_active_ledger_anchor() -> LedgerAnchor \| None` | compaction-anchors → schema-tool tool |
| splice | `kernel.compression.splice_ledger_pair(agent, messages: list[dict]) -> list[dict]`, `ledger_sufficient(view) -> bool` | compaction-anchors |
| refs | `kernel.ledger_refs.render_ledger_refs(state_db, session_id, text: str, *, char_budget: int = 4000) -> str \| None`. It finds `@ledger:<id>` tokens (deduped, at most 5) and renders each node plus its subtree with detail. An unknown id renders `[ledger node <id> not found]`. Returns None when there are no tokens. | fork-refs → compaction-anchors |
| ref wiring | agent turn head (origin='human' only): the block is added as a hidden PREFIX of user content after the existing intent/skill prefix, with `content_offset` covering it. So it persists, survives compaction, works on both backends, and the bubble stays clean. | compaction-anchors |
| fork gate | `fork.branch_session(..., user_initiated: bool = False)`. `user_initiated=True` bypasses `SCIGENT_FORK_PRIMITIVE`; the env gate still governs every other caller. It still refuses delegate sources. Children are read as of the cut (`fork_state_inputs(as_of_message_id=watermark)`); without a CLI uuid the fork reseeds from its cloned scigent transcript, which still holds the parent's raw delegation results, so `fork_children_notice(fork_state)` is re-injected with the ledger pair on every load/compaction (per-call stubs are applied only on the CLI path). | fork-refs |
| fork API | `ScigentGateway.branch_at_ledger_node(session_id, node_id) -> str` (new sid; sync). Steps: (1) resolve the node; (2) watermark = MAX(messages.id) of the node's `anchor_turn_id` in the source transcript, falling back to `anchor_message_id`, else ValueError (`unanchored`); (3) call `branch_session(user_initiated=True, forked_at_message_uuid=anchor_message_uuid)`; (4) `_make_agent` + `_insert` like `fork_session`. It does **not** call `_admit_branch_source`; branch_session snapshot-refs the memo/brief. While the source's turn is running, a node anchored to that running turn is refused (`ForkError`). It performs NO owner check: callers must (RealCore does via `_require_owned`). Also exposed in gateway/contract.py. | fork-refs → qt-window-core (RealCore) |
| Qt types | `contracts.LedgerNode(node_id, parent_id, kind, status, title, detail, source_kind, source_ref, session_id, turn_id, message_id, message_uuid, created_at: float, updated_at: float, superseded_by=None)` and `contracts.Ledger(session_id, revision, nodes: tuple[LedgerNode,...], total=0, active_total=0, truncated=False, forkable=True, fork_block_reason=None)`. `LedgerEntry` and `digest_markdown` are removed. `forkable=False` for delegate sessions. | qt-window-core → qt-graph |
| Qt facade | `get_ledger(sid) -> Ledger` (existing); `get_ledger_node(sid, node_id) -> LedgerNode \| None`; `add_ledger_node(sid, *, title, detail="", kind="note", parent_id=None) -> LedgerNode`; `set_ledger_node_status(sid, node_id, status) -> LedgerNode`; `fork_from_ledger_node(sid, node_id) -> str`. Fake and real cores both implement these; `FACADE_METHODS` covers them. | qt-window-core |
| Qt hub signals | `events.py`: `ledgerAskRequested = Signal(str, str)` (session, node), whose composer handler inserts `@ledger:<node_id> `; `jumpToTurnRequested = Signal(str, int, int)` (session, turn_id, message_id; -1 = unknown). After a fork, `activeSessionChanged(new_sid)` is emitted. A ledger write emits `workspaceChanged(sid, "ledger")`: Qt user writes directly; mid-turn writes via every completed tool call's output event (wire translator) plus a RealCore poll of the active session's `ledger_revision` while its turn runs; turn end always. | qt-window-core → qt-graph |
| Qt actions | `workspace/ledger_actions.py: build_ledger_node_menu(core, hub, ledger: Ledger, node: LedgerNode, parent: QWidget) -> QMenu`, with entries Fork from here (disabled + tooltip when not forkable or unanchored), Ask about this, Jump to turn. `workspace/ledger_node_window.py: open_ledger_node_window(core, hub, ledger, node, parent=None) -> QWidget` is a non-modal top-level window with the full node, provenance, timestamps, Fork/Ask/Jump buttons and status buttons. | qt-window-core → qt-graph |
| Qt mouse model | qt-graph's QGraphicsView lays out top-down by parent_id (roots on top, seq order within each layer). Hover shows a popup with the full detail, provenance and created/updated times. LEFT-click calls `open_ledger_node_window`. RIGHT-click calls `build_ledger_node_menu(...).exec(globalPos)`. The panel toolbar has a "Show superseded" toggle; notes are added from the node menu ("Add note here"). | qt-graph |
| Qt colours | `theme.ledger_node_colors(kind: str, status: str, *, dark: bool \| None = None) -> tuple[QColor, QColor, QColor]` (fill, border, text), derived from palette roles and `status_color`. | qt-graph → qt-window-core |
| Qt default open | Ledger gets its own drawer tab `DrawerTabSpec("ledger", "Ledger", ("ledger",))`, first; memo becomes `("memo",)`. `DEFAULT_DRAWER_TAB="ledger"`, `LAYOUT_VERSION=3`. A **GLOBAL** QSettings key `shell/ledgerPaneOpen` (default True) decides this: on session activation or creation, if it is True then `open_drawer("ledger")`. Closing the drawer by any user action, whichever tab is showing, writes False; opening the ledger tab writes True. The choice is global, not per session, consistent with drawers.py ("remembered GLOBALLY"). | qt-graph |

## 7. Open questions (not decided here)

1. Growth policy: when the agent or the kernel should record nodes, and whether assistant "done" rows or per-tool results deserve nodes at all. (Per-tool result volume is now compressed by deterministic folding, `LEDGER_ONLY.md` 4.3; what to record is still open.)
2. `ledger_sufficient` criteria, and splitting findings mining from the summarizer.
3. CLI transcript uuid capture (worker prompt uuid vs. JSONL entry uuid, unverified). Until it is resolved, `anchor_message_uuid` stays NULL and the fork reseeds from the scigent transcript. When it lands, the uuid passed as `forked_at_message_uuid` must be the LAST CLI entry of the anchor turn (the scigent watermark is the end of that turn), not the turn-start user entry the anchor records.
4. Fork ledger copy: the current status is copied, not status-as-of-cut (exception: a supersession after the cut is undone in the copy). Resolved-as-of-cut is open (the memo/brief refs are gone with `LEDGER_ONLY.md`). Fold groups are copied with their members (`LEDGER_ONLY.md` 4.4). Whether to record cross-session links (parent delegation node ↔ child ledger).
5. Delegate children: the `ledger` tool is available to them (decided here as default-on). Whether child ledgers should roll up into the parent.
6. ~~Whether to include the session ledger in share bundles.~~ Decided by `LEDGER_ONLY.md` section 3: a share is the session transcript plus a ledger snapshot frozen at publish (bundles are dropped).
7. ~~Renaming the memo mode `'ledger'` to `'default'`.~~ Moot: the memo is removed.
8. CLI-side autocompact (no PreCompact hook) bypasses re-injection.
9. Retired `l<hex>.a<N>` and `n<node_id>` media refs: any persisted chat text that cites them will 404.
10. Size: the per-session cap (5000; fold groups are exempt) and per-tool result volume (every non-ledger tool audit becomes a `result` node, later folded) are part of growth policy (question 1). At the cap, writes are refused (the recorder counts failures; the tool returns `ledger_full`); views stay recency-first.
11. `@ledger:` references: ids are shared along a fork lineage (a token copied from the source window resolves against the fork's possibly diverged copy); tokens resolve only on human-origin turns (a parent's token in a delegate's task is not resolved). Cross-session references are unsupported by design.
12. ~~Memo figures~~ Moot: the memo is removed; workspace files become `artifact` nodes (`LEDGER_ONLY.md` 4.2) and the Qt node window previews image paths.

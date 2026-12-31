# Qt desktop UI — architecture, contract, ownership

Scope: the v1 native UI (PySide6-Essentials 6.12.1, Qt Widgets) that hosts the SCIGENT core **in the
same Python process**. It is the ONLY UI: the browser/web platform was removed (2026-12-22); nothing
serves HTTP for a UI. Headless use is the CLI and the boot-and-exit smoke (`python -m
scigent.session_host.smoke`).
This file is the agreement parallel workstreams build against; the code in `contracts.py`,
`events.py`, `workers.py`, `panels.py` and `rendering/__init__.py` is the authority if they disagree.

## 1. Process and thread model

| Thread | Runs | Never does |
|---|---|---|
| GUI (main) | widgets, `EventHub` signal delivery, `QSettings` | core/DB/file IO, model turns, `time.sleep` |
| `scigent-qt-io` pool (`workers.io_pool`, 8) | every `CoreFacade` call, via `workers.run_async` | touch widgets |
| core-owned threads | turns (`run_turn_blocking`), delegates/fan-out, wakes, pubsub delivery | touch widgets |
| RealCore private asyncio loop thread (`core/loop.LoopThread`) | `SessionHost.start`/`close`/`post_event` and the host rails that require a loop (`marshal_to_loop`, `ChildStreams`, `IdleNotify`, `WakeStream`) | — |

Data reaches widgets **only** as `contracts` dataclasses carried by `EventHub` signals (posted from any
thread with `hub.post(...)`, delivered queued on the GUI thread, in post order) or as `run_async`
results. Crash isolation: model work runs in separate `claude` CLI processes (per session / fan-out),
Postgres is its own process; a Python-level crash in the core takes the UI down.

Boot (`app.py`): `create_application` (native style: `windows11` → `windowsvista` → Fusion; `macos`;
Fusion on Linux; the theme's dark base palette when the platform palette ignores the scheme, then the
fixed accent tint (`rendering/theme.tinted_palette`); live via
`styleHints().colorSchemeChanged`) → splash → `run_async(core.start, hub)` → `MainWindow(core, hub)` →
`splash.finish`. After `app.exec()` returns: `core.shutdown()` (may be slow: memory sweep), then the pool
drains. Never construct a second `ScigentGateway` in the process (two supervisors double-harvest).
`--quit-after-ms N` (or `SCIGENT_QT_QUIT_AFTER_MS`) self-closes for smoke runs.

## 2. How RealCore boots (the composition root is `scigent.session_host.SessionHost`)

RealCore does in `start(hub)`:

1. `install_server_job()` (kill-on-close job object), `ScigentConfig.from_env()`, docling weight priming
   in the background.
2. `ScigentGateway(config=cfg)` (enter its context manager; exit it in `shutdown`). `get_state_db(cfg)`
   is then warm (constructing it ran `alembic upgrade head`).
3. Start the private loop thread (`core/loop.LoopThread`) and build
   `session_host_factory(gateway, cfg, QtFrameSink(WireTranslator(hub, …)))` — by default
   `SessionHost(gateway, cfg, publisher, caller="local")`. **`QtFrameSink`** (`core/sink.py`) implements
   the host's `FramePublisher` (`publish(session_id, event_type, data) -> int`, `end_inflight`,
   `checkpoint_inflight`, `set_flush_hook`); its `publish` translates frames
   (`scigent.session_host.frames.EVT_*`) into `EventHub` posts. This keeps ONE implementation of turn
   streaming, activity cards, child streams and wake narration (CLAUDE.md: one authoritative home); the
   sink is the named assembly seam.
4. `loop.run(host.start())` arms the app-lifetime rails (`IdleNotify` on `CHILD_FINISHED` /
   `REVIEW_ESCALATED`, `WakeDrainSubscriber` on `WAKE_FINISHED`, `WakeStream` via
   `gateway.set_wake_stream_hook`, `child_streams`), then RealCore subscribes to
   `scigent.delegation.updates_hub` (fan-out child PATCHes).
5. Post `coreStatusChanged(CoreStatus("ready"))`.

Shutdown (reverse): stop the poller → interrupt in-flight turns (bounded wait) → unsubscribe the updates
hub → `loop.run(host.close())` → `gateway.shutdown(None, on_progress=...)` (SOFT-2849 sweep, deliberately
not time-bounded; skipped after `mark_database_lost`) → leave the gateway context → stop the loop.

Errors: the host's `SessionNotOwned` → `SessionNotFound`; `HostRefused` → `SendResult(False,
reason=message)` for send / slash command, else `CoreError(message)`.

## 3. v1 feature → in-process call(s) → event source(s)

| UI feature | CoreFacade method | Real backing (in-process) | Live events (host frame → hub signal) |
|---|---|---|---|
| Session rail | `list_sessions` | `SessionHost.list_sessions` (`gateway.recent_sessions(caller_user_id="local", include_archived)`, `is_running`/`has_active_ingress`/child-stream presence for status) | RealCore poll-diff → `sessionUpserted`; turn start/end → `sessionUpserted` |
| New session | `create_session(runtime=)` | `SessionHost.create_session(SessionCreateRequest)` (`validate_initial_runtime_controls` + `gateway.new_session(...)`) | `sessionUpserted` |
| Archive / rename | `archive_session`, `rename_session` | `SessionHost.update_session(sid, UpdateSessionRequest)` | `sessionUpserted` |
| Projects (rail groups) | `list_projects`, `create_project`, `rename_project`, `delete_project` | `SessionHost.list_projects` / `create_project` / `rename_project` / `delete_project` over `StateDB` projects (no migration: "no project" = the user's `is_default` project, hidden from the facade as `project_id=None`). Delete mirrors the move's locking: `gateway.lock_project_lifecycle` → `session_ids_in_project` → `gateway.lock_sessions` → `has_in_flight_run` (busy → `CoreError`) → `repoint_project` onto the default IDENTITY → `StateDB.delete_project` (reparents sessions, memory, findings, tool cache) → `repoint_partition`. Listing rows are filed by label (`SessionListItem.project_name`, unique per user) via `wire.project_index` | `projectsChanged`; rename / delete also `sessionsChanged` |
| Move to project | `move_session_to_project(sid, pid \| None)` | `SessionHost.update_session(sid, UpdateSessionRequest(project_id=int or default id))` (tree locks, busy check, `repoint_project`) | `sessionUpserted` |
| Rail usage meter | `plan_usage()` | `scigent.runtime.plan_usage.latest()` (process-wide store fed by the CLI's `rate_limit_event`; lazy import, no I/O) → `wire.plan_usage_from_store` | — (the header polls) |
| Transcript (paged) | `load_transcript(before, limit)` | `SessionHost.list_items(sid, limit, order="desc", after=…)` (`gateway.transcript` → `frames.messages_to_items`) → contracts | — |
| Send message | `send_message` | `LoopThread.submit(SessionHost.post_event(sid, EventRequest("message")))`: machine-driven guard, `gateway.admit_message`, busy → `gateway.submit`, else `run_turn_blocking(gateway, sid, text, streaming_callbacks(publisher,…), activity_observer)` on a core thread; settle with `gateway.settle_ingress` | `session.status` → `turnStateChanged`; `session.phase` → `turnStateChanged(phase)`; `session.input.consumed` → `transcriptItemUpdated(UserText pending=False)`; `response.output_text.delta` → `transcriptDelta(text)`; `response.reasoning.*` → `Thinking` append + `transcriptDelta(thinking)`; tool frames (`activity.translate_beat`) → `ToolCall`/`ToolResult`; `response.output_item.done` → `transcriptItemUpdated`; `response.failed` → `SystemNotice(error)` + `turnStateChanged(failed)`; `session.usage` → `sessionUpserted(total_cost_usd)` |
| Slash commands | `list_slash_commands`, `run_slash_command` | `SessionHost.visible_skills()`; run = `post_event(EventRequest("slash_command"))` | as Send |
| @-mentions | `search_files` | `state.workspace_fs.search(artifact_root, q=…)` | — |
| Stop | `interrupt` | `SessionHost.post_event(EventRequest("interrupt"))` → `gateway.interrupt(sid)` (tears down the delegate subtree) | `turnStateChanged(interrupting → idle)` |
| Runtime profile label | `list_runtime_profiles`, then `set_runtime_controls(sid, profile.changes())` | `contracts.RUNTIME_PROFILES` filtered by the session's `RuntimeControls.models` / `efforts` (no host call beyond `get_runtime_controls`) | — |
| Throttle mode | `get_throttle_mode`, `set_throttle_mode` | in-memory (gap: T1) — a per-process dict in RealCore; see §6 | — |
| Model / effort | `get_runtime_controls`, `set_runtime_controls` | `SessionHost.runtime_controls_view` / `runtime_controls_editable` (→ `editable`) / `update_runtime_controls(sid, RuntimeControlsPatch)` | — |
| Notifications | — | the host's `IdleNotify` (child finished, review escalation) | `session.notification` → `notification` |
| Children panel / fan-out tree | `list_children` | `gateway.session_activity(sid)` (drop the `kind='self'` row; map with `delegation.child_sessions.to_child_session_summary`; tree from parent ids, `fanout_id`/`fanout_state` from `delegate_runtime`) | `session.child_session.updated` → `childUpserted` / `childFinished` (terminal); `ACTIVITY` beats → `childProgress` |
| Child transcript | `load_child_transcript` | same as `load_transcript` on the child session id | child stream frames are published on the CHILD's session id → same transcript signals keyed by child id |
| Stop / resume child | `stop_child`, `resume_child` | stop: `gateway.interrupt(child_id)` after a delegate-lineage ownership check (stops the child's own subtree); resume: **gap** — see §6 | `childFinished(stopped)` / `childUpserted(running)` |
| Files tree / viewer | `list_files`, `read_file`, `file_path` | `artifacts_dir(ensure_session_home(sid, config))` + `state.workspace_fs.dir_entries` / `file_content` / `resolve_within` | `workspaceChanged(files)` after turns / artifact updates |
| Artifacts / figures | `list_artifacts` | `state_db.get_ledger_view(sid)`: non-superseded `artifact` nodes (any source) whose detail line 1 resolves inside the workspace (`state/LEDGER_ONLY.md` 4.7) | `workspaceChanged(artifacts)` on turn end |
| Ledger | `get_ledger`, `get_ledger_node`, `add_ledger_node`, `set_ledger_node_status`, `fork_from_ledger_node` | `state_db.get_ledger_view(sid)` / `add_ledger_node` / `update_ledger_node`; fork = `gateway.branch_at_ledger_node(sid, node_id)` (see `state/SESSION_LEDGER.md`, `state/LEDGER_ONLY.md`). `Ledger.top_level()` / `members(group_id)` / `folded_count` derive the folded view | `workspaceChanged(ledger)`; fork → `activeSessionChanged` |
| Fan-out children (delegation plan §3.3) | — | `delegation.fanout_sink` publishes fan-out child PATCHes only on `scigent.delegation.updates_hub`; RealCore subscribes to it (`child_event` frames carry the `session.child_session.updated` payload) | same `childUpserted` / `childFinished` / `childProgress` path; `launching` maps to `ChildStatus` "launching" |
| Export Share… | `export_share(sid)` | `scigent.share.export.export_session_share_html(config, state_db, sid, caller="local")`: freeze the delegate tree, redact, render ONE static HTML file (transcript + ledger tree, fold groups as `<details>`, no script). `ShareExportNotFound` → `SessionNotFound`, other `ShareExportError` → `CoreError(user_message)`. UI: `share_export.export_share_for` (one handler; Session menu, rail context menu, ledger toolbar "Export…"): export on a worker → `QFileDialog.getSaveFileName` with the real file name → UTF-8 write on a worker → toast "Exported to <path>" (`MainWindow.show_status`). No hosted links | — |

## 4. The contract (exact)

### 4.1 `CoreFacade` (`contracts.py`) — blocking, bounded, thread-safe, never called on the GUI thread

```python
start(hub: EventHub) -> None                       # worker thread; posts coreStatusChanged
shutdown() -> None                                 # after app.exec() returns
list_sessions(*, include_archived=False, limit=100) -> list[SessionSummary]   # newest first
create_session(*, runtime: Mapping[str, object] | None = None) -> SessionSummary
archive_session(session_id, archived=True) -> SessionSummary
rename_session(session_id, title) -> SessionSummary
list_projects() -> list[ProjectSummary]            # creation order; never the default / "no project" bucket
create_project(name) -> ProjectSummary             # CoreError: empty / >80 chars / multi-line / duplicate label
rename_project(project_id, name) -> ProjectSummary
delete_project(project_id) -> list[str]            # ids moved to no project (never deleted); CoreError while busy
move_session_to_project(session_id, project_id: str | None) -> SessionSummary  # None = remove from project
load_transcript(session_id, *, before: str | None = None, limit=50) -> TranscriptPage  # oldest-first items
turn_status(session_id) -> TurnStatus
send_message(session_id, text, *, attachments: Sequence[str] = ()) -> SendResult
run_slash_command(session_id, name, arguments="") -> SendResult
interrupt(session_id) -> bool
list_slash_commands(session_id=None) -> list[SlashCommand]
get_runtime_controls(session_id) -> RuntimeControls
set_runtime_controls(session_id, changes: Mapping[str, object]) -> RuntimeControls  # keys: RUNTIME_CONTROL_KEYS
list_runtime_profiles(session_id) -> list[RuntimeProfile]   # RUNTIME_PROFILES offered by the session's controls
get_throttle_mode(session_id) -> ThrottleMode                # DEFAULT_THROTTLE_MODE (AUTONOMOUS) until set
set_throttle_mode(session_id, mode: ThrottleMode | int) -> ThrottleMode  # CoreError outside 0..3
list_children(session_id) -> list[ChildSummary]   # whole subtree, parents before children
stop_child(child_id) -> bool
resume_child(child_id) -> bool
load_child_transcript(child_id, *, before=None, limit=50) -> TranscriptPage
list_files(session_id, path="") -> list[FileEntry]  # dirs first
search_files(session_id, query, *, limit=50) -> list[FileEntry]
read_file(session_id, path, *, max_bytes=8_000_000) -> FileContent
file_path(session_id, path) -> Path | None          # for "open externally"
list_artifacts(session_id) -> list[Artifact]
get_ledger(session_id) -> Ledger                    # full stored set; Ledger.top_level() = folded view
get_ledger_node(session_id, node_id) -> LedgerNode | None
add_ledger_node(session_id, *, title, detail="", kind="note", parent_id=None) -> LedgerNode  # never "group"
set_ledger_node_status(session_id, node_id, status) -> LedgerNode
fork_from_ledger_node(session_id, node_id) -> str
export_share(session_id, *, include_tool_results=False) -> ShareExport  # filename, html, report_summary
usage_snapshot(session_ids=()) -> UsageSnapshot | None
plan_usage() -> PlanUsage | None                   # 5-hour / weekly windows; None = no data yet
```

Additive since integrate: `ChildSummary.tokens` and `ChildProgress.tokens` (`int | None`, default None).
Additive (qt-fixer): `usage_snapshot(session_ids=()) -> UsageSnapshot | None` (per-session tokens from the
cost ledger + a read-only `CapacitySnapshot` of `scigent.runtime.capacity`; None = cannot report),
`contracts.LIVE_ITEM_PREFIX` / `is_live_item_id`, and `RealCore.mark_database_lost()` (not on the
Protocol: the launcher's supervisor calls it before shutdown when PostgreSQL died, so the memory sweep
is skipped). `ActivitySummary.needs_you` counts children waiting on the user.
Additive (UI phase B, `docs/UI_PHASE_B.md` §2.6): `RuntimeProfile` + `RUNTIME_PROFILES` (Balanced / Deep /
Fast; the one authored home) + `match_profile(controls, profiles)` (None = the composer's profile label
reads "Custom"), served by `list_runtime_profiles(sid)` and applied with the existing
`set_runtime_controls(sid, profile.changes())`; `ThrottleMode` (0 step-by-step, 1 plan first,
2 checkpoints, 3 autonomous; `label` / `description` are UI text, not model-facing) +
`DEFAULT_THROTTLE_MODE`, read and written by `get_throttle_mode` / `set_throttle_mode`. FakeCore keeps the
mode per session (`SessionNotFound` for unknown ids); RealCore keeps it in process memory (§6).

Errors: `CoreError` (user-presentable message), `SessionNotFound`. Refusals that are normal outcomes
(busy, machine-driven session) are returned in `SendResult`, not raised.
`tests/qt/test_fake_core_contract.py::test_fake_core_satisfies_the_facade_protocol` checks every core's
signatures against the Protocol; RealCore must pass the same check.

### 4.2 Transcript item lifecycle

Items: `UserText`, `AssistantText`, `Thinking`, `ToolCall`, `ToolResult`, `ImageItem`, `SystemNotice` (all carry `id`, `session_id`, `response_id`, `created_at`). A live item is
`transcriptItemAppended` once, may receive `transcriptDelta(session_id, item_id, "text"|"thinking", chunk)`
(append to the item's text), and ends with `transcriptItemUpdated` carrying the complete item, which
REPLACES whatever the view accumulated. `ToolResult.call_id` links to its `ToolCall` (views may fold them).
`load_transcript` returns the same ids as the live path (host: `msg_<row>`), so a reload dedupes by id.
`transcriptReset(session_id)` means "re-read the newest page": `TranscriptView` merges it in place
(`TranscriptModel.reconcile`: live-id rows give way to their persisted twins, older pages, expanded
state, scroll anchor and stick state are kept; a page that shares no row with the model falls back to a
reload). A mid-turn `load_transcript` includes the open live items, and RealCore re-posts them as
`transcriptItemUpdated` on the hub, ordered with the deltas (`WireTranslator.republish_live`), so a view
(re)opened during a stream is exact; deltas arriving while a page loads are buffered and replayed.

### 4.3 `EventHub` signals (`events.py`)

| Signal | Args |
|---|---|
| `coreStatusChanged` | `CoreStatus` |
| `sessionsChanged` | — (re-query `list_sessions`) |
| `sessionUpserted` | `SessionSummary` (`project_id` None = no project) |
| `projectsChanged` | — (re-query `list_projects`) |
| `transcriptItemAppended` / `transcriptItemUpdated` | `session_id: str, item: TranscriptItem` |
| `transcriptDelta` | `session_id: str, item_id: str, kind: str, delta: str` |
| `transcriptReset` | `session_id: str` |
| `turnStateChanged` | `TurnStatus` (`idle`/`running`/`interrupting`/`failed`, `phase`) |
| `notification` | `Notification` |
| `childUpserted` / `childFinished` | `parent_id: str, ChildSummary` (`childFinished` = terminal) |
| `childProgress` | `parent_id: str, ChildProgress` |
| `workspaceChanged` | `session_id: str, aspect: "files"|"artifacts"|"ledger"` |
| `activeSessionChanged` | `session_id: str` (UI intent; `""` = none) — `hub.set_active_session` |
| `openFileRequested` | `session_id: str, path: str` — `hub.request_open_file` |
| `openChildRequested` | `child_id: str` — `hub.request_open_child` |

Cores call `hub.post(name, *args)` / `hub.post_delta(...)` from any thread (queued, ordered; deltas
coalesce per event-loop turn but never overtake a later non-delta post). UI intents are emitted on the
GUI thread only. Widgets call the core only through
`workers.run_async(fn, *args, on_result=, on_error=, context=self)`.

### 4.4 Shell, panels, rendering

* `shell/main_window.py` exports `MainWindow(core: CoreFacade, hub: EventHub, parent=None)` (a
  `QMainWindow`). **Layout v2 (user decision 2026-12-22, TODO.md "Layout spec"; `LAYOUT_VERSION = 2`,
  v1 dock layouts are ignored):** no docks. `vsplit` = [`hsplit`, `BottomDrawer`]; `hsplit` =
  [rail stub, collapsible `SessionRail`, `chat_split`]; `chat_split` = [`ChatHost`, `SideDrawer`].
  Default: rail + chat + composer only; both drawers hidden and on demand. The side drawer
  (`shell/drawers.py`, session-scoped panes as tabs) groups registered panel ids via `SIDE_DRAWER_TABS`
  (Ledger first, Subagents = tree + child transcripts, Files = tree + viewer, Artifacts; unlisted
  panels get their own tab; `LAYOUT_VERSION = 4` since the Brief / Memo / Reports tabs were removed) and opens from the View menu, tab shortcuts,
  `hub.openFileRequested` (`tab_for_path`), `hub.openChildRequested` and the one-line delegation status
  (`delegation/status_line.py`, docked right of the context ring via `ChatView.add_status_widget`). The global
  bottom drawer (`shell/bottom_drawer.py`) has Usage and minimal Settings (theme override, default
  model/effort for new sessions, reset layout, folders). Persisted in `QSettings` (`mainWindow/geometry`,
  `layoutVersion`, `lastSession`; `shell/railVisible|railWidth|drawerTab|drawerWidth|bottomTab|bottomHeight`)
  — the drawer's tab/width are global, not per session.
* Colours: ONE home, `rendering/theme.py` (fixed Indigo accent, neutral fills, status + flash colours,
  light/dark; `tinted_palette` is laid over the native palette by `app.apply_color_scheme`;
  `set_scheme_override` for the Settings theme). `tests/qt/test_theme.py` fails on a colour literal
  anywhere else. Row/status flashes: `flash.FlashTracker` (one `QVariantAnimation`, reduced-motion aware).
* Panels: `panels.register_panel(PanelSpec(id, title, factory(core, hub) -> QWidget, area, visible,
  group, order, tabify_with, shortcut))` at import of `delegation/panels.py` / `workspace/panels.py`
  (`BUILTIN_PANEL_MODULES`). Panel ids (stable): delegation → `subagents`, `subagent_transcripts`;
  workspace → `files`, `viewer`, `artifacts`, `ledger`. `area`/`tabify_with`/
  `visible` no longer place anything (kept for compatibility); `shortcut` opens the hosting tab.
* Rendering (`rendering/__init__.py`): `markdown_to_document(md, *, base_url, dark, document)`,
  `highlight_code(code, language, *, dark) -> html`, `render_svg(bytes, size) -> QImage`,
  `render_pdf_page(src, page, *, scale) -> QImage`, `pdf_page_count(src)`, `image_from_bytes(bytes, mime)`,
  `is_dark()`. Trade-offs vs a web engine go in `RENDERING_NOTES.md`.

## 5. Ownership map (edit only your rows; request others via cross-owner edits)

| Path | Owner workstream |
|---|---|
| `contracts.py`, `events.py`, `workers.py`, `panels.py`, `app.py`, `__init__.py`, `__main__.py`, `fake_core.py`, `_fake_assets/`, `ARCHITECTURE.md`, `tests/qt/conftest.py`, `tests/qt/test_fake_core_contract.py`, `tests/qt/test_events_and_workers.py`, `tests/qt/test_app_bootstrap.py` | architect (contract changes: additive only; announce) |
| `core/` (`real_core.py` → `RealCore`, `loop.py` → `LoopThread`, `sink.py` → `QtFrameSink`, wire→contract translators), `tests/qt/core/` | core |
| `shell/` (`main_window.py`, session rail, menus, layout persistence, theming tweaks), `tests/qt/shell/` | shell |
| `chat/` (transcript view, streaming markdown, composer with `/` and `@`, controls bar, notifications/toasts), `tests/qt/chat/` | chat |
| `delegation/` (`panels.py` registering `subagents`; tree, live status, child transcript, stop/resume), `tests/qt/delegation/` | delegation |
| `workspace/` (`panels.py` registering files/viewer/artifacts/ledger; code viewer, PDF viewer, ledger graph + node window), `tests/qt/workspace/` | workspace |
| `rendering/`, `RENDERING_NOTES.md`, `tests/qt/test_rendering_and_panels.py` (rendering half) | rendering |
| `share_export.py` (the one "Export Share…" handler), `tests/qt/shell/test_shell_export_share.py` | shell |
| `packaging/**` (3-platform bundles; launcher `--ui qt|none`), `pyproject.toml` `qt` extra | packaging (cross-owner with core maintainers) |
| `chrome.py`, `tests/qt/test_chrome*.py`, `tests/qt/test_throttle_glyphs.py` | rendering |
| `panes.py`, `tests/qt/shell/test_panes.py` | shell |
| `graph/`, `tests/qt/graph/` | workspace (delegation co-consumer) |
| `shell/branding.py` | shell |
| `shell/resources/**` | packaging (generated by `branding/tools/sync_runtime_resources.py`) |

## 6. Known gaps and decisions needed

* **Throttle mode is UI-only until throttling wave T1.** `RealCore.get_throttle_mode` /
  `set_throttle_mode` keep the mode in a per-process dict: not persisted across restarts; not injected
  into turns; no host call, so an unknown session id reads `DEFAULT_THROTTLE_MODE`. Throttling wave T1
  stores it on the session row and injects it via `UserPromptSubmit`, keeping these signatures.

* **Human resume of one child has no core seam.** Stop is implemented: RealCore checks the child descends
  from a session the user owns (delegate lineage) and calls `gateway.interrupt(child_id)` (SOFT-3152 stop
  door: durable stop marker, cooperative stop, descendants wound down). Resume is still missing:
  `spawn.resume_delegation` is a model tool that requires the kernel's parent ContextVar
  (`_resolve_parent_context`) and refuses without it, so `RealCore.resume_child` returns False. Needs a
  user-facing `resume_child(child_session_id, *, gateway)` in `scigent/delegation` — cross-owner.
* **Splash latency (fixed at integrate).** `scigent/model/__init__.py` now loads `ModelRouter` /
  `ModelResponse` lazily (PEP 562), so `import scigent` no longer drags in the router and provider SDKs
  (~9 s → ~0.5 s on this host).
* **Web platform removed (2026-12-22).** The six in-process route seams (`core/web_bridge`), `TeeHub`,
  `--with-web` / `start_web_server` and the accounts email (`SCIGENT_QT_USER_EMAIL`) are gone; RealCore
  calls `SessionHost` methods directly and the caller is always `"local"`. Project create/rename/delete
  has no Qt UI yet (`scigent projects create|rename|delete` covers it).
* **Offscreen style.** Under `QT_QPA_PLATFORM=offscreen` `create_application` uses Fusion: the
  windows11/windowsvista styles need the Windows platform theme and paint white-on-light text headless.

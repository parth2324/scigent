# WEB_REMOVAL — authoritative contract for removing the web/browser platform

Status: decided 2026-12-22 (user decision). Base: HEAD `7c2fc14`. This file is the build contract for five
parallel workstreams; it is orientation once merged (per `CLAUDE.md`, code and tests become the truth).

## 0. Decision summary

* `scigent/platforms/web/**` is deleted entirely (FastAPI app, uvicorn server, OIDC/auth, routes, SSE/WS
  hubs, uploads, hosted share links, the React frontend and its node tree).
* The Qt desktop window with its **in-process core** is the only UI. No process serves HTTP for a UI.
* The framework-free runtime pieces Qt depends on today (turn runner, streaming callbacks, rails, frame
  vocabulary, transcript paging, runtime controls, child rows, updates hub, workspace fs helpers) are
  **moved** (not redesigned) into non-web homes, chiefly a new package `scigent/session_host/`.
* Share survives only as a **static HTML export** built by `scigent/share/export.py` and triggered by a Qt
  "Export Share…" action that writes a file chosen in a save dialog. Hosted links are gone.
* `session_shares` is **dropped** by a new alembic revision (the export writes and reads no share row).
* Accounts/OIDC are removed: the desktop caller is always `"local"`. The `users` table and per-user
  ownership columns stay as they are.
* Headless: launcher `--ui none` / `--smoke-test` becomes a **boot-and-exit smoke** (Postgres, migrate,
  construct gateway + session host, close) via `python -m scigent.session_host.smoke`. No HTTP.
* Kept untouched: indigo theme, ledger, subagents, throttling/capacity assumptions, `branding/**`,
  `livetest/suites/web_tools_*.yaml` (web-search tool suites, not the UI), `scigent/net/netbird.py`.

## 1. Startup sequence after removal

Desktop (default, `Scigent` / `launch.py` / `scigent.ps1|sh|zsh`):

1. Launcher: resolve layout, credentials (Qt dialog or terminal prompts), single-instance claim
   (pidfile `{"pid": <int>, "ui": "qt", "url": ""}`).
2. Launcher: start PostgreSQL (`postgres.py`, sticky `pg_port`), run `alembic upgrade head` (`core.migrate`).
3. Launcher: `enter_core_env(child_env(...))`, Qt preflight; preflight failure is a hard `StageError`
   (dialog), never a browser fallback.
4. Qt `Bootstrap(core, hub, show_splash=...)` → `RealCore.start(hub)`:
   kill-on-close job → `ScigentConfig.from_env()` → `ScigentGateway(config)` entered →
   private `LoopThread` → `SessionHost(gateway, config, QtFrameSink(WireTranslator(...)), caller="local")` →
   `await host.start()` on that loop (arms rails) → subscribe `scigent.delegation.updates_hub` → poll thread →
   `coreStatusChanged(ready)`.
5. Shutdown: stop pollers → interrupt in-flight turns (bounded wait) → unsubscribe updates hub →
   `await host.close()` → `gateway.shutdown` memory sweep (unbounded, SOFT-2266) → gateway `__exit__` →
   stop loop → launcher stops Postgres.

Headless smoke (`--ui none` or `--smoke-test`): steps 1-2 (no window, no credential prompt beyond what is
already saved), then run `[python, "-m", "scigent.session_host.smoke"]` with `child_env(...)` under a timeout of
`--core-timeout` seconds; exit with its code; stop Postgres. Nothing is persisted to `launcher.json` for it.

CLI (`scigent chat|ask|analyze|projects|...`) is unchanged except that `scigent web` no longer exists.

## 2. New and moved modules (owner: backend) — PINNED INTERFACES

### 2.1 `scigent/session_host/` (new package; replaces `create_web_app` as Qt's composition root)

All modules are fastapi/starlette/uvicorn-free. Moves keep behaviour; only HTTP plumbing
(`Request`, `HTTPException`, `_assert_owned(request…)`) is replaced by the caller identity fixed at
construction and the errors below.

| New module | Source at 7c2fc14 | Notes |
|---|---|---|
| `__init__.py` | — | re-exports `SessionHost`, `FramePublisher`, `NullFramePublisher`, `HostRefused`, `SessionNotOwned` |
| `errors.py` | — | see below |
| `publisher.py` | `web/sse.py` | `FramePublisher` Protocol, `NullFramePublisher`, `marshal_to_loop`. `SSEHub` (browser subscribe/replay) is deleted. |
| `frames.py` | `web/translate.py` | `EVT_*` vocabulary, `messages_to_items`, `extract_user_text`, `synthesize_session_title`, `cursor_to_row_id`. `sse_frame` deleted. **Single owner of the frame vocabulary** (`fanout_sink`, Qt `wire.py` and tests pin parity to it). |
| `contract.py` | `web/contract.py` (subset) | Pydantic: `EventRequest`, `SessionCreateRequest`, `RuntimeControlsCreate`, `RuntimeControlsPatch`, `RuntimeControlsView` (+ stored/effective views), `UpdateSessionRequest`, `SessionUpdateResponse`, `SessionListItem`, `SessionSnapshot` (only if still used), `ConversationItemModel`, `SkillSummary`. Deleted: `MeResponse`, `InfoResponse`, project request/response models, `SessionLedgerResponse`, every `Share*` model, `ShareRenderRequest`. |
| `turns.py` | `web/turns.py` | `run_turn_blocking`, `streaming_callbacks` |
| `activity.py` | `web/activity.py` | `web_activity_observer` renamed `activity_observer`; `child_spawned_delta`, `child_session_delta`, `active_tool_calls` unchanged names |
| `child_stream.py` | `web/child_stream.py` | `WebChildStreams`→`ChildStreams`, `web_child_streams`→`child_streams` |
| `wake_stream.py` | `web/wake_stream.py` | `WebWakeStream`→`WakeStream` |
| `idle_notify.py` | `web/idle_notify.py` | `WebIdleNotify`→`IdleNotify` |
| `host.py` | `web/app.py` §1a pieces | `SessionHost` (rails = old lifespan body; `_TurnRunner`, `_DrainSeedDurability`, `_spawn_drain_if_idle`, `WakeDrainSubscriber`, transcript paging, `_recent_session_items`, `_is_delegating_child`, `_attachments_for_rows`, runtime-controls helpers, `_visible_skill_summaries`, `post_event` body) |
| `smoke.py` | — | `python -m scigent.session_host.smoke` (see §2.6) |

`errors.py` (pinned):

```python
class HostRefused(Exception):
    """A request the host refuses. ``code`` in {"invalid", "not_found", "forbidden", "conflict", "busy"}."""
    def __init__(self, code: str, message: str, detail: object = None) -> None: ...
    code: str
    message: str          # user-presentable
    detail: object        # the old HTTPException detail, for logs/tests

class SessionNotOwned(HostRefused):
    """Session missing or not owned by the host's caller (old 403/404). code is "not_found"."""
```

`publisher.py` (pinned; this is exactly the SSEHub surface the moved publishers already call):

```python
class FramePublisher(Protocol):
    def publish(self, session_id: str, event_type: str, data: dict) -> int: ...   # >0 = delivered
    def end_inflight(self, session_id: str) -> None: ...
    def checkpoint_inflight(self, session_id: str, response_id: str) -> None: ...
    def set_flush_hook(self, session_id: str, hook: Callable[[], bool] | None, *,
                       if_current: Callable[[], bool] | None = None) -> None: ...

class NullFramePublisher:  # publish returns 0; the rest are no-ops
    ...

def marshal_to_loop(...)  # unchanged signature from web/sse.py
```

`host.py` — `SessionHost` (pinned):

```python
class SessionHost:
    def __init__(self, gateway: Gateway, config: ScigentConfig, publisher: FramePublisher,
                 *, caller: str = "local") -> None: ...
    publisher: FramePublisher
    loop: asyncio.AbstractEventLoop | None          # captured by start()

    # lifecycle — both MUST be awaited on the loop that will own publishing (Qt's LoopThread)
    async def start(self) -> None: ...   # arms IdleNotify (CHILD_FINISHED, REVIEW_ESCALATED, async_=True),
                                         # WakeDrainSubscriber (WAKE_FINISHED), WakeStream via
                                         # gateway.set_wake_stream_hook (getattr-gated), child_streams(...)
    async def close(self) -> None: ...   # reverse order of the old lifespan finally; idempotent

    def is_child_streaming(self, session_id: str) -> bool: ...   # replaces app.state.child_streams

    # SYNC — call from a worker thread (never the loop thread). Return plain JSON dicts with exactly the
    # shape `web_bridge.response_json(route(...))` produced at 7c2fc14.
    def list_sessions(self, *, limit: int = 50, include_archived: bool = False) -> dict: ...
        # {"object": "list", "data": [SessionListItem dicts], "has_more": bool, "first_id", "last_id"}
    def create_session(self, body: SessionCreateRequest | None = None) -> dict: ...      # {"id": sid, ...}
    def update_session(self, session_id: str, body: UpdateSessionRequest) -> dict: ...   # SessionUpdateResponse dump
    def list_items(self, session_id: str, *, limit: int = 50, order: str = "desc",
                   after: str | None = None, around: str | None = None, window: int = 40) -> dict: ...
    def runtime_controls_view(self, session_id: str) -> dict: ...      # RuntimeControlsView dump; HostRefused("conflict") if stored controls invalid
    def runtime_controls_editable(self, session_id: str) -> bool: ...  # old _runtime_controls_visible
    def update_runtime_controls(self, session_id: str, body: RuntimeControlsPatch) -> dict: ...  # RuntimeControlsView dump
    def visible_skills(self) -> list[dict]: ...                        # [{"name": str, "description": str}]

    # ASYNC — schedule on self.loop (Qt: LoopThread.submit(host.post_event(...)))
    async def post_event(self, session_id: str, ev: EventRequest) -> dict: ...
        # Same six event types and same return dicts as the old route
        # ({"queued": True}, {"queued": True, "signalled": bool}, {"deduped": True, "duplicate_of_item_id": ..., "reason": ...},
        #  {"queued": True, "stopped": True}); any other type -> HostRefused("invalid").
        # The `file_id` attachment branch is deleted (attachments are `[Attached: <path>]` text).
```

Ownership: every session-scoped method raises `SessionNotOwned` when the session does not exist or its
owner (`StateDB.get_session_owner`) is not `caller`. No other error type escapes except programming errors.

### 2.2 Other moves (owner: backend)

| New home | Source | Pinned API |
|---|---|---|
| `scigent/delegation/updates_hub.py` | `web/session_updates_hub.py` | unchanged: `child_event_frame(*, host_session_id, child_session_id, event)`, `subscribe(caller="local", *, maxsize=...) -> asyncio.Queue`, `unsubscribe(queue)`, `subscriber_count()`, `publish(frame, *, owner)`, `reset_for_tests()`. Frame shape unchanged: `{"type": "child_event", "host_session_id": ..., "event": {...}}`. |
| `scigent/delegation/child_sessions.py` | `web/child_sessions.py` + `web/persona_display.py` (`display_persona`) | `to_child_session_summary(row) -> ChildSessionSummary` (pydantic; `.model_dump()` shape unchanged; the model class now lives here), `delegate_child_patch(row) -> dict` |
| `scigent/state/workspace_fs.py` | `web/filesystem.py` | `resolve_within(root, rel)`, `dir_entries(root, rel, *, limit, order)`, `file_content(root, rel, *, max_bytes=...)`, `search(root, *, q, include, exclude, limit)` — unchanged signatures. `changes` deleted. |
| `scigent/state/transcript.py` | `web/translate.py` | add public `is_tool_result_row(row) -> bool` and `started_at_to_epoch(value) -> float` |

`scigent/delegation/fanout_sink.py`: `_HUB_MODULE = "scigent.delegation.updates_hub"` (keep the lazy
`sys.modules` gate), import `delegate_child_patch` from `scigent.delegation.child_sessions`, and
`_EVT_CHILD_SESSION_UPDATED` must equal `scigent.session_host.frames.EVT_CHILD_SESSION_UPDATED`.

### 2.3 Share export — `scigent/share/export.py` (owner: backend)

`scigent/share/{contract,snapshot,redact,identity_map,render}.py` stay DB-free; `export.py` is the
package's only DB-aware module (update `share/__init__.py` / `render.py` docstrings to say so).
Moves from `web/app.py`: `_share_display_name`, `_share_created_at`, `_share_path_roots`,
`_share_message_content`, `_ShareExportDocument`, `_SHARE_DELEGATION_TOOLS`, `_share_spawn_anchors`,
`_share_filename` (+ its two regexes), `_render_share_or_413` (now raises), `_utc_now_z`,
`_share_label_members`, and the closures `_share_identity`, `_share_freeze`, `_share_member_rows`,
`_share_ledger_snapshot`, `_share_ledger`, `_share_export_document`. Deleted: `_json_literal`,
`_in_json_space`, `_share_egress` and every link helper; `/share/preview` has no replacement.

Pinned public API:

```python
@dataclass(frozen=True)
class SessionShareExport:
    filename: str            # _share_filename(payload): "scigent-session-<handle>[-<YYYY-MM-DD>].html"
    html: str                # complete static document; no <script>; CSP meta = render.SHARE_CSP;
                             # folded ledger groups are <details>; <= SHARE_HTML_MAX_BYTES UTF-8 bytes
    report: RedactionReport  # merged over all members + the ledger

class ShareExportError(Exception):
    user_message: str        # user-presentable, used verbatim by Qt
class ShareExportNotFound(ShareExportError): ...   # session missing / not owned by caller
class ShareExportBusy(ShareExportError): ...       # StateDB.ShareFreezeConflict: "A turn is writing to this session; try again in a moment."
class ShareExportRefused(ShareExportError): ...    # freeze ValueError (unlabellable tree)
class ShareExportTooLarge(ShareExportError):       # transcript input budget or rendered size over cap
    size_bytes: int
    limit_bytes: int

def export_session_share_html(
    config: ScigentConfig,
    state_db: StateDB,
    session_id: str,
    *,
    caller: str = "local",
    include_tool_results: bool = False,
    now: datetime | None = None,      # frozen_at stamp; None = utcnow
) -> SessionShareExport: ...
```

Behaviour = the old `POST /v1/sessions/{id}/share/export` body: freeze the delegate tree under
`session_id` (`freeze_share_pin`, root-first), one `build_share_snapshot` per member with a shared aliases
map, `ChildSession` tree, ledger via `get_ledger_view(root, limit=SHARE_LEDGER_MAX_NODES)` →
`ledger_share_snapshot(view, message_watermark=...)` → `redact_ledger_snapshot`, `render_share_html`.
Owner email/display name come from `state_db.get_session_owner(session_id)` (no gateway dependency).
Synchronous and CPU-heavy: callers run it off the UI thread. Heavy imports (re2 redaction) stay lazy.

StateDB methods the export may call (the test fake implements exactly these): `get_user_id`,
`get_session_owner`, `freeze_share_pin`, `share_transcript_page`, `get_ledger_view`,
`existing_session_ids`, `fork_lineage_owners`.

### 2.4 DB: drop `session_shares` (owner: backend)

* New revision file `alembic/versions/2026_12_22_2000-d1e5a7c9b2f4_drop_session_shares.py`:
  `revision = "d1e5a7c9b2f4"`, `down_revision = "8a6c0e2f4b91"`; `upgrade()` executes
  `DROP TABLE IF EXISTS session_shares` (its index/constraints go with it); `downgrade()` raises
  `NotImplementedError` (pre-release, same policy as `8a6c0e2f4b91`). Do not edit historical revisions.
* `alembic/HEAD` last line becomes `d1e5a7c9b2f4`.
* `scigent/state/models.py`: delete `SessionShare`.
* `scigent/state/schema_contract.py`: `_ANCHOR_COLUMNS = frozenset({("session_ledger_nodes", "folded_into"),
  ("sessions", "ledger_revision")})`; `_ANCHOR_TABLES` unchanged.
* `scigent/state/db.py` keep: `freeze_share_pin`, `_share_spawn_edges`, `_lock_member_transcripts`,
  `_SHARE_TREE_SQL`, `share_transcript_page`, `ShareFreezeConflict`, `existing_session_ids`,
  `fork_lineage_owners`, the `ShareMember`/`SnapshotPin` imports. Delete: `create_session_share`,
  `get_session_share`, `get_session_share_root_session_id`, `list_session_shares`,
  `revoke_session_share`, `pin_from_share_row`, `share_children`, `_SESSION_SHARE_LIST_COLUMNS`,
  `share_is_expired`, `share_row_is_live`.
* `scigent/share/contract.py`: delete `ShareKind`, `ShareMode`, `SHARE_DEFAULT_TTL_DAYS` and the
  on-server-share comment block; fix `__all__` and the `session_shares.ledger_snapshot` docstring.

### 2.5 Config, CLI, auth, gateway (owner: backend)

* `scigent/config.py`: delete `_default_web_listen_port`, `_default_web_host`, `AuthConfig`, and
  `ScigentConfig.web_listen_port`, `.web_host`, `.auth`. Env vars `SCIGENT_WEB_*` are no longer read.
* `scigent/credentials/org_config.py`: drop `SCIGENT_WEB_OIDC_CLIENT_SECRET`, `SCIGENT_WEB_SESSION_SECRET`.
* `scigent/cli.py`: delete the `web` command and `_resolve_web_bind`; add
  `scigent projects create <label>`, `scigent projects rename <identity-or-label> <new-label>`,
  `scigent projects delete <identity-or-label>` over `StateDB.create_project/rename_project/delete_project`
  for the `local` user (the only creation door now that `POST /v1/projects` is gone); reword
  "create one in the web UI" → "create one with `scigent projects create`".
* `Gateway.close_all_for_user` (contract + runner): delete (logout-only caller).
* Comment/docstring sweep listed in the server inventory (kernel/*, gateway/*, delegation/*,
  state/db.py, state/transcript.py, pubsub/registry.py, agents/registry.py, inflight_runs.py,
  platforms/cli/adapter.py, platforms/internal_tools.py, share/*): repoint to the new homes.
* Model-facing markdown: grep confirmed no prompt/skill/soul text references the web UI; do not edit any.

### 2.6 `scigent/session_host/smoke.py` (owner: backend; consumed by launcher + CI)

`python -m scigent.session_host.smoke`: `ScigentConfig.from_env()` → `ScigentGateway(config)` entered
(migrates/connects) → new asyncio loop → `SessionHost(gw, cfg, NullFramePublisher())` → `start()` →
`close()` → gateway exit **without** the memory sweep → print `scigent headless smoke: ok` and exit 0.
Any exception: print one line `scigent headless smoke: FAILED: <exc>` to stderr, exit 1. Never calls a model.

## 3. Qt (owner: qt) — PINNED INTERFACES

* `scigent/platforms/qt/app.py`: `Bootstrap.__init__(self, core, hub, *, show_splash: bool = True,
  window_factory=None)` — `with_web` removed; `--with-web` argparse flag removed. Keep the
  `AppUserModelID` `"Scigent.Desktop"` text intact (launcher test reads it).
* `core/web_bridge.py` deleted; `LoopThread` moves to `core/loop.py` (same class, same API).
* `core/sink.py`: delete `TeeHub`; rename `QtSseSink` → `QtFrameSink` (implements `FramePublisher`).
* `core/real_core.py`: constructor param `web_app_factory` → `session_host_factory:
  Callable[[gateway, config, FramePublisher], SessionHost] | None` (default constructs `SessionHost(...,
  caller="local")`); drop `authed_email`, `USER_EMAIL_ENV`, `self.app`, `start_web_server`, the web
  teardown step; call `SessionHost` methods directly; map `SessionNotOwned` → `SessionNotFound`,
  `HostRefused` → `SendResult(False, reason=exc.message)` (send/slash) or `CoreError(exc.message)`;
  `turn_status` uses `host.is_child_streaming`; imports move to `scigent.session_host.contract`,
  `scigent.delegation.child_sessions`, `scigent.state.workspace_fs`, `scigent.delegation.updates_hub`.
* `core/wire.py`: keeps its own constants (import-light) but its comment names
  `scigent.session_host.frames` as the owner; a qt test asserts parity.
* `contracts.py`: add

  ```python
  @dataclass(frozen=True)
  class ShareExport:
      filename: str          # suggested file name for the save dialog
      html: str
      report_summary: str    # one line, e.g. RedactionReport.summary()
  # CoreFacade:
  def export_share(self, session_id: str, *, include_tool_results: bool = False) -> ShareExport: ...
  ```
  `RealCore.export_share` calls `scigent.share.export.export_session_share_html(self.config,
  <state_db>, session_id, caller=self._caller, include_tool_results=...)`; maps `ShareExportNotFound` →
  `SessionNotFound`, other `ShareExportError` → `CoreError(exc.user_message)`. `FakeCore.export_share`
  returns a small deterministic static document (may use `scigent.share.render` with an in-memory payload).
* UI: one handler (shared, not copied) `export_share_for(session_id)`: `QFileDialog.getSaveFileName(parent,
  "Export Share", <default dir>/<filename>, "HTML files (*.html)")` is shown **after** the export runs on a
  worker (`run_async`) so the suggested filename is the real one; on accept, write UTF-8 bytes on a worker;
  then a status-bar message "Exported to <path>". No preview dialog; `include_tool_results` not exposed
  (always False). Entry points: main window Session menu `act_export_share` ("&Export Share…", after Archive,
  enabled like Rename/Archive), session rail context menu, and an "Export…" tool button in the ledger drawer
  toolbar (`workspace/ledger.py` `LedgerPanel`). Errors show the `CoreError` message.

## 4. Launcher (owner: launcher) — PINNED INTERFACES

* `core.child_env(layout, *, scigent_home, pg_port, password, db_name, credentials=None,
  worker_backend="", claude_cli_path=None)` — **`core_port` removed**; no longer sets `SCIGENT_WEB_HOST` /
  `SCIGENT_WEB_LISTEN_PORT` (keep both names in `_OWNED_KEYS` so a stray dev export is scrubbed).
* `core.py`: delete `CoreServer`, `core_argv`, `HEALTH_PATH`, `http_get`; add
  `smoke_argv(python: Path) -> list[str]` = `[str(python), "-m", "scigent.session_host.smoke"]`.
* `ui.py` deleted (no `SHELLS` registry). `setup.py` loses the browser front end, and (post-review) the
  uncalled terminal `run_terminal` prompts: the Qt dialog is the only interactive setup; terminal users
  use `--claude-setup-token`.
* CLI flags: `--ui {qt,none}` (default qt; `none` = headless smoke, never saved); `--smoke-test` = `--ui none`;
  removed: `--no-browser`, `--with-web`, `--port` (passing them is an argparse error, exit 2);
  `--core-timeout` now bounds the smoke child. `--status` is pid-only.
* Settings migration (`state.Settings`): remove fields `ui`, `ui_explicit`, `core_port` (and
  `DEFAULT_CORE_PORT`). `Settings.load`: if the raw file has `ui` not in `(None, "qt")`, log at INFO
  "the browser UI was removed; Scigent now opens the desktop window" (once per load: it repeats on each run
  until something saves the file, e.g. `--dry-run`/`--status` never save); unknown keys are ignored and
  dropped on the next `save()`.
* Pidfile written as `{"pid": <int>, "ui": "qt", "url": ""}`. `forward_to_running` never opens a browser:
  a legacy pidfile with `"ui": "browser"` logs "already running (pid N, url U); stop it with --stop" and
  returns 0; a qt instance gets `focus.request`.
* Qt preflight failure → `raise StageError(reason)` (dialog via `_notify_failure`), no fallback.
* `qt_shell.QtOptions.with_web` removed; call `qtapp.Bootstrap(core, hub, show_splash=False)`.
* `procs.KillOnCloseJob` / `reap_group`: delete (no remaining caller).

## 5. Packaging, scripts, CI, Docker (owner: packaging)

* Delete: `docker/app/**`, `scripts/start_scigent.py`, `scripts/start_caddy.py`, `scripts/start_netbird.py`,
  `scripts/omnigent_frontend_pull.sh`, `scripts/omnigent_frontend_publish.sh`, `scripts/omnigent_fork_seed.sh`,
  `scripts/omnigent_sync_anchor.env`.
* `packaging/build_bundle.py`: drop `FRONTEND_REL`, frontend ignore special case, dist copy, `--frontend-dist`,
  `--allow-missing-frontend`. Platform scripts: drop `--build-frontend`/`$BuildFrontend` and npm blocks.
  `packaging/versions.env`: drop `NODE_VERSION`. Comment fixes in `scigent.iss`, `Scigent.cmd`, `AppRun`
  (keep `AppUserModelID: "Scigent.Desktop"` text intact).
* CI `package-{windows,linux,macos}.yml`: drop setup-node and "Build frontend"; rename "Smoke test (web)" →
  "Smoke test (headless)" (still `launch.py --smoke-test`; **amended post-review: `continue-on-error` on
  every OS until its first green run**, because its success path has never run anywhere);
  drop the frontend log path; keep `--ui-smoke` steps. `qt-ui-tests.yml`: add `scigent/share/**` and
  `scigent/session_host/**` to `paths`.
* `scigent.ps1` / `scigent.sh`: drop the web UI build section and `SCIGENT_REBUILD_UI` / `SCIGENT_SKIP_UI`,
  `--ui browser` docs; if `pip install -e .[qt]` fails, exit 1 with "PySide6 has no wheel for this host; the
  desktop app cannot run here (CLI-only: pip install -e .)". `scigent.zsh`: header comment.
* `scripts/verify_share_export.py`: byte-level checks only (playwright/`FRONTEND` removed); docstring names the
  Qt "Export Share…" action.
* `.gitignore`: ~~drop `node_modules/`~~ **amended post-review: keep `node_modules/`** (old checkouts keep
  the ignored frontend tree on disk); `build_bundle.py` keeps `node_modules` in its app-copy ignore set and
  refuses to build while a left-over `scigent/platforms/web` exists. `docker/scigent_base_img/Dockerfile`: header comment only.
  `docker-compose.local.yml`: unchanged. `packaging/README.md`, `packaging/OPEN_QUESTIONS.md`: rewrite the
  browser/web parts; record the `ui=browser` migration.

## 6. Tests, deps, docs (owner: tests-deps-docs)

* Delete `tests/web/**`. Move `test_digest_module_is_gone` to `tests/state/`.
* New `tests/share/test_share_export.py`: the three pure tests moved from `tests/web/test_share_session_ledger.py`
  (with their helpers), plus the watermark test rewritten against `export_session_share_html` with a fake
  StateDB implementing exactly the §2.3 method list (assert static, no `<script>`, `<details>` groups, `#m10`
  link, owner email + child real id absent, watermark cut), plus error mapping (`ShareFreezeConflict` →
  `ShareExportBusy`, unowned → `ShareExportNotFound`).
* New `tests/session_host/test_session_host.py` with a fake gateway: `start()` subscribes the three bus
  rails and sets the wake hook, `close()` reverses; `post_event` with an unknown type → `HostRefused("invalid")`;
  unowned session → `SessionNotOwned`; `NullFramePublisher.publish` returns 0.
* New `tests/state/test_drop_session_shares_migration.py`: revision/down_revision pins, downgrade raises,
  `session_shares` not in `Base.metadata.tables`, `alembic/HEAD` last line `d1e5a7c9b2f4`.
  Update `tests/state/test_ledger_only_migration.py`: HEAD assertion (line 39) moves to the new test; drop the
  `session_shares` column assertions (74-91) and pin the new `_ANCHOR_COLUMNS`. Keep the source-only asserts.
* Re-point imports: `tests/spawn_fanout/test_ui_transport.py` (hub → `scigent.delegation.updates_hub`,
  `EVT_CHILD_SESSION_UPDATED` → `scigent.session_host.frames`), `tests/spawn_fanout/test_spawn_fanout.py`,
  `tests/fanout_bridge/test_launching_and_exit.py` (→ `scigent.delegation.child_sessions`),
  `tests/host_persistent/test_q11_in_host_cli.py` (hub). `tests/integration/test_wave1_integration.py`: drop
  `core_port=2`. `tests/fanout/test_fanout_prompt_homes.py`: drop the dead frontend branch.
  `tests/test_smoke_imports.py`: replace `scigent.platforms.web.app` with `scigent.session_host`,
  `scigent.session_host.host`, `scigent.share.export`, `scigent.delegation.updates_hub`,
  `scigent.delegation.child_sessions`, `scigent.state.workspace_fs`.
* `pyproject.toml`: remove `fastapi`, `authlib`, `itsdangerous`, `joserfc`; replace `uvicorn[standard]>=0.30`
  with `uvicorn>=0.31` (still used by `scigent/mcp_servers/infra.py`); keep `httpx`, `pydantic`. Reword the
  `qt` extra comment (qt is the only UI). No lockfiles are tracked.
* `tests/README.md`: mention `tests/share` and `tests/session_host` if it lists directories.

## 7. Ownership boundaries (disjoint)

| Workstream | Owns |
|---|---|
| backend | `scigent/**` except `scigent/platforms/qt/**`; `alembic/**` |
| launcher | `packaging/launcher/**` (incl. its tests) |
| packaging | `packaging/**` except `packaging/launcher/**`; `scripts/**`; `scigent.ps1`, `scigent.sh`, `scigent.zsh`; `docker/**`, `docker-compose*.yml`; `.github/**`; `.gitattributes`, `.gitignore` |
| qt | `scigent/platforms/qt/**`; `tests/qt/**` |
| tests-deps-docs | `tests/**` except `tests/qt/**`; `pyproject.toml`; root-level docs/READMEs outside `scigent/` (not this file) |

`docs/WEB_REMOVAL.md` is owned by the architect; builders do not edit it. Any interface change discovered
during the build is reported back, not improvised.

## 7a. Post-review decisions (fixer pass, 2026-12-22)

* **Ledger order in the export.** A fold group sorts at its FIRST MEMBER's position (the store mints it
  after its members). The rule's one home is `scigent.state.session_ledger.fold_display_order`; the Qt
  drawer (`workspace/ledger.py::_top_level_order`) and `share/render.py::_display_children` both call it.
  `render_ledger` keeps its own `display_seq` (same rule, also sorts active before resolved).
* **Unanchored ledger nodes are not cut** by the export's message watermark (documented in
  `share/export.py`); a node written between freeze and ledger read can appear. Accepted for a local
  one-shot export.
* **`message_attachments`**: kept READ-ONLY for legacy transcripts (`get_message_content_blocks` still
  merges old rows). Its only writer `StateDB.set_message_content_blocks` is deleted. Dropping the table
  is tied to "real file attachments in Qt" (s8).
* **Cold-mount helpers kept, not deleted**: `session_host.activity.active_tool_calls`,
  `ChildStreams.response_id_for`, `LiveSpanIndex.open_calls`/`current_turn` have no production caller;
  kept (docstrings say so) for a Qt cold-mount "tool in progress" card (s8).
* **`AgentManifest.display_description`**: kept with the nine bundled persona values; display-only, no
  reader now; candidate Qt persona tooltip (s8).
* **`FramePublisher.end_inflight/checkpoint_inflight/set_flush_hook`**: kept as pinned (s2.1); every
  implementation is a no-op. Comments no longer name the removed `_InflightText`.
* **`StateDB.get_ledger_active_total`**: kept as a tested StateDB query (no production caller).
* **Debug env** `SCIGENT_WEB_CARD_TRACE` renamed `SCIGENT_CARD_TRACE` (old name still read).
* **Qt export errors**: `SessionNotFound` shows "This session no longer exists."; write failures show
  "Could not write <path>: <reason>"; any non-`ShareExportError` in `RealCore.export_share` is logged and
  shown as "The share export failed; see the log."; a typed name without `.html` asks before replacing
  an existing `<name>.html`.
* **CI paths**: the three package workflows also trigger on `scigent/session_host/**`,
  `scigent/share/**`, `scigent/state/**`, `alembic/**`.
* **History docs** `delegation/WAVE2_INTERFACES.md`, `state/LEDGER_ONLY.md`: restored to their HEAD text
  with a one-line "web platform removed" note (no invented paths).

## 8. Open follow-ups (not in this change)

* Qt project create/rename/delete UI (CLI covers it now).
* Real file attachments (images/PDF blocks) in Qt; today `[Attached: <path>]` text only.
* A postgres-marked test for `freeze_share_pin` + `share_transcript_page` against a real PG (fixture
  `pg_state_db` exists; add when a PG is available in CI).
* Whether the share CSS should be re-derived from the Qt theme tokens (unchanged for now).
* Run the headless smoke (`--smoke-test`) green once on Linux/macOS (workflow_dispatch), then make it
  blocking again; OPEN_QUESTIONS.md records it. Windows stays non-blocking (script_supervisor item 1).
* A Postgres-backed end-to-end run of `export_session_share_html` (real `freeze_share_pin` advisory
  lock, labelling, watermark); `tests/share/test_share_export_sqlite.py` covers everything else over a
  real SQLite StateDB with only the freeze replaced.
* Collapse `FramePublisher` to `publish` and drop the rails' in-flight replay plumbing (`if_current`
  closures, checkpoint calls in turns/wake/child streams), unless a replaying sink is planned.
* Qt cold-mount "tool in progress" card from `active_tool_calls`/`response_id_for`, or delete them with
  `LiveSpanIndex.open_calls`/`current_turn`.
* Show `display_description` in Qt (persona tooltip) or remove the field and the nine YAML values together.
* Drop `message_attachments` (and `get_message_content_blocks`) when Qt gets real attachments.
* Export: optionally record the ledger revision/max seq in the pin to cut unanchored nodes too.
* Windows headless smoke child has no kill-on-close job (the launcher's was removed); restore one if CI
  shows orphans.

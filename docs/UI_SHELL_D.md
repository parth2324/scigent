# UI shell round D: rail top, projects, window chrome, popover

Plan only. This file is a scratch plan for one workflow round. Code, contracts and tests are the truth.

The request, verbatim: "remove the specialists drop down in profile selection. the pane group on the right should also
be collapsable. remove the search and + new thing in the left pane, instead the logo should be hover over style button
that makes new session. you should allow sessions to be in projects, drop down collapsable in the UI, and the show
archichived should be drop up at the bottom than a check box. remobe the bottom free area where you just have usage and
settings at the bottom right lol, it looks very weird, Instead next to the logo in the left pane i.e. same height
constraint, have some progress bar style representation, and more can be found using the menu bar at the top ofc,
which i will also refine soon."

All paths below are relative to `minimal_harness/`. `qt/` means `scigent/platforms/qt/`.

## 1. Findings (from source)

1. **Rail** (`qt/shell/session_rail.py`, 754 lines). It contains `SessionListModel` (the source of truth for every
   host session, archived ones included), `SessionFilterProxy` (newest first, hides archived unless shown, does the
   search), `SessionDelegate` (two-line row: indicator, title, then `project_name · time · cost`), and `SessionRail`.
   The rail's top is `BrandHeader` (`qt/shell/branding.py`: a mark label plus a wordmark label, with the wordmark hidden
   below `HEADER_MARK_ONLY_BELOW = 200` px). Under it is a row with `search` (QLineEdit `SessionSearch`), `new_button`
   (`NewSessionButton`, flat) and `collapse_button` (`CollapseRailButton`, icon, `chevron_left`). Then come `view`
   (QListView `SessionList`) and `show_archived` (QCheckBox `ShowArchived`). `refresh()` lists with
   `include_archived = show_archived.isChecked()`.
2. **"Hypoxia" subtitle** = `SessionSummary.project_name`. In FakeCore it is seed data only (`fake_core.py` `_seed`,
   on `sess_lactate` and `sess_fanout`). In RealCore it is the **real project label**: `SessionListItem.project_name` is
   `projects.display_name` (`session_host/host.py` `project_label`). On a real install, every session in the default
   project currently shows the subtitle "default".
3. **Projects already exist in the real core. No DB migration is needed.** `state/models.py` `Project` has `id`,
   `user_id`, immutable `name` (identity), editable `display_name` (label) and `is_default`, with a partial unique index
   giving one default per user. Labels are unique per user (`uq_projects_user_label`). `sessions.project_id` is NOT NULL,
   and "unfiled" means the user's `is_default` project (documented in `StateDB.delete_project`). `StateDB` has
   `list_projects`, `get_project`, `default_project`, `create_project` (raises `ProjectNameConflictError`),
   `rename_project` (raises conflict or `DefaultProjectRenameError`), `delete_project` (reparents every dependent row onto
   default, **including project memory, findings and tool cache**; raises `DefaultProjectDeletionError`),
   `session_ids_in_project`, `move_session_to_project` and `delegate_tree_ids`.
   `SessionHost.update_session(session_id, UpdateSessionRequest(project_id=int))` already performs a **move**, with
   tree locks, a busy check, the DB write and `gateway.repoint_project` with compensation. There is **no** SessionHost
   project CRUD: the web routes that did it were removed. The CLI `scigent projects delete` calls
   `db.delete_project` directly, without locks, and tells the user to close the app first.
4. **Plan usage data does not exist yet.** The Usage & Settings drawer (`qt/shell/bottom_drawer.py` `UsagePane`)
   shows per-session tokens and capacity (`CoreFacade.usage_snapshot` → `UsageSnapshot`/`CapacitySnapshot`). Nothing in
   `scigent/` reads `rate_limit_event`. Throttling plan layer B (`../scigent_throttling_plan.md`: soft 80%, hard 95%) is
   unimplemented. The shape is pinned by spike S9 (`../scigent_spikes.md`): `rate_limit_info.raw["unifiedWindows"]`
   `["five_hour"|"seven_day"]` = `{utilization: 0..1, resetsAt: epoch s, status}`. It fires once per CLI process, on
   state change. The SDK's parsed `RateLimitInfo.utilization` is always None, so it must not be read. The SDK has
   `claude_agent_sdk.types.RateLimitEvent`. The stream reader is
   `ClaudeCodeProvider._handle_stream_message` (`scigent/model/providers/claude_code.py` ~L1294), which dispatches on
   `mtype = type(msg).__name__`. Persistent workers are threads in the app process (`worker_process.LoopThread`), so a
   process-wide store is visible to RealCore.
5. **Status bar** (`qt/shell/main_window.py` `_build_status_bar`). It holds `RunningLabel`, `RunningSeparator`,
   `CoreStatusLabel` and `BottomDrawerButton`, which shows the `act_toggle_bottom` "Usage && Settings" action (Ctrl+J).
   `statusBar().showMessage` is called in `main_window.py` (layout reset, creating session, stopping, error, turn phase,
   core degraded/error), in `share_export._status_notifier` (export results) and in the `notifier.py` fallback (no
   tray). Note that **calling `QMainWindow.statusBar()` creates the bar**, so every caller must go. `app.py`'s fallback
   window (the "shell not installed" case) is a different window and can keep its bar.
6. **Right pane group** = `qt/shell/drawers.py` `SideDrawer` (a PaneFrame holding a QTabWidget: Ledger, Subagents,
   Files, Artifacts) inside `chat_split`. It can already be hidden: an `X` corner button (`close_button`,
   `SideDrawerClose`), View > Side Panel (Ctrl+Alt+B, `act_toggle_drawer`) and `set_drawer_visible`. Once hidden it has
   **no on-screen way back**. Visibility is remembered through `shell/ledgerPaneOpen` (closing it by any user action sets
   that key to False), and the tab and width through `shell/drawerTab` / `shell/drawerWidth`. The rail's collapsed state
   uses `rail_stub`, a slim PaneFrame with the mark and a `chevron_right` button: that is the pattern to mirror.
7. **Find** = `act_find` "&Find Session…" (Ctrl+K) in the **Edit** menu, which calls `MainWindow.find_session` →
   `rail.focus_search()`.
8. **Specialists row** = `qt/chat/controls.py` `RuntimeControlsPopover`: `specialists_toggle`
   ("Specialists: model · effort", objectName `specialistsToggle`), `specialists` (`specialistsSection`),
   `specialist_model_combo`, `specialist_effort_slider`, `_toggle_specialists` and `set_specialist_title`. It is wired
   in the composer controls class around L298–L369, where the combo's `activated` and the slider's `valueChanged` call
   `_set`, `_fill` fills them, the profile tooltips include "specialists …", and the label tooltip says "specialists …".
9. **Toasts**: `qt/chat/toasts.py` `ToastOverlay.show_message(title, body, level)` (levels `info`/`warning`/`error`),
   owned by the chat view (`ChatHost.view.toasts`, when the real chat view is installed).
10. **Theme**: `status_color("needs_you")` is amber and `status_color("failed")` is red. `palette().muted`,
    `palette().hairline()` and `with_alpha` exist. `SHAPE.space_xs = 4`, `SHAPE.icon_button = 28` and
    `SHAPE.glyph = 18` are available. No new colour or shape token is needed (see the WS-A rules).

## 2. Deviations from the interpretation (decided here)

- **No DB migration.** Projects and session filing already exist (finding 3). "No project" = the user's default
  project. The facade hides it: `project_id=None`, and it is never listed.
- **Deleting a project in RealCore** moves its sessions to "no project" **and** moves its project memory, findings and
  tool cache to the default project, because that is what `StateDB.delete_project` does and is the only data-safe
  option. Nothing is deleted. The confirm dialog says so.
- **Meter fill colour is calm**: muted at rest, amber at ≥ 80%, red at ≥ 95%. Accent was not used, because the user's
  standing principle is "strong colour only for things needing the user".
- **RealCore meter data**: a small parser and store (`scigent/runtime/plan_usage.py`) is fed from the stream reader.
  Until the first `rate_limit_event` of the app's lifetime, the meter shows "No usage data yet".
- **Right pane "remembered state"** reuses the existing `shell/ledgerPaneOpen` key, with no new key.

## 3. Pinned interfaces

### 3.1 contracts.py (WS-B owns; small anchored `Edit`s only, polish-c is editing the mode-text table)

```python
@dataclass(frozen=True, slots=True)
class SessionSummary:
    ...existing fields unchanged...
    project_id: str | None = None        # NEW, appended LAST. None = no project (RealCore: the default project)

@dataclass(frozen=True, slots=True)
class ProjectSummary:                    # NEW
    id: str                              # opaque to the UI (FakeCore "proj_<n>", RealCore str(projects.id))
    name: str                            # the user-facing label
    created_at: float = 0.0

PLAN_USAGE_SOFT: Final = 0.80            # NEW: throttling plan layer B soft threshold
PLAN_USAGE_HARD: Final = 0.95            # NEW: hard threshold

@dataclass(frozen=True, slots=True)
class PlanUsageWindow:                   # NEW
    key: str                             # "five_hour" | "seven_day"
    label: str                           # "5-hour" | "Weekly"
    utilization: float                   # 0..1 as reported (may exceed 1; the UI clamps)
    resets_at: float | None = None       # epoch seconds
    status: str = "allowed"              # raw CLI status word

@dataclass(frozen=True, slots=True)
class PlanUsage:                         # NEW
    windows: tuple[PlanUsageWindow, ...] = ()   # order: five_hour, seven_day
    observed_at: float = 0.0

class CoreFacade(Protocol):              # NEW methods (FACADE_METHODS picks them up; every core must implement)
    # projects ----------------------------------------------------------------------------------
    def list_projects(self) -> list[ProjectSummary]: ...      # never the default/unfiled bucket; creation order
    def create_project(self, name: str) -> ProjectSummary: ...  # CoreError: empty / >80 chars / duplicate label
    def rename_project(self, project_id: str, name: str) -> ProjectSummary: ...  # CoreError as above / not found
    def delete_project(self, project_id: str) -> list[str]: ...  # returns ids of sessions moved to no project;
                                                               # CoreError "busy" if any member is running
    def move_session_to_project(self, session_id: str, project_id: str | None) -> SessionSummary: ...
                                                               # None = remove from project; posts sessionUpserted
    # usage -------------------------------------------------------------------------------------
    def plan_usage(self) -> PlanUsage | None: ...              # cheap, non-blocking; None = no data yet
```

Hub (`qt/events.py`, WS-B): add `projectsChanged = Signal()`. Cores post it after create, rename or delete. After a
rename or delete they also post `sessionsChanged`, because labels and membership changed. A move posts only
`sessionUpserted`.

### 3.2 Core implementations (WS-B)

- **FakeCore**:
  - `_projects: dict[str, ProjectSummary]` under `_lock`.
  - Seed `proj_hypoxia` "Hypoxia" (`sess_lactate`, `sess_fanout`; set `project_id` + `project_name`) and
    `proj_methods` "Methods" (`sess_question`).
  - Duplicate labels compare casefolded. Delete clears `project_id`/`project_name` on members (archived ones included).
  - Each call goes through `_log(...)`.
  - `plan_usage()` returns `self._plan_usage`. The default is five_hour 0.42 (resets `BASE_EPOCH`-relative now + 2 h)
    and seven_day 0.18 (now + 3 d).
  - `set_plan_usage(usage: PlanUsage | None) -> None` is a test and screenshot hook. It is not on the facade.
- **RealCore**:
  - Project CRUD goes through **new SessionHost methods** called with `_call_host` (like `update_session`), appended to
    `scigent/session_host/host.py`. User id comes from `state_db.get_user_id(self.caller)`.
    - `list_projects() -> dict`: `{"data": [{id, name, display_name, is_default}], "default_id": int}`.
    - `create_project(name: str) -> dict`: `StateDB.create_project`. `ProjectNameConflictError` →
      `HostRefused("conflict", ...)`.
    - `rename_project(project_id: int, name: str) -> dict`: `StateDB.rename_project`. Conflict or default → refused;
      None → not_found.
    - `delete_project(project_id: int) -> dict`:
      - with `gateway.lock_project_lifecycle(pid)`: `ids = session_ids_in_project`; with `gateway.lock_sessions(ids)`:
        `has_in_flight_run(ids)` → `HostRefused("busy", ...)`;
      - `default = default_project(uid)`; `delete_project(pid, uid)`;
      - `gateway.repoint_project(ids, project_id=default["name"], project_id_int=default["id"])`;
      - `gateway.repoint_partition(pid, project_id=default["name"], project_id_int=default["id"])`;
      - returns `{"moved": ids}`.

      Mirror `update_session`'s structure and comments. Identity vs label: repoint with `name`, render `display_name`.
  - `_fetch_sessions` post-processes rows. It maps `project_name` (label) → id with one `list_projects` result per
    listing (labels are unique per user). A row in the default project gets `project_id=None, project_name=None`.
  - `move_session_to_project` = `_update_session(sid, project_id=int(pid) if pid else default_id)`. The response's
    `project_id` is mapped back (default → None).
  - `plan_usage()`: lazy `from scigent.runtime import plan_usage as store` (ImportError → None), then
    `store.latest()` → `PlanUsage`.
- **Name validation** (both cores, one helper in contracts: `normalize_project_name(name) -> str`, raising `CoreError`):
  strip, 1..80 chars, no newlines.

### 3.3 Plan usage store (WS-A): `scigent/runtime/plan_usage.py`

Qt-free. It must not import `scigent.platforms`.

```python
def parse_rate_limit_raw(raw: Mapping[str, Any]) -> dict[str, dict[str, Any]] | None
    # raw = RateLimitEvent.rate_limit_info.raw; reads raw["unifiedWindows"][k] for k in ("five_hour", "seven_day")
    # -> {"five_hour": {"utilization": float, "resets_at": float | None, "status": str}, ...}; None if no window parses
def record_event(msg: Any) -> None        # never raises; takes the SDK RateLimitEvent (duck-typed), thread-safe
def latest() -> dict[str, Any] | None     # {"windows": {key: {...}}, "observed_at": float} or None
def reset_for_tests() -> None
```

Hook: in `_handle_stream_message`, add one branch, `elif mtype == "RateLimitEvent": plan_usage.record_event(msg)`. Put
it in the existing if/elif chain without changing other branches, and wrap it in try/except. Test with the S9 fixture
dict (`../scigent_spikes.md` L377–L381).

### 3.4 Rail header (WS-A): NEW `qt/shell/rail_header.py`, NEW `qt/shell/session_find.py`

```python
def usage_level(utilization: float) -> str           # "ok" < PLAN_USAGE_SOFT <= "soft" < PLAN_USAGE_HARD <= "hard"

class LogoButton(QToolButton):                       # objectName "NewSessionLogoButton"
    # chrome.set_variant(self, "flat"): borderless at rest, hover fill, focus ring; tooltip "New session (Ctrl+N)",
    # accessibleName "New session". Content: mark (HEADER_MARK_H) + wordmark (HEADER_WORDMARK_H) via
    # branding.brand_pixmap; a muted chrome "plus" glyph appears at the right edge ONLY on hover / keyboard focus.
    def is_mark_only(self) -> bool                   # wordmark hidden (header narrower than HEADER_MARK_ONLY_BELOW)
    def retint(self) -> None

class UsageMeter(QWidget):                           # objectName "UsageMeter", accessibleName "Plan usage"
    clicked = Signal()
    def set_usage(self, usage: "PlanUsage | None") -> None
    def usage(self) -> "PlanUsage | None"
    def levels(self) -> tuple[str, ...]              # usage_level per window (tests)
    def tooltip_text(self) -> str                    # "5-hour  42%  · resets 15:40\nWeekly  18%  · resets Mon 09:00\n
                                                     #  Click for Usage & Settings"; no data: "No usage data yet"
    # painting: one thin bar per window stacked vertically and centred in the row; bar height SHAPE.space_xs, gap
    # SHAPE.space_xs, pill ends (radius = height / 2); track palette().hairline(); fill palette().muted (ok),
    # status_color("needs_you") (soft), status_color("failed") (hard); no data -> two empty tracks.
    # Size: minimumWidth 24, maximumWidth 96, Expanding horizontally; Qt.PointingHandCursor; Enter/Space = click.

class RailHeader(QWidget):                           # objectName "RailHeader"; fixed height SHAPE.icon_button
    newSessionRequested = Signal()
    usageRequested = Signal()
    collapseRequested = Signal()
    def __init__(self, core: CoreFacade, hub: EventHub, parent: QWidget | None = None) -> None
    logo_button: LogoButton
    meter: UsageMeter
    collapse_button: QToolButton                     # MOVED here: objectName "CollapseRailButton", icon variant,
                                                     # chevron_left, tooltip "Hide the session list (Ctrl+B)"
    def is_mark_only(self) -> bool
    def refresh_usage(self) -> None                  # run_async(core.plan_usage) with a generation guard
    # refresh: on construction, every 60 s (QTimer), on coreStatusChanged(ready), and on turnStateChanged into a
    # non-running state. getattr(core, "plan_usage", None) missing -> set_usage(None).
    # Narrowing order: the meter shrinks first (to 24 px), then the wordmark hides (existing 200 px threshold).
```

`qt/shell/session_find.py`:

```python
class SessionFindBar(QFrame):                        # a CHILD overlay of the rail (not a Qt.Popup window)
    textChanged = Signal(str)
    activated = Signal()                             # Enter: activate the first match
    closed = Signal()
    field: QLineEdit                                 # objectName "SessionSearch", property field="search",
                                                     # placeholder "Find session", clear button
    def open_over(self, rect: QRect) -> None         # geometry = rect, raise, show, focus + selectAll
    def close_bar(self) -> None                      # clear, hide, emit closed
    # Escape -> close_bar(); Down -> emit a focusListRequested() Signal (also pinned); focus-out with empty text closes.
```

### 3.5 Rail (WS-B): `qt/shell/session_rail.py` (+ optional NEW `qt/shell/rail_sections.py`)

Public API after the change. Names that tests already use are kept.

```python
class SessionRail(QWidget):
    sessionActivated = Signal(str); newSessionRequested = Signal(); collapseRequested = Signal()
    loadedChanged = Signal()
    usageRequested = Signal()                        # NEW: re-emitted from header.usageRequested
    archivedOpenChanged = Signal(bool)               # NEW
    def __init__(self, core, hub, parent=None, *, settings: QSettings | None = None)   # NEW kwarg (None -> QSettings())
    header: RailHeader                               # replaces BrandHeader + search row (search, new_button removed)
    model: SessionListModel                          # unchanged role + API
    view: QAbstractItemView                          # the MAIN list (non-archived, grouped). Keep the name.
    archived_view: QAbstractItemView                 # NEW: archived list inside the drop-up section
    # projects
    def projects(self) -> list[ProjectSummary]
    def is_project_collapsed(self, project_id: str) -> bool
    def set_project_collapsed(self, project_id: str, collapsed: bool) -> None
    def prompt_new_project(self, move_session_id: str | None = None) -> QInputDialog
    def prompt_rename_project(self, project_id: str) -> QInputDialog | None
    def delete_project(self, project_id: str) -> QMessageBox | None   # confirm (non-blocking .open())
    def move_session(self, session_id: str, project_id: str | None) -> None
    def build_project_menu(self, project_id: str) -> QMenu             # Rename…, Delete…
    def build_context_menu(self, session_id: str) -> QMenu             # existing + "Move to Project" submenu
    # archived drop-up
    def archived_open(self) -> bool
    def set_archived_open(self, open_: bool) -> None
    # find (filter)
    def open_find(self) -> None                      # shows SessionFindBar over header.geometry()
    def set_filter_text(self, text: str) -> None     # filters BOTH lists; while non-empty, groups show matches
                                                     # expanded WITHOUT persisting
    def filter_text(self) -> str
    def focus_search(self) -> None                   # kept: alias of open_find()
    # existing, semantics kept: refresh, loaded, set_preferred_session, current_session_id, visible_session_ids
    # (main list sessions in display order, then archived ones if the section is open), select_session (expands the
    # session's group and/or opens the archived section, clears a hiding filter), select_relative (sessions only,
    # skips headers), neighbour_of, mark_unread, rename_session, archive_session, prompt_rename
```

Behaviour:
- **Main list order**: project groups sorted by name (casefold). Each group has a header row: chevron
  (`expand`/`chevron_right` glyph), name, and a muted count of non-archived sessions. If any member is running the
  header shows the running spinner, otherwise if any is unread it shows an unread dot, so collapsing never hides
  activity. Its sessions follow, newest first. Then the sessions with no project, newest first, under a muted
  non-interactive "Sessions" label row that appears only when at least one project exists. Empty projects still show a
  header (count 0).
- A click on a header toggles it, as do Left/Right/Enter on a focused header. The project subtitle is dropped from rows
  inside a group (the group names it), and the tooltip keeps it.
- The active session's group auto-expands, and that expansion is persisted.
- **Context menus**:
  - Session: Rename…, Archive/Unarchive, Export Share…, **Move to Project ▸**. The submenu lists projects (current one
    checked and disabled), then separator, New Project…, then "Remove from Project" (enabled only when filed). Then
    separator, Mark as unread, Copy session ID.
  - Header: Rename Project…, Delete Project….
  - The delete confirm reads: "Delete project “X”? Its N sessions move out of the project; nothing is deleted."
- **Archived drop-up**: a section at the bottom of the rail. Its header is a flat button "Archived (n)" with
  `chevron_up` when closed and `expand` when open. When open, `archived_view` (the same delegate) shows **above** the
  header, scrollable, at most `min(6 rows, 40% of rail height)`. It is hidden entirely when n == 0 and closed. The rail
  always lists `include_archived=True` (the count needs it); archived rows never appear in the main list. Selecting a
  row in one list clears the other list's selection.
- **Settings keys** (rail): `rail/collapsedProjects` = JSON list of collapsed project ids, and `rail/archivedOpen` =
  bool. Unknown ids are ignored.
- **Data**: `refresh()` lists sessions and `core.list_projects()` in the same job. `hub.projectsChanged` → refresh.

### 3.6 Window chrome (WS-C): `qt/shell/main_window.py`, `qt/shell/drawers.py`

```python
# main_window.MainWindow
def show_status(self, text: str, timeout_ms: int = 4000, *, level: str = "info", toast: bool = False) -> None
    # sets self.last_status_message = text (tests); shows a chat toast when toast or level in ("warning", "error")
    # via self.chat.show_message(title, body, level); otherwise logs at debug. NEVER calls statusBar().
last_status_message: str
drawer_stub: PaneFrame                      # objectName "DrawerStub": slim right-edge strip, rings=False, surface fill,
                                            # width = SHAPE.icon_button + 2 * pad (mirror rail_stub), one icon button
expand_drawer_button: QToolButton           # objectName "ExpandDrawerButton", chevron_left, tooltip
                                            # "Show the side panel (Ctrl+Alt+B)"
act_new_project: QAction                    # "New &Project…", Session menu -> rail.prompt_new_project()
# chat_host.ChatHost
def show_message(self, title: str, body: str, level: str = "info") -> None   # forwards to view.toasts if present

# drawers.SideDrawer
collapse_button: QToolButton                # REPLACES close_button. objectName "SideDrawerCollapse", icon variant,
                                            # chevron_right, accessibleName "Collapse side panel", tooltip
                                            # "Collapse the side panel (Ctrl+Alt+B)". Hover-reveal: invisible
                                            # (opacity 0, keeps its space) unless the pointer is over the drawer or the
                                            # button has keyboard focus. Emits closeRequested (signal name kept).
close_button                                # kept as an alias property returning collapse_button
```

- Remove `_build_status_bar`, `running_label`, `running_sep`, `core_label`, `bottom_button` and
  `_update_running_label`. Keep `_running_children` (UsagePane counts use it). Replace every
  `statusBar().showMessage` like this:
  - "Creating session…", clearMessage, "Stopping…", "Layout reset", turn phase: `show_status(...)` at info, not a
    toast. The chat status line already shows the phase.
  - `_show_error`: `show_status(str(exc), level="error")`.
  - Core degraded or error: `show_status(message, level="warning"|"error")`.
- `share_export._status_notifier`: use `window.show_status(text, timeout_ms, toast=True)` when the window has it,
  else log.
- `notifier.py` fallback (no tray): `window.show_status(f"{title}: {body}", toast=True)`.
- Add a test that `w.findChild(QStatusBar) is None` after exercising those paths.
- **Menus**:
  - File: New Session (Ctrl+N), New Project…, separator, Usage && Settings (`act_toggle_bottom`, Ctrl+J),
    Settings… (Ctrl+,), separator, Close, Quit.
  - Edit: drop Find.
  - Session: New Session, New Project…, **Find Session… (Ctrl+K)**, separator, Rename, Archive, Export Share,
    Show Archived Sessions (now bound to `rail.set_archived_open` / `rail.archivedOpenChanged`), and so on.
  - View: keep Session List (Ctrl+B), Side Panel (Ctrl+Alt+B), tabs, Usage && Settings, Reset Layout.
- `find_session()`: show the rail if collapsed, then `rail.open_find()`.
- **Wiring**:
  - `SessionRail(core, hub, settings=self.settings)`.
  - `rail.usageRequested → open_bottom("usage")`.
  - The logo click already flows through `rail.newSessionRequested → new_session`.
- `set_drawer_visible(v)`: also `drawer_stub.setVisible(not v)`. The stub sits as the last widget of `chat_split`.
  Opening any drawer tab through a menu or shortcut already calls `set_drawer_visible(True)`, so it restores.
  `apply_default_layout` and `restore_layout` keep the stub in sync. `_refresh_stub_chrome` retints both stubs.

### 3.7 Popover (WS-D): `qt/chat/controls.py`

- Delete `specialists_toggle`, `specialists`, `specialist_model_combo`, `specialist_effort_slider`,
  `_toggle_specialists`, `set_specialist_title`, their wiring (`activated`/`valueChanged` → `_set`) and their `_fill`
  calls.
- Profile button tooltips become `"{model} · {effort}"`. The label tooltip drops "; specialists …".
- `RuntimeControls` / `RuntimeProfile` specialist fields and core behaviour are untouched: applying a profile still
  sends its specialist changes.
- Update the class docstring and the module docstring (L9).

## 4. File ownership (no overlaps)

| File | Owner |
|---|---|
| NEW `qt/shell/rail_header.py`, NEW `qt/shell/session_find.py`, `qt/shell/branding.py` | WS-A |
| NEW `scigent/runtime/plan_usage.py`, `scigent/model/providers/claude_code.py` (one branch) | WS-A |
| `tests/qt/shell/test_branding.py`, NEW `tests/qt/shell/test_rail_header.py`, NEW `tests/runtime/test_plan_usage.py` | WS-A |
| `docs/ui_refs/phase_b/capture_phase_b.py` (only the `rail.new_button` hover shot → `rail.header.logo_button`) | WS-A |
| `qt/contracts.py` (small Edits), `qt/events.py`, `qt/fake_core.py`, `qt/core/real_core.py`, `qt/core/wire.py` | WS-B |
| `scigent/session_host/host.py` (append project methods), `qt/ARCHITECTURE.md` | WS-B |
| `qt/shell/session_rail.py`, NEW `qt/shell/rail_sections.py` (optional) | WS-B |
| `tests/qt/shell/test_shell_rail_and_notifications.py`, `tests/qt/shell/test_pane_viewports_and_graph_start.py` | WS-B |
| `tests/qt/test_fake_core_contract.py`, `tests/qt/core/test_real_core.py`, `tests/qt/core/test_core_wire.py` | WS-B |
| `tests/session_host/test_session_host.py` (or NEW `tests/session_host/test_session_host_projects.py`) | WS-B |
| `qt/shell/main_window.py`, `qt/shell/drawers.py`, `qt/shell/notifier.py`, `qt/shell/chat_host.py`, `qt/share_export.py` | WS-C |
| `qt/shell/bottom_drawer.py` (only if needed) | WS-C |
| `tests/qt/shell/{test_shell_main_window,test_panes,test_shell_drawers,test_shell_export_share,test_shell_a11y_quit_and_layout,test_shell_app_integration}.py`, `tests/qt/test_integration_full_window.py` | WS-C |
| `qt/chat/controls.py` (small Edits), `tests/qt/chat/test_runtime_popover.py` | WS-D |
| `qt/rendering/theme.py`, `qt/chrome.py` | nobody (polish-c). Not needed: use existing roles and tokens |

Cross-file seams and ordering, so the tree stays importable and runnable throughout:
1. **WS-B first** adds the contracts types, constants, `SessionSummary.project_id`, `normalize_project_name` and the
   Protocol methods. It then implements them in both cores **in the same pass**, because FACADE_METHODS is
   structurally tested. Any test double core that implements the facade gets the methods too.
2. **WS-A first** creates `rail_header.py` and `session_find.py` with the pinned classes, working but minimal. It
   imports `PlanUsage` only under `TYPE_CHECKING`, and imports `PLAN_USAGE_SOFT`/`PLAN_USAGE_HARD` at runtime once
   WS-B's step 1 is in (check before wiring).
3. **WS-B wires `RailHeader` and `SessionFindBar` into `session_rail.py`** and deletes `BrandHeader` use, `search`,
   `new_button` and the row's `collapse_button`, re-emitting the header signals. If WS-A's module is not there yet, do
   the list work first. WS-B keeps `rail.show_archived` as a hidden compatibility shim (a QCheckBox mirroring
   `archived_open`) until `main_window.py` no longer references it. It deletes the shim last and reports if it could
   not.
4. **WS-C** switches to `rail.set_archived_open` / `archivedOpenChanged`, `rail.open_find()` and `rail.usageRequested`
   with `getattr` guards, until WS-B's API lands. It passes `settings=` to `SessionRail` only once the kwarg exists, or
   with a try/except TypeError.
5. `BrandHeader` stays in `branding.py` (still used by nothing but tests). WS-A may remove it and update
   `test_branding.py`.

## 5. Workstream tasks

### WS-A rail top
Build `rail_header.py` (`usage_level`, `LogoButton`, `UsageMeter`, `RailHeader`) and `session_find.py`
(`SessionFindBar`) exactly as pinned in §3.4. Build `scigent/runtime/plan_usage.py` and the one-branch hook in
`claude_code.py` (§3.3).

Tests (`test_rail_header.py`, `test_plan_usage.py`):
- the logo button is flat, has the tooltip and click emits `newSessionRequested`;
- it is mark-only below 200 px;
- the meter shrinks before the wordmark hides;
- `usage_level` boundaries are 0.79 / 0.80 / 0.95;
- the meter tooltip shows numbers and reset times, and "No usage data yet";
- a meter click emits `usageRequested`;
- the meter paints muted, amber and red: render to a QImage at 40%, 85% and 97% and sample the fill pixel against
  `status_color`;
- find-bar Escape closes and clears;
- the parser works on the S9 fixture, returns None for a missing `unifiedWindows`, and `record_event` never raises.

Update `test_branding.py` (rail header assertions → `rail.header.logo_button` / `collapse_button`) and the capture
script's hover shot.

Rules: no colour literals (theme roles only), and radii only via `SHAPE` or bar-height/2 pills.

### WS-B projects
Do everything in §3.1, §3.2 and §3.5: contracts, the events signal, FakeCore and RealCore (with SessionHost project
methods mirroring `update_session`'s locking; no migration), and the rail's grouped list, context menus, the archived
drop-up and the settings keys. Wire `RailHeader`/`SessionFindBar` per §4 step 3. The delegate drops the project
subtitle inside groups.

Tests:
- FakeCore contract: CRUD, move, delete keeps sessions, duplicate label → CoreError, `plan_usage` default and
  `set_plan_usage`;
- RealCore and SessionHost: create, rename, delete and move against the test DB fixture used by the existing tests;
  delete refused while busy; default project rows map to `project_id=None`;
- rail: groups render in order with counts; the collapse toggle persists to `rail/collapsedProjects`; the active
  session's group auto-expands;
- `set_filter_text` replaces the old search tests (same assertions, including project-name matching);
- archived section: count, opening upward (`archived_view` geometry bottom ≤ header top), persistence of
  `rail/archivedOpen`, `select_session` of an archived id opening it;
- the context menu's Move to Project submenu moves the session;
- `select_relative` skips headers.

Replace the Fusion check-indicator test in `test_pane_viewports_and_graph_start.py` (it used `rail.show_archived`) by
pointing it at a QCheckBox that still exists (for example in `SettingsPane`), or delete it if none remains. Update the
notifier-fallback assertion in `test_shell_rail_and_notifications.py` to `w.last_status_message` (WS-C API). Update
`ARCHITECTURE.md` (facade table rows for the projects and plan_usage methods; the status-bar mention in the
Export Share row → "toast").

### WS-C window chrome
Do §3.6. Remove the status bar and add `show_status` / `last_status_message`. Migrate every `statusBar()` call
(`main_window.py`, `share_export.py`, `notifier.py`). Add `ChatHost.show_message`. Add the menu changes
(File: Usage && Settings, New Project…; Session: Find Session… Ctrl+K, New Project…; Edit: no Find). Add the drawer
collapse: a hover-reveal `collapse_button` with a `close_button` alias, `drawer_stub` with `expand_drawer_button` on the
right edge, kept in sync in `set_drawer_visible`, `apply_default_layout`, `restore_layout` and the retint. Do the
rail wiring (`settings=`, `usageRequested`, the archived action binding, `find_session` → `open_find`).

Tests:
- no QStatusBar child;
- export, notifier fallback and error paths set `last_status_message` and show a toast where pinned;
- clicking the collapse button hides the drawer and shows the stub, the stub button restores it, and a tab shortcut
  restores it;
- `ledgerPaneOpen` persistence still works through collapse;
- the menu contents are as above;
- `find_session` opens the find bar;
- the shortcut table still lists Ctrl+K, Ctrl+J and Ctrl+Alt+B.

Update the existing tests that used `drawer.close_button` (the alias keeps most working), `statusBar()` and
`rail.search`.

### WS-D profile popover
Do §3.7 with small anchored `Edit`s only (polish-c is editing `controls.py`; re-read right before each edit and never
undo their changes). Update `tests/qt/chat/test_runtime_popover.py`: no `specialistsToggle`/`specialistsSection`/
`specialistModel` children; applying a profile still calls `set_runtime_controls` with its specialist keys (core
unchanged); tooltips contain no "specialists". Grep `qt/` and `tests/qt/` for any other `specialists_toggle` /
`specialist_model_combo` / `set_specialist_title` reference and fix it in WS-D files. Report any reference in another
owner's file.

## 6. Integration (after the 4 builders)

Run the three suites (`tests/qt`, `tests/session_host`, the core/runtime tests touched) one at a time, with
QT_QPA_PLATFORM=offscreen.

Screenshots via `capture_phase_b.py` additions:
- projects expanded and collapsed;
- archived opened upward;
- logo hover;
- the meter at about 40% and about 85% (`FakeCore.set_plan_usage`);
- the right pane collapsed (stub visible);
- the popover without Specialists.

Then one review phase: looks and the seven asks, plus a regression pass.

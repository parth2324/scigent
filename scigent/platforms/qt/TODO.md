# Qt UI — TODO

Not loaded by the product (notes only).

## Layout spec (user decision, 2026-12-22) — authoritative; supersedes the panel arrangement below

```
+--------+---------------------------------------------+
|Sessions|  Chat pane (session-scoped)                 |
| (rail, |  +------------------------+--------------+  |
|  coll- |  | transcript             | on-demand    |  |
|  apsi- |  |                        | session panes|  |
|  ble)  |  |  "2 agents running →"  | [Subagents]  |  |
|        |  |                        | [Files]      |  |
|        |  | [composer......][>]    | [Memo] ...   |  |
|        |  +------------------------+--------------+  |
+--------+---------------------------------------------+
| global bottom drawer (on demand): Usage | Settings   |
+------------------------------------------------------+
```

- [x] **Left: collapsible session rail.** Visible by default. Collapses fully via a shortcut or button, with search + new session at the top.
- [x] **Center: the chat pane, session-scoped.** It contains the transcript + composer and its own **on-demand side drawer with tabs**: Subagents, Files (folder tree + viewer), Brief, Memo/Ledger (+ markdown editor), Artifacts/Figures, Reports (PDF). The drawer is hidden by default and opens via:
  - menu or shortcuts;
  - clicking a file/figure/memo/report link in the transcript (opens the matching tab);
  - the one-line delegation status.
  
  Its open tab and width are remembered per session or globally (pick one and document it).
  **Done (2026-12-22):** remembered GLOBALLY (`shell/drawers.py` docstring); both drawers always start hidden.
- [x] **Delegation is a drawer tab, not inline cards.** The session can still be active with running children, so the transcript shows only a compact one-line status ("N agents running →", "N done") that opens the Subagents tab. That tab stays live while children run, even when the host turn has ended.
- [x] **The Subagents tab is a graph (LR) + List** (user, 2026-12-22; amends "The Subagents tab stays a TREE", see `docs/SUBAGENTS_GRAPH.md`). The default view is a graph growing to the RIGHT (`delegation/graph.py` on the shared `graph/` widget the ledger also uses); the hierarchical `QTreeView` stays as the **List** view behind a Graph | List toggle. `ChildTreeModel` stays the single source of truth; nothing is flattened. In the graph: left-click a card opens its transcript, a fan-out pill toggles collapse, right-click opens a menu led by Stop (the cascade below). Requirements (both views):
  - arbitrary depth with indentation;
  - expand/collapse per node, plus "expand all / collapse all" (graph: a collapsed node shows `(+n)`; a finished fan-out of more than 12 members collapses on its own, and a user expand sticks);
  - auto-expand nodes that have running children;
  - each parent row shows an aggregate of its subtree (e.g. "3/5 done, 1 running", worst status colour wins: failed > needs-you > running > stopped > done);
  - **Purpose (user):** the pane is for the BIG PICTURE and for stopping specific subagents.
  - **Stopping a parent stops its whole subtree** (cascade). Use one short confirmation only when the parent has running descendants ("Stop X and its N running children?"). A leaf stops immediately.
  - **Row flash feedback** (user, 2026-12-22): a thin border drawn by the row delegate, with colours from the theme module:
    - **stopping:** thin RED border flashing continuously from the stop request until the child is terminal (light `#DC2626` / dark `#F87171`). On a cascade, every descendant flashes.
    - **started:** thin GREEN border, ~2 pulses then off (light `#16A34A` / dark `#22C55E`).
    - **finished (completed):** thin BRIGHTER green border, ~2 pulses then off (light `#22C55E` / dark `#86EFAC`).
    - Pulse via QVariantAnimation on border alpha (~600 ms period), repainting only the affected rows.
    - Respect the OS "reduce motion"/animations-off setting: show a static border briefly instead of pulsing.
    - The same flash vocabulary applies to the one-line transcript status where sensible.
  - selection + open transcript work at any depth;
  - the one-line transcript status counts the whole tree.
- [x] **Global bottom drawer, on demand.** App-level, not session-scoped, toggled by shortcut or status-bar button. Tabs:
  - **Usage:** cost/tokens per session and total, live processes / capacity manager state, rate-limit back-off.
  - **Settings, minimal:** theme override (system/light/dark), default model/effort, reset layout, data/log folder links.
  
  Hidden by default.
- [x] **Composer controls:** model/effort/auto-mode collapsed behind one compact control.
- [x] **Rail collapse (decision, qt-fixer 2026-12-22):** collapsing the session rail leaves a 30 px
  stub with a "»" (accessible name "Show session list") as the visible re-open affordance, alongside
  Ctrl+B and View → Session List. Kept deliberately: a fully hidden rail had no discoverable way back.
- [x] No QDockWidget clutter: implement the drawers as purpose-built panes (QSplitter + QTabWidget/QStackedWidget), not as many floating docks. Floating/undocking is not required.

## Web platform removed (user decision, 2026-12-22)

- [x] The Qt window is the only UI. `--with-web`, `Bootstrap(with_web=)`, `core/web_bridge.py`,
  `TeeHub` and `RealCore.start_web_server` are gone; RealCore's composition root is
  `scigent.session_host.SessionHost` (ARCHITECTURE.md §2).
- [x] Share = static HTML export: Session → "Export Share…", the rail's right-click menu and the
  ledger toolbar's "Export…" all run `share_export.export_share_for` (export on a worker → save dialog
  with the real file name → UTF-8 write → "Exported to <path>"). No preview, tool results never included.
- [ ] Project create/rename/delete in Qt (the CLI `scigent projects create|rename|delete` covers it now).
- [ ] Real file attachments (images/PDF blocks); today `[Attached: <path>]` text only.

## Session ledger view (user, 2026-12-22): pending, needs a backend first

- [ ] Every session has a **ledger** (simple; not tied to research memos) holding info that survives compaction.
- [ ] Drawer tab **Ledger**: **downward graph layout** (roots/goals at top, children below; layered/tree layout in a QGraphicsView), node boxes coloured by kind/status from the theme palette.
- [ ] **Hover → popup** with full detail, provenance (turn/tool/delegation/user) and timestamps. Click → jump to the source turn in the transcript.
- [ ] Growth semantics are deferred: entries come from an explicit agent tool and from the user only.

## Palette spec (user decision, 2026-12-22): authoritative, defined once in the theme module

- [x] Implemented in `rendering/theme.py` (`ThemePalette` LIGHT/DARK, `STATUS_COLORS`, `FLASH_COLORS`,
  `tinted_palette`, `set_scheme_override`); `tests/qt/test_theme.py` checks the table, contrast and that
  no other module spells a colour.

The accent is fixed: Indigo, NOT the OS accent. User bubbles use a neutral fill. Platform style and window background stay native; the palette only tints on top. Text/accent pairs must reach ≥ 4.5:1 contrast in both modes.

| Role | Light | Dark |
|---|---|---|
| accent (selection, primary button, active session, links, focus ring) | `#4F46E5` | `#818CF8` |
| accent fill (selected row, active tab bg) | `#EEF0FD` | `#23264A` |
| surface (rail, side drawer, bottom drawer) | `#F6F7F9` | `#1C1F24` |
| user bubble (neutral) | `#F1F3F5` | `#262A31` |
| code / tool block bg + border | `#F4F4F5` / `#E4E4E7` | `#17191D` / `#2A2E35` |
| muted text | `#6B7280` | `#9CA3AF` |
| status running | accent | accent |
| status needs-you (approval) | `#D97706` | `#FBBF24` |
| status done | `#16A34A` | `#4ADE80` |
| status failed | `#DC2626` | `#F87171` |
| status stopped | `#6B7280` | `#9CA3AF` |
| flash: stopping (thin border, continuous) | `#DC2626` | `#F87171` |
| flash: started (thin border, ~2 pulses) | `#16A34A` | `#22C55E` |
| flash: finished (thin border, ~2 pulses, brighter) | `#22C55E` | `#86EFAC` |

Switch live when the system color scheme changes, or when the Settings theme override changes.

## Visual simplification (user feedback, 2026-12-21, after seeing the first FakeCore build)

- [x] **Too much happens at once.** The default layout shows the session rail, chat, composer + controls, the delegation panel and ~6 docked workspace panels together. Make it minimal by default:
  - Default visible: session rail + chat + composer only.
  - The delegation panel appears when a session has children (or on demand).
  - Workspace panels are hidden by default and opened on demand (View menu / shortcuts / when an artifact, file or memo is clicked), ideally as tabs in ONE right-hand dock rather than six stacked docks.
  - Composer controls (model / effort / auto mode) are collapsed behind a single compact control.
  - Fewer borders, separators and dock title bars. Use more whitespace.
- [x] **Simple fixed colour accents and fills.** This revises the "native look only, no custom styling" decision: keep the native platform style, but add a small fixed palette:
  - one accent colour (selection, primary buttons, active session, links);
  - soft neutral fills for user bubbles, tool / code blocks and panel backgrounds;
  - status colours (running / done / failed / stopped) for sessions and children.
  - Define it in one place (a theme module) with light and dark variants. No per-widget hard-coded colours.

When the Qt workflow (run `wf_81304b49-703`) is resumed, do this as a follow-up pass after its integrate step. The workflow's prompts still say "native look, no custom stylesheet", so editing them would invalidate the cached finished agents.

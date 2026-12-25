# UI polish spec: rounded panes, active-pane accent, flat buttons, branding

Status: spec for the phase-B builders (after web removal lands). Date: 2026-12-22.
This is orientation, not authority: once built, `rendering/theme.py` and the code are the truth (repo CLAUDE.md).

**User requests (authoritative, 2026-12-22):**

1. Apply `branding/` to the window and taskbar icon, the installer icons and the in-app mark and wordmark.
2. Give panes noticeably rounder corners, and round the buttons too.
3. Highlight the active pane the way `docs/ui_refs/active_pane_and_buttons.png` does:
   - a thin accent-coloured rounded border around the focused pane;
   - the primary action as a filled accent rounded square with a dark glyph;
   - secondary glyphs drawn plain.

   The reference shows the treatment only. The hue stays the **fixed indigo** (`#4F46E5` light, `#818CF8` dark), not the reference's coral.
4. Buttons have no visible boundary at rest. Hover shows the border and a soft fill. Keyboard focus keeps a visible ring.

Queued with this work:
- the Subagents pane as a graph that grows to the right, sharing one graph widget with the ledger;
- a composer that grows upward up to a cap.

**Mockups.** These are real Qt widgets that use the recipe below. They were rendered offscreen with Fusion at 2x, so they also check that the recipe works.
- `docs/ui_refs/mockups/composer_active_vs_inactive.png`: the composer active vs inactive, light and dark.
- `docs/ui_refs/mockups/buttons_rest_hover_focus.png`: flat, icon, primary and chip buttons × rest / hover / pressed / keyboard focus / disabled, light and dark.
- `docs/ui_refs/mockups/panes_and_branding.png`: panes with gutters, the drawer active, and the rail header with the mark and wordmark.
- `docs/ui_refs/mockups/render_mockups.py` regenerates them. Run `QT_QPA_FONTDIR=C:/Windows/Fonts QT_QPA_PLATFORM=offscreen QT_SCALE_FACTOR=2 python render_mockups.py <repo> <out>`. It only reads `theme.py`.

---

## 1. Current state (read from source, HEAD 7c2fc14)

| Area | Today |
|---|---|
| Theme | `rendering/theme.py` is the only colour home: `ThemePalette` LIGHT/DARK, `STATUS_COLORS`, `FLASH_COLORS`, `tinted_palette`, `fill_surface`, `style_primary_button` (palette tint, plus a Fusion paint filter that draws a 4 px-radius pill), `make_accent_tab_bar`. There is **no app stylesheet** and no shape tokens. `tests/qt/test_theme.py` fails on any colour literal outside `theme.py`. |
| Panes | `shell/main_window.py` puts the rail, rail stub, `ChatHost`, `SideDrawer` and `BottomDrawer` into three `QSplitter`s with `setHandleWidth(1)`. `_apply_surfaces` fills rail/stub/drawer/bottom with `surface` (`fill_surface`). Nothing is rounded and nothing marks the active pane. |
| Composer | `chat/composer.py`: an "@" `QToolButton`, a native-frame `ComposerEdit` (`QPlainTextEdit`, auto-grows to `MAX_LINES = 10` through `setFixedHeight`), a "Stop" `QPushButton`, and a "Send"/"Queue" `QPushButton` (`style_primary_button`). `chat/view.py` hosts it in the `chatBottom` QFrame (margins 20/6/20/14). The `RuntimeControlsBar` sits in the input row. |
| Buttons | Mixed: native `QPushButton`s, and `QToolButton`s with `setAutoRaise(True)` (rail New/«, stub », drawer ✕, subagents ⋯). How they look at rest and on hover depends on the style. |
| Graph | `workspace/ledger.py`: `layout_ledger` (top-down, grid packing for leaf fans), `LedgerNodeItem` (radius 7), `LedgerGraphView(QGraphicsView)`. Subagents is a `QTreeView` (`delegation/subagents_panel.py`). `flash.paint_flash_border(..., radius=)` already exists. |
| Branding | `shell/icons.py` `app_icon()` looks in `shell/resources/` (absent in the repo), then falls back to a drawn "S" monogram. `app.py` sets AUMID `Scigent.Desktop` and has a text-only splash (`_splash_pixmap`). `main_window.show_about` shows `app_icon()` at 64 px. `branding/icons/` now holds a generated hicolor/png/ico/icns/template set (`branding/tools/make_icons.py`). `branding/svg/*.svg` use `fill="currentColor"`. |

---

## 2. Design tokens: one home, `rendering/theme.py`

Add a frozen `Shape` dataclass and the instance `SHAPE`. These are geometry tokens and are the same in light and dark. Every widget reads them, and no other module hard-codes a radius or border width for these roles. A test can grep for `drawRoundedRect(` with numeric literals outside `theme.py`/`flash.py`.

| Token | Value | Use |
|---|---|---|
| `radius_pane` | **14** | rail, chat pane, side drawer, bottom drawer, node-window content card |
| `radius_input` | **12** | composer box (drawn at `radius_input + 2` = 14 so it matches the panes; see §5), search field, line edits in panes |
| `radius_button` | **8** | flat, icon and text buttons, tab "pills" |
| `radius_primary` | **10** | the 32×32 primary square (send/ok). At 32 px, 10 reads like the reference's rounded square. |
| `radius_chip` | `height // 2` (pill) | attachment chips and filter chips. QSS needs px, so builders emit `chip_height // 2` (11 for 22 px chips). |
| `radius_node` | **10** | ledger and subagent graph cards (today 7) and flash borders on cards |
| `radius_popup` | **10** | hover card, completion popup, toasts, menus where styleable |
| `border_rest` | **1.0** | pane hairline |
| `border_active` | **1.5** | active-pane accent border. Painted, not QSS (QSS is integer px). Snap to device pixels: `max(1, round(1.5*dpr))/dpr`. |
| `focus_ring` | **2.0** | keyboard focus ring width |
| `focus_gap` | **2.0** | gap between a button body and its ring. Buttons reserve it as QSS `margin: 3px` (gap + 1). |
| `pane_gutter` | **6** | the gap between panes, where the window background shows. It equals the splitter handle width. |
| `pane_padding` | **10** | default inner padding of a pane. Must be ≥ `ceil(0.3 * radius_pane)` = 5 so children clear the corner arc. |
| `space_xs/sm/md/lg/xl` | **4 / 8 / 12 / 16 / 24** | layout spacing scale |
| `button_h` | **28** | flat/text buttons (body 22 + 2×3 margin) |
| `icon_button` | **28** (body 22) | icon-only buttons; glyph 16–18 |
| `primary_size` | **32** body (**38** widget, with the ring margin) | send/ok; glyph 20 |
| `chip_h` | **22** | chips |

Add derived, alpha-based colours to `ThemePalette` as methods. They are the body `text` colour at an alpha, so they need no new hex literals and pass `test_theme`.

| Role | Light α of `text` (#1F2328) | Dark α of `text` (#E6E8EB) | Use |
|---|---|---|---|
| `hairline()` | 0.10 | 0.14 | inactive pane border, separators |
| `hover_fill()` | 0.06 | 0.08 | button hover background |
| `hover_border()` | 0.16 | 0.20 | button hover hairline |
| `pressed_fill()` | 0.11 | 0.14 | pressed or checked background |
| `accent_hover()` | `accent.darker(110)` | `accent.lighter(110)` | primary hover |
| `accent_pressed()` | `accent.darker(122)` | `accent.lighter(120)` | primary pressed |
| `accent_disabled()` | accent α 0.38 | accent α 0.38 | primary disabled (nothing to send) |

The existing fixed pairs stay as they are: accent `#4F46E5`/`#818CF8`; `on_accent` `#FFFFFF`/`#0B0D12`, which gives a white glyph in light mode and a **dark glyph in dark mode, as in the reference** (6.3:1 and 6.5:1); `accent_fill` `#EEF0FD`/`#23264A`; `surface` `#F6F7F9`/`#1C1F24`; the status and flash tables.

Pane fills:
- the chat pane and node-window cards use `window_base`;
- the rail and both drawers use `surface`;
- the gutter shows `window`, which comes from the native palette under Windows 11 / macOS and from `t.window` under Fusion/dark.

---

## 3. Active-pane rule

### 3.1 What counts as a pane

| Pane | Widget | Rings? | Fill |
|---|---|---|---|
| Session rail | `SessionRail` (wrapped) | **No.** The selected session already carries the accent (`accent_fill` row). The rail is rounded and neutral only. | `surface` |
| Rail stub | `rail_stub` | No | `surface` |
| Chat pane | `ChatView` content = transcript area (wrapped by `ChatHost`) | Yes, when focus is in the transcript (selection, find bar) or the user last clicked there | `window_base` |
| Composer | `Composer` (nested inside the chat pane) | Yes. This is the main case in the reference. | `window_base` |
| Side drawer | `SideDrawer` (one pane for the whole drawer, not per tab) | Yes | `surface` |
| Bottom drawer | `BottomDrawer` | Yes | `surface` |
| Graph views | `LedgerGraphView`, the Subagents graph view | No ring of their own. They sit inside the side drawer, which carries the ring. | — |
| Node windows | `LedgerNodeWindow` / child transcript windows: their inner content card (`detail` frame) | Yes, only when that top-level window is active | `window_base` |

### 3.2 How "active" is decided

There is one `ActivePaneTracker` per `QApplication`, in the new module `scigent/platforms/qt/panes.py`.

- **Exactly one ringed pane per top-level window.**
- Panes register with `register_pane(widget, *, rings=True)`, which sets the dynamic property `scigentPane=True`.
- **Active pane** = the innermost registered pane that is an ancestor of (or is) `QApplication.focusWidget()`. The composer is inside the chat pane, so focus in the composer rings **only the composer**, never both.
- **Last-interacted:** an application event filter on `MouseButtonPress` activates the innermost pane under the press, even when the clicked widget takes no focus (graph views with `NoFocus` items, labels, empty areas).
- **Sticky:** focus moving to a widget outside any pane changes nothing. That covers the menu bar, a popup or completion list, a tooltip, a `QMenu` or a dialog.
- **Rail:** focus or clicks in the rail (`rings=False`) leave the current ring where it is. The rail is never "active" in the visual sense.
- **Window deactivated** (`ApplicationStateChanged`, or `WindowDeactivate` on the top level): the ring stays but is drawn at **accent α 0.45**, the native inactive-window convention. On reactivation it returns to full alpha.
- **Startup and session switch:** the composer is active (`ChatView.set_session` already calls `composer.focus_input()`).
- The tracker emits `activePaneChanged(QWidget | None)` and sets the property `paneActive` (bool) on the old and new panes, then `update()`s them. Painting reads the property, so there is no direct coupling between panes and the tracker.

### 3.3 The visual

- **Active:** a `border_active` (1.5 px) stroke in `accent`, radius `radius_pane` (composer: 14), antialiased. The fill does not change. The border replaces the hairline; nothing is added outside the pane, so the layout does not move.
- **Inactive:** a `border_rest` (1 px) stroke in `hairline()`, same radius.
- **No glow or shadow.** The reference has none, and soft shadows look muddy on native Windows 11 backgrounds.
- **Transition:** none by default. An optional 120 ms alpha fade must respect `flash.animations_enabled()`.

### 3.4 Implementation: paint, don't QSS, for panes

Add `PaneFrame(QFrame)` to `panes.py`. It wraps or hosts the pane's content.
- It overrides `paintEvent`: antialiased `drawRoundedRect` of `rect().adjusted(w/2, …)`, with the brush set to the fill role and the pen set to hairline or accent.
- Constructor arguments are `fill_role`, `radius`, `rings`.
- It calls `setContentsMargins(pad)`, with `pad >= ceil(0.3*radius)`. That stops children painting square corners over the arc. Use `SHAPE.pane_padding` (10).
- Item views and text browsers inside a pane must have `setFrameShape(NoFrame)`, and their viewport `Base` must equal the pane fill (`fill_surface` already does this for `Base`). Otherwise a square viewport shows inside the rounded card.

Why not QSS `border-radius` on the pane:
- QSS backgrounds on a plain `QWidget` need `WA_StyledBackground`.
- QSS does **not clip children** to the radius: a child with its own background paints square corners over the arc.
- QSS borders are integer pixels, so 1.5 px is impossible.
- QSS on a container cascades into every child unless the selectors are scoped. It also replaces the native style for any matching widget.

Do not use `setMask()` to clip: masks are 1-bit and leave jagged corners.

**Gutters:** set the shell splitters to `setHandleWidth(SHAPE.pane_gutter)` (today 1) and make the handles transparent with `QSplitter#ShellSplit::handle, #ChatSplit::handle, #ShellVSplit::handle { background: transparent; }`. On `:hover`, draw a centred 2 px `hover_border()` grip so resizing stays discoverable.
- Root layout margins are `pane_gutter` on all sides, so the outer panes are rounded on all four corners.
- On macOS the window corners are already rounded, so the 6 px root margin keeps the panes clear of them.

---

## 4. Buttons

### 4.1 Variants: QSS with property selectors

There is **one app stylesheet**, built in `theme.py` by `build_stylesheet(t: ThemePalette) -> str` and installed by `apply_app_stylesheet(app, dark)`. It is re-run on every scheme change. Every rule is scoped by a `variant` property selector, so widgets that are not opted in keep the pure native style. The variant is set with the helper `chrome.set_variant(btn, "flat"|"icon"|"primary"|"chip"|"danger")`, which sets the property and runs `style().unpolish/polish`.

| Variant | Rest | Hover | Pressed / checked | Disabled |
|---|---|---|---|---|
| `flat` (text or text+icon: New, Export…, runtime controls, rail rows that are buttons) | `background: transparent; border: 1px solid transparent;` radius 8 | `hover_fill()` + 1px `hover_border()` | `pressed_fill()` + `hover_border()` | text `disabled`, no fill |
| `icon` (✕, ⋯, «, », @, expand/collapse) | the same, square body 22 | the same | the same | disabled glyph pixmap (§4.5) |
| `primary` (send/queue, ledger "Ask", dialog OK) | `background: accent`; glyph/text `on_accent`; `border: none`; radius 10; body 32×32 for icon-only | `accent_hover()` | `accent_pressed()` | `accent_disabled()` (α 0.38), glyph `on_accent` |
| `chip` (attachments) | `accent_fill`, pill, 1px transparent border | + `hover_border()` | `pressed_fill()` | text `disabled` |
| `danger` (Stop with cascade, destructive confirms) | like `flat` but text/glyph `status_text_color("failed")` | hover fill tinted `failed` α 0.10 | α 0.16 | — |

Every variant sets `margin: 3px` (`focus_gap + 1`) to reserve room for the ring, and `outline: none` to stop the style's dotted focus rectangle. The tested rule text is in `render_mockups.py` `build_qss()`.

Keep the "boundary invisible until hover" rule with a **transparent 1px border at rest**, not `border: none`. Then hover only changes colour, and the button does not grow by 2 px. The flat look at rest replaces `setAutoRaise(True)`, which is native-dependent; keep the `autoRaise` call anyway as a fallback when the stylesheet is off.

### 4.2 Primary (send) treatment, from the reference

- Icon-only, a 32×32 body (38×38 widget), radius 10.
- Fill: `accent`.
- Glyph: an up-arrow in `on_accent`, 20 px, 1.8 px round-cap stroke. That gives white on `#4F46E5` and near-black on `#818CF8`.
- Accessible name and tooltip change with state:
  - idle: "Send" / "Send (Enter)";
  - busy: "Queue" / "Send after the current turn".
- Busy keeps the same glyph. The core already queues.
- `style_primary_button` and the `_FlatPrimaryPainter` Fusion workaround become unnecessary once QSS paints the primary: QSS backgrounds are flat in every style. Remove them after the switch, and keep `style_primary_button` as a thin shim that calls `set_variant(btn, "primary")` for one release.

### 4.3 Secondary glyphs

Secondary glyphs (the reference's mic) are `icon` variant, `muted` colour, with no fill at rest.

We have **no voice input**, so do not add a mic. The secondary glyphs in the composer are "@" (attach) and the runtime-controls button (`flat`, muted text "Opus · high ▾").

### 4.4 Keyboard focus ring

Add `FocusRing(QWidget)` to `chrome.py`: a **child overlay** of the button, created by `install_focus_ring(btn, radius)` (called by `set_variant`).
- Attributes: `WA_TransparentForMouseEvents`, `WA_NoSystemBackground`.
- Geometry: kept equal to `btn.rect()` through a Resize event filter.
- It paints a 2 px `accent` rounded rect at the widget edge, with radius = body radius + `focus_gap`. The 3 px QSS margin gives the visible 2 px offset.
- **Show only for keyboard focus:** on `FocusIn`, if `reason in (TabFocusReason, BacktabFocusReason, ShortcutFocusReason)`; hide on `FocusOut` and on mouse press. This is `:focus-visible` behaviour; a mouse click must not leave a ring behind.

Why an overlay rather than QSS `:focus`:
- QSS has no `outline-offset`.
- A `:focus` border would also show after mouse clicks.
- Children paint after their parent, so the overlay always lands above whatever the style drew.

Panes do not need this: their active ring is the focus-within cue. Text inputs inside panes get no extra ring, because the pane ring is the indicator (as in the reference).

### 4.5 Glyphs

Add `chrome.glyph_icon(name, role="muted"|"text"|"on_accent", size=18) -> QIcon`, painted with `QPainterPath`.
- Names: `send`, `stop` (filled rounded square), `attach`, `close`, `more`, `plus`, `chevron_left`, `chevron_right`, `expand`, `collapse`.
- It adds 1x and 2x pixmaps, plus an explicit `QIcon.Mode.Disabled` pixmap tinted `t.disabled`. Without it, Fusion's automatic disabled pixmap is near-invisible in dark mode; the mockup showed this.
- Icons are rebuilt on `ApplicationPaletteChange`.
- Colours come from `palette()`, so there are no literals.

This replaces text glyphs like "✕", "«", "»" and "⋯". Those render at different weights per font and do not centre in a 22 px body.

### 4.6 Native-style pitfalls (read before building)

- **Windows 11 style (`windows11`, Qt ≥ 6.7):**
  - It paints its own rounded controls and accent focus. A QSS rule that sets `background` or `border` on a widget makes Qt draw that widget through `QStyleSheetStyle`, which falls back to the base style's primitives for anything the rule does not set.
  - Some Qt 6.7–6.9 builds paint partly-native results (for example a native focus frame on top) under `windows11` + QSS.
  - Mitigation: every variant rule sets **all** of `background`, `border`, `border-radius`, `padding`, `margin` and `outline`. Add a screenshot test under `-platform windows` with the `windows11` style that checks a rest-state flat button has no non-background pixels outside its glyph.
- **windowsvista fallback:** it ignores `border-radius` unless `border` is set in the same rule, which the rules above do.
- **macOS (`macos` style):**
  - `QPushButton` ignores `border-radius` and `padding` unless `border` is set. Once set, it is fully stylesheet-drawn, which we want for variants.
  - The style also enforces a minimum push-button height. Use `QToolButton` for icon and primary buttons, because it has no fixed bezel height.
  - Do not style `QTabBar` with QSS on macOS (it breaks the native segmented look). Keep `make_accent_tab_bar`'s composite tint.
- **Fusion:**
  - Gradients come from the palette and are gone under QSS, so the `_FlatPrimaryPainter` workaround is obsolete.
  - Fusion draws its own focus rect unless the rule has `outline: none`.
- **Cascade scope:** set the stylesheet on the **QApplication** with property-scoped selectors only. A per-widget `setStyleSheet` (for example `ledger_node_window.kind_badge`, `message`) overrides app rules for its subtree, so audit those call sites. They must not set button properties.
- **Polish:** dynamic property changes need `unpolish`/`polish` (inside `set_variant`). Changing the app stylesheet re-polishes everything, so call `apply_app_stylesheet` only on scheme change, not per widget.
- **Rounded children:** `QAbstractScrollArea`-based widgets (transcript `QTextBrowser`, `QTreeView`, `QGraphicsView`) inside a rounded pane need `NoFrame` and the pane padding (§3.4). Their scroll bars must not reach the corners; the padding guarantees that.
- **HiDPI:** `border_active` 1.5 is snapped per device pixel ratio (§2). Glyph icons carry 2x pixmaps.

---

## 5. Composer specifics

- **Structure:** `Composer` becomes a `PaneFrame` (fill `window_base`, radius `radius_input + 2` = 14, `rings=True`). It is registered as a pane nested in the chat pane.
  - Inside, the `ComposerEdit` has `NoFrame` and a transparent background (QSS `QPlainTextEdit#composerEdit { background: transparent; border: none; }`).
  - Layout, top to bottom: chips row → edit → action row.
  - The action row, left to right: `@` (icon), the runtime-controls button (flat, muted), stretch, Stop (`danger` icon variant, glyph `stop`, only while busy), Send (primary 32×32).
  - Inner margins are 10/8/6/6, as in the mockup.
- **Active ring:** comes from the tracker (§3). Focus in `ComposerEdit` rings the composer.
- **Upward auto-grow:**
  - Height cap = `min(MAX_LINES (10) * lineSpacing + margins, 0.40 * reference.height())`. `reference` is the chat pane, passed by `ChatView` through the new `Composer.set_height_reference(widget)`, which installs a Resize event filter that re-runs `_fit_height`.
  - Above the cap, the edit stops growing and its vertical scroll bar appears (`ScrollBarAsNeeded`; the bar sits inside the padding, clear of the corner).
  - Growth is upward because the composer sits at the bottom of `ChatView`'s `QVBoxLayout` under the stretching transcript. It must keep `QSizePolicy.Fixed` vertically, and `chatBottom` must keep no stretch.
  - While growing, the transcript keeps its bottom anchored: if it was scrolled to the end before the resize, scroll to the end after.
  - The minimum stays 2 lines.
- **Tests that must keep passing:** `composer.stop_button` (visible while busy, clickable), `send_button`, `mention_button` and `edit` attribute names (`tests/qt/chat/test_chat_view.py`). Keep the attribute names; only the presentation changes. **This is superseded by §5a below** for `mention_button` and the separate Stop button. Update those tests rather than keeping dead widgets.

### 5a. User additions (2026-12-22, logged for phase B; these override §5 where they conflict)

1. **Remove the `@` button** from the composer. Typing `@` in the edit still triggers mention completion, including `@ledger:<id>`.
2. **Remove the model / runtime-controls button.** In its place, a flat, muted **profile label** shows only:
   - the active **profile name**; or
   - **"Custom"** when the user has picked a model + effort combination that matches no profile.

   Clicking the label opens a small popover holding the model picker and the effort slider. The popover is the only place to change them. Choosing a profile there sets the label back to its name.
   - *Assumption to confirm with the user:* the popover is the editing surface, because nothing else remains where the model or effort can be changed.
3. **Effort is a slider, not a menu:**
   - a **thick** rounded track (about 6–8 px), with **faded grey dots** at each discrete effort level;
   - the handle is **magnetic**: on release, or while dragging within a snap radius, it snaps to the nearest dot. No values between dots.
   - The selected segment fills with the accent. Keyboard Left/Right moves one dot at a time.
   - The levels come from the runtime-controls effort list (low / medium / high / … as the core exposes them).
4. **One action button, replacing Send + Stop.** It is the primary 32 px accent rounded square, as in the reference screenshot `docs/ui_refs/active_pane_and_buttons.png`:
   - **idle:** an **arrow glyph**; click = send.
   - **running turn:** a **square** glyph (pause/stop); click = interrupt the turn. It keeps the `stop_button` behaviour; the attribute name can alias the same widget.
   - **nothing to send** (idle, empty edit): dimmed, as in §4.2.
5. **Long left-press on the action button opens the 4 throttling (autonomy) modes:** step-by-step / plan first / checkpoints / autonomous, from `scigent_throttling_plan.md` §C.
   - It opens as a small radial or vertical picker anchored to the button. Release over a mode, or click a mode, to select it.
   - A short click still sends or stops. The long-press threshold is about 450 ms, with a subtle progress ring as feedback.
   - Keyboard access: a shortcut or context menu (e.g. Ctrl+Shift+M, or Menu key / right-click) opens the same picker.
   - **This replaces** the separate "autonomy icon" from the throttling plan §C.
6. **The arrow glyph changes with the throttle mode**, so the mode is always visible on the button. Proposed glyphs, final shapes to be chosen during the build:

   | mode | glyph |
   |---|---|
   | step-by-step | short single arrow (one step) |
   | plan first | arrow with a small list/plan mark |
   | checkpoints | arrow broken into segments or dots |
   | autonomous | double arrow (fast-forward) |

   The glyph tooltip and accessible name include the mode, e.g. "Send (plan first)".

   **Legibility is a hard requirement (user, 2026-12-22):** a glance at the button must tell which throttle mode is active. The four glyphs need clearly different silhouettes, not variations of one arrow. Recommended metaphors, one distinct shape each:

   | mode | glyph metaphor | why it reads |
   |---|---|---|
   | step-by-step | an arrow climbing **one stair step** | "one step at a time" |
   | plan first | a small **checklist** (2–3 lines with ticks), with an arrow tip on the right | "plan, then go" |
   | checkpoints | an arrow ending in a **flag** (dotted path, flag at the end) | "stops at checkpoints" |
   | autonomous | a **double arrow / fast-forward** (two chevrons) | "runs on its own" |

   Acceptance:
   1. Each glyph keeps a unique silhouette at **20 px** in both themes, on the accent fill.
   2. **Squint test:** rendered at 12 px, every pair of glyphs has an ink IoU below 0.5. Add a pytest that renders them offscreen and asserts this.
      **Superseded 2026-12-22:** the user designed the glyphs (`branding/throttle/*.svg`: a shared arrow over an open cup plus a per-mode mark). The test now checks whole silhouettes for step and stop, the mark region at the real 16 px (picker) and 24 px (button) sizes, and that the code matches the SVGs. See `tests/qt/test_throttle_glyphs.py`.
   3. The glyphs are drawn in code (theme icon painter), and a dimmed version is painted for the disabled state.
   4. A **preview sheet** (all four modes × light/dark × idle/disabled, plus the running square) is written to `docs/ui_refs/mockups/throttle_glyphs.png` and shown to the user before the glyphs are finalised.
   5. The picker shows the same glyph next to each mode name, so the mapping is learned at the place where it is chosen.
7. **Workstream impact (§8):** the composer workstream owns these. The throttling backend (mode storage, per-turn injection) is a separate build (throttling plan T1). Until it exists, the picker stores the mode per session in the UI layer, through a core facade method, with a no-op default in FakeCore.

---

## 6. Branding placements

**Source of truth:** `branding/svg/*.svg` (geometry, `currentColor`) and `branding/icons/**` (generated app-icon set, `branding/tools/make_icons.py`).

**Runtime copy:**
- Following `docs/PACKAGING_ICONS.md` §3.1 ("Preferred"), the generator also writes the runtime subset into `scigent/platforms/qt/shell/resources/`:
  - `icons/scigent-{16,20,24,32,40,48,64,96,128,256,512}.png`;
  - `brand/scigent-mark.svg`, `brand/scigent-wordmark.svg`, `brand/scigent-logo.svg`.
- Its `--check` mode verifies the copies against `branding/`, so they are generated, not hand-authored duplicates.
- This works the same from source, as a wheel (hatch picks up package data) and in the bundle.

New module `shell/branding.py`:

```python
def brand_svg(name: Literal["mark", "wordmark", "logo"]) -> bytes        # from shell/resources/brand/
def brand_pixmap(name, *, height: int, color: QColor, dpr: float) -> QPixmap
    # replaces fill="currentColor" with color.name() (the README "Qt" recipe), renders with
    # QSvgRenderer keeping the viewBox aspect (mark 288.27x273.96, wordmark 1041.45x128.73)
class BrandHeader(QWidget)    # mark + wordmark, re-tints on ApplicationPaletteChange
def splash_pixmap(dark: bool) -> QPixmap
def about_dialog(parent, status_text: str) -> QMessageBox
def watermark_pixmap(size: int, dark: bool) -> QPixmap   # the mark at α 0.06 (light) / 0.08 (dark) of `text`
```

Colours always come from `theme.palette()`: the mark uses `accent`, the wordmark uses `text`. No literals.

| Placement | What | Size | Colour |
|---|---|---|---|
| Window + taskbar | `shell/icons.app_icon()`: `QIcon.addFile` for each hicolor PNG, so the title bar (16/24), taskbar (24/32), Alt-Tab (48+) and Dock (256/512) each get their own raster. Fall back to `branding/icons` (repo run), then the monogram (keep it last; `test_shell_app_integration` uses `app_icon()`). | per OS | the generated tile (indigo tile, white mark); the same in both schemes |
| Taskbar grouping (Windows) | Already present: `app._set_windows_app_id()` calls `SetCurrentProcessExplicitAppUserModelID("Scigent.Desktop")` **before** `QApplication`. The installer shortcuts carry the same `AppUserModelID` (`scigent.iss` lines 47/51). Keep `WINDOWS_APP_USER_MODEL_ID` equal in `app.py` and the launcher `qt_shell.py`. A pinned shortcut then uses the ICO, and the running window uses `app_icon()`. | — | — |
| Tray / badge | `notifier` keeps `badge_icon(app_icon())`. On macOS the tray may use `template/scigent-*Template.png` with `QIcon.setIsMask(True)`. | 16–22 | template |
| Session-rail header | `BrandHeader` above the search row: mark 22 px high + 6 px gap + wordmark **16 px high** (≈130 px wide). Below 200 px rail width, show the mark only (the wordmark must never go below ~16 px cap height). The collapsed rail stub shows the mark alone at 18 px above "»". | 22 / 16 | mark `accent`, wordmark `text` |
| Splash | `branding.splash_pixmap(dark)`, 420×220: the `logo` lockup at 40 px high, centred, on `window_base`. Status text goes below it in `muted` (existing `showMessage`). Rounded 14 px card with a `hairline()` border, no square `Mid` rect. | 40 | mark `accent`, text `text` |
| About | `branding.about_dialog`: icon pixmap = `brand_pixmap("logo", height=28)` in place of the 64 px app icon, plus the informative text. | 28 | as rail |
| Empty-state watermark | When the transcript has no session or no messages, paint `watermark_pixmap(min(160, 0.3*viewport_w))` centred in the transcript viewport (`TranscriptView.paintEvent` on the viewport, behind the text, only when `document().isEmpty()`). Keep the existing grey hint text under it. | ≤160 | `text` at α 0.06/0.08 |

Minimum sizes:
- The wordmark is never under 16 px high. The Ξ ticks blur below that (`branding/README.md`).
- Below 24 px, use the **mark**. Below 20 px, use the small-tile PNGs (bolder mark) for icons.

The dark tile in `branding/icons` uses `#0f172a`, which is not in the app palette. That is fine: it lives in branding assets, not in the package's colour code.

---

## 7. Shared graph widget (Subagents grows to the right)

The semantics (node content, statuses, aggregate rows, click/right-click actions, cascade stop, flash vocabulary) are defined in `docs/SUBAGENTS_GRAPH.md`, which is being written in parallel and is authoritative for them. This spec fixes only the shape and ownership:

- The ledger's `layout_ledger`, `GraphLayout`, `edge_path` and `LedgerGraphView` mechanics (zoom, LOD, hand-drag, hover card) move into the new **`scigent/platforms/qt/graph.py`**:
  - `layout_tree(nodes, *, orientation: Qt.Orientation, box: QSizeF, ...) -> GraphLayout`. Lay out top-down along the main and cross axes, then transpose coordinates and routes for `Horizontal`. Grid packing of leaf fans becomes rows→columns.
  - `class TreeGraphView(QGraphicsView)` takes `orientation=` and a node-item factory.
  - The ledger uses `Vertical` (top-down, unchanged behaviour); Subagents uses `Horizontal` (roots on the left, growing right).
- Cards: radius `SHAPE.radius_node` (10), fill/border from `theme.ledger_node_colors` (ledger) or the status colours (subagents). Flashes use `flash.paint_flash_border(painter, rect, color, radius=SHAPE.radius_node)`.
- Mouse: left-click opens the transcript, right-click opens a menu with Stop (cascade with confirmation per TODO.md).
- The graph view itself has no pane ring. The drawer pane rings (§3.1).

---

## 8. Workstreams: file-by-file with DISJOINT ownership

Each file has exactly one owner. A cross-stream need goes through the interfaces in §8.7; never edit another stream's file. Each stream owns its new tests (directory in parentheses).

### 8.1 WS1: theme tokens, QSS, button variants (`tests/qt/test_theme.py`, new `tests/qt/test_chrome.py`)
- `rendering/theme.py`: `Shape`/`SHAPE`; the `ThemePalette` derived-colour methods (§2); `build_stylesheet(t)`; `apply_app_stylesheet(app, dark)`; turn `style_primary_button` into a shim, then delete `_FlatPrimaryPainter`. `make_accent_tab_bar`: radius `radius_button` on the tint rect.
- **New** `chrome.py`: `set_variant`, `FocusRing`, `install_focus_ring`, `glyph_icon`.
- Migrate all button call sites **outside** the files owned by WS2–WS5: `delegation/subagents_panel.py` toolbar buttons, `workspace/ledger.py` toolbar (coordinate with WS4, which owns the ledger file: WS4 applies `set_variant` there), `workspace/*` panels except ledger/ledger_node_window, `delegation/transcript.py`, `chat/toasts.py` (`radius_popup`), `chat/lightbox.py`.
- Tests: `test_theme` still bans literals; contrast of `on_accent` on accent ≥ 4.5; every variant renders a transparent rest state (grab, then check that pixels outside the glyph equal the background).

### 8.2 WS2: panes, drawers, active-pane highlight (`tests/qt/shell/test_panes.py`)
- **New** `panes.py`: `PaneFrame`, `ActivePaneTracker` (singleton per app, `activePaneChanged`), `register_pane`.
- `shell/main_window.py`:
  - wrap rail/stub/chat/drawer/bottom in `PaneFrame`s; gutters and transparent handles; root margins;
  - `_apply_surfaces` uses `PaneFrame` fills;
  - `show_about` delegates to `branding.about_dialog(self, status)`, a 3-line change done by WS2 for WS5;
  - install the tracker.
- `shell/drawers.py`: the drawer is one pane; corner ✕ uses `set_variant(close, "icon")` + `glyph_icon("close")`; inner splitter handle transparent.
- `shell/bottom_drawer.py`: pane; its close button variant.
- `shell/chat_host.py`, `chat/view.py`:
  - chat pane registration;
  - `chatBottom` margins become the `SHAPE` spacing;
  - call `composer.set_height_reference(self)`;
  - keep the transcript bottom-anchored on composer resize.
- `workspace/ledger_node_window.py`: content card = `PaneFrame` (ringed while its window is active); `ask_button` uses `set_variant("primary")`.
- `workspace/_common.py`: `EmptyState` padding only.

### 8.3 WS3: composer (`tests/qt/chat/test_composer_polish.py`)
- `chat/composer.py`:
  - `Composer` as a `PaneFrame` (import from `panes`);
  - the frameless `ComposerEdit`;
  - the action-row order (§5);
  - send = primary icon-only `QToolButton` (keep the attribute name `send_button`, accessible names Send/Queue);
  - stop = `danger` icon `QToolButton` (`stop_button`, Esc tooltip);
  - `mention_button` icon variant;
  - chips use the `chip` variant;
  - `set_height_reference` and the 40 % cap;
  - `CompletionPopup` gets `radius_popup`.
- `chat/controls.py`: `RuntimeControlsBar` button uses the `flat` variant, muted text.
- `chat/status.py`: spacing only, if needed.

### 8.4 WS4: shared graph + Subagents graph (`tests/qt/test_graph.py`, `tests/qt/delegation/…`)
- **New** `graph.py` (§7).
- `workspace/ledger.py`: use `graph.layout_tree(orientation=Vertical)` and `TreeGraphView`; card radius 10; toolbar `set_variant` (the WS1 helper, applied by WS4).
- `delegation/subagents_panel.py`, `delegation/model.py` as needed, `delegation/delegates.py`: the graph view (`Horizontal`) replaces or sits alongside the tree, as `docs/SUBAGENTS_GRAPH.md` decides.
- `flash.py`: no API change expected; WS4 owns it if one is needed.

### 8.5 WS5: in-app branding (`tests/qt/shell/test_branding.py`)
- **New** `shell/branding.py` (§6).
- `shell/icons.py`: `app_icon()` builds a multi-size icon from `shell/resources/icons/` → `branding/icons/hicolor` (repo) → monogram.
- `shell/session_rail.py`: `BrandHeader` above the search row; `new_button`/`collapse_button` get `set_variant` + glyphs; the header goes mark-only under 200 px.
- `app.py`:
  - `_splash_pixmap` → `branding.splash_pixmap(dark)`;
  - inside `apply_color_scheme`, after `app.setPalette(...)`, call `theme.apply_app_stylesheet(app, dark)` (the one-line hook for WS1);
  - keep `_set_windows_app_id`.
- `chat/transcript.py`: the empty-state watermark only.
- `shell/notifier.py`: macOS template tray icon (optional).
- The rail-stub mark: the stub widget lives in `main_window.py` (WS2), so WS5 provides `branding.brand_pixmap` and WS2 adds a `QLabel` with it.

### 8.6 WS6: packaging icon wiring (`packaging/**`, `pyproject.toml`; per `docs/PACKAGING_ICONS.md`)
- `branding/tools/make_icons.py` (or the renamed `make_app_icons.py`): also emit `scigent/platforms/qt/shell/resources/{icons,brand}/`, plus `--check`. **WS6 owns the generator and the generated resource files**; WS5 only reads them.
- `packaging/make_icons.py`, `packaging/assets/scigent.svg`, `packaging/build_bundle.py` `step_icons` (stop copying into `app/…/resources`), `packaging/windows/{build_windows.ps1,scigent.rc,scigent.iss}` (use `branding/icons/scigent.ico`; keep `AppUserModelID: "Scigent.Desktop"`), `packaging/macos/Info.plist.in` + build script (`scigent.icns`), `packaging/linux/*` (hicolor install, `Icon=scigent`), and the launcher `qt_shell.py` (window icon + wordmark splash by path).
- `pyproject.toml`: confirm `shell/resources/**` ships in the wheel (hatch default discovery; add `artifacts` if `.png`/`.svg` are gitignored).

### 8.7 Shared interfaces (the contract between streams)

| Interface | Owner | Consumers | Signature |
|---|---|---|---|
| `theme.SHAPE` | WS1 | all | frozen dataclass, fields per §2 (ints/floats) |
| `ThemePalette.hairline()/hover_fill()/hover_border()/pressed_fill()/accent_hover()/accent_pressed()/accent_disabled()` | WS1 | WS2, WS3, WS4, WS5 | `-> QColor` |
| `theme.apply_app_stylesheet(app, dark: bool) -> None` | WS1 | WS5 (`app.py`) | idempotent; rebuilds from `palette(dark)` |
| `chrome.set_variant(w, variant: str) -> None` | WS1 | WS2–WS5 | variants `flat/icon/primary/chip/danger`; installs the focus ring |
| `chrome.glyph_icon(name, *, role="muted", size=18) -> QIcon` | WS1 | WS2–WS5 | names per §4.5; includes the Disabled mode |
| `panes.PaneFrame(parent=None, *, fill_role="window_base", radius=SHAPE.radius_pane, rings=True)` | WS2 | WS3, WS5 | `QFrame`; property `paneActive` |
| `panes.register_pane(w, *, rings=True)` / `panes.tracker() -> ActivePaneTracker` (`activePaneChanged(QWidget)`) | WS2 | WS3, WS4 | — |
| `Composer.set_height_reference(w: QWidget) -> None` | WS3 | WS2 (`chat/view.py`) | cap = min(10 lines, 0.4·w.height()) |
| `branding.brand_pixmap / BrandHeader / splash_pixmap / about_dialog / watermark_pixmap` | WS5 | WS2 (about, stub), WS5 | per §6 |
| `shell/resources/{icons,brand}/` file layout | WS6 | WS5 | per §6 |
| `graph.layout_tree(..., orientation)` / `graph.TreeGraphView(orientation=...)` | WS4 | WS4 | per §7 / SUBAGENTS_GRAPH.md |

**Order:**
1. WS1 lands the tokens, `chrome` and the stylesheet hook first. It is a small PR, and the others need its interfaces. Stubs suffice for parallel start: `SHAPE` plus no-op `set_variant`.
2. WS6 lands the generator output.
3. WS2–WS5 run in parallel.

Integration check:
- a screenshot under `windows11` (Windows) and Fusion (offscreen) of the full window in both schemes, compared by eye against these mockups and the reference;
- `pytest tests/qt` green.

---

## 9. Acceptance checklist

- [ ] Panes are visibly rounded (14 px), separated by 6 px gutters, with hairline borders.
- [ ] Exactly one pane per window shows the 1.5 px indigo ring: the focus-within or last-clicked pane. The composer ring appears on typing. The ring dims when the window is inactive. The rail never rings.
- [ ] Send is a 32 px indigo rounded square with a white (light) or near-black (dark) up-arrow. It is dimmed when there is nothing to send.
- [ ] Flat/icon buttons show no border or fill at rest; hover shows a soft fill and a hairline. A Tab-focused button shows a 2 px indigo ring with a 2 px gap; a mouse-clicked button does not.
- [ ] Window and taskbar show the branded tile, grouped under `Scigent.Desktop`. Installer, shortcut and uninstall entries use `scigent.ico`. The rail header shows the mark plus the SCIΞNT wordmark (≥ 16 px). The splash and About show the lockup. An empty chat shows the faint mark.
- [ ] No colour literal outside `theme.py`, and no hard-coded radius outside `theme.py`/`flash.py`.
- [ ] The composer grows upward to min(10 lines, 40 % of the chat pane), then scrolls.
- [ ] The Subagents graph grows to the right and shares `graph.TreeGraphView` with the ledger (top-down).

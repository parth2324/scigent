# UI phase B: re-plan against HEAD 7385d94 (six workstreams, disjoint files, pinned interfaces)

Status: plan, 2026-12-22. Replaces `docs/UI_POLISH.md` §8 (written before the web removal and before §5a).
This is orientation (repo CLAUDE.md): once a stream lands, its code and tests are the truth. Design intent
still comes from `UI_POLISH.md` §2–§7 + §5a, `SUBAGENTS_GRAPH.md` and `PACKAGING_ICONS.md`; where this file
and those disagree, this file records the decision and why (§1).

Read from source at HEAD `7385d94` (web platform removed; Qt in-process is the only UI):
`scigent/platforms/qt/**`, `tests/qt/**`, `packaging/**`, `branding/**`.

---

## 0. Ground rules for every stream

1. **One owner per file.** The ownership table in §3 is exhaustive for files phase B touches. Never edit a
   file another stream owns. A need on someone else's file goes through a pinned interface (§2). If a
   pinned interface is missing something, stop and report; do not work around it in your own file.
2. **Step 0: publish your surface first.** Before anything else, each stream writes the public names it owns
   in §2, with exact signatures and a minimal *working* body (not `pass`/`NotImplementedError` where a
   consumer would call it at import or construction time). The streams run in parallel on one tree, so
   consumers can import them early. Example: `theme.SHAPE` with final values, `chrome.set_variant` that
   sets the property, `panes.PaneFrame` that paints its rounded rect, `contracts.ThrottleMode`.
3. **No literals.** No colour literal outside `rendering/theme.py` (existing `test_theme` guard). No numeric
   radius or border width outside `theme.py`/`flash.py`/`chrome.py`. Every stream removes those literals
   from the files it owns (§4.1 lists the ones known at HEAD).
4. **Tests.** Mock only (FakeCore or a stub host), no model calls. Offscreen
   (`QT_QPA_PLATFORM=offscreen`). Run targeted tests for your files; the full Qt suite runs once at
   integration (§5). Kill any process you start. Write files with LF line endings.
5. **No commits, checkouts, resets or stashes.** Leave changes in the working tree.
6. **Model-facing text has one home (CLAUDE.md).** The throttle-mode labels and one-line descriptions
   in `contracts.py` are UI text only. The text injected into the model per mode is **not** part of phase B.
   It will live in `scigent/prompts/autonomy_modes.md` in throttling wave T1. Do not write it anywhere now.

---

## 1. What changed since UI_POLISH §8, and the decisions taken here

| # | Finding at HEAD 7385d94 | Decision |
|---|---|---|
| 1 | §5a removes the `@` button and the Send/Stop pair, and replaces the model button with a profile label + popover. The old WS3 kept `mention_button` and a separate `stop_button`. | WS3 rebuilds the composer per §5a. `send_button` and `stop_button` stay as **aliases of the one `action_button`**. `mention_button` is deleted and its tests are rewritten. |
| 2 | The core has **no runtime-profile concept**. `scigent/agents/capability_policy.PROFILES` holds *capability* profiles (orchestrator, analyst, …), which are unrelated. | A minimal `RuntimeProfile` + `RUNTIME_PROFILES` lives in `contracts.py`, next to `MODELS`/`EFFORTS`, and is served through a facade method so a core-side store can replace it later without UI changes (§2.6). |
| 3 | The throttle backend (throttling plan T1) does not exist. | Two facade methods, `get_throttle_mode` and `set_throttle_mode`. FakeCore keeps the mode in a per-session dict. RealCore keeps it **in process memory** (lost on restart; documented). T1 moves storage into the session row behind the same signatures (§2.6). |
| 4 | `UI_POLISH.md` §7 says `graph.py` with `Qt.Orientation`. `SUBAGENTS_GRAPH.md` §2 says a `graph/` package with its own `Orientation` enum. | **`scigent/platforms/qt/graph/` package**, `Orientation.TOP_DOWN/LEFT_RIGHT`, as in SUBAGENTS_GRAPH (the more detailed, test-planned spec). |
| 5 | The old plan had WS1 migrate the buttons in `delegation/subagents_panel.py` and `workspace/ledger.py`, while WS4 owned those same files. | WS4 owns both files outright and applies `set_variant` itself. |
| 6 | `child_card_colors` (SUBAGENTS_GRAPH §2.5) must go in `rendering/theme.py`. | WS1 writes it to the pinned signature. WS4 only consumes it. |
| 7 | `PACKAGING_ICONS.md` names assets that do not exist: `scigent-app.svg`, `scigent-app-macos.svg`, `icons/scigent.png`, `hicolor/22x22`. The real generated set (`branding/tools/make_icons.py`) is `svg/scigent-tile*.svg`, `png/scigent[-dark]-N.png`, `template/*Template.png`, `hicolor/{16,24,32,48,64,96,128,256,512}`, `scigent.ico`, `scigent.icns`. | Pin the **real** names (§2.8). WS6 does not rename or regenerate the committed icon set. The runtime subset is a **byte copy** made by a new, Qt-free `branding/tools/sync_runtime_resources.py` with `--check`. |
| 8 | `TranscriptView` is a `QListView`, not a `QTextBrowser`. Its empty-state text is drawn in `paintEvent` when `model_.rowCount() == 0`. | The watermark is painted in that same branch (WS5). |
| 9 | `chat/view.py` was WS2's in the old plan, but every change there is composer wiring (dock the profile label, `set_height_reference`, `chatBottom` spacing). | WS3 owns `chat/view.py`. The chat-pane ring is applied one level up, in `shell/chat_host.py` / `main_window.py` (WS2), so the composer nests inside the chat pane. |
| 10 | The transcript already sticks to the bottom (`_stick`, `_capture_anchor` in `resizeEvent`). | No transcript change is needed for upward growth. WS3 adds a test proving the anchor holds while the composer grows. |
| 11 | `tests/qt/shell/test_shell_drawers.py::test_compact_runtime_control_in_the_composer_row` asserts the old "opus-5 · high" text. | WS2 (file owner) **deletes** that one test. WS3 re-covers the behaviour in its own new test file. |
| 12 | §5a: a disabled `QToolButton` receives no mouse events, so a disabled "nothing to send" button could not be long-pressed to pick a mode. | "Nothing to send" is **dimmed, not disabled**: dynamic property `dimmed=true`, set with `chrome.set_dimmed`. QSS paints it `accent_disabled()`, and a click is a no-op. The button stays enabled. |
| 13 | Open SUBAGENTS_GRAPH §8 decisions. | WS4 builds the proposed defaults: the right-click menu is led by Stop (`right_click_stops=False`), the List view is kept as a toggle, `parent_align="first"`, auto-collapse at 12, launching stays grey. Each is flagged to the user in WS4's report. |

---

## 2. Pinned cross-stream interfaces

Owners write these exactly as shown. Consumers rely on nothing else. "→" names the consumers.

### 2.1 Theme tokens: `scigent/platforms/qt/rendering/theme.py` (owner WS1) → all

```python
@dataclass(frozen=True, slots=True)
class Shape:
    radius_pane: int = 14
    radius_input: int = 12          # composer is drawn at radius_input + 2 == radius_pane
    radius_button: int = 8
    radius_primary: int = 10
    radius_node: int = 10
    radius_popup: int = 10
    radius_badge: int = 4           # small inline badges (ledger kind badge)
    chip_h: int = 22                # radius_chip == chip_h // 2
    border_rest: float = 1.0
    border_active: float = 1.5
    focus_ring: float = 2.0
    focus_gap: float = 2.0
    pane_gutter: int = 6
    pane_padding: int = 10
    space_xs: int = 4; space_sm: int = 8; space_md: int = 12; space_lg: int = 16; space_xl: int = 24
    button_h: int = 28
    icon_button: int = 28           # widget incl. the 3 px ring margin
    icon_body: int = 22
    primary_size: int = 32          # body
    primary_widget: int = 38        # body + 2 * 3 px ring margin
    glyph: int = 18
    primary_glyph: int = 20
    slider_track: int = 7           # §5a "thick" effort track (6–8 px)
    slider_dot: int = 4             # faded level dots
    slider_handle: int = 16
    @property
    def radius_chip(self) -> int: ...       # chip_h // 2

SHAPE: Final[Shape]

def snap_px(width: float, dpr: float) -> float          # max(1, round(width*dpr)) / dpr

class ThemePalette:                                       # existing; add methods, no new hex literals
    def hairline(self) -> QColor
    def hover_fill(self) -> QColor
    def hover_border(self) -> QColor
    def pressed_fill(self) -> QColor
    def accent_hover(self) -> QColor
    def accent_pressed(self) -> QColor
    def accent_disabled(self) -> QColor

def build_stylesheet(t: ThemePalette) -> str
def apply_app_stylesheet(app: QApplication, dark: bool) -> None   # idempotent; no-op if SCIGENT_QT_NO_STYLESHEET=1
def child_card_colors(status: str, *, dark: bool | None = None) -> tuple[QColor, QColor, QColor]  # fill, border, text
def style_primary_button(button, *, dark=None) -> None   # kept one release: shim -> chrome.set_variant(button, "primary")
```

The alpha values for the derived colours are in UI_POLISH §2. `child_card_colors` follows SUBAGENTS_GRAPH §2.5.

**The QSS selectors `build_stylesheet` must emit.** Every rule is property-scoped. Consumers only set the properties.

| Selector | Set by | Meaning |
|---|---|---|
| `QToolButton[variant="flat"]`, `QPushButton[variant="flat"]` (likewise `icon`, `primary`, `chip`, `danger`) | `chrome.set_variant` | UI_POLISH §4.1 table. Every rule sets background, border, border-radius, padding, margin `3px` and `outline: none`. |
| `[variant="primary"][dimmed="true"]` | `chrome.set_dimmed` | `accent_disabled()` fill, glyph unchanged |
| `QPlainTextEdit[variant="bare"]`, `QLineEdit[variant="bare"]`, `QTextEdit[variant="bare"]` | `chrome.set_variant(w, "bare")` | transparent background, no border (the composer edit) |
| `QSplitter[paneGutter="true"]::handle` / `:hover` | WS2 `setProperty("paneGutter", True)` | transparent handle; on hover a centred 2 px `hover_border()` grip |

### 2.2 Chrome helpers and icon painter: NEW `scigent/platforms/qt/chrome.py` (owner WS1) → WS2–WS5

```python
VARIANTS: Final = frozenset({"flat", "icon", "primary", "chip", "danger", "bare"})
def set_variant(w: QWidget, variant: str) -> None      # property + unpolish/polish; buttons also get a focus ring
def set_dimmed(w: QWidget, dimmed: bool) -> None        # property "dimmed" + repolish; never calls setEnabled
class FocusRing(QWidget)                                 # child overlay, keyboard-focus only (UI_POLISH §4.4)
def install_focus_ring(w: QWidget, radius: float) -> FocusRing
def paint_rounded_card(p: QPainter, rect: QRectF, *, fill: QColor | None, border: QColor | None,
                       width: float, radius: float) -> None    # half-pixel inset, dpr snapping, antialiased

GLYPH_NAMES: Final[frozenset[str]] = frozenset({
    "send", "stop", "attach", "close", "more", "plus", "chevron_left", "chevron_right",
    "expand", "collapse", "view_graph", "view_list",
    "throttle_step", "throttle_plan", "throttle_checkpoint", "throttle_auto",
})
THROTTLE_GLYPHS: Final[tuple[str, str, str, str]] = (
    "throttle_step", "throttle_plan", "throttle_checkpoint", "throttle_auto")   # index == ThrottleMode int
def throttle_glyph_name(mode: int) -> str                # THROTTLE_GLYPHS[mode]; ValueError outside 0..3
GlyphRole = Literal["muted", "text", "accent", "on_accent", "danger"]
def glyph_path(name: str, size: float) -> QPainterPath   # FILL-only geometry (strokes pre-stroked) in a size×size box
def render_glyph(name: str, size: int, color: QColor, *, dpr: float = 1.0) -> QImage
def glyph_icon(name: str, *, role: GlyphRole = "muted", size: int = 18) -> QIcon
    # 1x + 2x pixmaps, plus an explicit QIcon.Mode.Disabled pixmap in t.disabled; colours from theme.palette()
```

`chrome.py` imports only `theme` and `flash`. It never imports `contracts`, so the mode is passed as an int.

**The four throttle glyphs** (UI_POLISH §5a.6): each needs a distinct silhouette, not a variant of one arrow.

| Name | Mode | Shape (24-unit design box) |
|---|---|---|
| `throttle_step` | 0 step-by-step | a single **stair step**: a thick stroked polyline (tread → riser → tread) with an arrowhead on the upper tread, pointing up-right |
| `throttle_plan` | 1 plan first | a **checklist**: three short horizontal bars, small ticks on the top two, and a solid chevron tip on the right edge |
| `throttle_checkpoint` | 2 checkpoints | a **flag**: three dots on a diagonal path to a vertical pole with a filled triangular flag at the top right |
| `throttle_auto` | 3 autonomous | **fast-forward**: two filled, touching right-pointing triangles |
| `stop` | (running) | a filled rounded square |
| `send` | (fallback when the mode is unknown) | an up-arrow, 1.8 px round-cap stroke |

### 2.3 Panes and the active-pane tracker: NEW `scigent/platforms/qt/panes.py` (owner WS2) → WS3, WS4, WS5

```python
class PaneFrame(QFrame):
    def __init__(self, parent: QWidget | None = None, *, fill_role: str = "window_base",
                 radius: int | None = None,      # None -> SHAPE.radius_pane
                 rings: bool = True,
                 padding: int | None = None)     # None -> SHAPE.pane_padding; must be >= ceil(0.3*radius)
    def set_content(self, w: QWidget) -> None    # optional: internal QVBoxLayout; subclasses may set their own layout
    def content(self) -> QWidget | None
    def is_active(self) -> bool                  # property "paneActive"
    fill_role: str; radius: int; rings: bool
    # paintEvent: chrome.paint_rounded_card(fill=palette role, border = accent @ border_active when
    # paneActive (alpha .45 when paneWindowActive is False) else hairline() @ border_rest)
    # registers itself with register_pane(self, rings=rings) in __init__

class ActivePaneTracker(QObject):
    activePaneChanged = Signal(object)            # QWidget | None
    def active_pane(self, window: QWidget | None = None) -> QWidget | None
    def activate(self, pane: QWidget) -> None

def tracker() -> ActivePaneTracker              # one per QApplication (lazy, parented to the app)
def register_pane(w: QWidget, *, rings: bool = True) -> None
def flatten_scroll_areas(root: QWidget) -> None # NoFrame on QAbstractScrollArea descendants (+ viewport Base = pane fill)
```

Dynamic properties (the only coupling): `scigentPane` (bool), `paneRings` (bool), `paneActive` (bool) and
`paneWindowActive` (bool). The rules are those of UI_POLISH §3.2:
- the innermost registered pane that is focus-within, or that took the last mouse press, is active;
- there is exactly one active pane per top-level window;
- focus that moves outside every pane leaves the ring where it is (sticky);
- the rail (`rings=False`) never rings;
- in an inactive window the ring is drawn at α 0.45.

### 2.4 Composer: `chat/composer.py`, `chat/view.py` (owner WS3) → WS2 (tests only)

```python
class Composer(PaneFrame):                       # fill "window_base", radius SHAPE.radius_input + 2, rings=True
    edit: ComposerEdit                           # objectName "composerEdit", variant "bare"
    action_button: ActionButton
    send_button: ActionButton                    # alias: same object as action_button
    stop_button: ActionButton                    # alias: same object as action_button
    chips: AttachmentChips
    messageSent = Signal(object); sendFailed = Signal(str); interruptRequested = Signal()
    def set_height_reference(self, w: QWidget) -> None   # cap = min(10 lines + margins, 0.40 * w.height()), min 2 lines
    def add_accessory(self, w: QWidget) -> None          # docks at the LEFT of the action row (the profile label)
    def set_busy(self, busy: bool) -> None
    def set_session(self, session_id: str | None) -> None   # also fetches the throttle mode
    def open_mode_picker(self) -> None                   # the keyboard path (Ctrl+Shift+M)
    # unchanged: focus_input, insert_ledger_ref, note_consumed, submit, busy, popup, hide_popup
```

The tree check (`chat/view.py`) is `ChatView.composer`, `ChatView.controls`, `ChatView.transcript`; their names are unchanged.

### 2.5 Graph: NEW package `scigent/platforms/qt/graph/` (owner WS4) → WS4 (ledger + subagents)

The public names are exactly SUBAGENTS_GRAPH.md §5 and the signatures are §2.1–§2.3 and §2.6 there:
- `Orientation{TOP_DOWN, LEFT_RIGHT}`, `LayoutParams`, `NodeSpec`, `GraphLayout`, `layout_tree(specs, params)` and `transpose(layout)` (`graph/layout.py`, pure, no Qt);
- `GraphNodeItem`, `EdgesItem`, `edge_path`, `paint_card_frame`, `paint_badge` and `LOD_TEXT_MIN` (`graph/items.py`);
- `GraphView` with `nodeActivated`, `nodeContextRequested`, `nodeHovered`, `currentChanged`, `selectionChanged`, `zoomChanged`, `set_graph`, `apply`, `update_nodes`, `set_dark`, `fit_all`, `show_start` and `ensure_node_visible`, plus the selection and current-node API (`graph/view.py`);
- `GraphHoverCard` and `HoverController` (`graph/hover.py`).

Pinned for phase B:
- The card radius is `SHAPE.radius_node`.
- A flash is drawn with `flash.paint_flash_border(..., radius=SHAPE.radius_node + 3)`.
- The selected frame uses `theme.accent_color()`.
- Ledger compatibility names stay, as SUBAGENTS_GRAPH §5 lists them.

### 2.6 Core facade additions: `contracts.py`, `fake_core.py`, `core/real_core.py` (owner WS3) → WS3 UI

These are additive and announced in `ARCHITECTURE.md` §4.1. `FACADE_METHODS` is derived from the Protocol, so
`test_fake_core_contract` and the RealCore Protocol check enforce both implementations automatically.

```python
# contracts.py
class ThrottleMode(IntEnum):                     # scigent_throttling_plan.md §C
    STEP_BY_STEP = 0
    PLAN_FIRST = 1
    CHECKPOINTS = 2
    AUTONOMOUS = 3
    @property
    def label(self) -> str: ...                  # "Step-by-step" | "Plan first" | "Checkpoints" | "Autonomous"
    @property
    def description(self) -> str: ...            # one line of UI text for the picker; NOT model-facing text

DEFAULT_THROTTLE_MODE: Final = ThrottleMode.AUTONOMOUS   # today's behaviour (nothing is injected yet)

@dataclass(frozen=True, slots=True)
class RuntimeProfile:
    name: str
    host_model: str
    host_effort: str
    specialist_model: str | None = None          # None = the profile does not set it
    specialist_effort: str | None = None
    def changes(self) -> dict[str, str]: ...     # the patch for set_runtime_controls (None fields omitted)
    def matches(self, controls: RuntimeControls) -> bool: ...   # every non-None field equal

RUNTIME_PROFILES: tuple[RuntimeProfile, ...] = (
    RuntimeProfile("Balanced", "claude-opus-5", "high", "claude-sonnet-5", "medium"),  # == FakeCore's seed controls
    RuntimeProfile("Deep", "claude-opus-5", "xhigh", "claude-opus-5", "high"),
    RuntimeProfile("Fast", "claude-sonnet-5", "low", "claude-sonnet-5", "low"),
)
def match_profile(controls: RuntimeControls, profiles: Sequence[RuntimeProfile]) -> RuntimeProfile | None
    # the first match; None means the label reads "Custom"

class CoreFacade(Protocol):                      # new methods, in the "runtime controls" block
    def list_runtime_profiles(self, session_id: str) -> list[RuntimeProfile]: ...
    def get_throttle_mode(self, session_id: str) -> ThrottleMode: ...
    def set_throttle_mode(self, session_id: str, mode: ThrottleMode | int) -> ThrottleMode: ...
        # ValueError -> CoreError for an int outside 0..3
```

**Where profiles come from.** `contracts.RUNTIME_PROFILES` is the one authored home for now. Both cores
return the profiles whose models are in the session's `RuntimeControls.models`. A profile is applied with the
existing `set_runtime_controls(sid, profile.changes())`, so no new setter is needed. A core-side or
user-defined profile store can later replace `list_runtime_profiles` without any UI change. A
`test_contracts_profiles_use_known_vocabulary` test pins every field to `MODELS`/`EFFORTS`.

**Implementations.**
- FakeCore: a `dict[str, ThrottleMode]` under `self._lock`, defaulting to `DEFAULT_THROTTLE_MODE`. It uses `_require_session` (so it raises `SessionNotFound`), records each call with `_log("set_throttle_mode", sid, int(mode))`, and `list_runtime_profiles` returns the filtered `RUNTIME_PROFILES`.
- RealCore: a process-memory `dict[str, ThrottleMode]` under a lock, with the same defaults.
  - It makes no host call, so an unknown id returns the default; this is documented.
  - The docstring and `ARCHITECTURE.md` §6 record the limits: "not persisted across restarts; not injected into turns; throttling wave T1 stores it on the session row and injects it via `UserPromptSubmit`, keeping these signatures".

### 2.7 Branding: NEW `scigent/platforms/qt/shell/branding.py`, `shell/icons.py` (owner WS5) → WS2

```python
RESOURCE_DIR: Final[Path]                        # shell/resources
BrandName = Literal["mark", "wordmark", "logo"]
def brand_svg(name: BrandName) -> bytes          # resources/brand/scigent-<name>.svg, fallback <repo>/branding/svg
def brand_pixmap(name: BrandName, *, height: int, color: QColor | None = None, dpr: float | None = None) -> QPixmap
    # replaces currentColor with color.name(); keeps the viewBox aspect; default colour: mark -> accent, else text
class BrandHeader(QWidget)                       # mark 22 px + 6 px gap + wordmark 16 px; mark only under 200 px wide
def splash_pixmap(dark: bool) -> QPixmap         # 420x220, logo at 40 px, window_base card, radius_pane, hairline border
def about_dialog(parent: QWidget, status_text: str) -> QMessageBox   # icon = brand_pixmap("logo", height=28)
def watermark_pixmap(size: int, dark: bool) -> QPixmap               # the mark in `text` at alpha .06 light / .08 dark
# shell/icons.py (signature unchanged)
def app_icon() -> QIcon                          # addFile per resources/icons/scigent-N.png -> repo branding/icons/png -> monogram
```

### 2.8 Runtime resource layout (owner WS6) → WS5

These files are generated by `branding/tools/sync_runtime_resources.py`: Qt-free, a byte copy, with a `--check`
mode. They are committed and never hand-edited.

```
scigent/platforms/qt/shell/resources/
  icons/scigent-{16,20,24,32,40,48,64,96,128,256,512}.png        == branding/icons/png/scigent-N.png
  icons/template/scigent-{16,18,22,32,36,44,64}Template.png      == branding/icons/template/...
  brand/scigent-mark.svg, scigent-wordmark.svg, scigent-logo.svg == branding/svg/... (currentColor kept)
  SOURCES.sha256                                                 # "<sha256>  <resource path>  <- <branding path>"
```

Bundle layout (WS6, consumed by the launcher and the OS build scripts):
- `<bundle>/icons/` = `branding/icons/{scigent.ico, scigent.icns, png/, hicolor/, svg/, template/}`;
- plus `scigent.png` (a copy of `png/scigent-512.png`);
- plus `brand/` = `branding/svg/*.svg`.

### 2.9 Single-line hooks across stream boundaries

| Hook | Lives in (owner) | Calls (owner of the callee) |
|---|---|---|
| `theme.apply_app_stylesheet(app, dark)` at the end of `apply_color_scheme`, for both the native-light and tinted branches | `app.py` (WS5) | WS1 |
| `branding.splash_pixmap(dark)` replaces `_splash_pixmap()` | `app.py` (WS5) | WS5 |
| `show_about` → `return branding.about_dialog(self, status)` | `shell/main_window.py` (WS2) | WS5 |
| rail-stub mark: `QLabel` with `branding.brand_pixmap("mark", height=18)`, re-tinted on `ApplicationPaletteChange` | `shell/main_window.py` (WS2) | WS5 |
| `panes.flatten_scroll_areas(panel)` on every drawer panel at insertion | `shell/drawers.py`, `shell/bottom_drawer.py` (WS2) | WS2 |
| `self.composer.set_height_reference(self)` and `self.composer.add_accessory(self.controls)` | `chat/view.py` (WS3) | WS3 |

---

## 3. Workstreams

### WS1: theme tokens, QSS, button variants, icon painter (including the throttle glyphs)

**Owns:**
- `scigent/platforms/qt/rendering/theme.py`;
- NEW `scigent/platforms/qt/chrome.py`;
- button and radius migration in:
  - `scigent/platforms/qt/chat/toasts.py`, `chat/lightbox.py`, `chat/render.py`;
  - `scigent/platforms/qt/delegation/transcript.py`, `delegation/status_line.py`;
  - `scigent/platforms/qt/workspace/{files,code_view,image_view,pdf_view,viewer,artifacts,_common}.py`;
- NEW `docs/ui_refs/mockups/render_throttle_glyphs.py` and its output `docs/ui_refs/mockups/throttle_glyphs.png`;
- `docs/ui_refs/mockups/render_mockups.py`;
- tests: `tests/qt/test_theme.py`, `tests/qt/test_rendering_and_panels.py`, NEW `tests/qt/test_chrome.py`, NEW `tests/qt/test_throttle_glyphs.py`, NEW `tests/qt/test_chrome_native.py`.

**Tasks:**

1. **Theme** (§2.1).
   - Add `Shape`/`SHAPE`, `snap_px`, the seven `ThemePalette` methods (alpha of `text` / accent darker or lighter; no hex), `build_stylesheet`, `apply_app_stylesheet` (honours `SCIGENT_QT_NO_STYLESHEET=1`), and `child_card_colors` (same `_mix` recipe as `ledger_node_colors`, from `STATUS_COLORS`/`STATUS_TEXT_COLORS`).
   - `make_accent_tab_bar`: use the `radius_button` tint rect.
   - Turn `style_primary_button` into the shim, and delete `_FlatPrimaryPainter` and its filter once the stylesheet paints the primary variant.
2. **Chrome** (§2.2): `set_variant`, `set_dimmed`, `FocusRing`/`install_focus_ring` (keyboard reasons only; hidden on mouse press), `paint_rounded_card`, and the glyph painter.
   - `glyph_path` returns fill-only geometry: strokes go through `QPainterPathStroker` with round caps.
   - Icons are rebuilt on `ApplicationPaletteChange` by whoever holds them; `glyph_icon` itself is pure.
3. **Throttle glyphs** (§2.2 table). Design to the HARD legibility requirement.
   - `tests/qt/test_throttle_glyphs.py` renders `render_glyph(name, 12, black)` for the 4 throttle glyphs **and `stop`**. Mask = alpha ≥ 128. Assert:
     - every mask covers ≥ 8 % of the pixels;
     - every pair has IoU = |A∩B| / |A∪B| < 0.5 (the 4 modes pairwise, and each mode against `stop`).
   - Also render at 20 px on the accent fill in both themes, and assert the on_accent glyph contrast is ≥ 4.5:1.
4. **Preview sheet.** `render_throttle_glyphs.py` (offscreen, Fusion, `QT_SCALE_FACTOR=2`, reads only `theme.py` + `chrome.py`) writes `docs/ui_refs/mockups/throttle_glyphs.png`:
   - rows: the 4 modes + the running square;
   - columns: light idle, light dimmed, dark idle, dark dimmed (32 px primary body, 20 px glyph), plus a 12 px squint column and labels.
   - Report its path. The glyphs are **proposed** until the user approves the sheet.
5. **Migrate the call sites you own** to `set_variant` and `glyph_icon`, replacing the text glyphs ✕ « » ⋯. Replace the literal radii: `chat/render.py` 8/6/4 → tokens (add a named `Shape` field if a role is missing; bubble radius included), and `delegation/status_line.py` 6 → `radius_button`. Panels created lazily inside your files call `panes.flatten_scroll_areas` on their own views.
6. **Guards in `test_theme.py`.**
   - The colour-literal ban stays.
   - Add a radius guard: `drawRoundedRect(` with a numeric literal argument, or `border-radius: <n>px` in a Python string, outside `theme.py`/`flash.py`/`chrome.py`. It carries a `PENDING_RADIUS_FILES` frozenset naming the other streams' files that still have literals at HEAD (§4.1). That set may only shrink, and it is emptied at integration (§5).
   - Add: `on_accent` on accent ≥ 4.5:1 in both schemes.
7. **`test_chrome.py`.**
   - Each variant at rest is transparent: grab, then the pixels outside the glyph equal the parent background.
   - Hover changes the fill.
   - The focus ring appears for Tab focus and not after a mouse click.
   - `set_dimmed` keeps the widget enabled.
   - Every name in `GLYPH_NAMES` renders non-empty; the Disabled mode differs from Normal.
8. **`test_chrome_native.py`.** Windows only (`skipif` otherwise). It runs a subprocess with `QT_QPA_PLATFORM=windows` and the `windows11` style, with a 60 s timeout and the process killed on exit. A rest-state flat button must have no non-background pixels outside its glyph.

### WS2: panes, drawers, active-pane tracker, rounded PaneFrame

**Owns:**
- NEW `scigent/platforms/qt/panes.py`;
- `scigent/platforms/qt/shell/{main_window,drawers,bottom_drawer,chat_host}.py`;
- `scigent/platforms/qt/workspace/ledger_node_window.py`;
- tests: NEW `tests/qt/shell/test_panes.py`, `tests/qt/shell/{test_shell_drawers,test_shell_main_window,test_shell_a11y_quit_and_layout,test_shell_export_share}.py`, `tests/qt/shell/conftest.py`, `tests/qt/workspace/test_ledger_node_window.py`, `tests/qt/test_integration_full_window.py`.

**Tasks:**

1. **`panes.py`** (§2.3): `PaneFrame` (painted, not QSS; `chrome.paint_rounded_card`; `snap_px` for 1.5 px), `ActivePaneTracker` (an app event filter on FocusIn and MouseButtonPress, plus `ApplicationStateChanged`/`WindowDeactivate`), `tracker()`, `register_pane` and `flatten_scroll_areas`. Optional 120 ms fade only if `flash.animations_enabled()`.
2. **`main_window.py`.**
   - Rail, rail stub, chat, drawer and bottom each sit in a pane:
     - rail: `rings=False`, `surface`;
     - stub: `rings=False`, `surface`;
     - chat: `window_base`, ringed; the composer nests inside it;
     - drawer and bottom: `surface`, ringed.
   - Either wrap them, or make `SideDrawer`/`BottomDrawer` subclass `PaneFrame` (your choice). Pinned: `w.rail`, `w.rail_stub`, `w.chat`, `w.drawer` and `w.bottom` keep naming the inner widgets. Add `w.pane_frames: dict[str, PaneFrame]` with keys `rail`, `stub`, `chat`, `drawer`, `bottom`. Visibility toggles and size persistence act on the frames.
   - Splitters: `setHandleWidth(SHAPE.pane_gutter)` and `setProperty("paneGutter", True)` on `ShellSplit`, `ChatSplit`, `ShellVSplit` and the drawer inner splitters. The root layout margins are `pane_gutter`.
   - `_apply_surfaces` goes through the pane fills. Keep `fill_surface` on the rail: `test_shell_drawers` reads the rail's Window colour.
   - Install `panes.tracker()`.
   - `show_about` delegates to `branding.about_dialog`.
   - Add the rail-stub mark `QLabel` (§2.9). The stub's » uses `set_variant("icon")` + `glyph_icon("chevron_right")`.
3. **`drawers.py` / `bottom_drawer.py`.**
   - Close buttons: `set_variant("icon")` + `glyph_icon("close")`.
   - The Data and Settings folder buttons: `flat`.
   - `flatten_scroll_areas` on each panel at insertion.
   - The inner splitter gets `paneGutter`.
4. **`chat_host.py`**: the chat pane frame around the hosted `ChatView` (the transcript region), so the composer (itself a pane) is the inner pane.
5. **`ledger_node_window.py`.**
   - The content card becomes a `PaneFrame`, ringed only while its top-level window is active.
   - `ask_button`: `primary`.
   - `kind_badge`: radius `SHAPE.radius_badge`, and its per-widget stylesheet must not touch button properties.
   - The other buttons: `flat`/`icon`.
6. **Tests.**
   - `test_panes.py`:
     - focus in the composer rings only the composer;
     - a click on a NoFocus graph area rings the drawer;
     - a menu, popup or dialog does not move the ring;
     - the rail never rings;
     - there is exactly one active pane per window, and a node window has its own;
     - a deactivated window gives `paneWindowActive` False and the ring alpha drops;
     - startup and session switch leave the composer active;
     - the gutter width is 6 and the root margins are 6.
   - Delete `test_shell_drawers.py::test_compact_runtime_control_in_the_composer_row` (now WS3's, §1 #11).
   - Remove the radius literals in your files (§4.1).

### WS3: composer redesign (§5/§5a) + core facade additions

**Owns:**
- `scigent/platforms/qt/chat/{composer,controls,view,status}.py`;
- NEW `scigent/platforms/qt/chat/action_button.py`, NEW `chat/throttle_picker.py`, NEW `chat/effort_slider.py`;
- `scigent/platforms/qt/contracts.py`, `scigent/platforms/qt/fake_core.py`, `scigent/platforms/qt/core/real_core.py`;
- `scigent/platforms/qt/ARCHITECTURE.md`;
- tests: `tests/qt/chat/test_chat_view.py`, `tests/qt/chat/conftest.py`, NEW `tests/qt/chat/test_composer_polish.py`, NEW `tests/qt/chat/test_runtime_popover.py`, `tests/qt/test_fake_core_contract.py`, `tests/qt/core/test_real_core.py`.

**Tasks:**

1. **Facade** (§2.6): `ThrottleMode`, `DEFAULT_THROTTLE_MODE`, `RuntimeProfile`, `RUNTIME_PROFILES` and `match_profile`; the three Protocol methods; the FakeCore and RealCore implementations, with the storage limits documented in the RealCore docstring.
   - `ARCHITECTURE.md`: add §4.1 rows for the new methods, a §3 row "Throttle mode → `get/set_throttle_mode` → in-memory (gap: T1)", and a §6 gap bullet.
   - Add these §5 ownership rows verbatim:
     - `chrome.py`, `tests/qt/test_chrome*.py`, `tests/qt/test_throttle_glyphs.py` → rendering;
     - `panes.py`, `tests/qt/shell/test_panes.py` → shell;
     - `graph/`, `tests/qt/graph/` → workspace (delegation co-consumer);
     - `shell/branding.py` → shell;
     - `shell/resources/**` → packaging (generated by `branding/tools/sync_runtime_resources.py`).
   - Tests: a round trip and the default for each core; `SessionNotFound` on FakeCore; an out-of-range mode raises `CoreError`; every profile uses the known vocabulary; `match_profile` returns "Balanced" for FakeCore's seed controls and `None` after one field changes.
2. **`Composer` as a `PaneFrame`** (`fill_role="window_base"`, `radius=SHAPE.radius_input + 2`).
   - Layout, top to bottom: chips → `edit` → action row. The action row is `[profile label (accessory)] stretch [action_button]`.
   - Inner margins 10/8/6/6, from `SHAPE` spacing.
   - `ComposerEdit`: `NoFrame`, objectName `composerEdit`, `set_variant(edit, "bare")`.
   - Chips: `chip` variant, `chip_h`.
   - `CompletionPopup`: `radius_popup`.
   - **Delete `mention_button`.** Typing `@` still opens the mentions (including `@ledger:`).
3. **`ActionButton(QToolButton)`** (`chat/action_button.py`), `primary` variant, fixed at `SHAPE.primary_widget`.
   - States:
     - idle: the glyph is `chrome.throttle_glyph_name(mode)`, and a click submits;
     - busy: the glyph is `stop`, and a click emits `interruptRequested`;
     - idle with nothing to send: `chrome.set_dimmed(True)` and a click is a no-op. It stays **enabled**.
   - Attributes and signals: `mode: int`, `state: Literal["idle", "busy"]`, `glyph_name: str`, `sendClicked`, `stopClicked`, `modeChosen(int)`.
   - Accessible name: "Send (Plan first)" / "Stop (Plan first)". Tooltip: "Send (Enter) · hold for modes" / "Stop the running turn (Esc) · Enter queues a message". Announce with `QAccessibleEvent(NameChanged)` on change.
   - **Long press:** `LONG_PRESS_MS = 450`.
     - A progress ring is painted around the body (accent, `focus_ring` width, driven by a `QVariantAnimation`). With `flash.animations_enabled()` False, no ring is drawn.
     - At the threshold it opens the picker and swallows the release-click.
     - Press-drag-release over a picker row selects that row.
     - A release before the threshold is a normal click.
     - Right-click and the Menu key also open the picker.
   - Icons are rebuilt on `ApplicationPaletteChange`.
4. **`ThrottlePicker(QFrame)`** (`chat/throttle_picker.py`), a `Qt.Popup` anchored above the button and clamped to the screen.
   - Four rows, each with `glyph_icon(throttle_glyph_name(m), role="text")`, `ThrottleMode(m).label` and `.description`. The current mode is checked.
   - Keys: Up/Down, 1–4, Enter, Esc. The signal is `modeChosen(int)`. Corners: `radius_popup`.
   - Composer shortcut **Ctrl+Shift+M** (`WidgetWithChildrenShortcut`) → `open_mode_picker()`.
   - A choice sets the mode optimistically, then `run_async(core.set_throttle_mode)`. On error it reverts and calls `_show_error`.
   - `set_session` fetches `get_throttle_mode`, with a generation guard.
5. **`EffortSlider(QWidget)`** (`chat/effort_slider.py`).
   - Levels come from `RuntimeControls.efforts`. API: `set_levels(levels)`, `value() -> str`, `set_value(str)`, `valueChanged(str)`, emitted only on release or a key press.
   - Painting:
     - the track is `SHAPE.slider_track` thick, fully rounded, `hairline()` fill;
     - the level dots are `slider_dot`, in `muted` at α 0.35;
     - the segment up to the handle is filled with the accent;
     - the handle is `slider_handle`, with a `window_base` fill and an accent border.
   - **Magnetic:** while dragging, the handle snaps to a dot within `0.35 × dot spacing`. On release it settles on the nearest dot (a 120 ms animation, only if animations are enabled). It never rests between dots.
   - Keys: Left/Right step one dot; Home/End go to the ends. Focus policy `StrongFocus`. Accessible value = the level name. Small muted level labels sit under the dots.
6. **`controls.py`: `RuntimeControlsBar`** keeps its class name, `controls`, `changed`/`failed` and `set_session`.
   - `button` becomes the **profile label**: a flat, muted `QToolButton`, objectName `profileButton`, reading the profile name or "Custom". Accessible name "Model profile: <text>".
   - Its click opens a `RuntimeControlsPopover` (a `Qt.Popup`, `radius_popup`) holding:
     - the profile list (choose → `set_runtime_controls(sid, profile.changes())`);
     - `model_combo` (objectName `hostModel`);
     - `effort_slider`;
     - a collapsed "Specialists" section (specialist model combo + effort slider), so nothing regresses.
   - `set_session` fetches both `get_runtime_controls` and `list_runtime_profiles` in one worker job.
   - Static `label_text(controls, profiles) -> str`. Remove `summary_text`.
   - Esc closes the popover and returns focus to the edit. Keyboard: Tab reaches the label; Enter/Space opens it.
7. **`chat/view.py`**:
   - `chatBottom` margins and spacing from `SHAPE`;
   - `composer.add_accessory(self.controls)` at the left;
   - `composer.set_height_reference(self)`;
   - `chat/status.py` spacing only.
8. **Upward auto-grow.**
   - Fixed vertical size policy.
   - Cap = `min(MAX_LINES * lineSpacing + margins, 0.40 * reference.height())`, recomputed on the reference's Resize. The minimum is 2 lines.
   - Above the cap the edit scrolls (`ScrollBarAsNeeded`).
   - Test: the transcript stays at the bottom while the composer grows (§1 #10).
9. **Tests.**
   - `test_chat_view.py`: adapt the tests for `mention_button` and Stop (busy ⇒ `action_button.state == "busy"`, click ⇒ interrupt).
   - `test_composer_polish.py`:
     - no `mention_button`;
     - the aliases are the same object;
     - dimmed-but-enabled when empty;
     - a short click sends;
     - a 500 ms press opens the picker and does not send;
     - right-click, the Menu key and Ctrl+Shift+M open it;
     - choosing a mode calls `set_throttle_mode` and changes `glyph_name`;
     - busy shows `stop`;
     - the grow cap holds at 40 % of a short reference;
     - Esc stops while busy.
   - `test_runtime_popover.py`:
     - the label shows "Balanced" on a FakeCore seed session and "Custom" after a model change;
     - choosing "Fast" sends the profile patch;
     - slider snapping: a drag to 0.6 × spacing past a dot ends on the nearest dot, `valueChanged` fires once, and Left/Right step;
     - the faded dots are present (pixel probe);
     - the popover closes on Esc.
     - This file also carries the behaviour of the deleted shell test: the label is docked in the composer row, and the combos are not visible in the row.

### WS4: shared graph widget + right-growing Subagents graph (ledger migrated onto it)

**Owns:**
- NEW `scigent/platforms/qt/graph/{__init__,layout,items,view,hover}.py`;
- NEW `scigent/platforms/qt/delegation/graph.py`;
- `scigent/platforms/qt/delegation/{subagents_panel,model,delegates,panels,__init__}.py`;
- `scigent/platforms/qt/workspace/ledger.py`, `workspace/ledger_actions.py`;
- `scigent/platforms/qt/flash.py`;
- `scigent/platforms/qt/TODO.md`;
- tests: NEW `tests/qt/graph/**` (including `data/ledger_golden.json`), NEW `tests/qt/delegation/test_subagents_graph.py`, `tests/qt/delegation/{test_delegation_panel,test_delegation_tree_polish}.py`, `tests/qt/workspace/{test_ws_ledger_graph,test_ws_research_panels}.py` and `tests/qt/workspace/conftest.py` (the ledger tests must pass **unchanged**).

**Tasks.** Follow SUBAGENTS_GRAPH.md §7 steps 1–4 and 6–7 in order, with its gates. Step 5 (`child_card_colors`) is WS1's; consume the pinned signature. The `ARCHITECTURE.md` row is WS3's, with the text pinned in WS3 task 1.

1. Capture the ledger golden **before** touching `layout_ledger`.
2. Write `graph/layout.py`, iterative and orientation-aware with `parent_align`, then turn `layout_ledger` into a wrapper. Golden equivalence must hold.
3. Write `graph/items.py`, `view.py` and `hover.py`. `LedgerNodeItem`, `LedgerGraphView` and `LedgerHoverCard` become subclasses, keeping every compat name (SUBAGENTS_GRAPH §5).
   - Card radius `SHAPE.radius_node` (it was 7).
   - The selected frame is the accent.
   - The ledger toolbar uses `set_variant`.
4. Add the layout symmetry and stability invariants, plus the perf budgets (SUBAGENTS_GRAPH §4 and §6).
5. Write `delegation/graph.py` (`SUBAGENT_PARAMS`, `ChildGraphAdapter`, `ChildCardItem`, `FanoutPillItem`, `ChildHoverCard`, `SubagentsGraphView`), which grows LEFT_RIGHT. Cards use `child_card_colors` and the flash ring outside the status border.
6. `SubagentsPanel`:
   - a Graph | List `QStackedWidget`, with toggle buttons using `glyph_icon("view_graph")`/`("view_list")`;
   - selection bridging;
   - a right-click menu led by Stop (default action), going through the existing `stop_selected` cascade with its confirmation;
   - left-click opens the transcript;
   - `right_click_stops=False`;
   - toolbar buttons use `set_variant`, and ⋯ becomes `glyph_icon("more")`;
   - `flatten_scroll_areas` on the views.
7. `TODO.md`: amend "The Subagents tab stays a TREE" to "graph (LR) + List".
8. Report the five SUBAGENTS_GRAPH §8 decisions as built defaults for the user to confirm. Remove the radius literals in `ledger.py` (§4.1).

### WS5: in-app branding (window and taskbar icon, rail header, splash, About, watermark)

**Owns:**
- NEW `scigent/platforms/qt/shell/branding.py`;
- `scigent/platforms/qt/shell/{icons,session_rail,notifier}.py`;
- `scigent/platforms/qt/app.py`;
- `scigent/platforms/qt/chat/transcript.py`;
- tests: NEW `tests/qt/shell/test_branding.py`, `tests/qt/shell/{test_shell_app_integration,test_shell_rail_and_notifications}.py`, `tests/qt/test_app_bootstrap.py`, `tests/qt/chat/{test_transcript_model,test_transcript_perf,test_transcript_reconcile}.py`.

WS5 reads, but never writes, `scigent/platforms/qt/shell/resources/**`. Until WS6 lands those files, `brand_svg` and `app_icon` fall back to `<repo>/branding/svg` and `<repo>/branding/icons/png`.

**Tasks:**

1. **`branding.py`** (§2.7). Use `QSvgRenderer` with `currentColor` replaced by the theme colour, preserving the viewBox aspect (mark 288.27×273.96, wordmark 1041.45×128.73). Colours come only from `theme.palette()`. Use `chrome.paint_rounded_card` for the splash card.
2. **`icons.app_icon()`**: a multi-size `QIcon` via `addFile(path, QSize(N, N))` for each `resources/icons/scigent-N.png`, then the repo fallback, then the monogram, which is kept last. Replace the monogram's radius literal with a named proportional constant.
3. **`app.py`**:
   - `_splash_pixmap` → `branding.splash_pixmap(dark)`;
   - the `apply_app_stylesheet` hook (§2.9);
   - keep `_set_windows_app_id` and `WINDOWS_APP_USER_MODEL_ID = "Scigent.Desktop"` unchanged.
4. **`session_rail.py`**:
   - `BrandHeader` above the search row, mark-only under 200 px;
   - `new_button` → `flat` + `glyph_icon("plus")`;
   - `collapse_button` → `icon` + `glyph_icon("chevron_left")`;
   - the row-delegate radii 6/1.5 → `SHAPE` tokens.
5. **`notifier.py`**: optional macOS template tray icon from `resources/icons/template/` with `setIsMask(True)`. `badge_icon(app_icon())` is unchanged elsewhere.
6. **`chat/transcript.py`**:
   - when `model_.rowCount() == 0`, paint `watermark_pixmap(min(160, 0.3 * viewport_w), dark)` centred in the viewport, under the existing hint text, rebuilt on scheme change;
   - `_paint_flash` radius 8 → `SHAPE.radius_button`;
   - nothing else changes.
7. **Tests** (`test_branding.py`):
   - `app_icon().availableSizes()` ⊇ {16, 32, 48, 256};
   - the centre of `pixmap(64)` is white and a corner-inset pixel is `#4F46E5` (not the monogram);
   - the header's wordmark height is ≥ 16 and it is mark-only at 180 px;
   - the splash is 420×220 with non-uniform pixels;
   - the About dialog's icon height is 28;
   - the watermark is painted only when the transcript is empty;
   - the brand pixmaps carry no colour other than the theme colour (alpha aside).

### WS6: packaging icon wiring (Windows / macOS / Linux + launcher)

**Owns:**
- `branding/tools/make_icons.py`, NEW `branding/tools/sync_runtime_resources.py`, `branding/README.md`, `branding/icons/**` (read-only unless `--check` shows real drift);
- generated `scigent/platforms/qt/shell/resources/**`;
- `packaging/**`: `build_bundle.py`, `make_icons.py` (delete), `assets/scigent.svg` (delete), `windows/*`, `macos/*`, `linux/*`, `launcher/scigent_launcher/qt_shell.py`, `launcher/scigent_launcher/paths.py`, `README.md`, `OPEN_QUESTIONS.md`, `.gitattributes`;
- `.github/workflows/{qt-ui-tests,package-windows,package-macos,package-linux}.yml`;
- `pyproject.toml`;
- root `.gitattributes`;
- `docs/PACKAGING_ICONS.md` (status note only);
- tests: `packaging/launcher/tests/**`, NEW `tests/branding/test_runtime_resources.py`.

**Tasks:**

1. **`sync_runtime_resources.py`** (Qt-free).
   - It writes §2.8 exactly, plus `SOURCES.sha256`.
   - `--check` exits non-zero on any byte drift between resources and branding, or on a stale manifest.
   - `make_icons.py` calls it at the end, and its docstring names it.
   - Do **not** regenerate the committed `branding/icons/**` unless `make_icons.py` shows real drift on this host. Platform anti-aliasing differences are not drift.
2. **`build_bundle.step_icons`** copies instead of rendering, into the bundle layout of §2.8.
   - Drop the copy into `app/.../shell/resources/scigent.png`; the committed resources ship with `step_app`.
   - Update the "2b. icons" docstring.
   - Delete `packaging/make_icons.py` and `packaging/assets/scigent.svg`, once no consumer is left (grep).
3. **Windows** (`build_windows.ps1`): replace the `assets\scigent.svg` copy with `icons\svg\scigent-tile.svg` → `scigent.svg`, or drop it.
   - The `scigent.ico` copies, `scigent.rc` `1 ICON`, `scigent.iss` `SetupIconFile`/`IconFilename` and `AppUserModelID: "Scigent.Desktop"` stay as they are.
   - Keep `WINDOWS_APP_USER_MODEL_ID` equal in `qt_shell.py` and `app.py` (pinned by `test_launcher_ui.py`).
4. **macOS** (`build_macos.sh`): drop the stray SVG copy; keep the `.icns` → `Contents/Resources/scigent.icns` line before signing; optional `.VolumeIcon.icns`. `Info.plist.in` is unchanged (`CFBundleIconFile scigent`; no `CFBundleIconName`).
5. **Linux.**
   - `build_linux.sh`: install the tile SVG as `scigent.svg` and `scigent.png` (512) at the AppDir root, point `.DirIcon` → `scigent.png`, and copy `hicolor/` into `AppDir/usr/share/icons/`.
   - `install-desktop-entry.sh`: copy the hicolor tree into `${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/`, then `gtk-update-icon-cache … || true`.
   - `scigent.desktop` keeps `Icon=scigent`.
6. **Launcher** (`qt_shell.py`; it must not import `scigent.*` before boot):
   - right after `setDesktopFileName`, `app.setWindowIcon(_bundle_icon())`, a multi-size `QIcon` from `<bundle>/icons/png/scigent-N.png` resolved through `paths.py`, silently empty if missing;
   - `_make_splash` paints `<bundle>/icons/brand/scigent-wordmark.svg` tinted with `WindowText` (`currentColor` replaced), falling back to the current bold text, with a rounded card instead of the square `Mid` rect.
7. **CI.**
   - `qt-ui-tests.yml` runs `python branding/tools/sync_runtime_resources.py --check`.
   - Each `package-*.yml` gets the assertions of PACKAGING_ICONS §4: the ICO/ICNS SHA-256 equals `branding/icons`; on Linux, `.DirIcon` is a PNG and `hicolor/256x256` exists.
8. **`.gitattributes`**: `binary` for `branding/icons/**/*.{png,ico,icns}` and `scigent/platforms/qt/shell/resources/**/*.png`. `pyproject.toml`: confirm hatch ships `shell/resources/**` in the wheel; add an `artifacts` rule only if needed.
9. **Tests.**
   - `tests/branding/test_runtime_resources.py`: `--check` passes; the layout matches §2.8; no `currentColor` remains in the `.ico`-source tile SVGs.
   - Launcher tests: `_bundle_icon` with a fake bundle dir has sizes; the splash renders without importing `scigent`.
   - Update the `packaging/README.md` icons row and the `OPEN_QUESTIONS.md` Branding bullet.

---

## 4. Ownership table (exhaustive for phase B) and known literals

| Path | Owner |
|---|---|
| `rendering/theme.py`, NEW `chrome.py` | WS1 |
| `chat/{toasts,lightbox,render}.py`, `delegation/{transcript,status_line}.py`, `workspace/{files,code_view,image_view,pdf_view,viewer,artifacts,_common}.py` | WS1 |
| `docs/ui_refs/mockups/{render_mockups.py,render_throttle_glyphs.py,throttle_glyphs.png}` | WS1 |
| `tests/qt/{test_theme,test_rendering_and_panels,test_chrome,test_chrome_native,test_throttle_glyphs}.py` | WS1 |
| NEW `panes.py`, `shell/{main_window,drawers,bottom_drawer,chat_host}.py`, `workspace/ledger_node_window.py` | WS2 |
| `tests/qt/shell/{test_panes,test_shell_drawers,test_shell_main_window,test_shell_a11y_quit_and_layout,test_shell_export_share,conftest}.py`, `tests/qt/workspace/test_ledger_node_window.py`, `tests/qt/test_integration_full_window.py` | WS2 |
| `chat/{composer,controls,view,status}.py`, NEW `chat/{action_button,throttle_picker,effort_slider}.py`, `contracts.py`, `fake_core.py`, `core/real_core.py`, `ARCHITECTURE.md` | WS3 |
| `tests/qt/chat/{test_chat_view,test_composer_polish,test_runtime_popover,conftest}.py`, `tests/qt/test_fake_core_contract.py`, `tests/qt/core/test_real_core.py` | WS3 |
| NEW `graph/**`, NEW `delegation/graph.py`, `delegation/{subagents_panel,model,delegates,panels,__init__}.py`, `workspace/{ledger,ledger_actions}.py`, `flash.py`, `TODO.md` | WS4 |
| `tests/qt/graph/**`, `tests/qt/delegation/{test_subagents_graph,test_delegation_panel,test_delegation_tree_polish}.py`, `tests/qt/workspace/{test_ws_ledger_graph,test_ws_research_panels,conftest}.py` | WS4 |
| NEW `shell/branding.py`, `shell/{icons,session_rail,notifier}.py`, `app.py`, `chat/transcript.py` | WS5 |
| `tests/qt/shell/{test_branding,test_shell_app_integration,test_shell_rail_and_notifications}.py`, `tests/qt/test_app_bootstrap.py`, `tests/qt/chat/{test_transcript_model,test_transcript_perf,test_transcript_reconcile}.py` | WS5 |
| `branding/tools/**`, `branding/README.md`, `branding/icons/**`, generated `shell/resources/**`, `packaging/**`, `.github/workflows/**`, `pyproject.toml`, root `.gitattributes`, `docs/PACKAGING_ICONS.md`, `tests/branding/**` | WS6 |

These files are untouched in phase B: `events.py`, `workers.py`, `panels.py`, `share_export.py`, `rendering/` except `theme.py`, `chat/{model,delegate,images}.py`, `shell/single_instance.py`, `core/{loop,sink,wire,projections}.py` and `_fake_assets/**`. Any need there is a stop-and-report.

### 4.1 Radius and border literals at HEAD that their owners must remove

| File | Literal | Owner |
|---|---|---|
| `chat/render.py:902-971` | `BUBBLE_RADIUS`, 8, 6, 6, 6, 4 | WS1 |
| `delegation/status_line.py:147,151` | 6 | WS1 |
| `chat/transcript.py:687` | 8 | WS5 |
| `shell/session_rail.py:324-332` | 6, 1.5 | WS5 |
| `shell/icons.py:30` | `size * 0.22` (monogram; make it a named constant) | WS5 |
| `workspace/ledger.py:437-440` | 7.0 | WS4 |
| `workspace/ledger_node_window.py:386` | `border-radius: 4px` | WS2 |

---

## 5. Order and integration

1. **Step 0, all streams in parallel** (§0.2):
   - WS1: `SHAPE`, the palette methods, `chrome` signatures with working bodies (`glyph_icon` may draw provisional shapes);
   - WS2: `PaneFrame`, `register_pane` and `tracker`;
   - WS3: the `contracts.py` additions plus the FakeCore and RealCore methods;
   - WS5: the `branding.py` functions with the repo-fallback paths;
   - WS6: `sync_runtime_resources.py` and the generated `shell/resources/**`.
2. **Then the streams build in parallel.** The only ordering constraints:
   - WS3's `Composer(PaneFrame)` needs WS2's step 0;
   - WS4's cards need WS1's `child_card_colors`;
   - WS2's About and stub mark need WS5's step 0.
3. **Throttle glyph gate.** WS1 delivers `docs/ui_refs/mockups/throttle_glyphs.png` and the passing squint test. The user approves the shapes before integration is signed off, but the other streams do not wait.
4. **Integration (after every stream reports green on its targeted tests):**
   - empty `PENDING_RADIUS_FILES` in `test_theme.py` (WS1 follow-up);
   - run the suites one at a time: Qt, then core, then launcher;
   - take an offscreen Fusion screenshot of the full window in both schemes;
   - on Windows, a `windows11` screenshot;
   - compare these against `docs/ui_refs/mockups/*.png` and `docs/ui_refs/active_pane_and_buttons.png`;
   - walk the UI_POLISH §9 checklist, plus:
     - [ ] no `@` button; the profile label reads a profile name or "Custom" and opens the popover with the model picker and the magnetic, dotted effort slider;
     - [ ] one action button: the mode glyph when idle, the square while running, dimmed but long-pressable when empty;
     - [ ] a long press, right-click, the Menu key or Ctrl+Shift+M opens the 4-mode picker; the glyph changes with the mode; the squint test passes;
     - [ ] `get/set_throttle_mode` and `list_runtime_profiles` exist on both cores; RealCore's storage limits are documented.

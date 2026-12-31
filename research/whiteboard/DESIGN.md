# Whiteboard: design

Status: decided, 2026-12-31. Build agents follow this exactly. Background and evidence are in `PLAN.md`.

The feature: a simple, infinite whiteboard in a pane next to the chat, opened with a button in the composer's action row. It is saved with the session. While a session has a board, the board's latest picture and a short event log are given to the model as ambient context. They ride on the session's next model call and never start a turn. The user can switch colour and stroke width, and select, move and delete strokes. Selection uses the simplified polyline from `stroke_simplify.py`.

Agent drawing, undo, grouping, rubber-band selection, recolouring existing strokes and text tools are out of scope.

## 0. Conventions for every new file

- Encoding is UTF-8, written as explicit bytes.
- New `.py` files use CRLF line endings, like most of their neighbours: `scigent/platforms/qt/**` and `tests/qt/**` are all CRLF, and so are most files in `scigent/kernel`, `scigent/tools` and `scigent/state`. That includes `scigent/whiteboard/**` and `tests/whiteboard/**`.
- `scigent/whiteboard/view.md` uses CRLF, like `scigent/prompts/*.md`. This file, `DESIGN.md`, uses LF, like `PLAN.md`.
- No code comments. Every docstring is one sentence. No shims or compatibility aliases.
- When you edit an existing file, keep its line endings. Never change or revert the user's uncommitted edits (see section 8).

## 1. Data model (`scigent/whiteboard/model.py`)

All coordinates are **board units**. At zoom 1, one board unit is one logical screen pixel. x grows to the right and y grows downward, as in Qt. The board has no bounds.

```python
Point = tuple[float, float]
Box = tuple[float, float, float, float]          # x0, y0, x1, y1

SCHEMA_VERSION = 1
EVENT_KEEP = 2000                                 # newest events written to disk
COLOURS: dict[str, str] = {                       # name -> ink hex; insertion order is toolbar order
    "black": "#1F2328", "red": "#D1242F", "blue": "#0969DA",
    "green": "#1A7F37", "orange": "#E16F24", "purple": "#8250DF",
}
WIDTHS: dict[str, float] = {"thin": 2.0, "medium": 4.0, "thick": 8.0}   # board units
EVENT_KINDS = ("add", "move", "delete", "clear", "pen")


@dataclass(slots=True)
class Stroke:
    id: str                       # "s1", "s2", ... never reused, even after delete or clear
    points: list[Point]           # as drawn; moves never rewrite them
    colour: str                   # key of COLOURS
    width: str                    # key of WIDTHS
    created: float                # seconds since Board.created_at, rounded to 0.1
    hull: list[Point]             # simplified polyline, in drawn coordinates (offset not applied)
    closed: bool
    dx: float = 0.0               # accumulated move offset
    dy: float = 0.0
    def placed_points(self) -> list[Point]: ...
    def placed_hull(self) -> list[Point]: ...
    def bounds(self) -> Box: ...  # placed points, grown by half the stroke width


@dataclass(frozen=True, slots=True)
class Event:
    seq: int                      # 1, 2, 3, ... per board
    t: float                      # seconds since Board.created_at, rounded to 0.1
    kind: str                     # one of EVENT_KINDS
    ids: tuple[str, ...] = ()     # add: (id,); move/delete: the ids; clear/pen: ()
    dx: float = 0.0               # move only
    dy: float = 0.0
    colour: str = ""              # add and pen
    width: str = ""               # add and pen
    box: Box | None = None        # add only: the stroke's bounds when it was added


@dataclass(slots=True)
class Board:
    created_at: float             # epoch seconds
    strokes: list[Stroke]         # z-order: index 0 is at the bottom, new strokes go on top; moves keep z
    events: list[Event]           # append-only
    next_id: int = 1
    seq: int = 0                  # seq of the newest event
    pushed_seq: int = 0           # board.seq when the UI last handed a snapshot to the core
    pen_colour: str = "black"
    pen_width: str = "medium"

    @classmethod
    def new(cls, now: float | None = None) -> Board: ...
    def add_stroke(self, points: Sequence[Point], tol: float, *, now: float | None = None) -> Stroke | None: ...
    def move(self, ids: Sequence[str], dx: float, dy: float, *, now: float | None = None) -> None: ...
    def delete(self, ids: Sequence[str], *, now: float | None = None) -> None: ...
    def clear(self, *, now: float | None = None) -> None: ...
    def set_pen(self, colour: str | None = None, width: str | None = None, *, now: float | None = None) -> None: ...
    def stroke(self, stroke_id: str) -> Stroke | None: ...
    def bounds(self) -> Box | None: ...           # union of stroke bounds; None when there are no strokes
    def events_after(self, seq: int) -> list[Event]: ...
    def changed(self) -> bool: ...                # seq > pushed_seq
    def copy(self) -> Board: ...                  # deep copy (from_dict(to_dict()) is fine)
    def to_dict(self) -> dict[str, Any]: ...
    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Board: ...   # ValueError on a bad version or shape
```

These are the rules.

- `now` defaults to `time.time()`. Event `t` is `round(now - created_at, 1)`.
- `add_stroke` drops an empty point list and returns `None`. Otherwise it simplifies the points with `simplify(points, tol)` and stores the vertices as `hull` and the result's `closed` flag. The stroke takes the current pen colour and width and the id `f"s{next_id}"`. It is appended on top, and an `add` event records the id, colour, width and bounds. A one-point stroke is a dot, and its hull is that one point.
- `move` keeps only ids that exist. It does nothing when none are left, or when `dx == dy == 0`. Otherwise it adds `dx, dy` to each stroke and records one `move` event that lists all the ids.
- `delete` keeps only existing ids. It does nothing when none are left. Otherwise it removes them and records one `delete` event.
- `clear` does nothing on an empty board. Otherwise it removes every stroke and records `clear`. `next_id` keeps counting.
- `set_pen` raises `ValueError` for an unknown name. It records a `pen` event only when the pen actually changes. Pen events are stored but never shown to the model, because `add` events already carry the colour and width.
- Every recorded event increments `seq`. `seq` and `next_id` never go back.

### JSON schema (version 1)

`to_dict` / `from_dict` produce and accept exactly this. Points and boxes are rounded to 0.1, and `t` and `created` to 0.1. `events` holds the newest `EVENT_KEEP` events. Missing optional event keys take the dataclass defaults.

```json
{
  "version": 1,
  "created_at": 1767139200.0,
  "next_id": 4,
  "seq": 7,
  "pushed_seq": 5,
  "pen": {"colour": "black", "width": "medium"},
  "strokes": [
    {"id": "s1", "colour": "black", "width": "medium", "created": 3.2,
     "dx": 0.0, "dy": -60.0, "closed": false,
     "points": [[120.0, 80.5], [121.0, 82.0]],
     "hull": [[120.0, 80.5], [200.0, 160.0]]}
  ],
  "events": [
    {"seq": 1, "t": 3.2, "kind": "add", "ids": ["s1"], "colour": "black", "width": "medium", "box": [118.0, 78.5, 202.0, 162.0]},
    {"seq": 2, "t": 12.0, "kind": "move", "ids": ["s1"], "dx": 0.0, "dy": -60.0},
    {"seq": 3, "t": 15.0, "kind": "delete", "ids": ["s2"]},
    {"seq": 4, "t": 20.0, "kind": "pen", "colour": "red", "width": "thin"},
    {"seq": 5, "t": 30.0, "kind": "clear"}
  ]
}
```

## 2. The `scigent/whiteboard/` package (pure Python, no Qt)

| File | Contents |
|---|---|
| `__init__.py` | One-sentence docstring only. No re-exports. |
| `model.py` | Section 1. Imports `simplify` from `simplify.py`. |
| `simplify.py` | A port of `research/whiteboard/stroke_simplify.py`. |
| `hit.py` | Hit-testing. |
| `render.py` | The snapshot renderer, which uses Pillow. |
| `store.py` | Atomic load and save of `board.json`. |
| `model_view.py` | `View`, the event formatter, and the model's text and image blocks. |
| `view.md` | The **one authored home** of the model-facing whiteboard wording. |
| `feed.py` | The process-local, per-session snapshot feed that the kernel and the MCP seam read. |

Only `render.py` imports PIL. `model`, `hit`, `store`, `model_view` and `feed` must import without Pillow and without Qt.

### 2.1 `simplify.py`

Port the algorithm as it stands, keeping its behaviour identical. Never import from `research/`.

- Public: `Point`, `Simplified` (dataclass: `vertices`, `closed`, `tol_used`, `corners`, `kept`), `simplify(stroke: Sequence[Point], tol: float) -> Simplified` and `max_deviation(result: Simplified) -> float`.
- Private: `_close_stroke`, `_corners`, `_cone`, `_wrap`, `_bbox_diag`, `_path_len`. Keep the constants `FRAC = 0.08`, `CLOSE_FRAC = 0.2` and `CORNER_DEG = 65`.
- Drop the `__main__` demo, all comments and the long module docstring. Every docstring is one sentence.

### 2.2 `hit.py`

```python
HIT_PX = 6.0          # click tolerance in screen pixels; the caller divides by zoom
def segment_distance(p: Point, a: Point, b: Point) -> float: ...
def polyline_distance(p: Point, poly: Sequence[Point]) -> float: ...     # one vertex: distance to that point
def hit_test(board: Board, p: Point, tolerance: float) -> str | None: ...
```

`hit_test` measures from `p` to each stroke's `placed_hull()`. A stroke is a candidate when that distance is at most `tolerance + WIDTHS[stroke.width] / 2`. The function returns the candidate with the smallest distance, and on a tie the topmost one (the higher index). It returns `None` when there is no candidate. `tolerance` is in board units: the UI passes `HIT_PX / zoom`.

The simplify tolerance is chosen by the UI when a stroke is finished: `SIMPLIFY_PX / zoom`, with `SIMPLIFY_PX = 4.0` defined in `hit.py`. That keeps a hull within about 4 screen pixels of the ink at the zoom it was drawn at.

### 2.3 `render.py`

```python
MAX_SIDE = 768        # longest image side, in px
PADDING_PX = 12
SUPERSAMPLE = 4
OBJECT_PX = 40        # typical stroke size in the image on a busy board
DETAIL_PX = 64        # typical stroke size when the board has few strokes
DETAIL_MAX_STROKES = 20
MAX_SCALE = 2.0       # never enlarge more than 2x
INK_PX = {"thin": 1.5, "medium": 2.0, "thick": 3.0}   # line width at the target size

@dataclass(frozen=True, slots=True)
class Snapshot:
    png: bytes                    # b"" when the board has no strokes
    width: int
    height: int
    origin: Point                 # board point at image pixel (0, 0)
    scale: float                  # image px per board unit
    seq: int                      # board.seq when rendered
    stroke_count: int
    bounds: Box | None            # board.bounds()
    events: tuple[Event, ...]     # board.events_after(since_seq)

def target_scale(board: Board) -> float: ...
def render_png(board: Board, *, origin: Point, scale: float, size: tuple[int, int]) -> bytes: ...
def snapshot(board: Board, since_seq: int) -> Snapshot: ...
```

How the scale is chosen (`target_scale`):

1. Take the median, over all strokes, of `max(w, h)` of each stroke's bounds, with a floor of 1 unit.
2. Pick `px = DETAIL_PX` when `len(strokes) <= DETAIL_MAX_STROKES`, otherwise `OBJECT_PX`, and set `scale = px / median`.
3. Cap the scale so that the board's longer side plus `2 * PADDING_PX` fits in `MAX_SIDE`. Then cap it at `MAX_SCALE`.

The whole board is always in the image: shrunk, never cropped.

Snapshot geometry:
- `width = ceil(bw * scale) + 2 * PADDING_PX` and `height = ceil(bh * scale) + 2 * PADDING_PX`.
- `origin = (x0 - PADDING_PX / scale, y0 - PADDING_PX / scale)`.

How `render_png` draws:
1. Make a white `RGB` canvas at `SUPERSAMPLE` times the size.
2. Draw each stroke's `placed_points()` in z-order with `ImageDraw.line(..., width=round(INK_PX[w] * SUPERSAMPLE), joint="curve")`, in its `COLOURS` hex.
3. Give the ends round caps by drawing a filled circle at the first and last point. A one-point stroke is just that circle.
4. Downscale to `size` with `Image.Resampling.LANCZOS` and save as PNG with `optimize=True`.

The ink width depends only on the image, not on the zoom or the board-unit width. That follows PLAN.md: lines about 1.5 px thick, drawn at 4x then shrunk.

`snapshot` on an empty board returns `png=b""`, `width = height = 0`, `scale = 1.0` and `origin = (0, 0)`. The model still gets the events (for example `clear`).

### 2.4 `store.py`

```python
BOARD_DIR = "whiteboard"
BOARD_FILE = "board.json"
def board_path(artifact_dir: Path) -> Path: ...        # <artifact_dir>/whiteboard/board.json
def load_board(path: Path) -> Board: ...
def save_board(path: Path, board: Board) -> None: ...
```

- `load_board` returns `Board.new()` when the file is missing. When the file is unreadable or invalid, it renames it to `board.corrupt-<epoch>.json` in the same folder, logs a warning and returns `Board.new()`.
- `save_board` creates the folder if needed. It writes `json.dumps(board.to_dict(), separators=(",", ":")).encode("utf-8")` to `board.json.tmp-<pid>-<thread id>` in the same folder, calls `os.replace` onto `board.json`, and removes the temp file if anything fails.

### 2.5 `model_view.py` and `view.md`

```python
RECENT_EVENTS = 40
@dataclass(frozen=True, slots=True)
class View:
    snapshot: Snapshot
    events: tuple[Event, ...]     # events shown with this picture (pen events already removed)

def format_event(event: Event) -> str | None: ...    # None for "pen"
def format_view(view: View) -> str: ...
def view_blocks(view: View) -> list[dict[str, Any]]: ...
```

`format_event` produces exactly one line per event. Coordinates and offsets are rounded to whole numbers, and `t` has one decimal:

```
t=3.2 add s1 black medium box=(118,79)-(202,162)
t=12.0 move s1,s3 dx=0 dy=-60
t=15.0 delete s2
t=30.0 clear
```

`format_view` fills `view.md` with `string.Template.substitute`. The template is read once, with `Path(__file__).with_name("view.md").read_text(encoding="utf-8").strip()`, and cached at module level. The template has two placeholders:

- `$layout` is one data line. For a non-empty board it reads `strokes=12 image=512x384 board_x=118..920 board_y=40..610 units_per_px=1.56`. For an empty board it reads `strokes=0`.
- `$events` is the formatted lines joined by `\n`, or the single word `none`.

`view_blocks` returns `[{"type": "text", "text": format_view(view)}]`. When `snapshot.png` is not empty, it adds `{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": <base64 ascii>}}`. The text comes first and the image second.

`view.md` contains exactly this (CRLF). It is the only place this wording exists. Code, tests and docs must not copy it; tests load it through `format_view`.

```
<whiteboard>
The user's whiteboard for this session, drawn by the user while you talk; you cannot draw on it. The image shows the whole board, shrunk to fit. Stroke ids (s1, s2, ...) are stable; t is seconds since the board was created; coordinates are board units, x to the right and y down.
$layout
Events, oldest first (only those since your last view of the board, when you have seen it before):
$events
</whiteboard>
```

The image itself follows as its own content block.

### 2.6 `feed.py` (the session seam)

It holds process-local state behind one `threading.Lock`. The Qt app hosts the core in the same process (`scigent/platforms/qt/core/real_core.py`), so the UI and the kernel share this module.

```python
def offer(session_id: str, snapshot: Snapshot) -> None: ...
def prime(session_id: str, snapshot: Snapshot) -> None: ...
def take(session_id: str) -> View | None: ...
def current(session_id: str) -> View | None: ...
def blocks_for_send(session_id: str, *, resend: bool) -> list[dict[str, Any]] | None: ...
def forget(session_id: str) -> None: ...
```

Per session the feed keeps three things:
- `latest`, a `Snapshot`;
- `pending`, a tuple of events the model has not seen, or `None` when nothing is pending;
- `recent`, a `deque(maxlen=RECENT_EVENTS)` of non-pen events.

- **`offer`**: sets `latest = snapshot`, and appends the snapshot's non-pen events, deduplicated by `seq`, to both `pending` and `recent`. `pending` becomes `()` if it was `None` and no events came, so a new picture is always pending after an offer.
- **`prime`**: sets `latest` and `recent` from the snapshot only when the session has no `latest` yet. It never makes anything pending. Restoring a board on reopen must not show the model a "change".
- **`take`**: when `pending is not None`, returns `View(latest, pending)` and clears `pending`. Otherwise it returns `None`.
- **`current`**: returns `View(latest, tuple(recent))`, or `None` when there is no `latest`. It never clears anything.
- **`blocks_for_send`**:
  - with `resend=True`, it clears `pending` and returns `view_blocks(current(...))`;
  - with `resend=False`, it returns `view_blocks(take(...))`;
  - it returns `None` when there is no view.

## 3. Persistence, "as part of the session"

- **Where**: `<session artifact dir>/whiteboard/board.json`. The artifact dir is `scigent.state.sessions.ensure_session_artifact_dir(session_id, config=...)`, which RealCore already resolves and caches in `RealCore._artifact_root(session_id)`. That is the same folder that `scigent/workspace/access.py` exposes as the session's `artifact_dir`, under `artifacts_root/<user>/<session ancestry>`. It lives on disk keyed by session id, so it survives app restarts and session switches without any DB change.
- **Writer**: only the Qt pane writes. It writes through `CoreFacade.save_whiteboard`, with at most one save in flight per pane (section 5.4). The write is atomic (2.4).
- **Model access**: the file sits in the session folder, so the model could read it with its file tools. That is accepted, and nothing advertises it.
- **Restart**: when a session becomes active, the pane calls `load_whiteboard`. The persisted `pushed_seq` stops an unchanged board from being re-sent as new after a restart: the resumed Claude Code session already has it in its history. RealCore primes the feed when it loads a non-empty board (section 6), so a reseeded or kernel-loop call still sees the current board.
- **Fork**: a forked session does not inherit the board, because `scigent/sessions/fork.py` copies no artifact files. Same for delegated children: they have their own artifact dirs and never get a board view.
- **Share export and deletion**: `scigent/share/export.py` is unchanged; the board is not part of the HTML share. Sessions are archived, never deleted, and no code removes artifact dirs, so there is nothing to add.
- **Config**: no settings are added to `scigent/config.py`. The push interval and the render constants are module constants.

## 4. Feeding the session every 10 seconds

### 4.1 From the pane to the feed

1. The pane runs a 10 s `QTimer` (`PUSH_INTERVAL_MS = 10_000`). It runs while the pane has a session, whether or not the pane is visible.
2. On a tick, if `board.changed()` and no push is in flight, the pane does three things on the GUI thread: `snap = board.copy()`, then `board.pushed_seq = board.seq`, then schedules a save. It then runs `core.push_whiteboard(session_id, snap)` with `run_async`.
3. If the push fails, it restores `board.pushed_seq` to its old value, but only if it has not moved since. It logs the error; no toast.
4. The pane also pushes right before the user's message is sent (section 5.5), when the session switches away, and when the app quits.
5. `RealCore.push_whiteboard` renders `render.snapshot(board, since_seq=board.pushed_seq)` on the worker thread. `board` here is the copy, so its `pushed_seq` is the old value. It then calls `feed.offer(session_id, snapshot)`. Nothing else happens: **no turn is started**.

### 4.2 From the feed to the model

Two seams read the feed. Each new picture is delivered once on a provider that keeps history.

**A. Each model call (`scigent/kernel/agent.py`):**

- Add `("whiteboard", "_turn_board_blocks")` to `_API_STRUCTURED_OVERLAYS`, after `attachments`. `_compose_api_messages` already turns structured overlays into `[{"type": "text", ...}, *blocks]` on the turn's ask message. That is wire-only: the persisted `_messages` stay clean, as with attachments.
- In `__init__`, next to `_turn_resolved_attachment_blocks`, add `self._turn_board_blocks: list[dict[str, Any]] | None = None`.
- In `_run_conversation_inner`, where `self._turn_resolved_attachment_blocks = resolved_attachment_blocks` is set (about line 7069), also set `self._turn_board_blocks = None`.
- In `_call_llm`, normal mode, compute `resuming` and then, right before `composition = self._compose_api_messages()`:
  `self._turn_board_blocks = board_feed.blocks_for_send(self.session_id, resend=not resuming)`.
  `board_feed` is imported at module top as `from scigent.whiteboard import feed as board_feed`.
  In the resume-failure reseed retry in the same function, set `self._turn_board_blocks = board_feed.blocks_for_send(self.session_id, resend=True)` again before it recomposes.
- What this means for each provider:
  - **Claude Code, resumed** (the host's normal path): only a new picture is attached, once. The CLI keeps it in its own session history.
  - **Claude Code, seed or reseed send**, which carries no prior images: the current board is attached.
  - **Kernel-loop API providers**: they never resume, so every call carries the current board plus the last 40 events. They hold no history and the overlay is wire-only, so this is how they keep seeing the board.
- `_call_llm_text_only` is unchanged: it carries no new overlays.

**B. Between tool calls of a running Claude Code turn (`scigent/tools/mcp_server.py`).** The worker has no native tools; every tool call goes through the in-process `scigent_tools` MCP server. So a picture that arrives mid-turn rides on the next tool result.

- Add the helper below. It reuses the existing `_mcp_image_content` mapping.

  ```python
  def _attach_board_view(result: dict[str, Any], session_id: str | None) -> dict[str, Any]:
      """Append the session's not-yet-seen whiteboard view (text, then image) to an MCP tool result."""
  ```

  It does `blocks = board_feed.blocks_for_send(session_id, resend=False) if session_id else None`, then returns `result` unchanged when `blocks` is `None`, else `{**result, "content": [*result.get("content", []), *_mcp_image_content(blocks)]}`.
- Apply it in exactly two places in `_make_sdk_tool`, so each call is attached exactly once and to the caller's own session:
  1. In `_handler`'s resolver branch, return `_attach_board_view(await _run_in_dispatch_context(dc, _handler(args, **_bound_handler_kwargs(dc))), dc.session_id)`.
  2. In `_served`, attach when `dispatch_resolver is None`: `_attach_board_view(_attach_worker_advisory(await _handler(args, **kwargs)), authoritative_session_id)`. Otherwise keep the existing `_attach_worker_advisory(...)` as is.
- Batched sub-calls run the raw `_handler` with `_resolver=None`, so they are not attached; the `batch` tool's own result is not attached either. That is accepted.
- A child's call carries the child's session id, which has no board, so it never consumes the host's picture.

**C. The Claude Code provider must carry image blocks in the prompt (`scigent/model/providers/claude_code.py`, `worker_process.py`).** Today `_flatten_messages_to_prompt` drops image blocks.

- Add the function below. It returns the flattened text unchanged when the last message's `content` is a list with no `{"type": "image"}` blocks, or is a string. Otherwise it returns `[{"type": "text", "text": <flattened text>}, *<image blocks of messages[-1] in order>]`.

  ```python
  def _prompt_content(messages: list[dict[str, Any]]) -> str | list[dict[str, Any]]:
      """The worker prompt: the flattened conversation, plus the last message's image blocks when it has any."""
  ```

- One-shot path:
  - in `send`, use `prompt = _prompt_content(messages)`;
  - change `WorkerSession.run` and `_run_async` to take `prompt: str | list[dict[str, Any]]`;
  - in `_run_async`, keep `await client.query(prompt)` for a `str`; for a list use `await client.query(user_message_stream(str(uuid.uuid4()), prompt))`.
- Live path:
  - in `_send_live`, pass `_prompt_content(send_messages)` to `mgr.run_turn`;
  - in `worker_process.py`, widen these annotations from `str` to `str | list[dict[str, Any]]`: `user_message_stream(message_uuid, content)` (the `content` value goes into `"message": {"role": "user", "content": content}` unchanged), `LiveSession.turn`, `_write`, `_turn_locked` and `WorkerProcessManager.run_turn`.
  - Steers stay text.
- The other providers are unchanged: Anthropic already accepts list content with image blocks.

**D. How the model is told what the board is.** The wording lives only in `scigent/whiteboard/view.md` (2.5), and it rides inside each view's text block. The system prompt, the `scigent/prompts/` files, soul and the tool YAMLs do not change. That keeps the golden prompt digest (`tests/prompt_assembly/golden/index.json`, which the user is editing) unchanged.

## 5. Qt

New package `scigent/platforms/qt/whiteboard/`:

| File | Contents |
|---|---|
| `__init__.py` | One-sentence docstring. |
| `canvas.py` | `BoardCanvas(QWidget)`: the infinite canvas and its tools. |
| `toolbar.py` | `WhiteboardToolbar(QWidget)`. |
| `pane.py` | `WhiteboardPane(PaneFrame)`: session following, load, save and push. |

### 5.1 `BoardCanvas`

The view transform is `screen = (board - origin) * zoom`. `origin` is the board point at the widget's top-left, and `zoom` is clamped to `[0.1, 8.0]`. The view state is in memory only.

```python
class BoardCanvas(QWidget):
    boardChanged = Signal()
    selectionChanged = Signal()
    toolChanged = Signal(str)                 # "pen" | "select"
    def set_board(self, board: Board | None) -> None: ...     # None: blank and disabled; resets selection, fits
    def board(self) -> Board | None: ...
    def set_tool(self, tool: str) -> None: ...
    def tool(self) -> str: ...
    def selection(self) -> tuple[str, ...]: ...
    def set_pen(self, colour: str | None = None, width: str | None = None) -> None: ...   # board.set_pen + boardChanged
    def fit(self) -> None: ...                # zoom to board.bounds() with 24 px margin, zoom <= 1; empty: origin (0,0), zoom 1
    def clear_board(self) -> None: ...        # board.clear(), empties the selection, boardChanged
    def to_board(self, p: QPointF) -> Point: ...
    def to_screen(self, p: Point) -> QPointF: ...
```

**Painting**
- The background is `theme.palette().paper` (white) in both colour schemes, so ink colours mean the same thing as in the snapshot.
- Strokes are drawn in z-order with antialiased round-cap, round-join pens of width `WIDTHS[w] * zoom`, as cached `QPainterPath`s keyed by `(id, dx, dy)`.
- Each selected stroke also gets its `placed_hull()` drawn as a 1.5 px dashed accent line (`palette().accent`), with 3 px vertex dots. That shows the simplified polyline that hit-testing uses.

**Pen**
- Left-press starts a stroke. Each move appends the board point when it is at least 0.5 screen px from the previous one, and the in-progress stroke is painted live.
- Release calls `board.add_stroke(points, SIMPLIFY_PX / zoom)` and emits `boardChanged`. A press and release with no move gives a one-point dot.

**Select**
- Left-press runs `hit_test(board, p, HIT_PX / zoom)`.
  - On a hit without Shift: if the stroke is not already selected, the selection becomes just that stroke.
  - Shift+hit toggles that stroke in the selection.
  - A miss without Shift clears the selection.
- Dragging after a press on a selected stroke moves the whole selection live, as a visual offset. Release calls one `board.move(selection, dx, dy)` with the total in board units, and emits `boardChanged`.
- Delete or Backspace calls `board.delete(selection)`. Esc clears the selection and is accepted, so the chat view's Esc-to-stop does not fire.

**Pan and zoom**
- Pan with a middle-button drag, or Space held plus a left drag, in any tool.
- The wheel scrolls vertically, Shift+wheel horizontally. Ctrl+wheel zooms about the cursor by `1.0015 ** angleDelta.y()`.
- Home or the toolbar's Fit fits the board; Ctrl+0 sets zoom 1 and keeps the centre.
- There are no bounds anywhere.

**Keys** (with canvas focus): P for pen, V for select. The canvas takes `Qt.StrongFocus` and grabs focus on press.

**Cursors**: crosshair for the pen; arrow for select, or size-all over a selected stroke; closed hand while panning.

### 5.2 `WhiteboardToolbar`

A single row with `SHAPE.space_xs` spacing, built from `QToolButton`s with `chrome.set_variant(button, "flat")`:

`[Pen][Select] | 6 colour swatches | 3 widths | stretch | [Fit][Clear][×]`

- The tools, the colours and the widths are each an exclusive `QButtonGroup` of checkable buttons.
- Swatches are 14 px painted circles in the `COLOURS` hex, with the tooltip set to the colour name.
- Width buttons show dots of 3, 5 and 8 px in `palette().text`, with the tooltips "Thin", "Medium" and "Thick".
- The other tooltips are "Pen (P)", "Select (V)", "Fit (Home)", "Clear board" and "Close whiteboard".
- Clear asks first with `QMessageBox.question` ("Clear the whiteboard? This cannot be undone.").
- Object names: `whiteboardToolbar`, `whiteboardPen`, `whiteboardSelect`, `whiteboardColour_<name>`, `whiteboardWidth_<name>`, `whiteboardFit`, `whiteboardClear` and `whiteboardClose`.
- The toolbar mirrors the board's `pen_colour` and `pen_width` when a board is set.

### 5.3 `WhiteboardPane`

```python
PUSH_INTERVAL_MS = 10_000
SAVE_DEBOUNCE_MS = 1_000
class WhiteboardPane(PaneFrame):           # fill_role="window_base", rings=True; objectName "whiteboardPane"
    closeRequested = Signal()
    def __init__(self, core: CoreFacade, parent: QWidget | None = None) -> None: ...
    def set_session(self, session_id: str) -> None: ...
    def push_now(self) -> None: ...                                  # the tick body; public for tests
    def push_job(self, session_id: str) -> Callable[[], None] | None: ...   # see 5.5
    def flush(self) -> None: ...                                      # push if changed and save if dirty, both async
```

- **Attributes**: `toolbar`, `canvas`, `push_timer` (repeating `QTimer`, interval `PUSH_INTERVAL_MS`), `save_timer` (single-shot, `SAVE_DEBOUNCE_MS`), and `_boards: dict[str, Board]`, an in-memory cache per session.
- **`set_session(sid)`**:
  1. Call `flush()` for the outgoing session.
  2. If `sid` is in `_boards`, show it at once. Otherwise show a disabled blank canvas and `run_async(core.load_whiteboard, sid)`. When the result arrives, cache it and show it, but only if `sid` is still the pane's session.
  3. Start `push_timer` whenever the pane has a session. An empty `sid` gives a blank, disabled canvas and stops the timers.
- **Change handling**: `canvas.boardChanged` restarts `save_timer`. Its timeout saves `board.copy()` through `run_async(core.save_whiteboard, sid, copy)`.
  - At most one save is in flight. If the board changes during a save, the pane saves again when the save returns.
  - A failed save shows a toast-free inline error label in the pane ("Could not save the whiteboard: …"), and it stays dirty.
- **App quit**: `QApplication.instance().aboutToQuit` connects to `flush`. The io pool drains after `app.exec()`, so the queued save completes.
- **Toolbar wiring**: the toolbar's × emits `closeRequested`.

### 5.4 Where the pane lives

It lives inside `ChatView` (`scigent/platforms/qt/chat/view.py`), to the right of the chat:

- The existing children of `ChatView`'s root layout move into a new `self.chat_body = QWidget(self)`: the transcript and the `chatBottom` frame.
- The root layout then holds `self.whiteboard_split = QSplitter(Qt.Orientation.Horizontal)` with `[chat_body, whiteboard]`. Set it up like `shell/main_window.py`'s splitters: `setChildrenCollapsible(False)`, `setHandleWidth(SHAPE.pane_gutter)`, `setProperty("paneGutter", True)`, stretch factors `(1, 1)`.
- `self.whiteboard = WhiteboardPane(core, self)` has a minimum width of 240. It starts hidden unless `QSettings().value("whiteboard/open", False, bool)`.
- Splitter sizes are saved to `QSettings` key `whiteboard/sizes` on `splitterMoved` and restored when the pane is opened. The default is half and half.
- `ChatView.set_whiteboard_open(open: bool)` shows or hides the pane, stores `whiteboard/open`, and syncs the composer button with `composer.set_whiteboard_checked(open)`.
- `ChatView.set_session` also calls `self.whiteboard.set_session(session_id)`, whether or not the pane is open.
- Wiring: `composer.whiteboardToggled` connects to `set_whiteboard_open`; `whiteboard.closeRequested` calls `set_whiteboard_open(False)`.
- The chat column keeps its centring and cap inside `chat_body`.
- The `ChatView` module docstring gains one sentence about the pane.

### 5.5 Composer button (`scigent/platforms/qt/chat/composer.py`)

- `self.whiteboard_button = QToolButton(self)` with:
  - `objectName "whiteboardButton"`, `chrome.set_variant(..., "flat")`, `setCheckable(True)`;
  - text `"✎"` and tooltip / accessible name "Whiteboard";
  - `Qt.FocusPolicy.StrongFocus`.
- It goes into the action row right after `attach_button`: `[+][✎] accessories … action`.
- `whiteboardToggled = Signal(bool)` is emitted from the button's `toggled`. `set_whiteboard_checked(checked: bool)` sets the state with signals blocked.
- `before_send: Callable[[str], Callable[[], None] | None] | None = None` is a new attribute.
  - In `_dispatch`, on the GUI thread: `job = self.before_send(session_id) if self.before_send else None`.
  - When `job` is set, the `run_async` target becomes a local function that runs `job()` first, logging and ignoring any exception, and then the existing `fn(*args, **kwargs)`. So the latest strokes reach the feed before the message's turn composes its first call.
  - `ChatView` sets `composer.before_send = self.whiteboard.push_job`.
  - `push_job(sid)` returns `None` unless `sid` has a loaded board that `changed()`. If it has, it does the same GUI-thread bookkeeping as a tick (copy, then set `pushed_seq`, then schedule a save) and returns `lambda: core.push_whiteboard(sid, snap)`.
- The composer docstring's action-row description gains the button.

### 5.6 Theme

No new palette entries are added to `rendering/theme.py`. The canvas uses `palette().paper`, `.accent`, `.text` and `hairline()`. The buttons use the existing `flat` variant. The ink hexes live in `scigent/whiteboard/model.py`, so the canvas and the snapshot share them.

## 6. Core API (`scigent/platforms/qt/contracts.py`)

Add a `# whiteboard` section to `CoreFacade`. Import `Board` under `TYPE_CHECKING` only, from `scigent.whiteboard.model`.

```python
def load_whiteboard(self, session_id: str) -> Board:
    """The session's saved whiteboard (a new empty board when none is saved)."""
def save_whiteboard(self, session_id: str, board: Board) -> None:
    """Persist ``board`` (a copy the caller no longer mutates) as the session's whiteboard."""
def push_whiteboard(self, session_id: str, board: Board) -> None:
    """Hand the board's current picture and its events after ``board.pushed_seq`` to the session's next model call."""
```

`FACADE_METHODS` picks these up automatically, and `tests/qt/test_fake_core_contract.py` checks the parameter names and kinds.

**RealCore** (`scigent/platforms/qt/core/real_core.py`):
- `load_whiteboard`: `board = store.load_board(store.board_path(self._artifact_root(session_id)))`. If `board.strokes`, it calls `feed.prime(session_id, render.snapshot(board, since_seq=0))`. Then it returns `board`.
- `save_whiteboard`: `store.save_board(store.board_path(self._artifact_root(session_id)), board)`.
- `push_whiteboard`: `self._require_owned(session_id)`, then `feed.offer(session_id, render.snapshot(board, since_seq=board.pushed_seq))`.
- `OSError` is mapped to `CoreError(str(exc))`.

**FakeCore** (`scigent/platforms/qt/fake_core.py`):
- `self._whiteboards: dict[str, Board]` and `self.whiteboard_pushes: list[tuple[str, Board]]`, both under `self._lock`.
- `load_whiteboard` returns a copy of the stored board, or `Board.new()`.
- `save_whiteboard` stores a copy.
- `push_whiteboard` appends `(session_id, board.copy())`.
- All three call `self._log(...)` and raise `SessionNotFound` for an unknown session, like their neighbours.

## 7. Tests

Run everything with `python -m pytest <paths> -q -p no:cacheprovider -n auto` and `SCIGENT_HOME` set to an empty temp dir. No test calls a model.

**`tests/whiteboard/` (agent "core")**
- `test_model.py`:
  - ids `s1..` are never reused after delete or clear;
  - add, move, delete, clear and pen events with seq, t and box;
  - no-ops (an empty move, unknown ids, clearing an empty board, a pen change to the same values) record nothing;
  - `placed_*` and `bounds`; `changed()`; `copy()` independence;
  - a `to_dict`/`from_dict` round trip; `EVENT_KEEP` trimming; `ValueError` on version 2 or a missing key.
- `test_simplify.py`:
  - the research `__main__` square and circle at tol 5, 10 and 15 come out closed, with `max_deviation <= tol_used`;
  - a straight line gives 2 vertices; a one-point stroke stays one point;
  - parity: for 50 random-walk strokes (fixed seed), the port's vertices equal `research/whiteboard/stroke_simplify.py`'s. That test file may import the research module by path with `importlib.util.spec_from_file_location`; the product code never does.
- `test_hit.py`:
  - distance to a segment and to a polyline;
  - a hit within tolerance plus half the width, a miss outside it;
  - the nearest of two strokes wins, and the topmost wins a tie;
  - moved strokes are hit at their placed position;
  - a one-point dot.
- `test_render.py`:
  - an empty board gives `png == b""`;
  - one small square gives a 64 px object scale and a correct width and height;
  - a huge board's long side is `<= MAX_SIDE`;
  - the decoded PNG is RGB, with white corners and dark ink pixels along a drawn line;
  - the scale is capped at `MAX_SCALE`;
  - `events == board.events_after(since)`.
- `test_store.py`: a missing file gives a new board; a save/load round trip; a corrupt file is renamed aside and a new board returned; no temp file is left; the file is UTF-8 JSON with `version == 1`.
- `test_model_view.py`:
  - exact `format_event` lines for each kind, and `None` for pen;
  - `format_view` contains `$layout`/`$events` substituted and no leftover `$`;
  - the template text is read from `view.md`;
  - `view_blocks` puts text then image, and gives no image for an empty board.
- `test_feed.py`:
  - `offer` then `take` once, then `None`;
  - two offers merge their events, and the latest picture wins;
  - `prime` sets nothing pending and does not replace an existing `latest`;
  - `current` keeps the last 40 events;
  - `blocks_for_send(resend=True)` clears pending;
  - sessions are isolated;
  - thread safety under 8 threads offering and taking.
- `test_kernel_seam.py`:
  - `_API_STRUCTURED_OVERLAYS` contains `("whiteboard", "_turn_board_blocks")`;
  - with a stub agent (the pattern used in `tests/runtime/test_autonomy_wiring.py`), `_compose_api_messages` puts the board text and image blocks on the ask message after any attachments, and leaves the persisted message unchanged.
- `test_claude_code_prompt.py`:
  - `_prompt_content` returns a `str` when there are no images, and a `[text, image]` list when the last message has an image;
  - `user_message_stream(uuid, list)` yields the list as `message.content`;
  - the one-shot `_run_async` writes a list prompt through `user_message_stream`, using a fake `ClaudeSDKClient` as in `tests/provider/test_steer_oneshot.py`.
- `test_mcp_attach.py`:
  - `_attach_board_view` appends MCP text and image content when a view is pending, and is a no-op otherwise;
  - a second call gets nothing;
  - a tool built by `_make_sdk_tool` with `dispatch_resolver=None` attaches for `authoritative_session_id` (follow `tests/kernel/test_x1_mcp_seam.py`).

**`tests/qt/whiteboard/` (agent "qt")**
- `test_canvas.py`, using a `Board.new()` and qtbot mouse events:
  - a pen drag adds one stroke with a hull, and a click adds a dot;
  - a select click selects the nearest stroke, Shift+click adds, a miss clears;
  - a drag records exactly one move event with the right dx and dy at zoom 1 and at zoom 2;
  - Delete deletes; Esc clears the selection and is accepted;
  - Ctrl+wheel zooms about the cursor (the board point under the cursor stays put);
  - a middle drag pans;
  - `fit` with an empty board and with strokes.
- `test_toolbar.py`: colour and width buttons call `set_pen` and mirror the board; Clear confirms (monkeypatch `QMessageBox.question`); × emits `closeRequested`.
- `test_pane.py`, with `fake_core`:
  - `set_session` loads; `push_now` pushes only when `changed()` and sets `pushed_seq`;
  - a second `push_now` with no change pushes nothing;
  - the save debounce saves a copy, with one save in flight and a re-save when dirty;
  - a session switch flushes the old board and shows the new one;
  - a stale load result after a switch is ignored;
  - `push_job` returns `None` when unchanged, and a callable that pushes when changed.
- `test_chat_integration.py`:
  - the composer has `whiteboardButton` right after `attachButton`;
  - toggling it shows and hides the pane and stores `whiteboard/open`;
  - the pane's × unchecks the button;
  - `ChatView.set_session` reaches the pane;
  - sending a message after drawing calls `push_whiteboard` before `send_message` (the FakeCore `_log` order).
- `tests/qt/test_fake_core_contract.py` needs no change; it covers the three new methods through `FACADE_METHODS`.

## 8. File ownership for the two parallel build agents

Both agents work in the same tree at the same time. Neither commits, stages, stashes, checks out, resets or restores.

**Agent "core" owns:**
- `scigent/whiteboard/**` (new): `__init__.py`, `model.py`, `simplify.py`, `hit.py`, `render.py`, `store.py`, `model_view.py`, `view.md` and `feed.py`.
- `scigent/kernel/agent.py`: the four edits in 4.2.A only.
- `scigent/tools/mcp_server.py`: `_attach_board_view` and its two call sites (4.2.B).
- `scigent/model/providers/claude_code.py` and `scigent/model/providers/worker_process.py` (4.2.C).
- `tests/whiteboard/**` (new).
- It changes no config: nothing in `scigent/config.py`.

**Agent "qt" owns:**
- `scigent/platforms/qt/whiteboard/**` (new).
- `scigent/platforms/qt/chat/composer.py` and `scigent/platforms/qt/chat/view.py`.
- `scigent/platforms/qt/contracts.py`, `scigent/platforms/qt/core/real_core.py` and `scigent/platforms/qt/fake_core.py`. These hold the user's uncommitted work: **only add** the new section and methods, and touch none of the user's existing edits.
- `tests/qt/whiteboard/**` (new).
- It does not touch `rendering/theme.py`.

**The shared interface** is fixed by this document. The Qt side imports only these names:
- `scigent.whiteboard.model`: `Board`, `Stroke`, `Event`, `Point`, `Box`, `COLOURS`, `WIDTHS`;
- `scigent.whiteboard.hit`: `hit_test`, `HIT_PX`, `SIMPLIFY_PX`;
- `scigent.whiteboard.store`: `board_path`, `load_board`, `save_board`;
- `scigent.whiteboard.render`: `snapshot`;
- `scigent.whiteboard.feed`: `offer`, `prime`.

The signatures and the JSON schema are the ones in sections 1, 2.2, 2.3, 2.4, 2.6 and 6.

**Order inside the parallel run:**
- Agent "core" writes `model.py`, `simplify.py` and `hit.py` first, before anything else, so the Qt side can import them early. `store.py`, `render.py`, `model_view.py`, `view.md` and `feed.py` come next, then the seams.
- Agent "qt" codes against the signatures above from the start. When it needs to run tests before a module exists, it waits for the file to appear. It never creates or stubs anything under `scigent/whiteboard/`.
- Neither agent edits the other's files. A mismatch with this document is reported in that agent's result, not fixed across the boundary.

## 9. Decisions recorded

- **Pane placement**: the pane sits inside the chat view, to the right of the chat, in a splitter, so the user can type while drawing. It is not a main-window drawer.
- **Open state**: open or closed is one app-wide setting, not per session. Boards are always per session.
- **Ink colours**: they are fixed and the same in light and dark schemes. The canvas is always paper white, like the snapshot.
- **Pen events**: they are stored but not shown to the model, because `add` events carry the colour and width.
- **Moves**: a multi-selection drag is one `move` event that lists every id.
- **Delivery**: a picture is pushed only when the board changed (`seq > pushed_seq`). That check happens every 10 s, right before a user message is sent, on a session switch and at quit. Delivery is once per picture on resumed Claude Code sessions. Kernel-loop API providers get the current picture on every call, because they keep no history and the overlay is wire-only.
- **Mid-turn delivery**: during a Claude Code turn, a new picture rides on the next scigent tool result. Batched sub-calls and the `batch`, `request_tool` and `expand_tool_result` results are not used as carriers.
- **Restart**: after a restart, an unchanged board is not re-sent to a resumed session. It is primed for reseeds and API providers.
- **Corrupt `board.json`**: it is moved aside and a new board starts. The UI never blocks on it.
- **Not in this build**: board files are not part of share exports or forks. There is no undo, no rubber-band selection, no recolouring of existing strokes and no agent drawing.

## 10. Build notes (agent "core", 2026-12-31)

Small choices made while building, within the design above:

- `Stroke` and `Event` each have `to_dict` / `from_dict`; `Board` delegates to them. `Board.strokes` and `Board.events` default to empty lists.
- Event JSON omits keys that hold their defaults, except that a `move` always writes `dx` and `dy`. This matches the schema example.
- `from_dict` also rejects an unknown event kind, an unknown stroke or pen colour or width, and a stroke with no points. `store.load_board` moves any such file aside like a corrupt one.
- `Board.copy()` goes through the JSON form, so a copy is rounded to 0.1 and keeps the newest `EVENT_KEEP` events.
- `model_view` and `feed` import `Snapshot` for type checking only, so they import without Pillow.
- Event lines round half up (78.5 becomes 79), as in the examples in 2.5; Python's `round` would give 78.
- The image width and height round `bw * scale` to 6 decimals before `ceil`, so float noise cannot push a capped board 1 px past `MAX_SIDE`.
- `simplify` copies its input into a list of `(x, y)` tuples first, so JSON lists and tuples behave the same; the vertices are identical to the research module's (tested on 50 random strokes).
- A board view is attached to an MCP tool result whether or not the result is an error.
- Fixing the Claude Code prompt (4.2.C) also means a user's image attachments now reach the Claude Code worker; before, they were dropped there.
- **Qt build choices** (agent "qt", 2026-12-31):
  - The tool buttons read "Pen" and "Select"; the composer button keeps "✎".
  - `BoardCanvas` also has `zoom()`, `origin()` and `set_view(origin, zoom)`, used by tests and kept public because they are plain view state.
  - A board set while the canvas is hidden is fitted again once the canvas is shown and laid out, so a board loaded with the pane closed does not open at a wrong zoom.
  - A load that returns after the session switched away is dropped, not cached; switching back loads again.
  - A failed save is not retried on a timer. The board stays dirty and is saved on its next change, tick or flush.
  - `tests/qt/chat/test_composer_polish.py` now allows `whiteboardButton` among the composer's visible buttons.

## 11. Integration notes (2026-12-31)

The two halves needed no extra wiring: the Qt side imports only the names in section 8, and the core seams read the same `feed` module in the same process. The build follows this design; nothing below changes it.

- **End-to-end tests added.** `tests/whiteboard/test_kernel_e2e.py` runs the real `ScigentAgent._call_llm` on an attribute shell with a recording router. It checks that a push makes no model call, that a resumed call gets the picture and the event lines (`add s1`, `move s1 dx=0 dy=-60`) once and the next call gets nothing, that a later delete arrives alone, that a kernel-loop provider gets the current board on every call, and that the reseed after a failed resume sends the current board. `tests/qt/whiteboard/test_end_to_end.py` drives `ChatView` against FakeCore with synthetic mouse input: it draws, moves the stroke with the select tool, waits for the timed push, checks the rendered view text, waits for the save and reopens the board in a new `ChatView`.
- **The real app.** `python -m scigent.platforms.qt --fake-core` was run offscreen with a quit timer and test-only QSettings. The pane opened in the main window, drawing and moving worked, and the quit flush pushed the board and saved it with `pushed_seq == seq`.
- **The saved `pushed_seq` trails a push.** A push sets `pushed_seq` in memory and schedules a save, so the file catches up one debounce later, or at once on a flush. If the app dies in between, the restarted session re-sends that board once. That is harmless, so it was kept.
- **Quit order.** The quit flush queues its save on the io pool before `app.exec()` returns. A pool thread normally starts it at once, well before `core.shutdown()` runs, and `wait_for_pool` drains it afterwards. If the pool were so busy that the save started only after shutdown began, RealCore would refuse it (`_require_running`), and edits from the last debounce second would be lost. That window is small, so `app.py` and the pane were left as they are. Saving synchronously on `aboutToQuit` would close it if it ever matters.

## 12. Review fixes (2026-12-31)

These change behaviour described in earlier sections; where they disagree, this section wins.

- **Pen changes are not pushes.** `Board.changed()` is true only when an event other than `pen` follows `pushed_seq`. A colour or width click alone no longer sends the same picture again. The pen event still sits in the log and the board is still saved.
- **A late, older snapshot never replaces a newer picture.** Pushes can overlap (the 10 s timer push and the before-send push render on separate workers). `feed.offer` keeps `latest` when the offered snapshot has a lower `seq`. Its events were never delivered as text (each event belongs to exactly one push), so they are still merged into the unseen events and shown with the newer picture. That can cost one repeated picture in this rare race; losing the event text was judged worse. An older snapshot with no shown events is ignored.
- **Unseen and recent events are capped.** Both lists keep the newest `RECENT_EVENTS` (40), in seq order without repeats. The view counts what was cut, and `view.md` gains `older events not listed: $omitted` in the events header (always present, `0` when nothing was cut). A per-list floor stops a cut event from being added again and counted twice.
- **The in-memory event log is trimmed** to `EVENT_KEEP` on every recorded event, not only when saving.
- **Quit saves synchronously and does not push.** `aboutToQuit` now calls `WhiteboardPane.save_now`: it stops both timers and saves every dirty or in-flight board on the GUI thread, before `shutdown_core` runs. The quit push was dropped: the feed lives in this process and dies with it, so a push at quit only marked the changes as delivered when no model would ever see them. Unpushed changes now stay unpushed on disk, and the next launch pushes them once the board loads. A session switch still flushes (push and save) asynchronously, because the event loop keeps running.
- **Saves are ordered.** Every save gets a number from a counter. `_write` holds a lock while saving and skips a save older than the last one written, so a queued background save that starts after the quit save cannot overwrite it.
- **Comments.** The three section-banner comments added to `contracts.py`, `real_core.py` and `fake_core.py`, and an inert `# noqa: BLE001` in `composer.py` (BLE is not a selected ruff rule), were removed.

## 13. Eraser, undo and selection glow (2026-12-31)

These change behaviour described in earlier sections; where they disagree, this section wins. Undo is now in scope.

- **Hit tolerance** is `HIT_PX = 3` screen px past the ink edge: `hit_test` and the eraser use `HIT_PX / zoom` plus half the stroke width, measured to the stroke's drawn points (not its hull, which can sit up to `SIMPLIFY_PX` / draw-time zoom away from the ink).
- **Eraser** (toolbar button, key E; on the chat view E types into the composer like P and V). A press or drag removes every stroke whose drawn path lies within the tolerance of the drag path. `hit.hits_along` tests each drag segment against each segment of the drawn path, so a fast drag cannot skip a stroke. Touched strokes vanish at once; the board changes only on release, as one `delete` event and one undo step. Esc during the drag cancels it. The eraser's cursor is a pointing hand, the pen's a cross.
- **Undo and redo** (`scigent/whiteboard/history.py`, `History`): Ctrl+Z undoes; Ctrl+Shift+Z and Ctrl+Y redo; two toolbar buttons are enabled only when possible. Steps are add, move, delete (selection or eraser) and clear. A new step drops the redo stack. History is per session board, in memory only (the pane keeps one per session), and keeps 200 steps. Every undo or redo is applied as ordinary events, so the model's log stays truthful: undoing an add records `delete`, undoing a move records the inverse `move`, and undoing a delete or clear (or redoing an add) records the new `restore` event, which puts the same strokes back with their ids at their old z positions. `restore` carries `ids` and `box` (the union of their bounds), is shown to the model as `restore s1,s2 box=(x0,y0)-(x1,y1)`, and is explained once in `view.md`. Schema version stays 1; old files load unchanged. The selection drops ids that no longer exist. Undo and redo do nothing while a draw, erase or move gesture is under way.
- **Selection display**: the dashed simplified polyline and its vertex dots are gone. Each selected stroke's drawn path (with the live drag offset) is stroked again on top of the ink in `palette().accent` at alpha 0.45, 6 screen px wider than the ink.
- Clear still asks first, now "Clear the whiteboard? Undo brings it back." It is disabled while the board is empty.

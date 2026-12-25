# Rendering notes (owned by the rendering workstream)

The Qt UI ships without QtWebEngine (PySide6-Essentials only). This file records how each kind of
content is rendered in pure Qt, where a web engine would genuinely do better, and what ships instead.
The code in `rendering/` is the authority; the tests are in `tests/qt/rendering/`.

## Markdown pipeline (decision)

`markdown-it-py` (CommonMark + GFM tables and strikethrough, plus local plugins for task lists, GitHub
alerts and maths) → tokens → our own renderer emitting the **HTML subset QTextDocument supports**, with
inline palette colours → `QTextDocument.setHtml` → fenced code coloured in place with a cursor.

Why not `QTextDocument.setMarkdown(..., MarkdownDialectGitHub)` (md4c, the architect's starter)? It
parses GFM well, but gives no hook for:
- syntax-highlighting fenced code;
- alerts;
- maths;
- the link and HTML policy;
- image sizing.

Post-processing its document with cursors is fragile. I prototyped moving code blocks into padded
`QTextFrame`s with `QTextCursor.insertFrame(selection)`, and it left stray empty blocks and lost the
first block's format. A single renderer that owns every decision is simpler and fast enough:

- Measured on this Windows-on-ARM host, for a 20 KB mixed message (headings, paragraphs, a table, a
  15-line Python fence and a list per section) with **no repeated content and all caches cleared**:

  | Path | Best | Notes |
  |---|---|---|
  | `markdown_to_document(..., highlight="deferred")` | **~32 ms** | GUI-thread cost. Fences are lexed on a worker and coloured right after (`MarkdownDocument.codeHighlighted`) |
  | `markdown_to_document(...)` (default `highlight="sync"`) | ~53 ms | Adds ~20 ms of Pygments lexing for seven unique fences (4.4 KB of code) |
  | Streaming re-render of the same 20 KB with a new tail | ~31 ms | Unchanged paragraphs reuse their memoised inline parse, and unchanged fences their memoised spans |

  The test asserts that the best-of-7 deferred cold render stays under 50 ms, and guards the sync path
  at under 100 ms. Breakdown of a cold sync render: block parse ~8 ms, inline parse and HTML ~13 ms,
  `setHtml` ~10 ms, Pygments ~20 ms. A pure-Python parser can't go much lower: markdown-it-py alone is
  ~20 ms for 20 KB.
- How it got there (the first version took ~65 ms with a cache-friendly repeated test message):
  - **Code colours are no longer imported as HTML.** Hundreds of `<span style>` elements made Qt's CSS
    parser the biggest cost in `setHtml`, about 20 of 30 ms. Fences are now emitted as plain text, and
    the Pygments spans are applied with one `QTextCursor.mergeCharFormat` pass. Undo is disabled during
    that pass and the document is left unmodified. `markdown_to_html` still emits inline-styled spans
    for standalone HTML use.
  - **Inline parsing is lazy and memoised.** markdown-it's `inline` and `text_join` core rules are
    disabled. The renderer parses each paragraph, heading or cell when it reaches it, through an LRU
    keyed by its source text (2048 entries). It is bypassed when link reference definitions exist,
    because those make the parse depend on the whole document. Task-list and alert markers are
    stripped from the source before inline parsing, so a cached parse never carries them.
- `markdown-it-py` is already installed everywhere scigent is: `rich`, a core dependency, requires
  it. The `qt` extra should still declare it explicitly; that is a cross-owner request to packaging.
- `markdown-it-py` is already installed everywhere scigent is: `rich`, a core dependency, requires
  it. The `qt` extra should still declare it explicitly; that is a cross-owner request to packaging.

Details:

| Content | Pure-Qt rendering | Gap vs a web engine |
|---|---|---|
| Paragraphs, headings, emphasis, strikethrough, lists, `<hr>` | Qt HTML subset. Heading sizes are relative to the app font, through a default stylesheet built from the palette | No CSS layout. Line height and spacing are approximate |
| GFM tables | `<table border=1 border-collapse>` with a header tint and per-column alignment | No sticky header or horizontal scrolling inside a bubble. Very wide tables widen the document instead |
| Task lists | `<li class="checked/unchecked">`, which Qt turns into native checkbox list markers | Not clickable (read-only) |
| Fenced code | Plain text in a bordered single-cell table, coloured afterwards from Pygments spans (`code.code_char_spans`). The spans are memoised per (code, language, style). Styles are `default` (light) and `github-dark` (dark). `highlight="deferred"` lexes uncached fences on a worker; a newer render of the same document discards a stale result (per-document generation counter) | No copy button inside the box (the chat view adds one), and no line numbers |
| GitHub alerts `> [!NOTE]` … | Single-cell table with a coloured left rule, a tinted background and a title | — |
| Block quotes | Single-cell table with a grey left rule and muted text | — |
| Links | Rendered only if `links.resolve_link` allows them. Unsafe hrefs (`javascript:`, `data:`, paths outside the workspace) render as plain text. Clicks go through the same function | — |
| Raw HTML | **Not passed through.** A small set of inline tags with no attributes is kept (`br sub sup kbd b strong i em u s del ins code small big`). All other tags are dropped and their text kept | A browser would render arbitrary (sanitized) HTML, such as `<details>`, `<img width>` or aligned `<div>`s |
| Images | `MarkdownDocument` decodes images on a worker thread, through an optional `resource_loader(url)` (for example the core's `read_file`) or directly from local files. It scales them to the text width at the screen's DPR and lays out a placeholder until they arrive. SVG goes through QtSvg. `data:image/*` URLs are decoded | **Remote images are never fetched** and render as a link instead. This is deliberate (privacy, and no network from the renderer) |
| Streaming | `StreamingMarkdown` re-renders the whole accumulated text at most every `max(50 ms, 3 × last render)`, with `highlight="deferred"` by default. `repair_streaming_markdown` closes a dangling `**`, `` ` `` or `~~`, hides a half-typed link target or a trailing `$`, and leaves an open fence alone so it already shows as code. `finish()` renders the exact final text | A DOM can patch only the tail. Here the whole document is replaced, so the view must keep its own scroll anchoring |

Scheme override: when `dark=` disagrees with the live palette (a preview of the other scheme), the
document pins the theme's text and background colours on `<body>`. Otherwise the widget's palette
text would be unreadable on the scheme's fills. When `dark=` matches the palette, text follows the
widget palette as before.

Structure for consumers and tests: every table in a rendered document is stamped with
`table_kind(t)` ∈ {`table`, `code`, `quote`, `alert`}, plus `code_language(t)` for code. The headings
and their anchors are on `MarkdownDocument.markdown_headings`.

## Code highlighting (`code.py`)

- `highlight_code(code, language)` returns a `<pre>` with inline styles. It guesses the language only
  for short snippets when none is given. Fences in markdown never guess, because guessing is slow and
  unreliable.
- `PygmentsHighlighter(document, language=…|filename=…, dark=None)` is an **incremental**
  `QSyntaxHighlighter`:
  - It runs Pygments' `RegexLexer` state machine itself, so it can see the lexer's state stack at
    every line start.
  - It stores that stack as the block's `userState`, so Qt's normal propagation re-lexes only until
    the state converges.
  - Lexing always starts at a clean line start and runs over the rest of the text, so multi-line
    regexes (C `/* … */`) still match.
  - The test compares the result after 120 random edits with a fresh full pass, for Python and C.
  - Some lexers can't be driven this way: non-`RegexLexer`s, and `RegexLexer`s that override
    `get_tokens_unprocessed`. That second group includes **C and C++**, which post-process names, so
    the C half of the random-edit test exercises this path. These lexers fall back to one
    whole-document lex per revision. Any other block whose spans changed (for example text after a
    newly opened `/*`) is re-highlighted on the next event-loop turn; unchanged blocks are not touched.
    An earlier version only scheduled a full `rehighlight()` 150 ms later, which left stale colours
    for that long and failed the test.
  - It follows the light/dark scheme live.
  - Documents over `max_chars` (default 1 MB) stay plain. The first highlighting pass is about twice
    the cost of a plain Pygments lex (about 270 ms for a 50 KB Python file on this host), and it runs
    on the GUI thread.

## SVG, PDF, images (`media.py`)

| Content | Pure-Qt approach | Known gap vs a web engine |
|---|---|---|
| SVG | `QSvgRenderer` (SVG Tiny 1.2 plus common extensions) → `QImage` at the device pixel ratio, optionally letterboxed | No CSS stylesheets, filters, `foreignObject` or scripting. Matplotlib and most figure SVGs render fine; complex D3/Inkscape output may lose effects. **Fallback:** the file viewer can show the PNG sibling when one exists |
| PDF | pypdfium2 page → `QImage` at any scale. An LRU page cache (~192 MB) and a document cache. Every pdfium call is serialised by one lock because pdfium is not thread-safe. Documents are read into memory, so no file handle blocks report re-renders on Windows. Also provides `pdf_page_sizes` (layout before render) and `pdf_page_text` (search and copy) | No selectable text overlay yet. Search can use `pdf_page_text`, but highlights need the viewer to map character boxes |
| Raster images | `QImageReader` with EXIF auto-rotation, downscaling during decode (`image_from_file(max_size)`) and `scaled_for_display` (DPR-aware) | Animated GIF/WebP show the first frame only (use `QMovie` in a viewer if needed) |

## Where a web engine would genuinely be better (honest argument)

1. **LaTeX maths.** KaTeX or MathJax produce publication-quality typesetting: stacked fractions,
   matrices, big operators with limits, alignment environments, correct spacing. Qt rich text cannot
   stack or align. What ships (`texmath.py`):
   - (a) If matplotlib is importable, matplotlib *mathtext* rasterises the formula at the screen DPR in
     the palette's text colour, and it is embedded as a document image. mathtext covers a large TeX
     subset, but not environments like `aligned`/`pmatrix`.
   - (b) Otherwise, or when mathtext cannot parse a formula, a Unicode translator handles Greek
     letters, operators, relations, arrows, ℝ/𝒞 alphabets, accents, `\frac`→`a⁄b`, `\sqrt`→`√‾`,
     `^`/`_`→`<sup>`/`<sub>`, `\text`, and `\left`/`\right` dropped. Matrices and cases are
     linearised. Unknown commands stay visible as `\name`, so nothing is silently lost.

   **matplotlib is not in the Qt dependency set.** It is a dev extra, and it is not installed in this
   environment, so tier (b) is what users see unless packaging adds it. Inline `$…$` follows
   Pandoc's rules, so `$5 and $10` stays text.
2. **Interactive graphs.** A browser library (e.g. cytoscape) gives pan, zoom, layout algorithms and
   hit-testing for free. Pure Qt needs a hand-written `QGraphicsView` scene with a layout algorithm:
   the ledger graph (`workspace/ledger.py`) is exactly that. The delegation fan-out tree is a
   `QTreeView`, which is the honest and accessible representation of a tree.
3. **Complex HTML reports and the memo HTML artifact.** The memo artifact and report HTML are built for
   a browser: full CSS, embedded viewers, sometimes JS. QTextDocument would render them badly.
   Instead:
   - the memo is shown from its **markdown** source (rendered here);
   - reports are shown as their **PDF** rendition (pypdfium2);
   - "Open in browser" hands any `.html` file to the system browser through `QDesktopServices`, which
     is the viewer's job.
4. **Arbitrary HTML in markdown** (`<details>`, attributes, inline CSS). It is dropped to a safe text
   subset; see the table above.
   The **share export** is the opposite direction and needs no engine here: "Export Share…"
   (`share_export.py` → `CoreFacade.export_share` → `scigent.share.render`) writes ONE static HTML file
   (inline CSS, strict CSP, no script; folded ledger groups are `<details>`) for the reader's own
   browser. The desktop never renders it.
5. **Very long transcripts.** Browsers virtualise. Here each message is its own `QTextDocument`, and
   the chat view must virtualise or lazy-render by itself. The rendering layer keeps a single message
   cheap (< 50 ms for 20 KB; streaming throttled).

## Not exercised here

- Only the Windows 11 `windows11` style and the offscreen platform have been run; macOS and Linux
  styles have not. Fonts are chosen from a fallback list (`theme.MONO_FAMILIES`, `MATH_FAMILIES`),
  and the Linux/macOS picks are unverified.
- The matplotlib mathtext tier is not installed in the dev env, so its code path is untested here.
- Live switching between light and dark is wired through `styleHints().colorSchemeChanged`. Tests
  drive it with `dark=` overrides, not a real OS scheme change.

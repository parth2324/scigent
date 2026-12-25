# 04 Addressable code graph

Status: plan only. Nothing here exists in the code yet. Every "current state" claim below cites the
file it was read from (2026-12-23 tree, `minimal_harness` at `7385d94` plus uncommitted UI work).

## 1. Goal

Give the code-dev persona a **deterministic, addressable** view of a codebase:

- Every file, class, function, method and per-file global region has a **stable, path-based id**
  (`pkg/mod.py::Class::method`, `pkg/mod.py::@global`).
- The model opens a node by id and gets its **exact current body**. That body comes from the
  buffer, not from disk, so unflushed writes are visible.
- Navigation runs only through stable ids and fixed relation names: children, parent, callers,
  callees, importers. Each answer is a capped, tree-formatted list. The model never supplies a
  free-form query. The one exception is an optional name lookup.
- The same ids address **edits into the buffer**. An edit targets a region by id, so line shifts
  from other writers cannot misdirect it.
- The graph is **benchmark arm C**. Arm A is default tools; arm B is query-style graph tools such
  as Graphify; there is also an optional search-only arm. The tools must therefore also run as a
  standalone stdio MCP server that a plain `claude -p --mcp-config` run can load.

Non-goals:
- semantic or embedding search (the research and X2 rule it out);
- LLM-generated summaries;
- Cypher or natural-language queries;
- PreToolUse hooks that force graph use before grep. The research report's ablations argue against
  each of these.

## 2. Current state in the code (where it plugs in, what must change)

| Concern | Today | Evidence |
|---|---|---|
| Code structure tool | `analyze_code` gives an ast-based per-file outline (imports, top-level classes and functions, line numbers, branch counts). It has no ids, no edges and no bodies. It is **hidden from every session**: `DEVELOPER_ONLY_TOOLS = {"analyze_code"}`, filtered unconditionally. Its manifest still says `mcp_server: infra` (a dead field, T3). | `scigent/bio_tools/code/analyzer.py`, `scigent/tools/_bundled/analyze_code.yaml`, `scigent/skills/exposure.py:53,75` |
| Tool exposure seam | Registry tools reach the worker through the one in-process SDK server `scigent_tools`, built by `build_bio_mcp_server`. That server is built in `_build_mcp_servers` and attached in `WorkerSession` (`options.mcp_servers = _build_mcp_servers(...)`). Tools are `@bio_tool` functions with a YAML manifest, which is the single source of truth for metadata. | `scigent/bio_tools/mcp_server.py:45,1106`, `scigent/model/providers/claude_code.py:532,1907`, `scigent/bio_tools/wrap.py:151` |
| Per-call identity | `DispatchContext(session_id, active_agent_id, tool_use_id, allowed_tools)` is resolved on every `tools/call` from `_meta["claudecode/toolUseId"]` (spike S1). It has **no active-directory field**. | `scigent/bio_tools/dispatch_binding.py:44` |
| Worker cwd | `ClaudeAgentOptions(cwd=workdir or ".")`; `workdir` comes from `extra["cwd"]` or `_default_workdir`. `setting_sources=["project"]`, `plugins=[]`, `strict_mcp_config=True`. | `claude_code.py:223,236-238,705,826` |
| Kernel read builtins | `build_read_tools(None, ...)`: **no persona gets a relative-read anchor** (SOFT-2139). Relative paths are rejected, and Glob/Grep demand an absolute scope. That is the opposite of the "active directory like a cwd" decision. | `scigent/tools/builtins/read_tools.py:72-97,926-945`, `scigent/kernel/agent.py:1621,1644` |
| Write policy | `WritePolicy.check_write` uses a realpath allowlist (artifact dir plus skills roots) and a denylist of the live `scigent/` package. A code-dev persona editing a user repo needs a new root. That belongs to the persona and active-directory section, but graph edits go through the same check. | `scigent/kernel/fs_policy.py` |
| Parsers available | stdlib `ast` only. `tree_sitter`, `graphify` and `pyright` are **not** dependencies and are not installed. `jedi 0.20.0` is in the system Python but is not a project dependency. `graphify` is not on PATH. | `pyproject.toml` (no hits); local `find_spec` check |
| Claude Code LSP | Our worker passes `plugins=[]` and `setting_sources=["project"]`, so the CLI's LSP plugin route (pyright plugin) is **off** in scigent workers today. | `claude_code.py:236-237` |
| Tool caps | A per-tool `max_result_size_chars` manifest field and `execute_and_stub` already cap tool results. | `scigent/tools/format.py:51-53`, `mcp_server.py:238` |

What must change, in order of dependency:
1. A new package, `scigent/codegraph/`. It is new code only and touches no existing module.
2. New manifests and impls for the graph tools, exposed only through the code-dev persona's
   `tool_scope`/`tool_reachable`. They must not go into `DEVELOPER_ONLY_TOOLS`.
3. `DispatchContext` gains `active_dir`, owned by the active-directory section. The graph tools read
   it; they never read the process cwd.
4. A standalone stdio MCP entry point for benchmark arms.
5. `analyze_code` is retired once `code_open` on a file covers the outline (owner confirmation, §9 Q5).

## 3. Detailed design

### 3.1 Node ids (the address grammar)

```
id        := dir_id | file_id | sym_id | global_id | ext_id
dir_id    := relpath "/"                      e.g.  scigent/kernel/
file_id   := relpath                          e.g.  scigent/kernel/agent.py
global_id := file_id "::@global"              e.g.  scigent/kernel/agent.py::@global
sym_id    := file_id ("::" name ["#" n])+     e.g.  scigent/kernel/agent.py::Agent::run
                                                    pkg/m.py::outer::inner      (nested def)
                                                    pkg/m.py::C::prop#2         (2nd def of same name in scope)
ext_id    := "ext:" dotted                    e.g.  ext:numpy.linalg   (not openable; edge target only)
```

- **Canonical form:**
  - `relpath` is POSIX, relative to the **graph root** (§3.6) and lexically normalized.
  - Case is preserved. On Windows, ids are compared case-insensitively on the path part, because
    NTFS is case-insensitive. The canonical spelling is whatever the filesystem reports.
- **Duplicates:** a scope can define the same name twice, for example a `@property` getter and its
  setter, an `if/else` def, or an overload. The second and later definitions get `#2`, `#3` and so
  on, in source order. The first carries no suffix, so the common case stays clean. This is the one
  place where an id can shift: deleting the first of two same-named defs renumbers the second.
  Section 3.8's alias table covers that case.
- **`@global` cannot collide** with a Python identifier. It names the file's module-level region:
  every statement not inside a top-level `def`/`class`.
- **Caller-relative spelling (cwd semantics, ".." allowed):**
  - Tools *accept* an id relative to the caller's active directory, or one that is
    graph-root-relative with a leading `//`. `../util/io.py::read` works like Linux.
  - Tools *render* ids relative to the caller's active directory, using `../` when the target is
    outside it.
  - Internally, everything uses the canonical root-relative id. One function,
    `ids.to_canonical(raw, active_dir, root)`, does the conversion, and one function,
    `ids.render(canon, active_dir, root)`, does the reverse.
- **Absolute paths** are accepted as input too, which helps with pasted tracebacks.
  `file.py:123` (path plus line) is accepted by `code_open` only. It resolves to the innermost node
  containing that line, and the response names the resolved id. This is the bridge from tracebacks
  and grep hits to ids.

### 3.2 Node kinds, regions and edges

```python
class Kind(StrEnum):
    DIR = "dir"; FILE = "file"; GLOBAL = "global"
    CLASS = "class"; FUNCTION = "function"; METHOD = "method"; NESTED = "nested"   # nested def/class inside a function
    EXTERNAL = "external"

@dataclass(frozen=True, slots=True)
class Node:
    id: str                    # canonical
    kind: Kind
    name: str                  # last segment without #n
    region: str | None         # owning buffer region id (== id for region nodes; parent region for NESTED; None for DIR/FILE/EXTERNAL)
    span: tuple[int, int]      # 1-based inclusive line span in the CURRENT buffer view of the file (derived, never an address)
    sig: str                   # one-line signature: "def run(self, prompt: str) -> Result" / "class Agent(Base)"
    doc1: str                  # first docstring line, trimmed (for outlines)
    flags: frozenset[str]      # {"async","decorated","property","syntax_error","detached",...}
    gen: str                   # 8-hex content hash of the region text (optimistic-concurrency token)

class Rel(StrEnum):
    CONTAINS = "contains"      # dir->file, file->global/class/function, class->method, fn->nested
    IMPORTS = "imports"        # file -> file | ext   (attr: imported names, line)
    CALLS = "calls"            # node -> node          (attr: confidence, call-site lines)
    INHERITS = "inherits"      # class -> class | ext
    USES = "uses"              # node -> module-level name / class attr def-use (best effort, exact only)

@dataclass(frozen=True, slots=True)
class Edge:
    src: str; dst: str; rel: Rel
    conf: Literal["exact", "inferred"]   # see 3.4
    lines: tuple[int, ...]               # call/import sites, relative to src's region (rendered as file lines)
```

**Regions and nodes are not the same thing.** The buffer stores code by region, and the graph
defines that partition. A file splits into an ordered list of **disjoint** regions whose
concatenation, including the recorded gaps, is the file:

| Region | Contains |
|---|---|
| `@global` | All module-level statements outside top-level defs and classes. It may be non-contiguous; it is stored as an ordered list of chunks with their positions between other regions. |
| top-level `def` | The whole function, including decorators and directly attached leading comments. |
| `class` | The class header, docstring and class-body statements that are not methods. Like `@global`, it may be chunked. |
| method | The whole method, including decorators and attached comments. |

Nested defs and classes inside a function are **nodes but not regions**. They live inside their
enclosing function's region. Opening them by id returns the exact slice. Editing them by id
rewrites that slice inside the parent region, under the parent's lock (§3.8).

This partition is the one interface the buffer section needs from this section (§5, `segment()`).
The buffer trims whitespace, so each region records `lead_blank` (blank lines before it) and
`indent` (its column). That lets a flush of an unedited region reproduce the original bytes
exactly. The buffer section owns that rule, and the data comes from `segment()`.

### 3.3 Construction

**Enumeration.** Under the graph root:
- Use `git ls-files -co --exclude-standard` when the root is inside a git work tree. That gives
  `.gitignore` semantics for free, and it runs through the Bash daemon so it pays no
  process-launch cost (§5).
- Otherwise walk the tree with fixed excludes: `.git`, `.venv`, `venv`, `node_modules`,
  `__pycache__`, `dist`, `build`, `.mypy_cache`, `.pytest_cache`, `.tox`.
- Skip files over 2 MB (configurable) and files that fail UTF-8 decoding. They become
  `FILE` nodes flagged `unparsed`.

**Python (phase 1; stdlib `ast`, no dependencies).**
- `segment(text) -> list[RegionSpan]`: `ast.parse` gives the top-level `body` with `lineno` and
  `end_lineno`. Decorators widen the start to `decorator_list[0].lineno`. Contiguous comment lines
  directly above a def attach to it; a blank line breaks the attachment. Class bodies split the
  same way into methods and class-body chunks.
- `extract(region_text, ctx) -> RegionFacts` collects the following for each region:
  - **defs:** nested defs, with name, kind, relative span, signature and first docstring line;
  - **imports:** `Import`/`ImportFrom`, with level, module, names and aliases;
  - **call sites:** the callee expression shape (`Name`, `Attribute` chain, `self.x`, `cls.x`,
    `super().x`) and the line;
  - **base-class expressions;**
  - **loads of module-level names** (for USES);
  - **local bindings:** which names in a function shadow globals.
- Signatures come from `ast.unparse(args)` and the `returns` annotation, truncated to 160 characters.

**Fallback segmenter for syntax errors.** This matters, because a mid-edit file can be invalid.
- An indentation scanner finds column-0 `def`/`async def`/`class`/`@` lines, tracking string and
  bracket state with `tokenize`, which tolerates most errors.
- It also finds column-`k` method lines inside a class.
- The regions it yields are marked `syntax_error`. They are openable and editable, but they get no
  outgoing edges.
- Tree-sitter-python, which is error-tolerant, replaces this scanner in phase 2 if the scanner
  proves weak.

**Other languages (phase 2).**
- Use `tree-sitter` plus `tree-sitter-language-pack` as an optional dependency group,
  `codegraph-ts`.
- Each language adapter implements the same three functions, `segment`, `extract` and
  `module_key`, driven by per-language query files (`queries/<lang>.scm`) that capture definitions,
  imports and calls. The design mirrors Graphify's and LocAgent's extractors, but it is our own
  code. Graphify's extractors are reference material, not a dependency (§7).
- Non-Python languages get `contains`/`imports`/`calls` edges at `inferred` confidence unless the
  resolution is lexically certain.

### 3.4 Resolution (deterministic, two confidence levels)

The **module map** is built once per root and updated when files are added or removed:
- Find source roots: the graph root itself, `src/` if present, and package paths from
  `pyproject.toml` (`[tool.setuptools] packages`, `[tool.hatch]` and similar), read with `tomllib`.
- Map dotted module names to `file_id`, with `__init__.py` standing for the package.
- Relative imports resolve from the importing file's package.
- Anything unmapped becomes `ext:<dotted>`.

**Per-file binding table.** It maps a module-level name to its target: a local def, an imported
node, an imported module or `ext`. It follows `from x import y` re-export chains through
`__init__.py` up to 5 hops, with a cycle guard. Star-imports are resolved against the target's
`__all__` if it is a literal; otherwise they are marked unresolved.

**Call resolution.** The first matching rule wins:

| # | Call shape | Target | conf |
|---|---|---|---|
| 1 | `f()`, where `f` is bound in an enclosing function scope (nested def) | that nested node | exact |
| 2 | `f()`, where `f` is module-bound (def, class or import) | its binding target; a class `C()` targets `C` and also `C::__init__` if present | exact |
| 3 | `mod.f()` / `pkg.mod.f()` through an imported module binding | the def in that module | exact |
| 4 | `self.m()` / `cls.m()` / `super().m()` inside class `C` | `m` along C's MRO, using in-repo bases only | exact |
| 5 | `C.m()` with `C` bound to a class | `C::m` along its MRO | exact |
| 6 | `x.m()` with an unknown receiver, where exactly one in-root def is named `m` (method or function) | that def | **inferred** |
| 7 | anything else (ambiguous `x.m()`, `getattr`, decorator-wrapped dynamic dispatch) | no edge; counted in the node's `unresolved` tally, which `callees` reports as "+k unresolved call sites" | none |

**Inheritance** resolves the same way as rules 2-3, applied to base-class expressions.

**USES (def-use)** is exact only. It records a load of a module-level name bound in this or an
imported module, and a `self.attr` read where `attr` is assigned in the class region. It is cheap
and useful for "who reads this constant/config key". It is not shown by default; it appears only
under `code_rel(..., rel="uses"|"used_by")`.

**Determinism.** Every collection is sorted by canonical id before output. Ties never depend on
dict or iteration order. The same buffer state always gives byte-identical tool output. A unit
test pins this by building twice and also building with a shuffled file order.

### 3.5 Incremental update from the buffer

The graph reads text **only through the buffer's view**. The buffer returns the current text: the
buffered version if there is one, otherwise disk. Writes therefore show up in the graph before they
are flushed (read-your-writes).

```
GraphService.on_region_written(file_id, region_id, new_text, buffer_gen)   # called synchronously by the buffer after a write commits
GraphService.on_file_changed(file_id)                                       # disk-side change (Bash, git, external editor)
GraphService.on_file_added / on_file_removed(file_id)
```

**Region write (the hot path; target under 5 ms for a typical function).**
1. Re-extract only that region. Dedent the text, then run `ast.parse`. If the parse fails, mark the
   region `syntax_error` and drop its outgoing edges. The partition stays valid because the buffer
   owns region boundaries.
2. If the region's **defined-name set** is unchanged (the common case: a body edit), replace its
   facts and outgoing edges and stop. Callers of this node are unaffected.
3. If names were added, removed or renamed:
   - update `defs_by_name`;
   - re-resolve every call site in the `unresolved_by_name[name]` and `resolved_to[old_id]`
     indexes, both of which are maintained;
   - if the region is `@global`, or a top-level def or class, re-resolve the binding tables of this
     file's importers using the `importers` index.

   The work is proportional to the affected names, not to the repository.
4. If a write splits or merges regions (for example, a new top-level def inserted inside
   `@global` text), the buffer calls `segment()` on the file and then `on_file_changed`.
5. Spans are recomputed per file in O(number of regions) from region line counts in buffer order.
   Line numbers are presentation only and are never stored in edges as addresses. Edge `lines` are
   region-relative.

**Disk-side changes.** Bash and other out-of-buffer operations are opaque (user decision), so the
graph cannot know what they touched:
- After each Bash-daemon command completes, the Bash daemon calls `GraphService.sweep()`, debounced
  to 250 ms. `sweep()` stats every enumerated file and compares `(mtime_ns, size)`; a mismatch
  triggers `on_file_changed`.
- When the root is a git work tree, `sweep()` also runs `git status --porcelain -z` through the
  Bash daemon to catch added and deleted files.
- Before serving `code_open`, the graph stat-checks that one file (a lazy guard).
- Planned cost: about 30-80 ms per sweep for about 3k files on Windows. To be measured (§6).

**Snapshot isolation.** Each `FileRecord` holds the file's nodes, out-edges and facts, and is
immutable. An update builds a new record and swaps it in under a short per-root write lock. The
global indexes (`callers`, `importers`, `defs_by_name`) are persistent dicts that are copied on
write per touched key. Readers take a reference to the current `GraphSnapshot` and never block on
writers. This matches the reader-daemon model: many concurrent readers and serialized updates.

**Cold build.**
- The graph is built lazily on the first graph-tool call for a root. The reactive-autoscaling rule
  forbids pre-emptive work.
- The first call waits up to 10 s. If the build has not finished, the call returns what it has,
  marked `partial: building (n/N files)`.
- Builds are parallel across a thread pool. `ast.parse` holds the GIL, so a process pool is the
  fallback if measurements demand it (§6).
- **Optional derived cache:** a per-root SQLite or pickle of `FileRecord`s keyed by
  `(relpath, mtime_ns, size, sha1)` under `SCIGENT_HOME/cache/codegraph/<root-hash>`. It is a
  rebuildable cache, not a journal, so it does not conflict with the no-journal decision; it is
  never a source of truth. Phase 2, and only if cold build exceeds 3 s on the scigent repository.

### 3.6 Graph root and the active directory

- **One graph per daemon root.** The daemon section decides when an active directory gets
  daemons; a nested active directory shares the ancestor's daemons. The graph root is that daemon
  root, so a child whose active directory is a subdirectory shares the parent's graph. No new
  index is built when a child is spawned, which matches the "reactive only" decision.
- **Ids are canonical against the graph root** and rendered relative to each caller's own active
  directory (§3.1). Two agents in `root/` and `root/pkg/` therefore see different spellings of the
  same node, and both spellings resolve to the same canonical id.
- **".." beyond the graph root (cwd, not jail).**
  - `code_open` on a path outside the root parses that one file on demand. Its nodes are marked
    `detached`, cached per caller root and invalidated by mtime.
  - Structural queries on detached nodes (`callers`, `importers`) answer within the detached
    file only, and say so: "scope: this file only; outside graph root <root>".
  - Callers and importers are always scoped to the graph root, and every answer carries a
    `scope:` header.
- **Permissions.**
  - Graph reads are a read category for the broker and are auto-allowed in every autonomy mode,
    including mode 0. The broker policy table (throttling plan D.2 step 2) needs one row for the
    `code_read` category.
  - Graph edits are a write category and follow the broker's write row: in mode 0 and mode 1 each
    one asks (mode 1 asks unless it is inside an approved plan).
  - Reads honour the persona's `deny_paths` (`read_tools._DenyList`), the same trie reused through
    a small adapter. Edits pass `WritePolicy.check_write` on the target file before any buffer write.

### 3.7 Model-facing tool surface (read)

Three read tools keep the idle schema cost low; the research notes about 1.8k tokens per turn for
an idle MCP schema set. Every argument is an id, an enum or an integer. The only free text is the
optional `name` in `code_find`.

```
code_open(id: str, view: "auto"|"body"|"outline"|"signature" = "auto", max_lines: int = 400) -> str
code_rel(id: str, rel: "children"|"parent"|"callers"|"callees"|"importers"|"imports"
                         |"bases"|"subclasses"|"uses"|"used_by",
         depth: int = 1 (1..3), page: int = 0) -> str
code_find(name: str, kind: "any"|"file"|"class"|"function"|"method" = "any", page: int = 0) -> str   # optional arm feature
```

**`code_open` semantics:**
- `auto` gives a symbol's exact body with original indentation. Lines are numbered with **file**
  line numbers from the buffer view, so they line up with tracebacks.
- A file gives its outline (one line per node: signature plus first docstring line) together with
  the `@global` region body if it is 60 lines or fewer.
- A directory gives a depth-2 tree of files and their top-level symbols.
- `body` on a file returns the whole file, capped.
- Bodies over `max_lines` are cut with `… N more lines; open a child id or pass max_lines` and the
  list of child ids. No body is silently elided.

The response header names the node, its kind, file lines, region, `gen` and `scope`:

```
scigent/kernel/agent.py::Agent::run   method   L812-L901   gen=3fa9c2e1   (buffered, unflushed)
async def run(self, prompt: str, *, extra: dict | None = None) -> RunResult
 812 |     async def run(self, prompt, *, extra=None):
 ...
```

**`code_rel` output** is a tree, a format LocAgent found to beat JSON, DOT and rows. Results are
grouped by file, show the call-site line and confidence, are sorted deterministically, and are
capped at 40 entries per page with a "+N more (page=1)" footer:

```
callers of ../kernel/agent.py::Agent::run  (depth 1, scope: graph root ., 7 exact, 1 inferred)
├─ scigent/session_host/host.py
│  ├─ ::SessionHost::_drive_turn            L311
│  └─ ::SessionHost::replay                 L540
└─ scigent/delegation/spawn.py
   └─ ::_run_child  [inferred: unique name]  L2210
+ 2 unresolved dynamic call sites in repo reference ".run"
```

- `depth` 2-3 expands one level per indent. It is capped by entries, not by hops.
- The upstream directions (`callers`, `parent`, `importers`) are listed first in the schema
  description, because GraphScent and LocAgent found upstream signals the useful ones. The
  description does **not** tell the model to prefer the graph over grep.
- Ambiguity and no-match are explicit:
  - `no node with id X; nearest: …` gives up to 5 ids by longest common prefix, then edit distance.
  - `id X was renamed to Y at gen …` comes from the alias table.

**`code_find` ranking** is deterministic and has no BM25 state:
1. exact name match;
2. exact qualified-suffix match (`Agent::run`, `agent.run`);
3. case-insensitive name match;
4. subtoken match (snake/camel split, all query subtokens present).

Ties sort by path distance from the caller's active directory, then by canonical id. It returns
at most 20 results. Whether to include tier 4 is open question Q3.

**Caps.**
- Each tool's manifest sets `max_result_size_chars` (about 24k) as a backstop.
- The renderer enforces its own line and entry caps first, so `execute_and_stub` truncation never
  cuts mid-tree.
- Manifests are `volatile: true`, because results depend on buffer generation and must never be
  served from the tool cache.

### 3.8 Edits addressed by node id (into the buffer)

The edit tools are thin wrappers. They resolve ids with the graph, then call the buffer section's
write API. The buffer owns region locks, flush-ASAP and anchor movement.

```
code_replace(id: str, text: str, expect_gen: str | None = None) -> str
    # replace the node's whole text (region, or nested slice). Header line may change (rename).
code_edit(id: str, old: str, new: str, expect_gen: str | None = None, all: bool = False) -> str
    # string replace scoped to the node's text; `old` must be unique within the node (not the file)
code_insert(anchor_id: str, where: "before"|"after"|"end_of", text: str) -> str
    # new region(s) relative to an existing node; "end_of" a class/file appends a method/def
code_delete(id: str, expect_gen: str | None = None) -> str
```

**Resolution.** `graph.resolve(id) -> RegionRef(file_id, region_id, slice: tuple[int,int] | None, gen)`.
`slice` is set only for nested nodes; it is the character offsets inside the parent region.

**Locks.** The buffer takes a **region lock** on `region_id`. Nested edits lock the parent region.
`code_insert` locks the anchor region and the new region id. Editing `@global` locks the file's
global region only. Function regions in the same file remain writable by others, which is what
makes a fleet of writers safe.

**Why this is anchor-movement-safe.** Addresses are region ids plus scoped text, never line
numbers. When writer A inserts 30 lines into `f`, writer B's `code_edit(g, …)` is unaffected,
because `g`'s region id and text are unchanged. Only derived spans move, and the next read
recomputes them.

**Optimistic concurrency.**
- `expect_gen` is optional. If it is given and stale, the call is refused with the node's current
  text and its new `gen`.
- If it is omitted, the scoped `old`-string match is itself the guard: when the text the model
  meant is gone, the uniqueness check fails.

**Renames and the alias table.** When `code_replace` changes a def's name, or a delete renumbers
`#n`, the graph records `old_id -> new_id` in a per-root alias table that is bounded (LRU of 1k)
and lives for the session. Stale ids held by other agents then get "renamed to …" rather than "not
found".

**After a write.** The buffer calls `on_region_written`, so the next graph read in any agent
reflects the change. The tool result returns the new `gen` and a one-line diff stat.

**Policy.** Before the buffer accepts a write, the edit tools run `WritePolicy.check_write`
(extended by the persona section with an active-directory write root) on the file's absolute path.

### 3.9 Lifecycle and failure handling

| Event | Behaviour |
|---|---|
| First graph call on a root | Lazy build (§3.5). Concurrent first calls share one build future. |
| Daemon root torn down (no sessions on it) | `GraphService` is dropped with the buffer. No persistence except the optional derived cache. |
| Active directory nested under an existing root | Reuses that root's service. If an existing root later becomes nested under a new parent root, the daemon section decides whether to merge. The graph then rebuilds under the new root (ids change spelling; canonical relpaths are re-based by prefix, so there is no full re-parse). |
| Syntax error in a region | Region is still openable and editable, flagged `syntax_error`, with no out-edges. Callers of its old defs stay until the name set changes. |
| File unreadable / binary / too big | FILE node flagged `unparsed`. `code_open` says why and points to `Read`. |
| Resolver exception in one file | That file's record is kept as defs-only, flagged `resolve_error`, and the error is logged with the file id. The other files are unaffected. The tool never raises; it follows the `{ok:false}` contract (`wrap.py:171`). |
| Buffer and graph generation mismatch (missed callback) | Every `FileRecord` stores the buffer generation it was built from. A read that sees `buffer.gen(file) != record.gen` re-extracts that file first. This self-heals a lost update. |
| Windows path case / symlinks | Canonicalize through `os.path.realpath` once at enumeration. Ids keep the enumerated spelling, and lookup is case-insensitive on Windows. |

### 3.10 Standalone MCP entry point (benchmark arms)

`python -m scigent.codegraph.mcp_stdio --root <dir> [--tools read|read+find|find-only] [--no-edit]`
is a stdio MCP server built on the `mcp` SDK that is already a transitive dependency of
`claude-agent-sdk`.
- It serves the same read tools against a **disk-backed** `TextSource`; there is no buffer outside
  scigent.
- Edits are off by default.
- `find-only` is the optional search-only arm.

This lets the benchmark section run arm C as `claude -p --mcp-config codegraph.json`, matching how
arm B loads `graphify-mcp`. It needs no scigent session or daemon and makes no API calls.

## 4. Reuse vs build: Graphify, Claude Code LSP, others

| Option | Addressable by stable id? | Sees our buffer? | Deterministic, no LLM params? | Verdict |
|---|---|---|---|---|
| **Graphify** (tree-sitter, about 40 languages; `def`/`callers`/`callees`/`path`/`importers`/`affected`; `graphify-mcp`; `--update`/watch; EXTRACTED/INFERRED edges) | No. Queries go by name, and results are `file:line`. It cannot return an exact body by id or address an edit. | No. It indexes disk, so it is stale until a flush plus `--update`. | The code graph is deterministic, but the interface is query-style (by design arm B). | **Reuse as arm B unchanged.** Not a dependency of arm C. Its per-language tree-sitter queries are design references for phase-2 adapters, subject to a licence check before copying any `.scm` (the report says Apache-2.0/MIT). Not installed locally today. |
| **Claude Code built-in LSP** (pyright plugin: definition, references, hover, reportedly call hierarchy) | No. It is position-based (`file:line:col`). | No. It reads disk; unflushed buffer writes are invisible. | Yes. | **Complement, not substrate.** It is currently disabled in our worker (`plugins=[]`, `claude_code.py:237`). Enabling it is a separate, cheap experiment (arm A+LSP). It could later act as a precision oracle for rule-6 `inferred` edges, behind a flag. |
| **codebase-memory-mcp** | Partly. Qualified names exist, but there are no region bodies. | No. | Yes. | Alternative arm B only. |
| **Serena** (LSP symbol edits) | Symbol paths, close to ours. | No; it writes disk directly, bypassing buffer and locks. | Yes. | Do not integrate; GPL app. Reading it is useful for symbol-edit UX ideas. |
| **jedi** | No ids. Better inference for `x.m()`. | It can take source strings, so it could read the buffer. | Yes. | Optional phase-3 resolver for rule 6, if the benchmark shows that inferred edges matter. Not a dependency now. |
| **Build (this plan)** | Yes, by construction. | Yes. It is the only option whose text source *is* the buffer. | Yes. | **Build the core.** The Python core uses stdlib `ast`, which is the largest share of value and has zero dependencies. Tree-sitter covers the other languages. |

The deciding facts are three:
1. Ids that also address **buffer regions** for locked edits exist in no off-the-shelf tool.
2. Every off-the-shelf tool reads disk, and the buffer is central by user decision.
3. The Python core is small: about 2.5k lines, plus tests.

## 5. Interactions with other sections (pinned interfaces)

**Needed from others.** Names are by role, because sibling section files did not exist when this was written.

| From | Interface | Use |
|---|---|---|
| Buffer and region locks | `TextSource` protocol: `read_file(file_id) -> (text, buffer_gen)`, `read_region(file_id, region_id) -> (text, gen)`, `regions(file_id) -> list[RegionMeta]`. Write API: `write_region(ref, text, expect_gen)`, `insert_region(anchor_ref, where, text)`, `delete_region(ref)`. Callbacks into `GraphService.on_region_written / on_file_changed`. | Graph reads and edits by id. |
| Active directory and code-dev persona | `DispatchContext.active_dir: Path` (absolute) and `graph_root_for(active_dir) -> Path` (the daemon root). The code-dev persona YAML lists the `code_*` tools in `tool_scope`/`tool_reachable`. A `WritePolicy` root for the active directory. | Id spelling, scope, policy. |
| Daemons | Reader-daemon execution of read tools against a shared per-root `GraphService` (in-process object, snapshot reads). The Bash daemon calls `GraphService.sweep()` after each command. `git ls-files` and `git status` run on the Bash daemon. | Freshness after opaque operations; no process launches. |
| Throttling and broker | Categories `code_read` (auto-allow in all modes) and `code_write` (write row). | Mode 0 behaviour. |
| Benchmark | Consumes `scigent.codegraph.mcp_stdio` arms and per-call telemetry (tool, id, rel, entries returned, bytes, truncated?). | Arm C, search-only arm. |

**Provided to others:**
- `scigent.codegraph.regions.segment(path, text) -> list[RegionSpan]`. `RegionSpan` carries
  `region_id, kind, start_line, end_line, chunks, lead_blank, indent`. This is **the** region
  partition; the buffer must not implement its own.
- `scigent.codegraph.ids`: `to_canonical`, `render`, `parse`, `is_region_id`.
- `GraphService.resolve(id) -> RegionRef` for the edit path, and `GraphService.innermost(file_id, line) -> id` for tracebacks and grep hits.
- Edge confidence labels: `exact`/`inferred`.

## 6. Risks

| Risk | Mitigation |
|---|---|
| The benchmark finds no accuracy gain over grep (the research predicts modest or no gains for frontier models). | The value case is efficiency plus id-addressed, lock-safe edits for fleets, which grep cannot provide. Measure calls, bytes and first-gold-touch, not only accuracy. Never force graph use. |
| Python dynamism (decorators, `getattr`, DI, monkeypatching) gives missing callers. | Explicit `+k unresolved` footers, so the model knows to grep. Rule 6 is labelled `inferred`. Owner chooses the default (Q1). |
| Idle schema token cost of 3 to 7 tools. | Three read tools plus four edit tools, only on code-dev. Measure `system/init` token delta in the pilot. |
| Region partition disagreement with the buffer gives corrupt flushes. | A single `segment()` owner; round-trip property test: `join(segment(text)) == text` over every `.py` file in the repo and fixture corpora, including CRLF, tabs, BOM, form feeds and trailing whitespace. |
| `#n` id instability on deletes. | Alias table; ids are documented as stable "within reason"; an edit refusing a stale `expect_gen` surfaces it. |
| Cold build latency on large repositories (GIL-bound ast). | Lazy plus a partial answer; process pool fallback; optional derived cache (phase 2). Gate: 3k-file repo under 5 s cold, measured. |
| Opaque Bash changes are missed between sweeps. | Per-file stat guard on `code_open`, sweep after every Bash command, and generation self-heal. |
| Windows case and long paths. | Canonicalization tests on Windows CI paths and the `\\?\` prefix. |

## 7. Tests and acceptance

All tests are deterministic, local, and make no model calls. They live under `tests/codegraph/`
with a fixture repo at `tests/codegraph/fixtures/mini_repo/`, which contains:
- packages, relative imports, `__init__` re-exports and a star-import with `__all__`;
- a class hierarchy with `super()`, a property setter (`#2`), nested defs and decorators;
- a syntax-error file, a CRLF file and a non-UTF-8 file.

1. **Id grammar:** parse/render round-trip; relative spelling with `..`; Windows case-insensitive
   lookup; absolute path and `file:line` inputs.
2. **Segment round-trip:** `join(segment(t)) == t` for every `.py` file in `scigent/` and the
   fixtures, plus a hypothesis-generated corpus if hypothesis is already a dev dependency
   (otherwise a seeded generator).
3. **Golden graph:** the full node and edge set of `mini_repo` matches a checked-in golden file.
   The build is byte-identical across two runs and a shuffled enumeration order.
4. **Resolution table:** one test per rule 1-7, including the re-export chain and the
   MRO-through-in-repo-base case.
5. **Incremental equivalence:** apply 200 seeded random region edits (body edits, renames, new
   defs, deletes, syntax breaks and fixes) through the fake `TextSource`. After each edit the
   incremental graph must equal a from-scratch build of the same text.
6. **Snapshot isolation:** concurrent readers during writes never observe a mixed file record
   (threaded stress test).
7. **Tool output:** golden renders for `code_open`/`code_rel`/`code_find`. Caps and the "+N more"
   footers work. Explicit no-match and renamed messages appear. `scope:` headers are present.
8. **Edit addressing:** with a fake buffer and two writers on two functions of one file, both
   succeed. Scoped `old` uniqueness is per node. A stale `expect_gen` is refused with the current
   text. A nested edit takes the parent lock.
9. **Disk-side freshness:** modify a file behind the graph, then `sweep()`, then the change is
   visible; `code_open` stat-guards a single file.
10. **Exposure:** the `code_*` tools are absent from every persona except code-dev (structural
    test), absent from `DEVELOPER_ONLY_TOOLS`, `volatile: true`, and given a
    `max_result_size_chars` cap.
11. **Performance (marked slow):**
    - cold build of `minimal_harness/scigent` under 5 s;
    - median region-write update under 5 ms;
    - p95 1-hop query under 20 ms.

    Each run is recorded as a number, not only as pass or fail.
12. **stdio server smoke test:** launch `mcp_stdio` and call `tools/list` and one `code_open`. This
    uses the MCP client only, with no model involved.

Acceptance means:
- tests 1-10 and 12 are green;
- 11 meets its budget on the dev machine;
- the benchmark section can run arm C through `mcp_stdio` end to end.

## 8. Work items, file ownership, sizes, batches

Every file below is new, except the three integration rows. Sizes are non-test lines.

| WI | Files (exclusive owner) | Size | Depends on |
|---|---|---|---|
| G0 | `scigent/codegraph/__init__.py`, `ids.py`, `model.py` (Node/Edge/Kind/Rel/RegionSpan/RegionRef/FileRecord/GraphSnapshot, the `TextSource` Protocol) | S, ~300 | none (**pin first**) |
| G1 | `scigent/codegraph/regions.py` (ast segmenter plus tokenize fallback) and `tests/codegraph/test_regions.py` | M, ~350 | G0 |
| G2 | `scigent/codegraph/py_extract.py` (RegionFacts) and `tests/codegraph/test_extract.py` | M, ~450 | G0 |
| G3 | `scigent/codegraph/render.py` (tree and body renderers, caps, messages) and `tests/codegraph/test_render.py` | S-M, ~250 | G0 |
| G4 | `tests/codegraph/fixtures/mini_repo/**` and `tests/codegraph/conftest.py` (fake `TextSource`, fake buffer) | S | G0 |
| G5 | `scigent/codegraph/resolve.py` (module map, bindings, call rules 1-7, indexes) and `tests/codegraph/test_resolve.py` | M-L, ~550 | G1, G2 |
| G6 | `scigent/codegraph/service.py` (GraphService: build, incremental, sweep, snapshot, alias table, detached files) and `tests/codegraph/test_incremental.py`, `test_snapshot.py` | M-L, ~550 | G5 |
| G7 | `scigent/codegraph/tools_read.py` and `scigent/tools/_bundled/code_graph/{code_open,code_rel,code_find}.yaml`, `tests/codegraph/test_tools_read.py` | M, ~300 | G3, G6, plus `DispatchContext.active_dir` from the active-directory section |
| G8 | `scigent/codegraph/tools_edit.py` and `scigent/tools/_bundled/code_graph/{code_replace,code_edit,code_insert,code_delete}.yaml`, `tests/codegraph/test_tools_edit.py` | M, ~300 | G6, plus the buffer write API |
| G9 | `scigent/codegraph/mcp_stdio.py`, `scigent/codegraph/disk_source.py` and `tests/codegraph/test_mcp_stdio.py` | S, ~200 | G6 |
| G10 | `tests/codegraph/test_perf.py` (slow marker) | S | G6 |
| G11 (phase 2) | `scigent/codegraph/ts/{__init__,adapter}.py`, `scigent/codegraph/ts/queries/*.scm`, `tests/codegraph/test_ts_*.py` | L, ~600 | G6; optional dependency group |
| I1 (integration, shared files) | `pyproject.toml` (optional group `codegraph-ts`, phase 2 only); the code-dev persona YAML `tool_scope` (owned by the persona section; this section supplies the list); broker category rows (owned by the broker section) | XS | G7, G8 |
| I2 | Retire `analyze_code`: delete `scigent/bio_tools/code/analyzer.py`, `scigent/tools/_bundled/analyze_code.yaml`, the `exposure.py` entry, and the `code_analysis` skill gating (if Q5 says yes) | S | G7 |

**Batches** (disjoint file ownership within a batch):
- **B0**, serial and small: G0. It pins `ids`, `model` and `TextSource` for every sibling section
  that needs them.
- **B1**, parallel: G1, G2, G3, G4.
- **B2:** G5, then G6. They share the resolver indexes, so one owner is safer, or two strictly
  sequential agents.
- **B3**, parallel: G7, G8, G9, G10. G8 is gated on the buffer section's write API landing; G7 is
  gated on `DispatchContext.active_dir`.
- **B4:** I1, I2, and G11 (phase 2, after the benchmark pilot shows a reason to go beyond Python).

The total for phase 1 is about 3.2k lines of source plus about 1.5k lines of tests.

## 9. Open questions for the owner

1. **Q1, inferred call edges.** Should rule-6 edges (an unknown receiver whose method name is
   unique in the repo) appear in `callers`/`callees` **by default**, labelled `[inferred]`, or
   only when asked for (`include_inferred=true`)? They are deterministic but not sound. They raise
   recall on dynamic Python, and they occasionally show a wrong caller.
2. **Q2, region granularity for classes.** The proposal makes each **method its own region**, with
   the class region holding only the class header, docstring and non-method body. That gives
   finer locks, so two agents can edit two methods of one class at once. The alternative is one
   region per class. Is per-method right?
3. **Q3, name lookup breadth.** Should `code_find` stay exact (tiers 1-3), or also include tier 4,
   deterministic subtoken matching (`run_child` finds `_run_child_session`)? The research puts
   lexical entity search as the largest single contributor to localisation gains (LocAgent:
   about 19 points of File Acc@5). That argues for tier 4, but it moves arm C toward search.
4. **Q4, non-Python scope.** Is phase 1 Python-only acceptable? If not, which languages come first
   for tree-sitter phase 2?
5. **Q5, retire `analyze_code`.** It is already hidden from every session. Delete it, and its
   gated `code_analysis` skill, once `code_open` covers file outlines?

# 02. Region buffer

Status: plan, 2026-12-23. Planning only; no product code changed.
Scope: the in-memory, region-addressed edit buffer behind the code-dev persona. It covers the region model, storage with whitespace trimming, anchors, region locks, visibility, flush-ASAP, external modification, non-Python fallback and the crash story.
Not in scope (other sections own these; this section pins the interfaces it needs from them): the code-dev persona and active directory, the daemons and autoscaling, the model-facing tool schemas, the graph index and benchmark, and throttle-mode limits.

---

## 1. Goal

Give every code-dev agent (root, child, native subagent) one shared view of the source files it edits. The view:

- addresses code by **region**: a function or class body, or a file's GLOBAL region for module-level code;
- applies edits in memory at once, so they are visible to every agent at once (read-your-writes, and cross-agent);
- keeps concurrent writers safe through **region locks** and **anchor movement**;
- flushes each change to disk **as soon as possible**, atomically and byte-exactly (encoding, BOM, line endings and untouched whitespace preserved);
- gives the bash daemon, and any other operation outside the buffer, a **barrier**: "every pending flush is on disk";
- detects files changed outside the buffer (an editor, git, `sed -i`, other personas' builtin `Write`) and reconciles them;
- has **no journal**. What a crash can lose is stated and bounded (section 3.12).

Speed target: an edit is committed in memory in under 1 ms for a typical region. Flush p50 is under 5 ms for a 2,000-line file on a local SSD. A barrier with nothing pending returns in under 50 µs.

## 2. Current state in the code (where it plugs in)

- **Process topology.** All sessions run in one Python host process. `scigent/model/providers/worker_process.py` `WorkerProcessManager` owns `host-0..k` `LoopThread`s (sessions sharded by hash) plus a lazily created `fanout` loop. Each `LiveSession` holds one `ClaudeSDKClient` (a CLI child process). The scigent tools are an **in-process** SDK MCP server (`claude_code.py` `_build_mcp_servers` → `scigent/bio_tools/mcp_server.py` `build_bio_mcp_server`, `create_sdk_mcp_server`). So every buffer tool call, from any session or native (Q-11) subagent, runs in the host process. A **process-global, thread-safe** buffer registry is therefore enough; no buffer server or IPC is needed. Callers arrive on several loop threads and executor pools, so the buffer uses `threading` primitives, plus thin `async` wrappers that never block a loop.
- **Builtin file tools today.** The CLI's builtin `Write`/`Edit`/`NotebookEdit`/`Bash` write straight to disk. They are gated in `scigent/kernel/gates.py` `ToolGate.decide` Layer 0 (`_WRITE_TOOLS`, `WritePolicy.check_write` in `scigent/kernel/fs_policy.py`, whose allowlist covers only the artifact dir and the skills roots). `scigent/tools/builtins/write_tools.py` holds the `api`-backend copies, which X1 deletes. Capability is decided once in `scigent/agents/capability_policy.py` (`READ_BUILTINS`, `WRITE_BUILTINS`, `PROFILES`). Nothing buffers anything today. The buffer is a new package.
- **Hook seams for barriers.** `worker_process.py` (around lines 793-807) registers `PreToolUse` (fail-closed in Q-11 mode, `HookMatcher(timeout=PRE_TOOL_USE_HOOK_TIMEOUT_S)`) and `PostToolUse`/`SubagentStop` trampolines. `scigent/delegation/fanout.py` `_hook_pre_tool_use` does the same for fan-out processes. `PRE_TOOL_USE_HOOK_TIMEOUT_S = 30.0` (`scigent/delegation/fanout_gate.py:98`). **Any barrier wait inside PreToolUse must stay well under 30 s**, or the hook fails closed and blocks the tool. X4's "universal PreToolUse" is where the read and write barriers for builtin tools attach (section 3.10). This section provides the barrier function; the hook-wiring section calls it.
- **Code parsing available.** stdlib `ast` + `tokenize` (Python ≥ 3.12, per `pyproject.toml` `requires-python`). `tree_sitter` is **not** installed or declared. `scigent/bio_tools/code/analyzer.py` (`analyze_code`) already uses `ast` for read-only structure. It is not reused for regions because it has no comment or trivia ownership.
- **What must change (outside this section's files).** (a) The code-dev capability profile omits the builtin `Write`/`Edit`/`NotebookEdit` and uses buffer tools instead (persona section). (b) Universal PreToolUse/PostToolUse call `barrier()` / `notify_external()` (hooks section). (c) The bash daemon calls `barrier()` before each command and `sweep_external()` after (daemon section). (d) The graph index subscribes to `on_change` (graph section).

New package (owned by this section): `scigent/codedev/buffer/`. Tests: `tests/codedev/buffer/`.

## 3. Detailed design

### 3.1 Region model

A file is held as a **region tree**:

```
FILE  (lock root; not text-bearing)
├── GLOBAL         shell of the file: every line not owned by a top-level region
├── REGION f       top-level def / async def
├── REGION C       class: its own SHELL text + child regions
│   ├── C.<shell>  class header, docstring, class-level statements, separators
│   ├── REGION C.m
│   └── REGION C.Inner (nested class, recursive)
│       ├── C.Inner.<shell>
│       └── REGION C.Inner.m
└── ...
```

Rules (Python, via `ast` + `tokenize`):

1. **Which statements become regions.** A `FunctionDef`/`AsyncFunctionDef`/`ClassDef` becomes a region when it is a **direct child** of the module body or of a class body. Classes nest to any depth (class in class). **Functions never have child regions.** Inner functions and lambdas belong to the enclosing function's text. Rationale: lock granularity is at function level (the user's decision), and inner functions are almost never edited independently. The graph section may still *address* inner functions read-only as sub-nodes, through the same id grammar.
2. **Conditional definitions stay in the parent shell.** A def nested in a compound statement at module or class level (`if TYPE_CHECKING:`, `try: … except ImportError: def …`, `if sys.platform …`) is **not** a region; it is text in GLOBAL or the class shell. This keeps the tree a pure function of direct-child structure.
3. **Decorators** belong to the decorated region: region start = `min(decorator.lineno)`, else `node.lineno`.
4. **Leading comments.** A contiguous block of comment-only lines directly above the first decorator or `def`/`class` line (no blank line between) belongs to the region, if those lines are at the same indent as the `def`. A comment block separated by a blank line belongs to the parent shell. A comment-only line at a lower indent always belongs to the parent.
5. **Trailing lines.** `ast.end_lineno` excludes trailing comments. After `end_lineno`, comment-only lines indented **deeper** than the `def` keyword's column belong to the region, up to the first line that is code, or a comment at or below the def's indent. Blank lines are never region-owned at either end. Blank lines between regions belong to the parent shell (separator).
6. **Module docstring, imports, constants, `if __name__ == "__main__":`** are all GLOBAL.
7. **Line granularity.** Regions are whole physical lines. Python compound statements always begin a logical line, so no line is shared between a region and its parent. Line splitting uses only `\r\n`, `\r`, `\n`, matching CPython's tokenizer. `str.splitlines` is **never** used: it also splits on `\x0b`, `\x0c`, `\x1c-\x1e`, `\x85`, `\u2028` and `\u2029`, and `\x0c` (form feed) is legal Python whitespace.

**Region identity.**

- `RegionId` (string, stable, model- and graph-facing): `<abs_realpath>::<qualname>[#k]`, plus the reserved `::<GLOBAL>` and `<Class qualname>::<shell>`. `k` is the 1-based ordinal among siblings with the same qualname. It is omitted for the first occurrence, and needed for `@property`/`@x.setter` pairs, `@overload` stacks and redefinitions. Tools may display paths relative to the active directory. The registry resolves either form.
- `uid` (int, internal, never reused within a process). Leases, edit logs and subscriptions key on `uid`, so a rename keeps lock ownership and history.
- **Renames.** The old `RegionId` stays as a **tombstone alias** for 10 minutes. A write that addresses it fails with `RENAMED{new_id}` rather than silently retargeting, because the writer's intent may depend on the name.
- **Pinned for the graph section:** a code path resolves to its FILE node, a function to its region node, using this id grammar. Graph node ids for regions are exactly `RegionId`s. Sub-region graph nodes (inner functions) use `RegionId + "/" + inner qualname`.

### 3.2 Storage and whitespace trimming (byte-exact round trip)

Per file (`FileMeta`):

| field | meaning |
|---|---|
| `encoding` | `tokenize.detect_encoding` for `.py` (PEP 263 cookie, BOM); else UTF-8, then BOM-sniffed UTF-16/32; else **not bufferable** (section 3.11) |
| `bom` | bytes of the BOM, or `b""` |
| `eol` | dominant line ending: `\n`, `\r\n` or `\r` |
| `eol_exc` | sparse `{line_uid: eol}` for lines whose ending differs (mixed-EOL files) |
| `final_eol` | whether the last line ends with an EOL |
| `disk_stamp` | `(st_mtime_ns, st_size, st_ino / file index, sha256 of bytes last written or read)` |
| `last_flushed_text` | the decoded text of the last flushed or loaded version, kept as the merge base for reconciliation (section 3.9) |

Per region (`RegionBody`), lines are kept as an immutable `tuple[Line, ...]` (copy-on-write):

```
Line = (text: str, raw: bool, trail: str, line_uid: int)
RegionBody = (prefix: str, lines: tuple[Line, ...], version: int, log: EditLog)
```

What is **trimmed** (and how it is restored):

1. **Region indent prefix.** `prefix` is the exact leading whitespace string of the region's first code line (`def`, `class` or decorator); tabs, spaces or a mix are kept verbatim. On load, every line that **starts with `prefix`** has it removed (`raw=False`). A line that does not start with `prefix` is kept verbatim with `raw=True`. This happens with lines inside multi-line string literals, with hanging bracket continuations at a lower indent, and (for the shell) with blank lines. Restoration: `raw ? text : prefix + text`. GLOBAL has `prefix = ""`.
2. **String-interior lines are always raw.** Using `tokenize`, every physical line that is a continuation line *inside* a multi-line `STRING`/`FSTRING_MIDDLE` token is forced to `raw=True` (it is not dedented, even if it starts with `prefix`), so string contents can never be changed by re-indentation.
3. **Trailing whitespace.** Removed from `text` into `trail` (usually `""`). Restoration appends `trail`. This includes trailing whitespace inside string literals, so the round trip stays exact.
4. **Line endings.** Stored without EOL. Restored from `eol_exc.get(line_uid, meta.eol)`, plus `final_eol` for the last line of the file.
5. **Blank boundary lines** are not trimmed. They are owned by the parent shell (rule 5 above).

Nothing else is normalized: no reformatting, no tab expansion, no Unicode normalization.

**Invariant R1 (round trip):** `encode(materialize(load(b))) == b` for every bufferable `b`. This is tested over the repo, CPython's `Lib/`, and generated edge cases (section 5).

**New text written by agents** is in the *dedented view* (what reads return). On splice, the region's string-interior map is recomputed by tokenizing the region's dedented text. New code lines become `raw=False` (prefix re-applied at materialization). New string-interior lines become `raw=True` verbatim. New lines get the file's dominant EOL and empty `trail` (any trailing whitespace the agent wrote is kept in `trail` as written). **Untouched lines keep their `raw`/`trail`/EOL flags**, so an edit changes exactly the bytes in the spliced span. Moving a region to a different indentation level (`move_region`, or into or out of a class) only rewrites `prefix`. That is the payoff of dedented storage.

What the model sees: region text dedented, with trailing whitespace trimmed (display only; `trail` is not shown). This saves tokens and makes anchors indentation-independent.

### 3.3 Reads, snapshots, visibility

- `FileBuffer.snapshot() -> FileSnapshot`: an immutable object `(file_version, meta, tree of RegionView(id, uid, kind, version, start_line, end_line, text))`. File-absolute line numbers are computed at snapshot time. Building one is O(#regions) pointer copies, because region bodies are immutable tuples.
- **Commit point.** A write is visible to every reader once `apply()` returns, which is before flush. Readers never take region locks. Snapshot isolation comes from copy-on-write tuples swapped under the per-file mutex.
- **Read-your-writes** holds within and across agents, because there is one `FileBuffer` per real path in the whole host process. That one buffer is shared across sessions, active directories and daemon groups. A nested or `..` active directory reaches the same buffer.
- **Disk readers** (builtin `Read`/`Grep`/`Glob` from any persona, Python scripts, the bash daemon) see disk. They are covered by barriers (section 3.10), not by the buffer.

### 3.4 Write operations (the buffer API the writer daemons call)

All ops carry `owner: Owner` (section 3.6) and return `WriteResult(ok, region_ids_changed, file_version, region_versions, flush_ticket, error?)`.

| op | addressing | locks (section 3.6) |
|---|---|---|
| `edit(region, anchor, new_text)` | region-relative anchor | X(region) + IX(ancestors) |
| `replace_region(region, new_text, base_version?)` | whole region | X(region) |
| `insert_region(container, position, text)` | `position = start / end / before:<id> / after:<id>` | X(container.shell) |
| `delete_region(region)` | | X(region) + X(container.shell) |
| `rename_region(region, new_name)` | rewrites the def/class name token only | X(region) + X(container.shell) |
| `move_region(region, new_container, position)` | re-prefixes | X(region) + X(both shells) |
| `edit_global(file, anchor, new_text)` / `edit_shell(class, …)` | shell text | X(shell) |
| `write_file(path, full_text)` | diffed into region ops (below) | only the regions that differ |
| `create_file(path, text)` | | X(FILE) of the new buffer |
| `write_batch([op…])` | several ops, any files | union, acquired in canonical order |

**`write_file` is fleet-friendly.** The new text is segmented, then matched to existing regions by `(qualname, ordinal)`. Unchanged regions are no-ops and need no locks. Changed regions become `replace_region`, and structure differences become insert/delete/rename ops. So a whole-file `Write` from an agent only conflicts where it really changes something. A region matched by name but with a different `base_version` than the writer last read fails with `STALE` (optimistic check) unless `force=True`.

**`write_batch`** takes all files' mutexes in sorted-realpath order, validates every op, then commits all or none. Files then flush independently (there is no cross-file atomicity on disk). The barrier in section 3.10 guarantees that a bash command sees either none or all of a batch.

**Validation and structural escalation** (per op, under the file mutex):

1. Resolve the anchor (section 3.5), apply the splice to a copy of the region.
2. Parse the smallest **top-level unit** containing the change: the materialized top-level region, or the whole file for GLOBAL edits. A 5k-line file parses in about 20-40 ms; a region in under 1 ms.
3. **Syntax error:** reject with `SYNTAX{line, msg}` and leave the buffer unchanged. The opt-in `allow_invalid=True` commits anyway. It marks the file `unparsed`: region boundaries are frozen and shifted by the edit log, and structural ops are refused until a later op makes the file parse again. The file still flushes. Rationale: the buffer's job is not to withhold bytes from disk, because barriers depend on flushing.
4. **Structural diff.** Compare the unit's direct-child signature `[(kind, name)…]` with the stored tree. If it is equal, the op is non-structural. If it differs (the agent added a def inside an `edit`, renamed one, split one function into two, or turned a def into a statement), the op **escalates**: it needs X on the affected container shell (and on the renamed or removed regions). Escalation is evaluated *before* commit. If the extra locks are free (or held by the same owner), they are taken and the op commits. Otherwise the op fails with `NEEDS_LOCK{shell, holders}` and nothing changes; no partial upgrade is ever held. Re-segmentation keeps `uid`s by `(qualname, ordinal)` matching. A one-removed-one-added pair at the same position, in the same op, is treated as a rename (uid kept, tombstone alias created).

### 3.5 Anchors and anchor movement

Anchor forms accepted by `edit`:

1. **Text anchor** `{old: str, occurrence?: int}`: a unique match *inside the region's dedented text*. Uniqueness is scoped to the region, so `old` strings are short and rarely ambiguous. A text anchor never goes stale; it either matches or fails with `NOT_FOUND`/`AMBIGUOUS{count}`.
2. **Line anchor** `{lines: [a, b], at_version: v, expect?: sha1-prefix of those lines}`: region-relative, 1-based, inclusive, valid as of region version `v` (returned by the read).
3. **File line anchor** `{path, line(s), file_version}`, for callers holding file-absolute numbers (for example from a builtin `Read` or graph output). It maps to `(region, region-relative lines)` via the file-level log, then behaves like form 2.
4. **Structural positions** for inserts: `start`, `end`, `before:<RegionId>`, `after:<RegionId>`. These are by id, so they never move.

**Movement.** Each `RegionBody` carries an `EditLog`: a ring of the last 256 `Splice(version, start, end, new_len)`, in region-relative lines. Rebasing a line position `p` from version `v` to the current version:

```
for s in log.since(v):
    if p < s.start:     pass
    elif p >= s.end:    p += s.new_len - (s.end - s.start)
    else:               raise ANCHOR_CONFLICT(s)  # the anchored line was rewritten
```

A range `[a, b]` rebases both ends. It conflicts if any splice overlaps the range (another writer edited the same lines). If `v` is older than the ring, or `expect` mismatches after rebasing, the anchor falls back to `expect` content search within the region. If that fails, the result is `STALE{current_text}`.

**Why a fleet is safe.** Edits in *other* regions never move a region-relative anchor at all; region storage isolates them. Edits elsewhere in the *same* region move it by the log. Edits *over* the anchored lines are detected and refused. The file-level log (for form 3) records line-count deltas per region per file version, so that the same rebasing works for file-absolute numbers.

### 3.6 Region locks

Two layers:

- **L0, the per-file mutex** (`threading.Lock`). It is held only for in-memory work (anchor resolve, splice, parse, swap): microseconds to tens of ms. It is what makes each op atomic. It is never held across I/O or across a wait.
- **L1, region leases** (the user's "region locks"). These are owned by an `Owner = (session_id, agent_id, born_at)` from the active-directory or session section. They use multi-granularity modes on the lock tree `FILE → {GLOBAL, REGION, CLASS → {shell, REGION…}}`:

| held \ requested | IS | IX | S | X |
|---|---|---|---|---|
| IS | ok | ok | ok | no |
| IX | ok | ok | no | no |
| S  | ok | no | ok | no |
| X  | no | no | no | no |

A write takes X on its target nodes and IX on their ancestors. Plain readers take nothing. `S` exists only for an explicit `claim(mode="S")` ("don't change this under me while I reason about it"). Membership of a container (insert, delete, rename, move) is owned by its **shell** node. So inserting `C.new` conflicts with someone editing `C`'s docstring, but **not** with someone editing `C.m`.

**Acquisition and duration.**

- *Implicit:* the first write by an owner to a node takes the lease. It stays held (**sticky**) until any of: the owner has made no write to it for `idle_release_s` (default 20 s); the owner's turn ends (`Stop`/`SubagentStop` hook → `release_owner`); the owner dies or its session is released (`WorkerProcessManager.add_release_listener`); an explicit `release`. A hard cap of 10 minutes per hold, renewed by activity, stops a wedged owner from pinning a region. Stickiness is what stops two agents from interleaving half-refactors in one function.
- *Explicit:* `claim(ids, mode="X"|"S", ttl_s)` / `release(ids)`, for planned multi-step rewrites and fleet coordinators that pre-partition work.
- Same-owner re-entry is free. Parent and child are **different owners**. Ancestor grants are a permission concept and do not apply to locks.

**Deadlock avoidance: wait-die on `born_at`.** If the requester is older than every conflicting holder, it waits on a condition variable for up to `lock_wait_s` (default 15 s, kept well under the 30 s PreToolUse budget for callers that come through hooks), then fails. If it is younger than any holder, it fails **immediately** with `BUSY{holders, held_since, idle_for}`, so the model can work elsewhere or claim later. A younger owner never waits for an older one, so no wait-for cycle can form. A single op requests all of its locks at once (its full set, ordered: file realpath, then tree pre-order), so no owner ever holds-and-waits inside one op. Escalation (section 3.4) re-requests the full set and never upgrades in place while waiting.

**Lock escalation summary.** Edit inside one region: X(region). A change that alters structure: plus X(container shell), plus X on renamed or removed regions. Moving between containers: both shells. Whole-file create: X(FILE). `write_file`: union of the minimal per-region sets. Anything that cannot be mapped to regions (unparsed file, non-Python fallback) takes X(FILE).

### 3.7 Flush-ASAP

- Each committed op bumps `file_version` and enqueues the file on the **flusher**: a small thread pool owned by the buffer, so flushing does not depend on daemon scaling. The pool is configurable and defaults to `min(4, cpu)`. **Per file, at most one flush is in flight.** If ops commit during a flush, a single follow-up flush is queued at the newest version (coalescing). A burst of N writes therefore costs at most 2 flushes.
- A file is **always flushable** after a committed op (validation happened at commit). There is no debounce, by design.
- **Atomic write-back** (`flush_file`):
  1. Take a snapshot, materialize and encode it (`bom + text.encode(encoding)`, with per-line EOLs).
  2. Pre-stat the target. If the stat differs from `disk_stamp`, go to reconciliation (section 3.9) **before** writing.
  3. If the path is a symlink, write to its realpath, which preserves the link. If `st_nlink > 1`, use in-place write mode (below), because replace would break the hardlink.
  4. Write `<dir>/.~sgbuf.<name>.<pid>.<n>.tmp` (same directory, hence same volume). Copy `st_mode` (POSIX). `fsync` only if `buffer.fsync=true` (default **off**; see section 3.12).
  5. `os.replace(tmp, target)`. This is atomic on POSIX, and on Windows (`MoveFileExW(REPLACE_EXISTING)`).
     - **Windows:** an editor, indexer or AV holding the target without `FILE_SHARE_DELETE` gives `PermissionError`. Retry with backoff (5 attempts over about 500 ms). Then fall back to **in-place mode**: open `r+b`, write, truncate, under the same pre-stat check. That is non-atomic, so it is logged and counted.
     - If in-place also fails, the file stays `dirty` with `flush_error`. Barriers waiting on it return `FLUSH_FAILED{path, error}` rather than hanging. The next op or a 2 s retry timer tries again.
  6. Post-stat, record `disk_stamp` (with the hash of the bytes written) and `last_flushed_text`, and mark `flushed_version`. Resolve `flush_ticket`s and wake barrier waiters.
- **Ack semantics.** `WriteResult` returns at commit, with a `flush_ticket`. The writer daemon (or tool wrapper) chooses whether to await it. The **recommended default is ack-after-flush** (wait on the ticket, typically ≤ 5 ms). That makes "acked but lost on crash" impossible short of OS or power failure, at no perceptible cost next to model latency. See open question Q2.

### 3.8 Lazy load, cache bounds

- A file enters the buffer on the first buffer-tool read or write, or on graph addressing that opens it. `load()` reads bytes, records `disk_stamp`, decodes, segments and builds the tree. Files not touched by code-dev tools are never loaded.
- Eviction: when the buffer is over its caps (defaults: 4,000 files or 256 MB of decoded text), the least-recently-used **clean, unleased** files are evicted. Clean, unleased files idle for over 30 minutes are also evicted. Dirty or leased files are never evicted.
- Large-file cap: files over 4 MB, or with over 50k lines, are **not bufferable** (section 3.11).

### 3.9 External modification detection and reconciliation

Detection points:

1. Before every flush (pre-stat; section 3.7).
2. On every buffer **read**, a cheap `os.stat` compare. It is throttled to once per 250 ms per file, and forced after any `notify_external`.
3. `sweep_external(scope)`: called by the bash daemon after each command, and by the PostToolUse hook after any unbuffered write tool. It stats every **loaded** file under `scope` (`None` = all). That is cheap, because only touched files are loaded. There is no filesystem watcher: no `watchdog` dependency, and watchers are unreliable on network or WSL mounts.
4. `notify_external(paths)`: a precise hint, for example from builtin `Write`/`Edit` PostToolUse with a known `file_path`.

Reconciliation, under the file mutex, with `base = last_flushed_text`, `ours = buffer`, `theirs = disk`:

| buffer state | action |
|---|---|
| clean (`file_version == flushed_version`) | **Reload** from disk. Re-segment. Keep `uid`s by `(qualname, ordinal)`. Bump the versions of regions that changed, and clear their edit logs, so old line anchors become `STALE` (text anchors still work). Leases are kept on surviving uids and dropped on vanished ones. Emit an `external` change event. |
| dirty (an unflushed op exists) | **Three-way merge by region:** segment base, ours and theirs, then match regions by `(qualname, ordinal)`. A region changed on one side only takes that side. A region changed on both sides goes to **theirs** (disk wins: the external actor is usually the human or git), and the losing buffered op is reported to its owner. Its next result carries `LOST_TO_EXTERNAL{region, our_text}`, so the agent can re-apply. Then flush the merged result. |
| disk file deleted | Drop the buffer and fail outstanding leases with `FILE_GONE`. A later `create_file` starts fresh. |
| disk now undecodable or too big | Drop to not-bufferable (section 3.11). Report like a deletion. |

Because flush is ASAP, a dirty window is milliseconds long, so the merge path runs only when the external writer races a flush, or when flushing is failing. The **TOCTOU** gap between pre-stat and `os.replace` remains (an external write landing in it is overwritten). The post-bash sweep narrows it but cannot remove it. This is accepted; see risks.

### 3.10 Barriers (the contract with bash and unbuffered tools)

```
barrier(scope: Path | None = None, *, timeout_s: float = 10.0) -> BarrierResult
abarrier(...)  # asyncio wrapper: awaits a Future resolved by the flusher; never blocks a loop
```

- Semantics: wait until every file that was dirty **at the moment of the call**, under `scope` (all files when `None`), has `flushed_version >= its file_version at call time`. Ops that commit after the call do **not** extend the wait (no starvation by a busy fleet). Returns `ok`, or `TIMEOUT{paths}` / `FLUSH_FAILED{paths}`.
- **Bash daemon:** `barrier(None)` before every command, because shell commands may touch anything (`..` is allowed, and so are absolute paths). Then run. Then `sweep_external(active_dir_root_of_daemon_group)`, plus any absolute paths it can cheaply see in the command string (best effort). Buffered dev ops proceed freely during the command, so flushes are **not** paused. A command sees a state at least as new as the barrier.
  - Optional `exclusive=True` (for `git checkout/rebase/stash` or formatters) pauses flushing of files under the scope for the command's duration (buffer commits still proceed in memory). It then sweeps and reconciles, then resumes. This removes the TOCTOU race for commands known to rewrite many files.
- **Universal PreToolUse** (X4; all personas; also native subagents, which PreToolUse reaches per `fanout_gate.py` S1c): `Bash` → `barrier(None)`; builtin `Read` → `barrier(file_path)`; `Grep`/`Glob` → `barrier(path or cwd)`; builtin `Write`/`Edit`/`NotebookEdit` (non-code-dev personas) → `barrier(file_path)`, then PostToolUse → `notify_external([file_path])`. `timeout_s` must stay below `PRE_TOOL_USE_HOOK_TIMEOUT_S` (30 s). On timeout the hook should **deny with the barrier message**, never allow a stale read silently.
- In steady state the barrier costs one dict scan of dirty files (usually empty).

### 3.11 Non-Python and unbufferable files

A `Segmenter` protocol (`segment(text) -> RegionTree`, `validate(unit_text) -> error | None`) chooses granularity by extension:

| kind | regions | validation |
|---|---|---|
| `.py` / `.pyi` | section 3.1 (`ast`) | `ast.parse` |
| Markdown (`.md`, `.rst` later) | heading sections: a region per ATX/setext heading (H1-H3); nested by level; GLOBAL = front matter + preamble | none |
| any other decodable text file (`.toml`, `.yaml`, `.json`, `.js`, …) | **single GLOBAL region** (whole-file lock); line anchors and text anchors still work; JSON gets `json.loads` validation only with `validate=True` | optional |
| tree-sitter languages | phase 2, behind an optional extra (see Q4) | grammar parse |
| `.ipynb`, binary, undecodable, > 4 MB | **not bufferable**: buffer tools act as **write-through**: `barrier(path)` → direct atomic write (same as section 3.7 steps 2-6) → `notify_external` | none |

Whitespace trimming for non-Python regions uses the same mechanics as section 3.2 with `prefix = ""` (Markdown) or none, so R1 holds for every bufferable kind.

### 3.12 No journaling: the crash story

There is no write-ahead log or sidecar copy (user decision). The buffer trusts flush-ASAP.

- **Host process crash (the common case).** Lost: ops committed in memory but not yet `os.replace`d. That is bounded per file by the ops committed during one in-flight flush plus one queued flush: in practice the last op or few ops, a window of about 1-10 ms. With ack-after-flush (Q2 default), **no acked op is ever lost**. Only ops whose tool call had not yet returned can vanish. The CLI worker dies with its host anyway, and the session resumes via `resume=sdk_sid`; the model re-reads and sees disk truth.
- **Torn files: impossible.** Temp-then-replace means the target is the old or the new content. The only exception is the in-place fallback (locked file on Windows, hardlinks), and that is logged.
- **Orphaned temp files.** At startup, and when a buffer is first opened in a directory, `.~sgbuf.*.<pid>.*.tmp` files whose `pid` is not alive (`psutil.pid_exists`) are deleted.
- **OS crash or power loss.** With `fsync` off (the default), a just-replaced file may revert, or on some filesystems be zero-length. This is the same exposure every editor that does not fsync has. `buffer.fsync=true` closes it at about 1-10 ms per flush on Windows (`FlushFileBuffers`).
- **In-memory state lost by design:** leases (owners died too), edit logs (old line anchors become stale; text anchors survive), tombstone aliases, `last_flushed_text` (rebuilt on the next load).

### 3.13 Change events (for the graph and the UI)

`subscribe(cb: Callable[[ChangeEvent], None])`, where `ChangeEvent = (path, file_version, changed: [(RegionId, uid, kind_of_change, new_text | None)], cause: "op" | "external" | "reload")`. Callbacks run on a dedicated dispatcher thread, never under the file mutex. This is how the graph section stays deterministic and current without re-parsing whole trees.

### 3.14 Sketch of the pinned types (`scigent/codedev/buffer/types.py`, batch 0)

```python
RegionId = NewType("RegionId", str)          # "<abs>::<qualname>[#k]" | "<abs>::<GLOBAL>" | "<abs>::C::<shell>"
@dataclass(frozen=True) class Owner: session_id: str; agent_id: str | None; born_at: float
@dataclass(frozen=True) class RegionView: id: RegionId; uid: int; kind: Literal["global","shell","function","class"]; parent: RegionId | None; version: int; start_line: int; end_line: int; text: str
@dataclass(frozen=True) class FileSnapshot: path: str; file_version: int; flushed_version: int; regions: tuple[RegionView, ...]; def text(self) -> str: ...
Anchor = TextAnchor | LineAnchor | FileLineAnchor | Position
@dataclass(frozen=True) class WriteResult: ok: bool; code: str; changed: tuple[RegionId, ...]; file_version: int; flush_ticket: FlushTicket | None; detail: dict
class BufferRegistry(Protocol):
    def open(self, path: str) -> FileBuffer | Unbufferable
    def snapshot(self, path: str) -> FileSnapshot
    def resolve(self, ref: str) -> RegionView                 # RegionId, alias or "path::qualname"
    def apply(self, op: WriteOp, owner: Owner) -> WriteResult
    def write_batch(self, ops: Sequence[WriteOp], owner: Owner) -> WriteResult
    def claim(self, ids, owner, mode="X", ttl_s=None) -> LeaseResult
    def release(self, ids, owner) -> None
    def release_owner(self, owner) -> None
    def barrier(self, scope: str | None = None, *, timeout_s: float = 10.0) -> BarrierResult
    async def abarrier(self, scope=None, *, timeout_s=10.0) -> BarrierResult
    def notify_external(self, paths: Iterable[str]) -> None
    def sweep_external(self, scope: str | None) -> list[ReconcileReport]
    def pause_flush(self, scope: str) -> ContextManager[None]  # bash exclusive=True
    def subscribe(self, cb) -> Unsubscribe
def get_registry() -> BufferRegistry   # process singleton; test hook to reset
```

Error codes (stable strings, so tool wrappers can render them): `SYNTAX`, `NOT_FOUND`, `AMBIGUOUS`, `ANCHOR_CONFLICT`, `STALE`, `BUSY`, `NEEDS_LOCK`, `RENAMED`, `LOST_TO_EXTERNAL`, `FILE_GONE`, `UNBUFFERABLE`, `FLUSH_FAILED`, `TIMEOUT`.

## 4. Interactions with other sections

**Provided by this section (pinned):**

- `BufferRegistry` API and `types.py` (section 3.14): used by the writer and reader daemons and by the model-facing code tools.
- `RegionId` grammar and `uid` stability (section 3.1): used by the graph section as node ids. An inner-function sub-id is `RegionId + "/" + qualname`.
- `barrier` / `abarrier` / `sweep_external` / `notify_external` / `pause_flush` (sections 3.9-3.10): used by the bash daemon and by universal PreToolUse/PostToolUse.
- `subscribe(ChangeEvent)` (section 3.13): for the graph's incremental update and the UI.
- `release_owner(owner)`: to be called on turn end and agent or session death.

**Needed from other sections:**

- **Session / active directory:** `Owner(session_id, agent_id, born_at)` for every caller, including native subagents (`agent_id` from the fan-out bridge's `tool_use_id → agent_id` binding). Active-directory resolution of relative paths happens **before** calling the buffer; the buffer takes absolute paths only and does no containment (cwd, not jail).
- **Daemons:** the writer and reader daemons run **in the host process** (threads or asyncio tasks) and call the registry directly. Only the bash daemon's shell is a separate process. If the daemon section chooses out-of-process writers, the buffer would need an RPC front. Flag this conflict back to this section. Daemon autoscaling is independent of the flusher pool.
- **Hooks (X4 universal PreToolUse):** barrier calls per tool as in section 3.10, with deny-on-timeout. A `Stop`/`SubagentStop` → `release_owner` call.
- **Persona / capability:** the code-dev profile drops builtin `Write`/`Edit`/`NotebookEdit` (else they would bypass the buffer) and keeps `Read`/`Grep`/`Glob`, which the barriers cover. Other personas are unchanged (simple file access), and their writes are reconciled via `notify_external`.
- **Throttling:** in step-by-step mode, leases release at turn end, so a parked or waiting agent does not hold regions. The buffer has no mode logic of its own.
- **Graph:** it must not parse files independently for nodes the buffer holds. It reads `snapshot()` for loaded files, and disk otherwise.

## 5. Risks

1. **TOCTOU between pre-stat and replace** can overwrite a concurrent external write. This is mitigated by flush-ASAP (tiny windows), the post-bash sweep and `exclusive=True` for git and formatters. It is not eliminated without OS file locks (rejected: Windows mandatory locks would break editors).
2. **Windows replace failures** (AV, indexers, open editors). Retry, then non-atomic in-place fallback. Counters are exposed in telemetry. If counts are high, revisit.
3. **Comment ownership heuristics** (section 3.1 rules 4-5) will occasionally attach a section-banner comment to the wrong region. This is harmless for correctness (round trip exact) but surprises the model. Rules are documented in the read output's region headers.
4. **Sticky leases** can make a fleet wait. `idle_release_s` = 20 s and wait-die fail-fast bound it. If agents are often starved, the default lease scope may need to drop to per-op (Q1).
5. **Line-anchor staleness after external reloads.** Text anchors are recommended as the default anchor form in tool docs (tools section).
6. **`ast` version skew.** A file using syntax newer than the host's Python (for example 3.14 syntax on 3.12) is unparsed. Fallback: a single GLOBAL region, no structure, still bufferable.
7. **Memory.** Bounded by the caps in section 3.8. The per-line tuple overhead is about 100 B per line; 256 MB of text is about 3M lines, far beyond expected.

## 6. Tests and acceptance

All tests are local and deterministic with no model calls, in `tests/codedev/buffer/`.

- **R1 round trip (property):** load + materialize + encode equals the input bytes for (a) every `.py`/`.md` in this repo, (b) CPython `Lib/` if present, (c) generated cases: CRLF, CR, mixed EOL, BOM, `# -*- coding: cp1252 -*-`, tabs, mixed tab and space prefixes, trailing whitespace inside and outside strings, under-indented triple-quoted strings, f-string multi-line, `\x0c` form feeds, `\u2028` inside strings, no final newline, empty file.
- **Edit locality:** for random single-region edits, the bytes outside the spliced span are unchanged (diff check).
- **Segmentation goldens:** decorators, leading and trailing comments, property/setter ordinals, overloads, nested classes, conditional defs in GLOBAL, inner functions not regions, async defs.
- **Anchors:** rebase across splices before, after and over; ring overflow → `expect` fallback → `STALE`; file-line anchors through other regions' growth.
- **Structural escalation:** an `edit` that adds a def needs the shell lock; refusal leaves the buffer unchanged; rename keeps the uid and leases and creates a tombstone; `move_region` re-prefixes only.
- **Locks:** the compatibility matrix; wait-die (a randomized fuzz of 64 owners × random claims, under a timeout, asserting no deadlock and correct BUSY/wait outcomes); sticky idle release; `release_owner`.
- **Concurrency:** 32 threads applying random edits to distinct regions of one file. The final materialized text equals a sequential replay in commit order, and disk equals the buffer after `barrier()`.
- **Flush:** atomicity (a subprocess killed mid-flush loop, then the file is checked to be old or new, never torn); a Windows locked-handle test (open without share-delete → retry → in-place fallback); symlink preserved; hardlink in-place; mode preserved (POSIX); orphan temp sweep.
- **External:** clean reload keeps uids; dirty three-way merge with one-sided and both-sided changes → `LOST_TO_EXTERNAL`; deletion → `FILE_GONE`; `pause_flush` + sweep.
- **Barrier:** waits only for versions dirty at call time (no starvation under a continuous writer); returns `FLUSH_FAILED` instead of hanging; `abarrier` never blocks the event loop (loop-lag assertion).
- **Benchmarks (acceptance gates, CI-informational):** commit < 1 ms p50 for a 50-line region; flush < 5 ms p50 for a 2k-line file; empty barrier < 50 µs.

## 7. Work items (disjoint file ownership; sizes: S < 200 LOC, M 200-500, L 500-900, excluding tests)

| batch | item | owns (create) | depends on | size |
|---|---|---|---|---|
| 0 | B0 pinned types and protocols | `scigent/codedev/__init__.py`, `scigent/codedev/buffer/__init__.py`, `scigent/codedev/buffer/types.py`, `tests/codedev/buffer/test_types.py` | none | S |
| 1 | B1 text codec: encoding, BOM, EOL map, line split, prefix/raw/trail trimming, string-interior detection, R1 | `…/buffer/textcodec.py`, `tests/…/test_textcodec.py`, `tests/…/test_roundtrip_corpus.py` | B0 | M |
| 1 | B2 Python segmenter: ast + tokenize regions, trivia ownership, ids and ordinals, structural signature diff | `…/buffer/segment_py.py`, `tests/…/test_segment_py.py` | B0 | L |
| 1 | B3 Fallback segmenters: Markdown headings, whole-file, unbufferable classifier, `Segmenter` registry | `…/buffer/segment_text.py`, `tests/…/test_segment_text.py` | B0 | S |
| 1 | B4 Anchors and edit logs: ring, rebase, text/line/file-line resolution | `…/buffer/anchors.py`, `tests/…/test_anchors.py` | B0 | M |
| 1 | B5 Lease manager: lock tree modes, wait-die, sticky idle, TTL, owner release | `…/buffer/locks.py`, `tests/…/test_locks.py` | B0 | M |
| 2 | B6 FileBuffer store: load, snapshot, ops, validation, escalation, `write_file` diff, `write_batch` | `…/buffer/store.py`, `tests/…/test_store.py`, `tests/…/test_concurrency.py` | B1-B5 | L |
| 2 | B7 Flusher, barrier, external detection, 3-way reconcile, temp sweep, `pause_flush` | `…/buffer/flush.py`, `…/buffer/reconcile.py`, `tests/…/test_flush.py`, `tests/…/test_reconcile.py`, `tests/…/test_barrier.py` | B0 (codes against the `FileBuffer` protocol; integration via B8) | L |
| 3 | B8 Registry singleton, LRU eviction, change-event dispatcher, wiring B6+B7, end-to-end tests, benchmarks | `…/buffer/registry.py`, `…/buffer/events.py`, `tests/…/test_registry_e2e.py`, `tests/…/bench_buffer.py` | B6, B7 | M |

Total: about 3.5-4.5k LOC plus tests. Batch 1 is five-way parallel, batch 2 two-way. Wiring into hooks, daemons, tools and capability profiles belongs to the owning sections, and touches none of the files above.

## 8. Open questions for the owner

1. **Q1. Lease scope default.** Regions an agent writes stay locked to it (sticky) until it is idle for 20 s or its turn ends. That is fleet-safe, but a waiting agent may get `BUSY`. The alternative locks only for the microseconds of each op, with conflicts caught by `ANCHOR_CONFLICT`/`STALE` checks, which is faster but lets two agents interleave edits inside one function. *Recommendation: sticky.*
2. **Q2. Ack timing.** Should a write return to the model after the in-memory commit (fastest; on a host crash an acked edit can be lost) or after its flush (about +1-5 ms; with no journal, no acked edit is ever lost short of power failure)? *Recommendation: after flush.*
3. **Q3. Disk wins on true conflicts.** When the same region changed both in the buffer (unflushed) and on disk externally, this plan keeps disk (you or git) and tells the agent its edit was lost. Confirm that disk should win, rather than the agent.
4. **Q4. Tree-sitter.** Non-Python code files are whole-file regions in phase 1. Adding a `tree-sitter` dependency (`tree-sitter-language-pack`, an optional extra) in phase 2 gives function-level regions for JS/TS/Go/Rust and others. Is that wanted, and which languages first?

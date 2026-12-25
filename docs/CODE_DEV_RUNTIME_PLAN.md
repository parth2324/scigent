# Code-dev runtime plan

Status: plan, synthesis r1 (2026-12-23). Planning only: no product code, tests or configs have
been changed. Grounded at commit `7385d94` (the uncommitted UI rounds E-H are on top of it).

This is the one document the owner reads. It condenses six plan sections, which stay as the
detailed reference:

| # | Section | Covers |
|---|---|---|
| 01 | [Persona and active directories](plans/code_dev/01_persona_and_active_dirs.md) | code-dev persona, active directory (logical cwd), child dir rule, prompt units, mode-0 limits, X3 proposal, UI/ledger/share |
| 02 | [Region buffer](plans/code_dev/02_region_buffer.md) | region model, byte-exact storage, anchors, region locks, flush-ASAP, external changes, crash story |
| 03 | [Daemons and autoscaling](plans/code_dev/03_daemons_and_autoscaling.md) | reader/writer/bash daemons per directory group, linear reactive autoscaler, global flush barrier |
| 04 | [Addressable graph](plans/code_dev/04_addressable_graph.md) | stable ids, regions vs nodes, deterministic resolution, incremental update, `code_*` tools, stdio server for arm C |
| 05 | [Benchmark](plans/code_dev/05_benchmark.md) | Track L (arms A/B/C/S, subscription-only `claude -p`), Track R (runtime, no model calls) |
| 06 | [Integration and batches](plans/code_dev/06_integration_and_batches.md) | one facade, the persisted columns, lifecycle hooks, authority, Qt, telemetry |

The sections were written in parallel and disagree in places (package names, tool names, who owns
the region partition, who flushes, where the barrier runs, the write boundary). Section 3.0 below
records how this synthesis settles each one. **Where this document and a section disagree, this
document wins**; the sections are not edited.

A critique pass has not been run yet. Risks are marked per component (section 4) and across
components (section 8).

Hard constraint, kept everywhere: **no pay-per-token API call**. Nothing in the runtime calls a
model. The benchmark drives only the `claude` CLI on the subscription and refuses to start under
API-key auth.

---

## 1. Overview

### 1.1 What gets built

A dedicated **code-dev persona** whose file access goes through a shared, in-memory **region
buffer** instead of the CLI's builtin file tools. Code is addressed by **stable ids** in a
deterministic **code graph** (function, class, method and per-file global regions). Per-directory
**daemons** apply writes, flush them to disk as soon as possible, serve reads, and run shell
commands in **persistent shells** behind a **flush barrier**. Every other persona keeps today's
simple builtin file access.

### 1.2 Runtime diagram

```
 Qt "New code session..." (folder picker)          sessions row (new columns)
            |                                       active_dir   (logical cwd; moves with cd)
            v                                       write_root   (user-set; children only narrow)
  code_dev persona  -- no SDK file builtins --      lineage_depth (stored at creation)
  (claude_code worker; CLI cwd stays the artifact dir; tools via in-process scigent_tools MCP)
            |
            |  every call resolves the CALLER's active dir (dispatch binding -> session row)
            |
   +--------+-------------------+-------------------------------+------------------------+
   |                            |                               |                        |
 change_directory      code_open / code_rel / code_find   code_edit / code_replace /   bash
 (moves active_dir;    (graph reads, ids rendered         code_insert / code_delete /   |
  ".." allowed)         relative to the active dir)       code_write_file/code_create   |
                        code_read / code_search /               |                       v
                        list_dir (buffer view)                  |              [GLOBAL FLUSH BARRIER]
   |                            |                               |               waits for every flush
   v                            v                               v               pending at call time
 ACTIVE DIR ---routes---> DAEMON GROUP (root = nearest ancestor dir with a group; nested dirs share)
                          |  reader pool  : graph + buffer reads (never touches disk for buffered files)
                          |  writer pool  : apply op under region locks -> flush-ASAP
                          |  bash pool    : persistent Git Bash / bash shells, subshell per call
                          |  autoscaler   : n_k = clamp(ceil(a_k + b_k * rate_k)), reactive only
                          v
        GRAPH (one per group root)  <--ChangeEvents + gen check--  REGION BUFFER (process-global,
        ids, edges, incremental                                    one FileBuffer per real path)
                                                                          |
                                                 flush: temp file + os.replace, CAS on disk stamp
                                                                          v
                                                                        DISK
                                           bash done -> sweep_external -> reconcile -> graph update

 Benchmark:  Track L  bare `claude -p` on task snapshots; arms A (builtins), B (Graphify),
                      C (addressable graph, stdio server), S (name lookup only); measures
                      localisation accuracy + tokens/tool calls/bytes/wall time.
             Track R  no model; drives the buffer and daemons directly: ack latency, flush lag,
                      lock wait, barrier wait, anchor-movement correctness, autoscale response,
                      crash-loss window (no journal), bash daemon vs process launch.
```

### 1.3 Why the active directory is scigent-side only

The CLI worker's cwd must stay the session artifact dir: `--resume` finds transcripts by cwd
(`claude_code.py:230`), fan-out fork requires the child cwd to equal the host's
(`spawn._host_fork_inputs`, `FanoutRequest.cwd` at `fanout.py:214`), and the system-prompt file is
written into the cwd (`fanout.py:737`). So the active directory is a **scigent-level logical cwd**
stored on the session row and used only by scigent tools. A `cd` never recycles the CLI process and
never touches the prompt cache.

### 1.4 Why the code-dev persona has no SDK file builtins

On the default path (`SCIGENT_PERSISTENT_SESSIONS` off, `config.py:1103`) there is **no PreToolUse
hook**: hooks are registered only in `worker_process.py:793-802`. Read builtins are auto-allowed
and never reach `can_use_tool` (spike S1c). A builtin `Read` would therefore read stale disk under
a pending buffer, and a builtin `Edit` would bypass region locks, with nothing able to notice. The
new `code_dev` capability profile has an empty builtin set; buffered tools and the bash daemon
replace them (open question Q3).

---

## 2. The owner's decisions and how the plan honours them

| Decision (as recorded) | How the plan honours it | Where |
|---|---|---|
| A dedicated code-dev persona enables the machinery; other personas keep simple file access. | New bundled `code_dev` persona and `code_dev` capability profile. `scigent_host`, `analyst` and the rest keep their profiles, builtins and `WritePolicy` unchanged; a science session is byte-identical (prompt golden pinned). | 01 3.1, 06 3.2 |
| The active directory behaves like a cwd, not a jail; `..` allowed like Linux. | Relative paths resolve against it; `..` collapses lexically like `cd -L`; reads go anywhere except the existing hard-deny prefixes. Approval, not possibility, is what a boundary controls: writes outside `write_root` ask (Q1). | 01 3.2, 06 3.3-3.4 |
| Sessions have an active directory; subagents get one equal to or a subdirectory of the parent's. | `active_dir` column. The equal-or-subdir check runs at the single child-minting seam, `StateDB.create_session` (legacy spawn, fan-out, Q-11 and fork all pass through it), plus a synchronous check in `delegate_*` validation so a bad dir errors immediately. | 01 3.6, 06 3.3 |
| The buffer is central for speed. | One process-global buffer; edits commit in memory (< 1 ms target) and are visible to every agent at once; reads never touch disk for buffered files. Track R measures the speed claim against a no-buffer baseline (W1). | 02 3.3, 05 Track R |
| Code-dev personas, and subagent execution generally, face limitations in step-by-step mode. | Hard mode-0 limits enforced in code (spawn asks, one child, child depth 1, iteration cap, per-turn file/write budget, shell classifier, bash pool 1, flush barrier at turn end). Inert until the autonomy mode is persisted core-side (X4/H5); the UI says so. Values are Q5. | 01 3.7, 03 3.4, 06 3.7 |
| Multi-agent edits on one file use region locks; the buffer is used even for a single writer. | Region leases over a FILE/GLOBAL/class-shell/region tree (intent and exclusive modes), wait-die on agent birth time, all locks of one op requested at once. Every code-dev write goes through the buffer, single writer or not. | 02 3.6 |
| Flush-ASAP. | No debounce. Each commit enqueues a flush; per file one in flight plus one coalesced follow-up. | 02 3.7, 03 3.3 |
| Bash, or any op touching the filesystem outside the buffer, waits for pending flushes (a barrier); buffered dev ops proceed freely. | A **global** epoch barrier: the op waits only for flushes pending at call time (cannot be starved), costs one integer compare when idle, and never blocks buffered ops. Applied inside the bash tool, in `execute_and_stub` for manifests marked `fs_effect: external`, and in PreToolUse where hooks exist. | 03 3.6, 06 3.5 |
| No journaling of the buffer; trust flush-ASAP. | No WAL, no sidecar. Optional ack-after-flush (Q7) makes "acked but lost" impossible short of OS/power failure. The crash window is measured (Track R W7) and an `unclean_shutdown` event makes a crash visible. | 02 3.12, 06 3.6 |
| Buffer storage by region (function/class level); module-level code in a per-file GLOBAL region; stored directly with basic whitespace trimming. | Python split by stdlib `ast` + `tokenize`: top-level defs, classes, and methods are regions; module-level code is `@global`; each region stored dedented with trailing whitespace and EOLs kept in sparse maps. Byte-exact round trip (invariant R1). | 02 3.1-3.2 |
| Write calls support anchor movement, which makes a fleet of writers safe. | Text anchors are region-scoped; line anchors are rebased through a per-region edit log and refused (`ANCHOR_CONFLICT`) if another writer rewrote those lines. Edits in other regions never move an anchor. The graph edit tools address by region id plus scoped text, never by line. | 02 3.5, 04 3.8 |
| Writer, reader and bash daemons, scoped per active directory, not per session; a nested directory shares its ancestor's daemons. | Daemon groups keyed by directory; requests route to the nearest ancestor-or-self group; creating a group at an ancestor absorbs the groups under it (invariant N: no nested groups). | 03 3.2 |
| Bash daemon = persistent shell, no process launch per call. | Pooled Git Bash (Windows) or `/bin/bash` shells; each call runs in a subshell with cwd, env and command passed as files, so no state leaks between calls and any shell serves any caller. | 03 3.4 |
| Autoscaling is reactive only (never pre-emptive, e.g. not because a child with the same dir was spawned), linear in request rate, tuned separately for the 3 kinds. | `attach` only bumps a refcount and spawns nothing; only real `submit` calls count as arrivals. Target `n* = clamp(ceil(a_k + b_k * rate))` per kind with hysteresis; separate constants per kind, tuned by a deterministic trace-replay simulator. One proposed deviation for bash (occupancy floor) is Q11. | 03 3.5, 3.7 |
| Graph code access is deterministic and addressable: a path resolves to its file node, a function to its exact body node; children/parent/callers/callees by stable id; no LLM-generated query parameters beyond an optional name lookup. | Id grammar `path::Class::method`; `code_open(id)` returns the exact current body from the buffer; `code_rel(id, rel)` takes an enum relation; the only free text is `code_find(name)`. Output is sorted and byte-identical for the same buffer state (pinned by a shuffled-order test). | 04 3.1-3.7 |
| It is benchmark arm C (A = default tools, B = query-style graph like Graphify, C = addressable graph), with an optional search-only arm. | Track L runs A, B (if Graphify is installed, Q19), C and S as bare `claude -p` runs that differ only in their MCP servers, verified per run from `system/init`. | 05 3.4 |
| Plan with high parallelism; the build is fanned out later, so batches need disjoint file ownership. | Six new-code tracks under disjoint directories, about 25 items in the widest wave; each existing file has exactly one integration owner. | section 6 |
| No pay-per-token API calls anywhere. | No model calls in the runtime. The bench reuses `worker_env.build_claude_worker_env`, refuses `api_key` auth, asserts the key/base-URL/Bedrock/Vertex variables are absent, and checks `apiKeySource == "none"` in every run's `system/init`. | 05 3.4 |

---

## 3. Design per component

### 3.0 Reconciliations made in this synthesis

| Topic | What the sections said | Settled as |
|---|---|---|
| Package layout | 01 `scigent/workspace/`, 02 `scigent/codedev/buffer/`, 03 `scigent/devd/`, 04 `scigent/codegraph/`, 06 `scigent/code_dev/` | One umbrella: `scigent/code_dev/` with subpackages `workspace/` (01), `buffer/` (02), `devd/` (03), `graph/` (04), plus the facade files at its top (06). Benchmark stays in top-level `bench/` (05). Tests mirror it under `tests/code_dev/<sub>/` and `tests/bench/`. The stdio server is `python -m scigent.code_dev.graph.mcp_stdio`. |
| Directory identity type | 01 `ActiveDir(logical, real, key, floor)`, 03 `DirKey(path, drive)`, 06 `DirKey(real)` | 01's `ActiveDir` (minus `floor`), pinned in `code_dev/interfaces.py`. `DirKey` is the string `normcase(realpath(p))` (`ActiveDir.key`). Logical path is what is stored and shown; the key is used for every identity check, pool key and lock key. |
| Write boundary | 01: immutable `active_dir_floor` = creation dir; 06: user-set `write_root` that children may only narrow | Column `write_root`: set to the creation directory by default, changeable **only by the user** (never by a tool; SOFT-2372 lesson), inherited by children and only narrowing. It is both the write-approval root and what 01 called the floor. Q1/Q2 decide the details. |
| Columns | 01: `active_dir`, `active_dir_floor`, `lineage_depth`; 06: `active_dir`, `write_root` | Three columns: `active_dir`, `write_root`, `lineage_depth`. One Alembic revision; who applies it is X6. |
| Region partition owner | 02: the buffer segments; 04: the graph owns `segment()` and the buffer must consume it | **The buffer owns segmentation** (02 `segment_py.py`, `segment_text.py`): it must guarantee the byte-exact round trip, string-interior handling and the lock tree. The graph consumes regions from `snapshot()` and extracts facts per region; 04's G1 segmenter is dropped. Both sections already agree on the shape: methods are regions, nested defs are not, conditional defs stay in the parent. |
| Id grammar | 02: `<abs_realpath>::<qualname>`, `::<GLOBAL>`, `C::<shell>`; 04: root-relative `pkg/m.py::C::m`, `::@global` | One grammar, `::` separator, reserved segments `@global` and `@shell` (class header, docstring and non-method body), `#k` for the k-th same-named def in a scope. The buffer keys regions by the absolute form; the graph's canonical form is relative to the group root; models see ids rendered relative to their active dir (`..` allowed), and `//` means root-relative. `graph.ids` owns the conversions. |
| Who flushes | 02: a buffer-owned flusher pool; 03: writer daemons plus a global `FlushLedger` | The **writer pool (03) executes flushes**; the **flush function itself (02 `flush.py`)** does materialize, pre-stat CAS, temp + `os.replace`, Windows retry and in-place fallback. The ledger (03) assigns global sequence numbers and drives the barrier. The writer pool keeps at least one worker while a flush is outstanding. |
| Barrier scope | 02/03: global; 06: owning root only | **Global**, by epoch snapshot (03). It is the only scope that matches "we cannot know what it touches"; the epoch snapshot keeps it cheap and unstarvable. |
| Barrier location | 02/03: PreToolUse fences; 06: inside tools plus `execute_and_stub`, because the default path has no PreToolUse | **Both, layered.** Always inside the `bash` tool and in `execute_and_stub` for any manifest marked `fs_effect: external` (works on every path). Additionally a PreToolUse fence for builtin file tools of other personas, which is effective only where hooks run (live path, fan-out, and X4's universal PreToolUse once it lands) (Q10). |
| Barrier timeouts | 02: 10 s; 03: 30 s tool / 25 s hook; 06: 60 s | 30 s inside tools; `min(30, PRE_TOOL_USE_HOOK_TIMEOUT_S - 5)` = 25 s inside hooks (a hook past 30 s fails closed with a generic message). |
| Tool names | 01 `code_read/...`, `graph_*`, `shell`; 03 `bash`; 04 `code_open/rel/find`, `code_edit/...`; 06 `dev_bash`, `graph_*` | Canonical surface in 3.6. Graph reads and id-addressed edits use 04's names; the shell is `bash` (03); file-level buffered tools are `code_read`, `code_search`, `list_dir`, `code_write_file`, `code_create`; `change_directory` (01). |
| Write authority check | 04: `WritePolicy.check_write`; 06: a new `authority.check` | `code_dev/authority.py` (06). `WritePolicy` is not on the code-dev path; the hard-deny prefixes are imported from `fs_policy.py` (made public as `DENY_PREFIXES`), not copied. |
| Turn-context line | 01: a contributor to throttling T1's UserPromptSubmit seam; 06: `TurnBinding.additional_context` | `active_dir_turn_lines(row)` (01) is the single renderer. It is delivered today through `additional_context`, which exists on both paths (`claude_code.py:938`); when T1's contributor registry lands it registers there instead. One authored home for the wording. |
| Graph-arm switch inside scigent | 01: bundled persona variants `code_dev_arm_*.yaml`; 06: config `SCIGENT_CODE_GRAPH_ARM` | Not needed for Track L, which is bare `claude -p`. For the later end-to-end phase, use 01's bundled variants: personas are authorization objects and must stay literal manifests. 06's arm config key is dropped. |
| Arm B lane | 06 Q5: external-MCP lane in scigent, or run outside | Track L already runs every arm outside scigent with `--mcp-config`, so no scigent lane is needed now. The external-MCP lane (T9, X26) stays its own project. |
| Mode-0 limits | 01: spawn asks, 1 child, depth 1, 24 iterations, 3 files/20 writes; 06: no subagents, one write batch, bash asks, writer cap 1; 03: bash pool 1 | One recommended table in Q5. |

### 3.1 Persona and active directory (01, 06)

**Persona.** New bundled `scigent/agents/_bundled/code_dev.yaml` plus
`prompts/code_dev.system_prompt.md` (identity only). Profile `code_dev` in
`agents/capability_policy.py`: `_PROFILE_BUILTINS["code_dev"] = frozenset()`,
`_PROFILE_META["code_dev"] = False`, pinned by the existing every-profile-has-a-row test.
`tool_reachable` mirrors `tool_scope`. Non-bundled persona roots are refused today, so the persona
must be bundled.

**Root personas.** Today nothing can create a non-host root session (`SessionCreateRequest`,
`SessionHost.create_session`, `CoreFacade.create_session` take no persona), and six `scigent_host`
literals would misclassify a code session (`host.py:164/308/1241`, `child_sessions.py:36`,
`prompt_assembly.py:309`, `registry.py:68`). One predicate, `ROOT_PERSONAS` / `is_root_persona()`
in `kernel/host_session.py`, plus `AgentManifest.root_selectable`, fixes both; a grep test catches
new literals. A session's persona stays fixed at creation; a science session becomes a code
session only by starting (or branching into) a new one.

**Active directory semantics.**
- Pure module `code_dev/workspace/active_dir.py`: `make_active_dir`, `resolve_path(cwd, raw)`
  (lexical `..` collapse then realpath; never raises; FUSE prefixes refused), `is_within`,
  `validate_child_dir`, `change_dir`, `display`, `relativize_for_share`.
- `current_active_dir()` ContextVar, bound per scigent tool call from the dispatch binding
  (`DispatchContext` gains `active_dir`), and per child `agent_id` on the fan-out bridge.
- A `cd` inside a `bash` command lasts for that command only (it runs in a subshell); the session
  moves only through `change_directory` or the UI.
- A missing directory makes tools return an explicit error and turns the UI chip to a warning.
  Nothing auto-moves the session.
- A code-dev root needs a directory at creation (folder picker; the host API refuses without one).
  Non-code sessions keep `NULL`, which reads as today's behaviour; no backfill.

**Model-facing text.** Two composed prompt units with one authored home each,
`scigent/prompts/units/active_directory.md` and `buffered_edits.md`, listed in the manifest's new
`prompt_units` field and composed in `compose_identity`, so `agent_defs` inherits them for native
children. They promise: an `ok` result means accepted; reads always show buffered state; `bash`
waits for pending flushes, so never sleep or "save"; never re-apply an edit unless an error or a
`flush_failed` notice says so; address regions by id, not line; do not edit through `bash`. A test
pins every tool name the units mention against the registry. Draft text is in 01 3.4.

**Per-turn line.** "Active directory: <path> (write root: <path>; buffer: N pending)", rendered by
`active_dir_turn_lines(row)` and delivered via `additional_context`; never in the system prompt,
which a live CLI reads once.

**Delegation and X3.** `delegate_task` / `delegate_parallel` gain an optional `active_dir`
(default: the parent's current dir). Proposed X3 resolution (Q4): code-dev children run on
substrate B only (a single `delegate_task` becomes a B fan-out of width 1), `lineage_depth` is
stored at creation, one rule `may_delegate(row, config, mode)` is called by spawn and the fan-out
gate, the code-dev cap is 1 now and 2 once deep fan-out lands. Deeper trees are cheap here because
the expensive shared state is keyed by directory, not depth.

**UI, ledger, share.** "New code session..." with a folder picker; an active-dir chip with a buffer
status dot in the composer row; code session cards show the last path components; subagent nodes
show their dir relative to the parent (`./src/kernel`). The ledger header shows the dir; delegation
nodes record the child's relative dir; no node per `cd`. Share export renders paths relative to the
root session's dir and reduces outside paths to `<outside>/basename`.

Risks: section 4.1.

### 3.2 Region buffer (02)

**Region tree.** FILE (lock root) -> `@global` shell, top-level defs, classes (each with an
`@shell` and child method/nested-class regions). Functions never have child regions; conditional
defs (`if TYPE_CHECKING:`) stay in the parent shell; decorators and an adjacent same-indent comment
block belong to the region; blank separators belong to the parent. Lines split on `\r\n`, `\r`,
`\n` only, never `str.splitlines`.

**Storage.** Each region kept dedented by its exact indent prefix; lines that do not share the
prefix, and every line inside a multi-line string, kept raw; trailing whitespace, per-line EOL
exceptions, encoding, BOM and final newline recorded, so the round trip is byte-exact (R1). An edit
changes only the bytes it replaces; moving a region between indent levels rewrites only the prefix.

**Writes.** `edit` (anchor in region), `replace_region`, `insert_region` (by position `start`,
`end`, `before:<id>`, `after:<id>`), `delete_region`, `rename_region`, `move_region`,
`edit_global`/`edit_shell`, `write_file` (diffed into per-region ops, so a whole-file write
conflicts only where it really changes something), `create_file`, and an all-or-nothing
`write_batch`. Each op validates by parsing the smallest top-level unit; a syntax error is
rejected unless `allow_invalid`. A change that alters structure escalates to the container's shell
lock, all or nothing.

**Anchors.** Text anchors match inside one region. Line anchors are rebased through a 256-entry
edit log per region; overlapping another writer's change gives `ANCHOR_CONFLICT`; too old falls
back to an expect hash, else `STALE`.

**Locks.** A per-file mutex makes each op atomic (never held across I/O). Region leases on top:
IS/IX/S/X over the lock tree; inserting a method takes the class shell, so it does not conflict
with edits to sibling methods. Leases are sticky until 20 s idle, turn end (`Stop`/`SubagentStop`
-> `release_owner`) or owner death (Q6). Deadlock-free by wait-die on `born_at`: older requesters
wait up to 15 s, younger ones get `BUSY{holders, idle_for}` at once.

**Visibility.** A write is visible to every agent when `apply()` returns, before flush. One
`FileBuffer` per real path in the whole process, shared across sessions, directories and groups.

**Flush.** See 3.3 (executed by the writer pool). Pre-stat compare-and-swap against the recorded
disk stamp; symlinks written through to the target; hardlinked files written in place; temp file in
the same directory, then `os.replace`; Windows `PermissionError` retried, then an in-place
fallback that is logged and counted; a failure leaves the file dirty and surfaces as
`FLUSH_FAILED`. Ack after flush is the recommended default (Q7).

**External changes.** Detected on read (throttled stat), before each flush, after each bash command
(`sweep_external`), and by `notify_external` hints. A clean buffer reloads keeping region uids; a
dirty one merges three ways by region with disk winning on a both-sides change, and the losing
agent's next result carries `LOST_TO_EXTERNAL{region, our_text}` (Q8). Deleted file gives
`FILE_GONE`.

**Other files.** Markdown splits by heading; any other decodable text is one `@global` region;
notebooks, binaries, undecodable or > 4 MB files are write-through (barrier, atomic write,
notify). Tree-sitter languages are phase 2 (Q15).

**Crash story.** Lost on a host crash: ops committed but not yet replaced on disk, about the last
few ms per file; with ack-after-flush, no acked op. Torn files are impossible except via the logged
in-place fallback. Orphaned temp files are swept at start. `fsync` is an option, off by default.

**Change events.** `subscribe(cb(ChangeEvent))` on a dispatcher thread, never under the file
mutex; feeds the graph and the UI.

Risks: section 4.2.

### 3.3 Daemons, autoscaling and the barrier (03)

**Process model.** Reader and writer daemons are asyncio worker tasks with a bounded `devd-io`
thread pool, all in the core process on one new `devd` `LoopThread` (the class at
`worker_process.py:316`). They must be in-process: the buffer is in-memory and every scigent MCP
handler already runs in the core, for host turns and fan-out process B alike (`fanout.py:833`).
Bash daemons are OS processes. Callers hop to the devd loop with `asyncio.wrap_future`, so no SDK
loop blocks.

**Groups.** `DaemonRegistry.attach(active_dir, holder)` only bumps a refcount and spawns nothing.
`submit(kind, active_dir, request)` routes by the dir carried on each request (so a mid-turn `cd`
is race-free) to the longest ancestor-or-equal group root. Creating a group at an ancestor
absorbs the groups below it: their idle workers and shells move over and their rate histories are
summed. Siblings stay separate until something attaches at their common parent. Idle groups retire
after 300 s with no holders, queue or outstanding flushes. A root like `C:/` works but is logged.
Per-caller deficit round-robin keeps one agent from starving another.

**Writer pool.** Executes buffer ops and flushes. The buffer enqueues each committed file on the
global `FlushLedger` (global monotonic seq); per file one flush in flight, later enqueues coalesce
into one follow-up at the newest content; the low watermark advances over the contiguous resolved
prefix.

**Bash daemon.** Tool `bash(command, timeout_ms=120000 (max 600000), description, cwd=None,
env=None, allow_stale=False)`. Shell discovery on Windows follows the CLI (Git Bash). Each call:
subshell, `cd` to the per-call cwd (default the caller's active dir; `..` allowed), env from a
NUL-separated file, command from a file, stdin `/dev/null`, output to a file, done-line with a
128-bit nonce. Output capped at 30k characters with the full log spilled under the session's
artifact dir. Timeout or Stop kills the whole shell tree (`proc_tree`) and respawns the shell; a
dead shell returns `shell_died` and is never retried automatically. Env is the scrubbed worker env
(`build_worker_env`), pinned by a test. Shells are recorded in `worker_processes` as
`kind='dev_bash'`, so the existing boot reconcile reaps orphans. The tool maps to `command` in
`gates._FUSE_SCOPED_TOOLS`, so `evaluate_bash`, FUSE scope and the broker see what they see for
builtin Bash today. Background bash is deferrable.

**Autoscaler.** Pure `decide(params, state, now, rate, busy, queued, outstanding_flushes)`, ticked
every 250 ms per (group, kind). Target `n* = clamp(ceil(a_k + b_k * rate), min_k, max_k)`, where
`b_k` reads as mean service time over target utilisation. Scale-up immediate (bash at most one
shell per second, each admitted by the RAM semaphore as cost kind `bash_shell`); scale-down one
idle worker per hold period, never a busy one. Starting constants per kind are tabled in 03 3.5;
tuning replays recorded traces through `decide` in a deterministic simulator. RAM policy
`NO_FANOUT` caps each kind at 1; red memory pressure retires idle shells.

**Barrier.** `fence()` snapshots `target = last_seq` and waits until every seq up to it is resolved
(flushed, coalesced or failed). Later flushes never extend the wait. Where it runs and its
timeouts are in 3.0. What the agent sees: nothing under 50 ms; a `waited_ms` header on bash; a UI
"waiting on flushes" activity over 1 s; an explicit `flush_failed` (command not run unless
`allow_stale=true`, Q9) or `barrier_timeout` error. After the op, `sweep_external` re-stats
resident files, then the buffer reconciles and the graph updates.

**Lifecycle.** Park: stop admitting bash, finish in-flight up to the park bound, writers drain
before the checkpoint. Shutdown (`close_all`): drain flushes (10 s bound), kill shells, report
losses. A dead devd loop restarts once; on a second failure code-dev tools error and the fence
degrades to a no-op with a loud log, so it can never deadlock other personas.

Risks: section 4.3.

### 3.4 Addressable graph (04)

**Ids.** `pkg/mod.py` (file), `pkg/` (dir), `pkg/mod.py::@global`, `pkg/mod.py::Class::method`,
`::@shell`, `#k` for duplicates, `ext:dotted` for external modules (edge targets only). Accepted
relative to the caller's active dir (with `..`), root-relative with `//`, absolute, or
`file.py:123` in `code_open` (resolves to the innermost node and names it). Rendered relative to
the caller's active dir.

**Nodes vs regions.** Regions come from the buffer (3.0). Nested defs are graph nodes addressed
inside their parent region; editing one locks the parent region.

**Construction.** Lazy on the first graph call for a root (reactive rule); concurrent first calls
share one build; a call that would wait over 10 s returns a partial answer marked `building (n/N)`.
Enumeration via `git ls-files -co --exclude-standard` through the bash daemon when in a work tree,
else a walk with fixed excludes. Python phase 1 uses stdlib `ast` per region.

**Resolution.** Module map from source roots and `pyproject.toml`; per-file binding tables with
re-export chains (5 hops, cycle guard). Seven call rules: rules 1-5 exact (nested scope, module
binding, module attribute, `self`/`cls`/`super()` along in-repo MRO, `Class.m`); rule 6 inferred
(unknown receiver but a unique method name in the root, Q12); rule 7 no edge, counted as
`+k unresolved call sites`. USES (def-use) exact only, on request.

**Freshness.** The graph reads text only through the buffer, so unflushed writes are visible. A
body edit re-extracts one region; a change to defined names re-resolves only the affected names
and importers. Every file record stores the buffer generation it was built from; a read that sees
a newer generation re-extracts first, which gives read-your-writes even though change events are
asynchronous, and self-heals a lost event. Disk-side changes arrive through the post-bash sweep
(stat compare plus `git status --porcelain -z`) and a per-file stat guard on `code_open`.
Snapshots are immutable and copy-on-write; readers never block.

**One graph per daemon root.** A nested active dir shares its ancestor's graph. A path outside the
root opens as a `detached` single-file node whose structural answers say "scope: this file only".
When groups are absorbed, the graph re-bases ids by prefix without a full re-parse.

**Benchmark entry.** `python -m scigent.code_dev.graph.mcp_stdio --root DIR [--mode
full|search_only] [--index DIR] [--no-edit]` serves the read tools from a disk-backed text source,
for arms C and S; `--build-only` prints index stats and timing (05's `build_index`). With
`SCIGENT_GRAPH_TELEMETRY=<file.jsonl>` it appends one record per call (tool, args, result bytes,
node ids, paths, latency).

**Reuse vs build.** Graphify stays arm B, not a dependency (it reads disk and is name-queried).
The Claude Code LSP is off in our workers (`plugins=[]`, `claude_code.py:236-237`); it is a
complement and possible precision oracle, not the substrate. Serena is excluded (GPL, writes disk).
jedi is an optional later resolver for rule 6. The core is built in-house: about 3.2k lines.

Risks: section 4.4.

### 3.5 Benchmark (05)

**Track L (model in the loop, subscription only).**
- Task snapshots are history-free (`git archive` into a fresh one-commit repo outside `TARA_v2/`),
  because a worktree exposes the fixing commit through `git log --all`. CLAUDE.md loading is off via
  the hermetic env; a nonce canary verifies it once per run.
- Tasks: structural questions (def, callers, callees, importers, two-hop reverse deps, env readers,
  subclasses, call paths) with gold from an **independent** conservative AST resolver
  (`gold_static.py`, not arm C's extractor) admitted only if every lexical occurrence of the target
  name is accounted for; deterministic test-backed mutation tasks (traceback frames inside the gold
  function removed); mined history tasks, which start nearly empty (18 bulk commits today, Q17).
- Arms: identical builtins (Read, Grep, Glob, Bash) and identical everything else; only the MCP
  config differs. A per-arm `system/init` fingerprint must show A and C differ only in MCP entries.
  No "use the graph" text anywhere.
- Runner: `claude -p --output-format stream-json --json-schema ...`, Williams/ABBA order from a
  precomputed schedule, stable run ids, append-only `runs.jsonl`, resume. Usage limits detected from
  the stream: the run is discarded and retried at the same position after the reset. Each run
  yields one usage sample, which drives a guard (stop at 85% of the 5-hour window, 70% weekly;
  Q18).
- Metrics: file/function Acc@k, recall, MRR, all-gold, path validity; tool calls by type, files
  read, bytes returned, first-gold-touch step; four token classes, turns, wall time, tokens per
  correct answer; null-task runs for the fixed cost of idle tool schemas.
- Statistics: cluster bootstrap, Wilcoxon and Holm; pre-registered primary endpoints (Q20).
- Sizing: smoke 8 runs, pilot 24 tasks x 3-4 arms x K=1, main about 60 tasks x K=2 sized from the
  pilot; the report projects usage windows before the owner starts the main run.

**Track R (runtime, no model calls).** Seeded workloads W1-W9 at the in-process API (L0) and
through the MCP handlers (L1): single-writer vs a no-buffer baseline, disjoint and contended
multi-writer, anchor movement against a serial oracle, bash barrier wait, nested-dir autoscaling,
a kill test measuring acked-but-unflushed loss without a journal, trace replay, bash daemon vs
process launch. Correctness violations block CI from day one; speed baselines come from the first
measurement. Workloads start against a fake buffer and switch to the real one later.

**Later phase, not in this build:** end-to-end runs of the code-dev persona through scigent at
autonomy mode 3, then a public SWE-style subset.

Note: Track L measures whether **graph access** helps an agent with builtins. The in-scigent
code-dev persona (no builtins, buffer) is only measured in the later end-to-end phase and in
Track R.

Risks: section 4.5.

### 3.6 Integration, facade and canonical tool surface (06)

**One facade.** Gateway, tools and Qt touch only `CodeDevRuntime` (`get_runtime()`, lazy process
singleton): `attach`, `move`, `detach`, `barrier`, `status`, `subscribe` (coalesced to 250 ms),
`flush_session`, `shutdown`. It composes buffer, daemon registry and graph services and has no
algorithms of its own.

**Authority.** Pure `code_dev/authority.py: check(op in read|write|bash|cd, path, view, mode) ->
Decision`: reads and `cd` anywhere except hard-deny prefixes; writes inside `write_root` allowed,
outside ask through the broker (denied with a clear message until X4 exists); `bash` runs
`command_policy.evaluate_bash` first, then the mode rule. Broker and mode come through
`code_dev/x4_adapters.py`, stubbed (deny / `None`) until X4/H5 land.

**Lifecycle hooks** (`gateway/runner.py`): `attach` in `get_or_create_agent`, `detach` in
`close_session` / `_on_evict` / `stop_session`, `shutdown(flush_timeout_s=10)` in `close_all`
before CLI teardown, and boot reconcile of `dev_bash` rows. A marker file in
`SCIGENT_HOME/run/` lets the next boot emit `code_dev.unclean_shutdown` (no data, just the fact).

**Telemetry.** One vocabulary in `code_dev/events.py` (attach/detach, daemon.scale, flush,
flush_failed, barrier_wait, lock_conflict, anchor_reject, authority_deny, shutdown,
unclean_shutdown); ids and counts only; a structural test pins every emitted name.

**Canonical tool surface (code-dev persona, all `scigent_tools` MCP manifests).**

| Tool | Owner | Notes |
|---|---|---|
| `change_directory(path)` | 01 | `{ok, active_dir, previous}`; never touches disk |
| `code_read(path, offset?, limit?)` | 06 + 02 | buffered file read with file line numbers; disk for unbufferable files |
| `code_search(pattern, root?, glob?)` | 06 + 02 | lexical search over buffer view (buffered files) and disk (others); default root = active dir |
| `list_dir(path?, depth?)` | 06 | listing, default root = active dir |
| `code_write_file(path, text, force?)` / `code_create(path, text)` | 06 + 02 | whole-file write diffed into region ops / new file |
| `code_open(id, view, max_lines)` | 04 | exact body, outline or signature by id |
| `code_rel(id, rel, depth, page)` | 04 | children, parent, callers, callees, importers, imports, bases, subclasses, uses, used_by |
| `code_find(name, kind, page)` | 04 | the only free-text entry; arm C and S |
| `code_edit(id, old, new, expect_gen?, all?)` | 04 | old-string unique within the node |
| `code_replace(id, text, expect_gen?)` | 04 | whole node; may rename |
| `code_insert(anchor_id, where, text)` | 04 | before / after / end_of |
| `code_delete(id, expect_gen?)` | 04 | |
| `bash(command, timeout_ms, description, cwd?, env?, allow_stale?)` | 03 | barrier first, then a pooled shell |
| delegation tools, `memory`, `load_skill`, web tools | existing | children are also `code_dev` |

All graph and buffer read manifests are `volatile: true` (never served from the tool cache) and
carry `max_result_size_chars`. New manifest field `fs_effect: none|buffered|external` (default
`none`); a structural allowlist test asserts every manifest whose implementation can touch disk
declares `external`.

---

## 4. Risks per component

(Detailed mitigations are in each section; a critique pass comes later.)

### 4.1 Persona and active directory
- **Builtin leak.** Anything re-granting `Read`/`Edit`/`Bash` to `code_dev` (an ad-hoc child
  manifest, a profile mix-up) silently bypasses buffer and barrier. Mitigation: a test pins the
  empty builtin set; the fan-out gate denies native file tools for `code_dev` children.
- **Self-granted write authority** (a repeat of SOFT-2372). No tool may take `write_root`; a test
  asserts no manifest exposes it.
- **Missed `scigent_host` literal** makes a code session behave like a machine-driven row. Grep test.
- **Windows paths** (case, drive letters, `\\?\`, UNC, junctions, symlink logical vs real). Key on
  `normcase(realpath)`; tests run on Windows.
- **Mode-0 limits too tight** (a rename across 4 files is one logical step). All numbers are config.
- **Mode limits inert until X4/H5** persists the mode core-side. Visible in the UI.

### 4.2 Region buffer
- **TOCTOU** between pre-stat and `os.replace` can overwrite an external write that lands in the
  gap. Narrowed by flush-ASAP, the post-bash sweep and `pause_flush` for git/formatter commands;
  not eliminated.
- **Windows replace failures** (AV, indexers, open editors) fall back to a non-atomic in-place
  write; counted in telemetry.
- **Comment ownership heuristics** occasionally attach a banner comment to the wrong region:
  byte-exact anyway, but surprising to the model.
- **Sticky leases** can make a fleet wait (Q6).
- **`ast` version skew**: syntax newer than the host Python leaves a file unparsed (single region).
- **Shell edits racing buffered writes** (`sed -i` after the barrier, then a late buffered write to
  the same region) are caught only by the CAS at flush; the prompt unit forbids editing through
  bash.

### 4.3 Daemons and barrier
- **GIL / UI jank**: daemons share the core process with Qt. Global `devd-io` cap of 32; heavy
  graph builds may move to a subprocess.
- **Global fence latency** under heavy multi-repo writing. Revisit only if p95 waits exceed 200 ms
  (weakening scope would be an owner decision).
- **Hook-timeout interplay**: a fence near 30 s in PreToolUse fails closed with a generic message;
  the 25 s budget and own deny text prevent it.
- **Windows shell semantics**: MSYS path conversion, missing Git Bash (tool hidden, X5 "works or
  hidden"), MSYS pid vs Windows pid. Spike S-D1 settles the unknowns and whether pooling pays off.
- **Rate-linear starvation behind long commands** (Q11).
- **Bash env leak**: the shell must use the scrubbed worker env; pinned by a test.

### 4.4 Graph
- **No accuracy gain over grep** (the research predicts modest gains for frontier models). The
  value case is efficiency and lock-safe id-addressed edits; the benchmark measures calls, bytes and
  first-gold-touch, not only accuracy.
- **Python dynamism** (decorators, `getattr`, DI) hides callers; explicit unresolved counts tell the
  model to grep.
- **`#k` id instability** on deletes; alias table and `expect_gen` refusals surface it.
- **Cold build latency** on large repos (target < 5 s for the scigent package); lazy, partial
  answers, process-pool fallback, optional derived cache in phase 2.
- **Idle tool-schema token cost** of 7 graph tools plus the file tools; measured by null tasks.

### 4.5 Benchmark
- **Gold circularity** for structural tasks; independent extractor plus lexical closure; the
  `ambiguous` stratum is reported separately, but the filter biases toward statically clean code.
- **Too little mineable history**; mutation tasks stand in, reported per stratum.
- **Silent API billing**; startup refusal under `api_key`, env assertions, `apiKeySource` check.
- **Usage collision with the owner's own work**; guard defaults, sequential runs, projection first.
- **CLI drift**; stream and init shapes pinned by mock-API tests on CLI 2.1.354. The CLI was not on
  PATH when 05 was written, so those field names are unverified until the first `cli`-marked test.
- **Underpowered accuracy**; expected and framed as efficiency superiority plus accuracy
  non-inferiority.

### 4.6 Integration
- **Hot shared files** (`spawn.py` 6.2k lines, `runner.py`, `state/db.py` 9.6k lines,
  `kernel/agent.py`) are also edited by X3/X4/X1 work. Edits are kept to argument plumbing and a
  handful of call lines; each file has one owner here.
- **Qt contention** with the uncommitted UI rounds E-H; the Qt item waits for that commit.

---

## 5. Pinned interfaces

Pinned in Wave 0 (section 6). The provider's definition is the contract; consumers code against
it, using fakes until the provider lands.

| Interface | Provider | File | Consumers |
|---|---|---|---|
| `ActiveDir(logical, real, key)`, `DirKey` (= key string), `Owner(session_id, agent_id, born_at)`, `BarrierOutcome`, `BufferStatus`, `CodeDevRuntime` Protocol (incl. `flush_session`), canonical tool-name constants, error-code strings | K0 | `scigent/code_dev/interfaces.py` | all |
| Event vocabulary and `emit_*` helpers | K0 | `scigent/code_dev/events.py` | all |
| `broker_ask(...)` (stub: deny), `get_mode(session_id) -> int|None` (stub: None) | K0 | `scigent/code_dev/x4_adapters.py` | authority, step policy, devd mode clamp |
| `resolve_path`, `is_within`, `validate_child_dir`, `change_dir`, `display`, `relativize_for_share` | WS1 | `code_dev/workspace/active_dir.py` | buffer tools, graph ids, devd, state, share |
| `current_active_dir()` ContextVar | WS1 | `code_dev/workspace/context.py` | every code-dev tool handler |
| `may_delegate(row, config, mode)`, `StepBudget.charge(session_id, turn_id, path_key)`, `STEP_LIMITS` | WS2 | `code_dev/workspace/{depth,step_policy}.py` | spawn, fan-out gate, writer tools |
| `active_dir_turn_lines(row)` | WS3 | `code_dev/workspace/turn_context.py` | claude_code `additional_context`; later T1 contributor registry |
| `BufferRegistry` (`open`, `snapshot`, `resolve`, `apply`, `write_batch`, `claim`, `release`, `release_owner`, `notify_external`, `sweep_external`, `pause_flush`, `subscribe`), `RegionView`, `FileSnapshot`, anchors, `WriteResult`, `ChangeEvent` | BUF0 | `code_dev/buffer/types.py` | devd writer/reader handlers, graph, file tools, Track R |
| `flush_file(path) -> FlushOutcome` (materialize, CAS, atomic replace), `disk_fingerprint(path)`, `on_flush_result(...)`, `reconcile_external(paths|None)` | BUF0 (sig), BUF7 (impl) | `code_dev/buffer/{types,flush,reconcile}.py` | devd writer pool and ledger |
| `DaemonRegistry` (`attach`, `detach`, `submit(kind, active_dir, req)`, `group_for`, `gauges`), `register_handler(kind, op, fn)`, `FlushLedger` (`enqueue -> FlushTicket(seq)`, `last_seq`, `resolved_through`, `wait_resolved`), `fence()`, `pre_tool_use_fence(hook_input)`, `after_external_op(scope)` | DV (sigs in K0 Protocols) | `code_dev/devd/{registry,ledger}.py` | runtime, tools, hooks, graph, Track R |
| `autoscale.decide(...)`, `AutoscaleParams`, `RateWindow`, `AutoscalePolicy.override_max(kind, tree_root)` | DV1 | `code_dev/devd/autoscale.py` | registry, replay simulator, Track R |
| Id grammar: `to_canonical`, `render`, `parse`, `is_region_id`, `to_region_id(canon, root)` | GR0 | `code_dev/graph/ids.py` | buffer (absolute form), tools, bench |
| `Node`, `Edge`, `Kind`, `Rel`, `RegionRef`, `FileRecord`, `GraphSnapshot`, `TextSource` Protocol | GR0 | `code_dev/graph/model.py` | graph internals, tools, bench oracle |
| `GraphService` (`resolve(id) -> RegionRef`, `innermost(file_id, line)`, `on_change(ChangeEvent)`, `sweep()`) | GR6 | `code_dev/graph/service.py` | runtime, tools, bash post-op |
| `mcp_stdio` CLI and `SCIGENT_GRAPH_TELEMETRY` record | GR9 | `code_dev/graph/mcp_stdio.py` | Track L arms C/S |
| `RuntimeMetricsSink` (ack, flush_start, flush_done, lock_wait, barrier_wait; no-op default) | BUF0 + DV (sigs in K0) | `interfaces.py` | Track R |
| Session columns `active_dir`, `write_root`, `lineage_depth`; `StateDB.create_session(..., active_dir, write_root, lineage_depth)` with inheritance/validation; `set_session_active_dir`, `set_session_write_root` | I3 | `state/models.py`, `state/db.py` | host, gateway, Qt, runtime |
| `authority.check(op, path, view, mode) -> Decision`; `session_dir.resolve(session_id) -> ActiveDirView(active_dir, write_root, root)` | RT1, RT2 | `code_dev/{authority,session_dir}.py` | tools |
| Manifest field `fs_effect` | I4 | `tools/format.py` | `execute_and_stub`, structural test |
| `ROOT_PERSONAS`, `is_root_persona`; `AgentManifest.root_selectable`, `.prompt_units`; `load_prompt_unit(name)` | I1, I2 | `kernel/host_session.py`, `agents/registry.py`, `kernel/prompt_assembly.py` | host, gateway, Qt, agent_defs |
| Qt: `SessionSummary.active_dir/.write_root`, `ChildSummary.active_dir`, `CodeDevStatus`, `CoreFacade.create_session(persona, active_dir)`, `.set_active_dir`, `.set_write_root`, `.get_code_dev_status`, `EventHub.code_dev_status` | I8 | `platforms/qt/contracts.py` | Qt widgets, fake core |
| `bench.scigent_loc.isolation.build_bench_env()` / `verify_init()`; `bench.runtime.workloads` | BN-I, BN-RT | `bench/` | any live test; buffer/devd stress tests |

External dependencies (not built here): X4/T2 broker categories `spawn`, `write_outside`, `shell`,
`code_read` (auto-allow in every mode), `code_write` (write row) and the ancestor walk; X4/H5
persisted mode `effective_mode(session_id)`; throttling A's `FanoutPolicy`, `try_acquire`,
`add_pressure_listener`, park ordering (devd drains first); X6's migration runner and real-PG CI
job.

---

## 6. Build batches

Rules: every item owns its files exclusively (tests included); new-code tracks live in disjoint
directories; every **existing** file is edited by exactly one integration item. Sizes: S < 250,
M 250-600, L 600-1000 lines including tests. Reviewers fan out per wave after implementation.

Track legend: **K** core/facade (06), **WS** workspace (01), **BUF** buffer (02), **DV** daemons
(03), **GR** graph (04), **BN** benchmark (05), **RT** runtime composition and file tools (06),
**I** integration into existing files.

### Wave 0: pins (4 parallel, small)

| Item | Files owned | Size | Acceptance |
|---|---|---|---|
| K0 | `scigent/code_dev/__init__.py`, `interfaces.py`, `events.py`, `x4_adapters.py`; `tests/code_dev/test_interfaces.py`, `test_events_vocab.py` | S | imports clean; pyright on Protocols; vocabulary test scaffold; tool-name constants match 3.6 |
| BUF0 | `code_dev/buffer/__init__.py`, `types.py`; `tests/code_dev/buffer/test_types.py` | S | types and error codes match 02 3.14 with the 3.0 id grammar |
| GR0 | `code_dev/graph/__init__.py`, `ids.py`, `model.py`; `tests/code_dev/graph/test_ids.py` | S | id parse/render round trip incl. `..`, `//`, absolute, `file:line`, Windows case |
| BN0 | `bench/__init__.py`, `bench/common/*`, `bench/scigent_loc/{__init__,schema}.py`, `tests/bench/conftest.py`, `pyproject.toml` (pytest `pythonpath` + `bench_live` marker only) | S | schema round trips; pytest collects `bench` |

### Wave 1: leaf modules, all new files (about 25 parallel)

| Item | Files owned | Size | Depends | Acceptance |
|---|---|---|---|---|
| WS1 | `code_dev/workspace/{__init__,active_dir,context}.py`, tests | M | K0 | resolve/`..`/symlink/Windows/NUL/FUSE cases; equal/sub/sibling/parent/symlink-escape child checks |
| WS2 | `code_dev/workspace/{step_policy,depth}.py`, tests | M | K0 | per-turn reset; caps; mode 1-3 no-op; `may_delegate` matrix |
| RT1 | `code_dev/authority.py`, tests | S | K0 | op x inside/outside write root x deny prefix x mode matrix |
| BUF1 | `buffer/textcodec.py`, tests incl. round-trip corpus | M | BUF0 | R1 over repo, CPython `Lib/` if present, generated edge cases |
| BUF2 | `buffer/segment_py.py`, tests | L | BUF0 | segmentation goldens (decorators, comments, `#k`, nested classes, conditional defs) |
| BUF3 | `buffer/segment_text.py`, tests | S | BUF0 | Markdown headings, whole-file, unbufferable classifier |
| BUF4 | `buffer/anchors.py`, tests | M | BUF0 | rebase before/after/over; ring overflow -> expect -> STALE |
| BUF5 | `buffer/locks.py`, tests | M | BUF0 | compatibility matrix; wait-die fuzz (64 owners, no deadlock); sticky idle; release_owner |
| BUF7 | `buffer/flush.py`, `buffer/reconcile.py`, tests | L | BUF0 | atomic (kill mid-flush, never torn); Windows locked-handle retry and fallback; symlink/hardlink/mode; CAS; 3-way merge; orphan temp sweep |
| DV0 | spike S-D1, scratch only | S | none | shell latency, tree kill of MSYS grandchildren, idle RSS recorded in 03's changelog |
| DV1 | `devd/autoscale.py`, tests | S | K0 | determinism; hysteresis; outstanding-flush floor; affine in rate; attach/absorb produce zero arrivals |
| DV2 | `devd/pool.py`, tests | M | K0 | DRR fairness; per-caller caps; idle-only retirement; ContextVar propagation |
| DV3 | `devd/ledger.py` (seq, watermark, coalescing, `fence`, `pre_tool_use_fence`, `after_external_op`), tests | M | K0, BUF0 | out-of-order watermark; no starvation under continuous enqueue; failed/timeout outcomes; hook fence never raises and denies within 25 s |
| DV4 | `devd/bash_shell.py`, `devd/shell_discovery.py`, tests | L | K0 | adversarial framing; per-call isolation; `/dev/null` stdin; timeout kills grandchildren and respawns; exit 130 on interrupt; env equals scrubbed worker env |
| GR2 | `graph/extract.py`, tests | M | GR0 | facts per region: defs, imports, call shapes, bases, loads, local bindings |
| GR3 | `graph/render.py`, tests | S | GR0 | golden renders; caps; no-match/renamed messages; `scope:` header |
| GR4 | `tests/code_dev/graph/fixtures/mini_repo/**`, `conftest.py` (fake TextSource, fake buffer) | S | GR0 | fixture covers re-exports, star import, MRO, setter `#2`, syntax-error, CRLF, non-UTF-8 |
| BN-M | `bench/scigent_loc/{mine_history,leakcheck}.py`, tests | M | BN0 | leak cases |
| BN-U | `bench/scigent_loc/mutate.py`, tests | M | BN0 | only failing, importable mutants kept |
| BN-S | `bench/scigent_loc/{gold_static,structural}.py`, fixtures, tests | L | BN0 | known gold on minirepo; closure filter drops `getattr` case |
| BN-I | `bench/scigent_loc/{snapshot,isolation,arms}.py`, tests (incl. `cli`-marked) | M | BN0 | no API key reaches child; `apiKeySource` pinned on mock API; history-free snapshot |
| BN-T | `bench/scigent_loc/{transcript,metrics}.py`, stream fixtures, tests | M | BN0 | scoring on hand-written traces |
| BN-X | `bench/scigent_loc/{stats.py,prereg.yaml}`, tests | M | BN0 | bootstrap and power on known distributions |
| BN-RT | `bench/runtime/**` (workloads, fake buffer, driver, report, baselines), tests | L | BN0, BUF0 | W1-W9 run at L0 on the fake buffer; W4/W7 correctness suites green |
| I1 | `agents/capability_policy.py`, `agents/registry.py` (`root_selectable`, `prompt_units` fields), `kernel/host_session.py`, `kernel/fs_policy.py` (public `DENY_PREFIXES` alias only), `agents/_bundled/code_dev.yaml`, `agents/_bundled/prompts/code_dev.system_prompt.md`, `tests/test_capability_matrix.py`, `tests/test_agents_registry.py` | M | K0 (tool names) | `code_dev` row with empty builtins pinned; persona loads; `ROOT_PERSONAS` equals the `root_selectable` set; registry tests gate tool names against placeholders until tools land |
| I2 | `kernel/prompt_assembly.py`, `delegation/agent_defs.py` (unit passthrough), `scigent/prompts/units/{active_directory,buffered_edits}.md`, `tests/prompt_assembly/*` | M | I1 field names | units compose in order; missing unit raises; one authored home; science prompt golden unchanged |

I1 and I2 edit existing files but nobody else touches them, so they can run in Wave 1.

### Wave 2: assemblies (new files)

| Item | Files owned | Size | Depends | Acceptance |
|---|---|---|---|---|
| BUF6 | `buffer/store.py`, `tests/.../test_store.py`, `test_concurrency.py` | L | BUF1-5 | ops, validation, escalation, `write_file` diff, `write_batch`; 32-thread disjoint-region edits equal serial replay |
| DV5 | `devd/{registry,group,settings,__init__}.py`, tests | M | DV1-3 | invariant N property test; absorb; per-request routing; retirement TTL |
| DV7 | `scripts/devd_replay.py`, fixture trace, test | S | DV1 | simulator reproduces chosen constants from fixture |
| GR5 | `graph/resolve.py`, tests | M-L | GR2, GR4 | one test per call rule 1-7; re-export chains; in-repo MRO |
| WS3 | `code_dev/workspace/{turn_context,cd_tool}.py`, `tools/_bundled/code_dev/change_directory.yaml`, tests | S | WS1 | `change_directory` result shape; turn line empty for non-code personas |
| BN-R | `bench/scigent_loc/{schedule,runner,__main__}.py`, tests (incl. `cli`-marked) | L | BN-I, BN-T, BN-X | schedule balance; resume; scripted usage-limit abort, checkpoint and retry at same position |
| BN-P | `bench/scigent_loc/report.py`, tests | M | BN-T, BN-X | renders all metrics and CIs from a fixture `runs.jsonl` |

### Wave 3: services and tools

| Item | Files owned | Size | Depends | Acceptance |
|---|---|---|---|---|
| BUF8 | `buffer/{registry,events}.py`, `test_registry_e2e.py`, `bench_buffer.py` | M | BUF6, BUF7 | LRU eviction of clean unleased files only; event dispatcher off-mutex; commit < 1 ms p50, flush < 5 ms p50 (2k lines), idle barrier < 50 us (informational) |
| GR6 | `graph/service.py`, `test_incremental.py`, `test_snapshot.py` | M-L | GR5 | 200 seeded edits: incremental equals from-scratch; snapshot isolation stress; gen self-heal |
| DV6 | `devd/bash_tool.py`, `tools/_bundled/code_dev/bash.yaml`, tests | M | DV4, DV5 | barrier header; `allow_stale`; output spill; `flush_failed` and `barrier_timeout` texts |
| RT2 | `code_dev/runtime.py`, `code_dev/session_dir.py`, tests against fakes | M | K0, DV5 (sig), BUF0, GR0 | attach never spawns; nested dirs share one group; `close_all` scenario flushes then kills |
| RT3 | `code_dev/file_tools.py`, `tools/_bundled/code_dev/{code_read,code_search,list_dir,code_write_file,code_create}.yaml`, tests | M | BUF0, WS1, RT1 | tools run on a fake registry; relative paths via active dir; authority deny path; `volatile` and caps set |

### Wave 4: graph tools, bench wiring

| Item | Files owned | Size | Depends | Acceptance |
|---|---|---|---|---|
| GR7 | `graph/tools_read.py`, `tools/_bundled/code_dev/{code_open,code_rel,code_find}.yaml`, tests | M | GR3, GR6, WS1 | golden outputs; deterministic across shuffled builds |
| GR8 | `graph/tools_edit.py`, `tools/_bundled/code_dev/{code_edit,code_replace,code_insert,code_delete}.yaml`, tests | M | GR6, BUF8 | two writers on two functions of one file both land; nested edit locks parent; stale `expect_gen` refused with current text |
| GR9 | `graph/mcp_stdio.py`, `graph/disk_source.py`, tests | S | GR6 | `tools/list` and one `code_open` through an MCP client; `--build-only` stats; telemetry file |
| GR10 | `tests/code_dev/graph/test_perf.py` (slow) | S | GR6 | cold build of `scigent/` < 5 s; region update < 5 ms median; 1-hop query p95 < 20 ms (recorded) |
| BN-G | arm C/S wiring in `bench/scigent_loc/arms.py` (BN-I's owner, follow-up commit) | S | GR9 | fingerprints A vs C differ only in MCP entries (stub server test then real) |
| BN-RT2 | `bench/runtime/adapters.py` | S | BUF8, DV5 | W1-W9 on the real buffer and daemons, zero correctness violations |

### Wave 5: integration into existing files (one owner per file; parallel across items)

The integration items are listed together because each owns existing files. They start at the
wave shown in "Earliest start" (coding against the Wave 0 Protocols and fakes) and merge once
their providers have landed.

| Item | Files owned (edit) | Size | Earliest start | Gate | Acceptance |
|---|---|---|---|---|---|
| I3 | new `alembic/versions/<date>-<rev>_session_active_dir.py`, `state/models.py` (3 columns), `state/db.py` (`create_session` params, inheritance and validation, setters), `sessions/fork.py` (copy `active_dir`), tests | M | Wave 1 (needs WS1) | ship after X6 | migration up/down on SQLite and real PG; child dir must be within parent; `write_root` only narrows; fork copies |
| I4 | `tools/format.py` (`fs_effect`), `bio_tools/mcp_server.py` (`execute_and_stub` barrier branch), `bio_tools/dispatch_binding.py` (`DispatchContext.active_dir`, `Owner`), `kernel/agent.py` (ContextVar binding; api-path guard, deleted with X1), tests | S-M | Wave 2 (needs WS1) | none | barrier ordering test with a fake runtime; `fs_effect` allowlist test; existing provider wiring tests unchanged |
| I5 | `model/providers/worker_process.py` (fence call; timeout and `on_failure` on the non-Q-11 matcher), `delegation/fanout_gate.py` (fence call; `delegate_*` branch calls `may_delegate`), `kernel/gates.py` (`_FUSE_SCOPED_TOOLS` entry for `bash`), `runtime/capacity.py` (`bash_shell` cost kind, pressure listener), `config.py` (all `devd_*` and `code_dev_*` fields), tests | M | Wave 3 | none | fence tests through fake hook inputs; non-code-dev builtin `Read` after a code-dev edit sees new bytes (live path); config validation |
| I6 | `gateway/runner.py` (attach/detach/shutdown/reconcile kind; `GatewayContext.active_dir`), `session_host/contract.py`, `session_host/host.py`, `delegation/child_sessions.py`, `model/providers/claude_code.py` (`additional_context` composition on both paths), tests | M | Wave 3 | none | create code session without dir refused; with dir works; runtime controls visible on a code root; `set_active_dir` refused mid-turn; scenarios 1, 3, 5 of 06 section 6 with fake CLI |
| I7 | `delegation/spawn.py`, `delegation/fanout.py`, `delegation/fanout_prompts.py`, `delegation/prompts/child_brief_prefix.md`, `tools/_bundled/delegate_task.yaml`, `delegate_parallel.yaml`, tests | L | Wave 3 | **X3 decision (Q4)**; serialize with other `spawn.py` work | `active_dir="../x"` refused synchronously; default inherits; depth stored; code-dev delegation never takes the legacy path |
| I8 | `platforms/qt/contracts.py`, `core/real_core.py`, `fake_core.py`, `core/wire.py`, `events.py`, `chat/controls.py`, new `chat/active_dir_chip.py`, `delegation/delegates.py`, the rail "+" menu file, the usage drawer file (devd gauges), Qt tests | L | after I6 contract | **UI rounds E-H committed** | offscreen: new code session with picked dir; chip updates; buffer dot cycles pending/flushed/failed; child node shows `./sub`; visual check via the run skill |
| I9 | `state/session_ledger.py` (read-model field), `share/redact.py`, tests | S | Wave 1 (needs WS1) | none | ledger header shows dir; share paths relative, outside paths reduced |
| I10 | retire `analyze_code`: `bio_tools/code/analyzer.py`, `tools/_bundled/analyze_code.yaml`, `skills/exposure.py` entry, the `code_analysis` skill gating | S | after GR7 | **Q16** | no remaining references; exposure tests updated |

### Wave 6: end to end, then the benchmark

- **E2E (RT2 owner).** Swap fakes for real buffer, daemons and graph in `runtime.py`; run every
  suite; a short manual livetest on this repo with Haiku through the subscription (one code-dev
  host, two children in `./a` and `./b`, the bash barrier observed in timestamps). Acceptance: the
  four acceptance points in 01 section 6 and the six integration scenarios in 06 section 6.
- **Bench smoke, pilot, main.** Operations, not code. The pilot needs the owner's budget answer
  (Q18); the main run starts only after the owner reviews the projected usage windows.

### Dependency summary

```
Wave 0  K0 ─ BUF0 ─ GR0 ─ BN0                     (parallel)
Wave 1  WS1 WS2 RT1 | BUF1-5 BUF7 | DV0-4 | GR2-4 | BN-M U S I T X RT | I1 I2      (~25 parallel)
Wave 2  BUF6 | DV5 DV7 | GR5 | WS3 | BN-R BN-P | I3 I4 I9 (start)
Wave 3  BUF8 | GR6 | DV6 | RT2 RT3 | I5 I6 (start)
Wave 4  GR7 GR8 GR9 GR10 | BN-G BN-RT2
Wave 5  I3-I6, I9 merge after their providers | I7 (X3 gate) | I8 (UI commit gate) | I10 (Q16 gate)
Wave 6  E2E -> bench smoke -> pilot (budget OK) -> main (projection OK)
```

Totals, from the section estimates: buffer 3.5-4.5k lines, daemons 3.5-4.5k, graph about 3.2k
plus 1.5k tests, benchmark about 4-5k, persona/active dir about 2.5k, integration and facade about
1.5-2k. Roughly 18-22k lines including tests.

Phase 2, not scheduled: tree-sitter regions and graph adapters (Q15), background bash, a derived
graph cache (only if cold build exceeds 3 s), in-scigent arm personas for the end-to-end benchmark
phase.

### What waits on the X decisions

| Decision | Effect | Build before it? |
|---|---|---|
| X1 single backend | code-dev is `claude_code`-only either way; I4's api guard line disappears | yes |
| X2 subscription only | no runtime model calls; bench is subscription-only by construction | yes |
| X3 depth | only I7 (substrate-B routing, stored depth as the source of truth) | everything except I7 |
| X4 broker, park, mode persistence | writes outside `write_root` denied and mode limits inert via stubs until it lands; `flush_session` ready for park | yes, with stubs; full mode-0 acceptance waits |
| X5 soul regexes | `bash` reuses `command_policy.evaluate_bash`, so it inherits X5 automatically | yes |
| X6 migration owner | I3's revision is authored now; who applies it and the real-PG CI job are X6 | author yes, ship after X6 |

---

## 7. Open questions for the owner

Deduplicated across the six sections. Each has a recommended default; the build can proceed on the
defaults, and the "blocks" column says what a different answer would change.

**Persona, directories and modes**

| # | Question | Recommended default | Blocks |
|---|---|---|---|
| Q1 | **Write boundary.** Writes under `write_root` (the folder picked at creation, changeable only by you; children inherit and can only narrow) are pre-approved; writes elsewhere ask in modes 0-2 and are allowed in mode 3; system paths always denied. Or may code-dev write anywhere its cwd reaches without asking? | `write_root` as described. Until the broker exists, writes outside it are refused with a clear message. | RT1, I3 |
| Q2 | **Can a child `change_directory` above the directory it was spawned in?** | Yes: cwd, not jail. Reads and `cd` go anywhere; writes stay bounded by the inherited `write_root`. (Section 01 proposed the opposite, a hard `cd` floor for children.) | WS1 |
| Q3 | **No SDK builtins for code-dev** (no builtin Read/Grep/Glob/Bash/Write/Edit; buffered `code_read`/`code_search`/`list_dir` and the bash daemon instead). It is the only way the buffer and barrier hold on the default path, which has no PreToolUse. | Yes. | I1, RT3 |
| Q4 | **X3 for code-dev.** Children run on substrate B only (a `delegate_task` becomes a B fan-out of width 1); `lineage_depth` stored at creation; code-dev depth cap 1 now, 2 when deep fan-out lands; science personas follow your general X3 decision. | Accept. | I7 |
| Q5 | **Mode-0 (step-by-step) limits.** (a) each spawn asks you; (b) no `delegate_parallel`, one child at a time; (c) children cannot delegate; (d) an approved child runs its brief to completion, capped at 24 iterations, instead of inheriting mode 0 and asking its parent after every step; (e) at most 3 files and 20 buffered writes per turn; (f) bash: read-only and verification commands auto-allowed, everything else asks; bash pool for the tree capped at 1; (g) a turn cannot end with pending flushes. Alternative (section 06): no subagents at all at mode 0 and one write batch per turn. | (a)-(g). All numbers are config. Enforced only once the mode is persisted core-side (X4/H5). | WS2, I5, I7 |

**Buffer and daemons**

| # | Question | Recommended default | Blocks |
|---|---|---|---|
| Q6 | **Lease scope.** Regions an agent writes stay locked to it until 20 s idle or its turn ends (sticky), or locks last only for each op and conflicts are caught by anchor checks (faster, but two agents can interleave edits inside one function)? | Sticky. | BUF5 |
| Q7 | **Ack timing.** Return a write to the model after the in-memory commit (fastest; a host crash can lose an acked edit) or after its flush (about +1-5 ms; no acked edit is ever lost short of OS/power failure, with no journal)? | After flush. | BUF8, RT3, GR8 |
| Q8 | **True conflict.** The same region changed in the buffer (unflushed) and on disk by something else: disk (you, your editor, git) wins and the agent is told its edit was lost, with its text returned. | Disk wins. | BUF7 |
| Q9 | **Failed flush at the barrier.** If a covered flush failed (e.g. a locked file), refuse to run the bash command or builtin until fixed or `allow_stale=true` is passed, or run anyway with a warning? | Refuse; `allow_stale` is the escape hatch. | DV3, DV6 |
| Q10 | **Fence other personas too.** Apply the global flush fence to every persona's builtin file tools whenever flushes are outstanding (near-zero cost; no stale reads across sessions)? Note it only takes effect where PreToolUse runs (live path, fan-out, and X4's universal PreToolUse); on the default one-shot path other personas' builtins stay unfenced until X4. | Yes. | I5 |
| Q11 | **Bash autoscaling occupancy floor.** A purely rate-linear law lets one 10-minute test run block the next call at low rate. Add `n >= busy + 1 while the queue is non-empty`? It reacts only to actual load but is not purely linear in rate. | Yes. | DV1 |

**Graph**

| # | Question | Recommended default | Blocks |
|---|---|---|---|
| Q12 | **Inferred call edges** (unknown receiver, method name unique in the repo): show in callers/callees by default, labelled `[inferred]`, or only with `include_inferred=true`? They are deterministic but not sound. | Show by default, labelled; the benchmark can test the alternative. | GR5, GR7 |
| Q13 | **Per-method regions.** Each method its own region (the class keeps header, docstring and non-method body), so two agents can edit two methods of one class at once, rather than one region per class. Sections 02 and 04 both assume per-method. | Per-method. | BUF2 |
| Q14 | **Name lookup breadth.** `code_find` exact tiers only (exact name, qualified suffix, case-insensitive) or also deterministic subtoken matching (`run_child` finds `_run_child_session`)? | Include subtoken matching in both C and S, so the C-vs-S comparison isolates traversal. | GR7 |
| Q15 | **Languages.** Phase 1 is Python by `ast`, Markdown by heading, everything else one whole-file region. Add tree-sitter (optional extra) in phase 2, and for which languages first? | Phase 1 as stated; decide phase 2 after the pilot. | none now |
| Q16 | **Retire `analyze_code`** (already hidden from every session) and its gated `code_analysis` skill once `code_open` covers file outlines? | Yes. | I10 |

**Benchmark**

| # | Question | Recommended default | Blocks |
|---|---|---|---|
| Q17 | **Older history.** Is there TARA git history from before `7cf939e phase0: copy + rename` that may be mined for issue-style tasks? | If not, the mined stratum starts empty and fills from the code-dev build's own commits; mutation tasks cover issue-style meanwhile. | BN-M scope |
| Q18 | **Budget, model, token.** Stop scheduling at 85% of the 5-hour window and 70% of the weekly window, runs sequential? Sonnet for the bulk with an Opus confirmation subset, or Opus throughout? May the bench use a `claude setup-token` OAuth token with its own config dir (no user hooks or plugins)? | 85% / 70%, sequential; Sonnet bulk + Opus subset; yes to the bench token. | pilot |
| Q19 | **Arm B.** Install Graphify locally (MIT/Apache, no API use) and run it as arm B outside scigent, or run A/C/S only for now? | Run A/C/S in the pilot; add B if the install is clean. No scigent external-MCP lane needed either way. | pilot |
| Q20 | **Decision rule.** "C wins" = token superiority (upper 95% bound of the geometric-mean token ratio C/A below 1) plus accuracy non-inferiority within 5 points of function Acc@5? | As stated. | prereg |

---

## 8. Cross-cutting risks

1. **Bypass of the buffer.** The whole design assumes code-dev never touches source files except
   through buffered tools and the fenced bash. Any re-granted builtin, any new tool that writes
   files without `fs_effect: external`, or a model editing through `bash` breaks read-your-writes
   or loses edits. Guarded by the empty-builtin pin, the `fs_effect` allowlist test, the prompt
   unit and the flush CAS; not by a hard sandbox.
2. **Default path has no PreToolUse.** Protection for other personas' builtins (stale reads of
   files a code-dev agent just edited) depends on X4's universal PreToolUse. Until then it is
   best-effort on the live and fan-out paths only.
3. **Everything new runs in the core process**, shared with Qt. Buffer, devd loop, graph builds and
   flushes compete with the UI under the GIL. Bounded pools, lazy builds and the subprocess option
   for heavy indexing mitigate; measure frame times early.
4. **Crash loss without a journal** is small but real; ack-after-flush (Q7) and the
   `unclean_shutdown` event bound and expose it; Track R W7 measures it.
5. **Throttling dependencies.** Mode-0 limits, out-of-root write approval, park draining and the
   bash RAM cost kind depend on X4/throttling work that is not built. Stubs keep the build moving;
   acceptance of those behaviours waits.
6. **Shared hot files** (`spawn.py`, `runner.py`, `state/db.py`, `kernel/agent.py`, `config.py`)
   collide with X1/X3/X4 workstreams. One owner per file and minimal diffs; rebase cost is the
   residual risk.
7. **Section drift.** The six sections keep their original names and some conflicting choices;
   builders must follow section 3.0 of this document. A reviewer should check every work item's
   paths against section 6 before it starts.
8. **Benchmark value.** The research expects modest accuracy gains for frontier models. If Track L
   shows none, the case for arm C rests on efficiency and on lock-safe id-addressed edits for
   fleets, which Track R and the end-to-end phase must show.

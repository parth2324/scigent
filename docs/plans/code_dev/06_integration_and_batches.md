# 06. Integration into the harness, and the build plan

Status: plan, 2026-12-23. This section is planning only. It is grounded in the code as of today. Line numbers are approximate and only point the reader to the place.

Sibling sections did not exist when this was written. This section refers to them by topic, using these assumed names. Reconcile the names when they land:
- **01 persona + active directory** (`01_persona_and_active_dir`)
- **02 buffer, regions, region locks, anchors** (`02_buffer_regions_locks`)
- **03 daemons + reactive autoscaling** (`03_daemons_autoscaling`)
- **04 deterministic addressable graph** (`04_graph_access`)
- **05 benchmark arms A/B/C (+ search-only)** (`05_benchmark`)

Where this section pins an interface that a sibling owns, the sibling's definition wins. Section 06 owns only the *seam*: the wiring, the hand-off between the pieces and the order of the build.

---

## 1. Goal

Land the code-dev machinery (active directory, region buffer, daemons, addressable graph) in the existing harness. The landing must:

1. touch the fewest existing files;
2. reuse the existing fail-closed seams: capability profiles, `scigent_tools` MCP, the dispatch binding, `can_use_tool`/PreToolUse, `worker_env`, `worker_processes`;
3. leave non-code-dev personas exactly as they are ("other personas keep simple file access");
4. split the build into batches with **disjoint file ownership** that can run in parallel.

Non-goals: the throttling primitives themselves (X4: broker, park, steer, persisted autonomy mode). This plan consumes them through pinned interfaces and degrades safely until they land.

---

## 2. Current state: where things plug in

| Concern | Today (file / function) | What must change |
|---|---|---|
| Persona → builtins | `agents/capability_policy.py`: `PROFILES`, `_PROFILE_BUILTINS`, `_PROFILE_META`, `resolve_capability` | Add a `code_dev` profile with **no** SDK file builtins (see 3.2). Its row is pinned by the existing `test_every_profile_has_a_builtin_and_meta_row`. |
| Persona manifests | `agents/_bundled/*.yaml` (`analyst.yaml` is the template); `agents/registry.py` `effective_tool_scope` | Add `code_dev.yaml` (host-capable and delegatable) and `prompts/code_dev.system_prompt.md`. |
| Tool exposure (X1 path) | `model/providers/claude_code.py` `_build_mcp_servers` → `bio_tools/mcp_server.py` `build_bio_mcp_server` → `execute_and_stub` (`mcp_server.py:238`) | **No change to the server.** Code-dev tools are ordinary YAML manifests plus `impl` functions, so they get sanitize, size caps, ToolEvents and telemetry for free. |
| Tool manifests | `tools/_bundled/*.yaml` (subfolders already exist: `web/`, `sandbox/`, `literature/`) | New subfolder `tools/_bundled/code_dev/`. |
| Who is calling (session / child) | Authoritative session id ContextVar; S1 binding `tool_use_id → agent_id → child` (`_live_dispatch_resolver`, `claude_code.py:2097`; `bio_tools/dispatch_binding.py`) | Code-dev tool impls resolve the **calling** session through this binding, then its active dir. No new mechanism. |
| Write sandbox | `kernel/fs_policy.py` `WritePolicy.for_session`: roots = artifact dir + `skills` roots only | No change for other personas. Code-dev writes do **not** go through builtin `Write`, so `WritePolicy` is not on their path. Their authority check is a new `code_dev/authority.py` (3.4). |
| Bash gating | `kernel/gates.py` Layer 0 (`command_policy.evaluate_bash` on builtin `Bash`); soul regexes (X5) | `dev_bash` is an MCP tool, so it reaches `can_use_tool` (scigent tools are deliberately *not* auto-allowlisted, `_with_session_wiring`). Its impl must also call `command_policy.evaluate_bash` itself. One shared call, no copy. |
| Hooks | Live path: `worker_process.py` trampolines `_hook_pre_tool_use` / `_hook_user_prompt_submit`. The host's `TurnBinding` built at `claude_code.py:937` sets **no** `hooks`, only `additional_context`. One-shot path (`SCIGENT_PERSISTENT_SESSIONS` is **off** by default, `config.py:1103`): `can_use_tool` only. | The barrier must **not** depend on PreToolUse, because the default path has none. Put it inside the code-dev tool impls (3.5). Use `TurnBinding.additional_context` to show the active dir to the model. |
| Session rows | `state/models.py` `Session_`: has `artifact_dir`, `parent_session_id`, `spawn_kind`, `active_agent_id`; `StateDB.create_session` (`state/db.py:1927`) inherits the owner from the parent | Add `active_dir` (+ `write_root`) columns. `create_session` inherits and validates them with the same "explicit wins, else inherit parent" pattern. It is the single child-minting seam: legacy spawn, fan-out and fork all call it (`gateway/runner.py:3394,3483`). |
| Process registry | `worker_processes` (`WorkerProcessRow`; `reconcile_orphaned_worker_processes`, `worker_process.py:255`; boot wiring `gateway/runner.py:1811`) | Record the bash daemon's shell processes as `kind='dev_bash'` so a crashed core's shells are reaped at boot. No new table. |
| Session lifecycle | `gateway/runner.py`: `get_or_create_agent` (1141), `close_session` (3721), `_on_evict` (4071), `stop_session` (4275), `close_all` (4590) | One `attach/detach` call pair into the code-dev runtime, plus flush-on-shutdown in `close_all`. |
| Autonomy mode | `platforms/qt/core/real_core.py` `_throttle` dict, **Qt process memory only** (`get_throttle_mode`, 980) | Mode-0 limits need the mode on the core side. This depends on X4/H5 persistence (3.7). |
| Qt facade | `platforms/qt/contracts.py` `CoreFacade`, `SessionSummary`, `ChildSummary`; `real_core.py`; `fake_core.py`; `events.py` `EventHub`; composer row `chat/controls.py`, `chat/throttle_picker.py`; tree `delegation/delegates.py` | An active-dir chip, a buffer status dot and a child-node dir label (3.9). |
| Telemetry | `telemetry/events.py` `emit(event, **fields)` (never raises; off unless `SCIGENT_TELEMETRY_ENABLE`); tool spans already come from `execute_and_stub` | One event vocabulary module, `code_dev/events.py` (3.10). |
| Existing code tool | `analyze_code` (`bio_tools/code/analyzer.py`), on `DEVELOPER_ONLY_TOOLS` (`skills/exposure.py:53`), never advertised | Leave it. The graph (04) supersedes it. Delete it later under X19. |

---

## 3. Detailed integration design

### 3.1 One package, one facade

Everything new lives under **`scigent/code_dev/`**. Integration code outside it calls exactly one facade, so the sibling sections can change their internals freely:

```python
# scigent/code_dev/interfaces.py   (Batch 0; pinned)
@dataclass(frozen=True, slots=True)
class DirKey:
    real: str                      # os.path.normcase(os.path.realpath(p)); the identity of a directory

def dir_key(path: str | os.PathLike) -> DirKey: ...
def is_within(child: DirKey, parent: DirKey) -> bool: ...     # equal counts as within

@dataclass(frozen=True, slots=True)
class BufferStatus:
    root: DirKey                   # the daemon-owning directory (maybe an ancestor of the session's dir)
    pending_regions: int
    pending_bytes: int
    failed_regions: int            # flush failed (conflict / IO); sticky until resolved
    last_flush_ts: float | None

@dataclass(frozen=True, slots=True)
class BarrierResult:
    ok: bool
    waited_s: float
    reason: str | None             # "timeout" | "flush_failed:<path>" | None

class CodeDevRuntime(Protocol):
    def attach(self, session_id: str, active_dir: DirKey) -> DirKey: ...
        # returns the owning root. Refcount only: NEVER spawns daemons (reactive scaling, 03).
    def move(self, session_id: str, new_dir: DirKey) -> DirKey: ...   # cd
    def detach(self, session_id: str) -> None: ...
    async def barrier(self, session_id: str, *, timeout_s: float) -> BarrierResult: ...
    def status(self, session_id: str) -> BufferStatus | None: ...
    def subscribe(self, cb: Callable[[str, BufferStatus], None]) -> Callable[[], None]: ...
        # cb(session_id, status). Called off the UI thread; coalesced at most every 250 ms.
    def shutdown(self, *, flush_timeout_s: float) -> "ShutdownReport": ...

def get_runtime() -> CodeDevRuntime: ...   # lazy process singleton in the core process
```

`CodeDevRuntime` composes 02 (buffer), 03 (daemon pools) and 04 (graph index per owning root). It is the **only** object that the gateway, the tools and Qt touch. The implementation file is `scigent/code_dev/runtime.py`, owned by this section (Batch 6). It is a thin composition: no algorithms of its own.

### 3.2 The code-dev persona and capability profile (X1 path only)

- **New profile `code_dev`** in `PROFILES`:
  - `_PROFILE_BUILTINS["code_dev"] = frozenset()`;
  - `_PROFILE_META["code_dev"] = False`.

  Rationale, from the code:
  - (a) Builtin `Read`/`Glob`/`Grep` and read-only `Bash` are auto-allowed and never reach `can_use_tool` (spike S1c). On the default one-shot path there is no PreToolUse either. So a builtin could read stale disk under a pending buffer, or touch disk during a flush, and nothing would notice.
  - (b) Builtin `Write`/`Edit` would bypass the buffer and the region locks.

  All file access for this persona therefore goes through the buffered MCP tools of 02, 03 and 04. `tools=[]` in `_build_worker_options` already means "no builtins at all". This is the cleanest guarantee available, and it needs no new gate code.
- **Persona `agents/_bundled/code_dev.yaml`.** `capability_profile: code_dev`. `tool_scope` = the code-dev tool set + `ledger` (universal) + `load_skill` + `delegate_task`/`delegate_parallel`/`check_delegations`/`get_delegation_result`/`stop_delegation` (children are also `code_dev`). `tool_reachable` mirrors `tool_scope`. `backend` is inert: the worker is always `claude_code` (X1).
- **Other personas are unchanged.** `scigent_host` and `analyst` keep their builtins and `WritePolicy`. Nothing in this plan edits their manifests.
- **Selecting the persona.**
  - Root sessions: `active_agent_id='code_dev'` at create. The Qt "+" new-session flow gains a persona choice (3.9).
  - Children: `delegate_task(persona="code_dev", active_dir=...)`.
  - The fan-out and Q-11 paths compile the persona into an AgentDefinition through `delegation/agent_defs.py` `_capability()`. With an empty builtin set, the child's `AgentDefinition.tools` holds only MCP tools. MCP tools are not capped by the session `tools` list (S1c), so the children still get them.
- **api backend:** the persona refuses it. With X1 the backend is deleted. Before X1, `resolve_capability` for `code_dev` is only valid on `claude_code`: `kernel/agent.py` raises `CapabilityDeclarationError` if the `api` path selects it. That is one guard line, in Batch 7.

### 3.3 Active directory: storage, inheritance, resolution

- **Persisted** (the only new persisted state):
  - `sessions.active_dir TEXT NULL`: the cwd, which may move.
  - `sessions.write_root TEXT NULL`: the user-approved write boundary, set only by the user or inherited, **never by the model**.

  NULL means not a code-dev session. One alembic revision follows head `d1e5a7c9b2f4` (who runs it: X6).
- **Why `write_root` is separate.** The user said the active dir is "a cwd, not a jail; `..` allowed". Reads and `cd` may therefore go anywhere. Write authority still needs a boundary that the model cannot set for itself, which is the lesson of the removed `developer` role (`fs_policy.py` docstring, SOFT-2372: "the worker could grant it to itself"). Writes outside `write_root` go to the permission broker (X4) as an *ask*. Until the broker exists they are denied with a clear message. **Open question Q1.**
- **Child rule** (user decision), enforced in `StateDB.create_session`:
  - `active_dir=None` means the child inherits the parent's `active_dir`;
  - an explicit value must satisfy `is_within(child, parent.active_dir)`, otherwise `ValueError`, surfaced to the model as `{ok:false}`;
  - `write_root` is inherited, and may only narrow: `is_within(child_wr, parent_wr)`.

  These checks sit at the one child-minting seam, so legacy spawn, fan-out, Q-11 and fork all get them without edits to `spawn.py`/`fanout.py`. The only `spawn.py` edit is to pass through the `active_dir` argument of `delegate_task` (3.6).
- **Resolution per tool call:** `code_dev/active_dir.py: resolve(session_id) -> ActiveDirView(active_dir: DirKey, write_root: DirKey | None, root: DirKey)`. It reads the row through a small TTL cache that `move()` invalidates. The calling session comes from the S1 dispatch binding (children) or the authoritative ContextVar (the host).
- **The CLI process cwd does not change.** `_build_worker_options(cwd=workdir)` stays the artifact dir. The active dir exists only on the scigent side. Consequences:
  - `cd` never recycles the CLI process: the live-wiring `fingerprint_extra` (`claude_code.py:~910`) is untouched;
  - the prompt cache is untouched.
- **Telling the model.** Each turn, the dynamic line `Active directory: <path> (write root: <path>; buffer: N pending)` is set through `TurnBinding.additional_context` (live path) or the equivalent `extra["additional_context"]` (one-shot). It is authored once in `prompts/code_dev.system_prompt.md`'s companion unit `prompts/code_dev_turn_context.md` and rendered by `code_dev/prompt_unit.py`. A structural test covers it (the CLAUDE.md one-home rule). It is **not** put in the system prompt, because a live process reads that only once.

### 3.4 Authority for code-dev operations

`code_dev/authority.py` is a pure function and is unit-tested in isolation:

```python
def check(op: Literal["read","write","bash","cd"], path: DirKey | None, view: ActiveDirView,
          mode: int | None) -> Decision      # reuses kernel.policy_types.Decision / ALLOW / deny
```

- `read`, `cd`: ALLOW anywhere, except `fs_policy._DENY_PREFIXES`. That tuple is imported, not copied; it becomes public as `DENY_PREFIXES` in Batch 7.
- `write`: ALLOW inside `write_root`. Outside it, `ask` (broker) or deny before X4. The protected prefixes are always denied.
- `bash`: `command_policy.evaluate_bash(cmd)` first, then mode policy (3.7). The shell's start cwd is the session's active dir.
- Mode is `None` until autonomy mode is persisted core-side (3.7).

### 3.5 The barrier (Bash and other unknown-FS operations)

User decision: an op that touches the filesystem outside the buffer waits for pending flushes. Buffered dev ops proceed freely.

**Where the barrier is applied.** Inside the tool impls, via `await get_runtime().barrier(session_id, timeout_s=...)`. Not in a hook, because:
- the default one-shot path has no PreToolUse;
- PreToolUse hooks have a 30 s timeout with `on_failure="block"` (`fanout_gate.py:98`).

**Which tools take the barrier.**
- `dev_bash` (the bash daemon).
- Any non-code-dev tool that a code-dev session can reach and that touches disk. Today, in the code_dev scope, that is only `run_script`. `run_python` is not in scope.

  To make this structural rather than a list, add an optional manifest field `fs_effect: none | buffered | external` (default `none`). `execute_and_stub` calls the barrier for `external` when the calling session has an `active_dir`. That is one guarded branch in `bio_tools/mcp_server.py`. A structural test asserts that every manifest whose impl can touch disk declares `external` (allowlist test).

**Scope of the wait.** It waits only for the pending flushes of the **owning root** of the caller's active dir. A Bash call cannot know what it touches, but every session sharing that root shares the buffer, so that root's flushes are the ones that matter. A flush into a *different* root that the bash command happens to touch is not covered. That is accepted and documented: flush-ASAP makes the window milliseconds wide.

**Timeout.** `barrier_timeout_s = 60`. On timeout or a failed flush, the tool returns `{ok:false, reason}` and does **not** run the command. Telemetry `code_dev.barrier_wait`.

**Lock while waiting.** The barrier does not hold the gateway's session RLock beyond what the tool call already holds. The tool call runs inside the turn anyway, so no new lock-ordering edge appears.

### 3.6 Delegation and session lifecycle

- **`delegate_task` / `delegate_parallel` manifests** gain an optional `active_dir` argument.
  - `spawn.py` passes it to `create_session(active_dir=...)`. This is the only edit in the 6.2k-line file: argument plumbing at the call sites that build the child row.
  - For non-code-dev personas the argument is ignored and `active_dir` stays NULL.
- **Attach/detach** (one call each, in `gateway/runner.py`):
  - `get_or_create_agent`: if the row has `active_dir`, call `attach(session_id, dir_key(row.active_dir))`.
  - `close_session`, `_on_evict`, `stop_session`: call `detach(session_id)`.
  - `close_all`: call `get_runtime().shutdown(flush_timeout_s=10)` **before** CLI processes are torn down. The report (flushed / failed / abandoned regions) goes to telemetry and the shutdown progress callback.
  - Boot (`_wire_worker_processes`): the existing reconcile kills orphaned `dev_bash` shells. They are ordinary rows of `kind='dev_bash'` with `session_id = "dir:" + sha1(root)[:16]` (no FK; the docstring already allows non-session ids).
- **Nested directories share daemons** (user decision). `attach` resolves the owning root: the nearest ancestor `DirKey` that already has a live pool, else the dir itself. That rule lives in 03. 06 only requires that `attach` returns the owning root, so the UI can show it.
- **Reactive scaling** (user decision): `attach` never spawns. The first actual request does (03). In particular, spawning a child with the same dir does nothing.
- **Park, stop, interrupt (X4).** Before a session is parked or stopped, its pending regions are flushed (the bottom-up park order already guarantees that children go first). The runtime exposes `flush_session(session_id, timeout_s)`, an addition to the 3.1 Protocol, to be pinned in Batch 0.
- **Crash:** no journal (user decision). Unflushed edits are lost. The next boot emits `code_dev.unclean_shutdown` if the process-singleton marker file `SCIGENT_HOME/run/code_dev.alive` was present. It holds no data, only the fact that a crash happened.

### 3.7 Throttle (autonomy) mode interaction

User decision: code-dev personas, and subagent execution generally, are limited in step-by-step mode.

**Proposed mode-0 policy rows.** These belong to the broker policy table of X4, which is also where they would be implemented:

| op at mode 0 | effect |
|---|---|
| `delegate_*` / `Agent` from any persona | deny: "step-by-step mode runs no subagents; ask the user to switch mode" |
| `dev_write` | allowed, at most one write batch per turn (a second batch is denied with "report and ask") |
| `dev_bash` | ask (broker) |
| reads, graph, `cd` | allowed |
| daemon autoscale | writer pool capped at 1 for that root while any attached session is at mode 0 |

**Dependency.** The mode must be readable core-side. Today it lives only in `RealCore._throttle` (Qt memory). Until X4/H5 persists it, `authority.check(mode=None)` applies **no** mode limits, and the UI shows a "mode limits inactive" hint on code-dev sessions. These rows are **Open question Q4**: they need the owner to confirm them.

### 3.8 Graph access and benchmark arms

- **Arm C, the addressable graph (04).** Served as ordinary `scigent_tools` manifests (`graph_node`, `graph_children`, `graph_parent`, `graph_callers`, `graph_callees`, `graph_lookup`), with impls calling the per-root graph index in the runtime. The index refreshes after each flush: the flush callback in 02 → `graph.reindex(paths)` (04). The graph is therefore never staler than disk + buffer.
- **Arm selection.** The new config key `SCIGENT_CODE_GRAPH_ARM = none | addressable | search_only | graphify`, default `addressable`, is read in `code_dev/tools.py` when building the code-dev tool set:
  - **A (`none`):** only the buffered file tools.
  - **C:** + graph tools.
  - **search-only:** + `graph_lookup` only.
  - **B (`graphify`):** Graphify is an external stdio MCP server. Today `_build_worker_options` sets `strict_mcp_config=True` and only `scigent_tools` exists. There is no external-MCP lane (T9). Arm B therefore needs either:
    - (a) a narrow, config-declared extra `mcp_servers` entry, enabled only when the arm is `graphify`, labelled untrusted; or
    - (b) running arm B outside scigent with raw `claude -p --mcp-config`, as the research report does.

    **Open question Q5.**
- **Per-call telemetry for the benchmark** comes from the existing ToolEvent / `ToolPostSpan` emitted by `execute_and_stub`: tool name, bytes and duration. Graph tools add `node_ids` to their result envelope, so 05 can score "first gold touch" deterministically.

### 3.9 Qt touchpoints

Batch 9 starts **after** the pending UI review batch (rounds E–H) is committed, because those uncommitted changes edit the same files.

- **`contracts.py`:**
  - `SessionSummary.active_dir: str | None`, `.write_root: str | None`;
  - `ChildSummary.active_dir: str | None`;
  - new `CodeDevStatus(root: str, pending: int, failed: int, last_flush_ts: float | None)`;
  - `CoreFacade` gains:
    - `get_code_dev_status(session_id) -> CodeDevStatus | None`
    - `set_active_dir(session_id, path) -> SessionSummary` (the user's cd; validates the child rule)
    - `set_write_root(session_id, path) -> SessionSummary` (user only)
    - `create_session(..., persona: str | None, active_dir: str | None)` (extends the existing signature)
- **`real_core.py`.**
  - Its implementation routes through `SessionHost` (X23 "every Qt call through SessionHost"). `session_host/contract.py` gets `active_dir`/`write_root` on `SessionCreateRequest` and `UpdateSessionRequest` (`extra="forbid"` today, so the fields must be declared).
  - Status: `get_runtime().subscribe` is bridged onto `EventHub` as one new signal, `code_dev_status(session_id, CodeDevStatus)`. It is coalesced, so there is no UI churn.
- **`fake_core.py`:** mirrors everything. Qt tests run offscreen against it.
- **Widgets:**
  - `chat/controls.py`, composer row next to the throttle picker: an **active-dir chip** showing the path, elided in the middle, with the write root on hover. Click opens a folder picker. The user's pick sets both the dir and (when asked) the write root.
  - Inside the chip, a **buffer dot**:
    - hidden when idle;
    - amber with a count while regions are pending;
    - brief green on flush;
    - red when a flush failed (click shows the failing paths).
  - `delegation/delegates.py`: the child node shows its active dir **relative to its parent's** (`./sub/pkg`) when it differs.
  - `chat/throttle_picker.py`: no change, except the "mode limits inactive" hint (3.7) when a code-dev session is open and the mode is not core-visible.
  - The new-session "+" flow offers the persona choice and the starting folder.
- **Not in v1:** a file-tree view of buffered regions. The workspace `files.py` view keeps reading disk.

### 3.10 Telemetry

`scigent/code_dev/events.py` holds the single vocabulary: string constants plus one `emit_*` helper per event, each a wrapper over `telemetry.events.emit`, which never raises:

| event | fields (ids and counts only, no payloads) |
|---|---|
| `code_dev.attach` / `.detach` | session_id, root, refcount |
| `code_dev.daemon.scale` | root, kind (`writer`/`reader`/`bash`), from, to, rate |
| `code_dev.flush` | root, regions, bytes, ms |
| `code_dev.flush_failed` | root, path, reason (`conflict`/`io`/`lock`) |
| `code_dev.barrier_wait` | session_id, root, waited_ms, ok |
| `code_dev.lock_conflict` | root, region_id, holder, waiter, waited_ms |
| `code_dev.anchor_reject` | root, region_id, reason |
| `code_dev.authority_deny` | session_id, op, reason |
| `code_dev.shutdown` | flushed, failed, abandoned |
| `code_dev.unclean_shutdown` | — |

A structural test checks that every `code_dev.*` string emitted anywhere is defined in `events.py`.

---

## 4. Interactions (pinned interfaces)

| Interface | Provider | Consumers | Pinned in |
|---|---|---|---|
| `DirKey`, `dir_key`, `is_within` | 06 (B0) | 01, 02, 03, 04, B6, B7 | `code_dev/interfaces.py` |
| `CodeDevRuntime` (+ `flush_session`) | 06 (B0 Protocol; B6 impl) | gateway (B8), tools (B5), Qt (B9) | `code_dev/interfaces.py` |
| `BufferService`: `read(path, region?)`, `write(region_id, anchor, text)`, `pending(root)`, `flush_now(root)`, `on_flushed(cb)` | 02 | runtime (B6), tools (B5) | 02 pins; B0 copies the signature as a Protocol |
| `DaemonPool`: `submit(kind, job)`, `scale_metrics()`, `bash(session_id, cmd, cwd, timeout_s)` | 03 | runtime, tools | 03 pins |
| `GraphIndex`: `node(id)`, `children(id)`, `parent(id)`, `callers(id)`, `callees(id)`, `lookup(name)`, `reindex(paths)`, `resolve_path(path) -> id` | 04 | runtime, tools, 05 | 04 pins |
| `ActiveDirView`, `resolve(session_id)` | 06 (B6) | tools, authority | `code_dev/active_dir.py` |
| `authority.check(op, path, view, mode)` | 06 (B5) | tools | `code_dev/authority.py` |
| Manifest field `fs_effect` | 06 (B7) | `execute_and_stub`, the structural test | `tools/format.py` |
| Broker `ask(request)` (X4) | throttling T2 | `authority` (write outside root, bash at mode 0) | X4 (pending); a stub returns deny |
| Core-visible autonomy mode `get_mode(session_id) -> int \| None` (H5) | throttling T1 | `authority`, 03 (writer cap) | X4/H5 (pending); a stub returns None |
| Bash daemon env = `worker_env.build_worker_env(...)` | existing | 03 | must shadow secrets exactly like the CLI (`worker_env.py`). Pinned by a test in B2. |

---

## 5. Risks

1. **Default path has no PreToolUse.** If anyone later re-grants builtins to `code_dev`, the barrier and the buffer are silently bypassed. Mitigation: a test pins `_PROFILE_BUILTINS["code_dev"] == frozenset()`, with a comment pointing here.
2. **Self-granted write authority**, a repeat of SOFT-2372. Mitigation: `write_root` is settable only through `SessionHost.update_session` (the user) and the inheritance at child creation. No tool takes `write_root`. A test asserts that no manifest exposes the parameter.
3. **External edits during buffering** (the user's editor, or another program). This is 02's conflict detection (base hash at flush). Integration surfaces it as a red dot plus `{ok:false}` on the next op.
4. **Crash loses unflushed edits** (accepted by the user's no-journal decision). Flush-ASAP bounds the loss. The unclean-shutdown event makes it visible.
5. **Bash daemon on Windows.** A persistent shell must be killed as a process tree (`proc_tree.py`) and recorded for reconcile. Its environment must be the shadowed worker env, or secrets leak into model-run commands.
6. **`spawn.py` / `runner.py` contention.** Other workstreams (X3, X4) are editing them. This plan keeps those edits to argument plumbing plus four call lines, so a rebase is cheap.
7. **Qt contention** with the uncommitted UI rounds E–H. Batch 9 is gated on that commit.
8. **Graph staleness** if the reindex lags a flush. 04 must make `reindex` synchronous per flushed file, or mark nodes stale. The acceptance test checks that a graph read after a write sees the new body.
9. **Mode limits inert until H5.** Accepted, and visible in the UI.

---

## 6. Tests and acceptance (whole feature)

No model calls anywhere. The fake CLI comes from `tests/worker_process` and `tests/provider`.

- **Unit:**
  - `authority.check` matrix (op × inside/outside write root × protected prefix × mode);
  - `create_session` inheritance and validation (child dir ⊆ parent; write root only narrows);
  - `dir_key` normalisation (Windows case and short paths);
  - `prompt_unit` renders from the one authored home.
- **Structural:**
  - `code_dev` has empty builtins;
  - every `fs_effect: external` impl is in the allowlist;
  - every `code_dev.*` event is in the vocabulary;
  - no manifest exposes `write_root`;
  - the persona `tool_scope` resolves (the existing registry test).
- **Integration (fake CLI):**
  1. Host and two children, child dirs `./a` and `./b`, under one root: daemons spawn only on the first request; one shared pool.
  2. Writer A edits function `f` while writer B edits function `g` in the same file: both land, anchors shifted.
  3. `dev_bash` issued while writes are pending: the command starts only after the flush (timestamp order asserted).
  4. A write outside the write root is denied with the broker-pending message.
  5. `close_all` flushes, then kills; boot reconcile reaps a leftover `dev_bash` row.
  6. `SCIGENT_CODE_GRAPH_ARM` switches the advertised tool set, and the set is byte-stable across turns.
- **Qt (offscreen, fake core):** the chip shows and changes the dir; the dot cycles through pending, flushed and failed; the child node shows its relative dir.

---

## 7. Build plan: batches with disjoint file ownership

Size: S < 150, M 150–500, L 500–1200 lines (code + tests). Every batch also owns its own `tests/code_dev/<batch>/` folder.

### Wave 0 (sequential, small; unblocks everything)

**B0. Interfaces and vocabulary.** Owner: 06. Size **S**.
- Files: `scigent/code_dev/__init__.py`, `scigent/code_dev/interfaces.py`, `scigent/code_dev/events.py`.
- Content: the dataclasses and Protocols from 3.1 and §4, with sibling-owned signatures copied **from the sibling sections**; the event vocabulary; the stub `broker_ask` (always deny) and `get_mode` (always None) adapters behind one module, `scigent/code_dev/x4_adapters.py`.
- Acceptance: imports cleanly; pyright passes on the Protocols; structural test scaffolding (vocabulary test).

### Wave 1 (fully parallel; depends only on B0)

| Batch | Section | Files owned (exclusive) | Size | Acceptance |
|---|---|---|---|---|
| **B1 Buffer core** | 02 | `code_dev/buffer/{regions.py, store.py, locks.py, anchors.py, flush.py}` | L | 02's unit suite: region parse (function/class + per-file GLOBAL), whitespace trim, anchor shift under concurrent writers, region-lock fairness, flush-ASAP ordering, conflict on external change. Pure; no harness imports beyond `interfaces`. |
| **B2 Daemons** | 03 | `code_dev/daemons/{pool.py, writer.py, reader.py, bash.py, autoscale.py, registry.py}` | L | 03's suite: reactive-only scale (no spawn on attach), linear rate→size per kind, nested-dir sharing, bash persistent-shell reuse (no process per call), env equals the shadowed worker env (test), tree kill on Windows. |
| **B3 Graph** | 04 | `code_dev/graph/{ids.py, index.py, build.py, query.py}` | L | 04's suite: path → file node, function → exact body node, stable ids across reindex of unrelated files, callers/callees by id, `lookup` the only free-text entry, reindex after write visible. |
| **B4 Benchmark harness** | 05 | `minimal_harness/bench/code_loc/**` (new top-level, not in the package) | M–L | 05's suite: task mining with the leak regex, gold from `git diff` + `ast`, arm configs, deterministic scorer, ABBA interleave. Runs offline on fixtures. |
| **B5 Tools, persona, authority** | 06 + 01 | `scigent/code_dev/{tools.py, authority.py, prompt_unit.py}`; `scigent/tools/_bundled/code_dev/*.yaml`; `scigent/agents/_bundled/code_dev.yaml`; `scigent/prompts/code_dev.system_prompt.md`, `scigent/prompts/code_dev_turn_context.md` | M | Persona loads; `effective_tool_scope` resolves; authority matrix; tool impls run against fake `CodeDevRuntime`; arm switch produces the expected tool sets. |
| **B6 State + runtime composition** | 06 + 01 | `alembic/versions/<new>_session_active_dir.py`; `scigent/state/models.py` (two columns); `scigent/state/db.py` (`create_session` args + `set_active_dir`/`set_write_root` + getters); `scigent/code_dev/active_dir.py`; `scigent/code_dev/runtime.py` | M | Migration up/down on real PG (the CI job from X6); inheritance and validation tests; runtime composes fakes of B1–B3 and passes the integration scenarios 1, 3 and 5 with fakes. |

**Disjointness notes.**
- B5 owns `capability_policy.py`? **No**: the profile row goes to B7 to keep the security-matrix file with the other security edits. B5's persona YAML references the profile by name, so B5's tests run after B7 lands, or with a monkeypatched `PROFILES`.
- `state/db.py` is a hot file (9.6k lines). B6 adds methods only, at the end of the session section, so a rebase is easy.

### Wave 2 (parallel; needs B0 + the Protocols, and merges after Wave 1)

| Batch | Files owned (exclusive) | Size | Acceptance |
|---|---|---|---|
| **B7 Security seams** | `scigent/agents/capability_policy.py` (profile row); `scigent/kernel/fs_policy.py` (public `DENY_PREFIXES` alias only); `scigent/tools/format.py` (`fs_effect` field); `scigent/bio_tools/mcp_server.py` (`execute_and_stub` barrier branch); `scigent/kernel/agent.py` (api-path guard line, deleted with X1) | S–M | Profile-matrix test updated; `code_dev` empty builtins pinned; `fs_effect` structural test; `execute_and_stub` barrier ordering test with a fake runtime; the existing `tests/provider` wiring tests are unchanged and pass. |
| **B8 Lifecycle + delegation plumbing** | `scigent/gateway/runner.py` (attach/detach/shutdown calls; reconcile kind); `scigent/delegation/spawn.py` (`active_dir` pass-through); `scigent/tools/_bundled/delegate_task.yaml`, `delegate_parallel.yaml` (`active_dir` arg); `scigent/model/providers/claude_code.py` (`additional_context` composition for code-dev sessions on both paths); `scigent/session_host/contract.py`, `session_host/host.py` (create/update fields) | M | Integration scenarios 1–6 with the fake CLI; existing gateway and session_host suites green. |
| **B9 Qt** (gated on the UI-review commit) | `platforms/qt/contracts.py`, `core/real_core.py`, `fake_core.py`, `events.py`, `chat/controls.py`, `delegation/delegates.py`, the new-session flow in `shell/` (`session_rail.py`/`rail_header.py`; exact file chosen after the E–H commit), plus a new widget `chat/active_dir_chip.py` | M | Offscreen Qt tests from §6; visual check through the `run` skill. |

B7, B8 and B9 touch disjoint files. B8 and B9 both depend on `session_host/contract.py`: B8 owns it, and B9 consumes it read-only.

### Wave 3 (sequential)

- **B10. End-to-end + telemetry review.** S. Owner: 06.
  - Wires the real B1–B3 into `runtime.py` in place of the fakes (B6 owns that file, so B10 is a follow-up commit by the B6 owner).
  - Runs the full §6 suite.
  - Runs a manual livetest on this repo with Haiku: one code-dev host, two children, the bash barrier observed.
- **B11. Benchmark pilot** (05). This needs **user approval of subscription budget**: 20 tasks × arms × K=1, with `/usage` read before and after. Nothing here runs automatically.

### Dependency graph

```
B0 ──┬─> B1 ─┐
     ├─> B2 ─┤
     ├─> B3 ─┼─> B10 ─> B11 (user budget OK)
     ├─> B4 ─┘          ^
     ├─> B5 ──(needs B7 profile row to merge)
     ├─> B6 ─┐
     ├─> B7  ├─> B10
     ├─> B8 ─┤
     └─> B9 ─┘ (also gated on the UI E–H commit)
```

Max parallelism: 6 agents in Wave 1, 3 in Wave 2. Reviewers fan out per batch after each wave, as the user's workflow already does.

### What waits on user decisions (X1–X6)

| Decision | Effect on this plan | Can we build before it? |
|---|---|---|
| **X1** single backend | Code-dev is `claude_code`-only either way. With X1, B7's api guard line is deleted. | **Yes.** |
| **X2** subscription only | No impact: no model calls in any code-dev path. The graph and the daemons are deterministic. | Yes. |
| **X3** depth | The active-dir rule and daemon sharing are depth-agnostic. X3 only decides whether grandchildren exist. | Yes. |
| **X4** broker, park, mode persistence | Writes outside the write root and mode-0 limits are **stubbed** (deny / None) until X4 lands. `flush_session` is ready for park. | Yes, with stubs. **Full acceptance of 3.7 waits.** |
| **X5** soul regexes on Bash | `dev_bash` reuses `command_policy.evaluate_bash`. If X5 deletes the domain regexes, `dev_bash` inherits that automatically (no copy). | Yes. |
| **X6** migration owner | B6's revision file is authored now. Who applies it (launcher only, after a backup) is X6. B6's real-PG test needs the X6 CI job, or a local equivalent. | Author yes; ship after X6. |
| **T9** external MCP lane | Only benchmark arm B (Graphify). | B4 can run arm B outside scigent (Q5). |

---

## 8. Open questions for the owner

1. **Write boundary.** The active dir is a cwd, not a jail, and `..` is allowed. Is a separate user-set **write root** the right boundary, with writes outside it asking via the broker and denied until the broker exists? Or may code-dev write anywhere its cwd reaches?
2. **Can a child `cd` above the directory it was spawned in, during its life?** The creation rule (equal or a subdirectory) is settled. "Like Linux" suggests yes for reads. The proposal: reads and `cd` anywhere, writes bounded by the inherited (narrowing) write root.
3. **No SDK builtins for code-dev.** Is it acceptable that the code-dev persona has no builtin Read/Grep/Glob/Bash/Write/Edit, with everything going through the buffered tools and the bash daemon? This is the only way the barrier and the buffer hold on the default path.
4. **Mode-0 limits:**
   - no subagents at all;
   - one write batch per turn;
   - bash asks;
   - writer pool capped at 1.

   Confirm or edit these.
5. **Benchmark arm B (Graphify).** Add a narrow, config-declared external MCP lane in scigent, used only for that arm? Or run arm B with the raw `claude -p --mcp-config` outside scigent?

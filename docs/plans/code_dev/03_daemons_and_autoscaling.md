# 03. Daemons and autoscaling (reader, writer and bash daemons per active directory)

Status: plan, rev 1 (2026-12-23). Planning only; no product code has been changed. Every "today" claim below was read from the source on this date. Other sections are named by role (active directory/persona, buffer/region locks, graph, benchmark, throttling). Their numbers are assumed, so the interface names are the contract.

## 1. Goal

Give the code-dev persona fast, shared filesystem machinery for each **active directory**:

- **Reader daemons** serve buffered reads and graph lookups.
- **Writer daemons** flush the buffer to disk as soon as possible (flush-ASAP).
- A **bash daemon** keeps persistent shells, so a call does not pay for a fresh shell launch.

Daemons belong to an active-directory tree, not to a session. A nested active directory shares its ancestor's daemons. Each daemon kind scales reactively, as a linear function of its observed request rate.

Anything that touches the filesystem outside the buffer goes through a **flush barrier**: bash, the CLI builtins that remain, and other tools that touch files. Buffered dev ops never wait on that barrier.

Non-goals: the buffer data structure, region locks and anchor movement (buffer section); the graph index (graph section); persona tool lists and active-directory semantics (persona section). This section *executes* their work and *fences* the outside world against it.

## 2. Current state in the code (where this plugs in)

| Concern | Today | File / symbol |
|---|---|---|
| Where tool handlers run | Every scigent MCP tool is an **in-process SDK MCP server** inside the core process. This holds for host turns (A) and fan-out process B: `FanoutSupervisor._mcp_servers` builds `build_bio_mcp_server` for B too. Handlers move blocking work off the loop with `asyncio.to_thread`. | `scigent/bio_tools/mcp_server.py` (`_make_sdk_tool`, `execute_and_stub`), `scigent/delegation/fanout.py:833` |
| Loop model | `LoopThread`: one asyncio loop on a daemon thread with its own `ThreadPoolExecutor`. `WorkerProcessManager` keeps `host_loops` of them, plus a lazy `fanout` loop. | `scigent/model/providers/worker_process.py:316`, `:1643` |
| Builtin Bash | The CLI's own Bash tool spawns a shell per call **inside the CLI process tree**. Scigent sees it only through PreToolUse and `can_use_tool`. Its cwd is the session artifact dir (`agent.py:2804`, `extra["cwd"]`). On Windows it runs under Git Bash. | `scigent/model/providers/claude_code.py:192-223`, `scigent/kernel/agent.py:2804` |
| Builtin tool whitelist | `tools=` is `capability.builtins`. Mutating builtins never go in `allowed_tools`. | `scigent/agents/capability_policy.py` (`WRITE_BUILTINS`, `profile_builtins`) |
| PreToolUse trampolines (async, on the SDK loop) | The host trampoline is `LiveSession._hook_pre_tool_use`. With Q-11 it is registered with `timeout=30 s, on_failure="block"`. The fan-out side is `FanoutGate.pre_tool_use`. **S10:** a callback past its timeout fails closed, and concurrent callbacks overlap. | `worker_process.py:793-802`, `:1116`; `delegation/fanout_gate.py:98` (`PRE_TOOL_USE_HOOK_TIMEOUT_S = 30.0`), `:345` |
| Bash policy | `command_policy.evaluate_bash` and `fuse_scope.evaluate_bash_scope`. The gate maps `Bash` to `command` in `_FUSE_SCOPED_TOOLS`. | `scigent/kernel/command_policy.py:123`, `scigent/kernel/fuse_scope.py:1404`, `scigent/kernel/gates.py:575` |
| Capacity / RAM policies | `CapacityManager` covers the probe, `compute_caps` (pure), the FIFO `WeightedProcessSemaphore` (`try_acquire`, `set_paused` on red) and `AimdLimiter`. The throttling plan adds `HIGH/CUSTOM/NO_FANOUT` with `budget = ours + avail − reserve` and EWMA costs per process kind. | `scigent/runtime/capacity.py` |
| Process containment | The server Job Object (`KILL_ON_JOB_CLOSE`), `track(pid)` (nested job / process group), `kill_tree`, `new_group_popen_kwargs`. | `scigent/model/providers/proc_tree.py` |
| Worker env scrubbing | `build_worker_env` / `build_claude_worker_env` shadow secrets. | `scigent/model/providers/worker_env.py:97`, `:221` |
| Local scripts | `script_supervisor` is POSIX-only (it refuses on Windows). | `scigent/bio_tools/code/script_supervisor.py:23` |

**What must change** (owned here unless noted):

1. Add a new package `scigent/devd/` with the registry, groups, pools, autoscaler, bash shell and barrier.
2. Add a code-dev `bash` MCP tool backed by the bash daemon. The persona section removes builtin `Bash` from that persona's `tools=`.
3. Make one call to the barrier hook at the top of both PreToolUse trampolines, for builtins and other fs-touching tools that stay outside the buffer (integration batch).
4. Add the capacity kinds `bash_shell` (charged) and `devd_thread` (not charged) (integration batch).
5. Add the gate mapping `mcp__scigent_tools__bash → command`, so that Bash policy, FUSE scope and the broker apply unchanged (integration batch).

## 3. Detailed design

### 3.1 Execution model: threads and asyncio in the core, shells as processes

**Decision.** Reader and writer daemons are **asyncio worker tasks plus a bounded thread pool inside the core process**. Bash daemons are **OS processes**: persistent shells driven from asyncio.

Why not a process per daemon:
- The buffer is central and in-memory (the user decision: "the buffer is central for speed"). Every tool handler that reads or writes it already runs in the core process (§2, first row).
- A reader or writer in another process would have to serialise regions over IPC on every call, which defeats the buffer.
- File I/O releases the GIL, so a small thread pool gets real write parallelism across files.
- Reader work is mostly dict and region lookups over the buffer: microseconds, with the GIL held only briefly.

Why bash must be processes: a shell is a process. The point of the daemon is to keep it alive between calls.

Topology:

```
core process
 ├─ LoopThread "devd"        (reuse worker_process.LoopThread; one loop for all groups)
 │    ├─ DaemonRegistry       (routing table: group root -> DaemonGroup)
 │    ├─ DaemonGroup(root)    x G
 │    │    ├─ Pool[reader]    worker tasks -> devd-io executor
 │    │    ├─ Pool[writer]    worker tasks -> devd-io executor (per-file single flight)
 │    │    └─ Pool[bash]      worker tasks, each owning one ShellProcess
 │    ├─ Autoscaler tick      (every 250 ms; pure policy per (group, kind))
 │    └─ FlushLedger          (global flush sequence numbers -> barrier)
 └─ ThreadPoolExecutor "devd-io"  (max_workers = Σ reader.max + Σ writer.max, global cap 32)
```

Callers are MCP handlers on a `host-i` loop or the `fanout` loop. They hop to the devd loop with `asyncio.wrap_future(devd.submit(coro))`, so the SDK loop is never blocked. The PreToolUse barrier awaits the same way.

Why one devd loop and not one per group: groups are cheap queues, and the expensive work runs in the executor or in shells. One loop makes cross-group operations (absorbing a group, the global barrier) single-threaded and lock-free. If profiling shows loop saturation, groups can be sharded across N devd loops by `crc32(root)`, the same pattern as `WorkerProcessManager.loop_for`. That is a later knob, not v1.

The heavy CPU case is a whole-repo graph (re)index. It is **not** a reader-daemon job. The graph section owns indexing. If it is CPU-heavy, it runs in a subprocess so that it cannot jank the Qt UI, which shares the core process via `RealCore`. Reader daemons only serve lookups against the built index and the buffer.

**RAM policies.**

| Policy | reader.max | writer.max | bash.max (per group) | bash global cap |
|---|---|---|---|---|
| `HIGH_FANOUT` | min(8, cores) | min(4, cores) | min(8, cores) | semaphore-admitted (`bash_shell` weight) |
| `CUSTOM_FANOUT` | min(8, cores) | min(4, cores) | min(8, cores) | semaphore-admitted |
| `NO_FANOUT` | 1 | 1 | 1 | 1 per task tree (matches "depth-first, one at a time") |

Threads are not charged to the RAM semaphore: a few MB, below EWMA noise. Each shell is charged as kind `bash_shell`. The starting weight is 15 MB for Git Bash or POSIX bash; the throttling plan's measured-cost EWMA over the shell's process tree then replaces it. Scale-up uses the **non-blocking** `try_acquire`. If admission fails, the pool does not grow and requests queue. Red pressure retires idle shells at once, through `add_pressure_listener`. Sustained red parks through the throttling plan's park path.

### 3.2 Groups, nesting and routing

```python
# scigent/devd/registry.py
@dataclass(frozen=True)
class DirKey:
    path: str            # os.path.realpath + os.path.normcase on Windows; forward slashes; no trailing sep
    drive: str           # "" on POSIX; "c:" / UNC share root on Windows

class DaemonRegistry:
    def attach(self, active_dir: Path, holder: HolderId) -> GroupHandle: ...   # lifetime only; spawns no workers
    def detach(self, handle: GroupHandle) -> None: ...
    async def submit(self, kind: Kind, active_dir: Path, req: DevRequest) -> DevResult: ...
    def group_for(self, active_dir: Path) -> DaemonGroup | None: ...           # read-only, for UI/tests
    def gauges(self) -> dict[str, object]: ...

Kind = Literal["reader", "writer", "bash"]

@dataclass(frozen=True)
class HolderId:          # who keeps the group alive
    session_id: str
    agent_id: str | None # None = the session's main thread

@dataclass
class DevRequest:
    caller: HolderId
    op: str              # "read_region", "flush_file", "bash", ...
    payload: Any
    deadline_s: float | None
    fair_key: str        # caller.session_id + agent_id: the queue-fairness key
```

**Invariant N (no nested groups).** No live group's root is a strict ancestor of another live group's root.

- **Routing.** `route(D)` returns the group whose root is the longest ancestor-or-equal of `D`. With invariant N there is at most one candidate per path chain.
- **New group.** If no group covers `D`, create one rooted at `D`.
  - Then **absorb** every existing group whose root lies strictly under `D`. Their idle workers and shells move into the new group's pools, since shells hold no per-call state (§3.4). In-flight requests finish on the worker that holds them, and that worker then belongs to the new pool. Their rate-estimator histories are summed into the new group's estimator, so the load they already carried is kept.
  - This is still reactive: nothing is spawned because of the absorb.
- **Siblings.** Siblings (`/r/a`, `/r/b`) keep separate groups until something attaches at `/r`.
- **Attaching is not load.** `attach` only bumps a holder refcount. It creates the group entry if needed, with **zero workers**. That satisfies "never pre-emptive, e.g. not because a child with the same dir was spawned". A child that inherits its parent's dir, or a subdirectory of it (persona section rule), routes to the parent's group for free.
- **Moving active dir.** A session can change its active dir, like `cd`. The persona section calls `detach(old)` and then `attach(new)`. Routing uses the active dir carried on **each request**, never a cached session-to-group binding, so a move mid-turn is race-free.
- **Retirement.** A group with refcount 0, no queued or in-flight requests, and no outstanding flushes is closed after `group_idle_ttl_s` (default 300 s). Closing means writers exit, shells are terminated and the entry is removed. Absorbed groups simply disappear.
- **Pathological roots.** An active dir of `C:/` or `/` creates one group that absorbs everything. It stays correct, but the per-group max caps limit concurrency. The registry logs a warning. Whether to refuse such roots belongs to the persona section.

**Fair queueing inside a pool.** Each kind uses a deficit round-robin over `fair_key`, so one agent flooding reads cannot starve a sibling. There is also a per-caller in-flight cap: bash 2, reader 8, writer not applicable (writes are keyed by file, §3.3).

### 3.3 Reader and writer pools

The generic `Pool` in `scigent/devd/pool.py`:
- worker task loop: `req = await queue.get_fair(); res = await loop.run_in_executor(io_pool, ctx.run, handler, req)`;
- `ContextVar` context is propagated, as in `LoopThread.run_in_executor`;
- `scale_to(n)` adds worker tasks, or marks the surplus to exit when idle;
- per-request deadline handling;
- latency and queue-wait histograms for tuning.

**Reader handlers** are registered by the buffer and graph sections (`register_handler(kind="reader", op=..., fn=...)`). This section only executes them. Readers never touch disk for buffered files. For unbuffered files the handler may read disk, through the buffer's load path, so that the file becomes buffered.

**Writer pool and the flush protocol.**

- The buffer calls `FlushLedger.enqueue(file_path, snapshot_fn) -> FlushTicket(seq)`.
  - `seq` is a **global** monotonically increasing integer. It is assigned under the ledger lock, on the devd loop.
  - `snapshot_fn` renders the file's current bytes from its regions, under the buffer's own locks.
- **Per-file single flight with coalescing.**
  - At most one flush per file is in flight.
  - If more enqueues for that file arrive while it is in flight, they collapse into one follow-up flush. That flush carries the highest seq and renders the newest content at execution time.
  - Seqs absorbed by a coalesced flush complete together with it.
- **Write mechanics.** The handler steps, on the executor:
  1. Write to a temp file in the same directory: `.<name>.scigent-<seq>.tmp`.
  2. Optionally `fsync` (`devd_flush_fsync`, default off: no journaling, and the user prefers speed).
  3. `os.replace(tmp, path)` (atomic on NTFS and POSIX).
  4. Preserve the mode bits. Keep the original line endings and encoding as rendered by the buffer.
- **External-change check (compare and swap).** The buffer records `(mtime_ns, size, blake2b)` of the disk content it last loaded or wrote. Before `os.replace`, the writer re-stats the target.
  - If it differs, something outside the buffer wrote the file, such as bash, an editor or another persona.
  - In that case the writer **does not overwrite**. It returns `FlushConflict` to the buffer, which reconciles. Reconciliation is the buffer section's call: re-load and re-anchor, or surface it to the agent.
  - This is the safety net for writes that happen while bash is running (§3.6).
- **Transient errors.** On Windows, `PermissionError` or a sharing violation (AV scanners or editors holding the file) is retried at 50 ms, 200 ms and 1 s, then reported as `FlushFailed(seq, path, error)`. The region stays dirty in the buffer, and the barrier reports it (§3.6).
- **Crash semantics.** There is no journal (user decision). Unflushed edits die with the core. Flush-ASAP bounds the window to queue wait plus write time, typically single-digit milliseconds. Core shutdown drains the ledger with a 10 s bound (`devd_shutdown_drain_s`) and logs any loss.

### 3.4 Bash daemon

**Tool surface** (code-dev persona; the YAML manifest is the one authored home for its text):

```
bash(command: str, timeout_ms: int = 120000 (max 600000), description: str = "",
     cwd: str | None = None, env: dict[str,str] | None = None, allow_stale: bool = False)
  -> text: "<exit=N, ms=T[, waited_ms=W][, truncated: full output at <path>]>\n<stdout+stderr>"
```

- `cwd` defaults to the caller's active dir and may be relative to it. `..` is allowed: the active dir is a cwd, not a jail.
- `env` holds per-call additions on top of the scrubbed base env.
- `timeout_ms` defaults to 120 s and is capped at 600 s, mirroring Claude Code's Bash, so model habits carry over.

**Shell process (`ShellProcess`).**

- **Spawn.**
  - Windows: Git Bash `bash.exe`, found through `CLAUDE_CODE_GIT_BASH_PATH`, then the Git install path, then `where bash`. This is the same shell the CLI's Bash uses today, so model habits carry over. PowerShell is not offered, consistent with today's `tools=` whitelist that excludes it.
  - POSIX: `/bin/bash`, falling back to `/bin/sh` with a reduced feature set.
  - Flags: `--noprofile --norc`, stdin, stdout and stderr as pipes.
  - Env: `build_worker_env`-scrubbed (no secrets), plus `LANG=C.UTF-8`, `PYTHONUNBUFFERED=1`, `GIT_TERMINAL_PROMPT=0`, `PAGER=cat` and `GIT_PAGER=cat`. On Windows also `MSYS_NO_PATHCONV=1` is *not* set globally, because callers expect normal MSYS behaviour.
  - Containment: spawned under `proc_tree.track(pid)` (a nested Job on Windows, its own process group via `new_group_popen_kwargs` on POSIX), and inside the server job, so it is reaped if the core dies.
- **Per-call isolation.** The daemon writes one framed script to the shell's stdin:

  ```bash
  __scg_run() {
    ( cd -- "$1" || exit 97
      while IFS= read -r -d '' kv; do export "$kv"; done < "$2"   # per-call env file, NUL-separated
      exec </dev/null
      eval "$(cat -- "$3")"                                     # the command text, from a file
    ) >"$4" 2>&1
    printf '\n%s %d\n' "__SCG_DONE_$5" "$?"                     # on the shell's real stdout
  }
  __scg_run '<cwd>' '<envfile>' '<cmdfile>' '<outfile>' '<nonce>'
  ```

  - **Subshell `( … )`.** `cd`, `export`, `set -e`, traps, functions and aliases die with the call. The persistent shell never accumulates state, so any shell can serve any caller (pooling, no affinity) and absorbing a group is safe.
  - **Command and env passed as files.** There is no quoting through the pipe. Binary and huge commands are safe, and nothing is injected through the framing line.
  - **Output to a file**, never the control pipe. There is no framing ambiguity and no pipe deadlock on large output. The 128-bit random nonce on the done-line, read from stdout, defeats spoofing by a command's own output, which goes to the file anyway.
  - **stdin is `/dev/null`.** Interactive programs get EOF instead of hanging.
- **cwd does not persist across calls.** A command that does `cd sub` affects only that call. If the final `pwd` differs from the start, the result says so (`[cwd was reset to <active dir>]`). Changing the active dir is the persona section's `set_active_dir` tool, which keeps group routing honest.
- **Output caps.** The tool result carries head and tail, up to `devd_bash_output_chars` (default 30 000, matching the CLI). When it truncates, the full file is kept under the session artifact dir (`artifacts/<sid>/bash/<call>.log`, capped at 10 MB, then truncated) and its path is returned. The tmp env and cmd files are deleted after the call.
- **Timeouts and interrupts.**
  - On a deadline, or a user Stop (the interrupt chain via `binding.interrupted`), the daemon **kills the whole shell tree** with `TrackedTree.kill()` and spawns a fresh shell.
  - Hunting the subshell PID is avoided: MSYS `$!` is not a Windows PID (`/proc/<pid>/winpid` mapping) and process-group semantics differ on Windows. A rare respawn (around 100 to 300 ms) is cheaper than that complexity.
  - The call returns `exit=124` (timeout) or `exit=130` (interrupted) with the output captured so far.
- **Crash.** If the shell dies without a done-line, the call returns `shell_died`. It is **never** retried automatically, because side effects are unknown. The worker respawns lazily on its next request.
- **Health.** A shell is recycled after `devd_bash_recycle_calls` (default 500) calls, or when its RSS (psutil, whole tree) exceeds 200 MB while idle.
- **Background commands.** These are out of v1 scope (work item W3.9, deferrable). The design: `bash(background=true)` spawns a detached process outside the pool (a process launch is accepted there) and charges it as kind `local_script`. It returns a handle, and `bash_output(handle)` / `bash_kill(handle)` follow. The barrier applies at start.

**Security and policy.**
- The MCP tool name maps to `command` in `gates._FUSE_SCOPED_TOOLS`, so `evaluate_bash`, the FUSE scope, the soul or X5 outcome and the permission broker's per-mode policy see exactly what they see for builtin Bash today.
- The tool is classified as mutating, so it always reaches the gate. It is never listed in `allowed_tools`.
- Background bash uses the same gate.

**Concurrency.** There is a pool of shells per group, so no caller owns a shell. The per-caller in-flight cap is 2.

**Step-by-step mode (mode 0).**
- At mode 0 a group's `bash.max` is clamped to 1, and calls from different callers of the same tree serialise. This supports the user note that "code-dev personas, and subagent execution generally, face limitations in step-by-step throttle mode".
- The clamp is applied through `AutoscalePolicy.override_max(kind, tree_root_session)` from the throttling section. The broker's per-mode `ask` decisions stay with the broker.

### 3.5 Reactive linear autoscaler

This is a pure function plus a small per-(group, kind) state, ticked on the devd loop every 250 ms.

**Input.**
- `λ`: the **request arrival rate** for (group, kind), in requests per second.
- It is measured as arrivals in a sliding window of `W_k` seconds divided by `W_k`, over a ring of timestamps.
- Only real `submit` calls count. Attaches, spawns and absorbs never add arrivals: purely reactive.

**Target.**

```
n* = clamp( ceil(a_k + b_k · λ) , min_k , max_k(policy, mode) )
```

`b_k` has units of seconds and is read as the mean service time over the target utilisation, `S_k / ρ_k` (Little's law). The function stays linear in `λ`, as the user asked. `a_k` is the warm floor while there is any traffic.

**Hysteresis and cooldowns.**
- **Up:** if `n* > n`, grow at once to `n*`, limited by `up_step_k` per tick and `up_cooldown_k` between growth events. For bash, each new shell must also pass `capacity.try_acquire("bash_shell")`.
- **Down:** shrink only if `n* ≤ n − h_k` has held continuously for `down_hold_k` seconds. Shrink by one worker per `down_hold_k`, retiring only idle workers. Busy workers are never killed to scale down.
- **To zero:** if `λ = 0` for `idle_ttl_k`, scale to `min_k`, which is 0 for bash and readers.
- A writer stays ≥ 1 while the group has an outstanding flush (§3.3). That is load, not pre-emption.

**Starting constants** (replaced by tuning, §3.7):

| kind | W | a | b (s) | min | max | up_step / up_cooldown | h | down_hold | idle_ttl |
|---|---|---|---|---|---|---|---|---|---|
| reader | 2 s | 1 | 0.01 | 0 | §3.1 table | 4 / 0 s | 1 | 10 s | 60 s |
| writer | 2 s | 1 | 0.03 | 0 (≥1 with outstanding flushes) | §3.1 table | 2 / 0 s | 1 | 10 s | 60 s |
| bash | 20 s | 0 | 2.5 | 0 | §3.1 table | 1 / 1 s | 1 | 60 s | 180 s |

Worked bash example: λ = 1 call every 4 s (0.25/s) gives `ceil(0.625)` = 1 shell. Ten agents each calling every 4 s (2.5/s) gives `ceil(6.25)` = 7 shells.

**The long-command problem (open question Q1).** A pure rate law starves the queue behind long commands. With one shell busy for 10 minutes on a test suite and λ ≈ 0.1/s, the target is 1, so the next call waits 10 minutes.

The recommended fix adds a reactive **occupancy floor**: `n* ≥ min(max_k, busy + 1)` when the queue is non-empty. It still reacts only to actual load, but it is not strictly "linear in rate", so the owner must sign off. Without it, the fallback is the documented queue wait plus the result field `queued_ms`.

```python
# scigent/devd/autoscale.py  (pure; no clock, no I/O)
@dataclass(frozen=True)
class AutoscaleParams: window_s: float; a: float; b: float; min: int; max: int
    up_step: int; up_cooldown_s: float; hysteresis: int; down_hold_s: float; idle_ttl_s: float
    occupancy_floor: bool

@dataclass
class AutoscaleState: n: int; last_up: float; below_since: float | None; last_arrival: float | None

def decide(p: AutoscaleParams, s: AutoscaleState, *, now: float, rate: float,
           busy: int, queued: int, outstanding_flushes: int = 0) -> tuple[int, AutoscaleState]: ...
class RateWindow:  # ring of arrival timestamps; rate(now) = count(now - W, now] / W
```

**Same inputs, same answer.** `decide` is deterministic in its arguments (tests pin this, mirroring `compute_caps`).

### 3.6 Flush barrier for bash and other fs-touching operations

**What waits.** Anything that can touch the filesystem outside the buffer:
- the `bash` MCP tool (and background bash);
- any CLI builtin still offered to a persona (`Read`, `Glob`, `Grep`, `Write`, `Edit`, builtin `Bash`, `NotebookEdit`);
- scigent tools tagged `fs_external: true` in their manifest (e.g. `run_script`, `run_python`, the document tools).

Buffered dev ops (buffer reads and writes, graph lookups) never wait.

**Scope: global, by epoch.** Recommended and decided here, because it follows from the user's own rules.
- Bash can `cd ..` and touch anything ("we cannot know what it touches"). So only a **global** fence is correct. A tree-scoped fence misses a bash call in `/r/a` running `cat ../b/x.py` while `/r/b` has a pending flush.
- The cost stays small:
  - The fence is an **epoch snapshot**, not "wait until quiet": `target = FlushLedger.last_seq` at the moment the op arrives. The op waits only until every seq ≤ target is *resolved* (flushed, coalesced into a flushed seq, or failed). Flushes enqueued afterwards do not hold it, so it cannot starve.
  - Under flush-ASAP the wait is roughly one write latency.
  - When `outstanding == 0` the barrier is a single integer compare.

```python
# scigent/devd/barrier.py
@dataclass(frozen=True)
class BarrierOutcome:
    waited_ms: int
    flushed: int
    failed: tuple[FlushFailure, ...]       # path, seq, error, region ids
    timed_out: bool
    pending: tuple[str, ...]               # paths still unresolved at timeout (≤ 10 listed)

class FlushLedger:
    def enqueue(self, path: str, snapshot_fn) -> FlushTicket: ...
    def last_seq(self) -> int: ...
    def resolved_through(self) -> int: ...          # low watermark: every seq <= it is resolved
    async def wait_resolved(self, target: int, timeout_s: float) -> BarrierOutcome: ...

async def fence(tool_name: str, *, timeout_s: float) -> BarrierOutcome: ...
def after_external_op(scope_hint: Path | None) -> None: ...   # -> Buffer.reconcile_external(...)
```

`resolved_through` is a watermark over a min-heap of unresolved seqs. Parallel writers on different files complete out of order, and the watermark advances only past the contiguous resolved prefix.

**Where the fence runs.**
1. **The `bash` MCP tool:** inside its handler, before writing to the shell. Its wait budget is `devd_barrier_timeout_s` (default 30 s). Nothing bounds an MCP handler except the turn.
2. **Builtins and other personas:** a single call, `await devd.barrier.pre_tool_use_fence(hook_input)`, at the top of `LiveSession._hook_pre_tool_use` (`worker_process.py:1116`) and of `FanoutGate.pre_tool_use` (`fanout_gate.py:381`). That covers host turns, Q-11 children and fan-out children at every depth.
   - The budget must stay **below the hook timeout**, which is 30 s and fails closed under S10. The budget is therefore `min(devd_barrier_timeout_s, PRE_TOOL_USE_HOOK_TIMEOUT_S − 5 s)` = 25 s.
   - The fence returns `None` to let the normal gate proceed. On timeout it returns the standard `_pre_deny(...)` with the reason text below. The hook must never raise.
   - The fence is cheap when nothing is outstanding. It is applied to **all** personas whenever the ledger has outstanding flushes, so a non-code-dev session reading a file a code-dev agent just edited never sees stale bytes.
   - The non-Q-11 host matcher (`worker_process.py:802`) has no explicit timeout today. The integration item gives it the same 30 s, `on_failure="block"` registration.

**After the op.** Once a fenced op completes, call `after_external_op(scope_hint)`. The buffer then re-stats its **resident** files for out-of-buffer changes, using the same `(mtime_ns, size, hash)` triple as §3.3. Bash passes `None` (unknown scope: check all resident files). The builtins `Write` and `Edit` pass their `file_path`.

Concurrency with ongoing flushes: during a long bash run, other agents' buffered ops and flushes continue, as the user decided. A real conflict (bash and a flush hitting the same file) is caught by the writer's compare-and-swap (§3.3) and handed to the buffer's reconcile, never silently clobbered.

**How the agent is told it waited.**

| case | effect on the call | what the agent sees |
|---|---|---|
| no wait (< 50 ms) | runs | nothing |
| waited | runs | bash: header field `waited_ms=W (N flushes)`. Builtins: nothing extra; the UI shows it. |
| any wait > 1 s | runs | UI `ActivityEvent(kind="barrier_wait", session, agent, tool, pending_paths)` through the existing tool-progress path (`TurnBinding.tool_progress`), so the subagent tree shows "waiting on flushes" |
| a flush in the fence **failed** | **does not run**, unless `allow_stale=true` (bash only) | `error: flush_failed — buffered edits to <paths> are NOT on disk (<errno>). Fix the cause (e.g. the file is locked), or pass allow_stale=true to run against disk as it is.` Builtins: the PreToolUse deny carries the same text. |
| timeout | **does not run** | `error: barrier_timeout — waited 25 s for N pending flushes (<paths>); no command was run. Retry, or check the writer status.` |

Refusing to run on a failed or stalled flush is deliberate. Running tests against stale code is the silent failure the buffer must never cause. `allow_stale` is the explicit escape hatch.

### 3.7 Tuning plan

1. **Instrument first.** For each (group, kind), record:
   - arrival timestamps, queue wait, service time and the worker count over time;
   - for bash, also spawn latency and shell RSS;
   - for writers, write latency by file size.
   Recording uses `telemetry` spans in a dedicated `devd.*` namespace and a JSONL trace (`$SCIGENT_HOME/devd/traces/*.jsonl`). Gauges are exposed through `DaemonRegistry.gauges()` for the Usage drawer.
2. **Collect traces** from the benchmark's arm-C runs and from real code-dev sessions. There are no model calls in tuning itself.
3. **Replay simulator** (`scripts/devd_replay.py`): a discrete-event replay of a recorded trace through `autoscale.decide` under candidate parameters.
   - Objective per kind: `p95(queue_wait) + c_k · worker_seconds`.
   - `c_k` is set so that one bash shell-minute costs about the same as 200 ms of p95 wait. Readers and writers are near-free, so they lean toward lower wait.
   - Grid search over `(a, b, W, down_hold)`.
   - This is deterministic and runs in CI on a fixture trace, as a regression check.
4. **Initial calibration of b_k** from measured service-time medians: `b = S_median / 0.7` for readers and writers, `/ 0.8` for bash.
5. **Spike S-D1** before W3.4 lands (scratch only, no product code):
   - measure per-call latency on this Windows box for `subprocess.run(["bash","-c",cmd])`, the CLI builtin Bash (from transcript timings), and a persistent Git Bash with the subshell framing;
   - verify the job-object kill of a Git Bash tree, including MSYS grandchildren;
   - measure idle RSS of a Git Bash shell.
   The daemon's value on Windows rests on the MSYS shell startup cost; if the spike shows under 30 ms savings, bash pooling stays but `bash.max` defaults shrink.

### 3.8 Lifecycle summary and failure handling

| event | behaviour |
|---|---|
| core start | The registry is created lazily on the first `attach` or `submit` (no devd loop until code-dev is used). |
| session or child gets an active dir | `attach`: refcount only |
| first request | the group pool grows from 0 according to `decide` |
| absorb (ancestor dir attached) | workers and shells adopted; estimator histories summed; in-flight unaffected |
| park (throttling layer A or B) | stop admitting bash; let in-flight bash finish up to the park bound (30 s), then kill; writers **drain** before the session's park completes (flush-ASAP; no journal). Readers are irrelevant. |
| red memory pressure | idle shells retired immediately; no growth (`try_acquire` fails) |
| devd loop thread dies | the registry is marked unhealthy; pending futures fail with `devd_unavailable`; the loop is restarted once; on a second failure, code-dev tools return errors and the fence degrades to a no-op with a loud log (the fence must not deadlock all personas) |
| writer handler raises | `FlushFailed`, region kept dirty, surfaced at the next fence |
| shell dies | the call returns `shell_died`; respawn on demand |
| core shutdown | drain the ledger (≤ 10 s), kill shells (the job also guarantees it), log unflushed paths |

## 4. Interactions with other sections (pinned interfaces)

**Needed from the buffer / region-locks section:**
- `Buffer.render_file(path) -> bytes`, the `snapshot_fn` used by `FlushLedger.enqueue`, called on a writer thread, so it must be thread-safe.
- `Buffer.on_flush_result(path, seq, ok | FlushConflict | FlushFailed)`.
- `Buffer.reconcile_external(paths: Iterable[Path] | None)`, called after fenced ops and on `FlushConflict`.
- `Buffer.disk_fingerprint(path) -> (mtime_ns, size, digest)`: the CAS baseline.
- The buffer **calls** `FlushLedger.enqueue` as soon as a region edit commits (flush-ASAP is the buffer's trigger; the ledger and writers are this section's).

**Needed from the active directory / persona section:**
- `active_dir(session_id, agent_id) -> Path` for the caller, available inside MCP handlers through the dispatch context (`DispatchContext` / the binding ctx).
- `attach` / `detach` calls on active-dir set and change, and on session close or park.
- The code-dev persona's `tools=` drops builtin `Bash` (and the buffered file builtins) and adds `mcp__scigent_tools__bash`.
- The policy on refusing pathological roots.

**Needed from the throttling section:**
- `FanoutPolicy` (`high | custom | none`), the capacity kinds and EWMA cost hooks, `add_pressure_listener`, `try_acquire`.
- The autonomy mode per tree root, for the mode-0 clamp (`AutoscalePolicy.override_max`).
- The park hook ordering: devd drains before a checkpoint is written.

**Needed from the gates / broker owner:** the `_FUSE_SCOPED_TOOLS` mapping for the bash MCP tool, and its tool category for the per-mode broker table.

**Provided to the graph section:** `register_handler("reader", op, fn)` and `DaemonRegistry.submit("reader", ...)`. Graph lookups ride the reader pool. The graph's re-index hook subscribes to `on_flush_result(ok)`.

**Provided to the benchmark section:** `DaemonRegistry.gauges()` and the devd trace JSONL, for efficiency metrics in arms A, B and C.

## 5. Risks

1. **GIL and UI jank.** Readers and writers share the core process with Qt (`RealCore`). Mitigations: lookups are small, big CPU work belongs to the graph section's subprocess, and `devd-io` has a global cap of 32. Measure with the trace (frame-time telemetry on the Qt side).
2. **Global fence latency under heavy multi-repo writing.** This is bounded by flush-ASAP and the epoch snapshot. If traces show p95 fence waits above 200 ms, revisit scoping to the "group root plus explicit cwd" heuristic. That would be an owner decision, since it weakens correctness.
3. **Windows shell semantics.**
   - MSYS path conversion surprises.
   - Git Bash missing on a machine (the bash tool is then hidden, per the "works or hidden" rule in the review's X5).
   - AV-locked files during `os.replace`.
   - Spike S-D1 retires the unknowns.
4. **Hook-timeout interplay.** A fence that waits too long in PreToolUse makes the CLI fail closed with a generic message. The 25 s budget plus our own deny text prevent that, and tests pin it.
5. **Lost edits on a core crash** (no journal, by decision). The window is tiny but non-zero. It is logged at the next start only if the buffer persists a dirty-set marker, which it does not; the owner has accepted the risk.
6. **Pure-linear starvation behind long commands** (Q1).
7. **Absorb races.** A group absorbed while its holder detaches: all registry mutations happen on the devd loop thread, so this is single-threaded by construction.

## 6. Tests and acceptance

There are no model calls and no network. Tests live under `tests/devd/`.

- `test_autoscale.py`:
  - `decide` determinism (same args, same output);
  - up and down hysteresis, cooldowns, min and max, idle-to-zero;
  - the outstanding-flush floor for writers;
  - the occupancy floor on and off;
  - linearity: `n*` as a function of λ is affine before clamping;
  - attach and absorb produce **zero** arrivals (no pre-emptive scale).
- `test_registry.py`:
  - normalisation (Windows case and drive, UNC, symlink realpath);
  - invariant N under random attach orders (a property test);
  - siblings stay separate; the ancestor absorbs;
  - routing uses the per-request dir; retirement after TTL.
- `test_pool.py`: deficit round-robin fairness (a flooding caller cannot starve another), the per-caller in-flight caps, `scale_to` retiring only idle workers, and ContextVar propagation.
- `test_flush_ledger.py`:
  - watermark with out-of-order completion;
  - coalescing per file;
  - CAS conflict on an externally modified file;
  - Windows `PermissionError` retry, using an injectable `replace` function;
  - the epoch fence does not starve under continuous enqueue;
  - fence outcomes for `failed` and `timeout`.
- `test_bash_shell.py` (skipped if no bash):
  - framing with adversarial output (fake done-lines, binary, 50 MB output, which is capped and spilled);
  - per-call isolation (`cd`, `export`, `set -e` and function definitions do not leak to the next call);
  - per-call env; `/dev/null` stdin (a `read` returns EOF at once);
  - timeout kills the grandchildren (`sleep 100 & sleep 100`), the shell respawns and the next call works;
  - interrupt gives exit 130;
  - non-UTF-8 output is decoded with replacement;
  - Windows: the job kill reaps MSYS children (psutil check).
- `test_pre_tool_use_fence.py`, with fake hook inputs:
  - the fence returns quickly when idle;
  - it denies with the pinned text on timeout, within `PRE_TOOL_USE_HOOK_TIMEOUT_S − 5`;
  - it never raises, even on an internal error.
- Integration (fake CLI, as in `tests/worker_process`):
  - a code-dev turn interleaves buffered edits and `bash` (`python -c "print(open('f').read())"`), and bash sees the edited bytes every time across 200 randomized interleavings;
  - two sessions with nested active dirs share one group (gauge assert);
  - a non-code-dev builtin `Read` after a code-dev edit sees the new bytes.
- **Acceptance:**
  - every test above is green on Windows and Linux CI;
  - S-D1 numbers are recorded;
  - the replay simulator reproduces the chosen parameters from the fixture trace;
  - no new pay-per-token path (the structural test from X2, where present, passes).

## 7. Work items (disjoint file ownership)

Sizes: S ≈ <250 LOC, M ≈ 250–600, L ≈ 600–1000 (tests included).

**Batch D1** (fully parallel; no shared files):

| id | item | owns (new unless noted) | size |
|---|---|---|---|
| W3.0 | Spike S-D1: shell latency, kill semantics, RSS (scratch scripts only; numbers into this section's changelog) | scratchpad only | S |
| W3.1 | Pure autoscaler + `RateWindow` | `scigent/devd/autoscale.py`, `tests/devd/test_autoscale.py` | S |
| W3.2 | Generic pool (fair queue, `scale_to`, per-caller caps, histograms) | `scigent/devd/pool.py`, `tests/devd/test_pool.py` | M |
| W3.3 | `FlushLedger` + writer handler (atomic replace, CAS, retries, coalescing) + `fence` / `after_external_op`. Defines `BufferPort` as a local `Protocol`, so it does not block on the buffer section. | `scigent/devd/barrier.py`, `scigent/devd/flush.py`, `tests/devd/test_flush_ledger.py` | M |
| W3.4 | `ShellProcess` + shell discovery + path conversion + framing + kill/respawn | `scigent/devd/bash_shell.py`, `scigent/devd/shell_discovery.py`, `tests/devd/test_bash_shell.py` | L |

**Batch D2** (after D1):

| id | item | owns | size |
|---|---|---|---|
| W3.5 | `DaemonRegistry`, `DaemonGroup`, nesting and absorb, lifecycle, devd `LoopThread` bootstrap, `DevdSettings` (reads `ScigentConfig` via `getattr` with local defaults until W3.8) | `scigent/devd/registry.py`, `scigent/devd/group.py`, `scigent/devd/settings.py`, `scigent/devd/__init__.py`, `tests/devd/test_registry.py` | M |
| W3.6 | The `bash` MCP tool: manifest, handler, result formatting, output spill, `allow_stale`, barrier header | `scigent/tools/_bundled/dev/bash.yaml`, `scigent/devd/tools.py`, `tests/devd/test_bash_tool.py` | M |
| W3.7 | Replay simulator + fixture trace + CI check | `scripts/devd_replay.py`, `tests/devd/fixtures/trace_small.jsonl`, `tests/devd/test_replay.py` | S |

**Batch D3** (integration; touches shared files, so one owner per file and run serially with the other sections' integration items):

| id | item | owns (edit) | size |
|---|---|---|---|
| W3.8 | Config fields `devd_*` (timeouts, caps, autoscale overrides per kind) + validation | `scigent/config.py` | S |
| W3.9a | PreToolUse fence call + the timeout and `on_failure` for the non-Q-11 matcher | `scigent/model/providers/worker_process.py` | S |
| W3.9b | Fence call in the fan-out gate | `scigent/delegation/fanout_gate.py` | S |
| W3.10 | The bash MCP tool in `_FUSE_SCOPED_TOOLS` and its broker category | `scigent/kernel/gates.py` | S |
| W3.11 | `bash_shell` cost kind, pressure-listener wiring, park drain hook | `scigent/runtime/capacity.py` (plus the throttling section's park module) | S |
| W3.12 | Gauges in the Usage drawer (Qt) | the Qt usage widget file the UI owner names | S |
| W3.13 (deferrable) | Background bash (`background=true`, `bash_output`, `bash_kill`) | `scigent/devd/background.py`, its manifests and tests | M |

Total ≈ 3.5–4.5k LOC including tests. D1 is five parallel agents, D2 three, D3 is serial per file.

## 8. Open questions for the owner

1. **Q1. Occupancy floor for bash autoscaling.** A strictly rate-linear law lets one long command (a 10-minute test run) block the next call for its whole duration at low λ. Add the reactive floor `n ≥ busy + 1 while the queue is non-empty`? It reacts to actual load only, but it is not purely linear in rate. Recommendation: yes.
2. **Q2. Barrier on a failed flush.** Refuse to run bash or builtins until the agent fixes the cause or passes `allow_stale=true` (recommended), or run anyway with a warning header?
3. **Q3. Fencing personas other than code-dev.** Apply the global fence to every persona's builtin file tools whenever flushes are outstanding (recommended: near-zero cost, and no stale reads across sessions), or only to code-dev trees?

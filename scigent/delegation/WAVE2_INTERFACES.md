# Wave 2: interfaces and ownership (persistent host wiring, fan-out process B, Q-11)

> **Note (2026-12-22):** the web/browser platform (`scigent/platforms/web/`) referenced below was removed; see `docs/WEB_REMOVAL.md` for where its runtime pieces moved. This file is kept as history.

This document pins the wave-2 design so five build workstreams (A to E) can work in parallel. It is
orientation for builders. Per CLAUDE.md the code is authoritative: the stub modules
`fanout.py`, `fanout_gate.py`, `agent_defs.py` and `fanout_prompts.py` hold the exact signatures, and
when a stub and this text disagree, the stub wins. Sources: plan §3.0–3.5, §4, §5 Phases 1/2/4/5 and
§7.1, and `scigent_spikes.md`. The spike verdicts override older plan text.

> **Superseded in part (2026-12-22, ledger-only).** The research memo, report and research brief
> were removed. Every `memo_governed`, `fanout_memo`, `memo_admission` and memo/report mention
> below (S4, the R1 route rule, the `route_brief` / `route_single_delegate` / `_mint_fanout_child`
> signatures) is history; the code no longer has them. See `scigent/state/LEDGER_ONLY.md`.

## 0. Invariants (every workstream)

| # | Rule |
|---|---|
| I1 | Every new path sits behind its kill switch: `SCIGENT_PERSISTENT_SESSIONS`, `SCIGENT_CAPACITY_MANAGER`, `SCIGENT_FANOUT_MODE` (`legacy` by default), `SCIGENT_FANOUT_SINGLE`. With all flags off, behaviour is byte-for-byte wave-1: the same tool schemas, prompts and DB writes, and no new thread, loop or process. Each workstream adds one flags-off test for its own seam. |
| I2 | Fail closed. An unknown `tool_use_id`, an unbound `agent_id`, a stale turn generation or an exception inside a callback all mean **deny**. No ordering fallback is allowed anywhere. |
| I3 | Model-facing text has one authored home and is composed at a named seam, with a structural test. No `tests/prompt_dup_allowlist.txt` rows are added. |
| I4 | Live fan-out UI progress goes over the multiplexed `WS /v1/sessions/updates` channel. Never open one SSE stream per child. |
| I5 | Tests use the real `claude.exe` 2.1.337 plus the mock Messages API (`tests/support/mock_messages_api.py`). No real model calls. Kill every spawned CLI. |
| I6 | Nothing under `scigent/platforms/qt/**`, `tests/qt/**`, `packaging/**`, `.github/**` or `pyproject.toml` may be edited. `scigent/platforms/web/app.py` may be changed **only through the cross-owner request in §7.4**. |

## 1. Spike corrections applied to the plan

| Spike | Design consequence (binding) |
|---|---|
| S1c | **PreToolUse is the authoritative gate** for the coordinator allowlist and for every per-child decision. `can_use_tool` is a second layer only, because it is never called for Read, Glob, Grep, read-only Bash or Agent. B's session `tools` = `{Agent}` ∪ the union of the children's builtin scopes (`fanout_gate.session_tools_for_children`). `AgentDefinition.tools` still narrows each child. |
| S1 | MCP binding: the handler reads `_meta["claudecode/toolUseId"]` = T, then looks up the PreToolUse record T → `agent_id` X, then the child. One adapter, `dispatch_binding.current_tool_use_id()`, has a structural test pinned to mcp 1.x. A per-child inline SDK server is impossible. |
| S2 | `agent_id == task_id`. `brief_id ↔ P` comes from PreToolUse(Agent), and `P ↔ task` from the **first** `TaskStarted` per task_id. |
| S3b | PreToolUse(Agent) `updatedInput` always sets `run_in_background` explicitly: fresh and in-host use `true`, fork uses `false` (one coordinator wake). The per-process cap is 20 subagents. B's env sets `CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS` = `max_children_per_fanout`, and the host's env (Q-11) sets it to the background-delegate cap. |
| S4 | The SubagentStop top-level `{decision:"block", reason}` re-drives a child (at most 8 times). It is used only in Phase 5 (memo and review), so R1 and R2 stay on the legacy path in wave 2. The terminal source is TaskNotification or a terminal TaskUpdated, never SubagentStop alone. |
| S5 | Deny model-initiated `SendMessage` and `TaskStop` on any main thread (`fanout_gate.MAIN_THREAD_DENIED_TOOLS`). `stop_task` leaves a partial transcript. A `completed` status whose summary begins `NOTE: this agent stopped at its … turn limit` is an iteration-cap exit. |
| S10 (open) | Hook timeout behaviour (fail-open or fail-closed) and concurrent hook calls are **prerequisites for C's acceptance**. Until S10 is recorded, PreToolUse never awaits the network. Only `can_use_tool` runs the LLM reviewer. |
| S11 (resolved) | Q-11: when the host is idle and an in-process background subagent completes, does the CLI start a main-thread turn by itself in SDK streaming mode? **YES** (`scigent_spikes.md` S11): about 30 ms after the TaskNotification the CLI runs its own turn (`origin.kind == "task-notification"`, no `user_message_uuid`), and this happens for any background task. The §6.4 policy is implemented in A; `SCIGENT_FANOUT_SINGLE` acceptance is no longer blocked on S11. |

## 2. File ownership (each file has exactly one owner)

| WS | Scope | Owns (edit rights) |
|---|---|---|
| **A** | Host persistent wiring (1.2–1.6, 1.8 consumer), host-side capacity, the live-host side of Q-11 | `scigent/model/providers/worker_process.py`, `scigent/model/providers/claude_code.py`, `scigent/model/router.py`, `scigent/gateway/runner.py`, `scigent/model/inflight.py`, `scigent/runtime/capacity.py`, `scigent/config.py` (the single owner for **all** new config fields), `scigent/onboarding.py` (doctor rows), `tests/conftest.py`, `tests/support/**`, `tests/worker_process/**`, `tests/provider/**`, new `tests/host_persistent/**` |
| **B** | Fan-out process core | `scigent/delegation/fanout.py`, `scigent/delegation/fanout_prompts.py`, new `scigent/delegation/prompts/{fanout_coordinator,fanout_delegation_stub,fanout_dispatch,host_single_dispatch}.md`, new `tests/fanout/**` |
| **C** | Gating and S1 binding | `scigent/delegation/fanout_gate.py`, new `scigent/bio_tools/dispatch_binding.py`, `scigent/bio_tools/mcp_server.py`, `scigent/kernel/gates.py`, new `tests/fanout_gate/**` |
| **D** | Spawn-path integration, DB and UI transport | `scigent/delegation/spawn.py`, `stop_registry.py`, `query.py`, `fanout_bridge.py`, `child_streams.py`, new `scigent/delegation/fanout_sink.py`, `scigent/state/db.py`, `scigent/state/models.py`, `alembic/versions/<new wave-2 revision>` (**the only** new revision: the `worker_processes` table for A is included in it), `scigent/platforms/web/child_sessions.py`, `scigent/platforms/web/activity.py`, `scigent/platforms/web/child_stream.py`, new `scigent/platforms/web/session_updates_hub.py`, frontend `src/lib/sessionUpdatesSocket.ts`, `src/hooks/SessionUpdatesProvider.tsx` and the Agents-panel store consumer, `tests/fanout_bridge/**`, new `tests/spawn_fanout/**`, new `tests/integration/test_wave2_*.py` |
| **E** | Prompt seam and agent definitions | `scigent/kernel/agent.py`, new `scigent/kernel/prompt_assembly.py`, `scigent/delegation/agent_defs.py`, new `scigent/delegation/prompts/child_brief_prefix.md`, `scigent/prompts/**`, new `tests/prompt_assembly/**` |

Cross-cutting files (only the owner edits them; other workstreams send requests):

| File | Owner | Others need |
|---|---|---|
| `config.py` | A | B or D may need timer env knobs. The defaults come from existing fields (`child_stall_s`, `max_children_per_fanout`), so no new field is expected. Any new field is requested from A. |
| `runner.py` | A | A adds calls to `fanout.on_host_interrupt` (inside `interrupt`, before the provider interrupt) and `fanout.run_turn_epilogue` (at the end of `run_turn`, under `lock_for`). Both already exist as flags-off no-ops, so they can be wired now. |
| `agent.py` | E | The public methods in §6.5, consumed by C and D. A must **not** edit agent.py: the live and one-shot decision is provider-side (§3.1). |
| `db.py` / `models.py` / alembic | D | A's `worker_processes` API (§3.3) |
| `mcp_server.py` | C | A and D pass `dispatch_resolver` into `build_bio_mcp_server` / `_build_mcp_servers` |
| `app.py` | Qt workflow (off-limits) | D's 15-line WS hub drain, requested via `cross_owner_edits` (§7.4) |
| `tests/support/**`, `tests/conftest.py` | A | Other workstreams put fixtures in their own `tests/<area>/conftest.py` |

## 3. Shared types (create first; everyone imports them)

### 3.1 `scigent/bio_tools/dispatch_binding.py` (owned by C; must land first, at about 60 lines)

```python
@dataclass(frozen=True)
class DispatchContext:                 # the per-call identity of one scigent MCP tool call
    session_id: str                    # authoritative scigent session (host, or the child row)
    active_agent_id: str               # persona authority ("" = denied, as today)
    tool_use_id: str | None
    allowed_tools: frozenset[str] | None          # bare names; None = everything advertised
    tool_cache_resolver: Callable[[], Any] | None
    tool_events: list[dict[str, Any]] | None      # host: the per-turn buffer; child: the bridge-fed buffer
    on_tool_invocation: Callable[..., Any] | None = None
    on_tool_result_capture: Callable[..., Any] | None = None
    tool_cache_bypass: Callable[[str, dict], bool] | None = None
    registry_lookup: Callable[[str], list[Any]] | None = None       # find_tools
    run_tool_on_behalf: Callable[[str, dict], Awaitable[str]] | None = None  # request_tool (gated)
    on_expand: Callable[[str], str] | None = None
    ctx: contextvars.Context | None = None        # run the handler body in ctx.copy()

DispatchResolver = Callable[[str | None, str], Awaitable[DispatchContext | None]]  # (T, bare tool) → ctx | None

def current_tool_use_id() -> str | None: ...   # mcp request_ctx meta["claudecode/toolUseId"] (mcp 1.x)
```

`mcp_server._make_sdk_tool`, `make_meta_tools` and `_make_expand_tool` gain a keyword
`dispatch_resolver: DispatchResolver | None = None`. When it is `None`, today's closure capture is
byte-identical. When it is set, every call resolves `dc = await resolver(current_tool_use_id(), name)`.
A `None` result returns `{"is_error": True}`, a refusal with nothing executed. The handler then uses
`dc.*` wherever it uses `_sid`, `_active_agent_id`, `_cache_resolver` and `_events` today. The same
resolver serves the persistent host (A: T → turn binding) and B or Q-11 children (C:
`FanoutGate.resolve_dispatch`).

### 3.2 `scigent/kernel/prompt_assembly.py` (owned by E; must land early)

```python
@dataclass(frozen=True)
class PromptLayerInputs:   # every value _build_system_prompt reads today, in layer order
    soul_md: str; identity: str; persona_manual_parts: tuple[str, ...]
    reference_cards: str; findings_digest: str; user_md_block: str; project_memory: str
    skills_list: str; catalog_md: str; persona_catalog_md: str
    system_prompt_extras: str; l9_reminders: str
    session_id: str; active_agent_id: str; role: str; capability_status: str

@dataclass(frozen=True)
class ComposedSystemPrompt:
    static: str; dynamic: str          # L1–L9 | L10
    @property
    def full(self) -> str: ...         # f"{static}\n{dynamic}"; byte-identical to today

def compose_system_prompt(inputs: PromptLayerInputs) -> ComposedSystemPrompt: ...
def render_runtime_metadata(*, session_id: str, active_agent_id: str, role: str, capability_status: str) -> str: ...  # L10, the one renderer
```

`ScigentAgent._build_system_prompt` becomes: gather the inputs, call `compose_system_prompt`, then
cache the result. Caching, `_cached_system_prompt_split` and the compression threshold are unchanged.
The layer-sequence invariants named in agent.py comments (`test_kernel_assembly.py`, which has not
been ported to this tree) are re-pinned in `tests/prompt_assembly/`.

### 3.3 `worker_processes` persistence (built by D for A)

| `StateDB` method (D) | Used by (A) |
|---|---|
| `record_worker_process(*, kind: Literal["host","fanout"], session_id: str, sdk_session_id: str \| None, pid: int, create_time: float, owner_generation: str) -> int` | `LiveSession.spawn`, `FanoutSession.start` (B) |
| `update_worker_process(row_id: int, *, state: str, sdk_session_id: str \| None = None) -> None` | teardown, recycle, crash |
| `live_worker_processes(*, exclude_generation: str) -> list[dict]` | `reconcile_orphaned_worker_processes` (A, at boot; kills dead-generation PIDs after a `create_time` check) |

A calls these only when a flag is on.

## 4. Event and callback wiring (who feeds what)

| Source (in B, or the Q-11 host) | Goes to | Owner of the wire |
|---|---|---|
| PreToolUse (every thread) | `FanoutGate.pre_tool_use`, which records T → X, applies policy, calls `bridge.handle_hook` (join, dedup, beat) and returns `updatedInput` or deny | C (gate), B (registration) |
| `can_use_tool` | `FanoutGate.can_use_tool` (second layer plus the child `ToolGate.decide`) | C |
| PostToolUse / PostToolUseFailure / SubagentStart / SubagentStop | `bridge.handle_hook` | B |
| Reader: every message from `receive_messages()` | `bridge.handle_message`; a forwarded subagent `AssistantMessage` also goes to `gate.on_subagent_assistant` (per-agent batch rotation) | B |
| Reader: `SystemMessage(init)` | `FanoutSession.wait_init` event | B |
| Reader: `ResultMessage` (main thread) | bridge coordinator cost; coordinator state → `WAITING` / `DRAINING` | B |
| MCP `tools/call` | `dispatch_resolver`, which calls `FanoutGate.resolve_dispatch(T)` | C (resolver), B (passes it to the B server) |
| Timers (1 s tick) | `bridge.idle_children(stall_s)` → `stop_child(..,"fanout_stalled")`; `bridge.expired_unbound_agents()` → `stop_task`; dispatch timer → re-ask, then `fanout_dispatch_failed`; deadlines → stop | B |
| Exit (every path, in `finally`) | `bridge.sweep(reason)` | B |
| `bridge` sink and activity | `fanout_sink.SessionUpdatesFanoutSink` → `session_updates_hub` (WS frames) plus the existing child-page stream (`child_streams`) | D |
| `bridge` publish | the existing `ChildFinishedEvent` publisher plus the outbox (CAS in one txn, `terminal_key`) | D |
| `stop_delegation(child)` / `stop_delegated_descendants` | `FanoutSupervisor.stop_child` / `stop_host` when `owns_child` | D |
| `gateway.interrupt` | `fanout.on_host_interrupt(sid)` | A (call site) |
| End of `run_turn` | `fanout.run_turn_epilogue(sid)` (deferred fork; Q-11 legacy fallback) | A (call site) |
| Host LiveSession released or lost | `fanout.on_host_released(sid, reason)` | A (call site) |

## 5. Workstreams A to E: exact deliverables

### 5.A Host persistent wiring and host-side capacity (A)

| Function | Change |
|---|---|
| `router.ModelRouter.send` | When `config.persistent_sessions` is on, the provider is claude_code, and `worker_process.LIVE_SESSION_ELIGIBLE.get()` is true, add `extra["session_key"] = session_id`. Otherwise extra is unchanged. |
| `claude_code.ClaudeCodeProvider.send` | If `extra.get("session_key")` is set, take the live path (below); otherwise use today's `WorkerSession.run`. |
| `claude_code` live path (new `_send_live`) | Build options once per fingerprint: the advertised tool names, builtins, cwd, effort, max_turns, static system prompt, env and (Q-11) the agents' structural digests. Build the MCP server **at connect** with `dispatch_resolver` = the trampoline that resolves T to the turn binding to that turn's `DispatchContext`. Build the per-turn `TurnBinding` from `extra`: gate, `on_tool_exec`, `tool_progress`, stream callback, and `ctx = copy_context()`. Then call `manager.run_turn(session_key, options, prompt, binding=..., model=...)` and map the `TurnResult` to a `ProviderResponse`. The `raw` keys are identical to today's (the cost delta comes from `_CumulativeCostTracker`). |
| Resume and reseed rule (provider-only; **agent.py unchanged**) | If the kernel passes `resume_session_id` = `live.sdk_sid`, send only the delta. If the kernel sends no resume (a reseed, or the first turn after a restart), call `manager.reseed(session_key)` and send the full flattened prompt. If resume ≠ `live.sdk_sid`, reseed, then connect with `resume=<kernel's id>`. A Q-8 user-initiated resume after restart goes through `session_resume_after_restart` and runs the integrity check (`sessions.fork` recovery mode on a mismatch). |
| Interrupt | During a live turn, register `inflight.register_stream(session_id, closer)` where `closer` calls `manager.interrupt(session_key)` without blocking. That makes the existing `agent.interrupt` → `abort_inflight` path effective. |
| `runner.py` | `_on_evict`, `close_session`, `stop_session` and `close_all` call `worker_process.release_live_session(sid)` (a no-op when no manager exists). `interrupt` calls `fanout.on_host_interrupt(sid)`. The `run_turn` epilogue calls `fanout.run_turn_epilogue(sid)`. |
| `worker_process.py` additions | (1) `LIVE_SESSION_ELIGIBLE: ContextVar[bool]`, default `True`; D sets it to `False` inside `_run_one_brief`, so legacy children stay one-shot. (2) `release_live_session(key)`. (3) `WorkerProcessManager.add_release_listener(fn(session_key, reason))`, fired on release (`fanout_stopped`) and on a dead or crashed process (`fanout_process_lost`); B registers `fanout.on_host_released`. (4) The agent router (§6.3). (5) `_FINGERPRINT_FIELDS` gains `agents`, canonicalized to the structural digest only. (6) `_evictable` and recycle also require `agent_router is None or agent_router.live_count() == 0`. (7) Host PreToolUse denies a main-thread builtin outside the host capability's builtin set when Q-11 widened the session `tools`. |
| Capacity, host side | One-shot claude_code sends (the legacy path and `_call_llm_text_only`) acquire `cap.semaphore.acquire(cap.ephemeral_weight_mb(), kind="oneshot")` around `WorkerSession.run` when `capacity_manager` is on. Live hosts already hold `H_hw` (wave 1). Under red pressure the request queues and is never rerouted. |
| Q-11 host options | When `fanout.in_host_single_enabled()`, the options gain `agents = agent_defs.host_agent_definitions(...)` (E, §6.5), `tools` = host builtins ∪ `{"Agent"}` ∪ the persona builtins, and env `CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS = config.max_background_delegates`. Toggling the flag changes the fingerprint, which triggers one recycle with resume. |

Acceptance: plan Phase 1 (20 turns on one PID, the late-callback test, interrupt < 0.5 s, the
fingerprint recycle and the rest), the flags-off byte-identity test on `ProviderResponse.raw` and
options, and the S11 spike record.

### 5.B Fan-out process core (B)

The stub `fanout.py` defines the surface: `FanoutSupervisor.submit/stop_child/stop_fanout/stop_host/owns_child/in_host/run_deferred/on_memory_pressure/apply_retention/shutdown`, `FanoutSession.start/wait_init/stop_child/kill/sweep` plus the `BriefBook` protocol, `InHostDelegates`, `select_fanout_mode`, `FanoutTimers`, and the hook functions (flags-off fast paths already implemented).

| Concern | Pinned behaviour |
|---|---|
| Loop | Everything runs on `get_manager().fanout_loop`. Blocking work (DB, ToolGate, transcript pricing) runs through `lt.run_in_executor(fn, ctx=child_ctx)`. |
| Admission | Hold `cap.semaphore.acquire_async(cap.fanout_weight_mb(n), kind="fanout")` for B's whole lifetime, plus `caps.max_fanout_processes`. When over the cap, the request goes FIFO into `fanout_queue_per_session` / `fanout_queue_global` with each child marked `queued`. A queue overflow or `capacity_admission_wait_s` timeout gives `fanout_capacity_timeout`. `cap.child_dispatch_allowed()` and `effective_children_per_fanout()` (AIMD) gate each dispatch wave. |
| Fresh options | `system_prompt` = `render_coordinator_system_prompt(rows, mode="fresh")`; `tools` = `session_tools_for_children`; `agents` = `{spec.definition.name: spec.definition.to_sdk()}`; `mcp_servers` = one `scigent_tools` server built from the union of the children's ToolSpecs with `dispatch_resolver=gate.resolve_dispatch` (wrapped async); hooks and `can_use_tool` go to the gate and bridge (§4); `forward_subagent_text=True`; `max_turns=4` per query; hermetic env plus `CLAUDE_CODE_PROMPT_CACHE_TTL=1h`, `CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL=1h` and `CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS`. `CLAUDE_CODE_FORK_SUBAGENT` is never set. |
| Fork options | `fork_cli_session("delegation", host_sdk_sid, up_to_message_id=<uuid of A's assistant entry containing P_A>, stub_overrides={P_A: render_delegation_stub(...)}, config_dir=...)`, then connect with `resume=<fork sid>`, the same cwd as A, and tools/agents/hooks as in fresh mode (Q-2(a)). The first `query()` = `render_coordinator_system_prompt(rows, mode="fork")`. Foreground dispatch applies (`run_in_background:false`). |
| Dispatch | Waves of at most `min(cap, effective_children)` briefs. `claim_dispatch` is the single dedup and slot check (via the gate). Follow-up waves are sent with `client.query({"type":"user","uuid":uuid4(),…})` and matched by `ResultMessage.user_message_uuid(s)`. Fork (foreground) mode issues the next wave only after the blocking turn returns. |
| States and timers | Plan §3.2.9 via `FanoutTimers`. The coordinator stall kills B and sweeps with `fanout_stalled`. |
| Exit | Every path runs `sweep(reason)` exactly once in `finally`, then disconnects, releases the permit, updates the `worker_processes` row, and runs retention bookkeeping (the snapshot copy is deleted at B end). |
| Prompts | Four `.md` assets under `delegation/prompts/` (B), loaded only by `fanout_prompts.py`. Structural tests: zero duplicates anywhere; `brief_tag` agrees with `fanout_bridge.BRIEF_TAG_RE`; the stub starts with `sessions.fork.STUB_MARKER`. |
| Q-11 | `InHostDelegates` (§6). |

Acceptance: A1, A4–A6, A9–A12, A14 and A16 (B's part) in fresh and fork modes for N = 4 and N = 8.

### 5.C Gating and binding (C)

| Item | Pinned behaviour |
|---|---|
| `FanoutGate.pre_tool_use`, main thread, coordinator policy | Deny if the tool ∉ `{Agent}` or the tool ∈ `MAIN_THREAD_DENIED_TOOLS`. For `Agent`: call `bridge.handle_hook` (BRIEF join and dedup), then `briefs.claim_dispatch(brief, T)`. If both allow, return allow + `updatedInput={subagent_type, prompt, description, run_in_background}` from `DispatchSpec`. |
| Main thread, host policy (Q-11) | A non-Agent tool returns `{}` (the host binding decides). `SendMessage`/`TaskStop` are denied. `Agent` follows the same flow against the host's `InHostDelegates` BriefBook; an unknown brief is denied. |
| Subagent (X ≠ None) | Join via `bridge.check_tool_call` (unbound means deny). Deny `Agent`, `delegate_*` and `host_only_tools`. Deny `subagent_type=="fork"` unless the brief opted in. Apply the scope check (builtin and MCP), the seatbelt (a breach calls `on_breach`, which leads to `stop_task`), then the cheap `ToolGate` layers (Layer 0 write policy, soul). Return allow `{}`, then the beat through the bridge. |
| `can_use_tool` | Re-check the recorded PreToolUse verdict for T, then run the full child `ToolGate.decide` on the executor (Layer 2 reviewer, budget). |
| Binding | `ToolUseBindingTable`; `resolve_dispatch(T)` returns the child's `DispatchContext` or `None`. |
| `gates.py` | `build_child_tool_gate(agent, *, brief_text: str, brief_row_id: int \| None) -> ToolGate` (wraps E's `ScigentAgent.headless_tool_gate`), and a per-agent batch-rotation API equivalent to `build_can_use_tool`'s `_reset_skill_batch` / `_reset_tool_batches`, keyed by agent. The existing `build_can_use_tool` behaviour is unchanged. |
| `mcp_server.py` | §3.1 `dispatch_resolver`, plus the adapter's structural test (the mcp major version). |

Acceptance: A7, A8, S10 recorded, the fail-closed matrix (unknown T, unbound X, finalized child,
exception → deny), and a race test with interleaved hooks for 8 children × 20 runs.

### 5.D Spawn-path integration (D)

```python
# spawn.py (D)
@dataclass(frozen=True)
class BriefRoute:
    brief_index: int
    route: Literal["legacy", "fanout"]
    rule: Literal["R0", "R1", "R2", "R3", "R4"]
    context: Literal["fresh", "inherit"]

def route_brief(brief: Mapping[str, Any], *, scope: Mapping[str, Any], config: ScigentConfig,
                memo_governed: bool, persona_manifest: Any | None) -> BriefRoute: ...
    # R0 fanout_mode=legacy | R1 memo_governed and not fanout_memo | R2 completion-review persona and
    # not fanout_review | R3 scope ∩ park-capable tools and not fanout_park | R4 → fanout
def route_single_delegate(*, background: bool, persona: str, scope: Mapping[str, Any],
                          config: ScigentConfig, memo_governed: bool, host_session_id: str
                          ) -> Literal["legacy", "in_host"]: ...
    # in_host iff background and fanout.in_host_single_enabled() and a live host LiveSession exists
    # and R1–R3 pass
def _construct_child_agent(...) -> ScigentAgent: ...   # extracted from _run_one_brief; the SOLE construction site
def _mint_fanout_child(*, brief, scope, parent_ctx, admission, memo_admission, config,
                       context: str, run_in_background: bool) -> FanoutChildSpec: ...
```

| Item | Pinned behaviour |
|---|---|
| `delegate_parallel` | Admission is unchanged. Each brief goes through `route_brief`. Legacy briefs go to `_launch_background_child` (unchanged). Fanout briefs go to `_mint_fanout_child` (the child row via `_construct_child_agent`; `set_delegate_runtime({fanout_id, brief_id, fanout_state:'minted', backend:'cc_subagent', mode})`; `notify_child_spawned`; `gate_entry` via C; `definition` via E), then one `FanoutRequest` → `get_fanout_supervisor().submit`. The result is one combined handle envelope in the same shape as today (`tasks` entries gain `child_session_id`, and `status` is `launching` for B children). |
| Schema | The optional brief property `context: "fresh" \| "inherit"` is added to `delegate_parallel.input_schema` **only when** `fanout_mode ∈ {auto, fork}`. A flags-off test checks schema byte identity. |
| `delegate_task` (Q-11) | `route_single_delegate == "in_host"` → `_mint_fanout_child(..., run_in_background=True)` → `supervisor.in_host(sid, create=True).mint(spec)`. Return today's background handle plus `dispatch_directive = fanout_prompts.render_host_single_directive(...)`, folded into the tool result text. |
| Legacy reuse | `_run_one_brief(..., prebuilt_child=agent)` runs a pre-minted row on the legacy rail. It is used by the Q-11 fallback after `claim_legacy_fallback` and clears `fanout_state`. |
| Exactly-once | `fanout_bridge.finalize_child` is the only terminal path for B and Q-11 children. `db.finalize_deferred_delegate_outcome` (CAS + outbox + `terminal_key`, from wave 1) is unchanged. Add the A6 race tests. |
| Stop | `stop_delegation`: if `supervisor.owns_child(c)`, call `stop_child` (no wind-down, Q-4). `stop_delegated_descendants` includes B and in-host children through `stop_host`. A `resume_delegation` on a fan-out child is refused with `resume_not_supported_for_fanout` until Phase 5.4. |
| Capacity, legacy children | `_run_one_brief` holds `cap.semaphore.acquire(cap.ephemeral_weight_mb(), kind="legacy_child")` for the child's run. It sets `LIVE_SESSION_ELIGIBLE` to `False` inside the child thread. |
| UI transport | `session_updates_hub.publish(frame)` / `subscribe() -> asyncio.Queue` are in-process with a bounded per-connection queue. The frame is `{"type":"child_event","host_session_id","child_session_id","event":<EVT_CHILD_SESSION_UPDATED payload or status>}`. `fanout_sink.SessionUpdatesFanoutSink(FanoutSink)` publishes status and beats to the hub and text deltas to the existing child-page stream (`child_streams`; one stream, only while a viewer has that child page open). The frontend applies `child_event` frames as the same PATCH it applies to `session.child_session.updated` today. |
| Child sessions | `child_sessions._delegate_to_summary` and `query.classify_exit` already map launching and the fan-out reasons (wave 1). Re-verify them against A1 and A9. |

Acceptance: A1–A3, A6, A12, A13 and A18 (the 16-cell matrix runner), plus the flags-off golden JSON.

### 5.E Prompt seam and agent definitions (E)

| Item | Pinned behaviour |
|---|---|
| `kernel/prompt_assembly.py` | §3.2. `_build_system_prompt` calls it, so the host prompt is byte-identical (a test compares it against a pre-refactor capture). |
| `agent.py` public additions | `prompt_layer_inputs() -> PromptLayerInputs`; `headless_tool_gate(*, user_request: str, user_message_id: int \| None, unattended: bool = True) -> ToolGate` (the `_build_api_tool_gate` wiring with child-turn fields set, never running a turn); `worker_dispatch_kwargs() -> dict` (the claude_code-only extras `_call_llm` builds today: `tool_cache_resolver`, `on_tool_exec`, `on_expand`, `on_tool_invocation`, `on_tool_result_capture`, `tool_cache_bypass`, `registry_lookup`; `_call_llm` is refactored to use it). |
| `agent_defs.py` | Fill in the stub. Also add `host_agent_definitions(*, config, host_session_id, user_id_int, project_id, access) -> dict[str, AgentDefinitionSpec]`, one per visible delegatable persona plus `delegate_worker`, per-persona shape (Q-11). |
| Child brief prefix | `prompts/child_brief_prefix.md` + `compose_child_brief` must be byte-identical to today's inline text. **D** switches `spawn.py` to call it. Until then the duplicate exists; record it in the change description (CLAUDE.md interim rule). |

Acceptance: A15 (per-brief equality for every persona and the ad-hoc child; per-persona equality
apart from L10, plus the L10 block present in the dispatched prompt), the existing layer-pin tests,
and the duplicate grep.

## 6. Q-11: single background `delegate_task` as a background subagent inside the host's own process

### 6.1 Mechanism (behind `SCIGENT_FANOUT_SINGLE`, which also requires `SCIGENT_PERSISTENT_SESSIONS`)

| Step | What happens | Owner |
|---|---|---|
| 1 | Host spawn: A's options register `agents` = one per-persona `AgentDefinition` each (prompt = static L1–L9 snapshot at host spawn), `tools` ∪ `{Agent}` ∪ the persona builtins, and the S3b env cap. | A + E |
| 2 | The host model calls `delegate_task(background=true, …)`. Its model-facing tool and the host L2 delegation policy are **unchanged**. | — |
| 3 | The handler routes through `route_single_delegate`, which returns `in_host`: the row is pre-minted (`fanout_state='minted'`, `mode='in_host'`), `InHostDelegates.mint(spec)` registers it, and the handler returns the normal background handle plus the directive "call `Agent(subagent_type=scigent-<persona>, prompt="BRIEF:<id>")` now". | D, B (directive text) |
| 4 | The host model emits `Agent`. The host PreToolUse trampoline sends main-thread `Agent` to the agent router, which calls `FanoutGate(main_thread_policy="host")`. That runs `claim_dispatch`, then returns `updatedInput` = full brief (the L10 runtime block from `render_child_runtime_block`, then the composed child brief), `subagent_type`, and `run_in_background: true`. The CLI answers "Async agent launched", and the host turn continues. | A (route), C (gate), B (BriefBook) |
| 5 | Child tool calls (`agent_id` = X) are routed by the agent router to the gate. They never use the turn binding, so they keep working after the host turn ends. MCP calls resolve through `dispatch_resolver`: T → X → child → `DispatchContext`. | A, C |
| 6 | Task* and subagent messages, both during a turn and between turns, go from the host `LiveSession` background reader to `InHostDelegates.on_message`, then to the bridge (`fanout_id="host:<sid>"`, parent = host). Panel and WS updates are the same as for B children. The terminal goes through `finalize_child`, then outbox, then `inject_child_turn(A)`: today's wake rail. | A (reader), B, D |
| 7 | Fallback: if no `Agent` call claims the brief by the end of the host turn (`run_turn_epilogue`) or within `dispatch_s`, `claim_legacy_fallback` wins and `_run_one_brief(prebuilt_child=…)` runs it on the legacy rail. Exactly one of dispatch and fallback wins. | B, D |
| 8 | If the host process is lost, released, or recycled while children are live, the release listener calls `InHostDelegates.sweep("fanout_process_lost")` (or `fanout_stopped` on release). Eviction and recycle are refused while `live_count() > 0`. A fingerprint change with live children is deferred until they finish. | A, B |

### 6.2 Agent router seam in `worker_process.py` (A); flags off means `None`, the wave-1 path

```python
class AgentRouter(Protocol):
    async def pre_tool_use(self, hook_input: Mapping[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]: ...
    async def can_use_tool(self, tool_name: str, tool_input: dict[str, Any], context: Any) -> Any: ...
    async def hook(self, event: str, hook_input: Mapping[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]: ...
    def on_message(self, message: Any) -> None: ...          # subagent + Task* messages, in and out of turns
    def resolve_dispatch(self, tool_use_id: str | None, tool_name: str | None = None) -> Any: ...   # DispatchContext | None
    def live_count(self) -> int: ...

LiveSession.attach_agent_router(router: AgentRouter) -> None   # on the owning loop; detach on sweep
```

These are the routing rules inside the `LiveSession` trampolines when a router is attached:
- `agent_id is not None` → router. A turn binding is **never** used for a subagent call. This replaces wave 1's "attribute to the live turn" fallback for routed sessions only.
- `agent_id is None and tool_name == "Agent"` → `router.pre_tool_use`.
- Everything else → the turn binding, unchanged.
- SubagentStart and SubagentStop hooks are registered at connect and go to `router.hook`.
- The background reader runs while `router.live_count() > 0` and no turn is reading.

### 6.3 Fingerprint and respawn

The `agents` entry in the fingerprint is the sorted `structural_digest` list (name, tools, model,
effort, maxTurns). Persona prompt bodies are excluded, because findings and memory change every
turn and including them would recycle A constantly. The child prompt therefore reflects state at
host spawn (recycles happen at ≤150 turns, on idle eviction, or on a static-layer change). This is
documented staleness, the same kind B already has at creation.

### 6.4 Unsolicited CLI turn (S11: YES, implemented)

S11 shows that the CLI does start a main-thread turn when a background child finishes while the host
is idle. A's background reader installs a `deny_all_tools` binding for that turn, consumes it to its
`ResultMessage`, and records its cost delta under the host as `role='host_cli_wake'`. Its text goes
nowhere. The scigent wake (`inject_child_turn`) stays the only narrated wake. Open question: that
stray exchange stays in the CLI transcript but not in scigent's (§8, OQ-2).

Implementation (`worker_process.LiveSession`): every live prompt is written with a fresh `uuid`
(`_write`), and the turn reader reads `receive_messages()` until the result that lists that uuid
(`_answers_prompt`). A segment whose first top-level assistant message lacks the prompt uuid is
foreign (`_starts_foreign_segment`): it runs under `deny_all_tools`, its text is dropped, and its
result goes to `on_unsolicited_result`. The between-turn reader applies the same policy. Any other
streaming reader of a CLI main thread (for example B's `FanoutSession`) must match results to prompt
uuids the same way and never use `receive_response()`. Regression test:
`tests/host_persistent/test_s11_injected_turns.py`.

## 7. Integration order and dependencies

| Order | Item | Blocks |
|---|---|---|
| 1 | C: `dispatch_binding.py` (§3.1). E: the `prompt_assembly.py` signature (§3.2). Both are small and should land first. | A live MCP, B server, D specs |
| 2 | All five workstreams in parallel against the stubs. Use the recorded fixtures in `tests/fanout_bridge/fixtures` for the bridge and gate replay tests. | — |
| 3 | B + C + D join: the fan-out E2E on the mock API (fresh, then fork). | A1–A18 |
| 4 | A + B + C + D join: Q-11 E2E (S11 resolved). | `SCIGENT_FANOUT_SINGLE` acceptance |
| 4.1 | D asks the Qt workflow owner for the `app.py` WS change (below). It is the only edit outside the wave-2 files. | the A1 live push (the poll fallback works without it) |

### 7.4 Cross-owner request (`app.py`, Qt workflow)

In `session_updates` (`WS /v1/sessions/updates`), add a third task next to `_reader` and `_ticker`.
It does `q = session_updates_hub.subscribe(ws_caller)` and, while the socket is open, sends
`await _send(await q.get())` under `emit_lock`. It unsubscribes in `finally`. When no publisher
exists the queue stays empty, so behaviour is unchanged.

## 8. Open questions

| ID | Question | Default until answered |
|---|---|---|
| OQ-1 | Q-11 dispatch is mediated by the model: the host model must follow the directive and call `Agent`. The alternative is to advertise `Agent` to the host model directly and treat PreToolUse(Agent) as `delegate_task`. That is more deterministic but changes model-facing tools and host L2 policy. | directive plus the exactly-once legacy fallback (§6.1 steps 3 and 7) |
| OQ-2 | S11 shows CLI-initiated wake turns. Is the extra exchange in A's CLI transcript acceptable? | yes, with `deny_all_tools` and the text discarded. Otherwise Q-11 stays off. |
| OQ-3 | The per-persona prompt snapshot for in-host children is taken at host spawn (staleness up to one recycle). Acceptable? | yes (documented) |
| OQ-4 | `resume_delegation` on a B or in-host child before Phase 5.4 is refused. Alternatively, it could fall back to a legacy re-dispatch now. | refuse with `resume_not_supported_for_fanout` |
| OQ-5 | When the persistent-host MCP server's advertised tool list changes mid-session (request_tool provisioning), recycle (fingerprint) or route through `find_tools`/`request_tool` only? | the advertised set is in the fingerprint, so a change recycles (plan §3.1) |

# 01. Code-dev persona and active directories

Status: plan section, draft 1 (2026-12-23). Planning only. Nothing here is implemented.
Grounded against commit `7385d94`. Truth policy: every "today" statement cites code, not docs.

Sibling sections are referred to by number and role, because they were written in parallel:
02 = region buffer and flush (writer path, region locks, anchors), 03 = daemons (reader, writer,
bash; per-active-directory pools; autoscaling), 04 = addressable code graph and search (arm C),
05 = benchmark (arms A/B/C/search). The interfaces this section needs from them are listed in
section 6 as *pinned interfaces*. If a sibling picks a different name, the name changes; the shape
does not.

---

## 1. Goal

1. Add a dedicated **code-dev persona** that switches on the code machinery: buffered region
   edits, addressable graph tools, search, and the per-directory daemons (bash, reader, writer).
   Every other persona keeps today's simple file access, unchanged.
2. Give **every session an active directory** that behaves like a shell cwd, not a jail: relative
   paths resolve against it and `..` works as in Linux. A subagent's active directory is equal to,
   or a subdirectory of, its parent's. The active directory scopes the default root for graph
   lookups, search and listings, and the per-directory daemon pools. It is stored on the session,
   shown in the UI and carried into the ledger and share export.
3. Author the **model-facing text that explains buffered edits**, so the model never concludes a
   change was lost because disk briefly lagged, or re-applies an edit it already made.
4. Define concrete **step-by-step (mode 0) limits** for code-dev sessions and for subagent execution
   in general, and propose a resolution for **X3** (child-agent depth) that fits the code-dev design.

Non-goals: the buffer, lock and flush algorithms (02); daemon processes and autoscaling (03); the
graph index and its tool schemas (04); benchmark harness (05); the permission broker itself and the
autonomy-mode injection hook (throttling plan, waves T1 and T2). This section plugs into those.

---

## 2. Current state in the code

### 2.1 How personas are defined and assembled today

- **Manifests** are bundled YAML under `scigent/agents/_bundled/*.yaml` (nine of them), loaded into
  `AgentManifest` (`scigent/agents/registry.py:134`). Fields that matter here: `capability_profile`,
  `tool_scope` (advertised, T1), `tool_reachable` (T3 via `request_tool`), `tool_catalog`,
  `skill_scope`, `skill_embed`, `system_prompt_path`, `return_contract`, `tags`.
- **Non-bundled persona roots are refused** (`AgentsRegistry._reload`, SOFT-2399 comment in
  `scigent/kernel/fs_policy.py:108`). A persona is an authorization object, so the code-dev persona
  and any benchmark variants must be **bundled**.
- **Kernel capability** (the six file builtins `Read/Glob/Grep/Write/Edit/Bash` and the meta pair)
  comes from a closed profile taxonomy: `PROFILES = ("orchestrator", "analyst", "inspector",
  "retrieval", "inert", "supervised")` in `scigent/agents/capability_policy.py:48`, with
  `_PROFILE_BUILTINS` (`:116`) and `_PROFILE_META` (`:132`). Adding a profile without rows fails
  `test_every_profile_has_a_builtin_and_meta_row`.
- On `claude_code` (the only backend after X1), `_build_worker_options`
  (`scigent/model/providers/claude_code.py`, around `:120-:240`) derives the SDK's `tools`,
  `allowed_tools` and `disallowed_tools` from the resolved `Capability`. Native mutating builtins
  are never put in `allowed_tools`, so they always reach `can_use_tool`, which is `ToolGate`
  (`scigent/kernel/gates.py`), whose Layer 0 (`:1216`) applies `WritePolicy.check_write`.
- **Prompt assembly** is `scigent/kernel/prompt_assembly.py`: `compose_system_prompt()` (pure) emits
  static L1-L9 plus dynamic L10 (`render_runtime_metadata`, `:106`, one line: session id, persona,
  role, capability status). L2 is composed by `compose_identity` (`:282`), which already has one
  named composition seam (`inject_specialist_return_contract`, `:234`) and two prefix-extracted host
  units (Communication, FUSE scope; `:244`, `:252`).
- A live CLI reads its system prompt **once** (throttling plan §C), so anything that changes during
  a session (active directory, autonomy mode) must be injected per turn, not in L1-L10.
- **Persona choice for a new session**: `GatewayContext.active_agent_id` pins a new session's persona
  (`scigent/gateway/runner.py:862`) and `sessions.active_agent_id` is authoritative afterwards
  (`runner.py:1268`, `PersonaConflictError` at `:332`). But `SessionHost.create_session`
  (`scigent/session_host/host.py:1058`) and `SessionCreateRequest`
  (`scigent/session_host/contract.py:104`) expose only `runtime_controls`, and the Qt
  `CoreFacade.create_session` (`scigent/platforms/qt/contracts.py:746`) takes only `runtime`. **No
  UI or host path can create a non-host root session today.**
- Hard-coded "root is `scigent_host`" checks that a code-dev root session would trip:
  `host.py:164` (`_runtime_controls_visible`), `host.py:1241` (`update_runtime_controls` refuses a
  non-host session), `host.py:308` (list rows), `child_sessions.py:36` (`HOST_PERSONA_DISPLAY`),
  `prompt_assembly.py:309` (identity fallback set), `registry.py:68` (`_SYSTEM_PERSONA_NAMES`).
- `analyze_code` is on the permanent exposure denylist (`scigent/skills/exposure.py:53`,
  `DEVELOPER_ONLY_TOOLS`). It stays there; arm C replaces it.

### 2.2 What "directory" means today

There is no active directory. There are three unrelated notions:

| notion | where | meaning |
|---|---|---|
| `sessions.artifact_dir` | `scigent/state/models.py:275`, set by `ensure_session_artifact_dir` (`kernel/agent.py:1560`) | the session's private output dir |
| CLI worker cwd | `kernel/agent.py:2804/2947/3077` pass `extra["cwd"] = session_artifact_dir`; `claude_code.py:223` `cwd=workdir` | where the CLI process runs; also where `.scigent_system_prompt.md` is written (`fanout.py:737`) |
| `WritePolicy.cwd` / roots | `scigent/kernel/fs_policy.py:81` | native Write/Edit only inside `artifact_dir` + `skills` roots |

Two constraints follow from the code and shape the design:

- **The CLI cwd cannot move mid-session.** `--resume` looks the transcript up under
  `~/.claude/projects/<slugified-cwd>/` (`claude_code.py:230` comment) and fan-out fork requires the
  child cwd to equal the host's (`spawn._host_fork_inputs`, `spawn.py:5707`; `FanoutRequest.cwd`,
  `fanout.py:214`). Pointing the CLI cwd at a user repo would also drop `.scigent_system_prompt.md`
  into that repo.
- **Native `Read` bypasses any buffer.** A model reading a file through the SDK's `Read` while a
  region edit is still buffered would see stale text. So the code-dev persona must not hold the
  native file builtins at all.

Conclusion: the **active directory is a scigent-level logical cwd**. The CLI process cwd stays the
artifact dir for every persona. Only scigent tools (buffer, graph, search, bash daemon) resolve
paths against the active directory.

### 2.3 Delegation and depth today

- `delegate_task(task_brief, persona, tool_allowlist, max_iterations, background)` (`spawn.py:774`)
  has no directory parameter. Depth is a ContextVar (`_depth_var`, `spawn.py:106`) checked against
  `config.max_delegation_depth = 3` (`config.py:884`, `spawn.py:828`); `_DEPTH_CAP` (`spawn.py:85`)
  is dead. Children lose `delegate_task`/`delegate_parallel` (`_NO_CHILD_TOOLS`, `spawn.py:124`).
- Fan-out process B denies `Agent` and every `delegate_*` to children
  (`fanout_gate.py:532-541`, "one level of delegation").
- The child brief prefix (`scigent/delegation/prompts/child_brief_prefix.md`) says nothing about
  directories.

### 2.4 Throttle mode today

`ThrottleMode` (`scigent/platforms/qt/contracts.py:300`, values 0..3) lives in Qt process memory
only (`real_core.py:176`, `get_throttle_mode` at `:980`). Nothing model-facing reads it yet; the
injection and the broker belong to throttling waves T1/T2.

---

## 3. Detailed design

### 3.1 The code-dev persona

**Files (new, bundled):**

- `scigent/agents/_bundled/code_dev.yaml`: the persona used for root sessions and children.
- `scigent/agents/_bundled/prompts/code_dev.system_prompt.md`: its L2 identity (role, working
  style, verification habits). It does **not** contain the buffer or active-directory rules; those
  are composed units (3.4).
- Benchmark variants, tagged `benchmark` and hidden from the UI persona list:
  `code_dev_arm_a.yaml`, `code_dev_arm_b.yaml`, `code_dev_arm_search.yaml`. `code_dev.yaml` itself is
  arm C. They differ **only** in the navigation tools in `tool_scope`/`tool_reachable`, so the
  benchmark isolates graph access (05 owns the exact lists). The buffer and bash daemon are the same
  in every arm.

**New capability profile `code_dev`** in `capability_policy.py`:

```python
PROFILES = (..., "code_dev")
_PROFILE_BUILTINS["code_dev"] = frozenset()   # no native Read/Glob/Grep/Write/Edit/Bash
_PROFILE_META["code_dev"] = False             # hard-mirrored reach, like analyst
```

No native builtins, because native reads bypass the buffer and native writes bypass region locks
and flush ordering. `_build_worker_options` then puts all six in `disallowed_tools` (existing
behaviour for denied builtins), so nothing new is needed there.

**Manifest sketch** (`code_dev.yaml`); tool names marked `(02)`, `(03)`, `(04)` are owned by
those sections:

```yaml
name: code_dev
capability_profile: code_dev
tags: [root, code, specialist]
root_selectable: true            # new field, see below
prompt_units: [active_directory, buffered_edits]   # new field, see 3.4
system_prompt_path: prompts/code_dev.system_prompt.md
return_contract: true            # used when it runs as a child
tool_scope:
  # buffer (02): region-addressed read/write/create/delete/move, all active-dir relative
  - code_read
  - code_write
  - code_create
  - code_delete
  # graph, arm C (04): resolve path -> file node; node, children, parent, callers, callees by id;
  # optional name lookup
  - graph_resolve
  - graph_node
  - graph_neighbors
  - graph_lookup
  - code_search           # (04) lexical search rooted at the active dir
  - list_dir              # (04 or this section; see work item W7) buffer-aware listing
  - shell                 # (03) bash daemon, barrier-ordered after pending flushes
  - change_directory      # this section
  - delegate_task
  - delegate_parallel
  - check_delegations
  - get_delegation_result
  - stop_delegation
  - memory
  - load_skill
  - web_search
  - web_fetch
tool_reachable: <mirror of tool_scope>     # HARD, like every non-host persona
tool_catalog: none
skill_scope: []          # code skills later; bio skills never
review_gates: []
```

Delegation tools are in scope but stripped for children by the depth rule (3.6), not by
`_NO_CHILD_TOOLS` alone.

**What other personas keep.** `scigent_host`, `analyst`, `scout` and the rest are untouched: same
profiles, same native builtins, same `WritePolicy`. They get an active directory column value
(3.2) but it changes nothing for them except display and the default relative base of the scigent
tools they do not have. The host can still do occasional small edits with native `Edit` inside its
sanctioned roots, as the user asked ("for occasional small edits it is overkill").

**Root persona generalisation.** Replace the six `scigent_host` literals listed in 2.1 that mean
"interactive root persona" with one predicate in `scigent/kernel/host_session.py` (which already
owns `HOST_AGENT_ID`, `:23`):

```python
ROOT_PERSONAS: Final = frozenset({"scigent_host", "code_dev"})
def is_root_persona(agent_id: str | None) -> bool: ...
```

`AgentManifest` gains `root_selectable: bool = False` (only `scigent_host` and `code_dev` true); a
structural test pins `ROOT_PERSONAS == {m.name for m in bundled if m.root_selectable}`. Runtime
controls (`host.py:164`, `:1241`) apply to any root persona. `HOST_PERSONA_DISPLAY` gets
`"code_dev": "Code"`.

**Persona switching.** A session's persona is fixed at creation (existing SOFT-2058 contract). To
turn a science session into a code session, the user starts a new code session (optionally a
branch of the current one via `scigent/sessions/fork.py`, which already copies
`active_agent_id`; the branch would take `code_dev` instead). No mid-session switch: the CLI's
system prompt and disallowed-tool set are fixed per process.

### 3.2 Active directory: data model and semantics

**Columns** on `sessions` (`scigent/state/models.py:205`), new Alembic revision:

| column | type | meaning |
|---|---|---|
| `active_dir` | text NULL | current active directory, absolute, lexically normalised, as the user/model sees it (logical path, symlinks not resolved) |
| `active_dir_floor` | text NULL | the directory the session was created in (immutable after INSERT): the write-scope root for every session, and also the `cd` bound for a child (3.9). NULL for rows that predate the column or have no active dir. |
| `lineage_depth` | int NOT NULL default 0 | 0 for roots, parent + 1 for delegates, stored at INSERT (X15 "store at creation") |

NULL `active_dir` means "not set", which reads as the artifact dir. So every existing row and
every non-code session keeps exact behaviour with no backfill.

**Pure module `scigent/workspace/active_dir.py`** (new; no imports from `scigent` except types,
so 02/03/04 can import it without cycles):

```python
@dataclass(frozen=True, slots=True)
class ActiveDir:
    logical: str          # what is stored and shown: absolute, os.path.normpath'd, no trailing sep
    real: str             # os.path.realpath(logical), used for identity
    key: str              # os.path.normcase(real): the comparison and pool/lock key (Windows-safe)
    floor: str | None     # creation dir key (write-scope root; also the cd bound for a child)

def make_active_dir(path: str, *, floor: str | None = None) -> ActiveDir
def resolve_path(cwd: ActiveDir, raw: str) -> ResolvedPath
    # raw absolute -> normpath(raw); raw relative -> normpath(join(cwd.logical, raw)).
    # '..' collapses LEXICALLY first, like `cd -L` in bash, then realpath for `.real`/`.key`.
    # Never raises on bad input; returns ResolvedPath(ok=False, reason=...) for NUL bytes,
    # empty strings, and FUSE-guarded prefixes (reuses kernel/fuse_scope.py string checks).
def is_within(child_key: str, parent_key: str) -> bool     # key-based, component-wise
def validate_child_dir(parent: ActiveDir, requested: str) -> ActiveDir | Refusal
    # requested resolves (relative to parent) to parent itself or a descendant -> ok, floor=its key
    # else Refusal("child active directory must equal or be under the parent's: <parent.logical>")
def change_dir(cur: ActiveDir, raw: str, *, exists: Callable[[str], bool]) -> ActiveDir | Refusal
    # resolves; must exist and be a directory; for a child, must stay within its floor (see OQ-2).
def display(cur: ActiveDir, *, relative_to: ActiveDir | None) -> str
    # "./src/kernel" for a child relative to its parent, "~/..." for home, else logical path
```

Semantics, stated once:

- **cwd, not jail.** Reads may target any path (`../x`, absolute paths), exactly as the host's
  reads are unsandboxed today (`read_tools.py` module docstring). Writes outside the session's
  write scope go to the permission broker (3.7, OQ-1), not to a hard deny.
- **Logical vs real.** The stored and displayed form is logical (so `..` from a symlinked dir goes
  where the user expects, like bash). Identity (equal-or-subdir checks, daemon pool keys, region
  lock keys, graph scope) uses `key`. This avoids two sessions in the same tree getting different
  pools through a symlink.
- **Children.** At spawn, `active_dir` defaults to the parent's current `active_dir`. A caller may
  pass a relative or absolute path; `validate_child_dir` enforces equal-or-subdir **against the
  parent's current directory at spawn time**. The result is stored as both `active_dir` and
  `active_dir_floor`. A root's floor is the directory it was created with.
- **Changing directory.** `change_directory(path)` (tool) and `CoreFacade.set_active_dir` (UI)
  update the column. A `cd` inside a `shell` command **does not** change the session's active
  directory: the bash daemon is shared by every session in the tree (03), so it runs each command
  with an explicit cwd and keeps no per-session shell state. The prompt unit says this plainly.
- **Missing directory.** If the stored dir no longer exists, scigent tools return
  `active directory no longer exists: <path>; call change_directory` and the UI chip turns to a
  warning state. Nothing auto-moves the session.
- **Root default.** A new code-dev root session needs a directory: the UI requires one (folder
  picker); the host API refuses `persona=code_dev` without `active_dir`. Non-code roots default to
  NULL (artifact dir).

**StateDB surface** (`scigent/state/db.py`):

- `create_session(..., active_dir: str | None = None, active_dir_floor: str | None = None,
  lineage_depth: int = 0)`, written in the existing single INSERT (`db.py:1927`).
- `set_session_active_dir(session_id, logical: str) -> str`: a plain UPDATE; the caller validated.
- `get_session` rows carry the three columns (they are columns, so this is automatic).
- `create_fork_session` copies `active_dir` (a branch starts where its source was).

### 3.3 How the active directory scopes things

| surface | rule | where it plugs in |
|---|---|---|
| buffer tools (02) | every `path` argument goes through `resolve_path(cwd, raw)`; results echo the path **relative to the active dir** when inside it, absolute otherwise | 02's tool handlers call `current_active_dir()` (6.1) |
| graph (04) | addresses are stable ids and **never** depend on the active dir. `graph_resolve(path)` resolves the path against the active dir first. `graph_lookup(name)` ranks nodes under the active dir first and returns the rest with `outside_active_dir: true`; it never hides them | 04 |
| search / listing (04) | default root = active dir; an explicit `root` may be any path (`..` allowed) | 04 |
| shell (03) | each request carries `cwd = active_dir.real` | 03's `BashRequest` |
| daemon pools (03) | a session attaches to the pool whose root key is the nearest ancestor-or-self of its `key`; if none, a new pool is created lazily on the first request (reactive, never at spawn) | 03's `DaemonPools.attach(active_dir)` |
| prompts | the initial dir is stated in a per-turn context line (3.5), not in L10 | the UserPromptSubmit seam |
| UI | chip in the chat header, subtitle on code session cards, relative path on subagent tree nodes | 3.8 |
| ledger | `Ledger` DTO header field; delegation nodes record the child's relative dir | 3.8 |

Daemon attach is "nearest existing ancestor", so a child spawned in `./src` of a parent at `.`
shares the parent's pools, exactly as the user specified. Only actual requests create or grow pools.

### 3.4 Model-facing text: composed prompt units

One authored home per rule (CLAUDE.md). Two new files, composed at one named seam:

- `scigent/prompts/units/active_directory.md`
- `scigent/prompts/units/buffered_edits.md`

`AgentManifest.prompt_units: list[str] = []`. `compose_identity` (`prompt_assembly.py:282`) appends
each listed unit after the persona identity, through a new loader
`load_prompt_unit(name) -> str` that fails with `PromptAssemblyError` when a unit is missing (same
fail-loud policy as the Return contract). Because `agent_defs.py` compiles the same composed text
for native AgentDefinitions, children running `code_dev` get the same units with no second copy.
A structural test asserts each unit's text appears in exactly one authored file, and that every
`code_dev*` manifest lists both units.

**Draft text, `buffered_edits.md`** (exact wording to be tuned with 02; the promises it makes must
match 02's guarantees, and a test pins the tool names it mentions against the registry):

```markdown
## How your edits reach disk

Your code edits go through a shared edit buffer, not straight to disk. Read this once; it will save
you from undoing your own work.

- When `code_write`, `code_create` or `code_delete` returns ok, the change is accepted. Treat it as
  done. It is written to disk as soon as possible, usually within milliseconds.
- `code_read`, `graph_*`, `code_search` and `list_dir` always show the buffered state, including
  your accepted edits and other agents' accepted edits, even if disk has not caught up.
- `shell` waits for every pending write to reach disk before the command runs. Tests, builds, git
  and linters therefore always see your edits. You never need to sleep, retry or "save" first.
- Never re-apply an edit because something looked unchanged. If a write had failed you would have
  been told: either the tool returned an error, or a later tool result carries a
  `flush_failed` notice naming the file and region. Only then redo the change, after re-reading.
- Files are edited by region: a function, a class, or the file's module-level code (its `global`
  region). Address regions by the ids the tools return, not by line numbers. Line numbers shift when
  anyone edits above you; region ids and anchors move with the code.
- Other agents may be editing other regions of the same file at the same time. If a region is held by
  someone else, the tool says `region_busy` and when to retry. Do not work around a busy region by
  editing the file through `shell`.
- Edit source files with the code tools, not with `shell` (`sed -i`, `cat >`, editors). Shell edits
  bypass the buffer and can be overwritten by a pending buffered write. Use `shell` to run things.
```

**Draft text, `active_directory.md`:**

```markdown
## Your active directory

You work in an active directory, like a shell's current directory. It is not a boundary.

- Relative paths in every code tool resolve against it. `..` works as in Linux.
- Your current active directory is stated at the start of each turn, and in every
  `change_directory` result. Use `change_directory` to move. A `cd` inside a `shell` command lasts
  for that command only and does not move you.
- Search and listings start from your active directory unless you pass another root. Graph lookups
  by name show matches inside your directory first and mark the others; ids are global.
- When you delegate, a child starts in your active directory or a subdirectory you name. Give it
  the narrowest directory that contains its work.
- Writing outside your active directory may need approval; reading does not.
```

The `region_busy`, `flush_failed` and tool names are pinned interfaces from 02 (6.1). If 02 changes
the crash story (no journal: edits accepted just before a crash can be lost), 02 owns a third
sentence for this unit, injected as a one-time notice on resume of a crashed session (02's
`lost_buffer_notice`), not as a permanent rule.

### 3.5 Per-turn context line

The CLI reads the system prompt once (throttling plan §C), so the current directory goes in the
same per-turn extra context as the autonomy mode. This section **provides** a contributor:

```python
# scigent/workspace/turn_context.py
def active_dir_turn_lines(session_row: Mapping[str, Any]) -> list[str]
    # [] for a session whose persona has no 'active_directory' unit (no change for other personas)
    # ["Active directory: /abs/path"] otherwise; plus "(inside parent's ./sub)" for children
```

The throttling-plan injection seam (UserPromptSubmit hook, wave T1 C) calls every registered
contributor and concatenates. That keeps one hook and one ordering. `change_directory` results
also state the new directory, so a mid-turn move is visible immediately.

### 3.6 Delegation, depth, and the X3 resolution

**Spawn changes** (`spawn.py`, `delegate_task` at `:774`, and the `delegate_parallel` brief schema):

- New optional argument `active_dir: str = ""` (per brief for `delegate_parallel`). Empty means the
  parent's current directory. `validate_child_dir` runs **in the validation phase that already
  precedes both return paths** (the tool description promises "a malformed delegation errors
  immediately"), so a bad directory is a synchronous refusal.
- The child row gets `active_dir`, `active_dir_floor`, `lineage_depth = parent + 1` in the same
  INSERT.
- Fan-out: `FanoutRequest.cwd` (`fanout.py:214`) **stays** the host's artifact dir (fork/resume
  requires it). The per-child active directory travels in the child spec and in the brief prefix,
  composed from `child_brief_prefix.md` with a new `{{active_dir}}` slot; the per-child gate entry
  (`ChildGateEntry`) carries it so scigent MCP handlers can bind `current_active_dir()` from the
  child's `agent_id` (the same `agent_id` join spikes S1/S2 validated).

**Depth: one counter, stored.** `lineage_depth` replaces the ContextVar as the source of truth for
code-dev trees (the ContextVar stays as a cross-check for the legacy substrate until it is deleted).
The rule is one function, `scigent/workspace/depth.py::may_delegate(row, config, mode) -> Refusal |
None`, called by `delegate_task`, `delegate_parallel` and the fan-out gate's `delegate_*` branch.

**Proposed X3 resolution (for the owner to accept or reject; see OQ-3):**

1. **Code-dev children run on substrate B only.** `code_dev` delegations never take the legacy
   inline-kernel-child path. A single `delegate_task` becomes a B fan-out of width 1. This removes
   the review's real objection to depth (an inline legacy child pins a parent CLI mid-tool-call and
   stacks CLI processes), because B children are in-process CLI subagents (about 13 MB each,
   throttling plan §A).
2. **Depth cap for code-dev: 1 now, 2 when deep fan-out (§6 of the throttling plan) lands.** The
   cap is `config.code_dev_max_depth` (default 1), never above `max_delegation_depth`. Depth 2 needs
   only the fan-out gate's `delegate_*` branch to call `may_delegate` instead of returning
   `DENY_HOST_ONLY`, and grandchildren forked into the same B.
3. **Why deeper trees are cheap here.** The expensive shared state (buffer, region locks, daemons)
   is keyed by active directory, not by depth. The equal-or-subdir rule narrows each level, so a
   deeper tree does not add pools; it adds load to the pools it already shares.
4. **The plan's "any depth" wording stays true for the cross-cutting layers** (parking bottom-up,
   ancestor permission walk, cascade stop) because they iterate over the stored lineage; the cap is
   a config value, not a structural limit.
5. Science personas follow whatever the owner decides for X3 generally; this proposal does not
   force depth 1 or more on them.

### 3.7 Step-by-step mode (mode 0) limits

The throttling plan makes mode 0 a soft prompt mode. For code-dev and for subagent execution the
user asked for real limits. Proposed **hard** limits, enforced in code and returned to the model as
explicit tool refusals that say what to do next ("step limit reached in step-by-step mode: report
this step and ask the user for the next one"):

| limit (mode 0) | proposed value | enforced at |
|---|---|---|
| new delegations | **ask the user per call** (broker category `spawn` maps to `ask` at mode 0) | broker policy row |
| `delegate_parallel` | refused; one child at a time | `may_delegate` |
| child depth | 1 (children never delegate), whatever `code_dev_max_depth` says | `may_delegate` |
| child iterations | `max_iterations` clamped to 24 (vs the 8..120 range today) | `delegate_task` clamp |
| child autonomy | the child runs its user-approved brief to completion (effective mode 3 inside the brief), bounded by the iteration cap; it does not ping-pong per step with the parent | spawn sets child mode; see OQ-4 |
| files changed per turn (code-dev) | at most 3 distinct files | `StepBudget` |
| buffered write calls per turn | at most 20 | `StepBudget` |
| `shell` commands | read-only and verification commands auto-allowed (e.g. `git status/diff/log`, `ls`, test runners, linters, type checkers on paths under the active dir); anything else asks the user | broker policy row + 03's command classifier |
| `change_directory` | allowed (it changes nothing on disk) | none |
| end of turn | the turn may not end while the session has pending flushes; the Stop backstop (throttling §C "optional hard backstop") is **on by default** for code-dev at mode 0 | 02's `flush_barrier(session)` + Stop hook |

Modes 1 to 3 keep the default limits (`code_dev_max_depth`, normal clamps). Mode 1 adds nothing hard
in this section: plan approval is a conversational state the kernel cannot detect reliably. Mode 2
asks before deletes of whole files and before `shell` commands that the classifier marks
destructive (same broker row, different cell).

**`StepBudget`** (`scigent/workspace/step_policy.py`, pure): per session and per user turn, counts
files touched and write calls; reset at turn start (the turn id from `last_turn_id`). It exposes
`charge(session_id, turn_id, path_key) -> Refusal | None`. 02's write handler calls it before
accepting a write. The policy table is data:

```python
STEP_LIMITS: Mapping[int, StepLimits] = {0: StepLimits(files=3, writes=20, parallel=False,
                                                      child_depth=1, child_iterations=24),
                                         1: None, 2: None, 3: None}   # None = no step budget
```

All numbers are config (`config.code_dev_step_*`), so they can be tuned without code changes.
The effective mode comes from the throttling plan's persisted mode (6.1, `effective_mode`).

### 3.8 Storage and display: UI, ledger, share

**Host API** (`scigent/session_host/contract.py`, `host.py`):

- `SessionCreateRequest` gains `persona: Literal["scigent_host", "code_dev"] | None` and
  `active_dir: str | None`. `create_session` validates (`code_dev` requires an existing directory)
  and passes both through `GatewayContext` (`active_agent_id` already exists; add `active_dir`).
- New `SessionHost.set_active_dir(session_id, path) -> {"active_dir": str}`. It is refused on
  machine-driven rows (children change directory only through their own tool) and refused while a
  turn holds the session lock (same non-blocking lock pattern as `update_session`).
- `SessionListItem` / snapshots carry `agent_id` (exists) and `active_dir`.

**Qt** (after the pending UI rounds E-H are committed; they edit the same files):

- `contracts.py`: `SessionSummary.active_dir: str | None = None`; the child-node DTO (around
  `:370`) gains `active_dir: str | None`; `CoreFacade.create_session(*, runtime=None, persona=None,
  active_dir=None)` and `CoreFacade.set_active_dir(session_id, path) -> SessionSummary`.
  `real_core.py`, `fake_core.py`, `core/wire.py` follow.
- New session: the rail's "+" opens a two-item menu, "New session" and "New code session...". The
  second opens a folder picker (`QFileDialog.getExistingDirectory`) and creates a `code_dev` root.
- Chat header: a path chip (`scigent/platforms/qt/chat/active_dir_chip.py`, new) showing the
  `display()` form, full path in the tooltip, click to copy, a "Change..." action that calls
  `set_active_dir`. Warning style when the directory is missing.
- Session card: code sessions show a code glyph and the last two path components as a subtitle.
- Subagent tree: each node shows its directory relative to its parent (`./src/kernel`, or `.`).

**Ledger** (`scigent/state/session_ledger.py`, `SESSION_LEDGER.md` contracts):

- No ledger node per directory change (it would be noise, and the row is the truth).
- The `Ledger` read model gains `active_dir: str | None` for the header.
- Delegation nodes (`source_kind="delegation"`) put the child's relative directory in `detail`.
- Park checkpoints (throttling §B.3) need no change: resume reads the row.

**Share export** (`scigent/share/redact.py`): absolute paths reveal the user's home and layout.
Active directories, and every path under them in transcripts, are rendered relative to the root
session's active dir (`./src/...`); paths outside it are reduced to `<outside>/basename`. One
function, `relativize_for_share(path, root) -> str`, in `scigent/workspace/active_dir.py`, used by
`redact.py`.

### 3.9 Write scope (where the broker gets involved)

The user's rule is "cwd, not jail", so this is about **who must approve**, not what is possible:

- **Root code-dev session:** writes anywhere under its floor (the directory picked at creation)
  are pre-approved; writes
  elsewhere are broker category `write_outside` (ask at modes 0-2; allowed at mode 3 unless the
  path is under `_DENY_PREFIXES` in `fs_policy.py`, which stays a hard deny).
- **Child:** writes under its floor are pre-approved; writes outside it go up the ancestor walk
  (throttling §D.2), so a parent whose scope covers the path can grant it without the user.
- `change_dir` ignores the floor for roots (roots may `cd` anywhere). So "floor" means "write
  scope root" for everyone and "cd bound" only for children (OQ-1, OQ-2).

---

## 4. Interactions with other sections

### 4.1 Interfaces this section PROVIDES (pinned)

| interface | shape | consumers |
|---|---|---|
| `scigent.workspace.active_dir.ActiveDir`, `make_active_dir`, `resolve_path`, `is_within`, `validate_child_dir`, `change_dir`, `display`, `relativize_for_share` | 3.2 | 02, 03, 04, spawn, share |
| `scigent.workspace.context.current_active_dir() -> ActiveDir` | a ContextVar bound by the kernel around every scigent tool call (next to `get_active_session_id()` in `kernel/session_context.py`), and by the fan-out bridge per child `agent_id` | 02, 03, 04 tool handlers |
| `sessions.active_dir`, `active_dir_floor`, `lineage_depth` + `StateDB.set_session_active_dir` | 3.2 | gateway, host, Qt core, throttling (park walk) |
| `ROOT_PERSONAS`, `is_root_persona()` | 3.1 | host, gateway, Qt |
| `AgentManifest.prompt_units`, `root_selectable`; `load_prompt_unit()` | 3.1, 3.4 | registry, prompt assembly, agent_defs |
| `active_dir_turn_lines(row)` | 3.5 | throttling T1 injection seam |
| `may_delegate(row, config, mode)` | 3.6 | spawn, fan-out gate |
| `StepBudget.charge(...)`, `STEP_LIMITS` | 3.7 | 02 write handler, broker |
| `change_directory(path)` tool | returns `{ok, active_dir, previous}` or a refusal | model |

### 4.2 Interfaces this section NEEDS

| from | interface | used for |
|---|---|---|
| 02 | tool names `code_read/code_write/code_create/code_delete`; result fields `region_busy`, `flush_failed` notice; `flush_barrier(session_id)`; optional `lost_buffer_notice` | prompt unit text (3.4), end-of-turn barrier (3.7) |
| 03 | `DaemonPools.attach(active_dir: ActiveDir) -> PoolHandle` (nearest ancestor pool, lazy create); `BashRequest(cwd=...)`; a command classifier `classify_shell(cmd) -> read_only | verify | mutating | destructive` | 3.3, 3.7 |
| 04 | `graph_*`, `code_search`, `list_dir` names; they accept relative paths via `resolve_path` and mark results outside the active dir | 3.3, manifest |
| 05 | the per-arm tool lists for `code_dev_arm_*.yaml` | 3.1 |
| throttling T1 | persisted per-session mode with `effective_mode(session_id) -> int`; the UserPromptSubmit contributor registry | 3.5, 3.7 |
| throttling T2 | broker categories `spawn`, `write_outside`, `shell`; the ancestor walk | 3.7, 3.9 |
| X3 / X15 owner | acceptance of 3.6 and of storing lineage at creation | 3.6 |

---

## 5. Risks

1. **Native tool leak.** If any code path re-grants `Read`/`Edit`/`Bash` to `code_dev` (for example
   an ad-hoc child manifest that resolves builtins from a different profile), the model can bypass
   the buffer and see stale text. Mitigation: capability-matrix test pins `code_dev` to no builtins;
   the fan-out gate denies native file tools for `code_dev` children; `buffered_edits.md` tells the
   model not to edit through `shell`.
2. **Shell edits racing buffered writes.** `sed -i` through `shell` after a barrier, followed by a
   late buffered write to the same region, loses the shell edit. The barrier orders shell after
   pending flushes but not the reverse. Mitigation is 02's (re-read file on flush if mtime changed,
   or refuse a flush on a file whose disk hash changed). Flagged to 02.
3. **Windows paths.** Case-insensitive file systems, drive letters, `\\?\` and UNC paths, junctions.
   `key = normcase(realpath(...))` handles case and junctions; tests must run on Windows (this repo
   is developed there).
4. **Symlinks and logical paths.** Logical `..` from a symlinked directory can land somewhere other
   than the real parent. That is the bash default and is what the user asked for; identity checks
   use the real path, so it cannot be used to escape a child's floor.
5. **`scigent_host` literals.** Six known sites (2.1). Missing one makes a code session behave like a
   machine-driven row (for example, runtime controls hidden). The structural test in 3.1 plus a grep
   test for `== "scigent_host"` outside `host_session.py` catches new ones.
6. **Persona and benchmark drift.** Four bundled `code_dev*` manifests can drift. Generate arms'
   identical parts from one source? No: manifests are authorization objects and must stay literal.
   Instead a test asserts the arms differ from `code_dev` only in the navigation tool set.
7. **Step limits that are too tight** frustrate real use (a rename across 4 files is one logical
   step). Numbers are config; the refusal text tells the model to report and ask, which is the
   intended mode-0 behaviour anyway.
8. **UI file contention.** Qt work items touch files currently modified by the uncommitted UI
   rounds E-H. Sequence after that commit.

---

## 6. Tests and acceptance

Unit (no model calls, no network):

- `tests/workspace/test_active_dir.py`: relative, absolute, `..`, `.`, trailing separators, NUL
  bytes, symlink logical-vs-real, Windows case and drive letters (skipped off Windows where not
  meaningful), FUSE prefixes refused, `validate_child_dir` equal / sub / sibling / parent / via
  `..` / via symlink escape.
- `tests/workspace/test_step_policy.py`: per-turn reset, files vs writes caps, mode 1-3 no-op.
- `tests/workspace/test_depth.py`: `may_delegate` matrix over (depth, cap, mode, substrate).
- `tests/test_capability_matrix.py`: new `code_dev` row (no builtins, no meta); every profile has a
  row (existing pin).
- `tests/test_agents_registry.py`: `code_dev*` manifests load; `ROOT_PERSONAS` equals the
  `root_selectable` set; arms differ only in navigation tools; `tool_reachable` mirrors
  `tool_scope`.
- `tests/prompt_assembly/`: `prompt_units` compose in order; missing unit raises
  `PromptAssemblyError`; unit text exists in exactly one authored file; `test_agent_defs.py` byte
  equality updated for `code_dev`; tool names mentioned in `buffered_edits.md` exist in the
  registry.
- `tests/state/`: migration up/down on SQLite and Postgres (X6 CI job); `create_session` writes the
  three columns in one INSERT; fork copies `active_dir`.
- `tests/delegation/`: `delegate_task(active_dir="../x")` is a synchronous refusal; default
  inherits; child row floor and depth set; code-dev delegation never takes the legacy path.
- `tests/session_host/`: `create_session(persona="code_dev")` without a dir refuses; with a dir
  succeeds; `set_active_dir` refused mid-turn and on machine-driven rows; runtime controls visible
  on a code-dev root.
- Qt offscreen: "New code session..." creates a `code_dev` session with the picked dir; chip shows
  and updates on `set_active_dir`; missing-dir warning state; subagent node shows `./sub`.
- Share: transcript paths under the root dir render relative; outside paths are reduced.

Acceptance:

1. A user can create a code session on a folder; the model sees the folder in its first turn's
   context and resolves `src/x.py` against it.
2. A science (`scigent_host`) session behaves byte-identically to today (prompt golden unchanged,
   same tools, same CLI options).
3. A child asked to work in `../elsewhere` is refused at spawn; one asked for `./pkg` gets `./pkg`,
   shares the parent's daemon pool, and shows `./pkg` in the tree.
4. In mode 0, a code-dev turn that tries a fourth file or a second parallel child receives the
   step refusal, and the turn cannot end with pending flushes.

---

## 7. Work items (disjoint file ownership)

Sizes: S < 150 lines, M 150-500, L > 500 (code plus tests).

| id | work | files owned | size | batch | depends on |
|---|---|---|---|---|---|
| W1 | active-dir core: `ActiveDir`, resolve, subdir checks, display, share relativize; `current_active_dir` ContextVar | `scigent/workspace/__init__.py`, `scigent/workspace/active_dir.py`, `scigent/workspace/context.py`, `tests/workspace/test_active_dir.py` | M | 1 | none |
| W2 | step policy and depth rule (pure) | `scigent/workspace/step_policy.py`, `scigent/workspace/depth.py`, `tests/workspace/test_step_policy.py`, `tests/workspace/test_depth.py` | M | 1 | W1 |
| W3 | persona, profile, registry fields | `scigent/agents/_bundled/code_dev*.yaml`, `scigent/agents/_bundled/prompts/code_dev.system_prompt.md`, `scigent/agents/capability_policy.py`, `scigent/agents/registry.py`, `scigent/kernel/host_session.py`, `tests/test_capability_matrix.py`, `tests/test_agents_registry.py` | M | 1 | tool names from 02/03/04 (placeholders allowed; registry tests gate on them) |
| W4 | prompt units and composition seam | `scigent/prompts/units/active_directory.md`, `scigent/prompts/units/buffered_edits.md`, `scigent/kernel/prompt_assembly.py`, `scigent/delegation/agent_defs.py` (unit passthrough only), `tests/prompt_assembly/*` | M | 1 | W3 field names |
| W5 | schema and StateDB | new `alembic/versions/<date>-<rev>_session_active_dir.py`, `scigent/state/models.py` (3 columns), `scigent/state/db.py` (`create_session` params, `set_session_active_dir`), `scigent/sessions/fork.py` (copy column), `tests/state/test_active_dir_columns.py` | M | 2 | W1; X6 migration owner |
| W6 | host, gateway, root-persona generalisation | `scigent/session_host/contract.py`, `scigent/session_host/host.py`, `scigent/gateway/runner.py` (`GatewayContext.active_dir`, `_make_agent` binds it), `scigent/delegation/child_sessions.py` (display map), `tests/session_host/test_code_sessions.py` | M | 2 | W3, W5 |
| W7 | `change_directory` tool, turn-context contributor, ContextVar binding in the kernel tool path | `scigent/tools/_bundled/change_directory.yaml`, `scigent/workspace/tools.py`, `scigent/workspace/turn_context.py`, one binding call in `scigent/kernel/agent.py` `_invoke_tool` region (coordinate: agent.py is shared; this is a 5-line insertion), `tests/workspace/test_change_directory.py` | S | 2 | W1, W5 |
| W8 | delegation: `active_dir` arg, validation, stored depth, B-only routing for code-dev, brief slot, gate entry field | `scigent/delegation/spawn.py`, `scigent/delegation/fanout.py`, `scigent/delegation/fanout_gate.py`, `scigent/delegation/fanout_prompts.py`, `scigent/delegation/prompts/child_brief_prefix.md`, `scigent/tools/_bundled/delegate_task.yaml`, `scigent/tools/_bundled/delegate_parallel.yaml`, `tests/delegation/test_child_active_dir.py` | L | 3 | W1, W2, W5; X3 decision; serialize with any other spawn.py work |
| W9 | Qt: DTOs, cores, new code session, chip, card subtitle, tree label | `scigent/platforms/qt/contracts.py`, `scigent/platforms/qt/core/real_core.py`, `scigent/platforms/qt/fake_core.py`, `scigent/platforms/qt/core/wire.py`, `scigent/platforms/qt/chat/active_dir_chip.py` (new), the rail "+" menu file (`scigent/platforms/qt/shell/session_rail.py` or `rail_header.py`), `scigent/platforms/qt/delegation/delegates.py`, Qt tests | L | 3 | W6; after UI rounds E-H are committed |
| W10 | ledger header field and share relativization | `scigent/state/session_ledger.py` (read model field), `scigent/share/redact.py`, `tests/share/test_path_relativize.py` | S | 3 | W1, W5 |

Batch 1 (W1-W4) has no shared files and can run fully in parallel. Batch 2 (W5-W7) shares only the
StateDB API from W5; W6 and W7 can start against the W5 signatures. Batch 3 is gated on decisions
(X3) and on the UI commit. Integration with the broker rows (3.7, 3.9) is owned by throttling T2;
this section supplies the table, not the broker wiring.

Files touched by both this section and siblings, to be sequenced by the orchestrator:
`scigent/kernel/agent.py` (W7 binding; 02/03 also bind), `scigent/delegation/spawn.py` (W8; X3
work), `scigent/state/models.py` and `db.py` (W5; 02 if it stores anything, 03 if pools are
persisted), `scigent/platforms/qt/contracts.py` (W9; UI rounds).

---

## 8. Open questions for the owner

1. **Write approval outside the active directory.** Proposal (3.9): writes under the directory the
   session started in are pre-approved; writes elsewhere ask in modes 0-2 and are allowed in mode 3
   (system paths stay hard-denied). Is that the rule you want, or should code-dev writes anywhere be
   pre-approved, as "cwd, not jail" might also mean?
2. **Can a child `change_directory` above its spawn directory?** Proposal: no. A child moves
   freely inside the directory it was given, reads anywhere, and asks its parent to write outside
   it. A root session can `cd` anywhere.
3. **X3.** Accept the proposal in 3.6? Code-dev children use substrate B only. Lineage depth is
   stored at creation. The code-dev cap is 1 now and 2 once deep fan-out lands. Science personas
   follow your general X3 decision.
4. **Children in step-by-step mode.** Proposal: the user approves each spawn. The child then runs
   its brief to completion, capped at 24 iterations, and does not stop to ask its parent after
   every step. The alternative is that the child inherits mode 0 and asks its parent at every step,
   which is slow and chatty.
5. **Mode-0 numbers.** At most 3 files and 20 buffered writes per turn, one child at a time, and
   read-only or verification shell commands auto-allowed. Are these good starting values?

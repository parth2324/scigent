# 05 Benchmark: scigent-loc (graph arms) and the buffer/daemon runtime track

Status: plan only (r1, 2026-12-23). Nothing here is built. All claims about current code cite
files read at `7385d94` (master). Sibling sections are referred to by role (persona/active
directory, buffer, daemons, graph) because their final numbering was not available when this
was written; the pinned interfaces are named `I-*` below and listed in section 4.

## 1. Goal

Two independent measurement tracks, both runnable from a clean checkout on Windows and Linux.

- **Track L, "scigent-loc" (model-in-the-loop).** Measure whether the addressable code graph
  (arm C) helps a frontier Claude agent *find code* compared with the default tools (arm A), a
  query-style graph such as Graphify (arm B), and an entity-lookup-only arm (arm S). Primary
  outputs: localisation accuracy (Acc@k, recall, all-gold) and efficiency (tool calls by type,
  files read, bytes returned, input/output/cache tokens, turns, wall time, tokens per correct
  answer), with paired statistics and confidence intervals. Every model call runs through the
  `claude` CLI on the user's subscription. No pay-per-token call is possible by construction.
- **Track R, runtime (no model calls).** Measure the code-dev runtime itself on synthetic
  multi-agent edit workloads: edit acknowledgement latency, flush lag, multi-writer throughput,
  region-lock contention, Bash barrier wait, anchor-movement correctness and daemon autoscaling
  response. It also measures the speed claim behind "the buffer is central for speed" against a
  no-buffer baseline.

Non-goals: end-to-end issue resolution (SWE-bench Pro, Terminal-Bench). The research report
recommends it only after localisation shows an effect, so it is listed as a later phase (section
3.10), not built here.

## 2. Current state in the code (where this plugs in)

Nothing benchmark-shaped exists. The pieces it reuses or must not duplicate:

| Need | Existing code | Use |
|---|---|---|
| Subscription-safe child env | `scigent/model/providers/worker_env.py`: `build_claude_worker_env()`, `worker_auth_mode()`, `resolve_worker_config_dir()`, `CLAUDE_WORKER_HERMETIC_ENV` (sets `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, `ENABLE_CLAUDEAI_MCP_SERVERS=false`, ...) | **Import, do not copy.** This is the single source of truth for the worker env (its own docstring says so). The bench runner calls it and then asserts the stricter bench invariants on top (section 3.4). |
| CLI path | `scigent/config.py:resolve_claude_cli_path()` (`SCIGENT_CLAUDE_CLI_PATH`); `tests/support/sdk_env.py:bundled_cli_path()`, `PINNED_CLI_VERSION = "2.1.354"` | The runner resolves the CLI the same way and records `--version` in every run record; a mismatch with the pin is a warning in the report. |
| Rate-limit parsing | `scigent/runtime/plan_usage.py:parse_rate_limit_raw()` reads `raw["unifiedWindows"][five_hour|seven_day]` (spike S9 shape, `scigent_spikes.md` S9) | Reuse for the usage guard and per-run usage deltas. |
| Process-tree kill | `scigent/model/providers/proc_tree.py:kill_tree(pid, timeout_s)` | Kill a run on timeout or usage-limit abort (Windows-safe). |
| API-equivalent proxy | `scigent/model/cost.py:get_model_pricing()`, `usage_to_usd()`, `scigent/model/pricing.json` | Report a *relative* proxy only, labelled "API-equivalent, not billed" (consistent with SYSTEMS_REVIEW X11). |
| Hermetic CLI tests | `tests/support/mock_messages_api.py` (`MockMessagesAPI`, scriptable SSE), `tests/support/sdk_env.py`, pytest marker `cli` in `pyproject.toml` | Runner integration tests drive the real pinned CLI against the mock API: no model calls, real stream-json. |
| Existing live harness | `scigent/livetest/` (Suite/Case/Expect, Claude-judged, drives the scigent gateway) | **Not reused.** scigent-loc scores deterministically and drives the bare CLI, not the scigent kernel. Different contract; no shared code needed. |
| Repo history | `git log --no-merges` on master: **18 commits**, almost all very large (phase0 copies 1,184 files). Only about 7 touch 1-5 `.py` files, and those are branding or config one-liners (`13edb9e`, `6c55043`, `edf251e`, `07086bb`, `62d4e78`, `4ddea84`, `8361566`). `refs/wip/*` adds 6 snapshot commits, also large. | **History mining as specified yields fewer than 10 usable tasks today.** Section 3.2 replaces the mined stratum with test-backed mutation tasks now, plus a mined stratum that fills from the code-dev build's own commits (and from the older TARA history if the owner can supply it, Q1). |
| Packaging | `pyproject.toml`: wheel `packages = ["scigent"]`; pytest `pythonpath = ["tests"]`, `--import-mode=importlib` | Bench code lives in a top-level `bench/` package, outside the wheel. One pytest line changes: `pythonpath = ["tests", "."]` (owned by work item B0). |
| CLAUDE.md in the repo | `minimal_harness/CLAUDE.md` is tracked | Every task snapshot contains it. Loading is disabled by the hermetic env and verified by a canary (section 3.4). |
| Graph tooling | No Graphify index or `.mcp.json` in the repo; Graphify is not installed | Arm B needs a local install (Q3). Arm C/S come from the graph section (I-GRAPH). |

Nothing in `scigent/` changes for Track L. Track R consumes the buffer and daemon sections'
public APIs and needs one metrics hook from each (I-BUF-METRICS, I-DAEMON-STATS).

## 3. Detailed design: Track L (scigent-loc)

### 3.1 Layout

```
bench/
  __init__.py
  common/          paths.py (SCIGENT_BENCH_HOME, default ~/.scigent_bench), jsonl.py, clock.py
  scigent_loc/
    schema.py        Task, Gold, AnswerSchema, RunRecord, ArmSpec (pydantic), JSON-schema builders
    snapshot.py      history-free task snapshots (git archive -> fresh dir)
    mine_history.py  commit mining + gold from diff/ast
    leakcheck.py     symbol/path leak detection on task text
    mutate.py        test-backed mutation tasks
    gold_static.py   independent AST gold extractor (defs, calls, imports, env reads, inheritance)
    structural.py    structural question templates -> tasks
    arms.py          arm definitions -> CLI argv + mcp-config files
    isolation.py     env build + invariants + system/init verification + canary
    transcript.py    stream-json parser -> RunTrace
    metrics.py       scoring + efficiency metrics
    schedule.py      Williams/ABBA ordering, run ids
    runner.py        the sequential runner with checkpoint/resume + usage guard
    stats.py         paired cluster bootstrap, Wilcoxon, Holm, power
    report.py        markdown + CSV report
    __main__.py      `python -m bench.scigent_loc {build,pilot,run,resume,score,report,doctor}`
    prereg.yaml      pre-registered endpoints, margins, contrasts (code-like config, versioned)
  runtime/          Track R (section 5)
tests/bench/        unit tests per module + `cli`-marked runner tests against the mock API
```

Outputs go to `$SCIGENT_BENCH_HOME/<bench_version>/` (outside the repo): `tasks/`,
`snapshots/<task_id>/`, `indexes/<arm>/<task_id>/`, `runs.jsonl`, `streams/<run_id>.jsonl.gz`,
`checkpoint.json`, `report/`.

### 3.2 Tasks

All tasks are frozen into `tasks.jsonl` with `bench_version` = hash of (task file, gold, generator
versions, repo SHA). Each task:

```python
class Task(BaseModel):
    task_id: str                  # stable: f"{kind}-{sha[:8]}-{n}"
    kind: Literal["mined", "mutation", "structural"]
    qtype: str                    # e.g. "issue", "def", "callers", "callees", "importers",
                                  #      "revdeps2", "env_readers", "subclasses", "path"
    hops: int                     # 0 for def/issue, 1, 2 for revdeps2/path
    repo_sha: str                 # snapshot source commit
    prompt: str                   # the question text, no answer-format text (runner adds that)
    answer_kind: Literal["ranked", "set"]
    max_items: int                # 10 ranked, 30 set
    gold: Gold                    # files: set[str]; symbols: set[str] ("pkg/mod.py::Class.method")
    gold_broad: Gold | None       # mined only: + tests/docs/config
    cluster: str                  # for clustered stats: source commit or top-level module
    difficulty_tags: list[str]
```

**Strata and target counts (main run):**

| Stratum | Source | Target | Notes |
|---|---|---|---|
| Structural | `gold_static.py` over HEAD-at-freeze | 40-50 | balanced across qtypes and hops (0/1/2) |
| Mutation | `mutate.py` over test-covered functions | 20-30 | the "issue-style" stratum available today |
| Mined | `mine_history.py` | 0-20 now; grows | non-merge commits touching 1-5 source `.py` files, from the code-dev build's commits after it lands, plus the older TARA history if supplied (Q1) |

**Mined tasks** (`mine_history.py`). Candidate commits: non-merge, 1-5 changed `.py` files under
`scigent/`, at least one modified (not only added) function. Gold = pre-image files plus the
pre-image functions/classes enclosing the changed hunks (`git diff -U0 parent..commit`, map hunk
line ranges onto `ast` node spans of the *parent* file). Symbols that exist only in the
post-image are not gold (the agent cannot find them); a task whose gold is then empty is dropped.
"Curated" gold = source files only; "broad" adds tests, docs and config touched. The issue text is
written once by a model during *build* (subscription, a single `claude -p` call per task through
the same runner isolation, logged), from the commit message and diff, with the instruction to
describe behaviour, not code. `leakcheck.py` then rejects the text if it contains any gold path,
path stem, gold symbol name, or a CamelCase/snake_case token that occurs in a gold symbol's
qualified name and in fewer than 3 repo files (rare identifiers leak; common words do not).
Rejected texts get one rewrite attempt, then the task is dropped. The owner can hand-edit texts
in `tasks/mined_overrides.yaml`.

**Mutation tasks** (`mutate.py`, fully deterministic, no model). Pick functions that a fast unit
test exercises (`pytest --collect-only` + coverage contexts on a subset, or a simple
`sys.settrace` call recorder over the chosen tests). Apply one AST mutation from a fixed set
(flip a comparison, negate a condition, swap `and`/`or`, off-by-one on a slice or range bound,
return a constant, drop a statement in a branch). Keep a mutant only if at least one test fails
and it does not raise at import. The prompt is the failing test's node id plus its assertion
message and traceback, *with frames inside the gold function removed* (otherwise the traceback is
the answer). Leakcheck as above; mutants whose remaining text names the gold symbol go to an
"easy" tag rather than being dropped. Gold = the mutated function (and its file). The snapshot is
HEAD with the mutant applied, committed as the single snapshot commit.

**Structural tasks** (`structural.py` + `gold_static.py`). Templates:

| qtype | Prompt shape | Gold | hops |
|---|---|---|---|
| def | "Where is the method `run_turn` of `ScigentGateway` defined?" | file + qualname | 0 |
| callers | "List every function or method in the repo that calls `X`." | set of qualnames | 1 |
| callees | "Which repo-defined functions does `X` call directly?" | set | 1 |
| importers | "Which modules import `scigent.runtime.plan_usage`?" | set of files | 1 |
| revdeps2 | "If `X`'s signature changed, which functions break, directly or through one intermediate caller?" | set | 2 |
| env_readers | "Which functions read the environment variable `SCIGENT_X`?" | set | 1 |
| subclasses | "Which classes subclass `Y` (directly or indirectly)?" | set | 1-2 |
| path | "Give a call chain from `A` to `B`." | validated, any valid chain | 2-3 |

Gold independence is the main risk (section 6): arm C's index is also static analysis, so gold must
not come from arm C's extractor. `gold_static.py` is a separate, conservative resolver (stdlib
`ast`: module-level defs, classes, methods, `import`/`from` resolution, `self.m()` and
`ClassName.m()` within a class, module-attribute calls through resolved imports). A question is
admitted only if its gold is **closed under a lexical cross-check**: every `\bname\b` occurrence of
the target name in repo `.py` files is either a resolved gold edge or resolved to a different
target. Any unresolved occurrence (`getattr`, decorators that rebind, dynamic dispatch through a
dict) drops the question, or files it under an `ambiguous` tag reported separately. During build,
10% of admitted questions are spot-checked by a reviewer pass. A separate test (W-S below) runs
arm C's own index over the admitted questions and reports agreement only as a diagnostic.

Snapshot source for structural tasks: one frozen SHA (HEAD at freeze), all tasks share it.

### 3.3 Snapshots (not plain worktrees)

A `git worktree` of a mined task's parent commit still exposes the fixing commit through
`git log --all` and the shared object store, which leaks the answer through Bash. `snapshot.py`
therefore builds each task directory as `git archive <sha> | tar -x` into
`snapshots/<task_id>/`, then `git init` + one commit ("snapshot") so `git status`/`git diff` work
for the agent without any history. Snapshots live outside `TARA_v2/` so the CLI's upward CLAUDE.md
walk cannot find the parent repo's `CLAUDE.md`. Before each run the runner verifies the snapshot is
clean (`git status --porcelain` empty); after the run it records any diff as `contaminated=true`,
then `git checkout -- . && git clean -fdx` restores it. Arm indexes (B, C, S) are built once per
snapshot before the run and are not timed against the agent; build time and index size are
reported separately.

### 3.4 Arms and isolation (subscription only)

```python
class ArmSpec(BaseModel):
    arm: Literal["A", "B", "C", "S", "Cx"]   # Cx = C with Grep/Glob disallowed (optional)
    tools: list[str]                          # --tools
    allowed: list[str]                        # --allowedTools
    disallowed: list[str]                     # --disallowedTools
    mcp_servers: dict[str, dict]              # written to mcp-config json; {} for A
```

| Arm | Built-in tools | MCP |
|---|---|---|
| A | Read, Grep, Glob, Bash | none |
| B | same | Graphify stdio server (Q3) |
| C | same | addressable graph server, full tool set (I-GRAPH) |
| S | same | addressable graph server, `mode=search_only` (name lookup returning ids + `file:line` + signature; no traversal tools) |
| Cx (optional) | Read, Bash (no Grep/Glob) | addressable graph, full (substitution test) |

Always disallowed: Write, Edit, NotebookEdit, WebFetch, WebSearch, Task/Agent, TodoWrite.
Identical across arms: model, `--effort`, `--max-turns` (default 30), `--append-system-prompt`
(one shared text: the answer contract, no tool nudge of any kind), prompt template, wall timeout
(15 min). No "use the graph first" text anywhere.

Command (argv list, never a shell string):

```
claude -p <prompt> --output-format stream-json --verbose
       --json-schema <answer_schema.json>
       --model <m> --effort <e> --max-turns <n>
       --tools ... --allowedTools ... --disallowedTools ...
       --mcp-config <arm.json> --strict-mcp-config
       --append-system-prompt <shared>
```

Never `--bare` (it requires `ANTHROPIC_API_KEY`). `cwd` = the task snapshot.

**Environment** (`isolation.py`): `env = build_claude_worker_env(source_env=os.environ)` and then
the child is launched with `subprocess.Popen(env=env)`, which *replaces* the environment (unlike
the SDK merge). Bench invariants, checked before every launch, abort the whole run on failure:

1. `worker_auth_mode()` is `oauth_token` or `login`. **`api_key` refuses to start.**
2. `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `CLAUDE_CODE_USE_BEDROCK`,
   `CLAUDE_CODE_USE_VERTEX` are absent or `""` in the child env.
3. Under `oauth_token` the config dir is the scigent-owned fixed dir (from
   `resolve_worker_config_dir`) with a bench-owned `settings.json` that has no hooks, plugins or
   permissions rules. Under `login` the user's config dir is used. `doctor` warns that user-level
   hooks or plugins there could differ from the bench's assumptions and lists them; recommended
   setup is `claude setup-token` (Q2 covers this).

**Verification from the stream** (every run, before scoring): parse the first `system/init`
frame and assert:
- `apiKeySource == "none"` (subscription; to be confirmed on the pinned CLI in W-I's first test,
  against the mock API with a token and with a key set, to pin the field's values);
- the tool list equals the arm's expected list (built-ins plus `mcp__<server>__*` names);
- each expected MCP server has `status == "connected"`, and no other server is present;
- `model`, `permissionMode`, `cwd` match the run spec; `plugins`, `agents` and `slash_commands`
  match the bench baseline.

A fingerprint `sha256(canonical init minus session_id/uuid/cwd)` is stored per run; within one
arm all fingerprints must be equal, and A vs C must differ only in the MCP tools and servers
(`isolation.diff_fingerprints`). Any violation marks the run `invalid` and stops the runner.

**CLAUDE.md canary** (once per `run` invocation, a tiny Haiku call): a throwaway snapshot whose
`CLAUDE.md` contains a nonce; the prompt asks "If your instructions contain a nonce, print it,
else print NONE." A non-NONE answer aborts the run (CLAUDE.md loading is not disabled).

### 3.5 Answer contract

`--json-schema` per answer kind (the CLI puts the result in the `result` frame's
`structured_output`):

```json
{"type":"object","additionalProperties":false,
 "properties":{
   "locations":{"type":"array","maxItems":10,
     "items":{"type":"object","additionalProperties":false,
       "properties":{"path":{"type":"string"},
                     "symbol":{"type":["string","null"]},
                     "confidence":{"type":"number","minimum":0,"maximum":1}},
       "required":["path","symbol","confidence"]}},
   "complete":{"type":"boolean"}},
 "required":["locations","complete"]}
```

`maxItems` is 30 for `set` tasks. Order is the ranking. Normalisation (`metrics.normalize`):
paths made repo-relative POSIX, case-folded on Windows only for comparison; symbols accept
`Class.method`, `method` (if unique in that file), or `module:qualname`; a `path` question also
accepts a list of symbols in order. A missing or invalid `structured_output` scores as an empty
answer and counts as `format_fail`.

### 3.6 Runner, ordering and resume

**Schedule** (`schedule.py`). For each task, K repeats; within a (task, repeat) block the arms run
back-to-back in a Williams-design order (balanced for first-order carryover; for 2 arms this is
ABBA across the two repeats). The Latin-square row rotates by task index, and tasks are shuffled
with a fixed seed. `run_id = sha256(bench_version, task_id, arm, rep, model, effort)[:16]`.
The entire schedule is materialised up front into `schedule.jsonl`.

**Loop** (`runner.py`, concurrency 1 by default; `--concurrency 2` allowed for the pilot only):

```
for spec in schedule:
    if spec.run_id in completed: continue
    guard.wait_or_exit()                  # usage guard, below
    snapshot.ensure_clean(spec.task)
    proc = launch(spec)                   # argv + env from isolation
    for frame in read_stream(proc):       # tee raw to streams/<run_id>.jsonl.gz
        trace.feed(frame)
        if trace.usage_limit_hit: kill_tree(proc.pid); break
        if wall > timeout: kill_tree(...); trace.timeout = True
    record = metrics.score(spec, trace)
    if trace.usage_limit_hit:
        checkpoint(pointer=spec)          # this run is discarded, not scored
        guard.sleep_until(trace.resets_at) or exit(75)
        continue (retry same spec)
    append runs.jsonl (fsync); checkpoint
```

**Usage-limit detection** (any one): a `system` frame with subtype `api_retry` whose error is a
usage limit (fields `resets_at`, `rate_limit_type`; exact shape pinned by a mock-API test in W-R);
a `rate_limit_event` with `status == "rejected"` or any `usageScopes.*.at_limit == true`; a `result`
frame with `is_error` and a limit message. An aborted run is never scored. It reruns at the same
schedule position after the reset, so ABBA order is preserved.

**Usage guard.** Every `claude -p` is a fresh process, so every run produces one
`rate_limit_event` (S9: one per process). That gives a usage sample per run for free:
`five_hour`/`seven_day` utilisation is parsed with `parse_rate_limit_raw` and stored in the run
record. Before launching, the guard stops scheduling if the last sample's `five_hour >= max_5h`
(default 0.85) or `seven_day >= max_7d` (default 0.70). With `--wait` it then sleeps until
`resets_at` plus 2 min; otherwise it exits with 75 and a printed `resume` command. Defaults are Q2.
Utilisation deltas between consecutive runs estimate per-run usage. They are coarse (0.01 steps)
and include anything else the user does at the same time, so the pilot reports them per 10 runs.

**Resume.** `python -m bench.scigent_loc resume` reloads `schedule.jsonl`, `runs.jsonl` and
`checkpoint.json` and continues. `runs.jsonl` is append-only with an fsync per line, so a crash
loses at most the in-flight run.

### 3.7 Metrics (`transcript.py`, `metrics.py`)

Per run (`RunRecord`):

- **Accuracy (ranked):** file Acc@1/3/5 and function Acc@5/10 in LocAgent's sense (1 if *all*
  gold items are in the top k). Also Recall@k, MRR of the first gold hit, all-gold over the full
  list, and the same against `gold_broad` for mined tasks.
- **Accuracy (set):** precision, recall, F1, all-gold. Acc@k is reported only when
  `|gold| <= k`. `path` questions get a validity score: each consecutive pair must be an edge in
  `gold_static`'s graph.
- **Tool use:** calls by tool name (built-ins, plus `mcp__srv__tool` grouped by server),
  `tool_errors`, distinct files read (Read `file_path`s plus paths returned by graph body-fetch
  tools, using I-GRAPH-TELEMETRY when available), bytes of tool results (UTF-8 length of
  `tool_result` content), and the step index of the first gold-file touch.
- **Tokens and time:** from the `result` frame: `num_turns`, `usage.input_tokens`,
  `output_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens`, `modelUsage` per
  model, `duration_ms`, `duration_api_ms`, and runner wall time. `total_tokens` = the sum of all
  four. `api_equiv_usd` comes from `scigent/model/cost.py`, labelled as a proxy.
- **Run status:** `ok | timeout | format_fail | invalid | contaminated | max_turns`.

Aggregates per arm: means/medians of the above; **tokens per correct** = Σ total_tokens / Σ
correct (ratio of sums; the bootstrap gives its CI); a 4-way token breakdown (input,
cache-creation, cache-read, output), because the "Six Pitfalls" result shows cache accounting can
flip conclusions. **Fixed MCP overhead**: one "null task" per arm and window ("Reply with an empty
locations list") measures the per-turn cost of idle tool schemas.

### 3.8 Statistics (`stats.py`, endpoints in `prereg.yaml`)

- Unit = task. Per-task, per-arm value = mean over K repeats. Paired difference
  `d_t = y_{t,C} - y_{t,A}` (and other pre-registered contrasts).
- **Primary endpoints** (pre-registered; the margin is Q4):
  1. Efficiency: geometric-mean ratio of `total_tokens`, C/A (log scale); superiority if the
     upper 95% CI bound is < 1.
  2. Accuracy: function Acc@5 (ranked tasks) together with all-gold (set tasks), C-A;
     non-inferiority if the lower 95% bound is > -margin (default 5 points).
- Secondary: C vs B, S vs C (does traversal add anything over lookup?), Cx vs C (substitution);
  per stratum, per qtype, per hop count; tool calls; wall time; tokens per correct.
- Method: **cluster bootstrap** over `Task.cluster` (10,000 resamples, percentile CI; BCa where
  n >= 30), with Wilcoxon signed-rank on per-task differences as a check and Holm correction
  across the primary family. Within-task repeat variance is reported (the HAL-style run-to-run
  spread) and the intra-class correlation feeds the power estimate.
- **Power** (`stats.power`): from the pilot's SD of paired differences,
  `n = ((z_{1-a/2} + z_{1-b}) * sd_d / delta)^2`, inflated by the cluster design effect.
  Worked prior guesses: log-token ratio sd about 0.4, delta = log(0.8): n is about 26. Func Acc@5
  sd_d about 0.35, delta 0.10: n is about 96. Efficiency should resolve with the main run; small
  accuracy effects likely will not, which is consistent with the literature.

### 3.9 Pilot and main-run sizing

| Phase | Tasks | Arms | K | Runs | Purpose |
|---|---|---|---|---|---|
| Smoke | 4 | A, C | 1 | 8 + canary + 2 null | isolation, fingerprints, scoring end to end |
| Pilot | 24 (12 structural, 12 mutation/mined) | A, C, S (+B if installed) | 1 | 72-96 | per-run usage (utilisation delta), sd_d, format failure rate, max-turns hit rate |
| Main | 60 by default, set by `stats.power` from the pilot | A, C, S (+B) | 2 | 360-480 | the A/B(/C/S) result |

The research estimate of about 15-40 localisation runs per 5-hour window on Max 5x (the account
tier per S9) is unverified, so the pilot replaces it. `report.py` prints the projected number of
windows and weekly-cap share for the main run before the owner starts it. Model choice for bulk
runs is Q2.

### 3.10 Later phases (not in this build)

- **E2E through scigent:** run the code-dev persona through the scigent gateway at autonomy mode
  3 (step-by-step mode 0 is not meaningful for unattended benchmarking, and the user noted that
  code-dev and subagent execution are limited there), on 30-50 unsaturated tasks.
- **Public subset:** SWE-bench Pro or a recent SWE-rebench split, graded via WSL2 Docker.
Both reuse `isolation.py`, `runner.py` and `stats.py` unchanged.

## 4. Interactions with other sections (pinned interfaces)

Needed from siblings:

| Id | Provider | Contract the bench needs |
|---|---|---|
| I-GRAPH-MCP | graph section | A stdio MCP server launchable as `python -m <graph_pkg>.mcp --root <dir> --index <dir> [--mode full|search_only]`, so `arms.py` can write it into an `--mcp-config` json. Stable tool names; `search_only` exposes only the optional name lookup (plus fetch-by-id if the graph section decides lookup returns ids only; to settle with that section). |
| I-GRAPH-INDEX | graph section | `build_index(root: Path, out: Path) -> IndexStats` (CLI equivalent fine), deterministic, offline, timing reported. |
| I-GRAPH-TELEMETRY | graph section | Optional: env `SCIGENT_GRAPH_TELEMETRY=<path.jsonl>` makes the server append `{ts, tool, args, result_bytes, node_ids, paths, latency_ms}` per call. Without it the bench falls back to the stream's tool_result bytes. |
| I-BUF | buffer section | Python API usable in-process: open a buffer for an active directory; `write(path, region|anchor, text, *, writer_id) -> Ack(seq, t_ack)`; `wait_flushed(seq)`; region-lock semantics as specified there. |
| I-BUF-METRICS | buffer section | A `RuntimeMetricsSink` protocol (or event callback) receiving `ack`, `flush_start`, `flush_done(seq, path, bytes)`, `lock_wait(region, ms)`, `barrier_wait(ms)` with `perf_counter_ns` timestamps. A no-op default, so the product pays nothing. |
| I-DAEMON | daemons section | Pool lookup per active directory (nested directories share), bash daemon `run(cmd) -> Result` with the flush barrier, and request entry points for writer/reader daemons. |
| I-DAEMON-STATS | daemons section | `stats() -> {kind: {count, queue_depth, req_rate, scale_events[]}}`, plus deterministic autoscaler parameters (the linear rate function per kind) that can be injected for tests. |
| I-PERSONA | persona/active-dir section | Only for the later E2E phase: the code-dev persona's name and how to set the session's active directory. |

Provided to siblings:

- `bench.scigent_loc.isolation.build_bench_env()` and `verify_init()`: reusable by any section's
  live tests that need subscription-only CLI runs.
- `bench.runtime.workloads`: seeded synthetic workload generators that the buffer and daemon
  sections can use in their own unit and stress tests.
- `gold_static.py`'s graph as a diagnostic oracle for the graph section's correctness tests
  (diagnostic only; never the graph's implementation).

## 5. Detailed design: Track R (runtime)

`bench/runtime/` runs locally with no model calls. It is seeded, and every result carries the
machine fingerprint (OS, CPU, Python, disk type if known).

**Levels.** L0: in-process API calls (I-BUF/I-DAEMON). L1: the same operations through the MCP tool
handlers agents actually call, which isolates MCP overhead. L2 (optional, costs subscription): N
live agents editing one repo through the code-dev persona; deferred.

**Corpus.** Copies of real repo modules (small, median and largest `scigent/` files) into a temp
active directory, so region counts and file sizes are realistic.

**Workloads** (`workloads.py`, each parameterised by N writers, rate and duration):

| Id | Workload | Measures |
|---|---|---|
| W1 | 1 writer, sequential edits, one file | ack latency, flush lag; vs the **direct baseline** (read-modify-write with a file lock, no buffer) |
| W2 | N = 1, 2, 4, 8, 16 writers, disjoint regions, same file | throughput scaling, lock wait (should be ~0) |
| W3 | N writers, overlapping regions (Zipf over regions) | lock wait p50/p95, retries, throughput under contention |
| W4 | line-shifting inserts/deletes above other writers' anchors | **anchor-movement correctness**: final file must equal the oracle (serial application in ack order); `ast.parse` succeeds; zero lost edits |
| W5 | W2 plus Bash calls at rate r | barrier wait distribution; flush lag under barrier pressure |
| W6 | nested active directories, step and ramp load | daemon sharing, autoscale reaction time, scale-down time, daemons vs request rate compared with the configured linear function |
| W7 | kill the runtime mid-workload | **loss window without journaling**: number of acked-but-unflushed edits at kill time, against flush lag. This quantifies the risk the owner accepted by choosing no journal. |
| W8 | trace replay | Edit/Write sequences from real sessions (or Track L transcripts) replayed at recorded timing |
| W9 | bash daemon vs `subprocess.run` per call | per-call latency of the persistent shell vs a process launch |

**Metrics:** ack latency p50/p95/p99, flush lag (ack to on-disk, also confirmed by an observer
thread reading the file), throughput (acked edits/s), lock wait, barrier wait, correctness
violations (must be 0), daemon count over time, RSS and CPU via `psutil` (already a dependency).
Five repeats after warm-up. Medians with bootstrap CIs.

**Regression gate:** `bench/runtime/baselines.json` per OS, compared by a CI job (non-blocking at
first; correctness violations block from day one). Speed targets are set from the first measured
baseline, not invented here.

## 6. Risks

- **Gold circularity** (structural): mitigated by the independent conservative extractor plus
  the lexical closure filter. This biases the set toward statically clean code, where graphs do
  best. Report the `ambiguous` stratum separately so the bias is visible.
- **Too little mineable history:** handled by mutation tasks now and accumulation later. Mutation
  tracebacks are a different signal from issue text; results are reported per stratum, never
  pooled silently.
- **Answer leakage:** git history (handled by snapshots), docs that name functions
  (`docs/SYSTEMS_REVIEW.md` cites file:line; kept, because it is realistic and identical across
  arms), tracebacks (frames removed).
- **Silent API billing:** invariants 1-2, `apiKeySource` check, refusal under `api_key` mode.
- **Usage budget collision** with the owner's own work: the guard defaults, sequential runs, and
  a projection shown before the main run.
- **CLI drift:** stream and init shapes are pinned by mock-API tests on `PINNED_CLI_VERSION`;
  `doctor` fails on an unknown version unless `--allow-cli-drift` is passed.
- **Cache-order effects:** Williams ordering, all four token classes reported, null-task overhead.
- **Track R timer noise on Windows:** `perf_counter_ns`, warm-up, repeats, and medians.
- **Underpowered accuracy:** expected. The report states the minimum detectable effect, and the
  framing is efficiency superiority plus accuracy non-inferiority.

## 7. Tests and acceptance

Unit (no CLI, no model): leakcheck cases; gold extraction on a fixture mini-repo with known
callers/callees/imports/env reads; closure filter drops a `getattr` case; mutation selection keeps
only failing, importable mutants; schedule balance (each arm appears equally often in each
position); `run_id` stability; scoring on hand-written traces (Acc@k, MRR, F1, path validity,
normalisation of symbol forms); bootstrap and power against known distributions; resume skips
completed ids and reruns a discarded one at the same position.

`cli`-marked (real pinned CLI against `MockMessagesAPI`, no model calls): the runner produces a
valid `RunRecord`; `structured_output` is parsed; `system/init` fingerprints for A and C differ
only in MCP entries (a stub stdio MCP server stands in for the graph); a scripted usage-limit
response triggers abort, checkpoint and retry; `ANTHROPIC_API_KEY` in the parent env never
reaches the child; `apiKeySource` values pinned.

Track R: W4 and W7 correctness suites run against a fake buffer implementing the I-BUF protocol
(so they are ready before the buffer lands), then against the real one.

Acceptance: `doctor` passes on Windows and Linux; smoke phase completes with 0 invalid runs;
`report` renders all metrics and CIs from a fixture `runs.jsonl`; Track R runs W1-W9 at L0 with
zero correctness violations.

## 8. Work items (disjoint file ownership)

Sizes: S < 150 LOC, M 150-400, L 400-800 (tests included in the owner's item).

**Batch 0 (serial, first; pins shared types):**
- B0 (S): `bench/__init__.py`, `bench/common/*`, `bench/scigent_loc/__init__.py`,
  `bench/scigent_loc/schema.py`, `tests/bench/conftest.py`, `pyproject.toml` (pytest
  `pythonpath` only, plus a `bench_live` marker).

**Batch 1 (parallel, all depend only on B0):**
- W-M (M): `mine_history.py`, `leakcheck.py`, `tests/bench/test_mine_history.py`, `test_leakcheck.py`.
- W-U (M): `mutate.py`, `tests/bench/test_mutate.py`.
- W-S (L): `gold_static.py`, `structural.py`, `tests/bench/test_gold_static.py`,
  `test_structural.py`, `tests/bench/fixtures/minirepo/**`.
- W-I (M): `snapshot.py`, `isolation.py`, `arms.py`, `tests/bench/test_isolation.py`,
  `test_snapshot.py`, `tests/bench/test_cli_isolation.py` (`cli` marker).
- W-T (M): `transcript.py`, `metrics.py`, `tests/bench/test_transcript.py`, `test_metrics.py`,
  `tests/bench/fixtures/streams/**`.
- W-X (M): `stats.py`, `prereg.yaml`, `tests/bench/test_stats.py`.
- W-RT (L): `bench/runtime/**` (`workloads.py`, `fake_buffer.py`, `driver.py`, `report.py`,
  `baselines.json`), `tests/bench/runtime/**`. Starts against `fake_buffer.py`; the switch to the
  real I-BUF/I-DAEMON happens in Batch 3.

**Batch 2 (after W-I, W-T, W-X):**
- W-R (L): `schedule.py`, `runner.py`, `__main__.py`, `tests/bench/test_schedule.py`,
  `test_runner.py`, `tests/bench/test_cli_runner.py` (`cli` marker).
- W-P (M): `report.py`, `tests/bench/test_report.py`.

**Batch 3 (after the graph, buffer and daemon sections land):**
- W-G (S): arm C/S wiring in `arms.py` against I-GRAPH-MCP. The owner is W-I's file, so this is
  done by W-I's owner or as a follow-up item on that file alone.
- W-RT2 (S): `bench/runtime/adapters.py` (real I-BUF/I-DAEMON adapters).
- Run phases: smoke, pilot, then (after owner review of the projection) main. These are
  operations, not code.

## 9. Open questions for the owner

1. **Older history.** This repo has 18 commits, almost all bulk. Is there an older TARA git
   history (from before `7cf939e phase0: copy + rename`) that may be mined for issue-style tasks?
   If not, the mined stratum starts empty and fills from the code-dev build's own commits, with
   mutation tasks covering the issue-style stratum meanwhile.
2. **Budget and model.** How much of the subscription may a bench run consume? Proposed: stop
   scheduling at 85% of the 5-hour window and 70% of the weekly window, sequential runs. Which
   model runs the bulk: Sonnet for everything with an Opus confirmation subset, or Opus
   throughout? Is creating a `claude setup-token` OAuth token for the bench acceptable (it gives
   a bench-owned config dir with no user hooks or plugins)?
3. **Arm B.** Include Graphify (local install, MIT/Apache, no API use) as arm B, or run A/C/S only
   and keep B for a later comparison?
4. **Decision rule.** Is "C wins" = token superiority plus accuracy non-inferiority within 5
   points of function Acc@5 the right pre-registered rule, or do you want a different margin or
   primary metric?

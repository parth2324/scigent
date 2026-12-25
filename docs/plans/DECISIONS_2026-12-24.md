# Owner decisions, 2026-12-24 (binding for the throttling and code-dev builds)

These override the recommendations in `docs/SYSTEMS_REVIEW.md` (X1-X6), `../scigent_throttling_plan.md`
and `docs/CODE_DEV_RUNTIME_PLAN.md` (Q1-Q20) wherever they differ.

## Foundations
- **X1 provider-agnostic, no API-exclusive paths.** Remove everything that exists only for the pay-per-token
  `api` worker backend. But do NOT hard-code `claude_code` either: features and design must not assume which
  model router / provider is behind them. A feature talks to "a model" through the model router's contract;
  the router decides how. Other providers may be added later, so keep the provider seam (router + provider
  interface) and make every feature depend only on it. No API keys are required anywhere; subscription only.
- **X3 TRUE multi-level delegation.** Children can have children at any depth (bounded by config
  `max_delegation_depth`). One depth counter across every execution substrate (fan-out process B, forks,
  CLI in-process subagents via `CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH`), stored at creation; fix inline CLI
  stacking. Every layer is recursive over the tree: no-fanout depth-first, bottom-up park, inherited modes,
  permission ancestor walk, cascade stop. The fan-out gate replaces "one level only" with depth check +
  capacity admission.
- **X4 accepted:** real steer via `client.query()` during a running turn (queue + "degraded" flag until then;
  LiveSession reader accepts one result answering two prompts); permission broker inside the turn with the
  lock-release rule; universal PreToolUse that never allows; `ask` only on GateDecision; park = interrupt +
  model-free ledger checkpoint + paused status; autonomy mode persisted outside `SCIGENT_HOME`; wake decided
  at enqueue. Permission requests time out after 60 minutes, then deny. Nothing auto-resumes after a park.
- **X6 migrations:** apply pending migrations at startup, after taking a backup, if any are pending.
  (One owner of the upgrade step: the process that starts the app/core; others verify only.)
- **Benchmark:** no older TARA history (Q17 = no; mined stratum starts empty). No Graphify arm (Q19).
  Budget: stop at 85% of the 5-hour and 70% of the weekly window, sequential; Sonnet bulk + Opus subset;
  own `claude setup-token` config dir (Q18). Decision rule as in Q20.

## Throttling details (from earlier decisions, still binding)
RAM policies HIGH_FANOUT (keep 256 MB free) / CUSTOM_FANOUT (keep X GB, default 2) / NO_FANOUT; usage soft
80% / hard 95%; four autonomy modes 0 step-by-step, 1 plan first, 2 checkpoints, 3 autonomous (icon control,
not a slider); permissions: host decides for its children if it holds the permission, else the user, at
ANY depth; composer grows upward to a safe limit then scrolls.

## Code-dev answers
- **Q1 write/access boundary.** A session has an active directory. Access OUTSIDE it needs an **exclusive
  access contract**: granted only by the user, scoped to a folder and all its subfolders (not limited to
  single files). Writes inside the active dir are pre-approved; outside need a contract; system paths denied.
- **Q2 `..`.** A child may `cd ..` / reach above its spawn directory only as far as its PARENT's privileges
  allow (parent's active dir + parent's contracts). Children inherit and can only narrow.
- **Q3** no SDK file builtins for code-dev (buffered tools + bash daemon). Yes.
- **Q5 step-by-step mode (0): no children at all.** It is the most throttled, most user-involved mode.
  Other mode-0 limits stay (writes/turn caps, read-only bash auto-allowed, no pending flushes at turn end).
- **Q6** sticky region locks, 20 s idle or turn end. **Q7** ack after flush. **Q8** disk wins, agent gets
  its lost text back. **Q9** refuse with a clear reason (`allow_stale` escape hatch).
- **Q10** block (fence) other personas' file tools while flushes are outstanding, for now. (Later idea: a
  stale warning / check facility instead of blocking.)
- **Q11 autoscaling is CONGESTION-driven** (queue wait / backlog over a short window, reacting to real peaks
  and recovering quickly), not availability-driven; no blanket "always one more worker".
- **Q12 / GRAPH SCOPE (owner, later the same day): NO call edges at all.** The graph is ADDRESSING: a unique,
  deterministic address per region (path + region id / qualified name), the containment tree
  (directory -> file -> region), name lookup, and explicit IMPORT edges only. Do NOT build call-site resolution,
  callers/callees, or inferred edges. Plan item GR5 shrinks to import resolution only; GR6 maintains containment,
  names and imports incrementally; GR7's `code_rel` offers only containment (parent/children/siblings) and
  imports/imported-by — no callers/callees; GR2 extracts defs, imports, bases and local bindings, not call shapes.
  Finding callers is done with the buffered text search (`code_search`). **Q13** per-method regions.
  **Q14** exact + subtoken name lookup.
- **Q15 segmentation:** reuse the existing adaptive cutter in `scigent/tool_cache/stubbers/code.py`
  (TARA's tool-stubbing system) for region cutting instead of a new segmenter; depth 1 (module-level
  defs/classes, plus methods one level inside classes; no deeper nesting). Markdown by heading; other files
  one region.
- **Q16** retire the hidden `analyze_code` tool and its gated skill once `code_open` covers outlines.
- **Q20** "C wins" = token superiority + accuracy within 5 points.

## Code-dev toolset addition (owner, 2026-12-24)
- **`code_refactor`: regex match -> replace across files, through the buffer.** Built by plan item **GR8**
  (alongside code_edit/code_replace/code_insert/code_delete) with its own yaml under
  `tools/_bundled/code_dev/`.
  - Args: `pattern` (Python `re`), `replacement` (supports `\1` / `\g<name>`), `scope` (paths / globs /
    region addresses; default = the active directory), `flags` (ignorecase, multiline, dotall, `word`
    = wrap in `\b`), `max_matches` (default 500), `dry_run` (default **true**).
  - Dry run returns a compact preview: match count per file and region, a short unified diff (capped), and a
    `plan_id` = hash of (pattern, replacement, scope, the matched regions' current generations).
  - Apply = the same call with `dry_run=false` and that `plan_id`; it applies exactly what was previewed,
    or refuses with STALE if any touched region changed since (re-run the dry run).
  - Atomic across files in the buffer (all regions locked, all-or-nothing), then flush-ASAP like every write;
    acked after flush (Q7).
  - Respects the write boundary and exclusive access contracts (files outside are listed as skipped, never
    written); binary / unbufferable files skipped and reported; mode 0 counts every touched file against the
    per-turn caps (a refactor above the cap asks the user, showing the preview).
  - Searching only (no replace) stays `code_search`.

## Region cutting and names, all languages (owner, 2026-12-24) — supersedes Q15 "Python by ast"
- **Parser-free everywhere (option A): no `ast`, no tree-sitter.** Speed first.
- **Python:** the existing indentation cutter `scigent/tool_cache/stubbers/code.py` (its suite spans, used
  STRUCTURALLY for regions, not budget-driven), depth 1 (top-level def/class, plus methods one level inside
  classes). **Names come from the header lines it keeps literal** (`def name(`, `async def name(`,
  `class Name`), giving `path::Class::method`; module-level remainder = `path::@global`; duplicates `#2`...
- **Brace languages (JS/TS, C/C++, Java, C#, Go, Rust, Kotlin, Swift, PHP):** a parser-free BRACE-DEPTH cutter
  in the same style (byte-exact tiling; skips braces inside string/char literals, template strings and
  comments with a small per-family lexer state machine). Depth 1: top-level functions/classes/structs/
  impls/interfaces, plus members one level inside them. Names from a small header pattern per language
  family (e.g. `function name`, `class Name`, `fn name`, `func (r T) name`, `ReturnType name(`). Best-effort:
  if a header can't be named, the region gets a stable positional name `#anon<k>` within its scope.
- **Indentation languages beyond Python (YAML):** top-level keys as regions. **Markdown:** by heading path.
- **Anything else / a cut that fails sanity (unbalanced braces, etc.):** one whole-file region. Never raise.
- Lives under `scigent/code_dev/buffer/` (BUF2 = Python via the stubber + names; BUF3 = text/Markdown +
  the brace and YAML cutters), with golden tests per language family.

## Q1 follow-up (2026-12-24): child writes into parent folder

At mode 3 a child may write into its parent's folder without asking, because it inherits the parent's permissions. Confirmed by the user; the RT1 design stands.

## Context window vs budget (2026-12-24)

- Pass `[1m]` through to the Claude Code CLI when `enable_1m_context` is on (never for Haiku), so the CLI really runs at 1M where the plan allows it.
- Add a separate, user-configurable context budget (default 400k tokens) that drives compression and the context ring. It is capped by the model's real window; the window stays 1M or 200k.

## Ledger v2 follow-ups (2026-12-24)

- Every root send carries the reply schema, including grace wrap-up and text-only sends, so the live CLI process is never restarted for a schema change.
- The `contract` met/unmet check uses enforced structured output when the provider's capabilities offer it, falling back to schema-in-prompt otherwise. The verdict format is tiny, so the cost is negligible.
- Share exports show each unit with its criteria and a met / unmet / unknown mark, labelled "auto-checked".

## Memory as sole truth, and a data browser (2026-12-24)

- Project memory (memory tool, scope='project') and user memory (USER.md, scope='user') are the only sources of standing context. Drop the L8 `project_context` layer and its plumbing (GatewayContext, detach_context/fork_session params, agent/snapshot fields, prompt_assembly slot). No other "context beacons" such as AGENTS.md/CLAUDE.md injection.
- Add a data-browser window, opened from the three-line (hamburger) menu, so the user can see what scigent has stored:
  - every table, browsable and searchable;
  - memory entries (project and user) editable and deletable, through the existing memory API (supersede/retract), never raw SQL;
  - everything else read-only;
  - secrets redacted.

## No wrap-up; project memory in the prompt (2026-12-24)

- Remove the grace wrap-up turn. When a turn exhausts its iteration budget, the session pauses like a park: it writes a checkpoint, posts its last update (reply envelope kind=update), and stays resumable by the user or its parent, who can resume, steer or stop it. The budget is a soft checkpoint, not a cutoff. Usage limits (governor) and autonomy modes stay the cost controls.
- The system prompt's memory layer (L5) is filled from the database project memory facts (memory tool, scope='project'); `memory.md` is dropped.
- Selection, within about 2k tokens:
  - every pinned fact, then the highest-standing facts, then the most recent, newest-first within each group;
  - standing = pinned, and how often a fact has been reinforced (superseded or re-confirmed).
- A pin flag lives on the fact and is set through the memory API.

## Ordered and mixed tool batches (2026-12-24)

- The model can already send several tool calls in parallel natively. Add a `batch` tool for ordered and mixed batches.
- **Arguments:** `steps`, a list where each step is either one call `{tool, args}` or a parallel group `{parallel: [{tool, args}, ...]}`.
- **Execution:** steps run in order; a parallel group's calls run concurrently, and the batch waits for the whole group before the next step.
- **Errors:** `on_error`: "stop" (default: the remaining steps are skipped and reported as skipped) or "continue".
- **No result chaining:** a step's arguments are fixed when the batch is sent.
- **Security:** every sub-call goes through exactly the same path as a direct call of that tool: the gate decision, the permission broker (asks still reach the user), the code-dev flush barrier and fs_effect, caching and stubbing, cost and audit. A batch can never do what its calls couldn't do one by one.
- **Scope:**
  - only scigent registry tools; CLI built-ins (Read/Bash/Write…) can't run inside the tool server;
  - no nested batch;
  - at most 32 calls per batch.
- **Result:** an ordered list of per-step results (status ok/error/skipped, plus the tool's normal result), each clipped like a normal result.
- Follow-up (user): the order of facts inside the system prompt does not matter. Prompt layout cleanup (pin cap, leads, layer headings and naming) is deferred to a separate pass that revisits each harness system during evaluation.

## Contract progress on Subagents nodes (2026-12-24, keep it minimal)

- **Progress:** n/m = criteria met / total criteria of the session's open contract unit, counting only the latest criteria version.
- **Live updates:** run the existing contract check when a result or sub_result arrives, as well as at switch-over. Deterministic pointer checks come first; the async `contract` call keeps the same batching, usage-governor defer/skip and pending rules.
- **Subagents node status line:**
  - the first n/m of the line's length is solid in the status colour;
  - the rest carries a pulse travelling left to right in the same colour;
  - each node's pulse has its own phase offset (derived from its id), so nodes are not in sync;
  - with no criteria (m = 0) the line behaves as today;
  - the travelling pulse runs only while the node is running; otherwise the remainder is drawn static and faint;
  - reduced motion means no travelling pulse.
- **Scope:** nothing else for now: no stall flags, no banner text, no extra indicators.

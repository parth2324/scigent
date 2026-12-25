# Scigent harness audit (non-UI)

Date: 2026-12-23. Tree audited: `minimal_harness` at HEAD 7385d94 plus the large uncommitted working tree.
Scope: everything except `scigent/platforms/qt/**`, which was checked only where a non-UI contract it consumes is wrong.
Method: twelve subsystem inspections, each followed by an adversarial verification pass that re-read the code and confirmed, adjusted or refuted every finding. Three cross-cutting sweeps covered removal residue, contract drift, and test/config/dependency health. The cross-cutting sweeps had no separate verification pass; where one of their findings duplicates a verified subsystem finding, the verified severity is used.
Runtime evidence was limited to scratch scripts, an offline `alembic upgrade head --sql` render, and a few targeted pytest runs. No model calls were made and nothing was run against a live Postgres.

Truth policy applied: behaviour is taken from executable source, configuration, migrations and tests. README, `docs/**` and `.plans/**` were used for orientation only. Model-facing markdown (prompts, skills, persona prompts, tool YAML descriptions) is treated as runtime code.

Severity scale: **blocker** (data loss, security, or a crash on a main path), **major** (wrong behaviour on a real path, or a broken contract), **minor** (edge case, misleading dead code, missing test), **nit**.

Counts after dedupe and dropping refuted findings: **1 blocker, 39 major, 83 minor (1 marked uncertain), 37 nit**, for 160 findings in total. Four findings were refuted and dropped (see 3.5).

---

## 1. Executive summary

**State of the harness compared with TARA_v2.** The port's removals are mostly structurally clean:

- No ORM model, StateDB SQL, CLI command or tool manifest references a dropped table, column or pipeline. That covers `session_shares`, research brief/memo tables, story/report receipts, `session_artifacts`, `auto_mode`, and the brief pin columns.
- An offline replay of all 7 alembic revisions matches `Base.metadata` exactly for the 23 live tables, every column, nullability, server default and named CHECK.
- `CoreFacade`, `RealCore` and `FakeCore` agree. `SessionHost` exposes everything `RealCore` calls, including the new project CRUD. Frame and event constants match between `session_host/frames.py` and `qt/core/wire.py`. The `plan_usage` and capacity gauge keys line up with their Qt reader.
- The share export is genuinely script-free and escaped.
- The deterministic ledger fold is row-locked and idempotent.

The harness is not yet a working generic harness, for four reasons:

1. **It cannot create its schema.** Migration `8a6c0e2f4b91` (ledger_only) drops `session_artifact_revisions` while `session_artifacts` still holds a foreign key to it. Postgres refuses the drop, the whole upgrade rolls back, and every fresh install, every `scigent worktree init`, and any DB at or below `5b8e1d3c7a24` fails at `StateDB` construction. This went unnoticed because no test ever runs the chain against Postgres, and the migration's own test pins the broken order.
2. **The default backend has containment gaps.** On `worker_backend=claude_code` (the default) with persistent sessions off (also the default):
   - Stop, delegate timeouts and tree deadlines cannot interrupt a running one-shot CLI worker. Timed-out background children are reaped while they keep running.
   - The worker env scrub filters by name, and the SDK merges `os.environ` back in, so `SCIGENT_DATABASE_URL`, `PGPASSWORD`, `*_PAT` and OTLP headers reach the model-driven Bash.
   - On the api backend, Read, Grep and `cat` can read `~/.scigent_v2/.env` directly.
   - The Bash destructive-command floor is POSIX-only, so `rd /s /q` and `Remove-Item -Recurse` pass on Windows, the primary desktop platform.
3. **TARA/Tahoe residue is still live in model-facing runtime code.** The host identity reads "Tahoe Autonomous Research Agent". The slash skills `/brainstorm`, `/hypothesis`, `/rds` and `/figures` delegate to personas (`tahoe_analyst`, `drug_hunter`) and call tools (`get_tahoe_obs`, `query_precomputed_de`, ...) that do not exist. The default completion-review rubric grades every deliverable as a Tahoe-100M report. The `soul_check` gate refuses ordinary turns that mention `plt.show()`. `scigent init` installs a NetBird service using a Tahoe AWS secret. `linear_file_issue` files into Tahoe's Linear workspace by default.
4. **Many Windows paths are broken.** `run_script` always fails preflight on Windows. Document tools refuse on the default backend. `scigent init`'s local Postgres bootstrap calls `os.geteuid`. The Bash builtin env lacks `SYSTEMROOT`, so DNS fails. Share export withholds any forward-slash or lowercase-drive home path. The `KILL_ON_JOB_CLOSE` job kills apps the user opened from the UI.

Several other main-path defects matter as well:

- A message posted just as a turn ends is stranded with no consumer.
- Retrying the exact same text after a failed turn is silently deduplicated.
- Deterministic compaction splits `tool_use`/`tool_result` pairs, which wedges long-running children on HTTP 400.
- `scigent skills curator run` always produces an empty plan because its fork's parent id `'cli'` violates the sessions FK.
- The "background" skill review runs synchronously at the end of every host turn.
- The capacity manager, if switched on, is unusable: its loop is never started, its reserve floor pins 8 GB machines at red, and its budget double-counts memory already held.

**Test and config health** is the root cause of most of the above:

- No CI job runs the 735-test core suite or ruff.
- The golden prompt tests skip on a stale digest.
- There is no `uv.lock`, although the Dockerfile requires one.
- Zero dedicated tests exist for tools, tool_cache, skills, memory, review, reasoning, telemetry, bio_tools, novelty, cli, config, credentials or onboarding.
- Docstrings in many modules cite TARA_v2 tests that were never ported.

**Top risks, in order:**
1. ST-1: schema migration blocker.
2. MD-1: Stop and deadlines do not reach one-shot CLI workers. DL-3 adds zombie children on top.
3. TL-1 and MD-3: secrets readable by agent tools.
4. KR-5: Windows-destructive Bash passes the gate.
5. GW-1 and GW-2: user input stranded or silently deduplicated.
6. KR-1: compaction produces an invalid wire history.
7. ST-2: worktree `.env` full of keys is not git-ignored.
8. CF-2: CWD-walked `.env` can redirect the Claude CLI binary and API base URLs.
9. KR-3, DL-6, TL-3, MD-6: Tahoe residue in runtime prompts, skills, the reviewer, Linear and NetBird.
10. BT-1 and BT-2: document ingestion and `run_script` are dead on the default configuration and on Windows.

---

## 2. System map (how it works now)

**1. State and persistence.** Persistence is Postgres-only.
- `StateDB.__init__` builds an engine with `make_engine`. The engine creates the `scigent` schema, pins `search_path`, sizes the pool from the capacity manager when that is enabled, and takes its password from `credentials.resolve_db_password`.
- `_initialize` holds a process-local `threading.Lock` while it runs `alembic upgrade head`, then `schema_contract.assert_schema_contract`, then seeds lookups. `schema_lease.py` is only the livetest/pytest slot arbiter and does not guard ordinary migrations.
- The migration chain is a squashed scigent baseline (`3f9d2c7a1e60`) followed by 6 revisions up to head `d1e5a7c9b2f4`. A TARA_v2 DB cannot be upgraded in place.
- Session ledger writes take `SELECT ... FOR UPDATE` on the sessions row and bump `ledger_revision`. The pure `plan_ledger_folds` and `apply_ledger_folds` run under the same lock and are idempotent per source ref.
- Projects have opaque, never-reused identities. `delete_project` reparents every FK table to the default project and invalidates the process-local `_PARTITION_IDS` memo. Staleness across processes is admitted.
- `worktree.py` gives each worktree its own DB, home and vault through a generated `.env` that `import scigent` autoloads. `reap` is disabled.

**2. Agent kernel.**
- `ScigentAgent.run_conversation` registers in `inflight_runs`, binds a per-dispatch `BriefRuntimeContext` (the name is historical), and runs the polarity-blind `soul_check` on human text. It compresses before persisting the ask, then drives the worker loop under `ContinuationPolicy`.
- Every tool call goes through `ToolGate.decide`, in this order: precheck, dry-run allowlist, the FUSE `/dbfs` guard, the `WritePolicy` realpath allowlist for Write/Edit, `command_policy` plus `soul_check` for Bash, Layer-1 `soul_check` on consequential args, and finally the optional Layer-2 LLM reviewer.
- `prompt_assembly.compose_system_prompt` is a real single assembly seam with layers L1 to L10: soul, identity with named slots, ..., L9 `programmatic_checks.md`, then the dynamic tail.
- Compaction summarises with an LLM for the host and falls back to the deterministic `compress_middle` for children. It then re-renders the `<session-ledger>` pair from the DB.
- `ledger_refs` expands `@ledger:<id>` into a hidden prefix.

**3. Model layer and providers.**
- `ModelRouter` maps roles to (provider, model). The `worker` role goes to `claude_code` by default, otherwise to anthropic, grok or deepseek. `reviewer`, `extractor` and `synth` go to OpenAI. `classifier` and `curator` go to Anthropic. `belief` is unused.
- `ClaudeCodeProvider` has two paths. The one-shot path, which is the default, runs a fresh `ClaudeSDKClient` under `asyncio.run` with an ephemeral capacity permit. The live path (`SCIGENT_PERSISTENT_SESSIONS`) uses `WorkerProcessManager`: sharded loop threads, a host weight in the capacity semaphore, a stall watchdog, crash/resume, an idle sweeper, and `worker_processes` rows with a boot reconcile.
- `RateLimitEvent` feeds `plan_usage`.
- `worker_env` shadows secret-named variables. `proc_tree` installs a Windows kill-on-close job for the Qt app and gives each live CLI a nested job.

**4. Runtime governance.**
- `capacity.py` provides a pure `compute_caps` from a `probe_system` sample, a strict-FIFO weighted MB semaphore with a red-pressure pause, and an AIMD limiter.
- The memoized `CapacityManager` is meant to run a 5 s pressure loop and a 60 s recompute loop. It is off by default; off means a `NullProcessSemaphore`.
- `plan_usage.py` is a lock-protected, process-global last-sample store with a single Qt consumer.
- Of the throttling plan, only the old profile-based RAM governor (part A) exists. Usage thresholds and park (B), autonomy injection (C), and the permission broker (D) are not built. Sustained red still means "kill newest fan-out".

**5. Delegation and fan-out.**
- All delegation verbs are functions in `delegation/spawn.py`, registered through tool YAMLs.
- `delegate_task` enforces depth, then resolves the child scope. Persona children get their manifest's tool scope. Ad-hoc children inherit the parent's advertised tools minus delegation and builtin tools, with the `analyst` capability profile; builtins come from that profile, as the manifest documents.
- At depth 0, children run on a per-session background pool. Inline children optionally run a completion-review cycle.
- Completion publishes `ChildFinishedEvent`. The gateway persists it to `child_finished_events`, and the parent drains it at least once.
- The Wave-2 fan-out rails (CLI SDK subagents, `fanout_gate`, the transactional `fanout_bridge` outbox) are flag-off by default.
- Stop has two doors that both lead to `stop_child_execution`: a durable `stop_requested_at`, the RAM event, and `abort_inflight`.
- Campaigns (`schedulers/api.py`) are a synchronous loop of foreground `delegate_task` calls.

**6. Gateway and session host.**
- `ScigentGateway` is the in-process composition root. It holds a resident-agent LRU, a per-session turn RLock, lifecycle epochs, and a per-session `SessionIngressCoordinator` that admits human input by exact text against in-memory and durable unanswered rows.
- `SessionHost`, which replaced the HTTP app, serves sync reads and mutations to `RealCore`. It also serves `post_event`, which admits off-loop, runs the turn through `anyio.to_thread`, and then runs a single-flight turn-end drain. It arms the IdleNotify, WakeDrain and WakeStream rails, all `async_=True`.
- Project move and delete take the lifecycle lock, then session locks, then the in-flight check, then `repoint_project`, then the DB write.
- `sessions/fork.py` and `branch_at_ledger_node` copy the transcript and ledger prefix and stub children. The CLI `/fork` path is separate.

**7. Tools surface and tool-result cache.**
- `ToolsRegistry` loads 41 bundled YAMLs plus user and project manifests (scanned by `extension_guard`). It gates by credentials, packages and the caller's authorization, then ranks with a deterministic BM25F index.
- The kernel builtins Read/Glob/Grep/Write/Edit/Bash exist only on the api backend.
- Cacheable results go through `AuthorityBoundCache` over a per-(uid, pid) `ProjectToolCache`: an LRU with an 8 h TTL, a key hashed over schema, exposure, uid, pid, authority, tool and params, write-through to `tool_result_cache`/`tool_result_nodes`, and stub trees drilled with `expand_tool_result`.
- `ledger.yaml` and `ledger_tools.py` agree with `state/session_ledger.py`.

**8. Science tools and document ingestion.**
- Tools are `@bio_tool` functions wired by YAML. On the default backend they reach the CLI through the in-process SDK MCP server (`bio_tools/mcp_server.py`).
- `run_python` `exec`s inside the app process, with a per-session namespace and bypassable import and write limits.
- `run_script` goes preflight, then supervisor, then a child subprocess. It is effectively Linux-only.
- Documents use the vendored PDF-only Docling with the cv2-free fork, plus DOCX/PPTX/XLSX/HTML extractors, into a per-project content-addressed library.
- Novelty is an autods port whose retrieval tools are not registered. The datasets catalog is empty.
- `mcp_servers/infra.py` is an orphaned standalone server.

**9. Skills, memory, review and reasoning.**
- `SkillsIndex` unions the bundled, user and project roots (project beats user beats bundled) and excludes drafts. It is cached per (user, project) and invalidated in-process only.
- `SkillScope` is the fail-closed authorization chokepoint for `load_skill`.
- The curator has three layers: f6 draft synthesis every 10 completed turns, f7 weekly report-only consolidation through a read-only fork, and `curator run --apply`, which snapshots, applies recency transitions and replays deterministically.
- Memory snapshot layers are: reference cards (the directory is missing, so this layer is always empty), the project `memory.md`, a findings digest, and project context. Per-turn prefetch draws from `project_memory`.
- The reviewer (entry gate) and `CompletionReviewCycle` are off unless `SCIGENT_REVIEWER_ENABLED` is set. `REVIEW_ESCALATED` is still consumed by IdleNotify.
- Reasoning captures per-turn traces into `reasoning_traces`.

**10. Share export.**
- The Qt "Export Share..." action runs `export_session_share_html` off the UI thread.
- It checks ownership, then calls `freeze_share_pin`: a user-scoped recursive CTE plus non-blocking exclusive transcript advisory locks plus one watermark. The pin is ephemeral and never persisted.
- Members are read in full under one character budget, filtered by a block allowlist, redacted by `telemetry.redact` (shared, not forked), rewritten for emails and path roots, passed through a residual absolute-path backstop and a session-id pseudonymiser, and rendered with `html.escape`, a strict CSP, no script, and an 8 MiB cap.
- Ledger closure and fold ordering match `session_ledger`.

**11. Telemetry and observability.**
- Each `ModelRouter` builds a `SinkRegistry` that receives Agent, LLM, Tool and Embedding spans.
- Three sinks exist, all off by default: JSONL (`SCIGENT_TELEMETRY_ENABLE`), Datadog LLM-Obs (`DD_LLMOBS_ENABLED`), and OTLP (`SCIGENT_OTEL_ENDPOINT`, which refuses cleartext to non-loopback hosts).
- Only metadata leaves the machine unless `SCIGENT_TELEMETRY_VERBOSE=1` is set. All bodies and errors go through `redact.redact_secrets`, which combines re2 shapes with an identity denylist of the process's own secrets.
- `identity.py` mints no user or machine identifiers.

**12. Config, credentials, CLI, onboarding, packaging and livetest.**
- `import scigent` autoloads the nearest CWD `.env`, then `<SCIGENT_HOME>/.env`, then optionally the SSM org store.
- The `scigent` CLI builds its own in-process gateway. Credentials are environment-only.
- The desktop launcher is a separate path: single-instance lock, sticky port 55432, OS keychain secrets, bundled Postgres (initdb, adopt or start), `alembic upgrade head`, then it imports the Qt core in-process with an owned environment.
- `build_bundle.py` builds a python-build-standalone tree. The CLI and desktop default to different homes and databases.

---

## 3. Findings

IDs are new and prefixed by subsystem: ST state, KR kernel, MD model, RT runtime, DL delegation, GW gateway, TL tools, BT science tools, SK skills/memory/review, SH share, TE telemetry, CF config/CLI/packaging, RR removal residue, CD contract drift, TC test/config/deps. The original inspector IDs are in brackets.

Verdict values:
- **confirmed**: the verifier re-read the code and agreed.
- **confirmed (adj)**: confirmed, with the severity or citation adjusted.
- **uncertain**: the verifier could not decide.
- **xc**: from a cross-cutting sweep with no separate verifier. Where an xc finding duplicates a verified one, the verified row is used.

Line numbers are as reported. Verifiers noted drift of up to about 10 lines in some places, and that drift is reflected below where it was given.

### 3.1 Blocker

| ID | Subsystem | Title | Evidence | Fix | Verdict |
|---|---|---|---|---|---|
| ST-1 (STATE-1, CD-F1) | State | ledger_only migration drops `session_artifact_revisions` while `session_artifacts.fk_session_artifacts_latest_revision` still references it, so `upgrade head` fails on every Postgres, including fresh installs | `8a6c0e2f4b91_ledger_only.py:39-56,84` runs plain `DROP TABLE IF EXISTS` with revisions listed first and no CASCADE. The FK is added at `3f9d2c7a1e60_initial_schema.py:729` (rendered SQL line 829). env.py runs the upgrade in one transaction. `StateDB._initialize` (db.py:544-547) upgrades on every local start. `tests/state/test_ledger_only_migration.py:55-57` asserts the broken order. The docstring admits the migration never ran on Postgres. | Before the drop loop, run `ALTER TABLE IF EXISTS session_artifacts DROP CONSTRAINT IF EXISTS fk_session_artifacts_latest_revision`, or use `DROP ... CASCADE` for this pre-release purge. Fix the order assertion. Add a `SCIGENT_TEST_PG`-gated test that runs `upgrade head` on an empty schema followed by `assert_schema_contract`, and also check the `research_memos` self-FK. | confirmed |

### 3.2 Major

| ID | Subsystem | Title | Evidence | Fix | Verdict |
|---|---|---|---|---|---|
| MD-1 (M-F1, DL-2) | Model / Delegation | Stop, `stop_delegation`, the child wall-clock limit and tree deadlines cannot interrupt a one-shot claude_code turn, which is the default path | `inflight.register_stream` is called only in `_send_live` (claude_code.py:982-1002). One-shot `send` (789-795) registers nothing, so `abort_inflight` finds no stream. `gateway.interrupt` only latches a flag that is read at the kernel loop head (agent.py:6070/6093). `build_can_use_tool` has no cancel check. persistent_sessions is False by default (config.py:1103). | Register an inflight closer around `ws.run` that schedules `client.interrupt()` on `ws._terminal_capture_loop`. Raise `StreamAborted` on abort. Make `can_use_tool` deny once the cancel event or deadline fires. Add a fake-client test. | confirmed |
| DL-3 | Delegation | A timed-out background child is reaped while its thread and CLI keep running: slots are released, stop can no longer reach it, and its late outcome overwrites `timeout` | spawn.py:5030-5080: after `join(timeout)` with the worker alive, it unregisters, stamps timeout, releases `global_sem` and the slot, and emits ChildFinished. `set_session_outcome` (db.py:2481-2484) is an unconditional UPDATE. | On reap, call `stop_child_execution` first. Keep the registry entry and slot until the thread exits (watcher thread). Make `set_session_outcome` a CAS on non-terminal status. | confirmed |
| TL-1 | Tools | API-backend Read/Grep are unsandboxed and Bash can `cat` the secret store, which defeats the env scrub | read_tools.py:7-10 ("reads are NOT sandboxed"). agent.py:1633-1645 passes `deny_paths` only for scout. Secrets live in `~/.scigent_v2/.env` (onboarding.py:62,126). command_policy.py:48 only matches `$...KEY` expansion. | Add a fixed read denylist for every persona (home `.env`, credentials dir, `~/.claude` credentials, quarantine). Add matching protected-path patterns in command_policy. Add a regression test. | confirmed |
| MD-3 | Model | The worker env scrub is a secret-name denylist and the SDK merges `os.environ` back in, so DB URLs, `PGPASSWORD`, `*_PAT` and OTLP headers reach the CLI and its Bash. `SCIGENT_DATABASE_URL` is forwarded explicitly. | worker_env.py:73 (`SCIGENT_` prefix passthrough), :83 `_SECRET_RE`. SDK subprocess_cli.py:1071-1076 merges `{**os.environ, **options.env}`. A scratch call confirmed which vars pass. The OTEL comment at :65-71 is false under the merge. | Shadow every name that is not explicitly allowlisted (a real allowlist). Drop `SCIGENT_DATABASE_URL` from passthrough. Fix the comment. Add tests. | confirmed |
| KR-5 | Kernel | The Bash destructive-command floor is POSIX-only, so Windows recursive deletes and `$env:` exfiltration pass. Bash has no write confinement. | command_policy.py:47-97. `evaluate_bash` allows `cmd /c rd /s /q C:\Users\x`, `powershell -c Remove-Item -Recurse -Force ...` and `curl -d $env:ANTHROPIC_API_KEY` (reproduced). fs_policy.py:19-24 and :45-54 cover POSIX prefixes only. | Add Windows HARDLINE/DANGEROUS patterns (rd/rmdir /s, del /s /q, Remove-Item -Recurse, format, cmd /c and powershell -EncodedCommand wrappers, `$env:*KEY/TOKEN`). Add Windows protected prefixes. Treat SOFT-2440 path confinement as required for the Windows desktop. | confirmed |
| GW-1 | Gateway | A message admitted as `queued` just after the running turn ends is stranded with no consumer, and the session reports `running` indefinitely | host.py:1297 snapshots `consumer_exists` before the off-loop `admit_message` (1305-1311). The turn can settle and `maybe_spawn_drain` (1345, `has_pending` False) in between. `coordinator.admit` (ingress.py:105-113) then queues and post_event returns `{queued: True}`. The same gap exists at the end of a drain. | After a queued admission, re-check on the loop and call `_spawn_drain_if_idle`, or have the coordinator refuse to queue when quiescent under its lock. Add an interleaving test. | confirmed |
| GW-2 | Gateway | Retrying the exact same text after a failed or unanswered turn is silently deduplicated and never runs, while the UI reports it as sent | ingress.py:95-100 `_durable_duplicate` matches any durable user row after the newest assistant answer (db.py:5040-5073). A failed turn persists the user row (agent.py:2925-2932). host.py:1313-1320 returns `deduped`. RealCore maps that to `SendResult(True, queued=True)` (real_core.py:891-893). Reproduced in a scratch script (`ingress_retry.py`). | Dedupe only within the in-flight window, or on an explicit `client_msg_id`. Run a fresh turn when the original turn failed. Surface `duplicate_unanswered` in the UI as not sent. Add tests for a retry and for a short repeated reply. | confirmed |
| KR-1 | Kernel | `compress_middle` splits `tool_use`/`tool_result` pairs, producing a dangling tool_use and an orphan tool_result. The next Anthropic call returns 400 and the child is wedged. | compression.py:584-592 slices by message count. The fallback at :904-929 splices with no pair repair. `_derive_wire_message` (agent.py:2052-2058) forwards verbatim. This is the only path for delegate children. Reproduced. | Snap the cut points to turn boundaries (no tool_result at the start of `last`, no tool_use at the end of `first`). Add a pairing-invariant test. | confirmed |
| ST-2 | State | `scigent worktree init` writes a `.env` holding inherited API keys and the DB password into the worktree root, and `.env` is not git-ignored | worktree.py:610 (write), :613 (chmod, a no-op on Windows), :291-340 (inherited env). `.gitignore` lacks `.env`. `git check-ignore -v .env` returns rc=1. | Add `.env` and `.env.*` to `.gitignore`. Have `provision()` verify with `git check-ignore`. Restrict the ACL on Windows or document the gap. | confirmed (line numbers adjusted) |
| CF-2 | Config | The CWD-walked `.env` autoload imports any key from an untrusted directory, including `SCIGENT_CLAUDE_CLI_PATH` (the executable) and `ANTHROPIC_BASE_URL`, and it runs on bare `import scigent` | onboarding.py:1892-1921 setdefaults every key. The denylist (:80-81) holds only `SCIGENT_ENABLE_AUTHORED_PERSONAS`. config.py:419 uses the CLI path as the worker binary. Called from `scigent/__init__.py:107-114`. | Honour only worktree-generated `.env` files (sentinel header) or an allowlist. Deny `SCIGENT_CLAUDE_CLI_PATH`, `*_BASE_URL`, `SCIGENT_DATABASE_URL` and `SCIGENT_DB_SECRET_ARN` in both loaders. Add tests. | confirmed |
| KR-3 (+RR-3, SK-F1) | Kernel / Skills | The host prompt, `soul.md` and bundled skills are Tahoe comp-bio runtime code that routes to personas, tools, skills and reference cards that do not exist | `scigent_host.system_prompt.md:1-6` ("Tahoe Autonomous Research Agent"), :23-76 (Unity Catalog FUSE, stored reads, LITE, `needs_cluster`), :156 (Tahoe corroboration brief). brainstorm.md, hypothesis_pipeline.md and rds.md delegate to `tahoe_analyst`/`drug_hunter` and call `get_tahoe_obs`, `query_precomputed_de`, `query_compound`, `depmap_search` and others (none registered). They cite missing skills (`experiment_planning`, ...). `reference_cards_dir` (config.py:1819-1820) does not exist, so L3 is always empty. `analysis_authoring_contract.md:41,118` (sctahoe) is embedded in every analyst prompt. `capture_stored_read` has no caller, so the stored_read ledger branch is dead. | Write a generic host identity that keeps the structural slots. Move the Tahoe identity, soul methodology and Tahoe skills into an optional domain pack, or delete them. Remove `reference_cards_dir` or ship the cards. Add a structural test that every backticked tool, persona, skill and card in bundled markdown resolves. | confirmed |
| KR-2 | Kernel | The polarity-blind comp-bio `soul_check` refuses ordinary human turns and Bash/run_python calls in a generic harness | gates.py:174-199 `_BAD_PATTERNS` (`plt\.show\(\)`, `single.?cell\s+wilcoxon`, the authority regex). Entry gate at agent.py:~6776. Bash Layer 0 at gates.py:1226-1240. `soul_check('Why does plt.show() hang...')` returns red (reproduced). | Keep only domain-neutral safety patterns in the kernel. Move the methodology patterns into an opt-in domain profile. Warn, rather than refuse, on human prose. | confirmed |
| DL-6 | Delegation | Bundled personas and the default completion rubric are TARA/Tahoe-domain: `report_reviewer` (a Tahoe-100M/DESeq2 report auditor) is the default rubric, although the report pipeline is gone | report_reviewer.md:1-3. registry.py:161 `completion_review_rubric='report_reviewer'`, used at spawn.py:3816. analysis_reviewer.md (Tahoe/DESeq2/PRISM). lit_search.system_prompt.md:51,68,71 ("Tahoe claim"). KRAS/sotorasib examples in delegate_parallel.yaml and launch_campaign.yaml. | Replace with a domain-neutral deliverable/grounding reviewer and make `review_completion` without a rubric a validation error. Strip Tahoe sections from analysis_reviewer and lit_search. Neutralise the examples. | confirmed |
| MD-6 (+RR-2) | Model / Config | Tahoe infrastructure on ordinary paths: `scigent init` installs and starts a NetBird service and fetches a hard-coded Tahoe AWS secret (put on argv), offers "Tahoe's dev RDS", and DeepSeek defaults to a Tahoe plain-HTTP endpoint | netbird.py:27-32 (tahoebio URL, Secrets Manager ARN), :162-235 (`service install/start/up`, `--setup-key`). Called unconditionally from onboarding.py:434,595. Doctor check at :1756-1804. onboarding.py:323-332,666-670 (`DEV_PG_HOST`). config.py:523 and deepseek.py:78 (`http://deepseek-bridge.netbird.tahoebio.io/v1`). Docstrings cite the deleted `scripts/start_netbird.py`. | Delete `scigent/net/` and the onboarding/doctor sections, or gate them behind an explicit opt-in with no baked defaults. Drop the dev RDS choice. Make `deepseek_base_url` required and reject `http://` for non-loopback hosts. | confirmed |
| TL-3 (+BT-F6, RR-4) | Tools | `linear_file_issue` is hard-wired to Tahoe's Linear workspace ("Tarabot Feedback", team SOFT), is on the host by default, and is advertised without credentials | config.py:383-406 hard-codes UUIDs. linear_file_issue.yaml:6,36-50 (Tahoe-employee review guidance). The manifest lacks `scope_gate_credentials`, so `_credentials_ok` (registry.py:513) returns True. linear.py:89,101,140,220. report_issue.md. scigent_host.yaml:43-48. | Default the IDs to empty and refuse when unset. Set `scope_gate_credentials: true`. Rewrite the description, guidance and skill generically. Make the tool opt-in on the host. | confirmed (BT-F6 verifier rated it minor because it is key-gated; the T7-3 verifier showed it is advertised regardless, so major is kept) |
| MD-2 | Model | The boot reconcile kills live CLI processes that belong to another running gateway generation (desktop plus CLI, or two instances) | worker_process.py:255-282 kills every live row whose `owner_generation <> current` (db.py:2279-2297) without probing the generation lease. The delegate reconcile does probe it with `pg_try_advisory_lock` (db.py:867-881). | Skip rows whose generation lease is held (the same probe the delegate reconcile uses), exposed from StateDB. Add a two-generation test. | confirmed |
| MD-4 | Model | The scrubbed env breaks the kernel Bash tool on Windows: there is no `SYSTEMROOT`/`TEMP`/`USERPROFILE`, so DNS fails and temp files land in the workspace | worker_env.py:51-63 allowlists POSIX names only. write_tools.py:177-182 replaces the env. Reproduced: `getaddrinfo('localhost')` raises gaierror 11003, and `gettempdir()` returns the cwd. | Allow the Windows OS-essential variables (case-insensitive). Add a Windows-marked test. | confirmed |
| MD-5 | Model | The app-wide `KILL_ON_JOB_CLOSE` job also kills user applications launched from the UI when Scigent exits | proc_tree.py:191-225. Installed at real_core.py:119-121. `QDesktopServices.openUrl` at bottom_drawer.py:350 and transcript.py:853/859 starts Win32 handlers inside the job. | Launch external files and URLs with `CREATE_BREAKAWAY_FROM_JOB` through a helper, or put only spawned CLIs in the kill job. | confirmed (impact varies by app; not reproduced) |
| TL-2 | Tools | The Bash builtin timeout is not enforced: on Windows it can hang on grandchildren that hold the pipe, and on POSIX it orphans the tree | write_tools.py:166-180 uses `subprocess.run(shell=True, timeout=)`. On timeout CPython kills only the shell, then calls `communicate()` without a timeout. `proc_tree` is unused here. | Use Popen with a new process group and kill the tree through `proc_tree` on timeout, then call a bounded `communicate`. Add a grandchild test. | confirmed |
| BT-1 | Science tools | All document tools refuse on the default claude_code backend, so `scout` is non-functional | mcp_server.py:582,617-622 refuses specs with `inject_project_context` or `image_result`. All five document YAMLs set it. The default backend is claude_code (config.py:431). The persona `backend:` field (agents/registry.py:163) has no reader. | Inject project context on the MCP seam from the bound dispatch context. Return image paths instead of refusing. Until then, strip these tools when `worker_backend != api`, and honour or delete `backend:`. | confirmed |
| BT-2 | Science tools | `run_script` cannot run on Windows or macOS, yet the analyst prompt mandates it for batch work, and the error is a misleading path error | `script_runner.py:47-48` runs preflight before the platform check. `script_preflight.py:58-63` calls `os.open(dir)` with dir_fd, which raises EACCES on Windows and becomes `invalid_script_path`. `select_memory_backend` accepts linux only. analyst.system_prompt.md:20-25. | Check `LOCAL_SCRIPTS_SUPPORTED` before preflight. Gate the manifest per platform. Route batch work to run_python when run_script is unavailable. Longer term, a Windows Job Object backend. | confirmed (citations corrected) |
| BT-4 | Science tools | `assess_novelty` always returns a confident-looking `gap` verdict with no evidence, and spends Anthropic API calls | retrieval.py:178,214,281 resolve the unregistered `pubmed_search`, `openalex_search` and `trial_search`. orchestrator.py:295-317 falls back to score 2/gap. The classifier role routes to anthropic (router.py:270-271). lit_search grants the tool, and there is no credential gate. | Withdraw it (`_UNHOOKED_TOOLS`) until it is rewired to paperclip, or return `ok:false` when no retrieval source exists. | confirmed |
| BT-5 | Science tools | Per-session `run_python` namespaces are never evicted, so the long-lived app process grows without bound, invisible to capacity | sandbox.py:608-645. The only removal is `reset_sandbox_for_tests`. Timed-out threads keep running (342-346). The comment defers this to SOFT-2173. | Evict on session close/archive/delete. Add an LRU or idle-TTL cap. Report resident size to capacity. | confirmed |
| RT-1 | Runtime | The capacity pressure/recompute loop is never started in production, so caps and the red pause are frozen at the first probe | `CapacityManager.start()` (capacity.py:1017) has no non-test caller. `get_capacity_manager` (1069-1079) only constructs. Reproduced on this host: red, paused, capacity 0, and `acquire` raises CapacityTimeout. onboarding.py:1441 implies something starts it. Only matters when `SCIGENT_CAPACITY_MANAGER=1`. | Start the loop when the enabled singleton is created or at the composition root, and stop it on shutdown. Add a test. Fix the comment. | confirmed |
| RT-2 | Runtime | The desktop reserve floor plus "red pauses with nothing held" makes the manager unusable on 8 GB machines, including this ARM64 host | capacity.py:70,303 (reserve `max(2048, 0.2*total)`). `classify_pressure` (404-410). `_pump`/`_fast_path` grant nothing while paused, and the `held==0` escape (559) is skipped. Measured: 7818 MB total, 649 MB available, budget 0. | Admit when paused and `held==0` (or always admit the foreground host). Scale the floor with total RAM. Add an 8 GB test. | confirmed (flag-gated) |
| RT-3 | Runtime | The budget formula double-counts memory our own processes already hold, so caps ratchet down with every spawn | capacity.py:324 uses OS `avail` (which already nets out child RSS). `recompute` (883-909) calls `set_capacity` while `in_use` still counts those permits. | Budget = (avail + in_use) - reserve, clamped. Add a unit test. | confirmed (latent until RT-1 is fixed) |
| RT-4 | Runtime | Fan-outs queued for pressure are never re-admitted when pressure clears, so they expire as `fanout_capacity_timeout` | fanout.py:1905-1911 is green-only. The queue drains only in `_on_session_closed` (2026-2035). There is no pressure listener (the only one is worker_process.py:2141). | Register a pressure listener that drains `_queued` on green. Re-check in `_expire_queued`. | confirmed |
| DL-4 | Delegation | `cancel_campaign` does not stop a running campaign and is overwritten by the loop's finalize | schedulers/api.py:303-318 only calls finalize. The loop (125-265) never re-reads status. The final `finalize_campaign` (db.py:8120-8131) is an unconditional UPDATE. | Re-read status each iteration. Make finalize a CAS on `status='running'`. Optionally stop the in-flight child. | confirmed |
| SK-2 | Skills | `scigent skills curator run` always produces an empty plan: the fork's parent `'cli'` violates the sessions FK, and `fork_error` is never printed | cli.py:682,704 pass `host_session_id="cli"`. bg_review.py:953, then agent.py:1526-1529, call `create_session(parent_session_id="cli")` against the FK (initial_schema:215). The error is swallowed at bg_review.py:981-983. curator.py:681-692 leaves the plan empty. | Pass `None` (root fork) or mint a real root session. Print `fork_error` and exit non-zero. Add a test. | confirmed |
| SK-3 | Skills | The "background" review runs synchronously at the end of every host turn: an Opus synthesis call every 10th turn, and a full curator agent (up to 48 iterations) weekly. It needs an Anthropic API key and fails silently under subscription-only auth. | agent.py:7291-7292 calls `_spawn_bg_review` inline before `return`. :7517-7533 synthesis with role curator goes to anthropic/claude-opus-5 (router.py:280, config.py:783-785). :7542-7551 runs consolidation inline. | Run it on a registered daemon thread. Route synthesis through the worker role or gate it on provider availability. Log when it is skipped. | confirmed |
| SK-4 | Skills | Curator Layer A archives USER-lane skills based on one project's recency, outside the pre-apply snapshot, so rollback cannot restore them | curator.py:150-162 has no root filter and calls `archive_skill(scope=root)`. `skill_usage` is keyed per project (db.py:1751-1756). The backup covers `skills_project_dir` only (curator_backup.py:39-40). Candidates are filtered to project (curator.py:639-642) but Layer A is not. | Filter Layer A to `root=='project'`, or compute user-lane recency across projects and snapshot the user dir. | confirmed |
| SK-5 | Skills | Replay archives or patches any skill the model names, including user-authored ones. Only pinned skills are protected, contrary to the documented invariant. | curator.py:209-296 extracts any name. `_surviving_skill_names` (572-578) ignores `created_by`. Replay checks only `pinned_names` (476-557). Contradicts curator.py:4-8 and manage.py:9-13. | Intersect declarations with the agent-created unpinned project candidates. Re-check `created_by=='agent'` in replay. Mark ownership in the report. | confirmed |
| SH-1 | Share | Windows path roots are matched case- and separator-sensitively, so forward-slash, lowercase-drive and `/c/` spellings of the home path are withheld (the whole block is dropped) instead of rewritten | export.py:181-193 builds `str(Path)` roots. redact.py:284-296 uses case-sensitive `text.find`. The residual backstop (138-143) catches the rest. snapshot.py:391-397 drops whole blocks. Reproduced with `share_win.py`, which also showed a double count. verify_share_export.py:53 normalises HOME, so it never tests this. | Emit native, forward-slash and `/c/` root spellings. Compare case-insensitively on Windows. Dedupe the colon/posix hit. Make the verify script use production roots and add a Windows case. | confirmed |
| SH-2 | Share | The input budget counts material that never ships (tool results, full tool args), so long sessions cannot be exported, and memory is unbounded | export.py:460-482 adds `len(text)` for every row before the allowlist. Qt never sets `include_tool_results`. `share_transcript_page` is called with no limit (db.py:8510-8590 materialises every row). | Count only surviving content, page members with `limit/after`, and keep the rendered-size cap as the authoritative check. | confirmed |
| CF-3 | Config | The `scigent init` local Postgres bootstrap crashes on Windows (`os.geteuid`) | onboarding.py:1097 (`bootstrap_local`) and :928 (`bootstrap_local_postgres`, outside its try). Reached from both init paths through `_bootstrap_local_interactive`. | Use `hasattr(os, 'geteuid') and os.geteuid() == 0`. On Windows, prefer compose or a clear skip. Add a test. | confirmed (static evidence; runtime check blocked) |
| CF-4 | Config | The launcher adopts a stale `postmaster.pid` whose PID was reused, then fails every boot with "postgres not ready after 60s" | packaging/launcher/scigent_launcher/postgres.py:96-111 trusts `procs.pid_alive`. `start()` returns early as adopted, with no fallback when the probe fails. | Verify the process identity with psutil (name and cmdline/cwd matching pgdata). Treat a mismatch as stale. Fall back to a normal start when the adopted probe fails. | confirmed |
| TC-2 | Test/config | There is no `uv.lock`, yet the base Dockerfile COPYs it and runs `uv export --frozen`. Bundles resolve fresh on every build, and the SDK floor `claude-agent-sdk>=0.1.0` allows versions without the APIs in use. | `ls uv.lock` finds nothing. docker/scigent_base_img/Dockerfile:42,48. packaging/OPEN_QUESTIONS.md item 6. The tests need SDK 0.2.201 features. | Run `uv lock` and commit it. Switch build_bundle to a frozen export. Raise the SDK floor. Delete the Databricks image if it is retired. | xc |
| TC-3 (+RR-10) | Test/config | No CI job runs the core (non-Qt) suite or ruff. Comments and markers claim gates in a deleted `ci.yml`. | `.github/workflows` has only package-* and qt-ui-tests.yml (which runs tests/branding, tests/qt and the launcher only). onboarding.py:655, docker-compose.local.yml:5,23, the pyproject `postgres` marker and the dev-extra comments all cite `ci.yml`. There is no `.pre-commit-config.yaml`. | Add `ci.yml`: `uv sync --extra dev`, `ruff check .`, `pytest -m 'not cli and not live'` with a pgvector/pg17 service. Fix the comments. | xc |
| TC-4 | Test/config | Golden prompt tests always skip on a stale digest, so prompt assembly (runtime code) is unguarded | tests/prompt_assembly/test_golden_prompts.py:32-35 skips on digest mismatch. A targeted run shows 9 skips. The digest also mixes in environment-dependent registry state (_harness.py:187-209). | Regenerate after review. Make drift `pytest.fail` (with an env opt-out). Split the authored-asset digest from the environment part. | xc |

### 3.3 Minor

| ID | Subsystem | Title | Evidence | Fix | Verdict |
|---|---|---|---|---|---|
| ST-3 | State | Cross-process migrations are unserialized: the app and the CLI starting on a pending revision both run DDL | db.py:229-238 `_MIGRATION_LOCK` is a threading.Lock. env.py has no advisory lock. schema_lease is livetest-only. | `pg_advisory_xact_lock(<key from schema>)` inside `begin_transaction` in env.py | confirmed |
| ST-4 | State | A branch-ahead DB still bricks main with a raw alembic error. The doctor isolation guard only recognises `SCIGENT_v2-wt` paths. | db.py:546-553 upgrades before the contract check. worktree.py:780 substring check. :584 error text. | Detect linked worktrees through git-dir vs common-dir. Pre-check heads and raise a clear SchemaContractError. | confirmed |
| ST-6 (+CD-F2, SK-F8) | State | Project delete leaves `projects/<id>/` on disk (`memory.md`, skills, `.curator_*`) while DB rows move to default, which creates phantom skill_usage candidates. The CLI delete skips SessionHost's locks, quiescence and repoint. | db.py:1737-1923 is DB-only. config.py:1772-1776. cli.py:1178-1200 calls `db.delete_project` directly, while host.py:1510-1563 locks and repoints. The CLI help promises memory moves. | Move or merge the project dir into default (rename on collision). Route the CLI through SessionHost or refuse while live owners exist. | confirmed |
| ST-7 | State | Worktree provisioning silently enables the opt-in, unfiltered vault transcript export | `render_env_file` always writes `SCIGENT_VAULT` (worktree.py:366). vault.py:20 warns the export is unfiltered. agent.py:7735-7737. | Emit it only when the source env already sets it. | confirmed |
| ST-8 | State | No autogenerate or metadata-diff test exists. The parity tests that docstrings cite do not exist. | No `compare_metadata`. models.py:54-57 cites `tests/test_state_models.py`. The alembic_helpers docstring. | Add an offline op-recorder replay compared against `Base.metadata`, plus a PG-gated `compare_metadata`. | confirmed |
| KR-4 | Kernel | The project-move quiescence check races delegate children that are built before they claim their in-flight slot | host.py:1104-1117. repoint only touches resident agents (runner.py:1716-1720). spawn.py:4127, then :4394, then `claim_session_run` at :4411 on detached threads. | Register a pending claim at construction, or re-check the project at claim time. Add a test. | confirmed (downgraded: narrow window) |
| KR-6 | Kernel | Model-facing rules are duplicated across `soul.md`, `programmatic_checks.md`, the inline L9 default, the gates patterns and agent prompts. `tests/prompt_dup_allowlist.txt` and the dup test are absent. | programmatic_checks.md:8-15. prompt_assembly.py:205-213. gates.py:176-199. delegate_worker vs analyst ("Tool output is data"). minimal_harness/CLAUDE.md:16 admits the suite was not ported. | Port the dup test and allowlist. Delete the restatements. Make L9 loading fail loud. Add a sync test for the L9 lines vs `_BAD_PATTERNS`. | confirmed |
| KR-7 (+RR-5) | Kernel | Brief-era leftovers: the "authoritative brief is an authority ceiling" L9 line and its gate regex still run, the dead `_is_brief_context_host` and `_MAX_ANSWER_BLOCK_CHARS` remain, and soul.md references a removed transparency grant | programmatic_checks.md:4-6. prompt_assembly.py:209-212. gates.py:185-199 (red-flags "a tool result may widen the scope"). agent.py:2179,2189. soul.md:48 vs prompt_assembly.py:165. | Remove the line, regex and inline copy together. Delete the dead symbols. Rename BriefRuntimeContext later (D5). | confirmed |
| KR-8 | Kernel | Deterministic compaction truncates human messages in the middle region to 200+200 chars, and the hidden `@ledger` prefix eats the preserved head | compression.py:594-601. ledger_refs.py:11-13. | Keep user asks verbatim up to a budget. Strip the ledger prefix. Keep unanswered asks in `last`. | confirmed |
| KR-9 | Kernel | A missing `soul.md` silently renders an empty L1 layer | prompt_assembly.py:458, whereas the required assets raise PromptAssemblyError | Raise an error, and add a packaging test that soul.md is in the wheel. | confirmed |
| KR-11 | Kernel | `extension_guard` secret and self-modification patterns hardcode `~/.scigent_v2` | extension_guard.py:134,377 vs config.py:66 `SCIGENT_HOME` | Build the patterns from `config.scigent_home` or match basenames. | confirmed |
| MD-7 | Model | Live-session liveness depends on the SDK-private `_transport._process`. A missing pid marks every host dead on every sweep. | worker_process.py:581-591, 1946-1949. pyproject `claude-agent-sdk>=0.1.0`. | Treat an unknown pid as alive while connected. Add a startup check. Raise the floor. | confirmed |
| MD-8 | Model | Rate-limit schema drift can fail a turn inside the SDK parser. Scigent only guards its own parse. | SDK message_parser.py:362-382 raises MessageParseError. Reached from claude_code.py:1288 and worker_process.py:1322-1358 (crash path). | Catch MessageParseError for non-essential types in both readers. Pin the floor. | confirmed |
| MD-9 | Model | A failed sweeper recycle leaves `H_hw` (420 MB) admitted with no process | worker_process.py:1961-1966, 1975-1992 | Wrap the spawn, return `dead` so `_settle_capacity` releases, and notify lost children. | confirmed |
| MD-10 | Model | The boot reconcile and `worker_processes` recording only run when the flags are on. Headless runs get no Windows job. | runner.py:1818-1820. `install_server_job` only at real_core.py:121. | Always reconcile when the table exists. Install the job from the gateway/CLI entry. | confirmed |
| RT-5 | Runtime | An in-host single-delegate CapacityTimeout is rerouted to the heavier legacy rail (360 MB vs 84 MB) and loses `capacity_busy` | fanout.py:1477-1481. spawn.py:5914-5917 catches every Exception. Contradicts capacity.py:11-12 ("never reroute"). | Catch CapacityTimeout separately and return a `capacity_busy` error. | confirmed |
| RT-6 | Runtime | With the manager off, static caps and operator overrides are not enforced, and the supervisor default (2) disagrees with `STATIC_MAX_FANOUT_PROCESSES` (1) and the doctor | worker_process.py:2115-2117 (max_live stays None). fanout.py:1898-1903. onboarding.py:1458. | Wire the static `max_live` when off. Use one fan-out cap source. | confirmed |
| RT-7 | Runtime | The usage-limit governor is display-only: one Qt consumer, fan-out B streams never record, and no consumer of `observed_at` exists | `record_event` only at claude_code.py:1487. fanout B `_on_message` does not record. Only real_core.py:1394-1401 reads it. The verifier noted `observed_at` is already exposed. | Record in fan-out B. Add a non-UI consumer when plan B is built. | confirmed (adj: staleness overstated) |
| RT-8 | Runtime | The cost model is uncalibrated constants. Fork-mode fan-outs pass `j_mb=0` (under-charged about 720 MB at 20 MB j). | capacity.py:205-218. fanout.py:800. | Pass the snapshot size as `j_mb`. Feed measured RSS into an EWMA. | confirmed |
| RT-9 | Runtime | psutil runtime failures are not caught by `probe_system`, so manager construction raises on spawn paths and retries every call | capacity.py:161-180 (ImportError only). Unguarded at worker_process.py:2119, claude_code.py:2301, spawn.py:4166, fanout.py:2234. | Fall back to ctypes, or to static caps with a warning. | confirmed |
| RT-10 | Runtime | The AIMD limiter is fed only by fan-out B streams. Host and one-shot 429s never back it off. | capacity.py:1002-1004 docstring. Only caller is fanout.py:1090-1092. | Call `record_api_overload` from claude_code on 429/529, or fix the docstring. | confirmed |
| RT-12 | Runtime | The one-shot permit calls `get_capacity_manager()` without config. The memo is first-caller-wins. | claude_code.py:2296-2302. worker_process.py:2113. engine.py:105. | Pass the config through. Warn when a cfg disagrees with the memo. | confirmed |
| DL-5 | Delegation | `launch_campaign` is a synchronous multi-child tool. It is cut at 300 s on the api backend, and nothing recovers campaigns stuck in `running`. | agent.py:3562 `tool_dispatch_timeout_s=300`, but it does not apply on the claude_code MCP path (claude_code.py:1761). No resume API. No boot reconcile for campaigns. | Remove the feature, or make it a background job with a boot reconcile marking `interrupted`. | **uncertain** (minor) |
| DL-7 | Delegation | Legacy (default) background rail: the child-finished wake is lost on a crash, and the boot reconcile never notifies the parent | runner.py:2497-2503 records separately after the terminal stamp. db.py:828-920 reconcile inserts no outbox row. Only the fan-out bridge is transactional. | Route the legacy terminal stamp through the CAS+outbox transaction. Have the reconcile insert outbox rows. | confirmed |
| DL-9 | Delegation | The default legacy rail and campaigns have no tests. Cited tests were not ported. | No tests for stop_registry, `_BackgroundChildPool`, `stop_child_execution` or the campaign loop. `_resolve_child_scope` is partly covered (tests/kernel/test_ledger_tool_scope.py). | Add focused tests for the pool/reap lifecycle, stop, the capability matrix and the campaign loop/cancel. | confirmed |
| GW-3 (+CF-F5) | Gateway | No cross-process session exclusion: the Qt app and a CLI `/switch`, or two REPLs, can run turns on one session concurrently | Turn single-flight uses in-process primitives only (runner.py:1899-1906, ingress.py:1, inflight_runs.py:1). adapter.py:372 then runner.py:3641 rehydrates any id. `resume_session` (db.py:3233-3245) never refuses. | Add a per-session advisory lock or lease held while resident. Raise SessionBusyElsewhere. | confirmed (downgraded: needs two front-ends on one DB) |
| GW-4 | Gateway | CLI `/fork` bypasses the fork primitive: full copy, no ledger, no child stubs, and LRU access without the lock | runner.py:3417-3557 uses `create_session` plus `clone_session_messages`, never `branch_session` or `_copy_ledger_prefix_in_conn`. LRU accessed at 3455-3456 without the lock. | Re-implement on `branch_session`. Lock the LRU access. Add a ledger-parity test. | confirmed |
| GW-5 | Gateway | `delete_project` repoints live agents before the durable delete, with no rollback when the DB write fails | host.py:1551 then 1553. Only DefaultProjectDeletionError and `deleted==False` are handled (update_session compensates at 1120-1126). | Repoint back on any exception, then re-raise. Add a test. | confirmed |
| GW-6 | Gateway | No tests for ingress, the turn runner, drain or pubsub, although docstrings cite them | tests/gateway and tests/pubsub are absent. The cited names appear nowhere. tests/session_host has 2 files. | Add test_ingress, pubsub registry, turn_runner and WakeDrain close-fence tests. | confirmed |
| GW-9 | Gateway | Admission runs a DB query while holding the process-wide `_agents_lock` | runner.py:1988-1994, then ingress.py:98, then db.py:5040 | Do the durable lookup outside the locks and re-check in memory. | confirmed |
| GW-10 | Gateway | `close_all` sets `_shutting_down`, but `get_or_create_agent` never checks it. Drain tasks are not awaited before shutdown. | runner.py:4612, 1141-1183. real_core.py:358-388. | Refuse rehydrate while shutting down. Cancel and await `_drain_tasks` in close. | confirmed (narrow window) |
| TL-4 | Tools | Project delete leaves the deleted partition's ProjectToolCache resident. Later flushes target the dead project id. Reparented rows can never be dedup hits. | db.py:1727-1736,1903,1914. cache.py:1360 (no remove API), 279-289, 694-731, 1440-1452. | Add `drop_partition(uid, pid)` called after the delete commits, and delete (not reparent) the cache rows. | confirmed |
| TL-5 | Tools | Drilling by key ignores authority, so authority isolation covers dedup only | cache.py:354-443 ("the key itself is the capability"). expand.py:357-380. analyze_code.yaml:36. | Thread the caller's authority into expand and miss on mismatch. | confirmed |
| TL-6 | Tools | Project-scoped tool manifests load only from `projects/default` for every project | registry.py:166-208, 662-667 | Key the registry or overlay by project, or drop the project root and document it. | confirmed |
| TL-7 | Tools | Write/Edit refuse paths that WritePolicy allows (skills roots), and `_write` runs mkdir before its escape check | fs_policy.py:116-145 vs write_tools.py:73-86,105-117 | Check containment before mkdir, and share the WritePolicy roots with the executor. | confirmed |
| TL-8 | Tools | Host-background lease machinery is dead (its only caller was the removed report pipeline), yet it is advertised to the model | host_background.py:194-301 has no callers. background_activity.py:88 merges an always-empty list. The list_background_activity YAML. | Delete the lease API and the merge. Reword the YAML. | confirmed |
| TL-9 | Tools | No tests for registry, index, inventory, tool_cache or builtins. Docstrings cite absent CI gates. | No tests/tools or tests/tool_cache. Cites test_tool_wiring, test_registries, authority tripwire, kernel_reach tripwire. `EXPECTED_TOOL_COUNT` is unasserted. | Port wiring, authority tripwire, determinism, confinement/timeout and partition tests. | confirmed |
| BT-3 | Science tools | `update_memory` truncates `memory.md` to 0 bytes on non-cp1252 text (Windows without UTF-8 mode) | sandbox.py:542,556 use no encoding and are not atomic. Reproduced: "β-catenin ↑" left 0 bytes. The handler catches OSError only. | Use UTF-8 and an atomic write. Catch ValueError. | confirmed (downgraded: file is never read back, BT-8) |
| BT-7 (+RR-1, CF-F9, CD-F3, TC-01) | Science tools | `mcp_servers/infra.py` is orphaned and broken: unauthenticated `exec()` served on 0.0.0.0, calls to nonexistent StateDB methods, a wrong `analyze_code` kwarg. It is the only reason uvicorn is a core dependency, and holds 4 of the 7 ruff errors. | infra.py:33-65 (exec), :109-110 (`max_depth`), :181,201 (`register_/list_pending_validations` missing), :213 `host="0.0.0.0"`. No importers. pyproject.toml:33-35. | Delete `scigent/mcp_servers/` and the uvicorn dependency. Keep `mcp`. | confirmed (verifiers rated it minor because nothing launches it; RR-1 and TC-01 rated it major) |
| BT-8 | Science tools | `update_memory` writes a session `memory.md` that nothing reads back, with a model-supplied, unvalidated `artifact_dir` | sandbox.py:537-597. Only the project L5 file is read (snapshot.py:170). scigent_host.yaml:41. | Withdraw it in favour of `memory`, or inject the dir server-side and read it in assembly. | confirmed |
| BT-9 | Science tools | The `run_script` manifest claims containment that does not exist (full env, cwd=session root, no write limit). The static_lint/data_discovery exports are dead. | run_script.yaml:9-11. script_supervisor.py:545-566. script_preflight.py:108-117. data_discovery.py:5-6,20. | Fix the wording. Scrub the child env. Set cwd to the output dir. Delete the dead lint exports. | confirmed (citations corrected) |
| BT-10 | Science tools | Web tools have no credential gate, and the SDK WebSearch/WebFetch fallback is denied | web/*.yaml. resolve.py:130-144. `DENIED_SDK_TOOLS`. | Add `requires_credentials: [TAVILY_API_KEY]`. Allow the SDK tools for retrieval when Tavily is absent. | confirmed |
| BT-11 | Science tools | Every startup and converter build reads the full weight files into memory to hash them (about 232 MB locally), and the converter sets the process-wide `HF_HUB_OFFLINE` | hf_model_download.py:46. Startup at real_core.py:126-128 and cli.py:430/489. _pdf.py:80-120 per-thread. | Hash in chunks. Cache a size/mtime/digest marker. Verify once per process. | confirmed (adj) |
| BT-12 | Science tools | The plotting stack the skills require is not a runtime dependency (matplotlib is dev-only, seaborn absent). In-process pyplot may pick QtAgg off the GUI thread. | pyproject.toml:102-105. build_bundle.py:89-111. analysis_authoring_contract.md:77. Only telemetry/figures.py forces Agg. | Add matplotlib/seaborn to the runtime deps. Force Agg in the sandbox seed. | confirmed |
| BT-13 | Science tools | PaperClip results send identical `output` and `raw_output` to the model (double tokens) | paperclip_transport.py:742-752 | Drop `raw_output`. | confirmed |
| BT-15 | Science tools | `run_python` figure filenames reuse indices after `clear_state` or a restart and overwrite earlier figures | sandbox.py:316,379 | Use a monotonic per-dir counter or a uuid. | confirmed (broader than stated) |
| BT-16 | Science tools | No tests guard bio_tools, novelty, datasets or documents. Cited tests are absent. | Only fanout_gate/test_dispatch_binding.py touches the area. Cites test_sandbox, test_tool_wiring, test_fuse_scope_guard, test_document_licenses and others. | Add an import smoke, wiring, sandbox and run_script platform-refusal tests. | confirmed |
| SK-6 | Skills | Rollback and apply leave skill_usage, the index and backups inconsistent. Apply proceeds when the snapshot failed. | curator_backup.py:219-299 (no state reset or reload). manage.py:171. curator.py:719-731. | Re-derive state from disk on rollback and reload the index. Abort apply when the snapshot fails. | confirmed |
| SK-7 | Skills | Skill index invalidation is in-process only, so CLI curator, rollback and archive changes go stale in a running app | index.py:616-739 | Stamp an mtime or DB generation freshness key and rescan on mismatch. | confirmed |
| SK-9 | Skills | `promote_skill` has no name validation or containment check, so a model-reachable write can escape the jail | manage.py:244-247. skill_promote via bio_tools/skills_runtime.py:201-209. | Apply the `_VALID_NAME` and `is_within_any` checks. Validate names in archive too. | confirmed |
| SK-10 | Skills | No tests for skills, curator, load_skill scope, prefetch or completion_cycle | Only prompt_assembly fakes. Cited TARA_v2 tests are absent. The reviewer gate wiring is partly covered. | Port test_load_skill_scope, test_curator*, test_exposure, test_prefetch and a completion_cycle test. | confirmed |
| SK-11 | Skills | No mutual exclusion between curator passes or schedule writes across processes. The run id has 1 s resolution. | curator_schedule.py:110-128. curator.py:584-586. | Use a per-project file lock around the pass and the state read-modify-write. Make the run id unique. | confirmed |
| SH-3 | Share | The identity pass is inert on desktop: emails and names are never masked because the caller is always `local` | export.py:530-544. real_core.py:162/1354. redact.py:311-339 returns `[]`. Probe: emails pass through. | Seed identities from git config, `getuser()` and the account email. Optionally mask the generic email shape. | confirmed (downgraded) |
| SH-4 | Share | Tool results pair to calls by position, so a withheld result shifts outputs onto the wrong call | render.py:1005-1049. snapshot.py:394-401. Reproduced with `share_pair.py`. Only reachable with `include_tool_results=True`. | Carry a pairing key, or emit a placeholder. | confirmed |
| SH-5 | Share | Tool title and icon tables are dead TARA web ports that match no scigent tool | render.py:250-290, 1221-1278 (`sys_os_*`) vs Read/Write/Edit/Bash/Glob/Grep | Replace with the scigent vocabulary from one shared helper. Add a test. | confirmed |
| SH-6 | Share | The export's "(N folded)" count diverges from the canonical ledger renderer (a second authored copy) | render.py:1563-1574 vs session_ledger.py:823-840 | Share one `fold_descendant_count` helper. | confirmed |
| SH-7 | Share | Redaction, pseudonym and render unit tests were not ported. Docstrings cite the missing files. | tests/share has 2 files. redact.py:636. identity_map.py:54. | Port the 4 v2 modules and add Windows cases. | confirmed |
| SH-8 | Share | Hosted-link, route, preview-dialog and personal-name leftovers in contracts and docstrings. `SnapshotPin.frozen_at` is unread. | contract.py:128,318,387-396,416-417. db.py:146-156,8299-8345,8519-8540. snapshot.py:21,441. render.py:1066,1401,1426,1612 (names a developer). | Rewrite for the desktop-only ephemeral export. Remove the name. Use or drop `frozen_at`. | confirmed |
| TE-1 | Telemetry | Each child router builds its own TelemetryLogger. Loggers created in the same second share one trace file. None is closed. Atexit runs once per instance. | logger.py:255-278,630. router.py:310-318. spawn.py:4104 and bg_review.py:929 build children without `router=`. | Use a process-wide logger, or pass the parent router. Add a unique stamp and one WeakSet atexit. | confirmed (downgraded: opt-in) |
| TE-2 | Telemetry | TelemetryLogger construction is unguarded, so a bad log path crashes every ModelRouter | router.py:310-318 vs the guarded sinks at :332-427 | Wrap it and degrade to None. | confirmed |
| TE-3 | Telemetry | The identity denylist omits `LINEAR_API_KEY` and `SCIGENT_DEEPSEEK_API_KEY`, which the harness holds. This also affects the share export. | identity.py:182-203 vs config.py:995,1006. router.py:476-492. share/export.py:376. | Add both. Derive the list from every `*_key_env` field. Add a coverage test. | confirmed |
| TE-4 | Telemetry | No in-repo tests for redaction, the identity denylist, the logger or the sinks | Only tests/share touches them. The v2 suites were not ported. datadog_sink.py:63 cites an absent test. | Port the redact, identity, sink and cleartext-guard tests. | confirmed |
| TE-5 | Telemetry | The doctor's `telemetry_delivery` check always reports clean because it reads an in-process singleton in a separate process | delivery.py:111. onboarding.py:1672-1705. cli.py:1302. | Persist the snapshot from the host, or relabel or remove the check. | confirmed |
| TE-6 | Telemetry | `telemetry/events.py` has no callers and bypasses redaction | events.py:1-22,62,72,79 | Delete it. | confirmed |
| CF-6 | Config | The two `.env` loaders disagree on blank-value precedence, so the blank-password incident recurs in worktrees | onboarding.py:189-195 (blank-aware) vs :1920 (setdefault) | Use one blank-aware merge helper. Add a test. | confirmed |
| CF-7 | Config | `scigent init` stores long-lived keys in the agent-writable `.env`. The chmod 600 is racy on POSIX and a no-op on Windows. The CLI never reads the launcher's keychain. | onboarding.py:150-151. secrets_store.py:8-12. resolve.py is env-only. | Create the file with `os.open(..., 0o600)`. Fall back to keyring in resolve.py. Stop writing keys into `.env`. | confirmed |
| CF-8 | Config | SecretStore loses keys saved during a transient keychain failure | secrets_store.py:83-95,104-119 | In `load()`, merge file values for keys the keychain lacks, or migrate them. | confirmed |
| CF-10 | Config | Packaging drift: non-editable wheels cannot migrate (alembic sits outside the package), the sdist includes missing `examples/**` and `README.md`, and torch is forced into core through `scigent[document]` | pyproject. db.py:605-622. | Move alembic into the package or force-include it. Fix the sdist. Make `document` opt-in and request it in the bundle and scripts. | confirmed |
| CF-11 | Config | `scigent sessions` boots a full gateway to list this new process's always-empty LRU | cli.py:1204-1239 | Remove it, or make it a DB read of active sessions. | confirmed |
| CF-12 | Config | No tests for config, credentials, onboarding, the CLI, the registry or livetest. The cited denylist provenance test was not ported. | test_smoke_imports omits scigent.cli, onboarding and livetest. onboarding.py:80 cites an absent test. Two onboarding helpers are imported in an integration test. | Port the provenance test. Extend the smoke imports. Add env-merge, permissions, Windows bootstrap and postmaster tests. | confirmed |
| RR-6 | Residue | A web-era heartbeat loop publishes `response.heartbeat` every 15 s per turn with no consumer. `session.heartbeat` has no emitter, but comments claim it keeps the socket warm. | host.py:95-99,479-510. wire.py:678 drops both. frames.py:50-58. | Remove the pump and constants, or justify them with a Qt watchdog. | xc |
| RR-8 | Residue | Dead symbols from the memo and web removals: `add_user_ledger_node` (documented as the live path but unused), `get_ledger_active_total`, `response_id_for`, the `awaiting_late_return` status with no writer | db.py:9251,9238,174,862-898,3263-3306. child_stream.py:198. spawn.py:73. runner.py:209,2170-2182. RealCore uses `add_ledger_node` (real_core.py:1291). | Delete them. Drop the status with a CHECK migration. | xc (overlaps confirmed DL-10/KR-7) |
| CD-4 | Contract | `list_runtime_profiles` offers profiles that can never be applied on the default backend. Every set call fails. | host.py:161-166,1247-1252. agent.py:2548. RealCore.list_runtime_profiles does not filter on `editable`. | Return `[]` when not editable (RealCore and FakeCore). Document it on CoreFacade. | xc |
| CD-5 | Contract | `scigent info` prints `SCIGENT_DATABASE_URL` verbatim, including an embedded password | cli.py:1248. config.py:1641-1643. | `make_url(...).render_as_string(hide_password=True)` | xc |
| CD-6 | Contract | The Gateway protocol has drifted from ScigentGateway: `interrupt(force=)` and `run_turn(rails=)` are missing, and the result types differ | gateway/contract.py vs runner.py (callers at 4422,4466) | Align the protocol. Add a signature-parity test. | xc |
| CD-7 | Contract | `scigent livetest run` cannot import on Windows (top-level fcntl/pty/termios) | livetest/runner.py:15-24. cli.py:1346. | Lazy-import them, or refuse clearly on win32. | xc |
| TC-5 | Test/config | Large main-path modules have no referencing test (cli, fuse_scope, compression, extension_guard, bg_review, completion_cycle, script_supervisor, telemetry.logger, session_host.turns/activity, share.redact, telemetry.redact, content_guard, tool_cache, providers deepseek/openai/anthropic) | Static scan of tests/ | Prioritise the redaction modules, session_host turns/activity and render_ledger_block. Decide whether to keep the out-of-scope packages. | xc |
| TC-6 | Test/config | Stale conditional skips that can no longer fire would turn regressions into skips | test_ledger_refs.py:133-136. test_session_ledger.py:487-490,529,537. test_ledger_tool_scope.py:49. | Remove the guards so the tests fail on regression. | xc |
| TC-7 | Test/config | The dev extra pins tooling for test gates that are not in the tree (licence gate, sandbox, Datadog/OTel sink tests, pre-commit) | pyproject [dev] comments. The named test files are absent. | Port the gates, or drop the deps and reword. | xc |
| TC-8 | Test/config | Vendored Docling imports packages no extra declares (requests, tqdm, pydantic_settings, docling_parse, onnxruntime). botocore is reached only through dev. | external/docling/utils/utils.py:6. datamodel/settings.py:8. credentials/_boto.py. | Declare them in the docling extra. Lazy-load or delete the ONNX engine. Add an `aws` extra. | xc |
| TC-9 | Test/config | Over 30 tracked text files are committed with CRLF (including db.py, ledger.yaml, brainstorm.md and golden index.json). There is no `* text=auto eol=lf`. | `git ls-files --eol` shows 39 i/crlf. .gitattributes. | Add `* text=auto eol=lf` and renormalise in a dedicated commit. | xc |
| TC-10 | Test/config | Python version assumptions disagree: requires >=3.12, ruff targets py310, install.sh accepts 3.10, build_windows says >=3.11. The core suite has never run on the bundled 3.12. | pyproject. scripts/install.sh:4,22. packaging/windows/build_windows.ps1:9. | Align everything on 3.12 and run the core suite on 3.12 in CI. | xc |
| TC-11 | Test/config | 36 identical expected CanUseToolShadowedWarning lines are unfiltered, and nothing asserts the shadowed set stays read-only | core_full.log. claude_code.py:84-93,192. | Add a targeted filterwarnings entry plus a unit test that allowed_tools is a subset of READ_BUILTINS. Turn other warnings into errors. | xc |

### 3.4 Nit

| ID | Subsystem | Title | Evidence | Fix | Verdict |
|---|---|---|---|---|---|
| ST-5 | State | Pre-release data-dropping revisions destroy rows silently with no emptiness check | 5b8e:37-38, 8a6c:80-104, d1e5 (irreversible downgrades) | Log or refuse when the row count is above 0 | confirmed (downgraded) |
| ST-9 (+RR-11) | State | TARA and model-vocabulary hard-coding: `TARASessions` artifacts root, `entity_drug/gene/cell_line` columns, DB CHECK pinning 4 model ids | config.py:73-78. initial_schema 287-288,739-750. models.py:220-232. | Rename with fallback. Move model validation to runtime. Use generic entity tags. | confirmed |
| ST-10 | State | Dead or misleading state leftovers: `get_state_db` ignores its config, the pgvector degrade path is unreachable, freeze_share_pin docstrings mention links, dead `worktree reap` body, `__init__` says "CLI/Web" | db.py:9582,561-578,8299. initial_schema:41. cli.py:248-270. | Clean up | confirmed |
| KR-12 | Kernel | The ledger recorder resolves the workspace through an env-derived config and runs mkdir as a side effect | kernel/session_ledger.py:279-283 vs agent.py:1560 | Pass the agent config. Use a read-only resolve. | confirmed |
| KR-13 | Kernel | The FUSE scope guard is Databricks `/dbfs`-specific and ignores Windows drive roots | fuse_scope.py:91,130 | Make it config-driven. Treat drive roots as roots. | confirmed |
| MD-11 | Model | The provider claims it never imports the kernel but lazily imports `scigent.kernel` (a layering cycle) | claude_code.py:113-115,1118,1689,1744,1976-1979 | Move `content_guard.envelope` to a kernel-free module. Add an import-graph test. | confirmed (downgraded) |
| MD-12 | Model | The router role table and docstring carry removed roles and stale models (belief, synth "report", classifier "Sonnet 4.6", brief/web comment) | router.py:15-19,245,269. config.py:769,1093. | Drop `belief` and fix the text | confirmed |
| MD-13 | Model | `capacity_manager=False` from the router is not forwarded, so the permit falls back to the env | router.py:1027-1028. claude_code.py:2295-2296. | Always pass the bool, or pass the config | confirmed |
| RT-11 | Runtime | Waiter notify can raise under the semaphore lock if the waiter's loop is closed, leaking the grant | capacity.py:575-577,630 | Wrap notify and undo the grant on failure | confirmed (downgraded: teardown only) |
| RT-13 | Runtime | DB engine construction builds the global capacity singleton and sizes the pool from CLI caps | engine.py:98-108. capacity.py:369. | Use a DB-specific pool knob. Drop the import. | confirmed |
| RT-14 | Runtime | Sustained red still kills the newest fan-out (no park). The ThrottleMode picker is never injected. | fanout.py:2163-2172. contracts.py:297-300. real_core.py:980-1006. | Document it, or hide or label the picker until C lands | confirmed |
| DL-8 | Delegation | `launch_campaign` is missing from `_NO_CHILD_TOOLS` although docs say it is excluded | spawn.py:124,189. schedulers/__init__.py:5-6. | Add it, or refuse at depth above 0 | confirmed (downgraded) |
| DL-10 | Delegation | Residual dead branches: the `late` completion timing, `awaiting_late_return`, `governing_brief_*` exit reasons, the empty `_HOST_ONLY_TOOLS` seam, the unused `adhoc_allowlist` parameter, an orphan memo_return pyc | child_events.py:67. spawn.py:73,131-135,4732,4970. query.py:31-34,772-777. | Delete or confine them. Clean `__pycache__`. | confirmed |
| DL-11 (+RR-9) | Delegation | Model-facing text points at a nonexistent `/campaign` slash command from an unreachable intent branch. The hard-coded "depth 3" hint and a wrong default-backend comment. | agent.py:2874,7025-7040. intent.py:10,97-102. spawn.py:833. | Narrow IntentLabel. Delete the branch. Format the hint from config. | confirmed |
| DL-12 | Delegation | stop_registry latches grow without bound | stop_registry.py:66-80 | Expire them on delivered terminal | confirmed |
| GW-7 (+RR-7) | Gateway | Stale or contradictory docstrings: "MVP / Plan 04", the repoint_project caller list (says the DELETE caller left with web while host.py:1551 calls it), the `workflow` WakeRail, "brief-bearing" fork wording, web/SSE/omnigent/sse.ts contracts across runner, frames, agent, activity, db and child_sessions | runner.py:1-5,1690-1760,3341-3373. events.py:5,52. frames.py:43-622. | Rewrite against the real callers (SessionHost, RealCore, wire.py). Fix the repoint caller list first. Drop `workflow` from WakeRail. | confirmed (verifier rated nit; RR-7 rated minor) |
| GW-8 | Gateway | HTTP-era surface nothing reaches: `list_items(around=)`, `Gateway.snapshot`, `GatewaySnapshot`, `session_exists`, unused contract fields, RemoteGateway docs | host.py:220-283,1183-1202. real_core.py:818-824. contract.py:4-6,146-147,336-369. | Trim | confirmed |
| GW-11 | Gateway | Per-session lock, ingress and lifecycle registries never prune. `switch_session` is annotated `-> None` but returns the agent. | runner.py:1906-1916,1979,3641-3680. contract.py:254. | Prune on close/evict. Fix the annotation. | confirmed |
| TL-10 | Tools | `DrillHistory.forget_session` is never called despite its docstring | drill_history.py:211-213 | Call it on close, or reword | confirmed |
| TL-11 | Tools | Stale web and TARA references in the tools surface. The model-facing launch_campaign YAML promises a "campaign report" and uses KRAS/MEKi examples. Brief and memo pyc files remain. | background_activity.py:7,23. launch_campaign.yaml:20. tools/__pycache__. | Reword and clean | confirmed (partially overreached) |
| BT-14 | Science tools | The documents package imports docx/bs4 eagerly, which kills PDF too. OPTIONAL_DEPS lacks them. | documents/__init__.py:47-48. registry.py:64-87. | Lazy-import per format. Extend OPTIONAL_DEPS. | confirmed (downgraded) |
| BT-17 | Science tools | Dead scaffolding: the mcp_clients circuit breaker, the vendored ct sandbox, the empty datasets catalog, `/tmp` and staging read roots | circuit_breaker.py. external/ct/agent/sandbox.py. access_contracts.yaml. sandbox.py:203-219. | Delete. Use `tempfile.gettempdir()`. | confirmed |
| SK-12 | Skills | Report-pipeline leftovers in review: `report_reviewer` reachable only as a default, the "exit gate" docstrings, `idle_notify` "web's rail", a hard-coded DESeq2 block. (REPORT_SCHEMA is not dead: `COMPLETION_REPORT_SCHEMA` deep-copies it.) | registry.py:161. completion_cycle.py:21-24,148,181-189. review/__init__.py:3-11. idle_notify.py:1. | Generic default rubric. Move the DESeq2 block into its rubric. Fix the docstrings. | confirmed (adj: partly refuted) |
| SK-14 | Skills | `scigent skills list` is pinned to local/default and hides drafts. No CLI promote. Stale "Plan 07" text. | cli.py:618-622. index.py:442. | Add `-p`, `--drafts` and a promote command | confirmed |
| SH-9 | Share | `RedactionReport.notes` are documented as logged but are discarded | contract.py:160,166. real_core.py:1364-1366. share_export.py:118-119. | Log the notes at INFO | confirmed |
| TE-7 | Telemetry | The identity denylist and fingerprint still reference the removed IBM RXN key | identity.py:199-203. router.py:484. org_config.py:69. | Remove | confirmed |
| TE-8 | Telemetry | Owner-only chmod on telemetry files does nothing on Windows | logger.py:259-269 | Document it, or set a DACL when verbose | confirmed |
| CF-13 | Config | Web-era rationale in the platform registry and CLI adapter. Top-level heavy imports make `import scigent.cli` take about 20 s. | registry.py:3,52,67. adapter.py:69,361,422. cli.py:25-35. | Reword. Lazy-import in commands. | confirmed (timing not re-measured) |
| CF-14 | Config | Remaining org and TARA leftovers: the tahoebio docling git pin, bio entity columns in the findings CLI, "SCIGENT v2" branding and `.scigent_v2` home, the RunAI `EMPTY` deepseek key, the unreferenced `credentials/vault.py` stub. (NetBird and dev RDS are covered in MD-6.) | pyproject:72. cli.py:877,911. worktree.py:61. resolve.py:107-127. | Move to optional org config. Delete vault.py. | confirmed |
| CF-15 | Config | Migrations run twice on every desktop boot | launcher core.py migrate. config.py:1702-1706. db.py:546-547. | Set `SCIGENT_DB_MIGRATE_ON_INIT=0` in `child_env` | confirmed |
| RR-12 | Residue | Design-history markdown about the removed web platform ships inside the wheel and is cited as a contract | state/LEDGER_ONLY.md, SESSION_LEDGER.md, delegation/WAVE2_INTERFACES.md. Cited at suspension.py:24 and db.py:3273. | Move to `docs/history/`. Re-point the citations at code or tests. | xc |
| RR-13 | Residue | A test fixture still clears the removed `SCIGENT_FANOUT_MEMO` | tests/spawn_fanout/test_spawn_fanout.py:81 | Drop it | xc |
| RR-14 | Residue | The initial migration creates about 14 memo/brief/report/share tables that the next revisions drop | 3f9d2c7a1e60 (118 memo, 22 research_brief, 18 session_shares mentions) | Optional pre-release squash, only if no dev DBs must be kept | xc |
| CD-8 | Contract | plan_usage is fed only from in-turn messages. Rate-limit events from the idle reader or foreign segments are dropped. | worker_process.py ~1369, ~1530-1565. claude_code.py:1481-1489. | Record in `_bg_read` and the foreign branch | xc |
| CD-9 | Contract | The project-call refusal for a caller with no user row says "That project no longer exists." | host.py ~1453-1458 | Reuse the create_project message | xc |
| TC-12 | Test/config | Remaining ruff findings in scope: 3 I001 (otel_sink.py:63, two tests), plus 4 in infra.py | `ruff check .` | `ruff --fix`, and delete infra.py | xc |
| TC-13 | Test/config | Packaging and config leftovers: an empty shared-data table, alembic `set_main_option` called twice, a stale compose comment | pyproject. db.py:606-622. docker-compose.local.yml:23. | Clean up | xc |

### 3.5 Refuted and dropped

- **KR-10** (prompt assembly calls the agents-registry singleton without config). Refuted: `ScigentAgent.__init__` already initialises the singleton first, so the call order has no effect.
- **DL-1** (an ad-hoc child gets all builtins regardless of `tool_allowlist`). Refuted as a contract violation: `delegate_task.yaml:15-20` and spawn.py:3508-3527 document that ad-hoc builtins come from the child's own profile (SOFT-2400 matrix). A least-privilege redesign is a valid design question but not a defect.
- **SK-F13** (skill failure-rate flagging is always 0 with the default config). Refuted: the Layer-1 soul gate sets `gate_red` without the reviewer (gates.py:1357-1371).
- **CF-F1** (the desktop core never loads `<SCIGENT_HOME>/.env`). Refuted: `scigent/__init__.py:107-114` autoloads on any `import scigent`, after the launcher's `enter_core_env`.
- Partial corrections already folded into the rows above: SK-12 (REPORT_SCHEMA is live), RT-7 (`observed_at` is exposed), TL-11 (some citations were intentional history), DL-9 (scope resolution partly tested; the allowlist absence is acknowledged in the docs).

---

## 4. Removal residue

The planned removals (web/browser platform, share links, research brief/memo/report/story pipelines, `session_shares`) left no broken contracts. What remains is listed below, by classification.

| Item | Classification | Where | Finding |
|---|---|---|---|
| Orphaned infra MCP server; uvicorn dependency | dead code + unused dependency (dangerous if run) | scigent/mcp_servers/infra.py, pyproject | BT-7 |
| NetBird bring-up, Tahoe dev RDS, DeepSeek Tahoe URL | still-reachable path | net/netbird.py, onboarding.py, config.py:523 | MD-6 |
| Linear "Tarabot Feedback" defaults | still-reachable path | config.py:383-406, linear.py, linear_file_issue.yaml, report_issue.md | TL-3 |
| Tahoe host identity, soul methodology, Tahoe skills and personas, missing reference cards | still-reachable runtime prompt code | prompts/scigent_host.system_prompt.md, soul.md, skills/_bundled/*, agents/_bundled/prompts/* | KR-3, DL-6 |
| Comp-bio `soul_check` patterns | still-reachable gate | kernel/gates.py | KR-2 |
| "Authoritative brief" L9 line and regex | misleading text + live gate | programmatic_checks.md, prompt_assembly.py, gates.py | KR-7 |
| `BriefRuntimeContext` naming, `_is_brief_context_host`, `_MAX_ANSWER_BLOCK_CHARS` | dead / misleading names | kernel/suspension.py, agent.py | KR-7 |
| `capture_stored_read` and the stored_read ledger branch | dead code | reasoning/capture.py, kernel/session_ledger.py | KR-3 |
| `/dbfs` FUSE guard, data_discovery, static_lint cluster exports | dead Databricks residue | kernel/fuse_scope.py, bio_tools/code/* | KR-13, BT-9 |
| `report_reviewer` default rubric, report "exit gate" docstrings, DESeq2 block | still-reachable / misleading | registry.py:161, review/* | DL-6, SK-12 |
| Host-background lease API | dead code (advertised to the model) | tools/host_background.py | TL-8 |
| Heartbeat pump and frames | dead code (still executing) | session_host/host.py, frames.py | RR-6 |
| HTTP-era SessionHost/Gateway surface, RemoteGateway docs | unreachable surface | session_host/host.py, gateway/contract.py | GW-8 |
| Web/SSE/omnigent/route comments; wrong repoint_project caller list; `workflow` WakeRail | misleading text | runner.py, frames.py, activity.py, db.py, child_sessions.py, events.py | GW-7 |
| Share hosted-link/route/preview docstrings; TARA web tool-title tables; developer name | misleading text / dead tables | share/*.py, db.py | SH-5, SH-8 |
| `add_user_ledger_node`, `get_ledger_active_total`, `response_id_for`, `awaiting_late_return` | dead code | db.py, child_stream.py, spawn.py, runner.py | RR-8, DL-10 |
| `late` completion timing, `governing_brief_*` exit reasons, `adhoc_allowlist` parameter | dead branches | child_events.py, query.py, capability_policy.py | DL-10 |
| `campaign` intent and the `/campaign` hint | dead code + misleading text | kernel/intent.py, agent.py:7025 | DL-11 |
| Router `belief` role, `synth` "report generation" | dead role / misleading text | model/router.py | MD-12 |
| `telemetry/events.py`; IBM RXN key | dead code / leftover credential | telemetry/* | TE-6, TE-7 |
| mcp_clients circuit breaker, vendored ct sandbox, empty datasets catalog | dead scaffolding | bio_tools/mcp_clients, external/ct, datasets | BT-17 |
| pgvector-absent degrade path, `get_state_db(config)`, dead `worktree reap` body | dead code | state/db.py, cli.py | ST-10 |
| `TARASessions` default dir; bio entity columns; 4-model CHECK | TARA naming on a reachable path | config.py, initial_schema, models.py, cli.py | ST-9, CF-14 |
| Web-platform rationale in the platform registry and CLI adapter | misleading text | platforms/registry.py, platforms/cli/adapter.py | CF-13 |
| References to a deleted `ci.yml` | misleading text | onboarding.py, docker-compose.local.yml, pyproject | TC-3 |
| In-package design-history markdown | misleading "contracts" | state/LEDGER_ONLY.md, SESSION_LEDGER.md, delegation/WAVE2_INTERFACES.md | RR-12 |
| `SCIGENT_FANOUT_MEMO` in a test fixture; brief/memo `.pyc` in `__pycache__` | dead test code / build litter | tests/spawn_fanout, tools/__pycache__, delegation/__pycache__ | RR-13, TL-11, DL-10 |
| Initial migration creates tables that later revisions drop | dead schema history | alembic/versions/3f9d2c7a1e60 | RR-14 |

Verified clean:
- No StateDB SQL, ORM column or CLI command touches `session_shares`, `research_brief*`, `research_memo*`, story/report receipts, `session_artifacts`, `auto_mode` or brief pins.
- `scigent --help` has no web, share or memo commands.
- The tool registry has no brief, memo, ask_user, report or share tools.
- The launcher, build_bundle and Dockerfile keep only intentional browser-UI guards.
- `tests/state/test_drop_session_shares_migration.py` and `tests/test_smoke_imports.py` passed (19 tests).

---

## 5. Contract drift

**Drift found:**

| Contract | Drift | Finding |
|---|---|---|
| Migration chain vs Postgres | The ledger_only drop order is invalid on Postgres. The test pins the broken order. | ST-1 |
| Gateway protocol vs ScigentGateway | `interrupt(force=)` and `run_turn(rails=)` are missing; the result type names differ | CD-6 |
| CoreFacade runtime profiles vs SessionHost refusal | Profiles are offered on a backend where every set is refused | CD-4 |
| `switch_session` annotation | `-> None`, but it returns the agent | GW-11 |
| SessionHost vs CLI project delete | The CLI skips the lifecycle locks, quiescence and repoint | ST-6 |
| Gateway `repoint_project` docstring vs callers | Says one caller; there are two (update_session MOVE and delete_project) | GW-7 |
| ToolGate WritePolicy vs the Write/Edit executor | Different root sets; mkdir happens before the check | TL-7 |
| `run_script` and `update_memory` manifests vs behaviour | Claimed confinement and persistence do not exist | BT-8, BT-9 |
| `inject_project_context` tools vs the MCP seam | Advertised on the default backend, but always refused there | BT-1 |
| Persona `backend:` field | Declared (scout), never read | BT-1 |
| `linear_file_issue` credentials metadata vs gating | `requires_credentials` without `scope_gate_credentials`, so it is advertised without a key | TL-3 |
| Capacity docstring/doctor vs off-mode behaviour | Static caps are claimed but not enforced; the fan-out default disagrees | RT-6 |
| AIMD docstring ("A or B stream") vs callers | B only | RT-10 |
| `worker_env` OTEL comment vs SDK env merge | The comment is false under the merge | MD-3 |
| Provider "never imports the kernel" | It does, lazily | MD-11 |
| `plan_usage` producers | Only in-turn one-shot and live messages; fan-out and idle readers drop events | RT-7, CD-8 |
| `RedactionReport.notes` "logged" | Discarded | SH-9 |
| Share "(N folded)" vs `session_ledger.folded_count` | Different counting rule | SH-6 |
| Python version contracts | requires >=3.12 vs ruff py310 vs install.sh 3.10 | TC-10 |
| SDK floor `>=0.1.0` vs APIs used | APIs need roughly 0.2.x | MD-7, TC-2 |
| Wheel layout vs `StateDB._alembic_config` | alembic sits outside the package | CF-10 |
| Docstrings citing tests | About 30 cited test files do not exist in this tree (state, kernel, tools, bio_tools, skills, share, telemetry, gateway, pubsub, CLI) | ST-8, KR-6, TL-9, BT-16, SK-10, SH-7, TE-4, GW-6, CF-12 |

**Verified consistent:**
- The alembic chain is linear with a single head `d1e5a7c9b2f4`, matching `alembic/HEAD` and the test pins.
- The offline render of `upgrade head` matches `Base.metadata` for every live table, column, nullability, server default and named CHECK. The only differences are the hand-managed `search_tsv`, `embedding_vec` and `project_id` columns.
- Ledger kind, status and source enums agree across session_ledger.py, models.py, the migrations and qt/contracts.py.
- `ledger.yaml` agrees with `ledger_tools.py` and `session_ledger`.
- CoreFacade, RealCore and FakeCore have no missing methods and no signature differences. Every SessionHost method RealCore calls exists with compatible arguments, including project CRUD against StateDB and the gateway locks.
- Event constants in `session_host/frames.py` and `qt/core/wire.py` are identical. Capacity `gauges()`/`snapshot()` keys and `plan_usage` keys match their Qt readers.
- The `delegate_task` builtin contract matches its documentation (DL-1 refuted). The launcher home `.env` is loaded by the core (CF-F1 refuted).
- 41 bundled tool YAMLs resolve to real callables. `scigent tools inventory` reports fs/registry/expected = 41.
- The platform internal tools list is derived from `INTERNAL_EXEMPT`.

---

## 6. Test, config and dependency health

**Suite status.** The last full core run (non-Qt) gave 735 passed, 12 skipped and 36 warnings. Targeted runs during this audit:
- ledger_refs, ledger_tool_scope, session_ledger and golden_prompts: 82 passed, 9 skipped.
- project CRUD, plan_usage and migration pins: 34 passed.
- drop_session_shares migration and smoke imports: 19 passed.
- the 19 plan_usage parse tests passed.

**Skips.**
- 9 are golden-prompt digest drift, so prompt assembly is effectively unguarded (TC-4).
- 3 are POSIX-only proc_tree tests, which is legitimate on Windows.
- Several conditional skips can no longer fire and would mask regressions (TC-6).

**Warnings.** All 36 are the expected CanUseToolShadowedWarning, unfiltered (TC-11).

**Coverage skew.**
- About 44 Qt test files exist, plus the launcher tests.
- There are zero dedicated tests for tools, tool_cache, skills, memory, review, reasoning, telemetry, bio_tools, novelty, datasets, documents, cli, config, credentials and onboarding.
- tests/session_host has 2 files. tests/gateway and tests/pubsub do not exist.
- Test directories are named after porting work items (wave, fanout, host_persistent) rather than subsystems.
- `test_smoke_imports.py` omits scigent.cli, onboarding, livetest and every bio_tools module.
- No test executes a migration against Postgres, and none runs a metadata diff (ST-1, ST-8).

**CI.** There is no core-suite or ruff job. The only workflows are the three packaging builds and the Qt UI job. Several comments and markers still cite the deleted `ci.yml` (TC-3).

**Lint.** `ruff check .` reports 7 fixable findings in scope, 4 of them in infra.py (TC-12). Ruff targets py310 against a >=3.12 requirement (TC-10).

**Dependencies.**
- There is no lockfile (TC-2). The SDK floor is too low (MD-7).
- uvicorn is kept only for the dead infra.py (BT-7).
- torch is forced into core through `scigent[document]` (CF-10).
- matplotlib and seaborn are required by skills but are not runtime deps (BT-12).
- Vendored Docling imports undeclared packages (TC-8).
- The dev extra pins tooling for unported gates (TC-7).
- The sdist lists missing paths (CF-10, TC-13).

**Line endings.** 39 tracked text files are CRLF, including model-facing markdown and YAML. There is no LF default in .gitattributes (TC-9).

**Config hygiene.**
- The two `.env` loaders disagree on blank-value precedence (CF-6).
- The CWD `.env` autoload is untrusted (CF-2).
- chmod 600 is a no-op on Windows (ST-2, CF-7, TE-8).
- The CLI and the desktop use different homes, databases and secret stores (CF-7).
- Migrations run twice on desktop boot (CF-15).
- `scigent info` leaks the DB URL password (CD-5).

---

## 7. Recommended work plan

The batches are sequential. Within a batch, lanes touch disjoint files and can run in parallel. Files edited by a lane are listed after the item IDs. A file appears in at most one lane per batch.

### Batch 1: unblock and close security holes

| Lane | Items | Files |
|---|---|---|
| A: migrations | ST-1, ST-3, ST-8 (offline parity test), PG-gated upgrade test | `alembic/versions/2026_12_22_1800-8a6c0e2f4b91_ledger_only.py`, `alembic/env.py`, `tests/state/test_ledger_only_migration.py`, new `tests/state/test_migration_parity.py` |
| B: one-shot interrupt | MD-1, MD-8, MD-13, RT-10 | `scigent/model/providers/claude_code.py`, new `tests/provider/test_oneshot_interrupt.py` |
| C: worker env | MD-3, MD-4 | `scigent/model/providers/worker_env.py`, new `tests/provider/test_worker_env.py` |
| D: shell and file gates | KR-5, TL-1, TL-2, TL-7 | `scigent/kernel/command_policy.py`, `scigent/kernel/fs_policy.py`, `scigent/tools/builtins/read_tools.py`, `scigent/tools/builtins/write_tools.py`, new `tests/tools/test_builtins_policy.py` |
| E: ingress and turn runner | GW-1, GW-2, GW-5, GW-9, GW-10 | `scigent/gateway/ingress.py`, `scigent/session_host/host.py`, `scigent/gateway/runner.py`, new `tests/gateway/test_ingress.py` |
| F: compaction | KR-1, KR-8 | `scigent/kernel/compression.py`, `scigent/kernel/ledger_refs.py`, new `tests/kernel/test_compress_middle_pairs.py` |
| G: worktree secrets | ST-2, ST-4, ST-7 | `.gitignore`, `scigent/worktree.py` |
| H: onboarding and env loading | CF-2, CF-3, CF-6, CF-7, MD-6 (netbird, dev RDS) | `scigent/onboarding.py`, delete `scigent/net/` |
| I: launcher | CF-4, CF-8, CF-15 | `packaging/launcher/scigent_launcher/postgres.py`, `secrets_store.py`, `core.py`, `packaging/launcher/tests/*` |
| J: deps and CI | TC-2, TC-3, BT-7, TC-12 (infra part), TC-10 | `pyproject.toml`, new `uv.lock`, new `.github/workflows/ci.yml`, delete `scigent/mcp_servers/`, `scripts/install.sh` |

### Batch 2: correctness on main paths

| Lane | Items | Files |
|---|---|---|
| A: StateDB | DL-3 and DL-4 (CAS on outcome and finalize), MD-2 (generation-lease query), DL-7 (outbox on reconcile), ST-6 (shared project-dir merge helper), RR-8, ST-10 | `scigent/state/db.py`, `tests/state/*` |
| B: worker processes | MD-2 (use the query), MD-7, MD-9, MD-5 | `scigent/model/providers/worker_process.py`, `scigent/model/providers/proc_tree.py` (plus a breakaway launch helper consumed later by Qt) |
| C: capacity and fan-out | RT-1, RT-2, RT-3, RT-4, RT-6, RT-8, RT-9, RT-11, RT-12 | `scigent/runtime/capacity.py`, `scigent/delegation/fanout.py`, `tests/capacity/*` |
| D: spawn and campaigns | DL-3 (reap path), DL-4 (loop), DL-5, RT-5, KR-4, DL-8, DL-11 (hint) | `scigent/delegation/spawn.py`, `scigent/delegation/stop_registry.py`, `scigent/inflight_runs.py`, `scigent/schedulers/api.py` |
| E: prompts and gates | KR-2, KR-3, KR-6, KR-7, KR-9, DL-6, SK-12, TL-3 (wording) | `scigent/prompts/**`, `scigent/soul.md`, `scigent/skills/_bundled/**`, `scigent/agents/_bundled/**`, `scigent/agents/registry.py`, `scigent/kernel/gates.py`, `scigent/kernel/prompt_assembly.py`, `scigent/tools/_bundled/linear_file_issue.yaml`, new `tests/prompt_dup_allowlist.txt` and structural reference test |
| F: kernel agent and curator | SK-3, SK-4, SK-5, SK-6, SK-9, SK-11, KR-7 (agent.py symbols), DL-11 (intent), KR-12 | `scigent/kernel/agent.py`, `scigent/kernel/bg_review.py`, `scigent/kernel/intent.py`, `scigent/kernel/session_ledger.py`, `scigent/skills/curator*.py`, `scigent/skills/manage.py`, `scigent/skills/index.py` |
| G: config, registry and tool manifests | TL-3 (defaults and gating), MD-6 (deepseek default), ST-9, BT-10, TL-6, BT-14, BT-4 (unhook), TE-3 (key env list) | `scigent/config.py`, `scigent/tools/registry.py`, `scigent/tools/_bundled/web/*.yaml`, `scigent/bio_tools/linear.py`, `scigent/model/providers/deepseek.py` |
| H: share | SH-1 through SH-9 | `scigent/share/**`, `scripts/verify_share_export.py`, `tests/share/*` |
| I: telemetry and router | TE-1, TE-2, TE-3 (identity), TE-5, TE-6, TE-7, MD-12 | `scigent/telemetry/**`, `scigent/model/router.py` |
| J: science tools | BT-1, BT-2, BT-3, BT-5, BT-8, BT-9, BT-11, BT-13, BT-15, BT-17 | `scigent/bio_tools/**` (except `linear.py`), `scigent/novelty/**`, `scigent/external/docling/utils/hf_model_download.py` |
| K: CLI | SK-2, ST-6 (route the CLI delete), CD-5, CF-11, SK-14, CF-13, ST-10 (reap) | `scigent/cli.py`, `scigent/platforms/cli/adapter.py`, `scigent/platforms/registry.py` |
| L: tool cache | TL-4, TL-5, TL-10, TL-8 | `scigent/tool_cache/**`, `scigent/tools/host_background.py`, `scigent/tools/background_activity.py` |

### Batch 3: contracts, cross-process safety and residue

| Lane | Items | Files |
|---|---|---|
| A: session lease | GW-3 (per-session advisory lease), GW-4, GW-11, CD-6, GW-8 | `scigent/gateway/runner.py`, `scigent/gateway/contract.py`, `scigent/sessions/fork.py` |
| B: host residue | RR-6, CD-4 (host side), CD-9, GW-7 (frames and host docstrings) | `scigent/session_host/**` |
| C: Qt-consumed contract fixes (non-UI side only) | CD-4 (RealCore and FakeCore filter), MD-5 (use the breakaway helper), SH-9 | `scigent/platforms/qt/core/real_core.py`, `scigent/platforms/qt/core/fake_core.py`, `scigent/platforms/qt/share_export.py`, `scigent/platforms/qt/shell/bottom_drawer.py`, `scigent/platforms/qt/chat/transcript.py` |
| D: packaging | CF-10, TC-7, TC-8, BT-12, TC-13 | `pyproject.toml`, `uv.lock`, `packaging/build_bundle.py`, `docker/**`, `docker-compose.local.yml` |
| E: livetest and misc kernel | CD-7, KR-11, KR-13, MD-11 | `scigent/livetest/**`, `scigent/kernel/extension_guard.py`, `scigent/kernel/fuse_scope.py`, `scigent/kernel/content_guard.py` (relocation) |
| F: docs residue | RR-12 | move `scigent/state/*.md` and `scigent/delegation/WAVE2_INTERFACES.md` to `docs/history/` |

### Batch 4: tests

Lanes by new test directory. They run in parallel because each touches only its own directory.

| Lane | Items | Directory |
|---|---|---|
| A | GW-6 | `tests/gateway/`, `tests/pubsub/`, `tests/session_host/` (additions) |
| B | TL-9 | `tests/tools/`, `tests/tool_cache/` |
| C | SK-10 | `tests/skills/`, `tests/memory/`, `tests/review/`, `tests/reasoning/` |
| D | TE-4, TC-5 (redaction modules) | `tests/telemetry/` |
| E | BT-16 | `tests/bio_tools/`, `tests/documents/`, `tests/novelty/` |
| F | CF-12 | `tests/cli/`, `tests/config/`, `tests/onboarding/`, plus the `tests/test_smoke_imports.py` extension |
| G | DL-9 | `tests/delegation/` |
| H | TC-6, TC-11, RR-13 | existing `tests/kernel/`, `tests/state/`, `tests/spawn_fanout/` files, and the pytest config in a follow-up `pyproject.toml` edit |

### Batch 5: final, serial

1. TC-4: regenerate the golden prompts after batch 2 lane E lands, and make digest drift fail instead of skip.
2. RR-14 (optional pre-release squash) and ST-5. Only do this if no dev DBs need preserving.
3. TC-9: `* text=auto eol=lf` and `git add --renormalize .` as a dedicated, isolated commit. It touches many files, so it must run alone and last.

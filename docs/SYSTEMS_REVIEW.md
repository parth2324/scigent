# Scigent systems review (design)

Date: 2026-12-23. Scope: every non-UI system in `minimal_harness/scigent`, plus launcher and packaging. Qt internals are excluded and are only mentioned where they depend on a core interface.

This is a design review. A separate bug and consistency audit (`docs/HARNESS_AUDIT.md`) covers defects. Where this review came across a defect that affects a design decision, it says so and marks it **[bug, also for the audit]**.

The review ran in two passes. Each system got a first review, then a second review that checked every claim against the source. This document reports the corrected picture. Line numbers point at the source as it was on the review date.

Decisions already made, which this review respects (tension is flagged where it exists):
- ledger-only (no brief/memo/report pipelines);
- Qt is the only UI (web removed; share means static HTML export);
- projects exist;
- the throttling plan (`scigent_throttling_plan.md`): RAM policies, soft 80% / hard 95% usage limits, four autonomy modes, a permission broker with ancestor grants at any depth, a 60-minute permission timeout followed by deny, and steer through `client.query`;
- the spikes (`scigent_spikes.md`);
- the Claude Agent SDK / Claude Code CLI as the provider;
- subscription only: no paid API calls.

---

## Part 1. Overview

### 1.1 How the systems connect

```
                         Launcher (packaging/launcher)
          child_env, private Postgres :55432, keychain secrets, alembic upgrade
                                     |
                                     v
  Qt app ── RealCore ──(mostly)──> SessionHost (session_host/)          CLI (cli.py, platforms/cli)
             |   \                 six verbs, ingress, wake/child           |  synchronous REPL,
             |    \__ direct calls:  streams, FramePublisher -> wire.py     |  drives gateway directly
             |        interrupt, transcript, branch, activity               |
             v                     v                                        v
        updates_hub  <---  Gateway (gateway/runner.py, 4.7k lines)  <-------+
        (fan-out child     LRU agent cache, per-session RLock (one turn at a time),
         frames)           wake delivery, child_finished outbox drain, fork/branch/stop,
                           lifecycle epochs, script supervisor, cache sweep
                                     |
                                     v
                Agent kernel (kernel/agent.py, 8.4k lines, ScigentAgent)
     turn loop _kernel, prompt assembly L1-L10, gates (soul, ToolGate, Layers 0-2),
     compression and rehydrate, ledger recorder, bg_review, queue/steer rails
           |                        |                             |
           v                        v                             v
   ModelRouter (model/)      Tool platform                  Delegation
   roles -> providers:       YAML manifests + @bio_tool     delegate_* tools, spawn.py (6.2k),
   worker=claude_code CLI    registry (3 roots), personas   legacy kernel children,
   (default) or api;         scope; served to the CLI by    fan-out process B, Q-11 in-host,
   side roles -> OpenAI /    the in-process MCP server      fork primitive, campaigns
   Anthropic API (paid)      scigent_tools; tool_cache
           |                        |                             |
           v                        v                             v
   Runtime: worker_process (LiveSession), capacity manager, plan_usage, worker_env
                                     |
                                     v
           StateDB (state/db.py, 9.6k lines, Postgres + pgvector, alembic)
   sessions, messages, ledger nodes, tool_audit, cost_ledger, child_finished_events,
   memory stores, worker_processes, share freeze  --->  share/ (static HTML export)
                                     |
           telemetry/ (spans, JSONL, optional Datadog/OTel; redact + identity shared with share)
```

There are two worker backends. `claude_code` is the default and the one you run: a Claude Code CLI process drives its own tool loop and calls scigent tools through MCP. `api` is the TARA-era path, where the kernel drives the tool loop itself against Anthropic, Grok or DeepSeek. Many of the problems below come from features that were designed for `api` and then only partly carried over to `claude_code`.

### 1.2 What is solid

These parts are well built and generic. Keep them through any redesign.

- **Turn serialization.** The gateway's per-session RLock is the only thing that serializes turns. `run_turn` is the single entry point for user, wake and drain turns, and wakes coalesce under the lock.
- **Durable child results.** Handle-then-deliver through the `child_finished_events` outbox, folded lazily into the next turn. All three child substrates share it.
- **Session ledger.** The vocabulary module with DB CHECKs derived from it, folding without deletes, and deterministic rendering. It is the right "memory" core for a ledger-only product.
- **Fail-closed authority.** ContextVars, `_build_worker_options` refusing a `None` capability, the `tools=` whitelist built from `capability.builtins` (which keeps PowerShell, WebFetch and others absent rather than gated), `strict_mcp_config`, and the SDK MCP server.
- **The prompt assembly seam.** Pure `compose_system_prompt`, a static/dynamic split, fail-loud required units, and `agent_defs.py` compiling personas into SDK AgentDefinitions through the same seam.
- **Tool manifests.** YAML manifests as the single authored home for tool text, persona `tool_scope`/`tool_reachable`, gates applied before ranking and import, provenance and quarantine, and `execute_and_stub` as the single execution tail.
- **The interrupt chain.** Kernel flag, then gateway `stop_child_execution`, then `LiveSession.interrupt` with a stall watchdog and a kill after a grace period. This is the one control that works mid-turn on `claude_code`, and the model for park and steer.
- **Fan-out gate.** Authoritative fail-closed PreToolUse, cheap checks on the hook path, `tool_use_id` binding, and the minted `BRIEF:<id>` requirement.
- **Worker environment hardening.** `worker_env.py` shadows secrets to empty strings and forwards exactly one credential. The launcher keeps secrets in the keychain outside `SCIGENT_HOME`.
- **Pure, testable pieces.** `compute_caps`, the FIFO weighted semaphore, and `plan_usage` as a Qt-free store.

### 1.3 The five biggest design questions

1. **Is `claude_code` the only backend?** This means deleting the `api` worker backend: 26 `== "api"` branches, about 41 references across 14 files, about 2k kernel lines and 1.3k builtin-tool lines. Several features exist only there today: the advisory and manual delivery gates, runtime controls, the model picker, and the documents tools. The answer decides whether a TurnEngine abstraction is needed at all, and whether every throttling-plan feature has to be built once or twice. **Recommendation:** yes. First move the missing capabilities onto the MCP seam (documents, model picker, manual delivery), then delete `api`.

2. **How does "subscription only" become true?** Today the default path still calls paid APIs. The extractor and reviewer roles go to OpenAI; the curator, classifier and belief roles go to the Anthropic API; embeddings are OpenAI-only. `scigent doctor` fails without `ANTHROPIC_API_KEY`, and the launcher prompts for `OPENAI_API_KEY`. The weekly curator fork also spends subscription quota silently on the turn path. **Recommendation:** collapse to worker + helper roles. The helper is a text-only `claude_code` capability that obeys the usage governor, with deterministic fallbacks. Delete `synth`, `belief` and novelty. Settle embeddings with embedding v2 (local model or BM25-only). Fix doctor and init.

3. **What is the child-execution end state, and how deep can it go?** There are three substrates today: legacy kernel children (the default), fan-out process B, and in-host Q-11. They differ in depth, resume, steer, review and park. On `claude_code`, inline grandchildren stack idle CLI processes that cannot be parked. The throttling plan says "ancestor grants at any depth". **Recommendation:** depth 1 (host to children only) and converging on B. This is in tension with the plan's "any depth" wording, and the owner has to choose.

4. **Where do the throttling-plan primitives live?** Steer, park, the permission broker, the autonomy mode and the wake policy have no working foundation yet. On `claude_code`, steer is silently delayed to the next turn and can be lost. The broker's 60-minute wait would sit inside `run_turn` while holding the session lock. Autonomy mode lives in Qt memory. Nothing gates wakes. **Recommendation:**
   - real steer through `client.query()`;
   - a broker inside the turn with an explicit rule that the lock is released only after pending requests are resolved;
   - a universal PreToolUse hook that never returns "allow";
   - autonomy mode persisted outside the agent-writable home;
   - one `decide_wake()` at the enqueue edge.

5. **How generic is the model-facing surface?** The human entry gate refuses messages that contain `plt.show()` or "single cell wilcoxon" with no model call, and the same regexes deny Bash commands. The host prompt, soul, skills, personas and several tools are TARA biology. Several advertised tools always fail on a default subscription install. **Recommendation:**
   - remove the domain regexes from the gate;
   - adopt the rule that every advertised tool works on a default subscription install or is hidden, enforced by a structural test;
   - move the science content into owner-tagged reference cards and an optional bio set, using the existing loaders rather than a new pack system.

A sixth question is close behind: **one migration owner and the storage engine.** Today any process that builds a StateDB can run migrations.

---

## Part 2. Systems

Each system has five parts: how it works now, assessment, keep and rethink, alternatives, and decisions. Decisions carry IDs (K1, P1, ...) so that Part 4 can refer to them.

### 2.1 Agent kernel (turn loop)

**How it works now**
- `kernel/agent.py` is 8.4k lines; `ScigentAgent` is a god object. Main anchors:
  - `run_conversation` (6526) and `_run_conversation_inner` (6632);
  - `_kernel` (6042);
  - `_call_llm` (2621);
  - api-only tool dispatch: `_dispatch_tools_concurrent` (3308) and `_invoke_tool` (4137).
- On `claude_code`, one kernel iteration is one CLI call. The CLI runs its own loop of up to `worker_max_turns` = 120 steps (router.py:947-961 overrides the provider's default of 30).
- Loop-head checks (governor, delegation timeout, steer, iteration budget, grace wrap-up) therefore run once per user turn, not once per step.
- Interrupt is the exception. The stop path reaches the live CLI through `LiveSession.interrupt` (worker_process.py:1309-1347).
- **Steer on `claude_code` is broken:**
  - `agent.steer()` sets `_pending_steer`, which is read only at the loop head.
  - The gateway's `has_pending` and `pop_pending_seed`, and the close sweep, look only at `_pending_queue`.
  - So a steer waits for the next user turn, is folded in after that turn's new message (out of order), and is lost on eviction or close.
  - No client sends `mode="steer"` today, so the damage is latent.
- `soul_check` runs at three sites:
  - the human entry (agent.py:6776);
  - api tool calls (gates.py:1359);
  - every Bash command in the claude_code `ToolGate` (gates.py:1229).

  `_BAD_PATTERNS` (gates.py:174) holds four rules: single-cell Wilcoxon, `rm -rf /`, `plt.show()`, and a brief-era "authority ceiling" regex.
- Compression:
  - The trigger estimates tokens as chars/4 (compression.py:776), even though `_call_llm` already records real `input_tokens` and `cache_read_tokens`.
  - Nothing handles the CLI's `compact_boundary`, `PreCompact` or auto-compaction. Kernel compression forces a full worker reseed.
  - The docstring at compression.py:4 still claims session_id rotation.
- Intent: `IntentLabel` still lists `hypothesis|brainstorm|campaign`, but dispatch returns only `chat` or `command`. The campaign branch (agent.py:7025) is dead. The `launch_campaign` tool still exists.
- Coupling:
  - The gateway reads and mutates `agent._pending_queue` directly, relying on deque atomicity.
  - Busy-mode docstrings still justify the lockless design with a web/SSE loop that no longer exists.
  - The constructor imports `bio_tools` (`make_meta_tool_specs`, `documents`, `wrap.payload_ok`).
- Tests: `tests/kernel` has five files (ledger and gates). Nothing exercises `_kernel`, the fold, compression or rehydrate.

**Assessment**
- The core diagnosis holds: two loop owners, split context ownership, paid API roles, TARA leftovers, a god object.
- Most of the concrete defects can be fixed locally without restructuring. In order of severity:
  1. The busy-mode contract (steer). The throttling plan's soft limit ("steer every live session") depends on it.
  2. The gates that only look like guarantees under a 120-step CLI turn.
  3. The soul gate on the Bash path.
  4. The compression trigger, which is cheap to fix.
  5. Six paid router roles.
- A TurnEngine protocol or thin-adapter refactor is premature until the `api` backend decision is made. If `api` goes, `_kernel` shrinks to roughly 40 lines and needs no protocol.

**Keep**
- The fail-closed authority ContextVars.
- `_commit_context`, with its flushed and protocol-safe cursors, the safe-prefix flush and rehydrate.
- The `ContinuationPolicy` seam.
- The deterministic `compress_middle` fallback with ledger re-injection.
- Resume/delta send and the static/dynamic prompt split.
- `inflight_runs.py` and `Callbacks`.
- The interrupt chain, including `cancel_children=False` for busy-mode interrupt and eviction versus a full cancel for the stop button.
- The queue rail's persist-and-ack and close-time sweep.
- `LiveSession`'s per-turn `additional_context` plumbing (worker_process.py:1154). It is the ready-made injection point for autonomy text and has no producer yet.
- The usage accounting in `_call_llm`.

**Rethink**
- **Steer:** implement it for real (a mid-turn `client.query()`, spike S7), or make `submit(mode="steer")` explicitly fall back to the queue rail with a visible "degraded" signal. The current single hidden slot is the worst of both.
- **Inbox API:** give the agent a public inbox (`enqueue`, `has_pending`, `pop_seed`, `sweep`) so the gateway stops touching `_pending_queue`.
- **Soul gate:** remove the science and authority regexes from all three sites. Keep `rm -rf` only, or move it into the permission policy.
- **Compression trigger:** use provider-reported usage, whatever the ownership decision.
- **Step bounds:** treat `worker_max_turns` as the real per-turn bound on `claude_code`, possibly per autonomy mode.
- **Router roles:** delete `synth`; decide `belief` and `classifier` together with campaigns.
- **TARA cleanup:** drop the hypothesis, brainstorm and campaign intents and the dead branch, `markers.py`, and the hard-coded brainstorm `load_only`. Rename `BriefRuntimeContext` and `suspension.py`. Put the `bio_tools` imports behind an interface.

**Alternatives** (staged; each step ships on its own)
0. Kernel harness tests: a scripted fake `LiveSession` plus a fake router, covering the fold, steer, interrupt, compression splice and rehydrate.
1. Honest busy-mode (steer fallback or real steer) and the inbox API.
2. Generic soul gate.
3. Context window, cheapest version: leave CLI auto-compaction on. Compress only the DB transcript. Stop `_force_worker_reseed`. Re-inject the ledger through `additional_context` after a `compact_boundary`.
4. Paid roles moved to deterministic or one-shot `claude_code` calls.
5. The `api` backend deleted, or extracted unchanged into `kernel/api_engine.py`.
6. Throttling hooks as small additions:
   - autonomy text through `additional_context`;
   - per-mode `worker_max_turns`;
   - per-mode permission in `ToolGate`;
   - `park(reason)` = interrupt chain + model-free ledger checkpoint + paused status.
7. TARA cleanup.

**Decisions**
- K1. `api` worker backend: delete / extract unchanged into `kernel/api_engine.py` / keep as is. *(See X1.)*
- K2. Steer on `claude_code`: real mid-turn `client.query()` (S7) / explicit downgrade to the queue rail with a "degraded" signal to Qt.
- K3. Context window owner on `claude_code`: (a) the CLI (keep auto-compaction, no forced reseed, ledger re-injected after `compact_boundary`) / (b) scigent (disable auto-compaction, reseed on a real-usage trigger). Also: switch the trigger to provider-reported usage now (yes/no)?
- K4. Paid roles (extractor, curator, reviewer, synth, belief, classifier): for each, deterministic / one-shot subscription call / delete. Delete `synth` (yes/no)? *(See X2.)*
- K5. Soul gate: remove the science and authority regexes at all three sites, keeping only `rm -rf` (in the gate, or moved to the broker policy)? *(See X5.)*
- K6. Drop the loop-head iteration budget, grace, governor and delegation-timeout checks on `claude_code`, and make `worker_max_turns` (per mode) the real bound?
- K7. Autonomy modes: `additional_context` text only, or also code enforcement (a mode × tool-category table in ToolGate, per-mode `max_turns`, a Stop hook)?
- K8. Usage limits: a kernel `park(reason)` = interrupt chain + model-free ledger checkpoint + `paused_quota`/`paused_memory` status, with the host walking the tree bottom-up?
- K9. Replace the gateway's direct use of `_pending_queue` with a public inbox API, and re-justify the lockless deque now that the web loop is gone?
- K10. Delete the hypothesis, brainstorm and campaign intent labels, the dead branch, `markers.py` hypothesis capture and the activation stub, while keeping `launch_campaign` for now (see D6)? Generalise `load_only` or remove it?
- K11. Is `session_host.contract` the only public API (with Callbacks and ActivityEvent internal), or do you want a versioned kernel embedding API?
- K12. Make kernel harness tests (fake `LiveSession`) a required gate even before the small fixes?

### 2.2 Model-facing content: soul, prompts, personas, skills

**How it works now**
- **Assembly (`kernel/prompt_assembly.py`).** `gather_prompt_layer_inputs()` does the I/O and `compose_system_prompt()` is pure. L1-L9 are static; L10 is dynamic.
  - The "static" block is not session-independent. It contains L4 (user profile), L5 (project memory), the L3 findings digest and L8 (project context).
  - So the cache prefix is shared only within one user and project, and every new finding invalidates it from L3 on.
- **Soul.**
  - `soul.md` is read from a fixed package path. If it is missing, L1 silently becomes empty.
  - It claims to apply to "every LLM call", but the reviewer, extractor, classifier and `synthesize_skill` never see it.
  - `load_host_identity` and `load_l9_reminders` carry inline biology fallbacks.
- **L3 reference cards (`memory/snapshot.py:80`).** A working, persona-filtered, static-block loader. It renders "(none)" only because `reference_cards_dir` points at a package directory that does not exist.
- **L9** hand-mirrors three of the four gate regexes, including the brief-era authority ceiling. It also points the model at a "`literature`" skill; the real skill is `literature_search`, and `literature` is only a slash alias.
- **The entry gate is polarity-blind.** A human message containing `plt.show()` or "single cell wilcoxon" is refused with `gate_red` before any model sees it.
- **Host identity coupling.** The Communication and FUSE-scope paragraphs are extracted from the host prose by prefix and must each occur exactly once. Deleting the FUSE paragraph, an obvious de-TARA edit, breaks every `delegate_worker` prompt.
- **`report_reviewer` is a code contract, not just a persona.** It is hard-wired in:
  - `_SYSTEM_PERSONA_NAMES` and the `AgentManifest` default;
  - spawn.py:3816;
  - completion_cycle.py:148;
  - `REPORT_SCHEMA` in review/reviewer.py:133.
- **Native subagents are half built.** `delegation/agent_defs.py` already compiles personas into SDK AgentDefinitions (Q-11, behind wave-2 flags), pinned byte-for-byte by `tests/prompt_assembly/test_agent_defs.py`.
- **Skill lifecycle.**
  - `_spawn_bg_review` (agent.py:7509) runs synchronously on the turn path.
  - `synthesize_skill` uses the `curator` role, which is the direct Anthropic API. It runs every 10th completion.
  - The weekly consolidation fork is a full child run.
  - `skills/manage.py` stops agent-authored skills from shadowing bundled names.
- **Tests:** prompt_assembly goldens (which skip on an asset digest change) and fanout. There is no `prompt_dup_allowlist.txt` and no ratchet test, despite the repo's CLAUDE.md rule. Several docstrings cite tests that were never ported (`tests/test_exposure.py` and others).

**Assessment**
- The machinery is sound; the content is a TARA biology product.
- The most damaging problem is not token cost. It is the entry gate refusing ordinary coding questions, which is a functional block for a general and coding-capable harness, especially with graph-style code access planned.
- The cheapest domain-delivery mechanism already exists in L3 reference cards. A configurable directory plus a configurable soul path covers about 80% of a "pack loader" in roughly 10-20 lines.
- Three hidden couplings turn content edits into code edits: the FUSE and Communication extraction, `report_reviewer` with its schema, and plotting reading a skill file (see 2.4).
- Failure modes to fix:
  - a silent empty soul;
  - a dangling skill name;
  - the weekly curator adding a full child run to the latency of an arbitrary user turn.

**Keep**
- The L3 reference-card loader, pointed at a configurable directory.
- `agent_defs.py` and its A15 byte-equality test.
- The skill shadow guard and `status: draft` gating.
- `PromptAssemblyError` fail-loud handling, extended to `soul.md`.
- `rm -rf /` at the execution sites.
- Skipping `soul_check` for composed briefs (`origin == "composed"`).

**Rethink**
1. Remove `soul_check` from the human entry path. Keep only generic patterns at the execution sites. Move Wilcoxon and `plt.show()` into a bio lint or card. Delete the authority regex and its L9 line.
2. Soul: split it into a generic core plus a bio card, fix the scope sentence, fail loudly when it is missing, and make the path configurable.
3. Domain content: a configurable `reference_cards_dir`, with one owner-tagged statistics card for the analyst and the bio reviewers.
4. Host prompt rewrite, together with moving the Communication and FUSE units into `prompts/units/*.md` composed through slots, as the Return contract already is.
5. `report_reviewer` → `completion_reviewer`, with a ledger-shaped schema `{claim, evidence_ref, why_unsupported}`. This is a code change touching about 5 sites.
6. Skill lifecycle: set `skill_synth_interval=0` and remove the per-turn curator trigger now; decide delete, CLI-only or Qt later.
7. Fix the L9 `literature` reference. Re-expose `analyze_code`/`code_analysis` (a one-line change in `skills/exposure.py`), possibly to a new `code` persona for the graph-code-access work.
8. Port the duplication ratchet and allowlist, and delete citations of tests that do not exist.

**Alternatives**
- A' (recommended first): configurable soul and card paths plus owner-tagged cards, with the bio skills moved to an optional directory. A full pack system only once a second domain exists.
- Gate: G-a drop the entry gate and keep generic execution-site checks (recommended) / G-b per-persona or per-pack pattern tables / G-c keep it as is.
- L9: delete it once the gate has no domain patterns / generate it from the gate table.
- Native subagents: make the existing Q-11 per-persona AgentDefinitions the default on `claude_code`, keeping L6 and `load_skill` for skill scoping. Defer native skills.

**Decisions**
- C1. Entry gate: drop it at entry and keep generic `rm -rf` at the execution sites / per-persona or per-pack patterns / keep it.
- C2. Delete the authority-ceiling regex and its L9 line?
- C3. Domain delivery: configurable `soul_md_path` + `reference_cards_dir` + owner-tagged cards first / a full pack loader now.
- C4. Soul: split into a generic core plus a bio card, fix the scope sentence, and fail loudly when it is missing?
- C5. Confidentiality section (do not reveal L1-L10): keep / soften to "no secrets" / remove?
- C6. Rewrite the host prompt as a short generic orchestrator, and move the Communication and FUSE units into composed `.md` files in the same change?
- C7. L9: delete / generate from the gate table / keep it hand-synced.
- C8. Rename `report_reviewer` → `completion_reviewer` with a generic rubric and a ledger-shaped schema?
- C9. Skill lifecycle: turn off the turn-path triggers now; then delete (D1) / CLI only (D2) / surface in Qt (D3).
- C10. Make Q-11 per-persona AgentDefinitions the default delegation path on `claude_code`?
- C11. Expose `analyze_code`/`code_analysis`: to the host / to a new `code` persona / keep hidden.
- C12. Move the science and TARA skills (rds, rds_split_check, hypothesis_pipeline, red_team_hypothesis, publication_figures_guide, analysis_authoring_contract, literature_search, report_issue) to an optional bio set?
- C13. Persona schema: add `extra='forbid'` and `schema_version`; delete the inert `backend` and `version` fields; decide the authored-persona lane.
- C14. Port the prompt-duplication ratchet and allowlist into `minimal_harness/tests`?

### 2.3 Tool platform and MCP surface

**How it works now**
- **Catalogue and loading.** 41 YAML manifests, loaded from bundled, user and project roots (first loaded wins). Non-bundled impls are quarantined unless allowlisted.
- **Exposure: four sites.**
  - `claude_code._build_mcp_servers`;
  - fan-out's union server;
  - `WorkerSession._run_tool_on_behalf` (request_tool);
  - the `api` path through `_invoke_tool` and `make_meta_tool_specs`.
- **Per-call pipeline.** `execute_and_stub` caps at `max_result_size_chars`, sanitizes, checks for errors, envelopes and emits a ToolEvent. A per-tool size cap already exists.
- **The documents family fails on the default backend.** `mcp_server.py:611-621` refuses any tool with `image_result` or `inject_project_context`: process_document, discover_document, annotate_render, view_as_image and write_manifest. Their refusal text points at the `scout` persona, which has the same problem.
- **Tool cache (about 6.2k lines).** Almost every manifest is `volatile`. On `claude_code` the cache can only ever store results from the 12 key-gated paperclip tools and `assess_novelty`.
- **What the host sees.**
  - 17 tools, including two "memory" tools (`memory` and the sandbox `update_memory`) and `linear_file_issue` (TARA's Linear).
  - All six SDK builtins, Bash included, which gives three code-execution paths: Bash, in-process `run_python` and `run_script`.
- **Ranking.** BM25F (`tool_index.py` + snowballstemmer) serves only `find_tools`. An unauthorized resolver (agent.py:845-865) is kept "for tests", but its tripwire test was not ported.
- **Dead code.** `mcp_servers/infra.py` is orphaned; uvicorn exists only for it. The `mcp_server:` manifest field drives nothing and is only shown by inventory.

**Assessment**
- The security design is careful; the shape is TARA's.
- **The worst gap is functional.** On the product you actually run, the documents feature (and with it "projects exist") does not work.
- **Cache and literature pack are one decision.** On `claude_code` the cache can only store paperclip and novelty results, so a "measurement period" is unnecessary: the manifests already settle it.
- **Execution surfaces overlap.** Bash already bypasses the `run_python` jail. `run_python` cannot be timed out or killed (a `to_thread` timeout only stops waiting for the thread).
- **Discovery** ranks over about half a dozen genuinely usable unadvertised tools. Any static catalogue must be byte-stable per session to protect the prompt cache.
- Most of the proposed work is deletion, which needs far fewer tests than a dispatch merge does.

**Keep**
- YAML manifests and `@bio_tool` schema derivation, with `max_result_size_chars` (and later `timeout_s`) as per-tool fields.
- `tool_scope`/`tool_reachable` and `effective_tool_scope`.
- Gates applied inside `retrieve` before import.
- Provenance and quarantine.
- The SDK MCP server isolation settings and fail-closed `dispatch_binding`.
- Not auto-allowlisting `mcp__scigent_tools__*`, which is what lets `can_use_tool` (and the future broker) see every scigent call.
- `execute_and_stub`, the never-raise `{ok:false}` contract, and the ledger, background and host tools.

**Rethink**
1. Fix documents on the MCP seam: inject project context from the dispatch binding and return MCP image blocks. Until that lands, remove those tools from scopes on `claude_code`.
2. Move paperclip, `assess_novelty` and `launch_campaign` into an optional literature pack, with the cache moving along as that pack's dependency. Core keeps the size cap plus spill-to-file with a Read pointer.
3. Delete the unauthorized resolver.
4. Settle execution before adding timeout plumbing (see 2.4 B0).
5. Clean the host surface: one memory tool, no Linear, no biology description.
6. Delete `infra.py`, the `mcp_server:` field and uvicorn.
7. Replace BM25F with exact `request_tool` plus a byte-stable per-session catalogue.
8. External MCP servers bypass sanitize, envelope and telemetry. Label them untrusted, or proxy them.
9. Rename `bio_tools` → `tools/runtime` after the deletions.

**Alternatives**
- A: fix the seam the product uses first. After that, removing `api` costs no features.
- B: a literature pack with the cache attached.
- Code execution: C1 subprocess-only (Bash/`run_script`) / C2 a managed sandbox subprocess (see 2.4) / C3 status quo plus a timeout (not recommended).
- Discovery: delete BM25F.
- Extensions: config-declared MCP servers (with the untrusted caveat) plus entry-point plug-ins as a trusted fourth root.

**Decisions**
- T1. Make the documents tools work on `claude_code` (project context plus image blocks on the MCP seam), and hide them until then?
- T2. Literature pack with the cache attached, leaving only the size cap plus spill-to-file in core?
- T3. Delete `infra.py`, the `mcp_server:` field (format.py, 41 manifests, inventory) and uvicorn?
- T4. Delete the unauthorized test-only resolver?
- T5. Host code execution: keep `run_python` / subprocess-only / harness-managed killable sandbox subprocess. *(Joined with E4.)*
- T6. Host cleanup: merge the memory tools, remove `linear_file_issue`, rewrite the host description?
- T7. `api` backend support. *(Same as K1/X1.)*
- T8. Discovery: delete BM25F and keep exact `request_tool` plus a byte-stable catalogue / keep ranked `find_tools`.
- T9. Extensions for v1: external MCP servers / entry-point plug-ins / both / none.
- T10. Version the manifest as a contract and drop the TARA-only fields (`mcp_server`, `data_class`, `review_guidance`, `cache_content_key`, `access_contract_entrypoint`)?
- T11. Move the generic plumbing out of `bio_tools` after the deletions?
- T12. Port the registry and mcp_server handler tests before the dispatch merge, and skip the cache tests if the cache leaves core?

### 2.4 Domain capability packs (science tools)

**How it works now**
- A tool is a `@bio_tool` function plus a manifest. Persona `backend:` fields are inert; only the global `SCIGENT_WORKER_BACKEND` matters.
- **What a subscription-only Windows install actually gets:**

  | Capability | Status |
  |---|---|
  | Documents stack and the `scout` persona | refused on the seam |
  | `run_script` | refuses on Windows (`local_script_unsupported_platform`) |
  | `web_search` / `web_fetch` | fail at call time without `TAVILY_API_KEY`, which no gate checks; SDK WebSearch/WebFetch are denied for every profile |
  | Paperclip | hidden (key-gated) |
  | `assess_novelty` | needs the Anthropic API (`classifier`); its retrieval tools (pubmed/openalex/trial) do not exist |
  | `run_python`, Bash, Read/Glob/Grep, plotting | work |

- **Bash undercuts the guards.** Host and analyst hold Bash, which bypasses the `run_python` `open()` jail and the `web_fetch` provenance guard. Those guards bind only the Bash-less personas (websearch, scout, lit_search).
- **Science is welded into core:**
  - gates `_BAD_PATTERNS`;
  - the session-memory tool living in `sandbox.py`;
  - plotting parsing `publication_figures_guide.md` at runtime;
  - the campaign tables and CLI;
  - the persona goldens;
  - `gates.py:513` importing the dataset catalog.
- **Hollow or dead:**
  - the dataset catalog and access contracts (`stores: []`);
  - `external/ct`;
  - `figure_quality`;
  - the `static_lint` params rule;
  - the `/dbfs` rules;
  - the `code_analysis` skill (requires the denylisted `analyze_code`).
- **External MCP.** `strict_mcp_config=True` means user-declared MCP servers never reach the worker. There is no external-MCP lane.
- **Packaging.** pyproject keeps Docling and torch in core (a recorded SOFT-2139 choice). It pins a tahoebio fork of docling-ibm-models. The Linear defaults are Tahoe UUIDs.

**Assessment**
- On the target configuration, "domain capability" is mostly a set of tools that are advertised but broken. That is a product-correctness issue, and it should be fixed before any pack refactor.
- **The real boundary is the permission broker plus the capacity manager, not the in-process jail.** The actual risk of `run_python` is not the weak jail. It runs inside the host process: an OOM or a native crash takes down the session host, and a timed-out thread keeps burning CPU uncounted.
- "Make vendors user-configured MCP servers" assumes a lane that does not exist; building one is a subsystem in itself.
- The credential gate (`requires_credentials` + `scope_gate_credentials`) already works as a de facto pack switch.

**Keep**
- The manifest + impl model, the three roots, hard scoping, and the credential and `requires_packages` gates.
- The single seam (fix the refusal text, keep the fail-loud pattern).
- The documents package design: discover then process, a content-addressed library cache, lazy heavy imports.
- `run_script`'s architecture.
- `web.py` provenance for the Bash-less websearch persona.
- Paperclip's read-only verb allowlist.
- The `linear_file_issue` egress pattern as a generic wrapper.
- `plotting.py`, with the palette turned into data.
- The prompt goldens.

**Rethink**
- **R0 (first):** every bundled tool either works on `claude_code` with a subscription only, or is hidden by a gate. Enforce it with a structural test per persona under default config with no optional keys.
- **Pack boundary:** must cover gates rules and soul fragments, not only manifests, skills and personas.
- **Execution:** move `update_memory` out of `sandbox.py` first. Then move `run_python` into a killable child process charged to the capacity manager.
- **Novelty and campaigns:** delete them. Campaign deletion needs a migration, CLI removal and a skill edit.

**Alternatives**
- **Packs.**
  - A0: credential and package gates plus the R0 test (do first).
  - A1: a `pack:` tag + `enabled_packs` + a no-leak structural test.
  - A2: a formal `scigent/packs/<name>/` directory, only once a second pack exists.
- **Execution.**
  - B0: a per-session `multiprocessing` child holding the namespace, psutil RSS polling with kill on the ceiling, charged as `local_script`. Works on Windows without Job Objects.
  - B0b: the same for `script_supervisor`.
  - B2: Bash-only host; `run_python` for the analyst only.
- **Documents.** C0: fix the seam. Then C1: Docling as a lazy optional extra with a pypdfium2 text fallback (preferred) / C2: drop Docling.
- **Web.** W0: allow SDK WebSearch for the websearch persona only, with provenance enforced by a PreToolUse check (a subscription-native web). Meanwhile, add the Tavily credential gate.
- **Integrations.**
  - Linear: F2, neutral with no defaults, or delete.
  - Paperclip: collapse the 12 wrappers into one `paperclip(verb, args)` tool.
  - Datasets: delete the catalog (E1).
  - `static_lint`: delete it (D2), keeping the confined read, parse check and fs scope in preflight.

**Decisions**
- E1. Adopt the "works on subscription or hidden" rule with a structural test per persona?
- E2. Fix the seam for documents and images / withdraw the five tools and `scout`. Either way, fix the refusal text.
- E3. Pack boundary: A0/A1 now and A2 later? Must it cover `_BAD_PATTERNS` and soul fragments?
- E4. Execution: B0/B0b killable child processes / Bash for the host with `run_python` for the analyst only.
- E5. Stop treating the `run_python` jail and the `web_fetch` provenance as boundaries for personas that hold Bash?
- E6. Move `update_memory` out of `sandbox.py` before touching execution?
- E7. Web on subscription only: W0 (SDK WebSearch for websearch plus a PreToolUse provenance check) / Tavily with a credential gate. Allow URLs the user pastes?
- E8. Build a scigent-owned external-MCP lane (scoping, credentials, egress flag) / keep integrations as bundled, gated tools for now.
- E9. Paperclip: one `paperclip(verb, args)` tool / keep 12 / remove.
- E10. Linear and `/feedback`: neutral optional integration / delete.
- E11. Delete novelty?
- E12. Delete `launch_campaign` with its tables, CLI and skill line? *(Same as D6.)*
- E13. Docling/torch as a lazy optional extra with a pypdfium2 fallback / drop it.
- E14. Delete `static_lint` and `data_discovery`, keeping preflight basics, and delete the `/dbfs` rules?
- E15. Delete the dead code: `external/ct`, `infra.py`, `analyze_code` + `code_analysis`, `figure_quality`, the dataset catalog and access contracts (including gates.py:513 and the onboarding check), and the `mcp_server:` field?
- E16. Make the plotting palette data, not parsed from skill prose?
- E17. Rename `bio_tools`/`@bio_tool`, and write new focused tests rather than port TARA's?

### 2.5 Delegation, fan-out, forks and campaigns

**How it works now**
- **Model-facing tools.** Eight: delegate_task, delegate_parallel, check_delegations, get_delegation_result, read_delegation_evidence, resume_delegation, stop_delegation, launch_campaign. `spawn.py` is 6.2k lines, plus fanout* (about 4.2k).
- **Three substrates.** Native Agent is the dispatch transport for B and Q-11, not a fourth substrate. The choice is driven by env flags, all off by default.
  1. **Legacy kernel child (default).**
     - A full `ScigentAgent` with its own session row and CLI.
     - Inline, or on `_BackgroundChildPool` (4 per session, 12 per process).
     - Results go to the outbox.
  2. **Fan-out process B (`fanout_mode` auto, fresh or fork).**
     - One extra CLI per `delegate_parallel` call; children are in-process CLI subagents.
     - The gate is authoritative.
     - Child deadline 3,600 s, plus a tree deadline.
     - No session row of its own.
  3. **In-host Q-11.** Used only when five conditions hold, including "the live host already carries this persona's definition". Otherwise it silently falls back to legacy.
- **Depth.**
  - `max_delegation_depth=3`. At depth > 0, background is refused (inline only). `delegate_parallel` is host-only. B is one level deep.
  - `spawn._DEPTH_CAP` is dead, and its claimed pin test does not exist.
  - On `claude_code`, the 300 s `tool_dispatch_timeout_s` does not apply (it is api-only). An inline child blocks the parent's CLI turn inside an MCP handler for up to an hour, and each inline level keeps another CLI alive. Worst case is about 12 or more CLIs per session.
- **Flags that pretend.** `SCIGENT_FANOUT_REVIEW` and `SCIGENT_FANOUT_PARK` only remove the routing escape to legacy. B implements neither review nor parking, so flipping them silently drops both.
- **Resume** works for legacy rows only.
- **Fork.** One primitive with policies (`fork.py`). There are two admission checks for "never branch a delegated session".
- **Two import-time schema mutations:** the `delegate_parallel` briefs and the `read_delegation_evidence` roles.
- **Campaigns are vestigial:**
  - the intent route is dead and points at a `/campaign` command that does not exist;
  - a hard-coded hypothesis brief;
  - a $5 USD cap;
  - **[bug, also for the audit]** `scigent campaign cancel` only flips the DB row, which the running loop never re-reads and which is overwritten at the end.
- **`awaiting_late_return`** has no writer but is still handled in the db.py compare-and-swap, the preserved-on-close set, runner and models.
- **Tests.** The flag matrix doubles the legacy rail body. Nothing drives the real `_run_one_brief`, pool, resume, wind-down or completion review end to end.

**Assessment**
- The pieces are well engineered. There are too many paths and no declared end state.
- On the shipped backend, depth is real and expensive: idle parents sit mid-tool-call, so they cannot be parked, and the RAM policy cannot reclaim them.
- The parity work for review and park on B has not started.
- Every throttling-plan feature needs one implementation per substrate.
- The default path is the least tested.
- Comments describe guarantees that are enforced by suites that were never ported.

**Keep**
- The handle-then-deliver contract (the outbox, done-notice folding, get_result and evidence).
- `query.py` lineage and `classify_exit`.
- The `fanout_gate.py` design, which is the seam for the broker and a single depth check.
- B as the parallel substrate.
- `agent_defs.py` + `fanout_prompts.py`.
- `fork.py` (also used for CLI-resume integrity).
- `stop_registry`'s stopping/stopped distinction, cascade stop and the wind-down salvage turn.
- Strict kill-switch parsing.
- The rule that a delegated session cannot be branched, enforced in one function.

**Rethink**
- Legacy depth > 1 on `claude_code` conflicts with the RAM policies.
- Delete campaigns.
- Delete completion review (TARA policy, and the only reason for routing rule R2).
- Delete the pretend flags, or make them raise.
- Migrate away `awaiting_late_return`.
- Remove `_DEPTH_CAP` and the `SCIGENT_FANOUT_MEMO` fixture.
- Build the model-facing schema once, at registry build.
- Merge the two branch-admission checks.
- Split `spawn.py` only after the substrate decision. Query and the result/evidence tools can move now.

**Alternatives**
- **E (new, simplest): depth 1 everywhere.** Children cannot delegate.
  - Removes CLI stacking.
  - Cascade stop becomes one level.
  - "Ancestor grants" become host grants.
  - Cost: no recursive decomposition, which matches Claude Code's own subagents.
  - Contradicts the plan's "any depth" wording.
- **A: converge on B.** Parity list: review, park, steer and resume. Interim step: delete completion review so that only R3 (`run_script` park) keeps legacy alive.
- **B: converge on legacy.** Only viable together with E.
- **C: a `ChildRunner` interface over both.** Only if non-Claude child providers are a goal.
- **D: native Agent only.** Incompatible with first-class child sessions and share export.

**Decisions**
- D1. Max depth: 1 everywhere / keep multi-level and build one cross-substrate depth counter. *(See X3.)*
- D2. End state: B/Q-11 only / legacy only / both behind `ChildRunner` / native Agent only.
- D3. If B-only: which parity items ship before legacy is deleted (review, park, resume, steer), and does `SCIGENT_FANOUT_MODE` flip to `auto` before or after?
- D4. Delete `SCIGENT_FANOUT_REVIEW`/`SCIGENT_FANOUT_PARK` now?
- D5. Completion review: delete / rebuild later as an opt-in SubagentStop-block hook on B.
- D6. Campaigns: delete entirely (tool, `schedulers/api.py`, tables via migration, CLI, intent branch) / replace with a skill / keep as a plugin.
- D7. Remove `awaiting_late_return` via a migration that asserts no rows carry it?
- D8. Child resume: re-dispatch with a summary (B) acceptable / must continue the same conversation (legacy).
- D9. Replace USD caps with usage percent plus iteration and wall-clock budgets?
- D10. Offer `context: inherit` to the model at all? Replace the import-time schema mutations with one build-time schema?
- D11. Fork UX: reimplement `/fork` and `/detach` on `branch_session` with one admission check / keep them as distinct operations.
- D12. Share export of forks: stub cards pointing at the source / include the source's child sections / omit (verify current behaviour first).
- D13. Sequence the `spawn.py` split and the `BriefRuntimeContext` rename after D2, except query and result/evidence?
- D14. Move `WAVE2_INTERFACES.md` to `docs/history`, delete `_DEPTH_CAP`, and drop the `SCIGENT_FANOUT_MEMO` fixture?

### 2.6 Session host, gateway and event bus

**How it works now**
- **Gateway (`gateway/runner.py`, 4.7k lines).**
  - LRU agent cache (`max_resident_agents`, fallback 64).
  - Per-session RLock held for the whole `run_turn`.
  - Lifecycle epochs, the ingress coordinator, wake fences, fork/branch/stop and project moves.
  - Starts the script supervisor and the cache sweep in `__init__`.
- **Wakes.**
  - One daemon thread per finished child. It takes the lock, re-checks the RAM queue and a `LIMIT 1` outbox probe, and then runs one turn that drains everything.
  - Later threads become no-ops, so wakes coalesce. Nothing checks mode, quota or park before a wake.
  - After a restart, owed outbox rows are folded lazily by the next turn. "Defer" already exists as restart behaviour.
- **Durability of child results.**
  - The sync `CHILD_FINISHED` subscriber plus `publish_with_adoption_receipt` is a deliberate handshake. But legacy spawn ignores the receipt, so without a gateway subscribed in the same process, the result is lost.
  - The fan-out bridge instead writes the outbox row in the same transaction as the child's terminal status.
  - So there are two durability designs.
- **SessionHost (`host.py` + `turns.py`).**
  - Six verbs, admit then run, single-flight drain, and the IdleNotify, WakeDrain, WakeStream and ChildStreams listeners.
  - Mid-turn input is always queued, never steered.
- **Runtime controls (model/effort)** require `worker_backend == "api"` and the `"scigent_host"` persona, so on the supported config they are always hidden.
- **Frames.** `FramePublisher` has three no-op replay methods. Both heartbeat frames are produced, and `wire.py:678` drops both.
- **RealCore** calls the gateway directly for interrupt, transcript, activity, branch, session_owner and shutdown. Fan-out child updates come through `updates_hub` straight into the translator; legacy children come through `ChildStreams`, so one frame type has two paths.
- **Throttle mode** lives in `RealCore._throttle`, in memory only.
- **CLI.** A synchronous REPL driving the gateway directly, so mid-turn input is impossible there.
- **The permission-wait problem.** A `can_use_tool` wait of up to 60 minutes happens inside `run_turn`, holding the session RLock. Wakes park, input queues, and project move/delete is refused while it waits.

**Assessment**
- The core is sound. The real gaps sit against the throttling plan:
  1. no steer route anywhere;
  2. the broker and turn-lock interaction (stop, interrupt, park and the deadline must resolve pending requests before the lock can be released);
  3. no wake policy;
  4. runtime controls dead on the supported backend;
  5. two child transports and two durability designs, caused by two delegation engines.
- Overstated earlier: thread cost (wakes coalesce), the dropped `WAKE_FINISHED` frame (low severity), and "the CLI is weaker" (it is a blocking REPL by design).

**Keep**
- The RLock as the only serializer.
- Coalescing under `lock_for`.
- `SessionIngressCoordinator`.
- The durable outbox with lazy fold (the store for "defer").
- Adoption receipts (make publishers act on them).
- SessionHost as a Qt-free service: `HostRefused`, the closed spawn-kind allowlist, `marshal_to_loop`, `messages_to_items`.
- Project quiescence checks.
- The Qt sink only enqueues.
- The CLI as a thin synchronous dev/headless driver.
- `smoke.py`.

**Rethink** (in unblock order)
1. A steer route: a host `busy_mode=steer` flag, then gateway `submit(..., "steer")`, then `client.query()` on the live worker, with a transcript record and `has_pending` covering it. Also a per-child steer entry for fan-out.
2. The permission broker inside the kernel/provider, with a durable row and the explicit lock-release rule. The host projects frames and adds `answer_permission`.
3. `decide_wake(sid) -> run | defer | notify` at the enqueue edge.
4. Backend-neutral runtime controls.
5. Autonomy mode as a persisted session column.
6. The publisher writes the outbox row for legacy spawn too, or legacy spawn is retired.
7. A `pending_input` table (`kind=queue|steer`), designed after steer.
8. Delete heartbeats, the replay no-ops and the SSE comments, and extend the parity test to payload keys.
9. Split `runner.py`: WakeDelivery, SessionLifecycle and AgentCache first; move the supervisor and sweep to app boot.
10. Keep the CLI on the gateway; delete `platforms/registry.py`; narrow `Gateway`.
11. Route all RealCore core calls through SessionHost, giving one choke point.
12. A `SessionStatus` enum plus a `session_state(sid)` read model.

**Alternatives**
- Layering: A1, gateway as an internal engine with SessionHost as the only UI path (recommended).
- Steer: B1, `client.query` (recommended) / B2 via PostToolUse (rejected by S7) / B3 queue-only (blocks the 80% wind-down).
- Wake policy: C1, `decide_wake` (recommended) / C2 with an audit trail on the row / C3 always defer.
- Durability: D1, publisher-side writes (recommended) / D2 durable control topics / D3 document only.
- Broker: F1, a durable `permission_requests` table / F2 in-memory only (fails park and restart).
- Queued input: G1, a `pending_input` table / G2 let host-attached wakes fold queued messages (no schema change, but no crash durability).

**Decisions**
- H1. Add a host steer route now (`client.query()` into the live worker, transcript record), plus per-child steer for fan-out?
- H2. Remove the `api` and `"scigent_host"` gates on runtime controls so model and effort work on `claude_code`?
- H3. Broker: F1 durable table plus the rule that stop, interrupt, park and the deadline resolve pending requests before the lock is released? Re-ask on resume after park or restart?
- H4. Wake policy: `decide_wake()` at enqueue, with defer meaning "no worker; the next turn folds it" / always defer / status quo.
- H5. Autonomy mode: a persisted session column / Qt memory only. *(See X4 and G8 for where settings live.)*
- H6. Move the outbox write into the legacy spawn publisher, and retire one delegation engine?
- H7. Queued input: a `pending_input` table after steer (G1) / interim G2.
- H8. CLI: keep it as a direct-gateway dev driver and delete `platforms/registry.py` / move it onto SessionHost.
- H9. Route every Qt-to-core call through SessionHost?
- H10. Delete heartbeats, the replay no-ops and the SSE comments now, and extend the parity test to payload keys?
- H11. Split `runner.py`, starting with WakeDelivery, SessionLifecycle and AgentCache?
- H12. A `SessionStatus` enum plus a `session_state` read model, deferring a transition table until park lands?
- H13. Remove the brainstorm `load_only` and the "single-tenant MVP" leftovers?

### 2.7 Persistence, schema and workspace

**How it works now**
- **Facade and schema.** `state/db.py` is 9.6k lines with 258 methods; 23 models; 7 alembic revisions. Three revisions (ledger nodes, ledger_only, head) have never run against a real Postgres. `tests/state` runs only ledger tests, on SQLite.
- **Who migrates.**
  - `get_state_db()` builds a full StateDB, which migrates on localhost, then checks the contract, seeds and probes pgvector.
  - Callers include the infra MCP subprocess, CLI display helpers, and even `artifacts.resolve_artifact_dir` (a path helper).
  - The launcher migrates too. The migration lock is in-process only, and the app connects as the `postgres` superuser.
- **Gateway owner and orphan reconcile.** It runs on the desktop hot path and reaps delegates after a crash.
- **Lineage depth has four policies:** 10 (`session_ancestors`, used for workspace paths and Qt `_delegate_root`), 32 (fork lineage), uncapped CTEs, and `_ledger_depth`. Beyond 10 levels the chain is silently truncated and a middle ancestor is reported as the root.
- **Share export** (kept) relies on `freeze_share_pin` advisory locks, and every message FLUSH takes the matching lock.
- **[bug, also for the audit]** `mcp_servers/infra.py:165` calls the removed `db.register_pending_validation`.
- **Embeddings.** OpenAI-only. The launcher's setup prompts for and stores `OPENAI_API_KEY`.
- **Workspace.** The root is `~/.scigent_v2/TARASessions`. The path includes the owner's name and nests by lineage at resolve time.
- **Vault** has no redaction. **Dev tooling** ships in the product (`worktree`, `schema_lease`, AWS `credentials.py`).

**Assessment**
- The data core is sound, wrapped in hosted-service infrastructure.
- **The most urgent flaw is migration authority, not the engine.** Any process with the launcher env is a superuser that can run DDL. This is exactly the worktree-incident pattern.
- **The engine question is closer than "only pgvector needs Postgres".** Share freeze, about 9 advisory-lock sites and orphan reconcile would need porting. SQLite becomes attractive if the core is the only writer.
- **Lineage:** a silent depth cap is a correctness risk for the broker's ancestor grants.

**Keep**
- The ledger design.
- `assert_schema_contract`, which should become the only startup action for non-launcher processes.
- Alembic + `HEAD`.
- The `session_messages` join for cheap forks.
- The outbox, `local_script`, `worker_processes` and orphan reconcile.
- Projects.
- `cost_ledger` and `tool_audit`.
- `workspace_fs` and `disk_quota`.
- Share freeze semantics (the implementation is replaceable).
- The launcher's loopback, scram auth and version guard.
- The transcript failure envelope.

**Rethink**
1. One migration owner: the launcher, after a backup. Everything else is verify-only, with a cross-process lock.
2. Lazy, cheap DB access for helpers. MCP subprocesses should not touch the DB.
3. Engine: decide on the core-as-single-writer question.
4. One lineage primitive: uncapped and cycle-guarded, raising instead of truncating.
5. Store the workspace path once at creation, derived from the parent's stored path. Drop the user-name segment and `TARASessions`.
6. Remove the science and cloud leftovers.
7. Squash migrations only after a real run on the chosen engine.
8. Split the facade: share export, then memory stores, then the gateway lease.
9. Route the vault through `share/redact.py`, or drop it.

**Alternatives**
- A0 (now): launcher-only migration, verify-only app, a real-PG CI job and `pg_dump` before migrating. Under about 100 lines.
- A1: keep Postgres, made desktop-honest with a non-superuser app role.
- A2: SQLite WAL with the core as the single writer (rewrite about 9 lock sites, FTS and `SKIP LOCKED`).
- Workspace forks: start empty / copy on demand / a read-only view of the source (simplest).

**Decisions**
- S1. Only the launcher migrates (after an automatic backup), and everything else is verify-only? *(Recommended now, independent of engine.)*
- S2. Must every write go through the core, or may background processes write directly? (This decides whether SQLite is viable.)
- S3. Engine: A1 / A0 now and decide later / A2 SQLite.
- S4. Remove the launcher's `OPENAI_API_KEY` prompt and the API embedder; drop semantic recall or rebuild it locally (embedding v2)? *(See X2.)*
- S5. One lineage primitive used by the workspace, `_delegate_root`, idle notify and the broker?
- S6. Store the workspace path at creation, dropping the user-name segment and `TARASessions`?
- S7. Fork and detach files: empty / copy on demand / read-only view.
- S8. Workspace lifecycle on archive and delete; a global disk budget tied to 80/95?
- S9. Move the share freeze into a share-owned repository; keep the per-FLUSH lock?
- S10. Gateway owner: keep only the startup orphan reconcile and drop the multi-gateway generation?
- S11. Delete `register_pending_validation` and audit the other infra tools?
- S12. Remove the cloud leftovers and move `worktree.py` and `schema_lease.py` to dev-only? Decide how test isolation works if `db_schema` goes.
- S13. Squash the 7 revisions only after a CI run on the chosen engine?
- S14. Users: C1 one seeded row with no user_id in public signatures or paths / C2 delete / C3 keep for profiles.
- S15. For each memory store (user_findings, project_memory, user_prefs, reasoning_traces, campaigns, tool_result_cache, session_context_embeddings): keep, merge or delete?
- S16. Vault export: drop / route through `share/redact.py`.

### 2.8 Session ledger, memory and share export

**How it works now**
- **Ledger feed.**
  - `tool_audit` rows with `effective_ok` set become ledger result nodes; only the `ledger` tool is excluded.
  - But `tool_audit` doubles as an event sink: governor stops become "_resource_governor failed" nodes, and `expand_tool_result` drills also become nodes.
  - On `claude_code` every builtin CLI call (Read, Edit, Bash) becomes a node, which is noisy in coding sessions.
  - The Qt graph draws these nodes.
- **Compaction.** Without an OpenAI key, compaction already falls back to deterministic `compress_middle` plus the ledger pair. It still tries a synchronous OpenAI extractor call first, on every compaction.
- **bg_review.**
  - The weekly consolidation fork (`spawn_consolidation_fork`) runs on the worker role, which is `claude_code`. That is up to 48 Opus iterations of subscription quota, inline at the end of a user turn (agent.py:7292), with no governor check.
  - Skill synthesis (direct Anthropic key), the extractor (OpenAI) and embeddings (OpenAI) do nothing without keys.
  - Close-time mining runs on a daemon thread that dies at process exit.
- **Memory.** Three stores are effectively live: project_memory facts, user_prefs and the sandbox `memory.md`.
  - The infra `update_memory` is an orphan.
  - Reference cards point at a missing directory.
  - Project `memory.md` has no writer.
  - The host prompt tells the model to "search prior findings", but the host has no `search_findings` tool.
- **Reasoning traces.** `tool_rationale` is a lossy duplicate of `tool_exec`, with tool args stored as free text.
- **Share.** Sound. It reuses `telemetry/redact` and the identity denylist. Only 10 tests are ported; the TARA_v2 redaction, identity-map, render and accounting tests were not.
- **Prompt coupling.** The host prompt promises artifact nodes for files, but `ARTIFACT_FILE_EXTS` excludes `.py`/`.ts`.

**Assessment**
- The ledger is good, memory is incoherent, bg_review is misplaced, share is sound but under-tested, and the vault is redundant.
- **Corrected priority:** the weekly fork is the one hidden subscription spend in the system. The throttling plan must cover it or delete it first.
- Ledger-first compaction is already the de facto behaviour, so removing the extractor is behaviour-neutral.
- The ledger's noise is a coupling problem: anything logged to `tool_audit` silently becomes ledger content.
- Persona, scope and prompt contradict each other. Under the repo policy, these are runtime-code bugs.

**Keep**
- Everything in the ledger core.
- Children never run bg_review.
- The dry-run, allowlist-gated shape of the consolidation fork (if curator stays).
- Ledger re-injection only at compaction and load.
- The pure Qt projection layer.
- One secret engine shared by share and telemetry.

**Rethink**
1. Remove the fork's automatic trigger.
2. Remove the extractor branch in compaction.
3. Replace the single-name exclusion in the ledger feed with an explicit inclusion rule.
4. Fix the prompt, scope and example mismatches together with the memory decision.
5. Memory cleanup is mostly deletion.
6. Close-time LLM work, if any survives, needs a durable queue, not a daemon thread.
7. Drop pgvector and `session_context_embeddings` if embeddings go.
8. Drop `tool_rationale`.
9. One exporter, plus the missing leakage tests.
10. Move `reconcile_user_prefs` next to the memory tool.

**Alternatives**
- Background work:
  - A0 (do first): remove the automatic triggers and keep manual commands only;
  - A1: delete the miners;
  - A2: claude_code at close (weak: no schema, dies on exit, spends quota at close);
  - A3: opt-in API extras (split the flag).
- Memory: B1 facts + prefs only / B3 let the CLI's own CLAUDE.md loading own project memory. Do not run both.
- Ledger tool activity:
  - keep per-call nodes;
  - C2: one summary node per turn;
  - C4: no stored tool nodes, rendered at read time from `tool_audit`, deterministic for the cache (simplest).
- Artifacts: files written this turn (capped) rather than an extension list.
- Outcomes: the prompt requires `ledger resolve`/`add result`, keeping the "never copy model prose" invariant, rather than C3 auto-capturing final text.
- Export: D1 merge the vault into share as markdown / D2 delete the vault. Add a seeded-secret corpus test.

**Decisions**
- L1. Consolidation fork: remove the automatic trigger (manual `scigent skills curator run` only) / keep it off the turn path, gated below 80%.
- L2. Skill synthesis every 10 turns: delete / keep behind an API-extras flag.
- L3. Delete the extractor branch in `maybe_compress`, and delete or flip `ledger_sufficient`?
- L4. Split `bg_review_enabled` into subscription and API switches / remove it once the miners are gone.
- L5. Memory model: B1 / B3.
- L6. `user_findings` and `search_findings`: drop / migrate into project_memory as `category='finding'`.
- L7. Remove the sandbox `update_memory` from the host scope (and the orphan infra one), making the ledger the only session-state record?
- L8. Ledger tool activity: per-call nodes / C2 / C4.
- L9. Ledger sources: an explicit inclusion rule?
- L10. Artifact detection: files written this turn / an extension list.
- L11. Outcome capture: prompt-required resolve / C3 final-text nodes.
- L12. Drop pgvector, `session_context_embeddings` and `kernel/embedding.py`? *(Depends on S4.)*
- L13. Exporters: D1 / D2. May any export bypass the redaction choke point?
- L14. Port the TARA_v2 share tests and add a seeded-secret corpus test before any share change?
- L15. Drop `tool_rationale`?
- L16. Broker decisions: traces only / also ledger decision nodes (decision and tool name, no args).
- L17. Fix the host prompt, scope and `ledger.yaml` example together with L5-L7?

### 2.9 Model providers, runtime capacity and throttling

**How it works now**
- **Role table** (router.py:250-281):

  | Role | Provider | Status |
  |---|---|---|
  | worker | `claude_code` (or `api`) | live |
  | reviewer, synth | OpenAI | `synth` used only by `novelty/schemas.py` |
  | extractor | OpenAI gpt-5 | live |
  | classifier, curator | Anthropic API | live |
  | belief | Anthropic API | no caller |

  `router.embed` needs `OPENAI_API_KEY`.
- **`send()`** has a per-vendor `if` ladder across all five providers, and a large `claude_code` `extra` grab bag.
- **Extraction** already has a provider-neutral prose-parsing path (`structured = provider_name == "openai"`).
- **No `claude_code` side calls yet.** Any `claude_code` send needs a resolved Capability (`TypeError` on `None`) and always attaches `scigent_tools`. Pointing side roles at `claude_code` therefore needs a text-only capability and an options variant with no tools.
- **Model picker** is api-only. The provider already takes a per-send `model`.
- **Persistent sessions** are off by default. Reconcile and process rows run only when `persistent_sessions` or a non-legacy fan-out mode is on.
- **Concurrency: three overlapping limiter families.**
  - BG pool counts: 4 per session, 12 global, always on.
  - Fan-out queues: 4 and 16, plus `max_fanout_processes`.
  - The optional RAM semaphore.

  On defaults, 12 one-shot CLIs (about 4.3 GB) plus uncounted host turns can run.
- **Capacity formula.** `compute_caps` double-counts permits that are already held when `avail - reserve` is the binding term. That is common on a 16 GB desktop.
- **`plan_usage`.** Fed from `claude_code` (one-shot and persistent), displayed only in Qt, and drives nothing. Fan-out B drops `RateLimitEvent`.
- **`resource_governor`** is a disk cap only.
- **Corporate leftovers:**
  - NetBird (`netbird.tahoebio.io`, an AWS ARN) runs inside `scigent init` and doctor;
  - DeepSeek's default URL is plain HTTP over the mesh;
  - an AWS SSM org-config store (`init --env`);
  - doctor requires `ANTHROPIC_API_KEY`, while `worker_env` scrubs it so the worker bills the subscription.

**Assessment**
- **Subscription-only is broken at the front door.** Doctor fails, init text demands an API key, and NetBird and SSM assume a Tahoe employee. This is the highest-impact item here.
- **"Route side roles to `claude_code`" is underspecified.** It needs a text-only capability and a prompt-size policy (extractor transcripts up to about 200K tokens). It also means quota spend that must obey the governor: an 80% soft limit that still lets compression run Opus side calls is not a governor.
- **Concurrency is fragmented.** The capacity double count is about a 5-line fix.
- **The model picker is mostly a gating change.**
- **The `api` backend** leaks into tools, suspension and state models (14 files).

**Keep**
- `worker_env`, `proc_tree`, LiveSession (generation rule, fingerprint respawn, recycle and eviction, crash contract).
- The fail-closed capability check, plus `Capability.text_only()`.
- The provider-neutral extraction path.
- `compute_caps`, the semaphore, hysteresis and AIMD (with the formula fixed).
- The BG pool count limiters, as the user-facing "max parallel agents" knob.
- `plan_usage`, `ProviderClient`, pricing for API calls only, `inflight.py`, the strict kill switches and `disk_quota`.
- `worker_processes` and reconcile, ungated from the flags.

**Rethink**
1. Front door: doctor requires "Claude Code CLI authorised" instead; fix the init text; delete NetBird and the Tahoe DeepSeek URL; decide on SSM.
2. Side roles on the subscription through `Capability.text_only()` with `max_turns=1`, obeying the governor, with deterministic fallbacks.
3. Scope the "no Haiku" model floor to the worker, so a cheaper helper model is possible.
4. Collapse roles to worker + helper (+ reviewer); delete novelty with `synth`.
5. Enable the model picker on `claude_code`.
6. One concurrency ladder: count caps always on and surfaced in Settings; the RAM semaphore underneath with `ours + avail - reserve`; count host turns; permit inheritance via `admit(kind, parent_permit=None)`.
7. Exit criteria for persistent sessions by default.
8. The usage governor covers side roles and fan-out.
9. Run process bookkeeping unconditionally.
10. Budget `api` deletion as cross-layer work.
11. Thin the router: a typed `WorkerTurnRequest`, vendor substitution moved into providers.

**Alternatives**
- A: a subscription-only core (recommended).
- B: honest multi-vendor (per-role "needs credential X").
- C: delete `api`.
- D: side calls through the live host (riskiest).
- E: simplest capacity, using count caps with RAM-derived defaults at startup plus a red-pressure pause.
- F: deterministic extraction fallback.
- Usage freshness: piggyback on side-call one-shots, which each emit a `rate_limit_event`.

**Decisions**
- M1. Subscription-only (CLI authorised, no API keys) as the supported default, with doctor and init updated?
- M2. Extraction, compression and curator on the subscription via a text-only capability / API keys as opt-in.
- M3. Allow Sonnet/Haiku for side roles by scoping the "no Haiku" floor to `worker_model`?
- M4. Above the 80% soft limit, skip background side calls in favour of deterministic fallbacks?
- M5. Collapse to worker + helper (+ reviewer), deleting `belief`, `synth` and novelty?
- M6. Delete NetBird, the Tahoe DeepSeek URL and the ARN? Keep DeepSeek as a user-configured OpenAI-compatible endpoint, or delete it?
- M7. Delete the AWS SSM org-config store / keep it as optional?
- M8. Keep Grok as an optional worker vendor / delete it.
- M9. Keep the `api` backend as supported / as an unsupported escape hatch / delete. *(X1.)*
- M10. Enable the per-session model picker on `claude_code`? *(Same as H2.)*
- M11. Concurrency step 1: count caps with RAM-derived defaults / the live RAM semaphore with the fixed formula. Count host turns?
- M12. One `admit(kind, parent_permit)` for every CLI spawn, with permit inheritance and a structural no-bypass test?
- M13. Exit criteria for `SCIGENT_PERSISTENT_SESSIONS` on by default?
- M14. Utilisation freshness on persistent hosts: piggyback / probe / timed recycle / accept staleness.
- M15. Soft and hard triggers on `api` (if kept).
- M16. Park ledger representation: a `checkpoint` kind / a tagged `note`.
- M17. Process bookkeeping always on, including one-shot CLIs?
- M18. Router thinning (no behaviour change)?

### 2.10 Safety, permissions and review gates

**How it works now**
- **Gate structure.**
  - `ToolGate` is at gates.py:781-1594; `build_can_use_tool` at :1596. The throttling plan's :1834 citation is stale.
  - `cheap_decide` is the same `decide` with its collaborators detached.
  - The Layer 2 reviewer is off by default.
- **`soul_check` has three sites:** Layer-0 Bash, the Layer-1 arguments and the human entry. `rm -rf /Users/...` and heredocs containing `plt.show()` are denied at Layer 0.
- **Read side is open.**
  - HARDLINE exfil patterns cover curl/wget piped to a shell, process substitution, and HTTP requests that carry secret env vars.
  - Nothing matches reading secret files.
  - `Read` is auto-allowed, unscoped and unaudited.
- **The output envelope** (`content_guard`) applies only to scigent's own MCP tool results, not to Read, Grep or Bash output.
- **Windows.** Bash runs under Git Bash, so the POSIX regexes mostly apply. The gaps are `powershell -c Remove-Item` and `cmd /c del` invoked from bash. The SDK PowerShell tool is unreachable because of the `tools=` whitelist.
- **Skill gate on `claude_code`.** It marks a manual as loaded even though it was never delivered, so the model never sees it and the trace says it did. Scigent serves its own tools, so the manual could simply be appended to the MCP result.
- **Stale comments** at agent.py:447, 1255 and 6480 still say "api (default)".
- **Knobs.**
  - `unattended`, `bypass_review` and `dry_run` are per-turn kwargs; only `reviewer_enabled` and `fanout_mode` come from env.
  - `--yolo` only skips the off-by-default Layer 2, so it is a no-op.
  - The `role` parameter is dead in about 6 modules.
- **Audit gaps.** Auto-allowed calls write no audit row anywhere.
- **Write containment.** Bash cwd is the artifact dir, which is the only soft containment. Absolute paths and `run_python` bypass the write sandbox.
- **Sizes.** `fuse_scope.py` (1.4k lines, `/dbfs` only); `completion_cycle.py` embeds DESeq2/FDR rubric text in Python.

**Assessment**
- **The real hole is the read side.** Making PreToolUse universal does not protect `~/.ssh` or `.env` by itself. A sensitive-path deny list adds more safety than Layer 1 and `fuse_scope` together.
- **The governance design targets the non-default backend.** Declare `claude_code` the target first.
- **Soul removal is coupled.** It touches three call sites, `programmatic_checks.md`, the prompt-assembly floor string, sync tests and the curator's soul-red signal.
- **SDK constraint:** a PreToolUse `permissionDecision: "allow"` bypasses `can_use_tool`. FanoutGate already returns allow for the Agent rewrite. A universal PreToolUse must never allow, or the broker is skipped.
- **Broker shape.** A tri-state `Decision` is more than needed. Add `ask` only on `GateDecision` via an injected mode policy, and make Layer-0 allow mean "no objection".
- **Write scoping** means little while Bash and `run_python` are open. The honest boundaries are an OS sandbox, or mode-governed `ask`.

**Keep**
- The `tools=` whitelist, the strongest and cheapest control.
- `None` capability refusal.
- The per-turn kwarg autonomy flags (extend this shape).
- command_policy's stance of deleting rather than validating role parameters.
- `cheap_decide`'s construction.
- FanoutGate's fail-closed timeout and its `tool_use_id → agent_id` binding (the broker's grant key).
- Bash cwd = artifact dir.

**Rethink**
1. A read-side sensitive-path deny list.
2. One governance backend (`claude_code`).
3. A universal PreToolUse that never allows.
4. Coupled soul removal.
5. Envelope coverage for builtin output, or a documented MCP-only scope.
6. Delete `--yolo`.
7. Mode-governed write scope; evaluate the Claude Code Bash sandbox, WSL or a container.
8. An audit row for auto-allowed calls.
9. Move the completion-cycle rubric text out of Python, or delete it.

**Alternatives**
- Broker: A, two-state hard layers plus `ask` on `GateDecision` (recommended) / A4, PreToolUse "ask" routing (needs a spike).
- Read side: I1 deny list (about 100 lines, recommended) / I2 scrubbed HOME (breaks git and ssh) / I3 OS sandbox.
- Manual delivery: J1 append to the scigent MCP result / J2 PostToolUse `additionalContext` / J3 at minimum, stop marking manuals loaded.
- Envelope: K1 PostToolUse sanitizer (spike) / K2 document the scope.
- Soul: L1 delete everywhere, with the hard lines kept as prompt guidance only.
- Backend: M1 `claude_code` only / M2 parity matrix (will not be maintained).

**Decisions**
- G1. `claude_code` as the single governance target: retire or adapt the api-only affordances, fix the comments, stop false "loaded" marks.
- G2. Sensitive-path deny list for Read/Grep/Glob and Bash path tokens, plus secret-file reads in HARDLINE?
- G3. A universal PreToolUse (via `cheap_decide`) on the host, never returning `allow` except the audited Agent rewrite?
- G4. Spike: does PreToolUse `ask` route to `can_use_tool`?
- G5. Broker shape: `ask` only on `GateDecision` via an injected `mode_policy` / a full tri-state Decision.
- G6. Which hard denies become `ask` (DANGEROUS, writes outside the roots, Bash and `run_python` in modes 0-1)? Confirm HARDLINE always denies.
- G7. Evaluate the Claude Code Bash sandbox, WSL or a container as the real write boundary, and add the `powershell -c`/`cmd /c` delete patterns meanwhile?
- G8. Soul: delete everywhere (prompt guidance only) / one authored rule pack applied to tool arguments only.
- G9. Envelope for builtin output via PostToolUse / document MCP-only.
- G10. Delete `--yolo`/`bypass_review`?
- G11. Audit rows for auto-allowed calls from the universal hook?
- G12. Layer 2 reviewer: delete / an off-by-default plugin on a subscription transport.
- G13. Completion cycle: delete / generalise, with the rubric moved into markdown.
- G14. `fuse_scope.py`: delete / shrink into the protected-paths list.
- G15. `profile/role.py` and the dead `role` params: delete / keep as a multi-user placeholder.
- G16. Remove the `supervised` profile, the dead `NotebookEdit` branch, and the reviewer personas if G12 and G13 go?

### 2.11 Observability, cost and live evaluation

**How it works now**
- **Telemetry package** (4.7k lines).
  - A SinkRegistry per router, which does nothing with no sinks.
  - JSONL sink (`SCIGENT_TELEMETRY_ENABLE`).
  - Datadog (`DD_LLMOBS_ENABLED`, agentless on by default).
  - OTel (`SCIGENT_OTEL_ENDPOINT`).
  - ddtrace and OTel are not installed here; they come only via the `observability`/dev extras or the Docker image.
  - `events.py` is dead.
  - `model_max_output_tokens` lives in `telemetry/logger.py`, and the kernel and gates import it.
- **Redaction.** `telemetry/redact.py` and `identity.py` are also used by share export, and have no direct tests.
- **Cost.**
  - The router books subscription turns at $0.
  - **FanoutBridge books API-equivalent dollars** for the coordinator and children (fanout_bridge.py:805-1060), without checking billing.
  - `cost_ledger` has no billing column, so one `usd` column mixes the two meanings.
  - Consumers: the Qt rail, the subagent tree, the gateway, livetest, and **the campaign $5 kill switch**. On a subscription that switch trips only on fan-out.
- **Plan usage.** Fan-out B's rate-limit events are dropped (`FanoutBridge.handle_message`), so the 80/95 governor cannot see the heaviest consumer.
- **livetest.**
  - Imports `fcntl`/`pty`/`termios` at module top, so it does not import on Windows, gateway mode included.
  - Cost now comes from the DB, and gateway mode prefers structured results.
  - 29 suites: several generic, many TARA.
  - The Postgres lease matches production (always Postgres).
- **Offline prompt goldens** exist; several are TARA personas.

**Assessment**
- **The biggest issue is cost semantics.** The `usd` column is internally inconsistent, and control logic reads it.
- **Second:** the plan meter is blind to fan-out.
- **Privacy egress** is conditional on dev installs, so it is less urgent.
- **Before slimming telemetry,** move `model_max_output_tokens` out, and keep `redact` and `identity`.
- **Test debt:** zero direct tests for the security-relevant redactor.

**Keep**
- SinkRegistry and the frozen span types.
- `redact.py` as the single redactor (add tests).
- `identity.py`'s exact-value denylist (rename it if you like).
- `worker_env` telemetry hardening.
- The cumulative-to-per-turn cost delta logic.
- `plan_usage`.
- FanoutBridge's no-double-count arithmetic (fix only the labelling).
- livetest's Suite/Case/Expect model, gateway mode, DB-derived cost, preflight, JUDGE_CHECKLIST and the generic suites.
- Offline goldens.

**Rethink**
- Add `billing` and `api_equiv_usd` to `cost_ledger`, set by every writer.
- Feed fan-out rate-limit events into `plan_usage` (a one-line dispatch).
- Move `model_max_output_tokens` to `scigent/model/`.
- Delete `events.py`.
- Gate Datadog behind a scigent flag, with agentless off.
- Make `router._instrument` public.
- Make livetest's pty imports lazy and move the TARA suites out with their personas.
- Remove the Databricks `/Workspace/Users` logic from `share/redact.py`.

**Alternatives**
- Recommended path: fix the ledger and the fan-out feed; move the model table; delete `events.py`, the Datadog sink, `delivery.py` and the extra; keep JSONL + OTel.
- D-lite: JSONL only, with analytics through SQL.
- Option C (DB as truth, telemetry as exporter): only after the ledger is fixed.
- Cost display: lead with plan %, with dollars labelled "API-equivalent" (recommended) / tokens and % only / status quo (rejected).
- livetest: minimal generic, with new suites for broker, modes, steer and park (recommended) / retire in favour of goldens + fakes / Linux-only.

**Decisions**
- O1. Add `billing` + `api_equiv_usd` to `cost_ledger`? Which figure do the Qt rail, the subagent tree and livetest read?
- O2. Campaign cap on subscription: API-equivalent / plan % / disabled. *(Moot if D6 deletes campaigns.)*
- O3. Feed fan-out B's `RateLimitEvent` into `plan_usage`?
- O4. Use per-turn API-equivalent spend as a leading indicator between rate-limit samples?
- O5. Off-box export: Datadog with an opt-in / OTLP only / JSONL only.
- O6. Verbose body capture: off-box allowed / local only.
- O7. Move `model_max_output_tokens` to `scigent/model/` first?
- O8. Delete `events.py`; port or remove the obs extras?
- O9. Direct unit tests for `redact.py`/`identity.py` before any telemetry work?
- O10. Source of truth: kernel spans / DB stores with telemetry as an exporter. Make `_instrument` public?
- O11. Model a CLI turn as one `worker_turn` span (only if an off-box consumer exists)?
- O12. TelemetryLogger: one rotating file per process / leave as is.
- O13. livetest: official live harness (lazy pty, gateway default, PG lease, Claude Code judge) / retire.
- O14. Delete or archive the TARA suites, fixtures and persona goldens together with the persona decisions?
- O15. Which generic live suites first: broker timeout, autonomy modes, steer, soft/hard park, fan-out accounting, compaction + resume?

### 2.12 Configuration, credentials, CLI and packaging

**How it works now**
- **Config.** `config.py` (1.8k lines). `ScigentConfig` uses env-reading default factories; there are about 117 `from_env()` call sites and 7 validators. `database_url` returns `SCIGENT_DATABASE_URL` verbatim when it is set.
- **Kill switches.** All default off/legacy. **The launcher's `child_env` sets none of them**, so the desktop ships the all-off legacy cell.
- **`api` gating.** About 26 `worker_backend == "api"` branches gate kernel tool dispatch and runtime controls.
- **Credentials.**
  - `resolve.py` is env-only.
  - `vault.py` holds three `NotImplementedError` stubs.
  - The org/SSM tier needs `boto3`, which is a dev-only dependency, so no shipped install can run it.
- **Env loading.**
  - `maybe_autoload_env`: the nearest `.env` walking up from cwd (setdefault), then `<SCIGENT_HOME>/.env`, then `hydrate_environ`.
  - The walk-up exists for `scigent worktree`.
  - On desktop, launcher-owned keys win.
- **[bug, also for the audit]** `SCIGENT_DATABASE_URL` is in `_OWNED_KEYS`. It is scrubbed but never set, so an agent-written `SCIGENT_HOME/.env` can re-inject it and repoint the core's database. Every other unowned key (kill switches, backend, base URLs, `ANTHROPIC_*` endpoints, all `SCIGENT_*`) is also file-settable, and all `SCIGENT_*` are forwarded to the worker.
- **Doctor and init** require `ANTHROPIC_API_KEY`; `DEV_PG_HOST` is a Tahoe RDS host. `setup.py`'s docstring contradicts itself about the default backend.
- **CLI** (1.5k lines). Eleven sub-apps, with eager imports of `reasoning`, `schedulers` (campaigns) and the code analyzer.
- **Launcher.** Keychain secrets, a private PG, and the order chdir → env → import. `secrets_store.py` refuses `SCIGENT_HOME/.env` as agent-writable.
- **Stale naming:** "SCIGENT v2 — Autonomous Research Agent", "multi-tenant runner", "CLI/Web".
- **Tests** cover only the capacity knobs and doctor rows.

**Assessment**
- **The `.env` threat** is narrower than feared on desktop but real: the DB redirect plus injection of every flag and endpoint. Fix it by making ownership real, or by not autoloading on the product path.
- **Subscription-only touches three things:** role calls, embeddings and the api-only kernel features.
- **The org tier is already dead in shipped builds.**
- **The cheapest kill-switch lever is the launcher**, not the core defaults.
- **A settings file in `SCIGENT_HOME` would repeat the `.env` mistake**, because autonomy mode and budgets are privilege-bearing. Settings must live outside the agent's write reach.
- **Walk-up and worktree** are one decision.
- **The CLI can only join the desktop install through the launcher**, because it needs the port, password and keychain.

**Keep**
- Reject-never-clamp validators and strict boolean/choice parsing.
- The `worker_backend` / `api_worker_provider` split.
- `worker_env.py`.
- `child_env` ownership (enforce it).
- `SCIGENT_DISABLE_ORG_HYDRATION`.
- `secrets_store`.
- The private PG setup.
- Launcher ordering.
- Pinned versions, `DISABLE_AUTOUPDATER`, `versions.env`.
- Atomic 0600 `.env` writes and the merge semantics.
- Doctor as one structured-check command.

**Rethink**
1. Real launcher ownership plus a lock marker that skips `.env` autoload on desktop, with a hostile-`.env` test and an "every owned key is set" test.
2. Bless the target cell in `child_env` first.
3. Decide the api-only features first.
4. Delete the org/AWS tier.
5. Settings outside `SCIGENT_HOME`, added as one precedence layer inside `maybe_autoload_env`.
6. Walk-up and worktree together.
7. Doctor and init accept the active backend's credential.
8. CLI through the launcher.
9. Prune the CLI's eager imports along with its verbs.
10. Delete `vault.py`; rename the `vault` CLI.
11. Naming.
12. Focused tests.

**Alternatives**
- Settings: A1' a launcher-config-dir TOML or DB table as one precedence layer (recommended) / A2 freeze config across 117 sites (later, if ever) / A3 `SCIGENT_HOME/settings.toml` (rejected).
- Kill switches: B0 set them in `child_env` now (recommended), then B1 flip core defaults and delete legacy.
- Env trust: C0 a lock marker plus every owned key set (recommended) / C1 SecretStore as the only source / C2 an allowlist.
- Org tier: D1 delete (recommended) / D2 an out-of-tree plugin.
- CLI: E1' a client of the install via the launcher (recommended) / E2 a separate dev instance.
- Vendors: F-a SDK subscription for role calls, embeddings decided with v2, `api` kept only until its features are ported or dropped (recommended) / F-b optional and degrading.

**Decisions**
- P1. **Fix now:** the launcher sets every owned key, and desktop boot skips `.env` autoload via a lock marker?
- P2. Kill switches, staged: `child_env` sets persistent=1, capacity_manager=1, fanout=auto now; flip core defaults later; delete legacy and the matrix after a release. Keep an all-off emergency cell meanwhile?
- P3. Per flag (`fanout_review`, `fanout_park`, `fanout_single`, `session_fork`, `session_resume_after_restart`): default-on or delete.
- P4. The api-only kernel features: port to `claude_code` / drop with `api` / keep `api` as a second product. *(X1.)*
- P5. Role models: through the SDK subscription / optional and degrading / removed. *(X2.)*
- P6. Embeddings: a bundled local model / BM25-only as a first-class mode / require OpenAI. *(X2, S4.)*
- P7. Delete the AWS org tier and the Tahoe defaults now?
- P8. Persisted settings location: launcher config-dir TOML / DB table written only by UI and broker.
- P9. Freeze one config object per process: wanted / not needed.
- P10. CLI role: a launcher-routed client of the install / a separate dev instance / dev inspection tools only.
- P11. CLI verbs: keep ask, chat, sessions, projects, tools, skills/curator, delegation, doctor; remove analyze, role, findings, campaign, reasoning; move worktree and livetest under `dev`; rename `vault`?
- P12. Walk-up `.env`: behind a dev flag set by worktree / replaced by an explicit export.
- P13. Doctor and init accept OAuth or `claude login`?
- P14. `scigent[document]` out of core into an extra?
- P15. Keep bundling the Claude Code CLI (about 330 MB, pinned) / require a user install.
- P16. Upgrade plan before external users: none / a version check / a split runtime and app layer. Who owns the PG major upgrade?
- P17. Rename now or at first release (`~/.scigent_v2`, `TARASessions`, `bio.tahoe.scigent`, package docstring, SOFT refs)?
- P18. Delete `docker/scigent_base_img` / keep a generic headless image.

---

## Part 3. Cross-system themes

### 3.1 Two backends, half migrated

The single largest source of design debt. Features built for `api` either do not run on `claude_code` or run wrongly there:

| Feature | What happens on `claude_code` |
|---|---|
| loop-head checks | fire once per 120-step CLI turn |
| steer | silently delayed, out of order, can be lost |
| the 300 s dispatch timeout | does not exist |
| runtime controls and the model picker | hidden |
| the skill gate | marks manuals loaded without delivering them |
| advisory delivery | not delivered |
| documents tools | refused on the seam |
| comments | still say "api (default)" |

The `api` code spans 14 files: kernel, tools, suspension, state models and config. Every throttling-plan feature would otherwise need building twice. Declaring `claude_code` the only backend (X1) is the decision that simplifies the most.

### 3.2 "Subscription only" is not true anywhere yet

Paid or key-dependent calls on the default path:
- extractor and reviewer (OpenAI);
- curator, classifier and belief (Anthropic API);
- synth (OpenAI, report-era);
- embeddings (OpenAI);
- novelty (Anthropic API);
- Tavily web tools.

Front-door contradictions:
- doctor requires `ANTHROPIC_API_KEY`;
- the launcher prompts for `OPENAI_API_KEY`;
- the init text says an API key is required.

In the other direction, the weekly curator fork silently spends subscription quota on the turn path with no governor check.

A single plan (X2) should cover:
- a text-only `claude_code` helper capability;
- deterministic fallbacks;
- governor-aware side calls;
- an embeddings decision;
- doctor and init fixes.

### 3.3 TARA residue that shapes behaviour, not just names

Behaviour-changing residue (fix first):
- the soul entry gate and the Bash gate;
- the brief-era authority regex;
- the biology host prompt, soul, L9 and persona text;
- the `report_reviewer` schema;
- completion review (DESeq2/FDR rubric in Python);
- campaigns;
- dead intent labels;
- `awaiting_late_return`;
- `/dbfs` `fuse_scope`;
- the dataset catalog;
- NetBird, SSM and the Tahoe URLs;
- Linear to the Tarabot workspace;
- `TARASessions`;
- a `bio_tools` package name holding generic plumbing.

Naming-only residue (later): `BriefRuntimeContext`, `~/.scigent_v2`, `bio.tahoe.scigent` and SOFT-ticket comments.

### 3.4 Coupling hot spots

Places where an obvious cleanup breaks something far away:

| Coupling | What breaks |
|---|---|
| The gateway reads `agent._pending_queue` directly | busy-mode is a cross-module contract with no interface |
| `tool_audit` doubles as an event bus | anything logged there becomes ledger content |
| The host prompt's FUSE and Communication paragraphs are parsed by prefix | deleting FUSE breaks every `delegate_worker` prompt |
| `report_reviewer` | tied to a strict JSON schema at about 5 code sites |
| `plotting.py` parses a skill markdown file | moving the skill breaks plotting |
| `model_max_output_tokens` lives in telemetry | the kernel imports it |
| share imports `telemetry.redact`/`identity` | slimming telemetry breaks share export |
| `get_state_db()` migrates as a side effect | a path helper can run DDL |
| the walk-up `.env` serves only `scigent worktree` | removing it breaks worktree isolation |
| the sandbox owns `update_memory` | moving execution breaks memory |
| campaigns | span tool, scheduler, two tables, CLI, a skill line and a kill switch on mixed-meaning `usd` |

### 3.5 Flags and comments that claim more than the code does

- `SCIGENT_FANOUT_REVIEW` and `SCIGENT_FANOUT_PARK` claim features B does not implement.
- `_DEPTH_CAP` is "pinned" by a test that does not exist.
- An unauthorized resolver is "guarded" by a test that does not exist.
- `exposure.py` and `capability_policy` cite tests that were never ported.
- The soul claims to apply to "every LLM call".
- The compression docstring claims session rotation.
- `--yolo` is a no-op.
- The repo CLAUDE.md requires a duplication allowlist and ratchet that are not in `minimal_harness`.

Policy suggestion: when a port drops a test, either port it or delete the claim and the code it guarded.

### 3.6 The least-tested code is the default path

Untested on the default path:
- the kernel loop on `claude_code`;
- the legacy child rail (doubled even in the flag matrix);
- registry, MCP handler and cache;
- redaction (`redact.py`/`identity.py`);
- env autoload;
- three unexecuted migrations.

The enabling investments are a scripted fake `LiveSession` and fake router (K12), share redaction tests (L14, O9), and a real-Postgres CI job (S1/A0). Deletions need little testing. Merges and refactors need these first.

### 3.7 Missing generic extension points

| Need | What exists today | Cheapest step |
|---|---|---|
| Domain content per persona | L3 reference cards (missing dir) | configurable dir + owner-tagged cards |
| Domain tools | credential/package gates | `pack:` tag + `enabled_packs` + no-leak test |
| External MCP servers | blocked by `strict_mcp_config` | a scigent-owned lane with scoping and an untrusted label |
| Persisted settings | env only | one precedence layer read from outside `SCIGENT_HOME` |
| Agent inbox | private deque | public `enqueue`/`has_pending`/`pop_seed`/`sweep` |
| Lineage | 4 depth policies | one uncapped, cycle-guarded primitive |
| Code persona / graph code access | `analyze_code` denylisted | a `code` persona with the analyzer exposed |
| Kernel embedding by other hosts | `session_host.contract` only | decide K11 before building anything |

### 3.8 Where the throttling plan lands

| Plan element | Landing point today | Prerequisite found by this review |
|---|---|---|
| Steer via `client.query` | none (kernel slot invisible to the drain; host always queues) | H1/K2: host steer route + live client write + transcript + pending coverage |
| Permission broker | `build_can_use_tool` (gates.py:1596, not :1834) | G3 universal PreToolUse that never allows; H3 lock-release rule; G1 single backend |
| 60-min timeout then deny | inside `run_turn` under the session RLock | stop, interrupt and park resolve pending rows first (H3) |
| Ancestor grants at any depth | `session_ancestors` silently caps at 10 | S5 one lineage primitive, or D1 depth 1 makes it "host grants" |
| Four autonomy modes | `RealCore._throttle` in memory; `additional_context` has no producer | H5/P8 persisted outside `SCIGENT_HOME`; K7 text vs enforcement; `worker_max_turns` per mode |
| Soft 80% / hard 95% | `plan_usage` displays only; fan-out events dropped | O3 feed fan-out; M4 side calls obey it; K8 park primitive; L1 stop the hidden curator spend |
| RAM policies | three limiter families; formula double-counts; host turns uncounted; inline grandchildren unparkable | M11/M12 one admission ladder; D1 depth; E4 `run_python` out of the host process |
| Wake policy | wakes run unconditionally | H4 `decide_wake()` at enqueue |

**Tension to resolve:** "ancestor grants at any depth" and "steer every live session in the tree" assume multi-level trees. The cheapest correct system (D1, depth 1) makes those trivial, but it contradicts the plan's wording.

---

## Part 4. Consolidated decision list (ordered by impact)

Each item: the question, the options, a recommendation, and the per-system IDs it covers.

### Tier 1: foundations (decide first; most other decisions depend on these)

**X1. Single backend.** Keep the `api` worker backend as supported / as an unsupported escape hatch / extract it to `kernel/api_engine.py` / delete it.
*Recommendation:* declare `claude_code` the only governed backend now. Move documents (T1), the model picker (H2/M10) and manual delivery (G1/J1) onto the MCP and `claude_code` path. Then delete `api` (26 branches, 14 files, about 3.3k lines). No TurnEngine protocol.
*Covers:* K1, T7, M9, P4, G1.

**X2. Subscription-only, end to end.**
- Side roles: text-only `claude_code` helper / deterministic only / keep API keys as opt-in.
- Embeddings: local model / BM25-only / OpenAI.
- Doctor and init: require CLI authorisation / keep the API key requirement.

*Recommendation:*
- Add `Capability.text_only()` as a governor-aware helper (Sonnet or Haiku, with the model floor scoped to the worker), with deterministic fallbacks above 80%.
- Delete `synth`, `belief` and novelty. Turn the classifier and extractor deterministic where a fallback exists.
- Make embeddings BM25-only until embedding v2 decides on a local model.
- Make doctor and init require "CLI authorised". Remove the launcher's OpenAI prompt.

*Covers:* K4, M1-M5, P5, P6, P13, S4, L12.

**X3. Child execution and depth.**
- Depth: 1 / multi-level with one counter.
- Substrate: B/Q-11 / legacy / both / native only.

*Recommendation:* depth 1 and converge on B. Delete completion review and the pretend flags now. Ship park and steer on B before deleting legacy. Requires the owner to amend the plan's "any depth" wording, or to reject this and fund a cross-substrate depth counter plus a fix for inline CLI stacking.
*Covers:* D1-D4, D8, H6.

**X4. Throttling primitives.** Steer, broker, park, autonomy mode, wake policy.
*Recommendation:*
- Real steer via `client.query()` (fall back to the queue with a "degraded" flag until it exists).
- Broker F1 inside the turn, with the lock-release rule.
- Universal PreToolUse that never allows.
- `ask` only on `GateDecision`.
- `park` = interrupt + model-free ledger checkpoint + paused status.
- Autonomy mode persisted outside `SCIGENT_HOME`.
- `decide_wake()` at enqueue.

*Covers:* K2, K7, K8, H1, H3-H5, G3-G6, P8, M16.

**X5. Generic model-facing surface.**
- Entry/Bash soul gate: delete / per-pack / keep.
- Advertised tools: "works or hidden" rule / status quo.
- Domain content: cards + optional skill set / pack loader now.

*Recommendation:*
- Delete the domain and authority regexes at all three sites, as one coupled change: prompt text, floor string, sync tests, curator signal.
- Adopt the "works on subscription or hidden" structural test.
- Configurable soul and card paths. Bio skills to an optional set. Host prompt rewrite with shared units.

*Covers:* K5, C1-C4, C6, C7, C12, E1, E3, G8.

**X6. One migration owner.** Every process may migrate / only the launcher (after a backup), with everything else verify-only.
*Recommendation:* the launcher only, now (A0: about 100 lines plus a real-PG CI job). Defer the engine choice until S2 is answered.
*Covers:* S1, S3.

### Tier 2: correctness and safety of the shipped product

**X7. Desktop env trust (bug-grade).** Set every owned key and add a lock marker that skips `.env` autoload / an allowlist / status quo.
*Recommendation:* the lock marker plus owned keys set, with hostile-`.env` and owned-keys tests. *Covers:* P1.

**X8. Read-side safety.** A sensitive-path deny list / scrubbed HOME / OS sandbox.
*Recommendation:* the deny list via the universal PreToolUse, plus secret-file reads in HARDLINE, then evaluate the Claude Code Bash sandbox. *Covers:* G2, G7, G9, G11.

**X9. Documents on the default backend.** Fix the MCP seam / withdraw the tools and `scout`.
*Recommendation:* fix the seam (project context from the dispatch binding, MCP image blocks), hide the tools until then, and correct the refusal text. Then make Docling a lazy extra. *Covers:* T1, E2, E13, P14.

**X10. Hidden quota spend.** Weekly curator fork automatic / manual only; skill synthesis on / off; compaction extractor keep / delete.
*Recommendation:* manual only, synthesis off, extractor branch deleted (behaviour-neutral today). *Covers:* L1-L4, C9.

**X11. Cost semantics.** Add `billing` + `api_equiv_usd` / tokens and plan % only / status quo.
*Recommendation:* add the columns, lead the UI with plan %, and label dollars "API-equivalent". Feed fan-out rate-limit events into `plan_usage`. *Covers:* O1-O4, D9.

**X12. `run_python` execution.** Keep in-process / subprocess-only / killable child process charged to capacity.
*Recommendation:* move `update_memory` out first. Then a per-session child with RSS polling. Treat Bash holders' jails as non-boundaries. *Covers:* T5, E4-E6.

**X13. Concurrency governor.** Count caps with RAM-derived defaults / the live semaphore with the fixed formula; count host turns; one `admit()`.
*Recommendation:* count caps now, surfaced in Settings. The semaphore with `ours + avail - reserve` once persistent sessions are on. One `admit(kind, parent_permit)` with a no-bypass test. *Covers:* M11-M13, M17, P2.

**X14. Kill-switch cell.** Leave the desktop on all-off legacy / set the target cell in the launcher now.
*Recommendation:* launcher first, with an emergency all-off cell, then core defaults, then delete legacy. Depends on X3. *Covers:* P2, P3.

**X15. Lineage and workspace.** Four depth policies / one primitive; recompute paths / store them at creation.
*Recommendation:* one uncapped, cycle-guarded primitive (needed by the broker). Store the path at creation and drop the user name and `TARASessions`. *Covers:* S5-S8.

### Tier 3: simplification (mostly deletion; low risk)

**X16. Campaigns and novelty.** Delete / replace with a skill / plugin.
*Recommendation:* delete both (tool, scheduler, tables via migration, CLI, intent branch, the `hypothesis_pipeline.md` line, novelty package, `synth`). *Covers:* D6, E11, E12, O2, K10.

**X17. Memory model and ledger feed.** B1 facts + prefs / B3 the CLI's CLAUDE.md; per-call nodes / summary / read-time render; exclusion / inclusion rule.
*Recommendation:* B1, delete `user_findings`/`search_findings` and the sandbox and infra `update_memory`, C4 read-time tool activity, an explicit inclusion rule, artifacts as files written this turn, and fix the prompt, scope and example together. *Covers:* L5-L11, L17, T6.

**X18. Tool cache and literature.** Keep the cache in core / move it into an optional literature pack.
*Recommendation:* the pack, with core keeping the size cap plus spill-to-file. Delete BM25F. *Covers:* T2, T8, E9.

**X19. Dead code sweep.** Delete or keep:
- `infra.py` + uvicorn + the `mcp_server:` field;
- the unauthorized resolver;
- `events.py`;
- `external/ct`;
- `figure_quality`;
- the dataset catalog;
- `static_lint` params;
- `fuse_scope`;
- `awaiting_late_return`;
- `_DEPTH_CAP`;
- heartbeats and replay no-ops;
- `vault.py` stubs;
- `--yolo`;
- the `role` params;
- `tool_rationale`;
- the `supervised` profile;
- `NotebookEdit`;
- markers.

*Recommendation:* delete, each in its own small change, with migrations where persistence is touched. *Covers:* T3, T4, E14, E15, D7, D14, H10, G10, G14-G16, L15, O8, P7.

**X20. Corporate and cloud leftovers.** Delete or keep:
- NetBird;
- the Tahoe DeepSeek URL and ARN;
- the SSM org tier;
- `DEV_PG_HOST`;
- the Tahoe Linear IDs;
- the Databricks image and redaction logic;
- the AWS `credentials.py`;
- `worktree` and `schema_lease` in the product.

*Recommendation:* delete, and move the dev tools under `scigent dev`. *Covers:* M6-M8, P7, P18, S12, E10.

**X21. Review machinery.** Delete Layer 2, the completion cycle and `report_reviewer` / generalise them.
*Recommendation:* delete completion review and Layer 2 now. If verification is wanted later, rebuild it once on B as a SubagentStop hook with a ledger-shaped schema (`completion_reviewer`). *Covers:* D5, G12, G13, C8.

### Tier 4: structure and hygiene (after the above)

**X22. Tests first.** Fake `LiveSession` kernel harness, share redaction ports, a seeded-secret corpus, redact/identity unit tests, registry and handler tests, the prompt-duplication ratchet.
*Recommendation:* yes, before any merge or refactor. Not needed for pure deletions. *Covers:* K12, C14, L14, O9, T12.

**X23. Public seams.** An agent inbox API, every Qt call routed through SessionHost, `router.instrument` made public, `session_state` read model, `Gateway` narrowed.
*Recommendation:* yes, small and incremental. *Covers:* K9, H9, H12, O10.

**X24. Big-file splits.**
- `runner.py`: WakeDelivery, SessionLifecycle, AgentCache.
- `spawn.py`: after X3.
- `db.py`: share, then memory, then lease.
- `agent.py`: falls out of X1.
- The router: typed request.

*Recommendation:* sequence each split after the decision that deletes its dead parts. *Covers:* H11, D13, S9, M18.

**X25. Settings, CLI and naming.**
- Settings: one precedence layer outside `SCIGENT_HOME`.
- CLI: a launcher-routed client, verbs pruned.
- Walk-up `.env`: tied to worktree.
- Naming: at first release.
- Packaging: CLI bundling, upgrade plan.

*Recommendation:* as stated in 2.12. *Covers:* P8-P12, P15-P17, H8.

**X26. Extensions and code access.** External-MCP lane, plug-in root, a `code` persona with `analyze_code`, native Q-11 AgentDefinitions as the default.
*Recommendation:* do the `code` persona early (it serves the graph-code-access plan). Make Q-11 the default once X3 is settled. Build the external-MCP lane as its own project with an "untrusted" label in the broker. *Covers:* C10, C11, T9, E8, K11.

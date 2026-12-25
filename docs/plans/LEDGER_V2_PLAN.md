# Ledger v2: structured replies, contract units, async contract checks

Status: plan (2026-12-24). Base: commit c5c9b25 plus the uncommitted throttling and code-dev work in the
tree. Alembic head at planning time: `a3f7c2e9d4b1`.

This file orients the builders. Per CLAUDE.md, current behaviour is established from source, not from
this file. Re-read every file before you edit it: other work is landing in the same tree. Do not
commit. Do not revert changes you did not make.

Global rules for every builder:

- LF line endings (`.ps1` files use CRLF).
- No real model calls anywhere. Tests mock the SDK, the CLI and the router.
- Never print credentials.
- Model-facing text has exactly one authored home. That covers prompts, prompt units and JSON-schema
  descriptions. Compose it at a named seam; never copy it.
- Features never check provider names. Read `ProviderCapabilities`, or go through the router contract.
- Run `ruff check` and `ruff format` on every file you touch.
- Python: `C:/Users/parth/AppData/Local/Temp/claude/s/113186035242/scratchpad/devenv/Scripts/python.exe`.
  Never run venv or pip on it. Never delete or replace any file inside that environment.
- Qt tests need `QT_QPA_PLATFORM=offscreen` and `QT_QPA_FONTDIR=C:/Windows/Fonts`. The `tests/qt`
  timing-gate failures are known and come from CPU load. Do not chase them.

---

## 0. Binding design (decided with the user)

1. **What the ledger holds.** The ledger records ideas explored, questions, and contracts. It is
   pre-context for when the context fills. Delegations live in the Subagents tab. Tool-call nodes and
   delegation nodes leave the ledger graph.
2. **Every root-session assistant turn returns a structured reply envelope** through
   `ClaudeAgentOptions.output_format={"type":"json_schema","schema":...}`. The CLI flag is
   `--json-schema` and the result lands in `ResultMessage.structured_output`.
   - Property order is `kind`, `msg`, `info`.
   - `kind` is one of `criteria`, `result`, `sub_result`, `update`, `issue`, `question`.
   - `msg` is the reply the user sees.
   - `info` is an array of strings, usually empty. For `kind=criteria` it holds the acceptance
     criteria. For `kind=result` it holds evidence pointers.
3. **The brain is stateless; the graph decides.** The model never says "new" or "update". Section 4
   gives the deterministic state machine.
4. **Live streaming.** The extractor finds the `"msg"` value inside the streamed JSON and streams its
   characters to the UI as they arrive (section 5).
5. **Met/unmet at switch-over.** Deterministic evidence checks run first. Then one async, batched,
   cheap call goes to router role `contract`, governed by the usage governor: defer above the soft
   limit, skip above the hard limit. Verdicts are appended, never edited in place (section 6).
   `claude_code.wire_model` must not append `[1m]` to Haiku models.
6. **Pre-context.** Open units render in full. Closed units render as one-liners (section 7).
7. **Fallback.** A missing or invalid envelope means a plain reply with no ledger effect. Support is a
   `ProviderCapabilities` flag. Root sessions only (section 8).
8. **Calm-at-rest UI.** No dashed borders anywhere. Colours come from the theme. Status uses the
   existing accent / green / red / gray dot scheme (section 9).

---

## 1. Streaming spike: findings (no live call)

Sources read: `claude_agent_sdk` 0.2.201 in the devenv (`types.py`, `_internal/message_parser.py`,
`_internal/transport/subprocess_cli.py`), and strings from the bundled CLI binary
`_bundled/claude.exe` (Claude Code 2.1.354; it is a native binary, not a `cli.js`).

### 1.1 How structured output is produced: a forced `StructuredOutput` tool call

- The SDK only turns `output_format` into `--json-schema <schema json>`
  (`subprocess_cli.py:1030-1039`). It reads the result from `ResultMessage.structured_output`
  (`message_parser.py:324`).
- For the main agent loop, the CLI implements the schema as a tool named **`StructuredOutput`**.
  Evidence from the binary's strings:
  - the tool description, verbatim: "Use this tool to return your final response in the requested
    structured format. You MUST call this tool exactly once at the end of your response to provide
    the structured output.";
  - the tool result: "Structured output provided successfully";
  - validation errors: "StructuredOutput schema mismatch: Output does not match required schema";
  - stop-hook enforcement, a nudge and a retry cap: "StructuredOutput enforcement failed", "completed
    without calling StructuredOutput (after in-conversation nudge)", "Failed to provide surviving
    structured output after N attempts".
- Native API structured outputs (`output_config.format`, beta `structured-outputs-2025-12-15`) appear
  only on the CLI's side-query path, where a refusal falls back to `tool_choice auto`. The main turn
  uses the tool.

**Consequence.** A schema turn ends with an assistant message containing a `tool_use` block named
`StructuredOutput`. Its `input` is the envelope object. A synthetic `tool_result` follows, and then
the `ResultMessage` carries `structured_output` (the dict). `ResultMessage.result` is not the reply.

### 1.2 Live streaming: yes, via `input_json_delta`

- `include_partial_messages=True` makes the SDK emit `StreamEvent` with
  `event = <raw Anthropic stream event>` and `parent_tool_use_id`.
- The `StructuredOutput` call therefore streams as standard events:
  1. `content_block_start` with `content_block.type == "tool_use"` and `name == "StructuredOutput"`;
  2. `content_block_delta` events with `delta.type == "input_json_delta"` and `delta.partial_json`;
  3. `content_block_stop`.
- The CLI sets `eager_input_streaming` on tools (fine-grained tool streaming). The evidence is
  `markEagerInputStreamingRefused` and "Tool input will arrive whole, not streamed" on refusal. With
  eager streaming the `msg` value arrives in small chunks. If a model refuses eager streaming, the
  JSON can arrive as one large chunk at block end. The extractor works either way; the stream is just
  less live in that case.
- `text_delta` events also arrive for ordinary text blocks. We do not use them: text keeps streaming
  per `TextBlock` exactly as today, so nothing is streamed twice.

### 1.3 Interaction with tool-use turns and the existing plumbing

- **Intermediate narration.** Assistant text between tool calls still arrives as `TextBlock`. The
  current reader in `claude_code.py` (`WorkerSession._handle_stream_message`) streams those blocks;
  keep that. Each tool call closes the live text segment in `core/wire.py`, so the `msg` stream opens
  its own segment after the last tool call. At turn end, `transcriptReset` re-reads the persisted
  transcript, whose assistant text is the envelope `msg`. That makes the persisted `msg`
  authoritative over whatever was streamed.
- **Both send paths share one reader.** The one-shot `WorkerSession._run_async` and the persistent
  `LiveSession` (`worker_process.py`, via `binding.on_message` -> `ws._handle_stream_message`) both go
  through `_handle_stream_message` and `_StreamState`. The extractor hooks in there once. The live
  path calls the async `on_message` inside the loop, so `StreamEvent` handling must stay cheap. Post
  through `st.emit` only when `msg` characters were produced.
- **Subagents.** In-host subagent traffic carries `parent_tool_use_id`. Ignore every `StreamEvent`
  and `StructuredOutput` block whose `parent_tool_use_id` is set. `worker_process._is_delegate_message`
  already routes those to the agent router.
- **Permissions (this is a hazard).** `StructuredOutput` is a CLI tool. It must not be blocked by:
  - `--tools`: `ClaudeAgentOptions.tools = sorted(capability.builtins)`. The positive allowlist may
    drop it, so add it.
  - `can_use_tool`: the kernel gate would see an unknown tool. Put it in `allowed_tools`, which
    resolves before `can_use_tool`.
  - the Q-11 PreToolUse trampoline: `LiveSession._host_builtin_denied` denies main-thread builtins
    outside `host_builtins`, so whitelist `StructuredOutput` on the main thread.
  - `disallowed_tools`: it must never be listed there.
- **Fingerprint.** `output_format` and `include_partial_messages` are already in
  `worker_process._FINGERPRINT_FIELDS`. Root sessions always send both, so the process is stable.
  Flipping either one recycles the process, which is correct.
- **Memory.** `LiveSession._read` appends every message to `out["messages"]`. Do not retain
  `StreamEvent`s there; a long reply produces thousands of them.
- **Steers.** A steered turn can end with several `ResultMessage`s, and each carries its own
  `structured_output`. Collect them in order. The text is the `msg`s joined by `"\n\n"`, which matches
  today's result-text joining. Streaming resets per result.
- **Schema retries.** If the CLI rejects an envelope and the model calls `StructuredOutput` again
  within the same result, stream only the first attempt. The persisted text at turn end is
  authoritative.

### 1.4 Confidence and fallback

The finding is confident: the tool mechanism and the `input_json_delta` streaming come straight from
the SDK source and the CLI strings. Three things cannot be verified without a live call:

- the exact chunking of `msg`;
- whether `--tools` filtering hides `StructuredOutput`. We add it explicitly anyway.
- what `ResultMessage.result` contains in schema mode. We never rely on it when the envelope is valid.

Fallback (always on): if no valid `structured_output` arrives, the turn is a plain reply. Its text is
today's `result_text or joined TextBlocks`, and nothing touches the ledger. If a `StructuredOutput`
tool block arrives with no prior `StreamEvent`s (partials off or unsupported), the reconcile step
emits the block's `input["msg"]` in one piece (section 5.3).

A manual live probe, kept out of CI, is listed in section 10.

---

## 2. The envelope schema: single authored home

**Home:** `scigent/prompts/reply_envelope.schema.json`. That file is the only place the descriptions
are authored. It is loaded by `scigent/model/reply_envelope.py`, which sits in the model layer so the
provider, the router and the kernel can all import it.

```json
{
  "type": "object",
  "properties": {
    "kind": {
      "type": "string",
      "enum": ["criteria", "result", "sub_result", "update", "issue", "question"],
      "description": "What this reply is. criteria: you are stating or revising the acceptance criteria for the work the user asked for; put one criterion per item in info. result: the asked-for work is done or the answer is ready; a quick answer needs no criteria first. sub_result: one part of the work is done and more follows. update: a progress note while work continues. issue: a problem or blocker you hit. question: you need the user's answer before you can go on."
    },
    "msg": {
      "type": "string",
      "description": "Your complete reply to the user, in Markdown. This is the only text the user sees."
    },
    "info": {
      "type": "array",
      "items": {"type": "string"},
      "description": "Items for the system, usually empty. kind=criteria: one acceptance criterion per item. kind=result or sub_result: evidence pointers that show the work (workspace file paths, code region ids, test ids such as tests/test_x.py::test_name). Otherwise leave it empty."
    }
  },
  "required": ["kind", "msg", "info"],
  "additionalProperties": false
}
```

Builders may polish the wording, but only in this file. A structural test pins three things: the key
order `kind, msg, info`; the enum equal to `REPLY_KINDS`; and that no other source file contains the
description strings.

`scigent/model/reply_envelope.py` (B2) is the interface everyone codes against:

```python
REPLY_KINDS: tuple[str, ...]                 # read from the schema's enum (one home)

@dataclass(frozen=True, slots=True)
class ReplyEnvelope:
    kind: str                                # in REPLY_KINDS
    msg: str
    info: tuple[str, ...]
    def as_dict(self) -> dict[str, Any]: ... # {"kind","msg","info":[...]} in schema order

def reply_schema() -> dict[str, Any]         # deep copy of the loaded schema (cached load)
def output_format() -> dict[str, Any]        # {"type": "json_schema", "schema": reply_schema()}
def parse_envelope(obj: Any) -> ReplyEnvelope | None
    # obj: a dict, or a JSON string. Validates the type, kind in REPLY_KINDS, msg a str, info a list
    # of str (non-str items -> invalid). Strips nothing semantic; trims info items and drops empty
    # ones. Any problem -> None. Never raises.
```

**Wire keys:**

- `extra["reply_schema"]` (a dict): the kernel asks for an envelope on this send.
- `ProviderResponse.reply_envelopes` and `ModelResponse.reply_envelopes` (`list[dict]`, default
  `[]`): the validated envelopes as `as_dict()`, in order.

---

## 3. Data model and migration

### 3.1 Approach: reuse `session_ledger_nodes`, extend the vocabularies

No new table. Everything is a node, so fork copy, share snapshot, the revision counter and
`@ledger:` refs keep working.

- **Units** reuse the existing fold machinery. A closed unit is a node of kind `unit`. Its contract
  node points at it via `folded_into`. Display already hides a folded node's whole subtree. This is
  the same mechanism as `group`.
- **Verdicts** are append-only child nodes (kind `verdict`) under a criterion. The newest verdict by
  `seq` wins.

### 3.2 Vocabularies

These live in `scigent/state/session_ledger.py`, which owns them. `models.py` builds its CHECKs from
them, and `contracts.py` mirrors them as data.

```python
LEDGER_NODE_KINDS = ("goal", "question", "decision", "fact", "result", "artifact", "note", "group",
                     "contract", "criteria", "criterion", "sub_result", "update", "issue",
                     "verdict", "unit")
LEDGER_SOURCE_KINDS = ("turn", "tool", "delegation", "user", "file", "fold", "envelope", "check")
LEDGER_NODE_STATUSES = unchanged ("active", "resolved", "superseded")
AUTHORED_LEDGER_NODE_KINDS = ("goal", "question", "decision", "fact", "result", "artifact", "note")
    # explicit tuple; the ledger tool and user notes stay on exactly today's set
COLLAPSED_LEDGER_KINDS = ("group", "unit")   # drawn/rendered collapsed; members via folded_into
LEDGER_VERDICTS = ("met", "unmet", "unknown")
LEDGER_VERDICT_STATES = ("met", "unmet", "unknown", "pending")   # pending = no verdict node yet
```

### 3.3 Node shapes written by the unit machinery

| node | kind | parent | source_kind | source_ref (idempotency key) | title / detail | status |
|---|---|---|---|---|---|---|
| contract | `contract` | None | `envelope` | `env:<base>:contract` | `ledger_title(msg)` / msg | active; resolved at close |
| criteria version | `criteria` | contract | `envelope` | `env:<base>:criteria` | `Acceptance criteria (v<n>)` / items joined by newlines | active; superseded at refinement |
| criterion | `criterion` | criteria version | `envelope` | `env:<base>:criterion:<i>` | item (clipped) / full item | active; superseded with its version |
| result etc. | `result`, `sub_result`, `update`, `issue`, `question` | contract | `envelope` | `env:<base>:<kind>` | `ledger_title(msg)` / `compose_evidence_detail(msg, info)` | active (`question` resolves later) |
| standalone question | `question` | None | `envelope` | `env:<base>:question` | as above | active |
| unit | `unit` | None | `fold` | `unit:<contract_id>` | contract title / `Closed unit: <n> criteria, <m> results.` | active |
| verdict | `verdict` | criterion | `check` | `verdict:<criterion_id>:<pass>`, pass in `det`, `llm`, `skip` | `met`, `unmet` or `unknown` / reason (and evidence notes) | active |

`<base>` is `m<user_message_id>:<ordinal>`, or `t<turn_id>:<ordinal>` when no message id exists.
`<ordinal>` is the envelope's index within the turn, which matters for steers. The existing
`(session_id, source_kind, source_ref)` unique index makes a re-applied turn a no-op.

**Evidence detail format** (B1, `state/session_ledger.py`; the one home):

```python
def compose_evidence_detail(msg: str, evidence: Sequence[str]) -> str
    # msg, then (when evidence) a blank line, "Evidence:", and one "- <ptr>" line per pointer.
    # Clips msg (never the evidence block) so the total <= MAX_LEDGER_DETAIL_CHARS.
def ledger_evidence(detail: str) -> tuple[str, ...]      # inverse; () when there is no block
```

### 3.4 Graph visibility predicate (one home: `state/session_ledger.py`; data mirror in `contracts.py`)

```python
def ledger_graph_visible(node, by_id) -> bool
    # False for: source_kind in ("tool", "delegation")   (legacy machine nodes)
    #            kind == "verdict"                         (shown as a dot on its criterion)
    #            kind == "artifact" and parent_id is None  (lives in the Artifacts tab)
    #            kind == "group" and source_ref startswith "fold:leaf:"  (legacy tool-step folds)
    # True otherwise (legacy goals stay visible as history).
```

`render_ledger` (pre-context), the Qt graph, the drill-in pane and the share export all apply it.
The node window may still show verdict history.

### 3.5 Verdict helpers (one home: `state/session_ledger.py`)

```python
def latest_verdicts(nodes) -> dict[str, LedgerNode]           # criterion_id -> newest verdict child
def criterion_verdict(criterion_id, latest) -> str            # in LEDGER_VERDICT_STATES
def unit_tally(nodes, unit_or_contract_id) -> tuple[int, int, int, int]  # (met, unmet, unknown, pending)
                                                              # over ACTIVE criteria of the unit
def aggregate_verdict(tally) -> str
    # any unmet -> "unmet"; else any pending -> "pending"; else all met (>0) -> "met"; else "unknown"
```

### 3.6 Fold-planner guard

`plan_ledger_folds` must never touch units, and legacy tool folds keep working.

- `_existing_groups` already keys on `kind == "group"`, so it is fine.
- Era roots exclude `kind in COLLAPSED_LEDGER_KINDS`.
- The leaf pass skips parents in `COLLAPSED_LEDGER_KINDS`.
- `regroup_title_detail` returns `None` for a `unit:` ref, so callers keep the title.
- `render_ledger` treats `COLLAPSED_LEDGER_KINDS` the way it treats `group` today: collapsed, and
  expanded only when it is the `root_node_id`.
- Fork copy (`_copy_ledger_prefix_in_conn`) and `ledger_share_snapshot` must carry units exactly as
  they carry groups. A unit is copied if and only if its contract is copied. A unit cut mid-way keeps
  its title. Add tests.

### 3.7 Migration (B1)

New file `alembic/versions/2026_12_24_2100-b7d2e4f6a8c1_ledger_v2_units.py`, with
`revision = "b7d2e4f6a8c1"` and `down_revision = "a3f7c2e9d4b1"`.

- **Upgrade:** drop and recreate `ck_session_ledger_nodes_kind` and
  `ck_session_ledger_nodes_source_kind` with the section 3.2 lists, written as frozen literal SQL
  (follow `8a6c0e2f4b91_ledger_only.py`).
- **Downgrade:** `DELETE FROM session_ledger_nodes WHERE kind IN (<new kinds>) OR source_kind IN
  ('envelope','check')`; first clear `folded_into` that points at a deleted unit. Then restore the old
  CHECKs.

Update `alembic/HEAD` by running `scripts/update_alembic_head.py` with the devenv python. If that
cannot run, change only the last line to `b7d2e4f6a8c1`. Add a migration test next to
`tests/state/test_session_active_dir_migration.py`, and pin the schema contract in
`tests/state/test_session_ledger_schema.py`.

### 3.8 `active_dir` fill (B1, small fix)

`SessionLedgerView.active_dir` exists, but `StateDB.get_ledger_view` never fills it. Read
`sessions.active_dir` in the same select as `ledger_revision` and pass it into the view. Test it at
the DB level in `tests/state/test_session_ledger_active_dir.py`: a code session's view header carries
`active_dir`, and a non-code session's view has `None`.

### 3.9 Store API (B1, `scigent/state/db.py`)

Plan and state types live in `scigent/state/session_ledger.py`. B1 defines them; B3 produces the plans.

```python
class LedgerUnitState(BaseModel):           # frozen, extra=forbid
    open_contract: LedgerNode | None        # newest contract with status active and folded_into None
    criteria_version: LedgerNode | None     # its active `criteria` child
    criteria: tuple[LedgerNode, ...]        # active criterion children of that version, seq order
    criteria_version_number: int            # n of the active version (0 when none)
    result_count: int                       # ACTIVE `result` children of the open contract (sub_result not counted)
    open_question_ids: tuple[str, ...]      # active `question` nodes with source_kind "envelope" (any parent)

class LedgerContractDraft(BaseModel): title: str; detail: str; criteria: tuple[str, ...]
class LedgerCriteriaDraft(BaseModel): contract_id: str; criteria: tuple[str, ...]; version: int
class LedgerAttachDraft(BaseModel):
    kind: Literal["result", "sub_result", "update", "issue", "question"]
    title: str; detail: str
    parent_contract_id: str | None          # None only for a standalone question

class LedgerUnitPlan(BaseModel):
    base_ref: str                            # "m<id>:<ord>" | "t<turn>:<ord>"
    anchor_turn_id: int | None = None
    anchor_message_id: int | None = None
    resolve_question_ids: tuple[str, ...] = ()
    close_contract_id: str | None = None     # switch-over: close + collapse this unit first
    open_contract: LedgerContractDraft | None = None
    refine: LedgerCriteriaDraft | None = None
    attach: LedgerAttachDraft | None = None

class LedgerUnitApplied(BaseModel):
    closed_unit_id: str | None = None        # the new `unit` node id
    opened_contract_id: str | None = None
    written: int = 0

class LedgerVerdictCreate(BaseModel):
    criterion_id: str
    verdict: Literal["met", "unmet", "unknown"]
    pass_: Literal["det", "llm", "skip"] = Field(alias="pass")
    reason: str = ""
```

`StateDB` methods:

```python
def get_ledger_unit_state(self, session_id: str) -> LedgerUnitState
def apply_ledger_unit_plan(self, session_id: str, plan: LedgerUnitPlan) -> LedgerUnitApplied
    # ONE transaction under _lock_ledger_session, applied in this order:
    #   1. resolve_question_ids -> status resolved (skip superseded/unknown ids silently)
    #   2. close_contract_id    -> contract status resolved; insert `unit` node; contract.folded_into = unit
    #   3. open_contract        -> contract + criteria version (v1) + criterion nodes
    #   4. refine               -> mark the active criteria version AND its criterion children
    #                              superseded (superseded_by = the new version node id for the version,
    #                              and the new version id for each child too), insert new version (v<n>)
    #                              + new criterion children
    #   5. attach               -> one node under parent_contract_id (or a root question)
    # Idempotent via source_refs (a re-applied plan writes nothing, returns the existing ids).
    # Bumps ledger_revision once if anything was written. Raises LedgerError for bad ids.
def add_ledger_verdicts(self, session_id: str, verdicts: Sequence[LedgerVerdictCreate]) -> int
    # idempotent on verdict:<criterion_id>:<pass>; skips criteria that are not `criterion` nodes
def ledger_unit_check_input(self, session_id: str, unit_id: str) -> LedgerUnitCheckInput
    # contract (title, detail), active criteria (id, text) and their latest verdicts,
    # results/sub_results (kind, msg, evidence tuple) of the unit's contract subtree
def ledger_units_pending_check(self, session_id: str) -> list[str]
    # unit ids with at least one active criterion lacking an `llm` or `skip` verdict (restart sweep)
```

`LedgerUnitCheckInput` is a frozen pydantic model in `state/session_ledger.py`. B1 defines its fields
to suit, and B4 consumes them.

The ledger tool (`tools/ledger_tools.py`) keeps working unchanged. It still writes only
`AUTHORED_LEDGER_NODE_KINDS`.

---

## 4. The deterministic graph state machine (B3: `scigent/kernel/ledger_units.py`)

The module is pure, except for one never-raising apply function. The model never chooses "new" or
"update"; the state alone decides.

```python
def plan_reply_envelope(
    state: LedgerUnitState, env: ReplyEnvelope, *, base_ref: str,
    anchor_turn_id: int | None, anchor_message_id: int | None, resolve_questions: bool,
) -> LedgerUnitPlan | None          # None = no ledger effect

def apply_reply_envelopes(
    db: Any, session_id: str, envelopes: Sequence[ReplyEnvelope], *,
    turn_id: int | None, message_id: int | None, user_turn: bool,
    on_unit_closed: Callable[[str], None] | None = None,
) -> None                            # never raises; logs + counts failures like the recorder
```

`apply_reply_envelopes` loops over the envelopes in order. For each one it re-reads
`db.get_ledger_unit_state`, plans, applies with `db.apply_ledger_unit_plan`, and calls
`on_unit_closed(applied.closed_unit_id)` when a unit closed. `resolve_questions` is
`user_turn and ordinal == 0`: a user message answers the open questions. Headless wakes leave them
open.

Rules, with S = state and U = `S.open_contract`:

| env.kind | condition | plan |
|---|---|---|
| criteria | U is None | `open_contract` (title = `ledger_title(msg) or "Contract"`, detail = msg, criteria = info) |
| criteria | U set, `S.result_count == 0` | `refine` (contract = U, criteria = info, version = n+1). Refinement is append-only: old version and criteria superseded, never edited. |
| criteria | U set, `S.result_count >= 1` | **switch-over**: `close_contract_id = U` + `open_contract` (new) |
| result, sub_result, update, issue | U set | `attach` under U (detail = `compose_evidence_detail(msg, info)`) |
| result, sub_result, update, issue | U None | None. Quick questions never touch the ledger. |
| question | U set | `attach` kind question under U |
| question | U None | `attach` kind question with `parent_contract_id=None` (standalone) |

Every plan also carries `resolve_question_ids = S.open_question_ids` when `resolve_questions`. A
plan that is otherwise empty but resolves questions is still applied.

Notes:

- The collapse trigger is the switch-over, never the first result. Many results may be awaited.
- `result_count` counts only `result`; a `sub_result` is partial.
- `criteria` with an empty `info` still opens or refines (a contract with zero criteria).
- Title fallbacks use `ledger_title`, which is bounded to `MAX_LEDGER_TITLE_CHARS`. Criteria items
  are clipped to the title cap in the title and kept whole in the detail (detail cap respected).

### 4.1 Recorder changes (B3: `scigent/kernel/session_ledger.py`)

- `build_automatic_nodes` no longer maps `tool_audit`, `delegation` or `stored_read`. It also stops
  writing per-message user `goal` nodes, because the envelope drives the graph now. The `ingress` and
  `tool_batch` stages become no-ops (keep the function, return early).
- The turn-end workspace scan still writes `artifact` nodes: the Artifacts tab derives from them
  (`real_core` "Artifacts are the session ledger's artifact nodes"). Their parent becomes the open
  contract (`db.get_ledger_unit_state(...).open_contract`) when one exists, else `None`. Root
  artifacts are hidden from the graph by the predicate.
- Leave `db.load_session_ledger_sources` in place (B1 may leave it unused). Update
  `tests/kernel/test_ledger_recorder.py`.

### 4.2 Kernel wiring (B3: `scigent/kernel/agent.py`, minimal and surgical)

1. **Asking for the envelope.** In `_call_llm`, where `worker_extra = self._worker_extra()` is built
   (around line 2875), and again where the reseed retry rebuilds `extra=self._worker_extra()` (around
   line 3009), set `worker_extra["reply_schema"] = reply_envelope.reply_schema()` only when all of
   these hold:
   - `role == "worker"`;
   - `not suppress_tools` and `tool_mode == "normal"`;
   - `self.parent_session_id is None`;
   - `not self._session_is_delegate`.

   Root sessions only. Put the check in one helper, `_wants_reply_envelope()`. The router strips the
   key when the provider lacks `supports_reply_schema`, so the kernel does no capability check.
2. **Applying it.** After the final assistant message of a completed turn is appended (the
   `final_text = response.text` path in `_kernel`, once the turn ends without further tool calls),
   call a new `self._apply_reply_envelopes(response)`. It parses `response.reply_envelopes` with
   `parse_envelope`, drops `None`s, and calls `ledger_units.apply_reply_envelopes(self.state_db,
   self.session_id, envs, turn_id=self._turn_id, message_id=self._turn_user_message_id,
   user_turn=<this turn began with a user message>, on_unit_closed=self._schedule_contract_check)`.
   It is never-raises, like `_record_session_ledger`. Call it before `_persist()` records `turn_end`,
   so the artifact scan sees the new open contract.
3. **Scheduling the check.** `_schedule_contract_check(unit_id)` calls
   `contract_checker.schedule_unit_check(state_db=self.state_db, router=self.router,
   session_id=self.session_id, unit_id=unit_id, evidence_roots=self._evidence_roots())`.
   `_evidence_roots()` returns the session's `active_dir` (from the session row, when set) and
   `self.session_artifact_dir`, in that order, as `Path`s.
4. The grace wrap-up (`suppress_tools=True`) and kernel-loop providers send no `reply_schema`. Their
   `reply_envelopes` stay empty, so nothing happens.

---

## 5. Streaming extractor (B2)

New file: `scigent/model/providers/structured_reply.py`.

```python
STRUCTURED_OUTPUT_TOOL = "StructuredOutput"   # the CLI's tool name: provider-owned vocabulary

class MsgFieldExtractor:
    """Incremental scanner over the JSON text of one StructuredOutput tool input."""
    def feed(self, chunk: str) -> str          # newly decoded characters of the top-level "msg" value
    @property
    def started(self) -> bool
    @property
    def done(self) -> bool                     # the closing quote of msg was seen
    @property
    def emitted(self) -> str                   # everything decoded so far
```

### 5.1 Scanner state machine

The scanner is character-driven and keeps all state across chunks.

- **Structure.** Track container depth with a stack of `{` and `[`. Track in-string and escape state.
- **Key detection.** At depth 1 inside the top-level object, a string in key position is decoded in
  full, escapes included. If the key is exactly `msg` and the next non-whitespace tokens are `:`
  followed by `"`, enter MSG mode. Any other position for `msg` (nested, or a non-string value) is
  ignored.
- **MSG mode** decodes as it goes:
  - simple escapes: `\" \\ \/ \b \f \n \r \t`;
  - `\uXXXX`, where the hex digits can be split across chunks: buffer the partial escape;
  - surrogate pairs (`\ud83d\ude00`): hold the high surrogate until its low half arrives;
  - a lone surrogate, or invalid hex, decodes to U+FFFD and scanning continues.

  An unescaped `"` ends MSG mode and sets `done`. Everything after `done` is ignored. A backslash at
  the end of a chunk stays pending.
- **Skipped values** (for example the `info` array) are scanned string-aware, so `{`, `}`, `[`, `]`
  and `"` inside strings never confuse the depth count.
- **Malformed input** never raises. The extractor simply stops producing output.

### 5.2 Reader integration (`claude_code.py`, `_handle_stream_message` and `_StreamState`)

New `_StreamState` fields:

- `reply_blocks: dict[int, tuple[str, MsgFieldExtractor]]`: content-block index -> (tool_use id,
  extractor);
- `reply_streamed: dict[str, str]`: tool_use id -> emitted text;
- `reply_streamed_this_result: bool`;
- `envelopes: list[dict]`;
- `reply_tool_ids: set[str]`.

New `StreamEvent` branch. Skip it when `parent_tool_use_id` is set. Then, by event type:

- `message_start`: clear `reply_blocks`.
- `content_block_start` with a `tool_use` block named `STRUCTURED_OUTPUT_TOOL`: register an extractor
  for the index. Skip this if `reply_streamed_this_result` is already true, which means a schema
  retry.
- `content_block_delta` with `input_json_delta` for a registered index: `out = ex.feed(partial_json)`.
  If `out` is non-empty, `st.emit(stream_callback(out))`, set `reply_streamed_this_result`, and
  update `reply_streamed[id]`.
- Everything else: ignore. `text_delta` is not streamed (see 1.2).

### 5.3 AssistantMessage, ToolUseBlock and ResultMessage handling

**`ToolUseBlock` with `name == STRUCTURED_OUTPUT_TOOL`** (and no `parent_tool_use_id` on the
message):

- It is not a tool call. Do not record `tool_names` or `tool_starts`, do not add it to
  `_assistant_tool_use_ids`, emit no `tool_progress`, and leave it out of
  `_precheck_assistant_tool_batch` (filter it before the call).
- Add its id to `reply_tool_ids`.
- **Reconcile.** Take `full = block.input.get("msg")` and `seen = reply_streamed.get(id, "")`:
  - if `full` is a str and `full.startswith(seen)`, emit `full[len(seen):]` when non-empty and
    nothing has streamed for this result from another attempt;
  - if the two do not match, emit nothing further; the persisted text replaces it at turn end.

**`ToolResultBlock` whose `tool_use_id` is in `reply_tool_ids`:** skip it before any tool
bookkeeping, so it never produces `tool_exec` or progress.

**`ResultMessage`:** take `env = parse_envelope(getattr(msg, "structured_output", None))`.
- If valid, append `env.as_dict()` to `st.envelopes`.
- Reset `reply_streamed_this_result = False` and clear `reply_blocks`.

**`_finish_stream`:** if `st.envelopes` is non-empty, the text is `"\n\n".join(e["msg"] for e in
st.envelopes).strip()`. Otherwise use today's rule. `WorkerResult` gains
`reply_envelopes: list[dict]`. `_provider_response` copies it to `ProviderResponse.reply_envelopes`.

### 5.4 Options (`_build_worker_options`)

Add a keyword `reply_schema: dict | None = None`. When it is set:

- `output_format=reply_envelope_output_format(reply_schema)`, which wraps as
  `{"type":"json_schema","schema":reply_schema}`;
- `include_partial_messages=True`;
- `STRUCTURED_OUTPUT_TOOL` appended to `tools` and to `allowed_tools`, and asserted absent from
  `disallowed_tools`.

Both `send()` (one-shot) and `_send_live` pass `extra.get("reply_schema")`. In `_send_live`, add
`f"reply_schema:{bool(reply_schema)}"` to `fingerprint_extra`.

### 5.5 `worker_process.py`

- `_host_builtin_denied` returns `False` for `STRUCTURED_OUTPUT_TOOL` on the main thread
  (`agent_id is None`).
- `_read` / `_on_message` do not append `StreamEvent` objects to `out["messages"]`. They are still
  dispatched to `binding.on_message` and still count as watchdog activity.
- Import the constant from `structured_reply.py`; never re-spell the name.

### 5.6 Capability, router and Haiku fix (B2)

**`base.py`.**
- `ProviderCapabilities.supports_reply_schema: bool = False`, documented as: "Each governed worker
  turn can be constrained to the reply-envelope JSON schema passed as `extra['reply_schema']`; the
  provider returns the validated envelopes in `ProviderResponse.reply_envelopes`, sets `text` to
  their `msg`, and streams the `msg` field live through `stream_callback`."
- `ProviderResponse.reply_envelopes: list[dict[str, Any]] = Field(default_factory=list)`.
- Leave `supports_structured_output` unchanged. It means a native `response_format` for text roles,
  which is a different contract.

**`claude_code.py`.** Set `capabilities.supports_reply_schema=True`.

**Haiku `[1m]` fix in `ClaudeCodeProvider.wire_model`.** Append `[1m]` only when
`self._enable_1m_context` is on and `_supports_extended_context(bare)` is true. The new private
helper `_supports_extended_context` returns false when `"haiku"` is in `bare.lower()`. That is a
model-family check inside the provider's own vocabulary, not a provider-name check. `context_window`
uses the same helper, so Haiku stays at the standard window even when 1M is enabled. Test it:
`wire_model("haiku")` stays `"haiku"` with 1M on; `wire_model("claude-sonnet-5")` gets `[1m]`.

**`router.py`.**
- In `send`, after `caps` is resolved: if `extra` holds `"reply_schema"` and
  `not caps.supports_reply_schema`, copy `extra` and pop the key. This is the fallback seam.
- `ModelResponse.reply_envelopes: list[dict[str, Any]] = Field(default_factory=list)`, copied from
  the `ProviderResponse` where the `ModelResponse` is built (around line 1189).
- Steer and other paths need nothing.

---

## 6. Contract checker (B4: `scigent/kernel/contract_checker.py`)

The checker is async and batched. It never blocks a turn.

```python
def schedule_unit_check(*, state_db: Any, router: Any, session_id: str, unit_id: str,
                        evidence_roots: Sequence[Path]) -> None      # never raises; returns at once
def sweep_pending(*, state_db: Any, router: Any, session_id: str,
                  evidence_roots: Sequence[Path]) -> int             # re-enqueue ledger_units_pending_check
def pointer_exists(ptr: str, roots: Sequence[Path]) -> bool | None   # None = not a recognizable pointer
def deterministic_verdicts(check: LedgerUnitCheckInput, roots) -> list[LedgerVerdictCreate]
def shutdown_for_tests() -> None
```

### 6.1 Deterministic pass

It runs on the checker thread, not the turn thread.

`pointer_exists`:

- A pointer with `::` is a region id or a test id. The path part must exist (absolute, or relative to
  a root). Every name segment must also appear as a whole word in the file text, with `#k` ordinals,
  `@global`/`@shell` markers and pytest `[params]` stripped.
- Otherwise, a token that looks like a path (contains `/` or `\`, or has a file suffix) must exist
  relative to a root, or as an absolute path.
- Anything else returns `None`.

Reads are bounded: files above 2 MB count as existing, with no segment check.

**Rule:** a criterion whose text mentions a pointer (the full pointer or its path basename appears in
the criterion text) that does not exist gets verdict `unmet` (pass `det`), with the reason "Evidence
pointer not found: <ptr>". The deterministic pass never writes `met`, because existence proves
presence, not correctness. Existence results are passed into the LLM payload as annotations.

### 6.2 LLM pass

- **Batching.** One daemon worker thread per process takes a queue. Units queued within a 2 s window
  for the same session are batched into one call.
- **Governor.** Read `usage_governor.get_governor().current().level`.
  - `OK`: call.
  - `SOFT` (>= 80%): defer. Keep the unit queued, `subscribe` once to governor events, and also retry
    on a 60 s timer. Re-check the level before calling.
  - `HARD` (>= 95%): skip. Write `unknown` with pass `skip` and the reason "Not checked: subscription
    usage is above the hard limit." for every criterion still lacking an `llm` or `skip` verdict.
- **The call.**

  ```python
  router.send(role="contract", system=<contract_check.md>,
              messages=[{"role": "user", "content": <json payload>}],
              extra={"response_format": {"type": "json_schema",
                                         "json_schema": {"name": "contract_verdicts",
                                                         "schema": <contract_verdict.schema.json>}}})
  ```

  The router already turns `response_format` into the system-prompt instruction for providers
  without native support. Pass no `session_key`, so the call is one-shot and text-only. Role
  `contract` resolves `contract_model` (`haiku`), which is floor-exempt.
- **Payload.** `{"units":[{"unit": i, "contract": {...}, "criteria": [{"criterion": j, "text": ...}],
  "results": [{"kind":..., "msg": <clipped 1500>, "evidence": [{"ptr":..., "exists": true|false|null}]}]}]}`.
- **Parse and write.** Parse with `json.loads` and validate by hand: unknown indices are ignored, and
  a bad verdict word becomes `unknown`. Write `LedgerVerdictCreate(pass="llm")` through
  `state_db.add_ledger_verdicts`. A `det` `unmet` stays unless the LLM also writes a verdict; the
  newest by seq wins, and the LLM sees the det annotations.
- **Failure.** On parse failure or a provider exception, write nothing. Log and count it, and retry
  once after 60 s. If that fails too, write `unknown` with pass `skip` and the reason "Contract check
  failed."
- **Never on the turn thread.** It never blocks a turn and never raises into the caller.

### 6.3 Model-facing text (single homes)

- `scigent/prompts/contract_check.md`: the system prompt for the verdict call. Judge each criterion
  against the results and evidence. Reply `met` only with supporting evidence. Say `unknown` when you
  cannot tell. Keep reasons to one sentence.
- `scigent/prompts/contract_verdict.schema.json`: the response schema
  `{"verdicts":[{"unit":int,"criterion":int,"verdict":"met|unmet|unknown","reason":str}]}`, with the
  descriptions authored here only.

### 6.4 Restart sweep

`real_core` start-up and session load are not touched. Instead, B3's kernel calls `sweep_pending`
once per agent construction for root sessions (cheap: one query). This is optional. If it is skipped,
pending units stay `pending` (shown as accent dots), which is acceptable.

---

## 7. Pre-context (B1: `render_ledger` in `state/session_ledger.py`)

`render_ledger` stays the one authoritative home. `kernel/compression.render_ledger_block` is
unchanged. Changes:

- Apply `ledger_graph_visible`. Verdict nodes are never listed.
- `unit` nodes render collapsed as one line:
  `- [unit <id>] <contract title> (criteria: <met> met, <unmet> unmet, <unknown+pending> open)`.
  The tally comes from `unit_tally`. The `(+n folded)` suffix is omitted for units.
- Open-contract subtree:
  - criterion lines carry a verdict suffix ` (met)`, ` (unmet)` or ` (unknown)`; there is none while
    pending;
  - criteria versions render normally; superseded versions are counted, not listed (existing rule);
  - `result`, `sub_result`, `update` and `issue` lines are listed;
  - with detail, evidence lines are included.
- Selection tiers are unchanged. The newest active root is the open contract, so it is the focus root
  and renders in full first. Closed units (collapsed one-liners) and standalone questions follow by
  recency. Machine tiers are empty in practice now.
- `get` on a unit (`root_node_id = unit id`) expands its members, the way a group is expanded today.

---

## 8. Fallback matrix

| situation | behaviour |
|---|---|
| provider lacks `supports_reply_schema` (API providers, a future provider) | router strips `reply_schema`; plain reply; no ledger effect |
| child / delegate / fan-out session, grace wrap-up | kernel never asks; no envelope |
| CLI returns no `structured_output` (retries exhausted, max_turns hit, interrupt) | `reply_envelopes=[]`; text = today's rule; no ledger effect |
| `structured_output` fails `parse_envelope` | treated as missing (kind unknown -> no ledger effect); raw text rendered |
| streamed `msg` differs from the final envelope | the persisted text replaces the live segment at `transcriptReset` |
| no StreamEvents (partials unavailable) | reconcile emits `input["msg"]` in one piece when the tool block arrives |
| apply or check failure | logged and counted; turn unaffected; never raises |

---

## 9. Qt changes

### 9.1 Core and contracts (B5)

**`contracts.py`:**
- Mirror the section 3.2 vocabularies as data. `AUTHORED_LEDGER_NODE_KINDS` stays the explicit
  seven.
- Add `COLLAPSED_LEDGER_KINDS`, `LEDGER_VERDICT_STATES`, and the graph-hidden data:
  `LEDGER_GRAPH_HIDDEN_KINDS = ("verdict",)` and
  `LEDGER_GRAPH_HIDDEN_SOURCES = ("tool", "delegation")`.
- `LedgerNode` gains `verdict: str | None = None` and `verdict_reason: str = ""`.
- `Ledger` gains:
  - `graph_visible(node) -> bool` (the data mirror of 3.4);
  - `top_level()`, which now also drops non-visible nodes and treats `unit` like `group`;
  - `is_collapsed(node)`;
  - `unit_contract(unit_id) -> LedgerNode | None`;
  - `unit_nodes(unit_id) -> tuple[LedgerNode, ...]`: the contract plus its visible descendants, with
    `folded_into` cleared via `dataclasses.replace`, so they lay out as an ordinary tree. Seq order;
    superseded included, for the "show superseded" toggle;
  - `unit_tally(unit_id) -> tuple[int, int, int, int]`, which counts the `verdict` of active
    `criterion` nodes in `unit_nodes`. This is pure counting; the aggregation rule stays in state.
- `tests/qt/core/test_core_wire.py` keeps asserting vocabulary parity with `state.session_ledger`;
  extend it to the new tuples.

**`core/projections.py`:** `ledger_from_view` fills `verdict` and `verdict_reason`:

- `criterion` nodes get `criterion_verdict(...)` from the state helpers. The reason is the latest
  verdict node's detail.
- `unit` and `contract` nodes get `aggregate_verdict(unit_tally(...))` from the state helpers.
- Everything else gets `None`.

Import the helpers from `scigent.state.session_ledger`, which is pure pydantic with no Qt.

**`core/real_core.py`:** `_poll_active_ledger` also polls while the active session is idle (drop the
`running` condition; same one-row revision read on the poll interval). Async verdict writes then
refresh the drawer. `add_ledger_node` is unchanged.

**`fake_core.py`:**
- Demo ledger: one closed unit (contract, criteria v1 superseded by v2, three criteria with met,
  unmet and pending verdicts, two results with evidence detail), one open unit (contract, criteria,
  an update, an open question), and one standalone question.
- Set `verdict` directly on the demo nodes. Keep parity with `RealCore` for `Ledger.top_level`.
- Update `tests/qt/test_fake_core_contract.py`.

**`share_export.py`:** if it renders ledger nodes, filter with `Ledger.graph_visible` and render units
collapsed with their tally.

### 9.2 Widgets (B6)

**`workspace/ledger.py`:**
- `shown_nodes` starts from `ledger.graph_visible`; a `unit` is a top-level collapsed node.
- `LedgerNodeItem`:
  - a unit draws as the stack card used for groups today;
  - its kind label is `CONTRACT`, plus `· closed` for a unit;
  - a verdict dot (8 px circle, `theme.ledger_verdict_dot_color`) sits right-aligned on the kind line
    for `criterion`, `contract` and `unit` nodes;
  - no badge text for units.
- `frame_dashed` is removed: superseded nodes use the muted colours and strikeout only.
- The summary line counts visible nodes. "folded into n groups" counts `group`s only, and
  "n closed units" is added.
- The hover card for a unit lists the tally ("2 met · 1 unmet · 1 open") and the contract's first
  detail line.
- Left-click on a unit opens the node window (existing signal path).

**New file `workspace/ledger_unit_view.py`:** `LedgerUnitView(QWidget)`, the drill-in pane.

- It holds a `LedgerGraphView`, the same graph widget the ledger drawer uses, fed with
  `ledger.unit_nodes(unit_id)`.
- It has its own `LedgerHoverCard`, and a header: contract title, tally dots, and a "Show superseded"
  toggle.
- Left-click on a node inside opens that node's window through `open_ledger_node` (reuse it). The
  right-click menu reuses `ledger_actions.build_ledger_node_menu`.
- It reloads on `workspaceChanged(sid, "ledger")` when the unit's revision changes.

**`workspace/ledger_node_window.py`:**
- For `node.kind == "unit"`, render `LedgerUnitView` in place of the folded-members list. Keep
  `_render_folded` for legacy `group` nodes.
- `criterion` nodes show their verdict and its reason, plus the verdict history: the verdict children
  newest first, as plain text rows.

**`graph/items.py`:** remove the `dashed` parameter and the `frame_dashed` hook (no dashed borders
anywhere). Update callers: `workspace/ledger.py`, and `delegation/graph.py` (delete its
`frame_dashed` override).

**`rendering/theme.py`:**
- Add `LEDGER_KIND_ROLES` entries, borrowing existing roles only:

  | kind | role |
  |---|---|
  | contract | `accent` |
  | unit | `accent` |
  | criteria | `muted` |
  | criterion | `text` |
  | sub_result | `status:stopped` |
  | update | `muted` |
  | issue | `status:needs_you` |
  | verdict | `muted` |

- Add `ledger_verdict_dot_color(verdict, *, dark=None)`, which maps to `status_dot_color`:

  | verdict | status | colour |
  |---|---|---|
  | met | `done` | green / sage |
  | unmet | `failed` | red |
  | unknown | `stopped` | gray |
  | pending or None | `running` | accent |

- Update `tests/qt/test_theme.py`.

**Dashed borders elsewhere:**
- `chat/render.py` (around line 993, `Qt.PenStyle.DashLine`): use a solid hairline at the same
  colour.
- `shell/rail_header.py` (the empty/open meter track, around line 331): use a solid hairline track.
- Re-read both files first; they are under concurrent edits. Change only those pens and their
  docstrings.

---

## 10. Test plan (each builder owns the tests for their files)

- **B2:**
  - `tests/provider/test_reply_envelope.py`:
    - schema key order, the enum against `REPLY_KINDS`, and the single-home grep (no description
      string outside the JSON);
    - `parse_envelope` accepts and rejects the right shapes.
  - `tests/provider/test_structured_reply_extractor.py`:
    - chunk-split everywhere: every split point of a reference JSON reproduces `msg` exactly;
    - escapes `\n \" \\ \/ \t`, `\u00e9`, and a surrogate pair split mid-escape;
    - lone surrogate -> U+FFFD;
    - `msg` after `info` with brackets and quotes in strings, and nested `"msg"` keys ignored;
    - a non-string `msg`, and truncated input.
  - `tests/provider/test_claude_code_reply_schema.py`, with a fake SDK client feeding message objects:
    - `StreamEvent`s stream `msg` through `stream_callback`;
    - the tool block reconciles the remainder;
    - no `tool_progress` or `tool_exec` for `StructuredOutput`;
    - `ResultMessage.structured_output` becomes `reply_envelopes` and the text;
    - invalid or missing structured output falls back to raw text;
    - a subagent `StreamEvent` (parent set) is ignored;
    - a steer with two results gives two envelopes and joined text;
    - a retry block is not streamed twice;
    - options carry `output_format`, `include_partial_messages`, and `StructuredOutput` in `tools` and
      `allowed_tools` only when `reply_schema` is given.
  - `tests/worker_process/`: the `_host_builtin_denied` whitelist, and `StreamEvent` not retained in
    `TurnResult.messages`.
  - `tests/provider/test_router_contract.py`: `reply_schema` is stripped for a provider without the
    flag and kept for one with it; `reply_envelopes` is copied to `ModelResponse`.
  - The Haiku `wire_model` / `context_window` test.
- **B1:**
  - store tests in `tests/state/test_ledger_units_store.py`:
    - open, refine (supersede version and children), close (unit, folded_into, contract resolved),
      attach, and standalone question;
    - idempotent re-apply, and the revision bumped once;
    - verdict idempotency, `ledger_unit_check_input`, `ledger_units_pending_check`;
  - helper tests (`compose_evidence_detail` round trip, `unit_tally`, `aggregate_verdict`,
    `ledger_graph_visible`);
  - render tests (a unit one-liner with tally, criterion verdict suffixes, a hidden verdict or tool
    node, `get` on a unit expands);
  - fold-planner guard (units never folded or retitled);
  - fork copy and share snapshot with units;
  - migration up/down test;
  - the `active_dir` DB fill test.
- **B3:**
  - `tests/kernel/test_ledger_units.py`: the full rule table against a fake state, including:
    - switch-over only after a `result` (a `sub_result` does not trigger it);
    - a quick result with no unit touches nothing;
    - question resolution only on user turns;
    - ordinal and base_ref for steer envelopes.
  - An apply test over a real SQLite `StateDB` (use `tests/state/ledger_support.py` helpers):
    `on_unit_closed` is called exactly once at switch-over.
  - Recorder test updates: no goal, tool or delegation nodes; the artifact parent is the open
    contract.
  - An agent test: `reply_schema` is set for root and not for delegates or grace wrap-up;
    `_apply_reply_envelopes` is called with the parsed envelopes; a failure does not fail the turn.
- **B4:** `tests/kernel/test_contract_checker.py`, with a fake router and a fake governor via
  `usage_governor.reset_for_tests`:
  - `pointer_exists` (paths, region ids, pytest ids with params, a missing segment);
  - det `unmet` only for a mentioned missing pointer;
  - batching of two units in one call;
  - SOFT defers (no call), then the level drops to OK and the call happens;
  - HARD writes `skip`/`unknown`;
  - bad JSON retries, then writes `unknown`;
  - the caller thread is never blocked; `schedule_unit_check` returns at once.
  - Prompt single-home check: the prompt and schema files load, and nothing else holds their text.
- **B5:** contract parity, projections verdict mapping, fake-core demo ledger shape, idle revision
  poll posting `workspaceChanged`.
- **B6:** offscreen tests: a unit card draws without a dashed pen (assert the `frame_dashed` hook is
  gone); verdict dot colour per state; a click on a unit opens a node window hosting
  `LedgerUnitView`, whose graph shows the contract subtree; hover tally text; the theme roles exist
  for every new kind.
- **Manual live probe (not CI, not run by builders):** `livetest/` may get a script that runs one
  root turn with `reply_schema` and prints the event types seen. Leave it unrun; it is for the user.

---

## 11. Builders (disjoint ownership)

Shared seams have exactly one owner. Everyone else codes against the interfaces pinned above:

- section 2: `reply_envelope.py`;
- section 3.9: the store API and plan types;
- sections 4 and 6: the `ledger_units` and `contract_checker` signatures;
- section 9.1: the `contracts.py` additions.

Where a builder needs another builder's unfinished code in tests, use small fakes or duck-typed
stubs. Never edit a file you do not own.

| id | owns (existing files edited) | new files |
|---|---|---|
| B1 store | `scigent/state/session_ledger.py`, `scigent/state/db.py`, `scigent/state/models.py` (docstring only if needed), `alembic/HEAD`, `tests/state/test_session_ledger_render.py`, `tests/state/test_session_ledger_schema.py`, `tests/state/test_session_ledger_active_dir.py`, `tests/state/test_ledger_fold.py`, `tests/session_fork/test_fork_ledger.py`, `tests/share/test_share_export*.py` (only if their ledger expectations break) | `alembic/versions/2026_12_24_2100-b7d2e4f6a8c1_ledger_v2_units.py`, `tests/state/test_ledger_units_store.py`, `tests/state/test_ledger_v2_migration.py` |
| B2 envelope + provider | `scigent/model/providers/claude_code.py`, `scigent/model/providers/worker_process.py`, `scigent/model/providers/base.py`, `scigent/model/router.py`, `tests/provider/test_router_contract.py`, `tests/provider/test_provider_cli.py` (if affected), `tests/worker_process/*` (if affected) | `scigent/model/reply_envelope.py`, `scigent/prompts/reply_envelope.schema.json`, `scigent/model/providers/structured_reply.py`, `tests/provider/test_reply_envelope.py`, `tests/provider/test_structured_reply_extractor.py`, `tests/provider/test_claude_code_reply_schema.py`, `tests/worker_process/test_structured_output_wiring.py` |
| B3 kernel graph | `scigent/kernel/agent.py`, `scigent/kernel/session_ledger.py`, `tests/kernel/test_ledger_recorder.py`, `tests/kernel/test_ledger_compaction.py` (if affected) | `scigent/kernel/ledger_units.py`, `tests/kernel/test_ledger_units.py`, `tests/kernel/test_agent_reply_envelope.py` |
| B4 contract checker | none | `scigent/kernel/contract_checker.py`, `scigent/prompts/contract_check.md`, `scigent/prompts/contract_verdict.schema.json`, `tests/kernel/test_contract_checker.py` |
| B5 Qt core | `scigent/platforms/qt/contracts.py`, `scigent/platforms/qt/core/projections.py`, `scigent/platforms/qt/core/real_core.py`, `scigent/platforms/qt/fake_core.py`, `scigent/platforms/qt/share_export.py`, `tests/qt/core/test_core_wire.py`, `tests/qt/core/test_real_core.py`, `tests/qt/test_fake_core_contract.py`, `tests/qt/shell/test_shell_export_share.py` | `tests/qt/core/test_ledger_v2_projection.py` |
| B6 Qt widgets | `scigent/platforms/qt/workspace/ledger.py`, `scigent/platforms/qt/workspace/ledger_node_window.py`, `scigent/platforms/qt/graph/items.py`, `scigent/platforms/qt/delegation/graph.py`, `scigent/platforms/qt/rendering/theme.py`, `scigent/platforms/qt/chat/render.py`, `scigent/platforms/qt/shell/rail_header.py`, `tests/qt/workspace/test_ws_ledger_graph.py`, `tests/qt/workspace/test_ledger_node_window.py`, `tests/qt/graph/test_graph_view.py`, `tests/qt/test_theme.py` | `scigent/platforms/qt/workspace/ledger_unit_view.py`, `tests/qt/workspace/test_ledger_unit_view.py` |

**Cross-builder dependency notes:**

- B3 imports B1 types and B2's `reply_envelope`, and calls B4's `schedule_unit_check`. Write the
  imports against the pinned names. Unit tests fake the DB and the checker.
- B5 imports B1's `criterion_verdict`, `unit_tally` and `aggregate_verdict`. Until they land, guard
  with tests that construct views by hand.
- B6 codes against the B5 `contracts.py` additions (`Ledger.graph_visible`, `unit_nodes`,
  `unit_tally`, `LedgerNode.verdict`). In tests, build `Ledger` and `LedgerNode` objects directly.
- B4 imports B1's `LedgerUnitCheckInput` and `LedgerVerdictCreate`, plus
  `scigent.runtime.usage_governor`.

After all builders finish, the integrator runs `ruff check` and `ruff format --check` on every touched
file, then runs these suites: `tests/state`, `tests/kernel`, `tests/provider`, `tests/worker_process`,
`tests/qt` (offscreen), `tests/session_fork` and `tests/share`.

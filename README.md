# scigent

scigent is an agent harness that runs on a Claude subscription. Model calls go through the
Claude Code CLI and the Claude Agent SDK, signed in with your Claude plan, so no pay-per-token
API key is needed. A host agent plans the work, hands parts of it to subagents (which can delegate
further), records progress in a per-session ledger, and keeps standing context in project and user
memory. The UI is a native Qt desktop app.

The metered API providers (`anthropic`, `openai`, `grok`, `deepseek`) are registered but opt-in
only. They are never the default and are never used as the worker (`scigent/model/providers/registry.py`).
Features reach a model through the model router (`scigent/model/router.py`) and never check
provider names.

## Main systems

| System | What it does | Where |
|---|---|---|
| Personas | Agent definitions loaded from YAML: `scigent_host`, `code_dev`, `analyst`, `scout`, `lit_search`, `websearch` and several reviewers. Persona prompts live beside them. | `scigent/agents/_bundled/`, `scigent/agents/registry.py` |
| Delegation and subagents | Real multi-level delegation: children can have children up to `max_delegation_depth`. One depth counter is shared by fan-out processes, forks and CLI in-process subagents. Includes the fan-out gate (depth check plus capacity admission), cascade stop and live child streams. | `scigent/delegation/` (`depth.py`, `fanout*.py`, `spawn.py`, `stop_registry.py`) |
| Throttling | The **RAM governor** sets fan-out policy (`high` / `custom` / `none`) from measured per-process costs. The **usage governor** reads subscription usage: at a soft limit (80%) it stops admitting children and winds sessions down; at a hard limit (95%) it parks everything. **Park** stops the work, writes a model-free ledger checkpoint and sets a paused status. Nothing resumes on its own after a park. | `scigent/runtime/` (`ram_governor.py`, `usage_governor.py`, `park.py`, `capacity.py`) |
| Autonomy modes | Four modes: 0 step-by-step (no children), 1 plan first, 2 checkpoints, 3 autonomous. The mode is stored outside `SCIGENT_HOME`. A child inherits its parent's mode and can only narrow it. | `scigent/runtime/autonomy.py`, `scigent/prompts/autonomy_modes.md` |
| Permission broker and access contracts | A tool call that needs approval goes up the delegation tree. The nearest ancestor that holds the permission decides; if none does, the user decides. Requests time out after 60 minutes and are then denied. Writes inside a session's write root are pre-approved. Anything outside needs an **exclusive access contract**: user-granted, scoped to a folder and all its subfolders. Children can only narrow their contracts. System paths are never writable. | `scigent/permissions/` (`broker.py`, `access.py`, `policy.py`, `pre_tool_use.py`) |
| Code-dev runtime | The `code_dev` persona works through buffered file tools (`code_open`, `code_read`, `code_edit`, `code_replace`, `code_refactor`, `code_search`, `code_rel`, `bash`, ...). Files are cut into addressable regions without a parser. Writes go to a region buffer and are flushed as soon as possible behind an epoch barrier. Per-directory daemons (reader, writer and bash pools) scale on congestion. A graph provides addressing only: containment, names and import edges. | `scigent/code_dev/` (`buffer/`, `devd/`, `graph/`, `runtime.py`), `scigent/tools/_bundled/code_dev/` |
| Session ledger v2 | Every session has one ledger that survives compaction: goals, results, checkpoints, folded groups and **contract units**, which are acceptance criteria checked as met / unmet / unknown. Root sends carry a structured reply envelope. The `ledger` tool is the model's write path. | `scigent/state/session_ledger.py`, `scigent/tools/ledger_tools.py`, `scigent/model/reply_envelope.py` |
| Memory | Project memory (`memory` tool, `scope='project'`) and user preferences (`scope='user'`, rendered as the USER.md block) are the only sources of standing context. Both are stored in the database. The system prompt's memory layer is filled from pinned, high-standing and recent project facts. | `scigent/memory/`, `scigent/tools/_bundled/memory.yaml` |
| Batch tool | `batch` runs ordered and mixed batches of registry tool calls (steps, parallel groups, `on_error` stop/continue, at most 32 calls). Every sub-call takes the same gate, permission and flush path as a direct call. | `scigent/tools/batch.py`, `scigent/tools/_bundled/batch.yaml` |
| Qt desktop app | PySide6 window with chat, the Subagents graph (with contract progress), ledger views, permission prompts, a data browser (memory editable through the memory API, everything else read-only, secrets redacted) and static-HTML share export. `FakeCore` is a scripted in-memory core with no database, models or network, for UI work and tests. | `scigent/platforms/qt/` (`fake_core.py`, `data_browser/`, `ARCHITECTURE.md`) |
| Telemetry | Spans from one instrument seam go to a JSONL logger (`SCIGENT_TELEMETRY_ENABLE=1`, with redacted previews by default). An optional OpenTelemetry sink uses GenAI semantic conventions over OTLP/HTTP. It is active only when `SCIGENT_OTEL_ENDPOINT` is set and needs the `otel` extra. | `scigent/telemetry/` (`logger.py`, `otel_sink.py`) |
| Launcher | Dev and bundle boot: it creates and starts a per-user PostgreSQL 17 cluster, runs `alembic upgrade head`, then opens the Qt window with the core in-process. | `packaging/launcher/`, `scigent.ps1`, `scigent.sh` |

## Requirements

- Python 3.12 or newer (`requires-python = ">=3.12"`).
- For the real core: PostgreSQL 17 with the pgvector extension. `./install.sh` (Linux / macOS) or
  `.\install.ps1` (Windows) installs it into `.pgsql/`; the launcher then manages a per-user cluster, and
  `scigent init --postgres` can bootstrap one on port 5432. To use your own PostgreSQL 17 + pgvector, set
  `SCIGENT_PG_BIN` (or pass `--pg-bin`).

  The fake core needs no database.
- A Claude Code CLI signed in to your Claude subscription. The Agent SDK wheel may bundle the CLI.
  Otherwise put `claude` on `PATH` or set `SCIGENT_CLAUDE_CLI_PATH`. To store a subscription token,
  use `claude setup-token` or the launcher's `--claude-setup-token`.

## Install

One step, on Linux, macOS or Windows: `.venv` with `scigent[qt]`, plus PostgreSQL 17 + pgvector in
`.pgsql/` (no Docker, no administrator rights on Linux / macOS). Re-running only redoes what changed;
`scigent.sh` / `scigent.ps1` run it before every boot.

```sh
./install.sh            # Linux / macOS: PostgreSQL + pgvector from conda-forge (pinned micromamba)
.\install.ps1           # Windows: EDB PostgreSQL + pgvector built with MSVC; offers to install the
                        # Visual Studio 2022 C++ build tools via winget if missing (-Yes: don't ask)
```

To set up a development environment by hand instead:

```sh
python -m venv .venv
# Windows: .venv\Scripts\activate     Linux/macOS: . .venv/bin/activate
pip install -e ".[dev-qt]"      # core + dev tools + Qt UI + Qt test deps
# or: pip install -e ".[dev]"   # core + dev tools, no Qt
# or: pip install -e ".[qt]"    # core + Qt UI only
```

The core dependencies include the full document-ingestion stack (`scigent[document]`, which pulls
torch), so the first install is large. `pyproject.toml` pins a cv2-free `docling-ibm-models` fork
and CPU-only torch on Linux through `[tool.uv.sources]`. Only `uv` honours those pins (for example
`uv pip install -e ".[dev-qt]"`); plain pip ignores them. Other extras: `otel`, `tools`, `all`.

## Run

Desktop app from a source checkout. These scripts create `.venv`, install `.[qt]`, find
PostgreSQL, then run the launcher:

```sh
./scigent.sh                 # Linux / macOS
.\scigent.ps1                # Windows (PowerShell)
```

Launcher options (`--help` lists them all): `--dry-run`, `--status`, `--stop`, `--setup`,
`--claude-setup-token`, `--ui qt|none`, `--smoke-test`, `--ui-smoke`, `--data-dir DIR`,
`--pg-port N`, `--pg-bin DIR`, `-v`.

The Qt window on its own:

```sh
python -m scigent.platforms.qt --fake-core            # scripted core: no DB, no models
python -m scigent.platforms.qt                        # real core (needs PostgreSQL)
# options: --fake-delay-scale X, --no-single-instance, --quit-after-ms N
```

With the fake core, a message containing "fan out" or "delegate" plays a scripted fan-out. "ask"
plays a question and "fail" plays an error. Anything else gets a normal streamed reply.

Admin CLI (`scigent`, from `[project.scripts]`):

```sh
scigent info                      # environment info
scigent doctor [--ping]           # health check: Python, deps, state DB, registries, credentials
scigent init [--postgres] [-y]    # credential setup + optional local Postgres (writes ~/.scigent_v2/.env)
scigent sessions                  # live sessions and the tool each is running
scigent tools list | tools inventory
scigent skills list | skills curator status|run|pause|resume|pin|unpin|archive|prune|backup|rollback
scigent projects list | create | rename | delete
scigent delegation tree [SESSION_ID] [--json]
scigent findings search|show     scigent reasoning explain|traces     scigent campaign list|status|cancel
scigent worktree init|status|teardown|reap     scigent vault init     scigent role show|set|clear
scigent livetest run
```

State lives under `SCIGENT_HOME` (default `~/.scigent_v2`).

## Tests

Run from the repo root. Tests never call a real model (see `tests/README.md`):

```sh
python -m pytest                                    # everything in testpaths (tests/, packaging/launcher/tests)
python -m pytest tests --ignore=tests/qt -n auto    # core suite, in parallel
QT_QPA_PLATFORM=offscreen python -m pytest tests/qt # Qt suite (needs the dev-qt extra)
python -m pytest packaging/launcher/tests           # launcher
```

Tests marked `postgres` need `SCIGENT_DB_HOST` pointing at a reachable PostgreSQL 17. Tests marked
`live` are skipped unless you pass `--run-live` or set `SCIGENT_LIVE_SMOKE=1`. Lint with
`ruff check` and `ruff format`.

## Layout

```
scigent/              the package
  agents/             persona YAMLs and prompts (runtime code)
  delegation/         subagents, fan-out, depth, stop
  runtime/            governors, autonomy modes, park, capacity
  permissions/        broker, policy, access contracts
  code_dev/           region buffer, daemons, addressing graph
  kernel/ gateway/ session_host/ sessions/   agent loop, prompt assembly, session hosting
  model/              router, providers, reply envelope
  memory/ state/      memory rendering, StateDB, ledger, migrations helpers
  tools/ bio_tools/ skills/ prompts/   tool registry + bundled tool YAMLs, skills, prompt units
  telemetry/          JSONL and OTEL sinks
  platforms/qt/       desktop app and FakeCore
alembic/              database migrations
packaging/            launcher and desktop bundle builds (see packaging/README.md)
branding/             icon sources and the tools that generate the committed icons
bench/ livetest/      benchmark and live-test harnesses
scripts/              maintenance scripts
tests/                test suites (tests/README.md)
docs/                 design plans and reviews
```

## Docs

- `CLAUDE.md`: coding rules for this repo, including the truth policy and the one-home rule for
  model-facing text.
- `docs/plans/`: binding owner decisions (`DECISIONS_2026-12-24.md`), the ledger v2 plan and the
  code-dev build plans (`docs/plans/code_dev/`).
- `docs/CODE_DEV_RUNTIME_PLAN.md`: code-dev runtime design.
- `docs/knowledge_engine/EMBEDDING_SPACE.md`: embedding-space work and knowledge-engine design.
- `docs/knowledge_engine/knowledge_engine_reference.md`, `knowledge_engine_m1_design.md`: knowledge-engine design drafts.
- `research/embedding/`: the embedding experiments (code, raw data, results); see its README.
- `scigent/platforms/qt/ARCHITECTURE.md`, `packaging/README.md`, `tests/README.md`.

Design documents describe intent and history. For current behaviour, the source and the tests
are the authority.

## License

MIT; see `LICENSE`. Third-party parts keep their own terms:

- `scigent/external/docling/`: see its `LICENSE` and `MODEL_LICENSES.md`.
- `research/embedding/data/`: derived in part from Open English WordNet (CC BY 4.0) and Princeton
  WordNet 3.0; see `research/embedding/data/NOTICE`.

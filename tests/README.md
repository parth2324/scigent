# scigent tests

## Run

```
python -m pytest
```

Use the Python of the environment scigent is installed in, and run from the repo root. Config lives in `pyproject.toml` `[tool.pytest.ini_options]`:
`testpaths=["tests"]`, `asyncio_mode="auto"` (plain `async def test_...` works), `pythonpath=["tests"]`
(import helpers as `support.*`), `--import-mode=importlib` (put area suites in `tests/<area>/`; no
`__init__.py` needed and same-named files in different areas don't collide).

The dev env is a light install: scigent editable with `--no-deps`, plus the core deps minus the
document/ML stack (torch, transformers, docling*). `pyarrow` and `psycopg[binary]` have no
win-arm64 wheels, so they are absent (plain `psycopg` is installed). `claude-agent-sdk==0.2.201` is
installed from its win_amd64 wheel re-tagged `py3-none-any` (its bundled CLI is unused: tests pass
`cli_path`).

## No real model calls

Tests never reach a real model. An autouse fixture strips every credential/routing variable
(`ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`, Bedrock/Vertex switches, ...) from the test
process and points `ANTHROPIC_BASE_URL` at a dead local port. CLI/SDK tests talk only to the
`mock_api` fixture. Tests marked `live` are skipped unless `--run-live` / `SCIGENT_LIVE_SMOKE=1`.
Any process a test starts must be killed by the test; the `claude_cli` fixture also kills leftover
`claude` children on teardown.

## Fixtures (tests/conftest.py)

| fixture | gives |
|---|---|
| `mock_api` | running `MockMessagesAPI`: `.base_url`, `.log`, `.on(...)`, `.requests(label=...)`, `.wait_for(pred)` |
| `claude_config_dir` | fresh `CLAUDE_CONFIG_DIR` (also set in `os.environ`, which `fork_session` etc. read) |
| `claude_cli` | path to the CLI: `SCIGENT_CLAUDE_CLI_PATH` or the pinned 2.1.337 arm64 binary; skips if absent |
| `cli_env` | hermetic env dict for `ClaudeAgentOptions(env=...)` pointing at `mock_api` |
| `work_dir` | scratch cwd for the CLI |
| `make_sdk_options` | `make_sdk_options(**overrides) -> ClaudeAgentOptions` wired to all of the above |

Default options use `system_prompt="HOSTMARK test host agent."`, `tools=["Read"]`,
`setting_sources=[]`, `strict_mcp_config=True`, `permission_mode="bypassPermissions"`.

## Scripting the mock (tests/support/mock_messages_api.py)

```python
from support.mock_messages_api import text, tool_use, agent_calls, error

mock_api.on(agent_calls(["job A", "job B"], subagent_type="worker"), system="HOSTMARK", tool_result=False)
mock_api.on(tool_use(("Read", {"file_path": p})), system="WORKERMARK", tool_result=False)
mock_api.on(text("worker output", chunks=30, delay=0.2), system="WORKERMARK", tool_result=True)  # slow stream
mock_api.on(lambda req: text(f"echo {req.last_text}"), match=lambda r: "x" in r.last_text, times=1)
mock_api.on(error(529, "overloaded_error"))
```

Responders are tried in registration order; filters are `system` (system-prompt substring),
`text` (newest message's text), `tool_result` (newest message carries one), `match` (callable).
Unmatched requests get `mock_api.default_reply` (`"MOCK_OK"`). Each `MockRequest` in the log
records the full body, headers, timing and the responder `label` that answered. Streaming SSE,
non-streaming JSON and `count_tokens` are all served.

`tests/support/test_mock_api.py` is the worked example: a real `ClaudeSDKClient` round-trip
(text turn, tool_use round, `fork_session` + resume of the fork).

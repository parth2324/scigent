"""First-run credential setup: Claude subscription token and/or API keys.

One interactive front end over ``validate`` / ``decide`` / ``apply()``: the native Qt dialog
(``qt_setup.py``) in the desktop window. Terminal users save a Claude token with
``--claude-setup-token`` (``cli.claude_setup_token``); headless (``--ui none``) never prompts.

Choosing the worker backend (scigent/config.py ``SCIGENT_WORKER_BACKEND``):
  * Claude subscription token -> ``claude_code`` (Claude Code CLI worker; the token is the one
    credential worker_env.py forwards, and it shadows ANTHROPIC_API_KEY for the worker).
  * Anthropic API key only     -> ``api`` (the app default).
"""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass

from scigent_launcher.secrets_store import SecretStore
from scigent_launcher.state import Settings

log = logging.getLogger("scigent_launcher")


@dataclass
class SetupResult:
    values: dict[str, str]  # key -> new value ('' deletes); only keys the user touched
    worker_backend: str  # "claude_code" | "api"
    skipped: bool = False


def _clean(v: str | None) -> str:
    return (v or "").strip().strip('"').strip("'")


def validate(token: str, anthropic: str, openai: str) -> str | None:
    if token and not token.startswith("sk-ant-"):
        return "That does not look like a Claude token (expected it to start with sk-ant-)."
    if anthropic and not anthropic.startswith("sk-ant-"):
        return "That does not look like an Anthropic API key (expected sk-ant-...)."
    if openai and not openai.startswith("sk-"):
        return "That does not look like an OpenAI API key (expected sk-...)."
    return None


def decide(token: str, anthropic: str, openai: str, prefer: str | None, existing: dict[str, str]) -> SetupResult:
    values = {
        k: v
        for k, v in (("CLAUDE_CODE_OAUTH_TOKEN", token), ("ANTHROPIC_API_KEY", anthropic), ("OPENAI_API_KEY", openai))
        if v
    }
    has_token = bool(token or existing.get("CLAUDE_CODE_OAUTH_TOKEN"))
    has_key = bool(anthropic or existing.get("ANTHROPIC_API_KEY"))
    if prefer in ("claude_code", "api"):
        backend = prefer
    else:
        # Subscription first: a Claude Code token selects claude_code (the app default) even when an
        # API key is also stored; an API key alone selects the api backend.
        backend = "claude_code" if has_token else "api" if has_key else "claude_code"
    return SetupResult(values=values, worker_backend=backend)


def apply(result: SetupResult, store: SecretStore, settings: Settings) -> None:
    if result.values:
        store.save(result.values)
        log.info("saved %s to %s", ", ".join(sorted(result.values)), store.backend)
    settings.setup_done = True
    if not result.skipped:
        settings.worker_backend = result.worker_backend


def interactive_terminal() -> bool:
    return bool(sys.stdin and sys.stdin.isatty() and sys.stdout and sys.stdout.isatty())

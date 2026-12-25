"""Synthetic CLI-shaped transcripts for fork tests that do not need a real CLI run.

Entry shapes mirror what Claude Code 2.1.337 writes (see tests/session_fork/test_fork_cli.py for the
real-CLI counterparts): every message entry carries ``uuid``/``parentUuid``/``sessionId`` and the
cwd/entrypoint/version/gitBranch/userType envelope.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

ENVELOPE = {
    "userType": "external",
    "entrypoint": "sdk-py",
    "cwd": "C:\\work",
    "version": "2.1.337",
    "gitBranch": "HEAD",
}


class TranscriptBuilder:
    def __init__(self, session_id: str | None = None) -> None:
        self.session_id = session_id or str(uuid.uuid4())
        self.entries: list[dict[str, Any]] = []
        self._last: str | None = None
        self._prompt: str | None = None

    def _add(self, kind: str, content: Any, **extra: Any) -> str:
        u = str(uuid.uuid4())
        entry = {
            "parentUuid": self._last,
            "isSidechain": False,
            "type": kind,
            "message": {"role": kind, "content": content},
            "uuid": u,
            "timestamp": "2026-12-21T00:00:00.000Z",
            **ENVELOPE,
            "sessionId": self.session_id,
            **extra,
        }
        self.entries.append(entry)
        self._last = u
        return u

    def user(self, body: str) -> str:
        self._prompt = str(uuid.uuid4())
        return self._add("user", body, promptId=self._prompt)

    def assistant_text(self, body: str) -> str:
        return self._add("assistant", [{"type": "text", "text": body}])

    def assistant_tool_uses(self, *calls: tuple[str, str, dict[str, Any]]) -> str:
        blocks = [{"type": "tool_use", "id": tid, "name": name, "input": inp} for tid, name, inp in calls]
        return self._add("assistant", blocks)

    def tool_result(self, tool_use_id: str, body: str) -> str:
        return self._add(
            "user",
            [{"tool_use_id": tool_use_id, "type": "tool_result", "content": body}],
            promptId=self._prompt,
        )

    def write(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"type": "queue-operation", "sessionId": self.session_id})]
        lines += [json.dumps(e) for e in self.entries]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def write_into(self, config_dir: Path, project: str = "C--work") -> Path:
        return self.write(config_dir / "projects" / project / f"{self.session_id}.jsonl")

"""A shell child started with ``worker_env.build_kernel_shell_env`` sees no credentials (Batch C).

End to end through a real shell: the child reports booleans only (set-and-non-empty), never values.
No model call. (Formerly exercised through the removed api-backend ``Bash`` builtin, X1.)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scigent.model.providers.worker_env import build_kernel_shell_env

_FAKE_SECRETS = {
    "CLAUDE_CODE_OAUTH_TOKEN": "tok-fake",
    "ANTHROPIC_API_KEY": "sk-fake",
    "ANTHROPIC_AUTH_TOKEN": "bearer-fake",
    "PGPASSWORD": "pw-fake",
    "SCIGENT_DATABASE_URL": "postgresql://u:pw-fake@h/db",
    "AWS_SECRET_ACCESS_KEY": "aws-fake",
    "OTEL_EXPORTER_OTLP_HEADERS": "authorization=Bearer fake",
    "GITHUB_PAT": "pat-fake",
}

_CHECK = """
import json, os, socket, sys, tempfile
names = json.loads(sys.argv[1])
out = {"set": {n: bool(os.environ.get(n)) for n in names}}
out["home"] = os.environ.get("SCIGENT_HOME", "")
out["proxy"] = os.environ.get("HTTPS_PROXY", "")
if os.name == "nt":
    out["tmp_is_cwd"] = os.path.normcase(tempfile.gettempdir()) == os.path.normcase(os.getcwd())
    out["dns"] = bool(socket.getaddrinfo("localhost", None))
print("RESULT" + json.dumps(out))
"""


def test_shell_child_sees_no_credentials_and_keeps_the_os_basics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in _FAKE_SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("SCIGENT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HTTPS_PROXY", "http://user:pw-fake@proxy.invalid:8080")
    script = tmp_path / "check.py"
    script.write_text(_CHECK, encoding="utf-8")
    names = json.dumps(sorted(_FAKE_SECRETS)).replace('"', '\\"')
    proc = subprocess.run(
        f'"{sys.executable}" "{script}" "{names}"',
        shell=True,
        cwd=str(tmp_path),
        env=build_kernel_shell_env(os.environ),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=60,
    )
    out = (proc.stdout or b"").decode("utf-8", errors="replace")
    assert proc.returncode == 0, out
    payload = json.loads(out.split("RESULT", 1)[1].strip())
    assert sorted(n for n, present in payload["set"].items() if present) == []
    assert payload["home"] == str(tmp_path / "home")  # forwarded, not shadowed
    assert payload["proxy"] == "http://proxy.invalid:8080"  # userinfo stripped
    if os.name == "nt":
        assert payload["tmp_is_cwd"] is False
        assert payload["dns"] is True

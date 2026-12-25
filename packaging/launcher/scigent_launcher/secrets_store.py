"""Per-user LLM credentials, kept outside the app's data tree.

Backends, in order:
  1. OS keychain via ``keyring`` (macOS Keychain, Windows Credential Manager, Linux Secret
     Service). ``keyring`` is installed into the bundle by build_bundle.py; it is not an app dep.
  2. ``<config>/credentials.env`` with mode 0600 (POSIX) / the per-user profile ACL (Windows),
     when no keychain is usable (headless Linux, no D-Bus session, keyring missing).

Deliberately NOT ``<SCIGENT_HOME>/.env``: the app documents that file as writable by the agent's
own code-execution tool (scigent/onboarding.py, SOFT-2399 note), so long-lived secrets do not
belong there. The launcher passes stored values to the core as process environment, the
same channel the app reads (``ANTHROPIC_API_KEY`` etc.; scigent/model/providers/worker_env.py
forwards ``CLAUDE_CODE_OAUTH_TOKEN`` to the Claude Code worker).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

log = logging.getLogger("scigent_launcher")

SERVICE = "Scigent"
# Names the app reads (scigent/config.py *_key_env defaults, worker_env.py _OAUTH_TOKEN_NAME).
KEYS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")


def _keyring():
    """The keyring module if a real (non-fail, non-plaintext) backend is available, else None."""
    if os.environ.get("SCIGENT_LAUNCHER_NO_KEYRING"):
        return None
    try:
        import keyring
        from keyring.backends import fail
    except ImportError:
        return None
    try:
        backend = keyring.get_keyring()
        if isinstance(backend, fail.Keyring) or getattr(backend, "priority", 0) <= 0:
            return None
        name = type(backend).__module__
        if "plaintext" in name or "null" in name:
            return None
    except Exception:  # noqa: BLE001 — any backend init failure means "no keychain"
        return None
    return keyring


class SecretStore:
    def __init__(self, config_dir: Path) -> None:
        self.file = config_dir / "credentials.env"
        self._kr = _keyring()

    @property
    def backend(self) -> str:
        return "os-keychain" if self._kr else f"file ({self.file})"

    # -- file backend ---------------------------------------------------------------------------
    def _read_file(self) -> dict[str, str]:
        out: dict[str, str] = {}
        try:
            text = self.file.read_text(encoding="utf-8")
        except OSError:
            return out
        for line in text.splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, _, v = line.partition("=")
                if k.strip() in KEYS and v.strip():
                    out[k.strip()] = v.strip()
        return out

    def _write_file(self, values: dict[str, str]) -> None:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.file.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("# Scigent credentials (managed by the launcher; `--setup` to change)\n")
            fh.writelines(f"{k}={v}\n" for k, v in values.items() if v)
        os.replace(tmp, self.file)

    # -- API ------------------------------------------------------------------------------------
    def load(self) -> dict[str, str]:
        if self._kr is None:
            return self._read_file()
        out: dict[str, str] = {}
        for key in KEYS:
            try:
                value = self._kr.get_password(SERVICE, key)
            except Exception as exc:  # noqa: BLE001 — locked keychain, denied prompt, ...
                log.warning("keychain read of %s failed: %s", key, exc)
                value = None
            if value:
                out[key] = value
        return out

    def save(self, values: dict[str, str]) -> None:
        """Set the given keys; an empty value deletes that key."""
        if self._kr is None:
            merged = self._read_file()
            merged.update(values)
            self._write_file({k: v for k, v in merged.items() if v})
            return
        for key, value in values.items():
            if key not in KEYS:
                continue
            try:
                if value:
                    self._kr.set_password(SERVICE, key, value)
                else:
                    try:
                        self._kr.delete_password(SERVICE, key)
                    except Exception:  # noqa: BLE001 — absent is fine
                        pass
            except Exception as exc:  # noqa: BLE001
                log.warning("keychain write failed (%s); falling back to %s", exc, self.file)
                self._kr = None
                self.save(values)
                return

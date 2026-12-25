"""Exact-byte, fail-closed preflight for driver-local authored scripts."""

from __future__ import annotations

import ast
import os
import stat
from pathlib import Path
from typing import Any

from scigent.bio_tools.code.data_discovery import _data_discovery_violation
from scigent.bio_tools.code.static_lint import static_defect_violation
from scigent.kernel.fuse_scope import evaluate_python_scope

MAX_SOURCE_BYTES = 2 * 1024 * 1024
_MAX_DETAIL_CHARS = 500


class ScriptPreflightError(ValueError):
    """Typed refusal whose stable code is safe to return across tool boundaries."""

    def __init__(self, error: str, detail: str) -> None:
        self.error = error
        self.detail = (detail or error)[:_MAX_DETAIL_CHARS]
        super().__init__(self.detail)

    def as_result(self) -> dict[str, object]:
        return {"ok": False, "error": self.error, "detail": self.detail}


def _validate_display_path(python_file: Any) -> list[str]:
    if type(python_file) is not str or not python_file or "\x00" in python_file:
        raise ScriptPreflightError("invalid_script_path", "python_file must be a non-empty relative .py path")
    if python_file.startswith("/") or "\\" in python_file:
        raise ScriptPreflightError("invalid_script_path", "python_file must be a POSIX-style relative path")
    parts = python_file.split("/")
    if any(part in {"", ".", ".."} for part in parts) or not parts[-1].endswith(".py"):
        raise ScriptPreflightError(
            "invalid_script_path", "python_file must stay below the session workspace and end in .py"
        )
    return parts


def open_confined_script(session_root: Path, python_file: str) -> bytes:
    """Open ``python_file`` component-wise below an already trusted session root.

    No attacker-selected path is resolved, statted by name, or enumerated. Directory
    and final components are opened with ``O_NOFOLLOW``; the final descriptor is
    checked for a regular file before its bounded bytes are read.
    """
    parts = _validate_display_path(python_file)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory = getattr(os, "O_DIRECTORY", 0)
    cloexec = getattr(os, "O_CLOEXEC", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    owned_fds: list[int] = []
    try:
        current_fd = os.open(session_root, os.O_RDONLY | directory | cloexec)
        owned_fds.append(current_fd)
        for component in parts[:-1]:
            current_fd = os.open(component, os.O_RDONLY | directory | nofollow | cloexec, dir_fd=current_fd)
            owned_fds.append(current_fd)
        source_fd = os.open(parts[-1], os.O_RDONLY | nofollow | cloexec | nonblock, dir_fd=current_fd)
        owned_fds.append(source_fd)
        info = os.fstat(source_fd)
        if not stat.S_ISREG(info.st_mode):
            raise ScriptPreflightError("invalid_script_path", "python_file must name a regular file")
        if info.st_size > MAX_SOURCE_BYTES:
            raise ScriptPreflightError(
                "source_too_large", f"python_file is larger than the {MAX_SOURCE_BYTES}-byte source cap"
            )
        chunks: list[bytes] = []
        remaining = MAX_SOURCE_BYTES + 1
        while remaining:
            chunk = os.read(source_fd, min(remaining, 128 * 1024))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        source = b"".join(chunks)
        if len(source) > MAX_SOURCE_BYTES:
            raise ScriptPreflightError(
                "source_too_large", f"python_file is larger than the {MAX_SOURCE_BYTES}-byte source cap"
            )
        return source
    except ScriptPreflightError:
        raise
    except (OSError, TypeError, ValueError) as exc:
        raise ScriptPreflightError("invalid_script_path", f"python_file could not be opened safely: {exc}") from None
    finally:
        for fd in reversed(owned_fds):
            try:
                os.close(fd)
            except OSError:
                pass


def preflight_script_source(source_bytes: bytes, *, display_path: str = "python_file") -> str:
    """Run every deterministic checker over exactly ``source_bytes`` and fail closed."""
    try:
        source = source_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ScriptPreflightError("unparseable_script", f"{display_path} is not valid UTF-8: {exc}") from None
    try:
        ast.parse(source, filename=display_path)
    except (SyntaxError, ValueError) as exc:
        raise ScriptPreflightError("unparseable_script", f"{display_path} is not parseable Python: {exc}") from None

    try:
        scope = evaluate_python_scope(source)
        if not scope.allow:
            raise ScriptPreflightError("filesystem_scope_blocked", scope.reason)
        discovery_violation = _data_discovery_violation(source, {})
        if discovery_violation:
            raise ScriptPreflightError("data_discovery_blocked", discovery_violation)
        defect = static_defect_violation(source, {})
        if defect:
            _code, detail = defect
            raise ScriptPreflightError("static_defect_blocked", detail)
    except ScriptPreflightError:
        raise
    except Exception as exc:  # noqa: BLE001 - every checker is authority-bearing here
        raise ScriptPreflightError("preflight_unavailable", f"preflight checker failed: {type(exc).__name__}") from None
    return source


def inspect_script(session_root: Path, python_file: str) -> bytes:
    """Confined-read and preflight one file, returning the authoritative bytes."""
    source = open_confined_script(session_root, python_file)
    preflight_script_source(source, display_path=python_file)
    return source


def stage_inspected_source(source_bytes: bytes, staged_path: Path) -> None:
    """Exclusively persist the already-inspected bytes used by the child."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(staged_path, flags, 0o600)
    try:
        view = memoryview(source_bytes)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write while staging inspected source")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)

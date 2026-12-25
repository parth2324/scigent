"""Trusted bootstrap for one start-gated authored Python script."""

from __future__ import annotations

import argparse
import os
import runpy
import sys
import traceback

_READY = b"R"
_START = b"S"
_MAX_TRACEBACK_BYTES = 16 * 1024
_RLIMIT_AS_ENV = "SCIGENT_LOCAL_SCRIPT_RLIMIT_AS_BYTES"


def _install_rlimit_from_env() -> None:
    raw = os.environ.get(_RLIMIT_AS_ENV)
    if not raw:
        return
    value = int(raw)
    if value < 1:
        raise ValueError("local script RLIMIT_AS must be positive")
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (value, value))


def _bounded_traceback() -> str:
    rendered = "".join(traceback.format_exception(*sys.exc_info()))
    encoded = rendered.encode("utf-8", errors="replace")
    return encoded[-_MAX_TRACEBACK_BYTES:].decode("utf-8", errors="replace")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--start-fd", required=True, type=int)
    parser.add_argument("--ready-fd", required=True, type=int)
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    try:
        _install_rlimit_from_env()
        os.write(args.ready_fd, _READY)
    except Exception:  # noqa: BLE001 - bootstrap failure must be visible and nonzero
        sys.stderr.write(_bounded_traceback())
        return 125
    finally:
        try:
            os.close(args.ready_fd)
        except OSError:
            pass

    try:
        token = os.read(args.start_fd, 1)
    finally:
        try:
            os.close(args.start_fd)
        except OSError:
            pass
    # Parent death closes the gate. Authored source is unreachable unless the
    # parent completed durable identity + stop registration and sent this token.
    if token != _START:
        return 125
    try:
        runpy.run_path(args.source, run_name="__main__")
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    except BaseException:  # noqa: BLE001 - authored exceptions become a bounded child failure
        sys.stderr.write(_bounded_traceback())
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

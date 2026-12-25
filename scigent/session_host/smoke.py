"""Headless boot-and-exit check: ``python -m scigent.session_host.smoke``.

What the launcher's ``--ui none`` / ``--smoke-test`` and CI's "Smoke test (headless)" run: it proves
the core can come up and go down again without a window and without HTTP. In order:

1. ``ScigentConfig.from_env()``;
2. ``ScigentGateway(config)`` entered (connects to the database and checks the schema);
3. a fresh asyncio loop: ``SessionHost(gateway, config, NullFramePublisher())``, ``await start()``
   (every app-lifetime rail armed), ``await close()``;
4. the gateway's context exit (supervisor + bus subscribers torn down) — WITHOUT the memory sweep:
   no session was opened, so there is nothing to extract.

Exit 0 and print ``scigent headless smoke: ok`` on success. On any failure print ONE line,
``scigent headless smoke: FAILED: <exc>``, to stderr and exit 1. It never calls a model.
"""

from __future__ import annotations

import asyncio
import sys

OK_LINE = "scigent headless smoke: ok"
FAILED_PREFIX = "scigent headless smoke: FAILED: "


def run() -> None:
    """Boot the core headlessly and tear it down again. Raises on any failure."""
    from scigent.config import ScigentConfig
    from scigent.gateway.runner import ScigentGateway
    from scigent.session_host.host import SessionHost
    from scigent.session_host.publisher import NullFramePublisher

    config = ScigentConfig.from_env()
    with ScigentGateway(config=config) as gateway:
        host = SessionHost(gateway, config, NullFramePublisher())

        async def _cycle() -> None:
            await host.start()
            await host.close()

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(_cycle())
        finally:
            loop.close()


def main(argv: list[str] | None = None) -> int:  # noqa: ARG001 - no options today
    try:
        run()
    except BaseException as exc:  # noqa: BLE001 - every failure is one line and exit 1
        if isinstance(exc, KeyboardInterrupt):
            print(f"{FAILED_PREFIX}interrupted", file=sys.stderr)
        else:
            detail = str(exc).splitlines()[0] if str(exc) else ""
            print(f"{FAILED_PREFIX}{type(exc).__name__}: {detail}".rstrip(": "), file=sys.stderr)
        return 1
    print(OK_LINE)
    return 0


if __name__ == "__main__":
    sys.exit(main())

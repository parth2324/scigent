"""SCIGENT native desktop UI (PySide6 / Qt Widgets), hosting the core in-process.

Entry point: ``python -m scigent.platforms.qt [--fake-core]`` → :func:`app.main`.
Architecture, ownership map and the exact UI↔core contract: ``ARCHITECTURE.md`` in this directory.

Importing this package does not import Qt; ``contracts`` is Qt-free so cores can build UI data
without a QApplication.
"""

from __future__ import annotations

__all__ = ["main"]


def main(argv: list[str] | None = None) -> int:
    from scigent.platforms.qt.app import main as _main

    return _main(argv)

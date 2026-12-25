"""``python -m scigent.platforms.qt [--fake-core] [--quit-after-ms N]``."""

from __future__ import annotations

import sys

from scigent.platforms.qt.app import main

if __name__ == "__main__":
    sys.exit(main())

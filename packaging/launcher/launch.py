"""Entry script for the scigent desktop launcher.

Run with the bundled interpreter, e.g. ``python/bin/python3 -s -E launcher/launch.py``. The
script's own directory is ``sys.path[0]``, so the ``scigent_launcher`` package beside it is
importable without touching PYTHONPATH (which ``-E`` ignores anyway).
"""

import sys

from scigent_launcher.cli import main

if __name__ == "__main__":
    sys.exit(main())

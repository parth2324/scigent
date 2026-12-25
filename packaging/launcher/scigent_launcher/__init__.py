"""Desktop launcher for scigent: DB server -> migrations -> the desktop window (core in-process).

Standard library only (``keyring`` optional), so it runs on any Python 3.10+. Database work
uses the bundled ``pg_isready``/``psql`` rather than a Python driver, so the launcher never
depends on the app's dependency set.
"""

__version__ = "0.1.0"

#!/usr/bin/env bash
# fix_macos_hidden.sh — repair the macOS UF_HIDDEN / .pth breakage for a SCIGENT venv.
#
# Why this exists:
#   CPython's site.addpackage SILENTLY SKIPS any .pth file that has the macOS
#   UF_HIDDEN BSD flag set (a security hardening in CPython >=3.13, backported to
#   3.12.x / 3.11.x patch releases). macOS aggressively applies UF_HIDDEN to files
#   it syncs/indexes (iCloud Desktop & Documents, Spotlight). Our editable install
#   relies on a .pth (hatchling emits `_editable_impl_scigent.pth` for both pip and uv
#   here; other backends differ, e.g. setuptools' `__editable__*.pth`) to put the
#   repo root on sys.path — so once that .pth is hidden,
#   `import scigent` fails with ModuleNotFoundError.
#
# This script imports nothing from `scigent`, so it works even when `scigent` itself is broken:
# it runs `chflags -R nohidden <venv>` so the editable install's .pth is processed again.
#
# Usage:  scripts/fix_macos_hidden.sh [VENV_PATH]   (default: .venv)
# No-op on non-macOS. Idempotent — safe to re-run after every `uv sync`.

set -euo pipefail

VENV="${1:-.venv}"

# Non-macOS: nothing to do.
if [[ "$(uname)" != "Darwin" ]]; then
  exit 0
fi

if [[ ! -d "$VENV" ]]; then
  echo "[fix_macos_hidden] no venv at '$VENV' — skipping" >&2
  exit 0
fi

VENV="$(cd "$VENV" && pwd)"          # absolute

# Strip the hidden flag so Python still processes the editable install's .pth file.
if command -v chflags >/dev/null 2>&1; then
  chflags -R nohidden "$VENV" 2>/dev/null || true
  echo "[fix_macos_hidden] cleared UF_HIDDEN under $VENV"
fi

#!/bin/sh
# Run scigent from this source checkout (Linux / macOS): DB server -> core -> native window.
#
# The boot itself is the desktop launcher (packaging/launcher, "dev mode"): it creates/starts a
# per-user PostgreSQL cluster, runs `alembic upgrade head`, then opens the native Qt window with the
# core running in-process (the only UI; `--ui none` runs a headless boot-and-exit smoke check instead).
# This script only prepares what the launcher needs:
#   1. install.sh --quiet: .venv with scigent[qt], and PostgreSQL 17 + pgvector in .pgsql/ (see install.sh)
#   2. a PostgreSQL 17 bin dir: SCIGENT_PG_BIN, else .pgsql/bin, else pg_config / common locations
#   3. a Claude Code CLI fallback when the SDK wheel bundles none and `claude` is not on PATH
#
# Usage:  ./scigent.sh [launcher options]
#   --dry-run  --status  --stop  --setup  --ui qt|none  --smoke-test  --data-dir DIR  --pg-port N  -v
#   (./scigent.sh --help lists them all)
# Env:
#   SCIGENT_PG_BIN=DIR            PostgreSQL bin dir (default: .pgsql/bin from install.sh)
#   SCIGENT_PYTHON=EXE            base interpreter for .venv (>= 3.12; default: python3.12/3.13/python3)
#   SCIGENT_CLAUDE_CLI_PATH=FILE  Claude Code CLI for the claude_code worker backend
#   SCIGENT_SKIP_INSTALL=1        skip install.sh: use .venv and the PostgreSQL found as they are
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
VENV="$ROOT/.venv"
PY="$VENV/bin/python"

note() { printf 'scigent: %s\n' "$*" >&2; }
die() { note "$*"; exit 1; }
has() { command -v "$1" >/dev/null 2>&1; }

# ---- 1. Install / update (.venv + PostgreSQL; a no-op when nothing changed) --------------------
if [ "${SCIGENT_SKIP_INSTALL:-0}" != 1 ]; then
    sh "$ROOT/install.sh" --quiet || exit $?
fi
[ -x "$PY" ] || die "no .venv at $VENV (unset SCIGENT_SKIP_INSTALL to create it)"

# ---- 2. PostgreSQL -------------------------------------------------------------------------
pg_ok() { [ -n "$1" ] && [ -x "$1/pg_ctl" ] && [ -x "$1/postgres" ]; }
PGBIN="${SCIGENT_PG_BIN:-}"
if [ -z "$PGBIN" ] && pg_ok "$ROOT/.pgsql/bin"; then PGBIN="$ROOT/.pgsql/bin"; fi
if [ -z "$PGBIN" ] && has pg_config; then
    cand=$(pg_config --bindir 2>/dev/null || true)
    if pg_ok "$cand"; then PGBIN=$cand; fi
fi
if [ -z "$PGBIN" ]; then
    # Prefer major 17 (packaging/versions.env PG_MAJOR); newer majors after it.
    for cand in \
        /opt/homebrew/opt/postgresql@17/bin /usr/local/opt/postgresql@17/bin \
        /Applications/Postgres.app/Contents/Versions/17/bin \
        /usr/lib/postgresql/17/bin /usr/pgsql-17/bin \
        /opt/homebrew/opt/postgresql@18/bin /usr/local/opt/postgresql@18/bin \
        /Applications/Postgres.app/Contents/Versions/latest/bin \
        /usr/lib/postgresql/18/bin /usr/pgsql-18/bin; do
        if pg_ok "$cand"; then PGBIN=$cand; break; fi
    done
fi
[ -n "$PGBIN" ] || note "PostgreSQL (17 + pgvector) not found; run ./install.sh or set SCIGENT_PG_BIN. The launcher will report what is missing."

# ---- 3. Claude Code CLI fallback --------------------------------------------------------------
# Only when nothing better exists: the SDK's bundled CLI or `claude` on PATH win (the launcher and
# the SDK look there themselves). A VS Code extension's native binary is a last resort.
if [ -z "${SCIGENT_CLAUDE_CLI_PATH:-}" ] && ! has claude && \
   ! ls "$VENV"/lib/python3*/site-packages/claude_agent_sdk/_bundled/claude >/dev/null 2>&1; then
    for ext in $(ls -d "$HOME"/.vscode/extensions/anthropic.claude-code-* 2>/dev/null | sort -r); do
        if [ -x "$ext/resources/native-binary/claude" ]; then
            SCIGENT_CLAUDE_CLI_PATH="$ext/resources/native-binary/claude"
            export SCIGENT_CLAUDE_CLI_PATH
            note "using Claude Code CLI from VS Code: $SCIGENT_CLAUDE_CLI_PATH"
            break
        fi
    done
fi

# ---- 4. Boot ----------------------------------------------------------------------------------
if [ -n "$PGBIN" ]; then set -- --pg-bin "$PGBIN" "$@"; fi
exec "$PY" "$ROOT/packaging/launcher/launch.py" --python "$PY" "$@"
